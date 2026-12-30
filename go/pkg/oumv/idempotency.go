package oumv

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"sync"
	"time"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// §3 idempotency (wire 1.6.0, revised): a reused key replays only when the
// canonical request params are identical. A different payload under the same key
// is -32001 with data.reason=idempotency_key_reused, never a silent replay.
const (
	idempotencyCapacity = 1024
	idempotencyTTL      = time.Hour
)

type idempotencyEntry struct {
	paramsHash string
	result     *protocol.ApplyEditResult
	storedAt   time.Time
}

// idempotencyCache is a bounded, expiring store: at most idempotencyCapacity
// entries and nothing older than idempotencyTTL. Without a bound the map grew
// with every distinct key a session ever sent.
type idempotencyFlight struct {
	mu   sync.Mutex
	refs int
}

type idempotencyCache struct {
	mu       sync.Mutex
	max      int
	ttl      time.Duration
	keys     []string // insertion order, oldest first
	data     map[string]idempotencyEntry
	inflight map[string]*idempotencyFlight
}

func newIdempotencyCache() *idempotencyCache {
	return &idempotencyCache{
		max:      idempotencyCapacity,
		ttl:      idempotencyTTL,
		data:     make(map[string]idempotencyEntry),
		inflight: make(map[string]*idempotencyFlight),
	}
}

// lockKey serializes concurrent calls sharing the same sessionID:idempotencyKey
// without holding the cache mutex during file I/O. Distinct keys remain parallel.
func (c *idempotencyCache) lockKey(key string) func() {
	c.mu.Lock()
	flight := c.inflight[key]
	if flight == nil {
		flight = &idempotencyFlight{}
		c.inflight[key] = flight
	}
	flight.refs++
	c.mu.Unlock()

	flight.mu.Lock()
	return func() {
		flight.mu.Unlock()
		c.mu.Lock()
		flight.refs--
		if flight.refs == 0 && c.inflight[key] == flight {
			delete(c.inflight, key)
		}
		c.mu.Unlock()
	}
}

func (c *idempotencyCache) get(key string) (idempotencyEntry, bool) {
	c.mu.Lock()
	defer c.mu.Unlock()
	entry, ok := c.data[key]
	if !ok {
		return idempotencyEntry{}, false
	}
	if time.Since(entry.storedAt) > c.ttl {
		delete(c.data, key)
		return idempotencyEntry{}, false
	}
	return entry, true
}

func (c *idempotencyCache) put(key string, entry idempotencyEntry) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if _, exists := c.data[key]; !exists {
		c.keys = append(c.keys, key)
	}
	entry.storedAt = time.Now()
	c.data[key] = entry
	c.evictLocked(entry.storedAt)
}

// evictLocked drops expired heads and then the oldest entries over capacity.
func (c *idempotencyCache) evictLocked(now time.Time) {
	for len(c.keys) > 0 {
		head := c.keys[0]
		existing, ok := c.data[head]
		if ok && now.Sub(existing.storedAt) <= c.ttl && len(c.data) <= c.max {
			return
		}
		c.keys = c.keys[1:]
		if ok {
			delete(c.data, head)
		}
	}
}

// canonicalApplyEditParams hashes the mutation-defining params, excluding the
// correlation fields a retry may legitimately change (session, request id,
// timeout) and the key itself.
func canonicalApplyEditParams(params *protocol.ApplyEditParams) string {
	if params == nil {
		return ""
	}
	canonical := *params
	canonical.SessionID = ""
	canonical.RequestID = ""
	canonical.TimeoutMs = 0
	canonical.IdempotencyKey = ""
	data, err := json.Marshal(canonical)
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}
