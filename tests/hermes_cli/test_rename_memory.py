"""Which homes still owe the one-time Hermes IDE → Mesmer memory update."""
import json
from pathlib import Path

import pytest

from hermes_cli import boot_bootstrap, profiles
from hermes_cli.profile_distribution import install_distribution
from hermes_cli.rename_memory import RECORD_DIR, is_settled, read_record


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_MANAGED", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(boot_bootstrap, "run_boot_bootstrap", lambda _root: {})
    return tmp_path / ".hermes"


def boot():
    boot_bootstrap.maybe_run_boot_bootstrap(Path("unused"))


def use(home):
    (home / "memories").mkdir(parents=True, exist_ok=True)
    (home / "memories" / "MEMORY.md").write_text("Runs Hermes IDE", encoding="utf-8")


def finish(home):
    (home / RECORD_DIR).mkdir(parents=True, exist_ok=True)
    (home / RECORD_DIR / "state.json").write_text('{"version": 1, "status": "done"}', encoding="utf-8")


def test_new_install_is_finished_from_its_first_command(root):
    boot()
    use(root)
    boot()
    assert is_settled(root)


@pytest.mark.parametrize("sign", ["state.db", "memories/MEMORY.md", "memories/USER.md"])
def test_existing_install_still_owes_its_update(root, sign):
    (root / sign).parent.mkdir(parents=True, exist_ok=True)
    (root / sign).write_text("used", encoding="utf-8")
    boot()
    assert not (root / RECORD_DIR).exists()


def test_boot_never_creates_a_missing_named_or_managed_home(root, monkeypatch):
    missing = root / "profiles" / "gone"
    use(root)
    monkeypatch.setenv("HERMES_HOME", str(missing))
    boot()
    assert not missing.exists()
    managed = root.parent / "managed"
    monkeypatch.setenv("HERMES_HOME", str(managed))
    monkeypatch.setenv("HERMES_MANAGED", "nixos")
    boot()
    assert not managed.exists()


def test_boot_continues_when_the_home_cannot_be_checked(root, monkeypatch):
    root.write_text("a file where the home belongs", encoding="utf-8")
    steps = []
    monkeypatch.setattr(boot_bootstrap, "run_boot_bootstrap", steps.append)
    boot()
    assert steps == [Path("unused")]


def test_profiles_created_after_the_rename_owe_nothing(root):
    use(root)
    source = root.parent / "shared-profile"
    source.mkdir()
    (source / "distribution.yaml").write_text("name: shared\nversion: 1.0.0\n", encoding="utf-8")
    assert is_settled(profiles.create_profile("blank", no_alias=True, no_skills=True))
    assert is_settled(install_distribution(str(source), name="shared").target_dir)


@pytest.mark.parametrize("copy", [{"clone_all": True}, {"clone_config": True}])
def test_clone_owes_the_update_exactly_when_its_source_does(root, copy):
    use(root)
    before = profiles.create_profile("before", clone_from="default", no_alias=True, **copy)
    (root / RECORD_DIR).mkdir()
    (root / RECORD_DIR / "state.json").write_text(json.dumps({"version": 1, "status": "scheduled"}), encoding="utf-8")
    during = profiles.create_profile("during", clone_from="default", no_alias=True, **copy)
    finish(root)
    after = profiles.create_profile("after", clone_from="default", no_alias=True, **copy)
    assert [read_record(home) for home in (before, during)] == [{}, {}]
    assert is_settled(after)


def test_updating_a_distribution_in_place_keeps_what_the_profile_owes(root):
    source = root.parent / "shared-profile"
    source.mkdir(parents=True)
    (source / "distribution.yaml").write_text("name: shared\nversion: 1.0.0\n", encoding="utf-8")
    use(root / "profiles" / "shared")
    plan = install_distribution(str(source), name="shared", force=True)
    assert not is_settled(plan.target_dir)
