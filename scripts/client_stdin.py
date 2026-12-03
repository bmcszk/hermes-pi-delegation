#!/usr/bin/env python3
"""Bounded writes into a child's stdin pipe.

A pi that freezes without dying stops draining its stdin: the pipe fills and a
blocking write never returns, so the client wedges mid-turn and no terminal row
is ever written. Every write therefore runs under a deadline: the fd goes
non-blocking for the write, writability is awaited with select(), and the
deadline raises with its cause so the caller's teardown can record the exit.
"""

import contextlib
import errno
import os
import select
import time

# One stdin write is budgeted: a frozen-but-alive pi stops draining its pipe, and
# an unbounded write would wedge the client mid-turn with no terminal row ever.
SEND_TIMEOUT_S = 10.0


def write_frame(stdin, payload, timeout_s):
    """Write payload to stdin, giving up after timeout_s seconds.

    Raises RuntimeError when the deadline passes instead of blocking forever.
    """
    fd = _pipe_fd(stdin)
    if fd is None:
        stdin.write(payload)
        stdin.flush()
        return
    deadline = time.monotonic() + timeout_s
    blocking = os.get_blocking(fd)
    os.set_blocking(fd, False)
    try:
        _write_under_deadline(fd, memoryview(payload), deadline, timeout_s)
    finally:
        with contextlib.suppress(OSError, ValueError):
            os.set_blocking(fd, blocking)


def _pipe_fd(stdin):
    """The pipe fd behind stdin; None for a stdin that is not a real file."""
    try:
        return stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return None


def _write_under_deadline(fd, view, deadline, timeout_s):
    """Drain view into fd, waiting for writability until the deadline."""
    while view:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(_stalled_message(timeout_s))
        _readable, writable, _errors = select.select([], [fd], [], remaining)
        if not writable:
            raise RuntimeError(_stalled_message(timeout_s))
        try:
            view = view[os.write(fd, view) :]
        except BlockingIOError:
            continue
        except OSError as exc:
            if exc.errno == errno.EINTR:
                continue
            raise


def _stalled_message(timeout_s):
    return f"pi stopped consuming stdin (send timeout after {timeout_s:g}s)"
