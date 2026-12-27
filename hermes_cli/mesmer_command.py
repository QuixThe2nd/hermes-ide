"""The ``mesmer`` command: a link beside every ``hermes`` launcher that starts this install.

A relative ``mesmer -> hermes`` symlink runs whatever ``hermes`` runs, with the same arguments and
exit code, in every launcher layout, and keeps working when ``hermes`` itself is repaired.
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path


def _launches(path: Path, root: Path, depth: int = 3) -> bool:
    """Whether running *path* ends up in the install at *root* (resolved).

    A launcher is a symlink into the install, a script that execs one of its files, or a script
    around such a script (a sudo shim), so ``exec`` lines are followed a few steps.
    """
    try:
        if path.resolve().is_relative_to(root):
            return True
        if not depth or not path.is_file():
            return False
        with path.open(encoding="utf-8", errors="replace") as handle:
            exec_lines = [line for line in handle.read(8192).splitlines() if line.strip().startswith("exec ")]
        targets = [Path(word) for line in exec_lines for word in shlex.split(line) if word.startswith("/")]
    except (OSError, RuntimeError, ValueError):  # unreadable, symlink loop, unbalanced quotes
        return False
    return any(_launches(target, root, depth - 1) for target in targets)


def find_mesmer_gaps(root: Path) -> tuple[list[Path], list[str]]:
    """``(missing, skipped)`` across the launcher dirs whose ``hermes`` starts the install at *root*:
    links that can be created, and a sentence for each ``mesmer`` that belongs to something else."""
    from hermes_cli.uninstall import _node_symlink_candidate_dirs

    root = root.resolve()
    missing: list[Path] = []
    skipped: list[str] = []
    for bin_dir in _node_symlink_candidate_dirs():
        hermes, mesmer = bin_dir / "hermes", bin_dir / "mesmer"
        if not _launches(hermes, root):
            continue
        if not os.path.lexists(mesmer):
            missing.append(mesmer)
        elif not _launches(mesmer, root, depth=0) and os.path.realpath(mesmer) != os.path.realpath(hermes):
            skipped.append(f"{mesmer} already exists and is not this program's command; left it unchanged")
    return missing, skipped


def ensure_mesmer_command(root: Path) -> tuple[list[str], list[str]]:
    """Create the missing links; ``(created paths, sentences for what was skipped)``."""
    missing, skipped = find_mesmer_gaps(root)
    created: list[str] = []
    for mesmer in missing:
        try:
            mesmer.symlink_to("hermes")  # raises rather than replacing a file that appeared meanwhile
            created.append(str(mesmer))
        except OSError as exc:
            skipped.append(f"could not create {mesmer}: {exc.strerror or exc}")
    return created, skipped
