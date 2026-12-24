"""Behavior contracts for the tasks channel in the home_server template.


The tasks channel lives in the chat module (Lounges): a forum channel so
task state shows as tags, falling back to a text channel (state on starter
messages) only when Discord refuses a forum with a 400. The recorded
channel_meta — id, ACTUAL kind, tag name→id map — is what the hometasks
bridge reads to talk to the channel.
"""

from __future__ import annotations

import pytest

from plugins.home_server.core import (
    CHANNEL_TYPE_CATEGORY,
    CHANNEL_TYPE_FORUM,
    CHANNEL_TYPE_TEXT,
    TASKS_FORUM_TAGS,
    HomeServerError,
    reconcile,
)
from tests.plugins.home_server.conftest import TYPE_FORUM


def _tasks_channel(discord):
    return next(
        (c for c in discord.channels.values() if c["name"] == "tasks"), None
    )


def _lounges_id(discord):
    return next(
        c["id"]
        for c in discord.channels.values()
        if c["name"] == "Lounges" and c["type"] == CHANNEL_TYPE_CATEGORY
    )


def test_tasks_channel_created_as_forum_with_tags(hermes, guild, make_discord, state):
    discord = make_discord()
    reconcile(http_fn=discord)

    tasks = _tasks_channel(discord)
    assert tasks is not None
    assert tasks["type"] == TYPE_FORUM
    assert tasks["parent_id"] == _lounges_id(discord)
    tag_names = {t["name"] for t in tasks["available_tags"]}
    assert tag_names == set(TASKS_FORUM_TAGS)

    meta = state()["channel_meta"]["tasks"]
    assert meta["id"] == tasks["id"]
    assert meta["kind"] == CHANNEL_TYPE_FORUM
    assert set(meta["tags"]) == set(TASKS_FORUM_TAGS)
    assert all(meta["tags"].values())


def test_forum_400_falls_back_to_text(hermes, guild, make_discord, state):
    discord = make_discord()
    discord.fail_forum_create = True
    reconcile(http_fn=discord)

    tasks = _tasks_channel(discord)
    assert tasks is not None
    assert tasks["type"] == CHANNEL_TYPE_TEXT
    meta = state()["channel_meta"]["tasks"]
    assert meta["kind"] == CHANNEL_TYPE_TEXT
    assert meta["tags"] == {}



def test_no_fallback_on_403(hermes, guild, make_discord):
    discord = make_discord()

    def forbidden(req, timeout=25.0):
        method = (req.method or "GET").upper()
        if method == "POST" and '"type": 15' in (req.data or b"").decode():
            return 403, b'{"message": "Missing Permissions"}'
        return discord(req, timeout)

    with pytest.raises(HomeServerError) as excinfo:
        reconcile(http_fn=forbidden)
    assert excinfo.value.status == 403
    assert _tasks_channel(discord) is None  # no silent text fallback


def test_no_fallback_on_500(hermes, guild, make_discord):
    discord = make_discord()

    def broken(req, timeout=25.0):
        method = (req.method or "GET").upper()
        if method == "POST" and '"type": 15' in (req.data or b"").decode():
            return 500, b'{"message": "boom"}'
        return discord(req, timeout)

    with pytest.raises(HomeServerError):
        reconcile(http_fn=broken)
    assert _tasks_channel(discord) is None


def test_fallback_kind_is_sticky(hermes, guild, make_discord, state):
    discord = make_discord()
    discord.fail_forum_create = True
    reconcile(http_fn=discord)
    text_id = state()["channel_meta"]["tasks"]["id"]

    # The guild "gains" forum support later: the recorded fallback stays.
    discord.fail_forum_create = False
    mutations = len(discord.mutations)
    reconcile(http_fn=discord)

    assert state()["channel_meta"]["tasks"]["id"] == text_id
    assert state()["channel_meta"]["tasks"]["kind"] == CHANNEL_TYPE_TEXT
    assert _tasks_channel(discord)["type"] == CHANNEL_TYPE_TEXT
    assert len(discord.mutations) == mutations


def test_tag_repair_merges_missing_and_keeps_user_tags(
    hermes, guild, make_discord, state
):
    discord = make_discord()
    reconcile(http_fn=discord)
    tasks = _tasks_channel(discord)

    # Simulate a guild that lost the tag set (or an older provision): only a
    # user-made tag remains.
    tasks["available_tags"] = [{"id": "u1", "name": "User tag"}]
    reconcile(http_fn=discord)

    names = {t["name"] for t in tasks["available_tags"]}
    assert set(TASKS_FORUM_TAGS) | {"User tag"} == names
    assert set(state()["channel_meta"]["tasks"]["tags"]) == set(TASKS_FORUM_TAGS)


def test_channel_meta_survives_reconcile(hermes, guild, make_discord, state):
    discord = make_discord()
    reconcile(http_fn=discord)
    meta_before = dict(state()["channel_meta"])

    # A later reconcile (e.g. template bump elsewhere, or a module disabled)
    # must not drop channel_meta — the tasks bridge keys off its presence.
    reconcile(http_fn=discord)
    assert state()["channel_meta"] == meta_before


def test_channel_meta_survives_chat_module_disabled(
    hermes, guild, make_discord, state, write_config
):
    discord = make_discord()
    reconcile(http_fn=discord)
    assert "tasks" in state()["channel_meta"]

    write_config({"modules": {"chat": False}})
    reconcile(http_fn=discord)
    # reconcile never deletes: the channel AND the meta survive a disabled
    # module — re-enabling picks up the same channel.
    assert state()["channel_meta"]["tasks"]["id"] == _tasks_channel(discord)["id"]


@pytest.fixture
def startup(hermes, guild, monkeypatch):
    from plugins.home_server import core, tasks

    core.save_state({"guild_id": guild, "categories": {"chat": "6000"}})
    factory = core.discord_client

    def install(transport):
        monkeypatch.setattr(core, "discord_client", lambda **kw: factory(http_fn=transport))
        return tasks

    return install


@pytest.mark.parametrize("kind", [CHANNEL_TYPE_FORUM, CHANNEL_TYPE_TEXT])
def test_startup_adopts_after_lost_save(hermes, startup, make_discord, state, kind):
    discord = make_discord()
    discord.add_channel(id="a", name="tasks", type=kind, parent_id="6000")
    tasks = startup(discord)
    tasks.ensure_tasks_channel_at_startup(hermes)
    meta = state()["channel_meta"]["tasks"]
    assert (meta["id"], meta["kind"]) == ("a", kind)
    assert not discord.count("POST")


@pytest.mark.parametrize("status,attempts", [(401, 1), (403, 1), (503, 3)])
def test_startup_stops_retrying(hermes, startup, monkeypatch, status, attempts):
    from unittest.mock import Mock

    transport = Mock(return_value=(status, b'{}'))
    tasks = startup(transport)
    stop = Mock()
    stop.is_set.side_effect = [False] * 6 + [True]
    monkeypatch.setattr(tasks, "_tick_stop", stop)
    monkeypatch.setattr(tasks, "_task_homes", lambda: [hermes])
    tasks._tick_loop()
    assert transport.call_count == attempts


def test_startup_overlap(hermes, startup, make_discord, state):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    discord = make_discord()
    entered, resume = threading.Event(), threading.Event()

    def blocked(req, timeout):
        if req.method == "POST":
            entered.set()
            assert resume.wait(5)
        return discord(req, timeout)

    tasks = startup(blocked)
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(tasks.ensure_tasks_channel_at_startup, hermes)
        assert entered.wait(5)
        b = pool.submit(tasks.ensure_tasks_channel_at_startup, hermes)
        resume.set()
        a.result()
        b.result()
    assert discord.count("POST") == 1
    assert state()["channels"]["chat"]["tasks"] == _tasks_channel(discord)["id"]


def _record_older_forum(discord, guild, user_tags=1, **recorded):
    """A tasks channel that was set up before the Working tag existed."""
    from plugins.home_server import core

    tags = {name: f"t{i}" for i, name in enumerate(TASKS_FORUM_TAGS) if name != "Working"}
    offered = [{"id": tid, "name": name} for name, tid in tags.items()]
    offered += [{"id": f"u{i}", "name": f"User tag {i}"} for i in range(user_tags)]
    discord.add_channel(id="a", name="tasks", type=CHANNEL_TYPE_FORUM, parent_id="6000", available_tags=offered)
    meta = {"id": "a", "kind": CHANNEL_TYPE_FORUM, "tags": tags, **recorded}
    core.save_state({"guild_id": guild, "categories": {"chat": "6000"}, "channel_meta": {"tasks": meta}})
    return tags, offered


@pytest.mark.parametrize("user_tags,fits", [(1, True), (15, True), (16, False)])
def test_startup_gives_a_recorded_forum_its_new_tag(hermes, guild, startup, make_discord, state, user_tags, fits):
    discord = make_discord()
    tasks = startup(discord)
    tags, offered = _record_older_forum(discord, guild, user_tags)
    for _ in range(2):
        tasks.ensure_tasks_channel_at_startup(hermes)
    added = [t for t in _tasks_channel(discord)["available_tags"] if t not in offered]
    assert [t["name"] for t in added] == ["Working"] * fits
    assert len(_tasks_channel(discord)["available_tags"]) == len(offered) + fits
    assert state()["channel_meta"]["tasks"]["tags"] == {**tags, **{t["name"]: t["id"] for t in added}}
    assert discord.mutations == [("PATCH", "/channels/a")] * fits


@pytest.mark.parametrize("change", ["text channel", "other guild", "deleted"])
def test_startup_adds_no_tag_elsewhere(hermes, guild, startup, make_discord, state, change):
    discord = make_discord()
    tasks = startup(discord)
    if change == "text channel":
        _record_older_forum(discord, guild, kind=CHANNEL_TYPE_TEXT, tags={})
    else:
        _record_older_forum(discord, "other" if change == "other guild" else guild)
    if change == "deleted":
        del discord.channels["a"]
    before = state()
    assert not tasks.ensure_tasks_channel_at_startup(hermes)
    assert not discord.mutations and state() == before
