"""The background-process stdout drain must never park on an orphaned pipe.

Windows regression (#68915): ``read1()`` on a pipe blocks until *every* write
handle closes, and a backgrounded grandchild inherits ours, so EOF may never
arrive. The reader then held the stream's buffer lock forever, which made the
``stdout.close()`` on the finish path (``_release_finished_handles``) deadlock the
tool thread calling ``process_manage kill``/``poll`` — the reported hard hang where
no tool result ever comes back.

``_drain_reader_stream`` is the platform-neutral control flow shared by the POSIX
selector reader and the Windows ``PeekNamedPipe`` reader. These tests drive it
with fake readiness probes, so the *policy* (stop after the post-exit idle window;
never block a read on a quiet pipe) is verified on every host instead of only on
Windows. The live Windows counterpart lives in
``tests/terminal_backends/test_process_registry_windows_live.py``.
"""

from __future__ import annotations

import subprocess
import threading

import pytest

from terminal_backends.environment_output import _READER_IDLE_POLLS_AFTER_EXIT, _drain_reader_stream
from terminal_backends.process_registry import ProcessRegistry
from tests.waiting import wait_until

IDLE_LIMIT = _READER_IDLE_POLLS_AFTER_EXIT


def _noop(_chunk: str) -> None:
    pass


def test_orphaned_pipe_is_abandoned_without_a_blocking_read():
    """Direct child exited, pipe quiet, writer still open: stop, don't read.

    A read here is the blocking ``read1()`` that parks the reader thread — and,
    with it, the buffer lock the finish path needs to close the stream.
    """
    polls = []

    def wait_readable(_timeout):
        polls.append(1)
        return False  # quiet: no bytes, no EOF

    def read_once():
        raise AssertionError("read_once must not run while the pipe is idle")

    _drain_reader_stream(read_once, wait_readable, lambda: 0, _noop)

    assert len(polls) == IDLE_LIMIT, "the idle window must be bounded, not endless"


def test_quiet_pipe_of_a_live_child_is_waited_out():
    """A live (but momentarily quiet) child is never abandoned — only EOF ends it."""
    state = {"probes": 0, "reads": 0}

    def wait_readable(_timeout):
        state["probes"] += 1
        return state["probes"] > 10  # quiet for well past the idle window

    def read_once():
        state["reads"] += 1
        return "late output\n" if state["reads"] == 1 else None

    emitted = []
    _drain_reader_stream(read_once, wait_readable, lambda: None, emitted.append)

    assert emitted == ["late output\n"]
    assert state["reads"] == 2  # the chunk, then the EOF read
    assert state["probes"] > IDLE_LIMIT + 1


def test_new_output_resets_the_idle_window():
    """Output arriving after the child exited restarts the idle count.

    Without the reset, a burst that trails the exit by one poll would be dropped.
    """
    probes = [False] * (IDLE_LIMIT - 1) + [True] + [False] * IDLE_LIMIT
    calls = {"n": 0}

    def wait_readable(_timeout):
        value = probes[calls["n"]]
        calls["n"] += 1
        return value

    def read_once():
        return "trailing tail\n" if calls["n"] == len(probes) - IDLE_LIMIT else None

    emitted = []
    _drain_reader_stream(read_once, wait_readable, lambda: 0, emitted.append)

    assert emitted == ["trailing tail\n"]
    assert calls["n"] == len(probes)  # abandoned only after IDLE_LIMIT *fresh* idles


def test_eof_ends_the_loop_immediately():
    """A readable pipe that reports EOF (all writers closed) ends the drain."""
    reads = []

    def read_once():
        reads.append(1)
        return None

    _drain_reader_stream(read_once, lambda _timeout: True, lambda: 0, _noop)

    assert reads == [1]


def test_closed_fd_ends_the_loop_without_reading():
    """A probe that raises (fd closed under us) stops the drain instead of crashing it."""
    reads = []

    def wait_readable(_timeout):
        raise OSError(9, "Bad file descriptor")

    _drain_reader_stream(lambda: reads.append(1) or None, wait_readable, lambda: 0, _noop)

    assert reads == []


def test_empty_chunk_is_not_output():
    """``""`` is a partial multibyte tail and None is EOF; neither is emitted as text."""
    probes = iter([True, True, True])
    reads = iter(["", "hi\n", None])
    emitted = []

    _drain_reader_stream(lambda: next(reads), lambda _timeout: next(probes), lambda: None, emitted.append)

    assert emitted == ["hi\n"]


def test_idle_window_is_configurable():
    """The bound is a parameter so the drain can be tuned without touching the loop."""
    polls = []

    def wait_readable(_timeout):
        polls.append(1)
        return False

    _drain_reader_stream(lambda: None, wait_readable, lambda: 0, _noop, idle_limit=5)

    assert len(polls) == 5


def test_requested_finish_drains_buffered_tail_without_waiting():
    finish = threading.Event()
    finish.set()
    pending = iter([True, True, False])
    chunks = iter(["tail 1\n", "tail 2\n"])
    emitted = []

    def wait_readable(timeout):
        assert timeout == 0, "a final drain must not wait for more grandchild output"
        return next(pending)

    _drain_reader_stream(lambda: next(chunks), wait_readable, lambda: 0, emitted.append,
                         finish_requested=finish)
    assert emitted == ["tail 1\n", "tail 2\n"]


@pytest.mark.platforms("posix")
def test_posix_background_reader_stops_when_a_grandchild_holds_the_pipe(tmp_path):
    """Without poll()/wait() reconciliation, publish and close while the writer still lives."""
    # The orphan owns stdout until cleanup posts a file, with a timeout if the test dies.
    command = (
        '( n=0; while [ ! -f release ] && [ "$n" -lt 600 ]; do '
        'sleep 0.1; n=$((n+1)); done; touch writer-done ) & '
        "printf 'posix-orphan-tail\\n'"
    )
    registry = ProcessRegistry()
    proc = subprocess.Popen(
        ["sh", "-c", command], cwd=tmp_path, text=True, encoding="utf-8", errors="replace",
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        session = registry.adopt_local(proc, command=command, cwd=str(tmp_path))
        notice = registry.completion_queue.get(timeout=10)
        assert notice["session_id"] == session.id
        assert notice["exit_code"] == 0
        assert notice["output"] == "posix-orphan-tail\n"
        session._reader_thread.join(timeout=5)
        assert not session._reader_thread.is_alive()
        assert proc.stdout.closed
        assert not (tmp_path / "writer-done").exists()
    finally:
        (tmp_path / "release").touch()
        proc.wait(timeout=10)
        wait_until((tmp_path / "writer-done").exists, what="orphan writer cleanup")
