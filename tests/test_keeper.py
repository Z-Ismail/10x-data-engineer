"""Tests for the keeper that starts every unisolated command on Linux.

Without a sandbox nothing ended what a command started: a process that left
its session (a double fork with ``setsid()``) outlived the command, and when
the run was killed the command itself carried on. Through the keeper every
process the command starts stays in its tree, is killed when the command
ends, and is killed with the command when the run that started it ends.
Each test has a control without the keeper where it shows a difference.
The processes started here carry a token on their command line, so the
tests can look for them afterwards.
"""

import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from tenx.processes import _running, tree
from tenx.sandbox import KEEPER_REFUSED, Mounts, Unisolated, kept

LINUX = sys.platform.startswith("linux")
# Leaves a process that has left its session and lost its parent, writes
# its number to argv[2] and its own to argv[3], then waits argv[4] seconds.
ESCAPE = """\
import os, sys, time
token, mark, own, wait = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        os.execvp(sys.executable, [sys.executable, "-c", "import time; time.sleep(600)", token])
    os._exit(0)
os.wait()
deadline = time.monotonic() + 5
while not any(
    token.encode() in open(f"/proc/{p}/cmdline", "rb").read()
    for p in os.listdir("/proc")
    if p.isdigit() and int(p) != os.getpid() and os.path.exists(f"/proc/{p}/cmdline")
):
    time.sleep(0.01)
    if time.monotonic() > deadline:
        sys.exit(9)
open(own, "w").write(str(os.getpid()))
open(mark, "w").write("ready")
time.sleep(wait)
"""
# A run: starts the command it is given through the keeper (or as given
# with "plain"), says when the command is ready, and waits to be killed.
RUNNER = """\
import os, subprocess, sys, time
from tenx.sandbox import kept
how, mark, command = sys.argv[1], sys.argv[2], sys.argv[3:]
process = subprocess.Popen(kept(command) if how == "kept" else command, start_new_session=True)
deadline = time.monotonic() + 20
while not os.path.exists(mark) and time.monotonic() < deadline:
    time.sleep(0.05)
print(process.pid, flush=True)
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


def gone(token: str, within: float = 5.0) -> bool:
    """Whether every process with token has ended within a moment."""
    deadline = time.monotonic() + within
    while running(token):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def kill(token: str) -> None:
    for pid in running(token):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


@unittest.skipUnless(LINUX, "the keeper is used on Linux only")
class KeeperTest(unittest.TestCase):
    def setUp(self):
        self.token = f"tenx-keeper-{uuid.uuid4().hex}"
        self.addCleanup(kill, self.token)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.mark = self.folder / "ready"
        self.own = self.folder / "own"

    def escape(self, wait: float = 0.0) -> list[str]:
        return [sys.executable, "-c", ESCAPE, self.token, str(self.mark), str(self.own), str(wait)]

    def test_what_a_command_left_is_killed_when_it_ends(self):
        result = subprocess.run(kept(self.escape()), check=False, timeout=60)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(self.mark.exists())
        self.assertTrue(gone(self.token), "the process that left its session is still running")

    def test_without_the_keeper_it_outlives_the_command(self):
        result = subprocess.run(self.escape(), check=False, timeout=60)
        self.assertEqual(result.returncode, 0)
        time.sleep(0.5)
        self.assertEqual(len(running(self.token)), 1)

    def runner(self, how: str) -> subprocess.Popen:
        runner = subprocess.Popen(
            [sys.executable, "-c", RUNNER, how, str(self.mark), *self.escape(wait=600)],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(runner.stdout.close)
        self.addCleanup(runner.wait)
        self.addCleanup(runner.kill)
        int(runner.stdout.readline())
        self.assertTrue(self.mark.exists())
        return runner

    def test_everything_ends_when_the_run_is_killed(self):
        runner = self.runner("kept")
        # The run, the keeper, the command and the process it left.
        self.assertEqual(len(running(self.token)), 4)
        runner.kill()
        runner.wait()
        self.assertTrue(gone(self.token), "the command outlived its run")

    def test_without_the_keeper_the_command_outlives_its_run(self):
        runner = self.runner("plain")
        self.assertEqual(len(running(self.token)), 3)
        runner.kill()
        runner.wait()
        time.sleep(1)
        self.assertEqual(len(running(self.token)), 2)

    def test_what_the_command_left_stays_in_the_tree(self):
        process = subprocess.Popen(kept(self.escape(wait=600)))
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.addCleanup(kill, self.token)
        self.wait_for_mark()
        found = tree(process.pid)
        for pid in running(self.token):
            self.assertIn(pid, found)

    def test_without_the_keeper_it_leaves_the_tree(self):
        process = subprocess.Popen(self.escape(wait=600), start_new_session=True)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.wait_for_mark()
        escaped = [pid for pid in running(self.token) if pid != process.pid]
        self.assertEqual(len(escaped), 1)
        self.assertNotIn(escaped[0], tree(process.pid))

    def wait_for_mark(self):
        deadline = time.monotonic() + 20
        while not self.mark.exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.05)

    def test_a_sigterm_to_the_group_ends_the_command_and_what_it_left(self):
        process = subprocess.Popen(kept(self.escape(wait=600)), start_new_session=True)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.wait_for_mark()
        os.killpg(process.pid, signal.SIGTERM)
        self.assertEqual(process.wait(timeout=20), -signal.SIGTERM)
        self.assertTrue(gone(self.token))

    def test_a_sigterm_to_the_keeper_alone_is_passed_on(self):
        process = subprocess.Popen(kept(self.escape(wait=600)), start_new_session=True)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        self.wait_for_mark()
        process.send_signal(signal.SIGTERM)
        self.assertEqual(process.wait(timeout=20), -signal.SIGTERM)
        self.assertTrue(gone(self.token))

    def test_a_command_that_ignores_sigterm_keeps_its_keeper(self):
        ignore = (
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(600)"
        )
        process = subprocess.Popen(
            kept([sys.executable, "-c", ignore, self.token]), start_new_session=True
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        time.sleep(1)
        os.killpg(process.pid, signal.SIGTERM)
        time.sleep(1)
        self.assertIsNone(process.poll())
        # The keeper and its command.
        self.assertEqual(len(running(self.token)), 2)

    def test_the_command_keeps_the_default_signal_handling(self):
        process = subprocess.Popen(
            kept([sys.executable, "-c", "import time; time.sleep(600)", self.token])
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        time.sleep(1)
        command = next(pid for pid in running(self.token) if pid != process.pid)
        masks = dict(
            line.split(":\t")
            for line in Path(f"/proc/{command}/status").read_text().splitlines()
            if line.startswith(("SigCgt", "SigIgn"))
        )
        for kind in (signal.SIGTERM, signal.SIGHUP):
            bit = 1 << (kind - 1)
            self.assertFalse(int(masks["SigCgt"], 16) & bit, kind)
            self.assertFalse(int(masks["SigIgn"], 16) & bit, kind)
        # The keeper itself catches both.
        keeper = Path(f"/proc/{process.pid}/status").read_text()
        caught = int(keeper.partition("SigCgt:\t")[2].split()[0], 16)
        self.assertTrue(
            caught & (1 << (signal.SIGTERM - 1)) and caught & (1 << (signal.SIGHUP - 1))
        )

    def test_status_and_streams_pass_through(self):
        script = (
            "import sys; print(sys.stdin.read().upper()); print('e', file=sys.stderr); sys.exit(3)"
        )
        result = subprocess.run(
            kept([sys.executable, "-c", script]),
            input="in",
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (3, "IN\n", "e\n"))
        self.assertEqual(subprocess.run(kept(["true"]), check=False, timeout=60).returncode, 0)

    def test_a_command_ended_by_a_signal_ends_its_keeper_with_it(self):
        result = subprocess.run(kept(["sh", "-c", "kill -KILL $$"]), check=False, timeout=60)
        self.assertEqual(result.returncode, -signal.SIGKILL)
        result = subprocess.run(kept(["sh", "-c", "kill -TERM $$"]), check=False, timeout=60)
        self.assertEqual(result.returncode, -signal.SIGTERM)

    def test_a_missing_program(self):
        result = subprocess.run(
            kept([f"no-such-program-{self.token}"]),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        self.assertEqual(result.returncode, 127)
        self.assertIn("No such file or directory", result.stderr)

    def test_refused_when_its_run_has_already_ended(self):
        command = kept([sys.executable, "-c", f"open({str(self.mark)!r}, 'w')"])
        # Any number but this process's, which will be the keeper's parent.
        command[4] = str(os.getpid() + 1)
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(result.returncode, KEEPER_REFUSED)
        self.assertIn("has already ended", result.stderr)
        self.assertFalse(self.mark.exists())

    def test_a_process_whose_first_thread_ended_is_ended(self):
        # It left its session and ended its first thread, so it shows as ended
        # while its other thread runs on.
        code = (
            "import ctypes, os, sys, threading, time\n"
            "if os.fork() == 0:\n"
            "    os.setsid()\n"
            "    open(sys.argv[1], 'w').write(str(os.getpid()))\n"
            "    threading.Thread(target=time.sleep, args=(600,)).start()\n"
            "    ctypes.CDLL(None).pthread_exit(None)\n"
            "time.sleep(1)\n"
        )
        result = subprocess.run(
            kept([sys.executable, "-c", code, str(self.own)]), check=False, timeout=60
        )
        self.assertEqual(result.returncode, 0)
        left = int(self.own.read_text())
        self.addCleanup(kill_pid, left)
        deadline = time.monotonic() + 5
        while _running(left):
            self.assertLess(time.monotonic(), deadline, "its other thread still runs")
            time.sleep(0.05)

    def test_a_deep_chain_that_left_its_sessions_is_ended(self):
        # Five generations, each in a session of its own, the first ending after 2 s.
        chain = (
            "import os, subprocess, sys\n"
            "depth = int(sys.argv[2])\n"
            "if depth:\n"
            "    subprocess.Popen([sys.executable, '-c', sys.argv[3], sys.argv[1], str(depth - 1),"
            " sys.argv[3]], start_new_session=True)\n"
            "    import time; time.sleep(2 if depth == 5 else 600)\n"
            "else:\n"
            "    import time; time.sleep(600)\n"
        )
        process = subprocess.Popen(kept([sys.executable, "-c", chain, self.token, "5", chain]))
        deadline = time.monotonic() + 20
        while len(running(self.token)) < 5 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(process.wait(timeout=30), 0)
        self.assertTrue(gone(self.token))


class PlatformTest(unittest.TestCase):
    def test_unisolated_commands_start_through_the_keeper_on_linux(self):
        mounts = Mounts(workspace=Path("."))
        with mock.patch.object(sys, "platform", "linux"):
            command = Unisolated().command(["claude", "-p", "x"], mounts)
        self.assertEqual(command[-3:], ["claude", "-p", "x"])
        self.assertEqual(command[1:3], ["-I", "-c"])
        self.assertEqual(command[4], str(os.getpid()))

    def test_unchanged_elsewhere(self):
        mounts = Mounts(workspace=Path("."))
        for platform in ("darwin", "win32"):
            with mock.patch.object(sys, "platform", platform):
                self.assertEqual(Unisolated().command(["claude"], mounts), ["claude"])


if __name__ == "__main__":
    unittest.main()
