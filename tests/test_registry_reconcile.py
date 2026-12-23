"""Every list heals the ledger: running rows of dead pids become orphaned.

A worker killed by a reboot or a lost client never runs its own teardown, so its
row stays "running" with a pid that no longer exists and every wait on it hangs.
The reconcile pass runs under the registry lock, marks those rows orphaned, and
drops torn lines the tolerant parser already ignores.
"""

import datetime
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


def _stamp(seconds_ago=0):
    return (datetime.datetime.now() - datetime.timedelta(seconds=seconds_ago)).isoformat()


def test_sweep_drops_intent_superseded_by_newer_terminal_row(tmp_path):
    # given a fresh intent row whose session later produced a terminal row
    path = str(tmp_path / "pi-agents.jsonl")
    intent = {
        "session": "superseded",
        "pid": None,
        "status": "pending-dispatch",
        "started": _stamp(60),
    }
    done = {"session": "superseded", "pid": 111, "status": "done", "started": _stamp(30)}
    _write(path, [intent, done])

    # when
    swept = registry_log.sweep_stale_intents(path)

    # then
    assert swept == 1, swept
    assert _rows(path) == [done], _rows(path)


def test_sweep_keeps_fresh_intent_with_no_newer_row(tmp_path):
    # given a fresh intent row alone on the ledger
    path = str(tmp_path / "pi-agents.jsonl")
    fresh = {
        "session": "fresh",
        "pid": None,
        "status": "pending-dispatch",
        "started": _stamp(60),
    }
    _write(path, [fresh])

    # when
    swept = registry_log.sweep_stale_intents(path)

    # then
    assert swept == 0, swept
    assert _rows(path) == [fresh], _rows(path)


def test_sweep_drops_intent_older_than_ttl_with_no_newer_row(tmp_path):
    # given an intent row past the TTL and no other row for its session
    path = str(tmp_path / "pi-agents.jsonl")
    started = datetime.datetime(2024, 1, 1, 0, 0, 0)
    now_ts = (started + datetime.timedelta(hours=25)).timestamp()
    _write(
        path,
        [
            {
                "session": "expired",
                "pid": None,
                "status": "pending-dispatch",
                "started": started.isoformat(),
            }
        ],
    )

    # when
    swept = registry_log.sweep_stale_intents(path, now_ts=now_ts)

    # then
    assert swept == 1, swept
    assert _rows(path) == [], _rows(path)


def test_sweep_keeps_newest_fresh_intent(tmp_path):
    # given an older terminal row and a fresh intent that is the session's newest
    path = str(tmp_path / "pi-agents.jsonl")
    terminal = {"session": "retry", "pid": 111, "status": "done", "started": _stamp(120)}
    intent = {
        "session": "retry",
        "pid": None,
        "status": "pending-dispatch",
        "started": _stamp(30),
    }
    _write(path, [terminal, intent])

    # when
    swept = registry_log.sweep_stale_intents(path)

    # then
    assert swept == 0, swept
    assert _rows(path) == [terminal, intent], _rows(path)


def test_sweep_keeps_intent_with_missing_or_unparseable_started(tmp_path):
    # given intent rows whose started stamp cannot expire them by TTL
    path = str(tmp_path / "pi-agents.jsonl")
    rows = [
        {"session": "missing", "pid": None, "status": "pending-dispatch"},
        {
            "session": "garbled",
            "pid": None,
            "status": "pending-dispatch",
            "started": "not-a-timestamp",
        },
    ]
    _write(path, rows)

    # when
    swept = registry_log.sweep_stale_intents(path, now_ts=2_000_000_000)

    # then
    assert swept == 0, swept
    assert _rows(path) == rows, _rows(path)


def test_sweep_counts_dropped_intents_and_never_drops_non_pending_rows(tmp_path):
    # given two stale intents, a fresh intent, and a non-pending row
    path = str(tmp_path / "pi-agents.jsonl")
    old_started = _stamp(25 * 3600)
    stale_by_ttl = {
        "session": "old",
        "pid": None,
        "status": "pending-dispatch",
        "started": old_started,
    }
    stale_by_terminal = {
        "session": "superseded",
        "pid": None,
        "status": "pending-dispatch",
        "started": _stamp(60),
    }
    done = {"session": "superseded", "pid": 111, "status": "done", "started": _stamp(30)}
    fresh = {
        "session": "fresh",
        "pid": None,
        "status": "pending-dispatch",
        "started": _stamp(30),
    }
    running = {"session": "other", "pid": 222, "status": "running", "started": old_started}
    _write(path, [stale_by_ttl, stale_by_terminal, done, fresh, running])

    # when
    swept = registry_log.sweep_stale_intents(path)

    # then
    assert swept == 2, swept
    assert _rows(path) == [done, fresh, running], _rows(path)

    # and a sweep on the now-clean ledger returns 0
    assert registry_log.sweep_stale_intents(path) == 0


def test_sweep_leaves_clean_ledger_untouched(tmp_path):
    # given a ledger holding only non-pending rows
    path = str(tmp_path / "pi-agents.jsonl")
    _write(path, [{"session": "done", "pid": 333, "status": "done", "started": _stamp(60)}])
    before = os.stat(path).st_mtime_ns

    # when
    swept = registry_log.sweep_stale_intents(path)

    # then
    assert swept == 0, swept
    assert os.stat(path).st_mtime_ns == before


def test_list_sweeps_stale_intents_and_names_the_count(tmp_path):
    # given a registry with a TTL-stale intent, a superseded intent, a fresh one
    ledger = str(tmp_path / "pi-agents.jsonl")
    p.REGISTRY_PATH = ledger
    _write(
        ledger,
        [
            {
                "session": "old",
                "pid": None,
                "status": "pending-dispatch",
                "started": _stamp(25 * 3600),
            },
            {
                "session": "superseded",
                "pid": None,
                "status": "pending-dispatch",
                "started": _stamp(7200),
            },
            {
                "session": "superseded",
                "pid": 111,
                "status": "done",
                "started": _stamp(3600),
            },
            {
                "session": "fresh",
                "pid": None,
                "status": "pending-dispatch",
                "started": _stamp(30),
            },
        ],
    )

    # when
    first = p._pi_manage_impl("list")
    second = p._pi_manage_impl("list")

    # then
    assert first["swept"] == 2, first
    assert first["reconciled"].startswith("reconciled: 0 orphaned rows"), first
    assert "swept" not in second, second
    assert sorted(a["session"] for a in first["agents"]) == ["fresh", "superseded"], first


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
