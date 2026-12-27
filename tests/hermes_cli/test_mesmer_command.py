"""The ``mesmer`` command on existing installs: created beside ``hermes`` by the post-update step,
never in place of somebody else's file."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from hermes_cli import doctor, post_update, uninstall, update_cmd_maint
from hermes_cli import config as hermes_config

pytestmark = pytest.mark.require_symlinks


def _script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


# What the installed program does, visible from outside: its arguments and its exit code.
_PROGRAM = 'printf "%s|" "$@"; exit 7'


class Install:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "opt" / "hermes-agent"
        self.home = tmp_path / "home"
        self.user_bin = self.home / ".local" / "bin"
        self.system_bin = tmp_path / "usr-local-bin"
        for directory in (self.root, self.user_bin, self.system_bin):
            directory.mkdir(parents=True)

    def update(self) -> dict:
        return post_update.step_expose_cli()


@pytest.fixture
def install(tmp_path, monkeypatch) -> Install:
    inst = Install(tmp_path)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: inst.home))
    monkeypatch.setenv("HERMES_INSTALL_ROOT", str(inst.root))
    monkeypatch.setattr(uninstall, "_node_symlink_candidate_dirs", lambda: [inst.user_bin, inst.system_bin])
    return inst


def _dot_venv_symlink(inst: Install) -> Path:
    program = _script(inst.root / ".venv" / "bin" / "hermes", _PROGRAM)
    (inst.user_bin / "hermes").symlink_to(program)
    return inst.user_bin


def _installer_wrapper(inst: Install) -> Path:
    _script(inst.root / "hermes", _PROGRAM)
    _script(inst.root / "venv" / "bin" / "python", 'exec bash "$@"')
    _script(inst.user_bin / "hermes",
            f'unset PYTHONPATH\nexec "{inst.root}/venv/bin/python" "{inst.root}/hermes" "$@"')
    return inst.user_bin


def _root_fhs_wrapper(inst: Install) -> Path:
    program = _script(inst.root / ".venv" / "bin" / "hermes", _PROGRAM)
    _script(inst.system_bin / "hermes", f'exec "{program}" "$@"')
    return inst.system_bin


def _wrapper_around_wrapper(inst: Install) -> Path:
    program = _script(inst.root / ".venv" / "bin" / "hermes", _PROGRAM)
    inner = _script(inst.root.parent / "libexec" / "hermes-service-cli", f'exec {program} "$@"')
    _script(inst.system_bin / "hermes", f'if false; then\n  exec sudo -n {inner} "$@"\nfi\nexec {inner} "$@"')
    return inst.system_bin


@pytest.mark.parametrize("layout", [_dot_venv_symlink, _installer_wrapper, _root_fhs_wrapper, _wrapper_around_wrapper])
def test_update_adds_a_mesmer_that_behaves_like_hermes(install, layout):
    bin_dir = layout(install)

    result = install.update()

    assert result["mesmer_created"] == [str(bin_dir / "mesmer")]
    args = ["chat", "-q", "two words", ""]
    runs = [subprocess.run([bin_dir / name, *args], capture_output=True, text=True) for name in ("hermes", "mesmer")]
    assert [(r.stdout, r.returncode) for r in runs] == [("chat|-q|two words||", 7)] * 2
    again = install.update()
    assert "mesmer_created" not in again and "mesmer_skipped" not in again


def _unrelated_file(path: Path) -> None:
    _script(path, "echo somebody else")


def _dangling_link(path: Path) -> None:
    path.symlink_to("/nonexistent/elsewhere/mesmer")


def _profile_alias(path: Path) -> None:
    _script(path, 'exec hermes -p mesmer "$@"')


@pytest.mark.parametrize("occupy", [_unrelated_file, _dangling_link, _profile_alias])
def test_an_existing_mesmer_is_left_alone_and_reported(install, occupy, caplog):
    bin_dir = _dot_venv_symlink(install)
    taken = bin_dir / "mesmer"
    occupy(taken)
    before = (os.readlink(taken) if taken.is_symlink() else taken.read_bytes())

    result = install.update()

    assert (os.readlink(taken) if taken.is_symlink() else taken.read_bytes()) == before
    assert "mesmer_created" not in result
    assert len(result["mesmer_skipped"]) == 1 and str(taken) in result["mesmer_skipped"][0]
    assert str(taken) in caplog.text


def test_update_tells_the_user_what_it_did_with_the_command(install, capsys):
    """The person running ``hermes update`` reads the terminal, not the step result."""
    user_bin, system_bin = _dot_venv_symlink(install), _root_fhs_wrapper(install)
    _unrelated_file(system_bin / "mesmer")

    update_cmd_maint._link_mesmer_command()

    out = capsys.readouterr().out
    assert f"Added the mesmer command: {user_bin / 'mesmer'}" in out
    assert f"{system_bin / 'mesmer'} already exists" in out


def test_another_programs_hermes_gets_no_mesmer(install):
    _script(install.user_bin / "hermes", "exec /usr/bin/env true")

    result = install.update()

    assert not os.path.lexists(install.user_bin / "mesmer")
    assert "mesmer_created" not in result and "mesmer_skipped" not in result


def test_a_link_that_cannot_be_written_is_reported(install, monkeypatch):
    bin_dir = _dot_venv_symlink(install)

    def refuse(self, target, target_is_directory=False):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "symlink_to", refuse)
    result = install.update()

    assert result["ok"] is True
    assert str(bin_dir / "mesmer") in result["mesmer_skipped"][0]
    assert "Permission denied" in result["mesmer_skipped"][0]


def test_opting_out_of_launchers_covers_mesmer(install, monkeypatch):
    bin_dir = _dot_venv_symlink(install)
    monkeypatch.setattr(hermes_config, "load_config", lambda: {"cli": {"expose_on_path": False}})

    install.update()

    assert not os.path.lexists(bin_dir / "mesmer")


def test_doctor_reports_a_missing_mesmer_and_fix_creates_it(install, monkeypatch, capsys):
    bin_dir = _dot_venv_symlink(install)
    monkeypatch.setattr(doctor, "PROJECT_ROOT", install.root)

    assert any("mesmer" in issue for issue in doctor._check_command_installation(False).issues)
    assert not os.path.lexists(bin_dir / "mesmer")

    doctor._check_command_installation(True)
    assert (bin_dir / "mesmer").samefile(bin_dir / "hermes")

    assert not any("mesmer" in issue for issue in doctor._check_command_installation(False).issues)


def test_uninstall_removes_only_the_mesmer_it_installed(install):
    for bin_dir in (install.user_bin, install.system_bin):
        _script(bin_dir / "hermes", f'exec "{install.root}/venv/bin/python" "{install.root}/hermes" "$@"')
    (install.user_bin / "mesmer").symlink_to("hermes")
    _unrelated_file(install.system_bin / "mesmer")

    uninstall.remove_wrapper_script()

    assert list(install.user_bin.iterdir()) == []
    assert [p.name for p in install.system_bin.iterdir()] == ["mesmer"]
