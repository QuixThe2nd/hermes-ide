"""Regression: _generate_pyproject must be idempotent when the process's
paths.repo_root() is itself a previously generated workspace root.

Live failure (gateway boot, 2026-12-01): the gateway venv runs from a
generated pm workspace whose pyproject.toml already ends with the
[tool.uv.workspace] block this module appends. step_provision_runtimes ->
sync_venv -> build_root re-read that file as the "core" text and appended
the block a SECOND time, so `uv lock` died on TOML "duplicate key".
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

import pm.workspace as ws
from pm.package import InstallError

CORE_PYPROJECT = (
    "[project]\n"
    'name = "hermes-agent"\n'
    'version = "0.1.0"\n'
    'requires-python = ">=3.11"\n'
    'dependencies = ["httpx==0.28.1"]\n'
    "\n"
    "[tool.ruff]\n"
    'target-version = "py311"\n'
)


@pytest.fixture
def core(tmp_path, monkeypatch):
    core = tmp_path / "core"
    core.mkdir()
    (core / "pyproject.toml").write_text(CORE_PYPROJECT, encoding="utf-8")
    monkeypatch.setattr(ws.paths, "repo_root", lambda: core)
    return core


@pytest.fixture
def member(tmp_path):
    plug = tmp_path / "plugins" / "plug-a"
    plug.mkdir(parents=True)
    (plug / "pyproject.toml").write_text(
        "[project]\nname = \"plug-a\"\nversion = \"0.1.0\"\n"
        'requires-python = ">=3.11"\ndependencies = ["rich==13.9.4"]\n',
        encoding="utf-8",
    )
    return plug


def test_generate_from_generated_root_is_idempotent(core, member, tmp_path, monkeypatch):
    root_one = tmp_path / "ws-one"
    ws._generate_pyproject([member], root_one)
    first = (root_one / "pyproject.toml").read_text(encoding="utf-8")

    # Second pass from the GENERATED root's own view: repo_root() resolves
    # to root_one, so its pyproject (already carrying the workspace block)
    # is the "core" text — the live failure's shape. A sibling root keeps
    # the workspace-must-not-replace-core guard intact while exercising the
    # same core_text path.
    monkeypatch.setattr(ws.paths, "repo_root", lambda: root_one)
    root_two = tmp_path / "ws-two"
    ws._generate_pyproject([member], root_two)
    second = (root_two / "pyproject.toml").read_text(encoding="utf-8")

    parsed = tomllib.loads(second)
    assert second.count("[tool.uv.workspace]") == 1
    assert parsed["tool"]["uv"]["workspace"]["members"] == [
        ws._member_rel(root_two, member)
    ]
    assert second == first


def test_generate_with_no_members_has_no_workspace_block(core, member, tmp_path, monkeypatch):
    root = tmp_path / "ws"
    ws._generate_pyproject([], root)
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    parsed = tomllib.loads(text)
    assert "[tool.uv.workspace]" not in text
    assert parsed["project"]["name"] == "hermes-agent"

    # Regenerating with zero members from a root that HAD a block must
    # shrink back to zero blocks, not preserve the stale one.
    root_one = tmp_path / "ws-one"
    ws._generate_pyproject([member], root_one)
    assert "[tool.uv.workspace]" in (root_one / "pyproject.toml").read_text()
    monkeypatch.setattr(ws.paths, "repo_root", lambda: root_one)
    root_two = tmp_path / "ws-two"
    ws._generate_pyproject([], root_two)
    shrunk = (root_two / "pyproject.toml").read_text(encoding="utf-8")
    tomllib.loads(shrunk)
    assert "[tool.uv.workspace]" not in shrunk


def test_foreign_workspace_block_fails_closed(core, member, tmp_path):
    """A trailing [tool.uv.workspace] block carrying content this module
    never writes is hand-edited or foreign: refuse to rewrite it rather
    than silently dropping the keys."""
    text = (core / "pyproject.toml").read_text(encoding="utf-8")
    (core / "pyproject.toml").write_text(
        text + '\n[tool.uv.workspace]\nmembers = ["x"]\nexclude = ["y"]\n',
        encoding="utf-8",
    )
    with pytest.raises(InstallError):
        ws._generate_pyproject([member], tmp_path / "ws")


def test_real_core_pyproject_round_trip(tmp_path, monkeypatch):
    """The repo's real core pyproject bytes as input: generate twice, the
    second time from the generated root's own view; one block, parses,
    byte-identical. _copy_core_inputs is stubbed — this test's contract is
    the generated pyproject TEXT, and copying the real package trees into
    tmp would be slow for no extra coverage of it."""
    real_repo = Path(ws.__file__).resolve().parent.parent
    monkeypatch.setattr(ws.paths, "repo_root", lambda: real_repo)
    monkeypatch.setattr(ws, "_copy_core_inputs", lambda source, destination: None)

    plug = tmp_path / "plugins" / "plug-a"
    plug.mkdir(parents=True)
    (plug / "pyproject.toml").write_text(
        "[project]\nname = \"plug-a\"\nversion = \"0.1.0\"\n"
        'requires-python = ">=3.11"\ndependencies = ["rich==13.9.4"]\n',
        encoding="utf-8",
    )

    root_one = tmp_path / "ws-one"
    ws._generate_pyproject([plug], root_one)
    first = (root_one / "pyproject.toml").read_text(encoding="utf-8")
    tomllib.loads(first)
    assert first.count("[tool.uv.workspace]") == 1

    monkeypatch.setattr(ws.paths, "repo_root", lambda: root_one)
    root_two = tmp_path / "ws-two"
    ws._generate_pyproject([plug], root_two)
    second = (root_two / "pyproject.toml").read_text(encoding="utf-8")
    parsed = tomllib.loads(second)
    assert second.count("[tool.uv.workspace]") == 1
    assert parsed["tool"]["uv"]["workspace"]["members"] == [
        ws._member_rel(root_two, plug)
    ]
    assert second == first
