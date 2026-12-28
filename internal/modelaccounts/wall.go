package modelaccounts

import (
	"cmp"
	"fmt"
	"slices"
)

// WallRow is one quota row: its voice channel and its display rank, lowest
// first. The rank carries the whole ordering policy (core.quota_display_ranks).
type WallRow struct {
	ChannelID string  `json:"id"`
	Rank      float64 `json:"rank"`
}

// GuildChannel is the part of a Discord guild channel that decides where it is
// shown.
type GuildChannel struct {
	ID       string `json:"id"`
	ParentID string `json:"parent_id"`
	Position int    `json:"position"`
}

// WallRequest asks which channels to move so the quota rows of one category are
// shown by rank. Rows come in the order that settles equal ranks.
type WallRequest struct {
	CategoryID string         `json:"category_id"`
	Rows       []WallRow      `json:"rows"`
	Channels   []GuildChannel `json:"channels"`
}

// PositionMove is one entry of Discord's bulk channel-position PATCH.
type PositionMove struct {
	ID       string `json:"id"`
	Position int    `json:"position"`
}

// Moves plans the PATCH, empty when the category already shows the rows by
// rank. The rows trade places among themselves and every other channel of the
// category keeps its place. Channels outside the category never move, not even
// a quota row the user dragged there.
func (r WallRequest) Moves() ([]PositionMove, error) {
	isRow := make(map[string]bool, len(r.Rows))
	for _, row := range r.Rows {
		isRow[row.ChannelID] = true
	}
	found := 0
	for _, channel := range r.Channels {
		if isRow[channel.ID] {
			found++
		}
	}
	if found != len(r.Rows) { // a deleted channel, or two rows bound to one
		return nil, fmt.Errorf("expected %d quota voice channels in guild, found %d", len(r.Rows), found)
	}

	shown := r.shownChannels()
	ranked := r.rankedChannels(shown)
	planned := slices.Clone(shown)
	for place, channel := range shown {
		if isRow[channel.ID] {
			planned[place], ranked = ranked[0], ranked[1:]
		}
	}
	if slices.Equal(planned, shown) {
		return []PositionMove{}, nil
	}
	return spread(planned, shown), nil
}

// shownChannels is the category's channels in the order Discord shows them: by
// position, equal positions by numeric id. Ids are decimal without leading
// zeros, so the shorter one is the smaller.
func (r WallRequest) shownChannels() []GuildChannel {
	shown := slices.DeleteFunc(slices.Clone(r.Channels), func(channel GuildChannel) bool {
		return channel.ParentID != r.CategoryID
	})
	slices.SortFunc(shown, func(a, b GuildChannel) int {
		return cmp.Or(
			cmp.Compare(a.Position, b.Position),
			cmp.Compare(len(a.ID), len(b.ID)),
			cmp.Compare(a.ID, b.ID),
		)
	})
	return shown
}

// rankedChannels is the shown quota rows by rank, equal ranks in request order.
func (r WallRequest) rankedChannels(shown []GuildChannel) []GuildChannel {
	byID := make(map[string]GuildChannel, len(shown))
	for _, channel := range shown {
		byID[channel.ID] = channel
	}
	rows := slices.Clone(r.Rows)
	slices.SortStableFunc(rows, func(a, b WallRow) int { return cmp.Compare(a.Rank, b.Rank) })
	ranked := make([]GuildChannel, 0, len(rows))
	for _, row := range rows {
		if channel, ok := byID[row.ChannelID]; ok {
			ranked = append(ranked, channel)
		}
	}
	return ranked
}

// spread seats the planned order on the positions already in use, raising the
// ones that repeat: equal positions would leave the order to the channel ids.
func spread(planned, shown []GuildChannel) []PositionMove {
	moves := []PositionMove{}
	position := shown[0].Position - 1
	for place, channel := range planned {
		position = max(shown[place].Position, position+1)
		if channel.Position != position {
			moves = append(moves, PositionMove{ID: channel.ID, Position: position})
		}
	}
	return moves
}
