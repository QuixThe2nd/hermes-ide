package editrollback

// HandsOver reports whether a gateway passes an edit on to its successor
// instead of applying it. draining says that the gateway is about to stop and
// that a successor takes its messages.
//
// Only the process that runs a reply can stop it, so an edit made during a
// reply stays with that gateway, however far the successor has got. So does an
// edit whose author has been asked and agreed: the successor would ask again.
// The edited message itself is new work, which the successor runs in any case.
func HandsOver(draining, replying, confirmed bool) bool {
	return draining && !replying && !confirmed
}
