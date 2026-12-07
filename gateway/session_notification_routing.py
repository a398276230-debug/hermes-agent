"""Opt-in API-server notification routing; never changes conversation resume.

A client registers an expiry before opening the source turn. Expired sources write to a
profile-local inbox even if the successor does not yet exist. Only an explicitly registered,
existing successor of the same scope can import pending rows. No agent runs here.
"""
import json
import re
import time
from datetime import date

_QQ_SESSION = re.compile(r"([A-Za-z0-9_.-]{0,64})(group|private)_([1-9][0-9]{0,19})_([0-9]{8})(?:_([1-9]|1[0-2]))?(?:_#([0-9]{2,10}))?")


def notification_scope(session_id):
    if not isinstance(session_id, str) or '..' in session_id:
        raise ValueError("Invalid managed notification session ID")
    match = _QQ_SESSION.fullmatch(session_id)
    if not match:
        raise ValueError("Invalid managed notification session ID")
    prefix, kind, target, day, slot, counter = match.groups()
    ordinal = date(int(day[:4]), int(day[4:6]), int(day[6:])).toordinal()
    return f"{prefix}:{kind}:{target}", ((ordinal * 16 + int(slot or 0)) * 10**10 + int(counter or 1))


def find_route(db, conn, session_id):
    """Closest registered origin, following compression and producer parent links only."""
    seen = set()
    while session_id and session_id not in seen and len(seen) < 100:
        seen.add(session_id)
        session = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if session and db._is_explicit_fork_child_row(dict(session), include_reset=True):
            # Explicit branches/resets are independent. A delegate child is not: its
            # detached result belongs to the registered parent conversation.
            config = session['model_config'] or '{}'
            try:
                delegate = json.loads(config).get('_delegate_from') if isinstance(config, str) else None
            except (ValueError, AttributeError):
                delegate = None
            if not delegate or delegate != session['parent_session_id']:
                return None
        route = conn.execute("SELECT * FROM api_notification_routes WHERE session_id = ?", (session_id,)).fetchone()
        if route and (session is None or session['source'] == 'api_server'):
            return route
        if not session:
            return None
        session_id = session["parent_session_id"]
    return None


def register(db, session_id, expires_at):
    scope, generation = notification_scope(session_id)

    def write(conn):
        session = conn.execute("SELECT source FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if session and session[0] != "api_server":
            raise ValueError("Notification route requires an API-server session")
        # Never reopen an already retired source, including on stale Bridge retries.
        conn.execute("""INSERT INTO api_notification_routes VALUES (?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET expires_at = min(expires_at, excluded.expires_at)""",
            (session_id, scope, generation, expires_at))
    db._execute_write(write)


def has_pending_for(db, session_id):
    with db._read_ctx() as conn:
        route = find_route(db, conn, session_id)
        if not route or route['session_id'] != session_id or route['expires_at'] <= time.time():
            return False
        return conn.execute("""SELECT 1 FROM api_notification_inbox WHERE scope = ?
            AND generation < ? AND imported_at IS NULL LIMIT 1""", (route['scope'], route['generation'])).fetchone() is not None


def expired(db, session_id):
    with db._read_ctx() as conn:
        route = find_route(db, conn, session_id)
        return bool(route and route["expires_at"] <= time.time())


def park(db, session_id, content, metadata, event_id):
    """True means durably accepted (including duplicate); False preserves unmanaged behavior."""
    def write(conn):
        route = find_route(db, conn, session_id)
        if not route or route["expires_at"] > time.time():
            return False
        conn.execute("""INSERT OR IGNORE INTO api_notification_inbox
            (scope, event_id, generation, content, metadata) VALUES (?, ?, ?, ?, ?)""",
            (route["scope"], f"{route['session_id']}:{event_id}", route["generation"], content,
             json.dumps(metadata, ensure_ascii=True)))
        return True

    # Unmanaged/active notifications need no writer transaction.
    return expired(db, session_id) and db._execute_write(write)
