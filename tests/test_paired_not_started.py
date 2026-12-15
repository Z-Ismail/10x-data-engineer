"""A paired comparison whose agents did not start, through both real runners.

On the first start, each runner in turn is given a claude that ends at once
with an error and writes nothing, as Claude Code does when it cannot start;
the stand-in of tests/equivalence.py runs everything else. The pairs with an
agent that did not start are left out and named, and the next start runs
only those runs again. Runs in the sandbox, skipped where bubblewrap cannot
run unless TENX_REQUIRE_SANDBOX is set.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path

from equivalence import DECLARATION, GOAL, SCENARIOS, environment, stand_in
from test_paired_runners import SANDBOX_PROBLEM

from demo.generate import generate
from tenx import parity
from tenx.compare import (
    RUNS_DIR,
    render_paired,
    run_default,
    run_graph,
    run_paired,
    summarise_paired,
)

IDLE = "#!/bin/sh\necho 'error: Failed to start HTTP Client thread: EAGAIN' >&2\nexit 1\n"


@unittest.skipIf(
    SANDBOX_PROBLEM and not os.environ.get("TENX_REQUIRE_SANDBOX"), "no working sandbox"
)
class PairedNotStartedTest(unittest.TestCase):
    def test_pairs_whose_agents_did_not_start_are_left_out_and_run_again(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            raw = root / "data"
            generate(11, 20, raw, root / "answers")
            claude = stand_in(root / "stand-in")
            (root / "idle").mkdir()
            idle = root / "idle" / "claude"
            idle.write_text(IDLE)
            idle.chmod(0o755)
            out = root / "paired"
            started = []

            def runner(real, name, idle_on):
                def run(raw, goal, checks, folder, claude_path):
                    trial = Path(folder).name
                    started.append((name, trial))
                    saved = dict(os.environ)
                    os.environ.update(environment(SCENARIOS["pass"], claude, raw, Path(folder)))
                    try:
                        chosen = idle if (name, trial) in idle_on else claude_path
                        real(raw, goal, checks, folder, str(chosen))
                    finally:
                        os.environ.clear()
                        os.environ.update(saved)

                return run

            def start(idle_on):
                lines = []
                text = run_paired(
                    {"s11-20": raw},
                    GOAL,
                    DECLARATION,
                    out,
                    trials=2,
                    parallel=1,
                    claude=str(claude),
                    runners={
                        "default": runner(run_default, "default", idle_on),
                        "graph": runner(run_graph, "graph", idle_on),
                    },
                    progress=lines.append,
                )
                return text, lines

            # The old runner's agents in trial 1, the graph's in trial 2.
            text, lines = start({("default", "1"), ("graph", "2")})
            self.assertEqual(len(started), 4)
            for arm, trial in (("default", "1"), ("graph", "2")):
                usage = json.loads(
                    (out / RUNS_DIR / "s11-20" / arm / trial / "usage.json").read_text()
                )
                self.assertEqual(
                    {r["role"]: r["outcome"] for r in usage["roles"]},
                    {"cross-source": "did not start", "engineer": "did not start"},
                    usage,
                )
            summary = summarise_paired(out)
            self.assertEqual(summary.pairs.n, 0, "\n".join(lines))
            self.assertEqual(
                summary.not_started,
                {
                    "s11-20/1": ("default cross-source", "default engineer"),
                    "s11-20/2": ("graph cross-source", "graph engineer"),
                },
            )
            self.assertIn(
                "  s11-20/1 (did not start: default cross-source, default engineer)", text
            )
            self.assertTrue(
                any(
                    line.endswith("no gate verdict: did not start: cross-source, engineer")
                    for line in lines
                ),
                lines,
            )

            started.clear()
            text, lines = start(set())
            self.assertEqual(sorted(started), [("default", "1"), ("graph", "2")])
            summary = summarise_paired(out)
            self.assertEqual(summary.pairs, parity.Pairs(2, 0, 0, 0), "\n".join(lines))
            self.assertEqual(summary.not_started, {})
            self.assertEqual(render_paired(summary), text)


if __name__ == "__main__":
    unittest.main()
