package db_test

import (
	"context"
	"database/sql"
	"errors"
	"testing"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/db"
)

type SampleOrder struct {
	ID     string  `db:"order_id" json:"id" gorm:"primaryKey"`
	UserID string  `db:"user_id" json:"userId"`
	Amount float64 `db:"amount" json:"amount"`
	Notes  *string `db:"notes" json:"notes"` // Nullable
}

func (SampleOrder) TableName() string {
	return "custom_orders"
}

func TestReflectModel(t *testing.T) {
	contract := db.ReflectModel(SampleOrder{})

	if contract.TableName != "custom_orders" {
		t.Errorf("expected table custom_orders, got %s", contract.TableName)
	}

	if len(contract.Fields) != 4 {
		t.Fatalf("expected 4 fields, got %d", len(contract.Fields))
	}

	idField := contract.Fields[0]
	if !idField.IsPrimary || idField.DBColumn != "order_id" {
		t.Errorf("unexpected ID field: %+v", idField)
	}

	notesField := contract.Fields[3]
	if !notesField.IsNullable {
		t.Errorf("expected notes field to be nullable")
	}

	contractData := contract.AsContractData()
	if contractData.Target != "custom_orders" {
		t.Errorf("expected contract target custom_orders, got %s", contractData.Target)
	}
}

func TestDiagnoseSQLError(t *testing.T) {
	// 1. Unique constraint error
	uniqueErr := errors.New("pq: duplicate key value violates unique constraint \"orders_pkey\" on table \"orders\"")
	diag := db.DiagnoseSQLError(uniqueErr)

	if diag.Category != db.CategoryUniqueViolation {
		t.Errorf("expected UNIQUE_VIOLATION, got %s", diag.Category)
	}
	if diag.Constraint != "orders_pkey" {
		t.Errorf("expected constraint orders_pkey, got %s", diag.Constraint)
	}
	if diag.Table != "orders" {
		t.Errorf("expected table orders, got %s", diag.Table)
	}

	// 2. Foreign key violation
	fkErr := errors.New("ERROR: insert or update on table \"orders\" violates foreign key constraint \"orders_user_id_fkey\"")
	diagFK := db.DiagnoseSQLError(fkErr)
	if diagFK.Category != db.CategoryForeignKeyViolation {
		t.Errorf("expected FOREIGN_KEY_VIOLATION, got %s", diagFK.Category)
	}

	// 3. Not-null violation
	nnErr := errors.New("pq: null value in column \"amount\" of relation \"orders\" violates not-null constraint")
	diagNN := db.DiagnoseSQLError(nnErr)
	if diagNN.Category != db.CategoryNotNullViolation {
		t.Errorf("expected NOT_NULL_VIOLATION, got %s", diagNN.Category)
	}
	if diagNN.Column != "amount" {
		t.Errorf("expected column amount, got %s", diagNN.Column)
	}
	// 4. Causality result conversion
	causality := diag.AsCausalityResult("POST /api/v1/orders")
	if causality.StatusCode != 500 || causality.Target != "POST /api/v1/orders" {
		t.Errorf("unexpected causality result: %+v", causality)
	}
}

func TestReadQueryRejectsAdversarialSQL(t *testing.T) {
	sandbox := db.NewSandbox(&sql.DB{})
	cases := []string{
		`SELECT 'a\'; COMMIT; DROP TABLE users; --'`,
		`PRAGMA query_only(0)`,
		`PRAGMA journal_mode(WAL)`,
		`COMMIT`,
		`ROLLBACK`,
		`BEGIN`,
		`RELEASE sp1`,
		`SAVEPOINT sp1`,
		`EXEC sp_help`,
		`EXECUTE immediate 'x'`,
		`LOAD data`,
		`IMPORT table_x`,
		`SELECT /* unclosed comment`,
		`SELECT 'unclosed string`,
		`SELECT 1 /*!50000 INTO OUTFILE '/tmp/x' */`,
		`SELECT /* /* */ ' */ ; DROP TABLE users; -- '`,
		`WITH a AS (SELECT $$'$$), b AS (DELETE FROM users RETURNING *) SELECT * FROM b`,
		`SELECT $tag$hello$tag$`,
		`SELECT 1 # ' \n DROP TABLE users -- '`,
		`SELECT 'x\' ' DROP TABLE users -- '`,
		`PRAGMA optimize`,
		`SELECT pg_read_file('/etc/passwd')`,
		`SELECT dblink('host=evil', 'SELECT 1')`,
		`SELECT set_config('search_path', 'public', false)`,
	}
	for _, stmt := range cases {
		if _, err := sandbox.ReadQuery(context.Background(), stmt, nil, 10); err == nil {
			t.Errorf("expected adversarial SQL to be rejected: %q", stmt)
		}
	}
}
