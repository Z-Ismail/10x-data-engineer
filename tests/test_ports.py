import unittest
from pathlib import Path

from tenx import engineer, ports
from tenx.ports import (
    OVERLAP,
    PROFILE,
    AgentBackend,
    AgentRun,
    BuildResult,
    SourceProfiler,
    TransformEngine,
    UnsupportedCapability,
    Validator,
    require,
)


class ProfilesOnly:
    """A profiler for a platform that cannot compare columns across tables."""

    name = "flat files"

    def capabilities(self) -> frozenset[str]:
        return frozenset({PROFILE})

    def profile(self, raw: Path, out: Path) -> list[dict]:
        return []

    def overlap(self, raw: Path, out: Path) -> dict:
        require(self, OVERLAP)
        return {}

    def count_kept(self, contract, raw, workdir, sandbox=None, hidden=()) -> dict:
        require(self, ports.COUNT_KEPT)
        return {}


class NoMethods:
    name = "nothing"

    def capabilities(self) -> frozenset[str]:
        return frozenset()


class CapabilityTest(unittest.TestCase):
    def test_missing_capability_is_refused_with_the_reason(self):
        profiler = ProfilesOnly()
        self.assertEqual(profiler.profile(Path("raw"), Path("out")), [])
        with self.assertRaises(UnsupportedCapability) as caught:
            profiler.overlap(Path("raw"), Path("out"))
        self.assertEqual(str(caught.exception), "flat files cannot compare columns across tables")
        self.assertEqual(caught.exception.capability, OVERLAP)
        self.assertEqual(caught.exception.implementation, "flat files")

    def test_declared_capability_passes(self):
        require(ProfilesOnly(), PROFILE)

    def test_capability_names_are_distinct(self):
        names = [
            ports.PROFILE,
            ports.OVERLAP,
            ports.SCAFFOLD,
            ports.BUILD,
            ports.VALIDATE,
            ports.RUN_AGENT,
            ports.STRUCTURED_ANSWER,
            ports.COUNT_KEPT,
            ports.BUILD_RECORD,
        ]
        self.assertEqual(len(set(names)), len(names))


class ProtocolTest(unittest.TestCase):
    def test_a_profiler_written_elsewhere_satisfies_the_interface(self):
        self.assertIsInstance(ProfilesOnly(), SourceProfiler)

    def test_an_object_without_the_methods_does_not(self):
        for interface in (SourceProfiler, TransformEngine, Validator, AgentBackend):
            with self.subTest(interface=interface.__name__):
                self.assertNotIsInstance(NoMethods(), interface)


class SharedTypesTest(unittest.TestCase):
    def test_the_runner_uses_the_same_types(self):
        self.assertIs(engineer.AgentRun, AgentRun)
        self.assertIs(engineer.Role, ports.Role)
        self.assertIsInstance(engineer.ENGINEER, ports.Role)

    def test_agent_run_descriptions(self):
        self.assertEqual(
            AgentRun(None, None, timed_out_after=1800).describe(),
            "stopped: did not finish within 30 minutes",
        )
        self.assertEqual(
            AgentRun(None, None, timed_out_after=2.5).describe(),
            "stopped: did not finish within 2.5 seconds",
        )
        self.assertEqual(
            AgentRun(1, None, message="boom").describe(), "exited 1 without a report: boom"
        )
        self.assertEqual(
            AgentRun(0, {"subtype": "success", "num_turns": 7}).describe(),
            "success after 7 turns (exit 0)",
        )

    def test_an_agent_stopped_at_a_limit_says_which(self):
        stopped = AgentRun(-9, None, stopped="it ran more than 1,024 processes and threads at once")
        self.assertEqual(
            stopped.describe(), "stopped: it ran more than 1,024 processes and threads at once"
        )

    def test_what_is_recorded_for_an_agent_without_a_report(self):
        self.assertEqual(AgentRun(None, None, timed_out_after=60).missing, "timed out")
        self.assertEqual(AgentRun(-9, None, stopped="its processes held more").missing, "stopped")
        self.assertEqual(AgentRun(1, None, message="boom").missing, "no report")

    def test_the_usage_row_of_a_stopped_agent_says_stopped(self):
        agent = AgentRun(-9, None, stopped="its processes held more than 4 GiB of memory together")
        row = engineer._role_usage(engineer.ENGINEER, agent)
        self.assertEqual((row.role, row.outcome, row.cost_usd), ("engineer", "stopped", None))

    def test_build_result_ok_only_on_exit_zero(self):
        self.assertTrue(BuildResult(0, None, "").ok)
        self.assertFalse(BuildResult(1, {}, "error").ok)
        self.assertFalse(BuildResult(2, None, "").ok)


class FeedbackDefaultTest(unittest.TestCase):
    def test_a_check_says_nothing_to_agents_unless_its_validator_says_so(self):
        self.assertIsNone(ports.CheckResult("rows", "m", "fail", "4 rows, 5 expected").feedback)


if __name__ == "__main__":
    unittest.main()
