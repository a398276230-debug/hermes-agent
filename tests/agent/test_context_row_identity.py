from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent.session_persistence import _db_flush_write
from agent.turn_api_request import build_api_request
from hermes_state import SessionDB


def test_turn_flush_and_opt_in_replay_share_ids(tmp_path):
    db = SessionDB(db_path=tmp_path / 'state.db')
    try:
        db.create_session('s', 'cli')
        live = [dict(role='user', content='hello'), dict(role='assistant', content='world')]
        _db_flush_write(SimpleNamespace(_session_db=db, session_id='s'), [dict(m) for m in live], live, live)
        restored = db.get_messages_as_conversation('s', include_row_ids=True)
        assert all(m['_db_persisted'] and m['_row_id'] > 0 for m in live)
        assert [m['_row_id'] for m in live] == [m['_row_id'] for m in restored]
        assert all('_row_id' not in m for m in db.get_messages_as_conversation('s'))
    finally:
        db.close()


@pytest.mark.parametrize('key', ['messages', 'input'])
def test_private_keys_removed_from_transport_copies_only(key, monkeypatch):
    agent = MagicMock(tools=[], _empty_content_retries=0, _is_user_initiated_turn=False)
    live = [dict(role='user', content=[{'type': 'text', 'text': 'q'}], _row_id=7, _db_persisted=True)]
    agent._build_api_kwargs.return_value = {key: live}
    monkeypatch.setattr('agent.conversation_loop._redecorate_prompt_cache_for_provider', lambda *a, **kw: (live, None, []))
    result = build_api_request(agent, api_messages=live, _moa_prepared_request=None, tools_for_api=[],
        system_message='', messages=live, original_user_message='q', approx_tokens=1, total_chars=1,
        retry_count=0, api_call_count=1, api_request_id='r', api_start_time=0, effective_task_id='t', turn_id='u')
    assert result.api_kwargs[key] == [dict(role='user', content=live[0]['content'])]
    assert live[0]['_row_id'] == 7 and live[0]['_db_persisted']
