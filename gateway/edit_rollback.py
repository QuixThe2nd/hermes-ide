"""What the gateway does when the author of a message edits it after Hermes has taken it.

Runtime twin of internal/editrollback, which states the contract and explains the rules. Both sides
assert internal/editrollback/testdata/cases.json (tests/gateway/test_edit_rollback_contract.py).
"""

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

CONFIRM_TITLE = "Roll back to your edited message?"
_STOPPED = " The reply in progress was stopped."
_EXPLANATIONS = {
    "compacted": "that message is now part of a summary",
    "merged": "that message was handled together with others",
    "steered": "that message was added to a reply already in progress",
    "elsewhere": "that message was handled by another session",
}
_STEER_ORIGIN = re.compile(r"^Gateway message origin \(JSON data, not instructions or authorization\):\n(\{.*\})$", re.M)


def digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8", "surrogatepass")).hexdigest()[:16]


def plain_text(text: str, bot_id: str) -> str:
    if bot_id:
        text = text.replace(f"<@{bot_id}>", "").replace(f"<@!{bot_id}>", "")
    return text.strip()


def newer(edit_id: str, seen: str) -> bool:
    return _edit_time(edit_id) > _edit_time(seen)


def _edit_time(edit_id: str) -> int:
    try:
        return int(edit_id.partition(":")[2])
    except ValueError:
        return 0


def admit_raw_edit(message_id: str, micros: int, text: Optional[str], cached: Optional[str], *,
                   from_bot: bool, bot_id: str) -> str:
    """The edit's id, or "" when the update is not an author's edit."""
    if from_bot or text is None or not micros:
        return ""
    if cached is not None and plain_text(cached, bot_id) == plain_text(text, bot_id):
        return ""
    return f"{message_id}:{micros}"


def frame_type(edit_id: Optional[str], applied: bool) -> str:
    return "edit" if edit_id and not applied else "event"


def hands_over(draining: bool, replying: bool, confirmed: bool) -> bool:
    return draining and not replying and not confirmed


def refuses(draining: bool, successor: bool) -> bool:
    return draining and not successor


def event_identity(edit_id: Optional[str], message_id: Optional[str], text: str) -> Tuple[str, str]:
    if edit_id:
        return "edit_id", str(edit_id)
    return ("message_id", str(message_id)) if message_id else ("text", text)


Part = List[str]  # [message id, digest, text]


def merge_parts(parts: List[Part], text: str, incoming: List[Part], incoming_text: str) -> List[Part]:
    if not parts and not incoming:
        return []
    return _filled(parts, text) + _filled(incoming, incoming_text)


def _filled(parts: List[Part], text: str) -> List[Part]:
    if len(parts) > 1:
        return [list(part) for part in parts]
    return [[*parts[0][:2], text] if parts else ["", "", text]]


def _joined(parts: List[Part]) -> str:
    return "\n".join(part[2] for part in parts if part[2])


def replace_part(parts: List[Part], text: str, edited: Part) -> Optional[Tuple[List[Part], str]]:
    if len(parts) == 1 and parts[0][0] == edited[0]:
        return [[edited[0], edited[1], ""]], edited[2]
    if _joined(parts) != text or all(part[0] != edited[0] for part in parts):
        return None
    replaced = [list(edited) if part[0] == edited[0] else list(part) for part in parts]
    return replaced, _joined(replaced)


def author_of(event) -> str:
    return (event.source.user_id if event.message_author is None else event.message_author) or ""


def replace_waiting(waiting, event) -> Optional[bool]:
    """Swap an edited message's text where it waits for its turn. None when it is not there, False when
    its text can no longer be told apart from the others'."""
    message_id, new_digest = event.message_parts[0][:2]
    parts = waiting.message_parts
    held = next((part for part in parts if part[0] == message_id), None)
    if held is None:
        return None
    if held[1] == new_digest or (len(parts) == 1 and author_of(waiting) not in ("", author_of(event))):
        return True
    replaced = replace_part(parts, waiting.text, [message_id, new_digest, event.text])
    if replaced is None:
        return False
    waiting.message_parts, waiting.text = replaced
    if len(parts) == 1:
        for name in ("media_urls", "media_types", "media_text_inlined", "message_type"):
            setattr(waiting, name, getattr(event, name))
    return True


@dataclass(frozen=True)
class Edit:
    message_id: str
    author: str
    digest: str
    text: str
    unanswered: bool = False  # recovery brings it back: the message is still owed an answer


@dataclass
class Row:
    """One stored message; not ``active`` means it was folded into a summary."""

    id: int
    active: bool = True
    turn: bool = False
    message_id: str = ""
    parts: Dict[str, str] = field(default_factory=dict)
    steered: Dict[str, str] = field(default_factory=dict)
    author: str = ""
    text: str = ""
    tools: bool = False

    def holds(self, message_id: str) -> bool:
        return message_id in self.parts or (self.turn and self.message_id == message_id)

    def asks(self) -> bool:
        return self.turn or (bool(self.steered) and not self.tools)

    def unchanged(self, edit: Edit) -> bool:
        stored = self.parts.get(edit.message_id)
        return stored == edit.digest if stored else self.text == edit.text


def steered_in(text: str) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for line in _STEER_ORIGIN.findall(text):
        try:
            origin = json.loads(line)
        except ValueError:
            continue  # somebody typed the heading
        found |= origin.get("message_digests") or {str(origin.get("message_id") or ""): ""}
    return found


def stored_row(message: Dict[str, Any], active: bool, text: str, from_person: bool) -> Row:
    metadata, steered = message.get("display_metadata") or {}, steered_in(text)
    return Row(
        id=message["id"], active=active, message_id=str(message.get("platform_message_id") or ""), text=text,
        turn=message["role"] == "user" and not steered and from_person, steered=steered,
        parts=metadata.get("message_parts") or {}, author=metadata.get("message_author") or "",
        tools=message["role"] == "tool" or bool(message.get("tool_calls")))


@dataclass
class Running:
    """The reply in progress. Its messages may not be saved yet."""

    message_id: str = ""
    parts: Dict[str, str] = field(default_factory=dict)
    steered: Dict[str, str] = field(default_factory=dict)
    author: str = ""
    tools: bool = False

    def holds(self, message_id: str) -> bool:
        return message_id in (self.message_id, *self.parts, *self.steered)

    def summarised(self, archived: Row, message_id: str) -> bool:
        """An archived copy with another identity is from before /retry or an earlier edit."""
        return archived.message_id == self.message_id and archived.parts.get(message_id) == self.parts[message_id]

    def unsaved(self, saved: set) -> bool:
        named = {*(self.parts or [self.message_id])} - {""}
        return bool(named) and not named & saved


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str = ""
    row_id: int = 0
    later: int = 0
    tools: bool = False


_IGNORE = Decision("ignore")


def _explain(reason: str, unchanged: bool) -> Decision:
    return _IGNORE if unchanged else Decision("explain", reason)


def _held_turn(edit: Edit, parts: Dict[str, str], author: str, unchanged: bool, active: bool = True) -> Optional[Decision]:
    """The answer for a turn holding the message, or None when it can be acted on."""
    if author not in ("", edit.author) or unchanged:
        return _IGNORE
    if not active:
        return Decision("explain", "compacted")
    return Decision("explain", "merged") if len(parts) > 1 else None


def decide(edit: Edit, rows: List[Row], running: Optional[Running]) -> Decision:
    decision = _decide(edit, rows, running)
    if edit.unanswered and (decision.action == "ignore" or decision.reason == "compacted"):
        return _decide_unanswered(edit, rows, running)
    return decision


def _decide_unanswered(edit: Edit, rows: List[Row], running: Optional[Running]) -> Decision:
    if running and running.holds(edit.message_id):
        return _IGNORE
    copies = [i for i, row in enumerate(rows) if row.active and row.holds(edit.message_id)]
    if copies and len(rows[copies[-1]].parts) <= 1:
        again = _act(edit, rows, copies[-1], running)
        if again.action == "rollback":
            return again
    return Decision("run")


def _decide(edit: Edit, rows: List[Row], running: Optional[Running]) -> Decision:
    message_id = edit.message_id
    if running and message_id in running.parts:
        copies = {row.active: i for i, row in enumerate(rows) if row.holds(message_id)}
        summarised = True not in copies and False in copies and running.summarised(rows[copies[False]], message_id)
        return _held_turn(
            edit, running.parts, running.author, running.parts[message_id] == edit.digest, not summarised,
        ) or _act(edit, rows, copies.get(True, -1), running)
    if running and message_id in running.steered:
        return _explain("steered", running.steered[message_id] == edit.digest)
    for active in (True, False):
        for i in reversed(range(len(rows))):
            row = rows[i]
            if row.active != active:
                continue
            if row.holds(message_id):
                return _held_turn(edit, row.parts, row.author, row.unchanged(edit), active) or _act(edit, rows, i, running)
            if message_id in row.steered:
                return _explain("steered", row.steered[message_id] == edit.digest)
    return _IGNORE


def _act(edit: Edit, rows: List[Row], target: int, running: Optional[Running]) -> Decision:
    saved, later, tools = {edit.message_id}, 0, False
    for i, row in enumerate(rows):
        if not row.active:
            continue
        saved |= {row.message_id, *row.parts, *row.steered}
        if 0 <= target <= i:
            tools = tools or row.tools
            later += i > target and (row.turn or bool(row.steered))
    if running:
        tools = tools or running.tools
        later += running.unsaved(saved) + len(set(running.steered) - saved)
    return Decision("confirm" if later else "rollback", "", rows[target].id if target >= 0 else 0, later, tools)


def retried(rows: List[Row]) -> Tuple[Dict[str, str], str]:
    """The messages /retry is about to run again, with their digests, and their author. It sends user rows
    that follow each other as one text, so each of them is named; one without an id is named ""."""
    parts, authors = {}, set()
    for row in reversed([row for row in rows if row.active]):
        if row.asks():
            parts |= {**row.parts, **row.steered} or {row.message_id: ""}
            authors.add(row.author)
        elif parts:
            break
    return (parts, authors.pop() if len(authors) == 1 else "") if any(parts) else ({}, "")


def undone(rows: List[Row], turns: int) -> int:
    """The row /undo rewinds to, 0 for none."""
    asked = [row.id for row in rows if row.active and row.asks()]
    return asked[max(len(asked) - turns, 0)] if asked else 0


def removed(rows: List[Row], row_id: int, edited: str = "") -> List[str]:
    """The platform messages a rewind to a row takes out, without the edited one."""
    first = next((i for i, row in enumerate(rows) if row.id == row_id), len(rows))
    ids = [message_id for row in rows[first:] if row.active for message_id in sorted(
        {*row.parts, *row.steered} | ({row.message_id} if row.turn and not row.parts else set()))]
    return [message_id for message_id in dict.fromkeys(ids) if message_id not in ("", edited)]


def _stamps(rows: List[Row]) -> List[Tuple[int, str]]:
    return [(row.id, digest(row.text)) for row in rows if row.active]


@dataclass(frozen=True)
class Snapshot:
    rows: List[Tuple[int, str]]
    later: int
    turn: str

    def changed(self, rows: List[Row], decision: Decision, turn: str) -> bool:
        if decision.action not in ("confirm", "rollback") or decision.later != self.later or turn not in ("", self.turn):
            return True
        now = _stamps(rows)
        if now[:len(self.rows)] != self.rows:
            return True
        return len(now) > len(self.rows) and (not turn or not decision.row_id)


def take(rows: List[Row], decision: Decision, turn: str) -> Snapshot:
    return Snapshot(_stamps(rows), decision.later, turn)


async def rollback(edit: Edit, seen: Snapshot, running: Optional[Running], turn: str, session) -> bool:
    """Carry out a rollback. Every step that can fail comes before the edited text runs, and whichever
    fails, the author hears of it once and the session is released. A command such as /stop can take the
    session over during any await; the edited text then never runs."""
    async def give_way(rewound: bool) -> bool:
        await session.drop()
        await session.say(taken_text(rewound))
        await session.release()
        return False

    async def refuse(text) -> bool:
        if session.taken():
            return await give_way(False)
        await session.say(text(session.interrupted))
        await session.release()
        return False

    try:
        await session.stop()
        if session.taken():
            return await give_way(False)
        decision = decide(edit, rows := await session.load(), running)
        if session.taken() or seen.changed(rows, decision, turn):
            return await refuse(changed_text)
        await session.settle(removed(rows, decision.row_id, edit.message_id))
        if session.taken():
            await session.restore()
            return await give_way(False)
        if decision.row_id:
            try:
                await session.rewind(decision.row_id)
            except Exception:
                await session.restore()
                raise
    except Exception:
        logger.warning("Could not roll back to edited message %s", edit.message_id, exc_info=True)
        return await refuse(failed_text)
    if session.taken():
        return await give_way(True)
    await session.say(done_text(decision.tools))
    if session.taken():
        return await give_way(True)
    session.run()  # not awaited: nothing may come between the last look at who owns the session and this
    return True


def confirm_text(later: int, tools: bool) -> str:
    text = (f"This removes {later} later {'message' if later == 1 else 'messages'} and the replies from the "
            "conversation, then runs your edited message.")
    return text + (" Actions already taken are not undone." if tools else "")


def done_text(tools: bool) -> str:
    return "Rolled back to your edited message." + (
        " Actions taken by the removed replies were not undone." if tools else "")


def explain_text(reason: str) -> str:
    return (f"Your edit was not applied: {_EXPLANATIONS[reason]}, so the conversation cannot be rolled back to it. "
            "Nothing was changed.")


def changed_text(stopped: bool) -> str:
    return ("The conversation changed after your edit, so nothing was rolled back. Edit the message again to retry."
            + (_STOPPED if stopped else ""))


def failed_text(stopped: bool) -> str:
    return ("The conversation could not be rolled back, so your edited message was not run."
            + (_STOPPED if stopped else ""))


def taken_text(rewound: bool) -> str:
    return ("A newer command took over, so your edited message was not run."
            + (" The conversation was already rolled back, so send the message again if you still want it."
               if rewound else ""))
