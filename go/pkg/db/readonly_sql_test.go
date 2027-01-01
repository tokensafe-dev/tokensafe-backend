package db_test

import (
	"context"
	"database/sql"
	"database/sql/driver"
	"errors"
	"io"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/db"
)

func TestValidateReadOnlySQLFailsClosedAcrossDialects(t *testing.T) {
	for _, stmt := range []string{
		"SELECT 1; DROP TABLE t",
		"SELECT 1--1; DROP TABLE t",                    // MySQL: `--` without a space is arithmetic
		`SELECT "a\"" ; DROP TABLE t -- "`,             // MySQL: backslash escapes in double quotes
		"SELECT 1 -- x\r; DROP TABLE t",                // PostgreSQL: CR ends a line comment
		"SELECT 1 AS [']; DROP TABLE t; --']",          // SQLite / SQL Server bracket identifiers
		"SELECT 1 AS [a]]']; DROP TABLE t; --'",        // SQL Server: ]] is an escaped bracket
		"SELECT 1 AS [-- ]; DROP TABLE t",              // comment marker inside a bracket identifier
		"SELECT $é$'$é$; DROP TABLE t --'",             // PostgreSQL: non-ASCII dollar-quote tag
		"SELECT 1 /*M!50000 ; DROP TABLE t */",         // MariaDB executable comment
		`SELECT "pg_read_file"('/etc/passwd')`,         // quoted name hides the function
		"SELECT \"set_config\" /* x */ ('a','b',true)", // same, with a comment before the call
	} {
		if _, err := db.ValidateReadOnlySQL(stmt); err == nil {
			t.Errorf("accepted %q", stmt)
		}
	}
	for _, stmt := range []string{
		"SELECT 1;",
		"SELECT ';' AS x",
		"SELECT 'it''s; fine'",
		`SELECT "a;b" FROM t WHERE "b" IN (1)`,
		"SELECT 1 -- it's a note; really\n",
		"SELECT 1 -- windows\r\n FROM t",
		"SELECT 1; -- done",
		"/* a; b */ SELECT 1",
		"SELECT 1 --\n",
		"SELECT ARRAY['a','b'][1]",
		"SELECT 'C:\\dir' AS p",
		"SELECT * FROM t WHERE id = $1",
		"WITH x AS (SELECT 1) SELECT * FROM x",
	} {
		if _, err := db.ValidateReadOnlySQL(stmt); err != nil {
			t.Errorf("rejected %q: %v", stmt, err)
		}
	}
}

// brokenRows yields one row and then fails, like a connection lost mid-stream.
type brokenRows struct{ read bool }

func (*brokenRows) Columns() []string { return []string{"v"} }
func (*brokenRows) Close() error      { return nil }
func (r *brokenRows) Next(dest []driver.Value) error {
	if r.read {
		return errors.New("connection lost")
	}
	r.read = true
	dest[0] = int64(1)
	return nil
}

type brokenDriver struct{}
type brokenConn struct{}
type brokenTx struct{}

func (brokenDriver) Open(string) (driver.Conn, error)  { return brokenConn{}, nil }
func (brokenConn) Prepare(string) (driver.Stmt, error) { return nil, io.ErrUnexpectedEOF }
func (brokenConn) Close() error                        { return nil }
func (brokenConn) Begin() (driver.Tx, error)           { return brokenTx{}, nil }
func (brokenConn) BeginTx(context.Context, driver.TxOptions) (driver.Tx, error) {
	return brokenTx{}, nil
}
func (brokenConn) QueryContext(context.Context, string, []driver.NamedValue) (driver.Rows, error) {
	return &brokenRows{}, nil
}
func (brokenTx) Commit() error   { return nil }
func (brokenTx) Rollback() error { return nil }

func init() { sql.Register("oumv-broken-rows", brokenDriver{}) }

func TestReadQueryReportsIterationError(t *testing.T) {
	connection, err := sql.Open("oumv-broken-rows", "")
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = connection.Close() }()
	if res, err := db.NewSandbox(connection).ReadQuery(context.Background(), "SELECT v FROM t", nil, 10); err == nil {
		t.Fatalf("partial result returned as complete: %+v", res)
	}
}
