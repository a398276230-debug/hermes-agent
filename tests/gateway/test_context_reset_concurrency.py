"""Exercise typed /new through GatewayRunner with two real handles to a temporary state.db.

The sandbox host does not bundle PiMC. The engine double implements only its reset
hook boundary and calls the real SessionDB watermark archive; no Gateway dispatch,
lease, routing, or transcript storage method is replaced.
"""

import asyncio
import json
import sqlite3
import threading
from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.base import BasePlatformAdapter, BusySessionReply, EphemeralReply
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource, SessionStore
from gateway.turn_lease import SessionTurnLeaseRegistry
from hermes_constants import get_hermes_home
from hermes_state import AsyncSessionDB, SessionDB


_TIMEOUT = 10
_SYSTEM = {"role": "system", "content": "Keep the system prompt"}
_TURN = [
    {"role": "user", "content": "old question"},
    {"role": "assistant", "content": "old answer"},
]


class _ArchiveEngine:
    supports_in_place_reset = True

    def __init__(self):
        self.starts = []
        self.resets = []
        self.before_archive = lambda: None

    def on_session_start(self, session_id, *, session_db, hermes_home, conversation_id):
        self.starts.append((session_id, session_db, hermes_home, conversation_id))
        self.db = session_db

    def on_session_reset(self, *, session_id, mode):
        self.resets.append((session_id, mode))
        self.before_archive()
        watermark = self.db.get_active_message_watermark(session_id)
        self.db.archive_active_up_to(session_id, watermark)


@pytest.fixture
def reset_gateway(tmp_path, monkeypatch):
    home = get_hermes_home()
    assert home.resolve().is_relative_to(tmp_path.resolve())
    (home / "config.yaml").write_text(
        "approvals:\n  destructive_slash_confirm: false\ncontext:\n  engine: reset-test\n",
        encoding="utf-8",
    )
    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)  # no adapter or service startup
    runner.config = GatewayConfig(sessions_dir=home / "sessions", write_sessions_json=False)
    store = SessionStore(runner.config.sessions_dir, runner.config)
    peer = None
    try:
        runner.session_store = store
        runner.hooks = SimpleNamespace(emit_collect=AsyncMock(return_value=[]))
        runner._turn_leases = SessionTurnLeaseRegistry()
        runner._agent_cache_lock = threading.Lock()
        runner._spawn_release_thread = Mock()  # no model clients to close
        runner._persist_active_agents = Mock()  # no runtime status writes
        pending = {}
        runner._delivery_adapter_for = lambda source: SimpleNamespace(
            _pending_messages=pending, get_pending_message=lambda key: pending.pop(key, None),
        )
        monkeypatch.setattr("hermes_cli.plugins.fire_pre_command_hook", Mock())
        monkeypatch.setattr("tools.async_delegation.interrupt_for_session", Mock())

        source = SessionSource(platform=Platform.DISCORD, chat_id="101", user_id="202", chat_type="dm")
        entry = store.get_or_create_session(source)
        key, sid = entry.session_key, entry.session_id
        db = store._db_for_key(key)
        assert isinstance(db, SessionDB) and db.db_path.resolve() == (home / "state.db").resolve()
        runner._session_db = AsyncSessionDB(db)
        peer = SessionDB(db_path=db.db_path)  # another connection, not the store's shared handle
        for msg in _TURN:
            db.append_message(sid, msg["role"], msg["content"])
        store.update_session(key, last_prompt_tokens=123)

        engine = _ArchiveEngine()
        # Inject at plugin discovery only, so post-eviction resets still exercise real selection.
        monkeypatch.setattr(
            "plugins.context_engine.load_context_engine", lambda name: engine if name == "reset-test" else None,
        )
        agent = SimpleNamespace(
            session_id=sid, context_compressor=engine, hard_interrupt=Mock(),
            messages=[_SYSTEM.copy(), *(m.copy() for m in _TURN)],
        )
        runner._agent_cache = {key: (agent, "test")}
        yield SimpleNamespace(runner=runner, store=store, peer=peer, db=db, sid=sid,
                              key=key, source=source, engine=engine, agent=agent, pending=pending, home=home)
    finally:
        if peer is not None:
            peer.close()
        store.close_all_db_handles()


def _event(gw, text):
    # Enter the Gateway command pipeline without requiring a connected/authenticated adapter.
    return MessageEvent(text=text, source=gw.source, message_type=MessageType.TEXT, internal=True)


async def _new(gw, mode):
    return await asyncio.wait_for(gw.runner._handle_message(_event(gw, f"/new {mode}")), _TIMEOUT)


def _snapshot(gw):
    return (
        gw.peer.get_session(gw.sid),
        gw.peer.get_messages(gw.sid, include_inactive=True),
        gw.peer.load_gateway_routing_entries(scope=gw.store._routing_scope()),
        deepcopy(gw.store.lookup_by_session_key(gw.key).to_dict()),
    )


@contextmanager
def _hold(db, sid, kind, owner):
    if kind == "turn":
        acquire, release = db.try_acquire_session_turn_lease, db.release_session_turn_lease
    else:
        acquire, release = db.try_acquire_compression_lock, db.release_compression_lock
    assert acquire(sid, owner)
    try:
        yield
    finally:
        release(sid, owner)


def _assert_locks_reusable(gw):
    assert gw.peer.get_compression_lock_holder(gw.sid) is None
    with _hold(gw.peer, gw.sid, "turn", "probe-turn"):
        with _hold(gw.peer, gw.sid, "compression", "probe-compression"):
            pass


def _assert_reset(gw, reply, mode, old_rows):
    assert isinstance(reply, EphemeralReply) and reply == f"Session reset in place ({mode})"
    assert gw.engine.starts[-1] == (gw.sid, gw.db, str(gw.home), gw.key)
    assert gw.engine.resets[-1] == (gw.sid, mode)
    assert gw.peer.get_messages(gw.sid) == []
    assert gw.peer.get_messages(gw.sid, include_inactive=True) == [
        dict(row, active=0, compacted=1) for row in old_rows
    ]
    session = gw.peer.get_session(gw.sid)
    assert session["message_count"] == 0 and session["ended_at"] is None
    assert not gw.peer.session_count_ge(2)
    route = gw.store.lookup_by_session_key(gw.key)
    assert (route.session_id, route.last_prompt_tokens) == (gw.sid, 0)
    routes = gw.peer.load_gateway_routing_entries(scope=gw.store._routing_scope())
    persisted_route = json.loads(routes[gw.key])
    assert (persisted_route["session_id"], persisted_route["last_prompt_tokens"]) == (gw.sid, 0)
    assert gw.agent.messages == [_SYSTEM]
    assert gw.runner._cached_agent_for(gw.key) is None
    _assert_locks_reusable(gw)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fold", "hard"])
@pytest.mark.parametrize("blocker", ["turn", "compression"])
async def test_new_rejects_foreign_lock_without_partial_reset(reset_gateway, mode, blocker):
    gw = reset_gateway
    before = _snapshot(gw)
    with _hold(gw.peer, gw.sid, blocker, "foreign-worker"):
        reply = await _new(gw, mode)  # must return while the blocker is still held
        assert isinstance(reply, EphemeralReply)
        assert reply == ("Session unavailable or busy" if blocker == "turn" else "Session is compacting")
        assert _snapshot(gw) == before
        assert gw.engine.starts == gw.engine.resets == []
        assert gw.agent.messages == [_SYSTEM, *_TURN]
        assert gw.runner._cached_agent_for(gw.key) is gw.agent
        if blocker == "turn":
            assert not gw.db.try_acquire_session_turn_lease(gw.sid, "probe")
            assert gw.peer.get_compression_lock_holder(gw.sid) is None
        else:
            assert gw.db.get_compression_lock_holder(gw.sid) == "foreign-worker"
            # The losing reset already acquired a turn lease; it must give it back even
            # though it could not acquire compression and the foreign holder is still live.
            with _hold(gw.db, gw.sid, "turn", "probe"):
                pass

    _assert_reset(gw, await _new(gw, mode), mode, before[1])


@pytest.mark.asyncio
async def test_overlapping_new_commands_publish_only_the_winner(reset_gateway):
    gw = reset_gateway
    before = _snapshot(gw)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    finish = threading.Event()

    def pause_with_both_locks_held():
        loop.call_soon_threadsafe(entered.set)
        assert finish.wait(3 * _TIMEOUT), "reset hook did not receive its release signal"

    gw.engine.before_archive = pause_with_both_locks_held
    winner = asyncio.create_task(_new(gw, "fold"))
    try:
        await asyncio.wait_for(entered.wait(), _TIMEOUT)
        assert gw.peer.get_compression_lock_holder(gw.sid) is not None
        assert not gw.peer.try_acquire_session_turn_lease(gw.sid, "probe")
        assert await _new(gw, "hard") == "Session unavailable or busy"
        assert _snapshot(gw) == before
        assert gw.engine.resets == [(gw.sid, "fold")]
    finally:
        finish.set()
        reply = await winner

    _assert_reset(gw, reply, "fold", before[1])


@pytest.mark.asyncio
async def test_new_archive_transaction_rolls_back_and_releases_both_locks(reset_gateway):
    gw = reset_gateway
    before = _snapshot(gw)
    # Abort at the counter update, after SessionDB's UPDATE of the message archive flags.
    gw.peer._execute_write(lambda conn: conn.execute("""
        CREATE TRIGGER fail_reset_counter BEFORE UPDATE OF message_count ON sessions
        WHEN NEW.message_count = 0
        BEGIN SELECT RAISE(ABORT, 'injected reset archive failure'); END
    """))
    try:
        with pytest.raises(sqlite3.IntegrityError, match="injected reset archive failure"):
            await _new(gw, "hard")
        assert gw.engine.resets == [(gw.sid, "hard")]
        assert _snapshot(gw) == before
        assert gw.agent.messages == [_SYSTEM, *_TURN]
        assert gw.runner._cached_agent_for(gw.key) is gw.agent
        _assert_locks_reusable(gw)
    finally:
        gw.peer._execute_write(lambda conn: conn.execute("DROP TRIGGER fail_reset_counter"))

    _assert_reset(gw, await _new(gw, "hard"), "hard", before[1])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, blocker", [("fold", "turn"), ("hard", "compression")])
async def test_busy_new_must_not_interrupt_or_discard_a_turn_before_lock_admission(
    reset_gateway, mode, blocker,
):
    gw = reset_gateway
    before = _snapshot(gw)
    turn = gw.runner._session_state(gw.key).turn
    turn.agent = gw.agent
    generation = gw.runner._begin_session_run_generation(gw.key)
    followup = gw.pending[gw.key] = _event(gw, "queued follow-up")
    await gw.runner._hmwa_acquire_turn_lease(gw.key, generation, gw.store.lookup_by_session_key(gw.key), None)
    token = turn.lease_tokens[generation]
    try:
        with _hold(gw.peer, gw.sid, blocker, "live-worker"):
            reply = await _new(gw, mode)
            assert isinstance(reply, BusySessionReply) and reply == 'Session unavailable or busy'
            guard = asyncio.Event()
            adapter = SimpleNamespace(name='test', _active_sessions={gw.key: guard},
                                      _session_tasks={gw.key: asyncio.current_task()},
                                      _dispatch_inline_reply=AsyncMock(return_value=reply),
                                      cancel_session_processing=AsyncMock())
            await BasePlatformAdapter._dispatch_active_session_command(adapter, _event(gw, '/new'), gw.key, 'new')
            adapter.cancel_session_processing.assert_not_awaited()
            assert adapter._active_sessions[gw.key] is guard
            assert _snapshot(gw) == before
            assert gw.engine.starts == gw.engine.resets == []
            gw.agent.hard_interrupt.assert_not_called()
            assert gw.runner._is_session_run_current(gw.key, generation)
            assert turn.agent is gw.agent and gw.runner._cached_agent_for(gw.key) is gw.agent
            assert gw.pending[gw.key] is followup
            assert turn.lease_tokens[generation] is token and not token.released
    finally:
        gw.runner._release_turn_lease(gw.key, generation)
    assert token.released
    _assert_locks_reusable(gw)
