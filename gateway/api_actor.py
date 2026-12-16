"""Verified bridge metadata shared by the direct and durable API turn paths."""
from contextlib import contextmanager
from contextvars import ContextVar
from types import MappingProxyType

_HEADERS = tuple('x-hermes-' + suffix for suffix in (
    'platform', 'chat-type', 'chat-id', 'session-key', 'scope-key',
    'sender-id', 'sender-name', 'sender-card', 'mentioned-ids',
))
_DIRECT_HEADERS: ContextVar = ContextVar('direct_api_actor_headers', default=None)


def valid_actor_headers(headers):
    return isinstance(headers, dict) and all(
        key in _HEADERS and isinstance(value, str) and len(value) <= 2048
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
        for key, value in headers.items()
    )


def collect_actor_headers(headers):
    """Called only after the edge verifies the Bearer credential."""
    result = {}
    getall = getattr(headers, 'getall', None)
    normalized = None if callable(getall) else {str(key).lower(): value for key, value in headers.items()}
    for key in _HEADERS:
        values = getall(key, ()) if callable(getall) else (
            (normalized[key],) if key in normalized else ())
        if len(values) > 1:
            return None
        if values:
            result[key] = values[0].strip()
    return result if result and valid_actor_headers(result) else None


@contextmanager
def direct_api_actor_scope(headers):
    token = _DIRECT_HEADERS.set(headers)
    try:
        yield
    finally:
        _DIRECT_HEADERS.reset(token)


def current_api_actor_headers():
    """Read-only edge-verified claims for this turn, or None."""
    from gateway.session_api_turn import api_execution
    execution = api_execution.get()
    headers = execution.get('actor_headers') if execution is not None else _DIRECT_HEADERS.get()
    return MappingProxyType(headers) if headers else None
