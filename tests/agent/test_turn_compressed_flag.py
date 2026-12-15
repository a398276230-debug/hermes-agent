"""Exercise the turn result through the real loop, compressor dispatch, and SessionDB."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.context_compressor import _DB_PERSISTED_MARKER, stamp_db_persisted_markers
from hermes_state import SessionDB
from run_agent import AIAgent


@pytest.fixture
def turn_session(tmp_path):
    sid = "turn-compressed-flag"
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session(sid, "cron", model="test/model")
    for i in range(6):
        db.append_message(sid, "user", f"question {i}")
        db.append_message(sid, "assistant", f"answer {i}: " + "details " * 80)

    try:
        with (
            patch("model_tools.get_tool_definitions", return_value=[]),
            patch("model_tools.check_toolset_requirements", return_value={}),
            patch("agent.process_bootstrap.OpenAI"),
        ):
            agent = AIAgent(
                base_url="https://openrouter.ai/api/v1",
                api_key="test-key",
                model="test/model",
                platform="cron",
                quiet_mode=True,
                skip_context_files=True,
                skip_memory=True,
                skip_background_review=True,
                session_db=db,
                session_id=sid,
            )
        agent.client = MagicMock()
        msg = SimpleNamespace(content="Done.", tool_calls=None, reasoning_content=None, reasoning=None)
        agent.client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason="stop")],
            usage=None,
            model=agent.model,
        )
        agent._disable_streaming = True
        agent._cached_system_prompt = "Test system prompt."
        agent._compression_feasibility_checked = True
        agent.compression_enabled = True
        agent.compression_idle_compact_after_seconds = 0
        compressor = agent.context_compressor
        compressor.context_length = 128_000
        compressor.protect_first_n = 1
        compressor.protect_last_n = 2
        compressor._micro_compact_enabled = False
        yield agent, db, sid
    finally:
        db.close()


def _run_turn(agent, db, prompt):
    history = db.get_messages_as_conversation(agent.session_id, include_row_ids=True)
    stamp_db_persisted_markers(history)
    result = agent.run_conversation(prompt, conversation_history=history)
    assert result["completed"] is True
    assert result["messages"][result["current_turn_user_idx"]]["content"] == prompt
    return result


def test_engine_owned_archive_then_hot_skip_and_equal_copy(turn_session, monkeypatch):
    agent, db, sid = turn_session
    compressor = agent.context_compressor
    pending = "archive"
    passes = []

    def engine_compress(messages, **_kwargs):
        nonlocal pending
        passes.append(pending)
        pending, action = None, pending
        if action == "archive":
            # Stand in for the out-of-tree engine, not the host dispatch or persistence.
            assert db.archive_active_up_to(sid, messages[1]["_row_id"]) == 2
            return messages[2:]
        # Cold maintenance can return fresh rows without changing the transcript.
        copied = deepcopy(messages)
        for row in copied:
            row.pop(_DB_PERSISTED_MARKER, None)
        return copied

    monkeypatch.setattr(compressor, "manages_own_persistence", True, raising=False)
    monkeypatch.setattr(compressor, "should_compress", lambda *_: pending is not None)
    monkeypatch.setattr(compressor, "compress", engine_compress)

    cold = _run_turn(agent, db, "Cold turn")
    assert cold["_compressed"] is True
    assert cold["session_id"] == sid
    assert cold["messages"][0]["content"] == "question 1"
    rows = db.get_messages(sid, include_inactive=True)
    assert [(row["active"], row["compacted"]) for row in rows[:2]] == [(0, 1), (0, 1)]
    assert db.get_messages_as_conversation(sid)[0]["content"] == "question 1"

    hot = _run_turn(agent, db, "Hot turn")
    assert hot["_compressed"] is False
    assert passes == ["archive"]  # no attempt during the hot turn

    pending = "equal copy"
    no_change = _run_turn(agent, db, "Maintenance without a rewrite")
    assert no_change["_compressed"] is False
    assert passes == ["archive", "equal copy"]
    assert not agent._last_compaction_in_place  # the API Server fallback must also stay false
    assert sum(not row["active"] for row in db.get_messages(sid, include_inactive=True)) == 2


@pytest.mark.parametrize("mode", ["in-place", "rotation", "micro"])
def test_native_rewrite_is_reported_on_the_turn_result(turn_session, monkeypatch, mode):
    agent, db, sid = turn_session
    compressor = agent.context_compressor
    if mode == "micro":
        agent.compression_enabled = False  # only the post-turn path
        compressor._micro_compact_enabled = True
        compressor._micro_compact_every_n_turns = 1
        compressor.tail_token_budget = 64
        monkeypatch.setattr(compressor, "_micro_summarize_one", lambda _text: "Rolling summary")
    else:
        agent.compression_in_place = mode == "in-place"
        compressor.note_usage_less_response()
        pending = True

        def keep_tail(messages, **_kwargs):
            nonlocal pending
            pending = False
            return deepcopy(messages[-3:])

        monkeypatch.setattr(compressor, "should_compress", lambda *_: pending)
        monkeypatch.setattr(compressor, "compress", keep_tail)

    result = _run_turn(agent, db, "Keep going")
    assert result["_compressed"] is True
    assert not any(str(row.get("content", "")).startswith("answer 0:") for row in result["messages"])
    if mode == "rotation":
        assert result["session_id"] != sid
        assert db.get_session(sid)["end_reason"] == "compression"
    else:
        assert result["session_id"] == sid
        assert any(not row["active"] for row in db.get_messages(sid, include_inactive=True))
