"""Turn events a local viewer (the classic CLI, TUI, Desktop) reads from the canonical stream.

The classic CLI rendered every agent callback in process: the tool-generating line, the
kawaii thinking text, reasoning, MoA references, hearts, and every status line the agent printed
through ``_print_fn``. On the session authority the agent runs in the gateway, so each of those
callbacks is projected as an execution event (generation-fenced through
``TurnRunner._publish_execution``) and only for a local viewer's turn: a messaging route never
installs them, so its agent behaves exactly as before.

The cached agent is shared across turns. ``wire`` installs the sinks for one turn and returns the
previous values; ``restore`` puts them back when the turn's ``run_conversation`` returns.
"""
from __future__ import annotations

import logging
import threading
import time

from gateway import local_desktop_ui

logger = logging.getLogger(__name__)

# Attributes ``wire`` may overwrite on the cached agent for one local-viewer turn.
_TURN_ATTRS = ("tool_gen_callback", "_print_fn", "thinking_callback", "reaction_callback", "reasoning_callback",
               *local_desktop_ui.CALLBACK_ATTRS)
# Private key in ``wire``'s return value: the desktop window bridge registration ``restore`` releases.
_DESKTOP_UI_TOKEN = "__desktop_ui_token__"
# MoA facade progress (agent/moa_loop._RELAY_EVENTS) -> the payload tui_gateway/tool_progress emits.
_MOA_KEYS = {"moa.reference": {"moa_index": "index", "moa_count": "count"},
             "moa.progress": {"moa_refs_done": "refs_done", "moa_refs_total": "refs_total"},
             "moa.phase": {"moa_phase": "phase", "moa_refs_done": "refs_done", "moa_refs_total": "refs_total"},
             "moa.aggregating": {}}


def wire(turn, agent) -> dict:
    """Install this turn's local-viewer sinks on ``agent``; returns what ``restore`` needs."""
    previous = {name: getattr(agent, name, None) for name in _TURN_ATTRS}
    publish = turn._publish_execution
    agent.tool_gen_callback = lambda name: publish("tool.generating", {"name": str(name or "")})

    def print_fn(*args, **kwargs):
        publish("agent.print", {"text": str(kwargs.get("sep", " ")).join(str(a) for a in args)})
    agent._print_fn = print_fn
    # Kawaii spinner text ("" clears it) and hearts; neither changes what the provider is sent.
    agent.thinking_callback = lambda text: publish("thinking.delta", {"text": str(text or "")})
    agent.reaction_callback = lambda kind: publish("reaction", {"kind": str(kind or "")})
    owner = getattr(turn, "_approval_owner", None)
    if owner is not None:
        from gateway.session_usage import seed_compression_count
        seed_compression_count(owner[0].sessions.get(owner[1]), agent)
    if show_reasoning(turn) or _config_default_launch():
        # A reasoning sink makes the agent ask the provider for reasoning; each delta re-checks the
        # session's display so /reasoning show|hide applies mid-turn.
        agent.reasoning_callback = lambda text: (
            publish("reasoning.delta", {"text": str(text or "")}) if show_reasoning(turn) else None)
    # The desktop window bridges (preview/terminal/window reads, preview actions, desktop_ui events).
    previous[_DESKTOP_UI_TOKEN] = local_desktop_ui.wire(turn, agent)
    return previous


# Launch sources whose viewer never sets the session flag; main's TUI gateway defaulted it from config.
_CONFIG_DEFAULT_SOURCES = frozenset({"tui", "gui"})


def show_reasoning(turn) -> bool:
    """The session's ``show_reasoning`` display flag (``config.set``, ``/reasoning show|hide``); unset on an
    Ink or Desktop launch, its ``display.show_reasoning`` (default on), as main's TUI gateway resolved it.
    On non-local platform turns (API server, Telegram, ...) viewed in Webapp/Desktop, fall back to the
    turn's profile ``display.show_reasoning`` (default on)."""
    owner = getattr(turn, "_approval_owner", None)
    live = owner[0].sessions.get(owner[1]) if owner is not None else None
    flag = getattr(live, "show_reasoning", None)
    if flag is not None or live is None or owner is None:
        return flag is True
    from gateway.session_policy import active_policy
    policy = active_policy()
    if policy is not None:
        return launch_shows_reasoning(policy, owner[0])
    from gateway.config import Platform
    platform = getattr(getattr(live, "source", None), "platform", None)
    if platform is None:
        platform = getattr(getattr(getattr(turn, "_ctx", None), "source", None), "platform", None)
    if platform in (None, Platform.LOCAL):
        return False
    from gateway.display_config import local_display_config
    user_cfg = getattr(getattr(turn, "_ctx", None), "user_config", None) or {}
    return bool(local_display_config(user_cfg.get("display")).get("show_reasoning", True))


def _config_default_launch() -> bool:
    from gateway.session_policy import active_policy
    return getattr(active_policy(), "source", None) in _CONFIG_DEFAULT_SOURCES


def launch_shows_reasoning(policy, authority) -> bool:
    """An unset session flag: ``display.show_reasoning`` for an Ink or Desktop launch, else off."""
    if getattr(policy, "source", None) not in _CONFIG_DEFAULT_SOURCES:
        return False
    from gateway.display_config import local_display_config
    display = local_display_config(policy.config(authority, secrets=False).get("display"))
    return bool(display.get("show_reasoning", True))


def _is_active_session_subagent(turn, payload: dict, event_type: str = "") -> bool:
    subagent_id = payload.get("subagent_id")
    if not isinstance(subagent_id, str) or not subagent_id:
        return False
    import sys
    registry = sys.modules.get("agent.subagents.registry")
    holder = getattr(getattr(turn, "_ctx", None), "agent_holder", None)
    turn_agent = holder[0] if isinstance(holder, list) and holder else None
    if registry is None or turn_agent is None:
        return False
    parent_id = payload.get("parent_id")
    with registry._active_subagents_lock:
        record = registry._active_subagents.get(subagent_id)
        if record is None and event_type == "subagent.spawn_requested" and isinstance(parent_id, str):
            # A queued grandchild is announced before it registers; its spawning parent must be a registered descendant.
            record = registry._active_subagents.get(parent_id)
        return record is not None and registry._is_descendant_of(record.get("agent"), turn_agent)


def _publish_subagent(turn, event_type, payload) -> None:
    owner = getattr(turn, "_approval_owner", None)
    executing = getattr(owner[0], "executing", None) if owner is not None else None
    if owner is None or not isinstance(executing, dict):
        turn._publish_execution(event_type, payload)
        return
    authority, session_id, generation = owner
    stream = getattr(authority.sessions.get(session_id), "event_stream", None)
    lock = getattr(stream, "lock", None)
    import contextlib
    # The claim is stamped and cleared under this lock, so the in-turn/out-of-turn choice cannot race the turn's end.
    with lock if lock is not None else contextlib.nullcontext():
        if executing.get(session_id) == generation:
            turn._publish_execution(event_type, payload)
            return
    if stream is not None and _is_active_session_subagent(turn, payload, event_type):
        # A background delegate_task outlives the spawning turn's running claim; publish without borrowing a later turn's execution identity.
        stream.publish(session_id, payload, event_type=event_type, execution={})


_CHILD_MIRRORS: dict[tuple[str, str], dict] = {}
_CHILD_MIRRORS_LOCK = threading.Lock()
_CHILD_MIRROR_DELTAS = {
    "subagent.thinking": "reasoning.delta",
    "subagent.text": "message.delta",
    "subagent.start": "message.delta",
}


def _mirror_subagent_to_child_mount(
    turn, event_type: str, name: str | None, preview, kwargs: dict, *, show_reasoning_flag: bool,
) -> None:
    """Mirror live child activity onto a read-only ``history:`` watch window mounted for ``child_session_id``."""
    owner = getattr(turn, "_approval_owner", None)
    child_sid = str(kwargs.get("child_session_id") or "")
    if owner is None or not child_sid:
        return
    authority = owner[0]
    key = (str(getattr(authority, "profile_id", "")), child_sid)
    child_live = authority.sessions.get(child_sid)
    from gateway.session_history_mount import is_history_mount
    if child_live is None or not is_history_mount(child_live) or not getattr(child_live, "subscribers", None):
        with _CHILD_MIRRORS_LOCK:
            _CHILD_MIRRORS.pop(key, None)
        return
    executing = getattr(authority, "executing", None)
    in_turn = len(owner) >= 3 and (not isinstance(executing, dict) or executing.get(owner[1]) == owner[2])
    if not in_turn and not _is_active_session_subagent(turn, kwargs, event_type):
        return
    stream = getattr(child_live, "event_stream", None)
    if stream is None:
        return
    text = str(preview or "")
    with _CHILD_MIRRORS_LOCK:
        st = _CHILD_MIRRORS.setdefault(key, {"seq": 0, "open_tool": None, "started": False})
        if not st["started"]:
            st["started"] = True
            stream.publish(child_sid, {}, event_type="message.start", execution={})
        if event_type in _CHILD_MIRROR_DELTAS:
            if text:
                mapped = _CHILD_MIRROR_DELTAS[event_type]
                if mapped == "reasoning.delta" and (
                    not show_reasoning_flag or getattr(child_live, "show_reasoning", None) is False
                ):
                    return
                out_text = f"{text}\n" if event_type == "subagent.start" else text
                stream.publish(child_sid, {"text": out_text}, event_type=mapped, execution={})
            return
        if event_type not in ("subagent.tool", "subagent.complete"):
            return
        if st["open_tool"] is not None:
            open_tool = st["open_tool"]
            st["open_tool"] = None
            stream.publish(child_sid, open_tool, event_type="tool.complete", execution={})
        if event_type == "subagent.tool":
            st["seq"] += 1
            tool_name = str(name or "tool")
            tool_payload: dict = {
                "name": tool_name,
                "tool_id": f"submirror:{child_sid}:{st['seq']}",
                "args": {},
            }
            if text:
                tool_payload["preview"] = text
            st["open_tool"] = tool_payload
            stream.publish(child_sid, tool_payload, event_type="tool.start", execution={})
        else:
            summary = str(kwargs.get("summary") or text or "")
            terminal: dict = {"text": summary}
            if kwargs.get("status") == "completed":
                terminal["status"] = "complete"
            stream.publish(child_sid, terminal, event_type="message.complete", execution={})
            _CHILD_MIRRORS.pop(key, None)


def publish_progress(turn, event_type, name, preview, kwargs) -> None:
    """``subagent.*``, ``reasoning.available`` and the MoA facade events from the agent's progress callback; a classic CLI renders MoA references whatever its reasoning display (main's ``_on_tool_progress``), while other viewers get them only with reasoning shown."""
    if isinstance(event_type, str) and event_type.startswith("subagent."):
        reasoning_on = show_reasoning(turn)
        _mirror_subagent_to_child_mount(turn, event_type, name, preview, kwargs, show_reasoning_flag=reasoning_on)
        if event_type == "subagent.text":
            return
        from tui_gateway.tool_progress import _subagent_payload
        _publish_subagent(turn, event_type, _subagent_payload(
            event_type, name, preview, kwargs, show_reasoning=reasoning_on))
        return
    if event_type == "tool.progress":
        from tools.context import tool_progress_payload
        turn._publish_execution(event_type, tool_progress_payload(name, preview, kwargs))
        return
    if event_type != "reasoning.available" and event_type not in _MOA_KEYS:
        return
    from gateway.session_cli_turn import classic_cli_turn
    if not (show_reasoning(turn) or (event_type != "reasoning.available" and classic_cli_turn(turn))):
        return
    if event_type == "reasoning.available":
        payload = {"text": str(preview or "")}
    elif event_type == "moa.reference":
        payload = {"label": str(name or ""), "text": str(preview or "")}
    elif event_type in ("moa.aggregating", "moa.phase"):
        payload = {"aggregator": str(name or "")} if name or event_type == "moa.aggregating" else {}
    else:
        payload = {"label": str(name or "")}
    payload.update({out: kwargs[key] for key, out in _MOA_KEYS.get(event_type, {}).items()
                    if kwargs.get(key) is not None})
    if event_type == "moa.progress" and not {"refs_done", "refs_total"} <= set(payload):
        return
    if event_type == "moa.phase" and not payload.get("phase"):
        return
    turn._publish_execution(event_type, payload)


def restore(agent, previous: dict | None) -> None:
    if not previous:
        return
    token = previous.pop(_DESKTOP_UI_TOKEN, None)
    if token is not None:
        local_desktop_ui.release(token)
    for name, value in previous.items():
        setattr(agent, name, value)


def publish_control_if_changed(turn) -> None:
    """Agent thread, after each tool: a tool (a plugin adding goal criteria, parking the goal) can move
    automation state mid-turn, so viewers' cards repaint now instead of at turn end. Scheduled on the
    gateway loop, which takes the publish ticket in order with the slash commands' publishes; the snapshot
    (three state.db meta reads on the shared connection lock) is read in a worker thread, because one read
    per tool across every running session saturated the loop. Revision-gated: other tools publish nothing."""
    from gateway.session_control_actions import publish_async
    authority, canonical_id, _generation = turn._approval_owner

    async def republish():
        await publish_async(authority, canonical_id, only_if_changed=True)
    turn._schedule(republish(), "session.control.update after a tool")


def note_tool_start(turn, call_id, tool_name=None, args=None) -> None:
    """Monotonic start time of one call (``tool.complete.duration_s``) and, for a write-capable
    tool, the before-state of its local files: the agent fires the start callback BEFORE the tool
    writes, so the gateway owns the snapshot the classic CLI used to take in process."""
    key = str(call_id or "")
    turn.__dict__.setdefault("_local_tool_starts", {})[key] = time.monotonic()
    if tool_name is None:
        return
    try:
        from agent.display import capture_local_edit_snapshot
        snapshot = capture_local_edit_snapshot(tool_name, args if isinstance(args, dict) else {},
                                               task_id=turn._ctx.session_id)
    except Exception:  # health: allow BLE001 -- display-only preview; a failed snapshot only drops the diff
        logger.debug("Edit snapshot capture failed for %s", tool_name, exc_info=True)
        snapshot = None
    if snapshot is not None:
        turn.__dict__.setdefault("_local_edit_snapshots", {})[key] = snapshot


def complete_fields(turn, call_id, tool_name=None, args=None, result=None, *, is_error=False) -> dict:
    """``duration_s``, ``inline_diff`` (the rendered edit diff main's CLI printed after a write,
    ``None`` when there is none), ``image_path`` (the local image the call produced or looked at,
    which main's CLI draws inline; ``None`` when there is none or the call failed) and, for the todo tool, the full
    ``todos`` snapshot."""
    key = str(call_id or "")
    started = turn.__dict__.setdefault("_local_tool_starts", {}).pop(key, None)
    fields = {"duration_s": (time.monotonic() - started) if started is not None else None}
    if tool_name is None:
        return fields
    snapshot = turn.__dict__.setdefault("_local_edit_snapshots", {}).pop(key, None)
    rendered: list[str] = []
    try:
        from agent.display import render_edit_diff_with_delta
        render_edit_diff_with_delta(tool_name, result, function_args=args if isinstance(args, dict) else {},
                                    snapshot=snapshot, print_fn=rendered.append)
    except Exception:  # health: allow BLE001 -- display-only preview, as main's CLI _on_tool_complete
        logger.debug("Edit diff preview failed for %s", tool_name, exc_info=True)
        rendered = []
    fields["inline_diff"] = "\n".join(rendered) if rendered else None
    from agent.terminal_image import tool_image_path
    fields["image_path"] = tool_image_path(tool_name, args, result, is_error=is_error)
    todo = todo_state(tool_name, result)
    if todo is not None:
        fields.update(todo)
    return fields


def todo_state(tool_name, result) -> dict | None:
    """The client-safe ``{todos, revision}`` snapshot a todo tool's result carries, else None."""
    from tools.todo_tool import is_todo_tool_name
    if not is_todo_tool_name(tool_name):
        return None
    import json
    from tui_gateway.tool_progress import _normalize_todo_state
    try:
        return _normalize_todo_state(json.loads(result) if isinstance(result, str) else result)
    except (TypeError, ValueError):
        return None


def prompt_timeout_s(turn, kind) -> int | None:
    """``timeout_s`` of a local viewer's approval / clarify prompt: the window the gateway's own wait
    enforces (``approvals.timeout`` / the clarify timeout), so the classic CLI's modal shows the
    same countdown and gives up when the gateway does. ``None`` on a messaging turn (frame
    unchanged) and for an unlimited clarify wait."""
    from gateway.run_turn_progress import local_viewer_turn
    if not local_viewer_turn(turn):
        return None
    # Both readers fall back to their defaults themselves; they never raise.
    if kind == "approval":
        from approval.context import _get_approval_timeout
        seconds = int(_get_approval_timeout())
    else:
        from approval.clarify_gateway import get_clarify_timeout
        seconds = int(get_clarify_timeout())
    return seconds if seconds > 0 else None
