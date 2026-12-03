package gin

import (
	"reflect"
	stdruntime "runtime"
	"sync"

	"github.com/gin-gonic/gin"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
)

// routeCapturer publishes gin's route table to the OUMV L1 surface.
//
// It keys on method+path identity, not on the route count: a route table that
// keeps its size but swaps its identities (the same-count re-registration case)
// must still refresh the surface. Identities are deduped, so re-capturing the
// same table on every request never appends duplicate surface entries.
type routeCapturer struct {
	rt      *oumv.Runtime
	rpcPath string

	mu   sync.Mutex
	seen map[string]bool
}

func newRouteCapturer(rt *oumv.Runtime, rpcPath string) *routeCapturer {
	return &routeCapturer{rt: rt, rpcPath: rpcPath, seen: make(map[string]bool)}
}

// capture registers every route identity it has not seen before. The runtime's
// own RPC path stays out of the surface.
func (c *routeCapturer) capture(routes gin.RoutesInfo) {
	c.mu.Lock()
	defer c.mu.Unlock()
	for _, route := range routes {
		if route.Path == "" || route.Path == c.rpcPath {
			continue
		}
		key := route.Method + " " + route.Path
		if c.seen[key] {
			continue
		}
		c.seen[key] = true
		if route.HandlerFunc != nil {
			pc := reflect.ValueOf(route.HandlerFunc).Pointer()
			if fn := stdruntime.FuncForPC(pc); fn != nil {
				file, line := fn.FileLine(pc)
				c.rt.RegisterRouteSource(route.Method, route.Path, route.Handler, file, line)
				continue
			}
		}
		c.rt.RegisterRoute(route.Method, route.Path, route.Handler)
	}
}
