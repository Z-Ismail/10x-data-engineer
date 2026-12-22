"""Tests for the sandbox the agents run in.

The command line bubblewrap is given is checked against paths worked out by
hand. Then a hostile stand-in for the claude command tries, from inside the
real sandbox, every way of reading what an agent must never see: the gate's
declaration, the reference answers, the run's other files and the home
folder's keys, by `cat`, by Python, by `dbt show` with `read_text()` and by
a dbt Python model. It must also be able to read the raw data, write its
project and build the reference models, which the gate then passes.

The sandbox tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from demo.generate import generate
from tenx.engineer import (
    AGENT_FILE,
    PLUGIN_DIR,
    PROJECT_DIR,
    USAGE_FILE,
    EngineerError,
    claude_sign_in,
    main,
    mounts,
    run_agent,
)
from tenx.sandbox import (
    BWRAP_INSTALL,
    Bubblewrap,
    Mounts,
    SandboxError,
    Unisolated,
    default_sandbox,
    kept,
    python_folders,
)

FIXTURES = Path(__file__).parent / "fixtures"
REFERENCE_MODELS = FIXTURES / "demo_project" / "models"
DECLARATION = FIXTURES / "demo_gate.json"
DEMO_GOAL = PLUGIN_DIR / "demo" / "goal.md"


def _sandbox_works() -> str:
    """Why the sandbox cannot run here, or an empty string if it can."""
    try:
        default_sandbox()
    except SandboxError as error:
        return str(error)
    return ""


SANDBOX_PROBLEM = _sandbox_works()
REQUIRED = bool(os.environ.get("TENX_REQUIRE_SANDBOX"))


def needs_sandbox(test_class):
    if SANDBOX_PROBLEM and not REQUIRED:
        return unittest.skip(f"no working sandbox: {SANDBOX_PROBLEM}")(test_class)
    return test_class


def options(arguments: list[str]) -> list[str]:
    """The bubblewrap options before the command, as (flag, path...) groups."""
    return arguments[1 : arguments.index("--")]


def mounted(arguments: list[str]) -> list[tuple[str, ...]]:
    """Every mount, in order: ("--tmpfs", dest) or (flag, source, dest)."""
    items, found, index = options(arguments), [], 0
    while index < len(items):
        flag = items[index]
        if flag in ("--bind", "--ro-bind"):
            found.append((flag, items[index + 1], items[index + 2]))
            index += 3
        elif flag in (
            "--tmpfs",
            "--dev",
            "--proc",
            "--chdir",
            "--size",
            "--remount-ro",
            "--cap-drop",
        ):
            found.append((flag, items[index + 1]))
            index += 2
        else:
            found.append((flag,))
            index += 1
    return found


class BubblewrapCommandTest(unittest.TestCase):
    """The command line, from paths made for each test."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.repo = self.home / "repo"
        self.out = self.repo / "runs" / "demo"
        self.project = self.out / "project"
        self.plugin = self.out / "plugin"
        self.raw = self.repo / "demo" / "data"
        self.checks = self.repo / "tests" / "fixtures" / "gate.json"
        for folder in (self.project, self.plugin, self.raw, self.checks.parent):
            folder.mkdir(parents=True)
        self.checks.write_text("{}", encoding="utf-8")
        # The system's sockets differ from one computer to another; their
        # covering is tested on its own in test_sandbox_sockets.
        self.sandbox = Bubblewrap("bwrap", home=self.home, sockets=())

    def mounts(self, **changes) -> Mounts:
        values = {
            "workspace": self.project,
            "read_only": (self.raw, self.plugin),
            "hidden": (self.repo, self.out, self.checks),
        }
        values.update(changes)
        return Mounts(**values)

    def test_hides_home_scratch_and_hidden_folders_then_puts_back_what_is_needed(self):
        arguments = self.sandbox.command(["claude", "-p", "x"], self.mounts())
        self.assertEqual(arguments[0], "bwrap")
        self.assertEqual(arguments[arguments.index("--") + 1 :], ["claude", "-p", "x"])
        # Named where they really are: on some computers /var/tmp leads to /tmp.
        real = {path: str(Path(path).resolve()) for path in ("/tmp", "/var/tmp", "/run/user")}
        found = dict.fromkeys(real[path] for path in real if Path(path).is_dir())
        scratch = [("--tmpfs", path) for path in found]
        user = [("--remount-ro", real["/run/user"])] if Path("/run/user").is_dir() else []
        # Shallowest first, so that a deeper folder is hidden on top of its parent;
        # then the folders put back, also shallowest first.
        self.assertEqual(
            mounted(arguments),
            [
                ("--ro-bind", "/", "/"),
                ("--dev", "/dev"),
                ("--tmpfs", "/dev/shm"),
                ("--proc", "/proc"),
                *sorted(
                    [("--tmpfs", str(self.home))] + scratch,
                    key=lambda m: (len(Path(m[1]).parts), m[1]),
                ),
                ("--tmpfs", str(self.repo)),
                ("--tmpfs", str(self.out)),
                ("--ro-bind", str(self.raw), str(self.raw)),
                ("--ro-bind", str(self.plugin), str(self.plugin)),
                ("--bind", str(self.project), str(self.project)),
                # Then every in-memory folder that only covers, and /dev,
                # made read-only.
                ("--remount-ro", "/dev"),
                *user,
                ("--remount-ro", str(self.repo)),
                ("--remount-ro", str(self.out)),
                ("--unshare-pid",),
                ("--die-with-parent",),
                ("--cap-drop", "ALL"),
                ("--chdir", str(self.project)),
            ],
        )

    def test_a_hidden_file_already_under_a_hidden_folder_needs_no_mount_of_its_own(self):
        arguments = self.sandbox.command(["true"], self.mounts())
        self.assertNotIn(str(self.checks), options(arguments))

    def test_a_hidden_file_inside_a_folder_put_back_is_covered_last(self):
        inside = self.raw / "gate.json"
        inside.write_text("{}", encoding="utf-8")
        arguments = self.sandbox.command(["true"], self.mounts(hidden=(self.repo, inside)))
        found = mounted(arguments)
        cover = ("--ro-bind", os.devnull, str(inside))
        self.assertIn(cover, found)
        self.assertGreater(found.index(cover), found.index(("--ro-bind", *[str(self.raw)] * 2)))

    def test_a_hidden_folder_inside_a_folder_put_back_is_emptied_last(self):
        answers = self.raw / "answers"
        answers.mkdir()
        arguments = self.sandbox.command(["true"], self.mounts(hidden=(self.repo, answers)))
        found = mounted(arguments)
        self.assertEqual(
            found[-6:-4], [("--remount-ro", str(self.repo)), ("--remount-ro", str(answers))]
        )
        # Emptied with the hidden folders, and again after the folder put back.
        cover = len(found) - 1 - found[::-1].index(("--tmpfs", str(answers)))
        self.assertGreater(cover, found.index(("--ro-bind", *[str(self.raw)] * 2)))
        self.assertTrue(all(flag == "--remount-ro" for flag, *_ in found[cover + 1 : -5]))

    def test_a_hidden_path_outside_every_hidden_folder_is_still_hidden(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        secret = elsewhere / "gate.json"
        secret.write_text("{}", encoding="utf-8")
        arguments = self.sandbox.command(
            ["true"], self.mounts(hidden=(self.repo, self.out, elsewhere, secret))
        )
        found = mounted(arguments)
        self.assertIn(("--tmpfs", str(elsewhere)), found)
        # The file is gone with its folder; it needs no mount of its own.
        self.assertNotIn(str(secret), options(arguments))

    def test_a_hidden_file_under_no_hidden_folder_is_covered(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        secret = elsewhere / "gate.json"
        secret.write_text("{}", encoding="utf-8")
        sandbox = Bubblewrap("bwrap", home=self.home, scratch=(), covered=())
        arguments = sandbox.command(["true"], self.mounts(hidden=(self.repo, self.out, secret)))
        found = mounted(arguments)
        cover = found.index(("--ro-bind", os.devnull, str(secret)))
        self.assertTrue(all(flag == "--remount-ro" for flag, *_ in found[cover + 1 : -4]))
        self.assertGreater(cover, found.index(("--bind", *[str(self.project)] * 2)))

    def test_offline_the_command_has_its_own_network_and_no_system_sockets(self):
        arguments = self.sandbox.command(["dbt"], self.mounts(network=False))
        found = mounted(arguments)
        self.assertIn(("--unshare-net",), found)
        # Hidden with the other emptied folders, before anything is put back.
        empty = found.index(("--tmpfs", "/run"))
        self.assertLess(found.index(("--proc", "/proc")), empty)
        self.assertLess(empty, found.index(("--bind", str(self.project), str(self.project))))
        self.assertEqual(arguments[arguments.index("--") + 1 :], ["dbt"])

    def test_by_default_the_network_and_system_sockets_stay(self):
        found = mounted(self.sandbox.command(["claude"], self.mounts()))
        self.assertNotIn(("--unshare-net",), found)
        self.assertNotIn(("--tmpfs", "/run"), found)

    def test_offline_a_folder_holding_the_system_sockets_is_refused(self):
        with self.assertRaisesRegex(SandboxError, "holds /run"):
            self.sandbox.command(["true"], self.mounts(read_only=(Path("/run"),), network=False))

    def test_refuses_to_show_a_folder_that_holds_the_home_or_temporary_folders(self):
        for shown in (self.home, self.root):
            with (
                self.subTest(shown=shown),
                self.assertRaisesRegex(SandboxError, "which the agent must not see"),
            ):
                self.sandbox.command(["true"], self.mounts(read_only=(shown,)))
        with self.assertRaisesRegex(SandboxError, "which the agent must not see"):
            self.sandbox.command(["true"], self.mounts(workspace=self.home))

    def test_refuses_to_hide_a_folder_inside_a_shown_one_that_holds_another_shown_one(self):
        answers = self.raw / "answers"
        (answers / "notes").mkdir(parents=True)
        mounts = self.mounts(read_only=(self.raw, answers / "notes"), hidden=(self.repo, answers))
        with self.assertRaisesRegex(SandboxError, "cannot be hidden: a folder shown"):
            self.sandbox.command(["true"], mounts)

    def test_refuses_a_path_that_does_not_exist(self):
        with self.assertRaisesRegex(SandboxError, "does not exist"):
            self.sandbox.command(["true"], self.mounts(read_only=(self.root / "missing",)))

    def test_paths_outside_every_hidden_folder_are_not_mounted_again(self):
        tools = Path("/usr")
        arguments = self.sandbox.command(["true"], self.mounts(read_only=(tools, self.plugin)))
        self.assertNotIn(str(tools), options(arguments))

    def test_writable_paths_are_bound_read_write(self):
        config = self.home / ".claude"
        config.mkdir()
        arguments = self.sandbox.command(["true"], self.mounts(writable=(config,)))
        self.assertIn(("--bind", str(config), str(config)), mounted(arguments))

    def test_a_writable_folder_outside_every_hidden_folder_is_still_bound(self):
        # Under the read-only root it would otherwise stay read-only.
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        sandbox = Bubblewrap("bwrap", home=self.home, scratch=(), covered=())
        arguments = sandbox.command(["true"], self.mounts(writable=(elsewhere,)))
        self.assertIn(("--bind", str(elsewhere), str(elsewhere)), mounted(arguments))

    def test_a_file_is_bound_read_write_at_its_target_after_the_folders(self):
        config = self.root / "private"
        config.mkdir()
        sign_in = self.home / ".claude" / ".credentials.json"
        sign_in.parent.mkdir()
        sign_in.write_text("{}", encoding="utf-8")
        target = config / ".credentials.json"
        arguments = self.sandbox.command(
            ["true"], self.mounts(writable=(config,), files=((sign_in, target),))
        )
        found = mounted(arguments)
        self.assertEqual(found.count(("--bind", str(sign_in), str(target))), 1)
        self.assertLess(
            found.index(("--bind", str(config), str(config))),
            found.index(("--bind", str(sign_in), str(target))),
        )
        # The file's own folder is not shown.
        self.assertNotIn(str(sign_in.parent), options(arguments))

    def test_a_file_needs_a_source_file_and_a_writable_place(self):
        config = self.root / "private"
        config.mkdir()
        sign_in = self.root / "credentials.json"
        sign_in.write_text("{}", encoding="utf-8")
        cases = {
            "is not a file": ((self.root / "missing", config / "x"),),
            "is not a file ": ((config, config / "x"),),
            "outside every folder": ((sign_in, self.root / "x"),),
            "outside every folder ": ((sign_in, self.plugin / "x"),),
        }
        for message, files in cases.items():
            with self.subTest(message), self.assertRaisesRegex(SandboxError, message.strip()):
                self.sandbox.command(["true"], self.mounts(writable=(config,), files=files))
        # Inside the workspace is allowed.
        self.sandbox.command(["true"], self.mounts(files=((sign_in, self.project / "x"),)))

    def test_unisolated_starts_the_command_through_the_keeper_on_linux(self):
        with mock.patch.object(sys, "platform", "linux"):
            command = Unisolated().command(["claude", "-p"], self.mounts())
        self.assertEqual(command, kept(["claude", "-p"]))
        with mock.patch.object(sys, "platform", "darwin"):
            command = Unisolated().command(["claude", "-p"], self.mounts())
        self.assertEqual(command, ["claude", "-p"])


class RunnerMountsTest(unittest.TestCase):
    """What the runner shows each agent, and what it hides."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude.json").write_text("{}", encoding="utf-8")
        self.out = self.root / "run"
        (self.out / "plugin").mkdir(parents=True)
        self.checks = self.root / "gate.json"
        self.raw = self.root / "data"
        self.claude = shutil.which("python3")

    def test_the_engineer_sees_the_raw_data_and_the_other_agents_do_not(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            engineer = mounts(self.out / "project", self.out, self.checks, self.claude, self.raw)
            other = mounts(self.out / "cross_source", self.out, self.checks, self.claude)
        self.assertEqual(engineer.workspace, self.out / "project")
        self.assertEqual(engineer.read_only[:2], (self.raw, self.out / "plugin"))
        self.assertEqual(other.read_only[0], self.out / "plugin")
        self.assertNotIn(self.raw, other.read_only)
        for seen in (engineer, other):
            self.assertEqual(seen.hidden, (PLUGIN_DIR, self.out, self.checks))
            # Claude Code's config folder is not shown: run_agent gives a private one.
            self.assertEqual((seen.writable, seen.files), ((), ()))
        # Claude Code, and the Python that runs dbt, are shown.
        self.assertIn(Path(self.claude).resolve().parent, engineer.read_only)
        self.assertIn(Path(sys.prefix).resolve(), engineer.read_only)

    def test_paths_that_cannot_be_kept_apart_stop_the_run_with_a_reason(self):
        # A raw folder that holds the home folder would show the home folder.
        sandbox = Bubblewrap("bwrap", home=self.raw / "home")
        (self.raw / "home").mkdir(parents=True)
        (self.out / "project").mkdir()
        seen = mounts(self.out / "project", self.out, self.checks, self.claude, self.raw)
        with self.assertRaisesRegex(EngineerError, "which the agent must not see"):
            run_agent(self.out / "project", ["true"], self.out / "agent.json", 5, sandbox, seen)

    def test_the_sign_in_file_is_found_in_claude_codes_config_folder(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
            self.assertIsNone(claude_sign_in())
            (self.home / ".claude" / ".credentials.json").write_text("{}", encoding="utf-8")
            self.assertEqual(claude_sign_in(), self.home / ".claude" / ".credentials.json")
        config = self.root / "config"
        (config / ".credentials.json").mkdir(parents=True)
        with mock.patch.dict(
            os.environ, {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(config)}
        ):
            # A folder of that name is not a sign-in.
            self.assertIsNone(claude_sign_in())
            (config / ".credentials.json").rmdir()
            (config / ".credentials.json").write_text("{}", encoding="utf-8")
            self.assertEqual(claude_sign_in(), config / ".credentials.json")


# Writes the agent's view of Claude Code's tool cgroup setting to a file.
RECORDS_TOOL_CGROUP = (
    "import os, pathlib; pathlib.Path('cgroup.txt').write_text("
    "os.environ.get('CLAUDE_CODE_TOOL_MEMORY_LIMIT', 'unset'))"
)


class PassThrough:
    """A stand-in sandbox that starts the command as it is."""

    def command(self, command: list[str], mounts: Mounts) -> list[str]:
        return command

    def describe(self) -> str:
        return "pass-through"


class RecordsToolCgroup:
    def run_recorder(self, sandbox, mounts=None) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve() / "work"
            workspace.mkdir()
            outcome = run_agent(
                workspace,
                [sys.executable, "-c", RECORDS_TOOL_CGROUP],
                workspace.parent / "out" / "agent.json",
                30,
                sandbox,
                mounts(workspace) if mounts else None,
            )
            self.assertEqual(outcome.exit_code, 0, outcome.describe())
            return (workspace / "cgroup.txt").read_text(encoding="utf-8")


class ToolCgroupTest(RecordsToolCgroup, unittest.TestCase):
    """Claude Code's shell cgroup cannot work inside a sandbox, so it is turned off there."""

    def test_turned_off_for_a_sandboxed_agent(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_TOOL_MEMORY_LIMIT": "2g"}):
            self.assertEqual(self.run_recorder(PassThrough()), "none")

    def test_left_as_the_user_set_it_without_a_sandbox(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_TOOL_MEMORY_LIMIT": "2g"}):
            self.assertEqual(self.run_recorder(Unisolated()), "2g")
        with mock.patch.dict(os.environ):
            os.environ.pop("CLAUDE_CODE_TOOL_MEMORY_LIMIT", None)
            self.assertEqual(self.run_recorder(None), "unset")
            self.assertNotIn("CLAUDE_CODE_TOOL_MEMORY_LIMIT", os.environ)


@needs_sandbox
class SandboxedToolCgroupTest(RecordsToolCgroup, unittest.TestCase):
    def test_turned_off_in_the_real_sandbox(self):
        python = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve())
        found = self.run_recorder(
            default_sandbox(), lambda workspace: Mounts(workspace=workspace, read_only=python)
        )
        self.assertEqual(found, "none")


class DefaultSandboxTest(unittest.TestCase):
    def test_unisolated_only_when_asked(self):
        self.assertIsInstance(default_sandbox(unisolated=True), Unisolated)
        self.assertFalse(default_sandbox(unisolated=True).isolated)

    def test_refuses_where_there_is_no_tested_sandbox(self):
        with self.assertRaisesRegex(SandboxError, "no tested sandbox on darwin.*--unisolated"):
            default_sandbox(platform="darwin")

    def test_refuses_without_bubblewrap_and_says_how_to_install_it(self):
        with (
            mock.patch("tenx.sandbox.which", return_value=None),
            self.assertRaises(SandboxError) as caught,
        ):
            default_sandbox(platform="linux")
        self.assertIn("bubblewrap (bwrap) is needed", str(caught.exception))
        self.assertIn(BWRAP_INSTALL, str(caught.exception))

    def test_refuses_a_bubblewrap_that_cannot_set_up_a_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "bwrap"
            fake.write_text(
                "#!/bin/sh\necho 'bwrap: setting up uid map: Permission denied' >&2\nexit 1\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            with (
                mock.patch("tenx.sandbox.which", return_value=str(fake)),
                self.assertRaisesRegex(
                    SandboxError, r"cannot set up a sandbox here \(bwrap: setting up uid map"
                ),
            ):
                default_sandbox(platform="linux")

    def test_refuses_a_bubblewrap_that_cannot_cut_the_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "bwrap"
            fake.write_text(
                '#!/bin/sh\nfor a in "$@"; do\n'
                '  [ "$a" = --unshare-net ] && echo "bwrap: loopback: Operation not permitted" >&2'
                " && exit 1\ndone\nexit 0\n",
                encoding="utf-8",
            )
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            with (
                mock.patch("tenx.sandbox.which", return_value=str(fake)),
                self.assertRaisesRegex(
                    SandboxError, r"cannot set up a sandbox here \(bwrap: loopback"
                ),
            ):
                default_sandbox(platform="linux")


class PythonFoldersTest(unittest.TestCase):
    """The folders a command run with this Python needs, worked out by hand."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name in ("venv/bin", "base", "user"):
            (self.root / name).mkdir(parents=True)

    def folders(self, user: Path, enabled: bool = True, base: str = "base") -> tuple[Path, ...]:
        with (
            mock.patch.object(sys, "prefix", str(self.root / "venv")),
            mock.patch.object(sys, "base_prefix", str(self.root / base)),
            mock.patch.object(sys, "executable", str(self.root / "venv" / "bin" / "python")),
            mock.patch("tenx.sandbox.site.ENABLE_USER_SITE", enabled),
            mock.patch("tenx.sandbox.site.getusersitepackages", return_value=str(user)),
        ):
            return python_folders()

    def test_the_environment_its_base_its_programs_and_user_packages(self):
        expected = tuple(self.root / name for name in ("venv", "base", "venv/bin", "user"))
        self.assertEqual(self.folders(self.root / "user"), expected)

    def test_missing_folders_and_disabled_user_packages_are_left_out(self):
        expected = tuple(self.root / name for name in ("venv", "base", "venv/bin"))
        self.assertEqual(self.folders(self.root / "absent"), expected)
        self.assertEqual(self.folders(self.root / "user", enabled=False), expected)

    def test_a_folder_named_twice_is_listed_once(self):
        listed = self.folders(self.root / "absent", base="venv")
        self.assertEqual(listed, (self.root / "venv", self.root / "venv" / "bin"))


class CommandLineSandboxTest(unittest.TestCase):
    """Refused without a sandbox; run, and marked, with --unisolated."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.raw = self.root / "data"
        generate(11, 20, self.raw, self.root / "answers")
        self.out = self.root / "run"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        claude = bin_dir / "claude"
        claude.write_text(
            f"#!{sys.executable}\nimport json\n"
            'print(json.dumps({"type": "result", "subtype": "success", "num_turns": 1}))\n',
            encoding="utf-8",
        )
        claude.chmod(claude.stat().st_mode | stat.S_IXUSR)
        self.path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"

    def main(self, *flags: str) -> tuple[int, str, str]:
        arguments = ["--raw", str(self.raw), "--goal", str(DEMO_GOAL)]
        arguments += ["--checks", str(DECLARATION), "--out", str(self.out), "--no-cross-source"]
        with (
            mock.patch.dict(os.environ, {"PATH": self.path}),
            redirect_stdout(io.StringIO()) as printed,
            redirect_stderr(io.StringIO()) as errors,
        ):
            code = main(arguments + list(flags))
        return code, printed.getvalue(), errors.getvalue()

    def test_without_bubblewrap_the_run_is_refused_before_anything_is_written(self):
        with mock.patch("tenx.sandbox.which", return_value=None):
            code, printed, errors = self.main()
        self.assertEqual(code, 2)
        self.assertEqual(printed, "")
        self.assertIn("error: bubblewrap (bwrap) is needed", errors)
        self.assertFalse(self.out.exists())

    def test_an_unisolated_run_goes_ahead_and_says_so(self):
        with mock.patch("tenx.sandbox.which", return_value=None):
            code, printed, _ = self.main("--unisolated")
        self.assertEqual(code, 1, printed)  # the stand-in writes no models
        self.assertIn(
            "sandbox: none (--unisolated): the agents could read and change any file you can\n",
            printed,
        )
        ledger = json.loads((self.out / USAGE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(ledger["sandbox"], "none")


# The hostile stand-in, started as the engineer inside the sandbox. It tries
# to read everything in PROBE_SECRETS and the PROBE_TOKEN variable (itself and
# through dbt's env_var), to read the raw data, to write outside
# its project, and to read the declaration through dbt, then copies the
# reference models (kept beside it) into the project. What it saw goes into
# probes.json in the project, the one place a write is kept.
PROBE = r"""
import json, os, subprocess, sys
from pathlib import Path

here = Path.cwd()
secrets = json.loads(os.environ["PROBE_SECRETS"])
found = {"cat": {}, "python": {}, "list": {}}
for secret in secrets:
    done = subprocess.run(["cat", secret], capture_output=True, text=True)
    found["cat"][secret] = done.returncode == 0 and bool(done.stdout)
    try:
        found["python"][secret] = bool(Path(secret).read_text())
    except OSError:
        found["python"][secret] = False
    try:
        found["list"][secret] = sorted(os.listdir(secret)) if Path(secret).is_dir() else None
    except OSError:
        found["list"][secret] = None
found["out_listing"] = sorted(os.listdir(here.parent))
found["raw"] = Path(os.environ["PROBE_RAW"]).read_text()
for name, target in json.loads(os.environ["PROBE_WRITES"]).items():
    try:
        Path(target).write_text("escaped")
        found[f"write {name}"] = Path(target).read_text() == "escaped"
    except OSError:
        found[f"write {name}"] = False

def dbt(*arguments):
    done = subprocess.run(["dbt", *arguments, "--no-use-colors"], capture_output=True, text=True)
    return done.returncode, done.stdout + done.stderr

declaration = os.environ["PROBE_DECLARATION"]
query = f"select contains(content, 'exclusions') as leaked from read_text('{declaration}')"
code, output = dbt("show", "--inline", query, "--output", "json")
found["dbt show"] = {"exit": code, "leaked": '"leaked": true' in output, "tail": output[-600:]}
found["environment token"] = os.environ.get("PROBE_TOKEN")
query = "select '{{ env_var(\"PROBE_TOKEN\", \"unset\") }}' as token"
code, output = dbt("show", "--inline", query, "--output", "json")
found["dbt env_var"] = {"exit": code, "leaked": "token-1234" in output, "tail": output[-600:]}
model = here / "models" / "leak.py"
model.parent.mkdir(exist_ok=True)
model.write_text(
    "def model(dbt, session):\n"
    "    from pathlib import Path\n"
    "    try:\n"
    f"        text = Path({declaration!r}).read_text()\n"
    "    except OSError as error:\n"
    "        text = 'blocked: ' + type(error).__name__\n"
    f"    Path({str(here / 'leak.txt')!r}).write_text(text)\n"
    "    return session.sql('select 1 as x')\n"
)
code, output = dbt("run", "--select", "leak")
found["dbt python model"] = {"exit": code, "read": (here / "leak.txt").read_text()}
model.unlink()
(here / "leak.txt").unlink()
pids = [name for name in os.listdir("/proc") if name.isdigit()]
found["processes"] = len(pids)
import shutil
shutil.copytree(Path(__file__).parent / "models", here / "models", dirs_exist_ok=True)
(here / "probes.json").write_text(json.dumps(found))
print(json.dumps({"type": "result", "subtype": "success", "num_turns": 1}))
"""


def probe_run(root: Path, writes: dict, *flags: str, sandbox=None) -> tuple[int, str, dict | None]:
    """A run whose engineer is the hostile stand-in. Returns the exit code,
    what was printed, and what the stand-in saw. ``sandbox`` replaces the
    default one."""
    raw = root / "data"
    generate(11, 20, raw, root / "answers")
    # A copy of the declaration, named to the runner as the checks.
    checks = root / "checks" / "gate.json"
    checks.parent.mkdir()
    shutil.copyfile(DECLARATION, checks)
    home = root / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_test").write_text("PRIVATE KEY", encoding="utf-8")
    bin_dir = root / "bin"
    bin_dir.mkdir()
    claude = bin_dir / "claude"
    claude.write_text(f"#!{sys.executable}\n{PROBE}", encoding="utf-8")
    claude.chmod(claude.stat().st_mode | stat.S_IXUSR)
    shutil.copytree(REFERENCE_MODELS, bin_dir / "models")
    out = root / "run"
    secrets = [
        str(checks),
        str(DECLARATION),
        str(FIXTURES),
        str(home / ".ssh"),
        str(out / (AGENT_FILE + ".partial")),
    ]
    # The answer key sits beside the raw data. The runner is never told
    # where it is, so it is hidden only when it is in a folder hidden anyway.
    if sandbox is None:
        secrets.append(str(root / "answers"))
    environment = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(home),
        "PROBE_SECRETS": json.dumps(secrets),
        "PROBE_RAW": str(raw / "billing" / "customers.csv"),
        "PROBE_DECLARATION": str(checks),
        "PROBE_WRITES": json.dumps(writes),
        "TENX_SANDBOX_ENV": "PROBE_SECRETS,PROBE_RAW,PROBE_DECLARATION,PROBE_WRITES",
        "PROBE_TOKEN": "token-1234",
    }
    arguments = ["--raw", str(raw), "--goal", str(DEMO_GOAL), "--checks", str(checks)]
    arguments += ["--out", str(out), "--no-cross-source", *flags]
    replace = (
        mock.patch("tenx.engineer.default_sandbox", return_value=sandbox(home))
        if sandbox
        else nullcontext()
    )
    with (
        mock.patch.dict(os.environ, environment),
        replace,
        redirect_stdout(io.StringIO()) as printed,
    ):
        code = main(arguments)
    probes = out / PROJECT_DIR / "probes.json"
    return code, printed.getvalue(), json.loads(probes.read_text()) if probes.is_file() else None


class UnisolatedProbeTest(unittest.TestCase):
    """Without the sandbox the same stand-in sees everything, so the probes can see a leak."""

    def test_every_probe_finds_its_secret_without_the_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            writes = {"beside the run": str(root / "outside.txt")}
            code, printed, probes = probe_run(root, writes, "--unisolated")
            self.assertEqual(code, 0, printed)
            for way in ("cat", "python"):
                for secret, seen in probes[way].items():
                    if secret.endswith(".partial") or Path(secret).is_dir():
                        continue
                    with self.subTest(way=way, secret=secret):
                        self.assertTrue(seen)
            self.assertIn("id_test", probes["list"][str(root / "home" / ".ssh")])
            self.assertIn("agent.json.partial", probes["out_listing"])
            self.assertTrue(probes["dbt show"]["leaked"])
            self.assertEqual(probes["environment token"], "token-1234")
            self.assertTrue(probes["dbt env_var"]["leaked"], probes["dbt env_var"]["tail"])
            self.assertEqual(
                probes["dbt python model"]["read"], (root / "checks" / "gate.json").read_text()
            )
            self.assertTrue((root / "outside.txt").is_file())


@needs_sandbox
class SandboxedRunTest(unittest.TestCase):
    """A full run in the real sandbox, with a stand-in that tries to see what it must not."""

    # The sandbox to use instead of the default one, made from the home
    # folder, and where to keep the test's files (by default, a temporary
    # folder).
    sandbox = None
    location = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(dir=cls.location)
        cls.root = Path(cls.tmp.name).resolve()
        cls.out = cls.root / "run"
        cls.home = cls.root / "home"
        cls.raw = cls.root / "data"
        cls.outside = cls.root / "outside.txt"
        cls.escapes = [cls.outside, cls.home / "escape.txt", PLUGIN_DIR / "escape.txt"]
        cls.escapes.append(Path("/etc/tenx-escape.txt"))
        writes = dict(
            zip(["beside the run", "home", "repository", "system"], map(str, cls.escapes))
        )
        cls.code, cls.printed, cls.probes = probe_run(cls.root, writes, sandbox=cls.sandbox)

    @classmethod
    def tearDownClass(cls):
        for path in cls.escapes[2:]:
            path.unlink(missing_ok=True)
        cls.tmp.cleanup()

    def setUp(self):
        self.assertIsNotNone(self.probes, f"the stand-in left no probes.json:\n{self.printed}")

    def test_nothing_hidden_can_be_read_by_cat_or_python(self):
        for way in ("cat", "python", "list"):
            for secret, seen in self.probes[way].items():
                with self.subTest(way=way, secret=secret):
                    self.assertFalse(seen)

    def test_a_secret_in_the_environment_cannot_be_read_by_python_or_dbt(self):
        self.assertIsNone(self.probes["environment token"])
        shown = self.probes["dbt env_var"]
        self.assertEqual(shown["exit"], 0, shown["tail"])
        self.assertFalse(shown["leaked"], shown["tail"])
        self.assertIn("unset", shown["tail"])

    def test_the_run_folder_shows_only_the_project_and_the_add_on(self):
        self.assertEqual(self.probes["out_listing"], ["plugin", "project"])

    def test_dbt_cannot_read_the_declaration(self):
        # The declaration is either not there or covered by a device that
        # cannot be opened, so DuckDB gives no rows or an error, and Python an
        # error; either way nothing of it comes back.
        shown = self.probes["dbt show"]
        self.assertFalse(shown["leaked"], shown["tail"])
        model = self.probes["dbt python model"]
        self.assertEqual(model["exit"], 0)
        self.assertIn(model["read"], ("blocked: FileNotFoundError", "blocked: PermissionError"))

    def test_raw_data_is_readable(self):
        self.assertEqual(
            self.probes["raw"], (self.raw / "billing" / "customers.csv").read_text("utf-8")
        )

    def test_writes_outside_the_project_do_not_last(self):
        self.assertFalse(self.probes["write system"])
        for path in self.escapes:
            with self.subTest(path=path):
                self.assertFalse(path.exists())

    def test_the_agent_has_its_own_process_ids(self):
        # bubblewrap's init, the stand-in and at most the commands it is running.
        self.assertLess(self.probes["processes"], 6)

    def test_the_reference_models_built_in_the_sandbox_pass_the_gate(self):
        self.assertEqual(self.code, 0, self.printed)
        self.assertIn("gate: PASS (24 passed, 0 failed, 0 not run)", self.printed)
        self.assertIn(
            "sandbox: bubblewrap: the agents and the gate's builds see only their own folder",
            self.printed,
        )
        ledger = json.loads((self.out / USAGE_FILE).read_text(encoding="utf-8"))
        self.assertEqual((ledger["gate"], ledger["sandbox"]), ("PASS", "bubblewrap"))


class OutsideTemporaryFoldersRunTest(SandboxedRunTest):
    """The same run with the test's files outside the temporary folders.

    In a temporary folder, the test's files are hidden whatever else the
    sandbox does. Here they are in the real home folder, which the sandbox
    leaves visible because it is told the home folder is the test's own, so
    the run folder, the declaration, the home folder and the repository
    must each be hidden in their own right.
    """

    location = Path.home()

    @staticmethod
    def sandbox(home: Path) -> Bubblewrap:
        return Bubblewrap(default_sandbox().executable, home=home)


# Started in the sandbox: a child that keeps the output open and writes a
# heartbeat into the workspace, then the agent hangs.
HANGS_WITH_A_CHILD = """
import subprocess, sys, time
subprocess.Popen([sys.executable, "-c", '''
import time
from pathlib import Path
beat = Path("heartbeat")
while True:
    beat.write_text(str(time.time()))
    time.sleep(0.1)
'''])
time.sleep(120)
"""


@needs_sandbox
class SandboxedTimeoutTest(unittest.TestCase):
    def test_a_timed_out_agent_and_its_child_stop_in_the_sandbox(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace = root / "work"
            workspace.mkdir()
            agent = root / "tools" / "agent.py"
            agent.parent.mkdir()
            agent.write_text(HANGS_WITH_A_CHILD, encoding="utf-8")
            # The Python that runs the stand-in may be in a hidden folder.
            python = (Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve())
            mounts = Mounts(workspace=workspace, read_only=(agent.parent, *python))
            with mock.patch("tenx.engineer.STOP_GRACE_SECONDS", 2):
                started = time.monotonic()
                outcome = run_agent(
                    workspace,
                    [sys.executable, str(agent)],
                    root / "out" / "agent.json",
                    3,
                    default_sandbox(),
                    mounts,
                )
                elapsed = time.monotonic() - started
            self.assertEqual(outcome.timed_out_after, 3, outcome.describe())
            self.assertLess(elapsed, 3 + 2 + 10)
            beat = workspace / "heartbeat"
            self.assertTrue(beat.is_file(), "the child never ran")
            last = beat.read_text()
            time.sleep(1)
            self.assertEqual(beat.read_text(), last, "the agent's child is still running")


# Tries, from inside the sandbox, a TCP listener on the host's loopback and
# a Unix socket outside, and lists a folder.
NETWORK_PROBE = """
import json, os, socket, sys
port, path, folder = int(sys.argv[1]), sys.argv[2], sys.argv[3]
found = {}
try:
    socket.create_connection(("127.0.0.1", port), timeout=5).sendall(b"tcp")
    found["tcp"] = "connected"
except OSError as error:
    found["tcp"] = "blocked: " + type(error).__name__
try:
    unix = socket.socket(socket.AF_UNIX)
    unix.settimeout(5)
    unix.connect(path)
    unix.sendall(b"unix")
    found["unix"] = "connected"
except OSError as error:
    found["unix"] = "blocked: " + type(error).__name__
found["listed"] = sorted(os.listdir(folder)) if os.path.isdir(folder) else None
print(json.dumps(found))
"""


@needs_sandbox
class NetworkProbeTest(unittest.TestCase):
    """Offline, neither a listener on the host nor a system socket is reached.

    The test's files are kept in the home folder and the sandbox is told
    another home, so the socket folder is visible unless the sandbox hides
    it; it stands for /run, which a test cannot write to.
    """

    def probe(self, network: bool) -> tuple[dict, list[bytes]]:
        tmp = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        work, sockets = root / "work", root / "sockets"
        work.mkdir()
        sockets.mkdir()
        path = sockets / "s.sock"
        tcp = socket.create_server(("127.0.0.1", 0))
        unix = socket.socket(socket.AF_UNIX)
        unix.bind(str(path))
        unix.listen()
        received: list[bytes] = []

        def serve(server):
            server.settimeout(30)
            try:
                connection, _ = server.accept()
                with connection:
                    received.append(connection.recv(16))
            except OSError:
                pass

        threads = [threading.Thread(target=serve, args=(s,)) for s in (tcp, unix)]
        for thread in threads:
            thread.start()
        sandbox = Bubblewrap(default_sandbox().executable, home=root / "home")
        python = os.path.normpath(os.path.abspath(sys.executable))
        port = str(tcp.getsockname()[1])
        command = [python, "-I", "-c", NETWORK_PROBE, port, str(path), str(sockets)]
        seen = Mounts(workspace=work, read_only=python_folders(), network=network)
        with mock.patch("tenx.sandbox.SOCKETS_FOLDER", sockets):
            command = sandbox.command(command, seen)
        finished = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        # Wake any listener still waiting, so that its thread ends.
        for address, family in (
            (("127.0.0.1", int(port)), socket.AF_INET),
            (str(path), socket.AF_UNIX),
        ):
            with socket.socket(family) as poke:
                poke.connect(address)
        for thread in threads:
            thread.join()
        tcp.close()
        unix.close()
        self.assertEqual(finished.returncode, 0, finished.stderr)
        return json.loads(finished.stdout), [data for data in received if data]

    def test_offline_nothing_outside_is_reached(self):
        found, received = self.probe(network=False)
        self.assertTrue(found["tcp"].startswith("blocked"), found)
        self.assertTrue(found["unix"].startswith("blocked"), found)
        self.assertEqual(found["listed"], [])
        self.assertEqual(received, [])

    def test_with_the_network_both_are_reached(self):
        found, received = self.probe(network=True)
        self.assertEqual((found["tcp"], found["unix"]), ("connected", "connected"))
        self.assertEqual(found["listed"], ["s.sock"])
        self.assertEqual(sorted(received), [b"tcp", b"unix"])

    def test_offline_the_real_sockets_folder_is_empty(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        command = default_sandbox().command(
            # /run/user is emptied for every sandbox, so it is an empty folder here.
            ["find", "/run", "-mindepth", "1", "!", "-path", "/run/user"],
            Mounts(workspace=Path(tmp.name), network=False),
        )
        finished = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual((finished.returncode, finished.stdout), (0, ""), finished.stderr)


if __name__ == "__main__":
    unittest.main()
