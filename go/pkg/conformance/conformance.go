// Package conformance implements the language-neutral OUMV conformance runner.
//
// It executes the canonical fixtures from agent-oumv/fixtures/conformance-cases.json
// through a JSON-RPC dispatcher (HTTP, in-memory, or stdio) and derives the
// conformance level an adapter actually attains (spec §10). Reports are the
// machine-readable certification artifact: a level claim without a report is not
// a certification.
package conformance

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// SpecVersion is the protocol version this runner certifies against.
const SpecVersion = "1.5.0"

// Case is one language-neutral conformance case.
type Case struct {
	ID                          string                 `json:"id"`
	Level                       int                    `json:"level"`
	Method                      string                 `json:"method"`
	Params                      map[string]interface{} `json:"params"`
	Preconditions               []string               `json:"preconditions"`
	ExpectResultFields          []string               `json:"expectResultFields"`
	ExpectValues                map[string]interface{} `json:"expectValues"`
	ExpectError                 *CaseError             `json:"expectError"`
	ExpectLevelEquals           string                 `json:"expectLevelEquals"`
	ExpectSha256Field           string                 `json:"expectSha256Field"`
	ExpectArrayField            string                 `json:"expectArrayField"`
	ExpectEvidence              bool                   `json:"expectEvidence"`
	ExpectVersionMatchesContent string                 `json:"expectVersionMatchesContent"`
	// RequiresCapability gates a capabilityCase on the handshake claim.
	RequiresCapability string `json:"requiresCapability,omitempty"`
	// MinWireVersion gates a case on the wire version the runtime negotiates:
	// a runtime frozen on an older wire skips it (and it stays out of the report).
	MinWireVersion string `json:"minWireVersion,omitempty"`
	// Cleanup lists paths removed before the case so a leftover from a previous
	// run cannot turn mode=create into a conflict (wire 1.5.0).
	Cleanup []string `json:"cleanup,omitempty"`
	// FollowUp is one extra call whose expectations the case also asserts.
	FollowUp *Case `json:"followUp,omitempty"`
	// TTLSeconds is the lifetime a sessionCase requests from the handshake.
	TTLSeconds int `json:"ttlSeconds,omitempty"`
	// Disconnect marks a sessionCase that closes the session with oumv/disconnect
	// and expects the next call to answer -32011 session_expired.
	Disconnect bool `json:"disconnect,omitempty"`
	// RateLimitRequests is the per-session budget a sessionCase requests (wire 1.8.0).
	RateLimitRequests int `json:"rateLimitRequests,omitempty"`
	// Requests is how many calls the limited session issues (default: limit + 1).
	Requests int `json:"requests,omitempty"`
	// AbsentCapability gates an absenceCase on the capability NOT being advertised.
	AbsentCapability string `json:"absentCapability,omitempty"`
	// Profiles scopes an absenceCase to frontend/backend targets.
	Profiles []string `json:"profiles,omitempty"`
	// Parallel fires Count identical requests at once; exactly Successes must pass
	// and the rest must answer ErrorCode (revision v1.27, OCC race proof).
	Parallel *ParallelSpec `json:"parallel,omitempty"`
	// IdempotencyReplay sends the same request twice; results must match.
	IdempotencyReplay bool `json:"idempotencyReplay,omitempty"`
	// OmitSession marks a sessionCase that calls WITHOUT the issued sessionId and
	// expects -32011 session_required (revision v1.36, wire 1.11.0).
	OmitSession bool `json:"omitSession,omitempty"`
}

// ParallelSpec is the concurrency shape of a fixture case.
type ParallelSpec struct {
	Count     int `json:"count"`
	Successes int `json:"successes"`
	ErrorCode int `json:"errorCode"`
}

// CaseError is the JSON-RPC error a case expects.
type CaseError struct {
	Code int                    `json:"code"`
	Data map[string]interface{} `json:"data"`
}

// Spec is the fixture file: cases plus the version metadata they were written against.
type Spec struct {
	ProtocolVersion  string            `json:"protocolVersion"`
	FixtureVersion   int               `json:"fixtureVersion"`
	LevelDefinitions map[string]string `json:"levelDefinitions"`
	Cases            []Case            `json:"cases"`
	// CapabilityCases run only when the runtime advertises RequiresCapability.
	CapabilityCases []Case `json:"capabilityCases"`
	// SessionCases issue a short-lived session, wait it out and expect -32011.
	SessionCases []Case `json:"sessionCases"`
	// PolicyCases run only when the certifier states the target was built with the
	// workspace policy off (`Run(..., WithPolicy())`): the refusal shape §3.1 rule 5
	// reserves for a registered method, not method absence.
	PolicyCases []Case `json:"policyCases"`
	// TimeoutCases are opt-in (Options.TimeoutCases): a build whose budget is
	// smaller than the command's runtime answers -32008 reason=timeout.
	TimeoutCases []Case `json:"timeoutCases,omitempty"`
	// AbsenceCases prove the negative contract: an unadvertised capability is
	// refused with -32006, never silently ignored (spec §4.5, revision v1.18).
	AbsenceCases []Case `json:"absenceCases"`
	// DiscoveryCases assert the §9.2 workspace registry file the runtime wrote.
	DiscoveryCases []DiscoveryCase `json:"discoveryCases"`
	// WireCases carry raw frames the ordinary request model cannot express (§2.2).
	WireCases []WireCase `json:"wireCases"`
	// PushCases, AuthCases and BrowserCases are transport-specific: the native Go
	// runner does not execute them (the TS CLI does). They are parsed so a report
	// can tell 'n/a' from a family that silently disappeared.
	PushCases    []Case `json:"pushCases"`
	AuthCases    []Case `json:"authCases"`
	BrowserCases []Case `json:"browserCases"`
}

// Options configure a Run. The zero value reproduces the historical behaviour.
type Options struct {
	// Policy marks the target as started with a workspace policy that denies a
	// registered method (permissions.query=false): PolicyCases run, and the query
	// capability cases — which require the permission this run switches off — are
	// left out of the report.
	Policy bool
	// TimeoutCases runs the fixture file's opt-in timeout family.
	TimeoutCases bool
	// Profile is the adapter profile (`frontend` | `backend`); discovery and
	// absence cases may be profile-scoped.
	Profile string
	// Discovery, when set, enables the §9.2 registry family.
	Discovery *DiscoveryProbe
	// Wire, when set, enables the HTTP raw-frame family.
	Wire *WireProbe
}

// Option mutates Options.
type Option func(*Options)

// WithPolicy runs the fixture file's policyCases and drops the query capability
// cases (they need the permission the target has switched off).
func WithPolicy() Option { return func(o *Options) { o.Policy = true } }

// WithTimeoutCases runs the fixture file's opt-in timeout family.
func WithTimeoutCases() Option { return func(o *Options) { o.TimeoutCases = true } }

// Markers carries the concrete values substituted for ${MARKER} placeholders.
// Every runner supplies its own language-appropriate content.
type Markers struct {
	FixtureFile   string
	MissingFile   string
	EditTarget    string
	NewFile       string
	EditVersion   string
	EditContent   string
	BrokenContent string
	L2Target      string
	L3Target      string
	VerifyTarget  string

	SymbolFile        string
	SymbolName        string
	SymbolReplacement string
	SymbolVersion     string
	SymbolFileContent string
	DeleteFile        string
	DeleteVersion     string
	RenameSource      string
	RenameTarget      string
	RenameVersion     string

	// Wire 1.3.0: the version of EDIT_CONTENT once written, and the text a
	// mode=patch hunk splices over it (the whole content, replaced).
	EditContentVersion string
	PatchReplacement   string
	// Wire 1.4.0: the target a sandbox capability case dispatches against.
	SandboxTarget string
	// Wire 1.5.0: the two files an applyEdit batch creates, and their content.
	BatchFileA   string
	BatchFileB   string
	BatchContent string
	// Wire 1.6.0: the §4.1 freshness token captured from the runtime's observe.
	WorkspaceVersion string
	// Fixtures v22: a BOM+CRLF text target, its exact content and raw-byte version.
	BomCrlfFile    string
	BomCrlfContent string
	BomCrlfVersion string
	// Fixtures v22: a workspace symlink that resolves outside the root.
	SymlinkFile    string
	SymlinkOutside string
	// Fixtures v27: an unparsed (.txt) file the uniqueness case creates itself.
	DuplicateFile string
}

// CaseResult is the outcome of one case.
type CaseResult struct {
	ID     string `json:"id"`
	Level  int    `json:"level"`
	Status string `json:"status"` // "passed" | "failed"
	Error  string `json:"error,omitempty"`
}

// FamilyNotRun names a family that was applicable but produced no case.
type FamilyNotRun struct {
	Family string `json:"family"`
	Reason string `json:"reason"`
}

// Report is the certification artifact for one adapter.
type Report struct {
	AdapterName    string            `json:"adapterName"`
	Framework      string            `json:"framework,omitempty"`
	SpecVersion    string            `json:"specVersion"`
	FixtureVersion int               `json:"fixtureVersion"`
	Total          int               `json:"total"`
	Passed         int               `json:"passed"`
	Failed         int               `json:"failed"`
	Skipped        int               `json:"skipped"`
	AttainedLevel  int               `json:"attainedLevel"`
	Levels         map[string]string `json:"levels"`
	FamilyCoverage map[string]string `json:"familyCoverage"`
	NotRun         []FamilyNotRun    `json:"notRun"`
	Cases          []CaseResult      `json:"cases"`
	GeneratedAt    string            `json:"generatedAt"`
}

// Dispatcher is the minimal transport surface the runner needs.
type Dispatcher interface {
	Dispatch(ctx context.Context, req *protocol.OumvRequest) *protocol.OumvResponse
}

// injectedSession carries the suite's handshake sessionId into every dispatched
// request (wire 1.11.0), the same way the TypeScript runner does: a runtime that
// meters calls requires it. A request naming its own sessionId keeps it.
type injectedSession struct {
	inner     Dispatcher
	sessionID string
}

func (s injectedSession) Dispatch(ctx context.Context, req *protocol.OumvRequest) *protocol.OumvResponse {
	if req == nil || s.sessionID == "" || req.Method == "oumv/handshake" || req.Method == "oumv/disconnect" {
		return s.inner.Dispatch(ctx, req)
	}
	params := map[string]interface{}{}
	if len(req.Params) > 0 {
		if err := json.Unmarshal(req.Params, &params); err != nil {
			return s.inner.Dispatch(ctx, req)
		}
	}
	if _, exists := params["sessionId"]; exists {
		return s.inner.Dispatch(ctx, req)
	}
	params["sessionId"] = s.sessionID
	raw, err := json.Marshal(params)
	if err != nil {
		return s.inner.Dispatch(ctx, req)
	}
	clone := *req
	clone.Params = raw
	return s.inner.Dispatch(ctx, &clone)
}

// handshakeSession issues one session for the whole suite; empty when the runtime
// issues none (an older or stateless runtime).
func handshakeSession(d Dispatcher, protocolVersion string) string {
	resp := dispatch(d, "conformance-session", "oumv/handshake", map[string]interface{}{"protocolVersion": protocolVersion})
	if resp == nil || resp.Error != nil || resp.Result == nil {
		return ""
	}
	raw, err := json.Marshal(resp.Result)
	if err != nil {
		return ""
	}
	var granted struct {
		SessionID string `json:"sessionId"`
	}
	if json.Unmarshal(raw, &granted) != nil {
		return ""
	}
	return granted.SessionID
}

// LoadCases reads a fixture file.
func LoadCases(path string) (Spec, error) {
	var spec Spec
	raw, err := os.ReadFile(path)
	if err != nil {
		return spec, fmt.Errorf("read conformance fixtures: %w", err)
	}
	if err := json.Unmarshal(raw, &spec); err != nil {
		return spec, fmt.Errorf("parse conformance fixtures: %w", err)
	}
	if len(spec.Cases) == 0 {
		return spec, fmt.Errorf("fixture %s contains no cases", path)
	}
	return spec, nil
}

// Run executes every case against the dispatcher and derives the attained level.
func Run(dispatcher Dispatcher, spec Spec, markers Markers, opts ...Option) Report {
	options := Options{}
	for _, apply := range opts {
		apply(&options)
	}
	report := Report{
		SpecVersion:    spec.ProtocolVersion,
		FixtureVersion: spec.FixtureVersion,
		Total:          len(spec.Cases),
		Cases:          make([]CaseResult, 0, len(spec.Cases)),
		GeneratedAt:    time.Now().UTC().Format(time.RFC3339),
	}

	// §4.1 result versioning (wire 1.6.0): capture the runtime's workspace token
	// once so the ifVersion cases can assert both the unchanged envelope and
	// -32010 without a cross-case capture mechanism.
	negotiated := negotiatedVersion(dispatcher)
	// Capabilities are read once, before any case runs: since revision v1.11 an
	// ordered case may carry RequiresCapability too (a read-only runtime, §8.5,
	// has no mutating methods at all, so those cases are not part of its report).
	capabilities := advertisedCapabilities(dispatcher)
	// Wire 1.11.0: a metered runtime requires a session, so the suite issues one and
	// dispatches every case through it. SessionCases that prove the refusal use raw.
	rawDispatcher := dispatcher
	if sessionID := handshakeSession(rawDispatcher, spec.ProtocolVersion); sessionID != "" {
		dispatcher = injectedSession{inner: rawDispatcher, sessionID: sessionID}
	}
	for _, tc := range spec.Cases {
		if tc.MinWireVersion != "" && !wireAtLeast(negotiated, tc.MinWireVersion) {
			continue
		}
		if tc.RequiresCapability != "" && !capabilityEnabled(capabilities, tc.RequiresCapability) {
			continue
		}
		// Earlier cases legitimately mutate the workspace, so the §4.1 token is
		// captured just in time, right before the case that references it.
		if referencesWorkspaceVersion(tc.Params) && wireAtLeast(negotiated, "1.6.0") {
			if markers.DuplicateFile == "" {
		markers.DuplicateFile = "__oumv_conformance_duplicate.txt"
	}
	markers.WorkspaceVersion = probeWorkspaceVersion(dispatcher)
		}
		result := CaseResult{ID: tc.ID, Level: tc.Level, Status: "passed"}

		// Preconditions establish the runtime evidence a case asserts on.
		for _, pre := range tc.Preconditions {
			if pre != "verify" {
				result.Status, result.Error = "failed", fmt.Sprintf("unknown precondition %q", pre)
				break
			}
			resp := dispatch(dispatcher, tc.ID+"-precondition", "oumv/verify", map[string]interface{}{
				"target": markers.VerifyTarget,
				"action": "conformance-probe",
			})
			if resp.Error != nil {
				result.Status = "failed"
				result.Error = fmt.Sprintf("verify precondition failed: %d %s", resp.Error.Code, resp.Error.Message)
				break
			}
		}
		if result.Status == "failed" {
			report.Cases = append(report.Cases, result)
			continue
		}

		if tc.Parallel != nil {
			// Revision v1.27: fire the identical mutation concurrently. A count-then-
			// insert seat/OCC guard must let exactly one writer win; the rest see the
			// version they read (stale) and answer the declared conflict code.
			responses := make([]*protocol.OumvResponse, tc.Parallel.Count)
			var wg sync.WaitGroup
			for index := 0; index < tc.Parallel.Count; index++ {
				wg.Add(1)
				go func(slot int) {
					defer wg.Done()
					responses[slot] = dispatch(dispatcher, fmt.Sprintf("%s-%d", tc.ID, slot), tc.Method, markers.substitute(tc.Params))
				}(index)
			}
			wg.Wait()
			passed, refused := 0, 0
			for _, resp := range responses {
				switch {
				case resp != nil && resp.Error == nil:
					passed++
				case resp != nil && resp.Error != nil && resp.Error.Code == tc.Parallel.ErrorCode:
					refused++
				}
			}
			if passed != tc.Parallel.Successes || refused != tc.Parallel.Count-tc.Parallel.Successes {
				result.Status, result.Error = "failed", fmt.Sprintf(
					"parallel %dx: expected %d success and %d error %d, got %d success and %d expected errors",
					tc.Parallel.Count, tc.Parallel.Successes, tc.Parallel.Count-tc.Parallel.Successes,
					tc.Parallel.ErrorCode, passed, refused)
			}
		} else if tc.IdempotencyReplay {
			params := markers.substitute(tc.Params)
			first := dispatch(dispatcher, tc.ID+"-1", tc.Method, params)
			second := dispatch(dispatcher, tc.ID+"-2", tc.Method, markers.substitute(tc.Params))
			switch {
			case first == nil || first.Error != nil:
				result.Status, result.Error = "failed", "idempotency first call failed"
			case second == nil || second.Error != nil:
				result.Status, result.Error = "failed", "idempotency replay failed"
			default:
				firstJSON, _ := json.Marshal(first.Result)
				secondJSON, _ := json.Marshal(second.Result)
				if string(firstJSON) != string(secondJSON) {
					result.Status, result.Error = "failed", "idempotency replay returned a different result instead of the cached one"
				}
			}
		} else {
			resp := dispatch(dispatcher, tc.ID, tc.Method, markers.substitute(tc.Params))
			if errMsg := check(tc, resp, markers); errMsg != "" {
				result.Status, result.Error = "failed", errMsg
			}
		}
		report.Cases = append(report.Cases, result)
	}

	// Capability cases prove an advertised claim; a runtime that does not make the
	// claim is not penalised, the case simply is not part of its report.
	if len(spec.CapabilityCases) > 0 {
		for _, tc := range spec.CapabilityCases {
			if !capabilityEnabled(capabilities, tc.RequiresCapability) {
				continue
			}
			if options.Policy && tc.RequiresCapability == "observeQuery.readOnly" {
				continue
			}
			result := CaseResult{ID: tc.ID, Level: tc.Level, Status: "passed"}
			if referencesWorkspaceVersion(tc.Params) && wireAtLeast(negotiated, "1.6.0") {
				markers.WorkspaceVersion = probeWorkspaceVersion(dispatcher)
			}
			cleanupCasePaths(dispatcher, tc.ID, tc.Cleanup, markers)
			resp := dispatch(dispatcher, tc.ID, tc.Method, markers.substitute(tc.Params))
			if errMsg := check(tc, resp, markers); errMsg != "" {
				result.Status, result.Error = "failed", errMsg
			}
			if result.Status == "passed" && tc.FollowUp != nil {
				follow := dispatch(dispatcher, tc.ID+"-follow-up", tc.FollowUp.Method, markers.substitute(tc.FollowUp.Params))
				if errMsg := check(*tc.FollowUp, follow, markers); errMsg != "" {
					result.Status, result.Error = "failed", "follow-up: "+errMsg
				}
			}
			report.Cases = append(report.Cases, result)
		}
	}

	if options.TimeoutCases {
		for _, tc := range spec.TimeoutCases {
			if !capabilityEnabled(capabilities, tc.RequiresCapability) {
				continue
			}
			result := CaseResult{ID: tc.ID, Level: tc.Level, Status: "passed"}
			resp := dispatch(dispatcher, tc.ID, tc.Method, markers.substitute(tc.Params))
			if errMsg := check(tc, resp, markers); errMsg != "" {
				result.Status, result.Error = "failed", errMsg
			}
			report.Cases = append(report.Cases, result)
		}
	}

	runAbsenceCases(dispatcher, spec, markers, options, capabilities, &report)
	runDiscoveryCases(spec, options, &report)
	runWireCases(dispatcher, spec, markers, options, &report)

	// Policy cases prove the §14.2 refusal: the method is registered (the capability
	// is still advertised) and answers -32007 with the registry reason.
	if options.Policy {
		for _, tc := range spec.PolicyCases {
			if !capabilityEnabled(capabilities, tc.RequiresCapability) {
				continue
			}
			result := CaseResult{ID: tc.ID, Level: tc.Level, Status: "passed"}
			resp := dispatch(dispatcher, tc.ID, tc.Method, markers.substitute(tc.Params))
			if errMsg := check(tc, resp, markers); errMsg != "" {
				result.Status, result.Error = "failed", errMsg
			}
			report.Cases = append(report.Cases, result)
		}
	}

	// Session cases prove the advertised TTL: a session issued with a short
	// lifetime must be dead after it (-32011, data.reason=session_expired).
	for _, tc := range spec.SessionCases {
		if !capabilityEnabled(capabilities, tc.RequiresCapability) {
			continue
		}
		result := CaseResult{ID: tc.ID, Level: tc.Level, Status: "passed"}
		// Wire 1.11.0: the runtime must refuse a metered call without a sessionId.
		if tc.OmitSession {
			resp := dispatch(rawDispatcher, tc.ID, tc.Method, markers.substitute(tc.Params))
			if errMsg := check(tc, resp, markers); errMsg != "" {
				result.Status, result.Error = "failed", errMsg
			}
			report.Cases = append(report.Cases, result)
			continue
		}
		if tc.RateLimitRequests > 0 {
			// §3.2 (wire 1.8.0): the session answers the granted budget and refuses
			// the next call with -32012 + data.reason=rate_limited.
			handshake := dispatch(dispatcher, tc.ID+"-handshake", "oumv/handshake", map[string]interface{}{
				"protocolVersion":   spec.ProtocolVersion,
				"rateLimitRequests": tc.RateLimitRequests,
			})
			if handshake == nil || handshake.Error != nil || handshake.Result == nil {
				result.Status = "failed"
				result.Error = "handshake with rateLimitRequests failed"
			} else {
				raw, _ := json.Marshal(handshake.Result)
				var granted struct {
					SessionID string `json:"sessionId"`
					RateLimit struct {
						Requests      int `json:"requests"`
						WindowSeconds int `json:"windowSeconds"`
					} `json:"rateLimit"`
				}
				_ = json.Unmarshal(raw, &granted)
				switch {
				case granted.RateLimit.Requests <= 0 || granted.RateLimit.Requests > tc.RateLimitRequests:
					result.Status = "failed"
					result.Error = fmt.Sprintf("runtime granted rateLimit.requests=%d, expected <= %d", granted.RateLimit.Requests, tc.RateLimitRequests)
				case granted.RateLimit.WindowSeconds <= 0:
					result.Status = "failed"
					result.Error = "handshake rateLimit.windowSeconds is not a number"
				case granted.SessionID == "":
					result.Status = "failed"
					result.Error = "handshake returned no sessionId"
				default:
					total := tc.Requests
					if total <= 0 {
						total = granted.RateLimit.Requests + 1
					}
					for index := 0; index < total; index++ {
						params := markers.substitute(tc.Params)
						params["sessionId"] = granted.SessionID
						resp := dispatch(dispatcher, fmt.Sprintf("%s-%d", tc.ID, index+1), tc.Method, params)
						if index < granted.RateLimit.Requests {
							allowed := tc
							allowed.ExpectError = nil
							if errMsg := check(allowed, resp, markers); errMsg != "" {
								result.Status = "failed"
								result.Error = fmt.Sprintf("request %d/%d within the granted limit failed: %s", index+1, total, errMsg)
								break
							}
							continue
						}
						if errMsg := check(tc, resp, markers); errMsg != "" {
							result.Status, result.Error = "failed", errMsg
						}
						break
					}
				}
			}
			report.Cases = append(report.Cases, result)
			continue
		}
		if tc.Disconnect {
			handshake := dispatch(dispatcher, tc.ID+"-handshake", "oumv/handshake", map[string]interface{}{
				"protocolVersion": spec.ProtocolVersion,
			})
			var granted struct {
				SessionID string `json:"sessionId"`
			}
			if handshake == nil || handshake.Error != nil || handshake.Result == nil {
				result.Status, result.Error = "failed", "handshake failed"
			} else {
				raw, _ := json.Marshal(handshake.Result)
				_ = json.Unmarshal(raw, &granted)
				if granted.SessionID == "" {
					result.Status, result.Error = "failed", "handshake returned no sessionId"
				} else {
					closed := dispatch(dispatcher, tc.ID+"-disconnect", "oumv/disconnect", map[string]interface{}{
						"sessionId": granted.SessionID,
					})
					if closed == nil || closed.Error != nil {
						result.Status, result.Error = "failed", "oumv/disconnect failed"
					} else {
						params := markers.substitute(tc.Params)
						params["sessionId"] = granted.SessionID
						resp := dispatch(dispatcher, tc.ID, tc.Method, params)
						if errMsg := check(tc, resp, markers); errMsg != "" {
							result.Status, result.Error = "failed", errMsg
						}
					}
				}
			}
			report.Cases = append(report.Cases, result)
			continue
		}
		handshake := dispatch(dispatcher, tc.ID+"-handshake", "oumv/handshake", map[string]interface{}{
			"protocolVersion":   spec.ProtocolVersion,
			"sessionTtlSeconds": tc.TTLSeconds,
		})
		if handshake == nil || handshake.Error != nil || handshake.Result == nil {
			result.Status = "failed"
			result.Error = "handshake with sessionTtlSeconds failed"
		} else {
			raw, _ := json.Marshal(handshake.Result)
			var granted struct {
				SessionID  string `json:"sessionId"`
				TTLSeconds int    `json:"ttlSeconds"`
			}
			_ = json.Unmarshal(raw, &granted)
			switch {
			case granted.TTLSeconds <= 0 || granted.TTLSeconds > tc.TTLSeconds:
				result.Status = "failed"
				result.Error = fmt.Sprintf("runtime granted ttlSeconds=%d, expected <= %d", granted.TTLSeconds, tc.TTLSeconds)
			case granted.SessionID == "":
				result.Status = "failed"
				result.Error = "handshake returned no sessionId"
			default:
				time.Sleep(time.Duration(granted.TTLSeconds)*time.Second + 300*time.Millisecond)
				params := markers.substitute(tc.Params)
				params["sessionId"] = granted.SessionID
				resp := dispatch(dispatcher, tc.ID, tc.Method, params)
				if errMsg := check(tc, resp, markers); errMsg != "" {
					result.Status, result.Error = "failed", errMsg
				}
			}
		}
		report.Cases = append(report.Cases, result)
	}

	report.Total = len(report.Cases)
	for _, c := range report.Cases {
		switch c.Status {
		case "passed":
			report.Passed++
		case "skipped":
			report.Skipped++
		default:
			report.Failed++
		}
	}
	report.AttainedLevel = attainedLevel(report.Cases)
	report.Levels = summarizeLevels(report.Cases)
	computeFamilyCoverage(spec, &report, options, capabilities)
	return report
}

var familyOrder = []string{
	"cases", "pushCases", "capabilityCases", "authCases", "absenceCases",
	"discoveryCases", "wireCases", "policyCases", "browserCases", "sessionCases",
}

// computeFamilyCoverage records why a family that is part of the fixtures produced
// no case: 'n/a' when it does not apply to this run, 'notRun' (with the reason)
// when it applies but the certifier never exercised it (spec §10.3, revision v1.20).
func computeFamilyCoverage(spec Spec, report *Report, options Options, capabilities map[string]interface{}) {
	owners := map[string]string{}
	add := func(family string, ids []string) {
		for _, id := range ids {
			owners[id] = family
		}
	}
	caseIDs := func(cases []Case) []string {
		ids := make([]string, 0, len(cases))
		for _, c := range cases {
			ids = append(ids, c.ID)
		}
		return ids
	}
	add("cases", caseIDs(spec.Cases))
	add("pushCases", caseIDs(spec.PushCases))
	add("capabilityCases", caseIDs(spec.CapabilityCases))
	add("authCases", caseIDs(spec.AuthCases))
	add("absenceCases", caseIDs(spec.AbsenceCases))
	add("discoveryCases", discoveryCaseIDs(spec.DiscoveryCases))
	add("wireCases", wireCaseIDs(spec.WireCases))
	add("policyCases", caseIDs(spec.PolicyCases))
	add("browserCases", caseIDs(spec.BrowserCases))
	add("sessionCases", caseIDs(spec.SessionCases))

	ran := map[string]bool{}
	for _, c := range report.Cases {
		if family, ok := owners[c.ID]; ok {
			ran[family] = true
		}
	}

	coverage := map[string]string{}
	report.NotRun = []FamilyNotRun{}
	for _, family := range familyOrder {
		if familyCaseCount(spec, family) == 0 {
			continue
		}
		if ran[family] {
			coverage[family] = "ran"
			continue
		}
		reason := familyNotRunReason(family, options, capabilities)
		if reason != "" {
			coverage[family] = "notRun"
			report.NotRun = append(report.NotRun, FamilyNotRun{Family: family, Reason: reason})
		} else {
			coverage[family] = "n/a"
		}
	}
	report.FamilyCoverage = coverage
}

func familyNotRunReason(family string, options Options, capabilities map[string]interface{}) string {
	switch family {
	case "cases":
		return "the ordered case family produced no result"
	case "capabilityCases", "sessionCases", "absenceCases":
		if len(capabilities) == 0 {
			return "the runner had no handshake capabilities"
		}
	case "discoveryCases":
		if options.Discovery == nil {
			return "no discovery probe was supplied (WithDiscovery)"
		}
	case "wireCases":
		if options.Wire == nil {
			return "no HTTP wire probe was supplied (WithWireHTTP)"
		}
	}
	return ""
}

func familyCaseCount(spec Spec, family string) int {
	switch family {
	case "cases":
		return len(spec.Cases)
	case "pushCases":
		return len(spec.PushCases)
	case "capabilityCases":
		return len(spec.CapabilityCases)
	case "authCases":
		return len(spec.AuthCases)
	case "absenceCases":
		return len(spec.AbsenceCases)
	case "discoveryCases":
		return len(spec.DiscoveryCases)
	case "wireCases":
		return len(spec.WireCases)
	case "policyCases":
		return len(spec.PolicyCases)
	case "browserCases":
		return len(spec.BrowserCases)
	case "sessionCases":
		return len(spec.SessionCases)
	}
	return 0
}

func discoveryCaseIDs(cases []DiscoveryCase) []string {
	ids := make([]string, 0, len(cases))
	for _, c := range cases {
		ids = append(ids, c.ID)
	}
	return ids
}

func wireCaseIDs(cases []WireCase) []string {
	ids := make([]string, 0, len(cases))
	for _, c := range cases {
		ids = append(ids, c.ID)
	}
	return ids
}

// cleanupCasePaths removes leftover files before a case that creates them, so a
// previous run cannot turn mode=create into CONFLICT_DETECTED.
func cleanupCasePaths(d Dispatcher, id string, paths []string, markers Markers) {
	for _, rawPath := range paths {
		path := markers.substituteText(rawPath)
		if path == "" {
			continue
		}
		probe := dispatch(d, id+"-cleanup", "oumv/getSource", map[string]interface{}{"path": path})
		if probe == nil || probe.Error != nil || probe.Result == nil {
			continue
		}
		raw, err := json.Marshal(probe.Result)
		if err != nil {
			continue
		}
		var current struct {
			Version string `json:"version"`
		}
		if json.Unmarshal(raw, &current) != nil || current.Version == "" {
			continue
		}
		dispatch(d, id+"-cleanup", "oumv/applyEdit", map[string]interface{}{
			"path": path, "mode": "delete", "expectedVersion": current.Version,
		})
	}
}

// advertisedCapabilities reads the handshake capability object as a map so case
// gating does not depend on the concrete result type of any runtime.
func advertisedCapabilities(d Dispatcher) map[string]interface{} {
	resp := dispatch(d, "capability-handshake", "oumv/handshake", map[string]interface{}{})
	if resp == nil || resp.Error != nil || resp.Result == nil {
		return nil
	}
	raw, err := json.Marshal(resp.Result)
	if err != nil {
		return nil
	}
	var parsed struct {
		Capabilities map[string]interface{} `json:"capabilities"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return nil
	}
	return parsed.Capabilities
}

// negotiatedVersion reads the wire version the runtime echoes in its handshake.
func negotiatedVersion(d Dispatcher) string {
	resp := dispatch(d, "version-handshake", "oumv/handshake", map[string]interface{}{})
	if resp == nil || resp.Error != nil || resp.Result == nil {
		return ""
	}
	raw, err := json.Marshal(resp.Result)
	if err != nil {
		return ""
	}
	var parsed struct {
		ProtocolVersion string `json:"protocolVersion"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return ""
	}
	return parsed.ProtocolVersion
}

// referencesWorkspaceVersion reports whether a case's params need the live token.
func referencesWorkspaceVersion(params map[string]interface{}) bool {
	for _, value := range params {
		switch typed := value.(type) {
		case string:
			if strings.Contains(typed, "${WORKSPACE_VERSION}") {
				return true
			}
		case map[string]interface{}:
			if referencesWorkspaceVersion(typed) {
				return true
			}
		case []interface{}:
			for _, item := range typed {
				if nested, ok := item.(map[string]interface{}); ok && referencesWorkspaceVersion(nested) {
					return true
				}
				if text, ok := item.(string); ok && strings.Contains(text, "${WORKSPACE_VERSION}") {
					return true
				}
			}
		}
	}
	return false
}

// probeWorkspaceVersion captures the §4.1 token; empty when the runtime is older.
func probeWorkspaceVersion(d Dispatcher) string {
	resp := dispatch(d, "workspace-version-probe", "oumv/observe", map[string]interface{}{"level": "L0"})
	if resp == nil || resp.Error != nil || resp.Result == nil {
		return ""
	}
	raw, err := json.Marshal(resp.Result)
	if err != nil {
		return ""
	}
	var parsed struct {
		WorkspaceVersion string `json:"workspaceVersion"`
	}
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return ""
	}
	return parsed.WorkspaceVersion
}

// wireAtLeast compares dotted versions numerically; an unknown runtime version
// never satisfies a floor, so an old runtime skips rather than fails.
func wireAtLeast(version, floor string) bool {
	if version == "" {
		return false
	}
	parse := func(value string) [3]int {
		var out [3]int
		for i, part := range strings.Split(value, ".") {
			if i > 2 {
				break
			}
			number, err := strconv.Atoi(strings.TrimSpace(part))
			if err == nil && number > 0 {
				out[i] = number
			}
		}
		return out
	}
	a, b := parse(version), parse(floor)
	for i := 0; i < 3; i++ {
		if a[i] != b[i] {
			return a[i] > b[i]
		}
	}
	return true
}

// capabilityEnabled walks a dotted capability path and requires literal true.
func capabilityEnabled(capabilities map[string]interface{}, path string) bool {
	if capabilities == nil || path == "" {
		return false
	}
	var current interface{} = capabilities
	for _, segment := range strings.Split(path, ".") {
		record, ok := current.(map[string]interface{})
		if !ok {
			return false
		}
		current = record[segment]
	}
	enabled, ok := current.(bool)
	return ok && enabled
}

// Save writes the report as JSON (creating parent directories as needed).
func (r Report) Save(path string) error {
	raw, err := json.MarshalIndent(r, "", "  ")
	if err != nil {
		return err
	}
	raw = append(raw, '\n')
	return os.WriteFile(path, raw, 0644)
}

// FailedCaseIDs lists failing cases at or below the given level.
func (r Report) FailedCaseIDs(upTo int) []string {
	var ids []string
	for _, c := range r.Cases {
		if c.Status != "passed" && c.Level <= upTo {
			ids = append(ids, c.ID)
		}
	}
	return ids
}

func dispatch(d Dispatcher, id, method string, params map[string]interface{}) *protocol.OumvResponse {
	paramsJSON, err := json.Marshal(params)
	if err != nil {
		return &protocol.OumvResponse{Error: &protocol.OumvError{Code: protocol.ErrInternalError, Message: err.Error()}}
	}
	return d.Dispatch(context.Background(), &protocol.OumvRequest{
		JSONRPC: "2.0",
		ID:      id,
		Method:  method,
		Params:  paramsJSON,
	})
}

// check evaluates every expectation a case declares. It returns "" on success.
func check(tc Case, resp *protocol.OumvResponse, markers Markers) string {
	if tc.ExpectError != nil {
		if resp.Error == nil {
			return fmt.Sprintf("expected error code %d, got result", tc.ExpectError.Code)
		}
		if resp.Error.Code != tc.ExpectError.Code {
			return fmt.Sprintf("expected error code %d, got %d (%s)", tc.ExpectError.Code, resp.Error.Code, resp.Error.Message)
		}
		if len(tc.ExpectError.Data) > 0 {
			raw, err := json.Marshal(resp.Error.Data)
			if err != nil {
				return "failed to marshal error data: " + err.Error()
			}
			var got map[string]interface{}
			if err := json.Unmarshal(raw, &got); err != nil {
				return "failed to unmarshal error data: " + err.Error()
			}
			for key, want := range tc.ExpectError.Data {
				if expected, ok := want.(string); ok {
					want = markers.substituteText(expected)
				}
				gotJSON, _ := json.Marshal(got[key])
				wantJSON, _ := json.Marshal(want)
				if string(gotJSON) != string(wantJSON) {
					return fmt.Sprintf("error data.%s must be %s, got %s", key, wantJSON, gotJSON)
				}
			}
		}
		return ""
	}
	if resp.Error != nil {
		return fmt.Sprintf("expected success, got error %d: %s", resp.Error.Code, resp.Error.Message)
	}

	raw, err := json.Marshal(resp.Result)
	if err != nil {
		return "failed to marshal result: " + err.Error()
	}
	var res map[string]interface{}
	if err := json.Unmarshal(raw, &res); err != nil {
		return "failed to unmarshal result: " + err.Error()
	}

	for _, field := range tc.ExpectResultFields {
		if !jsonPathExists(res, field) {
			return fmt.Sprintf("result missing expected field %q", field)
		}
	}
	if tc.ExpectLevelEquals != "" {
		got, _ := jsonPathValue(res, "level")
		if got != tc.ExpectLevelEquals {
			return fmt.Sprintf("expected level %q, got %v", tc.ExpectLevelEquals, got)
		}
	}
	if tc.ExpectSha256Field != "" {
		got, _ := jsonPathValue(res, tc.ExpectSha256Field)
		s, _ := got.(string)
		if !strings.HasPrefix(s, "sha256:") || len(s) != len("sha256:")+64 {
			return fmt.Sprintf("field %q must be a sha256 OCC token, got %v", tc.ExpectSha256Field, got)
		}
	}
	if tc.ExpectArrayField != "" {
		got, _ := jsonPathValue(res, tc.ExpectArrayField)
		arr, ok := got.([]interface{})
		if !ok || len(arr) == 0 {
			return fmt.Sprintf("field %q must be a non-empty array", tc.ExpectArrayField)
		}
	}
	if tc.ExpectEvidence {
		ev, _ := jsonPathValue(res, "data.evidence")
		evMap, ok := ev.(map[string]interface{})
		if !ok {
			return "result must carry evidence metadata at data.evidence"
		}
		switch evMap["provenance"] {
		case "runtime", "static", "contract", "inferred", "external":
		default:
			return fmt.Sprintf("evidence provenance %q is not a spec §6.2 value", evMap["provenance"])
		}
	}
	for path, want := range tc.ExpectValues {
		if expected, ok := want.(string); ok {
			want = markers.substituteText(expected)
		}
		got, exists := jsonPathValue(res, path)
		if !exists {
			return fmt.Sprintf("result missing expected path %q", path)
		}
		gotJSON, _ := json.Marshal(got)
		wantJSON, _ := json.Marshal(want)
		if string(gotJSON) != string(wantJSON) {
			return fmt.Sprintf("expected %s=%s, got %s", path, wantJSON, gotJSON)
		}
	}
	if tc.ExpectVersionMatchesContent != "" {
		version, _ := res["newVersion"].(string)
		content := markers.substituteText(tc.ExpectVersionMatchesContent)
		want := Version([]byte(content))
		if version != want {
			return fmt.Sprintf("version token must match written content: expected %s, got %s", want, version)
		}
	}
	return ""
}

// Version returns the OCC token for content.
func Version(content []byte) string {
	sum := sha256.Sum256(content)
	return "sha256:" + hex.EncodeToString(sum[:])
}

func (m Markers) substitute(params map[string]interface{}) map[string]interface{} {
	replacements := map[string]string{
		"${FIXTURE_FILE}":         m.FixtureFile,
		"${MISSING_FILE}":         m.MissingFile,
		"${EDIT_TARGET_FILE}":     m.EditTarget,
		"${EDIT_TARGET_VERSION}":  m.EditVersion,
		"${NEW_FILE}":             m.NewFile,
		"${EDIT_CONTENT}":         m.EditContent,
		"${BROKEN_CONTENT}":       m.BrokenContent,
		"${L2_TARGET}":            m.L2Target,
		"${L3_TARGET}":            m.L3Target,
		"${VERIFY_TARGET}":        m.VerifyTarget,
		"${SYMBOL_FILE}":          m.SymbolFile,
		"${SYMBOL_NAME}":          m.SymbolName,
		"${SYMBOL_REPLACEMENT}":   m.SymbolReplacement,
		"${SYMBOL_VERSION}":       m.SymbolVersion,
		"${SYMBOL_FILE_CONTENT}":  m.SymbolFileContent,
		"${DELETE_FILE}":          m.DeleteFile,
		"${DELETE_VERSION}":       m.DeleteVersion,
		"${RENAME_SOURCE}":        m.RenameSource,
		"${RENAME_TARGET}":        m.RenameTarget,
		"${RENAME_VERSION}":       m.RenameVersion,
		"${EDIT_CONTENT_VERSION}": m.EditContentVersion,
		"${PATCH_REPLACEMENT}":    m.PatchReplacement,
		"${SANDBOX_TARGET}":       m.SandboxTarget,
		"${BATCH_FILE_A}":         m.BatchFileA,
		"${BATCH_FILE_B}":         m.BatchFileB,
		"${BATCH_CONTENT}":        m.BatchContent,
		"${WORKSPACE_VERSION}":    m.WorkspaceVersion,
		"${BOM_CRLF_FILE}":        m.BomCrlfFile,
		"${BOM_CRLF_CONTENT}":     m.BomCrlfContent,
		"${BOM_CRLF_VERSION}":     m.BomCrlfVersion,
		"${SYMLINK_FILE}":         m.SymlinkFile,
		"${SYMLINK_OUTSIDE}":      m.SymlinkOutside,
		"${DUPLICATE_FILE}":       m.DuplicateFile,
	}
	var walk func(value interface{}) interface{}
	walk = func(value interface{}) interface{} {
		switch typed := value.(type) {
		case string:
			replaced := typed
			for marker, replacement := range replacements {
				replaced = strings.ReplaceAll(replaced, marker, replacement)
			}
			return replaced
		case []interface{}:
			out := make([]interface{}, len(typed))
			for i, item := range typed {
				out[i] = walk(item)
			}
			return out
		case map[string]interface{}:
			out := make(map[string]interface{}, len(typed))
			for key, item := range typed {
				out[key] = walk(item)
			}
			return out
		default:
			return value
		}
	}
	out := make(map[string]interface{}, len(params))
	for key, value := range params {
		out[key] = walk(value)
	}
	return out
}

// substituteText applies the marker table to one string (expectations too).
func (m Markers) substituteText(text string) string {
	return m.substitute(map[string]interface{}{"value": text})["value"].(string)
}

func jsonPathExists(data interface{}, path string) bool {
	_, ok := jsonPathValue(data, path)
	return ok
}

func jsonPathValue(data interface{}, path string) (interface{}, bool) {
	var current interface{} = data
	for _, p := range strings.Split(path, ".") {
		if arr, ok := current.([]interface{}); ok {
			index := 0
			if _, err := fmt.Sscanf(p, "%d", &index); err != nil || index < 0 || index >= len(arr) {
				return nil, false
			}
			current = arr[index]
			continue
		}
		m, ok := current.(map[string]interface{})
		if !ok {
			return nil, false
		}
		val, exists := m[p]
		if !exists {
			return nil, false
		}
		current = val
	}
	return current, true
}

// attainedLevel mirrors the TS determineConformanceLevel: levels are cumulative
// and a level must actually be exercised to be claimed.
func attainedLevel(cases []CaseResult) int {
	attained := 0
	for level := 1; level <= 3; level++ {
		atThisLevel, allPassed := 0, true
		for _, c := range cases {
			if c.Level > level {
				continue
			}
			if c.Level == level {
				atThisLevel++
			}
			if c.Status != "passed" {
				allPassed = false
			}
		}
		if atThisLevel == 0 || !allPassed {
			break
		}
		attained = level
	}
	return attained
}

func summarizeLevels(cases []CaseResult) map[string]string {
	levels := map[string]string{}
	for level := 1; level <= 3; level++ {
		status, seen := "skipped", false
		for _, c := range cases {
			if c.Level != level {
				continue
			}
			seen = true
			if c.Status != "passed" {
				status = "failed"
				break
			}
			status = "passed"
		}
		if !seen {
			status = "skipped"
		}
		levels[fmt.Sprintf("%d", level)] = status
	}
	return levels
}
