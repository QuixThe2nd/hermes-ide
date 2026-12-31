"""Who still needs the one-time Hermes IDE → Mesmer memory update.

``internal/renamememory`` owns each profile's record and ``gateway/rename_memory.py`` runs the
update. This module runs on every boot, so it stays small: it marks homes that never knew the old
name and carries a finished record into clones.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict

RECORD_DIR = "mesmer_rename"
_SETTLED = frozenset({"fresh", "done", "failed", "removed"})
_SIGNS_OF_USE = ("state.db", "memories/MEMORY.md", "memories/USER.md")


def read_record(home: Path) -> Dict[str, Any]:
    """The profile's record; empty when it has none or it is unreadable (Go then refuses to run)."""
    try:
        record = json.loads((home / RECORD_DIR / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def is_settled(home: Path) -> bool:
    return read_record(home).get("status") in _SETTLED


def mark_fresh(home: Path) -> None:
    """Record that *home* was created after the rename. Never replaces a record."""
    folder = home / RECORD_DIR
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with open(folder / "state.json", "x", encoding="utf-8") as f:
            f.write('{"version": 1, "status": "fresh"}\n')
    except FileExistsError:
        pass


def mark_unused_homes_fresh() -> None:
    """Runs before the first command of a new install can create a session or a memory, so the
    default home may not exist yet. A missing named or managed home is an error, not a new install."""
    from hermes_constants import get_default_hermes_root, get_hermes_home

    root = get_default_hermes_root()
    for home in {root, get_hermes_home()}:
        if not home.is_dir():
            from hermes_cli.config import is_managed
            if home != root or is_managed():
                continue
        if not any((home / sign).exists() for sign in _SIGNS_OF_USE):
            mark_fresh(home)


def carry_to_clone(source: Path, clone: Path) -> None:
    """A clone copies its source's memories, so it is finished exactly when the source is."""
    shutil.rmtree(clone / RECORD_DIR, ignore_errors=True)
    if is_settled(source):
        (clone / RECORD_DIR).mkdir(mode=0o700)
        shutil.copy2(source / RECORD_DIR / "state.json", clone / RECORD_DIR / "state.json")
