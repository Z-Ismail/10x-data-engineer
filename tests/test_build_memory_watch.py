"""Tests for the gate watching the memory of all of a build's processes.

Each process a build starts has its own memory limit, but a model could
start many processes, each under it. While a build runs, the gate adds up
what all its processes hold, each for its share of pages it shares, and
stops the build, with every process it started, once that passes the
limit.

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from test_gate_memory import DECLARATION, PROJECT, needs_sandbox
from test_gate_timeout import PROMPTLY, gone, running

from demo.generate import generate
from tenx.gate import FAIL, GIB, _build, build_project, check_build, load_declaration, size_text
from tenx.sandbox import Mounts, default_sandbox

MIB = 2**20
# Each process's limit and the build's in all: small enough to pass quickly.
MEMORY = 512 * MIB
STOPPED = (
    f"the gate stopped the build: its processes held more than {size_text(MEMORY)} "
    "of memory together\n"
)


def forker(
    token: str,
    children: int = 0,
    child: int = 0,
    parent: int = 0,
    shared: int = 0,
    orphans: int = 0,
    wait: float = 3,
    hide: bool = False,
) -> str:
    """Python code whose processes take memory, wait ``wait`` seconds, then end.

    The first process maps ``shared`` MiB of shared memory and fills
    ``parent`` MiB of its own, then starts ``children`` that each fill
    ``child`` MiB, and ``orphans`` that leave its session and lose their
    parent, each filling ``child`` MiB. With ``hide``, every process first
    stops others reading its memory map. It prints ``done`` if not stopped.
    """
    return f"""\
import ctypes, mmap, os, time  # {token}
if {hide}:
    ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)
if {shared}:
    block = mmap.mmap(-1, {shared} * 2**20, flags=mmap.MAP_SHARED)
    for n in range({shared}):
        block.write(b"s" * 2**20)
mine = bytearray(b"p") * ({parent} * 2**20)
kids = []
for n in range({children}):
    pid = os.fork()
    if pid == 0:
        held = bytearray(b"c") * ({child} * 2**20)
        time.sleep({wait})
        os._exit(0)
    kids.append(pid)
for n in range({orphans}):
    pid = os.fork()
    if pid == 0:
        os.setsid()
        if os.fork() == 0:
            held = bytearray(b"o") * ({child} * 2**20)
            time.sleep({wait})
            os._exit(0)
        os._exit(0)
    os.waitpid(pid, 0)
time.sleep({wait})
for pid in kids:
    os.waitpid(pid, 0)
print("done")
"""


class MemoryWatchTest(unittest.TestCase):
    """A running build is stopped once its processes together pass the limit."""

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

    def build(self, code: str, sandbox=None, timeout: float = 120):
        command = [sys.executable, "-c", code]
        if sandbox is not None:
            command = sandbox.command(command, Mounts(workspace=self.root, network=False))
        started = time.monotonic()
        result = _build(command, self.root, dict(os.environ), timeout, MEMORY)
        self.assertLess(time.monotonic() - started, PROMPTLY)
        return result

    def assert_stopped(self, code, output):
        self.assertIsNone(code)
        self.assertTrue(output.endswith(STOPPED), output)
        self.assertTrue(gone(self.token))

    def test_many_processes_past_the_limit_in_all_stop_the_build(self):
        # Four of 200 MiB, each under its own limit of 512 MiB.
        self.assert_stopped(*self.build(forker(self.token, children=4, child=200, wait=60)))

    def test_processes_under_the_limit_in_all_finish(self):
        self.assertEqual(self.build(forker(self.token, children=2, child=150)), (0, "done\n"))

    def test_pages_a_child_shares_with_its_parent_count_once(self):
        # Each process maps the parent's 250 MiB: 750 MiB by resident size,
        # 250 MiB by each one's share.
        code = forker(self.token, parent=250, children=2, child=0)
        self.assertEqual(self.build(code), (0, "done\n"))

    def test_shared_memory_counts(self):
        # Not counted by the limit on each process's private memory.
        self.assert_stopped(*self.build(forker(self.token, shared=640, wait=60)))

    def test_a_process_that_hides_its_memory_map_still_counts(self):
        code = forker(self.token, children=4, child=200, wait=60, hide=True)
        self.assert_stopped(*self.build(code))

    def test_the_time_limit_still_applies(self):
        code = f"import time; time.sleep(600)  # {self.token}"
        self.assertEqual(
            self.build(code, timeout=2), (None, "\nthe gate stopped the build after 2 seconds\n")
        )

    @needs_sandbox
    def test_in_the_sandbox_the_build_is_stopped(self):
        code = forker(self.token, children=4, child=200, wait=60, hide=True)
        self.assert_stopped(*self.build(code, sandbox=default_sandbox()))

    @needs_sandbox
    def test_in_the_sandbox_processes_that_leave_the_session_still_count(self):
        code = forker(self.token, orphans=3, child=200, wait=60)
        self.assert_stopped(*self.build(code, sandbox=default_sandbox()))


# A dbt Python model that starts ``children`` processes, each holding
# ``size`` bytes for a while, and waits for them.
FORKING_MODEL = """
def model(dbt, session):
    import os, time
    kids = []
    for n in range({children}):
        pid = os.fork()
        if pid == 0:
            held = bytearray(b"c") * {size}
            time.sleep(20)
            os._exit(0)
        kids.append(pid)
    for pid in kids:
        os.waitpid(pid, 0)
    return session.sql("select 1 as x")
"""


@needs_sandbox
class RealBuildTest(unittest.TestCase):
    """Real dbt builds in the sandbox whose Python model starts processes."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project"
        shutil.copytree(PROJECT, self.project)
        self.raw = self.root / "data"
        generate(11, 20, self.raw, self.root / "answers")

    def build(self, children: int):
        model = FORKING_MODEL.format(children=children, size=600 * MIB)
        (self.project / "models" / "forking.py").write_text(model, encoding="utf-8")
        return build_project(
            self.project,
            self.raw,
            self.root / "work",
            sandbox=default_sandbox(),
            timeout=300,
            memory=2 * GIB,
        )

    def test_a_model_whose_processes_pass_the_limit_together_fails_the_build(self):
        # Four of 600 MiB, each under its own limit of 2 GiB.
        code, run_results, output = self.build(4)
        self.assertIsNone(code)
        results, _ = check_build(code, run_results, load_declaration(DECLARATION), output)
        self.assertEqual((results[0].subject, results[0].status), ("project", FAIL))
        lines = results[0].detail.splitlines()
        self.assertEqual(lines[0], "dbt build was stopped by the gate before it finished")
        self.assertEqual(
            lines[-1],
            "the gate stopped the build: its processes held more than 2 GiB of memory together",
        )

    def test_a_model_whose_processes_stay_under_it_builds(self):
        code, run_results, output = self.build(1)
        self.assertEqual(code, 0, output[-2000:])
        statuses = {node["unique_id"]: node["status"] for node in run_results["results"]}
        self.assertEqual(statuses["model.demo.forking"], "success")


if __name__ == "__main__":
    unittest.main()
