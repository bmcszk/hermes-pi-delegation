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
import datetime
import json
import os
import time

try:
    import fcntl
except ImportError:  # non-POSIX: no lock, appends stay whole-line
    fcntl = None

INTENT_TTL_S = 24 * 3600
_PENDING_STATUS = "pending-dispatch"
_TERMINAL_STATUSES = frozenset({"done", "killed", "timeout", "aborted", "error", "orphaned"})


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


def sweep_stale_intents(path, now_ts=None):
    """Drop resolved or expired pending-dispatch intent rows; return swept count.

    An intent row is a write-ahead record for a dispatch whose real row has not
    landed yet; its lifecycle ends when the real row lands or the TTL expires.
    A pending row goes when the same session has a newer terminal row or when
    its started stamp is older than INTENT_TTL_S. A missing or unparseable
    started stamp never expires by TTL, and non-pending rows are never dropped.
    The rewrite holds the exclusive lock and swaps atomically, mirroring
    reconcile_dead_pids.
    """
    now = time.time() if now_ts is None else now_ts
    with locked_registry(path):
        rows, torn = read_registry_lines(path)
        stale = _stale_intent_indices(rows, now)
        if not stale:
            return 0
        lines = [json.dumps(row) + "\n" for index, row in enumerate(rows) if index not in stale]
        lines.extend(line + "\n" for line in torn)
        write_registry_lines(path, lines)
    return len(stale)


def _stale_intent_indices(rows, now):
    stale = set()
    for index, row in enumerate(rows):
        if row.get("status") != _PENDING_STATUS:
            continue
        if _intent_superseded(rows, index) or _intent_expired(row, now):
            stale.add(index)
    return stale


def _intent_superseded(rows, index):
    intent = rows[index]
    session = intent.get("session")
    return any(
        other_index != index
        and other.get("session") == session
        and other.get("status") in _TERMINAL_STATUSES
        and _is_newer_row(other, other_index, intent, index)
        for other_index, other in enumerate(rows)
    )


def _intent_expired(row, now):
    started = _parse_stamp(row.get("started"))
    return started is not None and now - started > INTENT_TTL_S


def _is_newer_row(candidate, candidate_index, intent, intent_index):
    candidate_stamp = _row_stamp(candidate)
    intent_stamp = _row_stamp(intent)
    candidate_time = _parse_stamp(candidate_stamp)
    intent_time = _parse_stamp(intent_stamp)
    if candidate_time is not None and intent_time is not None:
        if candidate_time != intent_time:
            return candidate_time > intent_time
    elif candidate_stamp and intent_stamp and candidate_stamp != intent_stamp:
        return candidate_stamp > intent_stamp
    return candidate_index > intent_index


def _row_stamp(row):
    return str(row.get("started") or row.get("finished") or "")


def _parse_stamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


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
