"""Regression tests for stale transport_profile self-healing across multiplex bot consolidation."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.session import SessionSource, SessionStore
from gateway.session_identity import RoutingIdentity, _IDENTITY_ATTR


def _pin_live_transport(source: SessionSource, home: Path, transport_profile: str, runtime_profile: str = "default") -> SessionSource:
    identity = RoutingIdentity(
        transport_profile=transport_profile,
        runtime_profile=runtime_profile,
        authorization_home=home,
        runtime_home=home,
        multiplexed=True,
        transport=object(),
        transport_inferred=False,
    )
    setattr(source, _IDENTITY_ATTR, identity)
    return source


def _pin_local_viewer(source: SessionSource, home: Path) -> SessionSource:
    identity = RoutingIdentity(
        transport_profile="default",
        runtime_profile="default",
        authorization_home=home,
        runtime_home=home,
        multiplexed=True,
        transport=None,
        transport_inferred=True,
    )
    setattr(source, _IDENTITY_ATTR, identity)
    return source


def test_inbound_turn_and_reset_heal_retired_transport_profile_without_local_clobber(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    cfg = GatewayConfig(multiplex_profiles=True, write_sessions_json=True)
    store = SessionStore(sessions_dir, cfg)

    old_source = _pin_live_transport(
        SessionSource(platform=Platform.TELEGRAM, chat_id="5965968666", chat_type="dm", user_id="5965968666"),
        tmp_path,
        transport_profile="group",
    )
    created = store.get_or_create_session(old_source)
    assert created.transport_profile == "group"

    # Cross-surface LOCAL viewer touch must NOT clobber a Telegram route's transport_profile.
    local_touch = _pin_local_viewer(
        SessionSource(platform=Platform.LOCAL, chat_id="5965968666", chat_type="dm", user_id="5965968666"),
        tmp_path,
    )
    entry_Ref = store.lookup_by_session_key(created.session_key)
    assert entry_Ref is not None and entry_Ref.transport_profile == "group"

    # Inbound Telegram message received by live 'default' bot heals transport_profile -> 'default'
    # across memory, gateway_routing, sessions.json, and sessions.transport_profile.
    live_default_source = _pin_live_transport(
        SessionSource(platform=Platform.TELEGRAM, chat_id="5965968666", chat_type="dm", user_id="5965968666"),
        tmp_path,
        transport_profile="default",
    )
    healed = store.get_or_create_session(live_default_source)
    assert healed.session_id == created.session_id
    assert healed.transport_profile == "default"

    sj = json.loads((sessions_dir / "sessions.json").read_text(encoding="utf-8"))
    assert sj[created.session_key]["transport_profile"] == "default"

    # Seed stale 'group' again and verify reset_session(..., source=live_default_source) refreshes it too.
    store.update_session(created.session_key, transport_profile="group")
    assert store.lookup_by_session_key(created.session_key).transport_profile == "group"

    rotated = store.reset_session(created.session_key, source=live_default_source)
    assert rotated is not None
    assert rotated.session_id != created.session_id
    assert rotated.transport_profile == "default"
    sj_after = json.loads((sessions_dir / "sessions.json").read_text(encoding="utf-8"))
    assert sj_after[created.session_key]["transport_profile"] == "default"


@pytest.mark.asyncio
async def test_in_place_new_reset_refreshes_transport_profile_and_retires_pending_delegations(tmp_path, monkeypatch):
    from gateway.platforms.base import MessageEvent
    from gateway.slash_commands_session import GatewaySessionCommandsMixin
    from gateway.session import AsyncSessionStore

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    cfg = GatewayConfig(multiplex_profiles=True, write_sessions_json=True)
    store = SessionStore(sessions_dir, cfg)

    old_source = _pin_live_transport(
        SessionSource(platform=Platform.TELEGRAM, chat_id="5965968666", chat_type="dm", user_id="5965968666"),
        tmp_path,
        transport_profile="group",
    )
    created = store.get_or_create_session(old_source)
    assert created.transport_profile == "group"

    live_default_source = _pin_live_transport(
        SessionSource(platform=Platform.TELEGRAM, chat_id="5965968666", chat_type="dm", user_id="5965968666"),
        tmp_path,
        transport_profile="default",
    )

    calls = {"interrupted": [], "dropped": [], "reset_in_place": []}

    class DummyRunner(GatewaySessionCommandsMixin):
        def __init__(self):
            self.config = cfg
            self.session_store = store
            self.async_session_store = AsyncSessionStore(store)

        def _session_key_for_source(self, src):
            return store._generate_session_key(src)

        def _cached_agent_for(self, key):
            return SimpleNamespace(session_id=created.session_id)

        def _resolve_profile_home_for_source(self, src):
            return tmp_path

        def _evict_cached_agent(self, key):
            pass

        def _clear_conversation_scope(self, key, *, reason=""):
            pass

    monkeypatch.setattr("agent.context_reset.reset_engine", lambda agent: object())
    monkeypatch.setattr(
        "agent.context_reset.reset_in_place",
        lambda engine, db, sid, args, **kw: (calls["reset_in_place"].append(sid) or "full"),
    )
    monkeypatch.setattr(
        "agent.subagents.background.interrupt_for_session",
        lambda **kw: (calls["interrupted"].append(kw) or 1),
    )
    monkeypatch.setattr(
        "agent.subagents.background.drop_pending_completions_for_session",
        lambda **kw: (calls["dropped"].append(kw) or 1),
    )

    runner = DummyRunner()
    evt = MessageEvent(text="/new", source=live_default_source)
    reply = await runner._handle_reset_command(evt)
    assert reply.text == "Session reset in place (full)"
    assert calls["reset_in_place"] == [created.session_id]
    assert calls["interrupted"] and calls["interrupted"][0]["parent_session_id"] == created.session_id
    assert calls["dropped"] == [{"parent_session_id": created.session_id}]

    refreshed = store.lookup_by_session_key(created.session_key)
    assert refreshed is not None and refreshed.transport_profile == "default"


def test_inbound_messaging_turn_and_in_place_reset_unarchive_and_clear_stale_auto_title(tmp_path, monkeypatch):
    from agent.context_reset import reset_in_place
    from persistence.conversation.sessions import TitleSource

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    cfg = GatewayConfig(multiplex_profiles=True, write_sessions_json=True)
    store = SessionStore(sessions_dir, cfg)

    tg_source = _pin_live_transport(
        SessionSource(platform=Platform.TELEGRAM, chat_id="5965968666", chat_type="dm", user_id="5965968666"),
        tmp_path,
        transport_profile="default",
    )
    created = store.get_or_create_session(tg_source)
    p_store = store._persistence_for_key(created.session_key)
    assert p_store is not None

    # Simulate an archived Telegram session with a stale LLM-generated title.
    p_store.sessions.set_archived(created.session_id, True, notify=False)
    p_store.sessions.set_title(created.session_id, "资料分析废纸均价变化速算")
    p_store.sessions.set_title_source(created.session_id, TitleSource.LLM)
    row_before = p_store.sessions.get(created.session_id)
    assert row_before is not None and row_before.archived is True and row_before.title == "资料分析废纸均价变化速算"

    # Passive lookup (touch_activity=False) must NOT unarchive.
    store.get_or_create_session(tg_source, touch_activity=False)
    assert p_store.sessions.get(created.session_id).archived is True

    # Live inbound Telegram turn (touch_activity=True) automatically unarchives so Webapp lists it.
    store.get_or_create_session(tg_source, touch_activity=True)
    assert p_store.sessions.get(created.session_id).archived is False

    # Archive again and run reset_in_place (/new on PiMC): unarchives AND clears stale LLM title,
    # while preserving explicit user titles.
    p_store.sessions.set_archived(created.session_id, True, notify=False)

    class DummyEngine:
        supports_in_place_reset = True

        def on_session_start(self, sid, **kwargs):
            pass

        def on_session_reset(self, sid=None, mode="fold"):
            pass

    mode = reset_in_place(DummyEngine(), p_store, created.session_id, "--fold", conversation_id=created.session_key)
    assert mode == "fold"
    after_reset = p_store.sessions.get(created.session_id)
    assert after_reset is not None
    assert after_reset.archived is False
    assert after_reset.title is None
    assert after_reset.title_source is None

    # Manual user-named title must survive reset_in_place.
    p_store.sessions.set_title(created.session_id, "主人的专属会话")
    assert p_store.sessions.get(created.session_id).title_source == TitleSource.USER
    reset_in_place(DummyEngine(), p_store, created.session_id, "--hard", conversation_id=created.session_key)
    assert p_store.sessions.get(created.session_id).title == "主人的专属会话"
