"""The official repository has two addresses across its rename to Mesmer: ``hermes update`` treats
an origin at either one as official, in every remote form, and any other origin as a fork."""

import os
import subprocess

import pytest

from hermes_cli import main as hermes_main
from hermes_cli import update_cmd

FORMS = ("https://github.com/{}", "https://GitHub.com/{}.git", "git@github.com:{}", "git@github.com:{}.git",
         "ssh://git@github.com/{}", "ssh://git@github.com/{}.git")
OFFICIAL = ("QuixThe2nd/hermes-ide", "quixthe2nd/HERMES-IDE", "QuixThe2nd/mesmer", "quixthe2nd/Mesmer")
FOREIGN = ("NousResearch/hermes-agent", "someone/mesmer", "someone/hermes-ide", "QuixThe2nd/mesmer-fork")
LOOKALIKES = ("https://github.com.evil.example/QuixThe2nd/mesmer.git", "git@github.com.evil:QuixThe2nd/mesmer.git",
              "https://github.com@evil.example/QuixThe2nd/mesmer.git", "https://gitlab.com/QuixThe2nd/mesmer.git",
              "https://evil.example/github.com/QuixThe2nd/mesmer.git")


@pytest.fixture
def update_output(tmp_path, monkeypatch, capsys):
    """Run the updater's origin step in a real checkout and return what it tells the user."""
    monkeypatch.setattr(hermes_main, "PROJECT_ROOT", tmp_path)
    # A developer's ``url.<base>.insteadOf`` would rewrite the origin forms under test.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def run(origin):
        for args in (["init", "-q"], ["remote", "add", "origin", origin]):
            subprocess.run(["git", *args], cwd=tmp_path, check=True)
        update_cmd._prepare_git_command()
        return capsys.readouterr().out
    return run


@pytest.mark.parametrize("origin", [form.format(slug) for slug in OFFICIAL for form in FORMS])
def test_official_origin_is_not_a_fork(update_output, origin):
    assert update_output(origin) == ""


@pytest.mark.parametrize("origin", [*(form.format(slug) for slug in FOREIGN for form in FORMS), *LOOKALIKES])
def test_any_other_origin_is_a_fork(update_output, origin):
    assert f"Updating from fork:\n  {origin}\n" in update_output(origin)
