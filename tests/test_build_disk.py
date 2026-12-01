"""Tests for the limit on what a gate build writes to disk.

A project's model can write without end: a huge table into the build's
database, or files of its own. Each build may write at most half the free
space on its work folder's disk when it starts, and no file the build or
anything it starts writes can grow past that, in the sandbox as well, so the
write fails inside the build rather than filling the computer's disk.

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import json
import os
import resource
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_counting import CountCase
from test_gate_memory import needs_sandbox
from test_spec import CONTRACT
from test_spill_limit import free_disk

from tenx import counting
from tenx.contract import ContractError
from tenx.counting import count_kept
from tenx.gate import GIB, _build, build_disk, limited
from tenx.sandbox import Mounts, Unisolated, default_sandbox

MIB = 2**20
MEMORY = 1 * GIB
CAP = 1 * MIB
# Prints the file-size limits of a process the build started.
CHILD_LIMITS = (
    "import subprocess, sys; "
    "subprocess.run([sys.executable, '-c', "
    "'import resource; print(*resource.getrlimit(resource.RLIMIT_FSIZE))'], check=True)"
)
# Writes 2 MiB to big.bin from Python, then reports how far it got.
PYTHON_WRITER = (
    "import os\n"
    "try:\n"
    "    with open('big.bin', 'wb') as out:\n"
    f"        out.write(bytes({2 * CAP}))\n"
    "except OSError as error:\n"
    "    print(error.strerror)\n"
    "print(os.path.getsize('big.bin'))\n"
)
# Exits 7 when not one byte can be written to a file.
EMPTY_WRITER = (
    "import errno, os\n"
    "try:\n"
    "    with open('big.bin', 'wb') as out:\n"
    "        out.write(b'x')\n"
    "except OSError as error:\n"
    "    full = error.errno == errno.EFBIG and os.path.getsize('big.bin') == 0\n"
    "    os._exit(7 if full else 1)\n"
)
# The same from a program that is not Python, which does not ignore the
# signal sent at the limit by itself.
SHELL_WRITER = f"head -c {2 * CAP} /dev/zero > big.bin; echo exit $?; stat -c %s big.bin"
# Tries to lift the limit from inside the build.
RAISER = (
    "import resource\n"
    "unlimited = (resource.RLIM_INFINITY, resource.RLIM_INFINITY)\n"
    "try:\n"
    "    resource.setrlimit(resource.RLIMIT_FSIZE, unlimited)\n"
    "    print('raised')\n"
    "except (ValueError, OSError) as error:\n"
    "    print('refused:', error)\n"
)


class BuildDiskTest(unittest.TestCase):
    """Half the free space on the folder's disk."""

    def test_half_the_free_space(self):
        with free_disk(100 * GIB):
            self.assertEqual(build_disk(Path(".")), 50 * GIB)

    def test_nothing_when_the_disk_is_full(self):
        with free_disk(0):
            self.assertEqual(build_disk(Path(".")), 0)

    def test_the_free_space_is_read_from_the_folder_given(self):
        with tempfile.TemporaryDirectory() as folder:
            free = shutil.disk_usage(folder).free
            self.assertLessEqual(build_disk(Path(folder)), free // 2)
            self.assertGreater(build_disk(Path(folder)), (free // 2) * 9 // 10)


class FileLimitTest(unittest.TestCase):
    """No file the build or what it starts writes grows past the limit."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def build(self, command: list[str], disk: int | None = CAP, sandbox=None):
        if sandbox is not None:
            command = sandbox.command(command, Mounts(workspace=self.root, network=False))
        return _build(command, self.root, dict(os.environ), 120, MEMORY, disk)

    def python(self, code: str, disk: int | None = CAP, sandbox=None):
        return self.build([sys.executable, "-c", code], disk, sandbox)

    def test_a_process_the_build_starts_has_the_limit(self):
        self.assertEqual(self.python(CHILD_LIMITS), (0, f"{CAP} {CAP}\n"))

    def test_a_python_write_past_it_stops_at_the_limit(self):
        self.assertEqual(self.python(PYTHON_WRITER), (0, f"File too large\n{CAP}\n"))

    def test_another_programs_write_past_it_fails_without_ending_it(self):
        code, output = self.build(["/bin/sh", "-c", SHELL_WRITER])
        self.assertEqual(code, 0, output)
        self.assertIn("File too large", output)
        self.assertTrue(output.endswith(f"exit 1\n{CAP}\n"), output)

    def test_a_write_under_it_is_untouched(self):
        code, output = self.python(PYTHON_WRITER, disk=4 * CAP)
        self.assertEqual((code, output), (0, f"{2 * CAP}\n"))

    def test_the_build_cannot_raise_it(self):
        code, output = self.python(RAISER)
        self.assertEqual(code, 0, output)
        self.assertTrue(output.startswith("refused:"), output)

    def test_a_lower_hard_limit_already_set_is_kept(self):
        lower = CAP // 2
        command = limited([sys.executable, "-c", CHILD_LIMITS], MEMORY, CAP)
        script = (
            "import os, resource, sys; "
            f"resource.setrlimit(resource.RLIMIT_FSIZE, ({lower}, {lower})); "
            f"os.execv(sys.executable, {command!r})"
        )
        self.assertEqual(self.python(script, disk=None), (0, f"{lower} {lower}\n"))

    def test_without_a_limit_the_build_keeps_the_callers(self):
        expected = " ".join(str(value) for value in resource.getrlimit(resource.RLIMIT_FSIZE))
        self.assertEqual(self.python(CHILD_LIMITS, disk=None), (0, expected + "\n"))

    def test_a_full_disk_lets_no_file_grow(self):
        # Not even what the build prints, which goes to a file too.
        self.assertEqual(self.python(EMPTY_WRITER, disk=0), (7, ""))

    @needs_sandbox
    def test_in_the_sandbox_the_limit_holds_inside(self):
        sandbox = default_sandbox()
        for name, command, expected in (
            ("limits", [sys.executable, "-c", CHILD_LIMITS], f"{CAP} {CAP}\n"),
            ("python", [sys.executable, "-c", PYTHON_WRITER], f"File too large\n{CAP}\n"),
            ("shell", ["/bin/sh", "-c", SHELL_WRITER], f"exit 1\n{CAP}\n"),
            ("raise", [sys.executable, "-c", RAISER], "refused:"),
        ):
            with self.subTest(name=name):
                code, output = self.build(command, sandbox=sandbox)
                self.assertEqual(code, 0, output)
                if expected.startswith("refused"):
                    self.assertTrue(output.startswith(expected), output)
                else:
                    self.assertTrue(output.endswith(expected), output)


# Stands in for the counting script: reports, as a failed count, its own
# file-size limit and that of a process it starts.
FILE_LIMIT_PROBE = """
import json, resource, subprocess, sys
sys.stdin.read()
child = subprocess.run(
    [sys.executable, "-c", "import resource; print(resource.getrlimit(resource.RLIMIT_FSIZE)[1])"],
    capture_output=True, text=True,
).stdout.strip()
found = [resource.getrlimit(resource.RLIMIT_FSIZE)[1], int(child)]
print(json.dumps({"failed": "", "error": json.dumps(found)}))
sys.exit(1)
"""


class CountFileLimitTest(CountCase):
    """The counting process's files are held to what a build may write."""

    def probe(self, sandbox) -> list:
        with (
            mock.patch.object(counting, "SCRIPT", FILE_LIMIT_PROBE),
            free_disk(6 * GIB),
            self.assertRaises(ContractError) as caught,
        ):
            count_kept(CONTRACT, self.raw, self.work, sandbox, memory=MEMORY)
        return json.loads(str(caught.exception).rpartition(": ")[2])

    def test_the_process_and_what_it_starts_have_the_limit(self):
        self.assertEqual(self.probe(Unisolated()), [3 * GIB, 3 * GIB])

    @needs_sandbox
    def test_in_the_sandbox_too(self):
        self.assertEqual(self.probe(default_sandbox()), [3 * GIB, 3 * GIB])


if __name__ == "__main__":
    unittest.main()
