"""``read_file(char_offset=...)``: one character page of a file, ending in the page marker.

Bytes are decoded here because ``read_file_raw`` strips a BOM and terminal fences, which would
shift every later offset. Path and denylist guards run in ``read_file_tool`` before this.
"""

import binascii
import os

from tools.budget_config import _configured_result_size
from tools.file_operations import describe_binary_file
from tools.read_extract import is_extractable_document
from tools.registry import tool_error
from tools.tool_result_pages import in_saved_results_dir, page_marker, redacted_view

# Every page fetches and redacts the whole file, since a secret is only recognised in full.
# This bounds the memory and transfer time of one call on a backend reached through its shell.
MAX_FETCHED_BYTES = 200 * 1024 * 1024


def parse_char_offset(value) -> int:
    try:
        offset = int(value)
    except (TypeError, ValueError):
        offset = 0
    if offset < 1:
        raise ValueError(f"char_offset must be a whole number of 1 or more, got {value!r}.")
    return offset


def refuse_document(path: str, resolved) -> str | None:
    """An error for a file whose text only a plain read extracts. A notebook is JSON and pages as it is."""
    suffix = resolved.suffix.lower()
    if suffix == ".ipynb" or not is_extractable_document(str(resolved)):
        return None
    return tool_error(f"char_offset cannot page '{path}' ({suffix}). Call read_file without char_offset: "
                      "it extracts the document's text.")


def read_char_page(file_ops, resolved: str, path: str, char_offset: int, max_chars: int) -> dict:
    """``{"content": page + marker}`` starting at 1-indexed *char_offset*, or an error dict."""
    if file_ops._native_read_enabled() and os.path.isfile(resolved):
        with open(resolved, "rb") as stream:
            data = stream.read()
    else:
        fetched = file_ops.read_file_bytes(resolved, max_bytes=MAX_FETCHED_BYTES)
        if (fetched.error or "").startswith("File not found:"):
            variant = file_ops._unicode_variant_match(resolved)
            if variant is not None:
                return read_char_page(file_ops, variant, variant, char_offset, max_chars)
            return file_ops._suggest_similar_files(resolved).to_dict()
        if fetched.error and fetched.file_size > MAX_FETCHED_BYTES:
            return {"error": f"{fetched.error}. char_offset reads the whole file to hide secrets in it; "
                             "use offset and limit instead."}
        if fetched.error:
            return {"error": fetched.error}
        data = binascii.a2b_base64(fetched.base64_content or "")  # b64decode would copy the text first
        del fetched

    if not data:  # the same answer as a plain read
        return file_ops._assemble_read_result(
            "", offset=1, end_line=1, total_lines=0, file_size=0, file_ends_with_newline=None).to_dict()
    # A saved result is text Hermes encoded itself; a NUL in it is a character, not a file type.
    if not in_saved_results_dir(resolved) and file_ops._is_likely_binary_bytes(data[:1000]):
        return {"error": describe_binary_file(data[:1000], len(data)) + " char_offset reads UTF-8 text only."}
    view = redacted_view(data, resolved)
    if char_offset > len(view):
        return {"error": f"char_offset {char_offset:,} is past the end of '{path}' ({len(view):,} characters)."}
    end = min(char_offset - 1 + min(_configured_result_size(), max_chars), len(view))
    result = {"content": f"{view[char_offset - 1:end]}\n{page_marker(char_offset, end, len(view), path)}"}
    if end == len(view):
        result["path"] = path  # "End." names no call, and a small model's budget may still shorten this page
    return result
