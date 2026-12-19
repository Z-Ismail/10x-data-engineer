"""The suite runs on the machine it was meant to, and the sandbox's filter exists there.

The tests that install the filter in real processes skip on a machine that
has none, so a run on an unexpected machine would pass without testing it.
Setting ``TENX_REQUIRE_MACHINE`` (as CI does for each leg) makes this module
fail instead: the machine must be the one named, and must have a filter.
"""

import os
import platform
import unittest

from tenx.seccomp import unix_socket_filter

REQUIRE = "TENX_REQUIRE_MACHINE"


def problems(required: str, machine: str) -> list[str]:
    """Why a run on ``machine`` does not test what ``required`` asks for; empty if it does."""
    found = []
    if machine.lower() != required.lower():
        found.append(f"the tests ran on {machine}, not {required}")
    if unix_socket_filter(machine) is None:
        found.append(f"the sandbox has no Unix socket filter for {machine}")
    return found


class ProblemsTest(unittest.TestCase):
    def test_the_named_machine_with_a_filter_is_fine(self):
        self.assertEqual(problems("x86_64", "x86_64"), [])
        self.assertEqual(problems("aarch64", "aarch64"), [])
        self.assertEqual(problems("AARCH64", "aarch64"), [])

    def test_another_machine_is_named(self):
        self.assertEqual(problems("aarch64", "x86_64"), ["the tests ran on x86_64, not aarch64"])

    def test_a_machine_without_a_filter_is_named(self):
        self.assertEqual(
            problems("riscv64", "riscv64"),
            ["the sandbox has no Unix socket filter for riscv64"],
        )
        self.assertEqual(
            problems("aarch64", "riscv64"),
            [
                "the tests ran on riscv64, not aarch64",
                "the sandbox has no Unix socket filter for riscv64",
            ],
        )


class MachineTest(unittest.TestCase):
    def test_the_suite_runs_on_the_machine_asked_for(self):
        required = os.environ.get(REQUIRE)
        if not required:
            self.skipTest(f"{REQUIRE} is not set")
        self.assertEqual(problems(required, platform.machine()), [])


if __name__ == "__main__":
    unittest.main()
