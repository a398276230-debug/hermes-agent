"""Regression tests for Webapp cross-channel subagent progress, child watch mirroring, and ancillary projections."""
from __future__ import annotations

from types import SimpleNamespace
import weakref

import pytest

from agent.subagents.progress import _build_child_progress_callback
from agent.subagents.registry import _register_subagent, _unregister_subagent
from gateway.config import Platform
from gateway.run_turn_runner import TurnRunner


class _WeakNS(SimpleNamespace):
    pass


class _FakeStream:
    def __init__(self):
        import threading
        self.lock = threading.RLock()
        self.events = []

    def publish(self, session_id, payload, *, event_type, execution):
        self.events.append((session_id, event_type, payload))
        return len(self.events)


def _cross_channel_turn(platform, *, subscribers=0, child_sid=None, child_subscribers=0, show_reasoning_cfg=True):
    turn = object.__new__(TurnRunner)
    turn._ctx = SimpleNamespace(
        source=SimpleNamespace(platform=platform, chat_id='qq_group'),
        mute_notification_reply=False,
        scheduled_heartbeat=False,
        streaming_tts_consumer_holder=[None],
        stream_consumer_holder=[None],
        interim_assistant_messages_enabled=False,
        user_config={'display': {'show_reasoning': show_reasoning_cfg}},
        resolve_display_setting=lambda *a: None,
        _run_still_current=lambda: True,
        _voice_ack_guild=[None],
        _native_slack_task_cards=False,
        progress_mode='all',
        session_id='qq_sid',
        progress_queue=None,
        _live_status_adapter=None,
        _live_status_mode='off',
        log_queue=None,
        agent_holder=[None],
    )
    turn._runner = SimpleNamespace(config=None, _delivery_adapter_for=lambda source: None)
    parent_stream = _FakeStream()
    parent_live = SimpleNamespace(
        tool_progress_mode=None,
        show_reasoning=None,
        source=SimpleNamespace(platform=platform),
        route='agent:main:api_server:qq',
        detached=False,
        subscribers={object() for _ in range(subscribers)},
        event_stream=parent_stream,
    )
    sessions = {'qq_sid': parent_live}
    child_stream = None
    if child_sid:
        child_stream = _FakeStream()
        sessions[child_sid] = SimpleNamespace(
            tool_progress_mode=None,
            show_reasoning=None,
            source=None,
            route=f'history:{child_sid}',
            detached=False,
            subscribers={object() for _ in range(child_subscribers)},
            event_stream=child_stream,
        )
    authority = SimpleNamespace(profile_id='default', sessions=sessions, executing={})
    turn._approval_owner = (authority, 'qq_sid', 1)
    turn._publish_execution = lambda kind, payload: parent_stream.publish('qq_sid', payload, event_type=kind, execution={}) or True
    turn._publish_api_tool = lambda *a, **k: None
    turn._schedule = lambda coro, _msg: coro.close()
    return turn, parent_stream, child_stream


def test_cross_channel_subagent_progress_streams_only_when_viewer_subscribed_and_mirrors_child_watch():
    # 1. Unattended API_SERVER turn (no Webapp subscribers) publishes zero viewer frames.
    quiet_turn, quiet_stream, _ = _cross_channel_turn(Platform.API_SERVER, subscribers=0)
    quiet_parent = _WeakNS(
        session_id='qq_sid', _delegate_spinner=None, tool_progress_callback=quiet_turn.progress_callback
    )
    quiet_turn._ctx.agent_holder = [quiet_parent]
    quiet_child = SimpleNamespace(_delegate_parent_ref=weakref.ref(quiet_parent), session_id='child_quiet')
    _register_subagent({'subagent_id': 'sa-quiet', 'agent': quiet_child, 'owner_agent_session_id': 'qq_sid'})
    try:
        relay = _build_child_progress_callback(
            0, 'quiet bg goal', quiet_parent, subagent_id='sa-quiet', session_ref={'session_id': 'child_quiet'}
        )
        relay('subagent.start')
        relay('reasoning.available', '_thinking', 'quiet thought')
        relay('tool.started', 'read_file', 'a.py', {})
        relay('subagent.complete', status='completed', summary='done')
    finally:
        _unregister_subagent('sa-quiet')
    assert quiet_stream.events == []

    # 2. Subscribed Webapp viewer + mounted history: child watch window receives live subagent.* AND child mirror deltas.
    watched_turn, parent_stream, child_stream = _cross_channel_turn(
        Platform.API_SERVER, subscribers=1, child_sid='child_live_1', child_subscribers=1, show_reasoning_cfg=True
    )
    watched_parent = _WeakNS(
        session_id='qq_sid', _delegate_spinner=None, tool_progress_callback=watched_turn.progress_callback
    )
    watched_turn._ctx.agent_holder = [watched_parent]
    watched_child = SimpleNamespace(_delegate_parent_ref=weakref.ref(watched_parent), session_id='child_live_1')
    _register_subagent({'subagent_id': 'sa-live-1', 'agent': watched_child, 'owner_agent_session_id': 'qq_sid'})
    try:
        relay = _build_child_progress_callback(
            0, 'inspect qq subagent', watched_parent, subagent_id='sa-live-1', session_ref={'session_id': 'child_live_1'}
        )
        relay('subagent.start')
        relay('reasoning.available', '_thinking', 'checking logs')
        relay('tool.started', 'terminal', 'pytest -q', {})
        relay('subagent.complete', status='completed', summary='all green')
    finally:
        _unregister_subagent('sa-live-1')

    parent_types = [evt for _sid, evt, _payload in parent_stream.events]
    assert parent_types == ['subagent.start', 'subagent.thinking', 'subagent.tool', 'subagent.complete']
    thinking_payload = next(p for _sid, evt, p in parent_stream.events if evt == 'subagent.thinking')
    assert thinking_payload['text'] == 'checking logs'

    child_types = [evt for _sid, evt, _payload in child_stream.events]
    assert child_types == [
        'message.start',
        'message.delta',
        'reasoning.delta',
        'tool.start',
        'tool.complete',
        'message.complete',
    ]


@pytest.mark.asyncio
async def test_session_ancillary_compressed_non_local_history_mount_and_evicted_parent_tail_control(tmp_path):
    from gateway import session_ancillary
    from gateway.session_ancillary import _require_current_route, physical_target

    transcript = tmp_path / 'bg_child.log'
    transcript.write_text('background progress line 1', encoding='utf-8')

    db_marker = SimpleNamespace(db_path=str(tmp_path / 'state.db'))

    class _EvictedParent:
        pass

    evicted_parent = _EvictedParent()
    evicted_parent.session_id = 'qq_root'
    evicted_parent._session_db = db_marker

    steered, stopped = [], []
    bg_child = SimpleNamespace(
        _delegate_parent_ref=weakref.ref(evicted_parent),
        _session_db=db_marker,
        _live_transcript_path=str(transcript),
        steer=lambda text: steered.append(text) or True,
        hard_interrupt=lambda msg=None: stopped.append(msg) or True,
    )
    other_parent = _EvictedParent()
    other_parent.session_id = 'other_conv'
    other_parent._session_db = db_marker
    foreign_child = SimpleNamespace(
        _delegate_parent_ref=weakref.ref(other_parent),
        _session_db=db_marker,
        _live_transcript_path=str(transcript),
        steer=lambda text: True,
        hard_interrupt=lambda msg=None: True,
    )

    stream = _FakeStream()
    history_live = SimpleNamespace(
        route='history:qq_root',
        detached=False,
        source=None,
        event_stream=stream,
    )
    compressed_live = SimpleNamespace(
        route='agent:main:api_server:qq',
        detached=False,
        source=SimpleNamespace(platform=Platform.API_SERVER),
        event_stream=stream,
    )

    import threading
    session_store = SimpleNamespace(
        _lock=threading.RLock(),
        _entries={'agent:main:api_server:qq': SimpleNamespace(session_id='qq_tip')},
    )

    persistence = SimpleNamespace(
        db_path=db_marker.db_path,
        get_compression_lineage=lambda sid: ['qq_root', 'qq_tip'] if sid in ('qq_root', 'qq_tip') else [sid],
    )

    authority = SimpleNamespace(
        profile_id='default',
        persistence=persistence,
        sessions={'qq_root': compressed_live, 'qq_hist': history_live},
        runner=SimpleNamespace(session_store=session_store, config=None),
        agent=lambda ref: None,  # parent evicted from cache
        physical_target=lambda ref: 'qq_tip' if ref.session_id == 'qq_root' else ref.session_id,
        authorize=lambda actor, ref, cap: None,
    )

    ref_compressed = SimpleNamespace(profile_id='default', session_id='qq_root')
    ref_hist = SimpleNamespace(profile_id='default', session_id='qq_hist')

    assert physical_target(authority, ref_compressed) == 'qq_tip'
    _require_current_route(authority, ref_compressed)
    _require_current_route(authority, ref_hist)

    _register_subagent({'subagent_id': 'sa-bg-1', 'agent': bg_child, 'owner_agent_session_id': 'qq_root', 'accepting_steer': True})
    _register_subagent({'subagent_id': 'sa-foreign', 'agent': foreign_child, 'owner_agent_session_id': 'other_conv'})
    try:
        conn = SimpleNamespace(
            authority=authority,
            actor=SimpleNamespace(capabilities={'session:read', 'session:control'}),
        )
        tail = await session_ancillary.read(
            conn, ref_compressed, {'session_id': 'qq_root', 'subagent_id': 'sa-bg-1'}, kind='tail'
        )
        assert tail == {
            'subagent_id': 'sa-bg-1',
            'available': True,
            'text': 'background progress line 1',
            'truncated': False,
        }
        foreign_tail = await session_ancillary.read(
            conn, ref_compressed, {'session_id': 'qq_root', 'subagent_id': 'sa-foreign'}, kind='tail'
        )
        assert foreign_tail['available'] is False

        steer_res = await session_ancillary.subagent_control(
            conn, ref_compressed, {'session_id': 'qq_root', 'subagent_id': 'sa-bg-1', 'text': 'focus on logs'}, steer=True
        )
        assert steer_res['status'] == 'queued'
        assert steered == ['focus on logs']

        foreign_stop = await session_ancillary.subagent_control(
            conn, ref_compressed, {'session_id': 'qq_root', 'subagent_id': 'sa-foreign'}, steer=False
        )
        assert foreign_stop == {'found': False, 'subagent_id': 'sa-foreign'}

        stop_res = await session_ancillary.subagent_control(
            conn, ref_compressed, {'session_id': 'qq_root', 'subagent_id': 'sa-bg-1'}, steer=False
        )
        assert stop_res == {'found': True, 'subagent_id': 'sa-bg-1'}
        assert len(stopped) == 1
    finally:
        _unregister_subagent('sa-bg-1')
        _unregister_subagent('sa-foreign')
