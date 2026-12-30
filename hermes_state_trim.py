"""In-place shortening of old tool results, for SessionDB (used by agent/cold_cache_trim.py).

The shortened row becomes a note: it keeps its id and place, so no other row moves. The exact original
stays in the same session as an extra row. The note's ``display_metadata`` names that row, and display
readers put the original back where the note stands.

Plain mixin for ``hermes_state.SessionDB``. Must never import hermes_state (cycle).
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Set

from hermes_state_common import _COMPRESSION_LOCK_ROW_SQL, _id_chunks, _placeholders, _sql_json_extract
from hermes_state_errors import CompressionSessionBusyError

# ``messages.compacted`` values of a kept original, always with ``active = 0``. They differ from the 1
# of a compaction archive, because every display query, count and index reads ``compacted = 1`` as
# "shows at its own place in the chat". Search and recovery accept KEPT_ORIGINAL; UNDONE_ORIGINAL
# belongs to a note the user took back and stays hidden until that note is restored.
KEPT_ORIGINAL = 2
UNDONE_ORIGINAL = -1
# Kept originals are found through their note, never as somebody's neighbour.
NOT_AN_ORIGINAL_SQL = f"compacted NOT IN ({KEPT_ORIGINAL}, {UNDONE_ORIGINAL})"

_ORIGINAL_KEY = "trimmed_original"
# Set when an archived copy of the original already shows in this session, so showing the original at
# the note as well would repeat it.
_COPY_SHOWN_KEY = "copy_shown"
# NULL-safe, so ``NOT`` of it keeps rows without display fields.
IS_NOTE_SQL = (
    "(role = 'tool' AND display_kind IS 'hidden' "
    f"""AND IFNULL(display_metadata, '') LIKE '%"{_ORIGINAL_KEY}"%')""")

_VISIBLE_COPY_SQL = """SELECT 1 FROM messages AS x JOIN messages AS copy
    ON copy.session_id = x.session_id AND copy.timestamp = x.timestamp
WHERE x.id = ? AND copy.id <> x.id AND (copy.active = 1 OR copy.compacted = 1) AND copy.role = x.role
  AND copy.content IS x.content AND copy.tool_call_id IS x.tool_call_id
  AND copy.tool_calls IS x.tool_calls AND copy.tool_name IS x.tool_name
LIMIT 1"""


class TrimTarget(NamedTuple):
    """One stored tool result to shorten. ``note`` gets the id of the row that keeps the original."""

    row_id: int
    text: str
    note: Callable[[int], str]


def _original_id(metadata: Optional[Dict[str, Any]]) -> Optional[int]:
    value = (metadata or {}).get(_ORIGINAL_KEY)
    return value if type(value) is int else None


class SessionTrimMixin:
    """See module docstring."""

    # For readers that select straight from ``messages`` and list inactive rows too (Mission Control, which
    # may import nothing from the core but SessionDB): the text a row shows, and whether it shows at all.
    SHOWN_CONTENT_SQL = f"""CASE WHEN {IS_NOTE_SQL} THEN COALESCE((
    SELECT kept.content FROM messages AS kept
    WHERE kept.id = {_sql_json_extract('messages.display_metadata', '$.' + _ORIGINAL_KEY)}
      AND kept.compacted IN ({KEPT_ORIGINAL}, {UNDONE_ORIGINAL})), content) ELSE content END"""
    SHOWN_ROW_SQL = f"(IFNULL(display_kind, '') != 'hidden' OR {IS_NOTE_SQL}) AND {NOT_AN_ORIGINAL_SQL}"

    def newest_message_at(self, session_id: str, *, except_message: Dict[str, Any]) -> Optional[float]:
        """When the newest message of any role was stored, or ``None``. Undone and compacted messages
        count, because they were sent too. ``except_message`` is the live message of the turn that is
        starting; its row may be stored already."""
        row = self._read_one(
            "SELECT timestamp FROM messages WHERE session_id = ? AND id IS NOT ? "
            "AND NOT (role = 'user' AND timestamp IS ?) ORDER BY timestamp DESC LIMIT 1",
            (session_id, except_message.get("_row_id"), except_message.get("timestamp")))
        return row[0] if row else None

    def trim_tool_results(
        self, session_id: str, targets: List[TrimTarget], *, lock_holder: str,
    ) -> List[Dict[str, Any]]:
        """Replace each target with its note and keep the original; returns the notes' ``content`` and
        ``display_metadata``. All or nothing: raises, and changes no row, when ``lock_holder`` lost the
        compression lock or a target is no longer active with exactly the given text."""

        def _do(conn):
            lock = conn.execute(_COMPRESSION_LOCK_ROW_SQL, (session_id,)).fetchone()
            if lock is None or lock["holder"] != lock_holder or float(lock["expires_at"]) <= time.time():
                raise CompressionSessionBusyError(
                    f"Compression lease for {session_id!r} lost before the trim was stored")
            return [self._trim_row(conn, session_id, target) for target in targets]

        return self._execute_write(_do)

    def _trim_row(self, conn, session_id: str, target: TrimTarget) -> Dict[str, Any]:
        row = conn.execute(
            "SELECT display_metadata FROM messages WHERE id = ? AND session_id = ? AND role = 'tool' "
            "AND active = 1 AND content IS ?",
            (target.row_id, session_id, self._encode_content(target.text))).fetchone()
        if row is None:
            raise RuntimeError(f"stored tool result {target.row_id} changed before it could be trimmed")
        metadata = dict(self._decode_display_metadata(row["display_metadata"]) or {})
        if conn.execute(_VISIBLE_COPY_SQL, (target.row_id,)).fetchone():
            metadata[_COPY_SHOWN_KEY] = True
        self._clone_message_rows(conn, [target.row_id], active=0, compacted=KEPT_ORIGINAL)
        original_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        metadata[_ORIGINAL_KEY] = original_id
        text = target.note(original_id)
        conn.execute(
            "UPDATE messages SET content = ?, api_content = NULL, display_kind = 'hidden', display_metadata = ? "
            "WHERE id = ?", (text, self._encode_display_metadata(metadata), target.row_id))
        return {"content": text, "display_metadata": metadata}

    # ── Undo ───────────────────────────────────────────────────────────────

    def _originals_of_notes(self, conn, where: str, params: Iterable[Any]) -> Set[int]:
        """Ids of the originals behind the notes that match *where*."""
        rows = conn.execute(f"SELECT display_metadata FROM messages WHERE {where} AND {IS_NOTE_SQL}", tuple(params))
        found = {_original_id(self._decode_display_metadata(row[0])) for row in rows}
        return {original for original in found if original is not None}

    def _originals_of_rows(self, conn, row_ids: List[int]) -> Set[int]:
        found: Set[int] = set()
        for chunk in _id_chunks(row_ids):
            found |= self._originals_of_notes(conn, f"id IN ({_placeholders(chunk)})", chunk)
        return found

    def _live_originals(self, conn, session_id: str) -> Set[int]:
        return self._originals_of_notes(conn, "session_id = ? AND active = 1", (session_id,))

    def _hide_undone_originals(self, conn, session_id: str, originals: Set[int]) -> None:
        """Call after the notes of *originals* left the live chat: an original no live note names is hidden."""
        if originals:
            self._mark_originals(
                conn, session_id, originals - self._live_originals(conn, session_id), KEPT_ORIGINAL, UNDONE_ORIGINAL)

    def _restore_undone_originals(self, conn, session_id: str, originals: Set[int]) -> None:
        self._mark_originals(conn, session_id, originals, UNDONE_ORIGINAL, KEPT_ORIGINAL)

    @staticmethod
    def _mark_originals(conn, session_id: str, originals: Set[int], old: int, new: int) -> None:
        for chunk in _id_chunks(sorted(originals)):
            conn.execute(
                "UPDATE messages SET compacted = ? "
                f"WHERE session_id = ? AND active = 0 AND compacted = ? AND id IN ({_placeholders(chunk)})",
                (new, session_id, old, *chunk))

    # ── Display ────────────────────────────────────────────────────────────

    def _with_originals_shown(self, rows: List[Any], *, collapses_copies: bool) -> List[Any]:
        """*rows* with every note that still names its original replaced by that original, at the note's
        place and under the note's id. ``collapses_copies``: the caller merges equal rows afterwards, so a
        copy that already shows cannot repeat."""
        notes: Dict[int, tuple] = {}
        for index, row in enumerate(rows):
            if row["role"] != "tool" or row["display_kind"] != "hidden" or not row["display_metadata"]:
                continue
            metadata = self._decode_display_metadata(row["display_metadata"])
            original_id = _original_id(metadata)
            # A later pass may have replaced the note's text; the row then no longer stands for the original.
            if original_id is None or f"around_message_id={original_id}," not in str(row["content"]):
                continue
            if collapses_copies or not metadata.get(_COPY_SHOWN_KEY):
                notes[index] = (original_id, metadata)
        originals: Dict[int, Any] = {}
        for chunk in _id_chunks({original_id for original_id, _ in notes.values()}):
            originals.update({row["id"]: row for row in self._read_all(
                f"SELECT * FROM messages WHERE compacted = {KEPT_ORIGINAL} AND id IN ({_placeholders(chunk)})", chunk)})
        shown = list(rows)
        for index, (original_id, metadata) in notes.items():
            note, original = rows[index], originals.get(original_id)
            # A session imported from another store carries ids that name unrelated rows here.
            if original is None or any(note[key] != original[key] for key in ("role", "tool_call_id", "timestamp")):
                continue
            own = {key: value for key, value in metadata.items() if key not in (_ORIGINAL_KEY, _COPY_SHOWN_KEY)}
            kept = {"id", "session_id", "active", "compacted"}
            shown[index] = {
                **{key: (note if key in kept else original)[key] for key in note.keys()},
                "display_metadata": self._encode_display_metadata(own)}
        return shown

    def _display_position(self, conn, row: Any) -> int:
        """The id at which *row* stands in the chat: for a kept original that is its note's id."""
        if row["compacted"] in (KEPT_ORIGINAL, UNDONE_ORIGINAL):
            for note in conn.execute(
                "SELECT id, display_metadata FROM messages WHERE session_id = ? AND timestamp = ? "
                f"AND tool_call_id IS ? AND {IS_NOTE_SQL} ORDER BY active DESC, id DESC",
                (row["session_id"], row["timestamp"], row["tool_call_id"])):
                if _original_id(self._decode_display_metadata(note["display_metadata"])) == row["id"]:
                    return note["id"]
        return row["id"]
