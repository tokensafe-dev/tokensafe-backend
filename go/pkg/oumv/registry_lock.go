package oumv

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const (
	// registryLockStaleAfter is how long a lock file may sit untouched before a
	// waiter assumes its holder died mid-write (SIGKILL) and steals it.
	registryLockStaleAfter = 10 * time.Second
	fileLockStaleAfter     = 60 * time.Second
	reclaimGuardStaleAfter = 5 * time.Second
	emptyLockGrace         = 2 * time.Second
	registryLockPoll       = 10 * time.Millisecond
	registryLockTimeout    = 30 * time.Second
	fileLockTimeout        = 5 * time.Second
)

type lockMetadata struct {
	PID       int    `json:"pid"`
	StartedAt int64  `json:"startedAt"`
	Token     string `json:"token"`
}

func randomLockToken() string {
	buf := make([]byte, 16)
	if _, err := rand.Read(buf); err != nil {
		return fmt.Sprintf("%d-%d", os.Getpid(), time.Now().UnixNano())
	}
	return hex.EncodeToString(buf)
}

func tokensafeHomeDir() string {
	if configured := strings.TrimSpace(os.Getenv("TOKENSAFE_HOME")); configured != "" {
		if abs, err := filepath.Abs(configured); err == nil {
			return abs
		}
		return configured
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return filepath.Join(os.TempDir(), ".tokensafe")
	}
	return filepath.Join(home, ".tokensafe")
}

// lockPathForFile returns the canonical cross-language lock path:
// $TOKENSAFE_HOME/locks/<sha256(realpath(abs))[:16]>.lock
func lockPathForFile(filePath string) string {
	abs, err := filepath.Abs(filePath)
	if err != nil {
		abs = filepath.Clean(filePath)
	}
	canonical := abs
	if resolved, rErr := resolveRealPath(abs); rErr == nil {
		canonical = resolved
	}
	sum := sha256.Sum256([]byte(canonical))
	key := hex.EncodeToString(sum[:])[:16]
	return filepath.Join(tokensafeHomeDir(), "locks", key+".lock")
}

func readLockMetadata(lockPath string) *lockMetadata {
	raw, err := os.ReadFile(lockPath)
	if err != nil {
		return nil
	}
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" {
		return nil
	}
	var meta lockMetadata
	if err := json.Unmarshal([]byte(trimmed), &meta); err != nil {
		return nil
	}
	return &meta
}

func isLockStale(lockPath string, staleAfter time.Duration) bool {
	info, err := os.Stat(lockPath)
	if err != nil {
		return false
	}
	if meta := readLockMetadata(lockPath); meta != nil {
		if meta.PID > 0 && !processAlive(meta.PID) {
			return true
		}
		if meta.StartedAt > 0 && time.Since(time.UnixMilli(meta.StartedAt)) > staleAfter {
			return true
		}
		return false
	}
	// Empty, partial, or legacy non-JSON lock file: wait past a grace window so a live creator is never evicted.
	grace := staleAfter
	if grace < emptyLockGrace {
		grace = emptyLockGrace
	}
	return time.Since(info.ModTime()) > grace
}

func releaseIfOwner(lockPath, token string) {
	meta := readLockMetadata(lockPath)
	if meta == nil || meta.Token == "" || meta.Token == token {
		_ = os.Remove(lockPath)
	}
}

func tryAcquireReclaimGuard(reclaimPath string) *os.File {
	f, err := os.OpenFile(reclaimPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err == nil {
		return f
	}
	if !os.IsExist(err) {
		return nil
	}
	if info, statErr := os.Stat(reclaimPath); statErr == nil && time.Since(info.ModTime()) > reclaimGuardStaleAfter {
		_ = os.Remove(reclaimPath)
		if f2, err2 := os.OpenFile(reclaimPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600); err2 == nil {
			return f2
		}
	}
	return nil
}

func tryReclaimStaleLock(lockPath string, staleAfter time.Duration) bool {
	if !isLockStale(lockPath, staleAfter) {
		return false
	}
	reclaimPath := lockPath + ".reclaim"
	guard := tryAcquireReclaimGuard(reclaimPath)
	if guard == nil {
		return false
	}
	defer func() {
		_ = guard.Close()
		_ = os.Remove(reclaimPath)
	}()
	if _, err := os.Stat(lockPath); os.IsNotExist(err) {
		return true
	}
	if !isLockStale(lockPath, staleAfter) {
		return false
	}
	return os.Remove(lockPath) == nil
}

func acquireLockFile(lockPath string, timeout, staleAfter time.Duration) (func(), error) {
	if err := os.MkdirAll(filepath.Dir(lockPath), 0o700); err != nil {
		return nil, err
	}
	token := randomLockToken()
	metaBytes, _ := json.Marshal(lockMetadata{
		PID:       os.Getpid(),
		StartedAt: time.Now().UnixMilli(),
		Token:     token,
	})
	deadline := time.Now().Add(timeout)
	for {
		file, err := os.OpenFile(lockPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
		if err == nil {
			_, _ = file.Write(metaBytes)
			_ = file.Close()
			var released bool
			return func() {
				if released {
					return
				}
				released = true
				releaseIfOwner(lockPath, token)
			}, nil
		}
		if !os.IsExist(err) {
			return nil, err
		}
		if tryReclaimStaleLock(lockPath, staleAfter) {
			continue
		}
		if time.Now().After(deadline) {
			return nil, fmt.Errorf("timed out waiting for lock %s", lockPath)
		}
		time.Sleep(registryLockPoll)
	}
}

// AcquireFileLock takes the canonical cross-language O_EXCL lock guarding edits
// to targetPath under $TOKENSAFE_HOME/locks/<sha256(realpath(abs))[:16]>.lock.
func AcquireFileLock(targetPath string) (func(), error) {
	return acquireLockFile(lockPathForFile(targetPath), fileLockTimeout, fileLockStaleAfter)
}

// lockRegistry takes the cross-process lock guarding the discovery registry
// read-modify-write cycle. It returns the release function.
func lockRegistry(path string) (func(), error) {
	return acquireLockFile(path+".lock", registryLockTimeout, registryLockStaleAfter)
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
