# Changelog

Notable changes to this project.

## Unreleased

### Changed

- `make install` and `make install-oldest` refuse a free-threaded build
  of Python (`python3.14t`) before installing anything, and say why.
  DuckDB and dbt publish no releases for it: pip compiled DuckDB from
  source for many minutes and then failed to build dbt's parser, and uv
  failed at once on that parser's metadata. The README now says
  free-threaded builds are not supported.

- The oldest versions of the dependencies that the package allows can now
  be installed on every Python it supports. Pydantic 2.7, the floor
  before, has no wheels for Python 3.13 or 3.14 and cannot be built there;
  the floor is now the oldest release with wheels for each Python (2.7
  below 3.13, 2.8 on 3.13, 2.12 from 3.14). CI installs the oldest
  versions on 3.12, 3.13 and 3.14 as well as 3.11, and runs the tests of
  the code that uses Pydantic and LangGraph with them.

- The tests now run in CI on every Python the package supports, one run
  each: 3.14 (the default `python3` on Ubuntu 26.04), 3.13, 3.12 and
  3.11; before, only 3.11 and 3.12. Each run checks it is on the Python it
  names, and the package's classifiers name the same versions.

- The counting of a spec's rules can no longer write to the sandbox's
  in-memory folders (the home folder, `/tmp`, `/var/tmp` and `/dev/shm`),
  which are now read-only to it; it writes only to its work folder. With
  bubblewrap installed setuid, which cannot size those folders, each could
  hold half the computer's memory, and nothing watched the counting as the
  agents and the gate's builds are watched.

- The tests now also run in CI with `/var/tmp` a link to a folder outside
  `/tmp`, on the arm64 run: the case that refused every sandboxed run
  until the sandbox resolved such links. Each test run names its
  `/var/tmp`, and the suite fails if it is not what the run says.

- With bubblewrap installed setuid (or older than 0.7.0), which cannot
  size the sandbox's in-memory folders, each of the home folder, `/tmp`,
  `/var/tmp` and `/dev/shm` could hold half the computer's memory. The
  half-second look at the agents and the gate's builds now reads how much
  each holds and stops them once one holds more than a sized folder would
  (a sixteenth of the memory, at least 256 MiB); the run's report says
  so. The tests now also run in CI with a setuid bubblewrap, where they
  showed everything else working: such a bubblewrap makes no user
  namespace, so the process limit is the half-second look's alone, as
  when run as root.

- The tests now also run on 64-bit Arm Linux (aarch64) in CI. The
  sandbox's seccomp filter has its own system call numbers there, which
  until now were checked only against the kernel's tables; the whole
  suite, with the filter installed in real processes and every sandboxed
  build under it, passes on GitHub's arm64 runner.
- DuckDB 2.0 or later is now required. The package allowed DuckDB 1.1,
  which lacks the setting the contract's counting uses to confine
  DuckDB to the raw files (added in 1.2), so with DuckDB 1.1 installed
  every contract count failed to start; nothing was tested below 2.0.
  CI's second test run now installs each dependency at the oldest
  version `pyproject.toml` allows, on the oldest supported Python.
- Python 3.11 or later is now required. Python 3.10 reached its end of
  life on 2026-10-01, and on it the installer chose DuckDB 1.5 and
  dbt-duckdb 1.11, which nothing here was tested with (DuckDB 2.0 and
  dbt-duckdb 1.12 need 3.11). The tests now also run on Python 3.11 in CI.

### Fixed

- When bubblewrap could not set up a sandbox, the refusal always ended
  with advice about AppArmor, whatever had failed. The advice now follows
  bubblewrap's own message: AppArmor is named for the two messages its
  restriction on user namespaces gives, as the cause only where that
  restriction is switched on, and with a profile to add; user namespaces
  switched off or used up get their own advice; any other failure, such
  as a folder bubblewrap cannot mount, is left to bubblewrap's message,
  which names the step. With bubblewrap installed setuid, the refusal
  could quote a second line saying only that its helper had gone; it now
  quotes the helper's own message.
- On a computer whose `/var/tmp` (or `/tmp`, or another folder the
  sandbox empties) is a link to an absolute path, every sandboxed run was
  refused at start-up with a message about AppArmor: bubblewrap cannot
  mount over such a link. The half-second look also read such a folder
  through the link from the computer's own root, so files made there were
  not counted. Each such folder is now emptied, and looked at, where the
  link leads.
- An agent or a gate build could be stopped for making "more than 100,000
  files in its temporary folders in memory" before it had started: when
  bubblewrap was slow to set the sandbox up, the half-second look read
  the computer's own `/tmp` and home folder through it. Folders that are
  still the computer's are now left out.
- A virtual environment made by uv with a Python uv installed could not
  run in the sandbox: uv points the environment's python at a link named
  for the minor version under the home folder, which the sandbox empties,
  so every sandboxed run was refused with a message about AppArmor. Each
  link on the way from the running Python to its interpreter that the
  sandbox hid is now made again inside it, when what it leads to is shown.
- A graph run charged an agent call that did not start its whole
  reservation, as it charges any call whose cost is unknown, though
  Claude Code that cannot start sends no request. A run whose agents all
  failed to start was charged US$1.90 of its US$2.00 ceiling for calls
  that spent nothing, and a further repair could be refused as a budget
  stop. Such a call is now charged nothing (`did not start` in
  `budget.json`), its reservation is freed for the next call, a resumed
  run puts it back at nothing, and the run's summary says so. A call
  that ended for any other reason without a report is still charged its
  whole reservation.
- Measurements counted a run whose agents could not start as a failure of
  the arm or agent being measured, so a fault of the computer could move a
  comparison's verdict or a reviewer's, diagnosis or fix rate. A run in
  which any agent did not start now has no verdict in every comparison
  (`run`, `paired`, `repairs`, `architect`) and no record in the reviewer,
  diagnosis and fix measurements: it is left out, named in the report with
  the agents that did not start, and run again on the next start. The
  paired and repair reports also list the runs not counted when none are
  counted yet.
- An agent that could not start was recorded only as `no report`, with
  the last line of Claude Code's error output, which was a note blaming
  the process limit or a line of the runtime's crash banner. An agent
  that ends on its own within 2 seconds of being started, having written
  nothing, is now recorded as `did not start`; its description says how
  long it ran and keeps the line that names the error, and a graph run's
  summary names the agents that did not start before the gate's report.
- Claude Code could not start under some memory limits the runner gave
  agents: it reserves most of the limit as it starts and, under many
  figures, then cannot start its own threads. Three comparison or rates
  runs at once on a computer with the 4 GiB default gave each agent
  1,365 MiB, and every agent ended with no report; scouts on a computer
  with about 9 GiB of memory, or one agent on some computers with about
  8 GiB, could fail the same way. Each of an agent's processes may now
  reserve 4 GiB, whatever its share; what all of them hold together is
  still held to its share.
- On a short disk, a gate build whose query spilled too much could be
  stopped by the gate for writing past the build's disk limit before DuckDB
  refused the query, so the report named the build's size rather than the
  model that spilled: the two limits were equal. DuckDB may now spill at
  most half of what the build may write (a quarter of the free space,
  never more than the memory limit), so DuckDB's own error comes first
  while the rest of the build has written less than the other half. The
  contract's count uses the same share.
- A large query in a gate build or a contract count could fail with
  `bad allocation` well inside the memory limit: DuckDB's allocator keeps
  memory it has finished with for reuse, and the limit counts it. Under the
  limit DuckDB is now told to give it back (`DUCKDB_JE_MALLOC_CONF` starts
  `retain:false`), so the limit counts what it uses; a large count's peak
  went from about twice its resident memory to a little over it.

### Security

- With `--unisolated`, killing a run left the agent, gate build or rule
  count it had started running, and a process that left its session (a
  double fork with `setsid()`) survived the end of the agent or build and
  was not counted by the memory and process limits. On Linux each
  unisolated command now starts through a small keeper, a child subreaper
  that keeps every process the command starts below it, kills what the
  command left when it ends, and kills everything when the run that started
  it ends; a stopped agent, build or count is ended with its whole tree
  before its process group. Sandboxed runs were not affected (bubblewrap's
  PID namespace already did this) and are unchanged.
- Comparisons and the review, diagnosis and fix measurements run three
  whole runs at once, and each run's agents, builds and counts had one
  build's whole limits, so together they could hold three times the
  memory floor and write one and a half times the free disk before any
  was stopped. The runs that run at once now share one build's limits
  equally; `--parallel` defaults to as many as leave every agent 1 GiB of
  memory, at most 3, and a larger number is refused.
- Scouts run four at a time, and each had a whole agent's limits, so
  together they could hold twice the computer's memory and write twice the
  free disk before any one was stopped. The scouts that run at once now
  share one agent's memory, process and disk limits equally, the disk read
  once before any starts; a table on its own keeps the whole.
- An agent could write to its own folders without limit and fill the
  computer's disk before its time limit. Every agent now has a gate
  build's disk limit, half the free space on its folder's disk when it
  starts: no file it or anything it starts writes can grow past it, and
  every half second the runner stops an agent whose folders (its own and,
  in the sandbox, its private Claude Code folder) have grown past it since
  it started, or hold more than 100,000 files; the run says why and the
  agent's usage row says `stopped`.
- An agent had only its 30-minute time limit, so a command it ran could
  start processes or take memory without end and starve the computer
  until then. Every agent, and everything it starts, now has a gate
  build's limits: each process at most half the computer's memory (at
  least 4 GiB), and in the sandbox, for an ordinary user, at most 1,024
  processes and threads (eight per processor on larger computers). Every
  half second the runner also stops an agent whose processes hold more
  than that memory together, run more than that many processes and
  threads, or make more than 100,000 files in the sandbox's folders in
  memory; the run says why and the agent's usage row says `stopped`.
- Run as root, bubblewrap left every sandboxed command the capabilities
  root has, so an agent's command or a model in a gate build could unmount
  the cover over a hidden file and read it (the gate's declaration, for
  one), or remount the root folder read-write and write outside the
  sandbox. Every sandboxed command now starts with `--cap-drop ALL`, and
  the start-up check refuses a sandbox whose commands still keep a
  capability, which bubblewrap does not report when it is refused. Runs as
  an ordinary user were not affected. Root runs can no longer read other
  users' files that only their owner may read.
- The seccomp filter in every sandboxed command (x86_64 and aarch64) now
  also refuses new namespaces: `unshare`, `setns` and `clone` with a
  namespace flag are refused and `clone3` is answered as missing, so the C
  library falls back to `clone`. Root runs, and bubblewrap before 0.8.0 or
  setuid, could still make a user namespace and mount an unsized in-memory
  folder in it.
- A process in the sandbox (an agent's command or a model in a gate build)
  could make a user namespace of its own and mount an in-memory folder
  there of half the computer's memory, past the sandbox folders' sizes and
  every limit the gate watches. bubblewrap now starts every sandboxed
  command with `--unshare-user --disable-userns`, where bubblewrap has it
  (0.8.0 or later, not setuid) and the runner is not root; the run's report
  says whether it applies.
- A gate build could fill its in-memory folders with empty files, which
  take the kernel's memory but no room in a folder's size. The gate now
  counts the files in a sandboxed build's home, `/tmp`, `/var/tmp` and
  `/dev/shm` every half second and stops a build past 100,000 together.
- A gate build could start processes without end, each holding little
  memory, and use up the computer's process numbers. Each build may now
  run at most 1,024 processes and threads at once (eight per processor on
  larger computers): inside the sandbox the limit is set with
  `RLIMIT_NPROC` once bubblewrap has made the build's own user namespace,
  so a process past it fails inside the build and only the build's own
  processes count, and every half second the gate stops a build whose
  processes run more than that together (the only guard when run as root
  or with `--unisolated`).
- A gate build's memory limit applied to each of its processes, not to all
  of them together, and did not count shared memory: a model that started
  many processes, each under the limit, could still take the computer's
  memory. Every half second the gate now adds up what all of a build's
  processes hold, each counted for its share of pages it shares with
  others, shared memory included, and stops the build when the total
  passes the same limit. In the sandbox no process can leave the count.
- The sandbox's empty folders are held in memory, and each could grow to
  half the computer's memory, outside every memory limit: a model in a gate
  build, or an agent, could take several times the memory by writing to
  `/tmp`, `/var/tmp`, the home folder, `/dev` and `/dev/shm`. Now the home
  folder, `/tmp`, `/var/tmp` and `/dev/shm` each hold at most a sixteenth of
  the memory (at least 256 MiB), and `/dev` and every folder that only hides
  something are read-only. The sizes need bubblewrap 0.7.0 or later,
  installed without setuid; elsewhere the run's sandbox line says the
  folders are not size-limited.
- Each dbt build the gate runs may write at most half the free space on its
  work folder's disk when it starts. A model could write a huge table, or
  files of its own, until the computer's disk was full. Now no file the
  build or anything it starts writes can grow past the limit (the write
  fails with "File too large"), and a build whose work folder grows past it,
  or holds more than 100,000 files, is stopped and fails `build`. No file
  the contract's count writes can grow past it either. A build stopped by
  the gate now says why after "dbt build was stopped by the gate before it
  finished", rather than always naming the time limit.
- DuckDB writes at most as much to disk past its memory share as the
  memory limit allows (half the computer's memory, at least 4 GiB, or
  `--build-memory`), and never more than half the free space on the work
  folder's disk, in the gate's builds and when counting a contract's rules.
  Its own default was 90% of the free space, so one query could fill the
  disk; now it fails the build or the count. A model in a gate build can
  still raise the setting; a contract's rule cannot.
- The process that counts a contract's rules on the raw files, and every
  process it starts, can use at most as much memory as a gate build (half
  the computer's memory, at least 4 GiB). A rule an agent wrote could take
  the computer's memory within the five minutes the count may run; now its
  allocation fails and the contract is refused. DuckDB is told a quarter of
  the limit and cannot be told more, so a large count writes part of its
  work to disk instead.
- Each dbt build the gate runs, and every process it starts, can use at most
  half the computer's memory, at least 4 GiB
  (`python -m tenx.gate --build-memory GIB` changes this). A model that took
  memory without end could exhaust the computer's memory within the time
  limit, and the kernel would then stop one of the user's programs; now its
  allocation fails and the project fails `build`. DuckDB is told to keep
  within a quarter of the limit, so a large query writes part of its work
  to disk instead.
- The gate stops each dbt build that is still running after 20 minutes
  (`python -m tenx.gate --build-timeout SECONDS` changes this) and fails the
  project. A model that never finished held the gate, and a graph run with
  it, indefinitely, since a build spends nothing a budget could stop; a
  process a build started and left running also kept the gate waiting after
  dbt had finished. Each build now runs in its own process group, with its
  output in a file rather than a pipe, and whatever it leaves running is
  killed when it ends. Only the last 256 KiB of a build's output is read.
- The gate's builds of an agent's project and the counting of a spec's
  rules can no longer open Unix sockets either, on x86_64 and aarch64
  Linux. They had no network and no `/run`, but a socket file in a folder
  they are shown could still answer a dbt Python model. They now start
  through the same launcher with the seccomp filter, and the start-up check
  tries it for them before any build.
- Sandboxed agents can no longer open Unix sockets at all, on x86_64 and
  aarch64 Linux. Covering socket files one by one left out a socket a
  service makes again while an agent runs, socket files outside `/run`, and,
  before Linux 6.12, sockets bound to abstract names. The agents' launcher
  now installs a seccomp filter that refuses every new Unix socket (stream
  socket pairs, which programs use to talk to their own children, still
  work), io_uring, which can open sockets without the usual call, and calls
  made through another architecture's entry. Everything an agent starts
  inherits the filter. If it cannot be installed, the agent is not started,
  and the start-up check tries it before any agent runs. On other machines
  agents run without it, and `python -m tenx.engineer` says so in its
  sandbox line.
- Sandboxed agents can no longer connect to Unix sockets bound to abstract
  names outside their sandbox. Such a socket has no file to cover and
  belongs to the network, which agents share with the computer, so an X
  server or a session bus listening on one could answer an agent. Each
  agent now starts through a short launcher that scopes it with Landlock
  (Linux 6.12 and later), so it and everything it starts can reach only
  abstract sockets made inside that scope. On older kernels agents run as
  before, and `python -m tenx.engineer` says in its sandbox line that they
  are not kept from them.
- Sandboxed agents no longer reach the system's sockets. They keep the
  network, which Claude Code needs, and kept `/run`, where a socket file
  stays reachable through a read-only mount: Docker's socket alone gives
  control of the computer to whoever may use it. Each socket in `/run` and
  `/var/run` is now covered when an agent starts, by emptying its own folder
  or by an empty file; the sockets that answer name lookups stay.
- The gate's dbt builds and the contract's counting process run without the
  network. They run agent-written code and need nothing from outside, but
  could reach the internet and the system's sockets (such as Docker's). In
  the sandbox they now get a network of their own with only a loopback
  interface and an empty `/run`. The start-up check now needs bubblewrap to
  be able to do this. Agents are unchanged.
- The gate's dbt builds no longer load a `.env` file. dbt loads one from the
  folder it starts in or any folder above it, so a file beside the project,
  or above the gate's work folder, could set variables the sandbox keeps
  out. A project that needs a variable from your environment can be given
  it with `TENX_SANDBOX_ENV`.
- Sandboxed agents no longer see Claude Code's config folder. They were
  given `~/.claude` (or `CLAUDE_CONFIG_DIR`) and `~/.claude.json`
  read-write, so an agent could read your other sessions and settings and
  could write a hook into your settings that would run outside the sandbox
  the next time you started Claude Code. Each sandboxed agent now gets an
  empty config folder of its own, deleted when it ends, with only your
  sign-in file shown in it. Your settings, hooks and plugins no longer apply
  to sandboxed agents. Unisolated runs are unchanged.
- A writable folder outside the home and temporary folders was shown to a
  sandboxed process read-only; it is now writable as asked.
- Only a short list of environment variables reaches the sandbox. Agents,
  the gate's dbt builds and the contract's counting process ran with your
  whole environment, so a token or cloud key in it could be read by an
  agent and by any model it wrote (through dbt's `env_var` or a Python
  model). They now get what any program needs (`PATH`, `HOME`, locale and
  a few more), the agents also Claude Code's own `ANTHROPIC_` and `CLAUDE_`
  variables and proxy settings, and anything you list in
  `TENX_SANDBOX_ENV`. Unisolated runs are unchanged.

### Added

- A measurement of what the diagnosis adds to a fix: `make fix-rates`
  (`python -m tenx.fix_rates run | report`) fixes each failing-bed project
  on four demo datasets twice with `python -m tenx.run diagnose --fixes 1`,
  once with the Diagnostics agent's diagnosis and once with the
  diagnostics step left out, and pairs the two. It reports the difference
  in fix rates with Tango's 95% interval against a rule set before the
  first run, the cost per passing fix of each, and each variant on its own
  line; the bed and the measurement's folder are hidden from the gate and
  the agents; it is priced before it starts and resumes where it stopped.
  `tenx.run.diagnose` gains `skip_diagnosis` for it.

- A fix step in the diagnose run: `python -m tenx.run diagnose ...
  --fixes N` (`make diagnose PROJECT=<folder> FIXES=N`, off by default).
  After the diagnosis, the engineer fixes the run's copy of a project the
  gate failed, given `GATE_REPORT.md` and, on the first fix, `DIAGNOSIS.md`;
  the gate checks each fix, up to N, while each fails fewer checks than the
  one before. The project is never written: the change is proposed as
  `FIX.diff`, which follows no link. The run's status and exit status are
  the last fix's. The dbt adapter gains a capability to prepare a project
  it did not make for the agent's own builds (its `profiles.yml`, and
  `raw_dir` when the project sets no `vars`).

- A measurement of the Diagnostics agent on the failing bed: `make
  diagnosis-rates` (`python -m tenx.diagnosis_rates run | report`)
  diagnoses each of the bed's thirteen projects on four demo datasets with
  the same run as `python -m tenx.run diagnose`, with the bed and the
  measurement's folder hidden from the gate and the agent, and scores each
  diagnosis against the bed's answers: right only when the first cause
  names the known kind of cause and model. It reports the accuracy with
  its 95% interval, observed and planted variants apart and each variant
  on its own line, against a rule set before the first run; it is priced
  before it starts and resumes where it stopped. The first run gave 50 of
  52 right (95% 87% to 99%), useful by that rule.
- A diagnose run keeps the checked diagnosis as data in `diagnosis.json`
  beside `DIAGNOSIS.md`.
- The Diagnostics agent, in a new operate run: `python -m tenx.run
  diagnose --project <folder> --raw <folder> --goal <file> --checks <file>
  --out <folder>` (`make diagnose PROJECT=<folder>`) copies an existing
  dbt project into the run's folder (the project is never written), has
  the gate build and check the copy, and if the gate fails it, gives the
  diagnosis packet to the Diagnostics agent (`agents/diagnostics.md`:
  Sonnet, read-only tools, in the sandbox without the raw files). Its
  answer is checked in code and kept as `DIAGNOSIS.md`, a `diagnostics`
  row is added to `usage.json`, and the run's status and exit status stay
  the gate's. A passed project is not diagnosed. The DuckDB gate now says
  where its first build's `run_results.json` and log are, so the run can
  pack them without knowing dbt's folders.
- What a Diagnostics agent will be given of a project the gate fails, and
  the check of its answer (the agent itself is not built yet).
  `tenx/diagnosis.py` makes the packet: the goal, spec, profiles and
  project as the review packet carries them, every check with what an
  agent may be told of it (failed ones first), and dbt's
  `run_results.json` and log from the gate's first build, with the
  project's, the raw files' and the gate's folders replaced by
  `<project>`, `<raw>` and `<build>`, and a long log cut to its last
  256 KiB. `tenx/diagnostics.py` checks the answer: confirmed facts must
  quote a file of the packet; each cause names one of nine kinds, a model,
  file and line the project has, and the failed or unrun checks it
  explains; probable causes come before hypotheses. A checked answer is
  written as `DIAGNOSIS.md`. The failing bed takes its list of causes from
  it.
- A test bed for measuring a diagnosis: `python tests/failing_bed.py --out
  <folder>` writes thirteen variants of the reference dbt project under
  neutral names (`project-01` to `project-13`, in an order shuffled by
  `--seed`) and, beside them, `answers.json` giving each one's cause (from
  a fixed list of eight: match rule, join type, row filter, deduplication,
  type, unit or sign, nondeterminism, missing column), the model and file
  where the cause is, and every check the gate fails or skips on it. Two
  copy mistakes engineer agents made in live runs (customers matched to
  accounts on the whole email address; billing customers kept once per
  email); eleven are planted. The tests check that the gate gives each
  variant exactly its listed results and passes the project once the
  edited file is written back as the reference has it.
- A measurement of the reviewer on the test bed: `make review-rates`
  (`python -m tenx.review_rates run`) gates each bed project in the
  sandbox, makes its review packet and has the reviewer read it, as a
  graph run does, on each of four demo datasets, then scores every review
  against the bed's answers, which the reviewer never sees. It reports
  the share of planted mistakes caught at the right model and column, the
  share of correct projects it asked to change, each with a 95% interval,
  and a verdict by a rule set in advance (useful, harmful or unclear). It
  is priced first and stops above US$5 unless approved, and resumes where
  it stopped. On 2026-11-12 it caught 24 of 24 planted mistakes and
  rejected 0 of 24 correct projects, about US$0.05 a review.
- The reviewer agent in the graph run, off by default: with `--reviewer`
  (`make engineer-reviewer`), a project the gate passes is given to
  `agents/reviewer.md` (read-only, in the sandbox), which reads the review
  packet and answers whether any column no longer holds what the raw data
  or its name says. Every finding must cite a project file in the packet, a
  line that file has, a model it defines and a column it mentions, and the
  verdict must follow from the findings; an answer that fails is dropped
  and the run says why. The advice is saved as `REVIEW.md`, shown at the
  end of the run and given a row in the usage ledger; it never changes the
  run's status or exit status. A failed project is not reviewed.
- The review packet (`tenx/review.py`): the folder a reviewer will be
  given after the gate passes a project, holding the goal, the spec when
  there is one, the source profiles, the project's settings and models,
  and `PACKET.md`, which lists every check the gate ran with what an agent
  may be told of it and names anything left out of the project and why.
  It never holds the gate's declaration or working files. The copy follows
  no link, opens only regular files and caps file and packet size, and a
  file with the same bytes as a hidden file refuses the packet.
- A test bed for measuring a reviewer: `python tests/review_bed.py --out
  <folder>` writes twelve variants of the reference dbt project under
  neutral names (`project-01` to `project-12`, in an order shuffled by
  `--seed`) and, beside them, `answers.json` saying which is which. Six
  carry one planted mistake in a column the gate does not check (invoice
  times read as milliseconds, CRM dates read month first, two event
  columns swapped, a constant currency, a contact name taken from the
  email, event times cut to the day); six are correct but written
  differently. The tests check that the gate passes all twelve, that a
  mistake changes only its own columns, and that the correct ones equal
  the reference.
- Spec review in the graph run: with `--architect --review-spec`, the run
  waits after the Architect writes its spec (exit status 4) and carries on
  only when a person decides. `python -m tenx.run approve --out <run>`
  gives the engineer that spec; `approve --contract <file>` gives it a
  contract of the person's own, checked against the profiles and counted
  in the sandbox as the Architect's is; `reject --out <run> --reason
  <text>` stops the run before the engineer starts. An approval is refused
  if `SPEC.md` was changed after the run wrote it, and the run waits
  again. Every decision is kept with the run, and `status` says what a
  waiting run is waiting on.
- An Architect comparison: `python -m tenx.compare architect` (and `make
  compare-architect`) runs the graph with and without the Architect, both
  with the cross-source agent, on the same datasets in shuffled blocks, and
  judges them as the arm comparison does, the run without the Architect as
  the baseline. Each Architect run's spec is scored against the gate's
  declaration (keys, sources, rows to keep, money totals) and shown beside
  its verdict. It resumes and is refused above US$5 without
  `--approve-cost`; the 64 runs of `make compare-architect` are estimated
  at US$20.48.
- The Architect's step keeps what each model keeps of its source as
  `counts.json` beside `contract.json`.
- The Architect agent, in the graph run when asked (`python -m tenx.run run
  --architect`, `make engineer-architect`). After the cross-source agent it
  writes a spec for each model the goal names: what one row is, its key,
  its source, the rows to leave out and why, where each column comes from
  and which money must add up. The answer is checked against the source
  profiles, each rule for leaving rows out is counted on the raw files, and
  the result goes to the engineer as `SPEC.md`; the run notes it if the
  engineer changes it. A spec that fails its check or its count is not
  used, and the run says why. Its spend is capped as a cross-source call.
- A spec's rules are counted in a separate process in the sandbox, with
  DuckDB limited to the raw folder, one `SELECT` per count and a time limit,
  since an agent wrote them.
- A brief goal for the demo data, `demo/brief.md`, and `make engineer-brief`:
  the same models, keys and money column as `demo/goal.md`, without the
  rows to leave out, the grain or how to match billing to the CRM. It is the
  test bed for writing a spec before the build.
- Every agent runs in a bubblewrap sandbox on Linux. It sees its own folder,
  the add-on, the programs it runs, Claude Code's settings and, for the
  engineer, the raw files; the gate's expectations, the repository, the run
  folder and the home folder are hidden, and writes outside the agent's
  folder are discarded. Where no sandbox can be set up the run is refused;
  `--unisolated` runs without one, and the report and `usage.json` say so.
- The gate builds each project in the same sandbox, so a dbt Python model
  cannot read the gate's declaration or expected rows, or change its
  databases. Each build sees the project and the raw files read-only and can
  write only its own work folder; the second build cannot see the first
  one's database. `python -m tenx.gate` builds in the sandbox by default and
  refuses where none can be set up; `--unisolated` builds without one and
  says so.
- Run artefacts are written atomically: to a temporary file beside the
  destination, synced, then renamed into place, so a run stopped part way
  never leaves a half-written report, profile, note or ledger. Also new, for
  resuming runs later: input hashes, attempt folders with manifests, and the
  rule for when an earlier attempt can be reused.
- Capability interfaces (`tenx/ports.py`) for what a run needs from a
  platform: profiling sources, scaffolding and building a project,
  validating it, and running an agent. DuckDB and dbt (`tenx/adapters/`)
  and Claude Code (`tenx/backends/`) are the first implementations and
  behave exactly as the code they wrap. An implementation asked for
  something it cannot do refuses with `UnsupportedCapability`, and its
  platform's errors are raised as `PlatformError`. A test keeps the
  interfaces, and the workflow code that will use them, free of DuckDB, dbt
  and gate imports.
- Spending policy (`tenx/policy.py`): a ceiling per run and a cap per agent
  call, and a budget that reserves each call's whole cap before the call
  starts, stops with `stopped: budget` when the reservation would pass the
  ceiling, and settles each call with its reported cost (or its whole
  reservation when it reported none). Amounts are decimals, so sums are
  exact. The workflow being built will use it for every agent call.
- `python -m tenx.compare run` prices the runs it still has to do before
  starting, and refuses a comparison estimated above US$5 unless
  `--approve-cost` is given (`make compare COMPARE_FLAGS=--approve-cost`).
- Run records (`tenx/domain.py`) and the workflow's state (`tenx/graph/`):
  the request, plan, artefacts, agent findings, validation verdicts, cost
  records and spending policy a run carries between steps, kept as JSON and
  read back strictly; rules for joining writes from steps that run at the
  same time; and checkpoints in SQLite that are read back without
  constructing objects.
- A graph run, `python -m tenx.run run | resume | status`
  (`make engineer-graph`): the same steps as `tenx.engineer` (profile,
  overlap, the cross-source agent, the engineer, the gate) as a LangGraph
  graph saved to `<out>/checkpoints.sqlite` after every step. A run stopped
  part way resumes at the step it was in without running finished steps
  again; an agent call that completed from the same inputs is used rather
  than made again, and a call cut off is charged its whole reservation.
  Every agent call reserves its cap first, and the run stops with
  `stopped: budget` before a call that would pass the ceiling (US$2.00, or
  `--policy`). A platform that cannot do a step stops the run before
  anything runs. Agent calls and gate runs each work in an attempt folder of
  their own. `make engineer` still uses the earlier runner.
- An equivalence check, `make equivalence`: the graph run and the earlier
  runner on the same inputs, with a stand-in for Claude Code that answers
  the same way every time, must leave byte-identical projects, notes, agent
  reports, usage and gate reports (`tenx/equivalence.py` maps one folder
  layout onto the other; any file outside the map is a difference). It runs
  on the eight comparison datasets in CI, and on six behaviours of the
  stand-in, a resumed graph run among them, in the tests.
- A paired comparison of the graph run with the earlier runner,
  `python -m tenx.compare paired` and `make parity`: both run with the
  cross-source agent on the same datasets and trials, the two runs of a pair
  next to each other. The difference in pass rates gets Tango's 95% score
  interval for paired proportions against a 10-point margin fixed in
  advance, with three verdicts (non-inferior, inferior, inconclusive), and
  the graph's cost per pass is compared with a bootstrap interval against a
  10% limit (`tenx/parity.py`). It resumes, and is priced and refused above
  US$5 without `--approve-cost`; the 64 pairs of `make parity` are estimated
  at US$35.84.
- Repairs in the graph run, off by default: `python -m tenx.run run
  --repairs N` (0 to 3) gives the engineer up to N more attempts when the
  gate fails its project. Each repair starts from the project just checked,
  in a new attempt folder, with `GATE_REPORT.md` saying which checks failed,
  on which model and by how much. The rows of an `expected` check are not
  shown, only their counts, because they come from the gate's hidden
  reference query. Repairs stop when one fails no fewer checks than the
  attempt before it, when the run ceiling cannot hold another, or at N.
  Every round is charged and has its own row in `usage.json`.
- A repair comparison: `python -m tenx.compare repairs` (and `make
  repairs`) runs the graph with repairs and pairs each run with its own
  first round, which is a run without repairs. Repairs are better when
  Tango's 95% interval on the difference in pass rates lies wholly above 0;
  the cost per pass with and without repairs is reported. It resumes, and
  is priced on every call a run may make and refused above US$5 without
  `--approve-cost`; the 32 runs of `make repairs` are estimated at US$19.20.

### Fixed

- A contract rule that failed after more than two seconds of counting is
  refused with the model's name and DuckDB's error again; DuckDB's progress
  bar had been printed on the same line as the answer, which then could not
  be read.
- A built wheel now contains `tenx.adapters` and `tenx.backends`; only
  editable installs had them.
- Agents in the sandbox can run shell commands when the runner is started
  from Claude Code's own shell. Claude Code moved each command into the
  memory cgroup it was already in, which the sandbox's read-only `/sys`
  does not allow, so every command failed; the sandbox now turns that
  cgroup off with `CLAUDE_CODE_TOOL_MEMORY_LIMIT=none`.
- The runner no longer waits forever when a command started by an agent
  outlives it, and stops every process an agent started when the agent
  times out or ends.

### Changed

- The diagnosis packet's `PACKET.md` names each check and its subject in
  backticks, so feedback that starts with a name and a colon is not read
  as part of the subject.
- The graph run repairs a project the gate fails by default:
  `python -m tenx.run run` lets the engineer try again up to twice, told
  what failed (`--repairs 0` turns it off). Measured on the demo data, the
  engineer alone passed 32 of 32 runs with repairs against 11 of 32 first
  rounds. `tenx.run.start` and the comparisons keep their own setting.
- The Architect is told that a rule for leaving rows out is a condition on
  its own table's columns, with no table, subquery or join, and to give raw
  columns without the table. The contract check refuses a rule that names a
  table, with the reason, before anything is counted, and keeps a money
  column written with its own table in front by its name.

- A spec's row counts come from `tenx.counting.count_kept` (through the
  source profiler's "count the rows a spec keeps") instead of
  `tenx.spec.count_rows`, which ran the rules in the caller's own process;
  `tenx.spec` now only writes `SPEC.md`.
- CI runs the tests one module per process, four at a time
  (`make test-parallel`, `tests/parallel.py`): about 5 minutes instead of 13
  to 19. A module passes only if it runs exactly the tests counted for it,
  and one that hangs is stopped after 15 minutes and named. `make test` is
  unchanged.
- `make install` also installs the new `graph` extra (LangGraph, its SQLite
  checkpointer and Pydantic), pinned to one LangGraph minor version. The
  core package still depends only on DuckDB.
- Each agent call's spending limit comes from the spending policy: US$0.75
  for the engineer, US$0.40 for the cross-source agent and US$0.10 for each
  scout, in place of US$5 for every agent. Measured runs cost well under
  these.
- README: rewritten around the product's aim, design and principles, with
  a roadmap table showing what is available today. The detailed description
  of each component, with example output, moved to `docs/components.md`,
  and the full security description to `docs/security.md`.
- README: the opening and a new Scope section describe the wider aim
  (other platforms, ingestion, orchestration, diagnosis) and separate what
  exists today from what is planned.
- README: the design now describes six roles in a coordinated workflow, the
  limits per run, the platform plan, and a Security section on the engineer
  agent's file access through dbt.
- CI runs `ruff check`, `ruff format --check` and `pip-audit` alongside the
  tests. `make lint` runs the same checks locally.
- `python -m tenx.engineer` and `make engineer` run the cross-source agent
  before the engineer unless `--no-cross-source` is given, since it raised
  the engineer's pass rate in the comparison. `make engineer-alone` runs the
  engineer without it. With the change, `make engineer` costs about US$0.06
  more per run by Claude Code's estimate, and writes `cross_source/` and
  `cross_source.json` beside the project.
- The engineer agent reads `TABLE_NOTES.md` before writing the staging
  models, when a run provides it.
- The engineer agent reads `JOINS.md` before writing a model that combines
  sources, when a run provides it.
- Demo data: some CRM accounts of paying companies hold another mailbox at
  the company's domain (`accounts@company0030.example` where billing has
  `billing@company0030.example`), so matching billing customers to CRM
  accounts needs the email domain. Every other value is unchanged for a
  given seed and size. The answer key, the gate's demo declaration and the
  reference crosswalk now match companies on the email domain.
- The demo goal asks for a crosswalk, `int_customers_matched_to_accounts`,
  that matches each live billing customer to its company's CRM account, as
  well as the staging models. The gate's demo declaration checks it.
- The engineer agent builds models that combine sources in
  `models/intermediate/`, from the staging models, and builds every model as
  a table or a view.
- The engineer agent is asked to run one `dbt` command per shell call, since
  a command piped into another program is refused.
- Gate: the report's check column is as wide as the longest check name.
- Gate: the `total` check compares the values of the `by` column in capitals
  with surrounding spaces removed. A correct model that writes currency codes
  in capitals (`USD`) where the raw file has lower case (`usd`) used to fail.
- Gate: the `total` check reports how many raw amounts were blank.
- `make install` now installs dbt-core and dbt-duckdb as well as DuckDB.

### Added

- `tenx.contract` and `tenx.spec`: a spec's contract lists, for each model,
  its grain, key, source table, the rows to leave out with the reason and
  the rule, where each column comes from, and the money that must add up to
  the raw data. The contract is checked against the source profiles (every
  table and column it names must exist; a staging model takes columns only
  from its own table; at most three open questions), each rule for leaving
  rows out is run on the raw files and its rows counted, and the contract is
  written out as `SPEC.md` and turned into a gate declaration. Nothing
  writes a contract yet; it is the first part of the Architect role.
- Comparison (`python -m tenx.compare`, `make compare`): runs the engineer
  alone, with scouts, with the cross-source agent and with both, the same
  number of times on every dataset, in shuffled blocks, and reports each
  arm's pass rate with a 95% interval, the chance that it beats the engineer
  alone, and the estimated cost per run and per passing run. A comparison
  that stops part way resumes. On the demo data the cross-source agent
  raised the pass rate from 17 of 32 runs to 31 of 32, and the scouts
  lowered it to 8 of 32.
- Scouts (`python -m tenx.engineer --scouts`, `make engineer-scouts`):
  before the engineer starts, a scout for each raw table, four at a time,
  reads the goal, the table's profile and up to 20 of its rows, and answers
  in a fixed JSON shape what the engineer must handle in that table. Each
  answer is checked, every column it names must be a column of its table,
  and the answers are given to the engineer together as `TABLE_NOTES.md`.
  Each scout's usage has its own row in the ledger.
- `tenx.sample`: picks up to 20 rows of a raw file, as written, the same
  rows every time for the same file.
- Cross-source agent (on by default; `--no-cross-source` and
  `make engineer-alone` turn it off): before the engineer starts, an agent that
  may only read files works out from the goal, the profiles and the overlap
  report how the tables join, and answers in a fixed JSON shape. The answer
  is checked, every column it names must exist, and it is given to the
  engineer as `JOINS.md`. Its usage has its own row in the ledger.
- Gate: a sixth check, `expected`. A model can declare the rows it must hold
  in named columns, as a query on the raw files, and the gate compares the
  model with them, showing rows the model should not hold and expected rows
  it lacks.
- Overlap report (`python -m tenx.overlap`, `make overlap`): every pair of
  columns in different tables is compared on its values, in lower case with
  surrounding spaces removed, and the share found each way, the rows matched
  with and without that normalisation, and examples not found are written
  to `overlap.txt` and `overlap.json`.
- Usage ledger: every engineer run prints its tokens per model, turns,
  refused tool calls, time and Claude Code's cost estimate by role, with the
  gate verdict, and saves them as `usage.json` beside the run.
- The engineer agent (`python -m tenx.engineer`, `make engineer`): one agent
  that reads a goal in plain English and the source profiles, builds the
  staging models in a fresh dbt project, and is then checked by the gate.
  The agent may only write files in its project folder and run `dbt`, and
  never sees the gate's declaration.
- A goal for the demo data, `demo/goal.md`.
- Gate: a fifth check, `repeat`. The project is built a second time into
  another empty database, and every model must hold the same rows as in the
  first build. The report names the columns whose values changed.
- Gate: a fourth check, `total`. A declared money column must add up to
  exactly the raw total, less what the declared exclusions removed, for each
  currency. Raw amounts are added without rounding, and money held as
  floating point fails.
- Gate (`python -m tenx.gate`): builds a dbt project into an empty database
  and checks it against the raw files. Three checks so far: the build
  succeeds and produces every expected model, each model holds exactly the
  rows of its source less the declared exclusions, and each declared key is
  unique and not null.
- Demo data generator for three source systems (billing, CRM and product
  events) with planted defects and an answer key.
- Tests covering generator determinism and every planted defect.
- Source profiler (`python -m tenx.profile`): exact per-table profiles of CSV,
  JSON and Parquet files, written as compact text and as JSON.
- Project scaffold: licence, project config, plugin manifest and CI.
