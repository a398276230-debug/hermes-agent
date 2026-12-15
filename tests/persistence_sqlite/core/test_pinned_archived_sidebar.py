"""Pinned rows must stay reachable from the sidebar session query.

The sidebar lists with ``include_archived=False`` and
``include_pinned=True``. A pin is an explicit keep: the back-fill must not
inherit the archived constraint, and the stale-session sweep must not archive
a pinned row.
"""
import time

import pytest

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import SessionOrder, SessionQuery, SessionWindow
from persistence_assembly import open_persistence, profile_scope
from session_retention import run_auto_archive
from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def db(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        yield store


def _sidebar_ids(db, *, include_pinned=True, **extra):
    """Same flags as the desktop sidebar slice."""
    rows = db.sessions.list_sessions(
        SessionQuery(min_message_count=1, order=SessionOrder.LAST_ACTIVE,
                     include_pinned=include_pinned, **extra),
        SessionWindow(20), compact_rows=True)
    return [row.session.session_id for row in rows]


def _seed(db, sid, *, source="cli", pinned=False, archived=False, timestamp=None, **fields):
    seed_session(db, sid, source, pinned=pinned, archived=archived, **fields)
    db.messages.append(sid, NewMessage(role="user", content=f"msg {sid}", timestamp=timestamp))


def test_sidebar_query_returns_pinned_archived_session(db):
    """A pinned row stamped archived is absent from the page and must back-fill."""
    _seed(db, "live")
    _seed(db, "pin-archived", pinned=True, archived=True)
    _seed(db, "archived-only", archived=True)

    page = _sidebar_ids(db, include_pinned=False)
    assert "pin-archived" not in page
    assert "archived-only" not in page

    ids = _sidebar_ids(db)
    assert "live" in ids
    assert "archived-only" not in ids
    assert "pin-archived" in ids
    row = db.sessions.get("pin-archived")
    assert row.pinned is True
    assert row.archived is True


def test_pinned_backfill_still_obeys_other_filters(db):
    """Dropping the archived constraint must not drop source exclusion."""
    _seed(db, "cron-pin", source="cron", pinned=True, archived=True)
    assert "cron-pin" not in _sidebar_ids(db, exclude_sources=("cron",))


def test_pinned_delegate_backfill_respects_visibility(db):
    _seed(db, "parent")
    _seed(db, "delegate-pin", source="subagent", pinned=True, archived=True,
          parent_session_id="parent", model_config={"_delegate_from": "parent"})
    assert "delegate-pin" not in _sidebar_ids(db)
    assert "delegate-pin" in _sidebar_ids(db, include_subagents=True)


def test_stale_sweep_does_not_archive_pinned_session(db):
    """The idle sweep retires an unpinned stale row and leaves a pin active."""
    old = time.time() - 10 * 86400
    _seed(db, "keep", pinned=True, timestamp=old)
    _seed(db, "drop", timestamp=old)

    assert run_auto_archive(db, idle_days=3, min_interval_hours=0)["archived"] == 1
    keep = db.sessions.get("keep")
    assert keep.archived is False
    assert keep.pinned is True
    assert db.sessions.get("drop").archived is True
