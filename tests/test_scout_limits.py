"""Tests for the limits the scouts share.

Up to four scouts run at once, one per raw table. Together they may use
what one agent may: each is given an equal share of one agent's memory,
processes and disk, the disk read once before any starts.
"""

import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tenx import engineer
from tenx.engineer import AgentLimits, run_scouts
from tenx.gate import GIB
from tenx.ports import AgentRun
from tenx.sandbox import Unisolated


def tables(count: int) -> list[dict]:
    return [{"table": f"source.table_{n}", "file": f"table_{n}.csv"} for n in range(count)]


class SharedByScoutsTest(unittest.TestCase):
    """Every scout is given the share for the number that run at once."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name).resolve()

    def scouts(self, count: int) -> tuple[list[AgentLimits], mock.Mock]:
        given, lock = [], threading.Lock()

        def agent(folder, command, report, timeout, sandbox, seen, limits=None):
            with lock:
                given.append(limits)
            return AgentRun(0, None)

        with (
            mock.patch.object(engineer, "prepare_scout"),
            mock.patch.object(engineer, "run_agent", side_effect=agent),
            mock.patch.object(engineer, "build_memory", return_value=8 * GIB),
            mock.patch.object(engineer, "build_tasks", return_value=1024),
            mock.patch.object(engineer, "build_disk", return_value=4000) as disk,
        ):
            outcomes = run_scouts(
                self.out,
                self.out / "project",
                self.out / "raw",
                tables(count),
                self.out / "plugin",
                "claude",
                60,
                Unisolated(),
                self.out / "checks.json",
            )
        self.assertEqual(len(outcomes), count)
        return given, disk

    def test_four_tables_each_get_a_quarter(self):
        given, _ = self.scouts(4)
        self.assertEqual(given, [AgentLimits(2 * GIB, 256, 1000)] * 4)

    def test_two_tables_each_get_a_half(self):
        given, _ = self.scouts(2)
        self.assertEqual(given, [AgentLimits(4 * GIB, 512, 2000)] * 2)

    def test_six_tables_share_by_the_four_that_run_at_once(self):
        given, _ = self.scouts(6)
        self.assertEqual(given, [AgentLimits(2 * GIB, 256, 1000)] * 6)

    def test_one_table_keeps_a_whole_agents_limits(self):
        given, _ = self.scouts(1)
        self.assertEqual(given, [AgentLimits(8 * GIB, 1024, 4000)])

    def test_the_disk_is_read_once_for_all_of_them(self):
        _, disk = self.scouts(4)
        disk.assert_called_once_with(self.out)

    def test_no_tables_starts_no_scout(self):
        given, _ = self.scouts(0)
        self.assertEqual(given, [])


if __name__ == "__main__":
    unittest.main()
