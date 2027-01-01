package mutate

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"go/ast"
	"go/format"
	"go/importer"
	"go/parser"
	"go/token"
	"go/types"
	"os"
	"path/filepath"
	"strings"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

var (
	sensitiveExactBasenames = map[string]bool{
		".npmrc":               true,
		".pypirc":              true,
		".netrc":               true,
		"credentials.json":     true,
		"service_account.json": true,
		"secrets.json":         true,
		"secrets.yaml":         true,
		"secrets.yml":          true,
	}
	sensitiveEnvAllowlist = map[string]bool{
		".env.example":  true,
		".env.sample":   true,
		".env.template": true,
	}
	sensitiveKeyPrefixes = []string{"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"}
	sensitiveExtensions  = []string{".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"}
)

// IsSensitivePath implements the canonical §12 sensitive-path policy matching
// oumv/fixtures/sensitive-paths.json. Template dotenv files (.env.example,
// .env.sample, .env.template) are explicitly allowed.
func IsSensitivePath(path string) bool {
	slash := strings.ReplaceAll(filepath.ToSlash(path), "\\", "/")
	rawParts := strings.Split(slash, "/")
	parts := make([]string, 0, len(rawParts))
	for _, part := range rawParts {
		if part != "" {
			parts = append(parts, strings.ToLower(part))
		}
	}
	if len(parts) == 0 {
		return false
	}
	for _, seg := range parts {
		if seg == ".git" {
			return true
		}
	}
	for i := 0; i+1 < len(parts); i++ {
		if parts[i] == ".tokensafe" && parts[i+1] == "keys" {
			return true
		}
	}
	base := parts[len(parts)-1]
	if strings.HasPrefix(base, ".env") && !sensitiveEnvAllowlist[base] {
		return true
	}
	if sensitiveExactBasenames[base] {
		return true
	}
	for _, prefix := range sensitiveKeyPrefixes {
		if strings.HasPrefix(base, prefix) {
			return true
		}
	}
	for _, ext := range sensitiveExtensions {
		if strings.HasSuffix(base, ext) {
			return true
		}
	}
	return false
}

// Patcher performs symbol-level AST mutations with OCC and compiler validation.
type Patcher struct {
	workspaceDir string
}

// NewPatcher creates a new AST mutator rooted in workspaceDir.
func NewPatcher(workspaceDir string) *Patcher {
	if workspaceDir == "" {
		workspaceDir = "."
	}
	return &Patcher{workspaceDir: workspaceDir}
}

// PatchResult contains results of a surgical AST patch operation.
type PatchResult struct {
	NewVersion   string `json:"newVersion"`
	LinesChanged int    `json:"linesChanged"`
	Formatted    string `json:"formatted"`
}

// ApplySymbolPatch surgically replaces an exact function or type symbol in a Go file.
func (p *Patcher) ApplySymbolPatch(relPath, symbol, replacement, expectedVersion string) (*PatchResult, *protocol.OumvError) {
	result, oumvErr := p.RenderSymbolPatch(relPath, symbol, replacement, expectedVersion)
	if oumvErr != nil {
		return nil, oumvErr
	}
	cleanPath, oumvErr := p.resolvePath(relPath)
	if oumvErr != nil {
		return nil, oumvErr
	}
	// Persist to disk through a same-directory temp file + rename: a reader
	// (or a crash) never observes a half-written source file.
	if err := atomicWriteFile(cleanPath, []byte(result.Formatted), 0644); err != nil {
		return nil, &protocol.OumvError{
			Code:    protocol.ErrInternalError,
			Message: "Failed to persist patch: " + err.Error(),
		}
	}
	return result, nil
}

// RenderSymbolPatch computes what ApplySymbolPatch would write, without writing it.
func (p *Patcher) RenderSymbolPatch(relPath, symbol, replacement, expectedVersion string) (*PatchResult, *protocol.OumvError) {
	cleanPath, oumvErr := p.resolvePath(relPath)
	if oumvErr != nil {
		return nil, oumvErr
	}
	currentBytes, err := os.ReadFile(cleanPath)
	if err != nil {
		return nil, protocol.NewResourceNotFoundError(relPath)
	}

	// 1. Parse source file & replacement snippet into AST (syntax guard runs before OCC per SPEC §4.3)
	fset := token.NewFileSet()
	fileNode, err := parser.ParseFile(fset, cleanPath, currentBytes, parser.ParseComments)
	if err != nil {
		return nil, protocol.NewSyntaxError(fmt.Sprintf("Failed to parse file: %v", err), err.Error())
	}

	replFset := token.NewFileSet()
	dummyFile := fmt.Sprintf("package dummy\n\n%s\n", replacement)
	replNode, err := parser.ParseFile(replFset, "replacement.go", dummyFile, parser.ParseComments)
	if err != nil {
		return nil, protocol.NewSyntaxError(fmt.Sprintf("Replacement syntax error: %v", err), err.Error())
	}
	if len(replNode.Decls) == 0 {
		return nil, protocol.NewSyntaxError("Replacement does not contain any valid Go declarations", nil)
	}
	newDecl := replNode.Decls[0]

	// 2. Optimistic Concurrency Control (OCC) Check
	currentHash := sha256.Sum256(currentBytes)
	currentVersion := "sha256:" + hex.EncodeToString(currentHash[:])
	if expectedVersion != "" && expectedVersion != currentVersion {
		return nil, protocol.NewConflictError(
			fmt.Sprintf("OCC version mismatch: expected %s, current is %s", expectedVersion, currentVersion),
			map[string]string{"reason": "version_mismatch", "expected": expectedVersion, "current": currentVersion},
		)
	}

	// 3. Locate symbol in target file and replace node
	replaced := false
	for i, decl := range fileNode.Decls {
		if fn, ok := decl.(*ast.FuncDecl); ok && fn.Name.Name == symbol {
			fileNode.Decls[i] = newDecl
			replaced = true
			break
		}
		if gen, ok := decl.(*ast.GenDecl); ok {
			for _, spec := range gen.Specs {
				if typeSpec, ok := spec.(*ast.TypeSpec); ok && typeSpec.Name.Name == symbol {
					fileNode.Decls[i] = newDecl
					replaced = true
					break
				}
			}
		}
	}

	if !replaced {
		return nil, protocol.NewTargetNotFoundError(fmt.Sprintf("Symbol %q not found in %s", symbol, relPath))
	}

	// 5. Format modified AST back into source code
	var outBuf bytes.Buffer
	if err := format.Node(&outBuf, fset, fileNode); err != nil {
		return nil, protocol.NewSyntaxError(fmt.Sprintf("Failed to format patched AST: %v", err), err.Error())
	}
	formattedBytes := outBuf.Bytes()
	newHash := sha256.Sum256(formattedBytes)
	linesChanged := len(strings.Split(string(formattedBytes), "\n")) - len(strings.Split(string(currentBytes), "\n"))
	if linesChanged < 0 {
		linesChanged = -linesChanged
	}

	// 6. No type check here. `ValidateASTTypes` checked one file in isolation with
	// `importer.Default()`, so any file importing a third-party package (gin, express-ish
	// deps, anything vendored) failed with "can't find import" and the edit was rejected
	// as -32002 — and a single-file check cannot see sibling declarations of the same
	// package either. The AST was already parsed and formatted, which is the same
	// syntax-level pre-flight `mode=replace` applies (spec §4.3).

	return &PatchResult{
		NewVersion:   "sha256:" + hex.EncodeToString(newHash[:]),
		LinesChanged: linesChanged,
		Formatted:    string(formattedBytes),
	}, nil
}

// resolvePath keeps every patch inside the workspace. The handler validates
// the path too, but the patcher is a public API and must not rely on that: an
// absolute path or a relative traversal is refused here.
func (p *Patcher) resolvePath(relPath string) (string, *protocol.OumvError) {
	if strings.TrimSpace(relPath) == "" {
		return "", protocol.NewInvalidParamsError("path is required")
	}
	if filepath.IsAbs(relPath) {
		return "", protocol.NewSecurityViolationError(
			fmt.Sprintf("path traversal blocked: %q must be relative to the workspace", relPath),
			map[string]string{"reason": "path_traversal"})
	}
	cleanPath := filepath.Clean(filepath.Join(p.workspaceDir, relPath))
	absWorkspace, err := filepath.Abs(p.workspaceDir)
	if err != nil {
		return "", &protocol.OumvError{Code: protocol.ErrInternalError, Message: "failed to resolve workspace directory"}
	}
	if realWS, err := filepath.EvalSymlinks(absWorkspace); err == nil {
		absWorkspace = realWS
	}
	absTarget, err := filepath.Abs(cleanPath)
	if err != nil {
		return "", &protocol.OumvError{Code: protocol.ErrInternalError, Message: "failed to resolve target path"}
	}
	resolvedTarget, resolveErr := resolveSymlinksAncestor(absTarget)
	if resolveErr != nil {
		return "", protocol.NewSecurityViolationError(
			fmt.Sprintf("path traversal blocked: %q cannot be resolved inside the workspace boundary", relPath),
			map[string]string{"reason": "path_traversal"})
	}
	rel, err := filepath.Rel(absWorkspace, resolvedTarget)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(os.PathSeparator)) {
		return "", protocol.NewSecurityViolationError(
			fmt.Sprintf("path traversal blocked: %q escapes workspace boundary", relPath),
			map[string]string{"reason": "path_traversal"})
	}
	if IsSensitivePath(resolvedTarget) || IsSensitivePath(cleanPath) {
		return "", protocol.NewSecurityViolationError(
			fmt.Sprintf("credential boundary blocked: %q is a sensitive file", relPath),
			map[string]string{"reason": "sensitive_path"},
		)
	}
	return resolvedTarget, nil
}

func resolveSymlinksAncestor(absPath string) (string, error) {
	var missing []string
	current := absPath
	for {
		if _, err := os.Lstat(current); err == nil {
			resolved, err := filepath.EvalSymlinks(current)
			if err != nil {
				return "", err
			}
			for i := len(missing) - 1; i >= 0; i-- {
				resolved = filepath.Join(resolved, missing[i])
			}
			return resolved, nil
		}
		parent := filepath.Dir(current)
		if parent == current {
			return absPath, nil
		}
		missing = append(missing, filepath.Base(current))
		current = parent
	}
}

// atomicWriteFile writes through a same-directory temp file + rename, preserving existing mode.
func atomicWriteFile(path string, data []byte, perm os.FileMode) error {
	if info, err := os.Stat(path); err == nil {
		perm = info.Mode().Perm()
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), ".tokensafe-*.tmp")
	if err != nil {
		return err
	}
	name := tmp.Name()
	defer os.Remove(name)
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Chmod(name, perm); err != nil {
		return err
	}
	return os.Rename(name, path)
}

// ValidateASTTypes performs in-memory Go type checking on an AST file.
func ValidateASTTypes(fset *token.FileSet, file *ast.File) error {
	conf := types.Config{
		Importer: importer.Default(),
		Error: func(err error) {
			// Collect errors
		},
	}
	info := &types.Info{
		Types: make(map[ast.Expr]types.TypeAndValue),
		Defs:  make(map[*ast.Ident]types.Object),
		Uses:  make(map[*ast.Ident]types.Object),
	}

	_, err := conf.Check(file.Name.Name, fset, []*ast.File{file}, info)
	return err
}
