"""Opt-in API-server notification routing; never changes conversation resume.

A client registers an expiry before opening the source turn. Expired sources write to a
profile-local inbox even if the successor does not yet exist. Only an explicitly registered,
existing successor of the same scope can import pending rows. No agent runs here.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date

from persistence.core.backend import PersistenceStore
from persistence.core.identity import JsonValue, SessionId

_QQ_SESSION = re.compile(r"([A-Za-z0-9_.-]{0,64})(group|private)_([1-9][0-9]{0,19})_([0-9]{8})(?:_([1-9]|1[0-2]))?(?:_#([0-9]{2,10}))?")


def notification_scope(session_id: str) -> tuple[str, int]:
    if not isinstance(session_id, str) or '..' in session_id:
        raise ValueError("Invalid managed notification session ID")
    match = _QQ_SESSION.fullmatch(session_id)
    if not match:
        raise ValueError("Invalid managed notification session ID")
    prefix, kind, target, day, slot, counter = match.groups()
    ordinal = date(int(day[:4]), int(day[4:6]), int(day[6:])).toordinal()
    return f"{prefix}:{kind}:{target}", ((ordinal * 16 + int(slot or 0)) * 10**10 + int(counter or 1))


def register(store: PersistenceStore, session_id: str, expires_at: float) -> None:
    scope, generation = notification_scope(session_id)
    store.messages.register_notification_route(SessionId(session_id), scope, generation, expires_at)


def has_pending_for(store: PersistenceStore, session_id: str) -> bool:
    return store.messages.has_pending_notifications(SessionId(session_id))


def expired(store: PersistenceStore, session_id: str) -> bool:
    return store.messages.notification_route_expired(SessionId(session_id))


def park(
    store: PersistenceStore, session_id: str, content: str, metadata: Mapping[str, JsonValue], event_id: str,
) -> bool:
    """True means durably accepted (including duplicate); False preserves unmanaged behavior."""
    return store.messages.park_notification(SessionId(session_id), content, metadata, event_id)


def import_routed_notifications(store: PersistenceStore, session_id: str, expected_root: str) -> int:
    """Import pending events into an existing successor without starting a turn."""
    return store.messages.import_routed_notifications(SessionId(session_id), SessionId(expected_root))
