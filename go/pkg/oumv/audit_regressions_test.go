package oumv_test

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"database/sql/driver"
	"encoding/hex"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/db"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/oumv"
	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// queryDriver records every statement; a query mentioning "broken" fails after
// its first row, like a connection lost mid-stream.
type queryDriver struct{ sandboxDriver }
type queryConn struct{ sandboxConn }
type queryRows struct{ read, broken bool }

var executedQueries []string

func (queryDriver) Open(string) (driver.Conn, error) { return &queryConn{}, nil }
func (*queryConn) QueryContext(_ context.Context, query string, _ []driver.NamedValue) (driver.Rows, error) {
	executedQueries = append(executedQueries, query)
	return &queryRows{broken: strings.Contains(query, "broken")}, nil
}
func (*queryRows) Columns() []string { return []string{"v"} }
func (*queryRows) Close() error      { return nil }
func (r *queryRows) Next(dest []driver.Value) error {
	if r.read && r.broken {
		return errors.New("connection lost")
	}
	if r.read {
		return io.EOF
	}
	r.read = true
	dest[0] = int64(1)
	return nil
}

func init() { sql.Register("oumv-query-test", queryDriver{}) }

func okRuntime(t *testing.T) *oumv.Runtime {
	t.Helper()
	rt := oumv.NewRuntime(oumv.Config{
		Name: "audit", WorkspaceDir: t.TempDir(), Runtime: oumv.DefaultDevelopmentRuntimeConfig(),
	})
	rt.SetHandler(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) }))
	return rt
}

func TestSQLInvariantsAreValidatedAndFullyRead(t *testing.T) {
	connection, err := sql.Open("oumv-query-test", "")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = connection.Close() }()
	rt := okRuntime(t)
	rt.SetDBSandbox(db.NewSandbox(connection))

	one := 1
	for query, want := range map[string]string{
		"SELECT v FROM t":                    "passed",
		"SELECT 1; COMMIT; DROP TABLE users": "failed",
		"SELECT 1--1; DROP TABLE users":      "failed",
		"SELECT v FROM broken":               "failed",
	} {
		executedQueries = nil
		res, oerr := rt.Verify(context.Background(), &protocol.VerifyParams{
			Target:  "GET /x",
			Sandbox: &protocol.VerifySandbox{Mode: "rollback"},
			Expect:  &protocol.VerifyExpect{SQLInvariants: []protocol.VerifySQLInvariant{{SQL: query, ExpectRowCount: &one}}},
		})
		if oerr != nil {
			t.Fatalf("%q: %+v", query, oerr)
		}
		if res.AssertionStatus != want || res.Status != want {
			t.Errorf("%q: assertionStatus=%s status=%s, want %s", query, res.AssertionStatus, res.Status, want)
		}
		if strings.Contains(query, ";") && len(executedQueries) != 0 {
			t.Errorf("%q reached the driver", query)
		}
	}
}

func TestSQLInvariantsWithoutTransactionAreNotAPass(t *testing.T) {
	res, oerr := okRuntime(t).Verify(context.Background(), &protocol.VerifyParams{
		Target: "GET /x",
		Expect: &protocol.VerifyExpect{SQLInvariants: []protocol.VerifySQLInvariant{{SQL: "SELECT 1"}}},
	})
	if oerr != nil {
		t.Fatalf("%+v", oerr)
	}
	if res.AssertionStatus != "not_checked" {
		t.Fatalf("assertionStatus = %q, want not_checked", res.AssertionStatus)
	}
}

func TestTopLevelExpectAppliesToMultiStepVerify(t *testing.T) {
	res, oerr := okRuntime(t).Verify(context.Background(), &protocol.VerifyParams{
		Steps:  []protocol.VerifyStep{{Target: "GET /a"}, {Target: "GET /b"}},
		Expect: &protocol.VerifyExpect{StatusCode: protocol.IntOrSlice{418}},
	})
	if oerr != nil {
		t.Fatalf("%+v", oerr)
	}
	if res.Status != "failed" || res.Success || res.AssertionStatus != "failed" || res.TransportStatus != "passed" {
		t.Fatalf("unmet expect was not reported: %+v", res)
	}
}

func sha(text string) string {
	sum := sha256.Sum256([]byte(text))
	return "sha256:" + hex.EncodeToString(sum[:])
}

func TestPreviewMatchesApply(t *testing.T) {
	const source = "package main\n\nfunc value() int {\n\treturn 1\n}\n\nfunc other() {}\n"
	for name, params := range map[string]protocol.PreviewEditParams{
		"patch":   {Mode: "patch", Hunks: []protocol.PatchHunk{{Target: "return 1", Replacement: "return 2"}}},
		"symbol":  {Mode: "symbol", Symbol: "value", Replacement: "func value() int {\n\treturn 3\n}"},
		"replace": {Mode: "replace", Replacement: "package main\n"},
	} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			file := filepath.Join(dir, "main.go")
			if err := os.WriteFile(file, []byte(source), 0o644); err != nil {
				t.Fatal(err)
			}
			rt := oumv.NewRuntime(oumv.Config{Name: "p", WorkspaceDir: dir, Runtime: oumv.DefaultDevelopmentRuntimeConfig()})
			params.Path, params.ExpectedVersion = "main.go", sha(source)
			preview, oerr := rt.PreviewEdit(context.Background(), &params)
			if oerr != nil {
				t.Fatalf("preview: %+v", oerr)
			}
			if after, _ := os.ReadFile(file); string(after) != source {
				t.Fatal("preview wrote to disk")
			}
			applied, oerr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{
				Path: params.Path, Mode: params.Mode, Symbol: params.Symbol, Hunks: params.Hunks,
				Replacement: params.Replacement, ExpectedVersion: params.ExpectedVersion,
			})
			if oerr != nil {
				t.Fatalf("apply: %+v", oerr)
			}
			item := preview.Previews[0]
			if item.NewVersion != applied.NewVersion || !item.WouldApply || item.SyntaxCheck.Status != "passed" {
				t.Fatalf("preview %+v does not match applied version %s", item, applied.NewVersion)
			}
		})
	}
}

func TestPreviewReportsUnusableEdits(t *testing.T) {
	dir := t.TempDir()
	const source = "package main\n\nvar a = 1\n"
	if err := os.WriteFile(filepath.Join(dir, "main.go"), []byte(source), 0o644); err != nil {
		t.Fatal(err)
	}
	rt := oumv.NewRuntime(oumv.Config{Name: "p", WorkspaceDir: dir, Runtime: oumv.DefaultDevelopmentRuntimeConfig()})
	base := protocol.PreviewEditParams{Path: "main.go", ExpectedVersion: sha(source)}

	missing := base
	missing.Mode, missing.Hunks = "patch", []protocol.PatchHunk{{Target: "nope", Replacement: "x"}}
	if _, oerr := rt.PreviewEdit(context.Background(), &missing); oerr == nil {
		t.Error("a hunk that matches nothing previewed as applicable")
	}
	broken := base
	broken.Mode, broken.Hunks = "patch", []protocol.PatchHunk{{Target: "= 1", Replacement: "= ("}}
	res, oerr := rt.PreviewEdit(context.Background(), &broken)
	if oerr == nil && res.Previews[0].WouldApply {
		t.Error("a syntax-breaking patch previewed as applicable")
	}
	remove := base
	remove.Mode = "delete"
	res, oerr = rt.PreviewEdit(context.Background(), &remove)
	if oerr != nil || res.Previews[0].NewVersion != "" {
		t.Errorf("delete preview must carry no newVersion: %+v %+v", res, oerr)
	}
}

func TestOnlyGoFilesAreParsedAsGo(t *testing.T) {
	dir := t.TempDir()
	rt := oumv.NewRuntime(oumv.Config{Name: "p", WorkspaceDir: dir, Runtime: oumv.DefaultDevelopmentRuntimeConfig()})
	for _, tc := range []struct{ path, content, want string }{
		{"notes.md", "# Notes: {not Go\n", "skipped"},
		{"main.go", "package main\n", "passed"},
	} {
		preview, oerr := rt.PreviewEdit(context.Background(), &protocol.PreviewEditParams{Path: tc.path, Mode: "create", Replacement: tc.content})
		if oerr != nil {
			t.Fatalf("preview %s: %+v", tc.path, oerr)
		}
		applied, oerr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{Path: tc.path, Mode: "create", Replacement: tc.content})
		if oerr != nil {
			t.Fatalf("apply %s: %+v", tc.path, oerr)
		}
		if got := preview.Previews[0].SyntaxCheck.Status; got != tc.want || applied.SyntaxCheck.Status != tc.want {
			t.Errorf("%s: preview %q, apply %q, want %q", tc.path, got, applied.SyntaxCheck.Status, tc.want)
		}
	}
	if _, oerr := rt.ApplyEdit(context.Background(), &protocol.ApplyEditParams{Path: "bad.go", Mode: "create", Replacement: "package main\nfunc {"}); oerr == nil {
		t.Error("a broken Go file was accepted")
	}
}
