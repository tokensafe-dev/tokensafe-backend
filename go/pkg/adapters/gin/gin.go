package gin

import (
	"database/sql"
	"fmt"
	"os"
	"reflect"
	stdruntime "runtime"
	"strings"
	"sync"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/db"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/transport"
)

// Options defines configuration for the Gin OUMV adapter.
type Options struct {
	RPCPath string // Default: "/__oumv/rpc"
	// DB, when set, wires the database/sql rollback sandbox (spec §4 verify.sandbox
	// and §14.2 oumv/query) — the explicit equivalent of the .NET AddDbContext scan.
	DB *sql.DB
	// PublicURL, when set, makes Mount write the §9.2 discovery descriptor for the
	// origin the app actually serves (e.g. "http://127.0.0.1:8080"). A mounted
	// runtime cannot recover the listen address itself; TOKENSAFE_OUMV_APP_URL is
	// the environment fallback, and AutoMountAndServe reads the bound port instead.
	PublicURL string
}

// Mount auto-discovers all routes in the Gin engine and mounts the OUMV JSON-RPC endpoint if enabled.
func Mount(r *gin.Engine, rt *oumv.Runtime, opts ...Options) {
	if rt == nil || !rt.IsEnabled() || !rt.Config().Transport.Enabled {
		return
	}

	rpcPath := rt.Config().Transport.Path
	if rpcPath == "" {
		rpcPath = "/__oumv/rpc"
	}
	if len(opts) > 0 && opts[0].RPCPath != "" {
		rpcPath = opts[0].RPCPath
	}

	// 1. Introspect all registered routes for L1 Surface. When the handler func is
	// available, register its source location too, so observe L3 also accepts the
	// endpoint target (e.g. "POST /api/products"). Mount may run before the routes
	// are registered (the injector anchors it at router construction so the trace
	// middleware reaches every handler), so the capture is repeated on the first
	// request that sees a larger route table.
	var routeMu sync.Mutex
	knownRoutes := -1
	captureRoutes := func() {
		routes := r.Routes()
		if len(routes) == knownRoutes {
			return
		}
		knownRoutes = len(routes)
		for _, route := range routes {
			if route.Path == rpcPath {
				continue
			}
			if route.HandlerFunc != nil {
				pc := reflect.ValueOf(route.HandlerFunc).Pointer()
				if fn := stdruntime.FuncForPC(pc); fn != nil {
					file, line := fn.FileLine(pc)
					rt.RegisterRouteSource(route.Method, route.Path, route.Handler, file, line)
					continue
				}
			}
			rt.RegisterRoute(route.Method, route.Path, route.Handler)
		}
	}
	captureRoutes()

	// 2. Trace middleware: records every request execution (L4 evidence for
	// Understand causality). Gin freezes a route's handler chain at registration,
	// so the injector mounts the runtime at router construction; a late manual
	// mount still gets traces only for routes registered afterwards.
	r.Use(func(c *gin.Context) {
		routeMu.Lock()
		captureRoutes()
		routeMu.Unlock()
		start := time.Now()
		c.Next()
		route := c.FullPath()
		if route == "" {
			route = c.Request.URL.Path
		}
		errMsg := ""
		if len(c.Errors) > 0 {
			errMsg = c.Errors.String()
		}
		rt.RecordTrace(
			c.Request.Method,
			c.Request.URL.Path,
			route,
			c.HandlerName(),
			c.Writer.Status(),
			float64(time.Since(start).Microseconds())/1000.0,
			errMsg,
		)
	})

	// 3. Wire the engine for in-memory oumv/verify (no extra configuration needed).
	rt.SetHandler(r)
	if len(opts) > 0 && opts[0].DB != nil {
		rt.SetDBSandbox(db.NewSandbox(opts[0].DB))
	}

	// 4. Mount OUMV JSON-RPC endpoint
	dispatcher := transport.NewDispatcher(rt)
	httpOpts := transport.HTTPOptions{
		AuthToken:              rt.Config().Security.AuthToken,
		AuthenticationRequired: rt.Config().Security.AuthenticationRequired,
		AllowedOrigins:         rt.Config().Security.AllowedOrigins,
		AllowedHosts:           rt.Config().Security.AllowedHosts,
		Disabled:               false,
	}
	handler := transport.NewHTTPHandler(dispatcher, httpOpts)

	dispatcherForWS := transport.NewDispatcher(rt)
	eventsPath := strings.TrimSuffix(rpcPath, "/rpc") + "/events"
	// §12: one authorizer for every binding, so SSE/WS cannot be the unguarded door.
	authorizer := transport.NewAuthorizer(rt.Config().Security.AuthToken, rt.Config().Security.AuthenticationRequired)
	r.GET(eventsPath, gin.WrapH(transport.NewSSEHandler(rt, transport.SSEOptions{Auth: authorizer, Origin: httpOpts.OriginPolicy()})))
	r.GET(rpcPath, gin.WrapH(transport.NewWSHandler(dispatcherForWS, rt, transport.WSOptions{Auth: authorizer, Origin: httpOpts.OriginPolicy()})))
	// POST/OPTIONS only: GET on this path is the WebSocket upgrade.
	r.POST(rpcPath, gin.WrapH(handler))
	r.OPTIONS(rpcPath, gin.WrapH(handler))
	rt.SetTransports("http", "sse", "ws")

	// §9.2: a mounted runtime writes the descriptor only when the origin is known,
	// and never guesses it from a request Host (the file carries the session token).
	if len(opts) > 0 {
		if base := oumv.DescriptorBaseURL(opts[0].PublicURL); base != "" {
			_, _ = rt.WriteDescriptor(oumv.DescriptorURL(base, rpcPath))
		}
	} else if base := oumv.DescriptorBaseURL(""); base != "" {
		_, _ = rt.WriteDescriptor(oumv.DescriptorURL(base, rpcPath))
	}
}

// AutoMount creates a development runtime rooted at the current working directory
// and mounts it on the engine — the one-call integration used by `tokensafe inject`
// and by generated projects.
//
// The config goes through ResolveRuntimeConfig, so a production/staging tier
// without TOKENSAFE_OUMV_AUTH_TOKEN stays disabled (no route is mounted), and
// TOKENSAFE_OUMV_ENABLED / TOKENSAFE_OUMV_READ_ONLY are honoured. Outside
// development the defaults fail closed; pass a token to expose the runtime.
func AutoMount(r *gin.Engine, opts ...Options) *oumv.Runtime {
	cfg, err := oumv.ResolveRuntimeConfig(oumv.DefaultDevelopmentRuntimeConfig())
	if err != nil {
		// Fail closed: a config that cannot satisfy the security rules mounts nothing.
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
	Mount(r, rt, opts...)
	return rt
}

// AutoMountAndServe replaces r.Run(addr): it mounts the runtime and serves through
// oumv.ListenAndServe, so the §9.2 discovery descriptor carries the real bound port
// and disappears on shutdown.
func AutoMountAndServe(r *gin.Engine, addr string) error {
	return oumv.ListenAndServe(AutoMount(r), addr, r)
}
