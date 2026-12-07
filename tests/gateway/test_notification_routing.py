import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import PlatformConfig
from gateway.platforms.api_server import APIServerAdapter
from gateway.session_notification_routing import park, register
from gateway.wake import deliver_wake, persist_delegation_delivery
from hermes_state import SessionDB


OLD = 'qq_group_123_20261205'
NEW = 'qq_group_123_20261206'
OTHER = 'qq_private_123_20261206'


@pytest.mark.asyncio
async def test_retired_process_and_delegation_are_durable_in_cold_scope(tmp_path, monkeypatch):
    path = tmp_path / 'state.db'
    db = SessionDB(db_path=path)
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={'key': 'test-local-key'}))
    adapter._session_db = db
    db.create_session(OLD, 'api_server')
    db.create_session('compression-tip', 'api_server', parent_session_id=OLD)
    db.end_session(OLD, 'compression')
    register(db, OLD, 0)
    register(db, NEW, time.time() + 3600)
    register(db, OTHER, time.time() + 3600)
    db.create_session('explicit-branch', 'api_server', parent_session_id=OLD,
                      model_config={'_branched_from': OLD})
    assert not park(db, 'explicit-branch', 'independent conversation', {}, 'branch')
    never = AsyncMock(side_effect=AssertionError('must not run an old agent'))
    monkeypatch.setattr(adapter, 'run_internal_session_turn', never)
    for _ in range(2):
        await deliver_wake(adapter, session_id='compression-tip', text='[IMPORTANT: proc_job done]', profile='served')
        await persist_delegation_delivery(adapter, session_id=OLD, text='[ASYNC DELEGATION result]',
                                          evt={'delegation_id': 'deleg_123'})
    assert db.get_session(NEW) is None
    assert db.get_messages('compression-tip') == []
    assert db.resolve_resume_session_id(OLD) == 'compression-tip'
    never.assert_not_awaited()
    db.close()

    db = SessionDB(db_path=path)
    try:
        db.create_session(OTHER, 'api_server')
        assert db.import_routed_notifications(OTHER, OTHER) == 0
        db.create_session(NEW, 'api_server')
        assert db.import_routed_notifications(NEW, NEW) == 2
        assert db.import_routed_notifications(NEW, NEW) == 0
        rows = db.get_messages(NEW)
        assert [r['content'] for r in rows] == ['[IMPORTANT: proc_job done]', '[ASYNC DELEGATION result]']
        assert all(r['display_kind'] == 'routed_notification' for r in rows)
        assert len({r['display_metadata']['routed_event_id'] for r in rows}) == 2
        assert any('proc_job' in m['content'] for m in db.get_messages_as_conversation(NEW))
        assert park(db, 'compression-tip', 'same producer retry', {},
                    'delegation:deleg_123:')
        assert db.import_routed_notifications(NEW, NEW) == 0
    finally:
        db.close()


@pytest.mark.asyncio
async def test_http_registration_activation_and_late_self_post(tmp_path, monkeypatch):
    db = SessionDB(db_path=tmp_path / 'state.db')
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={'key': 'test-local-key'}))
    adapter._session_db = db
    db.create_session(OLD, 'api_server')
    headers = {'Authorization': 'Bearer test-local-key', 'X-Hermes-Session-Id': OLD}

    def request(session_id, body, authenticated=True):
        return SimpleNamespace(headers=headers if authenticated else {}, match_info={'session_id': session_id},
                               json=AsyncMock(return_value=body), method='POST', path='/test', path_qs='/test', remote='127.0.0.1')

    try:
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
        assert db.get_session(NEW) is None
        assert (await route(request(OTHER, {'expires_at': time.time() + 3600}))).status == 200
        assert json.loads((await route(request(OTHER, {'activate': True}))).text) == {'imported': 0}
        assert db.get_session(OTHER) is None
        assert json.loads((await route(request(NEW, {'activate': True}))).text) == {'imported': 1}
        projected = adapter._message_response(db.get_messages(NEW)[0])
        assert len(projected['display_metadata']['routed_event_id']) == 64
    finally:
        db.close()


def test_past_registration_cannot_reopen_and_unmanaged_is_unchanged(tmp_path):
    db = SessionDB(db_path=tmp_path / 'state.db')
    try:
        register(db, OLD, 0)
        register(db, OLD, time.time() + 3600)
        assert park(db, OLD, 'late', {}, '1')
        assert not park(db, 'unmanaged', 'ordinary', {}, '2')
        assert db.resolve_resume_session_id(OLD) == OLD
        db.create_session(OTHER, 'cli')
        with pytest.raises(ValueError, match='API-server'):
            register(db, OTHER, 0)
    finally:
        db.close()
