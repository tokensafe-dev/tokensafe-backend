package transport

import (
	"context"
	"errors"
	"net/http"
	"sync"
	"testing"
	"time"
)

// slowWriter blocks on Write until the deadline the handler sets fires, modelling
// a client that stopped reading.
type slowWriter struct {
	header http.Header
	once   sync.Once
	block  chan struct{}
}

func (w *slowWriter) Header() http.Header { return w.header }

func (w *slowWriter) WriteHeader(int) {}

func (w *slowWriter) SetWriteDeadline(deadline time.Time) error {
	w.once.Do(func() {
		go func() {
			time.Sleep(time.Until(deadline))
			close(w.block)
		}()
	})
	return nil
}

func (w *slowWriter) Write([]byte) (int, error) {
	<-w.block
	return 0, errors.New("write deadline exceeded")
}

func (w *slowWriter) Flush() {}

// TestSSEDisconnectsASlowConsumer proves the §2.3 bound: a client that stops
// reading is released by the write deadline instead of pinning the handler.
func TestSSEDisconnectsASlowConsumer(t *testing.T) {
	handler := NewSSEHandler(nil, SSEOptions{
		Heartbeat:    time.Hour,
		Poll:         time.Hour,
		WriteTimeout: 20 * time.Millisecond,
	})
	writer := &slowWriter{header: http.Header{}, block: make(chan struct{})}
	request, err := http.NewRequestWithContext(context.Background(), http.MethodGet, "/__oumv/events", nil)
	if err == nil {
		request.RemoteAddr = "127.0.0.1:12345"
	}
	if err != nil {
		t.Fatal(err)
	}
	request.Host = "127.0.0.1:8080" // the DNS-rebinding guard requires a loopback Host

	done := make(chan struct{})
	go func() {
		handler.ServeHTTP(writer, request)
		close(done)
	}()

	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("the SSE handler did not release a slow consumer")
	}
}
