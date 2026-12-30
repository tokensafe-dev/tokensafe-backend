package transport

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strings"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// HTTPOptions defines transport security, authentication, and origin policies.
type HTTPOptions struct {
	AuthToken              string
	AuthenticationRequired bool
	AllowedOrigins         []string
	// AllowedHosts extends the loopback Host allowlist (DNS-rebinding guard) when
	// no token is configured, e.g. a LAN name or a dev proxy hostname.
	AllowedHosts []string
	Disabled     bool
}

// OriginPolicy derives the shared cross-site guard from these options.
func (o HTTPOptions) OriginPolicy() OriginPolicy {
	return OriginPolicy{
		AllowedOrigins:  o.AllowedOrigins,
		AllowedHosts:    o.AllowedHosts,
		TokenConfigured: NewAuthorizer(o.AuthToken, o.AuthenticationRequired).Enabled(),
	}
}

// MaxBodyBytes is the §2.2 body ceiling: a larger body is refused with HTTP 413
// before parsing, so a runtime never buffers an unbounded payload.
const MaxBodyBytes = 8 << 20

// MaxBatchSize bounds the number of entries in a single JSON-RPC batch array.
const MaxBatchSize = 64

// mediaType strips the parameters from a Content-Type header.
func mediaType(value string) string {
	return strings.ToLower(strings.TrimSpace(strings.SplitN(value, ";", 2)[0]))
}

// HTTPHandler implements http.Handler for serving JSON-RPC 2.0 OUMV requests.
type HTTPHandler struct {
	dispatcher *Dispatcher
	opts       HTTPOptions
}

// NewHTTPHandler wraps a dispatcher in a standard net/http handler with optional security settings.
func NewHTTPHandler(dispatcher *Dispatcher, opts ...HTTPOptions) *HTTPHandler {
	var opt HTTPOptions
	if len(opts) > 0 {
		opt = opts[0]
	}
	return &HTTPHandler{
		dispatcher: dispatcher,
		opts:       opt,
	}
}

// ServeHTTP handles incoming HTTP requests with authentication, CORS validation, and method enforcement.
func (h *HTTPHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if h.opts.Disabled {
		http.NotFound(w, r)
		return
	}

	// 1. Origin / Host (DNS rebinding) guard, shared with SSE and WS. A refused
	// request gets a bare 403 with no CORS headers; an accepted Origin is
	// reflected (never `*`).
	decision, ok := h.opts.OriginPolicy().Guard(w, r)
	if !ok {
		return
	}
	w.Header().Add("Vary", "Origin")
	if decision.AllowOrigin != "" {
		w.Header().Set("Access-Control-Allow-Origin", decision.AllowOrigin)
	}

	w.Header().Set("Access-Control-Allow-Methods", "POST, OPTIONS")
	w.Header().Set("Access-Control-Allow-Headers", "Content-Type, Authorization, X-OUMV-Auth-Token, X-OUMV-Session-Token")

	if r.Method == http.MethodOptions {
		w.WriteHeader(http.StatusNoContent)
		return
	}

	if r.Method != http.MethodPost {
		http.Error(w, "Method not allowed, OUMV RPC requires POST", http.StatusMethodNotAllowed)
		return
	}

	// 2. Authentication enforcement (§12: refused before dispatch, 401 + -32007)
	if authz := NewAuthorizer(h.opts.AuthToken, h.opts.AuthenticationRequired); !authz.Authorized(r) {
		authz.Refuse(w)
		return
	} else if !authz.PeerAllowed(r) {
		// A token authenticates remote peers; without one the network peer itself
		// must be loopback — Host is spoofable behind a reverse proxy.
		RefusePeer(w)
		return
	}

	// §2.2: the body must be JSON; anything else is a transport failure (415).
	if mediaType(r.Header.Get("Content-Type")) != "application/json" {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnsupportedMediaType)
		_ = json.NewEncoder(w).Encode(protocol.NewErrorResponse(nil, &protocol.OumvError{
			Code:    protocol.ErrInvalidRequest,
			Message: "INVALID_REQUEST: Content-Type must be application/json",
		}))
		return
	}

	// 3. Process JSON-RPC Request body (§2.2 maxBodyBytes -> 413)
	if r.Body == nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		_ = json.NewEncoder(w).Encode(protocol.NewErrorResponse(nil, &protocol.OumvError{
			Code:    protocol.ErrInvalidRequest,
			Message: "INVALID_REQUEST: empty request body",
		}))
		return
	}
	defer r.Body.Close()
	body, err := io.ReadAll(io.LimitReader(r.Body, MaxBodyBytes+1))
	if err != nil {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusBadRequest)
		_ = json.NewEncoder(w).Encode(protocol.NewErrorResponse(nil, &protocol.OumvError{
			Code:    protocol.ErrInternalError,
			Message: "Failed to read request body: " + err.Error(),
		}))
		return
	}
	if len(body) > MaxBodyBytes {
		w.WriteHeader(http.StatusRequestEntityTooLarge)
		return
	}

	trimmed := bytes.TrimSpace(body)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)

	// Spec §2.2: a JSON-RPC batch (array) is supported; notifications (no id) get
	// no response entry.
	if len(trimmed) > 0 && trimmed[0] == '[' {
		var items []json.RawMessage
		if err := json.Unmarshal(trimmed, &items); err != nil {
			_ = json.NewEncoder(w).Encode(protocol.NewErrorResponse(nil, &protocol.OumvError{
				Code:    protocol.ErrParseError,
				Message: "Parse error: " + err.Error(),
			}))
			return
		}
		if len(items) > MaxBatchSize {
			_ = json.NewEncoder(w).Encode(protocol.NewErrorResponse(nil, &protocol.OumvError{
				Code:    protocol.ErrInvalidRequest,
				Message: "INVALID_REQUEST: batch exceeds maximum size",
			}))
			return
		}
		responses := make([]*protocol.OumvResponse, 0, len(items))
		for _, item := range items {
			var req protocol.OumvRequest
			if err := json.Unmarshal(item, &req); err != nil {
				responses = append(responses, protocol.NewErrorResponse(nil, &protocol.OumvError{
					Code:    protocol.ErrParseError,
					Message: "Parse error: " + err.Error(),
				}))
				continue
			}
			isNotification := req.ID == nil
			resp := h.dispatcher.handleParsed(r.Context(), &req)
			if isNotification {
				// §2.2: a notification (no id) gets no response entry, even when
				// the method itself answers an error.
				continue
			}
			responses = append(responses, resp)
		}
		if len(responses) == 0 {
			// An empty batch (or one holding only notifications) is an invalid
			// request: answer one error object, never an empty array.
			_ = json.NewEncoder(w).Encode(protocol.NewErrorResponse(nil, &protocol.OumvError{
				Code:    protocol.ErrInvalidRequest,
				Message: "INVALID_REQUEST: empty batch",
			}))
			return
		}
		_ = json.NewEncoder(w).Encode(responses)
		return
	}

	resp := h.dispatcher.Handle(r.Context(), body)
	_ = json.NewEncoder(w).Encode(resp)
}
