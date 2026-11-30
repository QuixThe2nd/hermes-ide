"""The owner-ping decision for hermes_starts — the Python twin of
``internal/inboxping``.

Who gets mentioned when the agent opens a new inbox conversation, and when
the opening must be refused instead. This module is what the runtime decides
with; the Go package is the canonical reference (deployments carry no Go
toolchain), and
``tests/plugins/hermes_starts/test_inbox_ping_contract.py`` pins the two
byte-for-byte over ``internal/inboxping/testdata/cases.json``. The contract
itself is spelled out in the Go package doc: the ping target is always the
bot's Discord application owner (``team.owner_user_id`` for team-owned apps,
never the team pseudo-user), a failed live lookup falls back to the persisted
owner with a warning or refuses, the configured ``mention_user_id`` survives
only as an extra target, and targets are ordered owner-first with a
newline-terminated mention prefix.

HTTP, state I/O and the Discord calls stay in the plugin; everything here is
a pure function of its arguments.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

__all__ = ["decide_ping"]


def _snowflake(raw: Any) -> str:
    """A normalized Discord snowflake, or "": trimmed, ASCII digits only."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value or not value.isascii() or not value.isdigit():
        return ""
    return value


def _string_field(mapping: Any, key: str) -> str:
    """A string map value, treating wrong JSON types as absent."""
    if not isinstance(mapping, dict):
        return ""
    value = mapping.get(key)
    return value if isinstance(value, str) else ""


def _live_owner(lookup_ok: bool, application: Optional[Dict[str, Any]]) -> str:
    """The owner from a successful lookup, or "".

    A team object owns the verdict entirely when present: a team-owned app's
    top-level owner is the team's pseudo-user, so an unusable
    ``team.owner_user_id`` means "no live owner", never "fall back to the
    pseudo-user".
    """
    if not lookup_ok or not isinstance(application, dict):
        return ""
    if "team" in application and application["team"] is not None:
        team = application["team"]
        if not isinstance(team, dict):
            return ""
        return _snowflake(team.get("owner_user_id"))
    return _snowflake(_string_field(application.get("owner"), "id"))


def _failure_reason(lookup_ok: bool, lookup_error: str) -> str:
    """Why no live owner was resolved, for warnings and refusals."""
    if lookup_ok:
        return "the application response carried no usable owner"
    reason = str(lookup_error or "").strip()
    return reason or "unknown error"


def _allow(owner: str, source: str, extra_id: str, warning: str) -> Dict[str, Any]:
    """The owner-first decision: the configured extra target rides along
    only when it is a valid snowflake that differs from the owner."""
    targets: List[str] = [owner]
    extra = _snowflake(extra_id)
    if extra and extra != owner:
        targets.append(extra)
    return {
        "ok": True,
        "owner": owner,
        "owner_source": source,
        "targets": targets,
        "prefix": " ".join(f"<@{target}>" for target in targets) + "\n",
        "warning": warning,
        "refusal": "",
    }


def decide_ping(
    *,
    lookup_ok: bool,
    lookup_error: str = "",
    application: Optional[Dict[str, Any]] = None,
    persisted_owner: str = "",
    extra_id: str = "",
) -> Dict[str, Any]:
    """Resolve the ping plan for one start.

    Keys are always present: ``ok``, ``owner``, ``owner_source`` ("live" |
    "persisted" | ""), ``targets``, ``prefix``, ``warning``, ``refusal``.
    """
    owner = _live_owner(lookup_ok, application)
    if owner:
        return _allow(owner, "live", extra_id, "")
    reason = _failure_reason(lookup_ok, lookup_error)
    persisted = _snowflake(persisted_owner)
    if not persisted:
        return {
            "ok": False,
            "owner": "",
            "owner_source": "",
            "targets": [],
            "prefix": "",
            "warning": "",
            "refusal": (
                f"could not determine the bot owner's Discord user id ({reason}); "
                "refusing to post the start without the owner ping"
            ),
        }
    return _allow(
        persisted,
        "persisted",
        extra_id,
        f"bot owner lookup failed ({reason}); using the persisted owner {persisted}",
    )
