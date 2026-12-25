"""Adopt an operator's prompt refresh request on a continuing session's next turn.

A continuing session replays its stored system prompt verbatim so the provider prefix cache stays
warm, which also means SOUL.md, skills and project-context edits never reach it before ``/new``.
``hermes sessions refresh-prompts`` records a refresh epoch in the profile's state.db. At the start
of the session's next turn this module compares that epoch with the one stamped when the session's
prompt was built (``model_config``) and, when the prompt is older, rebuilds it once through the
normal builder: history, session id and the tools[] pin are kept, ``on_session_start`` does not
fire, and the new bytes plus the epoch are persisted so every later turn restores them verbatim.
One prefix-cache break per request.

No request recorded means the stored prompt is reused exactly as before: the only extra work is
one ``state_meta`` point read. Nothing watches files and nothing changes mid-turn.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# model_config key: the refresh epoch the session's stored prompt already satisfies.
SESSION_EPOCH_KEY = "prompt_refresh_epoch"


def requested_epoch(agent: Any) -> int:
    """Newest refresh epoch recorded for the agent's session; 0 without a request (or a store that
    keeps none, such as a managed worker's facade)."""
    from agent.agent_init_session import agent_interface

    store = agent_interface(agent)
    reader = (store.sessions.prompt_refresh_epoch if store is not None
              else getattr(getattr(agent, "_session_db", None), "prompt_refresh_epoch", None))
    session_id = getattr(agent, "session_id", None)
    if reader is None or not session_id:
        return 0
    try:
        epoch = reader(session_id)
    except Exception:
        logger.warning("Prompt refresh epoch read failed (session=%s); reusing the stored prompt.",
                       session_id, exc_info=True)
        return 0
    return epoch if isinstance(epoch, int) else 0


def _applied_epoch(session_row: Any) -> int:
    from persistence.conversation.sessions import parse_model_config

    value = parse_model_config((session_row or {}).get("model_config")).get(SESSION_EPOCH_KEY)
    return value if isinstance(value, int) else 0


def stored_prompt_refresh_epoch(agent: Any, session_row: Any) -> int:
    """The epoch to rebuild the stored prompt at, or 0 when the stored prompt is current."""
    epoch = requested_epoch(agent)
    if epoch and _applied_epoch(session_row) < epoch:
        return epoch
    agent._prompt_refresh_epoch = epoch
    return 0


def stamp_prompt_epoch(agent: Any, epoch: int) -> None:
    """Record that the agent's freshly built prompt satisfies ``epoch`` (read BEFORE the build, so a
    request that lands mid-build still fires on the next turn)."""
    agent._prompt_refresh_epoch = epoch
    if epoch:
        _persist_epoch(agent, epoch)


def _persist_epoch(agent: Any, epoch: int) -> bool:
    from agent.agent_init_session import agent_interface

    db = getattr(agent, "_session_db", None)
    if not db:
        return True
    store = agent_interface(agent)
    try:
        (store.sessions.patch_model_config if store is not None
         else db.patch_session_model_config)(agent.session_id, {SESSION_EPOCH_KEY: epoch})
    except Exception:
        logger.warning("Could not record the prompt refresh epoch (session=%s); the refresh re-fires "
                       "next turn.", agent.session_id, exc_info=True)
        return False
    return True


def rebuild_for_refresh(agent: Any, system_message: Any, conversation_history: Any, epoch: int) -> None:
    """Rebuild the session's prompt from current sources and persist it with ``epoch``."""
    from agent.agent_init_session import agent_interface
    from agent.prompt_builder import clear_skills_system_prompt_cache
    from agent.surface_switch import stage_surface_switch_note
    from hermes_cli.observability.shared_metrics_efficiency import record_cache_break

    logger.info("Operator requested a system prompt refresh (epoch %d) for session %s; rebuilding it "
                "from current SOUL.md, skills and context files (one-time prefix-cache break).",
                epoch, agent.session_id)
    # Same boundary compaction uses: memory reloads from disk, plugin sections re-render.
    agent._invalidate_system_prompt()
    agent._auto_load_skills_resolved = False  # pinned skills (skills.auto_load) re-read too
    # As in the Bot Chat capability refresh: build the index from disk, not a cached render.
    clear_skills_system_prompt_cache(clear_snapshot=True)
    agent._cached_system_prompt = agent._build_system_prompt(system_message)
    record_cache_break(agent, "system_prompt_rebuild")
    stage_surface_switch_note(agent, agent._cached_system_prompt, conversation_history)
    db = getattr(agent, "_session_db", None)
    if db:
        store = agent_interface(agent)
        try:
            (store.sessions if store is not None else db).update_system_prompt(agent.session_id,
                                                                               agent._cached_system_prompt)
        except Exception:
            logger.warning("Could not persist the refreshed system prompt (session=%s); the refresh "
                           "re-fires next turn.", agent.session_id, exc_info=True)
            return
    if _persist_epoch(agent, epoch):
        agent._prompt_refresh_epoch = epoch


def refresh_warm_prompt(agent: Any, system_message: Any, conversation_history: Any) -> None:
    """An agent kept warm across turns (gateway agent cache, TUI/Desktop) adopts a refresh request
    recorded after its prompt was set. Agents whose prompt did not come from the restore/build path
    (seeded maintenance agents, forks) carry no epoch and are left alone."""
    seen = getattr(agent, "_prompt_refresh_epoch", None)
    if agent._cached_system_prompt is None or not isinstance(seen, int) or not conversation_history:
        return
    epoch = requested_epoch(agent)
    if epoch > seen:
        rebuild_for_refresh(agent, system_message, conversation_history, epoch)


REFRESH_PROMPTS_USAGE = (
    "Usage: /refresh-prompts [all | --session <id>]\n"
    "  /refresh-prompts                 Rebuild stored system prompt for the current session on next turn\n"
    "  /refresh-prompts all             Rebuild stored system prompts for every session in this profile (admin/owner)\n"
    "  /refresh-prompts --session <id>  Rebuild stored system prompt for a specific session (admin/owner)"
)


def parse_refresh_prompts_args(raw_args: str) -> tuple[str, str | None]:
    """Parse ``/refresh-prompts`` arguments into ``(mode, target)`` where mode is one of
    ``'current'``, ``'all'``, ``'target'``, or ``'help'``."""
    import shlex

    text = (raw_args or "").strip()
    if not text:
        return "current", None
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise ValueError(f"Invalid arguments ({exc}).\n{REFRESH_PROMPTS_USAGE}") from exc
    if not tokens:
        return "current", None
    first = tokens[0].lower()
    if first in {"help", "--help", "-h", "?"}:
        return "help", None
    if len(tokens) == 1 and first in {"here", "current", "session", "--here", "--current"}:
        return "current", None
    if len(tokens) == 1 and first in {"all", "--all"}:
        return "all", None
    if first in {"--session", "-s"}:
        if len(tokens) != 2 or not tokens[1].strip() or tokens[1].startswith("-"):
            raise ValueError(f"{tokens[0]} requires a session ID.\n{REFRESH_PROMPTS_USAGE}")
        return "target", tokens[1].strip()
    if first.startswith("--session="):
        val = tokens[0].split("=", 1)[1].strip()
        if len(tokens) != 1 or not val:
            raise ValueError(f"--session requires a single session ID.\n{REFRESH_PROMPTS_USAGE}")
        return "target", val
    raise ValueError(f"Unrecognized arguments: {text!r}.\n{REFRESH_PROMPTS_USAGE}")


def notify_context_engine_prompt_refresh(
    session_id: str | None,
    *,
    resident_agent: Any = None,
    config: dict[str, Any] | None = None,
    session_db: Any = None,
    persistence: Any = None,
    conversation_id: str | None = None,
    platform: str | None = None,
    session_exists: bool = False,
) -> tuple[bool, str | None]:
    """Best-effort, uncoupled notification to an active ContextEngine supporting ``request_flush()``.

    Engines with a hot frozen-prompt cache (such as PiMC's 300s ``frozen_system`` TTL) share
    per-session flush flags across clones in the same process. Calling ``request_flush()`` ensures
    even a shortened ``SOUL.md`` takes effect on the very next turn without waiting out the TTL.
    Returns ``(flushed, engine_name)``.
    """
    import inspect
    from contextlib import suppress

    live_engine = getattr(resident_agent, "context_compressor", None) if resident_agent is not None else None
    flush_fn = getattr(live_engine, "request_flush", None) if live_engine is not None else None
    if callable(flush_fn):
        with suppress(Exception):
            flush_fn()
            return True, getattr(live_engine, "name", None)

    selected = None
    try:
        from agent.agent_init import _select_context_engine
        if config is None:
            from hermes_cli.config import load_config
            config = load_config()
        selected = _select_context_engine(config)
    except Exception:
        logger.debug("Context engine probe skipped during prompt refresh", exc_info=True)
        return False, None

    if selected is None:
        return False, None
    engine_name = getattr(selected, "name", None)
    if not session_id or not session_exists or not callable(getattr(selected, "request_flush", None)):
        return False, engine_name

    try:
        from hermes_constants import get_hermes_home

        row = None
        conv_id = conversation_id
        if persistence is not None:
            with suppress(Exception):
                row = persistence.sessions.get(session_id)
                conv_id = conv_id or getattr(row, "session_key", None)
        start = getattr(selected, "on_session_start", None)
        if callable(start):
            params = inspect.signature(start).parameters
            var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            extra: dict[str, Any] = {}
            with suppress(Exception):
                from gateway.session_tui_reads import engine_command_model
                extra.update(engine_command_model(config or {}, params, var_kw, row=row))
            if session_db is not None and ("session_db" in params or var_kw):
                extra["session_db"] = session_db
            if persistence is not None and ("persistence" in params or var_kw):
                extra["persistence"] = persistence
            if "defer_replay" in params:
                extra["defer_replay"] = True
            start(
                session_id,
                hermes_home=str(get_hermes_home()),
                platform=platform or "gateway",
                conversation_id=conv_id,
                **extra,
            )
        selected.request_flush()
        return True, engine_name
    except Exception:
        logger.debug("Context engine request_flush failed for session %s", session_id, exc_info=True)
        return False, engine_name


def execute_prompt_refresh(
    persistence: Any,
    *,
    mode: str = "current",
    current_session_id: str | None = None,
    target_session_id: str | None = None,
    resident_agent: Any = None,
    config: dict[str, Any] | None = None,
    session_db: Any = None,
    conversation_id: str | None = None,
    platform: str | None = None,
) -> dict[str, Any]:
    """Record a system-prompt refresh epoch in ``persistence`` and coordinate with any active
    context engine hot cache. Returns structured metadata + human-readable ``message``."""
    if mode == "help":
        return {"ok": True, "mode": "help", "message": REFRESH_PROMPTS_USAGE}

    if persistence is None:
        return {
            "ok": False,
            "error_code": "session_db_unavailable",
            "message": "Session database is unavailable; cannot record a prompt refresh epoch.",
        }

    resolved_sid: str | None = None
    row = None
    if mode == "all":
        count = persistence.sessions.count_with_stored_prompt()
    elif mode == "target":
        resolved = persistence.sessions.resolve_id(target_session_id or "")
        if not resolved:
            return {
                "ok": False,
                "error_code": "session_not_found",
                "message": f"No session matches {target_session_id!r}.",
            }
        resolved_sid = persistence.lineage.tip(resolved) or resolved
        row = persistence.sessions.get(resolved_sid)
        count = 1 if row is not None and row.system_prompt else 0
    else:
        sid = (current_session_id or "").strip()
        if not sid:
            return {
                "ok": False,
                "error_code": "no_active_session",
                "message": (
                    "No active session yet — the first turn will build its system prompt fresh from "
                    "current SOUL.md, skills, and context files (or pass `/refresh-prompts all`)."
                ),
            }
        resolved_sid = persistence.lineage.tip(sid) or sid
        row = persistence.sessions.get(resolved_sid)
        count = 1 if row is not None and row.system_prompt else 0

    epoch = persistence.sessions.request_prompt_refresh(resolved_sid)
    flushed, engine_name = notify_context_engine_prompt_refresh(
        resolved_sid,
        resident_agent=resident_agent if (mode == "current" or (
            resident_agent is not None and getattr(resident_agent, "session_id", None) == resolved_sid
        )) else None,
        config=config,
        session_db=session_db,
        persistence=persistence,
        conversation_id=conversation_id,
        platform=platform,
        session_exists=(row is not None),
    )

    if mode == "all":
        lines = [
            f"Requested a system prompt refresh for every session in this profile "
            f"(epoch {epoch}; {count} session(s) with a stored prompt).",
            "Each session will rebuild its prompt from current SOUL.md, skills, and context files on "
            "its next turn (history and session IDs are kept).",
        ]
        if engine_name:
            lines.append(
                f"Note: context engine '{engine_name}' is active — for any other session that served a "
                "turn within its hot-cache TTL (e.g. 300s), run `/ctx-flush` (or single-session "
                "`/refresh-prompts`) in that session for immediate effect, or wait for its cache TTL."
            )
    else:
        status_note = (
            f"{count} stored prompt queued for rebuild"
            if row is not None
            else "session not persisted yet; first turn will build fresh"
        )
        lines = [
            f"Requested a system prompt refresh for session `{resolved_sid}` (epoch {epoch}; {status_note}).",
            "The next turn will rebuild its system prompt from current SOUL.md, skills, and context files "
            "(conversation history is kept).",
        ]
        if flushed:
            label = f" ({engine_name})" if engine_name else ""
            lines.append(f"Context-engine hot cache{label}: flush queued for immediate effect on next turn.")
        elif engine_name and row is not None:
            lines.append(
                f"Note: if context engine '{engine_name}' holds a warm frozen-prompt cache (e.g. 300s TTL), "
                "run `/ctx-flush` or wait for TTL expiry."
            )

    return {
        "ok": True,
        "mode": mode,
        "epoch": epoch,
        "session_id": resolved_sid,
        "stored_prompts": count,
        "engine_flushed": flushed,
        "engine_name": engine_name,
        "message": "\n".join(lines),
    }

