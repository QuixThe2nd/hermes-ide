"""A new install gets the ``mesmer`` command from the installer's own ``setup_path``."""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

pytestmark = pytest.mark.require_symlinks


def _run_setup_path(tmp_path: Path, *, root_fhs: bool) -> tuple[Path, str]:
    install_dir, home, bin_dir = tmp_path / "hermes-agent", tmp_path / "home", tmp_path / "bin"
    for directory in (install_dir / "venv" / "bin", install_dir / "scripts", home, bin_dir):
        directory.mkdir(parents=True, exist_ok=True)
    python = install_dir / "venv" / "bin" / "python"
    python.write_text('#!/bin/sh\nexec sh "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    (install_dir / "hermes").write_text('printf "%s|" "$@"\nexit 7\n', encoding="utf-8")
    (install_dir / "scripts" / "claude-glm").write_text("#!/bin/sh\n", encoding="utf-8")
    script = f"""source {shlex.quote((ROOT / 'scripts/install.sh').as_posix())} --manifest
get_command_link_dir() {{ echo {shlex.quote(bin_dir.as_posix())}; }}
get_command_link_display_dir() {{ echo BIN; }}
USE_VENV=true DISTRO=debian ROOT_FHS_LAYOUT={str(root_fhs).lower()}
INSTALL_DIR={shlex.quote(install_dir.as_posix())}
setup_path
"""
    env = dict(os.environ, HOME=home.as_posix(), HERMES_HOME=(home / ".hermes").as_posix(), SHELL="/bin/bash")
    result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    return bin_dir, output


@pytest.mark.parametrize("root_fhs", [False, True])
def test_mesmer_runs_the_same_program_as_hermes(tmp_path, root_fhs):
    bin_dir, _ = _run_setup_path(tmp_path, root_fhs=root_fhs)

    runs = [subprocess.run([bin_dir / name, "chat", "two words"], capture_output=True, text=True)
            for name in ("hermes", "mesmer")]
    assert [(r.stdout, r.returncode) for r in runs] == [("chat|two words|", 7)] * 2

    _, rerun_output = _run_setup_path(tmp_path, root_fhs=root_fhs)
    assert "already exists" not in rerun_output


def test_an_unrelated_mesmer_is_kept_and_reported(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "mesmer").write_text("somebody else's program\n", encoding="utf-8")

    _, output = _run_setup_path(tmp_path, root_fhs=False)

    assert (bin_dir / "mesmer").read_text(encoding="utf-8") == "somebody else's program\n"
    assert "BIN/mesmer already exists" in output
    assert (bin_dir / "hermes").exists()
