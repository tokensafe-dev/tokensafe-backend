package protocol

import "encoding/json"

func unmarshalJSON(data []byte, v interface{}) error { return json.Unmarshal(data, v) }

// SideEffectPolicy configures outbound HTTP/broker interception during sandboxed verify.
type SideEffectPolicy struct {
	Mode       string   `json:"mode,omitempty"` // "fail_closed" | "record_stub" | "allow"
	AllowHosts []string `json:"allowHosts,omitempty"`
}

// SideEffectRecord describes one intercepted outbound call (never secrets or PII).
type SideEffectRecord struct {
	Kind    string `json:"kind"`
	Target  string `json:"target"`
	Method  string `json:"method,omitempty"`
	Topic   string `json:"topic,omitempty"`
	Action  string `json:"action"`
	Summary string `json:"summary,omitempty"`
}

// VerifyParams defines the request payload for `oumv/verify`.
type VerifyParams struct {
	SessionID string            `json:"sessionId,omitempty"`
	RequestID string            `json:"requestId,omitempty"`
	Target    string            `json:"target"`            // e.g. "POST /api/v1/orders" or handler name
	Action    string            `json:"action"`            // e.g. "invoke", "execute"
	Payload   interface{}       `json:"payload,omitempty"` // Request body / params
	Headers   map[string]string `json:"headers,omitempty"`
	Method    string            `json:"method,omitempty"` // overrides the method in Target
	// Steps runs ordered requests against one application instance so state created
	// by an earlier step is visible to later ones (spec §4.4).
	Steps []VerifyStep `json:"steps,omitempty"`
	// Sandbox asks for a transactional dry run (spec §4, wire 1.4.0). mode=rollback
	// runs the whole request in one transaction and forces a rollback.
	Sandbox       *VerifySandbox         `json:"sandbox,omitempty"`
	Expect        *VerifyExpect          `json:"expect,omitempty"`
	BypassSandbox  bool              `json:"bypassSandbox,omitempty"`
	SideEffects    *SideEffectPolicy `json:"sideEffects,omitempty"`
	SandboxSession string            `json:"sandboxSession,omitempty"`
	Traceparent    string            `json:"traceparent,omitempty"`
}

// VerifyExpectPredicate represents one assertion predicate (TS-INT-10).
type VerifyExpectPredicate struct {
	Path  string      `json:"path"`
	Op    string      `json:"op"`
	Value interface{} `json:"value,omitempty"`
}

// VerifySQLInvariant checks a read-only SQL query inside the sandbox transaction (TS-INT-13).
type VerifySQLInvariant struct {
	SQL            string      `json:"sql"`
	ExpectRowCount *int        `json:"expectRowCount,omitempty"`
	ExpectScalar   interface{} `json:"expectScalar,omitempty"`
}

// VerifyExpect carries declarative assertions for oumv/verify (TS-INT-10).
type VerifyExpect struct {
	StatusCode    IntOrSlice              `json:"statusCode,omitempty"`
	Fields        map[string]interface{}  `json:"fields,omitempty"`
	Predicates    []VerifyExpectPredicate `json:"predicates,omitempty"`
	State         map[string]interface{}  `json:"state,omitempty"`
	SQLInvariants []VerifySQLInvariant    `json:"sqlInvariants,omitempty"`
}

// IntOrSlice accepts either a single JSON integer or an array of integers.
type IntOrSlice []int

func (s *IntOrSlice) UnmarshalJSON(data []byte) error {
	var single int
	if err := unmarshalJSON(data, &single); err == nil {
		*s = IntOrSlice{single}
		return nil
	}
	var many []int
	if err := unmarshalJSON(data, &many); err != nil {
		return err
	}
	*s = IntOrSlice(many)
	return nil
}

// VerifyAssertionMismatch reports one failed assertion (TS-INT-10).
type VerifyAssertionMismatch struct {
	Path     string      `json:"path"`
	Op       string      `json:"op"`
	Expected interface{} `json:"expected,omitempty"`
	Received interface{} `json:"received,omitempty"`
	Message  string      `json:"message"`
}

// VerifySandbox is the §4 sandbox selector.
type VerifySandbox struct {
	Mode string `json:"mode"` // "rollback"
}

// VerifyStep is one request inside a multi-step scenario.
type VerifyStep struct {
	Target  string            `json:"target"`
	Action  string            `json:"action,omitempty"`
	Payload interface{}       `json:"payload,omitempty"`
	Headers map[string]string `json:"headers,omitempty"`
	Method  string            `json:"method,omitempty"`
	Expect  *VerifyExpect     `json:"expect,omitempty"`
}

// LatencyBreakdown decomposes execution time across layers (spec §4.4 `timings`).
type LatencyBreakdown struct {
	TActionMs      float64 `json:"t_action_ms"`
	TSchemaMs      float64 `json:"t_schema_ms"`
	TPropagationMs float64 `json:"t_propagation_ms"`
	TDomMs         float64 `json:"t_dom_ms"`
	TTotalMs       float64 `json:"t_total_ms"`
}

// VerifyScope states what a verification actually covered (spec §4 Pillar 4).
type VerifyScope struct {
	// Dispatch is where the verification ran (§4.5, wire 1.10.0):
	// "in-process" | "http-loopback" | "browser".
	Dispatch     string   `json:"dispatch"`
	Checked      []string `json:"checked"`
	NotExecuted  []string `json:"notExecuted"`
	NotSupported []string `json:"notSupported"`
}

// VerifyResult defines the response payload for `oumv/verify`.
type VerifyResult struct {
	Success             bool                      `json:"-"`
	Status              string                    `json:"status"` // "passed" | "failed"
	TransportStatus     string                    `json:"transportStatus,omitempty"`
	AssertionStatus     string                    `json:"assertionStatus,omitempty"`
	AssertionMismatches []VerifyAssertionMismatch `json:"assertionMismatches,omitempty"`
	FaultOrigin         string                    `json:"faultOrigin,omitempty"`
	AdapterWarnings     []string                  `json:"adapterWarnings,omitempty"`
	SideEffectsCaptured []SideEffectRecord        `json:"sideEffectsCaptured,omitempty"`
	SandboxSession      string                    `json:"sandboxSession,omitempty"`
	Target              string                    `json:"target,omitempty"`
	StatusCode   int                    `json:"statusCode"`
	Diff         map[string]interface{} `json:"diff,omitempty"` // State or payload diff
	Timings      LatencyBreakdown       `json:"timings"`
	DurationMs   float64                `json:"durationMs"`
	Scope        *VerifyScope           `json:"scope,omitempty"`
	ErrorMessage string                 `json:"error,omitempty"`
	// Sandbox evidence (spec §4, wire 1.4.0): rolledBack is true only when a
	// rollback was observed; rollbackStatus says verified/unverified/not_applicable.
	RolledBack     *bool         `json:"rolledBack,omitempty"`
	RollbackStatus string        `json:"rollbackStatus,omitempty"`
	DBDiff         *VerifyDBDiff `json:"dbDiff,omitempty"`
	// Steps is present only for a multi-step scenario; top-level Status is passed
	// when every step was dispatched.
	Steps []VerifyStepResult `json:"steps,omitempty"`
}

// VerifyDBDiff is the sandbox evidence block. Go reports the rollback flag; it
// does not count statements (database/sql exposes no interception point).
type VerifyConstraintViolation struct {
	Kind       string `json:"kind"`
	Table      string `json:"table,omitempty"`
	Column     string `json:"column,omitempty"`
	Constraint string `json:"constraint,omitempty"`
	SQLState   string `json:"sqlState,omitempty"`
}

type VerifyTableDiff struct {
	Table    string   `json:"table"`
	Inserted int      `json:"inserted,omitempty"`
	Updated  int      `json:"updated,omitempty"`
	Deleted  int      `json:"deleted,omitempty"`
	Columns  []string `json:"columns,omitempty"`
}

type VerifyDBDiff struct {
	Rollback            bool                       `json:"rollback"`
	Driver              string                     `json:"driver,omitempty"`
	TableDiffs          []VerifyTableDiff          `json:"tableDiffs,omitempty"`
	ConstraintViolation *VerifyConstraintViolation `json:"constraintViolation,omitempty"`
	DeferredChecked     *bool                      `json:"deferredChecked,omitempty"`
	ForeignKeysEnabled  *bool                      `json:"foreignKeysEnabled,omitempty"`
	SavepointUsed       *bool                      `json:"savepointUsed,omitempty"`
}

// VerifyStepResult reports one dispatched step of a multi-step scenario.
type VerifyStepResult struct {
	Target              string                    `json:"target"`
	StatusCode          int                       `json:"statusCode"`
	Status              string                    `json:"status"`
	ResponseBody        interface{}               `json:"responseBody,omitempty"`
	TransportStatus     string                    `json:"transportStatus,omitempty"`
	AssertionStatus     string                    `json:"assertionStatus,omitempty"`
	AssertionMismatches []VerifyAssertionMismatch `json:"assertionMismatches,omitempty"`
}
