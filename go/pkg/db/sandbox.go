package db

import (
	"context"
	"database/sql"
	"fmt"
	"regexp"
	"strings"
	"time"
)

type contextKey string

const (
	// TxContextKey is the context key for injecting an active dry-run transaction.
	TxContextKey contextKey = "oumv:db:tx"
)

// Sandbox manages transactional dry-run execution with guaranteed rollback.
type Sandbox struct {
	db *sql.DB
	// supportsReads states whether the wired engine can execute read-only
	// statements (§14.2). Demo/certification drivers that only prove rollback
	// construct the sandbox with NewSandboxWithoutReads.
	supportsReads bool
}

// NewSandbox creates a DB sandbox bound to a database connection. The engine is
// assumed able to execute read-only statements (§14.2); if it is not, construct
// with NewSandboxWithoutReads so the handshake stays honest.
func NewSandbox(db *sql.DB) *Sandbox {
	return &Sandbox{db: db, supportsReads: true}
}

// NewSandboxWithoutReads creates a sandbox for engines that can prove rollback
// but cannot execute queries (demo/certification drivers).
func NewSandboxWithoutReads(db *sql.DB) *Sandbox {
	return &Sandbox{db: db, supportsReads: false}
}

// SupportsReads reports whether oumv/query can be served by this engine.
func (s *Sandbox) SupportsReads() bool {
	return s != nil && s.supportsReads
}

// ReadQueryResult carries capped rows from a read-only statement (§14.2).
type ReadQueryResult struct {
	Columns   []string        `json:"columns"`
	Rows      [][]interface{} `json:"rows"`
	RowCount  int             `json:"rowCount"`
	Truncated bool            `json:"truncated"`
}

// allowedQueryPrefixes is the §14.2 statement allow-list; enforcement here is
// defence in depth — the connection should be read-only too.
var allowedQueryPrefixes = map[string]bool{
	"SELECT": true, "EXPLAIN": true, "PRAGMA": true, "WITH": true,
}
var forbiddenReadQueryKeywords = regexp.MustCompile(`(?i)\b(INSERT|UPDATE|DELETE|MERGE|REPLACE|UPSERT|DROP|ALTER|CREATE|TRUNCATE|ATTACH|DETACH|VACUUM|REINDEX|COPY|CALL|DO|GRANT|REVOKE|LOCK|SET|COMMIT|ROLLBACK|BEGIN|RELEASE|SAVEPOINT|EXEC|EXECUTE|LOAD|IMPORT|LOAD_FILE|LO_EXPORT|LO_IMPORT|PG_READ_FILE|PG_READ_BINARY_FILE|PG_LS_DIR|PG_STAT_FILE|PG_WRITE_FILE|DBLINK|DBLINK_EXEC|PG_TERMINATE_BACKEND|PG_CANCEL_BACKEND|SET_CONFIG|WRITABLE_SCHEMA)\b|\bINTO\s+(OUTFILE|DUMPFILE)\b`)

// quotedCallPattern matches a call through a quoted name ("pg_read_file"(...)),
// which the keyword deny-list cannot see.
var quotedCallPattern = regexp.MustCompile(`_QID_\s*\(`)
var mutatingPragmaPattern = regexp.MustCompile(`(?i)^PRAGMA\s+(?:[A-Z0-9_]+\.)?(WRITABLE_SCHEMA|JOURNAL_MODE|SYNCHRONOUS|FOREIGN_KEYS|TEMP_STORE|LOCKING_MODE|AUTO_VACUUM|USER_VERSION|APPLICATION_ID|QUERY_ONLY|WAL_CHECKPOINT|BUSY_TIMEOUT|CACHE_SIZE|MMAP_SIZE|OPTIMIZE|INCREMENTAL_VACUUM|SHRINK_MEMORY|RECURSIVE_TRIGGERS|IGNORE_CHECK_CONSTRAINTS|TRUSTED_SCHEMA)\b`)

// stripSQLCommentsAndStrings removes comments and string literals so validation
// rejects stacked statements and mutating DML/DDL keywords outside quotes.
//
// The engine behind the connection is unknown, so text that PostgreSQL, MySQL,
// SQLite and SQL Server would tokenize differently is refused, never guessed.
func stripSQLCommentsAndStrings(sql string) (string, bool) {
	var b strings.Builder
	b.Grow(len(sql))
	n := len(sql)
	// Inside [...] SQLite and SQL Server read an identifier where PostgreSQL reads
	// a subscript. Both agree again at `]`, unless a literal or comment hides it.
	inBracket := false
	for i := 0; i < n; {
		ch := sql[i]
		next := byte(0)
		if i+1 < n {
			next = sql[i+1]
		}
		if ch == '-' && next == '-' {
			// MySQL needs whitespace after `--`; otherwise it is arithmetic.
			if i+2 < n && !strings.ContainsRune(" \t\r\n\v\f", rune(sql[i+2])) {
				return "", false
			}
			end := n
			if nl := strings.IndexByte(sql[i:], '\n'); nl >= 0 {
				end = i + nl
			}
			comment := strings.TrimSuffix(sql[i:end], "\r")
			// PostgreSQL also ends the comment at a bare CR.
			if strings.Contains(comment, "\r") || (inBracket && strings.Contains(comment, "]")) {
				return "", false
			}
			if end == n {
				return b.String(), true
			}
			b.WriteByte(' ')
			i = end + 1
			continue
		}
		if ch == '#' {
			// MySQL line comments desync quote parsing across dialects; fail closed.
			return "", false
		}
		if ch == '$' {
			// Reject PostgreSQL dollar-quoting ($$ or $tag$) while allowing $1 positional params.
			if next == '$' {
				return "", false
			}
			if (next >= 'A' && next <= 'Z') || (next >= 'a' && next <= 'z') || next == '_' || next >= 0x80 {
				j := i + 2
				for j < n && ((sql[j] >= 'A' && sql[j] <= 'Z') || (sql[j] >= 'a' && sql[j] <= 'z') || (sql[j] >= '0' && sql[j] <= '9') || sql[j] == '_' || sql[j] >= 0x80) {
					j++
				}
				if j < n && sql[j] == '$' {
					return "", false
				}
			}
		}
		if ch == '/' && next == '*' {
			if strings.HasPrefix(sql[i+2:], "!") || strings.HasPrefix(sql[i+2:], "M!") {
				// MySQL / MariaDB executable comment (/*!50000 ... */, /*M!100100 ... */).
				return "", false
			}
			j := i + 2
			closed := false
			for j+1 < n {
				if sql[j] == '/' && sql[j+1] == '*' {
					// Nested block comment desyncs PG vs MySQL/SQLite; fail closed.
					return "", false
				}
				if sql[j] == '*' && sql[j+1] == '/' {
					j += 2
					closed = true
					break
				}
				j++
			}
			if !closed || (inBracket && strings.Contains(sql[i:j], "]")) {
				return "", false
			}
			b.WriteByte(' ')
			i = j
			continue
		}
		if ch == '\'' || ch == '"' || ch == '`' {
			quote := ch
			start := i
			i++
			closed := false
			for i < n {
				if quote != '`' && sql[i] == '\\' && i+1 < n && sql[i+1] == quote {
					// Ambiguous \' or \" escape between MySQL and PG/SQLite; fail closed.
					return "", false
				}
				if sql[i] == quote {
					if i+1 < n && sql[i+1] == quote {
						i += 2
						continue
					}
					closed = true
					i++
					break
				}
				i++
			}
			if !closed || (inBracket && strings.Contains(sql[start:i], "]")) {
				return "", false
			}
			if quote == '\'' {
				b.WriteString(" _LIT_ ")
			} else {
				b.WriteString(" _QID_ ")
			}
			continue
		}
		switch ch {
		case '[':
			inBracket = true
		case ']':
			if next == ']' {
				// SQL Server escapes a bracket as ]]; elsewhere it closes two levels.
				return "", false
			}
			inBracket = false
		}
		b.WriteByte(ch)
		i++
	}
	return b.String(), true
}

// ValidateReadOnlySQL returns the statement without its trailing semicolon, or an
// error when it is not provably one read-only statement.
func ValidateReadOnlySQL(statement string) (string, error) {
	trimmed := strings.TrimSpace(strings.TrimSuffix(strings.TrimSpace(statement), ";"))
	if trimmed == "" {
		return "", fmt.Errorf("empty statement")
	}
	stripped, ok := stripSQLCommentsAndStrings(trimmed)
	if !ok {
		return "", fmt.Errorf("malformed or dialect-dependent SQL comment or quoting")
	}
	strippedTrimmed := strings.TrimSpace(strings.TrimSuffix(strings.TrimSpace(stripped), ";"))
	if strippedTrimmed == "" || strings.Contains(strippedTrimmed, ";") {
		return "", fmt.Errorf("only a single read-only statement is accepted")
	}
	fields := strings.FieldsFunc(strippedTrimmed, func(r rune) bool { return r == ' ' || r == '(' || r == '\n' || r == '\t' })
	if len(fields) == 0 {
		return "", fmt.Errorf("empty statement")
	}
	first := strings.ToUpper(fields[0])
	if !allowedQueryPrefixes[first] {
		return "", fmt.Errorf("only SELECT/EXPLAIN/PRAGMA/WITH statements are accepted")
	}
	if first == "PRAGMA" && (strings.Contains(strippedTrimmed, "=") || strings.Contains(strippedTrimmed, "(") || mutatingPragmaPattern.MatchString(strippedTrimmed)) {
		return "", fmt.Errorf("mutating PRAGMA statements are forbidden")
	}
	if forbiddenReadQueryKeywords.MatchString(strippedTrimmed) || quotedCallPattern.MatchString(strippedTrimmed) {
		return "", fmt.Errorf("mutating SQL statements are forbidden in read-only query")
	}
	return trimmed, nil
}

// ReadQuery executes a read-only statement with a hard row cap. Non-read-only
// statements are refused with an error the runtime maps to -32003.
func (s *Sandbox) ReadQuery(ctx context.Context, statement string, args []interface{}, limit int) (*ReadQueryResult, error) {
	if s.db == nil {
		return nil, fmt.Errorf("database connection is nil")
	}
	if !s.supportsReads {
		return nil, fmt.Errorf("this engine cannot execute read queries")
	}
	trimmed, err := ValidateReadOnlySQL(statement)
	if err != nil {
		return nil, err
	}
	if limit <= 0 {
		limit = 100
	}
	// §14.2: the read runs inside a transaction that is always rolled back, so a
	// statement with side effects (a data-modifying CTE, a function that writes)
	// cannot persist even when it slips past the prefix allow-list.
	tx, err := s.db.BeginTx(ctx, &sql.TxOptions{ReadOnly: true})
	if err != nil {
		// A driver that refuses the read-only hint still gets the rollback guarantee.
		tx, err = s.db.BeginTx(ctx, nil)
		if err != nil {
			return nil, err
		}
	}
	defer func() { _ = tx.Rollback() }()
	rows, err := tx.QueryContext(ctx, trimmed, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	columns, err := rows.Columns()
	if err != nil {
		return nil, err
	}
	out := &ReadQueryResult{Columns: columns}
	for rows.Next() && out.RowCount < limit {
		values := make([]interface{}, len(columns))
		ptrs := make([]interface{}, len(columns))
		for i := range values {
			ptrs[i] = &values[i]
		}
		if err := rows.Scan(ptrs...); err != nil {
			return nil, err
		}
		out.Rows = append(out.Rows, values)
		out.RowCount++
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	out.Truncated = out.RowCount >= limit
	return out, nil
}

// DryRunReport contains metrics and state diffs from a dry-run execution.
type DryRunReport struct {
	DurationMs float64 `json:"durationMs"`
	Committed  bool    `json:"committed"` // Always false in sandbox
	// RollbackVerified is true only when the ROLLBACK itself returned no error.
	// The runtime derives rollbackStatus from this field rather than from
	// "we never committed": a driver that ignores Rollback (or a handler that
	// ended the transaction itself) must read as unverified.
	RollbackVerified    bool                   `json:"rollbackVerified"`
	RollbackErr         string                 `json:"rollbackError,omitempty"`
	StateDiff           map[string]interface{} `json:"stateDiff"`
	ErrorMessage        string                 `json:"errorMessage,omitempty"`
	DeferredChecked     *bool                  `json:"deferredChecked,omitempty"`
	ConstraintViolation *ConstraintViolation   `json:"constraintViolation,omitempty"`
	ForeignKeysEnabled  *bool                  `json:"foreignKeysEnabled,omitempty"`
	SavepointUsed       bool                   `json:"savepointUsed,omitempty"`
}

// ExecuteDryRun runs fn inside an isolated SQL transaction that is ALWAYS rolled back.
func (s *Sandbox) ExecuteDryRun(ctx context.Context, fn func(ctx context.Context, tx *sql.Tx) error) (*DryRunReport, error) {
	if s.db == nil {
		return nil, fmt.Errorf("database connection is nil")
	}

	start := time.Now()
	tx, err := s.db.BeginTx(ctx, &sql.TxOptions{Isolation: sql.LevelReadCommitted})
	if err != nil {
		return nil, fmt.Errorf("failed to begin dry-run transaction: %w", err)
	}

	// Guarantee rollback regardless of panics or errors; the explicit rollback
	// below records whether it actually succeeded.
	finished := false
	defer func() {
		if !finished {
			_ = tx.Rollback()
		}
	}()

	// Inject transaction into context so handlers can extract it
	ctxWithTx := context.WithValue(ctx, TxContextKey, tx)

	execErr := fn(ctxWithTx, tx)
	// TS-INT-14: Verify DEFERRABLE INITIALLY DEFERRED constraints before ROLLBACK
	defChecked, defViolation, defErr := CheckDeferredConstraints(ctxWithTx, tx)
	if defErr != nil && execErr == nil {
		execErr = defErr
	}
	duration := float64(time.Since(start).Microseconds()) / 1000.0
	rollbackErr := tx.Rollback()
	finished = true

	report := &DryRunReport{
		DurationMs:       duration,
		Committed:        false,
		RollbackVerified: rollbackErr == nil,
		StateDiff: map[string]interface{}{
			"mode":        "DRY_RUN_SANDBOX",
			"rollback":    rollbackErr == nil,
			"persistence": "NONE",
		},
	}
	report.DeferredChecked = &defChecked
	if defViolation != nil {
		report.ConstraintViolation = defViolation
	} else if execErr != nil {
		report.ConstraintViolation = NormalizeConstraintError(execErr)
	}
	if rollbackErr != nil {
		report.RollbackErr = rollbackErr.Error()
	}

	if execErr != nil {
		report.ErrorMessage = execErr.Error()
		return report, execErr
	}

	return report, nil
}

// GetTxFromContext retrieves an active dry-run transaction from context if present.
func GetTxFromContext(ctx context.Context) *sql.Tx {
	if ctx == nil {
		return nil
	}
	if val := ctx.Value(TxContextKey); val != nil {
		if tx, ok := val.(*sql.Tx); ok {
			return tx
		}
	}
	return nil
}
