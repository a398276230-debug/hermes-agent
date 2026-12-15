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


@pytest.mark.asyncio
async def test_api_server_context_reset_route_and_engine_slash_dispatch(tmp_path, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from gateway.config import PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter
    from hermes_cli import plugins as plugins_mod

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    test_key = "test-api-server-key-for-reset-8647"
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        store.sessions.create(NewSession(session_id="sid-reset", source="api_server"))
        adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"key": test_key}))
        adapter._session_db = store

        resets = []
        engine = NS(
            name="pimc",
            session_id="sid-reset",
            supports_in_place_reset=True,
            on_session_start=lambda sid, **kw: setattr(engine, "session_id", sid),
            on_session_reset=lambda session_id=None, mode="fold": resets.append((session_id, mode)),
        )
        evicted = []
        resident = NS(
            session_id="sid-reset",
            context_compressor=engine,
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "old"}],
        )
        monkeypatch.setattr(adapter, "_resident_session_agent", lambda sid: (resident, ["route-1"]))
        monkeypatch.setattr("gateway.platforms.api_server_store.selected_session_db", lambda a, h: store)
        monkeypatch.setattr("gateway.platforms.api_server_store.adapter_persistence", lambda a, home=None: store)
        adapter.gateway_runner = NS(_evict_cached_agent=evicted.append, session_authority=None)

        def status_cmd(args="", *, context_engine=None):
            return f"status:{context_engine.name}:{context_engine.session_id}:{args}"
        status_cmd.context_engine_name = "pimc"

        monkeypatch.setattr(plugins_mod, "registered_plugin_command", lambda name: "ctx-status" if name == "ctx-status" else None)
        monkeypatch.setattr(plugins_mod, "get_plugin_command_handler", lambda name: status_cmd if name == "ctx-status" else None)

        res, _usage = await adapter._run_agent(
            user_message="/ctx-status now",
            conversation_history=[],
            session_id="sid-reset",
        )
        assert res["completed"] is True and res["api_calls"] == 0
        assert res["final_response"] == "status:pimc:sid-reset:now"

        app = web.Application()
        for method, path, handler in adapter._http_route_table():
            if path.endswith(("/context-reset", "/soft-reset")):
                app.router.add_route(method, path, handler)

        async with TestClient(TestServer(app)) as client:
            unauth = await client.post("/api/sessions/sid-reset/context-reset", json={"mode": "fold"})
            assert unauth.status in (401, 403)

            ok = await client.post(
                "/api/sessions/sid-reset/context-reset",
                json={"mode": "fold"},
                headers={"Authorization": f"Bearer {test_key}"},
            )
            assert ok.status == 200
            payload = await ok.json()
            assert payload == {"ok": True, "session_id": "sid-reset", "mode": "fold", "in_place": True}
            assert resets == [("sid-reset", "fold")]
            assert resident.messages == [{"role": "system", "content": "sys"}]
            assert evicted == ["route-1"]
