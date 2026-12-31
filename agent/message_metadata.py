"""Internal metadata attached to durable conversation messages."""

from __future__ import annotations

import hashlib
import re
from time import time as wall_time
from typing import Any, Mapping, MutableMapping, Optional, TypeVar


# These fields describe Hermes' durable record, not provider-visible message
# content. They must not influence context-pressure decisions.
PERSISTENCE_ONLY_MESSAGE_FIELDS = frozenset({"timestamp"})

# ``display_metadata`` keys that only a cold-cache trim writes, all on its notes. The stored row that keeps the
# original:
TRIMMED_ORIGINAL_KEY = "trimmed_original"
# The negated id of that row, as the note's text names it:
TRIMMED_ANCHOR_KEY = "trimmed_anchor"
# The original's own timestamp. History builders drop or restamp the note's, so that one identifies nothing:
TRIMMED_TIME_KEY = "trimmed_timestamp"
# Set when an archived copy of the original already shows in this session, so showing the original at the note as
# well would repeat it:
COPY_SHOWN_KEY = "copy_shown"
TRIM_NOTE_KEYS = (TRIMMED_ORIGINAL_KEY, TRIMMED_ANCHOR_KEY, TRIMMED_TIME_KEY, COPY_SHOWN_KEY)

# A note's text up to the session id, and what follows the id. The id of a kept original is written negated,
# so no link can be read as the id of an ordinary message.
RECOVERY_LINK_START = "Recover with session_search(session_id='"
RECOVERY_LINK_AFTER_ID = "', around_message_id="
RECOVERY_LINK = re.compile(
    re.escape(RECOVERY_LINK_START) + "(.+?)" + re.escape(RECOVERY_LINK_AFTER_ID) + r"(-[1-9][0-9]*), window=1\)",
    re.DOTALL)
_ESCAPED_IN_ID = re.compile(r"[\x00-\x1f'\\]")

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


def has_trim_note_keys(metadata: Any) -> bool:
    """Whether a tool result with this ``display_metadata`` is a trim note. One key is enough: a note that lost
    others is damaged, not a result. Its text may be the model's only way back to the original, so nothing may
    shorten or replace it."""
    return isinstance(metadata, dict) and any(key in metadata for key in TRIM_NOTE_KEYS)


def trimmed_original_id(metadata: Any) -> Optional[int]:
    """The row a trim note stands for, from the note's ``display_metadata``, or ``None`` if it names none."""
    value = metadata.get(TRIMMED_ORIGINAL_KEY) if isinstance(metadata, dict) else None
    return value if type(value) is int and abs(value) < 2**63 else None  # no row has a larger id


def _escape_id(session_id: str) -> str:
    return _ESCAPED_IN_ID.sub(lambda match: f"\\u{ord(match[0]):04x}", session_id)


def recovery_call(session_id: str, message_id: Optional[int] = None, *, query: str = "") -> str:
    """The ``session_search`` call a note or summary prints for the model to copy.

    Apostrophes, backslashes and control characters of the id become ``\\u00XX``, which Python and JSON
    strings read alike, so the copied call names exactly this session. Go twin: ``coldtrim.Note``."""
    arguments = [f"query={query}"] if query else []
    arguments.append(f"session_id='{_escape_id(session_id)}'")
    if message_id is not None:
        arguments += [f"around_message_id={message_id}", "window=1"]
    return f"session_search({', '.join(arguments)})"


def read_recovery_link(content: Any) -> tuple[Optional[str], Optional[int]]:
    """The session and message id a note's text leads to, or ``(None, None)``.

    Older notes hold the id unescaped, so text without ``\\u00`` is the id itself. SQL twin:
    ``hermes_state_trim._LINK_MATCHES_SQL``."""
    match = RECOVERY_LINK.search(content) if isinstance(content, str) else None
    if match is None or abs(int(match[2])) >= 2**63:
        return None, None
    session_id = written = match[1]
    if "\\u00" in written:
        session_id = re.sub(r"\\u00([0-9a-f]{2})", lambda code: chr(int(code[1], 16)), written)
        if _escape_id(session_id) != written:
            return None, None
    elif RECOVERY_LINK_AFTER_ID in written:
        return None, None
    return session_id, int(match[2])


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


def text_digest(text: str) -> str:
    """Names a tool result's exact text without keeping it in memory."""
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def append_message(
    messages: list[Any],
    message: _Message,
    *,
    timestamp: Optional[float] = None,
) -> _Message:
    """Stamp and append one live transcript message."""
    messages.append(stamp_message_timestamp(message, timestamp=timestamp))
    return message
