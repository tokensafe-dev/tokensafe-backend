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
	Disabled               bool
}

// MaxBodyBytes is the §2.2 body ceiling: a larger body is refused with HTTP 413
// before parsing, so a runtime never buffers an unbounded payload.
const MaxBodyBytes = 8 << 20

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

	origin := r.Header.Get("Origin")

	// 1. CORS Origin validation
	if len(h.opts.AllowedOrigins) > 0 {
		allowed := false
		for _, o := range h.opts.AllowedOrigins {
			if o == "*" || (origin != "" && (o == origin || strings.EqualFold(o, origin))) {
				allowed = true
				break
			}
		}

		if origin != "" && !allowed {
			http.Error(w, "Forbidden origin", http.StatusForbidden)
			return
		}

		if allowed && origin != "" {
			w.Header().Set("Access-Control-Allow-Origin", origin)
		}
	} else if h.opts.AuthenticationRequired || strings.TrimSpace(h.opts.AuthToken) != "" {
		// When authentication is required and no explicit allowed origins are set,
		// do not emit wildcard CORS. If Origin is present, reject cross-origin unless explicitly allowed.
		if origin != "" {
			http.Error(w, "Cross-origin requests forbidden without explicit allowed origins", http.StatusForbidden)
			return
		}
	} else {
		// Local unauthenticated development fallback
		if origin != "" {
			w.Header().Set("Access-Control-Allow-Origin", origin)
		} else {
			w.Header().Set("Access-Control-Allow-Origin", "*")
		}
	}

	w.Header().Set("Access-Control-Allow-Methods", "POST, OPTIONS")
	w.Header().Set("Access-Control-Allow-Headers", "Content-Type, Authorization, X-OUMV-Session-Token")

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
	defer r.Body.Close()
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
		responses := make([]*protocol.OumvResponse, 0, len(items))
		for _, item := range items {
			var probe struct {
				ID interface{} `json:"id"`
			}
			_ = json.Unmarshal(item, &probe)
			resp := h.dispatcher.Handle(r.Context(), item)
			if probe.ID == nil {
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
