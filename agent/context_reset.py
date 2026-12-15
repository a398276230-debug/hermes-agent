"""Explicit, capability-gated conversation reset shared by CLI, gateway and API."""
from uuid import uuid4

from agent.context_engine import invoke_context_engine_reset
from hermes_constants import get_hermes_home


def reset_engine(agent=None):
    engine = getattr(agent, 'context_compressor', None)
    if engine is None:
        from agent.agent_init import _select_context_engine
        from hermes_cli.config import load_config_readonly
        engine = _select_context_engine(load_config_readonly())
    if getattr(engine, 'supports_in_place_reset', False) is True:
        return engine


def reset_in_place(engine, db, sid, args, *, agent=None, conversation_id=None):
    mode = (args.strip().lower() or 'fold').removeprefix('--')
    if mode not in ('fold', 'hard'):
        raise ValueError('Expected fold or hard')
    holder = 'reset-' + uuid4().hex
    if db is None or not db.try_acquire_session_turn_lease(sid, holder):
        raise BlockingIOError('Session unavailable or busy')
    try:
        if not db.try_acquire_compression_lock(sid, holder):
            raise BlockingIOError('Session is compacting')
        try:
            engine.on_session_start(sid, session_db=db, hermes_home=str(get_hermes_home()),
                                    conversation_id=conversation_id)
            invoke_context_engine_reset(engine, sid, mode)
            if agent is not None:
                for field in ('messages', '_session_messages'):
                    history = getattr(agent, field, None)
                    if isinstance(history, list):
                        history[:] = [m for m in history if m.get('role') == 'system']
                agent._db_flush_scan_prefix = None
                agent._usage_anchor = agent._turn_base_usage_anchor = None
                agent._last_compaction_in_place = True
            return mode
        finally:
            db.release_compression_lock(sid, holder)
    finally:
        db.release_session_turn_lease(sid, holder)
