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
