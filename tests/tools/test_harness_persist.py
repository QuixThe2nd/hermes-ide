"""A tool harness launched from a service must outlive that service being stopped."""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.platforms("linux")


def test_detached_wrapper_is_not_a_py_file(tmp_path, monkeypatch):
    # The wrapper lands next to the stdout log — which can be a checkout root
    # (an omp run without a directory of its own). A ``*.py`` name
    # there is picked up by setup.py's root-module scan; the stem is not a valid
    # identifier and the wheel build fails. The wrapper runs as
    # ``sys.executable <path>``, so it needs no suffix at all.
    import tools.harness_persist as hp

    launched = {}

    def fake_run(cmd, **kwargs):
        launched["cmd"] = cmd

        class _Done:
            returncode = 0

        return _Done()

    monkeypatch.setattr(hp.subprocess, "run", fake_run)
    monkeypatch.setattr(hp, "active_service_main_pid", lambda unit: os.getpid())
    hp.launch_detached_service(
        ["/bin/true"], cwd=str(tmp_path), env={},
        stdout_path=tmp_path / ".hermes-agent-cli.out", stderr_path=tmp_path / "err",
    )
    wrapper = tmp_path / ".hermes-agent-cli.out.run"
    assert wrapper.is_file()
    assert not (tmp_path / ".hermes-agent-cli.out.run.py").exists()
    runner_arg = launched["cmd"][launched["cmd"].index("--") + 2]
    assert runner_arg == str(wrapper)
    assert not runner_arg.endswith(".py")


def _stop(unit: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "stop", unit], check=False, capture_output=True, text=True, timeout=30
    )


def _can_start_transient_unit() -> tuple[bool, str]:
    """Probe whether this user may start a transient system unit via systemd-run."""
    true_binary = shutil.which("true") or "/bin/true"
    try:
        probe = subprocess.run(
            [
                "systemd-run", "--collect",
                f"--unit=hermes-harness-probe-{uuid.uuid4().hex}.service",
                "--property=Type=exec", "--", true_binary,
            ],
            check=False, capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if probe.returncode == 0:
        return True, ""
    return False, probe.stderr.strip() or probe.stdout.strip()


def test_detached_harness_survives_caller_unit_stop():
    from tools.harness_persist import active_service_main_pid, launch_detached_service

    able, detail = _can_start_transient_unit()
    if not able:
        pytest.skip(f"systemd-run refused for this user: {detail}")

    caller = "probe-harness-persist-test.service"
    work = Path(tempfile.mkdtemp(prefix="harness-persist-test-", dir="/tmp"))
    receipt = work / "receipt"
    sibling = work / "sibling"
    worker = work / "worker.py"
    worker.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, %r)\n"
        "from tools.harness_persist import launch_detached_service\n"
        "work = Path(%r)\n"
        "sibling = subprocess_pid = None\n"
        "import subprocess\n"
        "child = subprocess.Popen(['/usr/bin/sleep', '90'])\n"
        "launched = launch_detached_service(\n"
        "    ['/usr/bin/sleep', '90'], cwd=str(work), env={'PATH': '/usr/bin:/bin'},\n"
        "    stdout_path=work / 'out', stderr_path=work / 'err',\n"
        ")\n"
        "Path(%r).write_text(launched['unit'] + '\\n' + str(launched['pid']) + '\\n' + launched['cgroup'] + '\\n' + str(child.pid))\n"
        "time.sleep(120)\n" % (str(Path(__file__).resolve().parents[2]), str(work), str(receipt))
    )
    try:
        subprocess.run(
            [
                "systemd-run", "--collect", f"--unit={caller}", "--property=KillMode=mixed",
                "--property=Type=exec", f"--working-directory={work}", "--",
                sys.executable, str(worker),
            ],
            check=True, capture_output=True, text=True, timeout=30,
        )
        deadline = time.time() + 20
        while time.time() < deadline and not receipt.exists():
            time.sleep(0.2)
        assert receipt.exists(), "caller did not launch the harness"
        unit, pid, cgroup, sibling_pid = receipt.read_text().splitlines()
        pid = int(pid)
        sibling_pid = int(sibling_pid)
        assert not cgroup.endswith(f"/{caller}")
        stop = _stop(caller)
        if stop.returncode != 0:
            # Hosted CI runners refuse systemctl stop for policy reasons
            # ("Access denied as the requested operation requires interactive
            # authentication"). That is an environment limit, not a product
            # failure — the survival assertions below are only meaningful when
            # the caller unit could actually be stopped.
            detail = (stop.stderr or stop.stdout or "").strip()
            pytest.skip(f"systemctl stop {caller} refused (rc={stop.returncode}): {detail}")
        time.sleep(1)
        assert Path(f"/proc/{sibling_pid}").exists() is False
        assert Path(f"/proc/{pid}").exists()
        assert active_service_main_pid(unit) == pid
        assert Path(f"/proc/{pid}/cgroup").read_text().strip().endswith(f"/{unit}")
    finally:
        if receipt.exists():
            _stop(receipt.read_text().splitlines()[0])
        _stop(caller)


@pytest.mark.parametrize("failure", ["rejected", "hangs"])
def test_failed_launch_does_not_name_the_environment(tmp_path, monkeypatch, failure):
    """Callers log this error and store it as the delegation's result."""
    import tools.harness_persist as hp

    def systemd_run(cmd, *, timeout, check=False, **_kwargs):
        if failure == "hangs":
            raise subprocess.TimeoutExpired(cmd, timeout)
        result = subprocess.CompletedProcess(cmd, 1, "", "Cannot assign API_KEY=sk-secret: Access denied")
        if check:
            result.check_returncode()
        return result

    monkeypatch.setattr(subprocess, "run", systemd_run)
    now = [0.0]  # a launch that hangs waits for its start: only sleeping passes this time
    monkeypatch.setattr(hp, "time", SimpleNamespace(
        time=lambda: now[0], monotonic=lambda: now[0], sleep=lambda seconds: now.append(now.pop() + seconds)))
    with pytest.raises(Exception) as failed:
        hp.launch_detached_service(
            ["agent"], cwd=str(tmp_path), env={"API_KEY": "sk-secret"}, unit="hermes-harness-x.service",
            stdout_path=tmp_path / "out", stderr_path=tmp_path / "err")

    assert "sk-secret" not in "".join(traceback.format_exception(failed.value))
    assert "hermes-harness-x.service" in str(failed.value)
    if failure == "rejected":
        assert "Access denied" in str(failed.value)
