package oumv

import (
	"context"
	"testing"
	"time"

	"github.com/tokensafe-dev/tokensafe-backend/go/pkg/protocol"
)

// §3 (wire 1.6.0): the runtime advertises sessions.cancel, so a build it is
// actually waiting on must be interruptible. Before this, Cancel returned a
// canned `cancelled: false` and the build ran to completion.
func TestCancelStopsAnInFlightBuild(t *testing.T) {
	rt := newTestRuntime(t, nil)
	rt.config.BuildCommand = "sleep 5"

	type outcome struct {
		result *protocol.BuildResult
		err    *protocol.OumvError
	}
	done := make(chan outcome, 1)
	go func() {
		result, err := rt.Build(context.Background(), &protocol.BuildParams{
			SessionID: "sess-cancel",
			RequestID: "op-1",
		})
		done <- outcome{result: result, err: err}
	}()

	// Wait for the build to register itself before cancelling it.
	deadline := time.Now().Add(3 * time.Second)
	for !rt.hasInFlight("sess-cancel", "op-1") {
		if time.Now().After(deadline) {
			t.Fatal("build never registered as in-flight")
		}
		time.Sleep(5 * time.Millisecond)
	}

	cancel, cancelErr := rt.Cancel(context.Background(), &protocol.CancelParams{
		SessionID: "sess-cancel",
		RequestID: "op-1",
	})
	if cancelErr != nil {
		t.Fatalf("cancel: %+v", cancelErr)
	}
	if !cancel.Cancelled || cancel.RequestID != "op-1" {
		t.Fatalf("cancel result = %+v, want cancelled op-1", cancel)
	}

	select {
	case got := <-done:
		if got.err == nil || got.err.Code != protocol.ErrRuntimeUnavailable {
			t.Fatalf("build outcome = %+v, want -32008", got)
		}
		data, _ := got.err.Data.(map[string]string)
		if data["reason"] != "cancelled" {
			t.Fatalf("build reason = %q, want cancelled", data["reason"])
		}
	case <-time.After(5 * time.Second):
		t.Fatal("cancelled build did not return")
	}
}

// An unknown id is a result (§3: best-effort, never an error); a finished id
// reports finished so a client can tell "too late" from "never existed".
func TestCancelUnknownAndFinishedAreResults(t *testing.T) {
	rt := newTestRuntime(t, nil)
	rt.config.BuildCommand = "true"

	unknown, err := rt.Cancel(context.Background(), &protocol.CancelParams{
		SessionID: "sess-1",
		RequestID: "never-started",
	})
	if err != nil {
		t.Fatalf("unknown cancel: %+v", err)
	}
	if unknown.Cancelled || unknown.Finished || unknown.RequestID != "never-started" {
		t.Fatalf("unknown result = %+v", unknown)
	}

	if _, buildErr := rt.Build(context.Background(), &protocol.BuildParams{
		SessionID: "sess-1",
		RequestID: "op-done",
	}); buildErr != nil {
		t.Fatalf("build: %+v", buildErr)
	}

	late, err := rt.Cancel(context.Background(), &protocol.CancelParams{
		SessionID: "sess-1",
		RequestID: "op-done",
	})
	if err != nil {
		t.Fatalf("late cancel: %+v", err)
	}
	if late.Cancelled || !late.Finished || late.RequestID != "op-done" {
		t.Fatalf("late result = %+v, want finished", late)
	}
}

func TestCancelTargetLastAndMissingID(t *testing.T) {
	rt := newTestRuntime(t, nil)

	last, err := rt.Cancel(context.Background(), &protocol.CancelParams{
		SessionID: "sess-2",
		Target:    "last",
	})
	if err != nil {
		t.Fatalf("target last: %+v", err)
	}
	if last.Cancelled || !last.Finished {
		t.Fatalf("target last = %+v, want cancelled:false finished:true", last)
	}

	_, err = rt.Cancel(context.Background(), &protocol.CancelParams{SessionID: "sess-2"})
	if err == nil || err.Code != protocol.ErrValidationFailed {
		t.Fatalf("missing id error = %+v, want -32011", err)
	}
}
