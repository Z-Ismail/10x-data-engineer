"""Tests for the limits a comparison's runs share while they run together.

A comparison runs several whole runs at once in one process. While they
run, each run's agents, builds and counting get an equal share of one
build's limits, and no more run at once than leave every agent 1 GiB of
memory, the least Claude Code is known to work under.
"""

import unittest
from unittest import mock

from tenx import compare
from tenx.compare import at_once
from tenx.gate import GIB


class AtOnceTest(unittest.TestCase):
    def at(self, whole, asked, agents=1):
        with mock.patch.object(compare, "build_memory", return_value=whole):
            return at_once(asked, agents)

    def test_not_asked_three_when_they_fit(self):
        self.assertEqual(self.at(4 * GIB, None), 3)
        self.assertEqual(self.at(32 * GIB, None, agents=4), 3)

    def test_not_asked_fewer_when_three_do_not_fit(self):
        # Four scouts a run on 4 GiB: one run leaves each scout 1 GiB.
        self.assertEqual(self.at(4 * GIB, None, agents=4), 1)
        self.assertEqual(self.at(8 * GIB, None, agents=4), 2)

    def test_asked_up_to_the_most(self):
        self.assertEqual(self.at(4 * GIB, 4), 4)
        self.assertEqual(self.at(32 * GIB, 8, agents=4), 8)
        self.assertEqual(self.at(4 * GIB, 1, agents=4), 1)

    def test_asked_past_the_most_is_refused_naming_the_most(self):
        with self.assertRaises(ValueError) as caught:
            self.at(4 * GIB, 5)
        # 4,294,967,296 / 5 = 858,993,459 bytes, 819 MiB.
        self.assertEqual(
            str(caught.exception),
            "5 runs at a time would leave each agent 819 MiB of memory, under the 1024 MiB "
            "it needs; this computer allows at most 4",
        )
        with self.assertRaises(ValueError) as caught:
            self.at(32 * GIB, 9, agents=4)
        # 34,359,738,368 / 9 / 4 = 954,437,176 bytes, 910 MiB.
        self.assertIn("each agent 910 MiB", str(caught.exception))
        self.assertIn("at most 8", str(caught.exception))

    def test_one_run_is_always_allowed(self):
        self.assertEqual(self.at(GIB + 1, None, agents=4), 1)
        self.assertEqual(self.at(GIB + 1, 1, agents=4), 1)
        with self.assertRaises(ValueError):
            self.at(GIB + 1, 2, agents=4)

    def test_every_run_leaves_each_agent_a_gibibyte(self):
        for whole in (4 * GIB, 5 * GIB + 7, 32 * GIB - 1, 100 * GIB):
            for agents in (1, 2, 3, 4):
                # The most allowed, found by asking for one more until refused.
                runs = 1
                while True:
                    try:
                        self.at(whole, runs + 1, agents)
                    except ValueError:
                        break
                    runs += 1
                with self.subTest(whole=whole, agents=agents):
                    self.assertGreaterEqual(whole // runs // agents, GIB)
                    self.assertLess(whole // (runs + 1) // agents, GIB)

    def test_a_number_that_is_not_a_whole_number_of_at_least_one_is_refused(self):
        for asked in (0, -1, 1.5, True, "2"):
            with self.subTest(asked=asked), self.assertRaises(ValueError):
                self.at(4 * GIB, asked)


if __name__ == "__main__":
    unittest.main()
