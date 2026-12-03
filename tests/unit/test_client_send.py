"""A stdin write must never outlive its budget.

A frozen-but-alive pi stops draining its stdin pipe, so a blocking write wedges
the client: no settle, no terminal row, and the parent waits forever. These
tests stall the pipe for real (nobody reads the read end) and demand the send
gives up at SEND_TIMEOUT_S instead, so the existing teardown records a row.
"""

import json
import os
import time

import pi_rpc_client
import pytest
from pi_rpc_client import PiRpcClient

READY_LINE = b'{"type":"extension_ui_request","id":"x","method":"setStatus"}\n'
OVERSIZED = "x" * (1 << 20)  # far past any pipe buffer: the write cannot drain
SHORT_SEND_BUDGET_S = 0.3


class _StalledPi:
    """Fake pi whose stdin pipe nobody drains; scripted stdout for start()."""

    def __init__(self, lines=()):
        self.pid = 424242  # killpg targets a nonexistent group, as the other fakes do
        self.read_fd, write_fd = os.pipe()
        self.stdin = os.fdopen(write_fd, "wb")
        self.stdout = iter(list(lines))

    def terminate(self):
        return None

    def kill(self):
        return None

    def wait(self, timeout=None):
        return 0

    def release(self):
        self.stdin.close()
        os.close(self.read_fd)


@pytest.fixture
def stalled_pi(monkeypatch):
    """A stalled pi plus a short send budget; the pipe is closed after the test."""
    monkeypatch.setattr(pi_rpc_client, "SEND_TIMEOUT_S", SHORT_SEND_BUDGET_S)
    pi = _StalledPi(lines=[READY_LINE])
    yield pi
    pi.release()


def test_send_to_a_stalled_pipe_gives_up_at_the_send_budget(stalled_pi):
    # given a client whose pi never reads its stdin
    client = PiRpcClient()
    client.proc = stalled_pi

    # when a frame larger than the pipe buffer is sent
    started = time.monotonic()
    with pytest.raises(RuntimeError) as raised:
        client._send({"type": "prompt", "message": OVERSIZED})
    elapsed = time.monotonic() - started

    # then the send names the stall instead of blocking forever
    assert elapsed < 5, elapsed
    assert "stopped consuming stdin" in str(raised.value), raised.value
    assert "send timeout after 0.3s" in str(raised.value), raised.value


def test_send_timeout_settles_a_terminal_row(tmp_path, monkeypatch, stalled_pi):
    # given a dispatch whose pi stops draining stdin mid-turn
    monkeypatch.setattr(pi_rpc_client, "REGISTRY_PATH", str(tmp_path / "pi-agents.jsonl"))
    real_init = PiRpcClient.__init__

    def fake_init(self, *args, **kwargs):
        kwargs["proc_factory"] = lambda argv, **spawn: stalled_pi
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(PiRpcClient, "__init__", fake_init)
    monkeypatch.setattr(pi_rpc_client, "_find_pi_binary", lambda: "/usr/local/bin/pi")

    # when
    with pytest.raises(RuntimeError) as raised:
        pi_rpc_client.main(
            [
                "--session-id",
                "stalled-session",
                "--model",
                "m",
                "--prompt",
                OVERSIZED,
                "--timeout",
                "30",
                "--no-session",
            ]
        )

    # then the run settles: a terminal row replaces the running one
    assert "stopped consuming stdin" in str(raised.value), raised.value
    rows = _registry_rows(tmp_path / "pi-agents.jsonl")
    terminal = [row for row in rows if row.get("status") != "running"]
    assert len(terminal) == 1, rows
    assert terminal[0]["status"] == "killed", terminal[0]
    assert terminal[0]["finished"], terminal[0]


def _registry_rows(path):
    with open(path) as handle:
        return [json.loads(line) for line in handle if line.strip()]
