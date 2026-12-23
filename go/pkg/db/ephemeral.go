package db

import (
	"context"
	"database/sql"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sync/atomic"
	"time"
)

var ephemeralSeq uint64

// EphemeralRunner runs a verify function inside a disposable database/schema where real COMMITs are allowed (TS-INT-20).
type EphemeralRunner interface {
	ExecuteEphemeral(ctx context.Context, fn func(ctx context.Context) error) (*DryRunReport, error)
}

// EphemeralFunc adapts a plain function into an EphemeralRunner.
type EphemeralFunc func(ctx context.Context, fn func(ctx context.Context) error) (*DryRunReport, error)

func (f EphemeralFunc) ExecuteEphemeral(ctx context.Context, fn func(ctx context.Context) error) (*DryRunReport, error) {
	return f(ctx, fn)
}

// CloneSQLiteFile creates a temporary copy of srcPath for isolated real-COMMIT ephemeral runs.
func CloneSQLiteFile(srcPath string) (string, func(), error) {
	src, err := os.Open(srcPath)
	if err != nil {
		return "", nil, err
	}
	defer src.Close()
	id := atomic.AddUint64(&ephemeralSeq, 1)
	tmpDir := os.TempDir()
	dstPath := filepath.Join(tmpDir, fmt.Sprintf("tokensafe_eph_%d_%d.db", time.Now().UnixNano(), id))
	dst, err := os.OpenFile(dstPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o600)
	if err != nil {
		return "", nil, err
	}
	if _, err := io.Copy(dst, src); err != nil {
		_ = dst.Close()
		_ = os.Remove(dstPath)
		return "", nil, err
	}
	if err := dst.Close(); err != nil {
		_ = os.Remove(dstPath)
		return "", nil, err
	}
	cleanup := func() {
		_ = os.Remove(dstPath)
		_ = os.Remove(dstPath + "-wal")
		_ = os.Remove(dstPath + "-shm")
	}
	return dstPath, cleanup, nil
}

// WithSavepoint runs fn inside a SQL SAVEPOINT on tx, protecting the outer rollback transaction (TS-INT-15).
func WithSavepoint(ctx context.Context, tx *sql.Tx, name string, fn func() error) error {
	if tx == nil {
		return fmt.Errorf("savepoint requires an active transaction")
	}
	safe := "tokensafe_sp_" + sanitizeSavepointName(name)
	if _, err := tx.ExecContext(ctx, "SAVEPOINT "+safe); err != nil {
		return fmt.Errorf("create savepoint %s: %w", safe, err)
	}
	if err := fn(); err != nil {
		_, _ = tx.ExecContext(ctx, "ROLLBACK TO SAVEPOINT "+safe)
		_, _ = tx.ExecContext(ctx, "RELEASE SAVEPOINT "+safe)
		return err
	}
	if _, err := tx.ExecContext(ctx, "RELEASE SAVEPOINT "+safe); err != nil {
		return fmt.Errorf("release savepoint %s: %w", safe, err)
	}
	return nil
}

func sanitizeSavepointName(raw string) string {
	out := make([]byte, 0, len(raw))
	for i := 0; i < len(raw); i++ {
		c := raw[i]
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' {
			out = append(out, c)
		}
	}
	if len(out) == 0 {
		return "default"
	}
	return string(out)
}

// CheckDeferredConstraints runs SET CONSTRAINTS ALL IMMEDIATE before ROLLBACK on supported dialects (TS-INT-14).
// Returns (checked, violation). Never fails on dialects that do not support SET CONSTRAINTS.
func CheckDeferredConstraints(ctx context.Context, tx *sql.Tx) (bool, *ConstraintViolation, error) {
	if tx == nil {
		return false, nil, nil
	}
	_, err := tx.ExecContext(ctx, "SET CONSTRAINTS ALL IMMEDIATE")
	if err == nil {
		return true, nil, nil
	}
	if cv := NormalizeConstraintError(err); cv != nil {
		return true, cv, err
	}
	// SQLite / MySQL / memory driver report syntax or unsupported error; treat as not supported.
	return false, nil, nil
}
