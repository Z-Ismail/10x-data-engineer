"""Run the build or operate workflow as a graph that is saved after every step and resumed.

    python -m tenx.run run --raw <folder> --goal <file> --checks <file> --out <folder>
    python -m tenx.run diagnose --project <folder> --raw <folder> --goal <file> \
        --checks <file> --out <folder> [--fixes N]
    python -m tenx.run resume --out <folder>
    python -m tenx.run status --out <folder>
    python -m tenx.run approve --out <folder> [--contract <file>]
    python -m tenx.run reject --out <folder> [--reason <text>]

``run`` does what ``python -m tenx.engineer`` does (profile the raw files,
compare their columns, the cross-source agent, the engineer, then the gate;
with ``--architect``, the architect agent writes a spec before the engineer;
if the gate fails the project, the engineer repairs it up to twice unless
``--repairs`` says otherwise)
as steps of a graph whose state is saved in ``<out>/checkpoints.sqlite``
after each one. If the run stops part way, because the process was killed
or a step failed, ``resume`` carries on from the step it was in: finished
steps are not run again, and an agent call that finished before the stop is
used rather than made again. ``status`` says where a run is.

With ``--reviewer``, a project the gate passes is read by the reviewer agent,
which advises on what the checks cannot see; its advice is kept as
``REVIEW.md`` and changes neither the run's status nor its exit status.

``diagnose`` checks a project that already exists instead of building one:
it copies the project into the run's folder (the project itself is never
written), has the gate build and check the copy, and if the gate fails it,
the diagnostics agent reads the project, the checks' feedback and the
build's own records and says why, as ``DIAGNOSIS.md``. The agent can read
files but not change them; its diagnosis is advice and changes neither the
run's status nor its exit status.

With ``--fixes N`` the engineer then fixes the run's copy of a project the
gate failed, given what the gate found and the diagnosis, and the gate
checks the fix; up to N fixes, each made only while the last one failed
fewer checks than the one before. The project itself is still never
written: the run proposes the fix as ``FIX.diff``, to review and apply
yourself, and its status and exit status are then the fix's.

With ``--review-spec`` (and ``--architect``) the run waits after the spec is
written. ``approve`` carries it on with that spec, or with ``--contract``,
a contract of your own (the architect's is ``contract.json`` beside its
``SPEC.md``), which is checked and counted as the architect's is; ``reject``
stops it before the engineer starts.

Every agent call reserves its spending cap first, and the run stops before a
call that would take it past the policy's ceiling (US$2.00 unless ``--policy``
gives another). Agents and the gate's builds run in the sandbox, as with
``tenx.engineer``.

Exit status: 0 passed, 1 failed the gate, 2 refused or stopped by an error
(resume tries the step again), 3 stopped by the budget, the platform or a
rejected spec, 4 waiting for approval of the spec.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from dataclasses import replace
from pathlib import Path

from langgraph.types import Command

from tenx import policy as spending
from tenx.adapters.duckdb import DbtDuckDB, DuckDBGate, DuckDBProfiler
from tenx.backends.claude_code import ClaudeCode
from tenx.domain import MAX_REPAIRS, CostRecord, EngineeringRequest, ResourceBudget
from tenx.engineer import (
    ARCHITECT,
    CROSS_SOURCE,
    DIAGNOSTICS,
    ENGINEER,
    PLUGIN_COPY_DIR,
    PLUGIN_DIR,
    REVIEWER,
    TIMEOUT_MINUTES,
    EngineerError,
    mounts,
    stage_plugin,
)
from tenx.gate import GateError, load_declaration
from tenx.graph.build import (
    CHECKPOINT_FILE,
    GATE_REPORT_FILE,
    USAGE_FILE,
    Toolkit,
    build_graph,
    config,
)
from tenx.graph.build import ledger as run_ledger
from tenx.graph.checkpoints import open_checkpoints
from tenx.ledger import render as render_usage
from tenx.policy import Budget, Policy, PolicyError
from tenx.ports import DID_NOT_START, START_SECONDS, PlatformError
from tenx.sandbox import Sandbox, SandboxError, default_sandbox

EXIT = {"passed": 0, "failed": 1, "stopped": 3}
# Repairs on the command line unless turned off: measured on 2026-11-11 to
# raise the engineer's pass rate and lower its cost per pass. The library
# function keeps none, so comparisons measure what they ask for.
DEFAULT_REPAIRS = 2
WAITING = 4
ROLES = {
    "cross-source": CROSS_SOURCE,
    "architect": ARCHITECT,
    "engineer": ENGINEER,
    "reviewer": REVIEWER,
    "diagnostics": DIAGNOSTICS,
}


class RunError(Exception):
    """The run cannot start or resume, for the reason given."""


def toolkit(
    request: EngineeringRequest,
    claude: str,
    sandbox: Sandbox,
    budget: Budget,
    hide: tuple[Path, ...] = (),
) -> Toolkit:
    """The DuckDB, dbt and Claude Code ports a run works through.

    ``hide`` names more paths that no agent and no build of the validator
    may see, beside the run's folder, the add-on and the declaration.
    """
    out = Path(request.out)
    plugin = out / PLUGIN_COPY_DIR
    if not plugin.is_dir():
        stage_plugin(plugin)
    checks = Path(request.declaration)

    def seen(workspace: Path, raw: bool):
        shown = mounts(workspace, out, checks, claude, raw=Path(request.raw) if raw else None)
        return replace(shown, hidden=(*shown.hidden, *hide))

    return Toolkit(
        profiler=DuckDBProfiler(),
        engine=DbtDuckDB(),
        validator=DuckDBGate(),
        backend=ClaudeCode(claude, plugin, budget.policy),
        sandbox=sandbox,
        roles=ROLES,
        mounts=seen,
        plugin=plugin,
        hidden=(PLUGIN_DIR, out, *hide),
        budget=budget,
        timeout=TIMEOUT_MINUTES * 60,
    )


def _claude(claude: str) -> str:
    found = shutil.which(claude)
    if found is None:
        raise RunError(f"{claude} was not found; install Claude Code and sign in first")
    return found


def restored(state: dict, roles: dict) -> Budget:
    """The run's budget with every call it settled before it stopped put back."""
    budget = Budget(ResourceBudget.load(state["budget"]).to_policy())
    for value in state.get("costs") or []:
        cost = CostRecord.load(value)
        known = cost.estimated_usd if cost.cost_basis != "unknown" else None
        kind = roles[cost.node].budget_kind if cost.node in roles else cost.node
        budget.restore(cost.role, kind, cost.reserved_usd, known, cost.did_not_start)
    return budget


def _invoke(request: EngineeringRequest, start: dict | Command | None, kit: Toolkit) -> dict:
    with open_checkpoints(Path(request.out) / CHECKPOINT_FILE) as saver:
        app = build_graph(kit).compile(checkpointer=saver)
        return app.invoke(start, config(request.run_id), durability="sync")


def start(
    raw: Path,
    goal: Path,
    checks: Path,
    out: Path,
    cross_source: bool = True,
    rules: Policy | None = None,
    sandbox: Sandbox | None = None,
    claude: str = "claude",
    repairs: int = 0,
    architect: bool = False,
    review_spec: bool = False,
    reviewer: bool = False,
) -> dict:
    """Check the inputs, then run the graph from its first step. Returns the final state.

    ``repairs`` is how many times the engineer may repair a project the gate
    fails, given what the gate found; none by default. ``architect`` has the
    architect agent write a spec for the engineer first, and ``review_spec``
    has the run wait for a person to approve it (see ``approve``). ``reviewer``
    has the reviewer agent advise on a project the gate passes.
    """
    asked = {
        "cross_source": cross_source,
        "repairs": repairs,
        "architect": architect,
        "review_spec": review_spec,
        "reviewer": reviewer,
    }
    return _begin(raw, goal, checks, out, rules, sandbox, claude, asked)


def diagnose(
    project: Path,
    raw: Path,
    goal: Path,
    checks: Path,
    out: Path,
    rules: Policy | None = None,
    sandbox: Sandbox | None = None,
    claude: str = "claude",
    hide: tuple[Path, ...] = (),
    fixes: int = 0,
    skip_diagnosis: bool = False,
) -> dict:
    """Check an existing project, and diagnose it if it fails. Returns the final state.

    ``project`` is copied into the run's folder and never written; ``goal``
    says what it was built for, and ``checks`` is the gate's declaration.
    ``hide`` names more paths the agent and the gate's builds must not see,
    such as the folder the project came from; a resume does not keep them.
    ``fixes`` is how many times the engineer may fix the run's copy of a
    failed project; none by default. ``skip_diagnosis`` leaves the
    diagnostics agent out, so a fix is made from the checks' findings alone;
    it is for measuring what the diagnosis adds, and a resume keeps it.
    """
    project = Path(project)
    if not (project / "dbt_project.yml").is_file():
        raise RunError(f"{project} is not a project folder with a dbt_project.yml")
    asked = {
        "workflow": "operate",
        "project": str(project.resolve()),
        "cross_source": False,
        "repairs": fixes,
        "skip_diagnosis": skip_diagnosis,
    }
    return _begin(raw, goal, checks, out, rules, sandbox, claude, asked, hide)


def _begin(raw, goal, checks, out, rules, sandbox, claude, asked: dict, hide=()) -> dict:
    if not (PLUGIN_DIR / "agents" / "engineer.md").is_file():
        raise RunError(f"the agent definitions are not in {PLUGIN_DIR}; run from a clone")
    load_declaration(checks)
    out = Path(out)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise RunError(f"{out} must be empty; resume a stopped run with: resume --out {out}")
    claude = _claude(claude)
    sandbox = sandbox or default_sandbox()
    for path, what in ((raw, "folder of raw files"), (goal, "goal")):
        if not Path(path).exists():
            raise RunError(f"the {what} {path} does not exist")
    out.mkdir(parents=True, exist_ok=True)
    request = EngineeringRequest(
        run_id=out.resolve().name,
        raw=str(Path(raw).resolve()),
        goal=str(Path(goal).resolve()),
        declaration=str(Path(checks).resolve()),
        out=str(out.resolve()),
        isolation="unisolated" if sandbox.name == "none" else "bubblewrap",
        **asked,
    )
    budget = Budget(rules)
    begin = {
        "run_id": request.run_id,
        "request": request.dump(),
        "budget": ResourceBudget.of(budget.policy).dump(),
    }
    # A path that does not exist holds nothing to hide, and cannot be masked.
    hidden = tuple(Path(path).resolve() for path in hide if Path(path).exists())
    return _invoke(request, begin, toolkit(request, claude, sandbox, budget, hidden))


def saved(out: Path) -> tuple[dict, tuple[str, ...], list[str]]:
    """A run's saved state, the steps a resume would run, and errors of the last try."""
    path = Path(out) / CHECKPOINT_FILE
    if not path.is_file():
        raise RunError(f"no run is saved in {out}")
    run_id = Path(out).resolve().name
    with open_checkpoints(path) as saver:
        # The graph's shape does not depend on the ports, so none are needed to read it.
        snapshot = build_graph(None).compile(checkpointer=saver).get_state(config(run_id))
    if not snapshot.values:
        raise RunError(f"no run is saved in {out}")
    errors = [f"{task.name}: {task.error}" for task in snapshot.tasks if task.error]
    return snapshot.values, tuple(snapshot.next), errors


def asked(out: Path) -> dict | None:
    """What a run waits for a person to decide, or None if it is not waiting."""
    path = Path(out) / CHECKPOINT_FILE
    if not path.is_file():
        raise RunError(f"no run is saved in {out}")
    with open_checkpoints(path) as saver:
        snapshot = (
            build_graph(None)
            .compile(checkpointer=saver)
            .get_state(config(Path(out).resolve().name))
        )
    for task in snapshot.tasks:
        for pause in task.interrupts:
            return pause.value
    return None


def resume(out: Path, claude: str = "claude", answer: dict | None = None) -> dict:
    """Carry a stopped run on from the step it was in. Returns the final state.

    A run waiting for approval waits again unless ``answer`` gives the decision.
    """
    state, pending, _ = saved(out)
    if not pending:
        return state
    request = EngineeringRequest.load(state["request"])
    sandbox = default_sandbox(unisolated=request.isolation == "unisolated")
    kit = toolkit(request, _claude(claude), sandbox, restored(state, ROLES))
    return _invoke(request, None if answer is None else Command(resume=answer), kit)


def decide(out: Path, answer: dict, claude: str = "claude") -> dict:
    """Give a waiting run a person's decision on its spec, and carry it on."""
    waiting = asked(out)
    if waiting is None:
        raise RunError(f"the run in {out} is not waiting for approval")
    # The approval is for the spec the run showed; the run checks the file still holds it.
    return resume(out, claude, {**answer, "sha256": waiting["sha256"]})


def read_contract(path: Path) -> dict:
    """A contract a person wrote, as JSON; it is checked and counted by the run."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RunError(f"cannot read the contract {path}: {error}") from None


def waiting_text(out: Path, waiting: dict) -> str:
    """What a waiting run shows: the spec to read and the commands to decide."""
    lines = ["status: waiting for approval of the spec"]
    if waiting.get("refused"):
        lines.append(f"last answer refused: {waiting['refused']}")
    if waiting["spec"] is None:
        lines.append(f"no spec: {waiting['missing']}")
        if waiting.get("answer"):
            lines.append(
                f"the architect's answer, to correct and approve as your own contract: "
                f"{waiting['answer']} (structured_output)"
            )
    else:
        lines.append(f"spec: {waiting['spec']}")
        lines.append(f"sha256: {waiting['sha256']}")
        contract = Path(waiting["spec"]).with_name("contract.json")
        lines.append(f"the contract it was written from: {contract}")
    lines.append(f"approve with: python -m tenx.run approve --out {out}")
    lines.append(
        f"or approve your own contract: python -m tenx.run approve --out {out} --contract <file>"
    )
    lines.append(f"reject with: python -m tenx.run reject --out {out} --reason <text>")
    return "\n".join(lines) + "\n"


def describe(out: Path) -> str:
    """Where a saved run is, in a few lines."""
    state, pending, errors = saved(out)
    status = state.get("status", "running")
    lines = [f"run: {state['run_id']}"]
    waiting = asked(out)
    if waiting is not None:
        lines += waiting_text(out, waiting).splitlines()
    elif pending:
        lines.append(f"status: stopped part way; next step: {', '.join(pending)}")
        lines += [f"error: {error}" for error in errors]
        lines.append(f"resume with: python -m tenx.run resume --out {out}")
    else:
        lines.append(f"status: {status}")
        if state.get("reason"):
            lines.append(f"reason: {state['reason']}")
    done = ", ".join(f"{step} {number}" for step, number in (state.get("attempts") or {}).items())
    lines.append(f"attempts: {done or 'none'}")
    charged = sum(CostRecord.load(cost).charged_usd or 0 for cost in state.get("costs") or [])
    # Claude Code reports costs with float noise (0.05569760000000001); shown as the ledger does.
    shown = f"{charged:.4f}"
    lines.append(f"charged to the budget: US${shown} (Claude Code's estimates, not a bill)")
    return "\n".join(lines) + "\n"


def summary(state: dict) -> str:
    """The end of a run: its status, the gate's report and the usage by role."""
    request = EngineeringRequest.load(state["request"])
    out = Path(request.out)
    lines = [f"status: {state['status']}"]
    if state.get("reason"):
        lines.append(f"reason: {state['reason']}")
    sandbox = json.loads((out / USAGE_FILE).read_text(encoding="utf-8")).get("sandbox")
    usage = run_ledger(state, ROLES, sandbox)
    # Said before the gate's report, which would otherwise read as their work.
    idle = [role.role for role in usage.roles if role.outcome == DID_NOT_START]
    if idle:
        lines.append(
            f"did not start: {', '.join(idle)} (each ended within {START_SECONDS:g} s "
            "of being started, having written nothing; charged nothing)"
        )
    attempts = state.get("attempts") or {}
    if request.workflow == "operate":
        copy = out / "project"
        if "engineer" not in attempts:
            lines.append(f"project: {request.project} (checked as a copy in {copy})")
        else:
            first = state["validations"][0]
            lines.append(f"project: {request.project} (not changed; checked as a copy in {copy})")
            lines.append(
                f"as handed over: {len(first['failures'])} of {first['checks']} checks failed "
                "or could not run"
            )
            attempt = out / "engineer" / f"attempt-{attempts['engineer']}"
            lines.append(f"fix: {attempt / 'work'}")
            lines.append(f"proposed change: {attempt / 'FIX.diff'} (review it, then apply it)")
    elif "engineer" in attempts:
        project = out / "engineer" / f"attempt-{attempts['engineer']}" / "work"
        lines.append(f"project: {project}")
    text = "\n".join(lines) + "\n"
    if "gate" in attempts:
        gate = out / "gate" / f"attempt-{attempts['gate']}" / GATE_REPORT_FILE
        text += "\n" + gate.read_text(encoding="utf-8")
    review = (state.get("artefacts") or {}).get("review")
    if review is not None:
        text += "\n" + Path(review["path"]).read_text(encoding="utf-8")
        text += f"(advice only; saved as {review['path']})\n"
    elif request.reviewer:
        notes = [
            item["claim"] for item in state.get("findings") or [] if item["agent"] == "reviewer"
        ]
        if notes:
            text += f"\nreview: {notes[-1]}\n"
    diagnosis = (state.get("artefacts") or {}).get("diagnosis")
    if diagnosis is not None:
        text += "\n" + Path(diagnosis["path"]).read_text(encoding="utf-8")
        text += f"(advice only; saved as {diagnosis['path']})\n"
    elif request.workflow == "operate":
        notes = [
            item["claim"] for item in state.get("findings") or [] if item["agent"] == "diagnostics"
        ]
        if notes:
            text += f"\ndiagnosis: {notes[-1]}\n"
    text += "\n" + render_usage(usage)
    text += f"\nsandbox: {sandbox}\n"
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="start a run in an empty folder")
    run.add_argument("--raw", type=Path, required=True, help="folder of raw source files")
    run.add_argument("--goal", type=Path, required=True, help="what to build, in plain English")
    run.add_argument("--checks", type=Path, required=True, help="the gate's JSON declaration")
    run.add_argument("--out", type=Path, required=True, help="empty folder for the run")
    run.add_argument(
        "--cross-source",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="run the cross-source agent before the engineer (on unless --no-cross-source)",
    )
    run.add_argument(
        "--architect",
        action="store_true",
        help="have the architect agent write a spec (SPEC.md) for the engineer first, "
        "after the cross-source agent; its rules are counted on the raw files in the sandbox",
    )
    run.add_argument(
        "--review-spec",
        action="store_true",
        help="with --architect, wait after the spec is written for you to approve, edit or "
        "reject it before the engineer starts",
    )
    run.add_argument(
        "--reviewer",
        action="store_true",
        help="have the reviewer agent read a project the gate passes and advise on what the "
        "checks cannot see; its advice changes neither the verdict nor the exit status",
    )
    run.add_argument(
        "--repairs",
        type=int,
        choices=range(MAX_REPAIRS + 1),
        default=DEFAULT_REPAIRS,
        metavar="N",
        help="if the gate fails the project, let the engineer repair it up to N times "
        f"(0 to {MAX_REPAIRS}), told what failed; stops early when a repair fails no fewer "
        f"checks than before (default {DEFAULT_REPAIRS}; 0 turns repairs off)",
    )
    run.add_argument("--policy", type=Path, help="JSON spending policy (ceiling and caps)")
    run.add_argument(
        "--unisolated",
        action="store_true",
        help="run the agents without a sandbox, so that they can read and change any file "
        "you can; only for data and machines where that is acceptable",
    )
    check = commands.add_parser(
        "diagnose", help="check an existing project and, if it fails, say why"
    )
    check.add_argument("--project", type=Path, required=True, help="the project to check")
    check.add_argument("--raw", type=Path, required=True, help="folder of raw source files")
    check.add_argument("--goal", type=Path, required=True, help="what the project is for")
    check.add_argument("--checks", type=Path, required=True, help="the gate's JSON declaration")
    check.add_argument("--out", type=Path, required=True, help="empty folder for the run")
    check.add_argument(
        "--fixes",
        type=int,
        choices=range(MAX_REPAIRS + 1),
        default=0,
        metavar="N",
        help="if the gate fails the project, let the engineer fix the run's copy up to N "
        f"times (0 to {MAX_REPAIRS}), given what failed and the diagnosis; your project is "
        "never written, the fix is proposed as FIX.diff (default 0: no fix)",
    )
    check.add_argument("--policy", type=Path, help="JSON spending policy (ceiling and caps)")
    check.add_argument(
        "--unisolated",
        action="store_true",
        help="run the agent and the gate's builds without a sandbox; only for data and "
        "machines where that is acceptable",
    )
    for name, text in (("resume", "carry a stopped run on"), ("status", "say where a run is")):
        command = commands.add_parser(name, help=text)
        command.add_argument("--out", type=Path, required=True, help="the run's folder")
    approve = commands.add_parser("approve", help="carry a waiting run on with its spec")
    approve.add_argument("--out", type=Path, required=True, help="the run's folder")
    approve.add_argument(
        "--contract",
        type=Path,
        help="a contract of your own (JSON) to use instead; it is checked and counted first",
    )
    reject = commands.add_parser("reject", help="stop a waiting run before the engineer")
    reject.add_argument("--out", type=Path, required=True, help="the run's folder")
    reject.add_argument("--reason", default="", help="why, kept with the run")
    args = parser.parse_args(argv)
    if args.command == "run" and args.review_spec and not args.architect:
        parser.error("--review-spec needs --architect, which writes the spec")
    try:
        if args.command == "status":
            print(describe(args.out), end="")
            return 0
        if args.command == "run":
            rules = spending.load(args.policy) if args.policy else None
            sandbox = default_sandbox(unisolated=args.unisolated)
            state = start(
                args.raw,
                args.goal,
                args.checks,
                args.out,
                args.cross_source,
                rules,
                sandbox,
                repairs=args.repairs,
                architect=args.architect,
                review_spec=args.review_spec,
                reviewer=args.reviewer,
            )
        elif args.command == "diagnose":
            rules = spending.load(args.policy) if args.policy else None
            sandbox = default_sandbox(unisolated=args.unisolated)
            state = diagnose(
                args.project,
                args.raw,
                args.goal,
                args.checks,
                args.out,
                rules,
                sandbox,
                fixes=args.fixes,
            )
        elif args.command == "approve":
            answer = {"decision": "approve"}
            if args.contract is not None:
                answer["contract"] = read_contract(args.contract)
            state = decide(args.out, answer)
        elif args.command == "reject":
            state = decide(args.out, {"decision": "reject", "reason": args.reason})
        else:
            state = resume(args.out)
    except (RunError, PolicyError, SandboxError, GateError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    except (PlatformError, EngineerError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        print(f"the run is saved; resume with: python -m tenx.run resume --out {args.out}")
        return 2
    if "__interrupt__" in state:
        (pause,) = state["__interrupt__"]
        print(waiting_text(args.out, pause.value), end="")
        return WAITING
    print(summary(state), end="")
    return EXIT[state["status"]]


if __name__ == "__main__":
    sys.exit(main())
