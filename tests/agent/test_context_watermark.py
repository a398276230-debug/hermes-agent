from types import SimpleNamespace
from unittest.mock import Mock

from agent.conversation_compression import compress_context
from agent.turn_context_compaction import CompactionOutcome, _preflight_compression
from hermes_state import SessionDB


def test_session_watermark_is_scoped_and_idempotent(tmp_path):
    db = SessionDB(db_path=tmp_path / 'state.db')
    try:
        db.create_session('s', 'cli')
        user = db.append_message('s', 'user', ' old ')
        tool = db.append_message('s', 'tool', 'big', api_content='wire')
        tail = db.append_message('s', 'user', 'new')
        assert db.get_active_archive_boundary('s', tool) == ([user, tool], 'user')
        assert db.archive_active_up_to('s', tool, [(tool, 'stub'), (user, 'bad')]) == 2
        assert db.archive_active_up_to('s', tool) == 0
        assert db.get_active_archive_boundary('s', tail) == ([tail], None)
        assert db.get_message_by_row_id('s', user)['content'] == ' old '
        assert db.get_message_by_row_id('other', tool) is None
        stub = db.get_message_by_row_id('s', tool)
        assert stub['content'] == 'stub' and 'api_content' not in stub
    finally:
        db.close()


def test_zero_usage_engine_owns_persistence(monkeypatch):
    monkeypatch.setattr('agent.turn_context._preflight_request_tokens', lambda *args: 0)
    messages = [dict(role='user', content='old'), dict(role='user', content='new')]
    engine = SimpleNamespace(manages_own_persistence=True, last_prompt_tokens=0,
                             should_compress=Mock(return_value=True), compress=Mock(return_value=messages[1:]))
    agent = SimpleNamespace(compression_enabled=True, context_compressor=engine, _session_db=Mock())
    agent._compress_context = lambda *a, **kw: compress_context(agent, *a, **kw)
    outcome = CompactionOutcome(messages, 'sys', None, 1)
    _preflight_compression(agent, outcome, 'sys', 'new', 'task')
    engine.should_compress.assert_called_once_with(0)
    engine.compress.assert_called_once()
    assert outcome.compressed and outcome.messages == messages[1:] and outcome.current_turn_user_idx == 0
    assert agent._last_compaction_in_place
    agent._session_db.archive_and_compact.assert_not_called()
