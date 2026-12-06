"""Auto-enablement of plugin platforms without a connectedness checker.

A plugin platform that registers neither ``is_connected`` nor ``validate_config``
used to be enabled by the passive ``check_fn`` probe ("the SDK is importable")
alone. The bundled browser_sidebar plugin has exactly that shape, so under
multiplexed secondary profiles that hold no ``BROWSER_SIDEBAR_TOKEN`` the
adapter was built tokenless and logged "refusing to attach" on a 300 s retry
loop forever — the same bug class as #31116, for a plugin that never registered
the checker the existing gate keys on.
"""

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.config_env import _enable_plugin_platform
from gateway.platform_registry import PlatformEntry

# Synthetic credential stand-in — never a real token value.
_FAKE_TOKEN = "x" * 40


def _entry(**overrides) -> PlatformEntry:
    """browser_sidebar's registration shape: check_fn + env_enablement_fn, no checkers."""
    fields = dict(
        name="browser_sidebar",
        label="Browser Sidebar",
        adapter_factory=None,
        check_fn=lambda: True,
        env_enablement_fn=lambda: {},
    )
    fields.update(overrides)
    return PlatformEntry(**fields)


def _platform() -> Platform:
    return Platform("browser_sidebar")


def test_unconfigured_plugin_without_is_connected_is_not_enabled():
    """No checker, empty seed, deps importable: the sweep must not enable it."""
    config = GatewayConfig()
    _enable_plugin_platform(config, _entry())
    cfg = config.platforms.get(_platform())
    assert cfg is None or cfg.enabled is False


def test_plugin_with_real_seed_still_enables():
    """A non-empty env seed is positive configuration evidence: still enabled."""
    config = GatewayConfig()
    _enable_plugin_platform(
        config, _entry(env_enablement_fn=lambda: {"token": _FAKE_TOKEN})
    )
    cfg = config.platforms[_platform()]
    assert cfg.enabled is True
    assert cfg.extra.get("token") == _FAKE_TOKEN


def test_explicitly_disabled_platform_stays_off():
    """The YAML loader's explicit-disable marker wins even with a real seed."""
    config = GatewayConfig()
    config.platforms[_platform()] = PlatformConfig(
        enabled=False, extra={"_enabled_explicit": True}
    )
    _enable_plugin_platform(
        config, _entry(env_enablement_fn=lambda: {"token": _FAKE_TOKEN})
    )
    assert config.platforms[_platform()].enabled is False


def test_plugin_with_is_connected_false_is_not_enabled():
    """The registered is_connected gate still refuses an unconfigured plugin."""
    config = GatewayConfig()
    _enable_plugin_platform(config, _entry(is_connected=lambda cfg: False))
    cfg = config.platforms.get(_platform())
    assert cfg is None or cfg.enabled is False
