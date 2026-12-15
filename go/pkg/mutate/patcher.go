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
	"regexp"
	"strings"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

var sensitivePatchPathRe = regexp.MustCompile(`(?i)(^|[\\/])(\.env(\..*)?|id_rsa|id_ed25519|\.npmrc|\.pypirc|credentials\.json|secrets\.ya?ml|[^\\/]*\.pem|[^\\/]*\.key)$|(^|[\\/])\.git([\\/]|$)|(^|[\\/])\.tokensafe[\\/]keys([\\/]|$)`)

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
			map[string]string{"expected": expectedVersion, "current": currentVersion},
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

	// 6. No type check here. `ValidateASTTypes` checked one file in isolation with
	// `importer.Default()`, so any file importing a third-party package (gin, express-ish
	// deps, anything vendored) failed with "can't find import" and the edit was rejected
	// as -32002 — and a single-file check cannot see sibling declarations of the same
	// package either. The AST was already parsed and formatted, which is the same
	// syntax-level pre-flight `mode=replace` applies (spec §4.3).

	// 7. Persist to disk through a same-directory temp file + rename: a reader
	// (or a crash) never observes a half-written source file.
	if err := atomicWriteFile(cleanPath, formattedBytes, 0644); err != nil {
		return nil, &protocol.OumvError{
			Code:    protocol.ErrInternalError,
			Message: "Failed to persist patch: " + err.Error(),
		}
	}

	newHash := sha256.Sum256(formattedBytes)
	newVersion := "sha256:" + hex.EncodeToString(newHash[:])

	oldLineCount := len(strings.Split(string(currentBytes), "\n"))
	newLineCount := len(strings.Split(string(formattedBytes), "\n"))
	linesChanged := newLineCount - oldLineCount
	if linesChanged < 0 {
		linesChanged = -linesChanged
	}

	return &PatchResult{
		NewVersion:   newVersion,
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
			fmt.Sprintf("path traversal blocked: %q must be relative to the workspace", relPath), nil)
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
	resolvedTarget := resolveSymlinksAncestor(absTarget)
	rel, err := filepath.Rel(absWorkspace, resolvedTarget)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(os.PathSeparator)) {
		return "", protocol.NewSecurityViolationError(
			fmt.Sprintf("path traversal blocked: %q escapes workspace boundary", relPath), nil)
	}
	if sensitivePatchPathRe.MatchString(resolvedTarget) || sensitivePatchPathRe.MatchString(cleanPath) {
		return "", protocol.NewSecurityViolationError(
			fmt.Sprintf("credential boundary blocked: %q is a sensitive file", relPath),
			map[string]string{"reason": "sensitive_path"},
		)
	}
	return resolvedTarget, nil
}

func resolveSymlinksAncestor(absPath string) string {
	if real, err := filepath.EvalSymlinks(absPath); err == nil {
		return real
	}
	probe := absPath
	var tail []string
	for {
		parent := filepath.Dir(probe)
		if parent == probe {
			break
		}
		tail = append([]string{filepath.Base(probe)}, tail...)
		probe = parent
		if real, err := filepath.EvalSymlinks(probe); err == nil {
			parts := append([]string{real}, tail...)
			return filepath.Join(parts...)
		}
	}
	return absPath
}

// atomicWriteFile writes through a same-directory temp file + rename.
func atomicWriteFile(path string, data []byte, perm os.FileMode) error {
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
