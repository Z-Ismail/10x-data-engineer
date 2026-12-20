"""Tests for the limit on how many processes and threads a sandboxed build may start.

Inside the sandbox, where bubblewrap gives an ordinary user a user namespace
of its own, the build starts with RLIMIT_NPROC lowered, so a fork past the
limit fails inside the build and counts only the build's own processes. As
root bubblewrap makes no namespace and the kernel does not apply the limit,
so there the gate's half-second look is what stops the build; the tests
expect whichever applies to the user running them (CI runs as an ordinary
user).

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

from test_build_task_watch import STOPPED, TASKS, starter
from test_gate_memory import needs_sandbox
from test_gate_sandbox import own_user_namespace
from test_gate_timeout import gone, running

from tenx import gate
from tenx.gate import SANDBOX_OWN_TASKS, TASK_LIMITER, _build, task_limited
from tenx.sandbox import Mounts, Unisolated, default_sandbox

LIMITS = "import resource; print(*resource.getrlimit(resource.RLIMIT_NPROC))"


class TaskLimitedTest(unittest.TestCase):
    """The limiter goes in front of a sandboxed build only."""

    def test_the_limiter_starts_the_command_with_the_runners_python(self):
        command = task_limited(["dbt", "build"], 77)
        self.assertEqual(command[1:5], ["-I", "-c", TASK_LIMITER, "77"])
        self.assertEqual(command[5:], ["dbt", "build"])
        self.assertEqual(command[0], os.path.normpath(os.path.abspath(sys.executable)))

    def test_outside_a_namespace_of_its_own_the_limit_is_left_alone(self):
        # The first user namespace counts every process the user runs.
        if Path("/proc/self/uid_map").read_text().split() != ["0", "0", "4294967295"]:
            self.skipTest("this process is already in a user namespace")
        before = subprocess.run(
            [sys.executable, "-c", LIMITS], capture_output=True, text=True, check=True
        )
        after = subprocess.run(
            task_limited([sys.executable, "-c", LIMITS], 40),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(after.stdout, before.stdout)

    def test_only_a_sandboxed_build_is_given_the_limiter(self):
        commands = []

        class Recording:
            def command(self, command, mounts):
                return ["sandbox", *command]

        def build(*args):
            commands.append(args[0])
            return 0, ""

        with tempfile.TemporaryDirectory() as folder:
            here = Path(folder)
            with (
                mock.patch.object(gate, "_build", side_effect=build),
                mock.patch.object(gate, "dbt_installed", return_value=True),
            ):
                gate.build_project(here, here, here / "a", sandbox=Recording(), tasks=55)
                gate.build_project(here, here, here / "b", sandbox=Unisolated(), tasks=55)
        # Inside the sandbox, so the limit counts only the build's processes.
        self.assertEqual(commands[0][0], "sandbox")
        self.assertEqual(commands[0][4:6], [TASK_LIMITER, str(55 - SANDBOX_OWN_TASKS)])
        self.assertNotIn(TASK_LIMITER, commands[1])


@needs_sandbox
class SandboxedLimitTest(unittest.TestCase):
    """In the real sandbox an ordinary user's build cannot start past the limit."""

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

    def build(self, code: str):
        command = task_limited([sys.executable, "-c", code], TASKS - SANDBOX_OWN_TASKS)
        command = default_sandbox().command(command, Mounts(workspace=self.root, network=False))
        return _build(command, self.root, dict(os.environ), 120, tasks=TASKS)

    def test_the_build_has_the_limit_in_its_own_namespace(self):
        code, output = self.build(LIMITS)
        self.assertEqual(code, 0)
        inside = TASKS - SANDBOX_OWN_TASKS
        if not own_user_namespace():
            self.assertNotEqual(output, f"{inside} {inside}\n")
        else:
            self.assertEqual(output, f"{inside} {inside}\n")

    def test_a_fork_past_the_limit_fails_inside_the_build(self):
        started = time.monotonic()
        code, output = self.build(starter(self.token, processes=60, leave=True))
        self.assertLess(time.monotonic() - started, 30)
        if not own_user_namespace():
            self.assertIsNone(code)
            self.assertTrue(output.endswith(STOPPED), output)
        else:
            self.assertEqual(code, 3, output)
            self.assertIn("refused: [Errno 11] Resource temporarily unavailable", output)
        self.assertTrue(gone(self.token))

    def test_the_users_other_processes_do_not_count(self):
        # More than the limit, outside the sandbox, as the same user.
        waiting = [subprocess.Popen(["sleep", "30"]) for _ in range(TASKS + 10)]
        try:
            code, output = self.build(starter(self.token, processes=8, threads=8))
        finally:
            for process in waiting:
                process.kill()
                process.wait()
        self.assertEqual((code, output), (0, "done\n"))


if __name__ == "__main__":
    unittest.main()
