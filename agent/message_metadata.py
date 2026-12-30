"""Internal metadata attached to durable conversation messages."""

from __future__ import annotations

from time import time as wall_time
from typing import Any, Mapping, MutableMapping, Optional, TypeVar


# These fields describe Hermes' durable record, not provider-visible message
# content. They must not influence context-pressure decisions.
PERSISTENCE_ONLY_MESSAGE_FIELDS = frozenset({"timestamp"})

# ``display_metadata`` key of a cold-cache trim note: the stored row that keeps the original.
TRIMMED_ORIGINAL_KEY = "trimmed_original"

_Message = TypeVar("_Message", bound=MutableMapping[str, Any])


def stamp_message_timestamp(
    message: _Message,
    *,
    timestamp: Optional[float] = None,
) -> _Message:
    """Attach a creation timestamp without replacing source-provided time.

    Gateway adapters can supply the platform event time; all other callers use
    the local wall clock. Returns the same mapping for use at append sites.
    """
    if message.get("timestamp") is None:
        message["timestamp"] = wall_time() if timestamp is None else timestamp
    return message


def wire_sidecar(message: Mapping[str, Any]) -> Optional[str]:
    """The ``api_content`` text a provider is sent in place of ``content``, or ``None``.

    One rule for every request builder and size check, so they cannot disagree. A tool
    result made of blocks is sent as it is: replacing it by text would lose its images."""
    sidecar, role = message.get("api_content"), message.get("role")
    if not isinstance(sidecar, str) or not sidecar:
        return None
    if role in ("user", "assistant") or (role == "tool" and isinstance(message.get("content"), str)):
        return sidecar
    return None


def trimmed_original_id(metadata: Any) -> Optional[int]:
    """The row a trim note stands for, from the note's ``display_metadata``. The note's text holds the
    model's only way back to that row, so nothing may shorten or replace it."""
    value = metadata.get(TRIMMED_ORIGINAL_KEY) if isinstance(metadata, dict) else None
    return value if type(value) is int else None


def with_sent_tool_text(messages: list[Any]) -> list[Any]:
    """*messages* with each tool result shown as it is sent, for code that sizes a transcript."""
    sent = []
    for message in messages:
        sidecar = wire_sidecar(message) if isinstance(message, dict) and message.get("role") == "tool" else None
        if sidecar is not None:
            message = {key: value for key, value in message.items() if key != "api_content"}
            message["content"] = sidecar
        sent.append(message)
    return sent


def append_tool_result_text(message: dict[str, Any], text: str, *, separator: str = "") -> bool:
    """Add *text* for the model to a tool result; ``False`` when its content cannot take any.

    ``content`` and the sidecar both get it: the sidecar is what is sent, ``content`` is what
    the rest of Hermes looks through. *separator* only applies between two strings."""
    content = message.get("content", "")
    if isinstance(content, str):
        sidecar = wire_sidecar(message)
        message["content"] = f"{content}{separator}{text}"
        if sidecar is not None:
            message["api_content"] = f"{sidecar}{separator}{text}"
    elif isinstance(content, list) or content is None:
        message["content"] = [*(content or []), {"type": "text", "text": text}]
    else:
        return False
    return True


def append_message(
    messages: list[Any],
    message: _Message,
    *,
    timestamp: Optional[float] = None,
) -> _Message:
    """Stamp and append one live transcript message."""
    messages.append(stamp_message_timestamp(message, timestamp=timestamp))
    return message
