"""Core home_server logic — Discord Home Server provisioning and wiring.



A user sets a HOME SERVER once (``/sethomeserver``) and this module provisions
and keeps in sync the whole structure:

* ``Notifications``   — text channels ``model-fallback``, ``gateway-restarts``,
  ``other`` (first: pinned to the top of the guild)
* ``Lounges``         — text channels ``inbox``, ``outbox``
* ``Providers``       — voice channels ``Codex``, ``Kimi``, ``z.ai``, ``Grok``
* ``Speeds``          — voice channels ``qBittorrent``, ``SABnzbd``, ``slskd``

Creation alone is worthless, so reconcile also *wires* what it provisions:
``hermes_starts`` targets the shared inbox, the lifecycle-notification
channel points at Notifications/``gateway-restarts``,
``gateway.restart_channel_rename`` points at that same channel so it shows
``agents-N`` while the gateway
is up and ``restarting-N-agents`` while it drains, and
the ``quota_channels`` / ``speed_channels`` config sections are pointed at
the created voice channels.

Reconcile is idempotent and conservative: channel IDs are always *discovered*
from the guild (matched on name + parent + type) or created, unknown or extra
channels are left alone, and nothing is ever deleted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from plugins.home_server import notice_record

logger = logging.getLogger(__name__)

HttpFn = Callable[[urllib.request.Request, float], Tuple[int, bytes]]
SleepFn = Callable[[float], None]
NowFn = Callable[[], float]

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_USER_AGENT = "DiscordBot (https://github.com/hermes-agent, 1.0)"

# Discord channel types (v10).
CHANNEL_TYPE_TEXT = 0
CHANNEL_TYPE_VOICE = 2
CHANNEL_TYPE_CATEGORY = 4
CHANNEL_TYPE_FORUM = 15

# Tag names the tasks forum channel must offer. Keep in sync with
# ForumTagNames in internal/hometasks/spec.go — the Go side resolves these
# names to ids from the channel_meta the reconcile records.
TASKS_FORUM_TAGS: Tuple[str, ...] = (
    "Reminder",
    "Waiting on someone",
    "Working",
    "Needs you",
    "Broken",
)
# Discord refuses a forum with more tags than this, the ones it has included.
_MAX_FORUM_TAGS = 20

STATE_DIRNAME = "home_server"
STATE_FILENAME = "state.json"

# Reconcile is debounced to at most once per hour when driven from the
# gateway-connect / cron entry point (``sync_if_due``). An explicit
# ``/sethomeserver`` bypasses the debounce, and so does a template change
# (the stored fingerprint no longer matching — see should_sync).
SYNC_DEBOUNCE_SECONDS = 3600

# Honour Discord's ``retry_after`` on 429, but never sleep unboundedly inside a
# slash command — cap a single backoff and give up after one retry.
MAX_RETRY_AFTER_SECONDS = 10.0

# Canonical template order — Notifications first. The order is load-bearing:
# reconcile numbers the enabled categories 0..N in this order (Notifications
# lands at the top of the guild) and the template fingerprint covers it, so
# reordering here re-syncs provisioned guilds automatically.
MODULE_KEYS = ("notifications", "chat", "memory", "quotas", "speeds")

# Env var holding the bot token in HERMES_HOME/secrets/discord.env. Exposed as
# a constant so tests (and any future caller) reference the same key instead of
# re-typing the literal.
DISCORD_TOKEN_ENV_KEY = "DISCORD_BOT_TOKEN"


class HomeServerError(Exception):
    """Raised instead of sys.exit, mirroring quota_channels.

    ``status`` carries the Discord HTTP status when the error came from a
    Discord response, so callers can distinguish a retryable/expected status
    (400 on an unsupported forum create) from auth and server failures.
    """

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status

# ---------------------------------------------------------------------------
# Canonical template
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChannelSpec:
    """One channel of the canonical template.

    ``key`` is the wiring slug used by the consumers we hand the channel to
    (quota provider key or speeds downloader key); it is only
    a lookup key, never a Discord ID.

    ``fallback_kinds`` lists acceptable older channel types, tried in order
    when Discord refuses the preferred kind with a 400 (forum channels on a
    guild without the feature). Matching accepts any listed kind — the kind
    is recorded at creation and reused ever after, never flipped back.
    ``forum_tags`` are the tag names a forum channel must offer; reconcile
    creates the channel with them and merges missing ones in place (user
    tags are never removed).
    """

    name: str
    kind: int
    key: str = ""
    # Extra name prefixes treated as the same channel (dynamic labels).
    alias_prefixes: Tuple[str, ...] = ()
    fallback_kinds: Tuple[int, ...] = ()
    forum_tags: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ModuleSpec:
    key: str
    category: str
    channels: Tuple[ChannelSpec, ...]
    embed_title: str
    embed_description: str
    # Former names of this module's category. A guild still carrying one is
    # migrated by renaming the category in place (see _reconcile_module);
    # empty for every module that never changed name, so matching for
    # unrelated categories is not weakened.
    legacy_categories: Tuple[str, ...] = ()
    # The subset of those former names a poller relabels dynamically
    # ("Models • 25/8 3:30pm"), so migration also accepts that label, in any
    # letter case. The others never carried a label and must match exactly.
    legacy_dynamic_categories: Tuple[str, ...] = ()
    # The quota tick orders these channels by score, so _apply_positions
    # leaves them where they are.
    score_ordered: bool = False


TEMPLATE: Dict[str, ModuleSpec] = {
    "notifications": ModuleSpec(
        key="notifications",
        category="Notifications",
        channels=(
            ChannelSpec("model-fallback", CHANNEL_TYPE_TEXT, "model-fallback"),
            ChannelSpec(
                "gateway-restarts",
                CHANNEL_TYPE_TEXT,
                "gateway-restarts",
                alias_prefixes=("agents-", "restarting-"),
            ),
            ChannelSpec("other", CHANNEL_TYPE_TEXT, "other"),
        ),
        embed_title="🔔 Notifications",
        embed_description=(
            "One-way pings from the machinery: that channel is named "
            "agents-N while the gateway is up and restarting-N-agents "
            "while it drains; model-fallback shows when the "
            "primary model was abandoned for a fallback, and other catches "
            "everything else worth flagging. Conversation belongs in Lounges — "
            "nothing here needs a reply."
        ),
    ),
    "chat": ModuleSpec(
        key="chat",
        category="Lounges",
        channels=(
            ChannelSpec("inbox", CHANNEL_TYPE_TEXT, "inbox"),
            ChannelSpec("outbox", CHANNEL_TYPE_TEXT, "outbox"),
            # Tracked tasks live here — one thread per task. Forum preferred
            # (state shows as tags); guilds without forums get a text
            # channel whose starter messages carry the state instead.
            ChannelSpec(
                "tasks",
                CHANNEL_TYPE_FORUM,
                "tasks",
                fallback_kinds=(CHANNEL_TYPE_TEXT,),
                forum_tags=TASKS_FORUM_TAGS,
            ),
        ),
        legacy_categories=("Chat",),
        embed_title="💬 Lounges",
        embed_description=(
            "This inbox is where Mesmer starts conversations when it has "
            "something to tell you. The outbox is for messages you hand off "
            "to Mesmer. Cron deliveries, cross-platform messages, and gateway "
            "lifecycle pings land in the Notifications category instead."
        ),
    ),
    "memory": ModuleSpec(
        key="memory",
        category="Memories",
        channels=(
            ChannelSpec("explicit-facts", CHANNEL_TYPE_TEXT, "explicit-facts"),
            ChannelSpec("deductions", CHANNEL_TYPE_TEXT, "deductions"),
            ChannelSpec("patterns", CHANNEL_TYPE_TEXT, "patterns"),
            ChannelSpec("contradictions", CHANNEL_TYPE_TEXT, "contradictions"),
        ),
        legacy_categories=("Honcho Memory", "Honcho Memories"),
        embed_title="🧠 Memories",
        embed_description=(
            "What Mesmer remembers about you, out in the open: facts you "
            "stated outright, deductions it inferred, patterns it noticed "
            "across sessions, and contradictions it flagged. The memory "
            "system appends here as it learns — nothing needs a reply."
        ),
    ),
    "quotas": ModuleSpec(
        key="quotas",
        category="Providers",
        channels=(
            ChannelSpec("Codex", CHANNEL_TYPE_VOICE, "codex"),
            ChannelSpec("Kimi", CHANNEL_TYPE_VOICE, "kimi"),
            ChannelSpec("z.ai", CHANNEL_TYPE_VOICE, "zai"),
            ChannelSpec("Grok", CHANNEL_TYPE_VOICE, "grok"),
        ),
        legacy_categories=("Models", "Quotas"),
        legacy_dynamic_categories=("Models", "Quotas"),
        embed_title="📊 Providers",
        embed_description=(
            "Each voice channel is named after how much of that subscription's "
            "quota is left and when it resets, and the category orders them by "
            "spendability — the same score the fallback router uses. Mesmer "
            "keeps the names up to date automatically."
        ),
        score_ordered=True,
    ),
    "speeds": ModuleSpec(
        key="speeds",
        category="Speeds",
        channels=(
            ChannelSpec("qBittorrent", CHANNEL_TYPE_VOICE, "qbittorrent"),
            ChannelSpec("SABnzbd", CHANNEL_TYPE_VOICE, "sabnzbd"),
            ChannelSpec("slskd", CHANNEL_TYPE_VOICE, "slskd"),
        ),
        embed_title="⚡ Speeds",
        embed_description=(
            "These voice channels are live download walls: each one is renamed "
            "with the downloader's current throughput and how much is queued. "
            "Nothing is ever posted here — the channel name is the display."
        ),
    ),
}


# ---------------------------------------------------------------------------
# Template fingerprint
# ---------------------------------------------------------------------------


def template_fingerprint() -> str:
    """Stable sha256 of the canonical TEMPLATE, order included.

    Covers exactly what reconcile provisions: module keys in order, category
    name (and its legacy names — and which of those tolerate a dynamic
    suffix), and each channel's name/kind/key/alias prefixes. Embed copy and
    wiring are excluded — they are not guild structure. Stored on state.json
    after a successful reconcile and compared
    by ``should_sync`` so an in-code template change re-syncs provisioned
    guilds immediately instead of waiting out the hourly debounce.
    """
    canonical = [
        {
            "key": key,
            "category": spec.category,
            "channels": [
                {
                    "name": channel.name,
                    "kind": channel.kind,
                    "key": channel.key,
                    "alias_prefixes": list(channel.alias_prefixes),
                    "fallback_kinds": list(channel.fallback_kinds),
                    "forum_tags": list(channel.forum_tags),
                }
                for channel in spec.channels
            ],
            "legacy_categories": list(spec.legacy_categories),
            "legacy_dynamic_categories": list(spec.legacy_dynamic_categories),
        }
        for key, spec in TEMPLATE.items()
    ]
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Paths, secrets, state
# ---------------------------------------------------------------------------


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home()


def state_path() -> Path:
    return _hermes_home() / STATE_DIRNAME / STATE_FILENAME


def _read_env_key(path: Path, key: str) -> str:
    try:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line.startswith(f"{key}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError as exc:
        raise HomeServerError(f"cannot read {path}: {exc}") from exc
    raise HomeServerError(f"{key} missing in {path}")


def discord_token() -> str:
    """Read the bot token from HERMES_HOME/secrets/discord.env.

    Same source as quota_channels. Never logged.
    """
    return _read_env_key(
        _hermes_home() / "secrets" / "discord.env", DISCORD_TOKEN_ENV_KEY
    )


def _env_path() -> Path:
    return _hermes_home() / ".env"


def state_lock():
    """Serialize Discord discovery through state commit, including across gateways."""
    # Lock a stable sibling: save_state replaces the JSON inode.
    return file_lock(state_path().with_suffix(".lock"))


@contextmanager
def file_lock(path: Path):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
    except OSError as exc:
        raise HomeServerError(f"cannot write {path}: {exc}") from exc
    with handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        yield  # closing the handle releases the lock, including on exceptions


def load_state() -> Dict[str, Any]:
    try:
        data = json.loads(state_path().read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(state: Mapping[str, Any]) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=".home-server.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(dict(state), handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    except OSError as exc:
        raise HomeServerError(f"cannot write {path}: {exc}") from exc


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def _normalize_modules(raw: Any) -> Dict[str, bool]:
    if raw is None:
        return {key: True for key in MODULE_KEYS}
    if isinstance(raw, Mapping):
        modules = {key: True for key in MODULE_KEYS}
        for key in MODULE_KEYS:
            value = raw.get(key)
            if value is not None:
                modules[key] = bool(value)
        return modules
    raise HomeServerError("discord_home_server.modules must be a mapping")


def _disabled_quota_channels(raw: Any) -> frozenset[str]:
    """Providers channels whose provider ``quota_channels.enabled_providers`` turns off.

    Reads it as the quota display does: only an explicit ``false`` turns a provider
    off, or being left out of a legacy list.
    """
    if isinstance(raw, Mapping):
        off = {str(key).strip().lower() for key, value in raw.items() if value is False}
    elif isinstance(raw, list):
        off = {spec.key for spec in TEMPLATE["quotas"].channels}
        off -= {str(key).strip().lower() for key in raw}
    else:
        off = set()
    return frozenset(spec.name for spec in TEMPLATE["quotas"].channels if spec.key in off)


def load_home_server_config(
    config_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read the ``discord_home_server`` section. Empty guild_id disables."""
    if config_path is None:
        from hermes_cli.config import load_config_readonly

        raw = load_config_readonly()
    else:
        import yaml

        try:
            raw = yaml.safe_load(Path(config_path).read_text(encoding="utf-8-sig")) or {}
        except OSError as exc:
            raise HomeServerError(f"cannot read {config_path}: {exc}") from exc
        except Exception as exc:
            raise HomeServerError(f"cannot parse {config_path}: {exc}") from exc

    def section(name: str) -> Mapping[str, Any]:
        value = raw.get(name) if isinstance(raw, Mapping) else None
        return value if isinstance(value, Mapping) else {}

    home = section("discord_home_server")
    return {
        "guild_id": str(home.get("guild_id") or "").strip(),
        "modules": _normalize_modules(home.get("modules")),
        "disabled_channels": {
            "quotas": _disabled_quota_channels(section("quota_channels").get("enabled_providers")),
        },
    }


def is_configured(config_path: Optional[Path] = None) -> bool:
    try:
        return bool(load_home_server_config(config_path)["guild_id"])
    except HomeServerError:
        return False


# ---------------------------------------------------------------------------
# Discord REST
# ---------------------------------------------------------------------------


def default_http(
    req: urllib.request.Request, timeout: float = 25.0
) -> Tuple[int, bytes]:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except Exception as exc:
        raise HomeServerError(f"network error: {type(exc).__name__}: {exc}") from exc


class DiscordClient:
    """Thin Discord REST wrapper with 429/retry_after handling.

    The token is held but never included in any exception message or log line.
    """

    def __init__(
        self,
        token: str,
        *,
        http_fn: HttpFn = default_http,
        sleep_fn: SleepFn = time.sleep,
    ) -> None:
        self._token = token
        self._http_fn = http_fn
        self._sleep_fn = sleep_fn

    def _headers(self, *, json_body: bool = True) -> Dict[str, str]:
        headers = {
            "Authorization": f"Bot {self._token}",
            "User-Agent": DISCORD_USER_AGENT,
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _raw(self, method: str, path: str, body: Any = None) -> Tuple[int, str]:
        data = None
        headers = self._headers(json_body=body is not None or method in ("POST", "PATCH"))
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{DISCORD_API_BASE}{path}", data=data, headers=headers, method=method
        )
        status, payload = self._http_fn(req, 25.0)
        if isinstance(payload, bytes):
            return status, payload.decode(errors="replace")
        return status, str(payload)

    def _retry_after(self, text: str) -> float:
        try:
            value = float(json.loads(text).get("retry_after") or 0)
        except (json.JSONDecodeError, TypeError, ValueError):
            return 0.0
        return max(0.0, min(value, MAX_RETRY_AFTER_SECONDS))

    def _request(self, method: str, path: str, body: Any = None) -> Any:
        """One request, retrying exactly once on 429 after ``retry_after``."""
        status, text = self._raw(method, path, body)
        if status == 429:
            self._sleep_fn(self._retry_after(text))
            status, text = self._raw(method, path, body)
        if status == 403:
            raise HomeServerError(
                f"discord returned 403 for {method} {path} — the bot is missing "
                "the Manage Channels / Manage Webhooks permissions in that guild",
                status=403,
            )
        if status == 401:
            # Deliberately does not echo the body: it can contain token hints.
            raise HomeServerError(
                "discord rejected the bot token (401) — check "
                "DISCORD_BOT_TOKEN in HERMES_HOME/secrets/discord.env",
                status=401,
            )
        if status not in (200, 201, 204):
            raise HomeServerError(
                f"discord {method} {path} returned {status}: {text[:200]}",
                status=status,
            )
        if not text.strip():
            return {}
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise HomeServerError(f"discord {method} {path}: invalid JSON") from exc

    # -- guild / channel primitives -----------------------------------------

    def list_guild_channels(self, guild_id: str) -> List[Dict[str, Any]]:
        payload = self._request("GET", f"/guilds/{guild_id}/channels")
        if not isinstance(payload, list):
            raise HomeServerError("discord guild channels response was not a list")
        return payload

    def create_channel(
        self,
        guild_id: str,
        *,
        name: str,
        kind: int,
        parent_id: Optional[str] = None,
        position: Optional[int] = None,
        available_tags: Sequence[str] = (),
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name, "type": kind}
        if parent_id:
            body["parent_id"] = parent_id
        if position is not None:
            body["position"] = int(position)
        if available_tags:
            body["available_tags"] = [{"name": tag} for tag in available_tags]
        payload = self._request("POST", f"/guilds/{guild_id}/channels", body)
        if not isinstance(payload, dict) or not payload.get("id"):
            raise HomeServerError(f"discord channel create for {name!r} returned no id")
        return payload

    def get_channel(self, channel_id: str) -> Dict[str, Any]:
        """Full channel object (forum tags, parent, kind)."""
        payload = self._request("GET", f"/channels/{channel_id}")
        if not isinstance(payload, dict):
            raise HomeServerError(f"discord channel {channel_id} response was not an object")
        return payload

    def ensure_forum_tags(
        self, channel_id: str, wanted: Sequence[str]
    ) -> Dict[str, str]:
        """Ensure a forum channel offers every wanted tag; return name→id.

        Missing tags are merged in — tags the user added are never removed.
        What does not fit beside them is left out: threads then lack that tag.
        """
        channel = self.get_channel(channel_id)
        existing = list(channel.get("available_tags") or [])
        names = {str(tag.get("name")) for tag in existing}
        missing = [name for name in wanted if name not in names]
        room = max(_MAX_FORUM_TAGS - len(existing), 0)
        if len(missing) > room:
            logger.warning("Forum %s has no room for the tags: %s", channel_id, ", ".join(missing[room:]))
            missing = missing[:room]
        if missing:
            merged = existing + [{"name": name} for name in missing]
            channel = self._request(
                "PATCH", f"/channels/{channel_id}", {"available_tags": merged}
            )
            existing = list(channel.get("available_tags") or [])
        return {
            str(tag.get("name")): str(tag.get("id"))
            for tag in existing
            if tag.get("name") and tag.get("id")
        }

    def create_webhook(self, channel_id: str, *, name: str) -> Dict[str, Any]:
        payload = self._request(
            "POST", f"/channels/{channel_id}/webhooks", {"name": name}
        )
        if not isinstance(payload, dict) or not payload.get("url"):
            raise HomeServerError(f"discord webhook create for {name!r} returned no url")
        return payload

    def post_embed(self, channel_id: str, embed: Mapping[str, Any]) -> str:
        payload = self._request("POST", f"/channels/{channel_id}/messages",
                                {"embeds": [dict(embed)], "allowed_mentions": {"parse": []}})
        return str(payload.get("id") or "")

    def channel_name(self, channel_id: str) -> str:
        payload = self._request("GET", f"/channels/{channel_id}")
        return str(payload.get("name") or "")

    def move_channel(self, channel_id: str, *, parent_id: Optional[str]) -> str:
        """Re-parent a channel under a category (adoption)."""
        status, text = self._raw(
            "PATCH", f"/channels/{channel_id}", {"parent_id": parent_id}
        )
        if status != 200:
            raise HomeServerError(
                f"discord move returned {status}: {text[:200]}"
            )
        return "moved"

    def rename_channel(
        self,
        channel_id: str,
        name: str,
        *,
        skip_on_429: bool = False,
        position: Optional[int] = None,
    ) -> str:
        """Rename only when the name actually changes (2 renames / 10 min / channel).

        ``skip_on_429`` mirrors quota_channels: the Speeds/Providers category label
        is touched every tick, so a 429 there is expected and must not raise.
        ``position`` rides the same PATCH (Discord applies both fields at once)
        so a legacy-category migration does not burn a second rate-limited call
        to seat the category in template order.
        """
        if self.channel_name(channel_id) == name:
            return "unchanged"
        body: Dict[str, Any] = {"name": name}
        if position is not None:
            body["position"] = int(position)
        status, text = self._raw("PATCH", f"/channels/{channel_id}", body)
        if status == 429 and skip_on_429:
            return "skipped"
        if status != 200:
            raise HomeServerError(
                f"discord rename returned {status}: {text[:200]}"
            )
        return "renamed"

    def set_channel_position(self, channel_id: str, position: int) -> Dict[str, Any]:
        """Seat a channel/category at ``position`` among its siblings.

        Uses the shared ``_request`` path, so it gets the standard 429
        retry-after handling like every other mutating call.
        """
        return self._request("PATCH", f"/channels/{channel_id}", {"position": int(position)})


def discord_client(
    *,
    http_fn: HttpFn = default_http,
    sleep_fn: SleepFn = time.sleep,
) -> DiscordClient:
    return DiscordClient(discord_token(), http_fn=http_fn, sleep_fn=sleep_fn)


# ---------------------------------------------------------------------------
# .env merge (no-clobber)
# ---------------------------------------------------------------------------


def _existing_env_values(path: Path, keys: Sequence[str]) -> Dict[str, str]:
    """Return the currently-set non-empty values for ``keys`` (never logged)."""
    found: Dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return found
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        if key in keys:
            value = value.strip().strip('"').strip("'")
            if value:
                found[key] = value
    return found


def merge_env_secrets(values: Mapping[str, str]) -> Dict[str, str]:
    """Write ``values`` into HERMES_HOME/.env only where the key is missing/empty.

    Never overwrites a non-empty value and never returns the secret payload —
    the return value maps key -> "set" | "kept" so callers can report progress
    without echoing webhook URLs.
    """
    keys = list(values)
    path = _env_path()
    existing = _existing_env_values(path, keys)
    outcome: Dict[str, str] = {}
    to_write: Dict[str, str] = {}
    for key, value in values.items():
        if existing.get(key):
            outcome[key] = "kept"
        else:
            outcome[key] = "set"
            to_write[key] = value

    if not to_write:
        return outcome

    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        lines = []

    written = set()
    rebuilt: List[str] = []
    for line in lines:
        stripped = line.strip()
        matched = None
        if stripped and not stripped.startswith("#") and "=" in stripped:
            candidate = stripped.partition("=")[0].strip()
            if candidate in to_write:
                matched = candidate
        if matched is not None:
            if matched in written:
                continue  # collapse duplicate keys
            rebuilt.append(f"{matched}={to_write[matched]}")
            written.add(matched)
        else:
            rebuilt.append(line)

    for key, value in to_write.items():
        if key not in written:
            rebuilt.append(f"{key}={value}")

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("\n".join(rebuilt) + "\n")
        os.replace(tmp, path)
    except OSError as exc:
        raise HomeServerError(f"cannot write {path}: {exc}") from exc
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return outcome


# ---------------------------------------------------------------------------
# config.yaml merge (atomic, preserves unrelated keys)
# ---------------------------------------------------------------------------


def _merge_config_section(section: str, updates: Mapping[str, Any]) -> bool:
    """Deep-merge ``updates`` under ``config.yaml:`` -> ``section`` and save.

    Loads the whole document first so unrelated sections survive, and writes
    through ``save_config`` (atomic ``os.replace`` underneath). Returns True
    when something changed.
    """
    from hermes_cli.config import load_config, save_config

    config = load_config()
    target = config.get(section)
    if not isinstance(target, dict):
        target = {}
        config[section] = target

    changed = False
    for key, value in updates.items():
        if isinstance(value, Mapping) and isinstance(target.get(key), dict):
            for sub_key, sub_value in value.items():
                if target[key].get(sub_key) != sub_value:
                    target[key][sub_key] = sub_value
                    changed = True
        elif target.get(key) != value:
            target[key] = value
            changed = True

    if changed:
        save_config(config)
    return changed


def existing_discord_notification_channel() -> Optional[Dict[str, Any]]:
    """The raw ``platforms.discord.notification_channel`` mapping, or None.

    Same source of truth ``persist_notification_channel`` writes to, so the
    no-clobber rule and the write can never disagree.
    """
    from hermes_cli.config import load_config_readonly

    raw = load_config_readonly()
    platforms = raw.get("platforms") if isinstance(raw, Mapping) else None
    discord_cfg = platforms.get("discord") if isinstance(platforms, Mapping) else None
    if not isinstance(discord_cfg, Mapping):
        return None
    notify = discord_cfg.get("notification_channel")
    if isinstance(notify, Mapping) and str(notify.get("chat_id") or "").strip():
        return dict(notify)
    return None


def link_notification_channel(guild_id: str, channel_id: str) -> str:
    """Point ``platforms.discord.notification_channel`` at Notifications/gateway-restarts.

    No-clobber: an existing lifecycle-notification target (e.g. one set by
    ``/setnotify``) is never silently replaced. Returns "set" or "kept".
    """
    if existing_discord_notification_channel() is not None:
        return "kept"

    from gateway.config import DeliveryTarget, persist_notification_channel
    from gateway.platforms.base import Platform

    persist_notification_channel(
        DeliveryTarget(
            platform=Platform.DISCORD,
            chat_id=str(channel_id),
            name="gateway-restarts",
        ),
        enabled_if_new=False,
    )
    return "set"


def existing_restart_channel_rename() -> Optional[Dict[str, Any]]:
    """The parsed ``gateway.restart_channel_rename`` mapping, or None.

    Validity matches the runtime hook (numeric ``channel_id`` required), so a
    leftover malformed block is treated as unset and can be repaired.
    """
    from hermes_cli.config import load_config_readonly
    from gateway.restart_channel_rename import parse_restart_channel_rename_config

    raw = load_config_readonly()
    gw = raw.get("gateway") if isinstance(raw, Mapping) else None
    parsed = parse_restart_channel_rename_config(
        gw.get("restart_channel_rename") if isinstance(gw, Mapping) else None
    )
    return parsed or None


def link_restart_channel_rename(channel_id: str) -> str:
    """Point ``gateway.restart_channel_rename`` at Notifications/gateway-restarts.

    Independent of ``notification_channel``: an existing /setnotify target
    must not leave drain-progress renaming dark. No-clobber: a valid
    existing block (e.g. a custom channel) is never silently replaced.
    Returns "set" or "kept".
    """
    if existing_restart_channel_rename() is not None:
        return "kept"

    from gateway.config import persist_restart_channel_rename

    persist_restart_channel_rename(str(channel_id))
    return "set"


# ---------------------------------------------------------------------------
# Wiring hooks
# ---------------------------------------------------------------------------


def wire_hermes_starts(state: Mapping[str, Any]) -> str:
    """Point ``start_conversations`` at the shared inbox.

    The adoption logic lives in hermes_starts (it owns that state file); this
    hook just reports the outcome so /sethomeserver can say what was wired.
    """
    from plugins.hermes_starts import adopt_home_server_inbox

    return adopt_home_server_inbox()


def wire_quota_channels(state: Mapping[str, Any]) -> bool:
    quotas = (state.get("channels") or {}).get("quotas") or {}
    guild_id = str(state.get("guild_id") or "")
    category_id = str((state.get("categories") or {}).get("quotas") or "")
    if not quotas or not guild_id or not category_id:
        return False

    channel_ids = {
        spec.key: str(quotas.get(spec.name) or "")
        for spec in TEMPLATE["quotas"].channels
        if spec.key
    }
    updates: Dict[str, Any] = {
        "guild_id": guild_id,
        "category_id": category_id,
        "channel_ids": {k: v for k, v in channel_ids.items() if v},
    }
    return _merge_config_section("quota_channels", updates)


def wire_speed_channels(state: Mapping[str, Any]) -> bool:
    speeds = (state.get("channels") or {}).get("speeds") or {}
    guild_id = str(state.get("guild_id") or "")
    category_id = str((state.get("categories") or {}).get("speeds") or "")
    if not speeds or not guild_id or not category_id:
        return False

    channel_ids = {
        spec.key: str(speeds.get(spec.name) or "")
        for spec in TEMPLATE["speeds"].channels
        if spec.key
    }
    updates: Dict[str, Any] = {
        "guild_id": guild_id,
        "category_id": category_id,
        "channel_ids": {k: v for k, v in channel_ids.items() if v},
    }
    return _merge_config_section("speed_channels", updates)


# ---------------------------------------------------------------------------
# Reconcile
# ---------------------------------------------------------------------------


def _find_channel(
    channels: List[Dict[str, Any]], *, name: str, kind: int, parent_id: Optional[str]
) -> Optional[str]:
    """Discover an existing channel by name + type + parent.

    Extra channels the user made themselves are simply never matched, and
    nothing here ever deletes one.
    """
    for channel in channels:
        if str(channel.get("name") or "") != name:
            continue
        if int(channel.get("type") or 0) != kind:
            continue
        if parent_id is None:
            return str(channel["id"])
        if str(channel.get("parent_id") or "") == parent_id:
            return str(channel["id"])
    return None


def _normalize_name(name: Any) -> str:
    """Lowercase and strip separators for tolerant matching.

    ``codex: 98% • ...`` matches the "Codex" channel; ``inbox`` matches
    ``#inbox``. Dynamic suffixes the pollers add (quota clocks, throughput)
    are ignored for matching purposes.
    """
    return str(name or "").strip().lstrip("#").strip().lower()


def _prefix_match_channel(
    channels: List[Dict[str, Any]],
    *,
    name: str,
    kind: int,
    exclude_ids: set[str],
) -> Optional[str]:
    """Find a channel whose normalized name STARTS WITH the template name.

    Used when no exact match exists. Only claims channels of the right type
    that are not already claimed by another template entry. Categories are
    matched more strictly, by ``_find_category``.
    """
    want = _normalize_name(name)
    for channel in channels:
        if int(channel.get("type") or 0) != kind:
            continue
        cid = str(channel.get("id"))
        if cid in exclude_ids:
            continue
        got = _normalize_name(channel.get("name"))
        if got == want or got.startswith(want + " ") or got.startswith(want + ":"):
            return cid
    return None


def _alias_match_channel(
    channels: List[Dict[str, Any]],
    *,
    prefixes: Sequence[str],
    kind: int,
    exclude_ids: set[str],
) -> Optional[str]:
    """Find a channel whose name starts with one of ``prefixes``."""
    cleaned = tuple(_normalize_name(p) for p in prefixes if str(p or "").strip())
    if not cleaned:
        return None
    for channel in channels:
        if int(channel.get("type") or 0) != kind:
            continue
        cid = str(channel.get("id"))
        if cid in exclude_ids:
            continue
        got = _normalize_name(channel.get("name"))
        for prefix in cleaned:
            if got == prefix or got.startswith(prefix):
                return cid
    return None


def _find_category(
    channels: List[Dict[str, Any]], spec: ModuleSpec, stored_id: str
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The module's existing category, and the legacy name it still carries.

    The category an earlier reconcile stored wins, whatever it or any other is
    called now. Without one the name decides: the template name first, then
    each legacy name. The template name and ``legacy_dynamic_categories`` count
    in any letter case, alone or as "<name> • ..."; "Models Archive" never does.
    """
    categories = [c for c in channels if int(c.get("type") or 0) == CHANNEL_TYPE_CATEGORY]
    stored = [c for c in categories if str(c["id"]) == stored_id]

    def carries(category: Mapping[str, Any], base: str) -> bool:
        labelled = base == spec.category or base in spec.legacy_dynamic_categories
        same = _normalize_name if labelled else str
        name, base = same(category.get("name") or ""), same(base)
        return name == base or (labelled and name.startswith(f"{base} • "))

    for base in (spec.category, *spec.legacy_categories):
        matches = [c for c in stored or categories if carries(c, base)]
        if matches:
            # The exact name wins over a label.
            category = min(matches, key=lambda c: c["name"] != base)
            return category, None if base == spec.category else base
    return (stored[0] if stored else None), None


def _reconcile_module(
    client: DiscordClient,
    guild_id: str,
    spec: ModuleSpec,
    channels: List[Dict[str, Any]],
    report: Dict[str, Any],
    prior_category: str = "",
    prior_channels: Optional[Mapping[str, Any]] = None,
    category_position: int = 0,
    preserve_tasks_id: str = "",
    disabled_channels: frozenset[str] = frozenset(),
) -> Dict[str, Any]:
    """Ensure one category and its channels exist. Mutates ``channels`` so
    later modules see what earlier ones created.

    Matching is tolerant of a live server: exact normalized names first, then
    prefix matches against dynamically-labelled channels. Channels that exist
    elsewhere in the guild under the right name/type are ADOPTED (moved under
    the module's category) instead of duplicated. The one rename reconcile
    performs is the declared legacy-category migration (Models/Quotas ->
    Providers, Chat -> Lounges, Honcho Memory/Memories -> Memories), which
    patches the category name in place. Nothing is ever deleted.
    ``disabled_channels`` are left alone: neither created nor moved. A saved ID
    stays recorded, so switching one on again finds the same channel instead of
    searching by name.
    """
    category, legacy = _find_category(channels, spec, prior_category)
    if category is None:
        category = client.create_channel(
            guild_id,
            name=spec.category,
            kind=CHANNEL_TYPE_CATEGORY,
            position=category_position,
        )
        channels.append(category)
        report["created"].append(f"category:{spec.category}")
    elif legacy is not None:
        # In place: the children keep their IDs, and there is no second category.
        client.rename_channel(str(category["id"]), spec.category, position=category_position)
        category.update(name=spec.category, position=category_position)
        report["renamed"].append(f"category:{legacy}->{spec.category}")
    elif category["name"] != spec.category and str(category["id"]) != prior_category:
        report["adopted"].append(f"category:{spec.category}")
    category_id = str(category["id"])

    # Never prefix-claim a category: those belong to other modules or the user.
    claimed = {
        str(c.get("id"))
        for c in channels
        if int(c.get("type") or 0) == CHANNEL_TYPE_CATEGORY
    }

    resolved: Dict[str, str] = {}
    channel_meta: Dict[str, Dict[str, Any]] = {}
    prior = dict(prior_channels or {})
    known_ids = {str(c.get("id")) for c in channels}
    for index, channel_spec in enumerate(spec.channels):
        stored = str(prior.get(channel_spec.name) or "").strip()
        if channel_spec.name in disabled_channels:
            if stored:
                resolved[channel_spec.name] = stored
            continue
        channel_id = None
        if channel_spec.name == "tasks" and preserve_tasks_id:
            stored = preserve_tasks_id
            if stored not in known_ids:
                # Preserve the deletion across syncs, including template changes.
                resolved[channel_spec.name] = stored
                continue
        if stored and stored in known_ids:
            channel_id = stored
        if channel_id is None:
            channel_id = _find_channel(
                channels,
                name=channel_spec.name,
                kind=channel_spec.kind,
                parent_id=category_id,
            )
        if channel_id is None and channel_spec.fallback_kinds:
            # A guild where the preferred kind failed earlier keeps the
            # fallback forever — match it by name under our category.
            for fallback_kind in channel_spec.fallback_kinds:
                channel_id = _find_channel(
                    channels,
                    name=channel_spec.name,
                    kind=fallback_kind,
                    parent_id=category_id,
                )
                if channel_id is not None:
                    break
        adopted_now = False
        if channel_id is None and channel_spec.kind != CHANNEL_TYPE_CATEGORY:
            # Exact name elsewhere in the guild → adopt it under our category.
            channel_id = _find_channel(
                channels,
                name=channel_spec.name,
                kind=channel_spec.kind,
                parent_id=None,
            )
            if channel_id is not None:
                adopted_now = True
        if channel_id is None and channel_spec.kind != CHANNEL_TYPE_CATEGORY:
            # Loose/dynamic label ("Codex: 98% ...") → match by prefix. A hit
            # under our own category is plain discovery; one elsewhere in the
            # guild is an adoption (move).
            channel_id = _prefix_match_channel(
                channels,
                name=channel_spec.name,
                kind=channel_spec.kind,
                exclude_ids=set(resolved.values()) | claimed,
            )
            if channel_id is not None:
                parent = next(
                    (
                        str(c.get("parent_id"))
                        for c in channels
                        if str(c.get("id")) == channel_id
                    ),
                    None,
                )
                if parent == str(category_id):
                    adopted_now = False
                else:
                    adopted_now = True
        if channel_id is None and channel_spec.alias_prefixes:
            channel_id = _alias_match_channel(
                channels,
                prefixes=channel_spec.alias_prefixes,
                kind=channel_spec.kind,
                exclude_ids=set(resolved.values()) | claimed,
            )
            if channel_id is not None:
                parent = next(
                    (
                        str(c.get("parent_id"))
                        for c in channels
                        if str(c.get("id")) == channel_id
                    ),
                    None,
                )
                if parent == str(category_id):
                    adopted_now = False
                else:
                    adopted_now = True
        if channel_id is not None and adopted_now:
            client.move_channel(channel_id, parent_id=category_id)
            for channel in channels:
                if str(channel.get("id")) == channel_id:
                    channel["parent_id"] = category_id
                    break
            report["adopted"].append(f"channel:{channel_spec.name}")
        if channel_id is None:
            created = None
            kinds_to_try = (channel_spec.kind, *channel_spec.fallback_kinds)
            for kind_index, kind in enumerate(kinds_to_try):
                try:
                    created = client.create_channel(
                        guild_id,
                        name=channel_spec.name,
                        kind=kind,
                        parent_id=category_id,
                        position=index,
                        available_tags=(
                            channel_spec.forum_tags
                            if kind == CHANNEL_TYPE_FORUM
                            else ()
                        ),
                    )
                    break
                except HomeServerError as exc:
                    # Only a 400 means "this guild can't do that kind" —
                    # 401/403/429/5xx and network failures must NOT fall
                    # back (they would also fail the fallback, and hiding
                    # auth errors behind a text channel is wrong).
                    if exc.status == 400 and kind_index + 1 < len(kinds_to_try):
                        report["renamed"].append(
                            f"channel-kind:{channel_spec.name}:{kind}->{kinds_to_try[kind_index + 1]}"
                        )
                        continue
                    raise
            if created is None:  # pragma: no cover - loop always raises or breaks
                raise HomeServerError(
                    f"could not create channel {channel_spec.name!r}"
                )
            channel_id = str(created["id"])
            channels.append(created)
            report["created"].append(f"channel:{channel_spec.name}")
        else:
            claimed.add(channel_id)
        resolved[channel_spec.name] = channel_id
        if channel_spec.fallback_kinds or channel_spec.forum_tags:
            actual_kind = next(
                (
                    int(c.get("type") or 0)
                    for c in channels
                    if str(c.get("id")) == channel_id
                ),
                channel_spec.kind,
            )
            tags: Dict[str, str] = {}
            if actual_kind == CHANNEL_TYPE_FORUM and channel_spec.forum_tags:
                all_tags = client.ensure_forum_tags(channel_id, channel_spec.forum_tags)
                # Record only the managed tag names — user-added tags stay on
                # the channel but are not part of the recorded contract.
                tags = {
                    name: all_tags[name]
                    for name in channel_spec.forum_tags
                    if name in all_tags
                }
            channel_meta[channel_spec.name] = {
                "id": channel_id,
                "kind": actual_kind,
                "tags": tags,
            }

    return {
        "category_id": category_id,
        "channels": resolved,
        "channel_meta": channel_meta,
    }


def _enabled_module_positions(modules: Mapping[str, bool]) -> Dict[str, int]:
    """Ordinal Discord category position of each enabled module (template order).

    Enabled categories are numbered 0..N-1 in MODULE_KEYS order, so
    Notifications — when enabled — is always category position 0, the top of
    the managed block. Disabled modules simply do not consume a slot.
    """
    positions: Dict[str, int] = {}
    next_position = 0
    for key in MODULE_KEYS:
        if modules.get(key):
            positions[key] = next_position
            next_position += 1
    return positions


def _apply_positions(
    client: DiscordClient,
    channels: List[Dict[str, Any]],
    modules: Mapping[str, bool],
    state: Mapping[str, Any],
    report: Dict[str, Any],
) -> None:
    """Seat the managed categories, and every channel no poller orders, in template order.

    Runs after every module is resolved, so an existing guild whose layout
    drifted (e.g. a Notifications category created at the bottom by an older
    template) is reordered, not just fresh creates. Only IDs reconcile itself
    resolved are ever PATCHed: unmanaged categories/channels keep their
    positions untouched (Discord may shift them around ours — that is fine, we
    just never write to them). A channel whose current position already equals
    the desired one is skipped, so a second reconcile against an in-order
    guild issues no mutating calls at all.
    """
    def seat(channel_id: str, position: int, label: str) -> None:
        if not channel_id:
            return
        current = next(
            (c for c in channels if str(c.get("id")) == channel_id), None
        )
        if current is None:
            return
        try:
            if int(current.get("position")) == position:
                return
        except (TypeError, ValueError):
            pass  # missing/garbage position → set it explicitly
        client.set_channel_position(channel_id, position)
        current["position"] = position
        report["positioned"].append(label)

    for key, category_position in _enabled_module_positions(modules).items():
        spec = TEMPLATE[key]
        seat(
            str(state["categories"].get(key) or ""),
            category_position,
            f"category:{spec.category}",
        )
        if spec.score_ordered:
            continue
        module_channels = state["channels"].get(key) or {}
        for index, channel_spec in enumerate(spec.channels):
            seat(
                str(module_channels.get(channel_spec.name) or ""),
                index,
                f"channel:{channel_spec.name}",
            )


def reconcile(
    *,
    config_path: Optional[Path] = None,
    http_fn: HttpFn = default_http,
    sleep_fn: SleepFn = time.sleep,
    now_fn: NowFn = time.time,
    restore_tasks: bool = True,
) -> Dict[str, Any]:
    """Bring the guild in line with the canonical template. Idempotent.

    Second run against an already-provisioned guild creates nothing and posts
    no embeds.
    """
    config = load_home_server_config(config_path)
    if not config["guild_id"]:
        return _reconcile(config, http_fn, sleep_fn, now_fn)
    with state_lock():
        return _reconcile(config, http_fn, sleep_fn, now_fn, restore_tasks)


def _reconcile(config, http_fn: HttpFn, sleep_fn: SleepFn, now_fn: NowFn,
               restore_tasks: bool = True) -> Dict[str, Any]:
    guild_id = config["guild_id"]
    modules = config["modules"]

    report: Dict[str, Any] = {
        "success": True,
        "enabled": bool(guild_id),
        "guild_id": guild_id,
        "created": [],
        "adopted": [],
        "renamed": [],
        "positioned": [],
        "embeds_posted": [],
        "wired": {},
        "notification_channel": "skipped",
        "restart_channel_rename": "skipped",
        "modules": {key: modules[key] for key in MODULE_KEYS},
    }
    if not guild_id:
        return report

    prior = load_state()
    client = discord_client(http_fn=http_fn, sleep_fn=sleep_fn)
    channels = client.list_guild_channels(guild_id)

    state: Dict[str, Any] = {
        "guild_id": guild_id,
        "last_sync": int(now_fn()),
        "template_fingerprint": template_fingerprint(),
        "categories": dict(prior.get("categories") or {}),
        "channels": dict(prior.get("channels") or {}),
        "welcome_embeds": dict(prior.get("welcome_embeds") or {}),
        # Carried through verbatim: the tasks channel's recorded kind/tags
        # (and any future per-channel meta) survive every reconcile.
        "channel_meta": dict(prior.get("channel_meta") or {}),
    }
    if prior.get("task_incident"):
        state["task_incident"] = prior["task_incident"]
    recorded = (state["channel_meta"].get("tasks") or {}).get("id") or (
        state["channels"].get("chat") or {}).get("tasks")
    # Hide the saved channel of a switched-off entry, so that nothing below can
    # claim or move it by name. One that an enabled entry saved too stays visible.
    disabled = config["disabled_channels"]
    active, idle = set(), set()
    for key, saved in state["channels"].items():
        for name, channel_id in (saved or {}).items():
            (idle if name in disabled.get(key, ()) else active).add(str(channel_id))
    hidden = idle - active
    channels = [c for c in channels if str(c.get("id")) not in hidden]

    category_positions = _enabled_module_positions(modules)
    for key in MODULE_KEYS:
        if not modules[key]:
            continue
        spec = TEMPLATE[key]
        outcome = _reconcile_module(
            client,
            guild_id,
            spec,
            channels,
            report,
            prior_category=str((prior.get("categories") or {}).get(key) or ""),
            prior_channels=(prior.get("channels") or {}).get(key) or {},
            category_position=category_positions[key],
            preserve_tasks_id="" if restore_tasks else str(recorded or ""),
            disabled_channels=disabled.get(key, frozenset()),
        )
        state["categories"][key] = outcome["category_id"]
        state["channels"][key] = outcome["channels"]
        for channel_name, meta in outcome.get("channel_meta", {}).items():
            state["channel_meta"][channel_name] = meta

        if key not in state["welcome_embeds"]:
            # Voice channels are display-only (the name IS the UI). Posting
            # a welcome embed there contradicts the Speeds/Providers copy.
            text_spec = next(
                (c for c in spec.channels if c.kind == CHANNEL_TYPE_TEXT),
                None,
            )
            if text_spec is None:
                state["welcome_embeds"][key] = "skipped-no-text-channel"
            else:
                first_id = outcome["channels"][text_spec.name]
                message_id = client.post_embed(
                    first_id,
                    {
                        "title": spec.embed_title,
                        "description": spec.embed_description,
                    },
                )
                state["welcome_embeds"][key] = message_id
                report["embeds_posted"].append(f"{spec.category}/{text_spec.name}")

    # Every module is resolved now — seat the managed categories and channels
    # in template order (Notifications at the top of the managed block).
    _apply_positions(client, channels, modules, state, report)

    # An outbox that never needed a ping has no change to announce. Recorded first: once the
    # state is saved, a connecting bot may read the outbox and post.
    if not ((prior.get("channels") or {}).get("chat") or {}).get("outbox"):
        try:
            notice_record.record(_hermes_home(), "not_needed")
        except OSError as exc:
            raise HomeServerError(f"cannot write {notice_record.record_path(_hermes_home())}: {exc}") from exc

    # Persist before wiring: the hermes_starts hook discovers the shared inbox
    # by reading this state file, so it must exist on the very first run too.
    save_state(state)

    if modules["chat"] and state["channels"].get("chat", {}).get("inbox"):
        report["wired"]["hermes_starts"] = wire_hermes_starts(state)

    if modules["notifications"]:
        notify_channels = state["channels"].get("notifications") or {}
        if notify_channels.get("gateway-restarts"):
            report["notification_channel"] = link_notification_channel(
                guild_id, notify_channels["gateway-restarts"]
            )
            report["restart_channel_rename"] = link_restart_channel_rename(
                notify_channels["gateway-restarts"]
            )


    if modules["quotas"] and state["channels"].get("quotas"):
        report["wired"]["quota_channels"] = wire_quota_channels(state)

    if modules["speeds"] and state["channels"].get("speeds"):
        report["wired"]["speed_channels"] = wire_speed_channels(state)

    return report


# ---------------------------------------------------------------------------
# Debounced sync entry point
# ---------------------------------------------------------------------------


def should_sync(state: Mapping[str, Any], *, now_fn: NowFn = time.time) -> bool:
    """True when the last reconcile is older than the hourly debounce.

    A template change short-circuits the debounce: when the stored fingerprint
    is missing (a state file written before this field existed) or no longer
    matches the in-code TEMPLATE, the guild is out of date and reconcile runs
    immediately. The hourly debounce still governs an unchanged template.
    """
    if not state:
        return True
    if not str(state.get("guild_id") or ""):
        return True
    if str(state.get("template_fingerprint") or "") != template_fingerprint():
        return True
    try:
        last = float(state.get("last_sync") or 0)
    except (TypeError, ValueError):
        return True
    return (now_fn() - last) >= SYNC_DEBOUNCE_SECONDS


def sync_if_due(
    *,
    config_path: Optional[Path] = None,
    http_fn: HttpFn = default_http,
    sleep_fn: SleepFn = time.sleep,
    now_fn: NowFn = time.time,
) -> Dict[str, Any]:
    """Gateway-connect / cron entry point: reconcile at most once per hour.

    Only runs when the feature is configured (guild_id set) and a state file
    already exists — the very first provision must be an explicit
    ``/sethomeserver``, never a side effect of connecting.
    """
    if not is_configured(config_path):
        return {"success": True, "enabled": False, "synced": False}

    if not state_path().exists():
        return {"success": True, "enabled": True, "synced": False, "reason": "never provisioned"}

    if not should_sync(load_state(), now_fn=now_fn):
        return {"success": True, "enabled": True, "synced": False, "reason": "debounced"}

    report = reconcile(
        config_path=config_path, http_fn=http_fn, sleep_fn=sleep_fn, now_fn=now_fn,
        restore_tasks=False,
    )
    report["synced"] = True
    return report


