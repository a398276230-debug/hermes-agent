"""Lifecycle and profile isolation of optional turn authorities."""
import contextvars
import gc
import weakref

from gateway.api_actor import register_turn_authority, turn_authority_for, unregister_turn_authority


class Authority:
    def resolve_actor(self, session_id, **kwargs):
        return None

    def allow_owner_secrets(self, actor):
        return False

    def render_context_blocks(self, actor):
        return '', ''


def test_reused_session_ids_are_local_to_profile_and_owner(tmp_path):
    first, second, replacement = Authority(), Authority(), Authority()
    a, b = tmp_path / 'alpha', tmp_path / 'beta'
    register_turn_authority('s', first, home=a)
    register_turn_authority('s', second, home=b)
    register_turn_authority('s', replacement, home=a)
    unregister_turn_authority('s', first, home=a)
    assert turn_authority_for('s', home=a) is replacement
    assert turn_authority_for('s', home=b) is second
    unregister_turn_authority('s', replacement, home=a)
    assert turn_authority_for('s', home=a) is None
    ref = weakref.ref(second)
    del second
    gc.collect()
    assert ref() is None
    assert turn_authority_for('s', home=b) is None


def test_local_cli_config_preserves_only_its_bound_route():
    from gateway.session_context import clear_session_vars, set_session_vars
    from gateway.turn_identity import resolve_host_actor

    def run():
        route = 'agent:artist:local:dm:s'
        tokens = set_session_vars(platform='local', session_id='s', session_key=route, chat_id='s')
        try:
            for platform in ('cli', 'local'):
                assert resolve_host_actor('s', platform, route) is None
                for sid, key in [('other', route), ('s', 'agent:main:local:dm:s'), ('s', '')]:
                    assert not resolve_host_actor(sid, platform, key).trusted_transport
            assert not resolve_host_actor('s', 'telegram', route).trusted_transport
        finally:
            clear_session_vars(tokens)
    contextvars.Context().run(run)


def test_actor_needs_edge_proof_not_a_conversation_name():
    from gateway.api_actor import direct_api_actor_scope
    from gateway.turn_identity import resolve_ambient_turn_actor

    def run():
        route = 'qq:private:42'
        def resolve():
            return resolve_ambient_turn_actor('s', platform='api_server', conversation_id=route)
        assert not resolve().trusted_transport
        with direct_api_actor_scope({'x-hermes-session-key': route}):
            assert resolve().scope_key == route and resolve().trusted_transport
        with direct_api_actor_scope({'x-hermes-session-key': route, 'x-hermes-sender-id': '43'}):
            assert not resolve().trusted_transport
    contextvars.Context().run(run)
