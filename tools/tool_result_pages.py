"""Pages of an oversized tool result and the one marker line that names the next page.

Python twin of ``internal/spillbudget/pages.go``, where the contract is stated; both sides
run ``internal/spillbudget/testdata/pages.json``.
"""

import json
import os
import re
from pathlib import PurePosixPath

_MARKER = (r'\[chars ([0-9,]+)-([0-9,]+) of ([0-9,]+)\. '
           r'(?:End\.|Next page: read_file\(path=("(?:[^"\\\n]|\\.)*"), char_offset=([0-9]+)\))\]')
_MARKER_LINE_RE = re.compile(_MARKER)
_MARKER_AFTER_PAGE_RE = re.compile(r"\n" + _MARKER)
_UNTRUSTED_OPEN = '<untrusted_tool_result source="'
# The only directories a saved result is written to (host spillover, sandbox temp copy).
SAVED_RESULT_DIRS = frozenset({"spillover", "hermes-results"})
_SYNC_CHARS = 16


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
        if (start == 1 and match.start() - end in starts
                and PurePosixPath(path).parent.name in SAVED_RESULT_DIRS):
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


def _masked_spans(raw: str, redacted: str):
    """Yield ``(raw_start, raw_end, red_start, red_end)`` for each stretch redaction replaced."""
    i = j = 0
    while True:
        same = len(os.path.commonprefix((raw[i:], redacted[j:])))
        i, j = i + same, j + same
        raw_skip, red_skip = len(raw) - i, len(redacted) - j
        if not raw_skip and not red_skip:
            return
        # Nearest point where both texts agree again; skipping both tails always works.
        for skip in range(red_skip):
            limit = raw_skip + red_skip - skip
            if limit <= 0:
                break
            anchor = redacted[j + skip:j + skip + _SYNC_CHARS]
            if len(anchor) == _SYNC_CHARS:
                at = raw.find(anchor, i, i + limit + _SYNC_CHARS) - i
            else:
                at = len(raw) - len(anchor) - i if raw.endswith(anchor) else -1
            if 0 <= at < limit:
                raw_skip, red_skip = at, skip
        yield i, i + raw_skip, j, j + red_skip
        i, j = i + raw_skip, j + red_skip


def redacted_page(raw: str, redacted: str, start: int, end: int) -> str:
    """Redacted text for ``raw[start:end]``. Always a slice of *redacted*, so a misalignment can
    never expose raw text; a mask cut by a page boundary is shown whole on both pages."""
    first, shift = start, 0
    for raw_start, raw_end, red_start, red_end in _masked_spans(raw, redacted):
        if raw_end <= start:
            first = start + red_end - raw_end
        elif raw_start < start:
            first = red_start
        if raw_end < end:
            shift = red_end - raw_end
        elif raw_start < end:
            return redacted[first:red_end]
    return redacted[first:end + shift]
