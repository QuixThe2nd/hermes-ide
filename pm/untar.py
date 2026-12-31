"""Unpack tar archives under tarfile's ``data`` filter, or its rules where Python lacks it.

Python 3.11.0-3.11.3 have no extraction filters. Stdlib-only: installs run this before any
dependency exists.
"""

from __future__ import annotations

import os
import tarfile


def untar(tar, dest, members=None) -> None:
    if hasattr(tarfile, "data_filter"):
        tar.extractall(dest, members=members, filter="data")
        return
    # Vet every header first: when a link cannot be made, tarfile unpacks its target member instead.
    for member in tar.getmembers():
        _vet(member)
    tar.extractall(dest, members=_off_links(tar if members is None else members, str(dest)))


def _vet(member) -> None:
    """Refuse a member that is unsafe as written; normalise its paths and drop owner and mode bits."""
    member.name = os.path.normpath(member.name)
    escapes = _escapes(member.name)
    if member.issym() or member.islnk():
        # Normalised text cannot climb out through another link ("link/..").
        member.linkname = os.path.normpath(member.linkname)
        folder = os.path.dirname(member.name) if member.issym() else ""
        escapes = escapes or _escapes(os.path.normpath(os.path.join(folder, member.linkname)))
    elif not (member.isreg() or member.isdir()):
        raise tarfile.TarError(f"refusing special file: {member.name!r}")
    if escapes:
        raise tarfile.TarError(f"refusing to unpack outside the destination: {member.name!r}")
    runnable = member.isdir() or member.mode & 0o100
    member.mode = member.mode & (0o755 if runnable else 0o644) | (0o700 if member.isdir() else 0o600)
    member.uid = member.gid = -1  # chown's "leave as is"
    member.uname = member.gname = ""


def _escapes(path) -> bool:
    return os.path.isabs(path) or path.split(os.sep)[0] == os.pardir


def _off_links(members, root):
    """Refuse, just before it is written, a member that would go through a link already on disk."""
    for member in members:
        written = os.path.dirname(member.name) if member.issym() else member.name
        # A hard link to a symlink copies its text to another depth, where it can point outside.
        if _crosses_link(root, written) or member.islnk() and (
                _crosses_link(root, member.linkname)
                or not os.path.isfile(os.path.join(root, member.linkname))):
            raise tarfile.TarError(f"refusing to unpack through a link: {member.name!r}")
        yield member


def _crosses_link(root, path) -> bool:
    for part in path.split(os.sep):
        root = os.path.join(root, part)
        if os.path.islink(root):
            return True
    return False
