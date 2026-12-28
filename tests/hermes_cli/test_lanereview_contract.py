"""Contract: the Python lane-review twin (``hermes_cli/lanereview.py``) answers
exactly like the Go core (``internal/lanereview``) on every shared-table case
(``testdata/cases.json``): reviewer slot parsing and verdict extraction. The
Go binary is built once per session; without a Go toolchain the table still
runs against the twin alone."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from hermes_cli.lanereview import build_prompt, parse_slot, parse_verdict

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CASES = _REPO_ROOT / "internal" / "lanereview" / "testdata" / "cases.json"
_GO_DIR = _REPO_ROOT / "internal" / "lanereview"
_REQUIRED_SECTIONS = ("parse_slot", "parse_verdict")


def _load_table():
    doc = json.loads(_CASES.read_text())
    for section in _REQUIRED_SECTIONS:
        assert doc.get(section), f"shared lanereview table missing {section}"
    return doc


@pytest.fixture(scope="session")
def lanereview_bin(tmp_path_factory):
    if shutil.which("go") is None:
        pytest.skip("no Go toolchain")
    binary = tmp_path_factory.mktemp("lanereview") / "lanereview"
    build = subprocess.run(
        ["go", "build", "-o", str(binary), "./cmd/lanereview"],
        cwd=_GO_DIR, capture_output=True, text=True,
    )
    if build.returncode != 0:
        pytest.fail(f"go build failed:\n{build.stderr}")
    return binary


def _go_answer(binary, request):
    proc = subprocess.run(
        [str(binary)], input=json.dumps(request), capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("case", _load_table()["parse_slot"], ids=lambda c: c["name"])
def test_parse_slot_twin_matches_shared_table(case):
    slot, ok = parse_slot(case["raw"])
    assert (slot if ok else None) == case["want"]


@pytest.mark.parametrize("case", _load_table()["parse_verdict"], ids=lambda c: c["name"])
def test_parse_verdict_twin_matches_shared_table(case):
    status, detail = parse_verdict(case["text"])
    assert {"status": status, "detail": detail} == case["want"]


@pytest.mark.parametrize("case", _load_table()["parse_slot"], ids=lambda c: c["name"])
def test_parse_slot_binary_matches_twin(lanereview_bin, case):
    slot, ok = parse_slot(case["raw"])
    assert _go_answer(lanereview_bin, {"op": "parse_slot", "raw": case["raw"]}) == (
        slot if ok else None
    )


@pytest.mark.parametrize("case", _load_table()["parse_verdict"], ids=lambda c: c["name"])
def test_parse_verdict_binary_matches_twin(lanereview_bin, case):
    status, detail = parse_verdict(case["text"])
    assert _go_answer(lanereview_bin, {"op": "parse_verdict", "text": case["text"]}) == {
        "status": status, "detail": detail,
    }


@pytest.mark.parametrize("read_repo", [False, True])
def test_build_prompt_binary_matches_twin(lanereview_bin, read_repo):
    request = {
        "op": "build_prompt", "task": "Fix the panel", "report": "Done.",
        "read_repo": read_repo,
    }
    assert _go_answer(lanereview_bin, request) == build_prompt(
        request["task"], request["report"], read_repo
    )
