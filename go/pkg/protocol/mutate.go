package protocol

// GetSourceParams defines the request payload for `oumv/getSource`.
type GetSourceParams struct {
	Symbol string `json:"symbol"`
	Path   string `json:"path,omitempty"`
	// StartLine/EndLine return a 1-based inclusive window (spec §4.3, wire 1.3.0).
	// EndLine past EOF is clamped; Version is always the whole file's hash.
	StartLine int `json:"startLine,omitempty"`
	EndLine   int `json:"endLine,omitempty"`
	// IfVersion is the dedup pointer: when the file still has this version the
	// response is {path, version, unchanged:true} and carries no source.
	IfVersion string `json:"ifVersion,omitempty"`
}

// GetSourceResult defines the response payload for `oumv/getSource`.
type GetSourceResult struct {
	Symbol    string `json:"symbol,omitempty"`
	Path      string `json:"path"`
	Source    string `json:"source,omitempty"`
	Unchanged bool   `json:"unchanged,omitempty"`
	Version   string `json:"version"` // "sha256:..." of the whole file
	StartLine int    `json:"startLine,omitempty"`
	EndLine   int    `json:"endLine,omitempty"`
}

// PatchHunk is one exact-snippet splice for `applyEdit mode="patch"` (spec §4.3).
type PatchHunk struct {
	Target      string `json:"target"`
	Replacement string `json:"replacement"`
	StartLine   int    `json:"startLine,omitempty"`
	EndLine     int    `json:"endLine,omitempty"`
	ReplaceAll  bool   `json:"replaceAll,omitempty"`
}

// ApplyEditParams defines the request payload for `oumv/applyEdit`.
type ApplyEditParams struct {
	Symbol          string `json:"symbol"`
	Path            string `json:"path"`
	Replacement     string `json:"replacement"`
	ExpectedVersion string `json:"expectedVersion"` // "sha256:..." (mandatory for replace)
	// §2.1/§3 correlation & idempotency (wire 1.6.0); advisory, never required.
	SessionID      string `json:"sessionId,omitempty"`
	RequestID      string `json:"requestId,omitempty"`
	TimeoutMs      int    `json:"timeoutMs,omitempty"`
	IdempotencyKey string `json:"idempotencyKey,omitempty"`
	// Mode is "replace" (default) or "create"; create forbids expectedVersion and
	// refuses to overwrite an existing file (spec §4.3).
	Mode string `json:"mode,omitempty"`
	// RenameTo is the destination for mode="rename" (jail-checked, must not exist).
	RenameTo string `json:"renameTo,omitempty"`
	// Hunks carries exact-snippet splices for mode="patch" (wire 1.3.0).
	Hunks []PatchHunk `json:"hunks,omitempty"`
	// Edits turns the request into a multi-file atomic batch (wire 1.5.0): the
	// top-level fields above are ignored and one per-item result is returned.
	Edits []ApplyEditBatchItem `json:"edits,omitempty"`
	// Verify is the optional inline verification request (wire 1.7.0, spec §4.3):
	// the same object as `oumv/verify`. It runs in the same process after the edit
	// is written. A failed or errored verification never rolls the edit back.
	Verify *VerifyParams `json:"verify,omitempty"`
}

// ApplyEditBatchItem is one file of a multi-file atomic request (wire 1.5.0).
type ApplyEditBatchItem struct {
	Path string `json:"path"`
	// Mode is "replace" (default), "create" or "patch"; the single-file modes
	// symbol/delete/rename are -32006 inside a batch.
	Mode            string      `json:"mode,omitempty"`
	ExpectedVersion string      `json:"expectedVersion,omitempty"`
	Replacement     string      `json:"replacement,omitempty"`
	Hunks           []PatchHunk `json:"hunks,omitempty"`
	// Symbol and RenameTo are NOT valid in a batch (the single-file modes answer
	// -32006). They are decoded only so a request that carries one without a mode
	// is refused (mode_required_with_*) instead of silently becoming a whole-file
	// replace after the field was dropped.
	Symbol   string `json:"symbol,omitempty"`
	RenameTo string `json:"renameTo,omitempty"`
}

// ApplyEditBatchResultItem reports one applied file of a batch, in request order.
type ApplyEditBatchResultItem struct {
	Path         string `json:"path"`
	NewVersion   string `json:"newVersion"`
	Created      bool   `json:"created,omitempty"`
	HunksApplied int    `json:"hunksApplied,omitempty"`
}

// SyntaxCheck reports the pre-flight guard outcome (spec §4.3).
type SyntaxCheck struct {
	Status string `json:"status"` // "passed" | "skipped" | "failed"
	Tool   string `json:"tool,omitempty"`
	Error  string `json:"error,omitempty"`
}

// HunkRelocation reports a hunk whose target was absent from the declared
// startLine/endLine window but occurred exactly once in the file: the edit was
// applied at that occurrence and the move is reported, never silent (wire 1.7.x).
type HunkRelocation struct {
	Hunk          int `json:"hunk"`
	DeclaredStart int `json:"declaredStart,omitempty"`
	DeclaredEnd   int `json:"declaredEnd,omitempty"`
	ActualLine    int `json:"actualLine"`
}

// ApplyEditResult defines the response payload for `oumv/applyEdit`.
// Diagnostics (success/linesChanged/message) stay in-process: the wire carries the
// canonical fields only, and deprecated aliases are accepted but never emitted.
type ApplyEditResult struct {
	Status       string       `json:"status"` // "APPLIED" | "CURRENT"
	Path         string       `json:"path,omitempty"`
	Symbol       string       `json:"symbol,omitempty"`
	NewVersion   string       `json:"newVersion,omitempty"`
	SyntaxCheck  *SyntaxCheck `json:"syntaxCheck,omitempty"`
	BackupPath   string       `json:"backupPath,omitempty"`
	RollbackHint string       `json:"rollbackHint,omitempty"`

	Created      bool   `json:"created,omitempty"`
	Deleted      bool   `json:"deleted,omitempty"`
	NewPath      string `json:"newPath,omitempty"`
	HunksApplied int `json:"hunksApplied,omitempty"`
	// Relocated names the hunks whose window missed but whose target was unique
	// in the file: the edit applied there and the caller learns where.
	Relocated []HunkRelocation `json:"relocated,omitempty"`
	// Edits carries the per-file results of a batch (wire 1.5.0).
	Edits []ApplyEditBatchResultItem `json:"edits,omitempty"`
	// Verify is the inline verification result (wire 1.7.0); VerifyError is the
	// verification dispatch failure. Exactly one of them can be set on an edit that
	// applied, and neither is a reason to roll the edit back.
	Verify      *VerifyResult `json:"verify,omitempty"`
	VerifyError *OumvError    `json:"verifyError,omitempty"`

	Success      bool   `json:"-"`
	LinesChanged int    `json:"-"`
	Message      string `json:"-"`
}
