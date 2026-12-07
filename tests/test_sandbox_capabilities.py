"""Leaving sandboxed commands no capabilities, which matters when run as root."""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_sandbox_userns import USERNS_HELP, fake_bwrap

from tenx.sandbox import (
    CAPABILITY_CHECK,
    CAPABILITY_HINT,
    Bubblewrap,
    Mounts,
    SandboxError,
    check,
    default_sandbox,
)


def options(arguments: list[str]) -> list[str]:
    return arguments[1 : arguments.index("--")]


class CommandTest(unittest.TestCase):
    def arguments(self, sandbox: Bubblewrap, network: bool) -> list[str]:
        with tempfile.TemporaryDirectory() as work:
            return sandbox.command(["true"], Mounts(workspace=Path(work), network=network))

    def test_every_command_drops_every_capability_once(self):
        home = Path(tempfile.gettempdir())
        sandboxes = {
            "plain": Bubblewrap("bwrap", home=home),
            "launched": Bubblewrap("bwrap", home=home, unix_socket_filter=b"\x06" + b"\0" * 7),
            "no namespaces": Bubblewrap("bwrap", home=home, disable_userns=True),
        }
        for name, sandbox in sandboxes.items():
            for network in (True, False):
                with self.subTest(name, network=network):
                    found = options(self.arguments(sandbox, network))
                    self.assertEqual(found.count("--cap-drop"), 1)
                    self.assertEqual(found[found.index("--cap-drop") + 1], "ALL")
                    self.assertNotIn("--cap-add", found)

    def test_only_a_test_can_leave_them(self):
        sandbox = Bubblewrap("bwrap", home=Path(tempfile.gettempdir()), drop_capabilities=False)
        self.assertNotIn("--cap-drop", self.arguments(sandbox, False))

    def test_the_default_sandbox_drops_them(self):
        program = fake_bwrap(self, USERNS_HELP)
        for root in (True, False):
            with (
                self.subTest(root=root),
                mock.patch("tenx.sandbox.which", return_value=program),
                mock.patch("tenx.sandbox.landlock_abi", return_value=0),
                mock.patch("tenx.sandbox.os.geteuid", return_value=0 if root else 1000),
            ):
                self.assertTrue(default_sandbox(platform="linux").drop_capabilities)


STATUS = "Name:\tsh\nCapInh:\t0000000000000000\nCapPrm:\t{prm}\nCapEff:\t{eff}\nCapBnd:\t{prm}\n"


class CapabilityCheckTest(unittest.TestCase):
    """The start-up check's script, on status text written by hand."""

    def run_check(self, status: str) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "status"
            path.write_text(status, encoding="utf-8")
            script = CAPABILITY_CHECK.replace("/proc/self/status", str(path))
            self.assertNotEqual(script, CAPABILITY_CHECK)
            done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)
        return done.returncode, done.stdout.strip()

    def test_no_capabilities_passes(self):
        zero = "0" * 16
        self.assertEqual(self.run_check(STATUS.format(prm=zero, eff=zero)), (0, ""))

    def test_any_capability_left_fails_and_says_which(self):
        for eff in ("000001fffeffffff", "0000000000200000", "8000000000000000"):
            with self.subTest(eff):
                self.assertEqual(
                    self.run_check(STATUS.format(prm=eff, eff=eff)),
                    (1, f"commands in it keep capabilities (CapEff {eff})"),
                )

    def test_a_status_without_the_line_or_its_value_fails(self):
        self.assertEqual(
            self.run_check("Name:\tsh\nCapPrm:\t0\n"),
            (1, "commands in it keep capabilities (no CapEff line)"),
        )
        self.assertEqual(
            self.run_check("CapEff:\n"), (1, "commands in it keep capabilities (CapEff )")
        )

    def test_this_process_as_it_is(self):
        # Worked out apart from the script: outside a sandbox root has
        # capabilities and an ordinary user none.
        with open("/proc/self/status", encoding="utf-8") as status:
            eff = next(line.split()[1] for line in status if line.startswith("CapEff:"))
        done = subprocess.run(
            ["sh", "-c", CAPABILITY_CHECK], capture_output=True, text=True, check=False
        )
        self.assertEqual(done.returncode, 0 if int(eff, 16) == 0 else 1)


class StartUpCheckTest(unittest.TestCase):
    def setUp(self):
        self.sandbox = Bubblewrap(
            "bwrap", home=Path(tempfile.gettempdir()), unix_socket_filter=b"\x06" + b"\0" * 7
        )

    def test_every_probe_runs_the_check(self):
        with mock.patch(
            "tenx.sandbox.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, ""),
        ) as run:
            check(self.sandbox)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(len(commands), 2)
        for command in commands:
            self.assertIn("--cap-drop", command)
            self.assertEqual(command[-3:], ["sh", "-c", CAPABILITY_CHECK])

    def test_capabilities_left_refuse_the_sandbox_with_the_reason(self):
        left = "commands in it keep capabilities (CapEff 000001fffeffffff)"
        with (
            mock.patch(
                "tenx.sandbox.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, f"{left}\n"),
            ),
            self.assertRaises(SandboxError) as refused,
        ):
            check(self.sandbox)
        self.assertEqual(
            str(refused.exception),
            f"bubblewrap is installed but cannot set up a sandbox here ({left}). {CAPABILITY_HINT}",
        )


if __name__ == "__main__":
    unittest.main()
