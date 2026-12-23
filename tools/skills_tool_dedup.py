"""skill_view repeat-view dedup registry: per-task cache of (skill name, file_path) ->
(source path, sha256 content hash). A repeat view of an UNCHANGED file returns a short stub —
the earlier tool result already carries the content verbatim. Cleared via
``reset_skill_view_dedup()`` on context compression, on a committed proactive tool-result
prune (both replace the original content with a one-line marker), and when the gateway
closes a failed turn whose tool rows were dropped from the transcript.
"""

import hashlib
import json
import threading
from typing import Dict

_skill_view_tracker: Dict[str, Dict[tuple, tuple]] = {}
_skill_view_tracker_lock = threading.Lock()
_SKILL_VIEW_DEDUP_CAP = 200

_SKILL_VIEW_DEDUP_MESSAGE = (
    "Skill content unchanged since it was loaded earlier in this "
    "conversation — the earlier skill_view result is still current and "
    "complete. Call skill_view again with reload=true to fetch the full "
    "content (e.g. you cannot find the earlier result, or it was lost to "
    "context compression — after compression a plain call returns the full "
    "content again).")


def _skill_file_hash(src: str) -> str | None:
    """sha256 of the skill file a successful skill_view served, for change detection."""
    try:
        with open(src, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def _skill_view_fingerprint(payload: dict) -> tuple | None:
    """(source path, content hash) of the file a successful skill_view served."""
    if not (src := payload.get("_source_path")):
        return None
    if (digest := _skill_file_hash(src)) is None:
        return None
    return (src, digest)


def _record_skill_view(task_id, name, file_path, payload: dict) -> None:
    """Record a served skill_view so an identical repeat can be deduped."""
    # Never dedup setup-needed views: readiness depends on config/env state that
    # changes without the file changing; the model must see the refreshed status.
    if (not task_id or payload.get("setup_needed")
            or payload.get("readiness_status") == "setup_needed"):
        return
    if (fp := _skill_view_fingerprint(payload)) is None:
        return
    key = (str(payload.get("name") or name), file_path or "")
    with _skill_view_tracker_lock:
        cache = _skill_view_tracker.setdefault(str(task_id), {})
        cache[key] = fp
        while len(cache) > _SKILL_VIEW_DEDUP_CAP:  # FIFO eviction
            del cache[next(iter(cache))]


def _check_skill_view_dedup(task_id, name, file_path) -> str | None:
    """Dedup stub when this exact skill file was already served to this task and
    is unchanged on disk; None otherwise."""
    if not task_id:
        return None
    n = str(name)
    with _skill_view_tracker_lock:
        if not (cache := _skill_view_tracker.get(str(task_id))):
            return None
        # Record key is the RESOLVED name; match raw and resolved forms so
        # 'category/skill' and bare-name views coalesce.
        for key, (src, digest) in list(cache.items()):
            rec_name, rec_fp = key
            if rec_fp != (file_path or "") or (
                    rec_name != n and not n.endswith("/" + rec_name)
                    and not rec_name.endswith("/" + n) and n.split(":")[-1] != rec_name):
                continue
            if _skill_file_hash(src) != digest:
                cache.pop(key, None)
                return None
            return json.dumps({
                "success": True, "status": "unchanged", "already_loaded": True,
                "dedup": True, "content_returned": False, "name": rec_name,
                "file": file_path or "SKILL.md", "content_hash": digest,
                "message": _SKILL_VIEW_DEDUP_MESSAGE}, ensure_ascii=False)
    return None


def reset_skill_view_dedup(task_id: str | None = None) -> None:
    """Clear the dedup cache (all tasks when task_id is None); called on context compression and failed-turn close."""
    with _skill_view_tracker_lock:
        if task_id is None:
            _skill_view_tracker.clear()
        else:
            _skill_view_tracker.pop(str(task_id), None)
