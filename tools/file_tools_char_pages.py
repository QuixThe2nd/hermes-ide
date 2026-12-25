"""``read_file(char_offset=...)``: one raw character page of a file, ending in the page marker.

Bytes are decoded here because ``read_file_raw`` strips a BOM and terminal fences, which would
shift every later offset. Path and denylist guards run in ``read_file_tool`` before this.
"""

import base64
import codecs
import io
import os
from pathlib import PurePosixPath
from typing import BinaryIO

from agent.redact import _is_secret_file_arg, redact_sensitive_text
from tools.budget_config import _configured_result_size
from tools.file_operations import describe_binary_file
from tools.read_extract import MAX_DOCUMENT_BYTES
from tools.tool_result_pages import SAVED_RESULT_DIRS, page_marker, redacted_page

# Text redaction sees on each side of the page, so a secret cut by the boundary is still recognised.
_CONTEXT_CHARS = 32_768


def parse_char_offset(value) -> int:
    try:
        offset = int(value)
    except (TypeError, ValueError):
        offset = 0
    if offset < 1:
        raise ValueError(f"char_offset must be a whole number of 1 or more, got {value!r}.")
    return offset


def _scan(stream: BinaryIO, first: int, last: int) -> tuple[str, int]:
    """``(text[first:last], total characters)`` in one pass that holds only that window."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    kept, total = [], 0
    while True:
        chunk = stream.read(1 << 20)
        text = decoder.decode(chunk, final=not chunk)
        kept.append(text[max(0, first - total):max(0, last - total)])
        total += len(text)
        if not chunk:
            return "".join(kept), total


def read_char_page(file_ops, resolved: str, path: str, char_offset: int, max_chars: int) -> dict:
    """``{"content": page + marker}`` starting at 1-indexed *char_offset*, or an error dict."""
    if file_ops._native_read_enabled() and os.path.isfile(resolved):
        stream: BinaryIO = open(resolved, "rb")
    else:
        fetched = file_ops.read_file_bytes(resolved, max_bytes=MAX_DOCUMENT_BYTES)
        if (fetched.error or "").startswith("File not found:"):
            variant = file_ops._unicode_variant_match(resolved)
            if variant is not None:
                return read_char_page(file_ops, variant, variant, char_offset, max_chars)
            return file_ops._suggest_similar_files(resolved).to_dict()
        if fetched.error:
            return {"error": fetched.error}
        stream = io.BytesIO(base64.b64decode(fetched.base64_content or ""))

    start = char_offset - 1
    end = start + min(_configured_result_size(), max_chars)
    first = max(0, start - _CONTEXT_CHARS)
    with stream:
        sample = stream.read(1000)
        # A saved result is text Hermes encoded itself; a NUL in it is a character, not a file type.
        if (PurePosixPath(resolved).parent.name not in SAVED_RESULT_DIRS
                and file_ops._is_likely_binary_bytes(sample)):
            return {"error": describe_binary_file(sample, stream.seek(0, os.SEEK_END))
                    + " char_offset reads UTF-8 text only."}
        stream.seek(0)
        window, total = _scan(stream, first, end + _CONTEXT_CHARS)
    if char_offset > total:
        return {"error": f"char_offset {char_offset:,} is past the end of '{path}' ({total:,} characters)."}
    end = min(end, total)
    redacted = redact_sensitive_text(window, file_read=True, secret_file=_is_secret_file_arg(resolved))
    page = redacted_page(window, redacted, start - first, end - first)
    return {"content": f"{page}\n{page_marker(char_offset, end, total, path)}"}
