"""How much memory a process and everything it started hold together.

A limit on each process (``RLIMIT_DATA``) does not stop a program that
starts many processes, each under it. These functions find a process's
whole tree from ``/proc`` and add up the memory its processes hold, each
counted for its share of the pages it shares with others, and how many
processes and threads it runs, so that a caller can stop the tree when
either passes a limit. They also count the files in a sandbox's folders
held in memory, which no limit on a process counts, and end a tree.
"""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path

PROC = Path("/proc")
# What a process holds in its rollup, in kB: its share of its private and
# shared-memory pages, and of those swapped out. Files mapped from disk are
# left out: the kernel can drop and read them again.
ROLLUP_FIELDS = ("Pss_Anon", "Pss_Shmem", "SwapPss")
# The same from the status file, which anyone may read but which counts a
# page shared with other processes in full in each of them: never less.
STATUS_FIELDS = ("RssAnon", "RssShmem", "VmSwap")
# Where a process's number of threads is among its stat fields after the
# command name (field 20 of proc_pid_stat(5), counting from 1 at its pid).
STAT_THREADS = 17
# How long ``end_tree`` keeps killing what it finds, and how often it looks.
END_TREE_SECONDS = 2.0
END_TREE_LOOK_SECONDS = 0.01


def tree(root: int, proc: Path = PROC) -> set[int]:
    """``root``, every process descended from it, and any still in its group.

    In a PID namespace a process whose parent ends is handed to the
    namespace's first process, so it stays in the tree. Outside one it is
    handed elsewhere, and is still found while it keeps the group (the
    group is ``root``'s own number, as for a process started in a new
    session).
    """
    return set(_tree(root, _scan(proc)))


def _scan(proc: Path) -> dict[int, tuple[int, int, int]]:
    """Every process's parent, group and number of threads, by process number.

    A process whose thread count cannot be read counts as one thread.
    """
    found = {}
    for entry in _numbered(proc):
        fields = _stat(proc / entry / "stat")
        if fields is None or len(fields) < 3:
            continue
        try:
            parent, group = int(fields[1]), int(fields[2])
        except ValueError:
            continue
        try:
            threads = max(1, int(fields[STAT_THREADS]))
        except (IndexError, ValueError):
            threads = 1
        found[int(entry)] = (parent, group, threads)
    return found


def _tree(root: int, scan: dict[int, tuple[int, int, int]]) -> dict[int, int]:
    """The processes of ``root``'s tree in ``scan``, each with its threads."""
    children: dict[int, list[int]] = {}
    found = {root}
    for pid, (parent, group, _) in scan.items():
        children.setdefault(parent, []).append(pid)
        if group == root:
            found.add(pid)
    waiting = list(found)
    while waiting:
        for child in children.get(waiting.pop(), []):
            if child not in found:
                found.add(child)
                waiting.append(child)
    return {pid: scan[pid][2] if pid in scan else 1 for pid in found}


def memory(pid: int, proc: Path = PROC) -> int | None:
    """The bytes process ``pid`` holds, or None when it has gone.

    Its share of each page from its rollup where that can be read and has
    the fields; otherwise from its status file, which overcounts shared
    pages. A process that makes its rollup unreadable to hide its size is
    counted from its status file.
    """
    rollup = _fields(proc / str(pid) / "smaps_rollup")
    if rollup is not None and all(name in rollup for name in ROLLUP_FIELDS[:2]):
        return sum(rollup.get(name, 0) for name in ROLLUP_FIELDS) * 1024
    status = _fields(proc / str(pid) / "status")
    if status is None:
        return None
    return sum(status.get(name, 0) for name in STATUS_FIELDS) * 1024


def tree_memory(root: int, proc: Path = PROC) -> int:
    """The bytes ``root`` and every process in its tree hold together."""
    return tree_usage(root, proc)[0]


def tree_usage(root: int, proc: Path = PROC) -> tuple[int, int]:
    """The bytes ``root``'s tree holds and how many threads it runs, from one look.

    Each process counts for its threads (a process is at least one).
    A ``root`` that has gone counts as one thread holding nothing.
    """
    return tree_look(root, proc)[:2]


def tree_look(root: int, proc: Path = PROC) -> tuple[int, int, set[int]]:
    """``tree_usage`` and the processes of ``root``'s tree, from the same look."""
    found = _tree(root, _scan(proc))
    held = sum(memory(pid, proc) or 0 for pid in found)
    return held, sum(found.values()), set(found)


def end_tree(root: int, limit: float = END_TREE_SECONDS, proc: Path = PROC) -> None:
    """Kill every process in ``root``'s tree other than ``root``, until none is left.

    For a run's first process that has not been reaped yet, before its
    group is killed: a process that left the group is found through its
    parents while ``root`` is alive, so it is killed before it can be
    handed outside the tree. Processes that have ended but wait to be
    reaped are left alone. Whatever a killed process had started is found
    on the next look; after ``limit`` seconds what is left stays.
    """
    deadline = time.monotonic() + limit
    while True:
        found = [pid for pid in tree(root, proc) if pid != root and _running(pid, proc)]
        if not found:
            return
        for pid in found:
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        if time.monotonic() >= deadline:
            return
        time.sleep(END_TREE_LOOK_SECONDS)


def _running(pid: int, proc: Path = PROC) -> bool:
    """Whether ``pid`` is there and has not ended (an ended one waits to be reaped)."""
    fields = _stat(proc / str(pid) / "stat")
    return fields is not None and alive(fields)


def alive(fields: list[str]) -> bool:
    """Whether the process whose stat ``fields`` (after its name) these are has not ended.

    A process whose first thread has ended shows as ended while its other
    threads still run and hold its files, so it counts as running until
    it has one thread left.
    """
    if not fields:
        return False
    if fields[0] not in ("Z", "X"):
        return True
    try:
        return int(fields[STAT_THREADS]) > 1
    except (IndexError, ValueError):
        return False


def folder_files(pids: set[int], folders: tuple[Path, ...], proc: Path = PROC) -> int:
    """How many files and folders a sandbox's in-memory ``folders`` hold, in all.

    ``folders`` are paths as the sandbox sees them; each is the top of a
    file system of its own (one empty folder bubblewrap made in memory).
    They are reached through the root of the first of ``pids`` that runs in
    another mount namespace than this process, and each one's count of
    used file entries is read from the file system itself, not by walking
    it. The folder itself is not counted. 0 when no process of ``pids`` is
    in another mount namespace, and for a folder whose count cannot be
    read, that has no limit on its entries, or that is still the
    computer's own because the sandbox is being set up.
    """
    return sum(
        max(0, found.f_files - found.f_ffree - 1)
        for found in _folder_stats(pids, folders, proc)
        if found.f_files
    )


def folder_bytes(pids: set[int], folders: tuple[Path, ...], proc: Path = PROC) -> int:
    """The most bytes any one of a sandbox's in-memory ``folders`` holds.

    Reached as ``folder_files`` reaches them, and read from each file
    system's own count of used blocks. 0 when no process of ``pids`` is in
    another mount namespace, or while the sandbox is being set up.
    """
    used = [
        (found.f_blocks - found.f_bfree) * found.f_frsize
        for found in _folder_stats(pids, folders, proc)
    ]
    return max(used, default=0)


def _folder_stats(pids: set[int], folders: tuple[Path, ...], proc: Path):
    """``statvfs`` of each of ``folders`` as the first of ``pids`` in another mount namespace sees it.

    While bubblewrap sets a sandbox up, its process is in the new mount
    namespace but still has the computer's own root, so a folder on the
    same device as this process finds at its path is the computer's, not
    the sandbox's, and is passed over. The device is read first: a path
    can turn from the computer's folder into the sandbox's between the two
    reads, never back.
    """
    try:
        own = os.readlink(proc / "self" / "ns" / "mnt")
    except OSError:
        return
    for pid in sorted(pids):
        try:
            if os.readlink(proc / str(pid) / "ns" / "mnt") == own:
                continue
        except OSError:
            continue
        for folder in folders:
            try:
                seen = proc / str(pid) / "root" / folder.relative_to("/")
                device = _device(seen)
                if device is None or device == _device(folder):
                    continue
                yield os.statvfs(seen)
            except (OSError, ValueError):
                continue
        return


def _device(path: Path) -> int | None:
    """The number of the device ``path`` is on; None when it cannot be read."""
    try:
        return os.stat(path).st_dev
    except OSError:
        return None


def _numbered(proc: Path) -> list[str]:
    try:
        return [entry.name for entry in proc.iterdir() if entry.name.isdigit()]
    except OSError:
        return []


def _stat(path: Path) -> list[str] | None:
    """The fields of a stat file after the command name, which may hold spaces or brackets."""
    try:
        return path.read_text().rpartition(")")[2].split()
    except (OSError, ValueError):
        return None


def _fields(path: Path) -> dict[str, int] | None:
    """A ``Name:  123 kB`` file's sizes by name, in kB; None when it cannot be read."""
    try:
        text = path.read_text()
    except (OSError, ValueError):
        return None
    sizes = {}
    for line in text.splitlines():
        name, _, value = line.partition(":")
        parts = value.split()
        if len(parts) == 2 and parts[1] == "kB" and parts[0].isdigit():
            sizes[name] = int(parts[0])
    return sizes
