"""Real dbt builds under the gate's disk limit.

A model that writes a table larger than the limit fails its build with
"File too large", and a model that writes many files of its own into the
build's folder is stopped; the reference project still builds. Free space
is faked at ``os.statvfs`` so that the limit is small.

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import shutil
import tempfile
import time
import unittest
from pathlib import Path

from test_gate_memory import needs_sandbox
from test_spill_limit import free_disk

from demo.generate import generate
from tenx.gate import (
    DATABASE_FILE,
    FAIL,
    GIB,
    build_project,
    check_build,
    load_declaration,
    size_text,
)
from tenx.sandbox import default_sandbox

FIXTURES = Path(__file__).parent / "fixtures"
PROJECT = FIXTURES / "demo_project"
DECLARATION = FIXTURES / "demo_gate.json"
MIB = 2**20
# 64 MiB free: a build may write 32 MiB.
FREE = 64 * MIB
LIMIT = FREE // 2
STOPPED = f"the gate stopped the build: it wrote more than {size_text(LIMIT)} to its work folder\n"
# About 95 MiB in DuckDB's file, measured.
LARGE_TABLE = "select range as i, repeat('x', 100) || range as s from range(5000000)"
# Writes 1 MiB files beside the build's database, twice the limit, then waits.
FILE_WRITER = """
import os, time


def model(dbt, session):
    path = session.execute(
        "select path from duckdb_databases() where database_name = current_database()"
    ).fetchone()[0]
    folder = os.path.dirname(path)
    for n in range(64):
        with open(os.path.join(folder, f"part{n}.bin"), "wb") as out:
            out.write(os.urandom(2**20))
    time.sleep(600)
    return session.sql("select 1 as x")
"""
# The build must be stopped well before this.
PROMPTLY = 60.0


class BuildCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project"
        shutil.copytree(PROJECT, self.project)
        self.raw = self.root / "data"
        generate(11, 20, self.raw, self.root / "answers")

    def add_model(self, name: str, text: str) -> None:
        (self.project / "models" / name).write_text(text, encoding="utf-8")

    def build(self, sandbox=None, free: int = FREE):
        with free_disk(free):
            return build_project(
                self.project, self.raw, self.root / "work", sandbox=sandbox, timeout=300
            )

    def assert_too_large(self, code, run_results, output):
        # The database stops at the limit and its write fails. With dbt's own
        # files the folder has then passed the limit too, so the gate may
        # stop the build before it records the failure: either fails it.
        self.assertLessEqual((self.root / "work" / DATABASE_FILE).stat().st_size, LIMIT)
        results, _ = check_build(code, run_results, load_declaration(DECLARATION), output)
        self.assertEqual((results[0].subject, results[0].status), ("project", FAIL))
        if code is None:
            self.assertIsNone(run_results)
            self.assertTrue(output.endswith(STOPPED), output[-2000:])
            return
        self.assertEqual(code, 1, output[-2000:])
        nodes = {node["unique_id"]: node for node in run_results["results"]}
        self.assertEqual(nodes["model.demo.large"]["status"], "error")
        self.assertIn("File too large", nodes["model.demo.large"]["message"])
        self.assertIn("model.demo.large: error", results[0].detail)

    def assert_stopped(self, sandbox=None):
        self.add_model("writer.py", FILE_WRITER)
        started = time.monotonic()
        code, run_results, output = self.build(sandbox)
        self.assertLess(time.monotonic() - started, PROMPTLY)
        self.assertEqual((code, run_results), (None, None))
        self.assertTrue(output.endswith(STOPPED), output[-2000:])


class RealBuildTest(BuildCase):
    """Outside the sandbox."""

    def test_a_table_past_the_limit_fails_its_build(self):
        self.add_model("large.sql", LARGE_TABLE)
        self.assert_too_large(*self.build())

    def test_the_same_table_builds_with_room(self):
        self.add_model("large.sql", LARGE_TABLE)
        code, run_results, output = self.build(free=100 * GIB)
        self.assertEqual(code, 0, output[-2000:])
        statuses = {node["unique_id"]: node["status"] for node in run_results["results"]}
        self.assertEqual(statuses["model.demo.large"], "success")

    def test_a_model_writing_files_past_the_limit_is_stopped(self):
        self.assert_stopped()


@needs_sandbox
class SandboxedBuildTest(BuildCase):
    def test_in_the_sandbox_a_table_past_the_limit_fails(self):
        self.add_model("large.sql", LARGE_TABLE)
        self.assert_too_large(*self.build(default_sandbox()))

    def test_in_the_sandbox_a_model_writing_files_is_stopped(self):
        self.assert_stopped(default_sandbox())


if __name__ == "__main__":
    unittest.main()
