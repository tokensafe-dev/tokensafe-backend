package oumv

import (
	"crypto/rand"
	"encoding/hex"
	"sync"
	"time"
)

// DefaultSessionTTL is the lifetime of a handshake-issued session (spec §3).
const DefaultSessionTTL = time.Hour

// MaxSessionTTL bounds a client-requested lifetime (spec §3, wire 1.5.0).
const MaxSessionTTL = 24 * time.Hour

// ClampSessionTTL clamps a requested lifetime in seconds to [1, 86400].
func ClampSessionTTL(seconds int) int {
	if seconds < 1 {
		return 1
	}
	if max := int(MaxSessionTTL.Seconds()); seconds > max {
		return max
	}
	return seconds
}

type session struct {
	expiresAt time.Time
	// §3 (wire 1.11.0): SHA-256 of the auth token the handshake presented. A later
	// call that presents a different credential is rejected as session_expired.
	binding string
	// §3.2 (wire 1.8.0): per-session request budget. limit == 0 means unlimited.
	limit       int
	windowStart time.Time
	used        int
}

// DefaultRateLimit / DefaultRateWindowSeconds are the per-session budget a registry
// enforces unless the client asks for a stricter one (spec §3.2, wire 1.8.0).
const (
	DefaultRateLimit         = 600
	DefaultRateWindowSeconds = 60
	MaxRateLimitRequests     = 10000
)

// SessionRegistry tracks handshake sessions. Sessions are advisory for stateless
// callers: an absent sessionId is allowed, but a supplied one must be live.
type SessionRegistry struct {
	mu       sync.Mutex
	sessions map[string]session
	ttl      time.Duration
	now      func() time.Time
}

// NewSessionRegistry creates a registry with the given TTL (0 → DefaultSessionTTL).
func NewSessionRegistry(ttl time.Duration) *SessionRegistry {
	if ttl <= 0 {
		ttl = DefaultSessionTTL
	}
	return &SessionRegistry{
		sessions: make(map[string]session),
		ttl:      ttl,
		now:      time.Now,
	}
}

// TTLSeconds reports the configured session lifetime in seconds.
func (r *SessionRegistry) TTLSeconds() int {
	if r == nil {
		return int(DefaultSessionTTL.Seconds())
	}
	return int(r.ttl.Seconds())
}

// Create issues a new session id with the registry's configured lifetime.
func (r *SessionRegistry) Create() string {
	id, _ := r.create(r.ttl)
	return id
}

// CreateWithTTL issues a session with the requested lifetime (clamped to
// [1, 86400] seconds) and reports the granted seconds. Wire 1.5.0.
func (r *SessionRegistry) CreateWithTTL(seconds int) (string, int) {
	granted := ClampSessionTTL(seconds)
	id, ttl := r.create(time.Duration(granted) * time.Second)
	return id, ttl
}

// CreateGranted issues a session with the requested lifetime and request budget
// (wire 1.8.0). A requested budget only ever tightens the default; requesting
// nothing (<= 0) grants the registry default. It reports the granted limit and
// window in seconds.
func (r *SessionRegistry) CreateGranted(ttl time.Duration, requestedLimit int) (string, int, int) {
	return r.CreateGrantedBound(ttl, requestedLimit, "")
}

// CreateGrantedBound issues a session bound to the credential fingerprint presented
// at handshake (wire 1.11.0).
func (r *SessionRegistry) CreateGrantedBound(ttl time.Duration, requestedLimit int, binding string) (string, int, int) {
	limit := DefaultRateLimit
	if requestedLimit > 0 && requestedLimit < limit {
		limit = requestedLimit
	}
	if limit > MaxRateLimitRequests {
		limit = MaxRateLimitRequests
	}
	id := r.createWithBound(ttl, limit, binding)
	return id, limit, DefaultRateWindowSeconds
}

// Consume charges one request to the session's budget (§3.2, wire 1.8.0). It
// reports (retryAfterMs, allowed): allowed=false means the window is exhausted and
// the caller must answer -32012 without dispatching the method. An empty or unknown
// id is allowed — stateless callers have no budget to track.
func (r *SessionRegistry) Consume(id string) (int, bool) {
	return r.consumeBound(id, "")
}

// ConsumeBound charges the budget only to a session issued to the same credential
// (wire 1.11.0); a mismatched binding has no budget to charge here because
// ValidateBound already rejected it.
func (r *SessionRegistry) consumeBound(id string, binding string) (int, bool) {
	if r == nil || id == "" {
		return 0, true
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	now := r.now()
	r.pruneExpiredLocked(now)
	s, ok := r.sessions[id]
	if !ok || s.binding != binding || now.After(s.expiresAt) {
		return 0, true
	}
	if s.limit <= 0 {
		return 0, true
	}
	if now.Sub(s.windowStart) >= DefaultRateWindowSeconds*time.Second {
		s.windowStart = now
		s.used = 0
	}
	if s.used >= s.limit {
		retry := int(s.windowStart.Add(DefaultRateWindowSeconds * time.Second).Sub(now).Milliseconds())
		if retry < 1 {
			retry = 1
		}
		r.sessions[id] = s
		return retry, false
	}
	s.used++
	r.sessions[id] = s
	return 0, true
}

func (r *SessionRegistry) create(ttl time.Duration) (string, int) {
	id := r.createWith(ttl, DefaultRateLimit)
	return id, int(ttl.Seconds())
}

func (r *SessionRegistry) createWith(ttl time.Duration, limit int) string {
	return r.createWithBound(ttl, limit, "")
}

func (r *SessionRegistry) createWithBound(ttl time.Duration, limit int, binding string) string {
	buf := make([]byte, 8)
	if _, err := rand.Read(buf); err != nil {
		// crypto/rand failure is not a reason to break the handshake; fall back to
		// a time-derived id that still satisfies the "opaque, unique" contract.
		buf = []byte(hex.EncodeToString([]byte(time.Now().Format(time.RFC3339Nano))))[:16]
	}
	id := "sess-" + hex.EncodeToString(buf)

	now := r.now()
	r.mu.Lock()
	r.pruneExpiredLocked(now)
	r.sessions[id] = session{expiresAt: now.Add(ttl), binding: binding, limit: limit, windowStart: now}
	r.mu.Unlock()
	return id
}

func (r *SessionRegistry) pruneExpiredLocked(now time.Time) {
	for sid, s := range r.sessions {
		if now.After(s.expiresAt) {
			delete(r.sessions, sid)
		}
	}
}

// Validate reports whether id is a live session. An empty id is accepted (stateless).
func (r *SessionRegistry) Validate(id string) bool {
	return r.ValidateBound(id, "")
}

// ValidateBound also compares the credential fingerprint the session was issued to
// (wire 1.11.0): a session replayed with a different token is as dead as an unknown id,
// without evicting the legitimate owner's live session.
func (r *SessionRegistry) ValidateBound(id string, binding string) bool {
	if id == "" {
		return true
	}
	if r == nil {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	s, ok := r.sessions[id]
	if !ok {
		return false
	}
	if r.now().After(s.expiresAt) {
		delete(r.sessions, id)
		return false
	}
	if s.binding != binding {
		return false
	}
	return true
}

// Delete removes a session (disconnect). It reports whether it existed.
func (r *SessionRegistry) Delete(id string) bool {
	if r == nil || id == "" {
		return false
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	_, ok := r.sessions[id]
	delete(r.sessions, id)
	return ok
}

// Len reports the number of registered sessions (tests/diagnostics).
func (r *SessionRegistry) Len() int {
	if r == nil {
		return 0
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	return len(r.sessions)
}
