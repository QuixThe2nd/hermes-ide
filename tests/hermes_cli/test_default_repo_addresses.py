"""With no configured origin to follow, update lookups go to the product's own repository, QuixThe2nd/mesmer."""

import urllib.error
import urllib.request

import pytest

from hermes_cli import banner, update_cmd


@pytest.fixture
def requested(monkeypatch):
    """Record every address asked for; the network answers nothing."""
    addresses = []

    def urlopen(request, **_kwargs):
        addresses.append(request.full_url.lower())
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(banner, "_git_run", lambda args, **_kwargs: addresses.append(args[1].lower()))
    return addresses


def test_update_check_of_a_build_without_a_checkout(requested):
    assert banner._check_via_rev("a" * 40) is None
    assert requested == [
        "https://api.github.com/repos/quixthe2nd/mesmer/commits/main",
        "https://github.com/quixthe2nd/mesmer.git",
    ]


def test_release_lookup_of_the_zip_update(requested):
    assert update_cmd._github_latest_release_tag() is None
    assert requested
    assert all(url.startswith("https://api.github.com/repos/quixthe2nd/mesmer/") for url in requested)
