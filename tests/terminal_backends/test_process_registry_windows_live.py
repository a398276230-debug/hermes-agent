"""LIVE Windows E2E for background-executor spawn parity (#70716 / PR salvage).

Runs ONLY on a real Windows host (the on-demand ``windows-venv-e2e.yml``
lane). The systemd cgroup-isolation feature for local background executors
must be a strict no-op on Windows: jobs spawn exactly as before, output is
captured, exit codes are correct, and no systemd code path is ever reached
— even when the process claims gateway identity.

These tests drive the REAL ``ProcessRegistry.spawn_local`` pipe path on the
live Windows process table (real Popen, real Git Bash shell, real reader
thread) — no mocked spawn.
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import Future

import pytest

from terminal_backends.environment_output import windows_pipe_poll
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("windows")  # live Windows background-executor E2E


@pytest.fixture()
def registry(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    import terminal_backends.process_registry as pr

    reg = pr.ProcessRegistry()
    yield reg
    for sid in list(reg._running):
        try:
            reg.kill_process(sid)
        except Exception:
            pass


def _wait_exit(reg, sid, timeout=60):
    def exited():
        sess = reg._finished.get(sid) or reg._running.get(sid)
        return sess if sess is not None and sess._completion_event.is_set() else None

    return wait_until(exited, timeout=timeout, what=f"session {sid} completion")


class TestWindowsSpawnParity:
    def test_background_job_runs_output_and_exit_code_unchanged(self, registry):
        """Plain background job: spawned, output captured, exit code correct."""
        session = registry.spawn_local("echo win-live-parity; exit 7")
        done = _wait_exit(registry, session.id)

        assert done.exit_code == 7
        assert "win-live-parity" in done.output_buffer
        # The systemd scope identity must never be recorded on Windows.
        assert done.systemd_unit == ""

    def test_gateway_identity_never_reaches_systemd_path_on_windows(
        self, registry, monkeypatch
    ):
        """Even with full (faked) gateway identity, the Windows spawn takes
        the legacy path: no scope argv is built, no probe runs, and the job
        behaves exactly as without the identity."""
        from gateway import systemd_scope
        import terminal_backends.process_registry as pr

        monkeypatch.setenv("_HERMES_GATEWAY", "1")
        monkeypatch.setattr(
            "gateway.status.get_running_pid",
            lambda *, cleanup_stale=False: os.getpid(),
        )
        monkeypatch.setattr(
            "gateway.restart.is_gateway_supervisor_process", lambda: True
        )
        monkeypatch.setattr(systemd_scope, "_SYSTEMD_SCOPE_AVAILABLE", None)

        scope_builds = []
        monkeypatch.setattr(
            pr,
            "_build_systemd_scope_argv",
            lambda *a, **k: scope_builds.append(a) or a[0],
        )

        session = registry.spawn_local("echo win-live-gateway; exit 3")
        done = _wait_exit(registry, session.id)

        assert done.exit_code == 3
        assert "win-live-gateway" in done.output_buffer
        assert done.systemd_unit == ""
        assert scope_builds == [], "Windows must never build a systemd scope argv"
        # The availability probe must not have flipped to True on Windows.
        assert systemd_scope._SYSTEMD_SCOPE_AVAILABLE is not True

    def test_kill_process_windows_plain_path(self, registry):
        """kill_process on Windows works without any systemd unit cleanup."""
        session = registry.spawn_local("echo win-live-started; sleep 60")
        wait_until(lambda: "win-live-started" in session.output_buffer, what="job startup")
        result = registry.kill_process(session.id)
        assert result.get("status") in {"killed", "already_exited"}
        assert session.systemd_unit == ""


class TestWindowsOrphanedPipe:
    """A grandchild that outlives the direct child holds our stdout write handle.

    Windows pipes have no ``select()`` and a bare ``read1()`` blocks until every
    write handle closes, so the reader used to park forever — and it parked while
    holding the stream's buffer lock, so the ``stdout.close()`` on the finish path
    deadlocked the tool thread calling ``process_manage kill``/``poll``. Live E2E:
    real Git Bash, real grandchild, real reader thread (#68915).
    """

    @staticmethod
    def _bounded(call):
        """Fail on a deadlock without leaving a non-daemon worker to join."""
        result = Future()

        def run():
            try:
                result.set_result(call())
            except Exception as exc:
                result.set_exception(exc)

        threading.Thread(target=run, daemon=True).start()
        return result.result(timeout=10)

    @pytest.fixture()
    def orphan(self, registry, tmp_path):
        # The disowned writer holds stdout until cleanup releases it, independently
        # of the direct shell's exit. Time out eventually even if the test is killed.
        session = registry.spawn_local(
            '( for ((n=0; n<600; n++)); do [[ -f release ]] && break; sleep 0.1; done; '
            'touch writer-done ) & disown; printf "win-orphan-tail\\n"; exit 7',
            cwd=str(tmp_path),
        )
        registry.arm_completion_notice(session)
        try:
            yield session
            assert not (tmp_path / "writer-done").exists(), "the writer must still hold the pipe"
        finally:
            (tmp_path / "release").touch()
            wait_until((tmp_path / "writer-done").exists, what="orphan writer cleanup")

    def test_orphaned_grandchild_pipe_does_not_park_reader_or_deadlock_poll(self, registry, orphan):
        assert orphan.process.wait(timeout=20) == 7
        polled = self._bounded(lambda: registry.poll(orphan.id))
        assert polled["status"] == "exited", polled
        assert polled["exit_code"] == 7
        assert "win-orphan-tail" in polled["output_preview"].splitlines()
        killed = self._bounded(lambda: registry.kill_process(orphan.id))
        assert killed["status"] == "already_exited", killed
        orphan._reader_thread.join(timeout=5)
        assert not orphan._reader_thread.is_alive()
        assert orphan.process.stdout.closed

    def test_orphaned_grandchild_pipe_publishes_without_reconciliation(self, registry, orphan):
        notice = registry.completion_queue.get(timeout=10)
        assert notice["session_id"] == orphan.id
        assert notice["exit_code"] == 7
        assert "win-orphan-tail" in notice["output"].splitlines()
        orphan._reader_thread.join(timeout=5)
        assert not orphan._reader_thread.is_alive()
        assert orphan.process.stdout.closed

    def test_windows_pipe_poll_reports_data_idle_and_broken(self):
        """Report waiting bytes without consuming them and distinguish idle from EOF."""
        r, w = os.pipe()
        try:
            poll = windows_pipe_poll(r)
            assert poll is not None
            try:
                assert poll() == 0
                os.write(w, b"hello")
                assert poll(0) == 5
                assert os.read(r, 4096) == b"hello"
            finally:
                os.close(w)
            assert poll(0) < 0
            assert os.read(r, 4096) == b""
        finally:
            os.close(r)
