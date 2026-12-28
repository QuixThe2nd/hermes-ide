"""The quota category is called Providers. Older names migrate to it in place,
and a category the user made is never taken for it."""

import pytest

from plugins.home_server.core import CHANNEL_TYPE_CATEGORY, reconcile
from plugins.quota_channels.core import update_category

CLOCK = " • 25/8 3:30pm • Next: 4:00pm"


def _provision(discord, state, category_name):
    """Provision a guild, then give its quota category ``category_name``."""
    reconcile(http_fn=discord)
    category = state()["categories"]["quotas"]
    discord.channels[category]["name"] = category_name
    return category


@pytest.mark.parametrize("has_state", [True, False])
@pytest.mark.parametrize("first", ["tick", "reconcile"])
@pytest.mark.parametrize("old_name", ["Models", "Models" + CLOCK, "Quotas", "Quotas" + CLOCK, "models", "MODELS" + CLOCK])
def test_old_category_is_renamed_in_place(hermes, make_discord, state, old_name, first, has_state):
    discord = make_discord()
    category = _provision(discord, state, old_name)
    stored, parents = state(), {cid: channel["parent_id"] for cid, channel in discord.channels.items()}
    if not has_state:
        (hermes / "home_server" / "state.json").unlink()

    def tick():
        update_category(category, 0, 1800, {}, http_fn=discord)

    if first == "tick":
        tick()
        assert reconcile(http_fn=discord)["renamed"] == []
    else:
        assert reconcile(http_fn=discord)["renamed"] == [f"category:{old_name.split()[0].capitalize()}->Providers"]
        assert discord.channels[category]["name"] == "Providers"
        assert discord.count("PATCH", f"/channels/{category}") == 1
        tick()

    assert discord.channels[category]["name"] == "Providers • never • Next: Due"
    assert [state()[part] for part in ("categories", "channels")] == [stored["categories"], stored["channels"]]
    # Same channels under the same parents: nothing created, nothing moved.
    assert {cid: channel["parent_id"] for cid, channel in discord.channels.items()} == parents
    mutations = len(discord.mutations)
    reconcile(http_fn=discord)
    assert len(discord.mutations) == mutations


@pytest.mark.parametrize(
    "stored_name, final_name",
    [("Models" + CLOCK, "Providers"), ("Providers" + CLOCK, "Providers" + CLOCK), ("My quotas", "My quotas")],
)
def test_stored_category_wins_over_a_users_providers(hermes, make_discord, state, stored_name, final_name):
    discord = make_discord()
    category = _provision(discord, state, stored_name)
    theirs = dict(discord.add_channel(id=99, name="Providers", type=CHANNEL_TYPE_CATEGORY, position=50))

    assert reconcile(http_fn=discord)["created"] == []
    assert state()["categories"]["quotas"] == category
    assert discord.channels[category]["name"] == final_name
    assert discord.channels["99"] == theirs


@pytest.mark.parametrize("name", ["Models Archive", "models archive", "Quotas Archive", "Providers Archive", "chat"])
def test_similar_category_is_left_alone(hermes, make_discord, state, name):
    discord = make_discord()
    theirs = dict(discord.add_channel(id=99, name=name, type=CHANNEL_TYPE_CATEGORY, position=50))

    created = reconcile(http_fn=discord)["created"]
    assert discord.channels["99"] == theirs
    assert state()["categories"]["quotas"] != "99"
    assert "category:Providers" in created
