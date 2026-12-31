"""Uninstall removes the command launchers from every directory the installer writes them to."""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import uninstall


@pytest.fixture
def termux_bin(tmp_path, monkeypatch) -> Path:
    """A Termux ``$PREFIX/bin``; the real /usr/local/bin is kept out of reach."""
    home = tmp_path / "home"
    prefix = tmp_path / "com.termux" / "usr"
    (prefix / "bin").mkdir(parents=True)
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("PREFIX", str(prefix))
    real_dirs = uninstall._node_symlink_candidate_dirs()
    monkeypatch.setattr(uninstall, "_node_symlink_candidate_dirs",
                        lambda: [d for d in real_dirs if d.is_relative_to(tmp_path)])
    return prefix / "bin"


def test_termux_launchers_are_removed(termux_bin):
    for name in ("hermes", "hermes-agent"):
        (termux_bin / name).write_text('#!/bin/sh\nexec "/data/hermes-agent/venv/bin/python" "$@"\n', encoding="utf-8")
    foreign = termux_bin / "vim"
    foreign.write_text("#!/bin/sh\n", encoding="utf-8")

    uninstall.remove_wrapper_script()

    assert sorted(p.name for p in termux_bin.iterdir()) == ["vim"]
