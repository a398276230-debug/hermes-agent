"""HTTP discovery and execution endpoints for Hermes native & plugin slash commands on ``api_server``.

Exposes:
- ``GET  /api/commands``         — authenticated dynamic catalog of built-in & plugin slash commands
- ``POST /api/commands/execute`` — authenticated execution of a slash command against an API session
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

try:
    from aiohttp import web
except ImportError:
    web = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_ROLE_RANK = {"member": 0, "admin": 1, "owner": 2}

# Messaging-transport-only commands that depend on platform-specific chat threads/voice/home channels.
_API_UNSUPPORTED_COMMANDS = frozenset({
    "start",
    "topic",
    "sethome",
    "mute",
    "voice",
    "branch",
    "resume",
})

# Commands that require an already-persisted transcript row in state.db (must not mint a random ID).
_REQUIRES_PERSISTED_SESSION = frozenset({
    "compress",
    "retry",
    "undo",
    "save",
    "title",
    "rollback",
    "diff",
})

_MEMBER_FLOOR_COMMANDS = frozenset({"help", "whoami", "version"})

_ADMIN_BASE_COMMANDS = frozenset({
    "status",
    "context",
    "usage",
    "insights",
    "agents",
    "bundles",
    "compress",
    "title",
    "refresh-prompts",
    "skills",
    "memory",
    "platforms",
    "ctx-status",
    "ctx-inspect",
    "ctx-flush",
})


def _first_word(arg: str) -> str:
    parts = (arg or "").strip().split(None, 1)
    return parts[0].lower() if parts else ""


def required_command_role(canonical: str, raw_args: str = "", *, source_kind: str = "builtin") -> str:
    """Return the minimum caller role (``'member'`` | ``'admin'`` | ``'owner'``) for ``canonical``."""
    if canonical in _MEMBER_FLOOR_COMMANDS:
        return "member"
    if canonical == "refresh-prompts":
        from agent.prompt_refresh import parse_refresh_prompts_args
        try:
            mode, _ = parse_refresh_prompts_args(raw_args)
        except ValueError:
            return "admin"
        return "admin" if mode in {"current", "help"} else "owner"
    if canonical == "skills":
        return "admin" if _first_word(raw_args) in {"", "list", "pending", "diff"} else "owner"
    if canonical == "memory":
        return "admin" if _first_word(raw_args) in {"", "status", "pending"} else "owner"
    if canonical == "platforms":
        return "admin" if _first_word(raw_args) in {"", "list"} else "owner"
    if canonical == "usage":
        return "admin" if not (raw_args or "").strip() else "owner"
    if canonical in _ADMIN_BASE_COMMANDS:
        return "admin"
    if source_kind in {"plugin", "context_engine"} and canonical in _ADMIN_BASE_COMMANDS:
        return "admin"
    return "owner"


def build_commands_catalog(*, supported_only: bool = False) -> list[dict[str, Any]]:
    """Build the machine-readable catalog of Hermes built-in and plugin slash commands."""
    from hermes_cli.commands_platforms import (
        _gateway_available_commands,
        _iter_plugin_command_entries,
        _sanitize_telegram_name,
    )
    from hermes_cli.plugins import get_plugin_command_handler

    items: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for cmd in _gateway_available_commands():
        api_supported = cmd.name not in _API_UNSUPPORTED_COMMANDS
        if supported_only and not api_supported:
            continue
        seen_names.add(cmd.name)
        items.append({
            "name": cmd.name,
            "telegram_name": _sanitize_telegram_name(cmd.name),
            "aliases": list(cmd.aliases),
            "telegram_aliases": [
                t_alias for a in cmd.aliases if (t_alias := _sanitize_telegram_name(a))
            ],
            "description": cmd.describe(),
            "category": cmd.category,
            "args_hint": cmd.args_hint,
            "subcommands": list(cmd.subcommands),
            "busy_policy": cmd.busy_policy,
            "source": "builtin",
            "permission": required_command_role(cmd.name, ""),
            "api_supported": api_supported,
        })

    for name, desc, args_hint in _iter_plugin_command_entries():
        norm = str(name or "").strip().lstrip("/").lower()
        if not norm or norm in seen_names:
            continue
        seen_names.add(norm)
        handler = get_plugin_command_handler(name)
        is_engine = isinstance(getattr(handler, "context_engine_name", None), str)
        source_kind = "context_engine" if is_engine else "plugin"
        items.append({
            "name": norm,
            "telegram_name": _sanitize_telegram_name(norm),
            "aliases": [],
            "telegram_aliases": [],
            "description": desc or f"Plugin command /{norm}",
            "category": "Context Engine" if is_engine else "Plugins",
            "args_hint": args_hint,
            "subcommands": [],
            "busy_policy": getattr(handler, "busy_policy", "reject") if handler else "reject",
            "source": source_kind,
            "permission": required_command_role(norm, "", source_kind=source_kind),
            "api_supported": True,
        })

    return items


def _parse_command_and_args(raw_command: Any, raw_args: Any) -> tuple[str, str]:
    if not isinstance(raw_command, str) or not raw_command.strip():
        raise ValueError("'command' must be a non-empty string")
    stripped = raw_command.strip()
    if stripped.startswith("/"):
        stripped = stripped[1:].strip()
    if not stripped:
        raise ValueError("'command' must include a command name")
    head, _, inline_args = stripped.partition(" ")
    cmd_word = head.split("@", 1)[0].strip().lower()
    if not cmd_word:
        raise ValueError("'command' must include a command name")
    extra_args = raw_args.strip() if isinstance(raw_args, str) else ""
    combined = " ".join(part for part in (inline_args.strip(), extra_args) if part)
    return cmd_word, combined


def _extract_actor_role(body: dict[str, Any]) -> str:
    actor = body.get("actor")
    if actor is None:
        return "owner"
    if not isinstance(actor, dict):
        return "member"
    role = str(actor.get("role") or "").strip().lower()
    return role if role in _ROLE_RANK else "member"


def _actor_headers_from_request_and_body(adapter, request: "web.Request", body: dict[str, Any]) -> Optional[dict[str, str]]:
    from gateway.api_actor import collect_actor_headers, valid_actor_headers

    merged: dict[str, str] = dict(adapter._extract_verified_actor_headers(request) or {})
    actor = body.get("actor")
    if isinstance(actor, dict):
        mapping = {
            "x-hermes-platform": actor.get("platform"),
            "x-hermes-chat-type": actor.get("chat_type"),
            "x-hermes-chat-id": actor.get("chat_id"),
            "x-hermes-sender-id": actor.get("user_id"),
            "x-hermes-sender-name": actor.get("user_name"),
        }
        for hdr, val in mapping.items():
            if isinstance(val, str) and val.strip():
                merged.setdefault(hdr, val.strip())
    session_key = body.get("session_key")
    if isinstance(session_key, str) and session_key.strip():
        merged.setdefault("x-hermes-session-key", session_key.strip())
    if not merged:
        return collect_actor_headers(request.headers)
    return merged if valid_actor_headers(merged) else adapter._extract_verified_actor_headers(request)


def _dispatch_context_engine_command(
    adapter,
    *,
    cmd_handler: Any,
    cmd_args: str,
    session_id: Optional[str],
    gateway_session_key: Optional[str],
    store: Any,
    db: Any,
) -> str:
    from hermes_cli.plugins import invoke_engine_command

    if not session_id:
        return "Context-engine command requires an active session_id."

    tip_sid = session_id
    history: list[dict[str, Any]] = []
    row = None
    if store is not None:
        with suppress(Exception):
            tip_sid = store.lineage.tip(session_id) or session_id
            row = store.sessions.get(tip_sid)
            if row is not None:
                history = list(store.messages.as_conversation(tip_sid) or [])

    target_agent, _ = adapter._resident_session_agent(tip_sid)
    if target_agent is None:
        from agent.agent_init import _select_context_engine
        from gateway.run import _load_gateway_config
        from gateway.session_tui_reads import engine_command_model
        from hermes_constants import get_hermes_home

        config = _load_gateway_config()
        engine = _select_context_engine(config)
        if engine is not None:
            conv_id = gateway_session_key or getattr(row, "session_key", None)
            start = engine.on_session_start
            params = inspect.signature(start).parameters
            var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            extra = engine_command_model(config, params, var_kw, row=row)
            if db is not None and ("session_db" in params or var_kw):
                extra["session_db"] = db
            if store is not None and ("persistence" in params or var_kw):
                extra["persistence"] = store
            if "defer_replay" in params:
                extra["defer_replay"] = True
            start(
                tip_sid,
                hermes_home=str(get_hermes_home()),
                platform="api_server",
                conversation_id=conv_id,
                **extra,
            )
            target_agent = SimpleNamespace(session_id=tip_sid, context_compressor=engine)

    out = invoke_engine_command(cmd_handler, cmd_args, target_agent, tip_sid, history=history)
    return "" if out is None else str(out)


def _ensure_runner_route_for_existing_api_session(runner: Any, store: Any, session_id: str) -> tuple[Any, str, str]:
    """Ensure ``runner.session_store`` maps the API ``SessionSource`` route to ``tip_sid`` when a
    persisted session row already exists, without creating any stray session rows."""
    from gateway.config import Platform
    from gateway.session import SessionEntry, SessionSource
    from gateway.session_authorities import active_authority
    from gateway.session_lifecycle import _now

    authority = active_authority(runner)
    tip_sid = store.lineage.tip(session_id) or session_id
    logical_sid = authority.logical_owner(tip_sid) if authority is not None else session_id

    if authority is not None:
        from gateway.session_api import _pin_api_identity, _served_profile, restore_api_session
        with suppress(Exception):
            if store.bindings.api_binding(logical_sid) is not None:
                ref = restore_api_session(authority, logical_sid)
                live = authority.sessions.get(ref.session_id)
                if live is not None:
                    return live.source, live.route, tip_sid
        source = SessionSource(
            platform=Platform.API_SERVER,
            chat_id=logical_sid,
            user_id="api",
            chat_type="dm",
            profile=_served_profile(authority),
        )
        transport_profile = _pin_api_identity(runner, source)
    else:
        source = SessionSource(
            platform=Platform.API_SERVER,
            chat_id=logical_sid,
            user_id="api",
            chat_type="dm",
        )
        transport_profile = None

    route = runner.session_store._generate_session_key(source)
    now = _now()
    entry = SessionEntry(
        route,
        tip_sid,
        now,
        now,
        origin=source,
        platform=Platform.API_SERVER,
        transport_profile=transport_profile,
    )
    runner.session_store._ensure_loaded()
    with runner.session_store._lock:
        if runner.session_store._entries.get(route) is None:
            runner.session_store._entries[route] = entry
    return source, route, tip_sid


async def handle_list_commands(adapter, request: "web.Request") -> "web.Response":
    """GET /api/commands — dynamic slash command catalog for external bridges/clients."""
    auth_err = adapter._check_auth(request)
    if auth_err:
        return auth_err
    from gateway.platforms.api_server import _api_request_profile, _coerce_request_bool, _error_response

    supported_only = _coerce_request_bool(request.query.get("supported_only"), default=False)
    request_profile = _api_request_profile.get()
    try:
        def _build():
            with adapter._profile_scope(request_profile):
                return build_commands_catalog(supported_only=supported_only)

        commands = await asyncio.to_thread(_build)
    except Exception:
        logger.exception("GET /api/commands failed")
        return _error_response("Failed to enumerate slash commands", 500, err_type="server_error")
    return web.json_response({
        "object": "list",
        "ok": True,
        "count": len(commands),
        "commands": commands,
    })


async def handle_execute_command(adapter, request: "web.Request") -> "web.Response":
    """POST /api/commands/execute — execute a Hermes built-in or plugin slash command."""
    auth_err = adapter._check_auth(request)
    if auth_err:
        return auth_err
    from gateway.api_actor import direct_api_actor_scope
    from gateway.config import Platform
    from gateway.platforms.api_server import _api_request_profile, _error_response
    from gateway.platforms.base import MessageEvent
    from gateway.session import SessionSource
    from hermes_cli.commands import resolve_command, retired_command_notice
    from hermes_cli.plugins import get_plugin_command_handler, registered_plugin_command

    body, err = await adapter._read_json_body(request)
    if err:
        return err
    if not isinstance(body, dict):
        return _error_response("Request body must be a JSON object", 400, code="invalid_request")

    try:
        cmd_word, cmd_args = _parse_command_and_args(body.get("command"), body.get("args"))
    except ValueError as exc:
        return _error_response(str(exc), 400, code="invalid_command")

    raw_sid = body.get("session_id")
    if not isinstance(raw_sid, str) or not raw_sid.strip():
        raw_sid = request.headers.get("X-Hermes-Session-Id", "")
    session_id = raw_sid.strip() or None
    if session_id and len(session_id) > adapter._MAX_SESSION_HEADER_LEN:
        return _error_response("session_id exceeds maximum length", 400, code="invalid_session_id")

    raw_skey = body.get("session_key")
    if not isinstance(raw_skey, str) or not raw_skey.strip():
        raw_skey = request.headers.get("X-Hermes-Session-Key", "")
    gateway_session_key = raw_skey.strip() or None

    actor_role = _extract_actor_role(body)
    actor_headers = _actor_headers_from_request_and_body(adapter, request, body)
    request_profile = _api_request_profile.get()

    if (retired := retired_command_notice(cmd_word)) is not None:
        return web.json_response({
            "ok": True,
            "type": "exec",
            "command": cmd_word,
            "reply": retired,
        })

    cmd_def = resolve_command(cmd_word)
    reg_plugin = None
    plugin_handler = None
    if cmd_def is None:
        def _lookup_plugin():
            with adapter._profile_scope(request_profile):
                reg = registered_plugin_command(cmd_word)
                handler = (
                    get_plugin_command_handler(reg)
                    if reg
                    else get_plugin_command_handler(cmd_word.replace("_", "-"))
                )
                return (reg or cmd_word.replace("_", "-")), handler

        reg_plugin, plugin_handler = await asyncio.to_thread(_lookup_plugin)
        if plugin_handler is None:
            return _error_response(
                f"Unknown slash command: /{cmd_word}",
                404,
                code="unknown_command",
            )

    canonical = cmd_def.name if cmd_def is not None else str(reg_plugin)
    if cmd_def is not None and (cmd_def.cli_only or canonical in _API_UNSUPPORTED_COMMANDS):
        return _error_response(
            f"Command /{canonical} is not supported over api_server.",
            409,
            code="command_not_supported_on_api_server",
        )

    is_engine = plugin_handler is not None and isinstance(
        getattr(plugin_handler, "context_engine_name", None), str
    )
    source_kind = "builtin" if cmd_def is not None else ("context_engine" if is_engine else "plugin")
    required_role = required_command_role(canonical, cmd_args, source_kind=source_kind)
    if _ROLE_RANK.get(actor_role, 0) < _ROLE_RANK[required_role]:
        return _error_response(
            f"Permission denied: /{canonical} requires '{required_role}' role (caller has '{actor_role}').",
            403,
            err_type="permission_error",
            code="command_forbidden",
        )

    db = await adapter._ensure_store_async()
    store = adapter._store_beside(db) if db is not None else None

    # 1. Native /refresh-prompts — runs directly against persistence + resident/context-engine flush
    if canonical == "refresh-prompts":
        from agent.prompt_refresh import execute_prompt_refresh, parse_refresh_prompts_args

        try:
            mode, target = parse_refresh_prompts_args(cmd_args)
        except ValueError as exc:
            return web.json_response({
                "ok": True,
                "type": "exec",
                "command": canonical,
                "reply": str(exc),
            })
        if mode != "help" and store is None:
            return adapter._session_db_unavailable()

        def _run_refresh():
            with adapter._profile_scope(request_profile):
                from gateway.run import _load_gateway_config
                resident, _ = adapter._resident_session_agent(session_id) if session_id else (None, ())
                cfg = _load_gateway_config() if mode != "help" else None
                return execute_prompt_refresh(
                    store,
                    mode=mode,
                    current_session_id=session_id,
                    target_session_id=target,
                    resident_agent=resident,
                    config=cfg,
                    session_db=db,
                    conversation_id=gateway_session_key,
                    platform="api_server",
                )

        res = await asyncio.to_thread(_run_refresh)
        if not res.get("ok") and res.get("error_code") == "session_not_found":
            return _error_response(res["message"], 404, code="session_not_found")
        return web.json_response({
            "ok": True,
            "type": "exec",
            "command": canonical,
            "reply": res["message"],
            "data": {k: v for k, v in res.items() if k != "message"},
        })

    # 2. Context-engine plugin commands (/ctx-flush, /ctx-status, /ctx-dream, ...)
    if is_engine and plugin_handler is not None:
        with direct_api_actor_scope(actor_headers):
            try:
                out_text = await asyncio.to_thread(
                    lambda: _with_profile(
                        adapter,
                        request_profile,
                        lambda: _dispatch_context_engine_command(
                            adapter,
                            cmd_handler=plugin_handler,
                            cmd_args=cmd_args,
                            session_id=session_id,
                            gateway_session_key=gateway_session_key,
                            store=store,
                            db=db,
                        ),
                    )
                )
            except PermissionError as exc:
                if exc.errno is not None:
                    raise
                out_text = json.dumps({"error": "project authority unavailable"})
        return web.json_response({
            "ok": True,
            "type": "exec",
            "command": canonical,
            "reply": out_text,
        })

    runner = getattr(adapter, "gateway_runner", None) or request.app.get("gateway_runner")

    # 3. General plugin commands (non-context-engine)
    if plugin_handler is not None:
        if runner is None:
            return _error_response("Gateway runner unavailable for plugin command", 503, code="runner_unavailable")
        source = SessionSource(
            platform=Platform.API_SERVER,
            chat_id=session_id or "api",
            user_id="api",
            chat_type="dm",
        )
        entry = SimpleNamespace(session_id=session_id) if session_id else None
        typed = f"/{canonical}" + (f" {cmd_args}" if cmd_args else "")
        event = MessageEvent(text=typed, source=source)
        with adapter._profile_scope(request_profile), direct_api_actor_scope(actor_headers):
            reply = await runner._hm_run_plugin_handler(plugin_handler, event, source, entry, args=cmd_args)
        return web.json_response({
            "ok": True,
            "type": "exec",
            "command": canonical,
            "reply": str(getattr(reply, "text", reply) or ""),
        })

    # 4. Shared registry pure executors when running standalone without GatewayRunner
    if runner is None:
        from hermes_cli.slash_exec import CommandContext, resolve_executor, run_execute

        if cmd_def is not None and resolve_executor(cmd_def) is not None:
            def _run_pure():
                with adapter._profile_scope(request_profile):
                    reply = run_execute(cmd_def, CommandContext(surface="gateway", args=cmd_args))
                    return reply.text if reply is not None else ""

            text = await asyncio.to_thread(_run_pure)
            return web.json_response({
                "ok": True,
                "type": "exec",
                "command": canonical,
                "reply": text,
            })
        return _error_response(
            f"Gateway runner is not attached; /{canonical} cannot execute in standalone adapter mode.",
            503,
            code="runner_unavailable",
        )

    # 5. Guard commands that require an existing persisted transcript row
    session_row = None
    if session_id and store is not None:
        with suppress(Exception):
            tip_check = store.lineage.tip(session_id) or session_id
            session_row = await store.aio.sessions.get(tip_check)

    if session_row is None and canonical in _REQUIRES_PERSISTED_SESSION:
        return web.json_response({
            "ok": True,
            "type": "exec",
            "command": canonical,
            "reply": f"Session `{session_id or 'none'}` has no stored transcript yet — send a chat message first.",
        })

    if session_row is None and canonical in {"status", "context"}:
        model_label = getattr(adapter, "_model_name", None) or "default"
        return web.json_response({
            "ok": True,
            "type": "exec",
            "command": canonical,
            "reply": (
                f"Session: `{session_id or 'none'}` (not started yet — 0 messages)\n"
                f"Model: `{model_label}`"
            ),
        })

    # 6. Dispatch via GatewayRunner's real handler table
    from gateway.session_command_sink import capture

    if session_row is not None and session_id and store is not None:
        source, route, _ = await asyncio.to_thread(
            _ensure_runner_route_for_existing_api_session, runner, store, session_id
        )
    else:
        source = SessionSource(
            platform=Platform.API_SERVER,
            chat_id=session_id or "api",
            user_id="api",
            chat_type="dm",
        )
        route = runner._session_key_for_source(source)

    typed = f"/{canonical}" + (f" {cmd_args}" if cmd_args else "")
    event = MessageEvent(text=typed, source=source)

    prompt_directive: Optional[str] = None
    with adapter._profile_scope(request_profile), direct_api_actor_scope(actor_headers), capture() as sink:
        prompt_fn = getattr(runner, f"_hm_cmd_{canonical.replace('-', '_')}", None)
        if callable(prompt_fn):
            handled, output = await prompt_fn(event, source, route)
            if not handled:
                prompt_directive = event.text
        else:
            table = runner._command_handler_table((canonical,))
            output = await table[canonical](event)

    prompt_directive = prompt_directive if prompt_directive is not None else sink.prompt
    text_out = "\n".join(
        filter(None, [*sink.notices, str(getattr(output, "text", output) or "")])
    )
    if prompt_directive:
        return web.json_response({
            "ok": True,
            "type": "send",
            "command": canonical,
            "prompt": prompt_directive,
            "reply": text_out,
        })
    return web.json_response({
        "ok": True,
        "type": "exec",
        "command": canonical,
        "reply": text_out,
    })


def _with_profile(adapter, request_profile: Optional[str], fn):
    with adapter._profile_scope(request_profile):
        return fn()


def _http_routes(adapter) -> list[tuple[str, str, Any]]:
    async def _list_route(request: "web.Request") -> "web.Response":
        return await handle_list_commands(adapter, request)

    async def _exec_route(request: "web.Request") -> "web.Response":
        return await handle_execute_command(adapter, request)

    return [
        ("GET", "/api/commands", _list_route),
        ("POST", "/api/commands/execute", _exec_route),
    ]
