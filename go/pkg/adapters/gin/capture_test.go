package gin

import (
	"context"
	"testing"

	"github.com/gin-gonic/gin"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

func newCaptureTestRuntime(t *testing.T) *oumv.Runtime {
	t.Helper()
	dir := t.TempDir()
	return oumv.NewRuntime(oumv.Config{
		Name:         "gin-capture",
		WorkspaceDir: dir,
		Runtime: &oumv.RuntimeConfig{
			Enabled:      true,
			Environment:  oumv.EnvDevelopment,
			WorkspaceDir: dir,
			Capabilities: oumv.CapabilitiesConfig{Observe: true},
		},
	})
}

func surfaceRouteSet(t *testing.T, rt *oumv.Runtime) map[string]bool {
	t.Helper()
	res, oerr := rt.Observe(context.Background(), &protocol.ObserveParams{Level: protocol.LevelL1Surface})
	if oerr != nil {
		t.Fatalf("observe L1: %v", oerr)
	}
	surface, ok := res.Data.(protocol.L1SurfaceData)
	if !ok {
		t.Fatalf("L1 data type = %T, want L1SurfaceData", res.Data)
	}
	routes := map[string]bool{}
	for _, e := range surface.Endpoints {
		routes[e.Method+" "+e.Path] = true
	}
	return routes
}

// TestRouteCapturerKeysOnIdentityNotCount pins the audit fix: a route table that
// keeps its size but changes its identities must refresh the L1 surface. The old
// count-based key skipped the second capture and kept a stale surface.
func TestRouteCapturerKeysOnIdentityNotCount(t *testing.T) {
	gin.SetMode(gin.TestMode)
	rt := newCaptureTestRuntime(t)
	capturer := newRouteCapturer(rt, "/__oumv/rpc")

	capturer.capture(gin.RoutesInfo{
		{Method: "GET", Path: "/a", Handler: "hA"},
		{Method: "POST", Path: "/b", Handler: "hB"},
	})
	// Same COUNT, different identity.
	capturer.capture(gin.RoutesInfo{
		{Method: "GET", Path: "/c", Handler: "hC"},
		{Method: "DELETE", Path: "/d", Handler: "hD"},
	})

	routes := surfaceRouteSet(t, rt)
	for _, want := range []string{"GET /a", "POST /b", "GET /c", "DELETE /d"} {
		if !routes[want] {
			t.Errorf("L1 surface missing %q after same-count re-registration", want)
		}
	}
	if len(routes) != 4 {
		t.Errorf("L1 surface has %d routes, want exactly 4 (no stale-only, no duplicates): %v", len(routes), routes)
	}
}

// TestRouteCapturerDedupesAndSkipsRPCPath: identity dedup means re-captures never
// append duplicate entries, and the runtime's own RPC path stays out of the surface.
func TestRouteCapturerDedupesAndSkipsRPCPath(t *testing.T) {
	gin.SetMode(gin.TestMode)
	rt := newCaptureTestRuntime(t)
	capturer := newRouteCapturer(rt, "/__oumv/rpc")
	table := gin.RoutesInfo{
		{Method: "GET", Path: "/a", Handler: "hA"},
		{Method: "POST", Path: "/__oumv/rpc", Handler: "hRPC"},
	}
	capturer.capture(table)
	capturer.capture(table) // idempotent

	routes := surfaceRouteSet(t, rt)
	if len(routes) != 1 || !routes["GET /a"] {
		t.Fatalf("surface = %v, want exactly GET /a (rpc path skipped, no duplicates)", routes)
	}
}
