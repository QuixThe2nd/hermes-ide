"""``hermes sessions repair-profiles``: the backward-looking half of the per-profile store model.

The forward-only fixes (#88734 store routing, the #88381 inheritance fence, #76423 topic labels,
#75198 voice keys) put NEW state in the right place; nothing settled what earlier releases left
crossed. One fixture carries all six kinds of crossing; the contracts are that a dry run mutates
nothing, that apply settles every repairable finding, and that a second apply finds nothing.
Part of #88715.
"""
from __future__ import annotations

import json
import sqlite3
from argparse import Namespace
from pathlib import Path

import pytest

from hermes_state import SessionDB

ROOT_KEY = "agent:main:discord:dm:100"
ACME_KEY = "agent:acme:discord:dm:200"
BETA_KEY = "agent:beta:discord:dm:300"
GHOST_KEY = "agent:ghost:discord:dm:400"


@pytest.fixture
def homes(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    from hermes_cli.profiles import create_profile
    for name in ("acme", "beta"):
        create_profile(name, no_alias=True, no_skills=True)
    return {"default": root, "acme": root / "profiles" / "acme", "beta": root / "profiles" / "beta"}


def _session(db: SessionDB, sid: str, key: str, *, profile: str, parent=None, messages=2, chat_id=None,
             source="discord"):
    db.create_session(sid, source, session_key=key, chat_id=chat_id or key.rsplit(":", 1)[-1],
                      chat_type="dm", profile_name=profile, parent_session_id=parent, system_prompt="sys")
    for i in range(messages):
        db.append_message(sid, "user" if i % 2 == 0 else "assistant", f"{sid} m{i}")


def _seed_crossings(homes):
    """Every defect the command knows, spread over the three stores."""
    root = SessionDB(homes["default"] / "state.db")
    acme = SessionDB(homes["acme"] / "state.db")
    beta = SessionDB(homes["beta"] / "state.db")
    scope = str((homes["default"] / "sessions").resolve())

    # healthy controls — must survive untouched
    _session(root, "ok-root", ROOT_KEY, profile="default")
    _session(acme, "ok-acme", ACME_KEY, profile="acme")
    root.save_gateway_routing_entry(ACME_KEY, json.dumps({"session_key": ACME_KEY, "session_id": "ok-acme"}), scope=scope)

    # 1. label ≠ key namespace (row in the right store)
    _session(acme, "mislabelled", "agent:acme:discord:dm:201", profile="default")
    # 2. wrong store: acme's key in the root store, with a compressed parent it points at (moves whole)
    _session(root, "stray-parent", "agent:acme:discord:dm:202", profile="acme", messages=3)
    _session(root, "stray-child", "agent:acme:discord:dm:202", profile="acme", parent="stray-parent")
    #    …and a legacy agent:main row inside acme's store (reported, not repaired by default)
    _session(acme, "legacy-main", "agent:main:discord:dm:203", profile="default")
    #    …and a row keyed to a profile that does not exist
    _session(root, "ghost", GHOST_KEY, profile="ghost")
    # 3. parent crossing namespaces inside beta's store: beta's own child forked from an acme row
    #    (which is itself a wrong-store row and moves out — the child must not follow a pointer
    #    into another profile's store)
    _session(beta, "beta-parent", BETA_KEY, profile="beta")
    _session(beta, "acme-in-beta", "agent:acme:discord:dm:204", profile="acme")
    _session(beta, "beta-child", "agent:beta:discord:dm:301", profile="beta", parent="acme-in-beta")
    # 4. routing rows: beta's index row copied into beta's store (#66887) + a ghost row in the root
    beta.save_gateway_routing_entry(BETA_KEY, json.dumps({"session_key": BETA_KEY, "session_id": "beta-parent"}), scope=scope)
    root.save_gateway_routing_entry(GHOST_KEY, json.dumps({"session_key": GHOST_KEY, "session_id": "ghost"}), scope=scope)
    # 5. sessions.json mirror entry for the ghost namespace
    (homes["default"] / "sessions" / "sessions.json").write_text(json.dumps({
        "_README": "x", GHOST_KEY: {"session_key": GHOST_KEY, "session_id": "ghost"},
        ROOT_KEY: {"session_key": ROOT_KEY, "session_id": "ok-root"},
    }))
    for db in (root, acme, beta):
        db.close()


def _dump(path: Path) -> dict:
    """Every user table as sorted row tuples — the whole-file mutation oracle for the dry run."""
    conn = sqlite3.connect(path)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "AND name NOT LIKE '%_fts%' ORDER BY name")]
        return {t: sorted(map(repr, conn.execute(f"SELECT * FROM {t}").fetchall())) for t in tables}
    finally:
        conn.close()


def _run(**kw) -> int:
    from hermes_cli.sessions_cmd import cmd_sessions
    args = Namespace(sessions_action="repair-profiles", apply=False, json=False, yes=True, legacy_main="report")
    for k, v in kw.items():
        setattr(args, k, v)
    return cmd_sessions(args) or 0


def _report() -> dict:
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert _run(json=True) == 0
    return json.loads(buf.getvalue())


def test_dry_run_names_every_crossing_and_changes_nothing(homes, capsys):
    _seed_crossings(homes)
    before = {name: _dump(home / "state.db") for name, home in homes.items()}
    files_before = {p.name: p.read_text() for p in (homes["default"] / "sessions" / "sessions.json",)}

    report = _report()

    kinds = {(f["kind"], f["subject"]) for f in report["findings"]}
    assert {
        ("mislabelled", "mislabelled"),
        ("wrong_store", "stray-parent"), ("wrong_store", "stray-child"),
        ("legacy_main", "legacy-main"),
        ("unclaimed_namespace", "ghost"),
        ("wrong_store", "acme-in-beta"), ("crossed_parent", "beta-child"),
        ("routing_unclaimed", f"{GHOST_KEY} (scope {str((homes['default'] / 'sessions').resolve())!r})"),
        ("sessions_json_unclaimed", GHOST_KEY),
    } <= kinds
    # beta's own routing row: a standalone gateway's index lives in its own store; nothing recorded a
    # multiplexing verdict here, so it is NOT reported as stray.
    assert not any(f["kind"] == "routing_stray" for f in report["findings"])
    # the healthy controls and the default bot's own voice key are not findings
    assert not any(f["subject"] in {"ok-root", "ok-acme", ROOT_KEY} for f in report["findings"])
    # the two report-only kinds say why
    by_kind = {f["kind"]: f for f in report["findings"]}
    assert by_kind["legacy_main"]["action"] is None and "--legacy-main" in by_kind["legacy_main"]["reason"]
    assert by_kind["unclaimed_namespace"]["action"] is None and "ghost" in by_kind["unclaimed_namespace"]["reason"]

    assert {name: _dump(home / "state.db") for name, home in homes.items()} == before
    assert {p.name: p.read_text() for p in (homes["default"] / "sessions" / "sessions.json",)} == files_before


def test_apply_settles_every_repairable_crossing_and_is_idempotent(homes, monkeypatch, capsys):
    _seed_crossings(homes)
    snapshots = []
    monkeypatch.setattr("hermes_cli.sessions_cmd_repair_profiles.default_snapshot",
                        lambda store: snapshots.append(store.profile) or f"snap-{store.profile}")

    assert _run(apply=True) == 0
    assert set(snapshots) == {"default", "acme", "beta"}

    root = SessionDB(homes["default"] / "state.db")
    acme = SessionDB(homes["acme"] / "state.db")
    beta = SessionDB(homes["beta"] / "state.db")
    try:
        # 1. relabelled from the key
        assert acme.get_session("mislabelled")["profile_name"] == "acme"
        # 2. moved whole: parent link and every message intact in the target, gone from the source
        assert root.get_session("stray-parent") is None and root.get_session("stray-child") is None
        moved_child = acme.get_session("stray-child")
        assert moved_child["profile_name"] == "acme" and moved_child["parent_session_id"] == "stray-parent"
        assert len(acme.get_messages("stray-parent")) == 3 and len(acme.get_messages("stray-child")) == 2
        assert acme.get_session("stray-parent")["system_prompt"] == "sys"
        #    legacy agent:main row and the ghost row are left exactly as they were
        assert acme.get_session("legacy-main")["session_key"] == "agent:main:discord:dm:203"
        assert root.get_session("ghost")["session_key"] == GHOST_KEY
        # 3. severed, own identity kept; the acme row it pointed at moved to acme's store
        child = beta.get_session("beta-child")
        assert child["parent_session_id"] is None and child["profile_name"] == "beta"
        assert beta.get_session("acme-in-beta") is None and acme.get_session("acme-in-beta") is not None
        # 4. ghost routing row dropped, acme's healthy row kept, beta's own row kept (standalone)
        scope = str((homes["default"] / "sessions").resolve())
        assert set(root.load_gateway_routing_entries(scope=scope)) == {ACME_KEY}
        assert set(beta.load_gateway_routing_entries(scope=scope)) == {BETA_KEY}
        # 5. ghost mirror entry dropped, the default's kept
        mirror = json.loads((homes["default"] / "sessions" / "sessions.json").read_text())
        assert set(mirror) == {"_README", ROOT_KEY}
        # controls untouched
        assert root.get_session("ok-root")["profile_name"] == "default"
        assert acme.get_session("ok-acme")["profile_name"] == "acme"
    finally:
        for db in (root, acme, beta):
            db.close()

    # idempotent: only the two report-only findings remain, and nothing is repairable
    report = _report()
    assert {f["kind"] for f in report["findings"]} == {"legacy_main", "unclaimed_namespace"}
    assert report["repairable"] == 0


def test_apply_refuses_while_a_gateway_owns_a_store(homes, monkeypatch, capsys):
    _seed_crossings(homes)
    monkeypatch.setattr("hermes_cli.sessions_cmd_repair_profiles.live_gateway_homes",
                        lambda stores: [("default", 4242)])
    before = _dump(homes["default"] / "state.db")

    assert _run(apply=True) == 1

    assert "pid 4242" in capsys.readouterr().err
    assert _dump(homes["default"] / "state.db") == before


def test_legacy_main_rekey_adopts_a_standalone_gateways_history(homes, monkeypatch):
    """The #113884 incident: multiplexing switched on, every existing key of the named profile's own
    gateway stopped resolving. ``--legacy-main rekey`` gives them the namespace the multiplexer reads."""
    _seed_crossings(homes)
    monkeypatch.setattr("hermes_cli.sessions_cmd_repair_profiles.default_snapshot", lambda store: "snap")

    assert _run(apply=True, legacy_main="rekey") == 0

    acme = SessionDB(homes["acme"] / "state.db")
    try:
        row = acme.get_session("legacy-main")
        assert row["session_key"] == "agent:acme:discord:dm:203" and row["profile_name"] == "acme"
    finally:
        acme.close()
    assert not any(f["kind"] == "legacy_main" for f in _report()["findings"])


def test_profile_move_keeps_trim_recovery_and_restores_undone_results(homes, monkeypatch):
    from tests.agent.test_cold_cache_trim import _recover, _seed, _trim, _RESULTS, _whole, _NOTE
    from tools.session_search_tool import session_search

    monkeypatch.setattr("hermes_cli.sessions_cmd_repair_profiles.default_snapshot", lambda store: "snapshot")
    sid = "stray-trim"
    source, target = (SessionDB(homes[name] / "state.db") for name in ("default", "acme"))
    try:
        _session(source, sid, ACME_KEY, profile="acme", messages=0)
        env = (None, None, source, sid)
        _seed(env, 3600)
        _session(target, "unrelated", "agent:acme:discord:dm:299", profile="acme", messages=1)
        assert _trim(env)
        notes = {m["tool_call_id"]: m for m in source.get_messages(sid) if m["display_kind"] == "hidden"}
        source.rewind_user_turn(sid, 4)
        assert _run(apply=True) == 0
        assert source.get_session(sid) is None
        moved = (None, None, target, sid)
        assert _recover(moved, notes["call_0"]["content"]) == _RESULTS[0]
        undone_id = int(_NOTE.search(notes["call_4"]["content"])[2])
        assert not json.loads(session_search(db=target, session_id=sid, around_message_id=undone_id))["success"]
        start = next(m["id"] for m in target.get_messages(sid, include_inactive=True) if m["content"] == "question 4")
        target.restore_rewound(sid, start)
        assert _recover(moved, notes["call_4"]["content"]) == _RESULTS[4]
        tools = [m for m in target.get_messages(sid, include_compacted=True) if m["role"] == "tool"]
        assert [(m["content"], m["api_content"]) for m in tools] == [(s, _whole(s)) for s in _RESULTS]
        target.clear_messages(sid)
        assert not json.loads(session_search(db=target, session_id=sid, around_message_id=undone_id))["success"]
    finally:
        source.close()
        target.close()


def test_a_moved_chat_looks_the_same_and_can_still_undo_and_restore_a_trimmed_turn(homes, monkeypatch):
    from tests.agent.test_cold_cache_trim import _recover, _seed, _shown, _trim, _RESULTS

    monkeypatch.setattr("hermes_cli.sessions_cmd_repair_profiles.default_snapshot", lambda store: "snapshot")
    sid = "stray-trim"

    def shown(env):  # moved rows get new ids
        return [[{k: v for k, v in m.items() if k != "_row_id"} for m in messages] for messages in _shown(env)]

    with SessionDB(homes["default"] / "state.db") as source, SessionDB(homes["acme"] / "state.db") as target:
        _session(source, sid, ACME_KEY, profile="acme", messages=0)
        _session(target, "unrelated", "agent:acme:discord:dm:299", profile="acme", messages=5)
        env, moved = (None, None, source, sid), (None, None, target, sid)
        _seed(env, 3600)
        assert _trim(env)
        before = shown(env)
        assert _run(apply=True) == 0
        assert source.get_session(sid) is None and shown(moved) == before

        notes = [m["content"] for m in target.get_messages(sid) if m["display_kind"] == "hidden"]
        assert [_recover(moved, note) for note in notes] == [_RESULTS[0], _RESULTS[4]]
        start = next(m["id"] for m in target.get_messages(sid) if m["content"] == "question 4")
        target.rewind_user_turn(sid, 4)
        assert _recover(moved, notes[0]) == _RESULTS[0] and _recover(moved, notes[1])["success"] is False
        target.restore_rewound(sid, start)
        assert shown(moved) == before
        assert [_recover(moved, note) for note in notes] == [_RESULTS[0], _RESULTS[4]]


def test_every_note_opens_its_own_original_when_a_moved_chat_is_trimmed_again(homes, monkeypatch):
    """The target store has given out fewer ids, so its own new ids could reach those the moved notes name."""
    from tests.agent.test_cold_cache_trim import _NOTE, _RESULTS, _noted, _recover, _seed, _trim

    monkeypatch.setattr("hermes_cli.sessions_cmd_repair_profiles.default_snapshot", lambda store: "snapshot")
    sid = "stray-trim"
    with SessionDB(homes["default"] / "state.db") as source, SessionDB(homes["acme"] / "state.db") as target:
        _session(source, "unrelated", "agent:main:discord:dm:298", profile="default", messages=40)
        _session(source, sid, ACME_KEY, profile="acme", messages=0)
        env, moved = (None, None, source, sid), (None, None, target, sid)
        _seed(env, 3600)
        assert _noted({"messages": _trim(env, history=source.get_messages_as_conversation(sid)[:-4])}) == [0]
        assert _run(apply=True) == 0 and source.get_session(sid) is None
        assert _trim(moved)

        notes = {m["tool_call_id"]: m["content"] for m in target.get_messages(sid) if m["display_kind"] == "hidden"}
        assert {call: _recover(moved, note) for call, note in notes.items()} == {
            "call_0": _RESULTS[0], "call_4": _RESULTS[4]}
        linked = {_NOTE.search(note)[2] for note in notes.values()}
        assert len(linked) == 2
        target.clear_messages(sid)
        assert all(_recover(moved, note)["success"] is False for note in notes.values())


def test_profile_move_keeps_compression_child_note_and_retries_only_verified_copies(homes, monkeypatch):
    from tests.agent.test_cold_cache_trim import _recover, _seed, _trim, _RESULTS

    monkeypatch.setattr("hermes_cli.sessions_cmd_repair_profiles.default_snapshot", lambda store: "snapshot")
    sid, child = "stray-trim-parent", "stray-trim-child"
    with SessionDB(homes["default"] / "state.db") as source, SessionDB(homes["acme"] / "state.db") as target:
        _session(source, sid, ACME_KEY, profile="acme", messages=0)
        env = (None, None, source, sid)
        _seed(env, 3600)
        assert _trim(env)
        note = next(m for m in source.get_messages(sid) if m.get("display_kind") == "hidden")
        # Before a rotation copied the originals into the child, the child's notes named the parent's rows.
        with monkeypatch.context() as older_version:
            older_version.setattr(SessionDB, "_localize_trim_notes", lambda *_args: {}, raising=False)
            source.publish_compression_child(parent_session_id=sid, child_session_id=child, source="discord",
                                             messages=[{"role": "user", "content": "summary"}],
                                             require_compression_lease=False, watermark=note["id"] - 2)
        assert _recover(env, note["content"], child) == _RESULTS[0]
        assert any(m["content"] == _RESULTS[0] for m in source.get_messages(child, include_compacted=True))
        original_payload = source.export_session_for_move(sid)
        target.import_moved_session(original_payload, profile_name="acme")
        assert not source.delete_moved_session(sid, expected=original_payload)
        assert _recover(env, note["content"], child) == _RESULTS[0]
        target._execute_write(lambda conn: conn.execute(
            "UPDATE messages SET display_metadata = json_set(display_metadata, '$.trimmed_original', 1) "
            "WHERE session_id = ? AND content = ?", (sid, note["content"])))
        _run(apply=True)
        assert source.get_session(sid) is not None
        assert source.get_session(child)["parent_session_id"] == sid
        target.delete_session(sid)
        target.import_moved_session(original_payload, profile_name="acme")
        assert _run(apply=True) == 0
        assert source.get_session(sid) is None and source.get_session(child) is None
        moved = (None, None, target, sid)
        assert _recover(moved, note["content"], child) == _RESULTS[0]
        assert any(m["content"] == _RESULTS[0] for m in target.get_messages(child, include_compacted=True))
        row = target._read_one(
            f"SELECT {target.SHOWN_CONTENT_SQL} FROM messages WHERE session_id = ? AND content = ? "
            f"AND {target.SHOWN_ROW_SQL}", (child, note["content"]))
        assert row[0] == _RESULTS[0]
