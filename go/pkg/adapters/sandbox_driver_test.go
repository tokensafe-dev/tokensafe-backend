package adapters_test

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sync"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/db"
)

// certStore is a real transactional store, not a counter.
//
// The previous harness executed nothing: `Exec` returned RowsAffected(1) without
// writing, and `Rollback` only incremented a counter, so "rollback verified" was
// structural — the probe row never existed. Here a write really lands in the
// pending state and a Rollback really discards it, which is what the capability
// case claims. The store is in-memory because the fixture app must not need a
// database server, but the transaction semantics are the SQL ones.
type certStore struct {
	mu   sync.Mutex
	data map[string]int64
}

const certProbeTable = "cert_probe"

func newCertStore() *certStore {
	return &certStore{data: map[string]int64{certProbeTable: 0}}
}

func (s *certStore) snapshotLocked() map[string]int64 {
	out := make(map[string]int64, len(s.data))
	for key, value := range s.data {
		out[key] = value
	}
	return out
}

// probeValue is what a fresh connection (the next request, or a DBA) sees.
func (s *certStore) probeValue() int64 {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.data[certProbeTable]
}

var (
	certStoreMu  sync.Mutex
	certStores   = map[string]*certStore{}
	certStoreSeq int
)

type certSandboxDriver struct{}

func (certSandboxDriver) Open(dsn string) (driver.Conn, error) {
	certStoreMu.Lock()
	store := certStores[dsn]
	certStoreMu.Unlock()
	if store == nil {
		return nil, fmt.Errorf("unknown cert store %q", dsn)
	}
	return &certSandboxConn{store: store}, nil
}

type certSandboxConn struct {
	store   *certStore
	pending map[string]int64
	inTx    bool
}

func (c *certSandboxConn) Prepare(string) (driver.Stmt, error) {
	return nil, errors.New("prepare unsupported")
}
func (c *certSandboxConn) Close() error { return nil }
func (c *certSandboxConn) Begin() (driver.Tx, error) {
	return c.BeginTx(context.Background(), driver.TxOptions{})
}
func (c *certSandboxConn) BeginTx(context.Context, driver.TxOptions) (driver.Tx, error) {
	c.store.mu.Lock()
	defer c.store.mu.Unlock()
	c.pending = c.store.snapshotLocked()
	c.inTx = true
	return &certSandboxTx{conn: c}, nil
}

// ExecContext honours the only statement the probe issues.
func (c *certSandboxConn) ExecContext(context.Context, string, []driver.NamedValue) (driver.Result, error) {
	c.store.mu.Lock()
	defer c.store.mu.Unlock()
	if c.inTx {
		c.pending[certProbeTable] = 1
	} else {
		c.store.data[certProbeTable] = 1
	}
	return driver.RowsAffected(1), nil
}

// QueryContext reads the current view: the transaction's pending state when one is
// open, the committed state otherwise (this is what observeQuery.readOnly serves).
func (c *certSandboxConn) QueryContext(context.Context, string, []driver.NamedValue) (driver.Rows, error) {
	c.store.mu.Lock()
	defer c.store.mu.Unlock()
	value := c.store.data[certProbeTable]
	if c.inTx {
		value = c.pending[certProbeTable]
	}
	return &certSandboxRows{value: value}, nil
}

type certSandboxRows struct {
	value int64
	done  bool
}

func (r *certSandboxRows) Columns() []string { return []string{"v"} }
func (r *certSandboxRows) Close() error      { return nil }
func (r *certSandboxRows) Next(dest []driver.Value) error {
	if r.done {
		return io.EOF
	}
	r.done = true
	dest[0] = r.value
	return nil
}

type certSandboxTx struct{ conn *certSandboxConn }

func (t *certSandboxTx) Commit() error {
	c := t.conn
	c.store.mu.Lock()
	defer c.store.mu.Unlock()
	if !c.inTx {
		return sql.ErrTxDone
	}
	c.store.data = c.pending
	c.pending = nil
	c.inTx = false
	return nil
}

func (t *certSandboxTx) Rollback() error {
	c := t.conn
	c.store.mu.Lock()
	defer c.store.mu.Unlock()
	if !c.inTx {
		return sql.ErrTxDone
	}
	c.pending = nil
	c.inTx = false
	return nil
}

func init() { sql.Register("oumv-cert-sandbox", certSandboxDriver{}) }

// newCertSandbox returns the sandbox and the store behind it, so a test can assert
// what persisted after the run instead of trusting the driver's own booleans.
func newCertSandbox(t *testing.T) (*db.Sandbox, *certStore) {
	t.Helper()
	certStoreMu.Lock()
	certStoreSeq++
	dsn := fmt.Sprintf("cert-store-%d", certStoreSeq)
	store := newCertStore()
	certStores[dsn] = store
	certStoreMu.Unlock()

	connection, err := sql.Open("oumv-cert-sandbox", dsn)
	if err != nil {
		t.Fatalf("open cert sandbox driver: %v", err)
	}
	t.Cleanup(func() {
		_ = connection.Close()
		certStoreMu.Lock()
		delete(certStores, dsn)
		certStoreMu.Unlock()
	})
	return db.NewSandbox(connection), store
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
