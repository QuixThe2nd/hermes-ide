"""Direct writers of the shared ``state.db`` honour the live-DB guard, as ``SessionDB`` does.

Each case is a child process with a fake HOME and a rebuilt environment (no HERMES_HOME, isolation
marker or bypass). The pytest children run a probe file outside ``tests/``, so the hermetic conftest
never loads: the shape in which a stray test run resolves the production database.
"""

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

_LEDGER_PROBE = """
    from {module} import _transaction
    with _transaction() as conn:
        conn.execute("SELECT * FROM {table}").fetchall()
"""
LEDGERS = [
    pytest.param(_LEDGER_PROBE.format(module=module, table=table), id=table)
    for module, table in (
        ("tools.async_delegation", "async_delegations"),
        ("gateway.delivery_ledger", "delivery_obligations"),
    )
]


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


def _run(home, *argv, **env):
    return subprocess.run(
        [sys.executable, *argv],
        env={"PATH": "/usr/bin:/bin", "HOME": str(home), "PYTHONPATH": str(REPO_ROOT), **env},
        cwd=home.parent, capture_output=True, text=True, timeout=120,
    )


def _run_under_pytest(home, body, **env):
    probe = home.parent / "test_probe.py"
    probe.write_text(f"def test_probe():{body}", encoding="utf-8")
    return _run(home, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(probe), **env)


@pytest.mark.parametrize("body", LEDGERS)
def test_ledger_refuses_to_create_the_production_db(home, body):
    result = _run_under_pytest(home, body)
    created = sorted(path.name for path in (home / ".hermes").glob("state.db*"))
    assert created == [], f"production state.db created\n{result.stdout}"
    assert "RuntimeError: live-system guard" in result.stdout, result.stdout + result.stderr


def test_mission_control_refuses_to_write_the_production_db(home):
    # Its write mode never creates the file, so the production database has to exist first.
    (home / ".hermes").mkdir()
    (home / ".hermes" / "state.db").touch()
    result = _run_under_pytest(home, """
    import pytest
    from plugins.mission_control import server
    server._connect_db(server.MAIN_DB).close()  # read-only opens stay allowed
    with pytest.raises(RuntimeError, match="live-system guard"):
        server._connect_db(server.MAIN_DB, write=True)
""")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("body", LEDGERS)
def test_custom_hermes_home_still_opens_under_pytest(home, body):
    custom = home.parent / "custom"
    result = _run_under_pytest(home, body, HERMES_HOME=str(custom))
    assert result.returncode == 0, result.stdout + result.stderr
    assert (custom / "state.db").exists()
    assert not (home / ".hermes" / "state.db").exists()


@pytest.mark.parametrize("body", LEDGERS)
def test_non_test_process_still_opens_the_default_db(home, body):
    # A child of this run is a test context by ancestry, so a genuine user process cannot be spawned
    # from here. Stub the predicate in the child instead of weakening the guard; HOME is still fake.
    code = f"import hermes_state\nhermes_state._in_test_context = lambda: False\ndef main():{body}\nmain()"
    result = _run(home, "-c", code)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (home / ".hermes" / "state.db").exists()
