# Contributing

## Getting started

```
make install
make test
make demo-data
make profile
```

Python 3.11 or later. `make install` installs the package in editable mode
together with DuckDB, dbt, and LangGraph and Pydantic for the workflow.
The gate tests run `dbt build` many times and take a few minutes. `make
test-parallel` runs the same tests one module per process, as many at a
time as there are processors; CI uses it. CI runs the tests four times,
each on its own Python, so that every Python the package's classifiers
name has one run: on Python 3.14 with the newest versions the dependencies
allow; on the oldest Python the package supports (3.11) with each
dependency in `pyproject.toml` at the oldest version it allows (`make
install-oldest`, which uses uv; before its tests, that run also installs
those oldest versions on 3.12, 3.13 and 3.14 and runs the tests of the
code that uses Pydantic and LangGraph there); on a 64-bit Arm runner
(`test on arm64`, Python 3.12), where the sandbox's seccomp filter has its
own system call numbers, with `/var/tmp` made a link to a folder outside
`/tmp`, as it is on some computers; and with `/usr/bin/bwrap` made setuid
(`test with setuid bubblewrap`, Python 3.13), which makes no user
namespace and cannot size the in-memory folders. A dependency added there
needs a lower bound that installs and works on every supported Python;
where the oldest release that does differs by Python, as Pydantic's does
(no wheels for 3.13 before 2.8, nor for 3.14 before 2.12), give one
requirement per range of Pythons with an environment marker. Each run sets
`TENX_REQUIRE_MACHINE` to its machine (`x86_64` or `aarch64`), and
`tests/test_machine.py` then fails if the tests run anywhere else or the
sandbox has no filter for that machine, since the filter's real-process
tests skip on a machine without one; it sets `TENX_REQUIRE_BWRAP` to
`plain` or `setuid` too, and the module fails if the bubblewrap found is
not installed that way. Likewise `TENX_REQUIRE_VAR_TMP` (`folder` or
`link`): `tests/test_var_tmp.py` fails unless `/var/tmp` is what the run
says, and where it is a link, checks the sandbox on it. And
`TENX_REQUIRE_PYTHON` (`3.14`, say): the module fails if the tests run on
another Python. A newly supported Python gets a classifier and a run.
Free-threaded builds (`python3.14t`) are not supported, since DuckDB and
dbt publish no releases for them; `make install` and `make
install-oldest` refuse one (`make python-check`). They can be supported
once those releases exist, with a run of their own.

The sandbox tests need bubblewrap (`sudo apt install bubblewrap`) and are
skipped without it, unless `TENX_REQUIRE_SANDBOX=1` is set, as CI does; then
they fail. On Ubuntu 24.04 and later bubblewrap also needs an AppArmor
profile; the CI workflow installs one. A sandboxed process gets only a short
list of environment variables, so a test whose stand-in reads its settings
from the environment lists their names in `TENX_SANDBOX_ENV`. A sandboxed agent's
`CLAUDE_CONFIG_DIR` points at an empty folder of its own, so a stand-in
must not expect files from your Claude Code config folder. The gate's builds
and the counting process have no network and an empty `/run`, start
through the same launcher with the Unix socket filter on x86_64 and
aarch64, and dbt loads no `.env` file in the gate's builds. Each gate build
and the counting process can use at most half the computer's memory (at
least 4 GiB; a gate build's processes in all, too, and so can a stand-in
agent's, which may also write at most half its folder's free disk), and
DuckDB may write
at most as much to disk (less when the disk is short), so a test project
or contract should not need more. A gate
build may write at most half the work folder's free disk, and is stopped
past it; it may run at most 1,024 processes and threads at once, and as an
ordinary user in the sandbox a process past that is refused, so a test
model should start few processes. In the sandbox `/dev` and every folder
that only hides something
are read-only, and the home folder, `/tmp`, `/var/tmp` and `/dev/shm` each
hold at most a sixteenth of the computer's memory (at least 256 MiB) and,
in a gate build, 100,000 files together, so a stand-in or test model should
write its files to its own folder. Nothing in the sandbox keeps a
capability, even as root, and nothing can make a namespace of its own:
`unshare` fails with "Operation not permitted" (the seccomp filter, on
x86_64 and aarch64) or "No space left on device" (bubblewrap's
`--disable-userns`). `tests/test_sandbox_root.py` means something only as
root and skips otherwise; CI runs it again under `sudo` with
`TENX_REQUIRE_ROOT=1`, which makes it fail rather than skip. Agents
keep the network, but each
socket in `/run` and `/var/run` is covered for them, so a stand-in must not
expect to reach a service's socket there. An agent starts through a launcher
run with the runner's Python; on x86_64 and aarch64 it and everything it
starts cannot open a Unix socket (stream socket pairs still work), and on
Linux 6.12 and later it cannot connect to abstract sockets made outside it.
Unisolated on Linux, an agent, a gate build and a rule count start through
a keeper whose parent must be the process that built the command: a stand-in
that looks for its runner with `getppid()` finds the keeper, and whatever a
stand-in leaves running, in its session or not, is killed when it ends.

The tests do not run the agents themselves: they replace the `claude`
command with a stand-in that writes a known project, or gives a known answer
for the cross-source agent and the scouts. To run the real agents on the
demo data, install Claude Code, sign in and run `make engineer`,
`make engineer-alone` or `make engineer-scouts`. `make compare` runs
all of them 128 times and takes one to two hours.

`make equivalence` runs the graph run and the earlier runner on the eight
comparison datasets with a stand-in for Claude Code, and fails if what they
leave behind differs by a byte; it takes about seven minutes and needs
bubblewrap.

`make parity` runs the graph and the earlier runner with real agents, 64
pairs, and is refused unless `PARITY_FLAGS=--approve-cost` is given, since it
is estimated above US$5.

`make repairs` runs the graph with repairs on the engineer alone, 32 runs,
and is refused unless `REPAIRS_FLAGS=--approve-cost` is given, for the same
reason.

`make compare-architect` runs the graph with and without the Architect on
the brief goal, 64 runs, and is refused unless `ARCHITECT_FLAGS=--approve-cost`
is given, for the same reason.

## Guidelines

- One logical change per commit, with its tests.
- Run `make test` before opening a pull request. Do not build on a failing
  baseline.
- Changes reach `main` through pull requests. CI must pass first: the tests,
  `ruff check` and `ruff format --check`, and `pip-audit` on the installed
  dependencies.
- Notable changes go in `CHANGELOG.md`.

## Layout

| Path | Contents |
| --- | --- |
| `.claude-plugin/` | Manifest that tells Claude Code what the add-on contains |
| `agents/` | The agents' instructions |
| `docs/` | The component reference |
| `demo/` | Generator for the three demo source systems, and their goal |
| `tenx/` | Python package: the source profiler, the overlap report, the gate, the agents' runner and its sandbox, the row sample, the checks of the cross-source agent's and scouts' answers, the spec contract's check and its row counts, the run artefacts, the spending policy, the capability interfaces, the reviewer's measurement (`tenx/review_rates.py`), the diagnosis packet and the check of a diagnosis (`tenx/diagnosis.py`, `tenx/diagnostics.py`), and the diagnosis measurement (`tenx/diagnosis_rates.py`), the fix measurement (`tenx/fix_rates.py`), the proposed fix as a diff (`tenx/fix.py`) |
| `tenx/adapters/`, `tenx/backends/` | The interfaces' implementations: DuckDB and dbt, and Claude Code |
| `tenx/graph/`, `tenx/run.py` | The graph run: the build and operate workflows (`tenx/graph/operate.py` for the operate steps), its state and checkpoints, and its command line |
| `tests/` | Tests, the dbt project the gate is tested against, the equivalence check (`tests/equivalence.py`), the reviewer test bed (`tests/review_bed.py`) and the failing bed (`tests/failing_bed.py`) |
