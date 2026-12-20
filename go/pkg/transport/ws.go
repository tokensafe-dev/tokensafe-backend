package transport

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"sync"
	"sync/atomic"
	"time"

	"github.com/gorilla/websocket"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// EventSubscriber is the runtime surface the WS handler needs to push
// server-initiated notifications (spec §2.4).
type EventSubscriber interface {
	SubscribeEvents() (<-chan protocol.StreamEvent, func())
}

// notificationMethod maps an event type to its JSON-RPC notification method.
var notificationMethod = map[string]string{
	"trace": "notifications/oumv.trace",
	"state": "notifications/oumv.state",
}

// WSOptions configures the optional WebSocket binding.
type WSOptions struct {
	// Auth, when enabled, refuses the upgrade with 401 before a socket exists
	// (§12: an authenticated binding protects WS too).
	Auth *Authorizer
	// Origin is the shared cross-site guard (Origin + Host checks), applied before
	// the 101. The zero value is the safe default: loopback origins/hosts only. An
	// enabled Auth marks the token as configured, which skips the Host check.
	Origin OriginPolicy
	// MaxBodyBytes caps each incoming WebSocket message (defaults to MaxBodyBytes).
	MaxBodyBytes int64
	// MaxConnections caps concurrent WebSocket connections (defaults to 64).
	MaxConnections int64
}

const (
	defaultMaxWSConnections = 64
	wsWriteTimeout          = 10 * time.Second
)

// NewWSHandler implements the optional WebSocket binding from spec §2.4:
// frames are JSON-RPC 2.0 objects, one message per frame; notifications (no id)
// get no response frame. After `oumv/handshake` the connection is bound to that
// sessionId and receives `notifications/oumv.trace` / `notifications/oumv.state`;
// closing the socket ends the session.
func NewWSHandler(dispatcher *Dispatcher, stream EventSubscriber, opts ...WSOptions) http.Handler {
	var opt WSOptions
	if len(opts) > 0 {
		opt = opts[0]
	}
	policy := opt.Origin
	if opt.Auth.Enabled() {
		policy.TokenConfigured = true
	}
	upgrader := websocket.Upgrader{
		ReadBufferSize:  4096,
		WriteBufferSize: 4096,
		// WebSocket has no CORS: the shared policy is enforced before Upgrade (so a
		// refusal is a plain 403) and again here as defense in depth.
		CheckOrigin: func(r *http.Request) bool { return policy.Check(r).Allowed },
	}

	maxConns := opt.MaxConnections
	if maxConns <= 0 {
		maxConns = defaultMaxWSConnections
	}
	var activeConns int64

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, ok := policy.Guard(w, r); !ok {
			return
		}
		if opt.Auth != nil && !opt.Auth.Authorized(r) {
			opt.Auth.Refuse(w)
			return
		}
		if !opt.Auth.PeerAllowed(r) {
			RefusePeer(w)
			return
		}
		if atomic.AddInt64(&activeConns, 1) > maxConns {
			atomic.AddInt64(&activeConns, -1)
			http.Error(w, "too many WebSocket connections", http.StatusServiceUnavailable)
			return
		}
		defer atomic.AddInt64(&activeConns, -1)
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		maxRead := opt.MaxBodyBytes
		if maxRead <= 0 {
			maxRead = MaxBodyBytes
		}
		conn.SetReadLimit(maxRead)
		defer func() { _ = conn.Close() }()

		var writeMu sync.Mutex
		write := func(payload []byte) error {
			writeMu.Lock()
			defer writeMu.Unlock()
			_ = conn.SetWriteDeadline(time.Now().Add(wsWriteTimeout))
			return conn.WriteMessage(websocket.TextMessage, payload)
		}

		// sessionId is written by the read loop after handshake and read by the
		// notifier goroutine, so it needs its own lock.
		var sessionMu sync.RWMutex
		sessionID := ""

		if stream != nil {
			events, unsubscribe := stream.SubscribeEvents()
			defer unsubscribe()
			go func() {
				for event := range events {
					method, ok := notificationMethod[event.Type]
					if !ok {
						continue
					}
					sessionMu.RLock()
					bound := sessionID
					sessionMu.RUnlock()
					if bound == "" {
						// Not a session yet: notifications start after handshake.
						continue
					}
					params := map[string]interface{}{}
					_ = json.Unmarshal(event.Data, &params)
					params["sessionId"] = bound
					frame, err := json.Marshal(map[string]interface{}{
						"jsonrpc": "2.0",
						"method":  method,
						"params":  params,
					})
					if err != nil {
						continue
					}
					if write(frame) != nil {
						return
					}
				}
			}()
		}

		// §3: a cancel must be able to interrupt the request it names. Frames that
		// are not cancels stay serialised per connection so their replies keep
		// arrival order; a cancel is dispatched as soon as every earlier frame is
		// registered, concurrently with the request in flight. HandleStarted fires
		// at registration, so the cancel never runs before the build it targets is
		// addressable.
		var orderMu sync.Mutex
		prevDone := make(chan struct{})
		close(prevDone)
		lastStarted := prevDone
		applyHandshake := func(resp *protocol.OumvResponse) {
			if resp == nil || resp.Result == nil {
				return
			}
			var handshake struct {
				SessionID string `json:"sessionId"`
			}
			if probeRaw, err := json.Marshal(resp.Result); err == nil && json.Unmarshal(probeRaw, &handshake) == nil && handshake.SessionID != "" {
				sessionMu.Lock()
				sessionID = handshake.SessionID
				sessionMu.Unlock()
			}
		}

		for {
			_, payload, err := conn.ReadMessage()
			if err != nil {
				break
			}
			frame := append([]byte(nil), payload...)

			var probe struct {
				ID     *json.RawMessage `json:"id"`
				Method string           `json:"method"`
			}
			_ = json.Unmarshal(frame, &probe)

			if probe.Method == protocol.MethodCancel {
				// Bypass the serial queue: run as soon as the previous frame has
				// registered its request, concurrently with that request.
				wait := lastStarted
				go func(raw []byte, id *json.RawMessage) {
					<-wait
					resp := dispatcher.Handle(context.Background(), raw)
					if id == nil {
						return
					}
					encoded, err := json.Marshal(resp)
					if err != nil {
						return
					}
					_ = write(encoded)
				}(frame, probe.ID)
				continue
			}

			orderMu.Lock()
			wait := prevDone
			done := make(chan struct{})
			prevDone = done
			started := make(chan struct{})
			lastStarted = started
			orderMu.Unlock()

			id := probe.ID
			trimmed := bytes.TrimSpace(frame)
			isBatch := len(trimmed) > 0 && trimmed[0] == '['
			go func(raw []byte, id *json.RawMessage, batch bool) {
				defer close(done)
				var startedOnce sync.Once
				fireStarted := func() { startedOnce.Do(func() { close(started) }) }
				// An early return (parse error, empty batch) must still release a
				// cancel waiting behind this frame.
				defer fireStarted()
				<-wait

				// §2.4 shares the §2.2 envelope rules: a batch frame answers an
				// array, notifications get no entry, an empty batch is one -32600.
				if batch {
					var items []json.RawMessage
					if err := json.Unmarshal(bytes.TrimSpace(raw), &items); err != nil {
						writeErrorFrame(write, protocol.ErrParseError, "Parse error: "+err.Error())
						return
					}
					if len(items) == 0 {
						writeErrorFrame(write, protocol.ErrInvalidRequest, "INVALID_REQUEST: empty batch")
						return
					}
					if len(items) > MaxBatchSize {
						writeErrorFrame(write, protocol.ErrInvalidRequest, "INVALID_REQUEST: batch exceeds maximum size")
						return
					}
					responses := make([]*protocol.OumvResponse, 0, len(items))
					for _, item := range items {
						var entry struct {
							ID *json.RawMessage `json:"id"`
						}
						_ = json.Unmarshal(item, &entry)
						resp := dispatcher.Handle(context.Background(), item)
						if entry.ID == nil {
							continue
						}
						responses = append(responses, resp)
					}
					if len(responses) == 0 {
						writeErrorFrame(write, protocol.ErrInvalidRequest, "INVALID_REQUEST: empty batch")
						return
					}
					encoded, err := json.Marshal(responses)
					if err != nil {
						return
					}
					_ = write(encoded)
					return
				}

				resp := dispatcher.HandleStarted(context.Background(), raw, fireStarted)
				if id == nil {
					return // notification: dispatched, never answered
				}
				encoded, err := json.Marshal(resp)
				if err != nil {
					return
				}
				if write(encoded) != nil {
					return
				}
				applyHandshake(resp)
			}(frame, id, isBatch)
		}

		sessionMu.RLock()
		bound := sessionID
		sessionMu.RUnlock()
		dispatcher.EndSession(bound)
	})
}

// writeErrorFrame writes one JSON-RPC error envelope over the socket.
func writeErrorFrame(write func([]byte) error, code int, message string) {
	resp := protocol.NewErrorResponse(nil, &protocol.OumvError{Code: code, Message: message})
	if raw, err := json.Marshal(resp); err == nil {
		_ = write(raw)
	}
}
