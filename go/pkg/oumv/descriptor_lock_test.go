package oumv

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"sync"
	"testing"
	"time"
)

// TestLockRegistrySerializesAndReleases pins the cross-process lock around the
// registry read-modify-write cycle.
func TestLockRegistrySerializesAndReleases(t *testing.T) {
	path := filepath.Join(t.TempDir(), "registry.json")
	unlock, err := lockRegistry(path)
	if err != nil {
		t.Fatalf("first lock: %v", err)
	}
	acquired := make(chan struct{})
	go func() {
		u, err := lockRegistry(path)
		if err != nil {
			t.Errorf("second lock: %v", err)
			return
		}
		// Release before signalling: the lock file exists only while held, so the
		// parent's Stat below must not race this unlink on another core.
		u()
		close(acquired)
	}()
	select {
	case <-acquired:
		t.Fatal("second lock acquired while the first was held")
	case <-time.After(150 * time.Millisecond):
	}
	unlock()
	select {
	case <-acquired:
	case <-time.After(2 * time.Second):
		t.Fatal("second lock did not acquire after release")
	}
	if _, err := os.Stat(path + ".lock"); !os.IsNotExist(err) {
		t.Fatalf("lock file still present after release (err %v)", err)
	}
}

// TestLockRegistryStealsStaleLock: a holder that died mid-write (SIGKILL) must
// not deadlock the next writer forever.
func TestLockRegistryStealsStaleLock(t *testing.T) {
	path := filepath.Join(t.TempDir(), "registry.json")
	if err := os.WriteFile(path+".lock", []byte("dead-holder"), 0o600); err != nil {
		t.Fatal(err)
	}
	old := time.Now().Add(-2 * time.Hour)
	if err := os.Chtimes(path+".lock", old, old); err != nil {
		t.Fatal(err)
	}
	unlock, err := lockRegistry(path)
	if err != nil {
		t.Fatalf("stale lock was not stolen: %v", err)
	}
	unlock()
}

// TestWriteDescriptorReplacesStaleBackend pins the SIGKILL recovery: a registry
// left behind by a dead process (stale token on disk) is replaced on the next
// startup of the same app.
func TestWriteDescriptorReplacesStaleBackend(t *testing.T) {
	t.Setenv("TOKENSAFE_HOME", t.TempDir())
	dir := t.TempDir()

	// A dead pid: the process exited, so the recorded holder is gone (SIGKILL).
	dead := exec.Command("true")
	if err := dead.Run(); err != nil {
		t.Fatalf("run true: %v", err)
	}

	path := DescriptorPath(dir)
	registry := map[string]json.RawMessage{
		"backend": json.RawMessage(`{"type":"backend","url":"http://stale","sessionToken":"old-secret"}`),
		"pid":     json.RawMessage(strconv.Itoa(dead.Process.Pid)),
	}
	raw, _ := json.Marshal(registry)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		t.Fatal(err)
	}

	rt := NewRuntime(Config{
		Name:         "stale-test",
		WorkspaceDir: dir,
		Runtime: &RuntimeConfig{
			Enabled:      true,
			Environment:  EnvDevelopment,
			WorkspaceDir: dir,
			Security:     SecurityConfig{AuthToken: "new-secret"},
		},
	})
	if _, err := rt.WriteDescriptor("http://127.0.0.1:9/__oumv/rpc"); err != nil {
		t.Fatalf("WriteDescriptor: %v", err)
	}
	after, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if string(after) == string(raw) {
		t.Fatal("stale registry was not replaced")
	}
	var fresh map[string]json.RawMessage
	if err := json.Unmarshal(after, &fresh); err != nil {
		t.Fatalf("registry is not valid JSON after replace: %v", err)
	}
	var backend Descriptor
	if err := json.Unmarshal(fresh["backend"], &backend); err != nil {
		t.Fatal(err)
	}
	if backend.SessionToken != "new-secret" {
		t.Fatalf("stale token %q survived startup", backend.SessionToken)
	}
	if string(fresh["pid"]) != strconv.Itoa(os.Getpid()) {
		t.Fatalf("registry pid = %s, want %d", fresh["pid"], os.Getpid())
	}
}

// TestDropStaleBackend keeps a live holder's entry and drops a dead one.
func TestDropStaleBackend(t *testing.T) {
	live := exec.Command("sleep", "5")
	if err := live.Start(); err != nil {
		t.Fatal(err)
	}
	defer live.Process.Kill()

	registry := map[string]json.RawMessage{
		"backend": json.RawMessage(`{"type":"backend"}`),
		"pid":     json.RawMessage(strconv.Itoa(live.Process.Pid)),
	}
	dropStaleBackend(registry)
	if _, ok := registry["backend"]; !ok {
		t.Fatal("live backend entry was dropped")
	}

	dead := exec.Command("true")
	if err := dead.Run(); err != nil {
		t.Fatal(err)
	}
	registry["pid"] = json.RawMessage(strconv.Itoa(dead.Process.Pid))
	dropStaleBackend(registry)
	if _, ok := registry["backend"]; ok {
		t.Fatal("stale backend entry survived")
	}
}

// TestConcurrentWriteDescriptorKeepsRegistryValid: concurrent mounts must never
// drop each other's profiles, corrupt the JSON, or leak lock/temp files.
func TestConcurrentWriteDescriptorKeepsRegistryValid(t *testing.T) {
	t.Setenv("TOKENSAFE_HOME", t.TempDir())
	dir := t.TempDir()

	var wg sync.WaitGroup
	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			rt := NewRuntime(Config{
				Name:         "conc",
				Version:      "0.0.1",
				WorkspaceDir: dir,
				Runtime: &RuntimeConfig{
					Enabled:      true,
					Environment:  EnvDevelopment,
					WorkspaceDir: dir,
				},
			})
			if _, err := rt.WriteDescriptor("http://127.0.0.1:1/__oumv/rpc"); err != nil {
				t.Errorf("WriteDescriptor %d: %v", i, err)
			}
		}(i)
	}
	wg.Wait()

	path := DescriptorPath(dir)
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("registry missing after concurrent writes: %v", err)
	}
	var registry map[string]json.RawMessage
	if err := json.Unmarshal(raw, &registry); err != nil {
		t.Fatalf("concurrent writes corrupted the registry: %v\n%s", err, raw)
	}
	if _, ok := registry["backend"]; !ok {
		t.Fatal("backend profile dropped by concurrent writes")
	}
	if _, err := os.Stat(path + ".lock"); !os.IsNotExist(err) {
		t.Fatalf("lock file leaked (err %v)", err)
	}
	leaked, err := filepath.Glob(filepath.Join(filepath.Dir(path), ".tokensafe-runtimes-*.tmp"))
	if err != nil || len(leaked) > 0 {
		t.Fatalf("temp files leaked: %v (err %v)", leaked, err)
	}
}
