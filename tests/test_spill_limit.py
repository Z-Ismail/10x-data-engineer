"""Tests for the limit on what DuckDB writes to disk in a gate build and a count.

Past its memory limit DuckDB writes its work to disk, by default up to 90%
of the free space there, so one query in a project's model or in a
contract's rule could fill the computer's disk. Each build and each count
tells DuckDB to write at most as much as the memory limit, and never more
than a quarter of the free space on the work folder's disk: half what the
build may write, so DuckDB refuses a query that spills too much before the
gate has to stop the whole build.

The sandboxed tests are skipped where bubblewrap cannot run, unless
TENX_REQUIRE_SANDBOX is set, as it is in CI; then they fail instead.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_counting import CountCase
from test_gate_memory import needs_sandbox

from demo.generate import generate
from tenx import gate
from tenx.contract import ContractError
from tenx.counting import count_kept
from tenx.gate import GIB, build_disk, build_project, spill_limit
from tenx.ports import KeptRows
from tenx.sandbox import default_sandbox

FIXTURES = Path(__file__).parent / "fixtures"
PROJECT = FIXTURES / "demo_project"
MIB = 2**20
# Finding 40 million distinct random numbers needs more than the 512 MiB
# DuckDB is given under a 2 GiB build limit, so DuckDB writes part of it to
# disk, far more than 64 MiB.
SPILLING_MODEL = (
    "select count(*) as n from (select distinct (random() * 1e12)::bigint from range(40000000))"
)


def free_disk(free: int):
    """Every disk reporting ``free`` bytes free to this process, whichever call reads it.

    A sandbox's in-memory folders, read through a process's root under
    /proc, are not disks and are left as they are.
    """
    real = os.statvfs

    def statvfs(path):
        found = real(path)
        if Path(path).is_relative_to("/proc"):
            return found
        blocks = free // found.f_frsize
        fields = list(found)
        # f_bfree and f_bavail; f_frsize stays the disk's own.
        fields[3], fields[4] = blocks, blocks
        return os.statvfs_result(fields)

    return mock.patch.object(os, "statvfs", statvfs)


class SpillLimitTest(unittest.TestCase):
    def test_the_memory_limit_when_the_disk_has_room(self):
        with free_disk(100 * GIB):
            self.assertEqual(spill_limit(4 * GIB, Path(".")), 4 * GIB)

    def test_a_quarter_of_the_free_space_when_the_disk_is_short(self):
        with free_disk(3 * GIB):
            self.assertEqual(spill_limit(4 * GIB, Path(".")), 768 * MIB)

    def test_exactly_four_times_the_memory_free_gives_the_memory(self):
        with free_disk(16 * GIB):
            self.assertEqual(spill_limit(4 * GIB, Path(".")), 4 * GIB)
        with free_disk(16 * GIB - 4 * MIB):
            self.assertEqual(spill_limit(4 * GIB, Path(".")), 4 * GIB - MIB)

    def test_half_what_a_build_may_write(self):
        with free_disk(128 * MIB):
            self.assertEqual(spill_limit(4 * GIB, Path(".")), 32 * MIB)
            self.assertEqual(build_disk(Path(".")), 64 * MIB)

    def test_nothing_when_the_disk_is_full(self):
        with free_disk(0):
            self.assertEqual(spill_limit(4 * GIB, Path(".")), 0)

    def test_the_free_space_is_read_from_the_folder_given(self):
        # Other tests write to the same disk meanwhile, so the free space is
        # read before and after the limit, until the two agree.
        with tempfile.TemporaryDirectory() as folder:
            for _ in range(20):
                before = shutil.disk_usage(folder).free
                limit = spill_limit(10**15, Path(folder))
                if shutil.disk_usage(folder).free == before:
                    break
            else:
                self.fail("the disk's free space changed on every one of 20 reads")
            self.assertLessEqual(limit, before // 4)
            self.assertGreater(limit, (before // 4) * 9 // 10)


class BuildCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = self.root / "project"
        shutil.copytree(PROJECT, self.project)
        self.raw = self.root / "data"
        generate(11, 20, self.raw, self.root / "answers")
        (self.project / "models" / "spilling.sql").write_text(SPILLING_MODEL, encoding="utf-8")

    def build(self, sandbox=None):
        return build_project(
            self.project, self.raw, self.root / "work", sandbox=sandbox, memory=2 * GIB
        )

    def build_past_the_spill_limit(self, sandbox=None):
        """A build whose spilling model needs far more than DuckDB may write.

        128 MiB free: the build may write 64 MiB and DuckDB 32 MiB. The
        gate's disk limit stays on, so DuckDB has to refuse first.
        """
        with free_disk(128 * MIB):
            return self.build(sandbox)

    def assert_spill_refused(self, code, run_results, output):
        self.assertEqual(code, 1, output[-2000:])
        nodes = {node["unique_id"]: node for node in run_results["results"]}
        self.assertEqual(nodes["model.demo.spilling"]["status"], "error")
        self.assertIn("max_temp_directory_size", nodes["model.demo.spilling"]["message"])


class RealBuildTest(BuildCase):
    """Real dbt builds, outside the sandbox."""

    def test_duckdb_is_told_the_limit(self):
        with free_disk(100 * GIB):
            code, _, output = self.build()
        self.assertEqual(code, 0, output[-2000:])
        profile = (self.root / "work" / "profiles" / "profiles.yml").read_text(encoding="utf-8")
        self.assertIn(
            "        memory_limit: '512MiB'\n        max_temp_directory_size: '2097152KiB'\n",
            profile,
        )

    def test_duckdb_is_told_half_the_build_limit_when_the_disk_is_short(self):
        with free_disk(128 * MIB), mock.patch.object(gate, "_build", return_value=(0, "")) as run:
            self.build()
        self.assertEqual(run.call_args.args[5], 64 * MIB)
        profile = (self.root / "work" / "profiles" / "profiles.yml").read_text(encoding="utf-8")
        self.assertIn("        max_temp_directory_size: '32768KiB'\n", profile)

    def test_a_query_that_spills_past_the_limit_fails_its_build(self):
        self.assert_spill_refused(*self.build_past_the_spill_limit())

    def test_duckdb_refuses_before_the_gate_has_to_stop_the_build(self):
        # The gate looking at the work folder fifty times as often as it does
        # used to stop this build first, while DuckDB was still under a limit
        # equal to the build's.
        for _ in range(3):
            with self.subTest(), mock.patch.object(gate, "DISK_CHECK_SECONDS", 0.01):
                shutil.rmtree(self.root / "work", ignore_errors=True)
                self.assert_spill_refused(*self.build_past_the_spill_limit())

    def test_a_query_that_spills_within_the_limit_builds(self):
        code, run_results, output = self.build()
        self.assertEqual(code, 0, output[-2000:])
        statuses = {node["unique_id"]: node["status"] for node in run_results["results"]}
        self.assertEqual(statuses["model.demo.spilling"], "success")


@needs_sandbox
class SandboxedBuildTest(BuildCase):
    def test_in_the_sandbox_a_query_that_spills_past_the_limit_fails(self):
        self.assert_spill_refused(*self.build_past_the_spill_limit(default_sandbox()))


# The same work as a contract's rule.
SPILLING_RULE = f"(SELECT n FROM ({SPILLING_MODEL})) > 0"
REFUSED = (
    r"(?s)^model stg_shop__orders: could not count the rows of shop\.orders: "
    r"Out of Memory Error.*max_temp_directory_size"
)


class CountTest(CountCase):
    """Counts outside the sandbox."""

    def test_duckdb_counts_with_the_limit(self):
        # A rule that holds only when DuckDB was told the limit leaves out every order.
        rule = "current_setting('max_temp_directory_size') = '32.0 MiB'"
        with free_disk(128 * MIB):
            counts = count_kept(self.with_rule(rule), self.raw, self.work, memory=GIB)
        self.assertEqual(counts["stg_shop__orders"], KeptRows(4, (("test_mode", 4),), 0))
        with free_disk(100 * GIB):
            counts = count_kept(self.with_rule(rule), self.raw, self.work, memory=GIB)
        self.assertEqual(counts["stg_shop__orders"], KeptRows(4, (("test_mode", 0),), 4))

    def test_a_rule_that_spills_past_the_limit_is_refused(self):
        with free_disk(128 * MIB), self.assertRaisesRegex(ContractError, REFUSED):
            count_kept(self.with_rule(SPILLING_RULE), self.raw, self.work, memory=2 * GIB)


@needs_sandbox
class SandboxedCountTest(CountCase):
    def test_in_the_sandbox_a_rule_that_spills_past_the_limit_is_refused(self):
        with free_disk(128 * MIB), self.assertRaisesRegex(ContractError, REFUSED):
            count_kept(
                self.with_rule(SPILLING_RULE),
                self.raw,
                self.work,
                default_sandbox(),
                memory=2 * GIB,
            )


if __name__ == "__main__":
    unittest.main()
