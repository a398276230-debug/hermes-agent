"""Reasoning options shared by main and auxiliary generateContent requests."""

from agent.reasoning_effort import gemini_thinking_config

_THINKING_FIELDS = ("thinking_config", "thinkingConfig")


def apply_native_thinking(body: dict, model: str, reasoning_config: dict | None, *, explicit: dict | None = None) -> None:
    """Explicit wire config wins over both profile defaults and inferred reasoning."""
    for field in _THINKING_FIELDS:
        if field in (explicit or {}):
            value = explicit[field]
            for spelling in _THINKING_FIELDS:
                body.pop(spelling, None)
            body[field] = value
            return
    if not any(field in body for field in _THINKING_FIELDS):
        thinking = gemini_thinking_config(model, reasoning_config)
        if thinking is not None:
            body["thinking_config"] = thinking
