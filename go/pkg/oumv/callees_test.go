package oumv_test

import (
	"context"
	"net/http"
	"os"
	"path/filepath"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// Wire 1.7.0: an endpoint L3 slice names the same-package declarations the
// handler calls, so an agent reads the callee directly instead of searching for
// its name. Matrix v6 lost two calls per session to that search.
func TestObserveL3EndpointNamesCallees(t *testing.T) {
	dir := t.TempDir()
	handler := "package app\n\n" +
		"import \"net/http\"\n\n" +
		"func Register(mux *http.ServeMux) {\n" +
		"\tmux.HandleFunc(\"POST /api/things\", func(w http.ResponseWriter, r *http.Request) {\n" +
		"\t\tvalue := helper(1)\n" +
		"\t\tother(value)\n" +
		"\t\tw.WriteHeader(201)\n" +
		"\t})\n" +
		"}\n"
	writeFile(t, dir, "app.go", handler)
	writeFile(t, dir, "helpers.go", "package app\n\nfunc helper(x int) int { return x + 1 }\n\nfunc other(x int) {}\n")

	rt := oumv.NewRuntime(oumv.Config{
		Name:         "callee-rt",
		Version:      "test",
		WorkspaceDir: dir,
		Runtime: &oumv.RuntimeConfig{
			Enabled:      true,
			Environment:  oumv.EnvDevelopment,
			WorkspaceDir: dir,
			Capabilities: oumv.CapabilitiesConfig{Observe: true, Mutate: true, Verify: true},
		},
	})
	rt.SetHandler(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	rt.RegisterRoute("POST", "/api/things", "Register.func1")
	rt.RegisterRouteSource("POST", "/api/things", "Register.func1", filepath.Join(dir, "app.go"), 7)

	res, omErr := rt.Observe(context.Background(), &protocol.ObserveParams{Level: protocol.LevelL3Source, Target: "POST /api/things"})
	if omErr != nil {
		t.Fatalf("observe L3: %v", omErr)
	}
	data, ok := res.Data.(protocol.L3SourceData)
	if !ok {
		t.Fatalf("unexpected L3 data type %T", res.Data)
	}
	if len(data.Calls) != 2 {
		t.Fatalf("want helper and other named as callees, got %#v", data.Calls)
	}
	if data.Calls[0].Name != "helper" || data.Calls[1].Name != "other" {
		t.Fatalf("want first-call order, got %#v", data.Calls)
	}
	if data.Calls[0].File != "helpers.go" || data.Calls[0].Line != 3 {
		t.Fatalf("want helper at helpers.go:3, got %#v", data.Calls[0])
	}
}

func TestObserveL3EndpointOmitsUnresolvedCalls(t *testing.T) {
	dir := t.TempDir()
	writeFile(t, dir, "app.go", "package app\n\n"+
		"import \"net/http\"\n\n"+
		"func Register(mux *http.ServeMux) {\n"+
		"\tmux.HandleFunc(\"GET /api/ping\", func(w http.ResponseWriter, r *http.Request) {\n"+
		"\t\tw.WriteHeader(200)\n"+
		"\t})\n"+
		"}\n")

	rt := oumv.NewRuntime(oumv.Config{
		Name: "callee-rt", Version: "test", WorkspaceDir: dir,
		Runtime: &oumv.RuntimeConfig{
			Enabled: true, Environment: oumv.EnvDevelopment, WorkspaceDir: dir,
			Capabilities: oumv.CapabilitiesConfig{Observe: true, Mutate: true, Verify: true},
		},
	})
	rt.SetHandler(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))
	rt.RegisterRoute("GET", "/api/ping", "Register.func1")
	rt.RegisterRouteSource("GET", "/api/ping", "Register.func1", filepath.Join(dir, "app.go"), 6)

	res, omErr := rt.Observe(context.Background(), &protocol.ObserveParams{Level: protocol.LevelL3Source, Target: "GET /api/ping"})
	if omErr != nil {
		t.Fatalf("observe L3: %v", omErr)
	}
	data := res.Data.(protocol.L3SourceData)
	if len(data.Calls) != 0 {
		t.Fatalf("stdlib/framework calls must not be guessed as callees, got %#v", data.Calls)
	}
}

// The measured shape: a gin-style closure in one package calling a helper that
// lives in an imported workspace package (db.CreateProduct in the benchmark).
func TestObserveL3EndpointResolvesImportedPackageCallees(t *testing.T) {
	dir := t.TempDir()
	writeFile(t, dir, "go.mod", "module example.com/app\n\ngo 1.22\n")
	if err := os.MkdirAll(filepath.Join(dir, "store"), 0755); err != nil {
		t.Fatalf("mkdir store: %v", err)
	}
	if err := os.MkdirAll(filepath.Join(dir, "api"), 0755); err != nil {
		t.Fatalf("mkdir api: %v", err)
	}
	writeFile(t, dir, "store/store.go", "package store\n\ntype DB struct{}\n\nfunc (d *DB) CreateProduct(name string) string { return name }\n")
	writeFile(t, dir, "api/app.go", "package api\n\n"+
		"import (\n\t\"net/http\"\n\n\tstore \"example.com/app/store\"\n)\n\n"+
		"func Register(mux *http.ServeMux, db *store.DB) {\n"+
		"\tmux.HandleFunc(\"POST /api/products\", func(w http.ResponseWriter, r *http.Request) {\n"+
		"\t\tdb.CreateProduct(\"x\")\n"+
		"\t\tw.WriteHeader(201)\n"+
		"\t})\n"+
		"}\n")

	rt := oumv.NewRuntime(oumv.Config{
		Name: "callee-rt", Version: "test", WorkspaceDir: dir,
		Runtime: &oumv.RuntimeConfig{
			Enabled: true, Environment: oumv.EnvDevelopment, WorkspaceDir: dir,
			Capabilities: oumv.CapabilitiesConfig{Observe: true, Mutate: true, Verify: true},
		},
	})
	rt.SetHandler(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))
	rt.RegisterRoute("POST", "/api/products", "Register.func1")
	rt.RegisterRouteSource("POST", "/api/products", "Register.func1", filepath.Join(dir, "api", "app.go"), 11)

	res, omErr := rt.Observe(context.Background(), &protocol.ObserveParams{Level: protocol.LevelL3Source, Target: "POST /api/products"})
	if omErr != nil {
		t.Fatalf("observe L3: %v", omErr)
	}
	data := res.Data.(protocol.L3SourceData)
	if len(data.Calls) != 1 || data.Calls[0].Name != "CreateProduct" {
		t.Fatalf("want CreateProduct resolved through the import alias, got %#v", data.Calls)
	}
	if data.Calls[0].File != "store/store.go" || data.Calls[0].Line != 5 {
		t.Fatalf("want store/store.go:5, got %#v", data.Calls[0])
	}
}
