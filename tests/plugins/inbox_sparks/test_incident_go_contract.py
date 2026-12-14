"""Contract test pinning the Python consumer against the RUNNING Go helper.

Every case in ``testdata/cases.json`` is piped through the built
``cmd/incidentwake`` binary (via ``gateway/gobuild.py``), and
``plugins/inbox_sparks`` must produce the byte-identical decision for the
same input — the Python side never re-implements normalization, redaction,
identity or the cooldown verdict, it only adapts (journal load/persist,
profile secrets) around the helper. The strict expect-shape assertions live
in the Go suite (``incidentwake_test.go``); Python asserts parity only.

Skipped when no Go toolchain is available (deployments carry none); CI runs
it.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
CASES = REPO_ROOT / "internal" / "incidentwake" / "testdata" / "cases.json"

pytestmark = pytest.mark.skipif(shutil.which("go") is None, reason="no Go toolchain")


@pytest.fixture(scope="module")
def helper_binary(tmp_path_factory):
    from gateway import gobuild

    resolver = gobuild.HelperBinary(
        module="incidentwake",
        sources=("incidentwake.go", "cmd/incidentwake/main.go"),
        build_target="./cmd/incidentwake",
        cache_dir=f"incidentwake-test-{tmp_path_factory.mktemp('cache').name}",
        binary_stem="incidentwake",
        label="incident wake decision test helper",
        failure_hint="contract test cannot run",
    )
    binary = resolver.resolve()
    assert binary, "incidentwake helper failed to build"
    return binary


@pytest.fixture
def inbox_sparks_module(tmp_path, monkeypatch):
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    module_name = "inbox_sparks_plugin_contract_test"
    sys.modules.pop(module_name, None)
    spec = importlib.util.spec_from_file_location(
        module_name, REPO_ROOT / "plugins" / "inbox_sparks" / "__init__.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_python_consumer_matches_go_helper_case_by_case(helper_binary, inbox_sparks_module):
    from agent.redact import register_vault_redaction_value

    for case in json.loads(CASES.read_text(encoding="utf-8")):
        request = dict(case["request"])
        journal = request.pop("journal", [])
        # The consumer feeds the helper profile-scoped secret literals the
        # wire event itself never carries; the case models that as
        # extra_secrets. Registering the same values mirrors production
        # (vault/scoped env collection) so both sides see the same scrub set.
        for secret in request.get("extra_secrets", []):
            register_vault_redaction_value(secret)
        run = subprocess.run(
            [helper_binary], input=json.dumps({**request, "journal": journal}),
            capture_output=True, text=True, timeout=10,
        )
        assert run.returncode == 0, run.stderr
        expected = json.loads(run.stdout)
        actual = inbox_sparks_module._plan_gateway_failure_wake(
            {
                "platform": request.get("platform", ""),
                "error_code": request.get("error_code", ""),
                "error_message": request.get("error_message", ""),
                "retryable": request.get("retryable", False),
            },
            {"journal": journal, "cooldown_seconds": request.get("cooldown_seconds", 0),
             "now": request.get("now", 0)},
        )
        assert actual["action"] == expected["action"], (
            f"case {case.get('name', '?')}: python={actual['action']} go={expected['action']}"
        )
        assert actual["identity"] == expected["identity"], f"case {case.get('name', '?')}"
        if expected["action"] == "wake":
            assert actual["redacted_message"] == expected["redacted_message"], (
                f"case {case.get('name', '?')}"
            )
