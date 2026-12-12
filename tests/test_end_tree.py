"""Tests for ending a run's whole tree before its group.

A run's processes are killed by their group, and a process that left the
group (a new session) is not in it. ``end_tree`` finds such a process
through its parents while the run's first process is alive, and kills it
with the rest, leaving the first process for its caller. The processes
started here carry a token on their command line, so the tests can look
for them afterwards.
"""

import os
import signal
import subprocess
import sys
import time
import unittest
import uuid
from pathlib import Path

from tenx.gate import _running_in
from tenx.processes import _running, alive, end_tree

# A first process with a child and grandchild in its group, a child that
# left the group, and a child that ended and is never waited for.
ROOT = """\
import subprocess, sys, time
token = sys.argv[1]
sleeper = [sys.executable, "-c", "import time; time.sleep(600)", token]
chain = "import subprocess, sys; subprocess.Popen(sys.argv[1:]).wait()"
kept = [
    subprocess.Popen([sys.executable, "-c", chain, *sleeper]),
    subprocess.Popen(sleeper, start_new_session=True),
    subprocess.Popen([sys.executable, "-c", "pass"]),
]
time.sleep(1)
print("ready", flush=True)
time.sleep(600)
"""


def running(token: str) -> list[int]:
    """Process ids whose command line holds token, other than this one's."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            command = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if token.encode() in command:
            found.append(int(entry.name))
    return found


def ended(pid: int, within: float = 5.0) -> bool:
    """Whether ``pid`` has ended (or only waits to be reaped) within a moment."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
        except (OSError, IndexError):
            return True
        if state in ("Z", "X"):
            return True
        time.sleep(0.05)
    return False


@unittest.skipUnless(Path("/proc/self/stat").exists(), "needs /proc")
class EndTreeTest(unittest.TestCase):
    def setUp(self):
        self.token = f"tenx-end-tree-{uuid.uuid4().hex}"
        self.root = subprocess.Popen(
            [sys.executable, "-c", ROOT, self.token],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.addCleanup(self._clean)
        self.assertEqual(self.root.stdout.readline().strip(), "ready")
        self.others = [pid for pid in running(self.token) if pid != self.root.pid]

    def _clean(self):
        for pid in running(self.token):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.root.wait()
        self.root.stdout.close()

    def test_every_process_but_the_first_is_killed(self):
        # The chain's two processes and the one that left the group.
        self.assertEqual(len(self.others), 3)
        end_tree(self.root.pid)
        for pid in self.others:
            self.assertTrue(ended(pid), f"process {pid} is still running")
        self.assertIsNone(self.root.poll())

    def test_a_process_that_left_the_group_is_not_reached_by_the_group(self):
        # The control: killing the group alone leaves the process that left it.
        os.killpg(self.root.pid, signal.SIGKILL)
        self.root.wait()
        time.sleep(0.5)
        self.assertEqual(len(running(self.token)), 1)

    def test_an_ended_child_waiting_to_be_reaped_does_not_hold_it(self):
        started = time.monotonic()
        end_tree(self.root.pid, limit=5.0)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_a_first_process_with_nothing_under_it(self):
        lone = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.addCleanup(lone.wait)
        self.addCleanup(lone.kill)
        started = time.monotonic()
        end_tree(lone.pid)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIsNone(lone.poll())


# A process whose first thread ends while another runs on.
FIRST_THREAD_ENDS = """\
import ctypes, threading, time
threading.Thread(target=time.sleep, args=(600,)).start()
ctypes.CDLL(None).pthread_exit(None)
"""


def fields(state: str, threads: str = "1") -> list[str]:
    """Stat fields after the name: state, parent, group, ..., threads at 17."""
    return [state, "1", "10", *["0"] * 14, threads, "0"]


class AliveTest(unittest.TestCase):
    def test_states(self):
        self.assertTrue(alive(fields("R")))
        self.assertTrue(alive(fields("S", "4")))
        self.assertTrue(alive(fields("D")))
        self.assertFalse(alive(fields("Z")))
        self.assertFalse(alive(fields("X")))

    def test_ended_first_thread_with_others_running(self):
        self.assertTrue(alive(fields("Z", "2")))

    def test_unreadable(self):
        self.assertFalse(alive([]))
        self.assertFalse(alive(["Z"]))
        self.assertFalse(alive(fields("Z", "many")))

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "needs /proc")
    def test_a_real_process_whose_first_thread_ended(self):
        process = subprocess.Popen(
            [sys.executable, "-c", FIRST_THREAD_ENDS], start_new_session=True
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 10
        while Path(f"/proc/{process.pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z":
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        # Shown as ended, but its other thread still runs and holds its files.
        self.assertTrue(_running(process.pid))
        self.assertTrue(_running_in(process.pid))
        process.kill()
        deadline = time.monotonic() + 10
        while _running(process.pid):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)
        self.assertFalse(_running_in(process.pid))


if __name__ == "__main__":
    unittest.main()
