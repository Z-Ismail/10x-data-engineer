"""Tests for the limits an agent session starts under.

Every agent starts through the gate's memory limiter, outside any sandbox,
so it and everything it starts may each reserve 4 GiB, whatever its
memory figure, which holds what they hold together instead; a sandboxed
agent also starts through the task limiter inside the sandbox,
where the limit counts only the agent's own processes. The stand-in agent
here prints, as its report, the limits it finds itself under.
"""

import errno
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from test_build_memory_watch import forker
from test_build_task_watch import starter
from test_gate_memory import needs_sandbox
from test_gate_sandbox import own_user_namespace
from test_gate_timeout import gone, running

from tenx import engineer, gate
from tenx.engineer import AgentLimits, run_agent
from tenx.gate import MEMORY_LIMITER, SANDBOX_OWN_TASKS, TASK_LIMITER, build_memory, build_tasks
from tenx.sandbox import Mounts, Unisolated, default_sandbox, python_folders

MIB = 2**20
GIB = 2**30
PYTHON = os.path.normpath(os.path.abspath(sys.executable))
# Reports the memory and file size limits it runs under, as Claude Code
# reports its result.
REPORTS_LIMITS = (
    "import json, resource; "
    "print(json.dumps({'subtype': 'success', "
    "'data': resource.getrlimit(resource.RLIMIT_DATA), "
    "'files': resource.getrlimit(resource.RLIMIT_FSIZE)}))"
)


class PassThrough:
    """A sandbox that starts the command as it is, through env, and keeps no config folder."""

    isolated = False

    def command(self, command, mounts):
        return ["env", *command]


class LimitsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def run_stand_in(self, sandbox, limits=None):
        started = []
        real = subprocess.Popen

        def spy(command, *args, **kwargs):
            started.append(list(command))
            return real(command, *args, **kwargs)

        with mock.patch.object(engineer.subprocess, "Popen", side_effect=spy):
            agent = run_agent(
                self.root,
                [sys.executable, "-c", REPORTS_LIMITS],
                self.root / "agent.json",
                60,
                sandbox,
                limits=limits,
            )
        self.assertEqual(len(started), 1)
        return agent, started[0]

    def test_the_default_limits_are_a_gate_builds(self):
        self.assertEqual(AgentLimits.default(), AgentLimits(build_memory(), build_tasks()))

    def test_an_unisolated_agent_runs_under_the_memory_and_file_limits_only(self):
        agent, command = self.run_stand_in(Unisolated(), AgentLimits(3 * GIB, 100, 70 * MIB))
        self.assertEqual(agent.report["data"], [4 * GIB, 4 * GIB])
        self.assertEqual(agent.report["files"], [70 * MIB, 70 * MIB])
        self.assertEqual(
            command[:7],
            [PYTHON, "-I", "-c", MEMORY_LIMITER, str(4 * GIB), str(70 * MIB), sys.executable],
        )
        self.assertNotIn(TASK_LIMITER, command)

    def test_a_sandboxed_agent_gets_the_task_limit_inside_the_sandbox(self):
        agent, command = self.run_stand_in(PassThrough(), AgentLimits(5 * GIB, 300, GIB))
        self.assertEqual(agent.report["data"], [4 * GIB, 4 * GIB])
        self.assertEqual(agent.report["files"], [GIB, GIB])
        # Memory and files outside, so the sandbox itself inherits them;
        # tasks inside.
        self.assertEqual(command[:6], [PYTHON, "-I", "-c", MEMORY_LIMITER, str(4 * GIB), str(GIB)])
        self.assertEqual(command[6], "env")
        self.assertEqual(
            command[7:12], [PYTHON, "-I", "-c", TASK_LIMITER, str(300 - SANDBOX_OWN_TASKS)]
        )
        self.assertEqual(command[12:], [sys.executable, "-c", REPORTS_LIMITS])

    def test_without_limits_the_agent_gets_the_default(self):
        with mock.patch.object(engineer, "build_memory", return_value=6 * GIB):
            agent, _ = self.run_stand_in(Unisolated())
        self.assertEqual(agent.report["data"], [4 * GIB, 4 * GIB])

    def test_by_default_it_may_write_half_its_workspaces_free_disk(self):
        asked = []
        real = gate.shutil.disk_usage

        def disk_usage(folder):
            asked.append(Path(folder))
            return real(folder)._replace(free=10 * GIB + 1)

        with mock.patch.object(gate.shutil, "disk_usage", side_effect=disk_usage):
            agent, command = self.run_stand_in(Unisolated(), AgentLimits(3 * GIB, 100))
        self.assertEqual(asked, [self.root])
        self.assertEqual(command[5], str(5 * GIB))
        self.assertEqual(agent.report["files"], [5 * GIB, 5 * GIB])

    def test_a_file_written_past_the_disk_limit_stops_at_it(self):
        # Python ignores the signal sent at the limit, so the write fails.
        code = (
            "import json, os\n"
            "try:\n"
            "    with open('big.bin', 'wb') as out:\n"
            "        out.write(b'x' * (3 * 2**20))\n"
            "    error = None\n"
            "except OSError as failed:\n"
            "    error = failed.errno\n"
            "print(json.dumps({'subtype': 'success', 'error': error, "
            "'size': os.path.getsize('big.bin')}))\n"
        )
        agent = run_agent(
            self.root,
            [sys.executable, "-c", code],
            self.root / "agent.json",
            60,
            Unisolated(),
            limits=AgentLimits(GIB, 100, MIB),
        )
        self.assertEqual((agent.report["error"], agent.report["size"]), (errno.EFBIG, MIB))


# Reserves 3.5 GiB and then 4.5 GiB of private writable memory without
# using it, and writes down which it got.
RESERVES = """
import errno, json, mmap
def reserve(size):
    try:
        mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS).close()
        return "reserved"
    except OSError as error:
        return errno.errorcode[error.errno]
with open("reserved.json", "w") as out:
    json.dump([reserve(7 * 2**29), reserve(9 * 2**29)], out)
"""


def reporting(code: str) -> str:
    """``code``, then a report as Claude Code prints one, if it gets that far."""
    # The stand-ins' own "done" goes to stderr, so the report stays valid JSON.
    code = code.replace('print("done")', 'print("done", file=__import__("sys").stderr)')
    return code + '\nprint(\'{"subtype": "success", "num_turns": 1}\')\n'


class WatchTest(unittest.TestCase):
    """A running agent is stopped once its whole tree is over a limit."""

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

    def agent(self, code: str, limits: AgentLimits, timeout: float = 60):
        started = time.monotonic()
        agent = run_agent(
            self.root,
            [sys.executable, "-c", reporting(code)],
            self.root / "agent.json",
            timeout,
            Unisolated(),
            limits=limits,
        )
        return agent, time.monotonic() - started

    def assert_no_report_left(self):
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), [])

    def test_each_process_may_reserve_4_gib_whatever_its_figure(self):
        # A figure Claude Code cannot start under as its own limit; what is
        # reserved and not used is not held, so the look leaves it alone.
        agent, _ = self.agent(RESERVES, AgentLimits(GIB, 100))
        self.assertEqual((agent.stopped, agent.report["subtype"]), ("", "success"))
        reserved = json.loads((self.root / "reserved.json").read_text())
        self.assertEqual(reserved, ["reserved", "ENOMEM"])

    def test_processes_holding_too_much_memory_together_are_stopped(self):
        # Four children of 80 MiB, each under the 200 MiB limit on a process.
        code = forker(self.token, children=4, child=80, wait=60)
        agent, took = self.agent(code, AgentLimits(200 * MIB, 1000))
        self.assertEqual(agent.stopped, "its processes held more than 200 MiB of memory together")
        self.assertIsNone(agent.report)
        self.assertEqual(agent.missing, "stopped")
        self.assertLess(took, 30)
        self.assertTrue(gone(self.token))
        self.assert_no_report_left()

    def test_too_many_processes_and_threads_are_stopped(self):
        code = starter(self.token, processes=10, threads=40)
        agent, took = self.agent(code, AgentLimits(4 * 2**30, 40))
        self.assertEqual(agent.stopped, "it ran more than 40 processes and threads at once")
        self.assertEqual(agent.describe(), f"stopped: {agent.stopped}")
        self.assertLess(took, 30)
        self.assertTrue(gone(self.token))
        self.assert_no_report_left()

    def test_an_agent_within_its_limits_reports_as_before(self):
        code = forker(self.token, children=2, child=20, wait=1.5)
        agent, _ = self.agent(code, AgentLimits(200 * MIB, 40))
        self.assertEqual(agent.stopped, "")
        self.assertEqual(agent.report, {"subtype": "success", "num_turns": 1})
        self.assertEqual(agent.describe(), "success after 1 turns (exit 0)")
        self.assertTrue((self.root / "agent.json").is_file())

    def test_an_agent_past_its_time_is_still_timed_out(self):
        agent, took = self.agent(
            f"import time; time.sleep(60)  # {self.token}", AgentLimits(GIB, 40), 1.2
        )
        self.assertEqual((agent.timed_out_after, agent.stopped), (1.2, ""))
        self.assertLess(took, 1.2 + engineer.STOP_GRACE_SECONDS)
        self.assertTrue(gone(self.token))

    def test_the_tree_is_looked_at_while_the_agent_runs(self):
        looks = []

        def look(root, memory, tasks, folders, folder_size):
            looks.append((memory, tasks, folders, folder_size))

        with mock.patch.object(engineer, "over_limits", side_effect=look):
            agent, _ = self.agent("import time; time.sleep(1.6)", AgentLimits(GIB, 77))
        self.assertEqual(agent.report["subtype"], "success")
        self.assertGreaterEqual(len(looks), 2)
        self.assertEqual(set(looks), {(GIB, 77, (), None)})


@needs_sandbox
class SandboxedLimitsTest(WatchTest):
    """In the real sandbox the same limits hold, the task limit inside the namespace."""

    def agent(self, code: str, limits: AgentLimits, timeout: float = 60):
        started = time.monotonic()
        with mock.patch.object(engineer, "claude_sign_in", return_value=None):
            agent = run_agent(
                self.root,
                [sys.executable, "-c", reporting(code)],
                self.root / "agent.json",
                timeout,
                default_sandbox(),
                Mounts(workspace=self.root, read_only=python_folders()),
                limits,
            )
        return agent, time.monotonic() - started

    def test_the_tree_is_looked_at_while_the_agent_runs(self):
        looks = []

        def look(root, memory, tasks, folders, folder_size):
            looks.append((memory, tasks, folders, folder_size))

        with mock.patch.object(engineer, "over_limits", side_effect=look):
            agent, _ = self.agent("import time; time.sleep(1.6)", AgentLimits(GIB, 77))
        self.assertEqual(agent.report["subtype"], "success")
        self.assertGreaterEqual(len(looks), 2)
        # The sandbox's in-memory folders are counted too, and where
        # bubblewrap cannot size them, held to the figure by the look.
        self.assertEqual({look[:2] for look in looks}, {(GIB, 77)})
        self.assertIn(Path("/tmp"), looks[0][2])
        self.assertIn(Path("/dev/shm"), looks[0][2])
        self.assertEqual({look[3] for look in looks}, {default_sandbox().watched_folder_size})

    def test_the_agent_runs_under_both_limits_in_its_own_namespace(self):
        code = (
            "import json, resource; "
            "print(json.dumps({'subtype': 'success', 'limits': "
            "[resource.getrlimit(resource.RLIMIT_DATA), "
            "resource.getrlimit(resource.RLIMIT_NPROC)]}))"
        )
        agent = run_agent(
            self.root,
            [sys.executable, "-c", code],
            self.root / "agent.json",
            60,
            default_sandbox(),
            Mounts(workspace=self.root, read_only=python_folders()),
            AgentLimits(3 * GIB, 200),
        )
        data, tasks = agent.report["limits"]
        self.assertEqual(data, [4 * GIB, 4 * GIB])
        inside = 200 - SANDBOX_OWN_TASKS
        # Set only in a namespace of its own: bubblewrap run as root or setuid makes none.
        self.assertEqual(tasks == [inside, inside], own_user_namespace())

    def test_too_many_processes_and_threads_are_stopped(self):
        code = starter(self.token, processes=10, threads=40)
        agent, took = self.agent(code, AgentLimits(4 * GIB, 40))
        self.assertLess(took, 30)
        if not own_user_namespace():
            self.assertEqual(agent.stopped, "it ran more than 40 processes and threads at once")
        else:
            # The limit inside the namespace refuses a thread before the look.
            self.assertEqual((agent.stopped, agent.report, agent.exit_code), ("", None, 3))
        self.assertTrue(gone(self.token))

    def test_a_fork_past_the_limit_fails_inside_the_agent_in_its_own_namespace(self):
        code = starter(self.token, processes=60, leave=True)
        agent, took = self.agent(code, AgentLimits(4 * GIB, 40))
        self.assertLess(took, 30)
        if not own_user_namespace():
            self.assertEqual(agent.stopped, "it ran more than 40 processes and threads at once")
        else:
            # Refused inside, where the agent is told; it ends without a report.
            self.assertEqual((agent.stopped, agent.report, agent.exit_code), ("", None, 3))
        self.assertTrue(gone(self.token))

    def test_too_many_files_in_memory_folders_are_stopped(self):
        code = (
            "import pathlib, time  # " + self.token + "\n"
            "for n in range(80):\n"
            "    pathlib.Path(f'/tmp/f{n}').touch()\n"
            "time.sleep(60)\n"
        )
        with mock.patch.object(gate, "MEMORY_FOLDER_ENTRIES", 50):
            agent, took = self.agent(code, AgentLimits(4 * GIB, 1000))
        self.assertEqual(
            agent.stopped, "it made more than 50 files in its temporary folders in memory"
        )
        self.assertLess(took, 30)
        self.assertTrue(gone(self.token))
        self.assert_no_report_left()

    def test_an_orphan_that_left_the_session_still_counts(self):
        code = forker(self.token, children=1, child=90, orphans=2, wait=60)
        agent, took = self.agent(code, AgentLimits(200 * MIB, 1000))
        self.assertEqual(agent.stopped, "its processes held more than 200 MiB of memory together")
        self.assertLess(took, 30)
        self.assertTrue(gone(self.token))


if __name__ == "__main__":
    unittest.main()
