# OUMV agent matrix v7 — Go and React, measured (wire 1.7.0)

> Generated from the run artifact by `render_agent_matrix.py` — do not edit by hand.
> Every token and cost number comes from the provider's `usage` payload and a real
> 12-assertion oracle re-run after every agent step. No replay, no estimates.

## Method

| | |
| :--- | :--- |
| Model | `deepseek-chat`, temperature 0 |
| Runs | 5 per task per arm (45 sessions, $0.1126 spent) |
| Harness commit | `6ec018c1` |
| Oracle | `go test ./benchmark -run TestGroundTruthOracleVanilla` (12 assertions), after every step |
| Sandbox | throwaway copy of `tokensafe-backend/go` with one deliberate regression per task, plus 200 generated service files |
| Arms | `baseline` file/command tools; `tokensafe` the product's MCP server; `oumv` the shipped Go adapter |

`tokensafe` runs the product's own loop: `smart_read_file(endpoint="POST /api/…")` in one
call (route → handler body + path + line range + version, plus its cross-file callees), then
`apply_edits` with the hunk and inline `verify="auto"`, so the edit and its test verdict come
back in one call. `oumv` runs `observe L3` on the endpoint target (handler source + path +
`startLine`/`endLine` + sha256 OCC version + `calls`: the same-package declarations it calls)
→ `applyEdit mode=patch` with the hunk and an inline `verify` probe → the oracle.

## Results

| Arm | Runs | Solved | Mean steps (min–max) | Mean input (cache-hit share) | Mean output | Output / call | Output / solved | Reasoning / call | Cost/run |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 15 | 15/15 | 5.9 (5–8) | 32,231 (84%) | 1,712 | 288.6 | 1,712.4 | 0.0 | $0.0051 |
| `tokensafe` | 15 | 15/15 | 3.1 (3–4) | 8,240 (88%) | 401 | 130.7 | 400.8 | 0.0 | $0.0012 |
| `oumv` | 15 | 15/15 | 2.7 (2–3) | 6,712 (85%) | 433 | 162.4 | 433.1 | 0.0 | $0.0011 |

**tokensafe vs baseline:** -74.4% input, -76.4% cost, -48.3% steps.
**oumv vs baseline:** -79.2% input, -77.8% cost, -55.1% steps.

### Per task (means)

| Task | baseline input | tokensafe input | oumv input | baseline output | tokensafe output | oumv output | baseline steps | tokensafe steps | oumv steps |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `product-create-status` | 26,800 | 7,912 | 4,527 | 1,634 | 422 | 347 | 5.4 | 3.2 | 2.0 |
| `order-conflict-status` | 33,218 | 8,907 | 8,181 | 1,699 | 395 | 448 | 5.8 | 3.0 | 3.0 |
| `product-validation-status` | 36,673 | 7,900 | 7,427 | 1,805 | 385 | 504 | 6.6 | 3.0 | 3.0 |

### Output tokens: the mutation unit

`oumv` emits 433 output tokens per run against `tokensafe`'s 401 (1.08x), so `tokensafe` writes less per fix. Both arms send a hunk rather than a file: `applyEdit mode=patch` under OCC on the protocol side, `apply_edits` with an exact target snippet on the product side. What is left is how much the model must emit to place the edit — the hunk plus its target, and on a rejected edit the retry.

Input is the other half: `oumv` gets the handler, its path and its OCC version from one `observe L3`, and `tokensafe` gets the same from one `smart_read_file(endpoint=…)`. Both arms now resolve an endpoint in a single call, which is the change wave 3 measured.


## React target (measured)

> `deepseek-chat` · 5 runs per task per arm · 45 sessions · $0.0988 spent · harness commit `677664a2`

The same arms run a TaskManager sandbox (store + component) whose 12-assertion oracle is re-run after every step. The sandbox declares that oracle as its `npm test`, so `verify="auto"` returns a real verdict, and the frontend OUMV controller is the shipped one (wire 1.7.0; headless mode, so it advertises no inline verify and its prompt falls back to `run_command`).

| Arm | Runs | Solved | Mean steps (min–max) | Mean input (cache-hit share) | Mean output | Output / call | Output / solved | Reasoning / call | Cost/run |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 15 | 15/15 | 4.9 (4–6) | 18,396 (92%) | 1,591 | 322.4 | 1,590.7 | 0.0 | $0.0033 |
| `tokensafe` | 15 | 15/15 | 4.3 (3–6) | 11,971 (89%) | 507 | 117.1 | 507.3 | 0.0 | $0.0017 |
| `oumv` | 15 | 15/15 | 4.2 (3–6) | 9,814 (90%) | 642 | 152.9 | 642.3 | 0.0 | $0.0016 |

**`tokensafe` vs baseline:** -34.9% input, -50.4% cost, -12.2% steps.
**`oumv` vs baseline:** -46.7% input, -52.7% cost, -14.9% steps.

### React per task (means)

| Task | baseline input | tokensafe input | oumv input | baseline output | tokensafe output | oumv output | baseline steps | tokensafe steps | oumv steps |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `search-filter` | 20,198 | 14,236 | 10,542 | 1,597 | 619 | 570 | 5.2 | 5.0 | 4.4 |
| `optimistic-rollback` | 18,272 | 14,265 | 12,627 | 1,600 | 517 | 929 | 5.0 | 4.8 | 5.2 |
| `saving-indicator` | 16,717 | 7,414 | 6,273 | 1,575 | 385 | 428 | 4.6 | 3.2 | 3.0 |

## Limits

- One model (`deepseek-chat`, temperature 0), one vendor, 3 tasks, 5 runs per cell: the min–max step range in the table is the honest spread.
- The target is the module plus 200 generated service files: wider than the 69-file sandbox of matrix v4, still shallower than a real monorepo, so the discovery saving here is a floor, not a ceiling.
- Every advertised tool schema is re-sent in every request; the three arms do not declare
  the same number of tools, and that difference is part of what is measured.
- `oumv` needs the handler source in context to choose its hunk (`observe L3` hands it over,
  with the same-package callee list), and the inline `verify` probe starts a fresh app per call
  by design; the stateful task is confirmed with the oracle in all three arms.
- One model alias per report: `deepseek-chat` can change under the same name, so compare arms
  inside one report, never across reports. The min–max step range is the error bar at this n.

## Artifacts

- `go/benchmark/runs/matrix-v7-big.json`
- `go/benchmark/runs/matrix-v7-react.json`
