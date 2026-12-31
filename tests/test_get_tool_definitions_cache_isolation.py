"""Regression tests for issue #17335.

The ``quiet_mode=True`` fast path in :func:`model_tools.get_tool_definitions`
memoizes results to avoid re-walking the registry on every Gateway call. The
cached object must NOT be aliased into callers' return values \u2014 long-lived
Gateway processes mutate the returned list (``run_agent`` appends memory and
LCM context-engine tool schemas to ``self.tools``), and a shared list would
poison subsequent agent inits with duplicate tool names. Providers that
enforce uniqueness (DeepSeek, Xiaomi MiMo, Moonshot/Kimi) then reject the
API call with HTTP 400.

These tests pin:
- the cache-hit path returns a fresh list (existing #17098 behavior)
- the first uncached call also returns a fresh list (the fix)
- every call returns a list that is not the cached one, even after mutation
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

import model_tools
from tools import registry as registry_mod


@pytest.fixture(autouse=True)
def _clear_cache():
    """Each test starts with an empty quiet_mode cache."""
    model_tools._tool_defs_cache.clear()
    yield
    model_tools._tool_defs_cache.clear()


class TestQuietModeCacheIsolation:

    def test_first_uncached_call_returns_fresh_list(self):
        """The first quiet_mode call must not alias the cached object \u2014
        otherwise a caller mutating the returned list mutates the cache."""
        first = model_tools.get_tool_definitions(quiet_mode=True)
        assert isinstance(first, list)
        # Find the cached value to compare identity.
        assert len(model_tools._tool_defs_cache) == 1
        _, cached = next(iter(model_tools._tool_defs_cache.values()))
        assert first is not cached, (
            "issue #17335: first quiet_mode call returned the cached list "
            "by reference \u2014 mutations will leak into subsequent calls."
        )

    def test_cache_hit_returns_fresh_list(self):
        """The cache-hit path already returned a copy pre-fix; pin it."""
        first = model_tools.get_tool_definitions(quiet_mode=True)
        second = model_tools.get_tool_definitions(quiet_mode=True)
        assert first is not second
        _, cached = next(iter(model_tools._tool_defs_cache.values()))
        assert second is not cached



    def test_cache_bounded_by_eviction(self):
        """The cache evicts the oldest entry when it reaches the cap,
        keeping the cache bounded instead of growing unbounded over a
        long-lived Gateway's lifetime (#19251)."""
        cap = model_tools._TOOL_DEFS_CACHE_MAX
        # Fill cache to the cap with distinct keys by varying enabled_toolsets.
        for i in range(cap):
            model_tools.get_tool_definitions(
                enabled_toolsets=[f"fake_toolset_{i}"], quiet_mode=True,
            )
        assert len(model_tools._tool_defs_cache) == cap

        # Adding one more must evict the oldest, not clear everything and
        # not grow past the cap.
        model_tools.get_tool_definitions(
            enabled_toolsets=["fake_toolset_overflow"], quiet_mode=True,
        )
        assert len(model_tools._tool_defs_cache) == cap, (
            "Eviction should keep the cache at the cap, not clear it or grow"
        )

    def test_non_quiet_mode_does_not_use_cache(self):
        """Sanity: quiet_mode=False (TUI path) skips the cache entirely \u2014
        explains why the bug only hit Gateway."""
        model_tools.get_tool_definitions(quiet_mode=False)
        assert len(model_tools._tool_defs_cache) == 0

    def test_concurrent_capacity_misses_evict_atomically(self, monkeypatch):
        """Two profile/toolset misses at capacity cannot race on eviction."""
        barrier = Barrier(2)

        def compute(*args, **kwargs):
            barrier.wait(timeout=2)
            return []

        monkeypatch.setattr(model_tools, "_compute_tool_definitions", compute)
        for index in range(model_tools._TOOL_DEFS_CACHE_MAX):
            model_tools._tool_defs_cache[("old", index)] = []

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(
                    model_tools.get_tool_definitions,
                    enabled_toolsets=[f"concurrent_{index}"],
                    quiet_mode=True,
                )
                for index in range(2)
            ]
            assert [future.result(timeout=2) for future in futures] == [[], []]

        assert len(model_tools._tool_defs_cache) == model_tools._TOOL_DEFS_CACHE_MAX


_TOOLSET = "memo-ttl-test"
_GATED = "memo_ttl_gated_tool"


@pytest.fixture
def clock(monkeypatch):
    """Controlled monotonic clock shared by the memo and the check_fn cache."""
    now = {"t": 10_000.0}
    monkeypatch.setattr(registry_mod.time, "monotonic", lambda: now["t"])
    registry_mod.invalidate_check_fn_cache()
    yield now
    registry_mod.invalidate_check_fn_cache()


@pytest.fixture
def verdict(clock):
    """Register one tool whose check_fn returns ``verdict["ok"]`` (initially failing)."""
    state = {"ok": False}
    registry_mod.registry.register(
        name=_GATED, toolset=_TOOLSET, handler=lambda _args: "ok", check_fn=lambda: state["ok"],
        schema={"name": _GATED, "description": "", "parameters": {"type": "object", "properties": {}}},
    )
    yield state
    registry_mod.registry.deregister(_GATED)


@pytest.fixture
def computes(monkeypatch):
    """Record every real recompute behind the memo."""
    calls = []
    real = model_tools._compute_tool_definitions

    def counting(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(model_tools, "_compute_tool_definitions", counting)
    return calls


def _names(*toolsets):
    defs = model_tools.get_tool_definitions(enabled_toolsets=list(toolsets), quiet_mode=True)
    return [d["function"]["name"] for d in defs]


class TestMemoExpiresWithCheckVerdicts:
    """A memoized list must not outlive the check_fn verdicts it was filtered by."""

    def test_recovered_tool_appears_once_the_check_ttl_passes(self, clock, verdict):
        assert _names(_TOOLSET) == []
        verdict["ok"] = True
        clock["t"] += registry_mod._CHECK_FN_TTL_SECONDS
        assert _names(_TOOLSET) == [_GATED]

    def test_list_built_from_an_aged_verdict_expires_with_that_verdict(self, clock, verdict):
        """Filtering by a cached verdict must not restart its TTL: staleness would nearly double."""
        assert _names(_TOOLSET) == []
        verdict["ok"] = True
        clock["t"] += registry_mod._CHECK_FN_TTL_SECONDS - 10
        assert _names(_TOOLSET, "other") == []  # different memo entry, same still-cached verdict
        clock["t"] += 10
        assert _names(_TOOLSET, "other") == [_GATED]

    def test_repeat_calls_within_the_ttl_hit_the_memo(self, clock, verdict, computes):
        verdict["ok"] = True
        first = model_tools.get_tool_definitions(enabled_toolsets=[_TOOLSET], quiet_mode=True)
        first.append("caller mutation")
        model_tools._last_resolved_tool_names = []
        clock["t"] += registry_mod._CHECK_FN_TTL_SECONDS - 1

        assert _names(_TOOLSET) == [_GATED]
        assert len(computes) == 1
        assert model_tools._last_resolved_tool_names == [_GATED]

        # A refreshed entry is memoized for a full TTL again.
        clock["t"] += 1
        _names(_TOOLSET)
        clock["t"] += registry_mod._CHECK_FN_TTL_SECONDS - 1
        assert _names(_TOOLSET) == [_GATED]
        assert len(computes) == 2

    def test_refreshing_an_expired_entry_at_capacity_evicts_no_other(self, clock, computes):
        cap = model_tools._TOOL_DEFS_CACHE_MAX
        for index in range(cap):
            _names(f"fake_toolset_{index}")
        clock["t"] += registry_mod._CHECK_FN_TTL_SECONDS
        _names(f"fake_toolset_{cap - 1}")
        assert len(computes) == cap + 1
        assert len(model_tools._tool_defs_cache) == cap

    def test_slow_older_pass_does_not_replace_a_newer_list(self, clock, monkeypatch):
        """A pass that started earlier but finishes last holds the older verdicts."""
        older, newer = ([{"type": "function", "function": {"name": n}}] for n in ("older", "newer"))
        passes = []

        def compute(*_args, **_kwargs):
            passes.append(1)
            if len(passes) > 1:
                return newer
            clock["t"] += 1
            assert _names(_TOOLSET) == ["newer"]  # overlapping pass starts later, finishes first
            return older

        monkeypatch.setattr(model_tools, "_compute_tool_definitions", compute)
        _names(_TOOLSET)
        assert _names(_TOOLSET) == ["newer"]
        assert len(passes) == 2
