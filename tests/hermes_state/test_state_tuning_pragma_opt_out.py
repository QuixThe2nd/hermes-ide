"""``tuning_pragmas=False`` keeps every SessionDB connection off the ambient home.

Mission Control serves databases it discovered in the main and profile homes
(``plugins/mission_control/server.py`` inbox lister, ``queries._chain_ids``)
through ``SessionDB(path, read_only=True, tuning_pragmas=False)``: the
connections take plain-SQLite defaults and must never load config.yaml,
because the config read's ``ensure_hermes_home()`` materializes a directory
skeleton and seeds SOUL.md into the ambient ``HERMES_HOME`` — a home that is
not this server's to touch. The pooled-read and writer-reopen paths already
forward ``self._tuning_pragmas`` to ``apply_database_pragmas``; these tests
pin the remaining open paths to the same contract, and guard that ordinary
callers keep their config-driven tuning. A writer connection deliberately
still resolves ``database.journal_mode`` from config.yaml
(``apply_wal_with_fallback``), so the read-only open — Mission Control's
shape — is the only fully cold-home surface under test here.
"""

import sqlite3

import hermes_state
from hermes_state import SessionDB

CONFIG_CACHE_SIZE = -12345


def _make_served_db(db_path):
    """A minimal valid state.db outside any Hermes home (an embedder-served file)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE probe (x INTEGER)")
        conn.commit()
    finally:
        conn.close()
    return db_path


def _home_with_config(tmp_path):
    """An ambient home holding one config-driven tuning pragma."""
    home = tmp_path / "ambient"
    home.mkdir()
    (home / "config.yaml").write_text(
        "database:\n"
        f"  cache_size: {CONFIG_CACHE_SIZE}\n",
        encoding="utf-8",
    )
    return home


def _home_snapshot(home):
    """Every path under *home*, relative — the cold-home side-effect canary."""
    return sorted(str(p.relative_to(home)) for p in home.rglob("*"))


class TestReadOnlyOpen:
    def test_tuning_off_never_touches_a_cold_home(self, tmp_path, monkeypatch):
        cold = tmp_path / "ambient"  # deliberately never created
        db_path = _make_served_db(tmp_path / "served" / "state.db")
        monkeypatch.setenv("HERMES_HOME", str(cold))

        sdb = SessionDB(db_path, read_only=True, tuning_pragmas=False)
        try:
            assert sdb._conn is not None
        finally:
            sdb.close()

        assert not cold.exists(), (
            "read-only open with tuning_pragmas=False loaded config.yaml and "
            "materialized the ambient HERMES_HOME skeleton (ensure_hermes_home)"
        )

    def test_tuning_off_skips_configured_pragmas(self, tmp_path, monkeypatch):
        home = _home_with_config(tmp_path)
        db_path = _make_served_db(tmp_path / "served" / "state.db")
        monkeypatch.setenv("HERMES_HOME", str(home))
        before = _home_snapshot(home)

        sdb = SessionDB(db_path, read_only=True, tuning_pragmas=False)
        try:
            level = sdb._conn.execute("PRAGMA cache_size").fetchone()[0]
        finally:
            sdb.close()

        assert level != CONFIG_CACHE_SIZE, (
            "tuning_pragmas=False did not skip the config-driven pragma pass"
        )
        assert _home_snapshot(home) == before, (
            "the opt-out open still wrote under the ambient home: "
            f"{set(_home_snapshot(home)) - set(before)}"
        )

    def test_ordinary_open_still_applies_configured_tuning(self, tmp_path, monkeypatch):
        home = _home_with_config(tmp_path)
        db_path = _make_served_db(tmp_path / "served" / "state.db")
        monkeypatch.setenv("HERMES_HOME", str(home))

        sdb = SessionDB(db_path, read_only=True)  # default: tuning_pragmas=True
        try:
            level = sdb._conn.execute("PRAGMA cache_size").fetchone()[0]
        finally:
            sdb.close()

        assert level == CONFIG_CACHE_SIZE, (
            "ordinary read-only callers lost their config-driven tuning"
        )


class TestFirstWriterOpen:
    def test_tuning_off_skips_configured_pragmas(self, tmp_path, monkeypatch):
        home = _home_with_config(tmp_path)
        db_path = tmp_path / "served" / "state.db"
        monkeypatch.setenv("HERMES_HOME", str(home))

        sdb = SessionDB(db_path, tuning_pragmas=False)
        try:
            level = sdb._conn.execute("PRAGMA cache_size").fetchone()[0]
        finally:
            sdb.close()

        assert level != CONFIG_CACHE_SIZE, (
            "tuning_pragmas=False did not skip the config-driven pragma pass"
        )
        # The flag scopes the performance-pragma pass only. A writer
        # connection deliberately still resolves database.journal_mode
        # from config.yaml (apply_wal_with_fallback ->
        # resolve_journal_mode; test_journal_mode_config.py owns that
        # contract), so no cold-home assertion lives here — the
        # read-only open above is the fully cold-home surface.

    def test_ordinary_open_still_applies_configured_tuning(self, tmp_path, monkeypatch):
        home = _home_with_config(tmp_path)
        db_path = tmp_path / "served" / "state.db"
        monkeypatch.setenv("HERMES_HOME", str(home))

        sdb = SessionDB(db_path)  # default: tuning_pragmas=True
        try:
            level = sdb._conn.execute("PRAGMA cache_size").fetchone()[0]
        finally:
            sdb.close()

        assert level == CONFIG_CACHE_SIZE, (
            "ordinary writer callers lost their config-driven tuning"
        )


def test_flag_is_the_only_gate(monkeypatch, tmp_path):
    """The flag reaches apply_database_pragmas as tuning_config on every open.

    The read-only open and the first writer open were the two paths calling
    it unconditionally; asserting the keyword through the real call (not a
    source read) keeps a future connection path from regressing silently.
    """
    db_path = _make_served_db(tmp_path / "served" / "state.db")
    seen = []
    real_pragmas = hermes_state.apply_database_pragmas

    def spy(conn, **kwargs):
        seen.append(kwargs.get("tuning_config", "<not passed>"))
        return real_pragmas(conn, **kwargs)

    monkeypatch.setattr(hermes_state, "apply_database_pragmas", spy)
    try:
        SessionDB(db_path, read_only=True, tuning_pragmas=False).close()
        SessionDB(db_path, read_only=True, tuning_pragmas=True).close()
        SessionDB(tmp_path / "served" / "w.db", tuning_pragmas=False).close()
        SessionDB(tmp_path / "served" / "w2.db", tuning_pragmas=True).close()
    finally:
        monkeypatch.setattr(hermes_state, "apply_database_pragmas", real_pragmas)

    assert seen == [False, True, False, True]
