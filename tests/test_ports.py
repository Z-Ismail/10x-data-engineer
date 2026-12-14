import unittest
from pathlib import Path

from tenx import engineer, ports
from tenx.ports import (
    OVERLAP,
    PROFILE,
    START_SECONDS,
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

    def test_an_agent_that_ended_at_once_having_written_nothing_did_not_start(self):
        error = "error: Failed to start HTTP Client thread: EAGAIN"
        agent = AgentRun(1, None, message=error, ran_for=0.29, wrote=False)
        self.assertTrue(agent.did_not_start)
        self.assertEqual(agent.missing, "did not start")
        self.assertEqual(
            agent.describe(),
            "did not start: it ended after 0.29 s and wrote nothing "
            "(exit 1: error: Failed to start HTTP Client thread: EAGAIN)",
        )
        self.assertEqual(
            AgentRun(134, None, ran_for=0.04, wrote=False).describe(),
            "did not start: it ended after 0.04 s and wrote nothing (exit 134)",
        )

    def test_only_an_agent_that_ended_on_its_own_at_once_with_nothing_did_not_start(self):
        started = {"exit_code": 1, "report": None, "ran_for": 0.5, "wrote": False}
        cases = {
            # It wrote something, even what is not a report.
            "wrote": ({"wrote": True}, "no report"),
            # It ran for the whole limit, or longer.
            "at the limit": ({"ran_for": START_SECONDS}, "no report"),
            "after the limit": ({"ran_for": 30.0}, "no report"),
            # The runner did not say how long it ran.
            "time unknown": ({"ran_for": None}, "no report"),
            # The runner ended it.
            "timed out": ({"timed_out_after": 0.5}, "timed out"),
            "stopped": ({"stopped": "it wrote more than 1 MiB to its folders"}, "stopped"),
            "reported": ({"report": {"subtype": "success"}}, "no report"),
        }
        for name, (change, missing) in cases.items():
            with self.subTest(name):
                agent = AgentRun(**{**started, **change})
                self.assertFalse(agent.did_not_start)
                self.assertEqual(agent.missing, missing)
                self.assertNotIn("did not start", agent.describe())
        just_under = AgentRun(**{**started, "ran_for": START_SECONDS - 0.01})
        self.assertTrue(just_under.did_not_start)

    def test_runs_that_ended_alike_are_equal_however_long_each_took(self):
        self.assertEqual(AgentRun(0, {}, ran_for=0.1144), AgentRun(0, {}, ran_for=0.1143))
        self.assertNotEqual(AgentRun(1, None, wrote=False), AgentRun(1, None, wrote=True))

    def test_the_usage_row_of_an_agent_that_did_not_start_says_so(self):
        agent = AgentRun(1, None, ran_for=0.3, wrote=False)
        row = engineer._role_usage(engineer.ENGINEER, agent)
        self.assertEqual(row.outcome, "did not start")
        self.assertIsNone(row.cost_usd)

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
