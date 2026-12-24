from tests.plugins.home_server.test_tasks import discord_server, go_binary, tasks  # noqa: F401


def test_bridge_availability_is_home_scoped(hermes, go_binary, monkeypatch):
    import shutil
    from hermes_constants import set_hermes_home_override, reset_hermes_home_override
    from plugins.home_server import tasks as engine
    from plugins.home_server.core import save_state

    def channel():
        save_state({"guild_id": "g", "channel_meta": {"tasks": {"id": "c", "kind": 15}}})

    channel()
    binary = engine._cached_binary_path()
    binary.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(go_binary, binary)
    monkeypatch.setenv("PATH", "")
    assert engine.tool_available()
    token = set_hermes_home_override(hermes / "other")
    try:
        channel()
        assert not engine.tool_available()
    finally:
        reset_hermes_home_override(token)
    assert engine.tool_available()
