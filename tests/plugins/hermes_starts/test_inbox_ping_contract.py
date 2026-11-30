"""Shared-contract parity for the hermes_starts owner-ping decision.

``plugins/hermes_starts/owner.py`` is the Python twin the runtime decides
with; ``internal/inboxping`` is the canonical Go twin. Both consume the same
input (the ``GET /applications/@me`` payload or a lookup-failed marker, the
persisted owner, and the configured extra id) and must render the identical
decision — owner, ordered targets, anchor prefix, warning, or refusal. The
shared table (``internal/inboxping/testdata/cases.json``) pins every branch
of the contract: this test runs each row through the Python twin and, when a
Go toolchain is available, through the built ``cmd/inboxping`` binary.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
_TABLE = _REPO / "internal" / "inboxping" / "testdata" / "cases.json"
_TWIN = _REPO / "plugins" / "hermes_starts" / "owner.py"
_MODULE_NAME = "hermes_starts_owner_under_test"


def _load_twin():
    """Load the Python twin by path: it must stay dependency-free enough to
    run without importing the plugin package."""
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, _TWIN)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules.pop(_MODULE_NAME, None)
    sys.modules[_MODULE_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


def _shared_cases():
    return json.loads(_TABLE.read_text(encoding="utf-8"))["cases"]


def _python_decide(case: dict) -> dict:
    twin = _load_twin()
    return twin.decide_ping(**case["input"])


def _go_binary(tmp_path_factory) -> str | None:
    """Build cmd/inboxping once per session; None when no Go toolchain."""
    go = shutil.which("go")
    if go is None:
        return None
    binary = tmp_path_factory.mktemp("inboxping") / "inboxping"
    subprocess.run(
        [go, "build", "-o", str(binary), "./cmd/inboxping"],
        cwd=_REPO / "internal" / "inboxping",
        check=True,
    )
    return str(binary)


@pytest.fixture(scope="session")
def go_inboxping(tmp_path_factory) -> str | None:
    return _go_binary(tmp_path_factory)


def _go_decide(binary: str, case: dict) -> dict:
    proc = subprocess.run(
        [binary],
        input=json.dumps(case["input"]),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


@pytest.mark.parametrize("case", _shared_cases(), ids=lambda case: case["name"])
def test_python_twin_matches_shared_table(case):
    assert _python_decide(case) == case["expect"]


@pytest.mark.parametrize("case", _shared_cases(), ids=lambda case: case["name"])
def test_python_twin_matches_the_running_go_binary(case, go_inboxping):
    """The real Go binary renders the same decision: Python twin == Go twin.

    Skipped (not failed) where no Go toolchain exists — the same posture as
    the servingidentity contract test — because deployments decide with the
    Python module; the Go half is the canonical reference, pinned wherever a
    toolchain is present (CI, dev machines).
    """
    if go_inboxping is None:
        pytest.skip("no Go toolchain on PATH")
    assert _go_decide(go_inboxping, case) == _python_decide(case) == case["expect"]
