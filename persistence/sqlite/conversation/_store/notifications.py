"""Profile-local inbox for notification handoffs between API-server conversations."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping
from hashlib import sha256

from persistence.core.identity import JsonValue
from persistence.sqlite._holder import ReadHolder, StoreHolder
from persistence.sqlite.conversation._store.compression import _session_turn_lease_key_on_conn
from persistence.sqlite.conversation._store.messages import (
    _bump_session_counters, _check_transcript_write_guards, _insert_message_rows, _is_explicit_fork_child_row,
)


def _is_detached_delegate(session: sqlite3.Row) -> bool:
    try:
        config = json.loads(session["model_config"] or "{}")
    except (ValueError, TypeError):
        return False
    delegate = config.get("_delegate_from") if isinstance(config, dict) else None
    return bool(delegate) and delegate == session["parent_session_id"]


def _find_route(holder: ReadHolder, conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    """Closest registered origin; branches and resets are independent, detached delegates are not."""
    seen = set()
    while session_id and session_id not in seen and len(seen) < 100:
        seen.add(session_id)
        session = conn.execute(
            "SELECT source, parent_session_id, model_config FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if (session is not None and _is_explicit_fork_child_row(holder, dict(session), include_reset=True)
                and not _is_detached_delegate(session)):
            return None
        route = conn.execute(
            "SELECT session_id, scope, generation, expires_at FROM api_notification_routes WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if route is not None and (session is None or session["source"] == "api_server"):
            return route
        if session is None:
            return None
        session_id = session["parent_session_id"]
    return None


def register(holder: StoreHolder, session_id: str, scope: str, generation: int, expires_at: float) -> None:
    def write(conn: sqlite3.Connection) -> None:
        session = conn.execute("SELECT source FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if session is not None and session[0] != "api_server":
            raise ValueError("Notification route requires an API-server session")
        # Stale registration retries may only shorten, never reopen, a route.
        conn.execute(
            "INSERT INTO api_notification_routes (session_id, scope, generation, expires_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET expires_at = min(expires_at, excluded.expires_at)",
            (session_id, scope, generation, expires_at),
        )

    holder._execute_write(write)


def has_pending_for(holder: StoreHolder, session_id: str) -> bool:
    with holder._read_ctx() as conn:
        route = _find_route(holder, conn, session_id)
        if route is None or route["session_id"] != session_id or route["expires_at"] <= time.time():
            return False
        return conn.execute(
            "SELECT 1 FROM api_notification_inbox WHERE scope = ? AND generation < ? "
            "AND imported_at IS NULL LIMIT 1", (route["scope"], route["generation"]),
        ).fetchone() is not None


def expired(holder: StoreHolder, session_id: str) -> bool:
    with holder._read_ctx() as conn:
        route = _find_route(holder, conn, session_id)
        return route is not None and route["expires_at"] <= time.time()


def park(
    holder: StoreHolder, session_id: str, content: str, metadata: Mapping[str, JsonValue], event_id: str,
) -> bool:
    def write(conn: sqlite3.Connection) -> bool:
        route = _find_route(holder, conn, session_id)
        if route is None or route["expires_at"] > time.time():
            return False
        conn.execute(
            "INSERT INTO api_notification_inbox (scope, event_id, generation, content, metadata) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(scope, event_id) DO NOTHING",
            (route["scope"], f"{route['session_id']}:{event_id}", route["generation"], content,
             json.dumps(dict(metadata), ensure_ascii=True)),
        )
        return True

    # Skip the writer on the active/unmanaged path; recheck under the writer lock before parking.
    return expired(holder, session_id) and holder._execute_write(write)


def _routed_message(row: sqlite3.Row, now: float) -> dict[str, JsonValue]:
    metadata = json.loads(row["metadata"])
    metadata["routed_event_id"] = sha256(row["event_id"].encode("utf-8")).hexdigest()
    return {
        "role": "user", "content": row["content"], "timestamp": now, "display_metadata": metadata,
        "display_kind": "hidden" if metadata.get("presentation_suppressed") else "routed_notification",
    }


def import_routed_notifications(holder: StoreHolder, session_id: str, expected_root: str) -> int:
    def write(conn: sqlite3.Connection) -> int:
        route = _find_route(holder, conn, session_id)
        if (route is None or route["session_id"] != expected_root or route["expires_at"] <= time.time()
                or _session_turn_lease_key_on_conn(holder, conn, session_id) != expected_root
                or conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None):
            return 0
        rows = conn.execute(
            "SELECT id, event_id, content, metadata FROM api_notification_inbox WHERE scope = ? AND generation < ? "
            "AND imported_at IS NULL ORDER BY id LIMIT 100", (route["scope"], route["generation"]),
        ).fetchall()
        if not rows:
            return 0
        _check_transcript_write_guards(holder, conn, session_id, None, reject_active_turn_lease=True)
        now = time.time()
        inserted, tool_calls = _insert_message_rows(holder, conn, session_id, [_routed_message(row, now) for row in rows])
        # Keep the idempotency tombstone, not a second copy of the report.
        conn.executemany(
            "UPDATE api_notification_inbox SET imported_at = ?, content = '', metadata = '{}' WHERE id = ?",
            ((now, row["id"]) for row in rows),
        )
        _bump_session_counters(conn, session_id, inserted, tool_calls, unit=False)
        return inserted

    return holder._execute_write(write, patience_s=holder._TRANSCRIPT_WRITE_PATIENCE_S)
