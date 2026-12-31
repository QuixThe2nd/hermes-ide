"""Shared-contract parity for the serving-process identity surfaces.

``internal/servingidentity`` (Go, canonical contract statement) and
``gateway/serving_identity.py`` (Python module, what the runtime renders
with) must produce byte-identical runtime notes and status lines. The twin
is pinned against the RUNNING Go implementation, not merely the shared
table: when a Go toolchain is available the real ``cmd/servingidentity``
binary renders every shared-table record (testdata/serving_cases.json) and
the Python output must match it byte for byte.

The table is generated from the Python module's real output; the Go tests
run the same table as a second cross-check, so a wording change on either
side fails BOTH suites unless the table — and therefore both twins — moves.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import gateway.serving_identity as si
import hermes_cli.version_info as vi

_REPO = Path(__file__).resolve().parents[2]
_TABLE = _REPO / "internal" / "servingidentity" / "testdata" / "serving_cases.json"


def _shared_cases():
    return json.loads(_TABLE.read_text(encoding="utf-8"))["cases"]


def _go_binary(tmp_path_factory) -> str | None:
    """Build cmd/servingidentity once per session; None when no Go toolchain."""
    if shutil.which("go") is None:
        return None
    binary = tmp_path_factory.mktemp("servingidentity", numbered=True) / "servingidentity"
    build = subprocess.run(
        ["go", "build", "-o", str(binary), "./cmd/servingidentity"],
        cwd=_REPO / "internal" / "servingidentity",
        capture_output=True, text=True, timeout=300,
    )
    if build.returncode != 0:
        pytest.fail(f"go build cmd/servingidentity failed:\n{build.stderr}")
    return str(binary)


@pytest.fixture(scope="session")
def go_servingidentity(tmp_path_factory) -> str | None:
    return _go_binary(tmp_path_factory)


def _table_runner(snap: dict):
    """Runner stand-in that yields exactly this table snapshot."""
    runner = SimpleNamespace(
        adapters={}, _profile_adapters={},
        _draining=bool(snap.get("draining", False)),
        _restart_requested=bool(snap.get("restart_requested", False)),
        _overlap_successor_pending=bool(snap.get("overlap_successor_pending", False)),
        _overlap_predecessor_pid=snap.get("predecessor_pid") or None,
        _overlap_restart_successor_pid=snap.get("successor_pid") or None,
        _overlap_restart_successor_start_time=snap.get("successor_start_time") or None,
    )
    if snap.get("successor_pid"):
        runner.adapters = {"discord": SimpleNamespace(
            supports_overlap_restart=True,
            _overlap_successor_ready=bool(snap.get("successor_ready", False)))}
    return runner


# Ops whose table expectation is one value (string or dict) rather than a
# line list. The Go binary prints them differently: the scalar ops print a
# bare value, the ack-rewrite op prints JSON.
_VALUE_OPS = ("note", "transition", "record", "owner_guard", "owner_refusal",
              "ack_rewrite", "code_delta_decision", "code_delta_note", "note_eligibility")

# The ack-rewrite op prints JSON (its value is a dict), not a bare scalar.
_BARE_OUTPUT_OPS = tuple(o for o in _VALUE_OPS if o != "ack_rewrite")


def _parse_stored_record(stored):
    """The table's stored record, or None when absent/corrupt — the same
    degrade the runtime's try/except json.loads performs."""
    try:
        parsed = json.loads(stored) if isinstance(stored, str) else None
    except ValueError:
        return None
    return parsed


def _code_identity_lines(request: dict) -> list[str]:
    """Ask the real module each step's question, with that step's stamp and HEAD on disk."""
    lines = []
    with tempfile.TemporaryDirectory() as root, \
            patch.object(vi, "__version__", request["version"]), \
            patch.object(vi, "_run_git", lambda *args: None), \
            patch.object(vi, "_cached_version_info", None), \
            patch.object(vi, "_cached_identity", None):
        head, stamp = Path(root, ".git", "HEAD"), Path(root, "install-stamp.json")
        head.parent.mkdir()
        for step in request["steps"]:
            head.write_text(step["head"] or "", encoding="utf-8")
            stamp.write_text(json.dumps(step.get("stamp")), encoding="utf-8")
            repo_dir = Path(root) if step["head"] else None
            with patch.object(vi, "_resolve_repo_dir", lambda: repo_dir), \
                    patch.object(vi, "_resolve_stamp_file", lambda: stamp):
                if step["ask"] == "identity":
                    got = vi.get_code_identity(refresh=step.get("refresh", False))
                    answer = (got["source"], got["sha"], got["short_sha"], got["version"])
                else:
                    info = vi.get_version_info()
                    answer = (info.source, info.commit, (info.commit or "")[:8], info.base_version)
            lines.append(" ".join(part or "none" for part in answer))
    return lines


def _laid_out(case: dict, root: Path) -> dict:
    """A note_eligibility case with its homes and links made real under *root*."""
    if case["op"] != "note_eligibility":
        return case
    request = case["input"]
    for link, target in sorted(request.get("links", {}).items()):
        for directory in ((root / link).parent, root / target):
            directory.mkdir(parents=True, exist_ok=True)
        (root / link).symlink_to(root / target, target_is_directory=True)
    paths = {key: request[key] and str(root / request[key]) for key in ("profiles_root", "home")}
    for path in filter(None, paths.values()):
        Path(path).mkdir(parents=True, exist_ok=True)
    return {**case, "input": paths}


def _python_render(case: dict):
    if case["op"] == "note":
        with patch.object(si, "_static_identity_fields",
                          lambda: case["input"]["identity"]):
            return si.serving_runtime_note(_table_runner(case["input"]))
    if case["op"] == "transition":
        # The persisted record vs the current process: silence normalizes
        # to "" for the wire table (None in the module, "" in the Go twin).
        with patch.object(si, "_static_identity_fields",
                          lambda: case["input"]["identity"]):
            return si.serving_transition_note(
                case["input"]["previous"], case["input"]["identity"]) or ""
    if case["op"] == "record":
        from gateway.serving_transition import _record_write_needed, _valid_session_id
        request = case["input"]
        if not _valid_session_id(request["session_id"]):
            return "skip"
        return ("write" if _record_write_needed(
            request["stored"], request["record"]["pid"],
            request["record"]["start_time"], request.get("note")) else "skip")
    if case["op"] == "note_eligibility":
        from gateway.serving_transition import active_profile_gets_serving_notes
        home, main = case["input"]["home"], Path(case["input"]["profiles_root"]).parent
        lookup = {"side_effect": OSError} if home is None else {"return_value": Path(home)}
        with patch.dict(os.environ, {"HERMES_HOME": str(main)}), \
                patch("hermes_constants.get_hermes_home", **lookup):
            return "stage" if active_profile_gets_serving_notes() else "skip"
    if case["op"] == "code_delta_decision":
        from gateway.serving_codedelta import code_delta_decision
        request = case["input"]
        previous = _parse_stored_record(request.get("stored"))
        return code_delta_decision(previous, request.get("code_sha"))
    if case["op"] == "code_delta_note":
        from gateway.serving_codedelta import code_delta_note
        request = case["input"]
        previous = _parse_stored_record(request.get("stored"))

        def _render(old, new):
            if request.get("git") == "failed":
                return None
            return (request["commits"], request["stat"])

        return code_delta_note(previous, request.get("code_sha"), render=_render) or ""
    if case["op"] == "owner_guard":
        from plugins.gateway_restart.tool import socket_owner_action
        request = case["input"]
        return socket_owner_action(
            request["serving_pid"], request["identify"],
            request.get("registry_rows"))
    if case["op"] == "owner_refusal":
        from plugins.gateway_restart.tool import socket_owner_refusal
        request = case["input"]
        return socket_owner_refusal(request["serving_pid"], request["identify"])
    if case["op"] == "ack_rewrite":
        from plugins.gateway_restart.tool import _socket_ack_names_restarting_process
        request = case["input"]
        return _socket_ack_names_restarting_process(
            dict(request["ack"]), request["serving_pid"],
            request.get("identify"), request.get("registry_rows"))
    if case["op"] == "turn_notes":
        request = case["input"]
        identity = request["identity"]
        fields = {"pid": identity.get("pid"), "start_time": identity.get("start_time"),
                  "code_sha": identity.get("code_sha")}
        with patch.object(si, "_static_identity_fields", lambda: fields):
            runtime, transition = si.serving_turn_notes(
                None, json.loads(request["stored"]) if request["stored"] else None)
        return [note for note in (runtime, transition) if note]
    if case["op"] == "code_identity":
        return _code_identity_lines(case["input"])
    request = case["input"]
    identify = request.get("identify")
    state = request.get("state") or {}
    return si.serving_status_lines(
        identify=identify,
        state_pid=state.get("pid"),
        state_gateway_state=state.get("gateway_state"),
        state_pid_is_live=bool(state.get("pid_is_live", False)),
        state_is_stale=bool(state.get("is_stale", False)),
        state_restart_requested=state.get("restart_requested"),

        successor_identity=(
            (lambda pid, start_time: request["successor_identity"])
            if request.get("successor_identity") else None),
        gateway_pids=request.get("gateway_pids"),
    )


@pytest.mark.parametrize("case", _shared_cases(), ids=lambda case: case["name"])
def test_python_module_matches_the_shared_table(case, tmp_path):
    case = _laid_out(case, tmp_path)
    if case["op"] in _VALUE_OPS:
        assert _python_render(case) == case["expect"]
    else:
        assert _python_render(case) == case["expect_lines"]


@pytest.mark.parametrize("case", _shared_cases(), ids=lambda case: case["name"])
def test_python_module_matches_the_running_go_binary(case, go_servingidentity, tmp_path):
    """The real Go binary renders the same record: Python module == Go output.

    Skipped only where no Go toolchain exists (CI builds it; the Go tests run
    the same table as a second cross-check).
    """
    if go_servingidentity is None:
        pytest.skip("no Go toolchain available")
    case = _laid_out(case, tmp_path)
    run = subprocess.run(
        [go_servingidentity], input=json.dumps({"op": case["op"], **case["input"]}),
        capture_output=True, text=True, timeout=30,
    )
    assert run.returncode == 0, run.stderr
    rendered = _python_render(case)
    if case["op"] in _BARE_OUTPUT_OPS:
        assert rendered == run.stdout.rstrip("\n")
    else:
        assert rendered == json.loads(run.stdout)


def test_shared_table_covers_the_honesty_contract():
    """Every proof-gating branch of the ladder appears in the table, so both
    twins are pinned on exactly the claims that were once false."""
    cases = _shared_cases()
    names = {case["name"] for case in cases}
    for required in (
        # notes: readiness-acked vs spawned vs no successor
        "note_draining_ready_successor",
        "note_draining_spawned_unattested",
        "note_draining_no_successor",
        # status: green only with ack+fingerprint; never green otherwise
        "status_ready_live_successor_green",
        "status_spawned_unattested_starting",
        "status_ready_but_fingerprint_unknown",
        "status_pid_reuse_dead",
        "status_draining_no_successor_unknown",
        "status_role_unknown",
        "status_state_file_draining_never_green",
        # CONTRACT CHANGE: a legacy identify answer (no overlap block) is
        # never green — during overlap that answerer is the draining
        # predecessor; ambiguity clauses name every live candidate
        "status_legacy_identify_no_overlap",
        "status_legacy_identify_multi_process_ambiguous",
        "status_legacy_identify_draining_state_unknown",
        "status_state_file_multi_process_ambiguous",
        "status_no_sources_multi_process_ambiguous",
        "status_serving_green_beside_second_pid",
        # transitions: changed names both processes; everything else silent
        "transition_changed_names_both_processes",
        "transition_same_process_silent",
        "transition_first_turn_silent",
        "transition_unknown_fingerprints_silent",
        # durable record discipline + restart-tool owner gate
        "record_same_process_skip",
        "record_process_change_write",
        "record_invalid_session_skip",
        # serving notes go only to the main install; a failed lookup is main
        "note_eligibility_default_profile",
        "note_eligibility_custom_home",
        "note_eligibility_lookup_failed",
        "note_eligibility_named_profile",
        "note_eligibility_profile_named_custom",
        "note_eligibility_symlinked_profile",
        "note_eligibility_symlinked_main",
        # CONTRACT CHANGE: the record durably remembers the exact note the
        # session saw; an unchanged note is a skip, a wording change writes,
        # and the turn composition suppresses the proven-seen note
        "record_unchanged_note_skip",
        "record_note_change_write",
        "turn_notes_unchanged_note_suppressed",
        "owner_guard_legacy_predecessor_refuse",
        "owner_guard_unready_successor_refuse",
        "owner_guard_attested_chain",
        "owner_guard_no_stamp_proceed",
        # CONTRACT CHANGE (#844): a restart asked from an OLDER draining
        # generation forwards to the newest owner when the generation
        # registry proves the array line; an unlisted requester refuses
        "owner_guard_attested_forward",
        "owner_guard_forward_requester_unlisted_refuse",
        "owner_guard_forward_answerer_not_newest_refuse",
        "owner_refusal_legacy_answerer",
        # refusal wording is truthful per reported overlap role
        "owner_refusal_serving_answerer",
        "owner_refusal_unknown_role_answerer",
        # the ack rewrite names the process that will actually restart
        "ack_rewrite_forwarded_names_newest",
        "ack_rewrite_attested_forward_names_newest",
        "ack_rewrite_chained_names_serving_process",
        "turn_notes_first_turn_after_handoff",
        "turn_notes_same_process",
        # the code delta: the record's build sha decides, and the note is
        # never fabricated — differing builds render commits+stat+pointer,
        # unknown/unreadable builds and git failures say so, and an
        # unreadable CURRENT build stays quiet (pip installs can never
        # settle a could-not-compute card)
        "code_delta_no_previous_record_none",
        "code_delta_corrupt_record_none",
        "code_delta_non_dict_record_none",
        "code_delta_same_build_none",
        "code_delta_changed_build_delta",
        "code_delta_legacy_record_unprovable",
        "code_delta_unreadable_old_sha_unprovable",
        "code_delta_current_sha_unreadable_none",
        "code_delta_note_renders_commits_stat_and_pointer",
        "code_delta_note_git_failure_could_not_compute",
        "code_delta_note_previous_not_recorded",
        "code_delta_note_previous_unreadable",
        "code_delta_note_capped_head_tail_with_marker",
        # code identity: one resolution order, fixed until a refresh, and
        # never at odds with the full version info
        "code_identity_stamp_wins_over_git",
        "code_identity_malformed_stamp_falls_through",
        "code_identity_unreadable_head_has_no_commit",
        "code_identity_fixed_until_refresh",
        "code_identity_agrees_with_earlier_version_info",
    ):
        assert required in names, f"shared table lost the {required} case"
