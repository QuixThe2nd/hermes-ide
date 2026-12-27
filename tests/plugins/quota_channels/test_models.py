"""Providers-category behavior: score-based channel ordering, the retired
OpenRouter row staying absent, and backward-compatible config."""

from __future__ import annotations

import json
import urllib.parse
from datetime import datetime, timezone

import pytest

from plugins.quota_channels.reliability import ReliabilityRates
from plugins.quota_channels import core as core
from plugins.quota_channels.core import (
    PROVIDER_SPECS,
    category_name,
    fmt_time,
    fmt_ts,
    quota_display_ranks,
    run_tick,
    state_path,
    validate_quota_config,
)

DAY = 86400
WEEK = 7 * DAY


def _reading(pct: int, reset_seconds: float) -> dict:
    return {"pct": pct, "reset_seconds": reset_seconds, "label": "unused"}


def _four_id_section() -> dict:
    return {
        "guild_id": "guild",
        "category_id": "cat",
        "channel_ids": {
            "codex": "c1",
            "kimi": "c2",
            "zai": "c3",
            "grok": "c5",
        },
    }


# ---------------------------------------------------------------------------
# Backward-compatible config
# ---------------------------------------------------------------------------


class TestConfigCompatibility:
    def test_legacy_four_id_config_without_enabled_providers_still_valid(self):
        config = validate_quota_config(_four_id_section())
        assert [key for key, _, _ in config["providers"]] == [
            "codex",
            "kimi",
            "zai",
            "grok",
        ]
        assert "openrouter" not in config["channel_ids"]

    def test_openrouter_channel_id_no_longer_activates_a_row(self):
        # the retired virtual row auto-enabled as soon as its channel ID was
        # wired; the leftover key is now inert — no row, no rename, no score
        section = _four_id_section()
        section["channel_ids"]["openrouter"] = "c6"
        config = validate_quota_config(section)
        assert [key for key, _, _ in config["providers"]] == [
            "codex",
            "kimi",
            "zai",
            "grok",
        ]
        assert "openrouter" not in config["channel_ids"]

    def test_explicit_provider_list_still_controls_rows(self):
        section = _four_id_section()
        section["enabled_providers"] = ["codex", "kimi"]
        config = validate_quota_config(section)
        assert [key for key, _, _ in config["providers"]] == ["codex", "kimi"]

    def test_explicit_provider_map_cannot_resurrect_openrouter(self):
        # even an explicit enablement of the retired key activates nothing
        section = _four_id_section()
        section["channel_ids"]["openrouter"] = "c6"
        section["enabled_providers"] = {
            "codex": True,
            "kimi": True,
            "zai": True,
            "grok": True,
            "openrouter": True,
        }
        config = validate_quota_config(section)
        assert [key for key, _, _ in config["providers"]] == [
            "codex",
            "kimi",
            "zai",
            "grok",
        ]
        assert "openrouter" not in config["channel_ids"]


# ---------------------------------------------------------------------------
# Dynamic category naming
# ---------------------------------------------------------------------------


class TestCategoryNaming:
    def test_prefix_is_providers_with_timestamp_and_next(self):
        last = datetime(2026, 8, 25, 14, 0, 0).timestamp()
        now = last + 60
        expected = f"Providers • {fmt_ts(last)} • Next: {fmt_time(last + 1800)}"
        assert category_name(last, 1800, now_fn=lambda: now) == expected

    def test_never_updated_is_providers_never(self):
        assert (
            category_name(0, 1800, now_fn=lambda: 1_000_000.0)
            == "Providers • never • Next: Due"
        )

    def test_due_boundary_is_providers_due(self):
        last = datetime(2026, 8, 25, 14, 0, 0).timestamp()
        name = category_name(last, 1800, now_fn=lambda: last + 1800)
        assert name == f"Providers • {fmt_ts(last)} • Next: Due"


# ---------------------------------------------------------------------------
# Score ordering
# ---------------------------------------------------------------------------


class TestScoreOrdering:
    def test_current_expected_example(self):
        # Every provider neutral uptime; the current primary (say Codex)
        # stays in the display and simply sorts by its own score.
        readings = {
            "codex": _reading(95, WEEK),
            "kimi": _reading(1, 5 * DAY),  # <5%: low-quota bucket
            "zai": _reading(23, 3 * DAY),
            "grok": _reading(81, 5 * DAY),
        }
        ranks = quota_display_ranks(readings)
        assert sorted(readings, key=lambda key: ranks[key]) == [
            "grok",  # 0.81 * 168/120 = 1.134
            "codex",  # 0.95 * 1.0 = 0.95
            "zai",  # 0.23 * 168/72 = 0.537
            "kimi",  # low-quota bucket, after all healthy entries
        ]

    def test_uptime_can_derate_a_fatter_wallet_below_a_healthier_model(self):
        readings = {
            "grok": _reading(100, WEEK),
            "codex": _reading(95, WEEK),
        }
        # reliability is keyed by routing slug: the grok channel derates
        # through xai-oauth's uptime, not a literal "grok" key
        reliability = {"xai-oauth": ReliabilityRates(rate_24h=0.4, rate_1h=1.0)}
        ranks = quota_display_ranks(readings, reliability)
        # derated grok 1.0*0.4 = 0.4 loses to codex's neutral 0.95
        assert ranks["codex"] < ranks["grok"]

    def test_low_quota_bucket_sinks_behind_every_healthy_entry(self):
        readings = {
            "kimi": _reading(4, 60),  # would score ~403 if healthy
            "zai": _reading(23, 3 * DAY),  # weakest healthy score 0.537
        }
        ranks = quota_display_ranks(readings)
        assert ranks["zai"] < ranks["kimi"]

    def test_equal_scores_keep_spec_order(self):
        readings = {
            key: _reading(90, 7200) for key, _ in PROVIDER_SPECS
        }
        ranks = quota_display_ranks(readings)
        assert sorted(readings, key=lambda key: ranks[key]) == [
            key for key, _ in PROVIDER_SPECS
        ]

    def test_reliability_maps_quota_keys_to_routing_providers(self):
        # zai uptime must derate the z.ai channel, not some other slug.
        readings = {"zai": _reading(100, WEEK), "codex": _reading(100, WEEK)}
        reliability = {"zai": ReliabilityRates(rate_24h=0.5, rate_1h=1.0)}
        ranks = quota_display_ranks(readings, reliability)
        assert ranks["codex"] < ranks["zai"]


# ---------------------------------------------------------------------------
# Full tick: names, reading, category label, and position moves
# ---------------------------------------------------------------------------


class _FakeDiscord:
    """Discord transport for run_tick: names, renames, guild positions."""

    def __init__(self, guild_channels):
        self.guild_channels = guild_channels
        self.renames = []  # (channel_id, body)
        self.position_patch = None

    def __call__(self, req, timeout=25.0):
        assert "discord.com" in req.full_url, f"non-discord request: {req.full_url}"
        method = (getattr(req, "method", None) or req.get_method()).upper()
        path = urllib.parse.urlsplit(req.full_url).path
        body = json.loads(req.data.decode()) if req.data else None
        if method == "GET" and path.endswith("/channels"):
            return 200, json.dumps([{"parent_id": "cat", **c} for c in self.guild_channels]).encode()
        if method == "GET":
            return 200, json.dumps({"name": "old-name"}).encode()
        if method == "PATCH" and path.endswith("/channels"):
            self.position_patch = body
            return 200, b"[]"
        if method == "PATCH":
            self.renames.append((path.rsplit("/", 1)[-1], body))
            return 200, json.dumps({"name": body.get("name")}).encode()
        raise AssertionError((method, path))


class TestRunTickModelsIntegration:
    @pytest.fixture
    def wired(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setattr(core, "discord_headers", lambda: {"Authorization": "Bot x"})
        monkeypatch.setattr(
            core,
            "QUOTA_METRICS",
            {
                "codex": lambda http_fn=None, now_fn=None: (95, WEEK),
                "kimi": lambda http_fn=None, now_fn=None: (1, 5 * DAY),
                "zai": lambda http_fn=None, now_fn=None: (23, 3 * DAY),
                "grok": lambda http_fn=None, now_fn=None: (81, 5 * DAY),
            },
        )
        monkeypatch.setattr(core, "TOKEN_FETCHERS", {})
        section = _four_id_section()
        # a leftover retired-row channel id must activate nothing
        section["channel_ids"]["openrouter"] = "c6"
        return validate_quota_config(section)

    def test_names_reading_category_and_order(self, wired, tmp_path):
        discord = _FakeDiscord(
            [
                {"id": "c1", "position": 13},
                {"id": "c2", "position": 10},
                {"id": "c3", "position": 12},
                {"id": "c5", "position": 15},
                # c6 (the retired OpenRouter row) is not a guild channel —
                # the tick neither renames nor repositions it
            ]
        )
        now = datetime(2026, 8, 25, 14, 0, 0).timestamp()
        result = run_tick(
            wired, force=True, now_fn=lambda: now, http_fn=discord, sleep_fn=lambda _: None
        )

        assert result["success"] is True
        # no OpenRouter row exists to report, rename, or persist
        assert "OpenRouter" not in result["providers"]
        renames = dict(discord.renames)
        assert "c6" not in renames
        assert renames["c5"] == {"name": "Grok: 81% • 5d left • 0 resets"}
        state = json.loads(state_path().read_text(encoding="utf-8"))
        assert set(state["readings"]) == {"codex", "kimi", "zai", "grok"}
        assert state["readings"]["grok"]["pct"] == 81
        assert state["readings"]["grok"]["reset_seconds"] == 5 * DAY
        assert state["readings"]["grok"]["label"] == "Grok"
        # Category label carries the Providers prefix.
        assert renames["cat"]["name"].startswith("Providers • ")
        # Channels land in the score order, healthiest slot first.
        assert result["sorted"] is True
        assert discord.position_patch == [
            {"id": "c5", "position": 10},  # grok 1.134
            {"id": "c1", "position": 12},  # codex 0.95
            {"id": "c3", "position": 13},  # z.ai 0.537
            {"id": "c2", "position": 15},  # kimi: low-quota bucket
        ]

    def test_no_moves_when_positions_already_match(self, wired):
        discord = _FakeDiscord(
            [
                {"id": "c5", "position": 10},
                {"id": "c1", "position": 12},
                {"id": "c3", "position": 13},
                {"id": "c2", "position": 15},
            ]
        )
        now = datetime(2026, 8, 25, 14, 0, 0).timestamp()
        result = run_tick(
            wired, force=True, now_fn=lambda: now, http_fn=discord, sleep_fn=lambda _: None
        )
        assert result["sorted"] is False
        assert discord.position_patch is None

    def test_shared_positions_end_up_in_score_order(self, wired):
        discord = _FakeDiscord([{"id": cid, "position": 0} for cid in ("c1", "c2", "c3", "c5")])
        run_tick(wired, force=True, now_fn=lambda: 1e9, http_fn=discord, sleep_fn=lambda _: None)
        placed = {**{c["id"]: 0 for c in discord.guild_channels}, **{m["id"]: m["position"] for m in discord.position_patch or []}}
        assert sorted(placed, key=lambda cid: (placed[cid], cid)) == ["c5", "c1", "c3", "c2"]

    @pytest.mark.parametrize("broken", ["discord", "helper"])
    def test_failed_reorder_keeps_the_readings(self, wired, monkeypatch, broken):
        discord = _FakeDiscord([{"id": cid, "position": i} for i, cid in enumerate(("c1", "c2", "c3", "c5"))])
        if broken == "helper":
            monkeypatch.setattr("plugins.quota_channels.modelaccounts._go_binary", lambda: None)

        def http(req, timeout=25.0):
            reorder = req.get_method() == "PATCH" and req.full_url.endswith("/channels")
            return (500, b"boom") if reorder else discord(req, timeout)

        result = run_tick(wired, force=True, now_fn=lambda: 1e9, http_fn=http, sleep_fn=lambda _: None)
        assert (result["success"], result["sorted"]) == (True, False)
        assert set(core.load_state()["readings"]) == {"codex", "kimi", "zai", "grok"}

    def test_current_shape_kimi_response_scores_into_position(
        self, monkeypatch, tmp_path
    ):
        # Live dogfood shape: usage carries numeric-string limit/used and no
        # legacy `remaining`. Kimi must parse, rename, and land a scored
        # position instead of surfacing a provider error.
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / ".env").write_text('KIMI_API_KEY="kimi-key"\n', encoding="utf-8")
        monkeypatch.setattr(core, "discord_headers", lambda: {"Authorization": "Bot x"})
        # grok joins as a plain stubbed row; kimi keeps its real HTTP path
        monkeypatch.setattr(
            core,
            "QUOTA_METRICS",
            dict(
                core.QUOTA_METRICS,
                grok=lambda http_fn=None, now_fn=None: (81, 5 * DAY),
            ),
        )
        reset = datetime(2026, 8, 26, 15, 0, 0, tzinfo=timezone.utc)
        now = reset.timestamp() - 25 * 3600
        discord = _FakeDiscord(
            [
                {"id": "c5", "position": 10},
                {"id": "c2", "position": 11},
            ]
        )

        def fake_http(req, timeout=25.0):
            if "kimi.com" in req.full_url:
                body = json.dumps(
                    {
                        "usage": {
                            "limit": "100",
                            "used": "40",
                            "resetTime": reset.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        }
                    }
                ).encode()
                return 200, body
            return discord(req, timeout)

        config = validate_quota_config(
            {
                "guild_id": "guild",
                "category_id": "cat",
                "channel_ids": {"kimi": "c2", "grok": "c5"},
                "enabled_providers": ["kimi", "grok"],
            }
        )
        result = run_tick(
            config,
            force=True,
            now_fn=lambda: now,
            http_fn=fake_http,
            sleep_fn=lambda _: None,
        )

        assert result["providers"]["Kimi"] == {
            "remaining": 60,
            "reset_seconds": 25 * 3600.0,
            "rename": "renamed",
        }
        renames = dict(discord.renames)
        assert renames["c2"] == {"name": "Kimi: 60% • 25h left"}
        state = json.loads(state_path().read_text(encoding="utf-8"))
        assert state["readings"]["kimi"] == {
            "pct": 60,
            "reset_seconds": 25 * 3600.0,
            "label": "Kimi",
        }
        # 60% resetting in 25h scores 0.6 × 168/25 = 4.03, beating grok's
        # 0.81 × 168/120 = 1.13, so Kimi takes the best slot.
        assert result["sorted"] is True
        assert discord.position_patch == [
            {"id": "c2", "position": 10},
            {"id": "c5", "position": 11},
        ]
