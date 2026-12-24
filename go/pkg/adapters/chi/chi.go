package chi

import (
	"database/sql"
	"fmt"
	"net/http"
	"os"
	"reflect"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/go-chi/chi/v5"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/db"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/transport"
)

// statusWriter keeps the response status for the L4 trace without buffering the body.
type statusWriter struct {
	http.ResponseWriter
	status int
}

func (w *statusWriter) WriteHeader(code int) {
	w.status = code
	w.ResponseWriter.WriteHeader(code)
}

// Options defines configuration for the Chi OUMV adapter.
type Options struct {
	RPCPath string // Default: "/__oumv/rpc"
	// DB, when set, wires the database/sql rollback sandbox (spec §4 verify.sandbox
	// and §14.2 oumv/query).
	DB *sql.DB
	// PublicURL, when set, makes Mount write the §9.2 discovery descriptor for the
	// origin the app actually serves; TOKENSAFE_OUMV_APP_URL is the fallback.
	PublicURL string
}

// Mount auto-discovers all routes in the Chi router and mounts the OUMV JSON-RPC endpoint if enabled.
func Mount(r chi.Router, rt *oumv.Runtime, opts ...Options) error {
	if rt == nil || !rt.IsEnabled() || !rt.Config().Transport.Enabled {
		return nil
	}

	rpcPath := rt.Config().Transport.Path
	if rpcPath == "" {
		rpcPath = "/__oumv/rpc"
	}
	if len(opts) > 0 && opts[0].RPCPath != "" {
		rpcPath = opts[0].RPCPath
	}

	// 1. Walk the route tree and populate L1 Surface. The injector anchors Mount at
	// router construction (middleware is frozen at route registration), so the walk
	// is repeated on the first request that sees a larger route table.
	var routeMu sync.Mutex
	knownRoutes := -1
	captureRoutes := func() error {
		routes := 0
		walkErr := chi.Walk(r, func(method, route string, handler http.Handler, middlewares ...func(http.Handler) http.Handler) error {
			routes++
			// Avoid registering the internal OUMV endpoint in the business surface
			if route == rpcPath {
				return nil
			}

			handlerName := "Handler"
			if handler != nil {
				handlerName = runtime.FuncForPC(reflect.ValueOf(handler).Pointer()).Name()
			}

			mwNames := make([]string, len(middlewares))
			for i, mw := range middlewares {
				fnName := runtime.FuncForPC(reflect.ValueOf(mw).Pointer()).Name()
				if fnName != "" {
					mwNames[i] = fnName
				} else {
					mwNames[i] = fmt.Sprintf("Middleware#%d", i+1)
				}
			}

			rt.RegisterRoute(method, route, handlerName, mwNames...)
			return nil
		})
		if walkErr == nil {
			knownRoutes = routes
		}
		return walkErr
	}

	if walkErr := captureRoutes(); walkErr != nil {
		return walkErr
	}

	// 1b. L4 traces: chi freezes the handler chain at registration, so this
	// middleware only covers routes registered after Mount. The injector places
	// Mount right after chi.NewRouter() for that reason; a late manual mount is
	// still supported, just without L4 (chi panics if Use follows registration).
	if knownRoutes <= 0 {
		r.Use(func(next http.Handler) http.Handler {
			return http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
				routeMu.Lock()
				_ = captureRoutes()
				routeMu.Unlock()
				start := time.Now()
				status := &statusWriter{ResponseWriter: w, status: http.StatusOK}
				next.ServeHTTP(status, req)
				pattern := chi.RouteContext(req.Context()).RoutePattern()
				if pattern == "" {
					pattern = req.URL.Path
				}
				rt.RecordTraceWithTraceparent(
					req.Method,
					req.URL.Path,
					pattern,
					"Handler",
					status.status,
					float64(time.Since(start).Microseconds())/1000.0,
					"",
					req.Header.Get("traceparent"),
				)
			})
		})
	}

	// 2. Wire the router for in-memory oumv/verify (no extra configuration needed).
	rt.SetHandler(r)
	if len(opts) > 0 && opts[0].DB != nil {
		rt.SetDBSandbox(db.NewSandbox(opts[0].DB))
	}

	// 3. Mount OUMV JSON-RPC endpoint.
	// NOTE: chi requires all middlewares before route registration, so Mount
	// cannot inject request tracing on already-registered routes. For runtime
	// causality evidence, serve through the universal wrapper instead:
	//   http.ListenAndServe(addr, oumv.TraceHandler(rt, r))
	dispatcher := transport.NewDispatcher(rt)
	httpOpts := transport.HTTPOptions{
		AuthToken:              rt.Config().Security.AuthToken,
		AuthenticationRequired: rt.Config().Security.AuthenticationRequired,
		AllowedOrigins:         rt.Config().Security.AllowedOrigins,
		AllowedHosts:           rt.Config().Security.AllowedHosts,
		Disabled:               false,
	}
	// POST/OPTIONS for JSON-RPC; GET on the same path is the WebSocket upgrade.
	r.Post(rpcPath, transport.NewHTTPHandler(dispatcher, httpOpts).ServeHTTP)
	r.Options(rpcPath, transport.NewHTTPHandler(dispatcher, httpOpts).ServeHTTP)
	eventsPath := strings.TrimSuffix(rpcPath, "/rpc") + "/events"
	// §12: one authorizer for every binding, so SSE/WS cannot be the unguarded door.
	authorizer := transport.NewAuthorizer(rt.Config().Security.AuthToken, rt.Config().Security.AuthenticationRequired)
	sseHandler := transport.NewSSEHandler(rt, transport.SSEOptions{Auth: authorizer, Origin: httpOpts.OriginPolicy()})
	wsHandler := transport.NewWSHandler(transport.NewDispatcher(rt), rt, transport.WSOptions{Auth: authorizer, Origin: httpOpts.OriginPolicy()})
	r.Get(eventsPath, func(w http.ResponseWriter, req *http.Request) {
		sseHandler.ServeHTTP(w, req)
	})
	r.Get(rpcPath, func(w http.ResponseWriter, req *http.Request) {
		wsHandler.ServeHTTP(w, req)
	})
	rt.SetTransports("http", "sse", "ws")

	// §9.2: only a known origin is written; a mounted runtime cannot recover the
	// listen address itself and must not trust a request Host for it.
	if len(opts) > 0 {
		if base := oumv.DescriptorBaseURL(opts[0].PublicURL); base != "" {
			_, _ = rt.WriteDescriptor(oumv.DescriptorURL(base, rpcPath))
		}
	} else if base := oumv.DescriptorBaseURL(""); base != "" {
		_, _ = rt.WriteDescriptor(oumv.DescriptorURL(base, rpcPath))
	}

	return nil
}

// AutoMount creates a development runtime rooted at the current working directory
// and mounts it on the router. See gin.AutoMount for the fail-closed semantics:
// the config is resolved through ResolveRuntimeConfig, so production without a
// token mounts nothing.
func AutoMount(r chi.Router, opts ...Options) (*oumv.Runtime, error) {
	cfg, cfgErr := oumv.ResolveRuntimeConfig(oumv.DefaultDevelopmentRuntimeConfig())
	if cfgErr != nil {
		cfg = oumv.RuntimeConfig{}
	}
	rt := oumv.NewRuntime(oumv.Config{Runtime: &cfg})
	if !rt.IsEnabled() || !rt.Config().Transport.Enabled {
		// A silent 404 is the worst failure mode for a zero-config dev mount: say
		// which switch is missing instead of looking like a routing bug.
		fmt.Fprintf(os.Stderr,
			"tokensafe: OUMV not mounted (environment=%q, no auth token); run through `tokensafe run-backend`, "+
				"set TOKENSAFE_OUMV_AUTOMOUNT=1 or APP_ENV=development for a local run, "+
				"or TOKENSAFE_OUMV_AUTH_TOKEN in production\n", cfg.Environment)
	}
	if err := Mount(r, rt, opts...); err != nil {
		return nil, err
	}
	return rt, nil
}

// AutoMountAndServe replaces http.ListenAndServe(addr, r): it mounts the runtime
// and serves through oumv.ListenAndServe, so the §9.2 discovery descriptor carries
// the real bound port and disappears on shutdown.
func AutoMountAndServe(r chi.Router, addr string) error {
	rt, err := AutoMount(r)
	if err != nil {
		return err
	}
	return oumv.ListenAndServe(rt, addr, r)
}
