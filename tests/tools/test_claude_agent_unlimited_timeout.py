"""Regression: Claude Code delegations have no one-hour wall-clock ceiling.

A positive timeout_seconds is honored after the 60-second minimum — values
above the removed 3600-second cap reach the runner as requested. 0,
negative, and invalid values remain unlimited (0); no wall-clock timer is
armed for them.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    return workdir


@pytest.fixture
def fake_binary(tmp_path: Path) -> Path:
    binary = tmp_path / "claude-glm"
    binary.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n")
    binary.chmod(0o755)
    return binary


def test_clamp_honors_positive_timeout_above_one_hour():
    from tools.claude_agent_tool import (
        MIN_TIMEOUT_SECONDS,
        _clamp_timeout_seconds,
    )

    # The bug: these previously clamped down to the 3600-second ceiling.
    assert _clamp_timeout_seconds(3601) == 3601
    assert _clamp_timeout_seconds(7200) == 7200
    assert _clamp_timeout_seconds(99999) == 99999
    # Unchanged behavior around the floor and the unlimited sentinels.
    assert _clamp_timeout_seconds(59) == MIN_TIMEOUT_SECONDS
    assert _clamp_timeout_seconds(0) == 0
    assert _clamp_timeout_seconds(-5) == 0
    assert _clamp_timeout_seconds("garbage") == 0
    assert _clamp_timeout_seconds(None) == 0


def test_dispatch_reaches_runner_with_timeout_above_one_hour(
    monkeypatch, repo, fake_binary,
):
    from tools import claude_agent_tool

    monkeypatch.setattr(
        "tools.claude_agent_tool.resolve_claude_binary",
        lambda model=None: str(fake_binary),
    )
    captured = {}

    def fake_run_and_stream(cmd, **kwargs):
        captured["timeout_seconds"] = kwargs["timeout_seconds"]
        return (
            None,
            "unused-log-path",
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "Done.",
                }
            )
            + "\n",
            0.1,
            0,
        )

    monkeypatch.setattr(
        "tools.claude_agent_tool._run_and_stream", fake_run_and_stream
    )

    result = json.loads(
        claude_agent_tool.delegate_claude_agent(
            task="x", workdir=str(repo), timeout_seconds=7200
        )
    )
    assert result["success"] is True
    assert captured["timeout_seconds"] == 7200
