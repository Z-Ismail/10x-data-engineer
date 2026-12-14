"""Tests for how a run tells an agent that did not start from one that ran.

Claude Code that cannot start (under a memory limit its runtime cannot work
in, for example) ends within half a second and writes nothing, and its last
line of error output is a note or a crash banner rather than the error.
The stand-in agents here end in each of the ways the runner must tell
apart, unisolated and in the real sandbox.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_gate_memory import needs_sandbox

from tenx import engineer, ports
from tenx.engineer import AgentLimits, error_line, run_agent
from tenx.ports import START_SECONDS
from tenx.sandbox import Mounts, Unisolated, default_sandbox, python_folders

GIB = 2**30
# What Claude Code printed when it could not start a thread under a memory
# limit, and the start of the runtime's banner when it aborted.
THREAD_FAILURE = (
    "error: Failed to start HTTP Client thread: EAGAIN\n"
    "note: The process or thread limit may have been reached (ulimit -u, or the "
    "container's pids limit); raise it or reduce concurrency\n"
)
ABORT = (
    "============================================================\n"
    "Bun v1.4.6 (61d735301) Linux x64\n"
    "panic(main thread): abort() called\n"
    "oh no: Bun has crashed. This indicates a bug in Bun, not your code.\n"
    "Code at rip: 41 89 c6 41 f7 de 3d 00 f0 ff ff b8 00 00 00 00\n"
)


def agent_code(stderr: str = "", stdout: str = "", wait: float = 0.0, code: int = 1) -> str:
    """A stand-in agent that waits, writes what it is given, and exits."""
    return (
        "import sys, time; "
        f"time.sleep({wait!r}); "
        f"sys.stderr.write({stderr!r}); "
        f"sys.stdout.write({stdout!r}); "
        f"sys.exit({code})"
    )


class ErrorLineTest(unittest.TestCase):
    def test_the_line_naming_the_error_is_kept_over_what_follows_it(self):
        self.assertEqual(error_line(THREAD_FAILURE), THREAD_FAILURE.splitlines()[0])
        self.assertEqual(error_line(ABORT), "panic(main thread): abort() called")
        self.assertEqual(error_line("Error: not signed in\n"), "Error: not signed in")

    def test_the_last_named_error_and_otherwise_the_last_line(self):
        self.assertEqual(error_line("error: first\nerror: second\nnote: n\n"), "error: second")
        self.assertEqual(error_line("starting\n  something failed  \n\n"), "something failed")
        # A line that only mentions an error does not name one.
        self.assertEqual(error_line("error: real\nthe error was above\n"), "error: real")
        self.assertEqual(error_line(""), "")
        self.assertEqual(error_line("\n \n"), "")


class StartTest(unittest.TestCase):
    """Unisolated stand-ins through the runner."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def sandbox(self):
        return Unisolated()

    def mounts(self):
        return Mounts(workspace=self.root, read_only=python_folders())

    def agent(self, code: str):
        with mock.patch.object(engineer, "claude_sign_in", return_value=None):
            return run_agent(
                self.root,
                [sys.executable, "-c", code],
                self.root / "agent.json",
                60,
                self.sandbox(),
                self.mounts(),
                AgentLimits(GIB, 1024),
            )

    def test_an_agent_that_ends_at_once_having_written_nothing_did_not_start(self):
        for stderr, line in ((THREAD_FAILURE, THREAD_FAILURE.splitlines()[0]), (ABORT, None)):
            with self.subTest(line=line):
                agent = self.agent(agent_code(stderr))
                self.assertTrue(agent.did_not_start, agent)
                self.assertEqual(agent.missing, "did not start")
                self.assertLess(agent.ran_for, START_SECONDS)
                self.assertRegex(
                    agent.describe(),
                    r"^did not start: it ended after \d+\.\d\d s and wrote nothing \(exit 1: ",
                )
                self.assertIn(line or "panic(main thread): abort() called", agent.describe())
                self.assertNotIn("note:", agent.describe())

    def test_an_agent_that_wrote_anything_or_ran_longer_gave_no_report(self):
        cases = {
            "report cut short": agent_code(THREAD_FAILURE, stdout="{"),
            "ran past the limit": agent_code(THREAD_FAILURE, wait=START_SECONDS + 0.2),
        }
        for name, code in cases.items():
            with self.subTest(name):
                agent = self.agent(code)
                self.assertFalse(agent.did_not_start, agent)
                self.assertEqual(agent.missing, "no report")
                self.assertTrue(agent.describe().startswith("exited 1 without a report: error:"))

    def test_an_agent_that_answered_at_once_is_not_told_apart(self):
        agent = self.agent(agent_code(stdout='{"subtype": "success", "num_turns": 1}', code=0))
        self.assertFalse(agent.did_not_start)
        self.assertEqual(agent.describe(), "success after 1 turns (exit 0)")
        self.assertTrue(agent.wrote)

    def test_a_shorter_limit_reads_the_same_agent_as_one_that_ran(self):
        # The limit is the module's, read when the run is described.
        agent = self.agent(agent_code(THREAD_FAILURE))
        with mock.patch.object(ports, "START_SECONDS", 0.0):
            self.assertEqual(agent.missing, "no report")


@needs_sandbox
class SandboxedStartTest(StartTest):
    """The same stand-ins in the real sandbox, whose own start is counted too."""

    def sandbox(self):
        return default_sandbox()


if __name__ == "__main__":
    unittest.main()
