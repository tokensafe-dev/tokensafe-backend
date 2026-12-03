package oumv

import (
	"net"
	"net/http"
	"os"
	"syscall"
	"testing"
	"time"
)

// TestServeWithShutdownDrainsOnSignal pins the graceful-shutdown path: a signal
// stops accepting, drains in-flight requests (up to the grace period) and
// returns nil so Serve's deferred DeleteDescriptor removes the descriptor file.
func TestServeWithShutdownDrainsOnSignal(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	defer ln.Close()

	srv := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	})}
	sigCh := make(chan os.Signal, 1)
	done := make(chan error, 1)
	go func() { done <- serveWithShutdown(srv, ln, sigCh) }()

	resp, err := http.Get("http://" + ln.Addr().String() + "/")
	if err != nil {
		t.Fatalf("request before signal: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusNoContent {
		t.Fatalf("status = %d, want 204", resp.StatusCode)
	}

	sigCh <- syscall.SIGTERM
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("serveWithShutdown returned %v on signal, want nil", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("serveWithShutdown did not return after the signal")
	}

	// Shutdown closed the listener: new connections must be refused.
	if _, err := http.Get("http://" + ln.Addr().String() + "/"); err == nil {
		t.Fatal("server still accepting after shutdown")
	}
}
