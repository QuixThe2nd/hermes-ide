"""Replacing an outdated Discord hub: child processes on a temporary socket, with fakes for systemctl and os.kill."""

import json
import os
import signal
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from gateway import code_skew, hub_refresh, restart_hub
from gateway.config import GatewayConfig
from gateway.hub_refresh import Hub, Outcome, SystemHost
from gateway.run import GatewayRunner
from hermes_cli.build_info import get_code_identity
from plugins.platforms.discord.hub import default_socket_path, peer_pid

ROOT = Path(__file__).resolve().parents[2]
TABLE = json.loads((ROOT / "internal/hubrefresh/testdata/refresh_cases.json").read_text(encoding="utf-8"))
SHA = get_code_identity()["sha"]
LEGACY = '{"id":1,"error":"attach is required before hub RPC"}\n'
CURRENT = json.dumps({"id": 1, "result": {"sha": SHA, "pid": 1}}) + "\n"
# Answers each connection with argv[2], or never when that is "hang", until stdin closes.
STAND_IN = """
import socket, sys, threading
server = socket.socket(socket.AF_UNIX)
server.bind(sys.argv[1])
server.listen()
def serve():
    while conn := server.accept()[0]:
        conn.recv(65536)
        conn.sendall(sys.argv[2].encode())
        conn.close()
sys.argv[2] == "hang" or threading.Thread(target=serve, daemon=True).start()
print(flush=True)
sys.stdin.read()
"""
PEERCRED = getattr(socket, "SO_PEERCRED", None)


class MacSocket(socket.socket):
    """On Linux, a socket that names its peer only when asked the way macOS wants."""

    def getsockopt(self, *asked):
        assert asked == (0, 0x002, 4)
        return super().getsockopt(socket.SOL_SOCKET, PEERCRED, 12)[:4]


def _table_host(case, actions):
    """Each look takes the next scripted answer and the last one repeats."""
    scripts, pauses = {"probes": case["probes"], **case.get("main_pids", {})}, iter([True] * 5)
    looks = {name: iter(script + script[-1:] * 50) for name, script in scripts.items()}
    act = lambda action, result=None: actions.append(action) or result
    lookup = lambda scope: (0, "lookup failed") if scope in case.get("lookup_fails", []) else (
        next(looks.get(scope, iter([])), 0), "")
    return SimpleNamespace(
        probe=lambda: Hub(**next(looks["probes"])), pause=lambda: next(pauses, False),
        lock=lambda: act("lock", case.get("lock_fails", "")), unlock=lambda: act("unlock"),
        main_pid=lookup, in_hub_unit=lambda _pid: case.get("in_unit", False),
        property=lambda _scope, name: case.get("unit", {}).get(name, ""),
        installed_scope=lambda: case.get("installed", "system"), serves=lambda scope: scope in case.get("serves", []),
        restart=lambda scope: act(f"restart {scope}", case.get("restart_fails", "")),
        stop=lambda pid: act(f"stop {pid}", not case.get("stop_fails")), can_spawn=lambda: case.get("can_spawn", False),
    )


@pytest.mark.parametrize("case", TABLE["judge_cases"], ids=lambda case: case["name"])
def test_judge_matches_the_shared_table(case):
    assert hub_refresh.judge(case["checkout"], Hub(**case["hub"])) == case["want"]


@pytest.mark.parametrize("case", TABLE["refresh_cases"], ids=lambda case: case["name"])
def test_refresh_matches_the_shared_table(case):
    outcome = hub_refresh.refresh(_table_host(case, actions := []), case["checkout"], case["requested_at"])
    assert (outcome, actions) == (case["want"] and Outcome(**case["want"]), case["actions"])


@pytest.fixture
def hubs(monkeypatch, short_af_unix_path):
    """One installation, its endpoint and a healthy system unit running the hub on it."""
    home = short_af_unix_path.parent
    for name in ("HOME", "HERMES_HOME"):  # both, or a TMPDIR under ~/.hermes resolves to the live hub
        monkeypatch.setenv(name, str(home))
    path = default_socket_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(hub_refresh, "_PROC", home / "proc")  # the runner may itself live in the hub's unit
    kills, calls, real_kill = [], [], os.kill
    monkeypatch.setattr(os, "kill", lambda *call: kills.append(call))

    def start(reply):
        if world.child:
            world.child.communicate()
        path.unlink(missing_ok=True)
        world.child = subprocess.Popen(
            [sys.executable, "-c", STAND_IN, str(path), reply], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        world.child.stdout.readline()
        return world.child

    def systemctl(argv, **_kwargs):
        calls.append(argv[1])
        if argv[1] == "restart":
            start(CURRENT)
        shown = {"MainPID": 0 if "--user" in argv else world.child.pid, "KillMode": "process"}
        return SimpleNamespace(returncode=0, stdout="".join(str(shown[arg]) for arg in argv if arg in shown))

    world = SimpleNamespace(
        home=home, path=path, child=None, kills=kills, real_kill=real_kill, calls=calls, start=start,
        consume=lambda run=systemctl: restart_hub.consume_restart_hub_bounce(home, run=run, sleep=lambda _s: None),
        report=lambda: json.loads(restart_hub.hub_result_path(home).read_text(encoding="utf-8")))
    yield world
    if world.child:
        world.child.communicate()


@pytest.mark.parametrize("reply, requested", [(LEGACY, False), (LEGACY, True), (CURRENT, True)])
def test_gateway_start_replaces_the_hub_once(hubs, reply, requested):
    old = hubs.start(reply).pid
    if requested:
        restart_hub.write_hub_pending(hubs.home)
    assert hubs.consume() is True
    report = hubs.report()
    assert (report["success"], report["old_pid"], report["new_pid"]) == (True, old, hubs.child.pid)
    assert hubs.consume() is False
    assert hubs.calls.count("restart") == 1 and hubs.report() == report


@pytest.mark.parametrize("reply, moved", [(None, False), (CURRENT, False), (LEGACY, True)])
def test_gateway_start_without_an_outdated_hub_changes_nothing(hubs, monkeypatch, reply, moved):
    if reply:
        hubs.start(reply)
    monkeypatch.setattr(code_skew, "_boot_fingerprint", "git:main:elsewhere" if moved else None)
    restart_hub.hub_pending_path(hubs.home).write_bytes(b"\xff")  # unreadable, so not a request
    assert hubs.consume() is False
    assert hubs.calls == [] and not [*hubs.path.parent.glob("*.lock")]
    assert not restart_hub.hub_result_path(hubs.home).exists()


@pytest.mark.parametrize("failure", [FileNotFoundError("systemctl"), subprocess.TimeoutExpired("systemctl", 1), None])
def test_failing_systemctl_or_a_busy_gateway_warns_and_keeps_the_hub(hubs, failure):
    hub, busy = hubs.start(LEGACY), SystemHost(hubs.path)
    assert failure or busy.lock() == ""
    assert hubs.consume(Mock(side_effect=failure)) is True
    assert hubs.report()["success"] is False and hub.poll() is None
    assert restart_hub.load_hub_report_line(hubs.home) == f"warning — {hubs.report()['warning']}; gateway restart continued"


@pytest.mark.parametrize("reply, state", [
    (LEGACY, "legacy"), ("", "legacy"), (CURRENT, "answered"), ("hang", "unreachable"), ("[]\n", "unreachable")])
def test_probe_tells_old_hubs_from_silent_ones(hubs, monkeypatch, reply, state):
    monkeypatch.setattr(hub_refresh, "_PROBE_TIMEOUT_S", 0.5 if reply == "hang" else 15.0)
    pid, host = hubs.start(reply).pid, SystemHost(hubs.path)
    hub = host.probe()
    assert (hub.state, hub.pid, hub.sha) == (state, pid, SHA if state == "answered" else "")
    assert host.stop(pid) is False and hubs.kills == [], "it owns the socket but is no Discord hub"


@pytest.mark.parametrize("platform, answer, pid", [
    ("darwin", struct.pack("i", 70000), 70000), ("darwin", b"\x01", None), ("darwin", b"", None),
    ("darwin", OSError(57, "not connected"), None), ("freebsd14", struct.pack("i", 70000), None)])
def test_peer_pid_where_linux_credentials_are_missing(monkeypatch, platform, answer, pid):
    monkeypatch.delattr(socket, "SO_PEERCRED", raising=False)
    monkeypatch.setattr(sys, "platform", platform)  # os-marker: ok — pins the request; the posix test below makes it
    connection = Mock(**{"getsockopt.side_effect": [answer]})
    assert peer_pid(connection) == pid
    assert connection.getsockopt.mock_calls == ([call(0, 0x002, 4)] if platform == "darwin" else [])


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("macos", [False, True])
def test_detached_hub_is_stopped_and_the_next_left_to_the_first_adapter(hubs, monkeypatch, macos):
    systemctl = Mock(side_effect=FileNotFoundError("systemctl") if macos else None,
                     return_value=SimpleNamespace(returncode=1, stdout="", stderr="no unit"))
    hub = subprocess.Popen([sys.executable, "-m", "plugins.platforms.discord.hub", "--socket", str(hubs.path)], cwd=ROOT)
    if macos and PEERCRED:
        monkeypatch.setattr(socket, "socket", MacSocket)
        monkeypatch.delattr(socket, "SO_PEERCRED")
        monkeypatch.setattr(sys, "platform", "darwin")  # os-marker: ok — a real Mac skips this and runs the test as is
    try:
        while (seen := SystemHost(hubs.path).probe()).state == "absent":
            assert hub.poll() is None
            time.sleep(0.1)
        assert (seen.state, seen.pid, seen.sha) == ("answered", hub.pid, SHA)
        assert SystemHost(hubs.home / "other.sock").stop(hub.pid) is False, "a hub on another endpoint"
        for name in ("HERMES_TEST_ISOLATION", "INVOCATION_ID"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(hub_refresh, "get_code_identity", lambda: {"sha": "updated"})
        # The faked signal ends nothing, so the endpoint goes away in its place.
        monkeypatch.setattr(os, "kill", lambda *call: (hubs.kills.append(call), hubs.path.unlink()))
        cgroup = hubs.home / "proc" / str(hub.pid) / "cgroup"
        cgroup.parent.mkdir(parents=True)
        cgroup.write_text(f"0::/system.slice/{hub_refresh.HUB_UNIT}\n", encoding="utf-8")
        assert hubs.consume(systemctl) is True
        assert hubs.report()["success"] is False and hubs.kills == [], "it may share the unit with gateways"
        cgroup.unlink()
        assert hubs.consume(systemctl) is True
    finally:
        hubs.real_kill(hub.pid, signal.SIGTERM)
        hub.wait()
    assert hubs.kills == [(hub.pid, signal.SIGTERM)]
    assert (hubs.report()["old_pid"], hubs.report()["new_pid"]) == (hub.pid, None)
    (log := hubs.home / "logs" / "gateway.log").parent.mkdir(exist_ok=True)
    for pid, ending in ((hub.pid, "its new pid is unknown until the first adapter starts it"), (1, "Attached generation seen")):
        log.write_text(f"[discord] Attached generation g2 to Discord hub pid {pid}\n", encoding="utf-8")
        assert restart_hub.load_hub_report_line(hubs.home) == f"stopped the old Discord hub (pid {hub.pid}); {ending}"


@pytest.mark.parametrize("cgroup, inside", [
    ("0::/system.slice/hermes-discord-hub.service\n", True),
    ("0::/user.slice/user@1000.service/app.slice/hermes-discord-hub.service/child\n", True),
    ("12:pids:/user.slice\n1:name=systemd:/system.slice/hermes-discord-hub.service\n", True),
    ("0::/system.slice/my-hermes-discord-hub.service/hermes-discord-hub.service.d\n", False), (None, False)])
def test_hub_unit_membership_comes_from_the_cgroup(monkeypatch, tmp_path, cgroup, inside):
    monkeypatch.setattr(hub_refresh, "_PROC", tmp_path)
    (path := tmp_path / "42" / "cgroup").parent.mkdir()
    path.write_text(cgroup, encoding="utf-8") if cgroup else path.mkdir()  # a directory cannot be read
    host = SystemHost(tmp_path / "hub.sock")
    assert (host.in_hub_unit(42), host.in_hub_unit(43)) == (inside, False)


@pytest.mark.parametrize("code, shown, pid, failure", [
    (0, "42\n", 42, ""), (0, "0\n", 0, ""), (0, "\n", 0, "no MainPID"), (1, "", 0, "no bus")])
def test_only_a_shown_main_pid_is_an_answer(tmp_path, code, shown, pid, failure):
    run = Mock(return_value=SimpleNamespace(returncode=code, stdout=shown, stderr="no bus"))
    got, why = SystemHost(tmp_path / "hub.sock", run=run).main_pid("system")
    assert got == pid and bool(why) is bool(failure) and failure in why


@pytest.mark.parametrize("wrong", ["", "Restart", "StartLimitIntervalUSec", "WorkingDirectory", "Environment"])
def test_a_unit_serves_only_the_installation_it_names(hubs, wrong):
    unit = {"Restart": "always", "StartLimitIntervalUSec": "0", "WorkingDirectory": str(ROOT),
            "Environment": f'"PATH=/a b" HERMES_HOME={hubs.home.resolve()}', wrong: "other"}
    run = Mock(side_effect=lambda argv, **_: SimpleNamespace(returncode=0, stdout=f"{unit[argv[4]]}\n"))
    assert SystemHost(hubs.path, run=run).serves("system") is (not wrong)


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [True, False])
async def test_pending_overlap_successor_leaves_the_hub_to_its_predecessor(monkeypatch, tmp_path, pending):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(restart_hub, "consume_restart_hub_bounce", consume := Mock())
    runner = GatewayRunner(GatewayConfig(platforms={}, sessions_dir=tmp_path / "sessions"))
    monkeypatch.setattr(runner, "_overlap_successor_pending", pending, raising=False)
    await runner.start()
    await runner.stop()
    assert consume.call_count == (0 if pending else 1)
