package oumv

import (
	"context"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// §3 (wire 1.6.0) cooperative cancellation.
//
// The runtime advertises sessions.cancel, so it tracks the requests that are
// observably in flight. oumv/cancel marks the entry and cancels its context (a
// running build's child is killed by exec.CommandContext); the cancelled request
// then answers -32008 with data.reason="cancelled". An unknown requestId stays a
// result — cancellation is best-effort and never an error.

// cancelHistoryTTL keeps a finished requestId known long enough for a late cancel
// to answer finished:true instead of pretending the id never existed.
const cancelHistoryTTL = 60 * time.Second

type inFlightRequest struct {
	requestID string
	sessionID string
	cancelled atomic.Bool
	cancelMu  sync.Mutex
	cancel    context.CancelFunc
}

func (e *inFlightRequest) setCancel(cancel context.CancelFunc) {
	if e == nil || cancel == nil {
		return
	}
	e.cancelMu.Lock()
	e.cancel = cancel
	alreadyCancelled := e.cancelled.Load()
	e.cancelMu.Unlock()
	// A cancel that arrived before the context existed still stops the work.
	if alreadyCancelled {
		cancel()
	}
}

func (e *inFlightRequest) markCancelled() {
	if e == nil {
		return
	}
	e.cancelled.Store(true)
	e.cancelMu.Lock()
	cancel := e.cancel
	e.cancelMu.Unlock()
	if cancel != nil {
		cancel()
	}
}

func cancelKey(sessionID, requestID string) string {
	return sessionID + "\x00" + requestID
}

// beginRequest registers an executing request. A request without a requestId is
// not addressable, so it is not tracked. Registration is idempotent: the
// transport registers a frame before dispatch, and a build or verify that also
// calls beginRequest (directly, without a transport) reuses that entry.
func (r *Runtime) beginRequest(sessionID, requestID string) *inFlightRequest {
	requestID = strings.TrimSpace(requestID)
	if requestID == "" {
		return nil
	}
	key := cancelKey(sessionID, requestID)
	r.cancelMu.Lock()
	r.pruneCancelsLocked()
	if existing, ok := r.inFlight[key]; ok {
		r.lastBySession[sessionID] = requestID
		r.cancelMu.Unlock()
		return existing
	}
	entry := &inFlightRequest{requestID: requestID, sessionID: sessionID}
	r.inFlight[key] = entry
	r.lastBySession[sessionID] = requestID
	r.cancelMu.Unlock()
	return entry
}

// TrackRequest registers a request the dispatcher accepted and returns a
// function that marks it finished. The transport calls this before dispatch so
// a concurrent cancel can reach the request while it is still executing.
func (r *Runtime) TrackRequest(sessionID, requestID string) func() {
	entry := r.beginRequest(sessionID, requestID)
	if entry == nil {
		return nil
	}
	return func() { r.endRequest(entry) }
}

// endRequest marks the request finished; a later cancel reports finished:true.
func (r *Runtime) endRequest(entry *inFlightRequest) {
	if entry == nil {
		return
	}
	key := cancelKey(entry.sessionID, entry.requestID)
	r.cancelMu.Lock()
	if r.inFlight[key] == entry {
		delete(r.inFlight, key)
		r.cancelHistory[key] = time.Now()
	}
	if r.lastBySession[entry.sessionID] == entry.requestID {
		delete(r.lastBySession, entry.sessionID)
	}
	r.pruneCancelsLocked()
	r.cancelMu.Unlock()
}

// hasInFlight reports whether the request is currently registered (the test
// hook for "the build started"); cancelRequested additionally requires the mark.
func (r *Runtime) hasInFlight(sessionID, requestID string) bool {
	requestID = strings.TrimSpace(requestID)
	if requestID == "" {
		return false
	}
	r.cancelMu.Lock()
	_, ok := r.inFlight[cancelKey(sessionID, requestID)]
	r.cancelMu.Unlock()
	return ok
}

// cancelRequested reports whether the caller's request was cancelled.
func (r *Runtime) cancelRequested(sessionID, requestID string) bool {
	requestID = strings.TrimSpace(requestID)
	if requestID == "" {
		return false
	}
	r.cancelMu.Lock()
	entry := r.inFlight[cancelKey(sessionID, requestID)]
	r.cancelMu.Unlock()
	return entry != nil && entry.cancelled.Load()
}

func (r *Runtime) pruneCancelsLocked() {
	cutoff := time.Now().Add(-cancelHistoryTTL)
	for key, finishedAt := range r.cancelHistory {
		if finishedAt.Before(cutoff) {
			delete(r.cancelHistory, key)
		}
	}
}

// Cancel implements oumv/cancel (§3): best-effort, and an unknown id is a result.
func (r *Runtime) Cancel(_ context.Context, params *protocol.CancelParams) (*protocol.CancelResult, *protocol.OumvError) {
	if params == nil {
		return nil, protocol.NewValidationFailedError(
			"VALIDATION_FAILED: requestId is required (or target=\"last\")",
			map[string]string{"reason": "request_id_required"},
		)
	}
	sessionID := params.SessionID
	requestID := strings.TrimSpace(params.RequestID)
	targetLast := strings.EqualFold(strings.TrimSpace(params.Target), "last")
	if requestID == "" && !targetLast {
		return nil, protocol.NewValidationFailedError(
			"VALIDATION_FAILED: requestId is required (or target=\"last\")",
			map[string]string{"reason": "request_id_required"},
		)
	}

	r.cancelMu.Lock()
	defer r.cancelMu.Unlock()
	r.pruneCancelsLocked()

	effective := requestID
	if effective == "" {
		effective = r.lastBySession[sessionID]
	}
	if effective == "" {
		return &protocol.CancelResult{Cancelled: false, Finished: true}, nil
	}
	if entry, ok := r.inFlight[cancelKey(sessionID, effective)]; ok {
		entry.markCancelled()
		return &protocol.CancelResult{Cancelled: true, RequestID: effective}, nil
	}
	if _, ok := r.cancelHistory[cancelKey(sessionID, effective)]; ok {
		return &protocol.CancelResult{Cancelled: false, RequestID: effective, Finished: true}, nil
	}
	return &protocol.CancelResult{Cancelled: false, RequestID: effective}, nil
}
