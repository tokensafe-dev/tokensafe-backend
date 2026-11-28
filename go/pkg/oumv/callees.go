package oumv

import (
	"go/ast"
	"go/parser"
	"go/token"
	"os"
	"path"
	"path/filepath"
	"strings"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// calleesOf names the declarations in the handler's own directory that the
// function containing `line` calls (wire 1.7.0, observe L3). An agent that gets
// the handler and its callees in one response can read the callee directly
// instead of searching the workspace for the name — the difference matrix v6
// measured as two extra calls per session on product-validation.
//
// Same-package only: that is where a handler's helpers live, and it keeps the
// scan to one directory instead of the workspace. The order is first-call order,
// capped at eight; names that do not resolve to a declaration in that directory
// (stdlib, framework, receivers of other packages) are omitted rather than
// guessed.
func calleesOf(data []byte, line int, dir, root string) []protocol.CalleeRef {
	fset := token.NewFileSet()
	file, err := parser.ParseFile(fset, "", data, 0)
	if err != nil {
		return nil
	}
	var target ast.Node
	ast.Inspect(file, func(n ast.Node) bool {
		switch node := n.(type) {
		case *ast.FuncDecl:
			if fset.Position(node.Pos()).Line <= line && line <= fset.Position(node.End()).Line {
				target = node
			}
		case *ast.FuncLit:
			// gin registers handlers as closures; pre-order means the innermost
			// literal containing the line wins, which is the handler itself.
			if fset.Position(node.Pos()).Line <= line && line <= fset.Position(node.End()).Line {
				target = node
			}
		}
		return true
	})
	if target == nil {
		return nil
	}

	type wanted struct {
		receiver string // "" means a bare identifier in the same directory
		name     string
	}
	order := make([]wanted, 0, 8)
	seen := map[string]bool{}
	ast.Inspect(target, func(n ast.Node) bool {
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return true
		}
		item := wanted{}
		switch fun := call.Fun.(type) {
		case *ast.Ident:
			item.name = fun.Name
		case *ast.SelectorExpr:
			item.name = fun.Sel.Name
			if recv, ok := fun.X.(*ast.Ident); ok {
				item.receiver = recv.Name
			}
		}
		key := item.receiver + "." + item.name
		if item.name != "" && !seen[key] {
			seen[key] = true
			order = append(order, item)
		}
		return true
	})
	if len(order) == 0 {
		return nil
	}

	// Local aliases from the file's imports: explicit alias, else the package base.
	imports := map[string]string{}
	for _, spec := range file.Imports {
		importPath := strings.Trim(spec.Path.Value, `"`)
		alias := path.Base(importPath)
		if spec.Name != nil {
			alias = spec.Name.Name
		}
		if alias != "_" && alias != "." && importPath != "" {
			imports[alias] = importPath
		}
	}
	modulePath := modulePathOf(root)

	// Parameter names typed from an imported workspace package (`db *store.DB`):
	// a handler closure calls db.CreateProduct, and the receiver is the variable,
	// not the import alias. Map the variable to its package alias.
	paramAlias := map[string]string{}
	for _, decl := range file.Decls {
		fn, ok := decl.(*ast.FuncDecl)
		if !ok || fn.Type == nil || fn.Type.Params == nil {
			continue
		}
		for _, field := range fn.Type.Params.List {
			alias := ""
			expr := field.Type
			if star, ok := expr.(*ast.StarExpr); ok {
				expr = star.X
			}
			if sel, ok := expr.(*ast.SelectorExpr); ok {
				if id, ok := sel.X.(*ast.Ident); ok {
					alias = id.Name
				}
			}
			if alias == "" {
				continue
			}
			for _, name := range field.Names {
				if name.Name != "" {
					paramAlias[name.Name] = alias
				}
			}
		}
	}

	keyFor := func(item wanted) (string, bool) {
		if item.receiver == "" {
			return "." + item.name, true
		}
		alias := item.receiver
		if _, ok := imports[alias]; !ok {
			if mapped, ok := paramAlias[alias]; ok {
				alias = mapped
			}
		}
		importPath, ok := imports[alias]
		if !ok || modulePath == "" || !strings.HasPrefix(importPath, modulePath) {
			return "", false // stdlib or third-party: not in this workspace
		}
		return importPath + "::" + item.name, true
	}

	resolve := func(names []string, directory string) map[string]protocol.CalleeRef {
		found := map[string]protocol.CalleeRef{}
		want := map[string]bool{}
		for _, name := range names {
			want[name] = true
		}
		entries, readErr := os.ReadDir(directory)
		if readErr != nil {
			return found
		}
		for _, entry := range entries {
			name := entry.Name()
			if entry.IsDir() || !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") {
				continue
			}
			info, statErr := entry.Info()
			if statErr != nil || info.Size() > 512*1024 {
				continue
			}
			full := filepath.Join(directory, name)
			src, readFileErr := os.ReadFile(full)
			if readFileErr != nil {
				continue
			}
			fileSet := token.NewFileSet()
			parsed, parseErr := parser.ParseFile(fileSet, full, src, parser.SkipObjectResolution)
			if parseErr != nil {
				continue
			}
			display := full
			if root != "" {
				if rel, relErr := filepath.Rel(root, full); relErr == nil && !strings.HasPrefix(rel, "..") {
					display = filepath.ToSlash(rel)
				}
			}
			for _, decl := range parsed.Decls {
				fn, ok := decl.(*ast.FuncDecl)
				if !ok || fn.Name == nil || !want[fn.Name.Name] {
					continue
				}
				if _, exists := found[fn.Name.Name]; exists {
					continue
				}
				found[fn.Name.Name] = protocol.CalleeRef{
					Name: fn.Name.Name,
					File: display,
					Line: fileSet.Position(fn.Pos()).Line,
				}
			}
		}
		return found
	}

	localNames := make([]string, 0, len(order))
	byImport := map[string][]string{}
	for _, item := range order {
		key, ok := keyFor(item)
		if !ok {
			continue
		}
		if item.receiver == "" {
			localNames = append(localNames, item.name)
			continue
		}
		importPath := strings.SplitN(key, "::", 2)[0]
		byImport[importPath] = append(byImport[importPath], item.name)
	}

	resolved := map[string]protocol.CalleeRef{}
	for name, ref := range resolve(localNames, dir) {
		resolved["."+name] = ref
	}
	for importPath, names := range byImport {
		suffix := strings.TrimPrefix(strings.TrimPrefix(importPath, modulePath), "/")
		directory := filepath.Join(root, filepath.FromSlash(suffix))
		for name, ref := range resolve(names, directory) {
			resolved[importPath+"::"+name] = ref
		}
	}

	refs := make([]protocol.CalleeRef, 0, 8)
	for _, item := range order {
		key, ok := keyFor(item)
		if !ok {
			continue
		}
		if ref, ok := resolved[key]; ok {
			refs = append(refs, ref)
			if len(refs) >= 8 {
				break
			}
		}
	}
	if len(refs) == 0 {
		return nil
	}
	return refs
}

// modulePathOf reads the module path from <root>/go.mod; "" when absent.
func modulePathOf(root string) string {
	if root == "" {
		return ""
	}
	src, err := os.ReadFile(filepath.Join(root, "go.mod"))
	if err != nil {
		return ""
	}
	for _, line := range strings.Split(string(src), "\n") {
		line = strings.TrimSpace(line)
		if strings.HasPrefix(line, "module ") {
			return strings.TrimSpace(strings.TrimPrefix(line, "module "))
		}
	}
	return ""
}
