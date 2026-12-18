from types import SimpleNamespace
from unittest.mock import Mock

from agent.conversation_compression import CompressionCommitFence, compress_context
from agent.turn_context_compaction import CompactionOutcome, _preflight_compression
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope


def test_session_watermark_is_scoped_and_idempotent(tmp_path):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        store.sessions.create(NewSession(session_id="s", source="cli"))
        user = store.messages.append("s", NewMessage.from_live({"role": "user", "content": " old "}))
        tool = store.messages.append(
            "s", NewMessage.from_live({"role": "tool", "content": "big", "api_content": "wire"})
        )
        tail = store.messages.append("s", NewMessage.from_live({"role": "user", "content": "new"}))
        assert store.messages.get_active_archive_boundary("s", tool) == ([user, tool], "user")
        assert store.messages.archive_active_up_to("s", tool, [(tool, "stub"), (user, "bad")]) == 2
        assert store.sessions.get("s").message_count == 1
        assert store.messages.archive_active_up_to("s", tool) == 0
        assert store.messages.get_active_archive_boundary("s", tail) == ([tail], None)
        assert store.messages.get_message_by_row_id("s", user)["content"] == " old "
        assert store.messages.get_message_by_row_id("other", tool) is None
        stub = store.messages.get_message_by_row_id("s", tool)
        assert stub["content"] == "stub" and "api_content" not in stub


def test_zero_usage_engine_owns_persistence(monkeypatch):
    monkeypatch.setattr("agent.turn_context._preflight_request_tokens", lambda *args: 0)
    messages = [dict(role="user", content="old"), dict(role="user", content="new")]
    engine = SimpleNamespace(
        manages_own_persistence=True,
        last_prompt_tokens=0,
        should_compress=Mock(return_value=True),
        compress=Mock(return_value=messages[1:]),
    )
    agent = SimpleNamespace(compression_enabled=True, context_compressor=engine, _session_db=Mock())
    agent._compress_context = lambda *a, **kw: compress_context(agent, *a, **kw)
    outcome = CompactionOutcome(messages, "sys", None, 1)
    _preflight_compression(agent, outcome, "sys", "new", "task")
    engine.should_compress.assert_called_once_with(0)
    engine.compress.assert_called_once()
    assert outcome.compressed and outcome.messages == messages[1:] and outcome.current_turn_user_idx == 0
    assert agent._last_compaction_in_place
    agent._session_db.archive_and_compact.assert_not_called()


def test_session_watermark_ignores_and_sweeps_session_meta_bookkeeping(tmp_path):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        store.sessions.create(NewSession(session_id="gw", source="api_server"))
        u1 = store.messages.append("gw", NewMessage.from_live({"role": "user", "content": "q1"}))
        a1 = store.messages.append("gw", NewMessage.from_live({"role": "assistant", "content": "r1"}))
        _meta = store.messages.append("gw", NewMessage.from_live({"role": "session_meta", "content": ""}))
        u2 = store.messages.append("gw", NewMessage.from_live({"role": "user", "content": "q2"}))
        a2 = store.messages.append("gw", NewMessage.from_live({"role": "assistant", "content": "r2"}))
        _meta_tail = store.messages.append("gw", NewMessage.from_live({"role": "session_meta", "content": ""}))

        assert store.messages.get_active_archive_boundary("gw", a1) == ([u1, a1], "user")
        assert store.messages.get_active_archive_boundary("gw", a2) == ([u1, a1, u2, a2], None)

        # Archiving Turn 1 sweeps the Turn-1 session_meta row too, leaving [u2, a2, _meta_tail] active
        assert store.messages.archive_active_up_to("gw", a1) == 3
        assert store.messages.get_active_archive_boundary("gw", a2) == ([u2, a2], None)

        # Full in-place reset up to a2 sweeps the trailing session_meta row too, leaving 0 active rows
        assert store.messages.archive_active_up_to("gw", a2) == 3
        assert store.sessions.get("gw").message_count == 0
        assert store.messages.archive_active_up_to("gw", a2) == 0


def test_preflight_owns_persistence_excludes_unpersisted_turn_user_from_flush_baseline(tmp_path, monkeypatch):
    import copy
    from agent.conversation_compression import conversation_history_after_compression
    from agent.session_persistence import SessionPersistenceMixin
    from persistence.conversation.messages import ConversationRequest

    monkeypatch.setattr("agent.turn_context._preflight_request_tokens", lambda *args: 0)

    class _PersistAgent(SessionPersistenceMixin):
        def __init__(self, store, engine):
            self.session_id = "s-preflight"
            self.persistence = store
            self._session_db = store
            self._session_db_created = True
            self._persist_disabled = False
            self.compression_enabled = True
            self.context_compressor = engine
            self._last_flushed_db_idx = 0
            self._flushed_db_message_ids = set()

        def _compress_context(self, *args, **kwargs):
            return compress_context(self, *args, **kwargs)

    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        store.sessions.create(NewSession(session_id="s-preflight", source="api_server"))
        u1 = store.messages.append("s-preflight", NewMessage.from_live({"role": "user", "content": "q1"}))
        a1 = store.messages.append("s-preflight", NewMessage.from_live({"role": "assistant", "content": "r1"}))
        u2 = store.messages.append("s-preflight", NewMessage.from_live({"role": "user", "content": "q2"}))
        a2 = store.messages.append("s-preflight", NewMessage.from_live({"role": "assistant", "content": "r2"}))

        prior_history = [
            m.as_openai_message()
            for m in store.messages.read_conversation(
                "s-preflight", ConversationRequest(repair_alternation=False, include_row_ids=True)
            )
        ]
        # Verify row_id-only durable rows (without _db_persisted) also count as persisted baseline
        del prior_history[2]["_db_persisted"]
        assert prior_history[2]["_row_id"] == u2

        def _engine_compress(msgs, **_kw):
            store.messages.archive_active_up_to("s-preflight", a1)
            return [copy.deepcopy(m) for m in msgs[2:]]

        engine = SimpleNamespace(
            manages_own_persistence=True,
            last_prompt_tokens=0,
            should_compress=Mock(return_value=True),
            compress=Mock(side_effect=_engine_compress),
        )
        agent = _PersistAgent(store, engine)
        new_user = {"role": "user", "content": "q3-new-turn"}
        messages = [*prior_history, new_user]
        agent._persist_user_message_idx = len(messages) - 1

        outcome = CompactionOutcome(messages, "sys", list(prior_history), len(messages) - 1)
        _preflight_compression(agent, outcome, "sys", "q3-new-turn", "task-3")

        assert outcome.compressed is True
        assert len(outcome.messages) == 3
        assert len(outcome.conversation_history) == 2
        assert [m["content"] for m in outcome.conversation_history] == ["q2", "r2"]
        assert outcome.current_turn_user_idx == 2

        # Turn-start persistence must write the new user message and assign a positive _row_id
        assert agent._persist_session(outcome.messages, outcome.conversation_history) is True
        persisted_new_user = outcome.messages[2]
        assert persisted_new_user.get("_db_persisted") is True
        assert isinstance(persisted_new_user.get("_row_id"), int) and persisted_new_user["_row_id"] > a2

        # Subsequent no-op compression pass must preserve the existing flush baseline
        engine.compress.side_effect = lambda msgs, **_kw: [copy.deepcopy(m) for m in msgs]
        unpersisted_follow = {"role": "user", "content": "q4-noop"}
        follow_msgs = [*outcome.messages, {"role": "assistant", "content": "r3", "_db_persisted": True, "_row_id": 99}, unpersisted_follow]
        prev_baseline = follow_msgs[:-1]
        returned, _ = agent._compress_context(follow_msgs, "sys")
        assert returned is follow_msgs
        assert conversation_history_after_compression(agent, returned, prev_baseline) is prev_baseline

        # Active rows in state.db remain in clean user->assistant->user alternation with zero duplicates
        active_rows = [
            m.as_openai_message()
            for m in store.messages.read_conversation(
                "s-preflight", ConversationRequest(repair_alternation=False, include_row_ids=True)
            )
        ]
        assert [(r["role"], r["content"], r["_row_id"]) for r in active_rows] == [
            ("user", "q2", u2),
            ("assistant", "r2", a2),
            ("user", "q3-new-turn", persisted_new_user["_row_id"]),
        ]


def test_managed_engine_preserves_cached_system_prompt_when_system_message_is_none(monkeypatch):
    monkeypatch.setattr("agent.turn_context._preflight_request_tokens", lambda *args: 0)
    messages = [dict(role="user", content="old"), dict(role="user", content="new")]
    engine = SimpleNamespace(
        manages_own_persistence=True,
        last_prompt_tokens=0,
        should_compress=Mock(return_value=True),
        compress=Mock(return_value=messages[1:]),
    )
    agent = SimpleNamespace(
        compression_enabled=True,
        context_compressor=engine,
        _cached_system_prompt="SOUL_CORE",
        _session_db=Mock(),
    )
    agent._compress_context = lambda *a, **kw: compress_context(agent, *a, **kw)

    # 1) _preflight_compression with system_message=None and kept != before preserves _cached_system_prompt
    outcome = CompactionOutcome(messages, "SOUL_CORE", None, 1)
    _preflight_compression(agent, outcome, None, "new", "task")
    assert outcome.compressed is True
    assert outcome.messages == messages[1:]
    assert outcome.active_system_prompt == "SOUL_CORE"

    # 2) commit_fence cancelled before commit with system_message=None also preserves _cached_system_prompt
    fence = CompressionCommitFence()
    assert fence.cancel_before_commit() is True
    engine.compress.reset_mock()
    returned_msgs, returned_sys = compress_context(agent, messages, None, commit_fence=fence)
    engine.compress.assert_not_called()
    assert returned_msgs is messages
    assert returned_sys == "SOUL_CORE"

    # 3) Fallback to _build_system_prompt when _cached_system_prompt is None and system_message is None
    fallback_agent = SimpleNamespace(
        compression_enabled=True,
        context_compressor=engine,
        _cached_system_prompt=None,
        _build_system_prompt=Mock(return_value="BUILT_SOUL_CORE"),
    )
    engine.compress.return_value = messages[1:]
    _, built_sys = compress_context(fallback_agent, messages, None)
    fallback_agent._build_system_prompt.assert_called_once_with(None)
    assert built_sys == "BUILT_SOUL_CORE"
