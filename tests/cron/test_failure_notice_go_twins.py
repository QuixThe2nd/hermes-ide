"""Shared-contract parity for the cron failure-notice Go twins.

Each failure-notice decision has a canonical Go twin under ``internal/<name>``
with a shared table (``internal/<name>/testdata/cases.json``); the Python twin
the scheduler executes must render the identical decision for every table row.
Rows are piped through the Python twin directly and, when a Go toolchain is
available, through the built ``cmd/<name>`` binary — the Python twin is pinned
against the RUNNING Go implementation, not merely against the table.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]

# name -> (python twin module, python decide function, wire field the twin's
# scalar decision is wrapped in). Each twin's contract is one
# internal/<name>/testdata/cases.json table of {"name", "input", "expect"}.
_TWINS = (
    ("cronfailureping", "cron.failure_mention", "failure_notice_mention_user_id",
     "mention_user_id"),
    ("cronrunsagain", "cron.scheduler_failure_copy", "runs_again", "runs_again"),
)


def _shared_cases(name: str):
    table = _REPO / "internal" / name / "testdata" / "cases.json"
    return json.loads(table.read_text(encoding="utf-8"))["cases"]


def _python_decide(twin, case: dict) -> dict:
    module = __import__(twin[1], fromlist=[twin[2]])
    result = getattr(module, twin[2])(**case["input"])
    if isinstance(result, dict):
        return result
    # Twins whose decision is a bare scalar render the single-field decision
    # object the Go twin emits on the wire.
    return {twin[3]: result}


@pytest.fixture(scope="session")
def go_binaries(tmp_path_factory):
    """Build each twin's cmd binary once per session; entries are None where
    no Go toolchain exists (deployments decide with the Python module; the Go
    half is the canonical reference, pinned wherever a toolchain is present)."""
    go = shutil.which("go")
    out = {}
    for name, *_ in _TWINS:
        binary = None
        if go is not None:
            binary = tmp_path_factory.mktemp(f"twin-{name}") / name
            subprocess.run(
                [go, "build", "-o", str(binary), f"./cmd/{name}"],
                cwd=_REPO / "internal" / name,
                check=True,
            )
        out[name] = str(binary) if binary else None
    return out


def _go_decide(binary: str, case: dict) -> dict:
    proc = subprocess.run(
        [binary], input=json.dumps(case["input"]), capture_output=True, text=True, check=True,
    )
    return json.loads(proc.stdout)


def _all_cases():
    return [(twin, case) for twin in _TWINS for case in _shared_cases(twin[0])]


def _case_id(v):
    return v[0] if isinstance(v, tuple) else v["name"]


@pytest.mark.parametrize("twin,case", _all_cases(), ids=_case_id)
def test_python_twin_matches_shared_table(twin, case):
    assert _python_decide(twin, case) == case["expect"]


@pytest.mark.parametrize("twin,case", _all_cases(), ids=_case_id)
def test_python_twin_matches_the_running_go_binary(twin, case, go_binaries):
    binary = go_binaries[twin[0]]
    if binary is None:
        pytest.skip("no Go toolchain on PATH")
    assert _go_decide(binary, case) == _python_decide(twin, case) == case["expect"]
