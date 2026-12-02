package adapters_test

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/go-chi/chi/v5"
	"github.com/gin-gonic/gin"

	chiAdapter "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/chi"
	ginAdapter "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/gin"
)

// Mount used to happen right before Serve: routes were captured, but the trace
// middleware was installed after they were registered, so gin and chi recorded
// no L4 trace at all. The injector now anchors Mount at router construction;
// these tests prove a late-registered route still produces a trace.
func TestMountBeforeRoutesStillRecordsL4(t *testing.T) {
	gin.SetMode(gin.TestMode)
	workspace := t.TempDir()

	t.Run("gin", func(t *testing.T) {
		rt := newTestRuntime(t, "gin-mount-order", workspace)
		engine := gin.New()
		ginAdapter.Mount(engine, rt)
		engine.GET("/api/orders", func(c *gin.Context) {
			c.JSON(http.StatusOK, gin.H{"orders": []string{}})
		})
		server := httptest.NewServer(engine)
		defer server.Close()
		resp, err := http.Get(server.URL + "/api/orders")
		if err != nil {
			t.Fatalf("request: %v", err)
		}
		_ = resp.Body.Close()

		tr := rt.RecentTracesSince(time.Now().Add(-time.Minute))
		found := false
		for _, entry := range tr {
			if entry.Path == "/api/orders" {
				found = true
			}
		}
		if !found {
			t.Fatalf("gin recorded no L4 trace for a route registered after Mount: %+v", tr)
		}
	})

	t.Run("chi", func(t *testing.T) {
		rt := newTestRuntime(t, "chi-mount-order", workspace)
		mux := chi.NewRouter()
		if err := chiAdapter.Mount(mux, rt); err != nil {
			t.Fatalf("mount: %v", err)
		}
		mux.Get("/api/orders", func(w http.ResponseWriter, r *http.Request) {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"orders":[]}`))
		})
		server := httptest.NewServer(mux)
		defer server.Close()
		resp, err := http.Get(server.URL + "/api/orders")
		if err != nil {
			t.Fatalf("request: %v", err)
		}
		_ = resp.Body.Close()

		tr := rt.RecentTracesSince(time.Now().Add(-time.Minute))
		found := false
		for _, entry := range tr {
			if entry.Path == "/api/orders" {
				found = true
			}
		}
		if !found {
			t.Fatalf("chi recorded no L4 trace for a route registered after Mount: %+v", tr)
		}
	})
}
