package modelaccounts

import (
	"cmp"
	"slices"
	"strconv"
	"strings"
	"testing"
)

const wallCategory = "900"

// shownAfter applies the moves and returns the category's channel ids in the
// order Discord shows them. It does not use the planner's own sorting.
func shownAfter(t *testing.T, channels []GuildChannel, moves []PositionMove) []string {
	t.Helper()
	position := map[string]int{}
	ids := []int{}
	for _, channel := range channels {
		if channel.ParentID != wallCategory {
			continue
		}
		id, err := strconv.Atoi(channel.ID)
		if err != nil {
			t.Fatal(err)
		}
		ids = append(ids, id)
		position[channel.ID] = channel.Position
	}
	for _, move := range moves {
		if _, inCategory := position[move.ID]; !inCategory {
			t.Fatalf("moved %s, which is not in the category", move.ID)
		}
		position[move.ID] = move.Position
	}
	slices.SortFunc(ids, func(a, b int) int {
		return cmp.Or(cmp.Compare(position[strconv.Itoa(a)], position[strconv.Itoa(b)]), cmp.Compare(a, b))
	})
	shown := []string{}
	for _, id := range ids {
		shown = append(shown, strconv.Itoa(id))
	}
	return shown
}

func TestWallMoves(t *testing.T) {
	in := func(id string, position int) GuildChannel {
		return GuildChannel{ID: id, ParentID: wallCategory, Position: position}
	}
	elsewhere := func(id string, position int) GuildChannel {
		return GuildChannel{ID: id, ParentID: "800", Position: position}
	}
	for _, tc := range []struct {
		name     string
		rows     []WallRow
		channels []GuildChannel
		want     []PositionMove
	}{
		{
			name:     "distinct positions are reused",
			rows:     []WallRow{{"11", 7}, {"12", 1}, {"13", 3}},
			channels: []GuildChannel{in("11", 10), in("12", 11), in("13", 15)},
			want:     []PositionMove{{"12", 10}, {"13", 11}, {"11", 15}},
		},
		{
			name:     "repeated positions are raised, later free ones kept",
			rows:     []WallRow{{"11", 2}, {"12", 1}, {"13", 3}},
			channels: []GuildChannel{in("11", 4), in("12", 4), in("13", 9)},
			want:     []PositionMove{{"11", 5}},
		},
		{
			name:     "ids compare as numbers, not text",
			rows:     []WallRow{{"99", 1}, {"100", 2}},
			channels: []GuildChannel{in("100", 0), in("99", 0)},
			want:     []PositionMove{},
		},
		{
			name:     "a channel between the rows keeps its place",
			rows:     []WallRow{{"11", 2}, {"13", 1}},
			channels: []GuildChannel{in("11", 0), in("12", 1), in("13", 2)},
			want:     []PositionMove{{"13", 0}, {"11", 2}},
		},
		{
			name:     "a row dragged out of the category stays there",
			rows:     []WallRow{{"11", 3}, {"12", 2}, {"13", 1}},
			channels: []GuildChannel{in("11", 0), elsewhere("12", 1), in("13", 2), elsewhere("14", 0)},
			want:     []PositionMove{{"13", 0}, {"11", 2}},
		},
		{
			name:     "nothing to sort beside a row dragged out",
			rows:     []WallRow{{"11", 2}, {"12", 1}},
			channels: []GuildChannel{in("11", 5), elsewhere("12", 7)},
			want:     []PositionMove{},
		},
		{
			name:     "live wall: 34% in 45h is listed before 40% in 76h",
			rows:     []WallRow{{"11", -0.88}, {"12", -0.82}, {"14", -1.27}, {"13", -0.99}, {"15", 1e9}},
			channels: []GuildChannel{in("11", 0), in("12", 0), in("13", 1), in("14", 1), in("15", 2)},
			want:     []PositionMove{{"14", 0}, {"11", 2}, {"12", 3}, {"15", 4}},
		},
		{
			name:     "low quota goes last",
			rows:     []WallRow{{"11", 1e9 - 0.01}, {"12", -0.1}, {"13", -0.2}},
			channels: []GuildChannel{in("11", 0), in("12", 0), in("13", 0)},
			want:     []PositionMove{{"12", 1}, {"11", 2}},
		},
		{
			name:     "equal ranks take the request order",
			rows:     []WallRow{{"12", 5}, {"11", 5}, {"13", 5}},
			channels: []GuildChannel{in("11", 4), in("12", 4), in("13", 4)},
			want:     []PositionMove{{"11", 5}, {"13", 6}},
		},
		{
			name:     "equal ranks already in the request order stay",
			rows:     []WallRow{{"11", 5}, {"12", 5}, {"13", 5}},
			channels: []GuildChannel{in("11", 1), in("12", 2), in("13", 3)},
			want:     []PositionMove{},
		},
		{
			name:     "other channels on a shared position keep their order",
			rows:     []WallRow{{"11", 2}, {"20", 1}},
			channels: []GuildChannel{in("11", 0), in("15", 0), in("16", 0), in("20", 0)},
			want:     []PositionMove{{"15", 1}, {"16", 2}, {"11", 3}},
		},
		{
			name:     "no rows, nothing to move",
			channels: []GuildChannel{in("11", 0), in("12", 0)},
			want:     []PositionMove{},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			moves, err := WallRequest{CategoryID: wallCategory, Rows: tc.rows, Channels: tc.channels}.Moves()
			if err != nil {
				t.Fatal(err)
			}
			if moves == nil || !slices.Equal(moves, tc.want) {
				t.Fatalf("moves = %#v, want %#v", moves, tc.want)
			}
		})
	}
}

func TestWallMovesRejectsRowsWithoutTheirOwnChannel(t *testing.T) {
	channels := []GuildChannel{{ID: "11", ParentID: wallCategory}}
	for name, rows := range map[string][]WallRow{
		"deleted channel":         {{"11", 1}, {"12", 2}},
		"two rows on one channel": {{"11", 1}, {"11", 2}},
	} {
		moves, err := WallRequest{CategoryID: wallCategory, Rows: rows, Channels: channels}.Moves()
		if err == nil || err.Error() != "expected 2 quota voice channels in guild, found 1" || moves != nil {
			t.Errorf("%s: moves = %v, err = %v", name, moves, err)
		}
	}
}

// Every layout of five channels on three positions, for every ranking of the
// three that are quota rows, equal ranks included. Ids 9 and 10 differ in
// length, so text order and numeric order disagree.
func TestWallMovesHoldsForEveryLayout(t *testing.T) {
	ids := []string{"9", "10", "11", "12", "13"}
	rowIDs := []string{"13", "10", "9"} // also the order that settles equal ranks
	const positions, ranks = 3, 3
	digits := func(n, base, count int) []int {
		out := make([]int, count)
		for i := range out {
			out[i], n = n%base, n/base
		}
		return out
	}
	for layout := range 243 { // positions^len(ids)
		channels := []GuildChannel{}
		for i, position := range digits(layout, positions, len(ids)) {
			channels = append(channels, GuildChannel{ID: ids[i], ParentID: wallCategory, Position: position})
		}
		before := shownAfter(t, channels, nil)
		for ranking := range 27 { // ranks^len(rowIDs)
			rows := []WallRow{}
			for i, rank := range digits(ranking, ranks, len(rowIDs)) {
				rows = append(rows, WallRow{ChannelID: rowIDs[i], Rank: float64(rank)})
			}
			wanted := []string{}
			for rank := range ranks {
				for _, row := range rows {
					if row.Rank == float64(rank) {
						wanted = append(wanted, row.ChannelID)
					}
				}
			}
			want := slices.Clone(before)
			for i, id := range want {
				if slices.Contains(rowIDs, id) {
					want[i], wanted = wanted[0], wanted[1:]
				}
			}

			moves, err := WallRequest{CategoryID: wallCategory, Rows: rows, Channels: channels}.Moves()
			if err != nil {
				t.Fatal(err)
			}
			if got := shownAfter(t, channels, moves); !slices.Equal(got, want) {
				t.Fatalf("channels %v, rows %v: shown %s, want %s", channels, rows, strings.Join(got, " "), strings.Join(want, " "))
			}
			if slices.Equal(before, want) != (len(moves) == 0) {
				t.Fatalf("channels %v, rows %v: shown %v, want %v, moves %v", channels, rows, before, want, moves)
			}
		}
	}
}
