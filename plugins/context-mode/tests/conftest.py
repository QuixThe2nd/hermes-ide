"""Test environment for the context-mode bridge plugin.

The plugin lives in ``plugins/context-mode/`` and imports repo packages
(``gateway.gobuild``, ``plugins.plugin_storage``), so the worktree root has to
be importable when pytest runs from anywhere. ``HERMES_HOME`` is redirected so
``plugin_data_dir`` never touches the real profile.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_WORKTREE_ROOT = Path(__file__).resolve().parents[3]
if str(_WORKTREE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKTREE_ROOT))


@pytest.fixture(autouse=True)
def _isolated_hermes_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home
