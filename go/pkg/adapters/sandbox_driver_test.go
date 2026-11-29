package adapters_test

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"io"
	"net/http"
	"sync/atomic"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/db"
)

// certSandboxDriver is the minimal database/sql driver the certification harness
// needs to prove verify.sandboxRollback: BeginTx, Exec and Rollback.
type certSandboxDriver struct{}

func (certSandboxDriver) Open(string) (driver.Conn, error) { return &certSandboxConn{}, nil }

type certSandboxConn struct{}

func (c *certSandboxConn) Prepare(string) (driver.Stmt, error) {
	return nil, errors.New("prepare unsupported")
}
func (c *certSandboxConn) Close() error              { return nil }
func (c *certSandboxConn) Begin() (driver.Tx, error) { return &certSandboxTx{}, nil }
func (c *certSandboxConn) BeginTx(context.Context, driver.TxOptions) (driver.Tx, error) {
	return &certSandboxTx{}, nil
}
func (c *certSandboxConn) ExecContext(context.Context, string, []driver.NamedValue) (driver.Result, error) {
	return driver.RowsAffected(1), nil
}

// QueryContext answers a SELECT with one synthetic row, which is what the
// observeQuery.readOnly capability case needs: the driver proves rollback *and*
// reads, so the handshake may advertise both capabilities honestly.
func (c *certSandboxConn) QueryContext(context.Context, string, []driver.NamedValue) (driver.Rows, error) {
	return &certSandboxRows{}, nil
}

type certSandboxRows struct{ done bool }

func (r *certSandboxRows) Columns() []string { return []string{"value"} }
func (r *certSandboxRows) Close() error      { return nil }
func (r *certSandboxRows) Next(dest []driver.Value) error {
	if r.done {
		return io.EOF
	}
	r.done = true
	dest[0] = int64(1)
	return nil
}

type certSandboxTx struct{}

var certSandboxRollbacks int32

func (*certSandboxTx) Commit() error   { return nil }
func (*certSandboxTx) Rollback() error { atomic.AddInt32(&certSandboxRollbacks, 1); return nil }

func init() { sql.Register("oumv-cert-sandbox", certSandboxDriver{}) }

// newCertSandbox returns a sandbox wired to the fake driver, which proves both
// rollback and reads: the handshake then advertises verify.sandboxRollback and
// observeQuery.readOnly, and the certification exercises both capability cases.
func newCertSandbox(t *testing.T) *db.Sandbox {
	t.Helper()
	connection, err := sql.Open("oumv-cert-sandbox", "")
	if err != nil {
		t.Fatalf("open cert sandbox driver: %v", err)
	}
	t.Cleanup(func() { _ = connection.Close() })
	return db.NewSandbox(connection)
}

// sandboxProbe is the route the capability case dispatches: it only writes when
// the runtime opened a transaction and set the dry-run header.
func sandboxProbe(w http.ResponseWriter, req *http.Request) {
	tx := db.GetTxFromContext(req.Context())
	if tx == nil || req.Header.Get("X-TokenSafe-Dry-Run") != "true" {
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	if _, err := tx.Exec("UPDATE cert_probe SET v = 1"); err != nil {
		w.WriteHeader(http.StatusInternalServerError)
		return
	}
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write([]byte(`{"ok":true}`))
}
