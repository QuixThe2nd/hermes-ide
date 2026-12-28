"""Reordering the rows, seen from Discord: by position, equal positions by
channel id. The planner's own cases are in internal/modelaccounts/wall_test.go."""

import json

import pytest

from plugins.quota_channels import modelaccounts
from plugins.quota_channels.core import QuotaChannelsError, sort_voice_channels


def _sort(ranks, positions):
    """Reorder once: (ids in the order Discord then shows them, PATCHes sent)."""
    channels = {cid: {"id": cid, "parent_id": "9", "position": position} for cid, position in positions.items()}
    patches = []

    def discord(req, timeout=25.0):
        if req.get_method() == "GET":
            return 200, json.dumps(list(channels.values())).encode()
        patches.append(json.loads(req.data))
        for move in patches[-1]:
            channels[move["id"]]["position"] = move["position"]
        return 204, b""

    entries = [(f"row {cid}", cid, rank) for cid, rank in ranks.items()]
    changed = sort_voice_channels({"guild_id": "1", "category_id": "9"}, entries, {}, http_fn=discord)
    assert changed is bool(patches)
    return " ".join(sorted(channels, key=lambda cid: (channels[cid]["position"], int(cid)))), len(patches)


@pytest.mark.parametrize(
    ("ranks", "expected"),
    [
        pytest.param({"11": -0.88, "12": -0.82, "14": -1.27, "13": -0.99, "15": 1e9}, ("14 13 11 12 16 15", 1), id="by-rank"),
        pytest.param({"13": 5, "12": 5, "11": 5, "14": 6, "15": 7}, ("13 12 11 14 16 15", 1), id="ties-keep-entry-order"),
        pytest.param({"11": 1, "12": 2, "13": 3, "14": 4, "15": 5}, ("11 12 13 14 16 15", 0), id="already-right"),
    ],
)
def test_rows_are_shown_by_rank(ranks, expected):
    # Positions repeat, as on the live wall; 16 is not a quota row.
    assert _sort(ranks, {"11": 0, "12": 0, "13": 1, "14": 1, "16": 1, "15": 2}) == expected


def test_missing_channel_is_error():
    with pytest.raises(QuotaChannelsError, match="expected 1 quota voice channels in guild, found 0"):
        _sort({"11": 1}, {})


def test_without_the_go_helper_nothing_moves(monkeypatch):
    monkeypatch.setattr(modelaccounts, "_go_binary", lambda: None)
    with pytest.raises(QuotaChannelsError, match="helper unavailable"):
        _sort({"11": 2, "12": 1}, {"11": 0, "12": 1})
