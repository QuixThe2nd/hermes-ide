"""Shared-contract parity for cron failure-notice decisions and copy.

``internal/cronfailnotice`` (Go contract twin, fork policy's Go twin of the pure
decisions) and ``cron/scheduler_failure_copy.py`` (the module the runtime
executes) must decide and compose identically: inner-error precedence (a 429
wrapping a ``model_not_found`` verdict is the inner error, while Python's own
ModuleNotFoundError is NOT), fallback-chain exhaustion, the rerun promise (a
finished one-shot must not be promised a "next scheduled time"), the owner
mention, the status/type rebuild, the backup-provider phrase, the per-reason
action table, and the notice bodies. The shared table
(``internal/cronfailnotice/testdata/notice_cases.json``) is replayed through the
real Python functions and — when a Go toolchain is available — through the
built ``cmd/cronfailnotice`` binary, so Python == table == Go. Production Python
never shells out to the binary.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

import cron.scheduler_failure_copy as sfc

_REPO = Path(__file__).resolve().parents[2]
_TABLE = _REPO / "internal" / "cronfailnotice" / "testdata" / "notice_cases.json"
_GO_DIR = _REPO / "internal" / "cronfailnotice"


def _shared_cases():
    return json.loads(_TABLE.read_text(encoding="utf-8"))


def _python_outputs(case: dict) -> dict:
    """Replay one shared-table case through the Python twin (same field names
    the Go twin's cmd/cronfailnotice emits)."""
    text = case.get("error", "")
    job_id = case.get("job_id", "")
    job_name = case.get("job_name", "")
    home = case.get("home", "")
    reason = case.get("reason", "")
    will_run_again = sfc.will_run_again(
        case.get("kind"), case.get("times"), case.get("completed", 0))
    chain_exhausted = sfc.proxy_fallback_chain_exhausted(text)
    backup_phrase = sfc.backup_phrase(chain_exhausted, case.get("chain_configured", False))
    status = sfc._HTTP_STATUS_IN_TEXT.search(text)
    leading = sfc._LEADING_EXC_TYPE.match(text)
    notice = ""
    if case.get("cause"):
        notice = sfc.provider_failure_notice(
            job_name, job_id, reason, backup_provider_phrase=backup_phrase,
            will_run_again=will_run_again, chain_exhausted=chain_exhausted) or ""
    # The output-dir display path is environment-dependent (profile-aware
    # display_hermes_home); the contract pins the composition, so the replay
    # normalizes that slot to the case's home.
    def _normalize(body: str) -> str:
        if not home:
            return ""
        return body.replace(
            sfc.cron_output_dir_display(job_id), f"{home}/cron/output/{job_id}/")

    return {
        "inner_model_not_found": sfc.inner_model_not_found(text),
        "fallback_chain_exhausted": chain_exhausted,
        "will_run_again": will_run_again,
        "owner_mention": sfc.owner_mention_prefix(case.get("platform"), case.get("user_id")),
        "http_status": int(status.group(1)) if status else None,
        "leading_exc": leading.group(1) if leading else "",
        "backup_phrase": backup_phrase,
        "rerun_line": sfc.rerun_line(job_id, will_run_again),
        "transient": reason in sfc._TRANSIENT_REASONS,
        "action": sfc.provider_failure_action(reason, job_id, None),
        "notice": notice,
        "generic_notice": _normalize(sfc.generic_failure_notice(
            job_name, job_id, case.get("cleaned_error", ""))),
        "script_timeout_notice": _normalize(sfc.script_timeout_notice(job_name, job_id)),
        "inactivity_notice": _normalize(sfc.inactivity_notice(job_name, job_id)),
        "blocked_config_notice": sfc.blocked_config_notice(
            job_name, case.get("block_reason", "")),
    }


@pytest.fixture(scope="session")
def go_cronfailnotice(tmp_path_factory):
    """Build cmd/cronfailnotice once per session; None when no Go toolchain."""
    if shutil.which("go") is None:
        return None
    binary = tmp_path_factory.mktemp("cronfailnotice", numbered=True) / "cronfailnotice"
    build = subprocess.run(
        ["go", "build", "-o", str(binary), "./cmd/cronfailnotice"],
        cwd=_GO_DIR,
        capture_output=True,
        text=True,
        timeout=300,
    )
    if build.returncode != 0:
        pytest.fail(f"go build cmd/cronfailnotice failed:\n{build.stderr}")
    return str(binary)


@pytest.mark.parametrize("case", _shared_cases(), ids=lambda c: c["name"])
def test_python_decisions_match_the_shared_table(case):
    outputs = _python_outputs(case)
    for key, want in case["want"].items():
        assert outputs[key] == want, f"{key}: python={outputs[key]!r} want={want!r}"


def test_go_binary_decisions_match_python_and_the_table(go_cronfailnotice):
    if go_cronfailnotice is None:
        pytest.skip("no Go toolchain available")
    run = subprocess.run(
        [go_cronfailnotice],
        input=_TABLE.read_text(encoding="utf-8"),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    outputs = json.loads(run.stdout)
    cases = _shared_cases()
    assert len(outputs) == len(cases)
    for case, got in zip(cases, outputs):
        python = _python_outputs(case)
        for key, want in case["want"].items():
            assert got[key] == want, f"{case['name']}.{key}: go={got[key]!r} want={want!r}"
            assert python[key] == want, f"{case['name']}.{key}: python={python[key]!r} want={want!r}"
