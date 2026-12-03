package oumv

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"strconv"
	"syscall"
	"time"
)

const (
	// registryLockStaleAfter is how long a lock file may sit untouched before a
	// waiter assumes its holder died mid-write (SIGKILL) and steals it.
	registryLockStaleAfter = 10 * time.Second
	registryLockPoll       = 5 * time.Millisecond
	registryLockTimeout    = 30 * time.Second
)

// lockRegistry takes the cross-process lock guarding the discovery registry
// read-modify-write cycle. It returns the release function.
//
// The lock is an O_EXCL file next to the registry, so unrelated workspaces (and
// unrelated profiles in one workspace) never serialize against each other.
func lockRegistry(path string) (func(), error) {
	lockPath := path + ".lock"
	deadline := time.Now().Add(registryLockTimeout)
	for {
		file, err := os.OpenFile(lockPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
		if err == nil {
			_, _ = fmt.Fprintf(file, "%d", os.Getpid())
			_ = file.Close()
			return func() { _ = os.Remove(lockPath) }, nil
		}
		if !os.IsExist(err) {
			return nil, err
		}
		if info, statErr := os.Stat(lockPath); statErr == nil && time.Since(info.ModTime()) > registryLockStaleAfter {
			// The holder died mid-write; a stale lock must not deadlock the next
			// writer forever.
			_ = os.Remove(lockPath)
			continue
		}
		if time.Now().After(deadline) {
			return nil, fmt.Errorf("timed out waiting for registry lock %s", lockPath)
		}
		time.Sleep(registryLockPoll)
	}
}

// dropStaleBackend removes a backend descriptor left behind by a dead process:
// on startup, a registry whose recorded pid no longer exists is stale (the
// holder was SIGKILLed and could not run its deferred DeleteDescriptor).
func dropStaleBackend(registry map[string]json.RawMessage) {
	if _, ok := registry["backend"]; !ok {
		return
	}
	rawPID, ok := registry["pid"]
	if !ok {
		return
	}
	pid, err := strconv.Atoi(string(rawPID))
	if err != nil || pid <= 0 || pid == os.Getpid() {
		return
	}
	if processAlive(pid) {
		return
	}
	delete(registry, "backend")
}

// processAlive reports whether pid names a live process. A permission error
// still means the process exists (it is just owned by someone else).
func processAlive(pid int) bool {
	proc, err := os.FindProcess(pid)
	if err != nil {
		return false
	}
	err = proc.Signal(syscall.Signal(0))
	if err == nil {
		return true
	}
	return errors.Is(err, syscall.EPERM)
}
