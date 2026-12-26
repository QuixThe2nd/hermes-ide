"""A long job the agent does itself, from the tool to the thread."""

from datetime import datetime

from tests.plugins.home_server.test_task_args import _call
from tests.plugins.home_server.test_tasks import (
    _TAGS, _create_args, _past, discord_server, go_binary, tasks,  # noqa: F401
)


def test_working_task_through_the_tool(tasks, hermes, discord_server):
    created = _call(tasks, **_create_args(
        task_type="working", wake={"kind": "check_by", "at": "2h"}, progress="Reading the sources"))
    assert created["ok"], created
    thread = discord_server.state.channels[created["thread_id"]]
    messages = discord_server.state.messages[created["thread_id"]]
    assert thread["applied_tags"] == [_TAGS["Working"]]
    assert "Progress: Reading the sources\n" in messages[0]["content"]

    missed = _past(5)
    updated = _call(tasks, action="update", task_id=created["task_id"],
                    updates={"progress": "Writing the report", "check_by": missed})
    assert updated["ok"], updated
    tasks._tick_home(hermes)
    post, = messages  # everything so far was an edit
    shown = f"<t:{int(datetime.fromisoformat(missed).timestamp())}:f>"
    assert f"Running late: was expected to finish by {shown}\nProgress: Writing the report\n" in post["content"]
    assert thread["applied_tags"] == [_TAGS["Working"]]

    finished = _call(tasks, action="finish", task_id=created["task_id"], result="Report sent")
    assert finished["ok"] and finished["state"] == "done", finished
    assert "Report sent" in messages[-1]["content"] and "Running late" not in messages[0]["content"]
