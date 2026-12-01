package transport

import (
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// EventStream is the minimal runtime surface the SSE handler needs: a bounded
// event log with monotonic ids, which is what `Last-Event-ID` replays from
// (spec §2.3). Trace and state events share one id space.
type EventStream interface {
	EventsSince(lastID uint64) []protocol.StreamEvent
}

// SSEOptions configures the event stream.
type SSEOptions struct {
	Heartbeat time.Duration // default 15s; tests use ~20ms
	Poll      time.Duration // default 300ms
	// Auth, when enabled, refuses an unauthenticated connection with 401 + -32007
	// before the stream opens (§12: an authenticated binding protects SSE too).
	Auth *Authorizer
	// WriteTimeout bounds one write to a slow consumer (§2.3): a client that stops
	// reading is disconnected instead of pinning the goroutine forever. Default 10s.
	WriteTimeout time.Duration
	// Origin is the shared cross-site guard (Origin + Host checks). The zero value
	// is the safe default: loopback origins/hosts only. An enabled Auth marks the
	// token as configured, which skips the Host check.
	Origin OriginPolicy
}

// NewSSEHandler implements the optional SSE binding from spec §2.3:
//
//	GET /__oumv/events  →  text/event-stream
//	event: trace      (oumv/observe L4 entries)
//	event: state      (a resource changed through applyEdit)
//	event: heartbeat  (keeps proxies from closing the stream; no id)
//
// Every trace/state event carries `id: <monotonic sequence>`; reconnecting with
// `Last-Event-ID` replays everything after it. `?since=<RFC3339>` stays as a
// timestamp fallback for clients that predate the id cursor.
func NewSSEHandler(stream EventStream, opts ...SSEOptions) http.Handler {
	opt := SSEOptions{Heartbeat: 15 * time.Second, Poll: 300 * time.Millisecond, WriteTimeout: 10 * time.Second}
	if len(opts) > 0 {
		opt.Auth = opts[0].Auth
		opt.Origin = opts[0].Origin
		if opts[0].Heartbeat > 0 {
			opt.Heartbeat = opts[0].Heartbeat
		}
		if opts[0].Poll > 0 {
			opt.Poll = opts[0].Poll
		}
		if opts[0].WriteTimeout > 0 {
			opt.WriteTimeout = opts[0].WriteTimeout
		}
	}

	policy := opt.Origin
	if opt.Auth.Enabled() {
		policy.TokenConfigured = true
	}

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			http.Error(w, "SSE requires GET", http.StatusMethodNotAllowed)
			return
		}
		decision, ok := policy.Guard(w, r)
		if !ok {
			return
		}
		w.Header().Add("Vary", "Origin")
		if decision.AllowOrigin != "" {
			w.Header().Set("Access-Control-Allow-Origin", decision.AllowOrigin)
		}
		if opt.Auth != nil && !opt.Auth.Authorized(r) {
			opt.Auth.Refuse(w)
			return
		}
		if !opt.Auth.PeerAllowed(r) {
			RefusePeer(w)
			return
		}
		flusher, ok := w.(http.Flusher)
		if !ok {
			http.Error(w, "streaming unsupported", http.StatusInternalServerError)
			return
		}

		controller := http.NewResponseController(w)
		write := func(chunk string) error {
			// §2.3: a slow consumer must not pin this handler forever.
			_ = controller.SetWriteDeadline(time.Now().Add(opt.WriteTimeout))
			_, err := w.Write([]byte(chunk))
			return err
		}

		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-cache")
		w.Header().Set("Connection", "keep-alive")
		w.Header().Set("X-Accel-Buffering", "no")
		w.WriteHeader(http.StatusOK)

		lastID := uint64(0)
		if raw := strings.TrimSpace(r.Header.Get("Last-Event-ID")); raw != "" {
			if parsed, err := strconv.ParseUint(raw, 10, 64); err == nil {
				lastID = parsed
			}
		} else if raw := strings.TrimSpace(r.URL.Query().Get("since")); raw != "" {
			if since, err := time.Parse(time.RFC3339Nano, raw); err == nil && stream != nil {
				for _, event := range stream.EventsSince(0) {
					if event.Timestamp.After(since) {
						lastID = event.ID - 1
						break
					}
				}
			}
		}

		writeEvents := func() bool {
			if stream == nil {
				return true
			}
			for _, event := range stream.EventsSince(lastID) {
				if err := write("id: " + strconv.FormatUint(event.ID, 10) + "\n"); err != nil {
					return false
				}
				if err := write("event: " + event.Type + "\n"); err != nil {
					return false
				}
				if err := write("data: " + string(event.Data) + "\n\n"); err != nil {
					return false
				}
				lastID = event.ID
			}
			flusher.Flush()
			return true
		}

		if err := write(": connected\n\n"); err != nil {
			return
		}
		flusher.Flush()
		if !writeEvents() {
			return
		}

		heartbeat := time.NewTicker(opt.Heartbeat)
		poll := time.NewTicker(opt.Poll)
		defer heartbeat.Stop()
		defer poll.Stop()

		for {
			select {
			case <-r.Context().Done():
				return
			case <-heartbeat.C:
				if err := write("event: heartbeat\ndata: " + strconv.Quote(time.Now().UTC().Format(time.RFC3339Nano)) + "\n\n"); err != nil {
					return
				}
				flusher.Flush()
			case <-poll.C:
				if !writeEvents() {
					return
				}
			}
		}
	})
}
