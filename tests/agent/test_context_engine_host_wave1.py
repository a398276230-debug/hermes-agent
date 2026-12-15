"""Host integration regressions for context-engine init ordering, non-resident slash commands, and assistant text sanitization."""
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from agent.agent_init import _inject_context_engine_tools
from agent.chat_completion_helpers import _assistant_content_for_storage
from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run_inbound import GatewayInboundMixin
from gateway.session import SessionSource
from hermes_cli import plugins as plugins_mod


def test_host01_on_session_start_runs_before_get_tool_schemas(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    events = []

    class _ProfileAwareEngine:
        name = "pimc"

        def __init__(self):
            self.memory_enabled = True
            self.session_id = "template"

        def on_session_start(self, session_id, *, hermes_home=None, **kwargs):
            events.append(("on_session_start", session_id, hermes_home))
            self.session_id = session_id
            # Simulate profile config disabling memory tools on session start
            self.memory_enabled = False

        def get_tool_schemas(self):
            events.append(("get_tool_schemas", self.session_id, self.memory_enabled))
            base = [{"name": "ctx_expand", "description": "expand", "parameters": {"type": "object", "properties": {}}}]
            if self.memory_enabled:
                base.append({"name": "ctx_memory", "description": "mem", "parameters": {"type": "object", "properties": {}}})
            return base

    engine = _ProfileAwareEngine()
    agent = NS(
        session_id="sid-profile-b",
        context_compressor=engine,
        tools=[],
        valid_tool_names=set(),
        enabled_toolsets=None,
        _session_db=None,
        platform="telegram",
        model="test-model",
    )
    _inject_context_engine_tools(agent)

    assert [e[0] for e in events] == ["on_session_start", "get_tool_schemas"]
    assert events[1] == ("get_tool_schemas", "sid-profile-b", False)
    assert agent._context_engine_tool_names == {"ctx_expand"}


@pytest.mark.asyncio
async def test_host04_native_gateway_dispatches_engine_command_when_non_resident(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    started = []

    class _EphemeralEngine:
        name = "pimc"
        session_id = "unset"

        def on_session_start(self, sid, **kw):
            self.session_id = sid
            started.append((sid, kw.get("platform"), kw.get("conversation_id")))

    def status_cmd(args="", *, context_engine=None):
        return f"ok:{context_engine.name}:{context_engine.session_id}:{args}"
    status_cmd.context_engine_name = "pimc"

    monkeypatch.setattr(plugins_mod, "registered_plugin_command", lambda name: "ctx-status" if name in ("ctx-status", "ctx_status") else None)
    monkeypatch.setattr(plugins_mod, "get_plugin_command_handler", lambda name: status_cmd if name == "ctx-status" else None)
    monkeypatch.setattr("gateway.run._load_gateway_config", lambda: {"context": {"engine": "pimc"}})
    monkeypatch.setattr("agent.agent_init._select_context_engine", lambda _cfg: _EphemeralEngine())

    runner = GatewayInboundMixin()
    runner._draining = False
    runner.config = NS(multiplex_profiles=False)
    runner._session_key_for_source = lambda s: "tg:dm:4242"
    runner._resident_agent_for = lambda _k: None
    runner.session_store = NS(_persistence_for_key=lambda _k: None, _db_for_key=lambda _k: None)
    runner.async_session_store = NS(lookup_by_session_key=AsyncMock(return_value=NS(session_id="sid-evicted")))
    runner._check_slash_access = lambda *a: None

    src = SessionSource(platform=Platform.TELEGRAM, chat_type="dm", chat_id="4242", user_id="4242")
    ev = MessageEvent(text="/ctx_status detail", source=src, message_type=MessageType.TEXT)
    handled, reply, cmd = await runner._hm_dispatch_plugin_command(ev, src, "ctx_status")

    assert handled is True
    assert reply == "ok:pimc:sid-evicted:detail"
    assert started == [("sid-evicted", "telegram", "tg:dm:4242")]


def test_host06_assistant_content_sanitizes_engine_imitated_prefixes():
    engine = NS(sanitize_assistant_text=lambda s: s.removeprefix("§42§ "))
    agent = NS(context_compressor=engine, _strip_think_blocks=lambda s: s)
    cleaned = _assistant_content_for_storage(agent, NS(content="§42§ Clean user-facing reply"))
    assert cleaned == "Clean user-facing reply"
