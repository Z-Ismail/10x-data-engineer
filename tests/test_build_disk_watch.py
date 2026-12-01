"""Tests for the gate watching how much a running build writes in all.

No file a build writes can grow past its disk limit, but a model could
write many files under it. While a build runs, the gate looks at how much
its work folder has grown since it started, and stops the build, with every
process it started, once that passes the limit or the folder holds more
than the gate's number of files.

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from test_gate_memory import needs_sandbox
from test_gate_timeout import PROMPTLY, gone, running

from tenx import gate
from tenx.gate import FAIL, GIB, _build, check_build, size_text, written
from tenx.sandbox import Mounts, default_sandbox

MIB = 2**20
MEMORY = 1 * GIB
DISK = 8 * MIB
STOPPED = f"the gate stopped the build: it wrote more than {size_text(DISK)} to its work folder\n"


def writer(token: str, files: int = 16, size: int = 256 * 1024, wait: float = 0) -> str:
    """Python code that writes ``files`` files of ``size`` bytes, then waits ``wait`` seconds.

    Waiting, the gate looks at the folder while the build still runs; bounded,
    a gate that failed to stop it would not fill the disk.
    """
    return (
        "import os, time\n"
        f"for n in range({files}):\n"
        "    with open(f'part{n}.bin', 'wb') as out:\n"
        f"        out.write(os.urandom({size}))\n"
        f"print('wrote', n + 1)  # {token}\n" + f"time.sleep({wait})\n"
    )


# Twice the limit, in files a quarter of a MiB each, then a wait.
PAST = {"files": 64, "wait": 600}


def du(folder: Path) -> int:
    """What ``du`` says the folder's contents take, less the folder itself."""
    total = subprocess.run(
        ["du", "-s", "-B1", str(folder)], capture_output=True, text=True, check=True
    ).stdout.split()[0]
    return int(total) - os.stat(folder).st_blocks * 512


class WrittenTest(unittest.TestCase):
    """What a folder's contents take on disk, counted as du counts them."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_files_and_folders_as_du_counts_them(self):
        (self.root / "a" / "b").mkdir(parents=True)
        (self.root / "one.bin").write_bytes(os.urandom(100_000))
        (self.root / "a" / "b" / "two.bin").write_bytes(os.urandom(3 * MIB))
        (self.root / "a" / "empty").write_bytes(b"")
        self.assertEqual(written(self.root), du(self.root))
        self.assertGreaterEqual(written(self.root), 3 * MIB + 100_000)

    def test_a_sparse_file_counts_only_what_it_holds(self):
        with open(self.root / "sparse.bin", "wb") as out:
            out.truncate(GIB)
            out.write(os.urandom(4096))
        self.assertLess(written(self.root), MIB)
        self.assertEqual(written(self.root), du(self.root))

    def test_a_file_with_two_names_counts_once(self):
        (self.root / "one.bin").write_bytes(os.urandom(MIB))
        os.link(self.root / "one.bin", self.root / "two.bin")
        self.assertEqual(written(self.root), du(self.root))
        self.assertLess(written(self.root), 2 * MIB)

    def test_links_are_not_followed(self):
        with tempfile.TemporaryDirectory() as outside:
            (Path(outside) / "big.bin").write_bytes(os.urandom(4 * MIB))
            (self.root / "file").symlink_to(Path(outside) / "big.bin")
            (self.root / "folder").symlink_to(outside)
            self.assertLess(written(self.root), MIB)

    def test_none_past_the_number_of_files(self):
        for n in range(10):
            (self.root / f"f{n}").write_bytes(b"")
        with mock.patch.object(gate, "WORK_FOLDER_ENTRIES", 10):
            self.assertEqual(written(self.root), 0)
            (self.root / "f10").write_bytes(b"")
            self.assertIsNone(written(self.root))

    def test_a_missing_folder_has_nothing(self):
        self.assertEqual(written(self.root / "missing"), 0)


class SizeTextTest(unittest.TestCase):
    def test_sizes(self):
        cases = {0: "0 bytes", 512: "512 bytes", MIB: "1 MiB", 3 * GIB // 2: "1.5 GiB"}
        for count, text in cases.items():
            with self.subTest(count=count):
                self.assertEqual(size_text(count), text)


class WatchTest(unittest.TestCase):
    """A running build is stopped once its writes pass the limit in all."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.token = f"tenx-test-{uuid.uuid4().hex}"
        self.addCleanup(self.kill_leftovers)

    def kill_leftovers(self):
        for pid in running(self.token):
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass

    def build(self, code: str, workspace: Path | None = None, sandbox=None, timeout=30):
        command = [sys.executable, "-c", code]
        if sandbox is not None:
            command = sandbox.command(command, Mounts(workspace=self.root, network=False))
        started = time.monotonic()
        result = _build(
            command, self.root, dict(os.environ), timeout, MEMORY, DISK, workspace or self.root
        )
        self.assertLess(time.monotonic() - started, PROMPTLY)
        return result

    def assert_stopped(self, code, output):
        self.assertIsNone(code)
        self.assertTrue(output.endswith(STOPPED), output)
        self.assertTrue(gone(self.token))
        before = written(self.root)
        time.sleep(1)
        self.assertEqual(written(self.root), before)

    def test_many_files_past_the_limit_stop_the_build(self):
        self.assert_stopped(*self.build(writer(self.token, **PAST)))

    def test_writes_under_the_limit_are_untouched(self):
        self.assertEqual(self.build(writer(self.token, files=16, wait=2)), (0, "wrote 16\n"))

    def test_what_was_there_before_the_build_does_not_count(self):
        (self.root / "before.bin").write_bytes(os.urandom(3 * DISK))
        self.assertEqual(self.build(writer(self.token, files=16, wait=2)), (0, "wrote 16\n"))

    def test_only_the_workspace_is_watched(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        code = writer(self.token, files=64)
        self.assertEqual(self.build(code, workspace=elsewhere), (0, "wrote 64\n"))

    def test_too_many_files_stop_the_build(self):
        with mock.patch.object(gate, "WORK_FOLDER_ENTRIES", 1000):
            code, output = self.build(writer(self.token, files=2000, size=0, wait=600))
        self.assertIsNone(code)
        self.assertTrue(
            output.endswith(
                "the gate stopped the build: it made more than 1,000 files in its work folder\n"
            ),
            output,
        )
        self.assertTrue(gone(self.token))

    def test_without_a_workspace_nothing_is_watched(self):
        code = writer(self.token, files=64)
        result = _build(
            [sys.executable, "-c", code], self.root, dict(os.environ), 120, MEMORY, DISK
        )
        self.assertEqual(result, (0, "wrote 64\n"))

    def test_the_time_limit_still_applies(self):
        code = f"import time; time.sleep(600)  # {self.token}"
        self.assertEqual(
            self.build(code, timeout=2), (None, "\nthe gate stopped the build after 2 seconds\n")
        )

    def test_a_stopped_build_fails_the_build_check(self):
        (result,) = check_build(None, None, [], STOPPED)[0]
        self.assertEqual(result.status, FAIL)
        self.assertEqual(
            result.detail, f"dbt build was stopped by the gate before it finished\n{STOPPED[:-1]}"
        )

    @needs_sandbox
    def test_in_the_sandbox_the_build_is_stopped(self):
        self.assert_stopped(*self.build(writer(self.token, **PAST), sandbox=default_sandbox()))


if __name__ == "__main__":
    unittest.main()
