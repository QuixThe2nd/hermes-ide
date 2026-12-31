"""Tar unpacking on Pythons with and without tarfile's extraction filters (added in 3.11.4)."""

import io
import os
import stat
import tarfile

import pytest

from pm.store import extract


def _member(name, type=tarfile.REGTYPE, link="", data=b"", mode=0o644):
    info = tarfile.TarInfo(name)
    info.type, info.linkname, info.size, info.mode = type, link, len(data), mode
    info.uid = info.gid = 12345
    return info, data


def _dir(name):
    return _member(name, tarfile.DIRTYPE, mode=0o755)


def _symlink(name, target):
    return _member(name, tarfile.SYMTYPE, target)


def _hardlink(name, target):
    return _member(name, tarfile.LNKTYPE, target)


def _archive(path, members):
    with tarfile.open(path, "w:gz") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data))
    return path


@pytest.fixture(params=["filters", "no filters"])
def either_tarfile(request):
    if request.param == "no filters":
        request.getfixturevalue("no_tar_filters")
    elif not hasattr(tarfile, "data_filter"):
        pytest.skip("this Python has no extraction filters")


def test_runtime_archive_unpacks(tmp_path, either_tarfile):
    dest = tmp_path / "dest"
    extract(_archive(tmp_path / "python.tar.gz", [
        _dir("python"), _dir("python/bin"),
        _member("python/bin/python3.11", data=b"elf", mode=0o4775),
        _symlink("python/bin/python3", "python3.11"),
        _member("python/lib/npm/cli.js", data=b"js", mode=0o664),
        _symlink("python/bin/npm", "../lib/npm/cli.js"),
        _member("python/bin/python", tarfile.LNKTYPE, "python/bin/python3.11", mode=0o4775),
    ]), dest)

    bin_dir = dest / "python" / "bin"
    assert os.readlink(bin_dir / "python3") == "python3.11"
    assert (bin_dir / "python3").read_bytes() == b"elf"
    assert (bin_dir / "npm").read_bytes() == b"js"
    assert (bin_dir / "python").samefile(bin_dir / "python3.11")
    exe, script = (bin_dir / "python3.11").stat(), (bin_dir / "npm").stat()
    assert stat.S_IMODE(exe.st_mode) == 0o755
    assert stat.S_IMODE(script.st_mode) == 0o644
    assert exe.st_uid == os.geteuid()


ESCAPES = {
    "parent path": [_member("../outside/pwned")],
    "absolute symlink": [_symlink("s", "/nonexistent/outside"), _member("s/pwned")],
    "relative symlink": [_symlink("s", "../outside"), _member("s/pwned")],
    "nested symlink": [_symlink("a/s", "../../outside"), _member("a/s/pwned")],
    "hardlink": [_hardlink("h", "../outside/secret"), _member("h", data=b"pwned")],
    "fifo": [_member("fifo", tarfile.FIFOTYPE)],
    "char device": [_member("chr", tarfile.CHRTYPE)],
    "block device": [_member("blk", tarfile.BLKTYPE)],
}
# Stopped only by looking at the links already on disk; each target looks harmless as text.
CHAINED = {
    "hardlink to a symlink": [
        _dir("a"), _symlink("a/s", "../outside"), _hardlink("h", "a/s"), _member("h/pwned")],
    "symlink inside a symlink": [
        _dir("a/b"), _symlink("a/b/up", "../.."), _symlink("a/b/up/s", "../outside"),
        _member("s/pwned")],
    "parent of a symlink": [
        _dir("a/b"), _symlink("a/b/up", "../.."), _symlink("s", "a/b/up/../outside"),
        _dir("a/b/outside"), _member("s/pwned")],
}


def _assert_refused(tmp_path, members):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("secret")
    archive = _archive(tmp_path / "evil.tar.gz", [_member("ok", data=b"ok"), *members])
    before = sorted(os.listdir(tmp_path))

    with pytest.raises(tarfile.TarError):
        extract(archive, tmp_path / "dest")

    assert sorted(os.listdir(tmp_path)) == sorted([*before, "dest"])
    assert os.listdir(outside) == ["secret"]
    assert (outside / "secret").read_text() == "secret"
    assert all(p.is_symlink() or p.is_file() or p.is_dir() for p in (tmp_path / "dest").rglob("*"))


@pytest.mark.parametrize("kind", ESCAPES)
def test_unsafe_member_is_refused(tmp_path, either_tarfile, kind):
    _assert_refused(tmp_path, ESCAPES[kind])


@pytest.mark.parametrize("kind", CHAINED)
def test_chained_links_are_refused_without_filters(tmp_path, no_tar_filters, kind):
    _assert_refused(tmp_path, CHAINED[kind])


def test_absolute_path_is_refused_without_filters(tmp_path, no_tar_filters):
    # The stdlib filter strips the leading slash instead and stays inside the destination.
    _assert_refused(tmp_path, [_member(str(tmp_path / "outside" / "pwned"))])
