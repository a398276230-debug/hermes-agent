"""Exercise OpenAI-compatible actor passthrough without starting a listener or a model."""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gateway.api_actor import current_api_actor_headers
from gateway.config import Platform
from gateway.session_api_turn import api_execution, api_settings, prepare_api_execution
from gateway.session_execution import GatewaySessionAgentMixin

KEY = 'qq:group:789159874'
CLAIMS = {'X-Hermes-Session-Key': KEY, 'X-Hermes-Sender-Id': '42'}
CHAT = {'messages': [{'role': 'user', 'content': 'hello'}]}
RESPONSES = {'input': 'hello', 'store': False}


def request(path, body, headers):
    from aiohttp.test_utils import make_mocked_request

    req = make_mocked_request('POST', path, headers=headers)

    async def load():
        return body

    req.json = load
    return req


@pytest.mark.asyncio
async def test_real_api_routes_preserve_actor_claims_and_retry_identity(edge, monkeypatch):
    """The session and run doors bind claims only after real aiohttp authentication."""
    from gateway.session_api_turn import prepare_api_execution
    from tests.fixtures.storage_seed import seed_session

    edge._api_key = 'fixture-bearer'
    edge._expected_api_key = lambda: 'fixture-bearer'
    actor = {
        'X-Hermes-Session-Key': 'qq:group:789159874',
        'X-Hermes-Sender-Id': '42',
    }
    auth = {'Authorization': 'Bearer fixture-bearer', **actor}
    seen = []
    finished = asyncio.Event()

    async def observe(admitted, **_kwargs):
        prepared = prepare_api_execution(*admitted[:2], admitted[2]['payload'])
        seen.append(prepared['actor_headers'])
        finished.set()
        return {'final_response': 'ok', 'messages': [], 'session_id': admitted[1].session_id}, {}

    monkeypatch.setattr('gateway.session_api_turn.observe_api_turn', observe)
    seed_session(edge._session_db, 'session-chat', 'api_server')
    seed_session(edge._session_db, 'session-stream', 'api_server')
    seed_session(edge._session_db, 'run-session', 'api_server')
    app = web.Application()
    app.router.add_post('/api/sessions/{session_id}/chat', edge._handle_session_chat)
    app.router.add_post('/api/sessions/{session_id}/chat/stream', edge._handle_session_chat_stream)
    app.router.add_post('/v1/runs', edge._handle_runs)

    async with TestClient(TestServer(app)) as client:
        for path, body in (
            ('/api/sessions/session-chat/chat', {'message': 'hello'}),
            ('/api/sessions/session-stream/chat/stream', {'message': 'hello'}),
            ('/v1/runs', {'session_id': 'run-session', 'input': 'hello'}),
        ):
            missing = await client.post(path, json=body, headers=actor)
            assert missing.status == 401
            invalid = await client.post(path, json=body, headers={**actor, 'Authorization': 'Bearer wrong'})
            assert invalid.status == 401

        sync = await client.post('/api/sessions/session-chat/chat', json={'message': 'sync'}, headers=auth)
        assert sync.status == 200, await sync.text()
        stream = await client.post('/api/sessions/session-stream/chat/stream', json={'message': 'stream'}, headers=auth)
        assert stream.status == 200, await stream.text()
        first = await client.post('/v1/runs', json={'session_id': 'run-session', 'input': 'run'},
                                  headers={**auth, 'Idempotency-Key': 'actor-retry'})
        assert first.status == 202, await first.text()
        await asyncio.wait_for(finished.wait(), timeout=5)
        changed = await client.post('/v1/runs', json={'session_id': 'run-session', 'input': 'run'},
                                    headers={**auth, 'X-Hermes-Sender-Id': '43', 'Idempotency-Key': 'actor-retry'})
        assert changed.status == 409, await changed.text()

    expected = {key.lower(): value for key, value in actor.items()}
    assert seen and all(claims == expected for claims in seen)


@pytest.mark.asyncio
async def test_real_runs_standalone_creation_binds_verified_actor(edge, monkeypatch):
    """A non-authority run enters the direct actor scope before building its agent."""
    edge.gateway_runner = None
    captured = []
    created = asyncio.Event()
    agent = MagicMock()
    agent.session_prompt_tokens = agent.session_completion_tokens = agent.session_total_tokens = 0
    agent.run_conversation.return_value = {'final_response': 'ok', 'messages': []}

    def create(**_kwargs):
        captured.append(dict(current_api_actor_headers() or {}))
        created.set()
        return agent

    monkeypatch.setattr(edge, '_create_agent', create)
    app = web.Application()
    app.router.add_post('/v1/runs', edge._handle_runs)
    headers = {'Authorization': 'Bearer fixture-bearer', **CLAIMS}
    async with TestClient(TestServer(app)) as client:
        response = await client.post('/v1/runs', json={'input': 'hello'}, headers=headers)
        assert response.status == 202, await response.text()
        await asyncio.wait_for(created.wait(), timeout=5)

    assert captured == [{key.lower(): value for key, value in CLAIMS.items()}]


@pytest.fixture
def edge(api, monkeypatch):
    monkeypatch.setattr(api, '_expected_api_key', lambda: 'fixture-bearer')
    monkeypatch.setattr(api, '_api_key', 'fixture-bearer')
    monkeypatch.setattr(api, '_select_request_route', lambda *_a, **_kw: (None, {}, None))
    return api


@pytest.mark.asyncio
@pytest.mark.parametrize('endpoint,body', [('chat_completions', CHAT), ('responses', RESPONSES)])
@pytest.mark.parametrize('stream', [False, True])
async def test_standalone_worker_receives_only_verified_request_claims(edge, monkeypatch, endpoint, body, stream):
    edge.gateway_runner = None
    captured = []

    def create(**kwargs):
        headers = current_api_actor_headers()
        if headers is not None:
            with pytest.raises(TypeError):
                headers['x-hermes-sender-id'] = 'wrong'
        captured.append((kwargs['gateway_session_key'], dict(headers) if headers else None))
        return SimpleNamespace(run_conversation=lambda **_: {'final_response': 'ok', 'messages': []})

    async def collect(*args, **kwargs):
        await (kwargs['agent_task'] if 'agent_task' in kwargs else args[5])
        return web.Response()

    monkeypatch.setattr(edge, '_create_agent', create)
    monkeypatch.setattr(edge, '_finish_turn_result', lambda agent, result, *a, **kw: (result, {}))
    monkeypatch.setattr(edge, '_write_sse_chat_completion', collect)
    monkeypatch.setattr(edge, '_write_sse_responses', collect)
    handler = getattr(edge, '_handle_' + endpoint)
    payload = {**body, 'stream': stream}
    claims = {**CLAIMS, 'Authorization': 'Bearer fixture-bearer', 'X-Hermes-Other': 'ignored'}
    assert (await handler(request('/v1/test', payload, claims))).status == 200
    assert captured == [(KEY, {k.lower(): v for k, v in CLAIMS.items()})]
    assert current_api_actor_headers() is None
    assert (await handler(request('/v1/test', payload, CLAIMS))).status == 401
    assert len(captured) == 1
    monkeypatch.setattr(edge, '_expected_api_key', lambda: '')
    # The keyless manual wiring can serve a request, but its identity headers are inert.
    assert (await handler(request('/v1/test', payload, {'X-Hermes-Sender-Id': '42'}))).status == 200
    assert captured[-1] == (None, None)


@pytest.mark.asyncio
async def test_authority_passes_key_across_transcripts_without_reusing_actor_settings(edge, monkeypatch):
    seen = []

    agent_builder = GatewaySessionAgentMixin()
    agent_builder._runner = edge.gateway_runner
    agent_builder._runner._prefill_messages = None
    agent_builder._runner._refresh_fallback_model = lambda: None
    monkeypatch.setattr('gateway.run._checkpoint_agent_kwargs', lambda config: {})
    async def observe(admitted, **kwargs):
        authority, ref, row = admitted
        execution = prepare_api_execution(authority, ref, row['payload'])
        assert 'actor_headers' not in api_settings(authority, ref)
        assert 'caller_session_key' not in api_settings(authority, ref)
        live = authority.sessions[ref.session_id]
        agent_builder._ctx = SimpleNamespace(
            session_key=live.route, session_id=ref.session_id, source=live.source,
            user_config={}, enabled_toolsets=[], disabled_toolsets=[], AIAgent=SimpleNamespace,
        )
        token = api_execution.set(execution)
        try:
            agent = agent_builder._build_fresh_agent({'model': 'fixture', 'runtime': {}},
                                                       'api_server', '', 1, None, {}, False)
            seen.append((ref.session_id, agent.gateway_session_key, current_api_actor_headers()))
        finally:
            api_execution.reset(token)
        return {'final_response': 'ok', 'session_id': ref.session_id}, {}

    monkeypatch.setattr('gateway.session_api_turn.observe_api_turn', observe)
    auth = {'Authorization': 'Bearer fixture-bearer'}
    for sid in ('first', 'second'):
        resp = await edge._handle_chat_completions(request('/v1/chat/completions', CHAT, {
            **auth, **CLAIMS, 'X-Hermes-Session-Id': sid,
        }))
        assert resp.status == 200, resp.text
    assert (await edge._handle_chat_completions(request('/v1/chat/completions', CHAT, {
        **auth, 'X-Hermes-Session-Id': 'second',
    }))).status == 200
    assert [item[:2] for item in seen[:2]] == [('first', KEY), ('second', KEY)]
    assert all(item[2] == {k.lower(): v for k, v in CLAIMS.items()} for item in seen[:2])
    assert seen[2][0] == 'second' and seen[2][1] != KEY and seen[2][2] is None
    assert edge.gateway_runner.session_authority.sessions['first'].source.platform == Platform.API_SERVER


@pytest.mark.asyncio
async def test_durable_responses_binds_actor_metadata_to_idempotency(edge, monkeypatch):
    seen = []

    async def observe(admitted, **kwargs):
        authority, ref, row = admitted
        seen.append(prepare_api_execution(authority, ref, row['payload']))
        return {'final_response': 'ok', 'session_id': ref.session_id}, {}

    monkeypatch.setattr('gateway.session_api_turn.observe_api_turn', observe)
    headers = {**CLAIMS, 'Authorization': 'Bearer fixture-bearer', 'Idempotency-Key': 'actor-retry'}
    resp = await edge._handle_responses(request('/v1/responses', RESPONSES, headers))
    assert resp.status == 200, resp.text
    assert seen[0]['caller_session_key'] == KEY
    assert seen[0]['actor_headers']['x-hermes-sender-id'] == '42'
    changed = await edge._handle_responses(request('/v1/responses', RESPONSES, {
        **headers, 'X-Hermes-Sender-Id': '43',
    }))
    assert changed.status == 409
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_wake_self_post_and_operator_turn_preserve_route_scope_without_sender_escalation(edge, monkeypatch):
    """Background wake self-posts and local viewer turns inherit only the bound channel route, never per-sender claims, while ordinary headerless API calls remain anonymous."""
    from gateway.session_api_turn import api_execution, api_settings, prepare_api_execution
    from gateway.turn_identity import resolve_ambient_turn_actor

    seen = []

    async def observe(admitted, **kwargs):
        authority, ref, row = admitted
        execution = prepare_api_execution(authority, ref, row['payload'])
        assert 'actor_headers' not in api_settings(authority, ref)
        assert 'caller_session_key' not in api_settings(authority, ref)
        token = api_execution.set(execution)
        try:
            actor = resolve_ambient_turn_actor(ref.session_id, platform='api_server')
            seen.append((actor.scope_key, actor.sender_id, actor.trusted_transport, dict(execution['actor_headers'] or {})))
        finally:
            api_execution.reset(token)
        return {'final_response': 'ok', 'session_id': ref.session_id}, {}

    monkeypatch.setattr('gateway.session_api_turn.observe_api_turn', observe)
    auth = {'Authorization': 'Bearer fixture-bearer'}
    sid = 'qq_group_789159874_20261216_#02'

    # 1. Authenticated human turn binds qq:group:789159874 with sender 3054039169
    r1 = await edge._handle_chat_completions(request('/v1/chat/completions', CHAT, {
        **auth,
        'X-Hermes-Session-Id': sid,
        'X-Hermes-Session-Key': 'qq:group:789159874',
        'X-Hermes-Sender-Id': '3054039169',
    }))
    assert r1.status == 200
    assert seen[0][:3] == ('qq:group:789159874', '3054039169', True)

    # 2. Ordinary headerless API turn MUST still degrade to anonymous (fail-closed)
    r2 = await edge._handle_chat_completions(request('/v1/chat/completions', CHAT, {
        **auth,
        'X-Hermes-Session-Id': sid,
    }))
    assert r2.status == 200
    assert seen[1][0].startswith('api:anonymous:') and seen[1][2] is False

    # 3. Background wake self-post (hermes_wake_turn=True, no X-Hermes-Session-Key) preserves route scope with sender='unknown'
    r3 = await edge._handle_chat_completions(request('/v1/chat/completions', {
        **CHAT,
        'hermes_wake_turn': True,
    }, {
        **auth,
        'X-Hermes-Session-Id': sid,
    }))
    assert r3.status == 200
    assert seen[2][:3] == ('qq:group:789159874', 'unknown', True)

    # 4. Non-api_turn_v1 payload (local Web/TUI operator turn on an api_server session) also preserves route scope
    authority = edge.gateway_runner.session_authority
    from gateway.session_contract import SessionRef
    ref = SessionRef(authority.profile_id, sid)
    viewer_exec = prepare_api_execution(authority, ref, {'text': '?', 'cli_turn_v1': {}})
    token = api_execution.set(viewer_exec)
    try:
        viewer_actor = resolve_ambient_turn_actor(sid, platform='api_server')
    finally:
        api_execution.reset(token)
    assert (viewer_actor.scope_key, viewer_actor.sender_id, viewer_actor.trusted_transport) == (
        'qq:group:789159874', 'unknown', True
    )

    # 5. A mismatched scope claim on the same session cannot overwrite the write-once bound route scope
    r_mismatch = await edge._handle_chat_completions(request('/v1/chat/completions', CHAT, {
        **auth,
        'X-Hermes-Session-Id': sid,
        'X-Hermes-Session-Key': 'qq:group:999999',
        'X-Hermes-Sender-Id': '12345',
    }))
    assert r_mismatch.status == 200
    r_wake_after = await edge._handle_chat_completions(request('/v1/chat/completions', {
        **CHAT,
        'hermes_wake_turn': True,
    }, {
        **auth,
        'X-Hermes-Session-Id': sid,
    }))
    assert r_wake_after.status == 200
    assert seen[-1][:3] == ('qq:group:789159874', 'unknown', True)

    # 6. Private DM session (qq:private:3054039169) preserves owner DM route scope across wake and local viewer turns
    dm_sid = 'qq_private_3054039169_20261216_#02'
    r_dm1 = await edge._handle_chat_completions(request('/v1/chat/completions', CHAT, {
        **auth,
        'X-Hermes-Session-Id': dm_sid,
        'X-Hermes-Session-Key': 'qq:private:3054039169',
    }))
    assert r_dm1.status == 200
    assert seen[-1][:3] == ('qq:private:3054039169', '3054039169', True)

    r_dm_wake = await edge._handle_chat_completions(request('/v1/chat/completions', {
        **CHAT,
        'hermes_wake_turn': True,
    }, {
        **auth,
        'X-Hermes-Session-Id': dm_sid,
    }))
    assert r_dm_wake.status == 200
    assert seen[-1][:3] == ('qq:private:3054039169', '3054039169', True)

    dm_ref = SessionRef(authority.profile_id, dm_sid)
    dm_viewer_exec = prepare_api_execution(authority, dm_ref, {'text': '？', 'cli_turn_v1': {}})
    token = api_execution.set(dm_viewer_exec)
    try:
        dm_viewer_actor = resolve_ambient_turn_actor(dm_sid, platform='api_server')
    finally:
        api_execution.reset(token)
    assert (dm_viewer_actor.scope_key, dm_viewer_actor.sender_id, dm_viewer_actor.trusted_transport) == (
        'qq:private:3054039169', '3054039169', True
    )
