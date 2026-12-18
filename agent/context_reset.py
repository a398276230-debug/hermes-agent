"""Explicit, capability-gated conversation reset shared by CLI, gateway and API."""
from __future__ import annotations

import inspect
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

from agent.context_engine import invoke_context_engine_reset
from hermes_constants import get_hermes_home


def reset_engine(agent: Any = None):
    engine = getattr(agent, "context_compressor", None)
    if engine is None:
        from agent.agent_init import _select_context_engine
        from hermes_cli.config import load_config_readonly
        engine = _select_context_engine(load_config_readonly())
    if getattr(engine, "supports_in_place_reset", False) is True:
        return engine
    return None


def _store_interface(db: Any):
    if db is None:
        return None
    if hasattr(db, "coordination") and hasattr(db, "messages"):
        return db
    inner = getattr(db, "_store", None)
    if inner is not None and hasattr(inner, "coordination") and hasattr(inner, "messages"):
        return inner
    return None


def _try_acquire_turn_lease(db: Any, store: Any, sid: str, holder: str) -> bool:
    if store is not None:
        return bool(store.coordination.try_acquire_turn_lease(session_id=sid, holder=holder))
    fn = getattr(db, "try_acquire_session_turn_lease", None)
    return bool(fn(sid, holder)) if callable(fn) else False


def _release_turn_lease(db: Any, store: Any, sid: str, holder: str) -> None:
    if store is not None:
        store.coordination.release_turn_lease(session_id=sid, holder=holder)
    elif callable(fn := getattr(db, "release_session_turn_lease", None)):
        fn(sid, holder)


def _try_acquire_compression_lock(db: Any, store: Any, sid: str, holder: str) -> bool:
    if store is not None:
        return bool(store.coordination.try_acquire_compression_lock(session_id=sid, holder=holder))
    fn = getattr(db, "try_acquire_compression_lock", None)
    return bool(fn(sid, holder)) if callable(fn) else False


def _release_compression_lock(db: Any, store: Any, sid: str, holder: str) -> None:
    if store is not None:
        store.coordination.release_compression_lock(session_id=sid, holder=holder)
    elif callable(fn := getattr(db, "release_compression_lock", None)):
        fn(sid, holder)


@contextmanager
def session_maintenance(db: Any, sid: str, operation: str):
    """Serialize short in-place history edits against turns and independent compressors."""
    store = _store_interface(db)
    holder = operation + "-" + uuid4().hex
    if db is None or not _try_acquire_turn_lease(db, store, sid, holder):
        raise BlockingIOError("Session unavailable or busy")
    try:
        if not _try_acquire_compression_lock(db, store, sid, holder):
            raise BlockingIOError("Session is compacting")
        try:
            yield store
        finally:
            _release_compression_lock(db, store, sid, holder)
    finally:
        _release_turn_lease(db, store, sid, holder)


def reset_in_place(engine: Any, db: Any, sid: str, args: str, *, agent: Any = None, conversation_id: Any = None) -> str:
    mode = ((args or "").strip().lower() or "fold").removeprefix("--")
    if mode not in ("fold", "hard"):
        raise ValueError("Expected fold or hard")
    with session_maintenance(db, sid, "reset") as store:
        start = engine.on_session_start
        params = inspect.signature(start).parameters
        var_kw = any(p.kind == p.VAR_KEYWORD for p in params.values())
        extra: dict[str, Any] = {}
        if "session_db" in params or var_kw:
            extra["session_db"] = db
        if store is not None and ("persistence" in params or var_kw):
            extra["persistence"] = store
        start(sid, hermes_home=str(get_hermes_home()), conversation_id=conversation_id, **extra)
        invoke_context_engine_reset(engine, sid, mode)
        if store is not None and hasattr(store, "sessions"):
            row = store.sessions.get(sid)
            if row is not None and not getattr(row, "hidden", False):
                if getattr(row, "archived", False):
                    store.sessions.set_archived(sid, False, notify=False)
                ts = getattr(row, "title_source", None)
                ts_val = getattr(ts, "value", ts)
                if getattr(row, "title", None) and ts_val != "user":
                    store.sessions.set_title(sid, None)
        if agent is not None:
            for field in ("messages", "_session_messages"):
                history = getattr(agent, field, None)
                if isinstance(history, list):
                    history[:] = [m for m in history if m.get("role") == "system"]
            agent._db_flush_scan_prefix = None
            agent._usage_anchor = agent._turn_base_usage_anchor = None
            agent._last_compaction_in_place = True
        return mode
