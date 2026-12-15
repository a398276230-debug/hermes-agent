from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from agent.context_engine import invoke_context_engine_reset
from gateway.slash_commands_session import GatewaySessionCommandsMixin
from hermes_cli.cli_loops_mixin import CLILoopsMixin
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope


def test_legacy_and_internal_type_error():
    calls = []
    invoke_context_engine_reset(NS(on_session_reset=lambda: calls.append(1)), "s")
    fn = Mock(side_effect=TypeError("internal"))
    with pytest.raises(TypeError, match="internal"):
        invoke_context_engine_reset(NS(on_session_reset=fn), "s", "hard")
    fn.assert_called_once_with(session_id="s", mode="hard")
    assert calls == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("arg,mode", [("", "fold"), ("fold", "fold"), ("hard", "hard"), ("--hard", "hard")])
async def test_command_keeps_id_and_system_only(tmp_path, arg, mode):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        store.sessions.create(NewSession(session_id="s", source="cli"))
        engine = NS(supports_in_place_reset=True, on_session_start=Mock(), on_session_reset=Mock())
        agent = NS(session_id="s", messages=[dict(role="system"), dict(role="user")], context_compressor=engine)
        cli = NS(
            agent=agent,
            session_id="s",
            _persistence=store,
            _session_db=store,
            conversation_history=agent.messages.copy(),
            _split_destructive_skip=lambda cmd: (arg, False),
            _confirm_destructive_slash=Mock(return_value=True),
            _publish_truncated_history=Mock(),
        )
        CLILoopsMixin._cmd_new(cli, "/new " + arg)
        cli._publish_truncated_history.assert_called_once_with([dict(role="system")], invalidate_prompt=True)
        assert agent._last_compaction_in_place and agent.messages == [dict(role="system")]
        engine.on_session_reset.assert_called_once_with(session_id="s", mode=mode)
        engine.on_session_reset.reset_mock()
        gateway = NS(
            _session_key_for_source=lambda s: "key",
            _cached_agent_for=lambda k: agent,
            async_session_store=NS(lookup_by_session_key=AsyncMock(return_value=agent), update_session=AsyncMock()),
            session_store=NS(_persistence_for_key=lambda key: store),
            _evict_cached_agent=Mock(),
            _clear_conversation_scope=Mock(),
        )
        event = NS(source="test", get_command_args=lambda: arg)
        await GatewaySessionCommandsMixin._handle_reset_command(gateway, event)
        engine.on_session_reset.assert_called_once_with(session_id="s", mode=mode)
        assert cli.session_id == agent.session_id == "s"
        assert store.coordination.try_acquire_turn_lease(session_id="s", holder="other")
        assert "busy" in await GatewaySessionCommandsMixin._handle_reset_command(gateway, event)
        assert engine.on_session_reset.call_count == 1
