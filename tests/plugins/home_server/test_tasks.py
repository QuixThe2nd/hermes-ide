"""End-to-end tests for the track_task tool and tick loop.





These drive the REAL Go ``cmd/hometasks`` binary over a real (in-process,
threaded) HTTP server faking Discord, with per-test temp HERMES_HOMEs: the
Python side only assembles facts and executes verdicts, but the create →
thread → cron job → link orchestration, the compensating drop, the owned-
vs-preexisting job removal rule, and exactly-once reminder delivery only
exist across the Python/Go boundary — so they are tested across it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlparse

import pytest

from plugins.home_server import tasks as tasks_mod
from tests.plugins.home_server.conftest import GUILD

_REPO_ROOT = Path(__file__).resolve().parents[3]
_GO_MODULE_DIR = _REPO_ROOT / "internal" / "hometasks"

_TASKS_CHANNEL_ID = "7001"
_TAGS = {
    "Reminder": "101",
    "Waiting on someone": "102",
    "Working": "105",
    "Needs you": "103",
    "Broken": "104",
}


# Thread-session seeds recorded per test (hermes_starts._seed_thread_session
# is patched with a recorder; the real seeder is covered by its own tests).
_SEEDED: List[tuple] = []

# ---------------------------------------------------------------------------
# Fake Discord over real HTTP (the Go client speaks HTTP; a monkeypatched
# Python transport would test nothing across the boundary).
# ---------------------------------------------------------------------------


class _FakeDiscordState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.next_id = 9000
        # id -> channel or thread object. Threads carry thread_metadata.
        self.channels: Dict[str, Dict[str, Any]] = {}
        self.messages: Dict[str, List[Dict[str, Any]]] = {}
        self.channels[_TASKS_CHANNEL_ID] = {
            "id": _TASKS_CHANNEL_ID,
            "name": "tasks",
            "type": 15,
            "parent_id": None,
        }

    def new_id(self) -> str:
        self.next_id += 1
        return str(self.next_id)

    def threads(self) -> List[Dict[str, Any]]:
        return [
            dict(c)
            for c in self.channels.values()
            if c.get("parent_id") and not c.get("thread_metadata", {}).get("archived")
        ]

    def find_message_by_nonce(self, channel_id: str, nonce: str):
        for msg in self.messages.get(channel_id, []):
            if msg.get("nonce") == nonce:
                return msg
        return None

    def all_messages(self) -> List[Dict[str, Any]]:
        return [m for msgs in self.messages.values() for m in msgs]


class _FakeDiscordHandler(BaseHTTPRequestHandler):
    state: _FakeDiscordState  # set on the server class below

    def log_message(self, format: str, *args: Any) -> None:  # quiet
        pass

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length))

    def _route(self) -> None:
        state = self.server.state  # type: ignore[attr-defined]
        method = self.command
        path = urlparse(self.path).path
        parts = [p for p in path.split("/") if p]
        body = self._body() if method in ("POST", "PATCH") else {}

        with state.lock:
            if method == "GET" and path == "/users/@me":
                return self._send(200, {"id": "our-bot"})
            # GET /channels/{id}
            if method == "GET" and len(parts) == 2 and parts[0] == "channels":
                chan = state.channels.get(parts[1])
                if chan is None:
                    return self._send(404, {"message": "Unknown Channel"})
                return self._send(200, chan)

            # PATCH /channels/{id} — rename / archive / applied_tags
            if method == "PATCH" and len(parts) == 2 and parts[0] == "channels":
                chan = state.channels.get(parts[1])
                if chan is None:
                    return self._send(404, {"message": "Unknown Channel"})
                if "name" in body:
                    chan["name"] = body["name"]
                if "archived" in body:
                    chan.setdefault("thread_metadata", {})["archived"] = bool(
                        body["archived"]
                    )
                if "applied_tags" in body:
                    chan["applied_tags"] = list(body["applied_tags"])
                return self._send(200, chan)

            # POST /channels/{id}/messages — enforce_nonce dedup
            if method == "POST" and len(parts) == 3 and parts[2] == "messages":
                channel_id = parts[1]
                if channel_id not in state.channels:
                    return self._send(404, {"message": "Unknown Channel"})
                nonce = str(body.get("nonce") or "")
                if len(nonce) > 25:
                    return self._send(400, {"message": "NONCE_TYPE_TOO_LONG"})
                if nonce and body.get("enforce_nonce"):
                    existing = state.find_message_by_nonce(channel_id, nonce)
                    if existing is not None:
                        return self._send(200, existing)
                msg = {
                    "id": state.new_id(),
                    "channel_id": channel_id,
                    "content": str(body.get("content") or ""),
                    "nonce": nonce,
                    "author": {"id": "our-bot"},
                }
                state.messages.setdefault(channel_id, []).append(msg)
                return self._send(200, msg)

            # GET /channels/{id}/messages?limit=50
            if (
                method == "GET"
                and len(parts) in (3, 4)
                and parts[0] == "channels"
                and parts[2] == "messages"
            ):
                if parts[1] not in state.channels:
                    return self._send(404, {"message": "Unknown Channel"})
                messages = [{k: v for k, v in msg.items() if k != "nonce"}
                            for msg in state.messages.get(parts[1], [])]
                if len(parts) == 4:
                    for msg in messages:
                        if msg["id"] == parts[3]:
                            return self._send(200, msg)
                    return self._send(404, {"message": "Unknown Message"})
                return self._send(200, messages)

            # PATCH /channels/{c}/messages/{m}
            if (
                method == "PATCH"
                and len(parts) == 4
                and parts[0] == "channels"
                and parts[2] == "messages"
            ):
                for msg in state.messages.get(parts[1], []):
                    if msg["id"] == parts[3]:
                        if "content" in body:
                            msg["content"] = str(body["content"])
                        return self._send(200, msg)
                return self._send(404, {"message": "Unknown Message"})

            # POST /channels/{id}/threads — forum post (thread + message)
            if method == "POST" and len(parts) == 3 and parts[2] == "threads":
                parent = state.channels.get(parts[1])
                if parent is None:
                    return self._send(404, {"message": "Unknown Channel"})
                message = body.get("message") or {}
                nonce = str(message.get("nonce") or "")
                thread = {
                    "id": state.new_id(),
                    "name": str(body.get("name") or ""),
                    "type": 11,
                    "parent_id": parts[1],
                    "thread_metadata": {"archived": False},
                    "applied_tags": list(body.get("applied_tags") or []),
                }
                state.channels[thread["id"]] = thread
                first = {
                    "id": state.new_id(),
                    "channel_id": thread["id"],
                    "content": str(message.get("content") or ""),
                    "nonce": nonce,
                    "author": {"id": "our-bot"},
                }
                state.messages.setdefault(thread["id"], []).append(first)
                return self._send(200, {**thread, "message": first})

            # POST /channels/{c}/messages/{m}/threads — text-mode thread
            if (
                method == "POST"
                and len(parts) == 5
                and parts[0] == "channels"
                and parts[2] == "messages"
                and parts[4] == "threads"
            ):
                thread = {
                    "id": state.new_id(),
                    "name": str(body.get("name") or ""),
                    "type": 11,
                    "parent_id": parts[1],
                    "thread_metadata": {"archived": False},
                    "applied_tags": [],
                }
                state.channels[thread["id"]] = thread
                return self._send(200, thread)

            # GET /guilds/{g}/threads/active
            if (
                method == "GET"
                and len(parts) == 4
                and parts[0] == "guilds"
                and parts[2] == "threads"
            ):
                return self._send(200, {"threads": state.threads()})

            # GET /channels/{id}/threads/archived/public — the last archived first
            if method == "GET" and parts[0] == "channels" and parts[2:] == ["threads", "archived", "public"]:
                return self._send(200, {"has_more": False, "threads": [
                    chan for chan in state.channels.values()
                    if chan.get("parent_id") == parts[1] and chan["thread_metadata"]["archived"]
                ]})

        return self._send(404, {"message": f"unrouted {method} {path}"})

    do_GET = _route
    do_POST = _route
    do_PATCH = _route


class _FakeDiscordServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FakeDiscordHandler)
        self.state = _FakeDiscordState()
        self.url = f"http://127.0.0.1:{self.server_address[1]}"


@pytest.fixture()
def discord_server():
    server = _FakeDiscordServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def go_binary(tmp_path_factory):
    """Build the real cmd/hometasks binary once for this file's process."""
    if shutil.which("go") is None:
        pytest.skip("no Go toolchain available for the hometasks bridge")
    dest = tmp_path_factory.mktemp("hometasks-bin") / "hometasks"
    build = subprocess.run(
        ["go", "build", "-o", str(dest), "./cmd/hometasks"],
        cwd=_GO_MODULE_DIR, capture_output=True, text=True, timeout=300,
    )
    assert build.returncode == 0, build.stderr
    return dest


@pytest.fixture()
def tasks(hermes, discord_server, go_binary, monkeypatch):
    """tasks module wired to the real binary + fake Discord HTTP server."""
    monkeypatch.setattr(tasks_mod, "_go_binary", lambda: str(go_binary))
    real_call = tasks_mod._call_bridge

    def with_api_base(request: Dict[str, Any]) -> Dict[str, Any]:
        return real_call(dict(request, api_base=discord_server.url))

    monkeypatch.setattr(tasks_mod, "_call_bridge", with_api_base)

    import plugins.hermes_starts as hermes_starts

    monkeypatch.setattr(
        hermes_starts,
        "_resolve_ping_targets",
        lambda token, persist=True: {"ok": True, "owner": "4242"},
    )
    _SEEDED.clear()

    def record_seed(tid: str, name: str, text: str):
        _SEEDED.append((tid, name, text))
        return "session-key"

    monkeypatch.setattr(hermes_starts, "_seed_thread_session", record_seed)
    # Recorded tasks channel pointing at the fake.
    from plugins.home_server.core import save_state

    save_state(
        {
            "guild_id": GUILD,
            "categories": {"chat": "6000"},
            "channels": {"chat": {"tasks": _TASKS_CHANNEL_ID}},
            "channel_meta": {
                "tasks": {"id": _TASKS_CHANNEL_ID, "kind": 15, "tags": dict(_TAGS)}
            },
        }
    )
    return tasks_mod


def _past(minutes: int = 5) -> str:
    at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _future(minutes: int = 60) -> str:
    at = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _create_args(**overrides) -> Dict[str, Any]:
    args = {
        "action": "create",
        "title": "Check the oven",
        "task_type": "reminder",
        "what": "Oven is on with the bread",
        "hear_back": "when the timer goes off",
        "stop_condition": "bread is out",
        "wake": {"kind": "due", "at": _future()},
    }
    args.update(overrides)
    return args


def _read_store(home: Path) -> Dict[str, Any]:
    """The task store as a dict keyed by task id (Go serialises a list)."""
    raw = json.loads((home / "home_server" / "tasks.json").read_text())
    tasks_list = raw.get("tasks") or []
    return {"tasks": {t["id"]: t for t in tasks_list}}


# ---------------------------------------------------------------------------
# Availability + create flows
# ---------------------------------------------------------------------------


def test_tool_unavailable_without_channel_meta(hermes, go_binary, monkeypatch):
    monkeypatch.setattr(tasks_mod, "_go_binary", lambda: str(go_binary))
    assert tasks_mod.tool_available() is False
    result = json.loads(tasks_mod.handle_track_task(_create_args()))
    assert result["ok"] is False
    assert "tasks channel" in result["error"]


def test_create_due_task_makes_thread_and_record(tasks, hermes, discord_server):
    result = json.loads(tasks.handle_track_task(_create_args()))
    assert result["ok"] is True, result
    assert result["thread_url"].startswith("https://discord.com/channels/")

    thread = discord_server.state.channels[result["thread_id"]]
    assert thread["parent_id"] == _TASKS_CHANNEL_ID
    assert "Reminder" in [
        name for name, tid in _TAGS.items() if tid in thread["applied_tags"]
    ]
    opening = discord_server.state.messages[result["thread_id"]][0]
    assert "Check the oven" in opening["content"]

    stored = _read_store(hermes)["tasks"][result["task_id"]]
    assert stored["state"] == "open"
    assert stored["owner_id"] == "4242"
    assert stored["wake"]["kind"] == "due"

    # The thread is marked participated so replies don't need an @mention.
    participated = json.loads((hermes / "discord_threads.json").read_text())
    assert result["thread_id"] in [str(t) for t in participated]
    assert _SEEDED and _SEEDED[0][0] == result["thread_id"]


def test_create_relative_due_time(tasks, hermes):
    args = _create_args(wake={"kind": "due", "at": "30m"})
    result = json.loads(tasks.handle_track_task(args))
    assert result["ok"] is True, result
    stored = _read_store(hermes)["tasks"][result["task_id"]]
    assert stored["wake"]["due_at"].endswith("Z")


def test_create_missing_fields_rejected(tasks):
    args = _create_args()
    del args["stop_condition"]
    result = json.loads(tasks.handle_track_task(args))
    assert result["ok"] is False
    assert "stop_condition" in result["error"]


def test_create_with_job_creates_and_links_cron_job(tasks, hermes):
    args = _create_args(
        title="Watch the deploy",
        wake={
            "kind": "job",
            "prompt": "check whether the deploy finished using the nightly dashboard",
            "schedule": "10m",
        },
    )
    result = json.loads(tasks.handle_track_task(args))
    assert result["ok"] is True, result

    from cron.jobs import list_jobs, use_cron_store

    with use_cron_store(hermes):
        jobs = list_jobs(include_disabled=True)
    assert len(jobs) == 1
    job = jobs[0]
    assert job["name"] == f"task-{result['task_id']}"
    assert job["deliver"] == f"discord:{_TASKS_CHANNEL_ID}:{result['thread_id']}"
    assert "deploy" in job["prompt"].lower()
    assert args["wake"]["prompt"] in job["prompt"]
    assert result["thread_url"] in job["prompt"]

    stored = _read_store(hermes)["tasks"][result["task_id"]]
    assert stored["wake"]["job_id"] == job["id"]


def test_create_with_job_compensates_when_cron_fails(tasks, hermes, monkeypatch):

    def boom(**kwargs):
        raise RuntimeError("cron store exploded")

    monkeypatch.setattr("cron.jobs.create_job", boom)
    args = _create_args(wake={"kind": "job", "prompt": "x", "schedule": "10m"})
    result = json.loads(tasks.handle_track_task(args))
    assert result["ok"] is False

    stored = _read_store(hermes)["tasks"]
    assert len(stored) == 1
    only = next(iter(stored.values()))
    assert only["state"] == "dropped"  # no open task without its wake


@pytest.mark.parametrize("wake, detail", [
    ({"kind": "existing_job", "job_id": "nope"}, "nope"),
    ({"kind": "job", "prompt": "watch", "schedule": "not a schedule"}, "schedule"),
    ({"kind": "job", "prompt": "watch", "schedule": _past(1440)}, "past"),
])
def test_invalid_watcher_leaves_nothing(tasks, hermes, discord_server, wake, detail):
    args = _create_args(wake=wake)
    result = json.loads(tasks.handle_track_task(args))
    assert result["ok"] is False
    assert detail in result["error"].lower()
    assert not (hermes / "home_server" / "tasks.json").exists()
    assert set(discord_server.state.channels) == {_TASKS_CHANNEL_ID}
    assert not (hermes / "cron" / "jobs.json").exists()


# ---------------------------------------------------------------------------
# finish / drop — the owned-vs-preexisting job rule
# ---------------------------------------------------------------------------


def _make_job_task(tasks, hermes) -> Dict[str, Any]:
    args = _create_args(
        title="Watch the build",
        wake={"kind": "job", "prompt": "is the build green?", "schedule": "10m"},
    )
    return json.loads(tasks.handle_track_task(args))


def test_watcher_requests_user_input(tasks, hermes, discord_server):
    created = _make_job_task(tasks, hermes)
    tid = created["thread_id"]
    question = "Which build should I deploy?"

    def update(message):
        return json.loads(tasks.handle_track_task({
            "action": "update", "task_id": created["task_id"],
            "updates": {"needs_you": message},
        }))

    def pings():
        return [m["content"] for m in discord_server.state.messages[tid] if "<@4242>" in m["content"]]

    first = update(question)
    assert first["ok"], first
    assert len(pings()) == 1 and question in pings()[0]
    assert first["task"]["state"] == "needs_you"
    assert _TAGS["Needs you"] in discord_server.state.channels[tid]["applied_tags"]
    assert update(question)["task"]["wake"] == first["task"]["wake"]
    _tick(tasks, hermes)
    assert len(pings()) == 1
    assert update("Which region?")["task"]["state"] == "needs_you"
    assert len(pings()) == 2 and "Which region?" in pings()[-1]
    assert update("")["task"]["state"] == "open"
    assert _TAGS["Reminder"] in discord_server.state.channels[tid]["applied_tags"]
    assert update("Which region?")["ok"]
    assert len(pings()) == 3 and "Which region?" in pings()[-1]


def test_watcher_need_contract(tasks, hermes):
    from cron.jobs import list_jobs, use_cron_store

    created = _make_job_task(tasks, hermes)
    with use_cron_store(hermes):
        job = next(j for j in list_jobs() if j["name"] == f"task-{created['task_id']}")
    schema = tasks._TOOL_SCHEMA["parameters"]["properties"]["updates"]
    assert schema["properties"]["needs_you"]["type"] == "string"
    for prompt in (job["prompt"], tasks._tasks_prompt_section({})):
        assert 'updates={"needs_you":' in prompt
        assert 'updates={"needs_you": ""}' in prompt


def test_finish_removes_feature_created_job(tasks, hermes):
    created = _make_job_task(tasks, hermes)
    result = json.loads(
        tasks.handle_track_task(
            {
                "action": "finish",
                "task_id": created["task_id"],
                "result": "build went green",
            }
        )
    )
    assert result["ok"] is True, result
    assert result["removed_job_id"]

    from cron.jobs import list_jobs, use_cron_store

    with use_cron_store(hermes):
        assert list_jobs(include_disabled=True) == []
    stored = _read_store(hermes)["tasks"][created["task_id"]]
    assert stored["state"] == "done"


def test_finish_keeps_preexisting_job(tasks, hermes):
    from cron.jobs import create_job, list_jobs, use_cron_store

    with use_cron_store(hermes):
        job = create_job(prompt="user's own job", schedule="1h")
    args = _create_args(
        title="Watch my backup",
        wake={"kind": "existing_job", "job_id": job["id"]},
    )
    created = json.loads(tasks.handle_track_task(args))
    assert created["ok"] is True, created

    result = json.loads(
        tasks.handle_track_task(
            {"action": "finish", "task_id": created["task_id"], "result": "done"}
        )
    )
    assert result["ok"] is True
    assert not result["removed_job_id"]
    with use_cron_store(hermes):
        assert [j["id"] for j in list_jobs(include_disabled=True)] == [job["id"]]


def test_finish_is_idempotent(tasks, hermes, discord_server):
    created = json.loads(tasks.handle_track_task(_create_args()))
    first = json.loads(
        tasks.handle_track_task(
            {"action": "finish", "task_id": created["task_id"], "result": "done"}
        )
    )
    second = json.loads(
        tasks.handle_track_task(
            {"action": "finish", "task_id": created["task_id"], "result": "done"}
        )
    )
    assert first["ok"] and second["ok"]
    assert first["already_done"] is False
    assert second["already_done"] is True
    messages = discord_server.state.messages[created["thread_id"]]
    assert len(messages) == 2
    assert messages[1]["content"].endswith("\ndone")
    assert "<@4242>" in messages[1]["content"]


def test_list_and_update(tasks, hermes):
    created = json.loads(tasks.handle_track_task(_create_args()))
    listed = json.loads(tasks.handle_track_task({"action": "list"}))
    assert [t["id"] for t in listed["tasks"]] == [created["task_id"]]

    updated = json.loads(
        tasks.handle_track_task(
            {
                "action": "update",
                "task_id": created["task_id"],
                "updates": {"title": "Check the oven NOW"},
            }
        )
    )
    assert updated["ok"] is True
    assert updated["task"]["title"] == "Check the oven NOW"

    json.loads(
        tasks.handle_track_task(
            {"action": "drop", "task_id": created["task_id"], "reason": "no need"}
        )
    )
    assert json.loads(tasks.handle_track_task({"action": "list"}))["tasks"] == []
    with_closed = json.loads(
        tasks.handle_track_task({"action": "list", "include_closed": True})
    )
    assert len(with_closed["tasks"]) == 1


# ---------------------------------------------------------------------------
# Tick: reminders, repair, job health, corruption
# ---------------------------------------------------------------------------


def _tick(tasks, hermes) -> None:
    tasks._tick_home(hermes)


def test_due_reminder_posted_exactly_once_under_concurrent_ticks(
    tasks, hermes, discord_server
):
    created = json.loads(
        tasks.handle_track_task(_create_args(wake={"kind": "due", "at": _past()}))
    )
    assert created["ok"] is True, created

    threads = [
        threading.Thread(target=_tick, args=(tasks, hermes)) for _ in range(2)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    _tick(tasks, hermes)  # and a third, sequential one

    reminders = [
        m
        for m in discord_server.state.messages.get(created["thread_id"], [])
        if "⏰ **Reminder:" in m["content"]
    ]
    assert len(reminders) == 1, [m["content"] for m in reminders]


def test_lost_watermark_heals_from_nonce_without_duplicate(
    tasks, hermes, discord_server
):
    created = json.loads(
        tasks.handle_track_task(_create_args(wake={"kind": "due", "at": _past()}))
    )
    _tick(tasks, hermes)
    before = len(discord_server.state.all_messages())

    # Simulate the crash window: Discord HAS the reminder (nonce-deduped),
    # the store lost the watermark.

    store_path = hermes / "home_server" / "tasks.json"
    raw = json.loads(store_path.read_text())
    for task in raw["tasks"]:
        if task["id"] == created["task_id"]:
            task["last_posted_for"] = ""
    store_path.write_text(json.dumps(raw))
    _tick(tasks, hermes)

    assert len(discord_server.state.all_messages()) == before
    healed = _read_store(hermes)["tasks"][created["task_id"]]
    assert healed["last_posted_for"]


def test_archived_thread_is_reopened(tasks, hermes, discord_server):
    created = json.loads(tasks.handle_track_task(_create_args()))
    discord_server.state.channels[created["thread_id"]]["thread_metadata"][
        "archived"
    ] = True

    _tick(tasks, hermes)

    thread = discord_server.state.channels[created["thread_id"]]
    assert thread["thread_metadata"]["archived"] is False


def test_deleted_thread_is_recreated_and_seeded(tasks, hermes, discord_server):
    created = json.loads(tasks.handle_track_task(_create_args()))
    del discord_server.state.channels[created["thread_id"]]

    _tick(tasks, hermes)

    stored = _read_store(hermes)["tasks"][created["task_id"]]
    assert stored["thread_id"] != created["thread_id"]
    new_thread = discord_server.state.channels[stored["thread_id"]]
    assert new_thread["parent_id"] == _TASKS_CHANNEL_ID
    # The replacement thread gets participation + session seeding too.
    assert any(t[0] == stored["thread_id"] for t in _SEEDED)


def test_broken_linked_job_flagged_once(
    tasks, hermes, discord_server
):
    created = _make_job_task(tasks, hermes)
    from cron.jobs import remove_job, use_cron_store

    with use_cron_store(hermes):
        stored = _read_store(hermes)["tasks"][created["task_id"]]
        remove_job(stored["wake"]["job_id"])

    _tick(tasks, hermes)
    _tick(tasks, hermes)

    fault_messages = [
        m
        for m in discord_server.state.messages.get(created["thread_id"], [])
        if "is broken:" in m["content"]
    ]
    assert len(fault_messages) == 1, [m["content"] for m in fault_messages]
    thread = discord_server.state.channels[created["thread_id"]]
    assert _TAGS["Broken"] in thread["applied_tags"]


def test_check_by_flags_needs_you_after_deadline(tasks, hermes, discord_server):
    created = json.loads(
        tasks.handle_track_task(
            _create_args(
                task_type="waiting",
                wake={"kind": "check_by", "at": _past()},
            )
        )
    )
    _tick(tasks, hermes)
    thread = discord_server.state.channels[created["thread_id"]]
    assert _TAGS["Needs you"] in thread["applied_tags"]


def test_corrupt_store_is_reported_and_preserved(tasks, hermes):
    store_path = hermes / "home_server" / "tasks.json"
    store_path.parent.mkdir(parents=True, exist_ok=True)
    store_path.write_text("{ not json !!!")
    before = store_path.read_bytes()

    result = json.loads(tasks.handle_track_task({"action": "list"}))
    assert result["ok"] is False
    assert "corrupt" in result["error"].lower()
    assert store_path.read_bytes() == before  # never silently overwritten


def test_two_homes_are_isolated(tasks, hermes, discord_server, monkeypatch, tmp_path):
    created = json.loads(tasks.handle_track_task(_create_args()))
    assert created["ok"] is True

    other = tmp_path / "other-home"
    (other / "home_server").mkdir(parents=True)
    (other / "secrets").mkdir(parents=True)
    from plugins.home_server.core import DISCORD_TOKEN_ENV_KEY

    (other / "secrets" / "discord.env").write_text(
        f"{DISCORD_TOKEN_ENV_KEY}=other-fake-token\n", encoding="utf-8"
    )
    from plugins.home_server.core import save_state

    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    token = set_hermes_home_override(str(other))
    try:
        save_state(
            {
                "guild_id": GUILD,
                "channel_meta": {
                    "tasks": {"id": _TASKS_CHANNEL_ID, "kind": 15, "tags": dict(_TAGS)}
                },
            }
        )
        listed = json.loads(tasks.handle_track_task({"action": "list"}))
    finally:
        reset_hermes_home_override(token)
    assert listed["tasks"] == []


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_register_wires_tool_hook_and_prompt_section():
    calls: Dict[str, Any] = {"tools": [], "hooks": [], "sections": []}

    class FakeCtx:
        def register_tool(self, name, **kwargs):
            calls["tools"].append((name, kwargs))

        def register_hook(self, name, callback):
            calls["hooks"].append((name, callback))

        def register_system_prompt_section(self, section_id, content, **kwargs):
            calls["sections"].append((section_id, content))

    tasks_mod.register(FakeCtx())

    (tool_name, tool_kwargs), = calls["tools"]
    assert tool_name == "track_task"
    assert tool_kwargs["toolset"] == "home_server"
    assert tool_kwargs["check_fn"] is tasks_mod.tool_available
    schema = tool_kwargs["schema"]
    assert set(schema["parameters"]["properties"]["action"]["enum"]) == {
        "create", "list", "update", "finish", "drop",
    }
    assert (("on_gateway_start", calls["hooks"][0][1]),) == tuple(calls["hooks"])
    (section_id, content), = calls["sections"]
    assert section_id == "home_server_tasks"
    assert callable(content)  # static text gated on a recorded channel


def test_prompt_section_gated_on_channel_meta(tasks, hermes):
    assert "track_task" in tasks_mod._tasks_prompt_section({})

    from plugins.home_server.core import save_state

    save_state({"guild_id": GUILD, "channel_meta": {}})
    assert tasks_mod._tasks_prompt_section({}) == ""


def test_retry_markers_and_execution_ledger(tasks, hermes):
    from cron.executions import create_execution, finish_execution, mark_execution_running
    from cron.jobs import create_job, update_job, use_cron_store

    with use_cron_store(hermes):
        jid = create_job(prompt="watch", schedule="every 1h")["id"]
        run = create_execution(jid, source="test")
        mark_execution_running(run["id"])
        finish_execution(run["id"], success=False, error="lost build")
        facts = tasks._gather_job_facts([jid])[jid]
        assert facts["latest_execution_error"] == "lost build"
        assert not facts["scheduler_retry"]
        update_job(jid, {"quota_hold_until": _future()})
        assert tasks._gather_job_facts([jid])[jid]["scheduler_retry"]
        update_job(jid, {"quota_hold_until": _past(), "unreachable_retry": {"attempt": 1}})
        assert tasks._gather_job_facts([jid])[jid]["scheduler_retry"]
        run = create_execution(jid, source="test")
        finish_execution(run["id"], success=True)
        update_job(jid, {"run_claim": {"claimed_at": _past(1440)}})
        assert not tasks._gather_job_facts([jid])[jid]["interrupted"]


def test_idle_home_skips_bridge(hermes, monkeypatch, caplog):
    from unittest.mock import Mock

    stop = Mock()
    stop.is_set.side_effect = [False, False, True]
    monkeypatch.setattr(tasks_mod, "_tick_stop", stop)
    monkeypatch.setattr(tasks_mod, "_task_homes", lambda: [hermes])
    monkeypatch.setattr(tasks_mod, "_go_binary", lambda: pytest.fail("idle build"))
    tasks_mod._tick_loop()
    assert not [r for r in caplog.records if r.name == tasks_mod.__name__]
    assert not (hermes / "home_server").exists()


@pytest.mark.parametrize("failure", ["missing", "deleted", "corrupt"])
def test_task_incident_visible_once(tasks, hermes, discord_server, make_discord, monkeypatch, failure):
    from plugins.home_server import core

    created = json.loads(tasks.handle_track_task(_create_args()))
    state = core.load_state()
    state["channels"]["notifications"] = {"other": "987"}
    discord = make_discord()
    discord.add_channel(id="987", name="other", type=0)
    client = core.discord_client(http_fn=discord)
    monkeypatch.setattr(core, "discord_client", lambda: client)
    path = hermes / "home_server" / "tasks.json"
    saved = path.read_bytes()
    channels = dict(discord_server.state.channels)
    for incident in (1, 2):
        core.save_state(dict(state, channel_meta={}) if failure == "missing" else state)
        if failure == "deleted":
            del discord_server.state.channels[_TASKS_CHANNEL_ID]
            del discord_server.state.channels[created["thread_id"]]
        if failure == "corrupt":
            path.write_bytes(b"{bad")
        for _ in range(2):
            _tick(tasks, hermes)
        assert len(discord.messages) == incident
        notice = list(discord.messages.values())[-1]
        assert notice["channel_id"] == "987"
        assert notice["allowed_mentions"] == {"parse": []}
        assert ("tasks.json" if failure == "corrupt" else "/sethomeserver") in str(notice)
        if failure == "corrupt":
            assert path.read_bytes() == b"{bad"
            path.write_bytes(saved)
        discord_server.state.channels.update(channels)
        core.save_state(dict(core.load_state(), channel_meta=state["channel_meta"]))
        _tick(tasks, hermes)


def test_replacement_retargets_owned_watcher(tasks, hermes, discord_server):
    from cron.jobs import get_job, use_cron_store

    created = _make_job_task(tasks, hermes)
    del discord_server.state.channels[created["thread_id"]]
    _tick(tasks, hermes)
    task = _read_store(hermes)["tasks"][created["task_id"]]
    with use_cron_store(hermes):
        job = get_job(task["wake"]["job_id"])
    assert task["thread_id"] != created["thread_id"]
    assert job["deliver"] == f"discord:{task['channel_id']}:{task['thread_id']}"
    assert task["thread_id"] in job["prompt"]
    assert "is the build green?" in job["prompt"]


def test_running_watcher_finishes_itself(tasks, hermes, discord_server, monkeypatch):
    from unittest.mock import Mock
    from cron import scheduler
    from cron.executions import latest_execution
    from cron.jobs import get_job, use_cron_store, self_removal_delivery_allowed

    created = _make_job_task(tasks, hermes)
    tid = created["task_id"]
    jid = _read_store(hermes)["tasks"][tid]["wake"]["job_id"]

    def watcher(job, **kwargs):
        assert latest_execution(jid)["status"] == "running"
        assert "is the build green?" in job["prompt"]
        result = json.loads(tasks.handle_track_task({
            "action": "finish", "task_id": tid, "result": "build went green",
        }))
        assert result["removed_job_id"] == jid
        assert self_removal_delivery_allowed(jid)
        return True, "build went green", scheduler.SILENT_MARKER, None

    deliver = Mock(return_value=None)
    monkeypatch.setattr(scheduler, "_launch_external_cron_worker", lambda job: False)
    monkeypatch.setattr(scheduler, "run_job", watcher)
    monkeypatch.setattr(scheduler, "_deliver_result", deliver)
    with use_cron_store(hermes):
        assert scheduler.run_one_job(get_job(jid))
        row = latest_execution(jid)
        assert row["status"] == "completed", row
        assert row["delivery_outcome"] == "suppressed"
        assert get_job(jid) is None
    deliver.assert_not_called()
    _tick(tasks, hermes)
    assert _read_store(hermes)["tasks"][tid]["state"] == "done"
    messages = discord_server.state.messages[created["thread_id"]]
    assert len(messages) == 2 and "build went green" in messages[1]["content"]


def test_default_discord_and_cron_model_tools(tasks, hermes, monkeypatch):
    from cron import scheduler
    from hermes_cli import plugins
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import _get_platform_tools
    from model_tools import get_tool_definitions

    plugins.discover_plugins(force=True)
    cfg = load_config()
    for platform, enabled, disabled in (
        ("discord", _get_platform_tools(cfg, "discord"), []),
        ("cron", scheduler._resolve_cron_enabled_toolsets({}, cfg),
         scheduler._resolve_cron_disabled_toolsets(cfg)),
    ):
        definitions = get_tool_definitions(enabled_toolsets=enabled,
                                           disabled_toolsets=disabled, quiet_mode=True)
        assert "track_task" in {d["function"]["name"] for d in definitions}, platform
        sections = plugins.render_system_prompt_sections({"platform": platform})
        assert any("track_task" in s.content for s in sections)

    started = threading.Event()
    monkeypatch.setattr(tasks, "start_tick_loop", started.set)
    for callback in plugins.iter_hook_callbacks("on_gateway_start"):
        if callback.__module__ == tasks.__name__:
            callback()
    assert started.is_set()
