"""What the pipeline needs from a platform, named for the capability, not the tool.

The steps of a run talk to these interfaces only. Each interface has one or
more adapters that do the work on a particular platform: today DuckDB and
dbt for sources, builds and checks, and Claude Code for agents. Another
platform is a new adapter; the steps do not change.

An adapter states what it can do with ``capabilities()``. Asking for
something it cannot do raises ``UnsupportedCapability``, whose message says
so in plain words, rather than failing part way through.

This module imports nothing that reaches a database or a transform tool, so
that the code built on it cannot reach one by accident.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

from tenx.sandbox import Mounts, Sandbox

__all__ = [
    "BUILD",
    "BUILD_RECORD",
    "COUNT_KEPT",
    "OVERLAP",
    "PREPARE",
    "PROFILE",
    "RUN_AGENT",
    "SCAFFOLD",
    "STRUCTURED_ANSWER",
    "VALIDATE",
    "AgentBackend",
    "AgentRun",
    "BuildResult",
    "CheckResult",
    "KeptRows",
    "Mounts",
    "PlatformError",
    "Role",
    "Sandbox",
    "SourceProfiler",
    "TransformEngine",
    "UnsupportedCapability",
    "ValidationReport",
    "Validator",
    "require",
]

# Capabilities, each named for what it does, so that a refusal reads as a sentence.
PROFILE = "profile sources"
OVERLAP = "compare columns across tables"
SCAFFOLD = "scaffold a project"
BUILD = "build a project"
VALIDATE = "validate a project"
RUN_AGENT = "run an agent"
STRUCTURED_ANSWER = "give a structured answer"
COUNT_KEPT = "count the rows a spec keeps"
# An engine that can make a project it did not scaffold buildable by an
# agent in its own folder has a method prepare(project, raw) -> changed files.
PREPARE = "prepare an existing project for an agent's builds"
# A validator that keeps what its first build wrote about itself (results,
# log) has a method build_record(workdir) -> {name: path}.
BUILD_RECORD = "keep a record of its build"


class UnsupportedCapability(Exception):
    """An adapter was asked for something its platform cannot do."""

    def __init__(self, capability: str, implementation: str) -> None:
        super().__init__(f"{implementation} cannot {capability}")
        self.capability = capability
        self.implementation = implementation


class PlatformError(Exception):
    """An adapter could not do what it was asked, for the reason given.

    Adapters raise this in place of their platform's own errors, so that the
    code calling them need not know which platform it is.
    """


class AgentDidNotStart(PlatformError):
    """An agent ended at once, having written nothing, so nothing came of it.

    A measurement keeps no result for such a call: it says only that the
    computer could not start the agent, not how well the agent works.
    """


def require(port: object, capability: str) -> None:
    """Refuse, with the reason, unless ``port`` declares ``capability``."""
    if capability not in port.capabilities():
        raise UnsupportedCapability(capability, port.name)


@dataclass(frozen=True)
class Role:
    """One agent of the add-on, and how it is started."""

    name: str
    agent: str
    prompt: str
    allowed_tools: tuple[str, ...]
    max_turns: int
    json_schema: dict | None = None
    # The kind of agent the spending policy caps it as; its name when not given.
    kind: str | None = None

    @property
    def budget_kind(self) -> str:
        return self.kind or self.name


def _duration(seconds: float) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        minutes = int(seconds // 60)
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    return f"{seconds:g} seconds"


# An agent that ends this soon after it was started, having written nothing,
# did not start: Claude Code that cannot start ends within half a second,
# and one that can, even when it then fails, writes its report first.
START_SECONDS = 2.0
# The outcome recorded for such an agent.
DID_NOT_START = "did not start"


@dataclass(frozen=True)
class AgentRun:
    """How one agent session ended, and what it reported."""

    exit_code: int | None
    report: dict | None
    timed_out_after: float | None = None
    message: str = ""
    # Why the runner stopped the session at one of its limits, if it did.
    stopped: str = ""
    # How long it ran, in seconds, and whether it wrote anything as its
    # report, when the runner knows. Two runs that ended alike are equal
    # however long each took.
    ran_for: float | None = field(default=None, compare=False)
    wrote: bool = True

    @property
    def did_not_start(self) -> bool:
        """True if it ended on its own at once, having written nothing."""
        return (
            self.report is None
            and self.timed_out_after is None
            and not self.stopped
            and not self.wrote
            and self.ran_for is not None
            and self.ran_for < START_SECONDS
        )

    @property
    def missing(self) -> str:
        """The outcome to record when the session left no report."""
        if self.timed_out_after is not None:
            return "timed out"
        if self.stopped:
            return "stopped"
        return DID_NOT_START if self.did_not_start else "no report"

    def describe(self) -> str:
        if self.timed_out_after is not None:
            return f"stopped: did not finish within {_duration(self.timed_out_after)}"
        if self.stopped:
            return f"stopped: {self.stopped}"
        reason = f": {self.message}" if self.message else ""
        if self.did_not_start:
            return (
                f"did not start: it ended after {self.ran_for:.2f} s and wrote nothing "
                f"(exit {self.exit_code}{reason})"
            )
        if self.report is None:
            return f"exited {self.exit_code} without a report{reason}"
        outcome = self.report.get("subtype") or "unknown"
        turns = self.report.get("num_turns")
        detail = f"{outcome} after {turns} turns" if turns is not None else outcome
        return f"{detail} (exit {self.exit_code})"


@dataclass(frozen=True)
class CheckResult:
    """One check of a validation: what was checked, on what, and how it went."""

    check: str
    subject: str
    status: str
    detail: str
    facts: dict = field(default_factory=dict)
    # What an agent may be told of this check, beyond its name, subject and
    # status. A validator says so for each check; None tells an agent nothing
    # more, so a validator that says nothing shows nothing.
    feedback: str | None = None


@dataclass(frozen=True)
class ValidationReport:
    """Every check of one validation, its verdict, and the report as text."""

    results: tuple[CheckResult, ...]
    passed: bool
    text: str


@dataclass(frozen=True)
class KeptRows:
    """What a model keeps of its source: the rows, those each rule leaves out, the rest."""

    source_rows: int
    excluded: tuple[tuple[str, int], ...]
    kept: int


@dataclass(frozen=True)
class BuildResult:
    """What one build of a project gave: its exit status, results and output.

    The exit status is None for a build stopped at its time or disk limit.
    """

    exit_code: int | None
    results: dict | None
    output: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


@runtime_checkable
class SourceProfiler(Protocol):
    """Describes raw sources: one profile per table, and values tables share."""

    name: str

    def capabilities(self) -> frozenset[str]: ...

    def profile(self, raw: Path, out: Path) -> list[dict]:
        """Profile every table under ``raw``, write the profiles to ``out``, return them."""
        ...

    def overlap(self, raw: Path, out: Path) -> dict:
        """Compare columns across the tables under ``raw``; write the report to ``out``."""
        ...

    def count_kept(
        self,
        contract: dict,
        raw: Path,
        workdir: Path,
        sandbox: Sandbox | None = None,
        hidden: tuple[Path, ...] = (),
    ) -> dict[str, KeptRows]:
        """Count, apart from the run, what each model of a checked contract keeps."""
        ...


@runtime_checkable
class TransformEngine(Protocol):
    """Turns a project of models into tables."""

    name: str

    def capabilities(self) -> frozenset[str]: ...

    def scaffold(self, project: Path, raw: Path) -> None:
        """Write an empty project in ``project`` that reads the raw files under ``raw``."""
        ...

    def build(
        self,
        project: Path,
        raw: Path,
        workdir: Path,
        sandbox: Sandbox | None = None,
        hidden: tuple[Path, ...] = (),
    ) -> BuildResult:
        """Build the project from nothing into ``workdir``, in ``sandbox`` if given."""
        ...

    # An engine with PREPARE also has:
    # def prepare(self, project: Path, raw: Path) -> list[str]
    # making a project it did not scaffold buildable by an agent in that
    # folder, and naming the files it changed.


@runtime_checkable
class Validator(Protocol):
    """Decides, in code, whether a built project does what was declared."""

    name: str

    def capabilities(self) -> frozenset[str]: ...

    def validate(
        self,
        project: Path,
        raw: Path,
        declaration: Path,
        workdir: Path,
        sandbox: Sandbox | None = None,
        hidden: tuple[Path, ...] = (),
    ) -> ValidationReport:
        """Build the project afresh and run every declared check on it."""
        ...

    # A validator with BUILD_RECORD also has:
    # def build_record(self, workdir: Path) -> dict[str, Path]
    # naming each file its first build in workdir wrote about itself.


@runtime_checkable
class AgentBackend(Protocol):
    """Runs one agent session in a folder and returns what it reported."""

    name: str

    def capabilities(self) -> frozenset[str]: ...

    def run(
        self,
        role: Role,
        workspace: Path,
        report_file: Path,
        timeout: float,
        sandbox: Sandbox | None = None,
        mounts: Mounts | None = None,
    ) -> AgentRun:
        """Run ``role`` in ``workspace``; keep its report in ``report_file``."""
        ...
