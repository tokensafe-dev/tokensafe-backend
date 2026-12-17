# OUMV agent matrix v8 — Go and React, measured (wire 1.11.0)

> Generated from the run artifact by `render_agent_matrix.py` — do not edit by hand.
> Every token and cost number comes from the provider's `usage` payload and a real
> 12-assertion oracle re-run after every agent step. No replay, no estimates.

## Method

| | |
| :--- | :--- |
| Model | `deepseek-chat`, temperature 0 |
| Runs | 5 per task per arm (75 sessions, $0.3354 spent) |
| Harness commit | `503d7914` + uncommitted changes |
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
| `baseline` | 25 | 18/25 | 8.2 (4–14) | 82,647 (89%) | 1,633 | 199.2 | 1,890.3 | 0.0 | $0.0093 |
| `tokensafe` | 25 | 25/25 | 4.2 (3–8) | 22,032 (88%) | 501 | 118.1 | 500.6 | 0.0 | $0.0026 |
| `oumv` | 25 | 25/25 | 3.2 (2–6) | 9,007 (88%) | 547 | 168.9 | 547.1 | 0.0 | $0.0015 |

**tokensafe vs baseline:** -73.3% input, -71.9% cost, -48.3% steps.
**oumv vs baseline:** -89.1% input, -84.4% cost, -60.5% steps.

### Per task (means)

| Task | baseline input | tokensafe input | oumv input | baseline output | tokensafe output | oumv output | baseline steps | tokensafe steps | oumv steps |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `product-create-status` | 15,241 | 19,748 | 4,526 | 1,466 | 405 | 335 | 4.0 | 4.2 | 2.0 |
| `order-conflict-status` | 65,007 | 34,266 | 8,183 | 1,544 | 732 | 443 | 7.6 | 5.6 | 3.0 |
| `product-validation-status` | 33,700 | 15,886 | 7,429 | 1,608 | 434 | 498 | 6.0 | 3.4 | 3.0 |
| `product-price-validator` | 196,624 | 19,603 | 7,482 | 943 | 435 | 425 | 14.0 | 4.0 | 3.0 |
| `order-stock-validator` | 102,662 | 20,659 | 17,415 | 2,605 | 497 | 1,034 | 9.4 | 4.0 | 5.2 |

### Output tokens: the mutation unit

`oumv` emits 547 output tokens per run against `tokensafe`'s 501 (1.09x), so `tokensafe` writes less per fix. Both arms send a hunk rather than a file: `applyEdit mode=patch` under OCC on the protocol side, `apply_edits` with an exact target snippet on the product side. What is left is how much the model must emit to place the edit — the hunk plus its target, and on a rejected edit the retry.

Input is the other half: `oumv` gets the handler, its path and its OCC version from one `observe L3`, and `tokensafe` gets the same from one `smart_read_file(endpoint=…)`. Both arms now resolve an endpoint in a single call, which is the change wave 3 measured.


## React target (measured)

> `deepseek-chat` · 5 runs per task per arm · 45 sessions · $0.1132 spent · harness commit `619231d5`

The same arms run a TaskManager sandbox (store + component) whose 12-assertion oracle is re-run after every step. The sandbox declares that oracle as its `npm test`, so `verify="auto"` returns a real verdict, and the frontend OUMV controller is the shipped one (wire 1.11.0; headless mode, so it advertises no inline verify and its prompt falls back to `run_command`).

| Arm | Runs | Solved | Mean steps (min–max) | Mean input (cache-hit share) | Mean output | Output / call | Output / solved | Reasoning / call | Cost/run |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 15 | 15/15 | 5.1 (4–6) | 21,259 (88%) | 1,611 | 313.7 | 1,610.5 | 0.0 | $0.0038 |
| `tokensafe` | 15 | 15/15 | 4.9 (4–6) | 15,558 (85%) | 654 | 132.7 | 654.5 | 0.0 | $0.0023 |
| `oumv` | 15 | 15/15 | 3.9 (3–8) | 9,240 (88%) | 561 | 142.7 | 561.3 | 0.0 | $0.0015 |

**`tokensafe` vs baseline:** -26.8% input, -39.4% cost, -3.9% steps.
**`oumv` vs baseline:** -56.5% input, -60.8% cost, -23.4% steps.

### React per task (means)

| Task | baseline input | tokensafe input | oumv input | baseline output | tokensafe output | oumv output | baseline steps | tokensafe steps | oumv steps |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `search-filter` | 13,588 | 20,004 | 11,938 | 1,540 | 849 | 687 | 4.0 | 5.6 | 4.8 |
| `optimistic-rollback` | 25,839 | 13,048 | 9,513 | 1,629 | 546 | 619 | 6.0 | 4.6 | 4.0 |
| `saving-indicator` | 24,349 | 13,621 | 6,270 | 1,662 | 569 | 378 | 5.4 | 4.6 | 3.0 |

## Limits

- One model (`deepseek-chat`, temperature 0), one vendor, 5 tasks, 5 runs per cell: the min–max step range in the table is the honest spread.
- The target is the module plus 200 generated service files: wider than the 69-file sandbox of matrix v4, still shallower than a real monorepo, so the discovery saving here is a floor, not a ceiling.
- Every advertised tool schema is re-sent in every request; the three arms do not declare
  the same number of tools, and that difference is part of what is measured.
- `oumv` needs the handler source in context to choose its hunk (`observe L3` hands it over,
  with the same-package callee list), and the inline `verify` probe starts a fresh app per call
  by design; the stateful task is confirmed with the oracle in all three arms.
- One model alias per report: `deepseek-chat` can change under the same name, so compare arms
  inside one report, never across reports. The min–max step range is the error bar at this n.

## Artifacts

- `runs/matrix-v8-go.json`
- `runs/matrix-v8-react.json`
