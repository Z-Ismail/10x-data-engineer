"""Run an agent where it can see only the files its work needs.

An agent's tools reach further than their names suggest: ``dbt`` reaches
DuckDB, which reads any file the process can, and a dbt Python model runs
any Python. So limits on which tools an agent may call do not keep files
from it. A sandbox does: the operating system decides what the agent's
process, and every process it starts, can see.

On Linux the sandbox is bubblewrap. Inside it the computer's files are
read-only; the home folder, the temporary folders and every path the caller
hides are replaced by empty folders that vanish when the sandbox ends; then
only the paths the work needs are put back. The agent's processes get their
own process ids and stop when the runner stops.

Where no sandbox can be set up, the run is refused, unless the caller asks
for an unisolated run on purpose, and that run is then marked as such.
"""

from __future__ import annotations

import ctypes
import os
import re
import site
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from platform import machine
from shutil import which
from textwrap import indent
from typing import Protocol

from tenx import seccomp

BWRAP_INSTALL = (
    "sudo apt install bubblewrap (Debian, Ubuntu) or sudo dnf install bubblewrap (Fedora)"
)
# Folders every sandbox empties, as well as the home folder; programs may
# write to them, and what they write vanishes with the sandbox.
SCRATCH_FOLDERS = (Path("/tmp"), Path("/var/tmp"))
# Folders every sandbox hides behind an empty read-only folder. /run/user
# holds the user's own sockets, such as an ssh agent's.
COVERED_FOLDERS = (Path("/run/user"),)
# Where the system keeps its sockets, such as Docker's and the D-Bus system
# bus. A socket file stays reachable through a read-only mount and from
# another network namespace, so a process cut off from the network is not
# shown this folder either. Agents keep it: name lookups can depend on it.
SOCKETS_FOLDER = Path("/run")
# Agents keep the network but not the system's sockets: every socket found in
# these folders when the sandbox starts is covered. Docker's socket alone
# gives control of the computer to whoever may use it.
SOCKET_FOLDERS = (SOCKETS_FOLDER, Path("/var/run"))
# Except the ones that only answer name lookups, which can need them.
KEPT_SOCKETS = (Path("/run/systemd/resolve"), Path("/run/nscd"))
CHECK_SECONDS = 30
# Every empty folder the sandbox makes is held in memory, and by default each
# may grow to half the computer's memory, outside every limit on a process's
# own memory. The folders a program may write to (the home folder, /tmp,
# /var/tmp and /dev/shm) each get a sixteenth, so the four hold a quarter at
# most; the ones that only hide something are read-only.
MEMORY_FOLDER_SHARE = 16
MEMORY_FOLDER_FLOOR = 256 * 1024**2
# A process that may make a user namespace of its own gets every capability
# inside it: it could mount an in-memory folder of its own, sized by no
# limit and seen by nothing that watches the sandbox, and reach kernel code
# an unprivileged process cannot. bubblewrap's --disable-userns (0.8.0 and
# later, with --unshare-user) keeps everything in the sandbox from making
# one.
NO_NESTED_NAMESPACES = ["--unshare-user", "--disable-userns"]
# Run as root, bubblewrap leaves the command every capability it had, and
# with them the command could unmount what hides a file or remount the
# computer's root read-write. Dropping all of them changes nothing for an
# ordinary user, whose sandbox has none.
NO_CAPABILITIES = ["--cap-drop", "ALL"]
# A socket bound to an abstract name has no file to cover: it belongs to the
# network, which agents share with the computer. Landlock (Linux 6.12 and
# later, its ABI 6) can keep a process and its children from connecting to
# any abstract socket made outside them.
LANDLOCK_SCOPE_ABI = 6
# Exit code of the launcher when it cannot keep the command from those sockets.
SCOPE_FAILED = 126
# Run inside the sandbox before the agent: keep this process from sockets,
# then become the agent, which inherits each limit with everything it
# starts. Any failed step stops here, so the agent never runs without a
# limit it was meant to have.
LAUNCHER_START = (
    f"SCOPE_FAILED = {SCOPE_FAILED}\n"
    + """\
import ctypes, os, sys


def fail(what, error):
    sys.stderr.write(f"cannot keep the agent from {what}: {error}\\n")
    sys.exit(SCOPE_FAILED)
"""
)
# Landlock's scope: no connecting to abstract sockets made outside.
LANDLOCK_STEP = """
CREATE_RULESET, RESTRICT_SELF = 444, 446
SET_NO_NEW_PRIVS = 38
SCOPE_ABSTRACT_UNIX_SOCKET = 1


class Ruleset(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ("fs", "net", "scoped")]


libc = ctypes.CDLL(None, use_errno=True)
ruleset = Ruleset(0, 0, SCOPE_ABSTRACT_UNIX_SOCKET)
size = ctypes.c_size_t(ctypes.sizeof(ruleset))
fd = libc.syscall(CREATE_RULESET, ctypes.byref(ruleset), size, ctypes.c_uint32(0))
if (
    fd < 0
    or libc.prctl(SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0
    or libc.syscall(RESTRICT_SELF, fd, ctypes.c_uint32(0)) != 0
):
    fail("abstract sockets", os.strerror(ctypes.get_errno()))
os.close(fd)
"""
# The seccomp filter: no new Unix socket at all (tenx.seccomp).
FILTER_STEP = (
    "\ntry:\n"
    + indent(seccomp.install_source, "    ")
    + """\
except OSError as error:
    fail("Unix sockets", error.strerror)
"""
)
LAUNCHER_END = "\nos.execvp(sys.argv[1], sys.argv[1:])\n"


def launcher(scope: bool, program: bytes | None) -> str:
    """The launcher's Python: Landlock's scope if ``scope``, the filter ``program`` if given."""
    source = LAUNCHER_START
    if scope:
        source += LANDLOCK_STEP
    if program:
        source += f"\nPROGRAM = bytes.fromhex({program.hex()!r})\n" + FILTER_STEP
    return source + LAUNCHER_END


# What a sandboxed process is given of the caller's environment. Anything
# else stays outside: a token, a cloud key or a database address in the
# environment would otherwise be readable by the agent and by any model it
# writes (dbt's env_var, a Python model, a shell command).
#
# Every sandboxed process: where programs are, who and where it is, and how
# to print text. The temporary-folder variables are left out, so programs use
# the sandbox's own empty /tmp.
PROCESS_NAMES = frozenset({"PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TZ"})
PROCESS_PREFIXES = ("LC_",)
# An agent as well: what Claude Code needs to sign in and reach its service,
# through a proxy and with extra certificates if the user has them.
AGENT_NAMES = frozenset(
    {
        "HTTPS_PROXY",
        "https_proxy",
        "HTTP_PROXY",
        "http_proxy",
        "NO_PROXY",
        "no_proxy",
        "NODE_EXTRA_CA_CERTS",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "DISABLE_TELEMETRY",
        "DISABLE_ERROR_REPORTING",
        "DISABLE_AUTOUPDATER",
        "DO_NOT_TRACK",
        "API_TIMEOUT_MS",
    }
)
AGENT_PREFIXES = ("ANTHROPIC_", "CLAUDE_")
# Names a user asks for on purpose, separated by commas.
PASS_VARIABLE = "TENX_SANDBOX_ENV"


class SandboxError(Exception):
    """No sandbox can be set up here, or the paths asked for cannot be kept apart."""


@dataclass(frozen=True)
class Mounts:
    """What an agent may see, and what it must never see.

    ``workspace`` is the agent's working folder, and the only place it can
    write to and keep. ``writable`` paths can also be written, for a tool's
    own state. ``read_only`` paths are visible and cannot be changed.
    ``hidden`` paths are never visible, wherever they are. ``files`` are
    single files shown read-write at another path, as (source, target)
    pairs; the target must be inside the workspace or a writable folder.
    With ``network`` off, the command has no network but its own loopback
    and none of the system's sockets folder. With it on, the system's
    sockets are covered one by one, except those for name lookups.
    With ``scratch`` off, the in-memory folders a command could otherwise
    write to (the home folder, the scratch folders and /dev/shm) are
    read-only, for a command that writes only to its workspace.
    """

    workspace: Path
    read_only: tuple[Path, ...] = ()
    writable: tuple[Path, ...] = ()
    hidden: tuple[Path, ...] = ()
    files: tuple[tuple[Path, Path], ...] = ()
    network: bool = True
    scratch: bool = True


class Sandbox(Protocol):
    """Starts a command so that it sees only what its mounts allow."""

    name: str
    isolated: bool

    def command(self, command: list[str], mounts: Mounts) -> list[str]:
        """The command line that runs ``command`` inside the sandbox."""
        ...

    def describe(self) -> str:
        """One line for the run's report."""
        ...


# Exit code of the keeper when the run that started it has already ended.
KEEPER_REFUSED = 125
# How long the keeper keeps killing what a command left, and how often it looks.
KEEPER_END_SECONDS = 10.0
KEEPER_LOOK_SECONDS = 0.05
# Started in front of an unisolated command on Linux, where no sandbox ends
# what the command starts: become a child subreaper, so that every process
# the command starts stays below this one even when its own parent ends or
# it leaves its session, then start the command and wait. When the command
# ends, kill whatever it left (this process's children, a generation at a
# time, each reaped here, so no number killed can belong to another
# process), then end as the command did. When the run that started it ends
# (its parent changes; a parent-death signal would follow the thread that
# started it, not the run), kill everything and end. A SIGTERM or SIGHUP
# sent to it is passed on to the command; a handled signal is reset when
# the command starts, so the command keeps its own defaults.
KEEPER = f"""\
import ctypes, os, resource, signal, sys, time

runner = int(sys.argv[1])
if os.getppid() != runner:
    sys.stderr.write("the run that started this command has already ended\\n")
    sys.exit({KEEPER_REFUSED})
ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
status = None
child = 0
passed = (signal.SIGTERM, signal.SIGHUP)


def pass_on(kind, frame):
    if status is None and child:
        try:
            os.kill(child, kind)
        except OSError:
            pass


for kind in passed:
    signal.signal(kind, pass_on)
child = os.fork()
if child == 0:
    for kind in passed:
        signal.signal(kind, signal.SIG_DFL)
    try:
        os.execvp(sys.argv[2], sys.argv[2:])
    except OSError as error:
        sys.stderr.write(f"{{sys.argv[2]}}: {{error.strerror}}\\n")
    os._exit(127)


def children():
    me = str(os.getpid())
    found = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                with open(f"/proc/{{entry}}/stat") as stat:
                    fields = stat.read().rpartition(")")[2].split()
            except OSError:
                continue
            # Ended, unless its first thread ended while others run on.
            ended = fields[0:1] in (["Z"], ["X"]) and fields[17:18] == ["1"]
            if len(fields) > 1 and fields[1] == me and not ended:
                found.append(int(entry))
    return found


def end():
    deadline = time.monotonic() + {KEEPER_END_SECONDS}
    while time.monotonic() < deadline:
        for pid in children():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            return
        time.sleep(0.01)


while status is None:
    pid, found = os.waitpid(-1, os.WNOHANG)
    if pid == child:
        status = found
    elif pid == 0:
        if os.getppid() != runner:
            end()
            os._exit(1)
        time.sleep({KEEPER_LOOK_SECONDS})
end()
code = os.waitstatus_to_exitcode(status)
if code < 0:
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if -code != signal.SIGKILL:
        signal.signal(-code, signal.SIG_DFL)
    os.kill(os.getpid(), -code)
    code = 128 - code
os._exit(code)
"""


def kept(command: list[str]) -> list[str]:
    """``command`` started through the keeper, for this process to run."""
    python = os.path.normpath(os.path.abspath(sys.executable))
    return [python, "-I", "-c", KEEPER, str(os.getpid()), *command]


@dataclass(frozen=True)
class Unisolated:
    """No sandbox: the command sees every file the user can. Only on request.

    On Linux the command starts through the keeper, so that nothing it
    starts outlives it or the run.
    """

    name: str = "none"
    isolated: bool = False

    def command(self, command: list[str], mounts: Mounts) -> list[str]:
        if not sys.platform.startswith("linux"):
            return list(command)
        return kept(list(command))

    def describe(self) -> str:
        return "none (--unisolated): the agents could read and change any file you can"


def environment(
    sandbox: Sandbox, source: Mapping[str, str] | None = None, agent: bool = False
) -> dict[str, str]:
    """The environment a process started in ``sandbox`` is given.

    Without isolation, the whole of ``source`` (the caller's environment by
    default), as the user chose. In a sandbox, only the names every process
    needs, those an agent needs when ``agent`` is set, and any the user
    names in TENX_SANDBOX_ENV.
    """
    source = os.environ if source is None else source
    # Anything not marked unisolated is treated as a sandbox.
    if not getattr(sandbox, "isolated", True):
        return dict(source)
    names, prefixes = set(PROCESS_NAMES), PROCESS_PREFIXES
    if agent:
        names |= AGENT_NAMES
        prefixes += AGENT_PREFIXES
    names |= {name.strip() for name in source.get(PASS_VARIABLE, "").split(",") if name.strip()}
    return {
        name: value for name, value in source.items() if name in names or name.startswith(prefixes)
    }


def python_folders() -> tuple[Path, ...]:
    """The folders holding the running Python and the packages it imports.

    The sandbox hides the home folder, where a virtual environment or a
    user's own packages are often installed, so a command run with this
    Python inside the sandbox needs these shown again, read-only.
    """
    folders = [Path(sys.prefix), Path(sys.base_prefix), Path(sys.executable).parent]
    if site.ENABLE_USER_SITE:
        folders.append(Path(site.getusersitepackages()))
    unique: list[Path] = []
    for folder in folders:
        folder = folder.resolve()
        if folder.is_dir() and folder not in unique:
            unique.append(folder)
    return tuple(unique)


def path_links(path: str | Path) -> tuple[tuple[Path, str], ...]:
    """Every link met on the way to the file ``path`` names, with what each link says.

    In the order they are followed, as the kernel follows them; a link that
    leads to a link is listed, then the one it leads to. A chain that does
    not end within 40 links (the kernel's own limit) stops there.
    """
    found: list[tuple[Path, str]] = []
    pending = list(Path(os.path.abspath(path)).parts[1:])
    current = Path("/")
    while pending:
        part = pending.pop(0)
        if part == "..":
            current = current.parent
            continue
        if part in ("", "."):
            continue
        candidate = current / part
        if not candidate.is_symlink():
            current = candidate
            continue
        if len(found) == 40:
            break
        value = os.readlink(candidate)
        found.append((candidate, value))
        target = Path(value)
        if target.is_absolute():
            current = Path("/")
            pending = [*target.parts[1:], *pending]
        else:
            pending = [*target.parts, *pending]
    return tuple(found)


def python_links() -> tuple[tuple[Path, str], ...]:
    """The links on the way from this Python's path to the interpreter.

    uv points a virtual environment's python at a link named for the minor
    version in its own folder under the home folder (``cpython-3.12-...``),
    which leads to the installed patch version. The sandbox hides the home
    folder and shows only the resolved folders, so such a link must be made
    again inside it for the environment's python to start.
    """
    return path_links(os.path.normpath(os.path.abspath(sys.executable)))


def landlock_abi() -> int:
    """The Landlock ABI version this kernel offers; 0 where it has none or it is off."""
    if not sys.platform.startswith("linux"):
        return 0
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        # landlock_create_ruleset(NULL, 0, LANDLOCK_CREATE_RULESET_VERSION)
        version = libc.syscall(444, None, ctypes.c_size_t(0), ctypes.c_uint32(1))
    except (OSError, AttributeError):
        return 0
    return max(int(version), 0)


def memory_folder_size() -> int:
    """Bytes each writable in-memory folder may hold: a sixteenth of the memory, at least 256 MiB."""
    try:
        physical = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError):
        physical = 0
    return max(MEMORY_FOLDER_FLOOR, physical // MEMORY_FOLDER_SHARE)


def sizes_folders(executable: str) -> bool:
    """Whether this bubblewrap can size the folders it makes in memory.

    ``--size`` arrived in bubblewrap 0.7.0 and is refused when bubblewrap is
    installed setuid.
    """
    return _lists(executable, "--size")


def disables_userns(executable: str) -> bool:
    """Whether this bubblewrap can keep a sandbox from making user namespaces.

    ``--disable-userns`` arrived in bubblewrap 0.8.0; setuid bubblewrap is
    treated as without it.
    """
    return _lists(executable, "--disable-userns")


def _lists(executable: str, option: str) -> bool:
    """Whether a bubblewrap that is not setuid lists ``option`` in its help."""
    try:
        if os.stat(executable).st_mode & stat.S_ISUID:
            return False
        shown = subprocess.run(
            [executable, "--help"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=CHECK_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return any(line.split()[:1] == [option] for line in shown.stdout.splitlines())


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _order(path: Path) -> tuple[int, str]:
    # Shallowest first, so that a deeper mount lands on top of its parent.
    return len(path.parts), str(path)


def _sockets(folder: Path):
    """Every socket in a folder and the folders in it, links to sockets included."""
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                yield from _sockets(Path(entry.path))
            elif stat.S_ISSOCK(os.stat(entry.path).st_mode):
                yield Path(entry.path)
        except OSError:
            continue


@dataclass(frozen=True)
class Bubblewrap:
    """A bubblewrap sandbox (Linux)."""

    executable: str = "bwrap"
    home: Path = field(default_factory=Path.home)
    scratch: tuple[Path, ...] = SCRATCH_FOLDERS
    covered: tuple[Path, ...] = COVERED_FOLDERS
    sockets: tuple[Path, ...] = SOCKET_FOLDERS
    kept_sockets: tuple[Path, ...] = KEPT_SOCKETS
    # Keep commands that keep the network from abstract sockets made outside
    # them, through the launcher. Needs Landlock ABI 6; default_sandbox
    # turns it on where the kernel has it.
    scope_abstract_sockets: bool = False
    # Keep commands that keep the network from opening any Unix socket, with
    # this seccomp filter (tenx.seccomp), through the same launcher. Covers
    # socket files the sandbox does not hide and abstract sockets on every
    # kernel; default_sandbox sets it where the machine has a filter.
    unix_socket_filter: bytes | None = None
    # Bytes each in-memory folder a command may write to can hold (the home
    # folder, the scratch folders and /dev/shm). None where bubblewrap cannot
    # size them (before 0.7.0, or setuid); default_sandbox sets it otherwise.
    memory_folder_size: int | None = None
    # Keep commands from making user namespaces of their own. False where
    # bubblewrap cannot (before 0.8.0, or setuid) or the runner is root, who
    # would lose access to other users' files in a namespace of its own;
    # default_sandbox sets it otherwise. The seccomp filter, where there is
    # one, refuses new namespaces either way.
    disable_userns: bool = False
    # Leave commands no capabilities (NO_CAPABILITIES). Always on in use;
    # off only to show in tests what a root command could do without it.
    drop_capabilities: bool = True
    name: str = "bubblewrap"
    isolated: bool = True

    @property
    def launched(self) -> bool:
        """Whether commands that keep the network start through the launcher."""
        return self.scope_abstract_sockets or bool(self.unix_socket_filter)

    def command(self, command: list[str], mounts: Mounts) -> list[str]:
        # Commands without the network, such as the gate's builds, cannot
        # reach an abstract socket outside, but can reach a socket file in a
        # folder shown to them, so they are given the filter alone.
        scope = self.scope_abstract_sockets and mounts.network
        if scope or self.unix_socket_filter:
            # The launcher runs with the runner's own Python, shown read-only,
            # by its path tidied but not resolved: a virtual environment's
            # python is a link, and the path given may pass through a folder
            # the sandbox hides.
            source = launcher(scope, self.unix_socket_filter)
            python = os.path.normpath(os.path.abspath(sys.executable))
            command = [python, "-I", "-c", source, *command]
            shown = tuple(p for p in python_folders() if p not in mounts.read_only)
            mounts = replace(mounts, read_only=(*mounts.read_only, *shown))
        workspace = Path(mounts.workspace).resolve()
        hidden = [Path(path).resolve() for path in mounts.hidden]
        # Hidden folders are replaced by empty ones; files are dealt with last.
        # Programs may write to the scratch folders; the others only cover.
        # Each is emptied where it really is: bubblewrap cannot mount over a
        # link to an absolute path, and the link itself, left in the
        # read-only root, then leads to the empty folder.
        scratch = self._resolved((self.home, *self.scratch))
        covers = [*self.covered, *([] if mounts.network else [SOCKETS_FOLDER])]
        covers = [path for path in self._resolved(covers) if path not in scratch]
        kept_apart = scratch + covers
        masks = kept_apart + [path for path in hidden if path.is_dir()]
        masks = sorted({path for path in masks if path.is_dir()}, key=_order)
        binds = [(workspace, "--bind")]
        binds += [(Path(path).resolve(), "--bind") for path in mounts.writable]
        binds += [(Path(path).resolve(), "--ro-bind") for path in mounts.read_only]
        for path, _ in binds:
            if not path.exists():
                raise SandboxError(f"{path} does not exist, so it cannot be shown to the agent")
            for masked in kept_apart:
                if _inside(masked, path):
                    raise SandboxError(
                        f"{path} holds {masked}, which the agent must not see; "
                        "use a folder that does not contain it"
                    )
        files = self._files(mounts.files, [path for path, flag in binds if flag == "--bind"])
        shown = [path for path, _ in binds]
        # Read-only paths need putting back only from under a mask, since
        # everything else is read-only already; writable ones always.
        binds = [
            (path, flag)
            for path, flag in binds
            if flag == "--bind" or any(_inside(path, masked) for masked in masks)
        ]
        binds.sort(key=lambda bind: _order(bind[0]))
        arguments = [self.executable]
        if self.disable_userns:
            arguments += NO_NESTED_NAMESPACES
        arguments += ["--ro-bind", "/", "/", "--dev", "/dev"]
        # /dev/shm is otherwise a folder in /dev's own unsized in-memory folder.
        arguments += [*self._sized(), "--tmpfs", "/dev/shm", "--proc", "/proc"]
        # Every in-memory folder that only covers is made read-only once all
        # is mounted, so nothing can be written to it; /dev as well. A hidden
        # folder emptied again after a folder put back is made read-only by
        # the same step, which reaches the last folder mounted at a path.
        read_only = [Path("/dev")] + ([] if mounts.scratch else [Path("/dev/shm")])
        for path in masks:
            if path in scratch:
                arguments += [*self._sized(), "--tmpfs", str(path)]
                if not mounts.scratch:
                    read_only.append(path)
            else:
                arguments += ["--tmpfs", str(path)]
                read_only.append(path)
        if mounts.network:
            for covering in self._socket_masks(masks):
                arguments += covering
                if covering[0] == "--tmpfs":
                    read_only.append(Path(covering[1]))
        for path, flag in binds:
            arguments += [flag, str(path), str(path)]
        # A link on the way to this Python that an empty folder hid is made
        # again, when what it leads to is shown (python_links).
        for link, value in python_links():
            if (
                any(_inside(link, masked) for masked in masks)
                and not any(_inside(link, bound) for bound, _ in binds)
                and any(_inside(link.resolve(), path) for path in shown)
            ):
                arguments += ["--symlink", value, str(link)]
        for source, target in files:
            arguments += ["--bind", str(source), str(target)]
        # Folders put back are mounted after the empty ones, so a hidden path
        # inside one is visible again, as is a hidden file under no empty
        # folder at all. Either is covered last.
        for path in hidden:
            put_back = any(_inside(path, bound) for bound, _ in binds)
            emptied = any(_inside(path, masked) for masked in masks)
            if emptied and not put_back:
                continue
            if any(_inside(bound, path) for bound, _ in binds):
                raise SandboxError(f"{path} cannot be hidden: a folder shown to the agent is in it")
            if path.is_dir():
                arguments += ["--tmpfs", str(path)]
            else:
                arguments += ["--ro-bind", os.devnull, str(path)]
        for path in dict.fromkeys(read_only):
            arguments += ["--remount-ro", str(path)]
        if not mounts.network:
            arguments.append("--unshare-net")
        arguments += ["--unshare-pid", "--die-with-parent"]
        if self.drop_capabilities:
            arguments += NO_CAPABILITIES
        arguments += ["--chdir", str(workspace), "--"]
        return arguments + list(command)

    def memory_folders(self) -> tuple[Path, ...]:
        """The in-memory folders a command may write to, as it sees them.

        Each is a file system of its own that bubblewrap makes empty: the
        home folder, each scratch folder that exists, and /dev/shm. Each is
        named where it really is, as the sandbox empties it, so that the
        look reads it through the sandbox's root rather than the computer's
        (an absolute link under /proc/<pid>/root leads to the computer's).
        """
        scratch = self._resolved((self.home, *self.scratch))
        return (*[path for path in scratch if path.is_dir()], Path("/dev/shm"))

    @staticmethod
    def _resolved(paths) -> list[Path]:
        """``paths`` with every link on the way followed, each named once."""
        return list(dict.fromkeys(Path(path).resolve() for path in paths))

    @property
    def watched_folder_size(self) -> int | None:
        """Bytes the runner's look holds each in-memory folder to; None where bubblewrap sizes them.

        Where bubblewrap cannot size the folders (before 0.7.0, or setuid),
        each would hold half the computer's memory, so the half-second look
        at the agents and the gate's builds stops one that writes more than
        the figure a sized folder would have to any one of them.
        """
        return memory_folder_size() if self.memory_folder_size is None else None

    def _sized(self) -> list[str]:
        """What sizes the next in-memory folder, where bubblewrap can."""
        if self.memory_folder_size is None:
            return []
        return ["--size", str(self.memory_folder_size)]

    def _socket_masks(self, masks: list[Path]) -> list[list[str]]:
        """What covers each system socket, for a sandbox that keeps the network.

        A socket in its own folder is covered by emptying that folder, so a
        service that makes its socket again while the agent runs is still
        hidden; one straight in a sockets folder, or kept company by a folder
        for name lookups, by an empty file. A link to a socket covers the
        socket it leads to. Folders the user cannot open are passed over: no
        one in the sandbox could reach a socket in them either.
        """
        roots = sorted({Path(path).resolve() for path in self.sockets if Path(path).is_dir()})
        kept = [Path(path).resolve() for path in self.kept_sockets]
        found = {path.resolve() for root in roots for path in _sockets(root)}
        folders, files = set(), set()
        for path in found:
            if any(_inside(path, folder) for folder in kept + masks):
                continue
            parent = path.parent
            own_folder = any(parent != root and _inside(parent, root) for root in roots)
            if own_folder and not any(_inside(folder, parent) for folder in kept):
                folders.add(parent)
            else:
                files.add(path)
        folders = {f for f in folders if not any(f != o and _inside(f, o) for o in folders)}
        files = {f for f in files if not any(_inside(f, folder) for folder in folders)}
        covered = [(path, ["--tmpfs", str(path)]) for path in folders]
        covered += [(path, ["--ro-bind", os.devnull, str(path)]) for path in files]
        return [arguments for _, arguments in sorted(covered, key=lambda item: _order(item[0]))]

    @staticmethod
    def _files(
        files: tuple[tuple[Path, Path], ...], writable: list[Path]
    ) -> list[tuple[Path, Path]]:
        checked = []
        for source, target in files:
            source = Path(source).resolve()
            target = Path(target).parent.resolve() / Path(target).name
            if not source.is_file():
                raise SandboxError(f"{source} is not a file, so it cannot be shown to the agent")
            if not any(_inside(target.parent, folder) for folder in writable):
                raise SandboxError(
                    f"{target} is outside every folder the agent may write to, "
                    "so a file cannot be shown there"
                )
            checked.append((source, target))
        return checked

    def describe(self) -> str:
        unix = (
            "the agents and the gate's builds are kept from opening Unix sockets"
            if self.unix_socket_filter
            else "the agents are not kept from opening Unix sockets (no filter for this machine)"
        )
        abstract = (
            "the agents from abstract sockets outside"
            if self.scope_abstract_sockets
            else "the agents not from abstract sockets outside by Landlock (needs Linux 6.12 "
            "or later)"
        )
        if self.memory_folder_size is None:
            mib = memory_folder_size() // 1024**2
            memory = (
                f"each of their temporary folders in memory is held to {mib} MiB by a look "
                "every half second, as this bubblewrap cannot size them (before 0.7.0, or setuid)"
            )
        else:
            mib = self.memory_folder_size // 1024**2
            memory = f"each of their temporary folders in memory holds at most {mib} MiB"
        if self.disable_userns or self.unix_socket_filter:
            nested = "they cannot make namespaces of their own"
        else:
            nested = (
                "they are not kept from making namespaces of their own (needs the seccomp "
                "filter, on x86_64 or aarch64, or bubblewrap 0.8.0 or later, not setuid, "
                "not run as root)"
            )
        return (
            "bubblewrap: the agents and the gate's builds see only their own folder "
            f"and the files their work needs; {unix}, and {abstract}; {memory}; {nested}"
        )


def check(sandbox: Bubblewrap) -> None:
    """Start a command in the sandbox, so a broken one fails before any agent runs.

    The command is cut off from the network, as the gate's builds are, so a
    sandbox that cannot do that fails here too; where there is a filter for
    Unix sockets, it starts through the launcher with it, as those builds
    do. Where agents are kept from abstract sockets or Unix sockets, a
    second command keeps the network, as agents do, and starts through the
    launcher, so a launcher that cannot run fails here. Each command fails
    if it was left any capability.
    """
    _probe(sandbox, network=False, hint=None)
    if sandbox.launched:
        _probe(sandbox, network=True)


# Ubuntu's switch for its AppArmor restriction on user namespaces: 1 when
# unconfined programs such as bubblewrap may not use them without a profile.
APPARMOR_RESTRICTION = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
APPARMOR_HINT = (
    "AppArmor blocks it here (kernel.apparmor_restrict_unprivileged_userns is 1) "
    "unless bubblewrap has a profile that allows user namespaces, as on Ubuntu "
    "24.04 and later; add one in /etc/apparmor.d/bwrap, such as "
    "'profile bwrap /usr/bin/bwrap flags=(unconfined) { userns, }', and reload AppArmor"
)
REFUSED_RIGHTS_HINT = (
    "A security policy refused it rights inside its own user namespace; on Ubuntu "
    "this is usually AppArmor's restriction on user namespaces, which a profile "
    "for bubblewrap lifts"
)
NO_USER_NAMESPACES_HINT = (
    "This computer does not let ordinary users make user namespaces, or has used "
    "up its limit (user.max_user_namespaces; kernel.unprivileged_userns_clone on "
    "Debian); allow them, or install bubblewrap setuid"
)
SETUP_HINT = "The message is bubblewrap's own and names the step that failed"
# The end of what setuid bubblewrap's unprivileged half says when its
# privileged half has already failed with a message of its own.
LOST_HELPER = ("Can't read from privileged_op_socket", "Can't write to privileged_op_socket")
# The start of each of bubblewrap's messages that a user namespace without
# rights gives, and of those it gives when it cannot make one at all.
REFUSED_RIGHTS = ("setting up uid map", "loopback:")
NO_USER_NAMESPACES = ("No permissions to creat", "Creating new namespace failed")
# bubblewrap's prefix, wherever a write of one of its messages left it.
BWRAP_PREFIX = re.compile(r"bwrap:(?: |$)")


def bwrap_reason(output: str, code: int) -> str:
    """The line of a failed start-up's ``output`` that says why it failed.

    bubblewrap writes each message in several pieces ("bwrap: ", the
    message, its error, the line end), and setuid bubblewrap fails in two
    processes writing to the same pipe, so their pieces can interleave: a
    line may hold only the prefix, end with the other's prefix, or start
    with two. Each line is read without those prefixes and without what the
    unprivileged half says when it loses its privileged half; the last line
    left with a message is given, prefixed once. Only when no line says
    anything else is the lost-helper line given, and with no output at all,
    the exit code.
    """
    found = []
    for line in output.splitlines():
        text = line
        for lost in LOST_HELPER:
            text = text.replace(lost, "")
        words = BWRAP_PREFIX.sub("", text).strip()
        if words:
            found.append(f"bwrap: {words}" if BWRAP_PREFIX.search(line) else line.strip())
    if found:
        return found[-1]
    rest = [line.strip() for line in output.splitlines() if BWRAP_PREFIX.sub("", line).strip()]
    return rest[-1] if rest else f"exit {code}"


def setup_hint(reason: str, restriction: Path | None = None) -> str:
    """What to tell the user after bubblewrap failed with ``reason``.

    ``reason`` is bubblewrap's last line. AppArmor is named only where its
    message says a user namespace was refused rights, and as the cause only
    where the computer's switch says the restriction is on.
    """
    message = reason.removeprefix("bwrap: ")
    if message.startswith(REFUSED_RIGHTS):
        restriction = APPARMOR_RESTRICTION if restriction is None else restriction
        try:
            restricted = restriction.read_text(encoding="ascii").strip() == "1"
        except (OSError, UnicodeDecodeError):
            restricted = False
        return APPARMOR_HINT if restricted else REFUSED_RIGHTS_HINT
    if message.startswith(NO_USER_NAMESPACES):
        return NO_USER_NAMESPACES_HINT
    return SETUP_HINT


LAUNCHER_HINT = (
    "The agents could not be kept from sockets with Landlock's scope or "
    "the seccomp filter, which this computer should allow"
)
# The start-up check's command, in plain sh: fails unless the sandbox has
# left it no capabilities. Run as root, bubblewrap carries on without saying
# so when it is not allowed to drop them, as in a container whose own filter
# refuses capset.
LEFT_CAPABILITIES = "commands in it keep capabilities"
CAPABILITY_CHECK = f"""\
while read -r name value; do
  if [ "$name" = CapEff: ]; then
    case "$value" in
      ""|*[!0]*) echo "{LEFT_CAPABILITIES} (CapEff $value)"; exit 1 ;;
    esac
    exit 0
  fi
done < /proc/self/status
echo "{LEFT_CAPABILITIES} (no CapEff line)"
exit 1
"""
CAPABILITY_HINT = (
    "bubblewrap could not drop them, as happens when run as root in a container "
    "that refuses it; run as an ordinary user"
)


def _probe(sandbox: Bubblewrap, network: bool, hint: str | None = LAUNCHER_HINT) -> None:
    """Run the start-up command; ``hint`` None chooses the hint from the failure."""
    with tempfile.TemporaryDirectory() as folder:
        probe = sandbox.command(
            ["sh", "-c", CAPABILITY_CHECK], Mounts(workspace=Path(folder), network=network)
        )
        try:
            finished = subprocess.run(
                probe,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=CHECK_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SandboxError(f"bubblewrap could not be started: {error}") from error
    if finished.returncode != 0:
        reason = bwrap_reason(finished.stdout, finished.returncode)
        if finished.returncode == SCOPE_FAILED and reason.startswith("cannot keep the agent"):
            hint = LAUNCHER_HINT
        elif reason.startswith(LEFT_CAPABILITIES):
            hint = CAPABILITY_HINT
        elif hint is None:
            hint = setup_hint(reason)
        raise SandboxError(
            f"bubblewrap is installed but cannot set up a sandbox here ({reason}). {hint}"
        )


def default_sandbox(unisolated: bool = False, platform: str | None = None) -> Sandbox:
    """The sandbox for agent runs: bubblewrap on Linux, or a refusal.

    ``unisolated`` gives an unisolated run instead, on purpose.
    """
    if unisolated:
        return Unisolated()
    platform = sys.platform if platform is None else platform
    if not platform.startswith("linux"):
        raise SandboxError(
            f"no tested sandbox on {platform} yet, so agents are not run here; "
            "pass --unisolated to run them without one, on data they may read in full"
        )
    executable = which("bwrap")
    if executable is None:
        raise SandboxError(f"bubblewrap (bwrap) is needed to keep agents apart; {BWRAP_INSTALL}")
    sandbox = Bubblewrap(
        executable,
        scope_abstract_sockets=landlock_abi() >= LANDLOCK_SCOPE_ABI,
        unix_socket_filter=seccomp.unix_socket_filter(machine()),
        memory_folder_size=memory_folder_size() if sizes_folders(executable) else None,
        disable_userns=os.geteuid() != 0 and disables_userns(executable),
    )
    check(sandbox)
    return sandbox
