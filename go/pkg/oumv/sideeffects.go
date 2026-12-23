package oumv

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// ErrSideEffectBlocked is returned when a sandboxed verify blocks an outbound HTTP or broker call.
var ErrSideEffectBlocked = errors.New("OUMV_SIDE_EFFECT_BLOCKED: outbound side effect blocked by dry-run sandbox")

type sideEffectCtxKey struct{}

// SideEffectGuard records and enforces outbound side-effect policy for one verify context.
type SideEffectGuard struct {
	mu             sync.Mutex
	Mode           string
	AllowHosts     []string
	SandboxSession string
	Traceparent    string
	records        []protocol.SideEffectRecord
	blocked        bool
}

// WithSideEffectGuard attaches a side-effect guard to ctx.
func WithSideEffectGuard(ctx context.Context, policy *protocol.SideEffectPolicy, sandboxSession, traceparent string) (context.Context, *SideEffectGuard) {
	mode := "fail_closed"
	var allow []string
	if policy != nil {
		if m := strings.ToLower(strings.TrimSpace(policy.Mode)); m == "fail_closed" || m == "record_stub" || m == "allow" {
			mode = m
		}
		allow = append([]string(nil), policy.AllowHosts...)
	}
	g := &SideEffectGuard{
		Mode:           mode,
		AllowHosts:     allow,
		SandboxSession: strings.TrimSpace(sandboxSession),
		Traceparent:    strings.TrimSpace(traceparent),
	}
	return context.WithValue(ctx, sideEffectCtxKey{}, g), g
}

// SideEffectGuardFromContext retrieves the active guard, or nil when outside a guarded verify.
func SideEffectGuardFromContext(ctx context.Context) *SideEffectGuard {
	if ctx == nil {
		return nil
	}
	g, _ := ctx.Value(sideEffectCtxKey{}).(*SideEffectGuard)
	return g
}

// SideEffectsFromContext returns a snapshot of captured outbound side effects.
func SideEffectsFromContext(ctx context.Context) []protocol.SideEffectRecord {
	g := SideEffectGuardFromContext(ctx)
	if g == nil {
		return nil
	}
	return g.Records()
}

// SandboxSessionFromContext returns the active distributed sandbox session id.
func SandboxSessionFromContext(ctx context.Context) string {
	g := SideEffectGuardFromContext(ctx)
	if g == nil {
		return ""
	}
	return g.SandboxSession
}

// TraceparentFromContext returns the active W3C traceparent.
func TraceparentFromContext(ctx context.Context) string {
	g := SideEffectGuardFromContext(ctx)
	if g == nil {
		return ""
	}
	return g.Traceparent
}

// Records returns a copy of all captured side-effect records.
func (g *SideEffectGuard) Records() []protocol.SideEffectRecord {
	g.mu.Lock()
	defer g.mu.Unlock()
	if len(g.records) == 0 {
		return nil
	}
	out := make([]protocol.SideEffectRecord, len(g.records))
	copy(out, g.records)
	return out
}

// Blocked reports whether any call was blocked in fail_closed mode.
func (g *SideEffectGuard) Blocked() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.blocked
}

func (g *SideEffectGuard) record(rec protocol.SideEffectRecord) {
	g.mu.Lock()
	defer g.mu.Unlock()
	if rec.Action == "blocked" {
		g.blocked = true
	}
	g.records = append(g.records, rec)
}

func (g *SideEffectGuard) isHostAllowed(host string) bool {
	h := strings.ToLower(strings.TrimSpace(host))
	if h == "" {
		return false
	}
	bare := h
	if idx := strings.LastIndex(h, ":"); idx > 0 && !strings.Contains(h[idx:], "]") {
		bare = h[:idx]
	}
	bare = strings.Trim(bare, "[]")
	if bare == "127.0.0.1" || bare == "localhost" || bare == "::1" {
		return true
	}
	for _, a := range g.AllowHosts {
		al := strings.ToLower(strings.TrimSpace(a))
		if al == "" {
			continue
		}
		if h == al || bare == al {
			return true
		}
	}
	return false
}

// SandboxRoundTripper intercepts outbound net/http requests while a SideEffectGuard is in ctx.
type SandboxRoundTripper struct {
	Base http.RoundTripper
}

// NewSandboxRoundTripper wraps base (defaulting to http.DefaultTransport).
func NewSandboxRoundTripper(base http.RoundTripper) http.RoundTripper {
	if base == nil {
		base = http.DefaultTransport
	}
	return &SandboxRoundTripper{Base: base}
}

func (t *SandboxRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	g := SideEffectGuardFromContext(req.Context())
	if g == nil {
		return t.Base.RoundTrip(req)
	}
	target := req.URL.Host + req.URL.Path
	if g.isHostAllowed(req.URL.Host) {
		cloned := req.Clone(req.Context())
		if g.SandboxSession != "" {
			cloned.Header.Set("X-OUMV-Sandbox-Session", g.SandboxSession)
		}
		if g.Traceparent != "" {
			cloned.Header.Set("traceparent", g.Traceparent)
		}
		g.record(protocol.SideEffectRecord{
			Kind:   "http",
			Target: target,
			Method: req.Method,
			Action: "allowed",
		})
		return t.Base.RoundTrip(cloned)
	}
	switch g.Mode {
	case "allow":
		g.record(protocol.SideEffectRecord{
			Kind:   "http",
			Target: target,
			Method: req.Method,
			Action: "allowed",
		})
		return t.Base.RoundTrip(req)
	case "record_stub":
		g.record(protocol.SideEffectRecord{
			Kind:    "http",
			Target:  target,
			Method:  req.Method,
			Action:  "stubbed",
			Summary: "outbound HTTP stubbed by sandbox",
		})
		body := []byte(`{"oumv_stub":true}`)
		return &http.Response{
			StatusCode:    http.StatusOK,
			Status:        "200 OK",
			Header:        http.Header{"Content-Type": []string{"application/json"}, "X-OUMV-Stub": []string{"1"}},
			Body:          io.NopCloser(bytes.NewReader(body)),
			ContentLength: int64(len(body)),
			Request:       req,
		}, nil
	default:
		g.record(protocol.SideEffectRecord{
			Kind:    "http",
			Target:  target,
			Method:  req.Method,
			Action:  "blocked",
			Summary: "outbound HTTP blocked by fail_closed sandbox",
		})
		return nil, fmt.Errorf("%w: %s %s", ErrSideEffectBlocked, req.Method, target)
	}
}

// GuardBrokerPublish intercepts Kafka/RabbitMQ/NATS/SQS publish calls during dry-run.
func GuardBrokerPublish(ctx context.Context, broker, topic string) error {
	g := SideEffectGuardFromContext(ctx)
	if g == nil {
		return nil
	}
	target := broker + "://" + topic
	switch g.Mode {
	case "allow":
		g.record(protocol.SideEffectRecord{Kind: "broker", Target: target, Topic: topic, Action: "allowed"})
		return nil
	case "record_stub":
		g.record(protocol.SideEffectRecord{Kind: "broker", Target: target, Topic: topic, Action: "stubbed", Summary: "broker publish suppressed by sandbox"})
		return nil
	default:
		g.record(protocol.SideEffectRecord{Kind: "broker", Target: target, Topic: topic, Action: "blocked", Summary: "broker publish blocked by fail_closed sandbox"})
		return fmt.Errorf("%w: broker %s", ErrSideEffectBlocked, target)
	}
}
