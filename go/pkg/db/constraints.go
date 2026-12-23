package db

import (
	"regexp"
	"strings"
)

// ConstraintViolation is a PII-free structured summary of a database constraint error (TS-INT-16).
type ConstraintViolation struct {
	Kind       string `json:"kind"`
	Table      string `json:"table,omitempty"`
	Column     string `json:"column,omitempty"`
	Constraint string `json:"constraint,omitempty"`
	SQLState   string `json:"sqlState,omitempty"`
}

// TableDiff summarizes DML operations executed during a sandbox run without exposing values (TS-INT-13).
type TableDiff struct {
	Table    string   `json:"table"`
	Inserted int      `json:"inserted,omitempty"`
	Updated  int      `json:"updated,omitempty"`
	Deleted  int      `json:"deleted,omitempty"`
	Columns  []string `json:"columns,omitempty"`
}

var (
	rePGConstraint  = regexp.MustCompile(`(?i)constraint\s+"([^"]+)"`)
	rePGTable       = regexp.MustCompile(`(?i)on\s+(?:relation|table)\s+"([^"]+)"`)
	rePGColumn      = regexp.MustCompile(`(?i)column\s+"([^"]+)"`)
	reSQLiteNotNull = regexp.MustCompile(`(?i)NOT NULL constraint failed:\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)`)
	reSQLiteUnique  = regexp.MustCompile(`(?i)UNIQUE constraint failed:\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_]+)`)
	reSQLiteCheck   = regexp.MustCompile(`(?i)CHECK constraint failed:\s*([A-Za-z0-9_]+)`)
	reMySQLDupKey   = regexp.MustCompile(`(?i)Duplicate entry .* for key '([^']+)'`)
	reMySQLNullCol  = regexp.MustCompile(`(?i)Column '([^']+)' cannot be null`)
	reInsertStmt    = regexp.MustCompile(`(?i)^\s*INSERT\s+(?:OR\s+\w+\s+|IGNORE\s+)?INTO\s+["` + "`" + `]?([A-Za-z0-9_.]+)["` + "`" + `]?(?:\s*\(([^)]+)\))?`)
	reUpdateStmt    = regexp.MustCompile(`(?i)^\s*UPDATE\s+["` + "`" + `]?([A-Za-z0-9_.]+)["` + "`" + `]?`)
	reDeleteStmt    = regexp.MustCompile(`(?i)^\s*DELETE\s+FROM\s+["` + "`" + `]?([A-Za-z0-9_.]+)["` + "`" + `]?`)
)

// NormalizeConstraintError extracts a structured, value-free ConstraintViolation from DB error text.
func NormalizeConstraintError(err error) *ConstraintViolation {
	if err == nil {
		return nil
	}
	msg := err.Error()
	low := strings.ToLower(msg)

	// SQLite specific patterns
	if m := reSQLiteNotNull.FindStringSubmatch(msg); len(m) == 3 {
		return &ConstraintViolation{Kind: "not_null", Table: m[1], Column: m[2]}
	}
	if m := reSQLiteUnique.FindStringSubmatch(msg); len(m) == 3 {
		return &ConstraintViolation{Kind: "unique", Table: m[1], Column: m[2]}
	}
	if strings.Contains(low, "foreign key constraint failed") {
		return &ConstraintViolation{Kind: "foreign_key"}
	}
	if m := reSQLiteCheck.FindStringSubmatch(msg); len(m) == 2 {
		return &ConstraintViolation{Kind: "check", Constraint: m[1]}
	}

	// PostgreSQL SQLSTATE / message patterns
	var cv *ConstraintViolation
	switch {
	case strings.Contains(msg, "23502") || strings.Contains(low, "violates not-null constraint"):
		cv = &ConstraintViolation{Kind: "not_null", SQLState: "23502"}
	case strings.Contains(msg, "23503") || strings.Contains(low, "violates foreign key constraint"):
		cv = &ConstraintViolation{Kind: "foreign_key", SQLState: "23503"}
	case strings.Contains(msg, "23505") || strings.Contains(low, "violates unique constraint") || strings.Contains(low, "duplicate key value"):
		cv = &ConstraintViolation{Kind: "unique", SQLState: "23505"}
	case strings.Contains(msg, "23514") || strings.Contains(low, "violates check constraint"):
		cv = &ConstraintViolation{Kind: "check", SQLState: "23514"}
	case strings.Contains(msg, "1048") || reMySQLNullCol.MatchString(msg):
		cv = &ConstraintViolation{Kind: "not_null"}
		if m := reMySQLNullCol.FindStringSubmatch(msg); len(m) == 2 {
			cv.Column = m[1]
		}
	case strings.Contains(msg, "1062") || reMySQLDupKey.MatchString(msg):
		cv = &ConstraintViolation{Kind: "unique"}
		if m := reMySQLDupKey.FindStringSubmatch(msg); len(m) == 2 {
			cv.Constraint = m[1]
		}
	case strings.Contains(msg, "1451") || strings.Contains(msg, "1452"):
		cv = &ConstraintViolation{Kind: "foreign_key"}
	case strings.Contains(msg, "3819"):
		cv = &ConstraintViolation{Kind: "check"}
	}
	if cv == nil {
		return nil
	}
	if m := rePGConstraint.FindStringSubmatch(msg); len(m) == 2 && cv.Constraint == "" {
		cv.Constraint = m[1]
	}
	if m := rePGTable.FindStringSubmatch(msg); len(m) == 2 && cv.Table == "" {
		cv.Table = m[1]
	}
	if m := rePGColumn.FindStringSubmatch(msg); len(m) == 2 && cv.Column == "" {
		cv.Column = m[1]
	}
	return cv
}

// SummarizeTableDiffs computes PII-free table DML counters from SQL statements (TS-INT-13).
func SummarizeTableDiffs(statements []string) []TableDiff {
	if len(statements) == 0 {
		return nil
	}
	byTable := make(map[string]*TableDiff)
	order := make([]string, 0)
	get := func(t string) *TableDiff {
		t = strings.TrimSpace(t)
		if td, ok := byTable[t]; ok {
			return td
		}
		td := &TableDiff{Table: t}
		byTable[t] = td
		order = append(order, t)
		return td
	}
	for _, stmt := range statements {
		if m := reInsertStmt.FindStringSubmatch(stmt); len(m) >= 2 {
			td := get(m[1])
			td.Inserted++
			if len(m) >= 3 && strings.TrimSpace(m[2]) != "" {
				seen := make(map[string]bool, len(td.Columns))
				for _, c := range td.Columns {
					seen[c] = true
				}
				for _, raw := range strings.Split(m[2], ",") {
					col := strings.Trim(strings.TrimSpace(raw), "\"` ")
					if col != "" && !seen[col] {
						seen[col] = true
						td.Columns = append(td.Columns, col)
					}
				}
			}
			continue
		}
		if m := reUpdateStmt.FindStringSubmatch(stmt); len(m) >= 2 {
			get(m[1]).Updated++
			continue
		}
		if m := reDeleteStmt.FindStringSubmatch(stmt); len(m) >= 2 {
			get(m[1]).Deleted++
		}
	}
	out := make([]TableDiff, 0, len(order))
	for _, k := range order {
		out = append(out, *byTable[k])
	}
	return out
}
