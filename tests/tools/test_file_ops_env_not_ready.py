"""A terminal environment that cannot run commands (container still starting, removed out-of-band,
transport down) must surface as an environment error, never as "File not found": the model trusts
a false negative for the rest of the session (#44750)."""

import base64
import os
import subprocess

import pytest

from tools.file_operations import ShellFileOperations


class _DeadEnv:
    cwd = "/workspace"

    def execute(self, command: str, cwd=None, **kwargs) -> dict:
        return {"output": "Error: container is not running", "returncode": 125}


class _HealthyEmptyEnv:
    """Runs commands fine; the filesystem has no files."""
    cwd = "/workspace"

    def execute(self, command: str, cwd=None, **kwargs) -> dict:
        if command.startswith("if [ -f"):
            return {"output": "__hermes_missing__\n", "returncode": 0}
        if command.startswith("test -e"):
            return {"output": "not_found\n", "returncode": 0}
        if command.startswith("echo "):
            return {"output": command[5:].strip() + "\n", "returncode": 0}
        return {"output": "", "returncode": 1}


@pytest.mark.parametrize("op", ["read_file", "read_file_raw", "read_file_bytes", "search"])
def test_dead_environment_is_reported_as_unavailable_not_missing(op):
    ops = ShellFileOperations(_DeadEnv())
    result = getattr(ops, op)("pattern", "state") if op == "search" else getattr(ops, op)("state/notes.md")
    assert result.error and "File not found" not in result.error and "environment unavailable" in result.error.lower()


@pytest.mark.parametrize("op", ["read_file", "read_file_raw", "read_file_bytes"])
def test_healthy_environment_still_reports_missing_files(op):
    result = getattr(ShellFileOperations(_HealthyEmptyEnv()), op)("state/notes.md")
    assert result.error and "File not found" in result.error


class _BashEnv:
    """Runs commands for real, except that ``transfer`` answers those that send file contents."""

    def __init__(self, cwd, transfer):
        self.cwd, self.transfer = str(cwd), transfer

    def execute(self, command: str, cwd=None, **kwargs) -> dict:
        done = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
        result = {"output": done.stdout, "returncode": done.returncode}
        return self.transfer(result) if "base64" in command else result


@pytest.mark.parametrize("ending, reason", [
    ("\n[Command timed out after 60s]", "[Command timed out after 60s]"),
    ("", "exit code 124"),
], ids=["timed_out", "connection_lost"])
def test_a_cut_off_transfer_does_not_quote_the_file(tmp_path, ending, reason):
    """The base64 text that did arrive is the raw file: long, and past every redaction step."""
    (tmp_path / "f.txt").write_text("api key and other private text " * 40)
    env = _BashEnv(tmp_path, lambda result: {"output": result["output"] + ending, "returncode": 124})
    result = ShellFileOperations(env).read_file_bytes(str(tmp_path / "f.txt"))
    assert result.error == f"Failed to read binary file: {reason}"


def test_a_file_cut_short_between_pieces_is_not_returned_as_whole(tmp_path):
    """Half a file can end inside a private key, which is only recognised by both of its ends."""
    target = tmp_path / "f.bin"
    target.write_bytes(os.urandom(1 << 20) * 30)
    whole = ShellFileOperations(_BashEnv(tmp_path, lambda result: result)).read_file_bytes(str(target))
    assert base64.b64decode(whole.base64_content) == target.read_bytes()

    def rotate(result):
        target.write_bytes(b"new log\n")
        return result
    cut = ShellFileOperations(_BashEnv(tmp_path, rotate)).read_file_bytes(str(target))
    assert "changed" in (cut.error or "") and cut.base64_content is None
