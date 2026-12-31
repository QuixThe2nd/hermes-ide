"""One agent run per existing profile updates its memories after the Hermes IDE → Mesmer rename.

These drive the gateway's housekeeping chore against real homes, the real Go helper and the real
cron store; the end-to-end test also uses the real ticker and agent, with only the model stubbed.
"""
import json
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import gateway.run as gateway_run
from cron import executions, jobs
from cron.scheduler_provider import InProcessCronScheduler, _profile_cron_scope
from gateway import rename_memory
from hermes_cli.rename_memory import mark_fresh
from hermes_constants import get_hermes_home

MODULE = Path(__file__).resolve().parents[2] / "internal" / "renamememory"


@pytest.fixture(scope="module")
def built_helper(tmp_path_factory):
    if shutil.which("go") is None:
        pytest.skip("no Go toolchain to build the helper")
    binary = tmp_path_factory.mktemp("renamememory") / "renamememory"
    subprocess.run(["go", "build", "-o", str(binary), "./cmd/renamememory"], cwd=MODULE, check=True, timeout=300)
    return str(binary)


@pytest.fixture
def helper(built_helper, monkeypatch):
    monkeypatch.setattr(rename_memory, "_HELPER", SimpleNamespace(peek=lambda: built_helper))


@pytest.fixture
def homes(helper):
    """An existing default profile and an existing named one, served by one gateway."""
    root = get_hermes_home()
    found = {"default": root, "ops": root / "profiles" / "ops"}
    for name, home in found.items():
        (home / "memories").mkdir(parents=True, exist_ok=True)
        (home / "memories" / "MEMORY.md").write_text(f"{name} runs Hermes IDE", encoding="utf-8")
        (home / "SOUL.md").write_text(f"I am {name}, on Hermes IDE.", encoding="utf-8")
        configure(home)
    return found


def configure(home, **settings):
    (home / "config.yaml").write_text(yaml.safe_dump(settings or {"timezone": "UTC"}), encoding="utf-8")


def start_gateway(shared=True):
    """A newly started gateway; each call to the result is one housekeeping tick."""
    return rename_memory.memory_update_chore(
        SimpleNamespace(config=SimpleNamespace(multiplex_profiles=shared, profiles_to_serve=None)))


def jobs_of(home):
    with _profile_cron_scope(home):
        return jobs.list_jobs(include_disabled=True)


def record_of(home):
    return json.loads((home / "mesmer_rename" / "state.json").read_text(encoding="utf-8"))


def test_each_served_profile_gets_one_job_in_its_own_store(homes):
    start_gateway()()
    for name, home in homes.items():
        (job,) = jobs_of(home)
        assert f'profile "{name}", whose home folder is {home}.' in job["prompt"]
        assert record_of(home)["job_id"] == job["id"]
        (backup,) = record_of(home)["backups"]
        assert (Path(backup) / "memories" / "MEMORY.md").read_text(encoding="utf-8") == f"{name} runs Hermes IDE"
        assert Path(backup).is_relative_to(home)


def test_overlapping_and_restarted_gateways_create_one_job_per_profile(homes):
    ready = threading.Barrier(2)
    gateways = [start_gateway(), start_gateway()]
    threads = [threading.Thread(target=lambda tick=tick: (ready.wait(), tick())) for tick in gateways]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    start_gateway()()
    for home in homes.values():
        assert len(jobs_of(home)) == 1
        finish_run(home, success=True)
    start_gateway()()
    start_gateway()()
    for home in homes.values():
        assert record_of(home)["status"] == "done"
        assert len(jobs_of(home)) == 1


def finish_run(home, success):
    """Write the result cron would record for the current attempt."""
    with _profile_cron_scope(home):
        job_id, error = record_of(home)["job_id"], None if success else "model offline"
        run = executions.create_execution(job_id, source="test")
        jobs.mark_job_run(job_id, success, error)
        executions.finish_execution(run["id"], success=success, error=error)


def test_failed_runs_stop_after_three_and_say_so(homes, caplog):
    home = homes["ops"]
    for attempt in (1, 2, 3):
        start_gateway()()
        assert len(jobs_of(home)) == attempt
        finish_run(home, success=False)
        start_gateway()()
        due = record_of(home)
        due.pop("not_before", None)  # the wait before the next attempt is over
        (home / "mesmer_rename" / "state.json").write_text(json.dumps(due), encoding="utf-8")
    start_gateway()()
    assert len(jobs_of(home)) == 3
    assert record_of(home)["status"] == "failed"
    assert "profile 'ops': gave up after 3 attempts: the run failed: model offline" in caplog.text


def test_only_the_launch_profile_runs_when_the_gateway_serves_one(homes):
    start_gateway(shared=False)()
    assert len(jobs_of(homes["default"])) == 1
    assert not (homes["ops"] / "mesmer_rename").exists()


def test_deleting_the_job_before_it_runs_is_final(homes):
    tick = start_gateway()
    tick()
    with _profile_cron_scope(homes["ops"]):
        jobs.remove_job(record_of(homes["ops"])["job_id"])
    tick()
    start_gateway()()
    assert record_of(homes["ops"])["status"] == "removed"
    assert jobs_of(homes["ops"]) == []


def _opt_out(home):
    configure(home, memory={"rename_update": False})


def _unreadable_config(home):
    (home / "config.yaml").write_text("memory: [unclosed", encoding="utf-8")


def _unusable_backup_folder(home):
    (home / "backups").write_text("a file where the folder belongs", encoding="utf-8")


def _created_after_the_rename(home):
    mark_fresh(home)


@pytest.mark.parametrize("prevent", [_opt_out, _unreadable_config, _unusable_backup_folder, _created_after_the_rename])
@pytest.mark.parametrize("name", ["default", "ops"])
def test_a_profile_that_must_not_run_does_not_hold_up_the_other(homes, prevent, name):
    prevent(homes[name])
    start_gateway()()
    assert {n: len(jobs_of(home)) for n, home in homes.items()} == {"default": 1, "ops": 1, name: 0}


def test_new_install_never_builds_the_helper(homes, monkeypatch):
    for home in homes.values():
        mark_fresh(home)
    used = []
    monkeypatch.setattr(rename_memory, "_HELPER", SimpleNamespace(peek=lambda: used.append("peek")))
    start_gateway()()
    assert used == []


def test_missing_helper_is_requested_once_and_retried_at_a_later_start(homes, monkeypatch, built_helper):
    builds = []
    monkeypatch.setattr(rename_memory, "_HELPER",
                        SimpleNamespace(peek=lambda: None, warm=lambda: builds.append(True)))
    tick = start_gateway()
    tick()
    tick()
    assert builds == [True]
    assert not any((home / "mesmer_rename").exists() for home in homes.values())
    monkeypatch.setattr(rename_memory, "_HELPER", SimpleNamespace(peek=lambda: built_helper))
    start_gateway()()
    assert [len(jobs_of(home)) for home in homes.values()] == [1, 1]


def test_housekeeping_starts_the_update_and_survives_its_failure(homes, monkeypatch):
    class TwoTicks(threading.Event):
        waits = 0

        def wait(self, timeout=None):
            self.waits += 1
            return self.waits > 1 and self.set()

    runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=True, profiles_to_serve=None))
    real = rename_memory._advance

    def broken(binary, name, home):
        if name == "default":
            raise OSError("disk full")
        return real(binary, name, home)

    monkeypatch.setattr(rename_memory, "_advance", broken)
    stop = TwoTicks()
    gateway_run._start_gateway_housekeeping(stop, interval=0, runner=runner)
    assert stop.waits == 2
    assert [len(jobs_of(home)) for home in homes.values()] == [0, 1]


def test_report_goes_to_the_profiles_own_notification_channel(homes):
    configure(homes["ops"], platforms={"discord": {"enabled": True, "notification_channel": {
        "platform": "discord", "chat_id": "1234567890", "thread_id": "99", "name": "ops"}}})
    start_gateway()()
    assert {name: jobs_of(home)[0]["deliver"] for name, home in homes.items()} == {
        "default": "local", "ops": "discord:1234567890:99"}


class Stub:
    """Stands in for each profile's model and its Hindsight server, and records who called with what."""

    def __init__(self):
        self.model_calls, self.bank_calls = [], []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_GET(self):
                self._reply({})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
                key = self.headers.get("authorization", "").removeprefix("Bearer ")
                if "/banks/" in self.path:
                    bank = self.path.split("/banks/")[1].split("/")[0]
                    stub.bank_calls.append((bank, key))
                    return self._reply({"results": [], "success": True, "bank_id": bank, "items_count": 1, "async": False})
                if not self.path.endswith("/chat/completions"):
                    return self._reply({})
                stub.model_calls.append({**body, "key": key})
                self._stream(stub.answer(body))

            def _reply(self, payload):
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _stream(self, delta):
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                stop = "tool_calls" if "tool_calls" in delta else "stop"
                for part, reason in ((delta, None), ({}, stop)):
                    chunk = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m",
                             "choices": [{"index": 0, "delta": part, "finish_reason": reason}]}
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @staticmethod
    def answer(body):
        """First turn: use one tool per store. Second turn: report."""
        if body["messages"][-1]["role"] == "tool":
            return {"role": "assistant", "content": "Updated MEMORY.md and SOUL.md."}
        task = next(m["content"] for m in body["messages"] if m["role"] == "user")
        home = str(task).split("whose home folder is ")[1].split(".\n")[0]
        calls = (("memory", {"action": "replace", "target": "memory", "old_text": "Hermes IDE",
                             "content": "This profile runs Mesmer"}),
                 ("patch", {"path": f"{home}/SOUL.md", "old_string": "Hermes IDE", "new_string": "Mesmer"}),
                 ("hindsight_recall", {"query": "Hermes IDE"}))
        return {"role": "assistant", "tool_calls": [
            {"index": n, "id": f"call_{n}", "type": "function",
             "function": {"name": tool, "arguments": json.dumps(args)}}
            for n, (tool, args) in enumerate(calls)]}


def test_each_run_uses_its_own_profile(homes, monkeypatch):
    """Real ticker, real agent and real Hindsight client; only the HTTP server is a stand-in."""
    from agent.secret_scope import set_multiplex_active

    pytest.importorskip("hindsight_client")
    stub = Stub()
    for name, home in homes.items():
        configure(home, model={"provider": "custom", "default": f"{name}-model", "base_url": f"{stub.url}/v1",
                               "key_env": "STUB_MODEL_KEY"}, memory={"provider": "hindsight"})
        (home / ".env").write_text(f"STUB_MODEL_KEY={name}-model-key\nHINDSIGHT_API_KEY={name}-bank-key\n")
        (home / "hindsight").mkdir()
        (home / "hindsight" / "config.json").write_text(json.dumps(
            {"mode": "local_external", "api_url": stub.url, "bank_id": f"{name}-bank"}))
    set_multiplex_active(True)
    stop = threading.Event()
    try:
        tick = start_gateway()
        tick()
        for home in homes.values():
            with _profile_cron_scope(home):
                jobs.trigger_job(record_of(home)["job_id"])
        threading.Thread(target=InProcessCronScheduler().start, args=(stop,), daemon=True, kwargs={
            "interval": 1, "profile_homes": list(homes.items()), "default_profile": "default"}).start()
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and any(record_of(h)["status"] != "done" for h in homes.values()):
            time.sleep(0.5)
            tick()
    finally:
        stop.set()
        set_multiplex_active(False)
        stub.server.shutdown()

    for name, home in homes.items():
        assert record_of(home)["status"] == "done"
        assert (home / "memories" / "MEMORY.md").read_text(encoding="utf-8") == "This profile runs Mesmer"
        assert (home / "SOUL.md").read_text(encoding="utf-8") == f"I am {name}, on Mesmer."
        (report,) = (home / "cron" / "output" / record_of(home)["job_id"]).iterdir()
        assert "Updated MEMORY.md and SOUL.md." in report.read_text(encoding="utf-8")
        mine = [c for c in stub.model_calls if str(home) + ".\n" in json.dumps(c["messages"][1]).replace("\\n", "\n")]
        assert {(c["model"], c["key"]) for c in mine} == {(f"{name}-model", f"{name}-model-key")}
        assert f"I am {name}, on Hermes IDE." in mine[0]["messages"][0]["content"]
        assert (f"{name}-bank", f"{name}-bank-key") in stub.bank_calls
