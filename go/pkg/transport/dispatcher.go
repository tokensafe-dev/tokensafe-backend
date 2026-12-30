package transport

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"strings"
	"sync"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// Dispatcher coordinates incoming JSON-RPC 2.0 requests to the active OumvRuntimeAdapter.
type Dispatcher struct {
	adapter protocol.OumvRuntimeAdapter
	// allowed is the closed dispatch registry (spec §8.5). nil means the adapter
	// states no registry, so every known method is reachable (pre-v1.11 behaviour).
	allowed map[string]struct{}
}

// NewDispatcher creates a new JSON-RPC dispatcher bound to an adapter.
func NewDispatcher(adapter protocol.OumvRuntimeAdapter) *Dispatcher {
	d := &Dispatcher{adapter: adapter}
	if registry, ok := adapter.(protocol.MethodRegistry); ok {
		methods := registry.RegisteredMethods()
		d.allowed = make(map[string]struct{}, len(methods))
		for _, method := range methods {
			d.allowed[method] = struct{}{}
		}
	}
	return d
}

// Handle executes a raw incoming JSON-RPC message and produces a response envelope.
func (d *Dispatcher) Handle(ctx context.Context, reqBytes []byte) *protocol.OumvResponse {
	return d.HandleStarted(ctx, reqBytes, nil)
}

// HandleStarted is Handle plus a notification that fires once the request is
// registered and about to execute (or has failed before executing). A transport
// that keeps reading while a long request runs uses it to know when a later
// cancel can safely reach the request it names.
func (d *Dispatcher) HandleStarted(ctx context.Context, reqBytes []byte, started func()) *protocol.OumvResponse {
	fire := func() {}
	if started != nil {
		var once sync.Once
		fire = func() { once.Do(started) }
		// Parse and validation errors never reach dispatch; the frame still
		// counts as started so a following cancel is not held behind it.
		defer fire()
	}
	var req protocol.OumvRequest
	if err := json.Unmarshal(reqBytes, &req); err != nil {
		return protocol.NewErrorResponse(nil, &protocol.OumvError{
			Code:    protocol.ErrParseError,
			Message: "Parse error: " + err.Error(),
		})
	}

	if err := req.Validate(); err != nil {
		code := protocol.ErrInvalidRequest
		if errors.Is(err, protocol.ErrParamsNotObject) {
			code = protocol.ErrInvalidParams
		}
		return protocol.NewErrorResponse(req.ID, &protocol.OumvError{
			Code:    code,
			Message: "Invalid Request: " + err.Error(),
		})
	}

	return d.dispatch(ctx, &req, fire)
}

// handleParsed dispatches an already-unmarshaled JSON-RPC request without
// re-parsing the raw bytes (used by HTTP batch handling).
func (d *Dispatcher) handleParsed(ctx context.Context, req *protocol.OumvRequest) *protocol.OumvResponse {
	if err := req.Validate(); err != nil {
		code := protocol.ErrInvalidRequest
		if errors.Is(err, protocol.ErrParamsNotObject) {
			code = protocol.ErrInvalidParams
		}
		return protocol.NewErrorResponse(req.ID, &protocol.OumvError{
			Code:    code,
			Message: "Invalid Request: " + err.Error(),
		})
	}
	return d.dispatch(ctx, req, func() {})
}

// requestTracker is implemented by runtimes that track cancellable requests.
// The dispatcher registers before dispatch so oumv/cancel can reach a request
// while it is executing (spec §3).
type requestTracker interface {
	TrackRequest(sessionID, requestID string) func()
}

func requestIDFromParams(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var probe struct {
		RequestID string `json:"requestId"`
	}
	if err := json.Unmarshal(raw, &probe); err != nil {
		return ""
	}
	return strings.TrimSpace(probe.RequestID)
}

// sessionAware is implemented by runtimes that issue handshake sessions.
type sessionAware interface {
	ValidateSession(id string, binding string) bool
	Disconnect(id string) bool
}

// credentialBound is implemented by runtimes that bind sessions to their configured
// auth token (wire 1.11.0). A runtime with one token reports its fingerprint.
type credentialBound interface {
	CredentialBinding() string
}

// sessionMetered is implemented by runtimes whose rate limit/idempotency makes a
// sessionId mandatory on every non-handshake method (wire 1.11.0).
type sessionMetered interface {
	RequiresSession() bool
}

// rateLimited is implemented by runtimes that enforce the §3.2 per-session request
// budget (wire 1.8.0). ConsumeRequest reports (retryAfterMs, allowed).
type rateLimited interface {
	ConsumeRequest(id string, binding string) (int, bool)
}

func sessionIDFromParams(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var probe struct {
		SessionID string `json:"sessionId"`
	}
	if err := json.Unmarshal(raw, &probe); err != nil {
		return ""
	}
	return probe.SessionID
}

// EndSession closes the session a streaming connection was bound to (spec §2.4:
// closing the socket ends the session). Returns false for an unknown or empty id.
func (d *Dispatcher) EndSession(id string) bool {
	if d == nil || d.adapter == nil {
		return false
	}
	if sessions, ok := d.adapter.(sessionAware); ok && id != "" {
		return sessions.Disconnect(id)
	}
	return false
}

// Dispatch routes a validated OumvRequest to the corresponding adapter method.
func (d *Dispatcher) Dispatch(ctx context.Context, req *protocol.OumvRequest) *protocol.OumvResponse {
	return d.dispatch(ctx, req, nil)
}

func (d *Dispatcher) dispatch(ctx context.Context, req *protocol.OumvRequest, started func()) (resp *protocol.OumvResponse) {
	// An adapter panic must not take the process down mid-request: answer a
	// JSON-RPC internal error on the same id and keep serving other clients.
	defer func() {
		if recovered := recover(); recovered != nil {
			log.Printf("[oumv] panic while dispatching %s: %v", req.Method, recovered)
			resp = protocol.NewErrorResponse(req.ID, &protocol.OumvError{
				Code:    protocol.ErrInternalError,
				Message: "INTERNAL_ERROR: dispatcher panic",
			})
		}
	}()
	// The registry is consulted first, before session validation: a method the
	// runtime does not serve is METHOD_NOT_FOUND whatever the session state is
	// (§3.1 rule 5). Answering -32011 here would leak that the method exists.
	if d.allowed != nil {
		if _, ok := d.allowed[req.Method]; !ok {
			return protocol.NewErrorResponse(req.ID, protocol.NewMethodNotFoundError(req.Method))
		}
	}

	if sessions, ok := d.adapter.(sessionAware); ok {
		sessionID := sessionIDFromParams(req.Params)
		binding := ""
		if bound, ok := d.adapter.(credentialBound); ok {
			binding = bound.CredentialBinding()
		}

		if req.Method == protocol.MethodDisconnect {
			closed := sessions.Disconnect(sessionID)
			return protocol.NewSuccessResponse(req.ID, map[string]interface{}{"closed": closed})
		}

		// Wire 1.11.0: a runtime that meters calls cannot enforce its budget on a
		// stateless caller, so the session is mandatory, not advisory.
		if req.Method != protocol.MethodHandshake && sessionID == "" {
			if metered, ok := d.adapter.(sessionMetered); ok && metered.RequiresSession() {
				return protocol.NewErrorResponse(req.ID, protocol.NewValidationFailedError(
					"VALIDATION_FAILED: sessionId is required by a runtime that meters calls — run oumv/handshake first",
					map[string]string{"reason": "session_required"},
				))
			}
		}

		if req.Method != protocol.MethodHandshake && !sessions.ValidateSession(sessionID, binding) {
			return protocol.NewErrorResponse(req.ID, protocol.NewValidationFailedError(
				"VALIDATION_FAILED: unknown or expired sessionId — re-run oumv/handshake",
				map[string]string{"reason": "session_expired", "sessionId": sessionID},
			))
		}

		// §3.2 (wire 1.8.0): the budget is charged after session validation (an expired
		// session is -32011, never -32012) and before dispatch, so a refused call never
		// takes effect. Handshake itself is never charged.
		if req.Method != protocol.MethodHandshake && req.Method != protocol.MethodDisconnect {
			if limiter, ok := d.adapter.(rateLimited); ok {
				if retryAfterMs, allowed := limiter.ConsumeRequest(sessionID, binding); !allowed {
					return protocol.NewErrorResponse(req.ID, protocol.NewRateLimitedError(
						"RATE_LIMITED: per-session request limit exhausted — retry after the hint",
						map[string]interface{}{"reason": "rate_limited", "retryAfterMs": retryAfterMs},
					))
				}
			}
		}
	}

	// §3 (wire 1.6.0): register the request before dispatch so a concurrent
	// oumv/cancel can actually reach it. Cancellation and session setup are never
	// tracked, and started fires exactly here: the request is now addressable.
	if tracker, ok := d.adapter.(requestTracker); ok && req.Method != protocol.MethodCancel &&
		req.Method != protocol.MethodHandshake && req.Method != protocol.MethodDisconnect {
		if requestID := requestIDFromParams(req.Params); requestID != "" {
			if end := tracker.TrackRequest(sessionIDFromParams(req.Params), requestID); end != nil {
				defer end()
			}
		}
	}
	if started != nil {
		started()
	}

	switch req.Method {
	case protocol.MethodHandshake:
		var params protocol.OumvHandshakeParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := d.adapter.Handshake(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	case protocol.MethodObserve:
		var params protocol.ObserveParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := d.adapter.Observe(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	case protocol.MethodUnderstand:
		var params protocol.UnderstandParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := d.adapter.Understand(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	case protocol.MethodGetSource:
		var params protocol.GetSourceParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := d.adapter.GetSource(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	case protocol.MethodApplyEdit:
		var params protocol.ApplyEditParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := d.adapter.ApplyEdit(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	case protocol.MethodVerify:
		var params protocol.VerifyParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := d.adapter.Verify(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	// Wire 1.6.0 optional surface (spec §3/§4.4/§14): a runtime that does not
	// implement the method answers -32601 like any unknown method.
	case protocol.MethodPreviewEdit:
		impl, ok := d.adapter.(protocol.PreviewEditor)
		if !ok {
			return protocol.NewErrorResponse(req.ID, protocol.NewMethodNotFoundError(req.Method))
		}
		var params protocol.PreviewEditParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := impl.PreviewEdit(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	case protocol.MethodCancel:
		impl, ok := d.adapter.(protocol.Canceller)
		if !ok {
			return protocol.NewErrorResponse(req.ID, protocol.NewMethodNotFoundError(req.Method))
		}
		var params protocol.CancelParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := impl.Cancel(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	case protocol.MethodIndex:
		impl, ok := d.adapter.(protocol.Indexer)
		if !ok {
			return protocol.NewErrorResponse(req.ID, protocol.NewMethodNotFoundError(req.Method))
		}
		var params protocol.IndexParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := impl.Index(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	case protocol.MethodQuery:
		impl, ok := d.adapter.(protocol.Querier)
		if !ok {
			return protocol.NewErrorResponse(req.ID, protocol.NewMethodNotFoundError(req.Method))
		}
		var params protocol.QueryParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := impl.Query(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	case protocol.MethodBuild:
		impl, ok := d.adapter.(protocol.Builder)
		if !ok {
			return protocol.NewErrorResponse(req.ID, protocol.NewMethodNotFoundError(req.Method))
		}
		var params protocol.BuildParams
		if len(req.Params) > 0 {
			if err := json.Unmarshal(req.Params, &params); err != nil {
				return protocol.NewErrorResponse(req.ID, protocol.NewInvalidParamsError(err.Error()))
			}
		}
		res, oumvErr := impl.Build(ctx, &params)
		if oumvErr != nil {
			return protocol.NewErrorResponse(req.ID, oumvErr)
		}
		return protocol.NewSuccessResponse(req.ID, res)

	default:
		return protocol.NewErrorResponse(req.ID, protocol.NewMethodNotFoundError(req.Method))
	}
}
