"""Pin the legacy tick path for the pre-discovery suite.

``run_tick`` now prefers the discovery-driven accounts wall
(``plugins.quota_channels.modelaccounts``) and only falls back to the
legacy config-driven tick when discovery is unavailable. The tests in
``test_modelaccounts.py`` own the discovery contract; every other file
in this directory was written against the legacy path's seams, so they
pin it explicitly by making the adapter import fail — the same fallback
a missing Go bridge produces in production.
"""

import sys

import pytest


@pytest.fixture(autouse=True)
def _legacy_tick_only(request, monkeypatch):
    if request.module.__name__.rsplit(".", 1)[-1] == "test_modelaccounts":
        return
    # A None sys.modules entry makes `from plugins.quota_channels import
    # modelaccounts` raise ImportError inside run_tick's fallback guard.
    monkeypatch.setitem(sys.modules, "plugins.quota_channels.modelaccounts", None)
