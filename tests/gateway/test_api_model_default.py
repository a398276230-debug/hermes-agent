import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from persistence.conversation.lineage import CompressionChild
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession, RuntimeLock
from persistence_assembly import open_persistence, profile_scope


def request(body=None, *, sid='qq_group_123_20261207', auth=True):
    headers = {'X-Hermes-Session-Id': sid}
    if auth:
        headers['Authorization'] = 'Bearer scoped-model-bridge-1234'
    return SimpleNamespace(headers=headers, match_info={'session_id': sid}, query={},
                           json=AsyncMock(return_value=body), method='POST', path='/test',
                           path_qs='/test', remote='127.0.0.1')


@pytest.mark.asyncio
async def test_default_writes_only_active_profile_and_virtual_alias_hot_switches(tmp_path, monkeypatch):
    import gateway.run as gateway
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter, _api_request_profile
    from gateway.run import _async_profile_runtime_scope
    from hermes_cli.model_switch import ModelSwitchResult
    from hermes_constants import resolve_reasoning_config

    main, other = tmp_path / 'main', tmp_path / 'other'
    for home, model in [(main, 'main-model'), (other, 'old-model')]:
        home.mkdir()
        (home / 'config.yaml').write_text(f'# keep comment\nmodel:\n  default: {model}\n  provider: nous\nagent:\n  max_turns: 42\n', encoding='utf-8')
    (other / '.env').write_text('API_SERVER_KEY=scoped-model-bridge-1234\n', encoding='utf-8')
    before = (main / 'config.yaml').read_bytes()
    monkeypatch.setattr(gateway, '_hermes_home', main)
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={'key': 'scoped-model-bridge-1234', 'model_name': 'hermes-agent'}))
    monkeypatch.setattr(adapter, '_model_name', 'different-alias')
    monkeypatch.setattr(adapter, '_direct_model_requests', True)
    loop = threading.get_ident()

    def switch(model, current_provider, current_model, *_args, **kw):
        assert threading.get_ident() != loop
        assert (current_provider, current_model, kw['explicit_provider'], kw['is_global']) == ('nous', 'old-model', 'openrouter', True)
        return ModelSwitchResult(True, new_model=model, target_provider='openrouter', base_url='https://example.invalid', api_mode='chat_completions')

    monkeypatch.setattr('hermes_cli.model_switch.switch_model', switch)
    monkeypatch.setattr(gateway, '_resolve_runtime_agent_kwargs', lambda: {'provider': adapter._configured_model_default()['provider']})
    monkeypatch.setattr(gateway, '_current_max_iterations', lambda: 10)
    monkeypatch.setattr('tools.toolsets._get_platform_tools', lambda *_: set())
    monkeypatch.setattr('run_agent.AIAgent', lambda **kwargs: SimpleNamespace(**kwargs))
    token = _api_request_profile.set('other')
    try:
        async with _async_profile_runtime_scope(other):
            assert (await adapter._handle_model_default(request({'model': 'next'}, auth=False))).status == 401
            assert (await adapter._handle_model_default(request({'model': 'hermes-agent'}))).status == 400
            assert (await adapter._handle_model_default(request({'model': 'next', 'model_options': {'reasoning_effort': 'typo'}}))).status == 400
            assert adapter._create_agent().model == 'old-model'
            res = await adapter._handle_model_default(request({'model_id': 'openrouter:next.v2', 'model_options': {'reasoning_effort': 'high'}}))
            assert res.status == 200, res.text
            assert json.loads(res.text) == {'model': 'next.v2', 'provider': 'openrouter', 'persisted': True,
                                           'config_path': str(other / 'config.yaml'), 'session_locks_unchanged': True}
            route, overrides, error = adapter._select_request_route({'model': 'hermes-agent'}, session_id=None,
                gateway_session_key=None, model_alias='hermes-agent')
            assert error is None
            agent = adapter._create_agent(route=route, **overrides)
            assert (agent.model, agent.provider) == ('next.v2', 'openrouter')
            assert agent.reasoning_config == {'enabled': True, 'effort': 'high'}
            configured = gateway._load_gateway_config()
            assert resolve_reasoning_config(configured, 'next.v2') == agent.reasoning_config
            assert configured['agent']['max_turns'] == 42
            assert '# keep comment' in (other / 'config.yaml').read_text(encoding='utf-8')
            assert json.loads((await adapter._handle_models(request())).text)['default'] == {'model': 'next.v2', 'provider': 'openrouter'}
    finally:
        _api_request_profile.reset(token)
    assert (main / 'config.yaml').read_bytes() == before


@pytest.mark.asyncio
async def test_openai_completions_read_lock_on_tip_and_reset_keeps_follow_default(tmp_path, monkeypatch):
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter

    sid, tip = 'qq_group_123_20261207', 'compression-tip'
    store = open_persistence(profile_scope(home=tmp_path))
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={'key': 'scoped-model-bridge-1234'}))
    adapter._session_db = store
    monkeypatch.setattr(adapter, '_configured_model_default', lambda: {'model': 'new-default', 'provider': 'nous'})
    monkeypatch.setattr(adapter, '_session_model_override_for', lambda *_: {'model': 'stale-override'})
    run = AsyncMock(return_value=({'final_response': 'ok'}, {}))
    monkeypatch.setattr(adapter, '_run_agent', run)
    body = {'model': 'hermes-agent', 'messages': [{'role': 'user', 'content': 'hello'}]}
    try:
        store.sessions.create(NewSession(sid, 'api_server'))
        store.sessions.create(NewSession(tip, 'api_server', parent_session_id=sid))
        store.sessions.end(sid, 'compression')
        assert store.lineage.resolve_resume_target(sid) == tip
        res = await adapter._handle_session_model_lock(request({'model': 'nous:locked', 'model_options': {'reasoning_effort': 'low'}}, sid=sid))
        assert res.status == 200, res.text
        assert (await adapter._handle_chat_completions(request(body, sid=sid))).status == 200
        kwargs = run.call_args.kwargs
        assert (kwargs['session_id'], kwargs['requested_model'], kwargs['requested_provider']) == (tip, 'locked', 'nous')
        assert kwargs['confirmed_runtime_lock'] is True
        assert kwargs['model_options'] == {'reasoning_effort': 'low'}
        assert json.loads((await adapter._handle_session_model(request(sid=sid))).text)['runtime']['model_lock'] == 'confirmed'
        store.sessions.patch_model_config(tip, {'unrelated': 1})
        assert (await adapter._handle_session_model_clear(request(sid=sid))).status == 200
        assert (await adapter._handle_chat_completions(request(body, sid=sid))).status == 200
        kwargs = run.call_args.kwargs
        assert kwargs['follow_default_model'] is True and 'requested_model' not in kwargs
        assert store.sessions.get_model_config_value(tip, 'browser_model_lock') is None
        assert store.sessions.get_model_config_value(tip, 'unrelated') == 1
        assert json.loads((await adapter._handle_session_model(request(sid=sid))).text)['runtime'] == {
            'model': 'new-default', 'provider': 'nous', 'route_source': 'global'}
        assert (await adapter._handle_session_model_clear(request(sid='absent'))).status == 404
        store.lineage.publish_compression_child(tip, CompressionChild('tip-2', 'api_server'),
            [NewMessage('user', 'handoff')], require_compression_lease=False)
        assert store.lineage.resolve_resume_target(sid) == 'tip-2'
        assert store.sessions.get_model_config_value('tip-2', 'api_follow_default_model') is True
        assert (await adapter._handle_session_model_lock(request({'model': 'bare-pick'}, sid=sid))).status == 200
        assert store.sessions.get_model_config_value('tip-2', 'browser_model_lock')['provider'] == 'nous'
        store.lineage.publish_compression_child('tip-2', CompressionChild('tip-3', 'api_server'),
            [NewMessage('user', 'handoff')], require_compression_lease=False)
        assert (await adapter._handle_chat_completions(request(body, sid=sid))).status == 200
        assert run.call_args.kwargs['session_id'] == 'tip-3'
        assert run.call_args.kwargs['requested_provider'] == 'nous'
        assert run.call_args.kwargs['requested_model'] == 'bare-pick'
    finally:
        store.close()


def test_model_lock_storage_takes_precedence_over_compressor_snapshot(tmp_path):
    source = 'api_server'
    route = {'model': 'previous-model', 'provider': 'nous'}
    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.sessions.create(NewSession('root', source, model=route['model'],
            model_config={'gateway_runtime': route}, system_prompt='old prompt', session_key='agent:main:example'))
        store.sessions.set_runtime_lock('root', RuntimeLock(model='first', provider='nous', confirmed=True))
        stale_lock = store.sessions.get_model_config_value('root', 'browser_model_lock')
        store.sessions.clear_runtime_lock('root')
        store.sessions.clear_runtime_lock('missing')
        assert store.sessions.get('missing') is None
        cleared = store.sessions.get('root')
        assert cleared.model is None and cleared.system_prompt is None and cleared.system_prompt_hash is None
        assert cleared.session_key == 'agent:main:example'
        assert cleared.model_config == {'gateway_runtime': route, 'api_follow_default_model': True}

        store.lineage.publish_compression_child('root', CompressionChild('child', source,
            model_config={'browser_model_lock': stale_lock, 'api_follow_default_model': False, 'unrelated': 1}),
            [NewMessage('user', 'handoff')], require_compression_lease=False)
        assert store.sessions.get('child').model_config == {'api_follow_default_model': True, 'unrelated': 1}

        store.sessions.set_runtime_lock('child', RuntimeLock(model='second', provider='nous', confirmed=True))
        config = store.sessions.get('child').model_config
        assert 'api_follow_default_model' not in config
        assert config['browser_model_lock']['model'] == 'second'
        store.lineage.publish_compression_child('child', CompressionChild('tip', source,
            model_config={'browser_model_lock': stale_lock, 'api_follow_default_model': True}),
            [NewMessage('user', 'handoff')], require_compression_lease=False)
        assert store.sessions.get('tip').model_config == {'browser_model_lock': config['browser_model_lock']}
