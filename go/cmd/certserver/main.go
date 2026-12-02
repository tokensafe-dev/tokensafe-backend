// Command certserver is a live net/http application used only by
// go/certify-transports.sh: it mounts the stdhttp adapter (HTTP + SSE + WS) and a
// database/sql sandbox, so oumv-certify can produce real transport certificates.
package main

import (
	"flag"
	"log"
	"net"
	"net/http"
	"os"
	"time"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/stdhttp"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/db"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
)

func main() {
	addr := flag.String("addr", "127.0.0.1:8090", "listen address")
	workspace := flag.String("workspace", "", "workspace directory the fixtures edit")
	// §12: the harness starts the certserver with a token so the auth refusal
	// cases are certified against the real binding.
	token := flag.String("token", "", "session token the adapter must require")
	flag.Parse()

	if *workspace == "" {
		wd, err := os.Getwd()
		if err != nil {
			log.Fatalf("workspace: %v", err)
		}
		*workspace = wd
	}

	cfg := oumv.DefaultDevelopmentRuntimeConfig()
	if *token != "" {
		cfg.Security.AuthToken = *token
		cfg.Security.AuthenticationRequired = true
	}
	// Production gate certificate: run through the same ResolveRuntimeConfig the
	// adapters use, so APP_ENV=production without a token mounts no RPC route while
	// the token-acknowledged instance does.
	if os.Getenv("TOKENSAFE_CERT_PRODUCTION") == "1" {
		base := oumv.DefaultDevelopmentRuntimeConfig()
		base.Environment = oumv.EnvProduction
		if *token != "" {
			base.Security.AuthToken = *token
			base.Security.AuthenticationRequired = true
		}
		resolved, err := oumv.ResolveRuntimeConfig(base)
		if err != nil {
			log.Fatalf("production config: %v", err)
		}
		cfg = &resolved
	}
	// §14.2 workspace policy: the policy certificate runs the same server with the
	// query permission switched off — oumv/query stays registered and answers -32007.
	if os.Getenv("TOKENSAFE_CERT_QUERY_DISABLED") == "1" {
		cfg.Permissions = &oumv.PermissionsConfig{QueryDisabled: true}
	}
	rt := oumv.NewRuntime(oumv.Config{
		Name:         "tokensafe-stdhttp-cert",
		Version:      "cert",
		WorkspaceDir: *workspace,
		Runtime:      cfg,
	})
	// The read-capable memory sandbox advertises observeQuery.readOnly, so the
	// §14.2 policy certificate has a registered query method to refuse with -32007.
	rt.SetDBSandbox(db.NewMemorySandboxWithReads())

	// A disabled production runtime must look unmounted: no stdhttp RPC mux at all.
	if !rt.IsEnabled() || !rt.Config().Transport.Enabled {
		mux := http.NewServeMux()
		mux.HandleFunc("GET /api/v1/orders", func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"orders":[]}`))
		})
		server := &http.Server{Addr: *addr, Handler: mux, ReadHeaderTimeout: 5 * time.Second}
		log.Printf("OUMV disabled (environment=production, no acknowledgement): %s", *addr)
		if err := server.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			log.Fatal(err)
		}
		return
	}
	mux := stdhttp.NewServeMux(rt)
	mux.HandleFunc("GET /api/v1/orders", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"orders":[]}`))
	})
	mux.HandleFunc("POST /__oumv_sandbox_probe", func(w http.ResponseWriter, req *http.Request) {
		tx := db.GetTxFromContext(req.Context())
		if tx == nil || req.Header.Get("X-TokenSafe-Dry-Run") != "true" {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		if _, err := tx.Exec("UPDATE cert_probe SET v = 1"); err != nil {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true}`))
	})
	// §9.2: the certserver knows the origin it listens on, so Mount writes the
	// discovery descriptor for every binding it serves (HTTP, SSE and WS share it).
	// TOKENSAFE_HOME isolates the registry; the harness points it at a temp dir.
	mux.SetPublicURL(listenOrigin(*addr))
	mux.Mount("/__oumv/rpc")

	log.Printf("certserver listening on %s (workspace %s)", *addr, *workspace)
	if err := http.ListenAndServe(*addr, mux); err != nil {
		log.Fatalf("serve: %v", err)
	}
}

// listenOrigin turns a listen address into the loopback origin clients dial; an
// unspecified host (":8090", "0.0.0.0:8090") is reached through 127.0.0.1.
func listenOrigin(addr string) string {
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return ""
	}
	if host == "" || host == "0.0.0.0" || host == "::" {
		host = "127.0.0.1"
	}
	return "http://" + net.JoinHostPort(host, port)
}
