import json
import re

import pytest

from tests.plugins.home_server.test_tasks import (
    _create_args, discord_server, go_binary, tasks,  # noqa: F401
)


@pytest.mark.parametrize("value", ["200000d", "1.5d", "2h30d", "7dd", "99999999999999999999999h"])
def test_invalid_relative_time(tasks, hermes, value):
    result = json.loads(tasks.handle_track_task(_create_args(wake={"kind": "due", "at": value})))
    assert not result["ok"] and re.search("time|duration", result["error"])
    assert not (hermes / "home_server" / "tasks.json").exists()


def test_invalid_repeat_not_coerced(tasks, hermes):
    for repeat in (-1, 0.5, True, 1, 59, 10_000_000_000):
        wake = {"kind": "due", "at": "1d", "repeat_seconds": repeat}
        result = json.loads(tasks.handle_track_task(_create_args(wake=wake)))
        assert not result["ok"] and "repeat" in result["error"]
    assert not (hermes / "home_server" / "tasks.json").exists()
