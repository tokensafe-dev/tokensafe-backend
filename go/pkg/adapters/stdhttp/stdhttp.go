package stdhttp

import (
	"bufio"
	"database/sql"
	"fmt"
	"net"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/db"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/transport"
)

// ServeMux is a drop-in replacement for standard http.ServeMux that automatically
// registers routes in the OUMV L1 Surface catalog.
type ServeMux struct {
	*http.ServeMux
	runtime   *oumv.Runtime
	routes    []string
	mu        sync.RWMutex
	publicURL string
}

// NewServeMux wraps or creates a ServeMux with OUMV auto-introspection enabled.
func NewServeMux(rt *oumv.Runtime) *ServeMux {
	return &ServeMux{
		ServeMux: http.NewServeMux(),
		runtime:  rt,
		routes:   make([]string, 0),
	}
}

// SetDB wires the database/sql rollback sandbox (spec §4 verify.sandbox and
// §14.2 oumv/query) without changing NewServeMux's signature.
func (m *ServeMux) SetDB(sqlDB *sql.DB) {
	if m.runtime != nil && sqlDB != nil {
		m.runtime.SetDBSandbox(db.NewSandbox(sqlDB))
	}
}

// SetPublicURL names the origin the app serves (e.g. "http://127.0.0.1:8080"),
// so Mount can write the §9.2 discovery descriptor. TOKENSAFE_OUMV_APP_URL is the
// fallback; without either, the mounted runtime is discoverable only by port scan.
func (m *ServeMux) SetPublicURL(url string) {
	m.publicURL = strings.TrimSpace(url)
}

// Handle registers the handler for the given pattern and exposes it to OUMV.
func (m *ServeMux) Handle(pattern string, handler http.Handler) {
	m.registerPattern(pattern)
	m.ServeMux.Handle(pattern, handler)
}

// HandleFunc registers the handler function for the given pattern and exposes it to OUMV.
func (m *ServeMux) HandleFunc(pattern string, handler func(http.ResponseWriter, *http.Request)) {
	m.registerPattern(pattern)
	m.ServeMux.HandleFunc(pattern, handler)
}

func (m *ServeMux) registerPattern(pattern string) {
	m.mu.Lock()
	defer m.mu.Unlock()

	method := "ALL"
	path := pattern

	// Go 1.22+ supports "METHOD /path" pattern syntax
	parts := strings.SplitN(pattern, " ", 2)
	if len(parts) == 2 {
		method = parts[0]
		path = parts[1]
	}

	m.routes = append(m.routes, pattern)
	if m.runtime != nil {
		m.runtime.RegisterRoute(method, path, "stdhttp.Handler")
	}
}

// Mount mounts the OUMV JSON-RPC endpoint (default: /__oumv/rpc) onto the mux if enabled.
func (m *ServeMux) Mount(rpcPath string) {
	if m.runtime == nil || !m.runtime.IsEnabled() || !m.runtime.Config().Transport.Enabled {
		return
	}
	if rpcPath == "" {
		rpcPath = m.runtime.Config().Transport.Path
	}
	if rpcPath == "" {
		rpcPath = "/__oumv/rpc"
	}
	dispatcher := transport.NewDispatcher(m.runtime)
	httpOpts := transport.HTTPOptions{
		AuthToken:              m.runtime.Config().Security.AuthToken,
		AuthenticationRequired: m.runtime.Config().Security.AuthenticationRequired,
		AllowedOrigins:         m.runtime.Config().Security.AllowedOrigins,
		AllowedHosts:           m.runtime.Config().Security.AllowedHosts,
		Disabled:               false,
	}
	// POST/OPTIONS for JSON-RPC; GET on the same path is the WebSocket upgrade.
	m.ServeMux.Handle("POST "+rpcPath, transport.NewHTTPHandler(dispatcher, httpOpts))
	m.ServeMux.Handle("OPTIONS "+rpcPath, transport.NewHTTPHandler(dispatcher, httpOpts))
	eventsPath := strings.TrimSuffix(rpcPath, "/rpc") + "/events"
	// §12: one authorizer for every binding, so SSE/WS cannot be the unguarded door.
	authorizer := transport.NewAuthorizer(m.runtime.Config().Security.AuthToken, m.runtime.Config().Security.AuthenticationRequired)
	m.ServeMux.Handle("GET "+eventsPath, transport.NewSSEHandler(m.runtime, transport.SSEOptions{Auth: authorizer, Origin: httpOpts.OriginPolicy()}))
	m.ServeMux.Handle("GET "+rpcPath, transport.NewWSHandler(transport.NewDispatcher(m.runtime), m.runtime, transport.WSOptions{Auth: authorizer, Origin: httpOpts.OriginPolicy()}))
	// Wire the mux for in-memory oumv/verify (no extra configuration needed).
	m.runtime.SetHandler(m)
	// Advertise exactly the transports mounted above (spec §2.3/§2.4).
	m.runtime.SetTransports("http", "sse", "ws")
	// §9.2: only a known origin is written, never a request Host.
	if base := oumv.DescriptorBaseURL(m.publicURL); base != "" {
		_, _ = m.runtime.WriteDescriptor(oumv.DescriptorURL(base, rpcPath))
	}
}

// ServeHTTP dispatches with request tracing so Understand(causality) gets
// real runtime evidence (L4 traces) for every observed execution.
func (m *ServeMux) ServeHTTP(w http.ResponseWriter, req *http.Request) {
	if m.runtime == nil {
		m.ServeMux.ServeHTTP(w, req)
		return
	}
	start := time.Now()
	recorder := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
	m.ServeMux.ServeHTTP(recorder, req)
	m.runtime.RecordTraceWithTraceparent(
		req.Method,
		req.URL.Path,
		req.URL.Path,
		"stdhttp.Handler",
		recorder.status,
		float64(time.Since(start).Microseconds())/1000.0,
		"",
		req.Header.Get("traceparent"),
	)
}

// statusRecorder captures the response status code without buffering the body.
type statusRecorder struct {
	http.ResponseWriter
	status      int
	wroteHeader bool
}

func (r *statusRecorder) WriteHeader(code int) {
	if !r.wroteHeader {
		r.status = code
		r.wroteHeader = true
	}
	r.ResponseWriter.WriteHeader(code)
}

// Hijack forwards to the underlying writer: the WebSocket binding upgrades the
// connection, and a wrapper that hides http.Hijacker turns every upgrade into 500.
func (r *statusRecorder) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	hijacker, ok := r.ResponseWriter.(http.Hijacker)
	if !ok {
		return nil, nil, fmt.Errorf("stdhttp: underlying ResponseWriter does not support hijacking")
	}
	return hijacker.Hijack()
}

// Flush keeps SSE streaming working through the tracing wrapper.
func (r *statusRecorder) Flush() {
	if flusher, ok := r.ResponseWriter.(http.Flusher); ok {
		flusher.Flush()
	}
}
