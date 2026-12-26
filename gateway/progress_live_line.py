"""Line placement on the editable tool-progress card: one live line, always last.

Twin of ``internal/progresscard`` (Go), which states the contract;
``internal/progresscard/testdata/card_scenarios.json`` is asserted against both.
``st`` is the pump's ``TurnRunner._ProgressEditState``. The live line stays out
of ``st.progress_lines``, and a gap is only written with the row that follows
it, so the last buffered line is always a real row a (×N) update may rewrite.
"""

from __future__ import annotations

# Blank line between the rows of two LLM responses.
GAP = ""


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


def place_live(st, line: LiveLine) -> None:
    st.live_line, st.new_batch = line, True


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
    st.live_line, st.new_batch = None, False


def card_lines(st) -> list:
    """What the bubble shows: the rows, then the live line."""
    return st.progress_lines + ([st.live_line] if st.live_line else [])


def split_card_lines(lines: list, fits) -> list[list]:
    """Partition ``lines`` into bubbles; a gap at a bubble boundary disappears."""
    groups: list[list] = [[]]
    for line in lines:
        if groups[-1] and not fits(groups[-1] + [line]):
            groups.append([])
        if groups[-1] or line != GAP:
            groups[-1].append(line)
    return [group[:-1] if group[-1] == GAP else group for group in groups if group]


def freeze_card(st) -> None:
    """Editing failed for good: from here each buffered line is its own message."""
    st._delivered_rows -= st.progress_lines[: st._delivered_rows].count(GAP)
    st.progress_lines = [line for line in card_lines(st) if line != GAP]
    if st.live_line:
        st._row_tail, st._row_slices = False, 0
    st.can_edit, st.live_line, st.new_batch = False, None, False
