"""``sessions.show_subagents`` re-admits delegate runs to human-facing session lists (#97202)."""

import pytest

from hermes_cli.session_listing import subagent_listing_scope
from persistence.conversation.sessions import SessionCountQuery, SessionQuery, SessionWindow
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_session


@pytest.fixture
def db(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "parent", "desktop", model="m", end_reason="compression")
        seed_session(store, "sub", "desktop", model="m", parent_session_id="parent",
                     model_config={"_delegate_from": "parent"})
        # A compression continuation is not a subagent run and must stay hidden either way.
        seed_session(store, "parent-cont", "desktop", model="m", parent_session_id="parent")
        yield store.sessions


def _ids(rows):
    return {row.session.session_id for row in rows}


def test_subagent_runs_stay_hidden_by_default(db):
    assert _ids(db.list_sessions(SessionQuery(project_compression_tips=False), SessionWindow(50))) == {"parent"}
    assert db.count_sessions(SessionCountQuery(exclude_children=True)) == 1
    assert db.search_by_id("sub") == ()
    assert db.count_by_source(exclude_children=True) == {"desktop": 1}


def test_include_subagents_lists_delegate_runs_with_a_matching_count(db):
    rows = db.list_sessions(SessionQuery(include_subagents=True, project_compression_tips=False), SessionWindow(50))
    assert _ids(rows) == {"parent", "sub"}
    assert next(row.session for row in rows if row.session.session_id == "sub").parent_session_id == "parent"
    assert db.count_sessions(SessionCountQuery(exclude_children=True, include_subagents=True)) == 2
    assert _ids(db.search_by_id("sub", include_subagents=True)) == {"sub"}
    assert db.count_by_source(exclude_children=True, include_subagents=True) == {"desktop": 2}


def _home(tmp_path, show):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(f"sessions:\n  show_subagents: {str(show).lower()}\n")
    return home


def test_listing_scope_follows_the_store_home_config(tmp_path):
    assert subagent_listing_scope(_home(tmp_path, False)) == (False, None)
    assert subagent_listing_scope(_home(tmp_path, True)) == (True, None)


def test_listing_scope_drops_the_subagent_exclusion_from_the_recents_shape(tmp_path):
    home = _home(tmp_path, True)
    assert subagent_listing_scope(home, exclude_sources=["cron", "subagent"]) == (True, ["cron"])
    assert subagent_listing_scope(home, exclude_sources=["subagent"]) == (True, None)


def test_listing_scope_leaves_source_scoped_and_messaging_slices_alone(tmp_path):
    home = _home(tmp_path, True)
    assert subagent_listing_scope(home, source="cron") == (False, None)
    assert subagent_listing_scope(home, sources=["telegram"]) == (False, None)
    assert subagent_listing_scope(home, exclude_sources=["cron", "cli", "desktop"]) == (False, ["cron", "cli", "desktop"])
