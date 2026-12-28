"""Which Hermes checkout an installed service definition runs, and whether rewriting it would move it.

Shared by the gateway's systemd/launchd writers and the plugin unit writers in ``plugins/``.
"""

from __future__ import annotations

import contextlib
import os
import plistlib
import re
import shlex
from contextvars import ContextVar
from pathlib import Path
from xml.parsers.expat import ExpatError

refreshing_automatically: ContextVar[bool] = ContextVar("refreshing_automatically", default=False)


@contextlib.contextmanager
def automatic_refresh():
    """Mark service writes nobody asked for (gateway start, setup, update), which must not move a service."""
    token = refreshing_automatically.set(True)
    try:
        yield
    finally:
        refreshing_automatically.reset(token)


def _words(value: str) -> list[str]:
    """Undo the quoting of ``_systemd_quote`` in ``plugins/auto_update/systemd.py``."""
    return [word.replace("\\$", "$").replace("%%", "%") for word in shlex.split(value)]


def _command(definition: str) -> tuple[list[str], str]:
    """``(argv, working directory)`` of a systemd unit or launchd plist."""
    if definition.lstrip().startswith("<?xml"):
        job = plistlib.loads(definition.encode("utf-8"))
        return [str(arg) for arg in job.get("ProgramArguments", [])], job.get("WorkingDirectory", "")
    fields = dict(line.split("=", 1) for line in definition.splitlines() if "=" in line)
    working_dir = fields.get("WorkingDirectory", "").strip()
    if working_dir.startswith('"'):  # not valid systemd, but plugin units may quote the escaped path
        working_dir = _words(working_dir)[0]
    return _words(fields.get("ExecStart", "")), working_dir.replace("%%", "%")


def _is_checkout(path: Path) -> bool:
    return os.path.isfile(path / "hermes_cli" / "main.py")


def _checkout(definition: str, argv: list[str]) -> Path | None:
    """The checkout *definition* runs, or None when it does not say."""
    for word in _words(" ".join(re.findall(r"^Environment=(.*PYTHONPATH=.*)", definition, re.MULTILINE))):
        if pinned := re.match(r"PYTHONPATH=([^:]+)", word):
            return Path(pinned[1]).resolve()
    # A script names its own checkout; the interpreter may be borrowed from another one. Later
    # arguments are data: a viewer's --scan-root can name any checkout.
    program = next((arg for arg in reversed(argv[:2]) if os.path.isabs(arg)), "/")
    return next((parent.resolve() for parent in Path(program).parents if _is_checkout(parent)), None)


def foreign_checkout(installed: str, generated: str) -> Path | None:
    """The other, still working checkout that *installed* runs and *generated* would replace.

    None when both run the same checkout, when *installed* already runs this process's checkout, when
    its checkout, program or working directory is gone (a repair), or when it names no checkout.
    """
    try:
        argv, working_dir = _command(installed)
        owner = _checkout(installed, argv)
        if owner in (None, _checkout(generated, _command(generated)[0]), Path(__file__).resolve().parents[1]):
            return None
    except (ValueError, ExpatError):  # hand-edited beyond parsing: rewriting it is the repair
        return None
    programs = [arg for arg in argv[:2] if os.path.isabs(arg)]
    works = (_is_checkout(owner) and programs and all(map(os.path.exists, programs))
             and os.path.isdir(working_dir or "/"))
    return owner if works else None


def refuse_checkout_move(installed: str, generated: str, kind: str) -> bool:
    """Keep (with guidance) a gateway definition that runs another working checkout."""
    owner = foreign_checkout(installed, generated)
    if owner is None:
        return False
    print(f"✗ Keeping the installed gateway {kind}: it runs another working Mesmer install ({owner}).")
    user = re.search(r"^User=(\S+)", installed, re.MULTILINE)  # only system units name one
    scope = f" --system --run-as-user {user[1]}" if user else ""
    print(f"  To move it to this install, run: hermes gateway install --force{scope}")
    return True
