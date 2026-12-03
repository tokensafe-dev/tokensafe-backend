package core

import (
	"bytes"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"time"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/transport"
)

// HandlerFunc defines the standard handler signature for TokenSafe core.
type HandlerFunc func(c *Context) error

// RouteEntry stores registered route metadata and handler.
type RouteEntry struct {
	Method      string
	Path        string
	Handler     HandlerFunc
	RequestDTO  map[string]interface{}
	ResponseDTO map[string]interface{}
	Middlewares []string
}

// AppConfig defines options for initializing the framework application.
type AppConfig struct {
	Name         string
	Version      string
	WorkspaceDir string
	RPCPath      string // Default: "/__oumv/rpc"
	DB           *sql.DB
	OUMV         *oumv.RuntimeConfig
	// WriteTimeout bounds a response write; 0 (the default) leaves it unlimited so
	// SSE/WebSocket streams are never severed mid-flight.
	WriteTimeout time.Duration
}

// App is the first-class agent-native Go backend framework.
type App struct {
	name          string
	version       string
	workspaceDir  string
	rpcPath       string
	db            *sql.DB
	routes        []RouteEntry
	middlewares   []func(http.Handler) http.Handler
	dryRunHook    func(http.Handler) http.Handler
	runtime       *oumv.Runtime
	runtimeConfig oumv.RuntimeConfig
	writeTimeout  time.Duration
	mux           *http.ServeMux
	mu            sync.RWMutex
}

// New creates a new TokenSafe application with native OUMV capabilities.
//
// It panics when the OUMV configuration is invalid (a wildcard origin with an
// auth token, a production tier without one, etc.). Use NewWithError when the
// caller wants to handle that error instead.
func New(configs ...AppConfig) *App {
	var cfg AppConfig
	if len(configs) > 0 {
		cfg = configs[0]
	}
	app, err := NewWithError(cfg)
	if err != nil {
		panic(fmt.Sprintf("OUMV configuration error: %v", err))
	}
	return app
}

// NewWithError is New without the panic: it returns the OUMV configuration error
// so a caller can fail closed (log and exit, or mount without the runtime).
func NewWithError(config AppConfig) (*App, error) {
	cfg := AppConfig{
		Name:         "tokensafe-app",
		Version:      "0.3.0",
		WorkspaceDir: ".",
		RPCPath:      "/__oumv/rpc",
		WriteTimeout: config.WriteTimeout,
	}
	if config.Name != "" {
		cfg.Name = config.Name
	}
	if config.Version != "" {
		cfg.Version = config.Version
	}
	if config.WorkspaceDir != "" {
		cfg.WorkspaceDir = config.WorkspaceDir
	}
	if config.RPCPath != "" {
		cfg.RPCPath = config.RPCPath
	}
	cfg.DB = config.DB
	cfg.OUMV = config.OUMV

	app := &App{
		name:         cfg.Name,
		version:      cfg.Version,
		workspaceDir: cfg.WorkspaceDir,
		rpcPath:      cfg.RPCPath,
		db:           cfg.DB,
		writeTimeout: cfg.WriteTimeout,
		routes:       make([]RouteEntry, 0),
		middlewares:  make([]func(http.Handler) http.Handler, 0),
		mux:          http.NewServeMux(),
	}

	// Resolve OUMV Runtime configuration
	var baseCfg *oumv.RuntimeConfig
	if cfg.OUMV != nil {
		baseCfg = cfg.OUMV
	} else {
		baseCfg = &oumv.RuntimeConfig{
			Name:         cfg.Name,
			Version:      cfg.Version,
			WorkspaceDir: cfg.WorkspaceDir,
			Transport: oumv.TransportConfig{
				Path: cfg.RPCPath,
			},
		}
	}
	rCfg, err := oumv.ResolveRuntimeConfig(baseCfg)
	if err != nil {
		return nil, err
	}
	app.runtimeConfig = rCfg

	// Initialize internal OUMV runtime
	app.runtime = oumv.NewRuntime(oumv.Config{
		Name:         cfg.Name,
		Version:      cfg.Version,
		WorkspaceDir: cfg.WorkspaceDir,
		Handler:      app,
		Runtime:      &rCfg,
	})

	// Mount OUMV RPC endpoint ONLY when enabled and transport is active
	if rCfg.Enabled && rCfg.Transport.Enabled {
		dispatcher := transport.NewDispatcher(app.runtime)
		httpOpts := transport.HTTPOptions{
			AuthToken:              rCfg.Security.AuthToken,
			AuthenticationRequired: rCfg.Security.AuthenticationRequired,
			AllowedOrigins:         rCfg.Security.AllowedOrigins,
			AllowedHosts:           rCfg.Security.AllowedHosts,
			Disabled:               false,
		}
		app.mux.Handle(app.rpcPath, transport.NewHTTPHandler(dispatcher, httpOpts))
	}

	return app, nil
}

// Runtime returns the internal OUMV runtime adapter.
func (a *App) Runtime() *oumv.Runtime {
	return a.runtime
}

// OUMVConfig returns the resolved OUMV runtime configuration.
func (a *App) OUMVConfig() oumv.RuntimeConfig {
	return a.runtimeConfig
}

// IsOUMVEnabled returns whether OUMV is active in this process.
func (a *App) IsOUMVEnabled() bool {
	return a.runtimeConfig.Enabled
}

// WithDB attaches a database connection to the application.
func (a *App) WithDB(database *sql.DB) *App {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.db = database
	return a
}

// Use adds global middlewares to the application.
func (a *App) Use(mw func(http.Handler) http.Handler) *App {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.middlewares = append(a.middlewares, mw)
	return a
}

// WithDryRunHook registers a custom dry-run transaction or snapshot interceptor.
func (a *App) WithDryRunHook(hook func(http.Handler) http.Handler) *App {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.dryRunHook = hook
	return a
}

// Handle registers an arbitrary HTTP method and path with full schema metadata.
func (a *App) Handle(method, path string, handler HandlerFunc, reqDTO, respDTO map[string]interface{}) {
	a.mu.Lock()
	defer a.mu.Unlock()

	entry := RouteEntry{
		Method:      strings.ToUpper(method),
		Path:        path,
		Handler:     handler,
		RequestDTO:  reqDTO,
		ResponseDTO: respDTO,
	}
	a.routes = append(a.routes, entry)

	// Register in OUMV L1 Surface
	a.runtime.RegisterRoute(entry.Method, entry.Path, "core.Handler")

	// Mount on internal ServeMux
	pattern := fmt.Sprintf("%s %s", entry.Method, entry.Path)
	a.mux.HandleFunc(pattern, func(w http.ResponseWriter, r *http.Request) {
		ctx := NewContext(w, r, a.db)
		if err := handler(ctx); err != nil {
			if httpErr, ok := err.(*HTTPError); ok {
				_ = ctx.JSON(httpErr.StatusCode, map[string]interface{}{
					"error":   httpErr.Message,
					"details": httpErr.Details,
				})
				return
			}
			http.Error(w, err.Error(), http.StatusInternalServerError)
		}
	})
}

// Get registers a GET endpoint.
func (a *App) Get(path string, handler HandlerFunc) {
	a.Handle("GET", path, handler, nil, nil)
}

// Post registers a POST endpoint.
func (a *App) Post(path string, handler HandlerFunc) {
	a.Handle("POST", path, handler, nil, nil)
}

// Put registers a PUT endpoint.
func (a *App) Put(path string, handler HandlerFunc) {
	a.Handle("PUT", path, handler, nil, nil)
}

// Delete registers a DELETE endpoint.
func (a *App) Delete(path string, handler HandlerFunc) {
	a.Handle("DELETE", path, handler, nil, nil)
}

// SimulateResponse holds the result of an in-memory HTTP dispatch.
type SimulateResponse struct {
	Code   int
	Header http.Header
	Body   []byte
}

// JSON decodes the response body into target.
func (s *SimulateResponse) JSON(target interface{}) error {
	return json.Unmarshal(s.Body, target)
}

// String returns response body as string.
func (s *SimulateResponse) String() string {
	return string(s.Body)
}

// Simulate executes an in-memory HTTP request against the application without network overhead.
func (a *App) Simulate(method, path string, body interface{}, headers ...map[string]string) *SimulateResponse {
	var bodyReader io.Reader
	if body != nil {
		if b, ok := body.([]byte); ok {
			bodyReader = bytes.NewReader(b)
		} else if str, ok := body.(string); ok {
			bodyReader = strings.NewReader(str)
		} else {
			b, _ := json.Marshal(body)
			bodyReader = bytes.NewReader(b)
		}
	}

	req := httptest.NewRequest(strings.ToUpper(method), path, bodyReader)
	// In-process verify dispatch is a loopback caller by construction: without a
	// token the transport only serves the local peer.
	req.RemoteAddr = "127.0.0.1:0"
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}

	for _, h := range headers {
		for k, v := range h {
			req.Header.Set(k, v)
		}
	}

	rec := httptest.NewRecorder()
	a.ServeHTTP(rec, req)

	return &SimulateResponse{
		Code:   rec.Code,
		Header: rec.Header(),
		Body:   rec.Body.Bytes(),
	}
}

// ServeHTTP satisfies http.Handler interface.
func (a *App) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	// Snapshot the dispatch chain under RLock: Use/WithDryRunHook may register
	// concurrently with in-flight requests (and the in-memory Simulate path).
	a.mu.RLock()
	mux := a.mux
	dryRunHook := a.dryRunHook
	middlewares := make([]func(http.Handler) http.Handler, len(a.middlewares))
	copy(middlewares, a.middlewares)
	a.mu.RUnlock()

	var handler http.Handler = mux

	// If dry-run requested, apply dry-run hook if configured
	if r.Header.Get("X-TokenSafe-Dry-Run") == "true" && dryRunHook != nil {
		handler = dryRunHook(handler)
	}

	// Apply global middlewares in reverse order
	for i := len(middlewares) - 1; i >= 0; i-- {
		handler = middlewares[i](handler)
	}
	handler.ServeHTTP(w, r)
}

// newHTTPServer builds the production HTTP server. WriteTimeout defaults to 0
// (unlimited) so SSE/WebSocket streams survive; set AppConfig.WriteTimeout to
// bound ordinary responses. ReadTimeout stays at 15s.
func (a *App) newHTTPServer(addr string) *http.Server {
	return &http.Server{
		Addr:         addr,
		Handler:      a,
		ReadTimeout:  15 * time.Second,
		WriteTimeout: a.writeTimeout,
	}
}

// Run starts the HTTP server listening on the specified address.
func (a *App) Run(addr string) error {
	server := a.newHTTPServer(addr)

	if a.runtimeConfig.Enabled && a.runtimeConfig.Transport.Enabled {
		fmt.Printf("🚀 TokenSafe backend application listening on %s\n", addr)
		fmt.Printf("⚡ OUMV JSON-RPC live runtime active on %s%s (environment: %s)\n", addr, a.rpcPath, a.runtimeConfig.Environment)
	} else {
		fmt.Printf("🔒 OUMV runtime disabled (environment: %s)\n", a.runtimeConfig.Environment)
		fmt.Printf("🚀 TokenSafe backend application listening on %s\n", addr)
	}
	return server.ListenAndServe()
}

// L2ContractForTarget returns the reflected L2 contract for a route if available.
func (a *App) L2ContractForTarget(method, path string) *protocol.L2ContractData {
	a.mu.RLock()
	defer a.mu.RUnlock()

	for _, r := range a.routes {
		if (r.Method == method || method == "") && r.Path == path {
			return &protocol.L2ContractData{
				Target:      fmt.Sprintf("%s %s", r.Method, r.Path),
				RequestDTO:  r.RequestDTO,
				ResponseDTO: r.ResponseDTO,
			}
		}
	}
	return nil
}
