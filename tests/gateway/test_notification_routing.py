import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.session_notification_routing import expired, has_pending_for, import_routed_notifications, park, register
from persistence import CompressionClosed, PermanentStoreError, SessionId, TurnLeaseLost
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope


OLD = SessionId('qq_group_123_20261205')
NEW = SessionId('qq_group_123_20261206')
OTHER = SessionId('qq_private_123_20261206')


def _open_store(tmp_path):
    return open_persistence(profile_scope(home=tmp_path))


@pytest.mark.asyncio
async def test_retired_process_and_delegation_are_durable_in_cold_scope(tmp_path, monkeypatch):
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.wake import deliver_wake, persist_delegation_delivery

    with _open_store(tmp_path) as store:
        adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={'key': 'test-local-key'}))
        adapter._session_db = store
        store.sessions.create(NewSession(OLD, 'api_server'))
        store.sessions.create(NewSession(SessionId('compression-tip'), 'api_server', parent_session_id=OLD))
        store.sessions.end(OLD, 'compression')
        register(store, OLD, 0)
        register(store, NEW, time.time() + 3600)
        register(store, OTHER, time.time() + 3600)
        store.sessions.create(NewSession(SessionId('explicit-branch'), 'api_server', parent_session_id=OLD,
                                         model_config={'_branched_from': OLD}))
        assert not park(store, 'explicit-branch', 'independent conversation', {}, 'branch')
        never = AsyncMock(side_effect=AssertionError('must not run an old agent'))
        monkeypatch.setattr(adapter, 'run_internal_session_turn', never)
        for _ in range(2):
            await deliver_wake(adapter, session_id='compression-tip', text='[IMPORTANT: proc_job done]', profile='served')
            await persist_delegation_delivery(adapter, session_id=OLD, text='[ASYNC DELEGATION result]',
                                              evt={'delegation_id': 'deleg_123'})
        assert store.sessions.get(NEW) is None
        assert store.messages.read_transcript('compression-tip') == ()
        assert store.lineage.resolve_resume_target(OLD) == 'compression-tip'
        never.assert_not_awaited()

    with _open_store(tmp_path) as store:
        store.sessions.create(NewSession(OTHER, 'api_server'))
        assert import_routed_notifications(store, OTHER, OTHER) == 0
        store.sessions.create(NewSession(NEW, 'api_server'))
        assert import_routed_notifications(store, NEW, NEW) == 2
        assert import_routed_notifications(store, NEW, NEW) == 0
        rows = store.messages.read_transcript(NEW)
        assert [r.content for r in rows] == ['[IMPORTANT: proc_job done]', '[ASYNC DELEGATION result]']
        assert all(r.display_kind == 'routed_notification' for r in rows)
        assert len({r.display_metadata['routed_event_id'] for r in rows}) == 2
        assert any('proc_job' in m.content for m in store.messages.read_conversation(NEW))
        assert park(store, 'compression-tip', 'same producer retry', {}, 'delegation:deleg_123:')
        assert import_routed_notifications(store, NEW, NEW) == 0


@pytest.mark.asyncio
async def test_http_registration_activation_and_late_self_post(tmp_path, monkeypatch):
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter

    with _open_store(tmp_path) as store:
        adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={'key': 'test-local-key'}))
        adapter._session_db = store
        store.sessions.create(NewSession(OLD, 'api_server'))
        headers = {'Authorization': 'Bearer test-local-key', 'X-Hermes-Session-Id': OLD}

        def request(session_id, body, authenticated=True):
            return SimpleNamespace(headers=headers if authenticated else {}, match_info={'session_id': session_id},
                                   json=AsyncMock(return_value=body), method='POST', path='/test', path_qs='/test',
                                   remote='127.0.0.1')

        route = adapter._handle_notification_route
        assert (await route(request(OLD, {'expires_at': 0}, False))).status == 401
        assert (await route(request(OLD, {'expires_at': 0}))).status == 200
        assert (await route(request(NEW, {'expires_at': time.time() + 3600}))).status == 200
        never = AsyncMock(side_effect=AssertionError('must not run an old turn'))
        monkeypatch.setattr(adapter, '_run_agent', never)
        wake = {'messages': [{'role': 'user', 'content': '[IMPORTANT: proc_job done]'}], 'hermes_wake_turn': True}
        # Exercise the real route body without opening any sockets.
        response = await adapter._handle_chat_completions(request(OLD, wake))
        assert response.status == 200
        assert json.loads(response.text)['object'] == 'hermes.notification.parked'
        never.assert_not_called()
        assert json.loads((await route(request(NEW, {'import': True}))).text) == {'imported': 0}
        assert store.sessions.get(NEW) is None
        assert (await route(request(OTHER, {'expires_at': time.time() + 3600}))).status == 200
        assert json.loads((await route(request(OTHER, {'activate': True}))).text) == {'imported': 0}
        assert store.sessions.get(OTHER) is None
        assert json.loads((await route(request(NEW, {'activate': True}))).text) == {'imported': 1}
        projected = adapter._message_response(store.messages.read_transcript(NEW)[0].as_wire_row())
        assert len(projected['display_metadata']['routed_event_id']) == 64


def test_past_registration_cannot_reopen_and_unmanaged_is_unchanged(tmp_path):
    with _open_store(tmp_path) as store:
        register(store, OLD, 0)
        register(store, OLD, time.time() + 3600)
        assert park(store, OLD, 'late', {}, '1')
        assert not park(store, 'unmanaged', 'ordinary', {}, '2')
        assert store.lineage.resolve_resume_target(OLD) == OLD
        store.sessions.create(NewSession(OTHER, 'cli'))
        with pytest.raises(ValueError, match='API-server'):
            register(store, OTHER, 0)


def test_import_requires_matching_compression_root_and_idle_transcript(tmp_path):
    with _open_store(tmp_path) as store:
        register(store, OLD, 0)
        register(store, NEW, time.time() + 3600)
        store.sessions.create(NewSession(OLD, 'api_server'))
        store.sessions.create(NewSession(SessionId('delegate'), 'tool', parent_session_id=OLD,
                                         model_config={'_delegate_from': OLD}))
        store.sessions.create(NewSession(SessionId('reset'), 'api_server', parent_session_id=OLD,
                                         model_config={'_reset_from': OLD}))
        assert expired(store, 'delegate')
        assert not expired(store, 'reset')
        assert park(store, 'delegate', 'hidden report', {'presentation_suppressed': True}, 'report')
        assert has_pending_for(store, NEW)
        assert import_routed_notifications(store, NEW, NEW) == 0  # registration alone isn't a transcript
        assert store.sessions.get(NEW) is None

        store.sessions.create(NewSession(NEW, 'api_server'))
        store.sessions.create(NewSession(SessionId('tip'), 'api_server', parent_session_id=NEW))
        assert import_routed_notifications(store, 'tip', NEW) == 0  # parent link, not yet a compression lineage
        store.sessions.end(NEW, 'compression')
        assert not has_pending_for(store, 'tip')
        assert import_routed_notifications(store, 'tip', OLD) == 0
        with pytest.raises(CompressionClosed):
            import_routed_notifications(store, NEW, NEW)
        assert store.coordination.try_acquire_turn_lease(session_id=NEW, holder='active-turn')
        with pytest.raises(TurnLeaseLost):
            import_routed_notifications(store, 'tip', NEW)
        assert store.messages.read_transcript('tip') == ()
        assert has_pending_for(store, NEW)
        store.coordination.release_turn_lease(session_id=NEW, holder='active-turn')

        assert import_routed_notifications(store, 'tip', NEW) == 1
        assert not has_pending_for(store, NEW)
        row, = store.messages.read_transcript('tip')
        assert row.role == 'user'
        assert row.display_kind == 'hidden'
        assert row.display_metadata == {
            'presentation_suppressed': True, 'routed_event_id': sha256(f'{OLD}:report'.encode()).hexdigest(),
        }
        assert store.messages.read_conversation('tip')[0].content == 'hidden report'


def test_import_rolls_back_messages_counters_and_tombstones_as_one_batch(tmp_path):
    with _open_store(tmp_path) as store:
        register(store, OLD, 0)
        register(store, NEW, time.time() + 3600)
        store.sessions.create(NewSession(NEW, 'api_server'))
        assert park(store, OLD, 'first', {'sample': True}, '1')
        assert park(store, OLD, 'second', {}, '2')
        with closing(sqlite3.connect(tmp_path / 'state.db')) as conn, conn:
            # Fail the second tombstone write, after the message rows and first tombstone were written.
            conn.execute("""CREATE TRIGGER refuse_second_tombstone BEFORE UPDATE ON api_notification_inbox
                            WHEN OLD.content = 'second' BEGIN SELECT RAISE(ABORT, 'test refusal'); END""")
            with pytest.raises(PermanentStoreError, match='test refusal'):
                import_routed_notifications(store, NEW, NEW)
            assert store.messages.read_transcript(NEW) == ()
            assert store.sessions.get(NEW).message_count == 0
            assert has_pending_for(store, NEW)
            conn.execute('DROP TRIGGER refuse_second_tombstone')

        assert import_routed_notifications(store, NEW, NEW) == 2
        assert [r.content for r in store.messages.read_transcript(NEW)] == ['first', 'second']
        assert store.sessions.get(NEW).message_count == 2
        with closing(sqlite3.connect(tmp_path / 'state.db')) as conn:
            assert conn.execute('SELECT content, metadata, imported_at IS NOT NULL FROM api_notification_inbox '
                                'ORDER BY id').fetchall() == [('', '{}', 1), ('', '{}', 1)]


def test_import_batches_in_arrival_order_without_double_claiming(tmp_path):
    with _open_store(tmp_path) as store, _open_store(tmp_path) as peer:
        register(store, OLD, 0)
        register(store, NEW, time.time() + 3600)
        store.sessions.create(NewSession(NEW, 'api_server'))
        reports = [f'report {i}' for i in range(101)]
        for i, report in enumerate(reports):
            assert park(store, OLD, report, {}, str(i))
        # An explicit first counter is the same generation as the implicit one.
        for session_id in (f'{NEW}_#01', 'qq_group_123_20261207'):
            register(store, session_id, 0)
            assert park(store, session_id, 'not from an older generation', {}, 'other')
        with ThreadPoolExecutor(max_workers=2) as pool:
            imports = [pool.submit(import_routed_notifications, handle, NEW, NEW) for handle in (store, peer)]
            assert sorted(f.result() for f in imports) == [1, 100]
        assert [r.content for r in store.messages.read_transcript(NEW)] == reports
        assert store.sessions.get(NEW).message_count == len(reports)
        assert not has_pending_for(store, NEW)
        assert import_routed_notifications(store, NEW, NEW) == 0
