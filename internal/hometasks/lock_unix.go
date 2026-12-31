//go:build !windows

package hometasks

import (
	"os"
	"path/filepath"
	"syscall"
)

// lockStore takes the store's cross-process advisory lock (flock) and
// returns the release function. Concurrent gateway processes serialise on
// this; the lock file is created if missing.
func lockStore(home string) (func(), error) {
	if err := os.MkdirAll(filepath.Dir(lockPath(home)), 0o700); err != nil {
		return nil, errf("creating lock dir: %v", err)
	}
	f, err := os.OpenFile(lockPath(home), os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, errf("opening store lock: %v", err)
	}
	if err := syscall.Flock(int(f.Fd()), syscall.LOCK_EX); err != nil {
		f.Close()
		return nil, errf("locking task store: %v", err)
	}
	return func() {
		syscall.Flock(int(f.Fd()), syscall.LOCK_UN)
		f.Close()
	}, nil
}
