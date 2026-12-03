"""Registry log I/O shared by the plugin (reader) and the RPC client (writer).

The registry is one line-delimited JSON file appended by every dispatch and
rewritten whenever a row changes. Plain `open(..., "a").write()` under
concurrency tears lines: a second writer lands mid-record, and a whole-file
rewrite swaps in a shorter file while an append sits at the old offset. The
audit found 4 unparseable lines of 791 that way.

So every mutation takes one exclusive lock (`<registry>.lock`) and replaces the
file with a temp file + `os.replace`, which makes each record whole from any
reader's point of view. Appends keep the single `write()` call of the whole
record plus its newline.
"""

from __future__ import annotations

import contextlib
import json
import os

try:
    import fcntl
except ImportError:  # non-POSIX: no lock, appends stay whole-line
    fcntl = None


def registry_lock_path(path):
    return f"{path}.lock"


@contextlib.contextmanager
def locked_registry(path):
    """Hold the registry's exclusive lock for a read-modify-write."""
    with _flock(path, fcntl.LOCK_EX if fcntl else None):
        yield


@contextlib.contextmanager
def shared_registry(path):
    """Hold the registry's shared lock around a pure read.

    Without it a reader tailing the file mid-append sees the first half of a
    record as a trailing line and its second half as the next one. The lock
    makes a read whole; the tolerant parser below still covers files left torn
    by a crash or by an older writer.
    """
    with _flock(path, fcntl.LOCK_SH if fcntl else None):
        yield


@contextlib.contextmanager
def _flock(path, mode):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if mode is None:
        yield
        return
    with open(registry_lock_path(path), "a+") as handle:
        fcntl.flock(handle, mode)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def read_registry_lines(path):
    """(rows, torn) for the registry: parsed dicts plus the unparseable texts.

    Lock-free by design: every caller either holds `locked_registry` already or
    wraps this in `read_registry`, so the lock is taken once per operation.
    """
    try:
        with open(path) as handle:
            lines = [line for line in handle if line.strip()]
    except FileNotFoundError:
        return [], []
    rows, torn = [], []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            torn.append(line.rstrip("\n"))
    return rows, torn


def read_registry(path):
    """Registry rows plus torn lines, read under the shared lock."""
    with shared_registry(path):
        return read_registry_lines(path)


def write_registry_lines(path, lines):
    """Replace the registry with exactly these lines, atomically."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.swap-{os.getpid()}-{os.urandom(4).hex()}"
    with open(tmp, "w") as handle:
        handle.writelines(lines)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def reconcile_dead_pids(path, pid_alive=None):
    """Orphan running rows whose pid is gone; drop torn lines. (repaired, dropped).

    A worker killed without running its own teardown leaves a row claiming a
    run: nothing ever settles it and every wait on it hangs. The rewrite holds
    the exclusive lock and swaps atomically, so a reader sees the old ledger or
    the healed one, never a half-written mix. Torn lines go: the tolerant
    parser already ignores them, so dropping them loses no fact.
    """
    alive = pid_alive or _pid_alive
    with locked_registry(path):
        rows, torn = read_registry_lines(path)
        if not rows and not torn:
            return 0, 0
        lines, repaired = [], 0
        for row in rows:
            healed, orphaned = _orphan_if_dead(row, alive)
            lines.append(json.dumps(healed) + "\n")
            if orphaned:
                repaired += 1
        if repaired or torn:
            write_registry_lines(path, lines)
    return repaired, len(torn)


def _orphan_if_dead(row, pid_alive):
    """(row, changed): a running row whose pid is not alive becomes orphaned."""
    if row.get("status") != "running" or pid_alive(row.get("pid")):
        return row, False
    orphaned = dict(row, status="orphaned")
    stamp = row.get("finished") or row.get("started")
    if stamp:
        orphaned["orphaned_from"] = stamp
    return orphaned, True


def _pid_alive(pid):
    """os.kill-based liveness; the default probe for reconcile_dead_pids."""
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def append_registry_line(path, line):
    """Append one complete record in a single write() call.

    Holds the same lock as the rewrite path: a rewriter that snapshotted the
    file mid-append would otherwise merge a half record into its clean copy,
    which is exactly how a torn line survives an atomic rewrite.
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with locked_registry(path), open(path, "a") as handle:
        handle.write(line if line.endswith("\n") else line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
