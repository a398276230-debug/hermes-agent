"""Behaviour at the host's cold command and streaming boundaries."""
from gateway.session_tui_reads import engine_command_model


def test_cold_engine_profile_metadata():
    cfg = {'model': {'default': 'gpt-5.6', 'provider': 'openai', 'context_length': 400000}}
    assert engine_command_model(cfg, {}, True) == dict(model='gpt-5.6', provider='openai', context_length=400000)
    assert engine_command_model(cfg, {'model': None}, False) == {'model': 'gpt-5.6'}
