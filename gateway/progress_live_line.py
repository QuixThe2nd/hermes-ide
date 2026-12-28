"""Line placement on the editable tool-progress card: one live line, always last.

Twin of ``internal/progresscard`` (Go), which states the contract;
``internal/progresscard/testdata/card_scenarios.json`` is asserted against both.
``st`` is the pump's ``TurnRunner._ProgressEditState``. The live line stays out
of ``st.progress_lines``, and a gap is only written with the row that follows
it, so the last buffered line is always a real row a (×N) update may rewrite.
A batch header waits for its first row too, unless its batch drew none.
"""

from __future__ import annotations

# Blank line between the rows of two LLM responses.
GAP = ""

# Longest text that may head a batch, and the rows a batch needs; internal/progresscard says why.
HEADER_LIMIT = 120
HEADER_MIN_ROWS = 2


class _CallLine(str):
    """A provider request's line; ``call`` is the request's id, 0 when unknown."""

    def __new__(cls, text: str, call: int = 0):
        line = super().__new__(cls, text)
        line.call = call
        return line


class LiveLine(_CallLine):
    """Queued "request is out right now" line; rows of its response replace it."""

    # The line was already delivered and only its model name is new, so if the
    # edit fails there is nothing worth a message of its own.
    correction = False


class ServedLine(_CallLine):
    """Queued new text for the live line of the same call. Never a row."""


class HeaderLine(str):
    """Queued first line of a batch: the text the model sent next to its tool calls."""


def batch_header(text: str, streamed: bool, row_calls: int, mode: str, grouping: str, editable: bool):
    """Twin of ``Surface.Header``: the line that heads a response's rows, or None when it stays a message."""
    text = text.strip()
    if (
        mode != "describe" or grouping == "separate" or not editable or streamed or row_calls < HEADER_MIN_ROWS
        or len(text) > HEADER_LIMIT or len(text.splitlines()) != 1 or "```" in text or "~~~" in text
    ):
        return None
    return HeaderLine(text)


def place_live(st, line: LiveLine) -> None:
    settle_header(st)
    st.live_line, st.new_batch = line, True


def place_header(st, line: HeaderLine) -> None:
    """Accept the header of the batch that follows; its first row puts it on the card."""
    settle_header(st)
    st.header, st.new_batch = line, True


def settle_header(st) -> None:
    """Keep a header whose batch drew no row as a line of its own."""
    if st.header:
        open_row(st)
        st._row_tail, st._row_slices = False, 0


def owed_headers(st) -> list:
    """Buffered headers no message shows yet. Unlike a row, their text exists nowhere else."""
    return [line for line in st.progress_lines[st._delivered_rows:] if isinstance(line, HeaderLine)]


def rename_live(st, line: ServedLine, split) -> bool:
    """Twin of ``Card.RenameLive``: retitle the call's live line in place, or drop
    the correction when that line is gone or the new text needs another bubble."""
    live = st.live_line
    if not live or live == line or not line.call or live.call != line.call:
        return False
    if len(split(st.progress_lines + [line])) > len(split(card_lines(st))):
        return False
    st.live_line = LiveLine(line, line.call)
    st.live_line.correction = live.correction
    return True


def open_row(st) -> None:
    """Call before buffering a new tool row: it takes over the live line's place."""
    if st.new_batch and st.progress_lines:
        st.progress_lines.append(GAP)
    if st.header:
        st.progress_lines.append(st.header)
    st.live_line, st.new_batch, st.header = None, False, None


def card_lines(st) -> list:
    """What the bubble shows: the rows, then the live line."""
    return st.progress_lines + ([st.live_line] if st.live_line else [])


def split_card_lines(lines: list, fits) -> list[list]:
    """Partition ``lines`` into bubbles; a gap at a bubble boundary disappears, and a header
    moves with the row under it unless no bubble holds both."""
    groups: list[list] = [[]]
    for line in lines:
        if groups[-1] and not fits(groups[-1] + [line]):
            *rest, last = groups[-1]
            moves = rest and line != GAP and isinstance(last, HeaderLine) and fits([last, line])
            groups[-1:] = [rest, [last]] if moves else [groups[-1], []]
        if groups[-1] or line != GAP:
            groups[-1].append(line)
    return [group[:-1] if group[-1] == GAP else group for group in groups if group]


def freeze_card(st) -> None:
    """Editing failed for good: from here until the turn ends each buffered line is its own message."""
    settle_header(st)
    lines = card_lines(st)
    if st.live_line and st.live_line.correction:
        lines.pop()
    elif st.live_line:
        st._row_tail, st._row_slices = False, 0
    st.progress_lines, st.can_edit, st.live_line, st.new_batch = lines, False, None, False


def drop_live_rows(st) -> None:
    """A refused card keeps its live line among the rows. On close only the gap of the batch it opened stays."""
    lines, owed = st.progress_lines[:st._delivered_rows], st.progress_lines[st._delivered_rows:]
    for line in owed:
        line = GAP if isinstance(line, LiveLine) else line
        if line != GAP or lines[-1:] != [GAP]:
            lines.append(line)
    st.progress_lines = lines
