"""Pin the legacy tick path for the pre-discovery suite.

``run_tick`` now prefers the discovery-driven accounts wall
(``plugins.quota_channels.modelaccounts``) and only falls back to the
legacy config-driven tick when discovery is unavailable. The tests in
``test_modelaccounts.py`` own the discovery contract; every other file
in this directory was written against the legacy path's seams, so they
pin it explicitly by making discovery report itself unavailable. Kimi
replies are still read by the real Go helper, built on first use.
"""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def go_binary(tmp_path_factory):
    if shutil.which("go") is None:
        pytest.skip("no Go toolchain available for the modelaccounts bridge")
    module_dir = Path(__file__).resolve().parents[3] / "internal" / "modelaccounts"
    dest = tmp_path_factory.mktemp("modelaccounts-bin") / "modelaccounts"
    build = subprocess.run(
        ["go", "build", "-o", str(dest), "./cmd/modelaccounts"],
        cwd=module_dir,
        capture_output=True,
        text=True,
    )
    assert build.returncode == 0, build.stderr
    return str(dest)


@pytest.fixture(autouse=True)
def _legacy_tick_only(request, monkeypatch):
    if request.module.__name__.rsplit(".", 1)[-1] == "test_modelaccounts":
        return
    from plugins.quota_channels import modelaccounts

    monkeypatch.setattr(modelaccounts, "run_accounts_quota", lambda *args, **kwargs: None)
    monkeypatch.setattr(modelaccounts, "_go_binary", lambda: request.getfixturevalue("go_binary"))
