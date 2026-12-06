"""
Connection-checker contract for ``GatewayConfig.get_connected_platforms()``.

Post-#571 the ``Platform`` enum keeps tombstone members whose adapters were
removed so old configs still parse; the invariant therefore runs against the
real resolution chain in ``_is_platform_connected`` rather than a static
expected set:

- every platform with a shipped adapter (a ``platform_registry`` entry) or a
  ``_PLATFORM_CONNECTED_CHECKERS`` row resolves to a boolean through the
  chain (token/api_key, checker row, then the registry fallback), and
- a tombstone member — no registry entry, no checker row, no credentials —
  fails CLOSED: it never shows up as "connected".
"""

import pytest

from gateway.config import (
    GatewayConfig,
    Platform,
    PlatformConfig,
    _PLATFORM_CONNECTED_CHECKERS,
)


@pytest.fixture(scope="module")
def _registry_names():
    from hermes_cli.plugins import discover_plugins
    from gateway.platform_registry import platform_registry

    discover_plugins()
    return {entry.name for entry in platform_registry.all_entries()}


def test_live_platforms_resolve_and_tombstones_fail_closed(_registry_names):
    config = GatewayConfig()
    for member in Platform.__members__.values():
        platform_config = PlatformConfig(enabled=True)  # no token/api_key
        resolved = config._is_platform_connected(member, platform_config)
        if member.value in _registry_names or member in _PLATFORM_CONNECTED_CHECKERS:
            # Live: the chain must answer (registry fallback covers bare entries).
            assert isinstance(resolved, bool), member.value
        else:
            # Tombstone (adapter removed, e.g. #571): fail closed.
            assert resolved is False, member.value
