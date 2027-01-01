package oumv

import (
	"encoding/json"
	"fmt"
	"regexp"
	"runtime/debug"
	"strings"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// EvaluateExpect evaluates declarative OUMV `expect` assertions (TS-INT-10).
func EvaluateExpect(expect *protocol.VerifyExpect, statusCode int, bodyBytes []byte) (string, []protocol.VerifyAssertionMismatch) {
	if expect == nil {
		return "not_checked", nil
	}
	var mismatches []protocol.VerifyAssertionMismatch

	if len(expect.StatusCode) > 0 {
		ok := false
		for _, want := range expect.StatusCode {
			if statusCode == want {
				ok = true
				break
			}
		}
		if !ok {
			mismatches = append(mismatches, protocol.VerifyAssertionMismatch{
				Path:     "statusCode",
				Op:       "in",
				Expected: expect.StatusCode,
				Received: statusCode,
				Message:  fmt.Sprintf("Expected statusCode in %v, received %d", expect.StatusCode, statusCode),
			})
		}
	}

	var parsed interface{}
	if len(bodyBytes) > 0 {
		_ = json.Unmarshal(bodyBytes, &parsed)
	}

	for path, want := range expect.Fields {
		got, found := resolveJSONPath(parsed, path)
		if !found || !valuesEqual(got, want) {
			mismatches = append(mismatches, protocol.VerifyAssertionMismatch{
				Path:     path,
				Op:       "eq",
				Expected: want,
				Received: got,
				Message:  fmt.Sprintf("Expected %q == %v, received %v", path, want, got),
			})
		}
	}

	for _, pred := range expect.Predicates {
		got, found := resolveJSONPath(parsed, pred.Path)
		if !evalPredicate(got, found, pred.Op, pred.Value) {
			mismatches = append(mismatches, protocol.VerifyAssertionMismatch{
				Path:     pred.Path,
				Op:       pred.Op,
				Expected: pred.Value,
				Received: got,
				Message:  fmt.Sprintf("Predicate failed: %q %s %v (got %v)", pred.Path, pred.Op, pred.Value, got),
			})
		}
	}

	if len(mismatches) > 0 {
		return "failed", mismatches
	}
	// Not evaluated here (sqlInvariants need the sandbox transaction): never a pass.
	if len(expect.SQLInvariants) > 0 || len(expect.State) > 0 {
		return "not_checked", nil
	}
	return "passed", nil
}

func resolveJSONPath(data interface{}, path string) (interface{}, bool) {
	p := strings.TrimSpace(path)
	p = strings.TrimPrefix(p, "$.")
	if p == "" || p == "$" {
		return data, data != nil
	}
	cur := data
	for _, part := range strings.Split(p, ".") {
		if m, ok := cur.(map[string]interface{}); ok {
			val, exists := m[part]
			if !exists {
				return nil, false
			}
			cur = val
		} else {
			return nil, false
		}
	}
	return cur, true
}

func valuesEqual(a, b interface{}) bool {
	ab, errA := json.Marshal(a)
	bb, errB := json.Marshal(b)
	if errA != nil || errB != nil {
		return fmt.Sprint(a) == fmt.Sprint(b)
	}
	return string(ab) == string(bb)
}

func evalPredicate(actual interface{}, found bool, op string, expected interface{}) bool {
	if op == "exists" {
		want := true
		if b, ok := expected.(bool); ok {
			want = b
		}
		return found == want
	}
	if !found {
		return op == "neq"
	}
	switch op {
	case "eq":
		return valuesEqual(actual, expected)
	case "neq":
		return !valuesEqual(actual, expected)
	case "contains":
		if as, ok := actual.(string); ok {
			if es, ok := expected.(string); ok {
				return strings.Contains(as, es)
			}
		}
		return false
	case "regex":
		re, err := regexp.Compile(fmt.Sprint(expected))
		if err != nil {
			return false
		}
		return re.MatchString(fmt.Sprint(actual))
	case "gt", "gte", "lt", "lte":
		af, aok := toFloat(actual)
		ef, eok := toFloat(expected)
		if !aok || !eok {
			return false
		}
		switch op {
		case "gt":
			return af > ef
		case "gte":
			return af >= ef
		case "lt":
			return af < ef
		case "lte":
			return af <= ef
		}
	case "type":
		switch strings.ToLower(fmt.Sprint(expected)) {
		case "string":
			_, ok := actual.(string)
			return ok
		case "number", "integer":
			_, ok := actual.(float64)
			return ok
		case "boolean", "bool":
			_, ok := actual.(bool)
			return ok
		case "array":
			_, ok := actual.([]interface{})
			return ok
		case "object":
			_, ok := actual.(map[string]interface{})
			return ok
		case "null":
			return actual == nil
		}
	}
	return false
}

func toFloat(v interface{}) (float64, bool) {
	switch n := v.(type) {
	case float64:
		return n, true
	case float32:
		return float64(n), true
	case int:
		return float64(n), true
	case int64:
		return float64(n), true
	}
	return 0, false
}

// ClassifyFaultOrigin attributes a panic or error to oumv_adapter, sandbox, or application (TS-INT-21).
func ClassifyFaultOrigin(err interface{}, stack string) string {
	if stack == "" {
		stack = string(debug.Stack())
	}
	hay := strings.ToLower(fmt.Sprint(err) + "\n" + stack)
	if strings.Contains(hay, "pkg/db/sandbox") || strings.Contains(hay, "db_sandbox") || strings.Contains(hay, "sandbox") {
		return "sandbox"
	}
	if strings.Contains(hay, "pkg/oumv/") && !strings.Contains(hay, "servehttp") {
		return "oumv_adapter"
	}
	return "application"
}
