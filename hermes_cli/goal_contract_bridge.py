"""Runs ``internal/goalcontract``, which decides what compaction keeps from a goal continuation."""

from __future__ import annotations

import functools
import json
import logging
import subprocess
from typing import Any, Optional

from gateway.gobuild import HelperBinary

logger = logging.getLogger(__name__)

_HELPER = HelperBinary(
    module="goalcontract",
    sources=("goalcontract.go", "cmd/goalcontract/main.go"),
    build_target="./cmd/goalcontract",
    cache_dir="goalcontract",
    binary_stem="goalcontract",
    label="goal contract reducer",
    failure_hint="compaction keeps drafted contract fields, marked as drafted, until it succeeds",
)


# One compaction reads each continuation up to five times, and a goal repeats the same one every turn.
@functools.lru_cache(maxsize=32)
def _run(binary: str, request: str) -> str:
    """The helper's reply; raises on any failure, so failures are not cached."""
    reply = subprocess.run([binary], input=request, capture_output=True, text=True, encoding="utf-8", timeout=10, check=True)
    return json.loads(reply.stdout)["text"]


def reduce_continuations(**request: Any) -> Optional[str]:
    """``request["text"]`` reduced to what the user wrote; None when the helper cannot run."""
    binary = _HELPER.get()
    if binary is None:
        return None
    try:
        return _run(binary, json.dumps(request))
    except Exception as exc:
        logger.warning("goal contract reducer failed: %s", exc)
        return None
