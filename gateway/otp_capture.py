"""Capture of verification-code messages from ignored unauthorized DMs.

Why this exists: under ``unauthorized_dm_behavior: ignore`` a stranger's DM is
dropped silently — the sender must never learn the bot exists. But a recurring
real-world accident is someone handing the bot's own number to a service that
then texts a login/2FA code: the message is dropped and nothing anywhere
records what arrived. When the dropped text looks like a one-time
verification code, one private copy is appended to
``<hermes_home>/state/unauthorized_code_captures.jsonl`` (mode 0600) so the
owner can recover the code. Nothing else changes: no reply, no pairing state,
no log-line changes.

:func:`is_verification_code` is the Python twin of ``internal/otpcode``
(``IsCode``); both are pinned by ``internal/otpcode/testdata/cases.json``.
The Python twin runs on the event loop as the cheap gate (ordinary chat never
spawns a process); the Go binary re-decides independently before writing.

The write itself is delegated to the ``cmd/otpcapture`` helper binary,
resolved via the shared :mod:`gateway.gobuild` dance (content-hashed cache
under ``$HERMES_HOME/cache/otpcapture/``, cold ``go build`` on first use).
:func:`capture_unauthorized_code` is blocking — callers run it via
``asyncio.to_thread`` — and never raises: a capture failure is logged and
swallowed, never altering the drop.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from gateway import gobuild
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

# Decision-rule constants — the Go twin's otpcode.go carries the same values.
MAX_TEXT_CHARS = 600
MIN_DIGITS = 4
MAX_DIGITS = 8
KEYWORD_WINDOW_CHARS = 120

# Substring matching is intentional: "passcode" contains "code",
# "confirmation" contains "confirm" — both are genuine code-message markers.
_KEYWORDS = (
    "code", "verification", "verify", "otp", "2fa",
    "one-time", "one time", "login", "passcode", "confirm",
)

_HELPER_TIMEOUT_SECONDS = 15

_HELPER = gobuild.HelperBinary(
    module="otpcode",
    sources=("otpcode.go", "cmd/otpcapture/main.go"),
    build_target="./cmd/otpcapture",
    cache_dir="otpcapture",
    binary_stem="otpcapture",
    label="otpcapture helper",
    failure_hint="unauthorized-DM code capture is disabled until it succeeds",
)


def _ascii_lower(text: str) -> str:
    """Fold ASCII A-Z only. The Go twin does the same; ``str.lower`` would
    fold non-ASCII runes the twins do not agree on (e.g. U+0130)."""
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in text)


def _digit_runs(text: str) -> List[Tuple[int, int]]:
    """Half-open spans of maximal ASCII digit runs of length MIN..MAX_DIGITS.
    A longer run yields no span: the code must not be part of a longer run."""
    runs: List[Tuple[int, int]] = []
    start: Optional[int] = None
    for pos, char in enumerate(text):
        if "0" <= char <= "9":
            if start is None:
                start = pos
        elif start is not None:
            if MIN_DIGITS <= pos - start <= MAX_DIGITS:
                runs.append((start, pos))
            start = None
    if start is not None and MIN_DIGITS <= len(text) - start <= MAX_DIGITS:
        runs.append((start, len(text)))
    return runs


def _keyword_spans(lowered: str) -> List[Tuple[int, int]]:
    """Every occurrence of every keyword, as half-open code-point spans."""
    spans: List[Tuple[int, int]] = []
    for keyword in _KEYWORDS:
        offset = 0
        while True:
            idx = lowered.find(keyword, offset)
            if idx < 0:
                break
            spans.append((idx, idx + len(keyword)))
            offset = idx + len(keyword)
    return spans


def _span_gap(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    """Edge-to-edge distance between two spans; 0 when they overlap or touch."""
    return max(0, max(a[0], b[0]) - min(a[1], b[1]))


def is_verification_code(text: str) -> bool:
    """Whether text looks like a one-time verification-code message.
    Contract pinned by ``internal/otpcode/testdata/cases.json`` on both twins."""
    if not text or len(text) > MAX_TEXT_CHARS:
        return False
    runs = _digit_runs(text)
    if not runs:
        return False
    spans = _keyword_spans(_ascii_lower(text))
    return any(
        _span_gap(run, span) <= KEYWORD_WINDOW_CHARS
        for run in runs
        for span in spans
    )


def capture_file_path() -> Path:
    """The private capture log for this profile."""
    return get_hermes_home() / "state" / "unauthorized_code_captures.jsonl"


def capture_unauthorized_code(
    *,
    platform: str,
    sender_id: str,
    sender_name: str,
    text: str,
    capture_file: Optional[Path] = None,
) -> bool:
    """Append one capture record for a code-shaped dropped DM. Blocking — run
    off the event loop. Never raises; returns True when a record was written.
    A missing Go toolchain or any helper failure is logged and swallowed: the
    drop the caller just performed must never change because a capture broke."""
    try:
        if not is_verification_code(text or ""):
            return False
        binary = _HELPER.get()
        if binary is None:
            return False
        path = str(capture_file or capture_file_path())
        proc = subprocess.run(
            [
                binary,
                "--platform", platform,
                "--sender-id", sender_id,
                "--sender-name", sender_name,
                "--file", path,
            ],
            input=text,
            capture_output=True,
            text=True,
            timeout=_HELPER_TIMEOUT_SECONDS,
        )
        if proc.returncode != 0:
            logger.warning(
                "OTP capture helper failed (exit %s): %s",
                proc.returncode, (proc.stderr or "").strip()[:200],
            )
            return False
        return True
    except Exception:
        logger.warning("OTP capture failed", exc_info=True)
        return False
