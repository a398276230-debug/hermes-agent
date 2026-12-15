from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.session_persistence import _db_flush_row, _db_flush_write
from agent.turn_api_request import build_api_request
from persistence.conversation.messages import ConversationRequest
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope


def test_turn_flush_and_opt_in_replay_share_ids(tmp_path):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        store.sessions.create(NewSession(session_id="s", source="cli"))
        live = [dict(role="user", content="hello"), dict(role="assistant", content="world")]
        agent = SimpleNamespace(persistence=store, _session_db=store, session_id="s")
        _db_flush_write(agent, [_db_flush_row(agent, m, False) for m in live], live, live)
        restored = [
            m.as_openai_message()
            for m in store.messages.read_conversation("s", ConversationRequest(include_row_ids=True))
        ]
        assert all(m["_db_persisted"] and m["_row_id"] > 0 for m in live)
        assert [m["_row_id"] for m in live] == [m["_row_id"] for m in restored]
        assert all("_row_id" not in m.as_openai_message() for m in store.messages.read_conversation("s"))


@pytest.mark.parametrize("key", ["messages", "input"])
def test_private_keys_removed_from_transport_copies_only(key, monkeypatch):
    agent = MagicMock(tools=[], _empty_content_retries=0, _is_user_initiated_turn=False)
    live = [dict(role="user", content=[{"type": "text", "text": "q"}], _row_id=7, _db_persisted=True)]
    agent._build_api_kwargs.return_value = {key: live}
    monkeypatch.setattr(
        "agent.conversation_loop._redecorate_prompt_cache_for_provider",
        lambda *a, **kw: (live, None, []),
    )
    result = build_api_request(
        agent,
        api_messages=live,
        _moa_prepared_request=None,
        tools_for_api=[],
        system_message="",
        messages=live,
        original_user_message="q",
        approx_tokens=1,
        total_chars=1,
        retry_count=0,
        api_call_count=1,
        api_request_id="r",
        api_start_time=0,
        effective_task_id="t",
        turn_id="u",
    )
    assert result.api_kwargs[key] == [dict(role="user", content=live[0]["content"])]
    assert live[0]["_row_id"] == 7 and live[0]["_db_persisted"]


def test_gateway_agent_history_preserves_durable_row_ids():
    from gateway.run import _build_gateway_agent_history

    transcript = [
        {"role": "user", "content": "turn 1", "_db_persisted": True, "_row_id": 1, "_absorbed_row_ids": [99]},
        {"role": "assistant", "content": "reply 1", "_db_persisted": True, "_row_id": 2},
        {"role": "session_meta", "content": "", "_db_persisted": True, "_row_id": 3},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "ctx_note", "arguments": "{}"}}],
            "_db_persisted": True,
            "_row_id": 4,
        },
        {"role": "tool", "tool_call_id": "c1", "tool_name": "ctx_note", "content": "ok", "_db_persisted": True, "_row_id": 5},
    ]
    agent_history, observed = _build_gateway_agent_history(transcript, inject_timestamps=False)
    assert observed is None
    assert [m.get("_row_id") for m in agent_history] == [1, 2, 4, 5]
    assert agent_history[0].get("_absorbed_row_ids") == [99]
    assert all(m.get("_db_persisted") is True for m in agent_history)

