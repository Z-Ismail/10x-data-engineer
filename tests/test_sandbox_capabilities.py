"""Leaving sandboxed commands no capabilities, which matters when run as root."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_sandbox_userns import USERNS_HELP, fake_bwrap

from tenx.sandbox import Bubblewrap, Mounts, default_sandbox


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


if __name__ == "__main__":
    unittest.main()
