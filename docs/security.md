# Security

The engineer agent may run only `dbt`, but dbt can read files through DuckDB
and can run Python models, so tool permissions alone do not stop an agent
reading files outside its project. So every agent runs inside an
operating-system sandbox, which applies to everything the agent starts.

On Linux the sandbox is [bubblewrap](https://github.com/containers/bubblewrap).
Inside it the computer's files are read-only; the home folder, the temporary
folders, the repository and the run folder are replaced by empty folders that
are discarded when the agent stops; then only what the agent's work needs is
put back: its own folder (the one place it can write), the add-on's agent
files, the programs it runs (Claude Code, Python and dbt) and, for the
engineer, the raw files, read-only. Where the Python's path passes through
a link inside an emptied folder, as uv's virtual environments do (a link
named for the minor version under the home folder), that link alone is
made again, when what it leads to is shown. The
gate's expectations, the reference project the gate is tested against, the
gate's work and the other agents' reports are never visible. The agent's
processes have their own process ids and stop when the run stops. The tests
check this by having a stand-in agent try to read each of these by `cat`, by
Python, by `dbt show` with `read_text()` and by a dbt Python model, and run in
CI.

Claude Code's own config folder (`~/.claude`, or `CLAUDE_CONFIG_DIR`) and
`~/.claude.json` are not shown either. They hold your settings, including
hooks, which are commands Claude Code runs outside any sandbox, and the
history of your other sessions; an agent that could write there could leave
a hook that runs with your full rights the next time you start Claude Code.
Each sandboxed agent instead gets an empty config folder of its own, in the
temporary folder, which is deleted when the agent ends, also when it is
stopped. Only your sign-in file, `.credentials.json`, if you have one, is
shown inside it, read-write, so a token Claude Code refreshes during a run
is saved where your own Claude Code reads it. Your settings, hooks, plugins
and `CLAUDE.md` do not apply to sandboxed agents; managed settings kept
outside the home folder stay readable to them. If the runner itself is
killed outright, the folder (the agent's session files, never a copy of your
sign-in) is left in the temporary folder. The tests plant settings, another
session's transcript, `~/.claude.json` and a sign-in file in a home folder,
and check that a stand-in agent sees only the sign-in file, cannot read the
rest, cannot change your settings, that a write to the sign-in file reaches
yours, and that its folder is gone afterwards. An unisolated run uses your
own config folder.

Claude Code can put the shell commands it runs into a memory cgroup, with
`CLAUDE_CODE_TOOL_MEMORY_LIMIT`. Inside the sandbox `/sys` is read-only, so
when the runner is started from Claude Code's own shell, whose cgroup an
agent would reuse, no command could start. The runner sets
`CLAUDE_CODE_TOOL_MEMORY_LIMIT=none` for every sandboxed agent, so its
commands are not held to that memory cap.

The gate builds the agent's project twice with dbt, and building runs the
project's code, including any dbt Python model the agent wrote. So each build
runs in the same sandbox: it sees the project and the raw files read-only and
can write only its own work folder. The gate's declaration and the rows it
expects are hidden from both builds, and the first build's database from the
second, so a model can neither copy the answers nor change what it is
compared with. The gate's own checks, which read the declaration and the
built databases, run outside the sandbox after each build. The tests check
this with a project whose Python model tries, during both builds, to read
the declaration, the expected rows, the first build's database and a key in
the home folder, and to change the declaration, the gate's databases, the
project, the raw files and the home folder; every attempt fails in the
sandbox and succeeds without it. `python -m tenx.gate` also builds in the
sandbox, and refuses where none can be set up unless given `--unisolated`.
Each build runs in its own process group and is stopped after 20 minutes
(`--build-timeout`), so a model that never finishes cannot hold the gate or
the run; whatever a build leaves running is killed when it ends, and in the
sandbox nothing survives bubblewrap; unisolated on Linux, the keeper (below)
kills a process that left the build's session too. The tests stop real
builds whose Python model sleeps and starts another process, both with and
without the sandbox.
Each build also starts with a limit on the private memory it can use
(`RLIMIT_DATA`: its heap, anonymous mappings and thread stacks): half the
computer's memory, at least 4 GiB (`--build-memory GIB`). Every process the
build starts inherits it, inside the sandbox too, so an allocation past it
fails inside the build (a Python model gets `MemoryError`, DuckDB an out-of-memory
error) and the project fails `build`, rather than the computer running out
of memory and its out-of-memory killer stopping one of your programs.
DuckDB is told to keep within a quarter of the limit, so a large query
writes part of its work to disk instead of reaching it, and its allocator
is told to give back memory it has finished with (`DUCKDB_JE_MALLOC_CONF`
starts `retain:false`; options you pass through `TENX_SANDBOX_ENV` are read
after it), because the limit counts memory it keeps for reuse as well. What it writes there
is capped too (DuckDB's `max_temp_directory_size`; its own default is 90% of
the free space): at most the build's memory limit, and never more than a
quarter of the free space on the work folder's disk when the build starts
(half what the build may write, so DuckDB refuses first and names the
model), so a query that spills without end fails the build rather than
filling your disk. A
model can still raise DuckDB's own settings, so this cap and DuckDB's memory
share stop accidents, not a hostile model; dbt-duckdb applies the profile's
settings again on every connection, so they cannot be locked. The tests build a
real project whose Python model asks for more than the limit, in the
sandbox, and one whose query spills past the disk cap.

That limit holds for each process, so a model that starts many processes,
each under it, could still take more in all, and it does not count shared
memory. So every half second, while a build runs, the gate also adds up
the memory all of the build's processes hold and stops the build when the
total passes the same limit; the `build` check fails, saying the build's
processes held more than the limit together. Each process is counted for
its share of every page it shares with others (`Pss_Anon`, `Pss_Shmem` and
`SwapPss` in `/proc/<pid>/smaps_rollup`), so a forked child is not counted
again for its parent's pages and memory several processes share counts
once. A process whose figures cannot be read there (it made itself
unreadable, or the kernel is older than 5.3) is counted from its status
file, which counts shared pages in full: hiding only makes a build look
bigger. The build's processes are those descended from it, and in the
sandbox, which has its own process numbers, a process whose parent ends
is handed to the sandbox's first process, so none can leave the count. The
tests stop a build whose four forked children each stay under the limit,
one that maps shared memory past it, one whose children hide their memory
map, and, in the sandbox, one whose processes leave its session; a build
whose children share their parent's pages, which would pass the limit if
each counted them in full, finishes.

A build may also run at most 1,024 processes and threads at once (eight per
processor on a computer with more than 128), so a model that starts processes
without end cannot use up the computer's process numbers. The kernel counts
`RLIMIT_NPROC` in each user namespace, so the limit is set inside the
sandbox, once bubblewrap has made the build's namespace, and counts only the
build's own processes, not the others you run; set before bubblewrap it
would count all of them. A model's process past it is refused inside the
build ("Resource temporarily unavailable"), and the model cannot raise the
limit. Every half second the gate also counts the threads of all of the
build's processes and stops the build past the limit. The tests start
processes and threads past a small limit, in the sandbox and outside it,
and build a real project whose Python model starts 200 processes, which
fails; as an ordinary user, a build under the limit still runs with more of
your own processes outside the sandbox than the limit allows.

Each build may also write at most half the free space on its work folder's
disk when it starts. No file the build or anything it starts writes can
grow past that (`RLIMIT_FSIZE`, inherited inside the sandbox, where a model
cannot raise it; the signal sent at the limit is ignored, so the write fails
with "File too large" rather than ending the process). Because a model
could write many files under that size, the gate also looks at the build's
work folder every half second and stops the build, with every process it
started, once the folder has grown past the limit since the build started,
or holds more than 100,000 files; the build then fails `build`. The tests
build real projects, in the sandbox and outside it, with a model that writes
a table larger than the limit and one that writes many files of its own.

When a graph run repairs a failed project (`--repairs`), the engineer is
told what the gate found, but never the rows the gate worked out from its
hidden reference query, only how many differ; a check that does not say
what may be shown is reported by name alone. The engineer's project is
copied into the repair's folder outside the sandbox, with any link it made
copied as a link and not followed.

When a graph run has the architect agent write a spec (`--architect`),
the spec's rules for leaving rows out are SQL the agent wrote, and the run
counts them on the raw files. DuckDB's own advice is to treat SQL like code
and not to run it from an untrusted source without a sandbox, so the counts
are made by a separate Python process in the same sandbox: it sees the raw
files read-only and nothing of the run, the repository or the gate's
expectations. Inside it, DuckDB may read only the raw folder and cannot
change its settings, each count must be a single `SELECT`, and the process
is stopped after five minutes. The process starts with the same memory limit
as a gate build (half the computer's memory as private memory, at least
4 GiB), which everything it starts inherits, and DuckDB is told a quarter of
that before its settings are locked, so a large count writes part of its work
to disk in the process's work folder and a rule that takes memory without end
fails its count rather than the computer. What it writes to disk is capped as
in a gate build, also before the lock, so a rule cannot raise it, and no file
it writes can grow past what a gate build may write. It can write nowhere but
its work folder: the sandbox's home folder, `/tmp`, `/var/tmp` and `/dev/shm`,
which are held in memory and counted by no process's limit, are read-only
to it (DuckDB's spill files go to the work folder), so a count cannot fill
them, even with a setuid bubblewrap, which cannot size them, and no
half-second look watches the counting. The tests check that a rule which adds a
statement of its own, reads a file outside the raw folder or writes into it
is refused inside the counting process; that with those guards taken out,
the sandbox alone shows the rule an empty file and keeps the raw folder
unchanged; and that the same rules read and write without either.

A run that waits for a person to review the spec (`--review-spec`) treats a
contract the person gives (`approve --contract`) the same way: it is checked
against the profiles and its rules are counted in that sandbox before it
becomes the engineer's `SPEC.md`, wherever the rules came from. An approval
is for the spec the run showed, by its SHA-256: if `SPEC.md` was changed on
disk after the run wrote it, the approval is refused and the run keeps
waiting, so the engineer never works from a spec that was not checked.

The review packet (`tenx/review.py`), which a reviewer will be given after
a gate pass, is copied from the engineer's folder outside the sandbox. The copy follows no link the engineer left (a link to the
declaration is left out and named, never read), opens only regular files
(a named pipe left in the models cannot stall it), and caps each file and
the whole packet. A packet file with the same bytes as the declaration or
any of the gate's working files refuses the packet. The tests plant links
to the declaration, the expected rows and the gate's folder in a project
the real gate passed, and check that none of them, no reference query and
no expected row reaches the packet; with links followed and the second
guard taken out, the declaration and its reference query do.

The diagnosis packet (`tenx/diagnosis.py`), which the Diagnostics agent
is given after a gate failure, is made the same way, and also carries
dbt's results and log from the gate's first build. That build ran in the
sandbox with the declaration and expected rows hidden, so its files cannot
hold them; the same second guard applies. The folders those files name
(the project, the raw files and the gate's work folder) are replaced by
neutral names, and a test checks that no folder of a real run is named in
any packet file.

The reviewer agent (`--reviewer`) runs in the same sandbox as the
cross-source agent: read-only tools, its own folder holding only the
packet, no raw files, and the repository, the run folder and the
declaration hidden. It has no shell and no access to the built database.
Its findings are checked against the packet's files before they are kept,
and they are advice: nothing it says changes the gate's verdict.

The Diagnostics agent (`python -m tenx.run diagnose`) runs in the same
sandbox as the reviewer: read-only tools, its own folder holding only the
packet, no raw files, no shell and no access to the built database. Its
facts and causes are checked against the packet's files and the gate's
results before they are kept, and they never change the gate's verdict.
The project it is pointed at is copied into the run's folder before
anything reads it, outside the sandbox, so the copy follows no link (a
link is copied as a link) and opens nothing that is not a regular file;
the gate builds the copy in the sandbox, and the project itself is never
written. When the diagnosis is measured on the failing bed (`make
diagnosis-rates`), or fixes with and without it (`make fix-rates`), the
bed with its answers and the measurement's folder, which holds the other
runs' diagnoses and fixes, are hidden from the gate's builds and from the
agents as well.

With `--fixes`, the engineer that fixes a diagnosed project runs in the
same sandbox as in a build run, on the run's copy, and the project itself
is still never written. The run's own `profiles.yml` replaces any the
project carries, so the agent's builds go to a DuckDB file in its folder,
never to a connection the project names. The proposed change, `FIX.diff`,
is written outside the sandbox from the agent's files, so it follows no
link and opens nothing that is not a regular file; applying it is left to
you.

If bubblewrap is missing or cannot set up a sandbox, the runner refuses to
start the agents, quotes bubblewrap's message and says what usually causes
it. On Ubuntu 24.04 and later, AppArmor allows bubblewrap to set up a
sandbox only with a profile that permits it; the refusal says so where
that restriction is switched on (`kernel.apparmor_restrict_unprivileged_userns`
is 1) and bubblewrap's message is one it gives, and
[the CI workflow](../.github/workflows/ci.yml) shows a profile. Where user
namespaces are switched off or used up, the refusal says that instead;
other messages name the step that failed and are left to speak for
themselves. On macOS and Windows
there is no tested sandbox yet, so the runner refuses there too.
`--unisolated` runs the agents without a sandbox; the run's report and
`usage.json` then say so.

The empty folders the sandbox makes are held in memory, and no limit on a
process's own memory counts what is written to them. So the ones a program
may write to, the home folder, `/tmp`, `/var/tmp` and `/dev/shm`, each hold
at most a sixteenth of the computer's memory (at least 256 MiB): a quarter
in all, after which a write fails with "No space left on device". `/dev`
and every folder that only hides something (a hidden folder, `/run/user`,
`/run` for the gate's builds, the system's socket folders) are read-only,
so nothing can be written to them. The sizes need bubblewrap 0.7.0 or
later, installed without setuid. An older or setuid bubblewrap cannot size
them (setuid bubblewrap refuses `--size`), and each would hold half the
computer's memory; there the covering folders are still read-only, and the
agents' and the gate's look every half second reads how much each writable
folder holds (from the folder's own file system, through one of the
sandbox's processes) and stops an agent or build once any one holds more
than the size above ("it wrote more than ... to a temporary folder in
memory"). The run's report says which applies. Empty files take no room in a
folder's size but about 1 KiB each of the kernel's memory, so the gate also
counts the files in a build's four writable folders every half second (from
each folder's own file system, through one of the build's processes) and
stops a build that has made more than 100,000 there together. While
bubblewrap is still setting a sandbox up, its process sees the computer's
own folders at those paths; the look tells them apart by the device they
are on and leaves them out. A folder the sandbox empties that is a link on the
computer, such as a `/var/tmp` that leads to `/tmp`, is emptied where the
link leads; the link then leads to the empty folder inside the sandbox.
CI runs the whole suite once with the computer's own `/var/tmp` made a link
to a folder outside `/tmp`.

With bubblewrap installed setuid, as some distributions install it, the
sandbox works as described here, with three differences, all tested in CI
(a test run with `/usr/bin/bwrap` made setuid, as an ordinary user):
bubblewrap makes no user namespace, so the process limit is not set inside
the sandbox and the half-second look is the only guard, as when run as
root; the in-memory folders are held to their size by that look rather
than by the kernel (above), and for the contract's counting, which has no
such look, they are read-only; and `--disable-userns` cannot be used, so on
machines without the seccomp filter a process in the sandbox could make a
namespace of its own.

Nothing in the sandbox keeps a capability, even when you run as root:
bubblewrap is started with `--cap-drop ALL`. Run as root, bubblewrap
otherwise leaves the sandboxed command every capability you have, and with
them an agent's command or a model in a gate build could unmount the cover
over a hidden file and read it, or remount your root folder read-write and
write outside the sandbox (tests did both as root without the option). An
ordinary user's sandbox never had capabilities. bubblewrap carries on
without saying so if it is refused when dropping them, as in a container
whose own filter forbids it, so the start-up check reads them from inside
the sandbox and refuses a sandbox that keeps any ("commands in it keep
capabilities"). A root user's builds can no longer read other users' files
that only their owner may read. CI runs these tests as root as well.

Nothing in the sandbox can make a namespace of its own. Otherwise a process
could make a user namespace, gain every capability inside it, and mount an
in-memory folder of its own of half the computer's memory, past the sizes
above and out of the gate's sight (a test did this as an ordinary user and
as root). On x86_64 and aarch64 the seccomp filter described below refuses
it for every agent, gate build and count, as Docker's default filter does:
`unshare` and `setns` are refused, `clone` with any namespace flag is
refused, and `clone3`, whose flags a filter cannot read, is answered as
missing so that the C library uses `clone` instead. Where bubblewrap is
0.8.0 or later, installed without setuid, and the runner is not root,
bubblewrap also starts every command with `--unshare-user
--disable-userns`; root runs go without that, since a namespace of its own
would hide other users' files from the build. The run's report says whether
commands can make namespaces ("they cannot make namespaces of their own",
or why not). The tests try to make a user and mount namespace in the real
sandbox, with and without the network, with each layer alone, and check it
is refused, and allowed with neither.

The graph run (`python -m tenx.run`) uses the same sandbox for its agents
and the gate's builds. Its checkpoint file, attempt manifests and spending
records are in the run folder, which no agent can see. If the run is
killed, bubblewrap stops the agent it had started (`--die-with-parent`).
On Linux a run started with `--unisolated` starts each agent, gate build
and count through a small keeper process instead: it makes itself a child
subreaper (`PR_SET_CHILD_SUBREAPER`), so that every process the command
starts stays below it even when it leaves its session and its parent ends;
when the command ends it kills whatever the command left, and when the run
that started it ends (it looks every tenth of a second) it kills the
command and everything below it. The run's limits and stops therefore see
and reach those processes too. Elsewhere an unisolated run has no keeper,
and a killed run leaves its agent running until it ends.

Environment variables are kept out of the sandbox unless they are on a
short list, because a model the agent writes can read any variable it is
given (dbt's `env_var`, a Python model, a shell command). Every sandboxed
process, the gate's builds and the contract's counting included, gets
`PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`, `LANGUAGE`, `TZ` and the
`LC_` variables. The agents also get what Claude Code needs: variables
starting `ANTHROPIC_` or `CLAUDE_`, the proxy variables (`HTTPS_PROXY`,
`HTTP_PROXY`, `NO_PROXY`, either case), `NODE_EXTRA_CA_CERTS`,
`SSL_CERT_FILE`, `SSL_CERT_DIR`, `DISABLE_TELEMETRY`,
`DISABLE_ERROR_REPORTING`, `DISABLE_AUTOUPDATER`, `DO_NOT_TRACK` and
`API_TIMEOUT_MS`. The temporary-folder variables are left out, so programs
use the sandbox's own empty `/tmp`. To pass another variable, list its name
in `TENX_SANDBOX_ENV` (names separated by commas); anything passed this way
can be read by the agent and by the models it writes. Cloud credentials for
Claude Code on Amazon Bedrock, Google Cloud or Microsoft Foundry are not on
the list, for that reason. An unisolated run passes your whole environment.
The tests plant secrets in the runner's environment and check that a
stand-in agent, dbt's `env_var` in its build and in the gate's builds, and
the counting process cannot read them, and that they can without the
sandbox.

The gate's builds and the contract's counting process run agent-written
code but need nothing from outside, so they run without the network: they
get a network of their own with only a loopback interface
(`--unshare-net`), and `/run`, where the system keeps its sockets (Docker's,
the D-Bus system bus), is an empty folder for them, because a socket file
can still be reached through a read-only mount and from another network.
The start-up check sets up such a sandbox, so a machine where bubblewrap
cannot make one is refused before any agent runs. dbt loads a `.env` file
from the folder it starts in or any folder above it; the gate's builds run
with `PYTHON_DOTENV_DISABLED=1`, sandboxed or not, so a `.env` beside the
project or above the gate's work folder cannot set variables for them. In
the tests, a model in the gate's builds and a stand-in counting process try
to connect to a listener on the host, which works only without the sandbox;
a sandboxed process with the network cut cannot reach a socket file in the
folder standing for `/run`, and reaches it with the network; and the gate's
builds read variables from `.env` files only when the switch is taken away.

The agents keep the network, and `/run` too, since on some systems
`/etc/resolv.conf` leads into it. Instead, every socket found in `/run` and
`/var/run` when an agent starts is covered: a socket in a folder of its own
(containerd's under `/run/containerd`, the D-Bus system bus under `/run/dbus`) by
emptying that folder, so a service that makes its socket again while the
agent runs stays hidden; one straight in `/run` (`/run/docker.sock`), or
beside a name-lookup folder, by an empty file. A link to a socket covers
the socket it leads to. The sockets that answer name lookups,
`/run/systemd/resolve` and `/run/nscd`, stay. In the tests, a process in
the real sandbox with the network kept connects to a listener on the host
but not to a socket in a folder standing for `/run`, nor to one made again
there while it runs; it reaches a socket in a name-lookup folder and one
outside the sockets folders; and no socket of the computer running the
tests is left in its `/run` but the name-lookup ones.

A socket can also be bound to an abstract name instead of a file. It has no
file to cover, and it belongs to the network, which agents share with the
computer, so an X server, an older D-Bus session bus or any other program
listening on such a name would answer an agent. Where the kernel offers
Landlock's scoping (Linux 6.12 and later), each agent starts through a
short launcher, run with the runner's own Python inside the sandbox, that
restricts itself so that it and every process it starts can connect only to
abstract sockets made inside that restriction, and then becomes the agent.
If the restriction cannot be set, the launcher stops without starting the
agent, and the start-up check runs it once before any agent. The gate's
builds and the counting process need none of this: without the network they
cannot reach these sockets at all. In the tests, a process in the real
sandbox with the network kept cannot connect to a listener on an abstract
name outside, and can without the launcher; its own abstract socket between
its own processes, a socket file in a folder it is shown and a listener on
the host's network still answer it; and a launcher that cannot set the
restriction starts nothing. On older kernels agents run without it, and
`python -m tenx.engineer` says in its sandbox line that they are not kept
from abstract sockets.

Covering socket files one at a time still leaves gaps: a socket a service
makes again while an agent runs, or one that first appears after it
starts, a socket file outside `/run`, and abstract sockets on kernels
without Landlock's scope. Every one of them needs a new socket, so on
x86_64 and aarch64 the same launcher also installs a seccomp filter, which
the kernel applies to the agent and to every process it starts and which
cannot be removed. The filter refuses `socket()` for Unix sockets (with
"permission denied"), and Unix socket pairs other than stream pairs, which
programs use to talk to their own children and which reach nothing else (a
datagram pair can send to another socket by address). It also refuses
io_uring, which can open a socket without calling `socket()`, and any call
made through another architecture's entry, such as the 32-bit one a 64-bit
x86 program can still use, whose numbers differ. A name lookup cannot ask
a lookup service over a socket (nscd, systemd-resolved) either, so it
depends on the other sources your system lists, such as `/etc/resolv.conf`.
If the filter cannot be installed, the launcher starts
nothing, and the start-up check tries it once before any agent. In the
tests, the filter is run by an interpreter written apart from it on each
call that matters, and copies broken on purpose (no architecture check, no
x32 check, io_uring allowed, the socket type not masked) fail; installed in
a real process, it refuses Unix sockets, datagram pairs, io_uring and the
32-bit entry, in that process and its children, while network sockets and
stream pairs work; and in the real sandbox a process with the network kept
can no longer reach a socket file in a folder it is shown or an abstract
socket outside, even with Landlock's scope off, and can without the filter.
CI runs these tests, and the rest of the suite, on an x86_64 and an
aarch64 runner, so each architecture's call numbers are checked by its own
kernel.
On other machines agents run without the filter, and `python -m
tenx.engineer` says so in its sandbox line.

The gate's builds and the counting process have no network and no `/run`,
but a socket file in a folder they are shown (the project, the raw data,
the Python install, or a system folder outside `/run`) would still answer a
dbt Python model or anything else they run. So on x86_64 and aarch64 they
start through the same launcher with the filter alone (Landlock's scope
adds nothing without the network), and the start-up check starts its
offline probe the same way, so a machine that cannot install the filter
fails before any build. dbt's build and the counting script were traced to
make no Unix socket, socket pair or io_uring call of their own. In the
tests, a dbt Python model in the gate's build and a stand-in for the
counting script, in the real sandbox, cannot reach a socket in the raw data
folder, and can without the filter; the build's process shows the filter
in force.

Every agent, and everything it starts, is held to the same limits on
memory and processes as a gate build, with one difference: each of its
processes may reserve exactly 4 GiB of private memory (`RLIMIT_DATA`, set
before the sandbox starts, so everything in it inherits it), whatever the
agent's memory figure. Claude Code reserves most of the limit it is given
as it starts, and under many figures it then cannot start its own threads
and ends at once (on Linux with Claude Code 2.1.346, among others 1,152
MiB, a third of 4 GiB and 4,128 to 4,288 MiB); under 4 GiB it started
every time. What an agent's processes hold together is what its memory
figure limits. In the sandbox, where bubblewrap gives an ordinary user a
user namespace of its own, the agent's command starts through the same
small launcher as a build's, which lowers `RLIMIT_NPROC` to 1,024
processes and threads (eight per processor on larger computers), counted
only for the agent's own; a process past that is refused inside the
agent. Every half second the runner also looks at the agent's whole
process tree and stops it, as at its time limit, when its processes hold
more than the memory limit together, run more than the process limit, or
make more than 100,000 files in the sandbox's folders in memory; the run
says why (for example `stopped: its processes held more than 4 GiB of
memory together`) and the agent's usage row says `stopped`. Claude Code
holds about 40 MiB answering a question, and a whole engineer session
with its dbt builds held about 270 MiB. The tests check that each of an
agent's processes may reserve 4 GiB and no more under a 1 GiB figure,
unisolated and in the real sandbox, and run stand-in agents that take
too much memory in several processes (one of them leaving its session), start too
many processes or threads, and make too many files in `/tmp`, unisolated
and in the real sandbox, and check that each is stopped with the reason
and leaves nothing running, and that an ordinary user's agent is refused
a process past the limit inside the sandbox.

Each agent may also write at most as much as a gate build: half the free
space on its folder's disk when it starts. No file it or anything it
starts writes can grow past that (`RLIMIT_FSIZE`, set before the sandbox
starts, so it cannot be raised inside); Claude Code catches the signal
sent at the limit, so its own write fails with "File too large", while
the shell its Bash tool starts puts the signal back to its default, so a
command run there is ended at the limit, the file stopping at exactly the
limit either way. Every half second the runner also looks at how much the
agent's folders have grown since it started (its own folder and, in the
sandbox, its private Claude Code folder) and stops it past the limit or
when they hold more than 100,000 files, saying why (for example
`stopped: it wrote more than 20 GiB to its folders`). The tests run
stand-in agents that write many files past a small limit to their own
folder and, in the real sandbox, to the private Claude Code folder, make
too many files, and write one file past the cap with the signal at its
default, and check that each is stopped or held at the limit, that what
the folder held before does not count, and that an agent within the
limit reports as before.

Scouts run up to four at a time, one per raw table. Those that run at
once share one agent's limits equally, each figure divided by their
number and rounded down, the disk read once before any starts: four
scouts each get a quarter of the memory their processes may hold
together, of the processes and threads, and of the disk, so together
they can never pass what one agent may use; each process may reserve
4 GiB, as any agent's. On the smallest default (4 GiB) a scout still gets
1 GiB to hold. The tests start four stand-in scouts for real, unisolated
and in the real sandbox, check the limits each runs under and the figure
the runner holds each to, and check that a scout writing past its quarter
is stopped while the same scout alone, under the whole limit, is not.

The measurements (`python -m tenx.compare`, `tenx.review_rates`,
`tenx.diagnosis_rates`, `tenx.fix_rates`) run several whole runs at once
in one process. While they run, every default limit in that process (a
build's memory per process and together, its processes and threads and
its disk, which the agents and the contract's count take too) is divided
by the number of runs at once, so together they never pass what one run
may use; an agent's processes still each reserve 4 GiB, while what they
hold together is divided. No more run at once than leave every agent
1 GiB of memory to hold, counting the scouts of an arm that runs them; a
larger `--parallel` is refused. The tests start stand-in agents through
the agent runner in two runs at once, unisolated and in the real
sandbox, and a real dbt build in each of two runs, and check that each
runs under half the limits.

What the sandbox does not cover yet:

- The agents keep network access, which Claude Code needs, so an agent
  could send out the raw data it can read.
- On machines other than x86_64 and aarch64, a socket straight in `/run`
  that a service makes again while an agent runs (Docker restarted, say) is
  visible to that agent from then on, as is any socket that first appears
  after the agent started, and socket files outside `/run` (in a folder of
  yours that is not hidden) can be reached. On those machines with kernels
  before Linux 6.12, or where Landlock is turned off, an agent can also
  connect to sockets bound to abstract names outside the sandbox.
- On machines other than x86_64 and aarch64, the gate's builds and the
  counting process, which have no network and no `/run`, run without the
  filter, so a dbt Python model in the gate's build could still reach a
  socket file outside `/run` and your home folder.
- The names of abstract sockets stay readable in `/proc/net/unix`.
- A gate build's total memory is checked every half second, so its
  processes can pass the limit together by what they take in that time
  before the build is stopped (one process cannot pass its own limit). Run
  as root, where bubblewrap makes no user namespace and the kernel does not
  apply `RLIMIT_NPROC`, or with
  `--unisolated`, a build's number of processes and threads is checked only
  every half second, so a model can start many more in that time (about
  2,000 in a test) before the build is stopped. Its
  disk use is checked every half second, so a model writing many files can
  pass the limit by what it writes in that time before it is stopped (one
  file cannot), and a build run with `--unisolated` is checked only in its
  work folder and could raise its file-size limit if run as root. The
  sandbox's folders in memory are counted apart from it: with a sized
  bubblewrap a build can take at most a quarter of the memory more through
  them, and up to 100,000 empty files between them, about 100 MiB of the
  kernel's memory, checked every half second; with bubblewrap before 0.7.0
  or setuid they are held to the same size by that half-second look, so a
  model or agent can write past it by what it writes in half a second
  (600 MiB took 0.2 s in a test) before it is stopped, at most the half of
  the memory each such folder holds. On machines other than x86_64
  and aarch64, run as root or with bubblewrap before 0.8.0 or setuid, a
  process in the sandbox (an agent's command or a model in a build) can
  make a user namespace of its own and mount an unsized in-memory folder
  there, which no limit counts. An agent's memory, its number of
  processes and threads when run as root or with `--unisolated`, and its
  files in the sandbox's folders in memory are checked only every half
  second, as a gate build's are, and so is how much it has written to its
  folders in all; one that runs `--unisolated` can write elsewhere too,
  held there only by the cap on each file. The contract's counting
  process has the same memory limit, and its spill and file-size limits
  cannot be raised.
- An agent can read and change its own sign-in file, as Claude Code itself
  must, and with network access could send the token out.
- A command run with `--unisolated` can still leave a process the run
  never sees: by asking something outside the run to start it (a user
  service, `at`, a desktop service) or by killing its keeper, as your own
  programs can. Off Linux an unisolated run has no keeper at all.

Until these are closed, run the agents only on data you would be comfortable
sharing with them.
