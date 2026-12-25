"""Tests for native /refresh-prompts slash command and api_server /api/commands endpoints."""

from __future__ import annotations

import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from agent.prompt_refresh import execute_prompt_refresh, parse_refresh_prompts_args
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.api_server import (
    APIServerAdapter,
    cors_middleware,
    security_headers_middleware,
)
from gateway.platforms.base import MessageEvent
from gateway.session import SessionSource
from hermes_cli.commands import resolve_command
from hermes_cli.commands_platforms import slack_subcommand_map, telegram_bot_commands
from persistence.conversation.sessions import NewSession, SessionLineageKind
from persistence_assembly import open_persistence, profile_scope


def _open_test_store(tmp_path):
    return open_persistence(profile_scope(home=tmp_path))


def _make_api_app(adapter: APIServerAdapter) -> web.Application:
    mws = [mw for mw in (cors_middleware, security_headers_middleware) if mw is not None]
    app = web.Application(middlewares=mws)
    app["api_server_adapter"] = adapter
    for method, path, handler in adapter._http_route_table():
        app.router.add_route(method, path, handler)
    return app


class TestRefreshPromptsRegistryAndArgs:
    def test_registry_and_telegram_slack_mapping(self):
        cmd_hyphen = resolve_command("/refresh-prompts")
        cmd_underscore = resolve_command("/refresh_prompts")
        assert cmd_hyphen is not None
        assert cmd_hyphen.name == "refresh-prompts"
        assert cmd_underscore is cmd_hyphen

        tg_names = {name for name, _ in telegram_bot_commands(include_plugins=False)}
        assert "refresh_prompts" in tg_names

        slack_map = slack_subcommand_map()
        assert slack_map.get("refresh-prompts") == "/refresh-prompts"

    def test_parse_refresh_prompts_args(self):
        assert parse_refresh_prompts_args("") == ("current", None)
        assert parse_refresh_prompts_args("here") == ("current", None)
        assert parse_refresh_prompts_args("all") == ("all", None)
        assert parse_refresh_prompts_args("--all") == ("all", None)
        assert parse_refresh_prompts_args("--session sess_123") == ("target", "sess_123")
        assert parse_refresh_prompts_args("--session=sess_456") == ("target", "sess_456")
        assert parse_refresh_prompts_args("--help") == ("help", None)

        with pytest.raises(ValueError):
            parse_refresh_prompts_args("--session")
        with pytest.raises(ValueError):
            parse_refresh_prompts_args("unexpected-token")


class TestExecutePromptRefreshAndContextEngineHook:
    def test_single_session_isolates_from_other_sessions_and_follows_tip(self, tmp_path):
        store = _open_test_store(tmp_path)
        try:
            store.sessions.create(NewSession(session_id="root_a", source="api_server", system_prompt="old-a"))
            store.sessions.end("root_a", "compression")
            store.sessions.create(NewSession(
                session_id="tip_a",
                source="api_server",
                parent_session_id="root_a",
                lineage_kind=SessionLineageKind.NONE,
                system_prompt="old-a-tip",
            ))
            store.sessions.create(NewSession(session_id="other_b", source="api_server", system_prompt="old-b"))

            fake_engine = MagicMock()
            fake_engine.name = "pimc"
            fake_agent = types.SimpleNamespace(session_id="tip_a", context_compressor=fake_engine)

            res = execute_prompt_refresh(
                store,
                mode="current",
                current_session_id="root_a",
                resident_agent=fake_agent,
                config={},
            )
            assert res["ok"] is True
            assert res["session_id"] == "tip_a"
            assert res["stored_prompts"] == 1
            assert res["engine_flushed"] is True
            fake_engine.request_flush.assert_called_once()

            assert store.sessions.prompt_refresh_epoch("tip_a") == res["epoch"]
            assert store.sessions.prompt_refresh_epoch("other_b") == 0

            # Profile-wide 'all' bumps every session's effective epoch
            all_res = execute_prompt_refresh(store, mode="all", config={})
            assert all_res["ok"] is True
            assert all_res["stored_prompts"] >= 2
            assert store.sessions.prompt_refresh_epoch("other_b") == all_res["epoch"]
        finally:
            store.close()

    def test_cold_context_engine_request_flush_notification(self, tmp_path):
        store = _open_test_store(tmp_path)
        try:
            store.sessions.create(NewSession(session_id="qq_sess_1", source="api_server", system_prompt="prompt-1"))

            cold_engine = MagicMock()
            cold_engine.name = "pimc"
            with patch("agent.agent_init._select_context_engine", return_value=cold_engine), \
                 patch("hermes_constants.get_hermes_home", return_value=tmp_path):
                res = execute_prompt_refresh(
                    store,
                    mode="current",
                    current_session_id="qq_sess_1",
                    config={},
                    platform="api_server",
                )
            assert res["ok"] is True
            assert res["engine_flushed"] is True
            cold_engine.on_session_start.assert_called_once()
            cold_engine.request_flush.assert_called_once()
        finally:
            store.close()


class TestGatewayRefreshPromptsPermissions:
    @pytest.mark.asyncio
    async def test_group_member_blocked_from_all_and_target_even_when_ungated(self, tmp_path):
        from gateway.run import GatewayRunner

        store = _open_test_store(tmp_path)
        try:
            store.sessions.create(NewSession(session_id="grp_sess_1", source="telegram", system_prompt="p1"))
            store.sessions.create(NewSession(session_id="other_sess", source="telegram", system_prompt="p2"))

            runner = GatewayRunner.__new__(GatewayRunner)
            runner.session_store = types.SimpleNamespace(
                persistence=store,
                get_or_create_session=lambda src: types.SimpleNamespace(session_id="grp_sess_1"),
            )
            runner.state_db = None
            runner.config = {}
            runner.gateway_config = GatewayConfig()
            runner._running_agents = {}
            runner._cached_agents = {}
            runner._session_key_for_source = lambda src: f"agent:main:telegram:group:{src.chat_id}:{src.user_id}"
            runner._resume_caller_is_admin = MagicMock(return_value=False)

            group_source = SessionSource(
                platform=Platform.TELEGRAM,
                chat_id="-100999",
                chat_type="group",
                user_id="member_42",
            )

            # Group member trying 'all' -> strictly denied
            denied_all = await runner._handle_refresh_prompts_command(
                MessageEvent(text="/refresh_prompts all", source=group_source)
            )
            assert "Permission denied" in denied_all
            assert store.sessions.prompt_refresh_epoch("other_sess") == 0

            # Group member trying '--session other_sess' -> strictly denied
            denied_target = await runner._handle_refresh_prompts_command(
                MessageEvent(text="/refresh-prompts --session other_sess", source=group_source)
            )
            assert "Permission denied" in denied_target
            assert store.sessions.prompt_refresh_epoch("other_sess") == 0

            # Bare '/refresh_prompts' -> refreshes ONLY current session
            with patch("agent.agent_init._select_context_engine", return_value=None):
                allowed_self = await runner._handle_refresh_prompts_command(
                    MessageEvent(text="/refresh_prompts", source=group_source)
                )
            assert "grp_sess_1" in allowed_self
            assert store.sessions.prompt_refresh_epoch("grp_sess_1") > 0
            assert store.sessions.prompt_refresh_epoch("other_sess") == 0

            # Explicit admin -> allowed 'all'
            runner._resume_caller_is_admin = MagicMock(return_value=True)
            with patch("agent.agent_init._select_context_engine", return_value=None):
                allowed_all = await runner._handle_refresh_prompts_command(
                    MessageEvent(text="/refresh-prompts all", source=group_source)
                )
            assert "every session in this profile" in allowed_all
            assert store.sessions.prompt_refresh_epoch("other_sess") > 0
        finally:
            store.close()


class TestApiServerCommandsEndpoints:
    @pytest.mark.asyncio
    async def test_commands_catalog_and_execute_with_auth_and_role_gates(self, tmp_path):
        store = _open_test_store(tmp_path)
        try:
            store.sessions.create(NewSession(session_id="qq_priv_owner", source="api_server", system_prompt="s1"))
            store.sessions.create(NewSession(session_id="qq_grp_other", source="api_server", system_prompt="s2"))

            p_cfg = PlatformConfig(enabled=True, extra={"key": "secret-bridge-key"})
            adapter = APIServerAdapter(p_cfg)
            adapter._ensure_store_async = AsyncMock(return_value=MagicMock())
            adapter._store_beside = MagicMock(return_value=store)

            app = _make_api_app(adapter)
            headers = {"Authorization": "Bearer secret-bridge-key"}

            async with TestClient(TestServer(app)) as cli:
                # 1. Unauthenticated -> 401
                unauth = await cli.get("/api/commands")
                assert unauth.status == 401

                # 2. Authenticated catalog -> includes refresh-prompts with telegram_name refresh_prompts
                cat_resp = await cli.get("/api/commands", headers=headers)
                assert cat_resp.status == 200
                cat_data = await cat_resp.json()
                assert cat_data["ok"] is True
                by_name = {c["name"]: c for c in cat_data["commands"]}
                assert "refresh-prompts" in by_name
                assert by_name["refresh-prompts"]["telegram_name"] == "refresh_prompts"
                assert by_name["refresh-prompts"]["permission"] == "admin"
                assert by_name["refresh-prompts"]["api_supported"] is True

                # 3. Member role blocked from /refresh-prompts -> 403
                member_resp = await cli.post(
                    "/api/commands/execute",
                    headers=headers,
                    json={
                        "command": "/refresh-prompts",
                        "session_id": "qq_priv_owner",
                        "actor": {"role": "member", "platform": "qq", "user_id": "999"},
                    },
                )
                assert member_resp.status == 403
                assert store.sessions.prompt_refresh_epoch("qq_priv_owner") == 0

                # 4. Admin role allowed single-session /refresh_prompts, blocked from 'all'
                with patch("agent.agent_init._select_context_engine", return_value=None):
                    admin_single = await cli.post(
                        "/api/commands/execute",
                        headers=headers,
                        json={
                            "command": "/refresh_prompts",
                            "session_id": "qq_priv_owner",
                            "actor": {"role": "admin", "platform": "qq", "user_id": "2"},
                        },
                    )
                assert admin_single.status == 200
                single_body = await admin_single.json()
                assert single_body["ok"] is True
                assert single_body["command"] == "refresh-prompts"
                assert "qq_priv_owner" in single_body["reply"]
                assert store.sessions.prompt_refresh_epoch("qq_priv_owner") == 1
                assert store.sessions.prompt_refresh_epoch("qq_grp_other") == 0

                admin_all = await cli.post(
                    "/api/commands/execute",
                    headers=headers,
                    json={
                        "command": "/refresh-prompts all",
                        "session_id": "qq_priv_owner",
                        "actor": {"role": "admin", "platform": "qq", "user_id": "2"},
                    },
                )
                assert admin_all.status == 403
                assert store.sessions.prompt_refresh_epoch("qq_grp_other") == 0

                # 5. Owner role allowed '/refresh-prompts all'
                with patch("agent.agent_init._select_context_engine", return_value=None):
                    owner_all = await cli.post(
                        "/api/commands/execute",
                        headers=headers,
                        json={
                            "command": "/refresh-prompts all",
                            "session_id": "qq_priv_owner",
                            "actor": {"role": "owner", "platform": "qq", "user_id": "3054039169"},
                        },
                    )
                assert owner_all.status == 200
                all_body = await owner_all.json()
                assert all_body["ok"] is True
                assert store.sessions.prompt_refresh_epoch("qq_grp_other") == 2

                # 6. Shared pure executor (/version) works cleanly
                ver_resp = await cli.post(
                    "/api/commands/execute",
                    headers=headers,
                    json={"command": "/version", "actor": {"role": "owner"}},
                )
                assert ver_resp.status == 200
                ver_body = await ver_resp.json()
                assert ver_body["ok"] is True
                assert ver_body["command"] == "version"
                assert ver_body["reply"]

                # 7. Unknown command -> 404
                unk_resp = await cli.post(
                    "/api/commands/execute",
                    headers=headers,
                    json={"command": "/nonexistent_cmd_xyz", "actor": {"role": "owner"}},
                )
                assert unk_resp.status == 404
        finally:
            store.close()


class TestCliRefreshPromptsDispatch:
    def test_cli_process_command_dispatches_hyphen_and_underscore(self, tmp_path):
        from cli import HermesCLI

        store = _open_test_store(tmp_path)
        try:
            store.sessions.create(NewSession(session_id="cli_sess_1", source="cli", system_prompt="cli-p1"))
            cli_app = HermesCLI.__new__(HermesCLI)
            cli_app._pending_resume_sessions = None
            cli_app.session_id = "cli_sess_1"
            cli_app.config = {}
            cli_app._persistence = store
            cli_app.agent = None

            with patch("hermes_cli.plugins.fire_pre_command_hook"), \
                 patch("hermes_cli.gateway_side.connection_for", return_value=None), \
                 patch("agent.agent_init._select_context_engine", return_value=None), \
                 patch("hermes_cli.cli_commands_mixin._cp") as mock_cp:
                assert cli_app.process_command("/refresh_prompts") is True
                assert store.sessions.prompt_refresh_epoch("cli_sess_1") == 1
                assert mock_cp.called
        finally:
            store.close()

