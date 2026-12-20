"""Real dbt builds in the sandbox whose Python model starts many processes.

As an ordinary user (as in CI) the sandbox's process limit refuses the
model's processes and the model fails; as root, where the kernel does not
apply that limit, the gate stops the build. Either way the build fails and
the gate says why; a model that starts a few processes still builds.

Skipped where bubblewrap cannot run, unless TENX_REQUIRE_SANDBOX is set, as
it is in CI; then they fail instead.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from test_gate_memory import DECLARATION, PROJECT, needs_sandbox
from test_gate_sandbox import own_user_namespace

from demo.generate import generate
from tenx.gate import FAIL, build_project, check_build, load_declaration
from tenx.sandbox import default_sandbox

TASKS = 64
# A dbt Python model that starts ``children`` processes that wait, and
# waits for them.
STARTING_MODEL = """
def model(dbt, session):
    import os, time
    kids = []
    for n in range({children}):
        pid = os.fork()
        if pid == 0:
            time.sleep(20)
            os._exit(0)
        kids.append(pid)
    for pid in kids:
        os.waitpid(pid, 0)
    return session.sql("select 1 as x")
"""


@needs_sandbox
class RealBuildTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project"
        shutil.copytree(PROJECT, self.project)
        self.raw = self.root / "data"
        generate(11, 20, self.raw, self.root / "answers")

    def build(self, children: int):
        model = STARTING_MODEL.format(children=children)
        (self.project / "models" / "starting.py").write_text(model, encoding="utf-8")
        return build_project(
            self.project,
            self.raw,
            self.root / "work",
            sandbox=default_sandbox(),
            timeout=300,
            tasks=TASKS,
        )

    def test_a_model_that_starts_too_many_processes_fails_the_build(self):
        code, run_results, output = self.build(200)
        results, _ = check_build(code, run_results, load_declaration(DECLARATION), output)
        self.assertEqual((results[0].subject, results[0].status), ("project", FAIL))
        if not own_user_namespace():
            self.assertIsNone(code)
            self.assertEqual(
                results[0].detail.splitlines()[-1],
                f"the gate stopped the build: it ran more than {TASKS} processes and threads "
                "at once",
            )
        else:
            self.assertEqual(code, 1, output[-2000:])
            statuses = {node["unique_id"]: node["status"] for node in run_results["results"]}
            self.assertEqual(statuses["model.demo.starting"], "error")
            self.assertIn("Resource temporarily unavailable", output)

    def test_a_model_that_starts_a_few_builds(self):
        code, run_results, output = self.build(4)
        self.assertEqual(code, 0, output[-2000:])
        statuses = {node["unique_id"]: node["status"] for node in run_results["results"]}
        self.assertEqual(statuses["model.demo.starting"], "success")


if __name__ == "__main__":
    unittest.main()
