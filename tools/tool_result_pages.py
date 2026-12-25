"""Pages of an oversized tool result and the one marker line that names the next page.

Python twin of ``internal/spillbudget/pages.go``, where the contract is stated; both sides
run ``internal/spillbudget/testdata/pages.json``.
"""

import json
import re
from pathlib import PurePosixPath

from agent.redact import _is_secret_file_arg, redact_sensitive_text

_MARKER = (r'\[chars ([0-9,]+)-([0-9,]+) of ([0-9,]+)\. '
           r'(?:End\.|Next page: read_file\(path=("(?:[^"\\\n]|\\.)*"), char_offset=([0-9]+)\))\]')
_MARKER_LINE_RE = re.compile(_MARKER)
_MARKER_AFTER_PAGE_RE = re.compile(r"\n" + _MARKER)
_UNTRUSTED_OPEN = '<untrusted_tool_result source="'


def in_saved_results_dir(path: str) -> bool:
    """Whether *path* sits in a directory saved results are written to (host spillover, sandbox
    temp copy). A Windows host writes backslashes; ``PureWindowsPath`` misreads ``//dir/file``."""
    return PurePosixPath(path.replace("\\", "/")).parent.name in ("spillover", "hermes-results")


def redacted_view(data: bytes, path: str) -> str:
    """The text every page of the file at *path* is cut from, and the only text offsets count.
    Redaction sees the whole file: a private key block is recognised only by both of its ends."""
    return redact_sensitive_text(data.decode("utf-8", "replace"), file_read=True, secret_file=_is_secret_file_arg(path))


def page_marker(start: int, end: int, total: int, path: str) -> str:
    """Marker for characters ``start``-``end`` (1-indexed, inclusive) of ``total``."""
    then = "End." if end >= total else (
        f"Next page: read_file(path={json.dumps(path, ensure_ascii=False)}, char_offset={end + 1})")
    return f"[chars {start:,}-{end:,} of {total:,}. {then}]"


def _parse(match) -> tuple[int, int, int, str] | None:
    """``(start, end, total, path)``, or None when the numbers contradict each other."""
    try:
        start, end, total = (int(group.replace(",", "")) for group in match.groups()[:3])
        path = json.loads(match[4]) if match[4] else ""
        following = int(match[5]) if match[4] else None
    except ValueError:
        return None
    consistent = 1 <= start <= end <= total and following == (end + 1 if end < total else None)
    return (start, end, total, path) if consistent else None


def parse_page_marker(line: str) -> tuple[int, int, int, str] | None:
    match = _MARKER_LINE_RE.fullmatch(line)
    return _parse(match) if match else None


def saved_result_path(content: str) -> str | None:
    """Saved file behind page one of an oversized result. The marker must sit exactly where its
    own range puts it, so output that merely quotes a marker does not match."""
    starts = {0}
    if content.startswith(_UNTRUSTED_OPEN):
        starts.add(len(content.partition("\n\n")[0]) + 2)
    for match in _MARKER_AFTER_PAGE_RE.finditer(content):
        start, end, _, path = _parse(match) or (0, 0, 0, "")
        if start == 1 and match.start() - end in starts and in_saved_results_dir(path):
            return path
    return None


def is_page_read(content: str) -> bool:
    """Whether *content* is a ``read_file`` character page (text may follow the JSON object)."""
    try:
        result, _ = json.JSONDecoder().raw_decode(content)
    except (ValueError, RecursionError):
        return False
    page = result.get("content") if isinstance(result, dict) else None
    return isinstance(page, str) and "\n" in page and parse_page_marker(page.rpartition("\n")[2]) is not None
