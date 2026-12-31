//go:build windows

package hometasks

import (
	"os"
	"path/filepath"
	"syscall"
	"unsafe"
)

// kernel32 LockFileEx/UnlockFileEx via LazyDLL: golang.org/x/sys/windows
// would be the typed route, but this repo pins no third-party Go deps and
// syscall exposes no wrapper for these two calls.
var (
	kernel32       = syscall.NewLazyDLL("kernel32.dll")
	procLockFile   = kernel32.NewProc("LockFileEx")
	procUnlockFile = kernel32.NewProc("UnlockFileEx")
)

const lockfileExclusiveLock = 0x2

// lockStore takes the store's cross-process lock via LockFileEx and returns
// the release function.
func lockStore(home string) (func(), error) {
	if err := os.MkdirAll(filepath.Dir(lockPath(home)), 0o700); err != nil {
		return nil, errf("creating lock dir: %v", err)
	}
	f, err := os.OpenFile(lockPath(home), os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, errf("opening store lock: %v", err)
	}
	var overlapped syscall.Overlapped
	r1, _, errno := procLockFile.Call(
		uintptr(f.Fd()), lockfileExclusiveLock, 0, 1, 0,
		uintptr(unsafe.Pointer(&overlapped)))
	if r1 == 0 {
		f.Close()
		return nil, errf("locking task store: %v", errno)
	}
	return func() {
		procUnlockFile.Call(uintptr(f.Fd()), 0, 1, 0,
			uintptr(unsafe.Pointer(&overlapped)))
		f.Close()
	}, nil
}
