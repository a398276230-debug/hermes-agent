"""Exercise the turn result through the real loop, compressor dispatch, and persistence store."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.context_compressor import _DB_PERSISTED_MARKER, stamp_db_persisted_markers
from persistence.conversation.messages import ConversationRequest, NewMessage, TranscriptRead, TranscriptView
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from run_agent import AIAgent


@pytest.fixture
def turn_session(tmp_path):
    sid = "turn-compressed-flag"
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        store.sessions.create(NewSession(session_id=sid, source="cron", model="test/model"))
        for i in range(6):
            store.messages.append(sid, NewMessage.from_live({"role": "user", "content": f"question {i}"}))
            store.messages.append(
                sid, NewMessage.from_live({"role": "assistant", "content": f"answer {i}: " + "details " * 80})
            )

        with (
            patch("tools.schemas.get_tool_definitions", return_value=[]),
            patch("tools.schemas.check_toolset_requirements", return_value={}),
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
                persistence=store,
                session_db=store,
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
        yield agent, store, sid


def _run_turn(agent, store, prompt):
    history = [
        m.as_openai_message()
        for m in store.messages.read_conversation(agent.session_id, ConversationRequest(include_row_ids=True))
    ]
    stamp_db_persisted_markers(history)
    result = agent.run_conversation(prompt, conversation_history=history)
    assert result["completed"] is True
    assert result["messages"][result["current_turn_user_idx"]]["content"] == prompt
    return result


def test_engine_owned_archive_then_hot_skip_and_equal_copy(turn_session, monkeypatch):
    agent, store, sid = turn_session
    agent._cached_system_prompt = "Test system prompt."
    agent.ephemeral_system_prompt = "Ephemeral bridge context."
    compressor = agent.context_compressor
    pending = "archive"
    passes = []

    def engine_compress(messages, **_kwargs):
        nonlocal pending
        passes.append(pending)
        pending, action = None, pending
        if action == "archive":
            assert store.messages.archive_active_up_to(sid, messages[1]["_row_id"]) == 2
            return messages[2:]
        copied = deepcopy(messages)
        for row in copied:
            row.pop(_DB_PERSISTED_MARKER, None)
        return copied

    monkeypatch.setattr(compressor, "manages_own_persistence", True, raising=False)
    monkeypatch.setattr(compressor, "should_compress", lambda *_: pending is not None)
    monkeypatch.setattr(compressor, "compress", engine_compress)

    cold = _run_turn(agent, store, "Cold turn")
    assert cold["_compressed"] is True
    assert cold["session_id"] == sid
    assert cold["messages"][0]["content"] == "question 1"
    rows = store.messages.read_transcript(sid, TranscriptRead(view=TranscriptView.ALL))
    assert [(row.as_wire_row()["active"], row.as_wire_row()["compacted"]) for row in rows[:2]] == [(0, 1), (0, 1)]
    assert store.messages.read_conversation(sid)[0].content == "question 1"

    hot = _run_turn(agent, store, "Hot turn")
    assert hot["_compressed"] is False
    assert passes == ["archive"]

    pending = "equal copy"
    no_change = _run_turn(agent, store, "Maintenance without a rewrite")
    assert no_change["_compressed"] is False
    assert passes == ["archive", "equal copy"]
    assert not agent._last_compaction_in_place
    assert sum(not row.as_wire_row()["active"] for row in store.messages.read_transcript(sid, TranscriptRead(view=TranscriptView.ALL))) == 2

    calls = agent.client.chat.completions.create.call_args_list
    assert len(calls) == 3
    for call in calls:
        wire_messages = call.kwargs["messages"]
        assert wire_messages[0]["role"] == "system"
        assert "Test system prompt." in wire_messages[0]["content"]
        assert "Ephemeral bridge context." in wire_messages[0]["content"]


@pytest.mark.parametrize("mode", ["in-place", "rotation", "micro"])
def test_native_rewrite_is_reported_on_the_turn_result(turn_session, monkeypatch, mode):
    agent, store, sid = turn_session
    compressor = agent.context_compressor
    if mode == "micro":
        agent.compression_enabled = False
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

    result = _run_turn(agent, store, "Keep going")
    assert result["_compressed"] is True
    assert not any(str(row.get("content", "")).startswith("answer 0:") for row in result["messages"])
    if mode == "rotation":
        assert result["session_id"] != sid
        assert store.sessions.get(sid).end_reason == "compression"
    else:
        assert result["session_id"] == sid
        assert any(
            not row.as_wire_row()["active"] for row in store.messages.read_transcript(sid, TranscriptRead(view=TranscriptView.ALL))
        )
