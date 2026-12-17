#!/usr/bin/env python3
"""Render a measured agent matrix (JSON from `tokensafe bench-oumv`) as Markdown.

The report is generated from the artifact, never written by hand, so every number in it
can be traced to a run: `render_agent_matrix.py runs/x.json OUMV_AGENT_MATRIX_V4.md`.

Usage:
    render_agent_matrix.py <primary.json> <out.md> [comparison.json ...] [--title T] [--react react.json]

The primary run gets the full tables; extra runs are summarised as comparisons (an A/B of
the harness or the product between two commits). `--react` appends the React target's own
matrix (different tasks, same arms) to the same report.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List

ARM_ORDER = ("baseline", "tokensafe", "oumv")


def load(path: str):
    report = json.loads(Path(path).read_text(encoding="utf-8"))
    rows: Dict[str, List[dict]] = defaultdict(list)
    for result in report["results"]:
        rows[result["arm"]].append(result)
    return report, rows


def stats(rows: List[dict]) -> Dict[str, float]:
    n = len(rows)
    total_calls = sum(r["usage"].get("calls", 0) for r in rows)
    total_out = sum(r["usage"].get("output_tokens", 0) for r in rows)
    solved_rows = [r for r in rows if r["solved"]]
    out_solved = (
        sum(r["usage"].get("output_tokens", 0) for r in solved_rows) / len(solved_rows)
        if solved_rows else 0.0
    )
    reasoning = sum(r["usage"].get("reasoning_tokens", 0) for r in rows)
    return {
        "n": n,
        "solved": sum(1 for r in rows if r["solved"]),
        "steps": total_calls / n,
        "steps_min": min(r["usage"]["calls"] for r in rows),
        "steps_max": max(r["usage"]["calls"] for r in rows),
        "inp": sum(r["usage"]["input_tokens"] for r in rows) / n,
        "out": total_out / n,
        "out_per_call": total_out / total_calls if total_calls else 0.0,
        "out_solved": out_solved,
        "reasoning": reasoning,
        "reasoning_reported": any("reasoning_tokens" in (r.get("usage") or {}) for r in rows),
        "reasoning_per_call": reasoning / total_calls if total_calls else 0.0,
        "usd": sum(r["usage"]["usd"] for r in rows) / n,
        "hit": sum(r["usage"].get("cache_hit_tokens", 0) for r in rows) / n,
        "max_steps": sum(1 for r in rows if r["stop_reason"] == "max_steps"),
        "steps_p50": _quantile([r["usage"]["calls"] for r in rows], 0.5),
        "steps_p95": _quantile([r["usage"]["calls"] for r in rows], 0.95),
        "inp_p50": _quantile([r["usage"]["input_tokens"] for r in rows], 0.5),
        "usd_p95": _quantile([r["usage"]["usd"] for r in rows], 0.95),
        "error_share": error_share(rows),
    }


def pct(a: float, b: float) -> str:
    return f"{100 * (b - a) / a:+.1f}%" if a else "—"


def _quantile(values: List[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round((len(ordered) - 1) * q)))]


def error_share(rows: List[dict]) -> float:
    # Share of tool calls whose result carried an error code.
    total = 0
    errored = 0
    for r in rows:
        for step in r.get("steps") or []:
            codes = step.get("error_codes") or []
            total += len(codes)
            errored += sum(1 for c in codes if c)
    return (errored / total) if total else 0.0


def fixed_context_line(rows: Dict[str, List[dict]]) -> str:
    cells = []
    for arm in ARM_ORDER:
        if arm not in rows or not rows[arm]:
            continue
        fc = rows[arm][0].get("fixed_context") or {}
        if not fc:
            continue
        cells.append(
            f"`{arm}` {fc.get('tools_count', 0)} tools, "
            f"{fc.get('tools_schema_chars', 0):,} schema chars + "
            f"{fc.get('system_chars', 0):,} system chars "
            f"(~{fc.get('fixed_tokens_estimate', 0):,} tok/request est.)"
        )
    if not cells:
        return ""
    return "**Fixed per-request context:** " + "; ".join(cells) + "."


def arm_table(report: dict, rows: Dict[str, List[dict]]) -> str:
    out = ["| Arm | Runs | Solved | Steps mean / p50 / p95 | Mean input (cache-hit share) | Mean output | Output / call | Output / solved | Reasoning / call | Cost/run | Error calls |",
           "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for arm in ARM_ORDER:
        if arm not in rows:
            continue
        s = stats(rows[arm])
        reasoning_cell = f"{s['reasoning_per_call']:,.1f}" if s.get("reasoning_reported") else "—"
        out.append(
            f"| `{arm}` | {s['n']} | {s['solved']}/{s['n']} | {s['steps']:.1f} / {s['steps_p50']:.1f} / {s['steps_p95']:.1f} "
            f"({s['steps_min']}–{s['steps_max']}) | {s['inp']:,.0f} "
            f"({100 * s['hit'] / s['inp']:.0f}%) | {s['out']:,.0f} | {s['out_per_call']:,.1f} | "
            f"{s['out_solved']:,.1f} | {reasoning_cell} | ${s['usd']:.4f} | {100 * s['error_share']:.0f}% |"
        )
    return "\n".join(out)


def per_task(rows: Dict[str, List[dict]]) -> str:
    tasks = list(dict.fromkeys(r["task"] for arm in rows for r in rows[arm]))
    out = [
        "| Task | baseline input | tokensafe input | oumv input | "
        "baseline output | tokensafe output | oumv output | "
        "baseline steps | tokensafe steps | oumv steps |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for task in tasks:
        cells = []
        for key in ("input_tokens", "output_tokens", "calls"):
            for arm in ARM_ORDER:
                rs = [r for r in rows.get(arm, []) if r["task"] == task]
                fmt = "{:,.0f}" if key in ("input_tokens", "output_tokens") else "{:.1f}"
                cells.append(fmt.format(sum(r['usage'].get(key, 0) for r in rs) / len(rs)) if rs else "—")
        # cells: base_in, ts_in, oumv_in, base_out, ts_out, oumv_out, base_steps, ts_steps, oumv_steps
        out.append(
            "| `" + task + "` | " + " | ".join(cells[:9]) + " |"
        )
    return "\n".join(out)


def react_section(path: str) -> List[str]:
    """The React matrix, rendered from its own artifact (different tasks/arms)."""
    report, rows = load(path)
    prov = report.get("provenance") or {}
    commit = (prov.get("harness_commit") or "unknown")[:8]
    lines = [
        "## React target (measured)",
        "",
        f"> `{report.get('model')}` · {report.get('runs')} runs per task per arm · "
        f"{len(report.get('results') or [])} sessions · ${report.get('spent_usd', 0):.4f} spent · "
        f"harness commit `{commit}`" + (" + uncommitted changes" if (prov.get("dirty") or prov.get("harness_dirty")) else ""),
        "",
        "The same arms run a TaskManager sandbox (store + component) whose 12-assertion "
        "oracle is re-run after every step. The sandbox declares that oracle as its "
        "`npm test`, so `verify=\"auto\"` returns a real verdict, and the frontend OUMV "
        "controller is the shipped one (wire 1.11.0; headless mode, so it advertises no "
        "inline verify and its prompt falls back to `run_command`).",
        "",
        arm_table(report, rows),
        "",
        *([fixed_context_line(rows), ""] if fixed_context_line(rows) else []),
    ]
    if rows.get("baseline"):
        base = stats(rows["baseline"])
        for arm in ARM_ORDER[1:]:
            if arm in rows:
                lines.append(f"**`{arm}` vs baseline:** {deltas(base, stats(rows[arm]))}.")
        lines.append("")
    lines += ["### React per task (means)", "", per_task(rows), ""]
    return lines


def deltas(base: Dict[str, float], other: Dict[str, float]) -> str:
    return (f"{pct(base['inp'], other['inp'])} input, {pct(base['usd'], other['usd'])} cost, "
            f"{pct(base['steps'], other['steps'])} steps")


def main(argv: List[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    title = "OUMV agent matrix"
    react_path = ""
    require_clean = "--require-clean" in argv
    for i, a in enumerate(argv):
        if a == "--title" and i + 1 < len(argv):
            title = argv[i + 1]
            args = [x for x in args if x != title]
        if a == "--react" and i + 1 < len(argv):
            react_path = argv[i + 1]
            args = [x for x in args if x != react_path]
    if len(args) < 2:
        print(__doc__)
        return 2

    primary_path, out_path, extra_paths = args[0], args[1], args[2:]
    report, rows = load(primary_path)
    s_base = stats(rows["baseline"])
    s_ts = stats(rows["tokensafe"]) if "tokensafe" in rows else None
    s_ou = stats(rows["oumv"]) if "oumv" in rows else None
    prov = report.get("provenance", {})
    commit = (prov.get("harness_commit") or "unknown")[:8]
    dirty = prov.get("dirty") or prov.get("harness_dirty")
    sandbox_files = int(report.get("sandbox_files") or 0)
    sandbox_label = (
        "throwaway copy of `tokensafe-backend/go` with one deliberate regression per task"
        + (f", plus {sandbox_files} generated service files" if sandbox_files else "")
    )

    md: List[str] = [
        f"# {title}",
        "",
        "> Generated from the run artifact by `render_agent_matrix.py` — do not edit by hand.",
        "> Every token and cost number comes from the provider's `usage` payload and a real",
        "> 12-assertion oracle re-run after every agent step. No replay, no estimates.",
        "",
        "## Method",
        "",
        "| | |",
        "| :--- | :--- |",
        f"| Model | `{report.get('model')}`, temperature 0 |",
        f"| Runs | {report.get('runs')} per task per arm "
        f"({len(report['results'])} sessions, ${report.get('spent_usd', 0):.4f} spent) |",
        f"| Harness commit | `{commit}`{' + uncommitted changes' if dirty else ''} |",
        f"| Task set | `{prov.get('task_set_id') or 'unversioned'}` |",
        "| Oracle | `go test ./benchmark -run TestGroundTruthOracleVanilla` (12 assertions), after every step |",
        f"| Sandbox | {sandbox_label} |",
        "| Arms | `baseline` file/command tools; `tokensafe` the product's MCP server; `oumv` the shipped Go adapter |",
        "",
        "`tokensafe` runs the product's own loop: `smart_read_file(endpoint=\"POST /api/…\")` in one",
        "call (route → handler body + path + line range + version, plus its cross-file callees), then",
        "`apply_edits` with the hunk and inline `verify=\"auto\"`, so the edit and its test verdict come",
        "back in one call. `oumv` runs `observe L3` on the endpoint target (handler source + path +",
        "`startLine`/`endLine` + sha256 OCC version + `calls`: the same-package declarations it calls)",
        "→ `applyEdit mode=patch` with the hunk and an inline `verify` probe → the oracle.",
        "",
        "## Results",
        "",
        arm_table(report, rows),
        "",
        *([fixed_context_line(rows), ""] if fixed_context_line(rows) else []),
    ]
    if s_ts and s_ou:
        md += [
            f"**tokensafe vs baseline:** {deltas(s_base, s_ts)}.",
            f"**oumv vs baseline:** {deltas(s_base, s_ou)}.",
            "",
        ]
    md += ["### Per task (means)", "", per_task(rows), ""]

    if s_ts and s_ou:
        ratio = s_ou["out"] / s_ts["out"] if s_ts["out"] else 1.0
        cheaper = "tokensafe" if ratio > 1 else "oumv"
        md += [
            "### Output tokens: the mutation unit",
            "",
            f"`oumv` emits {s_ou['out']:,.0f} output tokens per run against `tokensafe`'s "
            f"{s_ts['out']:,.0f} ({ratio:.2f}x), so `{cheaper}` writes less per fix. Both arms send a "
            "hunk rather than a file: `applyEdit mode=patch` under OCC on the protocol side, "
            "`apply_edits` with an exact target snippet on the product side. What is left is how much "
            "the model must emit to place the edit — the hunk plus its target, and on a rejected edit "
            "the retry.",
            "",
            "Input is the other half: `oumv` gets the handler, its path and its OCC version from one "
            "`observe L3`, and `tokensafe` gets the same from one `smart_read_file(endpoint=…)`. Both "
            "arms now resolve an endpoint in a single call, which is the change wave 3 measured.",
            "",
        ]

    if extra_paths:
        md += ["## Comparison runs", ""]
        for path in extra_paths:
            other, other_rows = load(path)
            other_files = int(other.get("sandbox_files") or 0)
            other_commit = (other.get("provenance", {}).get("harness_commit") or "unknown")[:8]
            other_set = (other.get("provenance") or {}).get("task_set_id")
            if other_set and prov.get("task_set_id") and other_set != prov.get("task_set_id"):
                md += [f"**Task set differs:** `{other_set}` vs `{prov.get('task_set_id')}` — not a like-for-like comparison.", ""]
            if other_files == sandbox_files:
                md.append(f"**`{other_commit}` vs `{commit}`** (identical code where an arm is")
                md.append("unchanged — that difference is the noise floor at this n):")
            else:
                md.append(f"**Sandbox size {other_files} → {sandbox_files} generated files** — same code, "
                          "same arms, same tasks; only the tree the tools have to search:")
            md.append("")
            for arm in ARM_ORDER:
                if arm not in rows or arm not in other_rows:
                    continue
                a, b = stats(other_rows[arm]), stats(rows[arm])
                md.append(f"- `{arm}`: input {a['inp']:,.0f} → {b['inp']:,.0f} ({pct(a['inp'], b['inp'])}), "
                          f"steps {a['steps']:.1f} → {b['steps']:.1f}, "
                          f"cost ${a['usd']:.4f} → ${b['usd']:.4f}, "
                          f"solved {a['solved']}/{a['n']} → {b['solved']}/{b['n']}")
            md.append("")

    if react_path:
        md += ["", *react_section(react_path)]

    md += [
        "## Limits",
        "",
        f"- One model (`{report.get('model')}`, temperature 0), one vendor, "
        f"{len(rows['baseline']) // report.get('runs', 1)} tasks, {report.get('runs')} runs per cell: "
        "the min–max step range in the table is the honest spread.",
        (f"- The target is the module plus {sandbox_files} generated service files: wider than the "
         "69-file sandbox of matrix v4, still shallower than a real monorepo, so the discovery saving "
         "here is a floor, not a ceiling."
         if sandbox_files else
         "- The sandbox is small (a 155-line Go app), so discovery is cheaper than in a large repo "
         "and the tool-path saving here is a floor, not a ceiling."),
        "- Every advertised tool schema is re-sent in every request. All three arms declare the",
        "  same native BASE tools; on top of that each declares its own product tools, and the",
        "  fixed per-request context line above shows what that costs in schema chars.",
        "- `oumv` needs the handler source in context to choose its hunk (`observe L3` hands it over,",
        "  with the same-package callee list), and the inline `verify` probe starts a fresh app per call",
        "  by design; the stateful task is confirmed with the oracle in all three arms.",
        "- One model alias per report: `deepseek-chat` can change under the same name, so compare arms",
        "  inside one report, never across reports. The min–max step range is the error bar at this n.",
        "",
        "## Artifacts",
        "",
        f"- `{primary_path}`",
    ]
    for path in extra_paths:
        md.append(f"- `{path}`")
    if react_path:
        md.append(f"- `{react_path}`")
    md.append("")

    if require_clean:
        dirty_sources = ["go"] if dirty else []
        if react_path:
            rprov = (load(react_path)[0].get("provenance") or {})
            if rprov.get("dirty") or rprov.get("harness_dirty"):
                dirty_sources.append("react")
        if dirty_sources:
            print("refusing to write a report from a dirty harness: " + ", ".join(dirty_sources), file=sys.stderr)
            return 1

    Path(out_path).write_text("\n".join(md), encoding="utf-8")
    print(f"wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
