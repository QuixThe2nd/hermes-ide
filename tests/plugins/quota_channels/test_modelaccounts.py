"""Discovery-driven Providers wall: linked accounts from native Hermes linking
plus LiteLLM linking, reconciled to one Discord voice row per account.

Contract under test (binding amendment 2026-12-20): with only
``quota_channels.guild_id`` + ``category_id`` configured, one tick reconciles
the category to exactly the reachable accounts — here two distinct Claude
accounts and ONE working Kimi account (native KIMI_API_KEY answers 401, the
LiteLLM-held Kimi key answers 200 at 92%). No row is ever deleted; a
credential whose first read fails gets no new channel.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import struct
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest

from plugins.quota_channels import core as core
from plugins.quota_channels import litellm_quota_proxy, modelaccounts
from plugins.quota_channels.core import run_tick, validate_quota_config


DAY = 86400
BULLET = "•"

ANTHROPIC_TOKEN_ONE = "sk-ant-oat01-CLAUDEONE"
ANTHROPIC_TOKEN_TWO = "sk-ant-oat01-CLAUDETWO"
ANTHROPIC_TOKEN_THREE = "sk-ant-oat01-CLAUDETHREE"
KIMI_DEAD_KEY = "sk-kimi-DEADKEY"
KIMI_LIVE_KEY = "sk-kimi-LIVEKEY"
ZAI_TOKEN = "zai-token-AAA"
CODEX_TOKEN = "codex-access-token"
GROK_TOKEN = "grok-access-token"
LITELLM_ADMIN_KEY = "sk-litellm-admin-key"

ALL_SECRETS = (
    ANTHROPIC_TOKEN_ONE,
    ANTHROPIC_TOKEN_TWO,
    ANTHROPIC_TOKEN_THREE,
    KIMI_DEAD_KEY,
    KIMI_LIVE_KEY,
    ZAI_TOKEN,
    CODEX_TOKEN,
    GROK_TOKEN,
    LITELLM_ADMIN_KEY,
)


def _pb_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _pb_key(field: int, wire: int) -> bytes:
    return _pb_varint(field << 3 | wire)


def _grok_usage_body(used_pct: float, period_end: int, period_start: int | None = None) -> bytes:
    """GetGrokCreditsConfig grpc-web frame (mirrors test_parsers); a
    ``period_start`` adds the usage-period message (config field 8)."""

    def nested(field: int, data: bytes) -> bytes:
        return _pb_key(field, 2) + _pb_varint(len(data)) + data

    def timestamp(epoch: int) -> bytes:
        return _pb_key(1, 0) + _pb_varint(epoch)

    config = _pb_key(1, 5) + struct.pack("<f", used_pct) + nested(5, timestamp(period_end))
    if period_start is not None:
        period = _pb_key(1, 0) + _pb_varint(2)
        config += nested(8, period + nested(2, timestamp(period_start)) + nested(3, timestamp(period_end)))
    message = nested(1, config)
    return b"\x00" + len(message).to_bytes(4, "big") + message


def _fp(secret: str) -> str:
    return "sha256:" + hashlib.sha256(secret.encode()).hexdigest()[:16]


def _iso(in_seconds: float) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=in_seconds)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def bridge(monkeypatch, go_binary):
    monkeypatch.setattr(modelaccounts, "_go_binary", lambda: go_binary)
    return go_binary


class FakeWorld:
    """One HTTP fake for Discord + every provider endpoint in a tick."""

    def __init__(self, *, litellm_status=200, litellm_rows=None):
        self.creates = []
        self.renames = []
        self.reorders = []
        self.deletes = []
        self.probes = []
        self.channel_names = {}
        self.channel_ids = set()
        self.litellm_status = litellm_status
        self.litellm_rows = litellm_rows if litellm_rows is not None else []
        self._next_id = 5000
        self.anthropic_usage = {}  # token -> (status, payload)
        self.anthropic_profiles = {}  # token -> account uuid
        self.kimi_usage = {}  # key -> (status, (pct, reset_secs) or a raw payload)
        self.zai_usage = {}  # key -> (status, payload)
        self.codex_usage = {"rate_limit": {"primary_window": {"used_percent": 5.0, "reset_after_seconds": 3600}}}
        self.grok_usage = (20.0, 1_700_000_000 + 3 * DAY)  # _grok_usage_body arguments
        self.route_quota = {}        # route_id -> (status, payload); the proxy endpoint
        self.route_quota_calls = []  # (route_id, authorization) seen by the proxy
        # Voice-channel positions, materialized from creation order on the
        # first guild-channels GET and kept in sync by reorder PATCHes.
        self.positions = {}
        # (status, body) a reorder PATCH should fail with; None = apply it.
        self.reorder_response = None

    # -- Discord ------------------------------------------------------
    def _discord(self, method, path, body):
        if method == "GET" and path.endswith("/channels"):
            if not self.positions:
                self.positions = {
                    cid: i for i, cid in enumerate(sorted(self.channel_ids))
                }
            return 200, json.dumps(
                [{"id": cid, "parent_id": "cat", "position": pos} for cid, pos in self.positions.items()]
            ).encode()
        if method == "POST" and "/guilds/" in path and path.endswith("/channels"):
            self._next_id += 1
            cid = str(self._next_id)
            self.creates.append(body)
            self.channel_ids.add(cid)
            if self.positions:
                self.positions[cid] = max(self.positions.values()) + 1
            self.channel_names[cid] = body.get("name", "")
            return 201, json.dumps({"id": cid}).encode()
        if method == "DELETE":
            cid = path.rsplit("/", 1)[-1]
            self.deletes.append(cid)
            return 204, b""
        if method == "PATCH":
            if isinstance(body, list):  # guild channel reorder
                self.reorders.append(body)
                if self.reorder_response is not None:
                    return self.reorder_response
                for move in body:
                    self.positions[str(move["id"])] = move["position"]
                return 204, b""
            cid = path.rsplit("/", 1)[-1]
            if cid in self.channel_names and body and "name" in body:
                self.renames.append((cid, body["name"]))
                self.channel_names[cid] = body["name"]
            return 200, json.dumps({"name": (body or {}).get("name", "")}).encode()
        if method == "GET":
            cid = path.rsplit("/", 1)[-1]
            if cid in ("guild", "cat") or cid in self.channel_ids:
                return 200, json.dumps({"name": self.channel_names.get(cid, "old")}).encode()
            return 404, b'{"message": "Unknown Channel"}'
        raise AssertionError(("discord", method, path))

    # -- providers ------------------------------------------------------
    def _anthropic(self, path, auth):
        token = (auth or "").removeprefix("Bearer ").strip()
        if path == "/api/oauth/profile":
            self.probes.append(token)
            uuid = self.anthropic_profiles.get(token)
            if uuid is None:
                return 401, json.dumps({"error": "unknown token"}).encode()
            return 200, json.dumps({
                "account": {"uuid": uuid, "email": "redacted@example.com"},
                "organization": {"uuid": "org-" + uuid},
            }).encode()
        if path == "/api/oauth/usage":
            status, payload = self.anthropic_usage.get(token, (401, {"error": "invalid"}))
            return status, json.dumps(payload).encode()
        raise AssertionError(("anthropic", path))

    def __call__(self, req, timeout=25.0):
        method = (getattr(req, "method", None) or req.get_method()).upper()
        split = urllib.parse.urlsplit(req.full_url)
        host, path = split.netloc, split.path
        try:
            body = json.loads(req.data.decode()) if req.data else None
        except (ValueError, UnicodeDecodeError):
            body = None  # binary frames (grok grpc-web) carry no JSON body
        auth = req.headers.get("Authorization") or req.headers.get("authorization")

        if host == "discord.com":
            return self._discord(method, path, body)
        if host == "api.anthropic.com":
            return self._anthropic(path, auth)
        if host == "api.kimi.com":
            key = (auth or "").removeprefix("Bearer ").strip()
            status, payload = self.kimi_usage.get(key, (401, {"error": "invalid key"}))
            if isinstance(payload, tuple):
                pct, reset_secs = payload
                payload = {"usage": {"remaining": pct, "resetTime": _iso(reset_secs)}}
            return status, json.dumps(payload).encode()
        if host == "api.z.ai":
            if "quota/limit" in path:
                status, payload = self.zai_usage.get(auth, (401, {"error": "bad key"}))
                return status, json.dumps(payload).encode()
            if "customer-package-reset" in path:
                return 200, json.dumps({"data": {"weekResets": [], "hourResets": []}}).encode()
            if "model-usage" in path:
                return 200, json.dumps({"data": []}).encode()
            raise AssertionError(("zai", path))
        if host == "litellm.internal":
            if auth != f"Bearer {LITELLM_ADMIN_KEY}":
                return 403, json.dumps({"error": "forbidden"}).encode()
            if path.startswith("/quota/routes/"):
                route_id = path.rsplit("/", 1)[-1]
                self.route_quota_calls.append((route_id, auth))
                status, payload = self.route_quota.get(
                    route_id, (404, {"error": "unknown route"})
                )
                return status, json.dumps(payload).encode()
            if self.litellm_status != 200:
                return self.litellm_status, json.dumps({"error": "degraded"}).encode()
            return 200, json.dumps({"data": self.litellm_rows}).encode()
        if host == "chatgpt.com":
            if "wham/usage" in path:
                if auth != f"Bearer {CODEX_TOKEN}":
                    return 401, json.dumps({"error": "unauthorized"}).encode()
                return 200, json.dumps(self.codex_usage).encode()
            return 200, json.dumps({"data": []}).encode()
        if host == "grok.com":
            if auth != f"Bearer {GROK_TOKEN}":
                return 401, b""
            if "GetGrokCreditsConfig" in path:
                return 200, _grok_usage_body(*self.grok_usage)
            if "GetRemainingResets" in path:
                return 200, b"\x00\x00\x00\x00\x00"
            raise AssertionError(("grok", path))
        raise AssertionError((method, host, path))


def _write_home(tmp_path, *, auth_doc, env_lines, litellm=True, section_extra=None):
    (tmp_path / "auth.json").write_text(json.dumps(auth_doc), encoding="utf-8")
    (tmp_path / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "discord.env").write_text("DISCORD_BOT_TOKEN=discord-bot-token\n", encoding="utf-8")
    section = {"guild_id": "guild", "category_id": "cat"}
    if litellm:
        section["litellm"] = {"api": "https://litellm.internal", "key_env": "LITELLM_ADMIN_KEY"}
    if section_extra:
        section.update(section_extra)
    config = {
        "quota_channels": section,
    }
    import yaml

    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return section


def _config(section, **overrides):
    merged = dict(section)
    merged.update(overrides)
    return validate_quota_config(merged)


def _state_file_secrets(tmp_path) -> list:
    leaked = []
    for name in ("quota_channels_state.json", "quota_channels_collector.json"):
        path = tmp_path / name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for secret in ALL_SECRETS:
            if secret in text:
                leaked.append((name, secret))
    return leaked


def _claude_home(tmp_path, *, second_claude=True, kimi_native=True):
    """Two native Claude links + one dead native Kimi env key."""
    pool = {"anthropic": [{"id": "claude-1", "access_token": ANTHROPIC_TOKEN_ONE}]}
    env = [f"KIMI_API_KEY={KIMI_DEAD_KEY}" if kimi_native else ""]
    if second_claude:
        env.append(f"ANTHROPIC_API_KEY={ANTHROPIC_TOKEN_TWO}")
    auth = {"credential_pool": pool}
    env = [line for line in env if line]
    env.append(f"LITELLM_ADMIN_KEY={LITELLM_ADMIN_KEY}")
    return _write_home(tmp_path, auth_doc=auth, env_lines=env)


def _litellm_kimi_row():
    return {
        "model_name": "hermes-kimi",
        "litellm_params": {
            "model": "kimi/kimi-for-coding",
            "api_base": "https://api.kimi.com/coding/v1",
            "api_key": KIMI_LIVE_KEY,
        },
    }


def _litellm_kimi_masked_row():
    """Production Admin /model/info shape: every api_key masked/absent, so
    the only usable identity is the deployment id (route credential)."""
    return {
        "model_name": "hermes-kimi",
        "model_info": {"id": "kimi-deploy-1"},
        "litellm_params": {
            "model": "kimi/kimi-for-coding",
            "api_base": "https://api.kimi.com/coding/v1",
        },
    }


class TestBridgeBinaryCache:
    def test_every_built_source_keys_the_cached_binary(self, monkeypatch, tmp_path):
        """A source left out of the key keeps serving the stale binary."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
        module = tmp_path / "module"
        shutil.copytree(modelaccounts._repo_module_dir(), module)
        monkeypatch.setattr(modelaccounts, "_repo_module_dir", lambda: module)
        for source in sorted([*module.rglob("*.go"), module / "go.mod"]):
            before = modelaccounts._cached_binary_path()
            source.write_bytes(source.read_bytes() + b"\n// edited\n")
            rebuilt = modelaccounts._cached_binary_path() != before
            assert rebuilt == (not source.name.endswith("_test.go")), source.name


# ---------------------------------------------------------------------------
# Headline contract
# ---------------------------------------------------------------------------


class TestHeadlineDiscovery:
    def test_two_claudes_one_working_kimi(self, monkeypatch, tmp_path, bridge):
        """Native + LiteLLM merge/dedupe: 2 Claude rows, 1 Kimi row (the
        working LiteLLM credential; the dead native KIMI_API_KEY gets none).
        """
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path)
        world = FakeWorld(litellm_rows=[_litellm_kimi_row()])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(5 * 3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(7 * DAY)},
            }),
            ANTHROPIC_TOKEN_TWO: (200, {
                "five_hour": {"utilization_precise": 100.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 25.0, "resets_at": _iso(6 * DAY)},
            }),
        }
        world.anthropic_profiles = {
            ANTHROPIC_TOKEN_ONE: "uuid-claude-one",
            ANTHROPIC_TOKEN_TWO: "uuid-claude-two",
        }
        world.kimi_usage = {KIMI_LIVE_KEY: (200, (92, 3600))}

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        created_names = [c["name"] for c in world.creates]
        claude_rows = [n for n in created_names if n.startswith("Claude")]
        kimi_rows = [n for n in created_names if n.startswith("Kimi")]
        assert len(claude_rows) == 2, created_names
        assert len(kimi_rows) == 1, created_names
        assert result["success"] is True

        # The Kimi row is the WORKING LiteLLM credential at 92%.
        renamed = dict(world.renames)
        kimi_ids = [
            cid for cid, name in renamed.items() if name.startswith("Kimi")
        ]
        assert len(kimi_ids) == 1
        assert "92%" in renamed[kimi_ids[0]]

        # Two distinct Claude rows: both readings visible somewhere.
        claude_names = [n for n in renamed.values() if n.startswith("Claude")]
        assert len(claude_names) == 2
        assert len(set(claude_names)) == 2

        # The dead native KIMI_API_KEY never got a row.
        assert not any("0%" in n and n.startswith("Kimi") for n in created_names)

        # Never a delete, never a secret on disk.
        assert world.deletes == []
        assert _state_file_secrets(tmp_path) == []

    def test_guild_category_only_config_validates(self, tmp_path):
        """The invariant config: guild_id + category_id and NOTHING else."""
        config = validate_quota_config({"guild_id": "guild", "category_id": "cat"})
        assert config["guild_id"] == "guild"
        assert config["providers"] == []


# ---------------------------------------------------------------------------
# Degraded sources and credential traps
# ---------------------------------------------------------------------------


class TestDegradedSources:
    def test_litellm_403_degraded_native_still_renders(
        self, monkeypatch, tmp_path, bridge
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path, kimi_native=False, second_claude=False)
        world = FakeWorld(litellm_status=403)
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 50.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 50.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        created = [c["name"] for c in world.creates]
        assert any(n.startswith("Claude") for n in created), created
        # The LiteLLM source status surfaces as degraded, never as a crash
        # and never as silently widening the chat key's scope.
        assert result.get("litellm", {}).get("status") == "degraded"

    def test_env_fingerprint_mismatch_is_unresolved_and_nondestructive(
        self, monkeypatch, tmp_path, bridge
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        auth = {
            "credential_pool": {
                "kimi": [
                    {
                        "id": "kimi-1",
                        "source": "env:KIMI_API_KEY",
                        "secret_fingerprint": _fp("some-other-key"),
                    }
                ]
            }
        }
        _write_home(
            tmp_path,
            auth_doc=auth,
            env_lines=[f"KIMI_API_KEY={KIMI_DEAD_KEY}", f"LITELLM_ADMIN_KEY={LITELLM_ADMIN_KEY}"],
        )
        world = FakeWorld(litellm_rows=[])
        config = _config(
            {"guild_id": "guild", "category_id": "cat", "litellm": {"api": "https://litellm.internal", "key_env": "LITELLM_ADMIN_KEY"}}
        )
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)
        assert result["success"] is True
        assert world.creates == []  # unreadable credential → no row, no guess
        assert world.deletes == []


class TestFirstReadFailure:
    def test_no_channel_created_when_first_read_fails(
        self, monkeypatch, tmp_path, bridge
    ):
        """A linked account whose quota read fails on first sight gets no
        channel (it may be a stale copy); bound channels are never deleted."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        auth = {"credential_pool": {"zai": [{"id": "zai-1", "access_token": ZAI_TOKEN}]}}
        _write_home(tmp_path, auth_doc=auth, env_lines=[f"LITELLM_ADMIN_KEY={LITELLM_ADMIN_KEY}"])
        world = FakeWorld(litellm_rows=[])
        world.zai_usage = {ZAI_TOKEN: (401, {"error": "unauthorized"})}
        config = _config(
            {"guild_id": "guild", "category_id": "cat", "litellm": {"api": "https://litellm.internal", "key_env": "LITELLM_ADMIN_KEY"}}
        )
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)
        assert result["success"] is True
        assert world.creates == []
        assert world.deletes == []


# ---------------------------------------------------------------------------
# Binding adoption and migration
# ---------------------------------------------------------------------------


class TestBindingAdoption:
    def test_legacy_channel_ids_seed_bindings(self, monkeypatch, tmp_path, bridge):
        """An existing install's channel_ids.kimi row is adopted by the
        discovered Kimi account instead of duplicated."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path, second_claude=False, kimi_native=False)
        world = FakeWorld(litellm_rows=[_litellm_kimi_row()])
        world.channel_ids.add("c-legacy-kimi")
        world.channel_names["c-legacy-kimi"] = "Kimi"
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}
        world.kimi_usage = {KIMI_LIVE_KEY: (200, (92, 3600))}

        config = _config(section, channel_ids={"kimi": "c-legacy-kimi"})
        run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        kimi_creates = [c for c in world.creates if c["name"].startswith("Kimi")]
        assert kimi_creates == [], world.creates
        renamed = dict(world.renames)
        assert renamed.get("c-legacy-kimi", "").startswith("Kimi")
        assert "92%" in renamed["c-legacy-kimi"]

    def test_zai_wallet_state_migrates_without_duplicate(
        self, monkeypatch, tmp_path, bridge
    ):
        """Existing zai_wallet_channels bindings (keyed by pool entry id) are
        adopted by the generic account bindings — no duplicate z.ai row."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        auth = {"credential_pool": {"zai": [{"id": "zai-1", "access_token": ZAI_TOKEN}]}}
        _write_home(tmp_path, auth_doc=auth, env_lines=[f"LITELLM_ADMIN_KEY={LITELLM_ADMIN_KEY}"])
        core.save_wallet_state({"zai-1": "c-zai-wallet"}, {"zai-1": 3}, 3)

        world = FakeWorld(litellm_rows=[])
        world.channel_ids.add("c-zai-wallet")
        world.channel_names["c-zai-wallet"] = "z.ai 3"
        world.zai_usage = {
            ZAI_TOKEN: (200, {
                "code": 0,
                "data": {
                    "limits": [
                        {
                            "type": "TOKENS_LIMIT",
                            "unit": 5,
                            "number": 7,
                            "usage": 1000000,
                            "currentValue": 200000,
                            "remaining": 800000,
                            "percentage": 20,
                            "nextResetTime": (time.time() + 6 * DAY) * 1000,
                        }
                    ]
                },
            })
        }
        config = _config(
            {"guild_id": "guild", "category_id": "cat", "litellm": {"api": "https://litellm.internal", "key_env": "LITELLM_ADMIN_KEY"}}
        )
        run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        zai_creates = [c for c in world.creates if c["name"].startswith("z.ai")]
        assert zai_creates == [], world.creates
        renamed = dict(world.renames)
        assert renamed.get("c-zai-wallet", "").startswith("z.ai")


# ---------------------------------------------------------------------------
# Identity probes and merging
# ---------------------------------------------------------------------------


class TestAnthropicIdentity:
    @pytest.mark.parametrize("original_label", ["Claude 2", "Claude"])
    def test_verified_email_survives_expired_profile_and_token_rotation(
        self, monkeypatch, tmp_path, bridge, original_label
    ):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        work = {"id": "claude-1", "access_token": ANTHROPIC_TOKEN_ONE, "label": "operator"}
        rows = [work]
        if original_label == "Claude 2":
            rows.append({"id": "claude-2", "access_token": ANTHROPIC_TOKEN_TWO})
        auth = {"credential_pool": {"anthropic": rows}}
        world = FakeWorld()
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-first", ANTHROPIC_TOKEN_TWO: "uuid-other"}
        usage = (200, {
            "five_hour": {"utilization_precise": 25.0, "resets_at": _iso(3600)},
            "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
        })
        world.anthropic_usage = {row["access_token"]: usage for row in rows}
        section = _write_home(tmp_path, auth_doc=auth, env_lines=[], litellm=False)
        run_tick(_config(section), force=True, http_fn=world)
        before = core.load_state()
        key = next(k for k in before["modelaccount_channels"] if before["readings"][k]["label"] == original_label)
        cid = before["modelaccount_channels"][key]
        assert world.channel_names[cid].startswith(f"{original_label}: 75% {BULLET} ")
        assert "redacted@example.com" not in json.dumps(before)

        # The rotated token still reads usage, but its profile endpoint returns 401.
        work["access_token"] = ANTHROPIC_TOKEN_THREE
        world.anthropic_usage[ANTHROPIC_TOKEN_THREE] = usage
        world.creates.clear()
        for mapping, label in [({key: "team@example.org"}, "Claude team@example.org"), ({}, original_label)]:
            section = _write_home(
                tmp_path, auth_doc=auth, env_lines=[], litellm=False,
                section_extra={"verified_claude_emails": mapping},
            )
            run_tick(_config(section), force=True, http_fn=world)
            after = core.load_state()
            assert ANTHROPIC_TOKEN_THREE in world.probes
            assert world.channel_names[cid].startswith(f"{label}: 75% {BULLET} ")
            assert after["readings"][key]["label"] == label
            for field in ("modelaccount_channels", "modelaccount_ordinals", "modelaccount_identities"):
                assert after[field] == before[field]
            assert not world.creates and not world.deletes
            assert not _state_file_secrets(tmp_path)

    def test_same_account_uuid_merges_native_and_litellm(
        self, monkeypatch, tmp_path, bridge
    ):
        """The native OAuth token and the LiteLLM-held sk-ant-oat are the
        same Claude account: one row, both credentials discovered."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path, second_claude=False, kimi_native=False)
        litellm_token = "sk-ant-oat01-LITELLMHELD"
        world = FakeWorld(litellm_rows=[{
            "model_name": "hermes",
            "litellm_params": {
                "model": "anthropic/claude-opus-4-5",
                "api_base": "https://api.anthropic.com",
                "api_key": litellm_token,
            },
        }])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
            litellm_token: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {
            ANTHROPIC_TOKEN_ONE: "uuid-shared",
            litellm_token: "uuid-shared",
        }

        config = _config(section)
        run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        claude_creates = [c for c in world.creates if c["name"].startswith("Claude")]
        assert len(claude_creates) == 1, world.creates
        # Both fingerprints were probed for identity (pre-merge), exactly once.
        assert sorted(world.probes) == sorted([ANTHROPIC_TOKEN_ONE, litellm_token])

        # Second tick: identities persisted, no re-probe.
        world.probes.clear()
        run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0 + 60, http_fn=world)
        assert world.probes == []


# ---------------------------------------------------------------------------
# Hide list
# ---------------------------------------------------------------------------


class TestEnabledProvidersHideList:
    def test_hidden_provider_gets_no_row(self, monkeypatch, tmp_path, bridge):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path)
        world = FakeWorld(litellm_rows=[_litellm_kimi_row()])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
            ANTHROPIC_TOKEN_TWO: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {
            ANTHROPIC_TOKEN_ONE: "uuid-one",
            ANTHROPIC_TOKEN_TWO: "uuid-two",
        }
        world.kimi_usage = {KIMI_LIVE_KEY: (200, (92, 3600))}

        section["enabled_providers"] = {"anthropic": False}
        import yaml
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump({"quota_channels": section}), encoding="utf-8"
        )
        config = _config(section)
        run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        created = [c["name"] for c in world.creates]
        assert not any(n.startswith("Claude") for n in created), created
        assert any(n.startswith("Kimi") for n in created), created


# ---------------------------------------------------------------------------
# Legacy fallback
# ---------------------------------------------------------------------------


class TestLegacyFallback:
    def test_bridge_unavailable_keeps_legacy_rows(self, monkeypatch, tmp_path):
        """No Go toolchain → the legacy 4-provider path runs unchanged."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setattr(modelaccounts, "_go_binary", lambda: None)
        section = _write_home(
            tmp_path,
            auth_doc={},
            env_lines=[],
            litellm=False,
        )
        config = _config(
            section,
            channel_ids={"kimi": "c-kimi"},
            enabled_providers=["kimi"],
        )
        monkeypatch.setattr(
            core, "QUOTA_METRICS", {"kimi": lambda http_fn=None, now_fn=None: (60, DAY)}
        )
        monkeypatch.setattr(core, "TOKEN_FETCHERS", {})
        world = FakeWorld(litellm_rows=[])
        world.channel_ids.add("c-kimi")
        world.channel_names["c-kimi"] = "Kimi"

        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)
        assert result["success"] is True
        renamed = dict(world.renames)
        assert renamed.get("c-kimi", "").startswith("Kimi: 60%")


# ---------------------------------------------------------------------------
# Anthropic usage parsing
# ---------------------------------------------------------------------------


class TestAnthropicUsageParsing:
    def test_weekly_window_is_the_score(self):
        text = json.dumps({
            "five_hour": {"utilization_precise": 10.0, "resets_at": _iso(3600)},
            "seven_day": {"utilization_precise": 50.0, "resets_at": _iso(5 * DAY)},
        })
        remaining, reset_secs = core.parse_anthropic_usage(text)
        assert remaining == 50
        assert 4 * DAY < reset_secs < 6 * DAY

    def test_five_hour_binding_constraint_wins_the_display(self):
        text = json.dumps({
            "five_hour": {"utilization_precise": 95.0, "resets_at": _iso(1800)},
            "seven_day": {"utilization_precise": 10.0, "resets_at": _iso(5 * DAY)},
        })
        remaining, reset_secs = core.parse_anthropic_usage(text)
        assert remaining == 5
        assert reset_secs < 3600

    @pytest.mark.parametrize(
        ("five_hour", "weekly", "remaining", "weekly_wins"),
        [
            (0.5, 26.0, 74, True),  # below 1.0: half a percent, not half the window
            (1.0, 26.0, 74, True),  # at 1.0: one percent, not an exhausted window
            (1.9, 26.0, 74, True),
            (1.9, 0.3, 98, False),  # sub-1% weekly must not outrank the 5h window
            (26.0, 1.0, 74, False),
        ],
    )
    def test_utilization_is_percent_on_both_sides_of_one(
        self, five_hour, weekly, remaining, weekly_wins
    ):
        text = json.dumps({
            "five_hour": {"utilization_precise": five_hour, "resets_at": _iso(3600)},
            "seven_day": {"utilization_precise": weekly, "resets_at": _iso(5 * DAY)},
        })
        pct, reset_secs = core.parse_anthropic_usage(text)
        assert (pct, reset_secs > DAY) == (remaining, weekly_wins)

    def test_malformed_payload_raises(self):
        with pytest.raises(core.QuotaChannelsError):
            core.parse_anthropic_usage("{not json")


# ---------------------------------------------------------------------------
# Immutability boundary
# ---------------------------------------------------------------------------


class TestNeverDeletes:
    def test_unlinked_account_row_stays(self, monkeypatch, tmp_path, bridge):
        """Account present on tick 1, gone on tick 2: the row is untouched
        (no DELETE, no recreate)."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path, second_claude=False, kimi_native=False)
        world = FakeWorld(litellm_rows=[])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}

        config = _config(section)
        run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)
        assert len(world.creates) == 1

        # Unlink: auth.json loses the pool entry.
        (tmp_path / "auth.json").write_text(json.dumps({"credential_pool": {}}), encoding="utf-8")
        run_tick(config, force=True, now_fn=lambda: 1_700_000_100.0, http_fn=world)
        assert world.deletes == []


# ---------------------------------------------------------------------------
# Masked LiteLLM secrets: quota through the read-only proxy endpoint
# ---------------------------------------------------------------------------


class TestMaskedRouteQuota:
    def test_masked_kimi_route_reads_via_proxy_endpoint(
        self, monkeypatch, tmp_path, bridge
    ):
        """Masked /model/info: the Kimi deployment has NO api_key, so the
        bridge emits a litellm_route credential and the adapter reads quota
        from the proxy's /quota/routes/<id> endpoint with the admin key —
        the upstream key never touches Hermes."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path, second_claude=False, kimi_native=True)
        world = FakeWorld(litellm_rows=[_litellm_kimi_masked_row()])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}
        # Native KIMI_API_KEY is dead; the route's upstream key lives only
        # inside the proxy. world.kimi_usage stays empty (all direct reads 401).
        world.route_quota = {
            "kimi-deploy-1": (200, {"remaining": 92, "reset_seconds": 3600}),
        }

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        assert result["success"] is True
        # The proxy endpoint was hit exactly once, with the admin credential.
        assert world.route_quota_calls == [
            ("kimi-deploy-1", f"Bearer {LITELLM_ADMIN_KEY}")
        ]
        # One Kimi row at the proxy-reported 92% (final name from the
        # rename; the create placeholder is the same channel); the dead
        # native key got none.
        renamed_names = [name for _, name in world.renames]
        kimi_names = [n for n in renamed_names if n.startswith("Kimi")]
        assert len(kimi_names) == 1, renamed_names
        assert "92%" in kimi_names[0]
        assert world.deletes == []
        assert _state_file_secrets(tmp_path) == []

    def test_proxy_quota_failure_keeps_tick_safe(
        self, monkeypatch, tmp_path, bridge
    ):
        """A failing proxy quota read creates no phantom Kimi row, never
        deletes, and leaves native accounts rendering."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path, second_claude=False, kimi_native=True)
        world = FakeWorld(litellm_rows=[_litellm_kimi_masked_row()])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}
        world.route_quota = {
            "kimi-deploy-1": (502, {"error": "upstream quota read returned HTTP 500"}),
        }

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        assert result["success"] is True
        names = [c["name"] for c in world.creates] + [
            name for _, name in world.renames
        ]
        assert not [n for n in names if n.startswith("Kimi")], names
        assert any(n.startswith("Claude") for n in names), names
        assert world.deletes == []
        assert _state_file_secrets(tmp_path) == []


# ---------------------------------------------------------------------------
# Bridge env allowlist
# ---------------------------------------------------------------------------


class TestBridgeEnvAllowlist:
    def test_unrelated_env_vars_never_reach_the_bridge(self):
        """Only registry-declared provider vars cross the Go bridge; the
        LiteLLM admin key, Discord token and any other secret stay out."""
        env = {
            "KIMI_API_KEY": "k",
            "ANTHROPIC_API_KEY": "a",
            "LITELLM_ADMIN_KEY": LITELLM_ADMIN_KEY,
            "DISCORD_BOT_TOKEN": "discord-bot-token",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
        }
        inputs = modelaccounts._bridge_inputs(
            {}, env, dict(env), {"model_info": {"data": []}}, {}, {}
        )
        assert inputs["env"] == {"KIMI_API_KEY": "k", "ANTHROPIC_API_KEY": "a"}
        assert inputs["env_files"] == {"KIMI_API_KEY": "k", "ANTHROPIC_API_KEY": "a"}
        assert LITELLM_ADMIN_KEY not in json.dumps(inputs)
        assert "aws-secret" not in json.dumps(inputs)


# ---------------------------------------------------------------------------
# Full-house tick (TASK acceptance: every linked account, one row each)
# ---------------------------------------------------------------------------


class TestFullHouseTick:
    def test_every_linked_account_gets_exactly_one_row(
        self, monkeypatch, tmp_path, bridge
    ):
        """2 native Claude + 1 working Kimi reachable ONLY through LiteLLM
        (native KIMI_API_KEY answers 401) + 1 native z.ai + Codex + Grok
        store slots — one voice row per distinct account, no duplicate Kimi,
        no secrets on disk."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        now = 1_700_000_000.0
        auth = {
            "credential_pool": {
                "anthropic": [{"id": "claude-1", "access_token": ANTHROPIC_TOKEN_ONE}],
                "zai": [{"id": "zai-1", "access_token": ZAI_TOKEN}],
            },
            "providers": {
                "openai-codex": {"tokens": {"access_token": CODEX_TOKEN}},
                "xai-oauth": {"tokens": {"access_token": GROK_TOKEN}},
            },
        }
        env = [
            f"ANTHROPIC_API_KEY={ANTHROPIC_TOKEN_TWO}",
            f"KIMI_API_KEY={KIMI_DEAD_KEY}",
            f"LITELLM_ADMIN_KEY={LITELLM_ADMIN_KEY}",
        ]
        section = _write_home(tmp_path, auth_doc=auth, env_lines=env)
        world = FakeWorld(litellm_rows=[_litellm_kimi_masked_row()])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(5 * 3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(7 * DAY)},
            }),
            ANTHROPIC_TOKEN_TWO: (200, {
                "five_hour": {"utilization_precise": 50.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 25.0, "resets_at": _iso(6 * DAY)},
            }),
        }
        world.anthropic_profiles = {
            ANTHROPIC_TOKEN_ONE: "uuid-claude-one",
            ANTHROPIC_TOKEN_TWO: "uuid-claude-two",
        }
        # Kimi: masked LiteLLM deployment → quota via the proxy endpoint.
        # The native KIMI_API_KEY is dead (world.kimi_usage empty → 401).
        world.route_quota = {
            "kimi-deploy-1": (200, {"remaining": 92, "reset_seconds": 3600}),
        }
        world.zai_usage = {
            ZAI_TOKEN: (200, {
                "code": 0,
                "data": {
                    "limits": [
                        {
                            "type": "TOKENS_LIMIT",
                            "unit": 5,
                            "number": 7,
                            "usage": 1000000,
                            "currentValue": 200000,
                            "remaining": 800000,
                            "percentage": 20,
                            "nextResetTime": (now + 6 * DAY) * 1000,
                        }
                    ]
                },
            })
        }
        world.grok_usage = (20.0, int(now) + 3 * DAY)

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: now, http_fn=world)

        assert result["success"] is True
        final_names = sorted(world.channel_names.values())
        assert len(final_names) == 6, final_names
        assert len([n for n in final_names if n.startswith("Claude")]) == 2, final_names
        kimi = [n for n in final_names if n.startswith("Kimi")]
        assert len(kimi) == 1 and "92%" in kimi[0], final_names
        assert len([n for n in final_names if n.startswith("z.ai")]) == 1, final_names
        assert len([n for n in final_names if n.startswith("Codex")]) == 1, final_names
        assert len([n for n in final_names if n.startswith("Grok")]) == 1, final_names
        # The masked route's quota came through the proxy with the admin
        # credential — no upstream Kimi key ever touched Hermes.
        assert world.route_quota_calls == [
            ("kimi-deploy-1", f"Bearer {LITELLM_ADMIN_KEY}")
        ]
        assert world.deletes == []
        assert _state_file_secrets(tmp_path) == []


# ---------------------------------------------------------------------------
# Window length next to the countdown
# ---------------------------------------------------------------------------


def _kimi_usage(reset_time):
    """Kimi's reply when its displayed ``usage`` and its separate 300-minute
    limit happen to reset together."""
    return {
        "usage": {"limit": "100", "used": "8", "resetTime": reset_time},
        "limits": [{
            "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
            "detail": {"limit": "100", "used": "1", "resetTime": reset_time},
        }],
    }


class TestWindowLengthRows:
    def _names(self, monkeypatch, tmp_path, *, stated):
        """Final row names of one tick over every provider, whose responses
        either state their window length or, as Kimi always does, leave it out."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        now = time.time()
        section = _write_home(
            tmp_path,
            auth_doc={
                "credential_pool": {
                    "anthropic": [{"id": "claude-1", "access_token": ANTHROPIC_TOKEN_ONE}],
                    "zai": [{"id": "zai-1", "access_token": ZAI_TOKEN}],
                },
                "providers": {
                    "openai-codex": {"tokens": {"access_token": CODEX_TOKEN}},
                    "xai-oauth": {"tokens": {"access_token": GROK_TOKEN}},
                },
            },
            env_lines=[f"ANTHROPIC_API_KEY={ANTHROPIC_TOKEN_TWO}", f"KIMI_API_KEY={KIMI_LIVE_KEY}"],
            litellm=False,
        )
        world = FakeWorld()
        # Both Claude rows count down 2h, one on each window.
        two_hours, four_days = _iso(2 * 3600 - 60), _iso(4 * DAY - 60)
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization": 0.5, "resets_at": four_days},
                "seven_day": {"utilization": 39.0, "resets_at": two_hours},
            }),
            ANTHROPIC_TOKEN_TWO: (200, {
                "five_hour": {"utilization": 39.0, "resets_at": two_hours},
                "seven_day": {"utilization": 10.0, "resets_at": four_days},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one", ANTHROPIC_TOKEN_TWO: "uuid-two"}
        codex = {"used_percent": 2, "reset_after_seconds": 7 * DAY}
        zai = {"unit": 5, "number": 1, "percentage": 20, "nextResetTime": (now + 4 * DAY - 60) * 1000}
        world.grok_usage = (20.0, int(now) + 3 * DAY)
        if stated:
            codex["limit_window_seconds"] = 7 * DAY
            zai["unit"] = 6
            world.grok_usage += (int(now) - 4 * DAY,)
        world.codex_usage = {"rate_limit": {"primary_window": codex, "secondary_window": None}}
        world.zai_usage = {ZAI_TOKEN: (200, {"data": {"limits": [zai]}})}
        world.kimi_usage = {KIMI_LIVE_KEY: (200, _kimi_usage(four_days))}
        run_tick(_config(section), force=True, now_fn=lambda: now, http_fn=world)
        return sorted(world.channel_names.values())

    def test_rows_show_the_stated_window_length(self, monkeypatch, tmp_path, bridge):
        assert self._names(monkeypatch, tmp_path, stated=True) == [
            f"Claude 1: 61% {BULLET} 2h/5h",
            f"Claude 2: 61% {BULLET} 2h/7d",
            f"Codex: 98% {BULLET} 7d/7d",
            f"Grok: 80% {BULLET} 3d/7d",
            f"Kimi: 92% {BULLET} 4d left",
            f"z.ai: 80% {BULLET} 4d/7d",
        ]

    def test_unstated_lengths_keep_the_plain_countdown(self, monkeypatch, tmp_path, bridge):
        assert self._names(monkeypatch, tmp_path, stated=False)[2:] == [
            f"Codex: 98% {BULLET} 7d left",
            f"Grok: 80% {BULLET} 3d left",
            f"Kimi: 92% {BULLET} 4d left",
            f"z.ai: 80% {BULLET} 4d left",
        ]

    def test_label_failure_keeps_the_plain_countdown(self, monkeypatch, tmp_path, go_binary):
        """Discovery works but the label mode does not: rows still render."""
        wrapper = tmp_path / "bridge.sh"
        wrapper.write_text(f'#!/bin/sh\n[ "$1" = -quota-label ] && exit 2\nexec "{go_binary}" "$@"\n')
        wrapper.chmod(0o755)
        monkeypatch.setattr(modelaccounts, "_go_binary", lambda: str(wrapper))
        names = self._names(monkeypatch, tmp_path, stated=True)
        assert len(names) == 6 and all(name.endswith(" left") for name in names), names

    def test_long_label_stays_within_the_discord_limit(self, go_binary):
        reset = core.WindowedReset(4 * DAY, "anthropic", "seven_day")
        name = modelaccounts._format_account_name("a" * 88, 61, reset, binary=go_binary)
        assert name == "a" * 88 + f": 61% {BULLET} 4d/7"


# ---------------------------------------------------------------------------
# Kimi: the reading is the tightest limit, on both paths
# ---------------------------------------------------------------------------

# Live reply while Kimi refused every request: the month is spent.
KIMI_SPENT_MONTH = json.loads("""
{"usage":{"limit":"100","remaining":"100","resetTime":"2027-01-02T05:31:14.278904Z"},"limits":[{"window":{"duration":300,"timeUnit":"TIME_UNIT_MINUTE"},"detail":{"limit":"100","remaining":"100","resetTime":"2026-12-27T16:31:14.278904Z"}}],"usages":{"limit_5h":{"used_ratio":0,"reset_time":"2026-12-27T16:31:14Z"},"limit_month_total":{"used_ratio":1,"reset_time":"2027-01-09T00:00:00Z"},"limit_month_code":{"used_ratio":0.8029,"reset_time":"2027-01-09T00:00:00Z"}}}
""")
BOTH_KIMI_PATHS = pytest.mark.parametrize("path", ["direct", "litellm"])


def _kimi_tick(monkeypatch, tmp_path, path, upstream, *, now_fn=time.time, reply=None):
    """One tick over a half-used Claude and a Kimi account whose ``upstream``
    reply is read directly or through the LiteLLM endpoint (or its ``reply``)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    world = FakeWorld(litellm_rows=[_litellm_kimi_masked_row()])
    world.anthropic_usage = {ANTHROPIC_TOKEN_ONE: (200, {"seven_day": {"utilization": 50, "resets_at": _iso(6 * DAY)}})}
    if path == "direct":
        world.kimi_usage = {KIMI_LIVE_KEY: (200, upstream)}
    elif reply is None:
        world.route_quota["kimi-deploy-1"] = litellm_quota_proxy.handle_quota_request(
            "GET", "/quota/routes/kimi-deploy-1",
            routes={"kimi-deploy-1": {"provider": "kimi", "api_key": "k", "api_base": ""}},
            allowed_tokens=["admin"], authorization="Bearer admin",
            http_get=lambda req, timeout: (200, json.dumps(upstream).encode()),
        )
    else:
        world.route_quota["kimi-deploy-1"] = (200, reply)
    section = _write_home(
        tmp_path,
        auth_doc={"credential_pool": {"anthropic": [{"id": "claude-1", "access_token": ANTHROPIC_TOKEN_ONE}]}},
        env_lines=[f"KIMI_API_KEY={KIMI_LIVE_KEY}" if path == "direct" else f"LITELLM_ADMIN_KEY={LITELLM_ADMIN_KEY}"],
        litellm=path == "litellm",
    )
    result = run_tick(_config(section), force=True, now_fn=now_fn, http_fn=world)
    wall = [world.channel_names[cid] for cid in sorted(world.positions, key=world.positions.get)]
    stored = [r for r in core.load_state()["readings"].values() if r["label"] == "Kimi"]
    return wall, stored, result["providers"]["Kimi"]


class TestKimiReading:
    @BOTH_KIMI_PATHS
    def test_spent_month_is_shown_stored_and_sorted_last(self, monkeypatch, tmp_path, bridge, path):
        now = datetime(2026, 12, 28, tzinfo=timezone.utc).timestamp()
        wall, stored, result = _kimi_tick(monkeypatch, tmp_path, path, KIMI_SPENT_MONTH, now_fn=lambda: now)
        assert wall[-1] == f"Kimi: 0% {BULLET} 12d left"
        month_resets = datetime(2027, 1, 9, tzinfo=timezone.utc).timestamp()
        [reading] = stored
        assert (reading["pct"], now + reading["reset_seconds"]) == (0, month_resets)
        assert (result["remaining"], now + result["reset_seconds"]) == (0, month_resets)

    @BOTH_KIMI_PATHS
    @pytest.mark.parametrize(
        ("used", "usages", "row"),
        [
            pytest.param(60, {"month": (0.996, 9), "code": (1, 3)}, "0% {} 3d left", id="nearly-spent-loses-to-spent"),
            pytest.param(60, {"week": (0.9, 3), "month": (0.5, 9)}, "10% {} 3d left", id="tighter-week"),
            pytest.param(95, {"month": (0.5, 9)}, "5% {} 6d left", id="tighter-usage"),
            pytest.param(60, {"month": (0.6, 9)}, "40% {} 9d left", id="tie-takes-the-later-reset"),
            pytest.param(
                60, {"bool": (True, 9), "nan": (float("nan"), 9), "null": None, "month": (0.7, 9)},
                "30% {} 9d left", id="malformed-entries",
            ),
            pytest.param(60, None, "40% {} 6d left", id="no-usages"),
        ],
    )
    def test_tightest_limit_is_the_row(self, monkeypatch, tmp_path, bridge, path, used, usages, row):
        upstream = {"usage": {"limit": "100", "used": str(used), "resetTime": _iso(6 * DAY - 60)}}
        if usages is not None:
            upstream["usages"] = {
                name: entry and {"used_ratio": entry[0], "reset_time": _iso(entry[1] * DAY - 60)}
                for name, entry in usages.items()
            }
        wall, _, _ = _kimi_tick(monkeypatch, tmp_path, path, upstream)
        assert f"Kimi: {row.format(BULLET)}" in wall

    @BOTH_KIMI_PATHS
    def test_limits_resetting_together_stay_two_limits(self, monkeypatch, tmp_path, bridge, path):
        """An equal reset time says nothing about the displayed limit's length."""
        wall, _, _ = _kimi_tick(monkeypatch, tmp_path, path, _kimi_usage(_iso(570)))
        assert f"Kimi: 92% {BULLET} 10m left" in wall

    @pytest.mark.parametrize(
        "extra", [{}, {"kimi_usage": _kimi_usage("r")}, {"kimi_usage": "x"}], ids=["plain", "stray", "malformed-stray"]
    )
    def test_old_proxy_reply_still_reads(self, monkeypatch, tmp_path, bridge, extra):
        """Hermes deploys before the proxy module, whose earlier versions
        answer with their own reading and may add ``kimi_usage``."""
        reply = {"remaining": 92, "reset_seconds": 570.0, "route_id": "kimi-deploy-1", **extra}
        wall, _, _ = _kimi_tick(monkeypatch, tmp_path, "litellm", None, reply=reply)
        assert f"Kimi: 92% {BULLET} 10m left" in wall

    @BOTH_KIMI_PATHS
    @pytest.mark.parametrize("fault", ["exit 2", "shift"], ids=["fails", "predates-the-mode"])
    def test_failed_helper_is_a_read_error(self, monkeypatch, tmp_path, go_binary, path, fault):
        """Discovery works but the Kimi mode does not: an error, never a guess.
        A helper without the mode ignores the flag and answers with accounts."""
        wrapper = tmp_path / "bridge.sh"
        wrapper.write_text(f'#!/bin/sh\n[ "$1" = -kimi-quota ] && {fault}\nexec "{go_binary}" "$@"\n')
        wrapper.chmod(0o755)
        monkeypatch.setattr(modelaccounts, "_go_binary", lambda: str(wrapper))
        wall, stored, result = _kimi_tick(monkeypatch, tmp_path, path, KIMI_SPENT_MONTH)
        assert result == {"error": "kimi: quota helper unavailable"}
        assert stored == [] and not any(name.startswith("Kimi") for name in wall)

    def test_missing_helper_is_a_read_error(self, monkeypatch, tmp_path):
        """Without Go the legacy tick runs, and its Kimi row stays as it was."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        monkeypatch.setattr(modelaccounts, "_go_binary", lambda: None)
        section = _write_home(tmp_path, auth_doc={}, env_lines=[f"KIMI_API_KEY={KIMI_LIVE_KEY}"], litellm=False)
        world = FakeWorld()
        world.kimi_usage = {KIMI_LIVE_KEY: (200, KIMI_SPENT_MONTH)}
        world.channel_ids.add("c-kimi")
        world.channel_names["c-kimi"] = f"Kimi: 40% {BULLET} 6d left"
        config = _config(section, channel_ids={"kimi": "c-kimi"}, enabled_providers=["kimi"])
        result = run_tick(config, force=True, http_fn=world)
        assert result["providers"]["Kimi"] == {"error": "kimi: quota helper unavailable"}
        assert world.channel_names["c-kimi"] == f"Kimi: 40% {BULLET} 6d left"
        assert "readings" not in core.load_state()


# ---------------------------------------------------------------------------
# LiteLLM admin credential: key_file + ambiguity detection
# ---------------------------------------------------------------------------

LITELLM_MASTER_KEY_VAR = "LITELLM_MASTER_KEY"
HEATER_PROXY_KEY = "sk-heater-other-proxy-key"


def _master_key_home(tmp_path, *, heater_value, litellm_value, key_file=None):
    """Live finding: two secrets/*.env files define the same var name with
    DIFFERENT values (a different server's proxy vs the right one)."""
    auth = {"credential_pool": {"anthropic": [{"id": "claude-1", "access_token": ANTHROPIC_TOKEN_ONE}]}}
    (tmp_path / "auth.json").write_text(json.dumps(auth), encoding="utf-8")
    (tmp_path / ".env").write_text("", encoding="utf-8")
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    (secrets / "discord.env").write_text(
        "DISCORD_BOT_TOKEN=discord-bot-token\n", encoding="utf-8"
    )
    (secrets / "heater-litellm.env").write_text(
        f"{LITELLM_MASTER_KEY_VAR}={heater_value}\n", encoding="utf-8"
    )
    (secrets / "litellm.env").write_text(
        f"{LITELLM_MASTER_KEY_VAR}={litellm_value}\n", encoding="utf-8"
    )
    litellm = {"api": "https://litellm.internal", "key_env": LITELLM_MASTER_KEY_VAR}
    if key_file is not None:
        litellm["key_file"] = key_file
    section = {"guild_id": "guild", "category_id": "cat", "litellm": litellm}
    import yaml

    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"quota_channels": section}), encoding="utf-8"
    )
    return section


class TestLiteLLMAdminKeyResolution:
    def test_ambiguous_master_key_degrades_source(
        self, monkeypatch, tmp_path, bridge
    ):
        """The same env var name holding DIFFERENT values across env files
        must never be resolved by sort order: the LiteLLM source degrades
        with an explicit ambiguity error and native accounts still render."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _master_key_home(
            tmp_path, heater_value=HEATER_PROXY_KEY, litellm_value=LITELLM_ADMIN_KEY
        )
        world = FakeWorld(litellm_rows=[_litellm_kimi_masked_row()])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        assert result["success"] is True
        litellm = result.get("litellm") or {}
        assert litellm.get("status") == "degraded", result
        error = litellm.get("error") or ""
        assert f"ambiguous {LITELLM_MASTER_KEY_VAR}" in error, error
        assert "secrets/heater-litellm.env" in error, error
        assert "secrets/litellm.env" in error, error
        # Never a secret in the error, and the ambiguity is resolved by
        # nobody silently — no /model/info call may have happened.
        assert HEATER_PROXY_KEY not in error
        assert LITELLM_ADMIN_KEY not in error
        assert world.route_quota_calls == []
        # The native Claude account still renders.
        created = [c["name"] for c in world.creates]
        assert any(n.startswith("Claude") for n in created), created

    def test_key_file_selects_the_right_secret(
        self, monkeypatch, tmp_path, bridge
    ):
        """quota_channels.litellm.key_file pins the exact env file read
        with key_env, bypassing the ambiguous merge order."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _master_key_home(
            tmp_path,
            heater_value=HEATER_PROXY_KEY,
            litellm_value=LITELLM_ADMIN_KEY,
            key_file="secrets/litellm.env",
        )
        world = FakeWorld(litellm_rows=[_litellm_kimi_masked_row()])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}
        world.route_quota = {
            "kimi-deploy-1": (200, {"remaining": 92, "reset_seconds": 3600}),
        }

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        assert result["success"] is True
        assert (result.get("litellm") or {}).get("status") == "ok", result
        # The admin credential came from the key_file, not the merged env.
        assert world.route_quota_calls == [
            ("kimi-deploy-1", f"Bearer {LITELLM_ADMIN_KEY}")
        ]
        renamed_names = [name for _, name in world.renames]
        kimi_names = [n for n in renamed_names if n.startswith("Kimi")]
        assert len(kimi_names) == 1 and "92%" in kimi_names[0], renamed_names
        assert _state_file_secrets(tmp_path) == []

    def test_same_value_in_two_files_is_not_ambiguous(
        self, monkeypatch, tmp_path, bridge
    ):
        """Identical duplicates across env files are not a conflict."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _master_key_home(
            tmp_path, heater_value=LITELLM_ADMIN_KEY, litellm_value=LITELLM_ADMIN_KEY
        )
        world = FakeWorld(litellm_rows=[])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        assert result["success"] is True
        assert (result.get("litellm") or {}).get("status") == "ok", result

    @pytest.mark.parametrize("key_file", ["../escape.env", "/etc/passwd", "secrets/../../escape.env"])
    def test_key_file_must_stay_inside_hermes_home(
        self, monkeypatch, tmp_path, bridge, key_file
    ):
        """key_file is relative to HERMES_HOME; escapes degrade the source
        and the outside file is never read."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        outside = tmp_path.parent / "escape.env"
        outside.write_text(f"{LITELLM_MASTER_KEY_VAR}={LITELLM_ADMIN_KEY}\n", encoding="utf-8")
        section = _master_key_home(
            tmp_path,
            heater_value=HEATER_PROXY_KEY,
            litellm_value=HEATER_PROXY_KEY,
            key_file=key_file,
        )
        world = FakeWorld(litellm_rows=[])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        assert result["success"] is True
        litellm = result.get("litellm") or {}
        assert litellm.get("status") == "degraded", result
        assert "key_file" in (litellm.get("error") or "")
        # The outside file's secret never drove a request.
        assert world.route_quota_calls == []

    def test_key_file_missing_key_env_degrades(
        self, monkeypatch, tmp_path, bridge
    ):
        """key_file exists but does not define key_env: explicit degraded
        error, never a silent fallthrough to the ambiguous merge."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _master_key_home(
            tmp_path,
            heater_value=HEATER_PROXY_KEY,
            litellm_value=LITELLM_ADMIN_KEY,
            key_file="secrets/discord.env",
        )
        world = FakeWorld(litellm_rows=[])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        assert result["success"] is True
        litellm = result.get("litellm") or {}
        assert litellm.get("status") == "degraded", result
        assert "key_file" in (litellm.get("error") or "")


# ---------------------------------------------------------------------------
# Discovery state survives legacy ticks
# ---------------------------------------------------------------------------


class TestDiscoveryStateCarryForward:
    def test_legacy_save_state_preserves_discovery_bindings(self, monkeypatch, tmp_path):
        """A legacy-path save_state (bridge unavailable for a tick) must not
        drop the discovery-owned modelaccount_* keys — losing the channel
        bindings would recreate duplicate rows on the next discovery tick."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        modelaccounts.save_modelaccount_state(
            {"kimi:abc": "chan-1"}, {"kimi:abc": 1}, {"kimi": 1}, {}
        )
        core.save_state({"kimi": {"pct": 60, "reset_seconds": 100.0, "label": "Kimi"}}, now_fn=lambda: 1_700_000_000.0)
        state = core.load_state()
        assert state.get("modelaccount_channels") == {"kimi:abc": "chan-1"}
        assert state.get("modelaccount_ordinals") == {"kimi:abc": 1}
        assert state.get("modelaccount_ordinal_high_water") == {"kimi": 1}
        assert state.get("modelaccount_identities") == {}


def _litellm_anthropic_phantom_row(model="anthropic/claude-opus-4-8", route_id="file-route-1"):
    """Production file-config direct Anthropic route: NO api_base, NO
    api_key, no extra_headers, model_info.db_model False — a model alias,
    never an account (the live phantom 4th Claude row)."""
    return {
        "model_name": model,
        "model_info": {"id": route_id, "db_model": False},
        "litellm_params": {"model": model},
    }


class TestPhantomRouteRows:
    def test_masked_anthropic_rows_never_add_a_phantom_claude(
        self, monkeypatch, tmp_path, bridge
    ):
        """Native discovery owns 2 Claude accounts; masked LiteLLM anthropic
        rows — one with no api_base at all, one with the upstream base but
        no credential — must degrade to warnings, never rows."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path, kimi_native=False)
        world = FakeWorld(litellm_rows=[
            _litellm_anthropic_phantom_row(),
            _litellm_anthropic_phantom_row("anthropic/claude-sonnet-4-8", "file-route-2"),
            {
                "model_name": "claude-via-litellm",
                "model_info": {"id": "deploy-claude"},
                "litellm_params": {
                    "model": "anthropic/claude-opus-4-5",
                    "api_base": "https://api.anthropic.com",
                },
            },
        ])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(5 * 3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(7 * DAY)},
            }),
            ANTHROPIC_TOKEN_TWO: (200, {
                "five_hour": {"utilization_precise": 50.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 25.0, "resets_at": _iso(6 * DAY)},
            }),
        }
        world.anthropic_profiles = {
            ANTHROPIC_TOKEN_ONE: "uuid-claude-one",
            ANTHROPIC_TOKEN_TWO: "uuid-claude-two",
        }

        config = _config(section)
        result = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)

        assert result["success"] is True
        created = [c["name"] for c in world.creates]
        claude_rows = [n for n in created if n.startswith("Claude")]
        assert len(claude_rows) == 2, created
        # Only the two native Claude rows render — the masked rows degraded
        # to warnings (asserted at the Go layer), never to channels.
        assert len(created) == 2, created
        assert world.deletes == []
        assert _state_file_secrets(tmp_path) == []


class TestAuthDeadSupersede:
    def test_dead_native_row_stops_rendering_once_litellm_route_works(
        self, monkeypatch, tmp_path, bridge
    ):
        """Tick 1: native Kimi key works, its row binds a channel. Tick 2:
        the native key answers 401 while the masked LiteLLM Kimi deployment
        reads 200 via the proxy — the native row keeps its channel binding
        and last name in state but stops rendering; the working LiteLLM row
        supplies the reading. No channel is ever deleted."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path, second_claude=False, kimi_native=True)
        world = FakeWorld(litellm_rows=[_litellm_kimi_masked_row()])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}
        world.kimi_usage = {KIMI_DEAD_KEY: (200, (50, 3600))}

        config = _config(section)
        first = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)
        assert first["success"] is True
        kimi_channels = [
            cid for cid, name in world.channel_names.items() if name.startswith("Kimi")
        ]
        assert len(kimi_channels) == 1, world.channel_names
        native_channel = kimi_channels[0]
        native_name_tick1 = world.channel_names[native_channel]
        assert "50%" in native_name_tick1

        # Tick 2: native key dies (401); the LiteLLM route reads 92%.
        world.kimi_usage = {}
        world.route_quota = {
            "kimi-deploy-1": (200, {"remaining": 92, "reset_seconds": 3600}),
        }
        second = run_tick(
            config, force=True, now_fn=lambda: 1_700_000_000.0 + 60, http_fn=world
        )
        assert second["success"] is True

        # The native row's channel was neither deleted nor renamed — it is
        # frozen at its last good name while the route row takes over.
        assert world.deletes == []
        assert world.channel_names[native_channel] == native_name_tick1
        kimi_names = [n for n in world.channel_names.values() if n.startswith("Kimi")]
        assert len(kimi_names) == 2, world.channel_names
        assert any("92%" in n for n in kimi_names), kimi_names

        # State: binding + liveness persisted; the native credential is
        # recorded auth_dead, the route row ok. No secret touches disk.
        state = json.loads(
            (tmp_path / "quota_channels_state.json").read_text(encoding="utf-8")
        )
        native_key = "kimi:" + hashlib.sha256(
            ("envsecret:" + _fp(KIMI_DEAD_KEY)).encode()
        ).hexdigest()[:16]
        assert state["modelaccount_channels"].get(native_key) == native_channel
        assert state["modelaccount_status"].get(native_key) == "auth_dead"
        assert _state_file_secrets(tmp_path) == []

    def test_dead_native_row_stays_when_litellm_route_also_fails(
        self, monkeypatch, tmp_path, bridge
    ):
        """Nothing is hidden while nothing works: the auth-dead native row
        is NOT superseded when the LiteLLM route read fails too."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        section = _claude_home(tmp_path, second_claude=False, kimi_native=True)
        world = FakeWorld(litellm_rows=[_litellm_kimi_masked_row()])
        world.anthropic_usage = {
            ANTHROPIC_TOKEN_ONE: (200, {
                "five_hour": {"utilization_precise": 0.0, "resets_at": _iso(3600)},
                "seven_day": {"utilization_precise": 0.0, "resets_at": _iso(5 * DAY)},
            }),
        }
        world.anthropic_profiles = {ANTHROPIC_TOKEN_ONE: "uuid-one"}
        world.kimi_usage = {KIMI_DEAD_KEY: (200, (50, 3600))}

        config = _config(section)
        first = run_tick(config, force=True, now_fn=lambda: 1_700_000_000.0, http_fn=world)
        assert first["success"] is True
        native_channel = [
            cid for cid, name in world.channel_names.items() if name.startswith("Kimi")
        ][0]

        world.kimi_usage = {}
        world.route_quota = {
            "kimi-deploy-1": (502, {"error": "upstream quota read returned HTTP 500"}),
        }
        second = run_tick(
            config, force=True, now_fn=lambda: 1_700_000_000.0 + 60, http_fn=world
        )
        assert second["success"] is True
        assert world.deletes == []
        # No working alternative → no new route row, native row untouched.
        kimi_names = [n for n in world.channel_names.values() if n.startswith("Kimi")]
        assert len(kimi_names) == 1, world.channel_names
        assert "92%" not in " ".join(kimi_names)


# ---------------------------------------------------------------------------
# Row order: every row by its own score, whichever provider it belongs to
# ---------------------------------------------------------------------------


class TestRowOrdering:
    """Live symptom: one provider's rows were kept together, so a Claude at
    34% resetting in 45 hours sat below one at 40% resetting in 4 days."""

    LABELS = ("Claude 1", "Claude 2", "Claude 3", "Codex", "Grok", "Kimi")

    def _order_home(self, tmp_path):
        """3 native Claude links + Codex/Grok store slots, a dead native
        Kimi env key (a masked LiteLLM deployment covers the provider, so
        the native row is superseded with no channel) and a hidden z.ai
        pool entry (no row at all)."""
        auth = {
            "credential_pool": {
                "anthropic": [
                    {"id": "claude-1", "access_token": ANTHROPIC_TOKEN_ONE},
                    {"id": "claude-2", "access_token": ANTHROPIC_TOKEN_TWO},
                    {"id": "claude-3", "access_token": ANTHROPIC_TOKEN_THREE},
                ],
                "zai": [{"id": "zai-1", "access_token": ZAI_TOKEN}],
            },
            "providers": {
                "openai-codex": {"tokens": {"access_token": CODEX_TOKEN}},
                "xai-oauth": {"tokens": {"access_token": GROK_TOKEN}},
            },
        }
        env = [
            f"KIMI_API_KEY={KIMI_DEAD_KEY}",
            f"LITELLM_ADMIN_KEY={LITELLM_ADMIN_KEY}",
        ]
        return _write_home(
            tmp_path,
            auth_doc=auth,
            env_lines=env,
            section_extra={"enabled_providers": {"zai": False}},
        )

    def _order_world(self, now):
        """Quota outcomes with clear group separation: Grok 95% resetting
        in 2h > Claude (50% of the binding 5h window) > Codex 50% in 24h
        > Kimi 30% in 48h — while one Claude sits at 1% (the low-quota
        sink)."""
        world = FakeWorld(litellm_rows=[_litellm_kimi_masked_row()])
        world.anthropic_usage = {
            token: (200, {
                "five_hour": {"utilization_precise": used, "resets_at": _iso(5 * 3600)},
                "seven_day": {"utilization_precise": 20.0, "resets_at": _iso(7 * DAY)},
            })
            for token, used in (
                (ANTHROPIC_TOKEN_ONE, 50.0),
                (ANTHROPIC_TOKEN_TWO, 99.0),
                (ANTHROPIC_TOKEN_THREE, 50.0),
            )
        }
        world.anthropic_profiles = {
            ANTHROPIC_TOKEN_ONE: "uuid-claude-one",
            ANTHROPIC_TOKEN_TWO: "uuid-claude-two",
            ANTHROPIC_TOKEN_THREE: "uuid-claude-three",
        }
        world.codex_usage = {"rate_limit": {"primary_window": {
            "used_percent": 50.0, "reset_after_seconds": DAY,
        }}}
        world.grok_usage = (5.0, int(now) + 2 * 3600)
        world.route_quota = {
            "kimi-deploy-1": (200, {"remaining": 30, "reset_seconds": 2 * DAY}),
        }
        return world

    def _run_tick(self, config, state, world, now):
        result = modelaccounts.run_accounts_quota(
            config,
            state,
            headers={"Authorization": "Bot discord-bot-token"},
            http_fn=world,
            now_fn=lambda: now,
        )
        assert result is not None
        return result

    def _saved_state(self, tmp_path):
        return json.loads(
            (tmp_path / "quota_channels_state.json").read_text(encoding="utf-8")
        )

    def _shown(self, world):
        """Rows ("Codex: 99%") as Discord shows them: by position, then id."""
        cids = sorted(world.positions, key=lambda cid: (world.positions[cid], int(cid)))
        return [world.channel_names[cid].split(f" {BULLET}")[0] for cid in cids]

    def test_live_wall_is_sorted_row_by_row(self, monkeypatch, tmp_path, bridge):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        now = time.time()
        world = FakeWorld()
        world.codex_usage = {"rate_limit": {"primary_window": {"used_percent": 1.0, "reset_after_seconds": 7 * DAY}}}
        world.kimi_usage = {KIMI_LIVE_KEY: (200, (0, 5 * DAY))}
        pool = []
        for token, used, hours in (
            (ANTHROPIC_TOKEN_ONE, 60, 76), (ANTHROPIC_TOKEN_TWO, 66, 70), (ANTHROPIC_TOKEN_THREE, 66, 45),
        ):
            world.anthropic_usage[token] = (200, {"seven_day": {"utilization": used, "resets_at": _iso(hours * 3600)}})
            pool.append({"id": f"claude-{len(pool) + 1}", "access_token": token})
        # Link in order so the ordinals and channel IDs reflect the live wall.
        for linked in (1, 2, 3):
            auth = {
                "credential_pool": {"anthropic": pool[:linked]},
                "providers": {"openai-codex": {"tokens": {"access_token": CODEX_TOKEN}}},
            }
            config = _config(_write_home(tmp_path, auth_doc=auth, env_lines=[f"KIMI_API_KEY={KIMI_LIVE_KEY}"], litellm=False))
            self._run_tick(config, core.load_state(), world, now)

        before = ["Claude 1: 40%", "Claude 2: 34%", "Codex: 99%", "Claude 3: 34%", "Kimi: 0%"]
        cid_of = {name.split(f" {BULLET}")[0]: cid for cid, name in world.channel_names.items()}
        world.positions = dict(zip((cid_of[row] for row in before), (0, 0, 1, 1, 2)))
        assert self._shown(world) == before
        world.reorders.clear()

        assert self._run_tick(config, core.load_state(), world, now)["sorted"] is True
        assert self._shown(world) == ["Claude 3: 34%", "Codex: 99%", "Claude 1: 40%", "Claude 2: 34%", "Kimi: 0%"]
        assert self._run_tick(config, core.load_state(), world, now)["sorted"] is False
        assert len(world.reorders) == 1

    def test_equal_scores_keep_label_number_order(self, monkeypatch, tmp_path, bridge):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        now = time.time()
        config = _config(self._order_home(tmp_path))
        world = self._order_world(now)
        world.anthropic_usage = dict.fromkeys(world.anthropic_usage, world.anthropic_usage[ANTHROPIC_TOKEN_ONE])
        self._run_tick(config, {}, world, now)
        # Number them against the account-key order the bridge lists them in.
        state = core.load_state()
        ordinals = state["modelaccount_ordinals"]
        keys = sorted(key for key in ordinals if key.startswith("anthropic:"))
        ordinals.update(zip(keys, (3, 2, 1)))
        world.positions = dict.fromkeys(world.channel_ids, 0)
        self._run_tick(config, state, world, now)
        assert [row for row in self._shown(world) if "Claude" in row] == [f"Claude {n}: 50%" for n in (1, 2, 3)]

    def test_rows_follow_their_own_rank_across_providers(self, monkeypatch, tmp_path, bridge):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        now = time.time()
        section = self._order_home(tmp_path)
        world = self._order_world(now)
        config = _config(section)

        # Tick 0 discovers and binds every rendered row; the hidden z.ai
        # account and the superseded native Kimi account get no channel.
        self._run_tick(config, {}, world, now)
        created = [body["name"] for body in world.creates]
        assert len(created) == 6, created
        assert not any(name.startswith("z.ai") for name in created), created
        assert sorted(row.split(":")[0] for row in self._shown(world)) == sorted(self.LABELS)

        # Start from the grouped wall, two rows to every position.
        world.positions = {cid: slot // 2 for slot, cid in enumerate(sorted(world.channel_ids))}
        world.reorders.clear()

        state = self._saved_state(tmp_path)
        second = self._run_tick(config, state, world, now)

        # Exactly one reorder PATCH; it touches only these channels (never
        # other channels, never a category, never a create/delete).
        assert second["sorted"] is True
        assert len(world.reorders) == 1, world.reorders
        moves = world.reorders[0]
        assert all(move["id"] in world.channel_ids for move in moves), moves
        assert len(world.creates) == 6
        assert world.deletes == []

        # The 1% Claude is low quota: it goes last, away from its siblings.
        assert self._shown(world) == [
            "Grok: 95%", "Claude 2: 50%", "Claude 3: 50%", "Codex: 50%", "Kimi: 30%", "Claude 1: 1%",
        ]

        # Hidden/superseded rows without channels stay without channels.
        native_kimi_key = "kimi:" + hashlib.sha256(
            ("envsecret:" + _fp(KIMI_DEAD_KEY)).encode()
        ).hexdigest()[:16]
        state_after = self._saved_state(tmp_path)
        assert native_kimi_key not in state_after["modelaccount_channels"]
        assert len(state_after["modelaccount_channels"]) == 6

        # A tick over an already-ordered wall sends no PATCH at all.
        third = self._run_tick(config, state_after, world, now)
        assert third["sorted"] is False
        assert len(world.reorders) == 1, world.reorders
        assert _state_file_secrets(tmp_path) == []

    @pytest.mark.parametrize("status", [429, 500])
    def test_reorder_failure_warns_and_continues(
        self, monkeypatch, tmp_path, bridge, caplog, status
    ):
        """A rate-limited or failing reorder PATCH must not fail the tick:
        renames and state persistence still land, and the logged warning
        never carries the bot token."""
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        now = time.time()
        section = self._order_home(tmp_path)
        world = self._order_world(now)
        config = _config(section)
        self._run_tick(config, {}, world, now)
        state = self._saved_state(tmp_path)

        # Scramble the wall so the reorder PATCH fires, then fail it.
        world.positions = {
            cid: slot for slot, cid in enumerate(sorted(world.channel_ids, reverse=True))
        }
        world.reorders.clear()
        world.reorder_response = (
            status,
            b'{"retry_after": 0.1, "token": "discord-bot-token"}',
        )

        with caplog.at_level(logging.WARNING, logger=modelaccounts.__name__):
            result = self._run_tick(config, state, world, now)

        assert result["sorted"] is False
        assert result["providers"], result
        assert len(world.reorders) == 1
        messages = [
            record.getMessage()
            for record in caplog.records
            if record.levelno >= logging.WARNING
        ]
        assert any("reorder" in message for message in messages), messages
        assert all("discord-bot-token" not in message for message in messages), messages
        assert self._saved_state(tmp_path)["modelaccount_channels"]
        assert _state_file_secrets(tmp_path) == []
