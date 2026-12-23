package protocol

// ClientInfo describes the connected AI agent.
type ClientInfo struct {
	Name    string `json:"name"`
	Version string `json:"version"`
}

// RuntimeInfo describes the executing Go runtime adapter.
type RuntimeInfo struct {
	Name    string `json:"name"`
	Version string `json:"version"`
	// WorkspaceRoot is the realpath the runtime serves (§3, wire 1.10.0).
	WorkspaceRoot string `json:"workspaceRoot"`
}

// ObserveCapability defines supported observe levels and formats.
type ObserveCapability struct {
	Levels  []string `json:"levels"`            // ["L0", "L1", "L2", "L3", "L4"]
	Formats []string `json:"formats,omitempty"` // ["json", "yaml"]
}

// UnderstandCapability defines supported reasoning features. Field names are the
// §3.1 capability names; false values are omitted so the handshake never advertises
// (or even mentions) something the runtime does not implement.
type UnderstandCapability struct {
	Causality      bool `json:"causality"`
	SignalsGraph   bool `json:"signalsGraph,omitempty"`
	ImpactAnalysis bool `json:"impactAnalysis,omitempty"`
	TypeGraph      bool `json:"typeGraph,omitempty"`
}

// MutateCapability defines supported mutation safeguards.
type MutateCapability struct {
	OCC         bool `json:"occ"`
	SyntaxGuard bool `json:"syntaxGuard"`
	// MultiFile advertises the atomic batch envelope (wire 1.5.0).
	MultiFile bool `json:"multiFile,omitempty"`
	// Preview advertises the §4.4 dry-run `oumv/previewEdit` (wire 1.6.0).
	Preview bool `json:"preview,omitempty"`
	// InlineVerify advertises `applyEdit.verify` (wire 1.7.0): the edit and its
	// verification run in the same call. Off whenever applyEdit is not registered.
	InlineVerify bool `json:"inlineVerify,omitempty"`
	// Not implemented: kept off the wire entirely (schema forbids unknown fields).
	TypeGuard bool `json:"-"`
}

// SessionCapability defines the session-lifecycle features (wire 1.5.0/1.6.0).
type SessionCapability struct {
	// TTLSeconds is true when the handshake honours a client-requested
	// `sessionTtlSeconds` and echoes the granted lifetime as `ttlSeconds`.
	TTLSeconds bool `json:"ttlSeconds,omitempty"`
	// Cancel is true when `oumv/cancel` is accepted (§3, wire 1.6.0).
	Cancel bool `json:"cancel,omitempty"`
	// Idempotency is true when applyEdit/previewEdit honour `idempotencyKey` (§3).
	Idempotency bool `json:"idempotency,omitempty"`
	// RateLimit is true when the runtime enforces a per-session request budget and
	// answers -32012 with data.retryAfterMs once it is exhausted (§3.2, wire 1.8.0).
	RateLimit bool `json:"rateLimit,omitempty"`
}

// RateLimitGrant is the per-session request budget the handshake grants (§3.2).
type RateLimitGrant struct {
	Requests      int `json:"requests"`
	WindowSeconds int `json:"windowSeconds"`
}

// VerifyCapability defines supported verification features.
type VerifyCapability struct {
	MultiMetric bool `json:"multiMetric"`
	SurfaceDiff bool `json:"surfaceDiff,omitempty"`
	// SandboxRollback is advertised only when a database sandbox is configured.
	SandboxRollback    bool `json:"sandboxRollback,omitempty"`
	SandboxEphemeral   bool `json:"sandboxEphemeral,omitempty"`
	Assertions         bool `json:"assertions,omitempty"`
	ContractValidation bool `json:"contractValidation,omitempty"`
	FaultAttribution   bool `json:"faultAttribution,omitempty"`
	// Build advertises the §14.3 `oumv/build` structured diagnostics (wire 1.6.0).
	Build       bool `json:"build,omitempty"`
	DBSandbox   bool `json:"-"`
	PayloadDiff bool `json:"-"`
}

// IndexCapability advertises the §14.1 repo-wide symbol search (wire 1.6.0).
type IndexCapability struct {
	Symbols bool `json:"symbols,omitempty"`
}

// ObserveQueryCapability advertises the §14.2 read-only data access (wire 1.6.0).
type ObserveQueryCapability struct {
	ReadOnly bool `json:"readOnly,omitempty"`
}

// EventsCapability advertises the §2.6 push diagnostics (wire 1.6.0).
type EventsCapability struct {
	Diagnostic bool `json:"diagnostic,omitempty"`
}

// OumvCapabilities aggregates all functional pillars supported by client/runtime.
type OumvCapabilities struct {
	Observe    ObserveCapability    `json:"observe"`
	Understand UnderstandCapability `json:"understand"`
	Mutate     MutateCapability     `json:"mutate"`
	Verify     VerifyCapability     `json:"verify"`
	// ReadOnly marks a read-only deployment (spec §8.5, revision v1.11): the
	// mutating methods are not registered at all, so a client must treat this as an
	// authoritative refusal and never perform the edit through its own tools.
	ReadOnly bool `json:"readOnly,omitempty"`
	// Transports lists the bindings this runtime actually mounted (spec §2.3/§2.4).
	Transports []string `json:"transports,omitempty"`
	// Sessions advertises the session-lifecycle features the handshake honours.
	Sessions *SessionCapability `json:"sessions,omitempty"`
	// Index/ObserveQuery/Events advertise the wire 1.6.0 optional surface (§14, §2.6).
	Index        *IndexCapability        `json:"index,omitempty"`
	ObserveQuery *ObserveQueryCapability `json:"observeQuery,omitempty"`
	Events       *EventsCapability       `json:"events,omitempty"`
}

// OumvHandshakeParams is sent by the AI Agent during initialization.
type OumvHandshakeParams struct {
	ProtocolVersion       string            `json:"protocolVersion"`
	ClientInfo            *ClientInfo       `json:"clientInfo,omitempty"`
	SupportedTransports   []string          `json:"supportedTransports,omitempty"`
	RequestedCapabilities *OumvCapabilities `json:"requestedCapabilities,omitempty"`
	// SessionTTLSeconds asks for a session lifetime (1..86400, clamped). Wire 1.5.0.
	SessionTTLSeconds *int `json:"sessionTtlSeconds,omitempty"`
	// RateLimitRequests asks for a stricter per-session request budget
	// (1..10000, clamped). Wire 1.8.0.
	RateLimitRequests *int `json:"rateLimitRequests,omitempty"`
}

// OumvHandshakeResult is returned by the runtime adapter acknowledging the session.
type OumvHandshakeResult struct {
	ProtocolVersion string `json:"protocolVersion"`
	// NegotiatedVersion is the version both sides will speak: the client's
	// requested MINOR when this runtime serves it, else the served version.
	NegotiatedVersion string `json:"negotiatedVersion,omitempty"`
	Profile           string `json:"profile"`
	SessionID         string `json:"sessionId"`
	TTLSeconds        int    `json:"ttlSeconds,omitempty"`
	// RateLimit is the granted per-session budget (wire 1.8.0); absent when the
	// runtime enforces no limit.
	RateLimit    *RateLimitGrant  `json:"rateLimit,omitempty"`
	RuntimeInfo  RuntimeInfo      `json:"runtimeInfo"`
	Capabilities OumvCapabilities `json:"capabilities"`
}

// DefaultBackendCapabilities provides the default capabilities for Go backend runtimes.
func DefaultBackendCapabilities() OumvCapabilities {
	return OumvCapabilities{
		Observe: ObserveCapability{
			Levels: []string{"L0", "L1", "L2", "L3", "L4"},
			// JSON only: the Go runtime returns typed data, never YAML.
			Formats: []string{"json"},
		},
		Understand: UnderstandCapability{
			Causality: true,
			// Impact comes from the registered route graph, not Go type
			// inference — advertising typeGraph would be a false claim.
			ImpactAnalysis: true,
			TypeGraph:      false,
		},
		Mutate: MutateCapability{
			OCC:          true,
			SyntaxGuard:  true,
			MultiFile:    true,
			Preview:      true,
			InlineVerify: true,
			TypeGuard:    false,
		},
		Verify: VerifyCapability{
			MultiMetric: true,
			// Verification runs the real handler in-memory; no DB sandbox and no
			// expected/actual payload diff are produced. Build is served from a
			// configured (or per-call) command; without one it answers skipped.
			DBSandbox:   false,
			PayloadDiff: false,
			Build:       true,
		},
		Sessions:     &SessionCapability{TTLSeconds: true, Cancel: true, Idempotency: true, RateLimit: true},
		Index:        &IndexCapability{Symbols: true},
		ObserveQuery: &ObserveQueryCapability{ReadOnly: true},
	}
}
