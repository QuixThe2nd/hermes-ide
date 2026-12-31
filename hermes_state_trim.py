"""In-place shortening of old tool results, for SessionDB (used by agent/cold_cache_trim.py).

The shortened row becomes a note: it keeps its id and place, so no other row moves. The exact original
stays in the same session as an extra row. The note's ``display_metadata`` names that row, and display
readers put the original back where the note stands.

Plain mixin for ``hermes_state.SessionDB``. Must never import hermes_state (cycle).
"""

from __future__ import annotations

import logging
import sqlite3
import time
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Set

from agent.message_metadata import (
    COPY_SHOWN_KEY as _COPY_SHOWN_KEY, RECOVERY_LINK, RECOVERY_LINK_AFTER_ID, RECOVERY_LINK_START, TRIM_NOTE_KEYS,
    TRIMMED_ANCHOR_KEY as _ANCHOR_KEY, TRIMMED_ORIGINAL_KEY as _ORIGINAL_KEY, TRIMMED_TIME_KEY as _ORIGINAL_TIME_KEY,
    has_trim_note_keys, read_recovery_link, recovery_call, trimmed_original_id)
from hermes_state_common import (
    KEPT_ORIGINAL, NOT_AN_ORIGINAL_SQL, UNDONE_ORIGINAL, _COMPRESSION_LOCK_ROW_SQL, _RESET_CHILD_SQL, _id_chunks,
    _placeholders, _sql_json_extract, _sql_json_type, _sql_literal)
from hermes_state_errors import CompressionSessionBusyError, StateDbReplacedError, TrimOriginalUnavailableError

logger = logging.getLogger(__name__)

# A provider request waits for its send time to be stored, so this write gives up long before the others do.
_SEND_WRITE_PATIENCE_S = 0.25


def newest_message_ids_sql(sessions: int) -> str:
    """Subquery for the id of the last message of each of *sessions* bound session ids: one backwards seek on
    ``idx_messages_session_id`` per id. A kept original is stored after the messages that follow its result."""
    return f"""SELECT (SELECT id FROM messages WHERE session_id = listed.column1 AND {NOT_AN_ORIGINAL_SQL}
                ORDER BY id DESC LIMIT 1) FROM (VALUES {','.join(['(?)'] * sessions)}) AS listed"""


# SQLite may read a JSON number one rounding step beside the stored float (0.24 µs today). Rows of one batch
# are 1 µs apart, so this still tells them from each other.
_SAME_TIME_S = 5e-7
_ANY_ORIGINAL_SQL = f"active = 0 AND compacted IN ({KEPT_ORIGINAL}, {UNDONE_ORIGINAL})"
# The SQL twin of ``_is_trim_note``. NULL-safe, so ``NOT`` of it keeps rows without display fields.
IS_NOTE_SQL = "(role = 'tool' AND display_kind IS 'hidden' AND ({}))".format(
    " OR ".join(f"""IFNULL(display_metadata, '') LIKE '%"{key}"%'""" for key in TRIM_NOTE_KEYS))

_TRIM_ANCESTORS_SQL = f"""WITH RECURSIVE parents(id) AS (
    SELECT {{session}}
    UNION
    SELECT parent.id FROM parents
    JOIN sessions AS child ON child.id = parents.id
    JOIN sessions AS parent ON parent.id = child.parent_session_id
    WHERE parent.end_reason = 'compression' AND coalesce(child.source, '') <> 'tool'
      AND {_sql_json_extract('child.model_config', '$._branched_from')} IS NULL
      AND {_sql_json_extract('child.model_config', '$._delegate_from')} IS NULL
      AND NOT ({_RESET_CHILD_SQL.format(a='child')})
) SELECT id FROM parents"""
_METADATA_SQL = "messages.display_metadata"
_NOTE_ID_SQL = f"""CASE WHEN {_sql_json_type(_METADATA_SQL, '$.' + _ORIGINAL_KEY)} = 'integer'
    THEN {_sql_json_extract(_METADATA_SQL, '$.' + _ORIGINAL_KEY)} END"""
# All three keys are required, with the types the trim writes: any other note is damaged and names nothing.
_NOTE_ANCHOR_SQL = f"""CASE WHEN {_sql_json_type(_METADATA_SQL, '$.' + _ANCHOR_KEY)} = 'integer'
    AND {_sql_json_extract(_METADATA_SQL, '$.' + _ANCHOR_KEY)} < 0
    THEN {_sql_json_extract(_METADATA_SQL, '$.' + _ANCHOR_KEY)} END"""
_NOTE_TIME_SQL = f"""CASE WHEN {_sql_json_type(_METADATA_SQL, '$.' + _ORIGINAL_TIME_KEY)} = 'real'
    THEN {_sql_json_extract(_METADATA_SQL, '$.' + _ORIGINAL_TIME_KEY)} END"""
# The highest id that the link of a stored note names, whether or not its original still exists.
NEWEST_LINKED_ID_SQL = f"SELECT max(-({_NOTE_ANCHOR_SQL})) FROM messages WHERE {IS_NOTE_SQL}"


def _escaped_id_sql(session_id: str) -> str:
    """What ``recovery_call`` writes for that id. ``json_quote`` is the only built-in that can escape NUL; the
    replacements turn its short escapes into the ``\\u00XX`` form."""
    escaped = f"substr(json_quote({session_id}), 2, length(json_quote({session_id})) - 2)"
    for short, full in ((r"\\", r"\u005c"), (r"\"", '"'), (r"\b", r"\u0008"), (r"\t", r"\u0009"),
                        (r"\n", r"\u000a"), (r"\f", r"\u000c"), (r"\r", r"\u000d"), ("'", r"\u0027")):
        escaped = f"replace({escaped}, {_sql_literal(short)}, {_sql_literal(full)})"
    return escaped


def _first_link_is_sql(written_id: str) -> str:
    start = _sql_literal(RECOVERY_LINK_START)
    link = f"{start} || {written_id} || {_sql_literal(RECOVERY_LINK_AFTER_ID)} || ({_NOTE_ANCHOR_SQL}) || ', window=1)'"
    return f"instr(messages.content, {link}) = instr(messages.content, {start})"


# The SQL twin of ``read_recovery_link``. Built-ins only: Mission Control runs it on its own connection.
_LINK_MATCHES_SQL = f"""(instr(messages.content, {_sql_literal(RECOVERY_LINK_START)}) > 0
      AND ({_first_link_is_sql(_escaped_id_sql('kept.session_id'))}
           OR (instr(kept.session_id, {_sql_literal(chr(92) + 'u00')}) = 0
               AND instr(kept.session_id, {_sql_literal(RECOVERY_LINK_AFTER_ID)}) = 0
               AND {_first_link_is_sql('kept.session_id')})))"""
# The SQL twin of ``_note_reference``, ``_same_trim_result`` and the checks in ``_with_originals_shown``.
_KEPT_FOR_DISPLAY_SQL = f"""FROM messages AS kept
    WHERE kept.id = {_NOTE_ID_SQL} AND kept.active = 0
      AND kept.role = 'tool' AND abs(kept.timestamp - {_NOTE_TIME_SQL}) < {_SAME_TIME_S}
      AND kept.tool_call_id IS messages.tool_call_id AND {_LINK_MATCHES_SQL}
      AND (kept.session_id = messages.session_id OR
           kept.session_id IN ({_TRIM_ANCESTORS_SQL.format(session='messages.session_id')}))
      AND (kept.compacted = {KEPT_ORIGINAL} OR (messages.active = 0 AND kept.compacted = {UNDONE_ORIGINAL}))"""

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


def _is_trim_note(row, metadata) -> bool:
    """Whether *row* stands for an original, even one its metadata no longer names correctly."""
    return row["role"] == "tool" and row["display_kind"] == "hidden" and has_trim_note_keys(metadata)


def is_live_trim_note(message: Dict[str, Any]) -> bool:
    """``_is_trim_note`` for a message of a live history, which may lack the display fields."""
    return _is_trim_note({"display_kind": None, **message}, message.get("display_metadata"))


def _note_reference(note, metadata):
    """The session, link id and row *note* names, or three ``None`` if it is no note or a damaged one."""
    original = trimmed_original_id(metadata)
    if original is None or not _is_trim_note(note, metadata):
        return None, None, None
    owner, anchor = read_recovery_link(note["content"])
    if (anchor is None or type(metadata.get(_ANCHOR_KEY)) is not int or metadata[_ANCHOR_KEY] != anchor
            or type(metadata.get(_ORIGINAL_TIME_KEY)) is not float):
        return None, None, None
    return owner, anchor, original


def trimmed_original_time(message: Dict[str, Any]) -> Any:
    """When the result behind a trim note was stored, or ``None`` if *message* is no note that knows it."""
    metadata = message.get("display_metadata")
    stored_at = metadata.get(_ORIGINAL_TIME_KEY) if trimmed_original_id(metadata) is not None else None
    return None if isinstance(stored_at, (list, dict)) else stored_at


def without_trim_link(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """*metadata* of a note as it was before the trim, for a row that holds the original again."""
    return {key: value for key, value in metadata.items() if key not in TRIM_NOTE_KEYS}


class SessionTrimMixin:
    """See module docstring."""

    # For readers that select straight from ``messages`` and may import nothing from the core but SessionDB.
    NOT_AN_ORIGINAL_SQL = NOT_AN_ORIGINAL_SQL
    # For readers that select straight from ``messages`` and list inactive rows too (Mission Control, which
    # may import nothing from the core but SessionDB): the text a row shows, and whether it shows at all.
    SHOWN_CONTENT_SQL = f"""CASE WHEN {IS_NOTE_SQL} THEN COALESCE((
    SELECT kept.content {_KEPT_FOR_DISPLAY_SQL}), content) ELSE content END"""
    SHOWN_ROW_SQL = (f"(IFNULL(display_kind, '') != 'hidden' OR "
                     f"({IS_NOTE_SQL} AND EXISTS (SELECT 1 {_KEPT_FOR_DISPLAY_SQL}))) AND {NOT_AN_ORIGINAL_SQL}")

    def newest_message_at(self, session_id: str, *, except_message: Dict[str, Any]) -> Optional[float]:
        """When the newest message of any role was stored, or ``None``. Undone and compacted messages
        count, because they were sent too. ``except_message`` is the live message of the turn that is
        starting; its row may be stored already."""
        # Kept originals need no filter: each has the timestamp of its result, never a later one.
        row = self._read_one(
            "SELECT timestamp FROM messages WHERE session_id = ? AND id IS NOT ? "
            "AND NOT (role = 'user' AND timestamp IS ?) ORDER BY timestamp DESC LIMIT 1",
            (session_id, except_message.get("_row_id"), except_message.get("timestamp")))
        return row[0] if row else None

    def record_model_send(self, session_id: str, sent_at: float) -> None:
        """Store when a request was sent, or raise after ``_SEND_WRITE_PATIENCE_S`` of waiting for the locks.
        A session whose row could not be created yet has no stored history to trim, so it needs no time.

        ``_execute_write`` cannot bound this: it waits for the in-process lock without a limit, and it may
        reopen the database or save a lost WAL. A handle in need of that is left to the next ordinary write."""
        deadline = time.monotonic() + _SEND_WRITE_PATIENCE_S
        self._raise_if_db_corrupt()
        if not self._lock.acquire(timeout=_SEND_WRITE_PATIENCE_S):
            raise sqlite3.OperationalError("the state store is busy in this process")
        try:
            conn = self._conn
            if conn is None:
                raise sqlite3.OperationalError("the state store is closed")
            if (self._db_replaced or self._db_wal_generation_lost
                    or self._db_file_was_replaced() or self._wal_generation_was_lost()):
                raise StateDbReplacedError("the state store was replaced on disk")
            usual_wait = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            conn.execute(f"PRAGMA busy_timeout = {max(0, int((deadline - time.monotonic()) * 1000))}")
            try:
                conn.execute(  # autocommit: the statement is its own transaction
                    "UPDATE sessions SET last_model_send_at = max(coalesce(last_model_send_at, ?), ?) WHERE id = ?",
                    (sent_at, sent_at, session_id))
            finally:
                conn.execute(f"PRAGMA busy_timeout = {usual_wait}")
        except sqlite3.DatabaseError as exc:
            if self._is_structural_corruption_error(exc):
                self._halt_db_corrupt(exc)
            raise
        finally:
            self._lock.release()

    def last_model_send_at(self, session_id: str) -> Optional[float]:
        row = self._read_one("SELECT last_model_send_at FROM sessions WHERE id = ?", (session_id,))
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
            "SELECT timestamp, display_metadata FROM messages WHERE id = ? AND session_id = ? AND role = 'tool' "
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
        metadata[_ANCHOR_KEY] = -original_id
        metadata[_ORIGINAL_TIME_KEY] = row["timestamp"]
        conn.execute(
            "UPDATE messages SET content = ?, api_content = NULL, display_kind = 'hidden', display_metadata = ? "
            "WHERE id = ?", (text, self._encode_display_metadata(metadata), target.row_id))
        return {"content": text, "display_metadata": metadata}

    # ── Undo ───────────────────────────────────────────────────────────────

    def _originals_of_notes(self, conn, where: str, params: Iterable[Any]) -> Set[int]:
        """Ids of the originals behind the notes that match *where*."""
        rows = conn.execute(f"SELECT display_metadata FROM messages WHERE {where} AND {IS_NOTE_SQL}", tuple(params))
        found = {trimmed_original_id(self._decode_display_metadata(row[0])) for row in rows}
        return {original for original in found if original is not None}

    def _originals_of_rows(self, conn, row_ids: List[int]) -> Set[int]:
        found: Set[int] = set()
        for chunk in _id_chunks(row_ids):
            found |= self._originals_of_notes(conn, f"id IN ({_placeholders(chunk)})", chunk)
        return found

    def _live_originals(self, conn, session_id: str) -> Set[int]:
        return self._originals_of_notes(conn, "session_id = ? AND active = 1", (session_id,))

    def _spared_originals(self, conn, session_id: str) -> Set[int]:
        """Originals that no hiding or deleting may touch: those the live notes name, and all of its call for a
        live note that does not lead to its own. This only spares rows, it never links the note to one of them.
        A damaged note that was undone and restored is live, but its original still counts as undone."""
        owners = self._original_owners(conn, session_id)
        spared, calls = set(), set()
        for note in conn.execute(
            f"SELECT * FROM messages WHERE session_id = ? AND active = 1 AND {IS_NOTE_SQL}", (session_id,)):
            metadata = self._decode_display_metadata(note["display_metadata"])
            spared.add(trimmed_original_id(metadata))
            if self._own_original(conn, note, metadata, owners) is None:
                calls.add(note["tool_call_id"])
        for call in calls:
            spared.update(row[0] for row in conn.execute(
                f"SELECT id FROM messages WHERE session_id = ? AND tool_call_id IS ? AND {_ANY_ORIGINAL_SQL}",
                (session_id, call)))
        return spared - {None}

    @staticmethod
    def _original_owners(conn, session_id: str) -> Set[str]:
        """The sessions whose originals a note of *session_id* may name."""
        return {row[0] for row in conn.execute(_TRIM_ANCESTORS_SQL.format(session='?'), (session_id,))}

    def _own_original(self, conn, note, metadata, owners: Set[str]):
        """The kept original that *note* was made from, if one of the sessions *owners* has it."""
        owner, _, original_id = _note_reference(note, metadata)
        original = conn.execute(
            f"SELECT * FROM messages WHERE id = ? AND session_id = ? AND active = 0 AND compacted = {KEPT_ORIGINAL}",
            (original_id, owner)).fetchone() if owner in owners else None
        return original if original is not None and self._same_trim_result(note, metadata, original) else None

    def _hide_undone_originals(self, conn, session_id: str, originals: Set[int]) -> None:
        """Call after the notes of *originals* left the live chat: an original no live note names is hidden."""
        if originals:
            self._mark_originals(
                conn, session_id, originals - self._spared_originals(conn, session_id), KEPT_ORIGINAL, UNDONE_ORIGINAL)

    def _restore_undone_originals(self, conn, session_id: str, note_ids: List[int]) -> None:
        """Unlike hiding and deleting, which spare what even a damaged note names, this needs a valid note."""
        originals = set()
        for chunk in _id_chunks(note_ids):
            for note in conn.execute(
                f"SELECT * FROM messages WHERE id IN ({_placeholders(chunk)}) AND {IS_NOTE_SQL}", chunk).fetchall():
                owner, anchor, _ = _note_reference(note, self._decode_display_metadata(note["display_metadata"]))
                if owner == session_id:
                    originals.add(self._resolve_trim_anchor(conn, owner, anchor, allow_undone=True))
        self._mark_originals(conn, session_id, originals - {None}, UNDONE_ORIGINAL, KEPT_ORIGINAL)

    @staticmethod
    def _mark_originals(conn, session_id: str, originals: Set[int], old: int, new: int) -> None:
        for chunk in _id_chunks(sorted(originals)):
            conn.execute(
                "UPDATE messages SET compacted = ? "
                f"WHERE session_id = ? AND active = 0 AND compacted = ? AND id IN ({_placeholders(chunk)})",
                (new, session_id, old, *chunk))

    # ── Rewrites that move notes into other rows ───────────────────────────

    def _localize_trim_notes(self, conn, session_id: str, parent_id: str) -> Dict[int, Dict[str, Any]]:
        """Give a new compression child its own copy of every original its notes name, so that deleting any
        earlier session cannot take a result from it. Returns the new ``content`` and ``display_metadata``
        by note id. The first request after a compaction is new to the provider anyway, so the text may change.

        Ownership is checked from *parent_id*: a child inherits its parent's branch and delegate markers, so
        its own row does not tell that it continues that parent. A note whose original is gone stays as it is."""
        notes = conn.execute(
            f"SELECT * FROM messages WHERE session_id = ? AND active = 1 AND {IS_NOTE_SQL} ORDER BY id",
            (session_id,)).fetchall()
        if not notes:
            return {}
        owners = self._original_owners(conn, parent_id)
        rewritten = {}
        for note in notes:
            metadata = self._decode_display_metadata(note["display_metadata"])
            original = self._own_original(conn, note, metadata, owners)
            if original is None:
                logger.warning("Session %s: the original behind trimmed tool result %s is unavailable",
                               session_id, note["id"])
                continue
            self._clone_message_rows(
                conn, [original["id"]], session_id=session_id, active=0, compacted=KEPT_ORIGINAL)
            own_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
            link = f"Recover with {recovery_call(session_id, -own_id)}"
            content = RECOVERY_LINK.sub(lambda _: link, note["content"], count=1)
            metadata = {**metadata, _ORIGINAL_KEY: own_id, _ANCHOR_KEY: -own_id,
                        _ORIGINAL_TIME_KEY: original["timestamp"]}
            metadata.pop(_COPY_SHOWN_KEY, None)  # the archived copy stayed in the parent
            conn.execute("UPDATE messages SET content = ?, display_metadata = ? WHERE id = ?",
                         (content, self._encode_display_metadata(metadata), note["id"]))
            rewritten[note["id"]] = {"content": content, "display_metadata": metadata}
        return rewritten

    def _delete_rows_except_originals(self, conn, session_id: str) -> None:
        """First half of a full rewrite; ``_delete_unnamed_originals`` ends it once the new rows are stored."""
        conn.execute(
            "DELETE FROM messages WHERE session_id = ? AND id NOT IN (SELECT id FROM messages "
            f"WHERE session_id = ? AND {_ANY_ORIGINAL_SQL})", (session_id, session_id))

    def _delete_unnamed_originals(self, conn, session_id: str) -> None:
        originals = {row[0] for row in conn.execute(
            f"SELECT id FROM messages WHERE session_id = ? AND {_ANY_ORIGINAL_SQL}", (session_id,))}
        for chunk in _id_chunks(sorted(originals - self._spared_originals(conn, session_id))):
            conn.execute(f"DELETE FROM messages WHERE id IN ({_placeholders(chunk)})", chunk)

    # ── Display ────────────────────────────────────────────────────────────

    def _with_originals_shown(self, rows: List[Any], *, collapses_copies: bool, show_archived_copies: bool = False,
                              undone_notes: Optional[Set[int]] = None) -> List[Any]:
        """*rows* with every note that still names its original replaced by that original, at the note's
        place and under the note's id. ``collapses_copies``: the caller merges equal rows afterwards, so a
        copy that already shows cannot repeat. An archived copy of a note shows its original even after the
        user took the live note back; ``undone_notes`` receives the ids of such copies."""
        notes: Dict[int, tuple] = {}
        for index, row in enumerate(rows):
            metadata = self._decode_display_metadata(row["display_metadata"])
            owner, _, original_id = _note_reference(row, metadata)
            if original_id is None:
                continue
            if collapses_copies or show_archived_copies or not metadata.get(_COPY_SHOWN_KEY):
                notes[index] = (owner, original_id, metadata)
        originals: Dict[int, Any] = {}
        for chunk in _id_chunks({original_id for _, original_id, _ in notes.values()}):
            originals.update({row["id"]: row for row in self._read_all(
                f"SELECT * FROM messages WHERE active = 0 AND compacted IN ({KEPT_ORIGINAL}, {UNDONE_ORIGINAL}) "
                f"AND id IN ({_placeholders(chunk)})", chunk)})
        shown = list(rows)
        for index, (owner, original_id, metadata) in notes.items():
            note, original = rows[index], originals.get(original_id)
            if (original is None or owner != original["session_id"]
                    or not self._same_trim_result(note, metadata, original)):
                continue
            if owner != note["session_id"] and owner not in self._compression_ancestors(note["session_id"]):
                continue
            if original["compacted"] == UNDONE_ORIGINAL:
                if note["active"]:
                    continue
                if undone_notes is not None:
                    undone_notes.add(note["id"])
            kept = {"id", "session_id", "active", "compacted"}
            shown[index] = {
                **{key: (note if key in kept else original)[key] for key in note.keys()},
                "display_metadata": self._encode_display_metadata(without_trim_link(metadata))}
        return shown

    def _each_result_once(self, rows: List[Any]) -> List[Any]:
        """Tool *rows* with every note replaced by its original. A compaction stores a shortened result again, so
        only its last note's place counts. Results that were never shortened keep all their rows."""
        shown = self._with_originals_shown(rows, collapses_copies=False, show_archived_copies=True)

        def result(row) -> tuple:
            return row["session_id"], row["tool_call_id"], row["timestamp"], row["content"]

        places = {result(new): index for index, (old, new) in enumerate(zip(rows, shown)) if new is not old}
        return [row for index, row in enumerate(shown) if places.get(result(row), index) == index]

    def _sessions_missing_originals(self, rows) -> Set[str]:
        """Sessions among *rows*, as ``_with_originals_shown`` returned them, that still hold a note."""
        return {row["session_id"] for row in rows
                if _is_trim_note(row, self._decode_display_metadata(row["display_metadata"]))}

    def _require_resolved_trim_notes(self, rows) -> None:
        for session_id in sorted(self._sessions_missing_originals(rows)):
            raise TrimOriginalUnavailableError(session_id)

    def _compression_ancestors(self, session_id):
        return {row[0] for row in self._read_all(_TRIM_ANCESTORS_SQL.format(session='?'), (session_id,))}

    @staticmethod
    def _same_trim_result(note, metadata, original) -> bool:
        """Whether *original* is the result *note*, which ``_note_reference`` accepted, was made from. A row id
        alone does not prove it: an import or a copy may have given that id to another row. Only the note's own
        metadata and the call id, which a valid history cannot lose, count here; a rebuilt history may lack or
        change the other fields."""
        return (abs(original["timestamp"] - metadata[_ORIGINAL_TIME_KEY]) < _SAME_TIME_S
                and original["role"] == "tool" and note["tool_call_id"] == original["tool_call_id"])

    def _has_external_trim_notes(self, conn, session_id):
        return conn.execute(f"""SELECT 1 FROM messages
            WHERE session_id <> ? AND {IS_NOTE_SQL}
            AND EXISTS (SELECT 1 {_KEPT_FOR_DISPLAY_SQL} AND kept.session_id = ?) LIMIT 1""",
                            (session_id, session_id)).fetchone() is not None

    def _remap_trim_move(self, conn, session_id, messages, ids):
        kept = {r["id"]: r for r in messages if r["compacted"] in (KEPT_ORIGINAL, UNDONE_ORIGINAL)}
        for note in messages:
            metadata = self._decode_display_metadata(note["display_metadata"])
            owner, anchor, original_id = _note_reference(note, metadata)
            if original_id is None:
                if _is_trim_note(note, metadata):
                    raise ValueError(f"Cannot move {session_id}: invalid trim note {note['id']}")
                continue
            if owner == session_id:
                original = kept.get(original_id)
                new_id = ids.get(original_id)
            elif conn.execute(f"SELECT 1 WHERE ? IN ({_TRIM_ANCESTORS_SQL.format(session='?')})",
                              (owner, session_id)).fetchone():
                new_id = self._resolve_trim_anchor(conn, owner, anchor, allow_undone=True)
                original = conn.execute("SELECT * FROM messages WHERE id = ?", (new_id,)).fetchone()
            else:
                original = None
            if (original is None or original["session_id"] != owner
                    or not self._same_trim_result(note, metadata, original)):
                raise ValueError(f"Cannot move {session_id}: missing trim original {original_id}")
            metadata[_ORIGINAL_KEY] = new_id
            conn.execute("UPDATE messages SET display_metadata = ? WHERE id = ?",
                         (self._encode_display_metadata(metadata), ids[note["id"]]))

    def _moved_trim_matches(self, conn, session_id, messages):
        from collections import Counter

        fields = ("role", "tool_call_id", "tool_name", "timestamp", "content", "api_content", "compacted")

        def originals(rows):
            return Counter(tuple(row[f] for f in fields) for row in rows
                           if row["compacted"] in (KEPT_ORIGINAL, UNDONE_ORIGINAL))

        local = conn.execute("SELECT * FROM messages WHERE session_id = ?", (session_id,)).fetchall()
        if originals(messages) - originals(local):
            return False
        kept = {r["id"]: r for r in messages if r["compacted"] in (KEPT_ORIGINAL, UNDONE_ORIGINAL)}
        for note in messages:
            metadata = self._decode_display_metadata(note["display_metadata"])
            owner, anchor, row_id = _note_reference(note, metadata)
            if row_id is None:
                if _is_trim_note(note, metadata):
                    return False
                continue
            original = kept.get(row_id)
            if original is None or owner != session_id or not self._same_trim_result(note, metadata, original):
                return False  # Cannot attest a prior copy of a foreign original from this payload.
            target_id = self._resolve_trim_anchor(conn, owner, anchor, allow_undone=True)
            target = conn.execute("SELECT * FROM messages WHERE id = ?", (target_id,)).fetchone()
            if not target or not all(target[key] == original[key] for key in (
                "session_id", "role", "tool_call_id", "tool_name", "timestamp", "content", "api_content", "compacted",
            )):
                return False
        return True

    def _resolve_trim_anchor(self, conn, session_id, anchor_id, *, allow_undone=False) -> Optional[int]:
        notes = conn.execute(
            f"SELECT * FROM messages WHERE session_id = ? AND {IS_NOTE_SQL} AND instr(content, ?) > 0",
            (session_id, f"around_message_id={anchor_id},"))
        ids = set()
        for note in notes:
            if read_recovery_link(note["content"]) != (session_id, anchor_id):
                continue
            metadata = self._decode_display_metadata(note["display_metadata"])
            _, _, original_id = _note_reference(note, metadata)
            original = conn.execute(
                "SELECT * FROM messages WHERE id = ? AND session_id = ? AND active = 0 "
                f"AND compacted IN ({KEPT_ORIGINAL}, {UNDONE_ORIGINAL})", (original_id, session_id)).fetchone()
            # Equal links must all lead to an original: one that does not makes the others doubtful.
            if original is None or not self._same_trim_result(note, metadata, original):
                return None
            if original["compacted"] == KEPT_ORIGINAL or allow_undone:
                ids.add(original_id)
        return ids.pop() if len(ids) == 1 else None

    def resolve_trim_anchor(self, session_id: str, anchor_id: int) -> Optional[int]:
        """The row of the kept original that the negative id of a note leads to, or ``None`` if there is none."""
        with self._read_ctx() as conn:
            return self._resolve_trim_anchor(conn, session_id, anchor_id)

    def materialize_trimmed_history(self, session_id: str, history: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """*history* with every note replaced by the original it stands for, for a branch or a saved file. Messages
        that are not stored yet stay. The live messages are not changed; without a note *history* is returned."""
        if not any(map(is_live_trim_note, history)):
            return history
        rows = self._read_all(
            f"SELECT * FROM messages WHERE session_id = ? AND active = 1 AND {IS_NOTE_SQL}", (session_id,))
        shown = self._with_originals_shown(rows, collapses_copies=False, show_archived_copies=True)
        originals = {row["id"]: original for row, original in zip(rows, shown) if row is not original}

        def key(note):
            return read_recovery_link(note.get("content")), note.get("tool_call_id"), trimmed_original_time(note)

        by_note: Dict[tuple, Any] = {}
        for row in rows:
            of_row = key({**dict(row), "display_metadata": self._decode_display_metadata(row["display_metadata"])})
            # Equal notes must all lead to an original: one that does not makes the others doubtful.
            by_note[of_row] = originals.get(row["id"]) if by_note.get(of_row, True) else None
        result = []
        for msg in history:
            if is_live_trim_note(msg):
                original = by_note.get(key(msg))
                if original is None:
                    raise ValueError("Cannot branch a history with an unavailable trim original")
                msg = {**msg, "api_content": original["api_content"], "display_kind": original["display_kind"],
                       "content": self._decode_content(original["content"]),
                       "display_metadata": self._decode_display_metadata(original["display_metadata"])}
            result.append(msg)
        return result

    def _display_position(self, conn, row: Any) -> int:
        """The id at which *row* stands in the chat: for a kept original that is its note's id."""
        if row["compacted"] in (KEPT_ORIGINAL, UNDONE_ORIGINAL):
            for note in conn.execute(
                f"SELECT * FROM messages WHERE session_id = ? AND tool_call_id IS ? AND {IS_NOTE_SQL} "
                f"AND {_NOTE_ID_SQL} = ? ORDER BY active DESC, id DESC",
                (row["session_id"], row["tool_call_id"], row["id"])):
                metadata = self._decode_display_metadata(note["display_metadata"])
                if _note_reference(note, metadata)[2] is not None and self._same_trim_result(note, metadata, row):
                    return note["id"]
        return row["id"]
