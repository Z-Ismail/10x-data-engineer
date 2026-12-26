"""The suite runs on the machine and with the bubblewrap it was meant to.

The tests that install the filter in real processes skip on a machine that
has none, so a run on an unexpected machine would pass without testing it.
Setting ``TENX_REQUIRE_MACHINE`` (as CI does for each leg) makes this module
fail instead: the machine must be the one named, and must have a filter.
Likewise ``TENX_REQUIRE_BWRAP`` (``plain`` or ``setuid``): the bubblewrap
the sandbox uses must be installed that way, so a leg meant to test a
setuid one cannot pass on an ordinary one. And ``TENX_REQUIRE_PYTHON``
(``3.14``, say): the tests must run on that minor version of Python, so a
leg meant to test one cannot pass on another.
"""

import os
import platform
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from shutil import which

from tenx.seccomp import unix_socket_filter

REQUIRE = "TENX_REQUIRE_MACHINE"
REQUIRE_BWRAP = "TENX_REQUIRE_BWRAP"
REQUIRE_PYTHON = "TENX_REQUIRE_PYTHON"


def problems(required: str, machine: str) -> list[str]:
    """Why a run on ``machine`` does not test what ``required`` asks for; empty if it does."""
    found = []
    if machine.lower() != required.lower():
        found.append(f"the tests ran on {machine}, not {required}")
    if unix_socket_filter(machine) is None:
        found.append(f"the sandbox has no Unix socket filter for {machine}")
    return found


def bwrap_problems(required: str, executable: str | None) -> list[str]:
    """Why ``executable`` is not the bubblewrap ``required`` asks for; empty if it is."""
    if required not in ("plain", "setuid"):
        return [f"{REQUIRE_BWRAP} is {required!r}, not plain or setuid"]
    if executable is None:
        return ["no bubblewrap (bwrap) was found"]
    setuid = bool(os.stat(executable).st_mode & stat.S_ISUID)
    if setuid != (required == "setuid"):
        return [f"bubblewrap at {executable} is {'' if setuid else 'not '}setuid"]
    return []


def python_problems(required: str, version: tuple[int, ...]) -> list[str]:
    """Why Python ``version`` is not the minor version ``required`` names; empty if it is."""
    parts = required.split(".")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return [f"{REQUIRE_PYTHON} is {required!r}, not a version such as 3.14"]
    running = f"{version[0]}.{version[1]}"
    if tuple(int(part) for part in parts) != tuple(version[:2]):
        return [f"the tests ran on Python {running}, not {required}"]
    return []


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


class BwrapProblemsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bwrap = Path(tmp.name) / "bwrap"
        self.bwrap.write_text("", encoding="utf-8")
        self.bwrap.chmod(0o755)

    def test_an_ordinary_bubblewrap_is_plain(self):
        self.assertEqual(bwrap_problems("plain", str(self.bwrap)), [])
        self.assertEqual(
            bwrap_problems("setuid", str(self.bwrap)), [f"bubblewrap at {self.bwrap} is not setuid"]
        )

    def test_a_setuid_bubblewrap_is_setuid(self):
        self.bwrap.chmod(0o4755)
        self.assertEqual(bwrap_problems("setuid", str(self.bwrap)), [])
        self.assertEqual(
            bwrap_problems("plain", str(self.bwrap)), [f"bubblewrap at {self.bwrap} is setuid"]
        )

    def test_a_missing_bubblewrap_or_another_word_is_named(self):
        self.assertEqual(bwrap_problems("setuid", None), ["no bubblewrap (bwrap) was found"])
        self.assertEqual(
            bwrap_problems("suid", str(self.bwrap)),
            [f"{REQUIRE_BWRAP} is 'suid', not plain or setuid"],
        )


class PythonProblemsTest(unittest.TestCase):
    def test_the_named_minor_version_is_fine(self):
        self.assertEqual(python_problems("3.14", (3, 14, 2, "final", 0)), [])
        self.assertEqual(python_problems("3.11", (3, 11, 15)), [])

    def test_another_minor_version_is_named(self):
        self.assertEqual(
            python_problems("3.14", (3, 12, 3)), ["the tests ran on Python 3.12, not 3.14"]
        )
        self.assertEqual(
            python_problems("3.1", (3, 11, 0)), ["the tests ran on Python 3.11, not 3.1"]
        )

    def test_a_value_that_is_not_a_minor_version_is_named(self):
        for value in ("3", "3.14.2", "3.x", "", "py3.14"):
            with self.subTest(value=value):
                self.assertEqual(
                    python_problems(value, (3, 14, 2)),
                    [f"{REQUIRE_PYTHON} is {value!r}, not a version such as 3.14"],
                )


class MachineTest(unittest.TestCase):
    def test_the_suite_runs_on_the_machine_asked_for(self):
        required = os.environ.get(REQUIRE)
        if not required:
            self.skipTest(f"{REQUIRE} is not set")
        self.assertEqual(problems(required, platform.machine()), [])

    def test_the_suite_runs_with_the_bubblewrap_asked_for(self):
        required = os.environ.get(REQUIRE_BWRAP)
        if not required:
            self.skipTest(f"{REQUIRE_BWRAP} is not set")
        self.assertEqual(bwrap_problems(required, which("bwrap")), [])

    def test_the_suite_runs_on_the_python_asked_for(self):
        required = os.environ.get(REQUIRE_PYTHON)
        if not required:
            self.skipTest(f"{REQUIRE_PYTHON} is not set")
        self.assertEqual(python_problems(required, sys.version_info), [])


if __name__ == "__main__":
    unittest.main()
