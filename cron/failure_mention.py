"""Python twin of ``internal/cronfailureping``: whether a cron FAILURE-lane
notice mentions the job's origin user so the platform actually notifies them.

The Go twin owns the canonical decision (shared table:
``internal/cronfailureping/testdata/cases.json``); this module is the thin
caller the scheduler executes. Contract — shared byte-for-byte with the Go
twin:

- Only the failure lane pings; a successful run's delivery never gains a
  mention.
- The ping target is the job's origin user, only when the delivery target
  sits on the SAME platform as the origin (a user id is meaningless across
  platforms; comparison is case-insensitive).
- No origin user id, no origin/target platform, or a cross-platform target:
  no mention, the notice delivers unchanged.
- The id passes through verbatim (whitespace-trimmed): id SHAPE validation
  is the receiving adapter's business (Discord snowflakes are numeric,
  Matrix ids are not), never this layer's.
"""

from __future__ import annotations


def failure_notice_mention_user_id(
    *, for_failure: bool, target_platform: str, origin_platform: str = "",
    origin_user_id: object = None,
) -> str:
    """The user id a failure notice must mention, ``""`` for no mention."""
    if not for_failure:
        return ""
    uid = str(origin_user_id or "").strip()
    if not uid or not target_platform or not origin_platform:
        return ""
    if str(target_platform).lower() != str(origin_platform).lower():
        return ""
    return uid
