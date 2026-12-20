"""Keeping everything in the sandbox from making user namespaces of its own."""

import json
import os
import platform
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from test_gate_sandbox import needs_sandbox

from tenx.sandbox import (
    Bubblewrap,
    Mounts,
    SandboxError,
    default_sandbox,
    disables_userns,
    python_folders,
)
from tenx.seccomp import unix_socket_filter

USERNS_HELP = (
    "    --disable-userns             Disable further use of user namespaces inside sandbox"
)
OTHER_HELP = "    --unshare-user               Create new user namespace"
# Stands in for bubblewrap: answers --help, and otherwise exits as asked.
FAKE_BWRAP = """#!/bin/sh
if [ "$1" = --help ]; then
  printf '%s\\n' {help}
  exit 0
fi
{run}
"""
REFUSES_USERNS = (
    'for a in "$@"; do [ "$a" = --disable-userns ] && '
    'echo "bwrap: No permission to disable user namespaces" >&2 && exit 1; done\nexit 0'
)


def fake_bwrap(case: unittest.TestCase, help_text: str, run: str = "exit 0", setuid=False):
    tmp = tempfile.TemporaryDirectory()
    case.addCleanup(tmp.cleanup)
    program = Path(tmp.name) / "bwrap"
    program.write_text(
        FAKE_BWRAP.format(help=" ".join(map(shlex.quote, help_text.split("\n"))), run=run),
        encoding="utf-8",
    )
    program.chmod(program.stat().st_mode | stat.S_IXUSR | (stat.S_ISUID if setuid else 0))
    if setuid and not program.stat().st_mode & stat.S_ISUID:
        case.skipTest("this file system does not keep the setuid bit")
    return str(program)


class DisablesUsernsTest(unittest.TestCase):
    def test_a_bubblewrap_that_lists_it(self):
        self.assertTrue(disables_userns(fake_bwrap(self, f"{OTHER_HELP}\n{USERNS_HELP}")))

    def test_an_older_bubblewrap_without_it(self):
        self.assertFalse(disables_userns(fake_bwrap(self, OTHER_HELP)))

    def test_named_only_inside_another_line_does_not_count(self):
        text = "    --assert-userns-disabled  see --disable-userns\n    --disable-usernsx  other"
        self.assertFalse(disables_userns(fake_bwrap(self, text)))

    def test_a_setuid_bubblewrap_counts_as_without_it(self):
        self.assertFalse(disables_userns(fake_bwrap(self, USERNS_HELP, setuid=True)))

    def test_a_missing_program(self):
        self.assertFalse(disables_userns("/nonexistent/bwrap"))

    @unittest.skipUnless(os.path.exists("/usr/bin/bwrap"), "needs bubblewrap")
    def test_the_installed_bubblewrap_matches_its_version(self):
        version = subprocess.run(
            ["/usr/bin/bwrap", "--version"], capture_output=True, text=True, check=False
        ).stdout.split()[-1]
        numbers = tuple(int(part) for part in version.split(".")[:2])
        setuid = bool(os.stat("/usr/bin/bwrap").st_mode & stat.S_ISUID)
        self.assertEqual(disables_userns("/usr/bin/bwrap"), numbers >= (0, 8) and not setuid)


class CommandTest(unittest.TestCase):
    def arguments(self, sandbox: Bubblewrap, network: bool) -> list[str]:
        with tempfile.TemporaryDirectory() as work:
            return sandbox.command(["true"], Mounts(workspace=Path(work), network=network))

    def test_every_command_carries_it_before_any_mount(self):
        sandbox = Bubblewrap("bwrap", home=Path(tempfile.gettempdir()), disable_userns=True)
        for network in (True, False):
            arguments = self.arguments(sandbox, network)
            self.assertEqual(
                arguments[:4], ["bwrap", "--unshare-user", "--disable-userns", "--ro-bind"]
            )
            self.assertEqual(arguments.count("--disable-userns"), 1)

    def test_off_by_default(self):
        arguments = self.arguments(Bubblewrap("bwrap", home=Path(tempfile.gettempdir())), False)
        self.assertNotIn("--disable-userns", arguments)
        self.assertNotIn("--unshare-user", arguments)


class DefaultSandboxTest(unittest.TestCase):
    def sandbox(self, help_text: str, run: str = "exit 0", root: bool = False):
        program = fake_bwrap(self, help_text, run)
        with (
            mock.patch("tenx.sandbox.which", return_value=program),
            mock.patch("tenx.sandbox.landlock_abi", return_value=0),
            mock.patch("tenx.sandbox.seccomp.unix_socket_filter", return_value=None),
            mock.patch("tenx.sandbox.os.geteuid", return_value=0 if root else 1000),
        ):
            return default_sandbox(platform="linux")

    def test_on_where_bubblewrap_can(self):
        sandbox = self.sandbox(USERNS_HELP)
        self.assertTrue(sandbox.disable_userns)
        self.assertTrue(sandbox.describe().endswith("; they cannot make namespaces of their own"))

    def test_off_on_an_older_bubblewrap_and_the_report_says_so(self):
        sandbox = self.sandbox(OTHER_HELP)
        self.assertFalse(sandbox.disable_userns)
        self.assertTrue(
            sandbox.describe().endswith(
                "; they are not kept from making namespaces of their own (needs the seccomp "
                "filter, on x86_64 or aarch64, or bubblewrap 0.8.0 or later, not setuid, "
                "not run as root)"
            )
        )

    def test_off_for_root(self):
        self.assertFalse(self.sandbox(USERNS_HELP, root=True).disable_userns)

    def test_the_filter_alone_keeps_them_from_namespaces_in_the_report(self):
        sandbox = Bubblewrap("bwrap", unix_socket_filter=b"\x06" + b"\0" * 7)
        self.assertTrue(sandbox.describe().endswith("; they cannot make namespaces of their own"))

    def test_a_bubblewrap_that_lists_it_but_fails_with_it_is_refused_at_start_up(self):
        with self.assertRaisesRegex(
            SandboxError, r"cannot set up a sandbox here \(bwrap: No permission"
        ):
            self.sandbox(USERNS_HELP, run=REFUSES_USERNS)


# Tries to make a user namespace, and a mount namespace in it, and writes
# what happened.
PROBE = """
import ctypes, json, os, sys

libc = ctypes.CDLL(None, use_errno=True)
made = libc.unshare(0x10000000 | 0x00020000)
found = {"unshare": "made" if made == 0 else os.strerror(ctypes.get_errno())}
with open(sys.argv[1], "w") as report:
    json.dump(found, report)
"""


@needs_sandbox
class RealSandboxTest(unittest.TestCase):
    def run_probe(self, disable: bool, program: bytes | None = None):
        """What the probe found, without and with the network.

        The seccomp filter, which also refuses namespaces, is given only
        when ``program`` is, so the bubblewrap option can be tested alone.
        """
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        home, work = root / "home", root / "w"
        home.mkdir()
        work.mkdir()
        sandbox = replace(
            default_sandbox(), home=home, disable_userns=disable, unix_socket_filter=program
        )
        command = [sys.executable, "-I", "-c", PROBE, str(work / "found.json")]
        for network in (False, True):
            mounts = Mounts(workspace=work, read_only=python_folders(), network=network)
            subprocess.run(sandbox.command(command, mounts), check=True, timeout=60)
            found = json.loads((work / "found.json").read_text(encoding="utf-8"))
            yield network, found

    def test_nothing_in_the_sandbox_can_make_a_user_namespace(self):
        if not disables_userns(default_sandbox().executable):
            self.skipTest("this bubblewrap cannot take the option (before 0.8.0, or setuid)")
        for network, found in self.run_probe(disable=True):
            self.assertEqual(found["unshare"], "No space left on device", network)

    def test_without_it_a_process_can(self):
        for network, found in self.run_probe(disable=False):
            self.assertEqual(found["unshare"], "made", network)

    @unittest.skipUnless(unix_socket_filter(platform.machine()), "no filter for this machine")
    def test_the_filter_alone_keeps_a_process_from_one(self):
        # As where bubblewrap cannot use the option: run as root, too old, setuid.
        program = unix_socket_filter(platform.machine())
        for network, found in self.run_probe(disable=False, program=program):
            self.assertEqual(found["unshare"], "Operation not permitted", network)


if __name__ == "__main__":
    unittest.main()
