"""Every list heals the ledger: running rows of dead pids become orphaned.

A worker killed by a reboot or a lost client never runs its own teardown, so its
row stays "running" with a pid that no longer exists and every wait on it hangs.
The reconcile pass runs under the registry lock, marks those rows orphaned, and
drops torn lines the tolerant parser already ignores.
"""

import json
import os
import subprocess
import sys

import registry_log

import __init__ as p


def _write(path, rows, torn=()):
    with open(path, "w") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")
        for line in torn:
            handle.write(line + "\n")


def _rows(path):
    with open(path) as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _by_session(path):
    return {row["session"]: row for row in _rows(path)}


def _alive_only(*live_pids):
    return lambda pid: pid in live_pids


def _dead_pid():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def test_running_row_of_a_dead_pid_becomes_orphaned(tmp_path):
    # given a ledger holding a live run, a crashed run, a finished run, and a
    # line torn mid-write
    path = str(tmp_path / "pi-agents.jsonl")
    _write(
        path,
        [
            {"session": "live", "pid": 111, "status": "running", "started": "t0"},
            {"session": "crash", "pid": 222, "status": "running", "started": "t1"},
            {"session": "done", "pid": 333, "status": "done", "finished": "t2"},
        ],
        torn=['{"session": "half", "pid": 4'],
    )

    # when
    repaired, dropped = registry_log.reconcile_dead_pids(path, pid_alive=_alive_only(111))

    # then the crashed row stops claiming a run, and every other row is untouched
    assert (repaired, dropped) == (1, 1), (repaired, dropped)
    rows = _by_session(path)
    assert rows["crash"]["status"] == "orphaned", rows["crash"]
    assert rows["crash"]["orphaned_from"] == "t1", rows["crash"]
    assert rows["crash"]["pid"] == 222 and rows["crash"]["started"] == "t1", rows["crash"]
    assert rows["live"]["status"] == "running" and "orphaned_from" not in rows["live"]
    assert rows["done"] == {"session": "done", "pid": 333, "status": "done", "finished": "t2"}
    assert sorted(rows) == ["crash", "done", "live"], sorted(rows)


def test_reconcile_leaves_a_healthy_ledger_alone(tmp_path):
    # given a ledger whose only running row belongs to a live pid
    path = str(tmp_path / "pi-agents.jsonl")
    _write(path, [{"session": "live", "pid": 111, "status": "running", "started": "t0"}])
    before = os.stat(path).st_mtime_ns

    # when
    repaired, dropped = registry_log.reconcile_dead_pids(path, pid_alive=_alive_only(111))

    # then nothing is rewritten
    assert (repaired, dropped) == (0, 0), (repaired, dropped)
    assert os.stat(path).st_mtime_ns == before


def test_list_orphans_dead_rows_and_names_the_count(tmp_path):
    # given a registry with one live run, one dead run, and a torn tail
    ledger = str(tmp_path / "pi-agents.jsonl")
    p.REGISTRY_PATH = ledger
    _write(
        ledger,
        [
            {
                "session": "live-run",
                "pid": os.getpid(),
                "status": "running",
                "started": "t0",
            },
            {"session": "dead-run", "pid": _dead_pid(), "status": "running", "started": "t1"},
        ],
        torn=['{"session": "half"'],
    )

    # when
    first = p._pi_manage_impl("list")
    second = p._pi_manage_impl("list")

    # then every list heals the ledger and says so
    assert first["reconciled"] == "reconciled: 1 orphaned rows, 1 torn lines dropped", first
    assert second["reconciled"] == "reconciled: 0 orphaned rows, 0 torn lines dropped", second
    rows = _by_session(ledger)
    assert rows["dead-run"]["status"] == "orphaned", rows["dead-run"]
    assert rows["live-run"]["status"] == "running", rows["live-run"]
