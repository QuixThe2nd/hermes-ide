"""Arguments track_task cannot act on are refused, never quietly ignored."""

import json

import pytest

from tests.plugins.home_server.test_tasks import (
    _create_args, _read_store, discord_server, go_binary, tasks,  # noqa: F401
)


def _call(tasks, **args):
    return json.loads(tasks.handle_track_task(args))


def _due(**fields):
    return {"wake": {"kind": "due", "at": "2h", **fields}}


# What to send, the field the refusal must name, and a valid one it must offer.
_BAD_CREATE = [
    (_due(repeat_every_seconds=3600), "repeat_every_seconds", "repeat_seconds"),
    (_due(due_at="5h"), "due_at", "at"),
    (_due(prompt="look"), "prompt", "at"),
    (_due(at=" "), "at", ""),
    (_due(repeat_seconds=None), "repeat_seconds", ""),
    ({"wake": {"kind": "check_by", "at": "2h", "repeat_seconds": 60}}, "repeat_seconds", "at"),
    ({"wake": {"kind": "job", "prompt": "p", "schedule": "every 2h", "at": "2h"}}, "at", "schedule"),
    ({"wake": {"kind": "job", "prompt": "p", "schedule": " "}}, "schedule", ""),
    ({"wake": {"kind": "job", "schedule": "every 2h"}}, "prompt", ""),
    ({"wake": {"kind": "existing_job", "job_id": "x", "schedule": "every 2h"}}, "schedule", "job_id"),
    ({"wake": {"kind": "soon", "at": "2h"}}, "soon", "check_by"),
    ({"at": "2h"}, "at", "wake"),
    ({"result": "done"}, "result", "wake"),
    ({"title": "  "}, "title", ""),
    ({"what": ["bread"]}, "what", ""),
    ({"source_link": ""}, "source_link", ""),
    ({"task_type": "chore"}, "type", "waiting"),
    ({"task_type": "working"}, "check_by", "expect to finish"),
    ({"task_type": "working", "wake": {"kind": "existing_job", "job_id": "x"}}, "check_by", "expect to finish"),
    ({"task_type": "working", "wake": {"kind": "check_by", "at": "2h"}, "progress": " "}, "progress", ""),
    ({"progress": "Half way"}, "progress", "working"),
]


@pytest.mark.parametrize("change, field, valid", _BAD_CREATE)
def test_bad_create_is_refused(tasks, hermes, discord_server, change, field, valid):
    result = _call(tasks, **_create_args(**change))
    assert not result["ok"] and field in result["error"] and valid in result["error"], result
    assert not (hermes / "home_server" / "tasks.json").exists()
    assert set(discord_server.state.channels) == {"7001"}


@pytest.mark.parametrize("updates, field, valid", [
    ({"at": "5h"}, "at", "due_at"),
    ({"repeat_seconds": 60}, "repeat_seconds", "repeat_every_seconds"),
    ({"wake": {"kind": "due", "at": "5h"}}, "wake", "due_at"),
    ({"title": "New", "status": "done"}, "status", "title"),
    ({"title": " "}, "title", ""),
    ({"stop_condition": ""}, "stop_condition", ""),
    ({"needs_you": None}, "needs_you", ""),
    ({"due_at": ""}, "due_at", ""),
    ({"check_by": "2h"}, "check_by", "due"),
    ({"progress": "Half way"}, "progress", "working"),
])
def test_bad_update_is_refused(tasks, hermes, updates, field, valid):
    task_id = _call(tasks, **_create_args())["task_id"]
    before = _read_store(hermes)
    result = _call(tasks, action="update", task_id=task_id, updates=updates)
    assert not result["ok"] and field in result["error"] and valid in result["error"], result
    assert _read_store(hermes) == before


def test_misplaced_and_conflicting_arguments(tasks, hermes):
    first = _call(tasks, **_create_args())
    second = _call(tasks, **_create_args(title="Second"))
    for args, field in (
        ({"action": "finish", "task_id": first["task_id"], "result": "x", "reason": "y"}, "reason"),
        ({"action": "drop", "task_id": first["task_id"], "reason": " "}, "reason"),
        ({"action": "drop", "task_id": first["task_id"], "thread_id": second["thread_id"], "reason": "x"}, "thread_id"),
        ({"action": "update", "task_id": first["task_id"], "title": "New", "updates": {"what": "x"}}, "title"),
        ({"action": "update", "task_id": first["task_id"], "updates": {}}, "updates"),
        ({"action": "list", "task_id": first["task_id"]}, "task_id"),
        ({"action": "list", "include_closed": "yes"}, "include_closed"),
        ({"action": "close"}, "close"),
    ):
        result = _call(tasks, **args)
        assert not result["ok"] and field in result["error"], (args, result)
    assert {t["state"] for t in _read_store(hermes)["tasks"].values()} == {"open"}
    # Naming one task twice is no conflict.
    both = {"task_id": first["task_id"], "thread_id": first["thread_id"]}
    assert _call(tasks, action="drop", reason="x", **both)["state"] == "dropped"


def test_clearable_fields_clear(tasks, hermes):
    created = _call(tasks, **_create_args(source_link="https://example.com/1", **_due(repeat_seconds=60)))
    _call(tasks, action="update", task_id=created["task_id"], updates={"needs_you": "Which oven?"})
    result = _call(tasks, action="update", task_id=created["task_id"],
                   updates={"needs_you": "", "source_link": "", "repeat_every_seconds": 0})
    assert result["ok"], result
    task = _read_store(hermes)["tasks"][created["task_id"]]
    assert not {"needs_you", "source_link"} & set(task) and "repeat_every_seconds" not in task["wake"]


def test_schema_offers_what_is_accepted(tasks, hermes):
    """Each refusal lists the valid fields, so together they must match the schema."""
    top = tasks._TOOL_SCHEMA["parameters"]
    wake, updates = top["properties"]["wake"], top["properties"]["updates"]
    task_id = _call(tasks, **_create_args())["task_id"]

    def accepted(**args):
        return set(_call(tasks, **args)["error"].rpartition("valid fields: ")[2].split(", "))

    actions = top["properties"]["action"]["enum"]
    assert set().union(*(accepted(action=a, bogus=1) for a in actions)) == set(top["properties"])
    kinds = wake["properties"]["kind"]["enum"]
    assert set().union(*(accepted(**_create_args(wake={"kind": k, "bogus": 1})) for k in kinds)) == set(wake["properties"])
    assert accepted(action="update", task_id=task_id, updates={"bogus": 1}) == set(updates["properties"])


_JOB = {"wake": {"kind": "job", "prompt": "check the box", "schedule": "every 2h"}}
_LIFECYCLE = "after hermes gateway restart finishes"


@pytest.mark.parametrize("field", ["title", "what", "stop_condition", "hear_back"])
def test_lifecycle_command_is_refused_before_saving(tasks, hermes, discord_server, field):
    result = _call(tasks, **_create_args(**_JOB, **{field: _LIFECYCLE}))
    assert not result["ok"] and "gateway" in result["error"], result
    assert not (hermes / "home_server" / "tasks.json").exists()
    assert set(discord_server.state.channels) == {"7001"}
    assert not (hermes / "cron" / "jobs.json").exists()
    # Only the text of a job is dangerous: nothing runs a reminder's words.
    assert _call(tasks, **_create_args(**{field: _LIFECYCLE}))["ok"]


@pytest.mark.parametrize("field", ["title", "what", "stop_condition", "hear_back"])
def test_lifecycle_command_cannot_be_edited_into_a_job(tasks, hermes, discord_server, field):
    """The job's text follows the task, before and after the job exists."""
    from cron.jobs import load_jobs

    channel = discord_server.state.channels.pop("7001")
    created = _call(tasks, **_create_args(**_JOB))
    discord_server.state.channels["7001"] = channel
    before = _read_store(hermes)
    assert not load_jobs() and before["tasks"][created["task_id"]]["wake"]["setup_key"], created
    edit = {"action": "update", "task_id": created["task_id"]}
    result = _call(tasks, **edit, updates={field: _LIFECYCLE})
    assert not result["ok"] and "gateway" in result["error"], result
    assert _read_store(hermes) == before
    assert _call(tasks, **edit, updates={field: "Harmless"})["ok"]
    tasks._tick_home(hermes)
    job, = load_jobs()
    assert job["enabled"] and "Harmless" in job["prompt"]
    assert not _call(tasks, **edit, updates={field: _LIFECYCLE})["ok"]
