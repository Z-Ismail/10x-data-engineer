"""Tests for the gate watching how many processes and threads a build runs.

A model could start processes without end, each holding little memory, and
use up the computer's process numbers. While a build runs, the gate counts
the threads of all its processes and stops the build, with every process
it started, once that passes the limit.

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import os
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
from tenx.gate import _build, build_tasks
from tenx.sandbox import Mounts, default_sandbox

# Small enough to pass quickly, well above what Python needs to start.
TASKS = 40
STOPPED = f"the gate stopped the build: it ran more than {TASKS} processes and threads at once\n"


def starter(token: str, processes: int = 0, threads: int = 0, leave: bool = False) -> str:
    """Python code that starts ``processes`` and ``threads`` that wait, then ends.

    With ``leave``, each process first leaves the build's session. It
    prints ``done`` if not stopped, or the error that refused a process.
    """
    return f"""\
import os, threading, time  # {token}
kids = []
try:
    for n in range({processes}):
        pid = os.fork()
        if pid == 0:
            if {leave}:
                os.setsid()
            time.sleep(60 if {processes} > {TASKS} else 2)
            os._exit(0)
        kids.append(pid)
    for n in range({threads}):
        threading.Thread(target=time.sleep, args=(60 if {threads} > {TASKS} else 2,)).start()
except (OSError, RuntimeError) as error:
    print("refused:", error, flush=True)
    time.sleep(60)
time.sleep(3)
for pid in kids:
    os.waitpid(pid, 0)
print("done")
"""


class TaskWatchTest(unittest.TestCase):
    """A running build is stopped once its processes run too many threads."""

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

    def build(self, code: str, sandbox=None):
        command = [sys.executable, "-c", code]
        if sandbox is not None:
            command = sandbox.command(command, Mounts(workspace=self.root, network=False))
        started = time.monotonic()
        result = _build(command, self.root, dict(os.environ), 120, tasks=TASKS)
        self.assertLess(time.monotonic() - started, PROMPTLY)
        return result

    def assert_stopped(self, code, output):
        self.assertIsNone(code)
        self.assertTrue(output.endswith(STOPPED), output)
        self.assertTrue(gone(self.token))

    def test_many_processes_stop_the_build(self):
        self.assert_stopped(*self.build(starter(self.token, processes=60)))

    def test_many_threads_stop_the_build(self):
        self.assert_stopped(*self.build(starter(self.token, threads=60)))

    def test_a_build_under_the_limit_finishes(self):
        self.assertEqual(self.build(starter(self.token, processes=8, threads=8)), (0, "done\n"))

    @needs_sandbox
    def test_processes_that_leave_the_session_still_count_in_the_sandbox(self):
        code, output = self.build(starter(self.token, processes=60, leave=True), default_sandbox())
        self.assertIsNone(code)
        # As an ordinary user the sandbox refuses the processes itself first.
        self.assertTrue(output.endswith(STOPPED) or "refused:" in output, output)
        self.assertTrue(gone(self.token))


class BuildTasksTest(unittest.TestCase):
    def test_at_least_the_floor(self):
        with mock.patch("os.cpu_count", return_value=2):
            self.assertEqual(build_tasks(), 1024)

    def test_eight_per_processor_on_a_large_computer(self):
        with mock.patch("os.cpu_count", return_value=192):
            self.assertEqual(build_tasks(), 1536)

    def test_an_unknown_processor_count_gives_the_floor(self):
        with mock.patch("os.cpu_count", return_value=None):
            self.assertEqual(build_tasks(), 1024)

    def test_a_build_gets_the_default_limit(self):
        seen = {}

        def record(*args):
            seen["tasks"] = args[7]
            return 0, ""

        with (
            tempfile.TemporaryDirectory() as folder,
            mock.patch.object(gate, "_build", side_effect=record),
            mock.patch.object(gate, "dbt_installed", return_value=True),
        ):
            work = Path(folder) / "work"
            gate.build_project(Path(folder), Path(folder), work)
            first = seen["tasks"]
            gate.build_project(Path(folder), Path(folder), Path(folder) / "again", tasks=77)
        self.assertEqual(first, build_tasks())
        self.assertEqual(seen["tasks"], 77)


if __name__ == "__main__":
    unittest.main()
