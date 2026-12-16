"""Exercise OpenAI-compatible actor passthrough without starting a listener or a model."""
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from gateway.api_actor import current_api_actor_headers
from gateway.config import Platform
from gateway.session_api_turn import api_execution, api_settings, prepare_api_execution
from gateway.session_execution import GatewaySessionAgentMixin

KEY = 'qq:group:789159874'
CLAIMS = {'X-Hermes-Session-Key': KEY, 'X-Hermes-Sender-Id': '42'}
CHAT = {'messages': [{'role': 'user', 'content': 'hello'}]}
RESPONSES = {'input': 'hello', 'store': False}


def request(path, body, headers):
    req = make_mocked_request('POST', path, headers=headers)

    async def load():
        return body

    req.json = load
    return req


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
