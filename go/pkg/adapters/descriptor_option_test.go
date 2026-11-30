package adapters_test

import (
	"encoding/json"
	"os"
	"testing"

	"github.com/gin-gonic/gin"
	"github.com/go-chi/chi/v5"
	chiadapter "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/chi"
	ginadapter "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/gin"
	stdhttpadapter "github.com/tokensafe-dev/tokensafe-backend/go/pkg/adapters/stdhttp"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
)

func newDescriptorRuntime(t *testing.T, workspace string) *oumv.Runtime {
	t.Helper()
	// The default runtime is fail-closed outside development; Mount only writes a
	// descriptor when the transport is actually enabled.
	t.Setenv("APP_ENV", "development")
	cfg := oumv.DefaultDevelopmentRuntimeConfig()
	cfg.WorkspaceDir = workspace
	cfg.Name = "descriptor-test"
	return oumv.NewRuntime(oumv.Config{WorkspaceDir: workspace, Runtime: cfg})
}

func readDescriptorURL(t *testing.T, workspace string) string {
	t.Helper()
	path := oumv.DescriptorPath(workspace)
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("descriptor not written at %s: %v", path, err)
	}
	var registry map[string]any
	if err := json.Unmarshal(raw, &registry); err != nil {
		t.Fatalf("descriptor is not JSON: %v", err)
	}
	backend, ok := registry["backend"].(map[string]any)
	if !ok {
		t.Fatalf("descriptor has no backend entry: %s", raw)
	}
	url, _ := backend["url"].(string)
	return url
}

func TestGinMountWritesTheDescriptorFromTheExplicitOption(t *testing.T) {
	t.Setenv("TOKENSAFE_HOME", t.TempDir())
	workspace := t.TempDir()
	rt := newDescriptorRuntime(t, workspace)
	gin.SetMode(gin.TestMode)
	ginadapter.Mount(gin.New(), rt, ginadapter.Options{PublicURL: "http://127.0.0.1:8080"})
	if got, want := readDescriptorURL(t, workspace), "http://127.0.0.1:8080/__oumv/rpc"; got != want {
		t.Fatalf("descriptor url = %q, want %q", got, want)
	}
}

func TestGinMountUsesTheAppURLEnvironment(t *testing.T) {
	t.Setenv("TOKENSAFE_HOME", t.TempDir())
	t.Setenv("TOKENSAFE_OUMV_APP_URL", "http://127.0.0.1:9191")
	workspace := t.TempDir()
	rt := newDescriptorRuntime(t, workspace)
	gin.SetMode(gin.TestMode)
	ginadapter.Mount(gin.New(), rt)
	if got, want := readDescriptorURL(t, workspace), "http://127.0.0.1:9191/__oumv/rpc"; got != want {
		t.Fatalf("descriptor url = %q, want %q", got, want)
	}
}

func TestGinMountWithoutAnOriginWritesNothing(t *testing.T) {
	t.Setenv("TOKENSAFE_HOME", t.TempDir())
	workspace := t.TempDir()
	rt := newDescriptorRuntime(t, workspace)
	gin.SetMode(gin.TestMode)
	ginadapter.Mount(gin.New(), rt)
	if _, err := os.Stat(oumv.DescriptorPath(workspace)); !os.IsNotExist(err) {
		t.Fatalf("a mounted runtime without a known origin must not guess a descriptor: %v", err)
	}
}

func TestChiMountWritesTheDescriptor(t *testing.T) {
	t.Setenv("TOKENSAFE_HOME", t.TempDir())
	workspace := t.TempDir()
	rt := newDescriptorRuntime(t, workspace)
	if err := chiadapter.Mount(chi.NewRouter(), rt, chiadapter.Options{PublicURL: "http://127.0.0.1:8081"}); err != nil {
		t.Fatalf("mount: %v", err)
	}
	if got, want := readDescriptorURL(t, workspace), "http://127.0.0.1:8081/__oumv/rpc"; got != want {
		t.Fatalf("descriptor url = %q, want %q", got, want)
	}
}

func TestStdhttpMountWritesTheDescriptor(t *testing.T) {
	t.Setenv("TOKENSAFE_HOME", t.TempDir())
	workspace := t.TempDir()
	rt := newDescriptorRuntime(t, workspace)
	mux := stdhttpadapter.NewServeMux(rt)
	mux.SetPublicURL("http://127.0.0.1:8082")
	mux.Mount("")
	if got, want := readDescriptorURL(t, workspace), "http://127.0.0.1:8082/__oumv/rpc"; got != want {
		t.Fatalf("descriptor url = %q, want %q", got, want)
	}
}

func TestDescriptorURLDoesNotDoubleTheRPCPath(t *testing.T) {
	if got := oumv.DescriptorURL("http://127.0.0.1:8080/__oumv/rpc", "/__oumv/rpc"); got != "http://127.0.0.1:8080/__oumv/rpc" {
		t.Fatalf("descriptor url doubled: %q", got)
	}
	if got := oumv.DescriptorURL("http://127.0.0.1:8080/", "/__oumv/rpc"); got != "http://127.0.0.1:8080/__oumv/rpc" {
		t.Fatalf("descriptor url = %q", got)
	}
}
