"""Keep test runs off this machine's real systemd units, whichever code path they take.

``tests/conftest.py`` installs the guard in the test process, and ``hermes_cli/__init__.py`` in every
child that inherits ``HERMES_TEST_ISOLATION``. It is an audit hook, so it sees file writes and process
launches below any helper a test patches, and nothing in the process can switch it off again.
"""

from __future__ import annotations

import contextlib
import functools
import os
import re
import shutil
import sys

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
# Audit event -> positions of the paths it creates, replaces or deletes.
_PATH_EVENTS = {"os.mkdir": (0,), "os.remove": (0,), "os.rmdir": (0,), "os.truncate": (0,), "shutil.rmtree": (0,),
                "os.rename": (0, 1), "os.link": (1,), "os.symlink": (1,)}
# Verbs that reload or rewrite unit files. start/stop stay allowed: some tests own a probe unit.
_UNIT_FILE_VERBS = {"daemon-reload", "daemon-reexec", "enable", "disable", "reenable", "mask", "unmask",
                    "link", "preset", "revert", "edit"}
_SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


def _command_line(event: str, args: tuple) -> tuple[str, dict | None]:
    """``(command line, env)`` of a process-launch event; ``("", None)`` for any other event."""
    if event == "os.system":
        command, env = args[0], None
    elif event == "subprocess.Popen":
        command, env = args[1], args[3]
    elif event in ("os.exec", "os.posix_spawn"):
        command, env = args[1], args[2]
    else:
        return "", None
    parts = [command] if isinstance(command, (str, bytes, os.PathLike)) else command
    return " ".join(os.fsdecode(part) for part in parts), env


@functools.cache
def install() -> None:
    """Refuse writes to the real unit directories and unit-file ``systemctl`` calls in this process.

    Does nothing on a host without any unit directory.
    """
    roots = ["/etc/systemd"]
    with contextlib.suppress(ImportError, KeyError):  # Windows has no pwd; a uid may have no account
        import pwd

        # The account's home, not $HOME: tests point $HOME at a sandbox and may write user units there.
        roots.append(f"{pwd.getpwuid(os.getuid()).pw_dir}/.config/systemd")
    if not any(map(os.path.isdir, roots)):
        return
    unit_roots = [os.path.realpath(root) for root in roots]
    systemctl = os.path.realpath(shutil.which("systemctl", path=_SYSTEM_PATH) or "/usr/bin/systemctl")

    def guard(event: str, args: tuple) -> None:
        written = _PATH_EVENTS.get(event, ())
        if event == "open" and args[2] & _WRITE_FLAGS:
            written = (0,)
        for path in (args[position] for position in written):
            if isinstance(path, int):
                continue
            parent, name = os.path.split(os.path.abspath(os.fsdecode(path)))
            target = os.path.join(os.path.realpath(parent), name)
            if any(target == root or target.startswith(root + os.sep) for root in unit_roots):
                raise RuntimeError(f"live-system guard: a test tried to change {target} ({event})")

        line, env = _command_line(event, args)
        if "systemctl" not in line:
            return
        words = re.split(r"[\s;&|()'\"]+", line)
        for index, word in enumerate(words):
            if os.path.basename(word) == "systemctl" and _UNIT_FILE_VERBS.intersection(words[index:]):
                search = (os.environ if env is None else env).get("PATH", os.defpath)
                if os.path.realpath(shutil.which(word, path=search) or word) == systemctl:
                    raise RuntimeError(f"live-system guard: a test tried to run the real `{line}`")

    sys.addaudithook(guard)
