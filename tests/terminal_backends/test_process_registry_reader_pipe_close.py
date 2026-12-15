"""The one-shot exit must publish completion even while a Windows descendant holds stdout (#142193)."""

from __future__ import annotations

import subprocess
import sys
import threading
from concurrent.futures import Future

import pytest

from terminal_backends.process_registry import ProcessRegistry
from tests.waiting import wait_until


@pytest.mark.platforms("windows")
def test_the_one_shot_linger_completes_with_a_reader_owned_pipe(tmp_path, monkeypatch):
    """The linger returns the full tail and the reader closes before the orphan releases stdout."""
    registry = ProcessRegistry()
    writer = (
        "from pathlib import Path\n"
        "import time\n"
        "deadline = time.monotonic() + 60\n"
        "while not Path('release-writer').exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        "Path('writer-done').touch()\n"
    )
    child = (
        "from pathlib import Path\n"
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {writer!r}])\n"
        "deadline = time.monotonic() + 30\n"
        "while not Path('release-parent').exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        "print('parent-tail', flush=True)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", child], cwd=tmp_path,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        text=True, encoding="utf-8", errors="replace",
    )
    try:
        session = registry.adopt_local(proc, command="reader-owned-pipe", cwd=str(tmp_path))
        reconcile = registry._reconcile_local_exit
        result = Future()

        def release_then_reconcile(session):
            # The linger has taken its pending snapshot; the parent can now exit.
            (tmp_path / "release-parent").touch()
            reconcile(session)

        def linger():
            try:
                result.set_result(registry.wait_for_pending_completions(timeout=15, poll_interval=0.2))
            except Exception as exc:
                result.set_exception(exc)

        monkeypatch.setattr(registry, "_reconcile_local_exit", release_then_reconcile)
        threading.Thread(target=linger, daemon=True).start()
        assert session.id in result.result(timeout=20)["completed"]
        notice = registry.completion_queue.get_nowait()
        assert notice["session_id"] == session.id
        assert notice["output"].splitlines() == ["parent-tail"]
        session._reader_thread.join(timeout=5)
        assert not session._reader_thread.is_alive()
        assert proc.stdout.closed
        assert not (tmp_path / "writer-done").exists()
    finally:
        (tmp_path / "release-parent").touch()
        (tmp_path / "release-writer").touch()
        proc.wait(timeout=10)
        wait_until((tmp_path / "writer-done").exists, what="orphan writer cleanup")
