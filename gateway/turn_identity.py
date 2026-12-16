"""Turn metadata adapters. Only the registry can authorize private access."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import unquote

from .api_actor import CURRENT_TURN_ACTOR


@dataclass(frozen=True, slots=True)
class TurnActorMeta:
    session_id: str
    scope_key: str
    platform: str
    chat_type: str
    chat_id: str
    sender_id: str
    sender_name: str = ""
    sender_card: str = ""
    mentioned_ids: tuple[str, ...] = ()
    trusted_transport: bool = False
    is_owner_private: bool = False

    @property
    def sender_account(self) -> str:
        return f"{self.platform}:{self.sender_id}"


_PLATFORMS = {"tg", "qq", "discord", "slack"}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def _text(value):
    return str(value).strip() if value is not None else ""


def _platform(value):
    name = _text(getattr(value, "value", value)).lower()
    return "tg" if name == "telegram" else name


def _kind(platform, value):
    value = _text(getattr(value, "value", value)).lower()
    if value in {"dm", "private"}:
        return "private"
    if value in {"group", "thread", "topic", "channel"}:
        return "channel" if platform in {"discord", "slack"} else "group"
    return ""


def parse_scope(scope):
    """Return a validated canonical route, never arbitrary bank components."""
    if scope == "cli:local":
        return "cli", "cli", "local"
    if not isinstance(scope, str) or scope.count(":") != 2:
        return None
    platform, kind, target = scope.split(":")
    if platform not in _PLATFORMS or not kind or _kind(platform, kind) != kind:
        return None
    if platform == "tg" and kind == "group":
        target_id = target.removeprefix("-")
    else:
        target_id = target
    if not _ID.fullmatch(target_id):
        return None
    return platform, kind, target


def _mentions(values):
    if isinstance(values, str):
        values = values.split(",")
    return tuple(item for value in values or () if _ID.fullmatch(item := _text(value)))


def _anonymous(session_id):
    # Do not reuse a claimed identity or bank, even for non-privileged ingestion.
    return TurnActorMeta(session_id, _isolated_scope('api:anonymous', session_id), "api", "private",
                         "anonymous", "anonymous")


def _isolated_scope(prefix, session_id):
    return f"{prefix}:{sha256(session_id.encode()).hexdigest()}"


def from_gateway_source(session_id, source, mentioned_ids=()) -> TurnActorMeta:
    get = source.get if isinstance(source, Mapping) else lambda key: getattr(source, key, None)
    platform = _platform(get("platform"))
    chat_type = get("chat_type")
    chat = _text(get("chat_id"))
    user_id = _text(get("user_id"))
    sender_id = _text(get("sender_id"))
    if get("trusted_transport") is False or (user_id and sender_id and user_id != sender_id):
        return _anonymous(session_id)
    sender = user_id or sender_id
    # Passive Gateway events can carry just the route instead of a SessionSource.
    supplied = get("scope_key")
    if supplied is not None:
        route = parse_scope(supplied)
        if not route or route[0] == "cli":
            return _anonymous(session_id)
        platform = platform or route[0]
        chat_type = chat_type or route[1]
        chat = chat or route[2]
    kind = _kind(platform, chat_type)
    if kind == "private" and platform in {"qq", "tg"}:
        sender = sender or chat
        if chat and chat != sender:
            return _anonymous(session_id)
    # Discord and Slack DM channel IDs are distinct from user IDs.
    target = sender if kind == "private" else chat
    scope = f"{platform}:{kind}:{target}"
    if (not parse_scope(scope) or not _ID.fullmatch(sender)
            or (supplied is not None and scope != supplied)
            or (get("triggered_bot_reply") is False and kind == "private")):
        return _anonymous(session_id)
    return TurnActorMeta(session_id, scope, platform, kind, chat or target, sender,
                         _text(get("user_name") or get("sender_display_name") or get("sender_name")),
                         _text(get("sender_card") or get("user_card")),
                         _mentions(mentioned_ids or get("mentioned_ids")), True)


def from_api_headers(session_id, headers, auth_verified=False) -> TurnActorMeta:
    """auth_verified comes from server authentication, never from a header."""
    if auth_verified is not True:
        return _anonymous(session_id)
    h = {}
    for key, value in headers.items():
        key = key.lower()
        if not key.startswith("x-hermes-"):
            continue
        if key in h or not isinstance(value, str) or "\r" in value or "\n" in value:
            return _anonymous(session_id)
        h[key] = value.strip()
    key = h.get("x-hermes-session-key") or None
    if key is not None and ":" not in key:
        # Legacy bridge keys are qq_group_<gid> / qq_private_<uid>.
        key = key.replace("_", ":", 2)
    route = parse_scope(key)
    qq_route = route if route and route[0] == "qq" else None
    platform = _platform(h.get("x-hermes-platform", qq_route[0] if qq_route else ""))
    kind = _kind(platform, h.get("x-hermes-chat-type", qq_route[1] if qq_route else ""))
    sender = h.get("x-hermes-sender-id")
    if sender is None and qq_route:
        sender = qq_route[2] if qq_route[1] == "private" else "unknown"
    if platform not in _PLATFORMS or not kind or not _ID.fullmatch(sender or ""):
        return _anonymous(session_id)
    chat = h.get("x-hermes-chat-id", route[2] if route else sender if kind == "private" else "")
    scope = f"{platform}:{kind}:{chat}"
    if (not parse_scope(scope) or (key is not None and key != scope)
            or h.get("x-hermes-scope-key", scope) != scope
            or (kind == "private" and chat != sender)):
        return _anonymous(session_id)
    return TurnActorMeta(session_id, scope, platform, kind, chat, sender,
                         unquote(h.get("x-hermes-sender-name", "")),
                         unquote(h.get("x-hermes-sender-card", "")),
                         _mentions(h.get("x-hermes-mentioned-ids")), True)


def from_cli(session_id) -> TurnActorMeta:
    return TurnActorMeta(session_id, "cli:local", "cli", "cli", "local", "local",
                         trusted_transport=True)


def from_cron(session_id, target_scope_key) -> TurnActorMeta:
    route = parse_scope(target_scope_key)
    if not route:
        raise ValueError("invalid cron target")
    _, kind, target = route
    return TurnActorMeta(session_id, target_scope_key, "cron", kind, target, "system",
                         trusted_transport=True)


def resolve_ambient_turn_actor(
    session_id: str, *, platform: str = "", conversation_id: str = "",
) -> TurnActorMeta | None:
    """Resolve one turn from host-bound provenance. A conversation ID alone grants nothing."""
    if actor := CURRENT_TURN_ACTOR.get():
        return actor if actor.session_id == session_id else _anonymous(session_id)
    return resolve_host_actor(session_id, _platform(platform), conversation_id)


def resolve_host_actor(session_id, platform, conversation_id):
    from .session_context import bound_session_env, session_context_engaged

    bound_platform = _platform(bound_session_env('HERMES_SESSION_PLATFORM'))
    bound_id = bound_session_env('HERMES_SESSION_ID')
    if bound_id and bound_id != session_id:
        return _anonymous(session_id)
    if bound_session_env('HERMES_CRON_SESSION') == '1':
        # The host publishes only its first delivery target. A later destination can be
        # a different chat or a group, so ambient cron turns use their own scope.
        return TurnActorMeta(session_id, _isolated_scope('cron:run', session_id),
                             'cron', 'cron', '', 'system', trusted_transport=True)
    if bound_platform == 'api_server' or (not bound_platform and platform == 'api_server'):
        from .api_actor import current_api_actor_headers
        headers = current_api_actor_headers()
        return from_api_headers(session_id, headers or {}, auth_verified=headers is not None)
    if bound_platform == 'local' and platform in ('cli', 'local'):
        # Web/TUI use CLI configuration, but their project is the gateway route.
        # Keep the route without manufacturing a trusted CLI owner identity.
        from .session_context import bound_session_key
        if bound_id and conversation_id and conversation_id == bound_session_key():
            return None
        return _anonymous(session_id)
    if bound_platform:
        if platform and platform != bound_platform:
            return _anonymous(session_id)
        chat_id = bound_session_env('HERMES_SESSION_CHAT_ID')
        if not chat_id:
            return _anonymous(session_id)
        chat_type = bound_session_env('HERMES_SESSION_CHAT_TYPE')
        sender_id = bound_session_env('HERMES_SESSION_ACTOR_ID')
        # The host already defaults ACTOR_ID to USER_ID at bind time. A blank actor
        # on a merged turn is deliberate and must not inherit the route user's identity.
        if not sender_id:
            if _kind(bound_platform, chat_type) not in {'group', 'channel'}:
                return _anonymous(session_id)
            sender_id = 'unknown'
        return from_gateway_source(session_id, dict(
            platform=bound_platform, chat_type=chat_type, chat_id=chat_id, user_id=sender_id,
            user_name=bound_session_env('HERMES_SESSION_ACTOR_NAME'),
        ))
    # A globally engaged session-context bridge can still have no binding in
    # this task (after clear_session_vars). Do not manufacture an anonymous
    # actor from the engine's route alone.
    if platform in ('', 'cli') and not conversation_id and not session_context_engaged():
        return from_cli(session_id)
    return None
