"""Behaviour at the host's cold command and streaming boundaries."""
from gateway.session_tui_reads import engine_command_model


def test_cold_engine_profile_metadata():
    cfg = {'model': {'default': 'gpt-5.6', 'provider': 'openai', 'context_length': 400000}}
    assert engine_command_model(cfg, {}, True) == dict(model='gpt-5.6', provider='openai', context_length=400000)
    assert engine_command_model(cfg, {'model': None}, False) == {'model': 'gpt-5.6'}


def test_stream_break_survives_held_prefix():
    from agent.stream_delivery import StreamDeliveryMixin

    class Filter:
        def feed(self, text):
            return '' if text.strip() in ('start', 'end') else text

    class Engine:
        assistant_stream_filter = Filter

    class Sink(StreamDeliveryMixin):
        context_compressor = Engine()
        _stream_needs_break = True
        _strip_think_blocks = staticmethod(lambda t: t)
        _enqueue_stream_hook = staticmethod(lambda *a, **kw: None)

    sink = Sink()
    events = []
    sink.stream_delta_callback = events.append
    sink._stream_callback = None
    for chunk in ('start', 'end', 'reply', '!'):
        sink._fire_stream_delta(chunk)
    assert events == ['\n\nreply', '!']


def test_local_cold_engine_routes_and_publishes(monkeypatch):
    import asyncio
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    from gateway.config import Platform
    from gateway.run_inbound import GatewayInboundMixin
    from gateway.session import SessionSource
    from gateway.session_commands import _run_runner_command
    from persistence.workers.vocabulary import CONTEXT_ROUTE_MODEL_CONFIG_KEY

    class Engine:
        name = 'custom-engine'

        def on_session_start(self, sid, **kwargs):
            self.session_id, self.start = sid, kwargs

    def handler(args, *, context_engine, publish_history):
        if args == '--now':
            publish_history([])
        return 'ok'

    handler.context_engine_name = Engine.name
    handler.publishes_compacted_history = True
    engine = Engine()
    model = 'my-proxy/deepseek-v4-thinking'
    route = dict(model=model, provider='custom', base_url='https://proxy.example.invalid/v1')
    row = NS(model=model, model_config={CONTEXT_ROUTE_MODEL_CONFIG_KEY: dict(route, context_length=262144)})
    cfg = {'model': dict(default='default-model', provider='custom', base_url=route['base_url'])}
    monkeypatch.setattr('gateway.run._load_gateway_config', lambda: cfg)
    monkeypatch.setattr('agent.agent_init._select_context_engine', lambda config: engine)
    monkeypatch.setattr('hermes_cli.plugins.get_plugin_command_handler', lambda name: handler)
    runner = GatewayInboundMixin()
    entry = NS(session_key='local:42', session_id='sid')
    runner.config = NS(multiplex_profiles=False)
    runner._resident_agent_for = lambda key: None
    store = NS(sessions={'sid': row}, messages=object())
    runner.session_store = NS(lookup_by_session_key=lambda key: entry, _persistence_for_key=lambda key: store)
    runner.async_session_store = NS(update_session=AsyncMock())
    live = NS(route=entry.session_key, source=SessionSource(platform=Platform.TELEGRAM, chat_type='dm', chat_id='42'))
    def run(args):
        return asyncio.run(_run_runner_command(runner, live, 'test', args, 'plugin', 'test'))
    assert run('status') == 'ok'
    assert engine.start['model'] == model and engine.start['context_length'] == 262144
    runner.async_session_store.update_session.assert_not_awaited()
    runner._session_model_overrides = {entry.session_key: {'model': 'other', 'provider': 'new-provider'}}
    assert run('--now') == 'ok'
    assert engine.start['model'] == 'other' and engine.start['provider'] == 'new-provider'
    runner.async_session_store.update_session.assert_awaited_once_with(entry.session_key, last_prompt_tokens=0)
