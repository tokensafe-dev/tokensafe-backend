#!/usr/bin/env python3
"""Renders the certification block in README.md from the committed reports.

`certification/*.json` is the source of truth: the adapter count, the fixture
version, the case count and every verdict shown in the README are derived from
it, so the prose cannot drift when fixtures or adapters change.

The block lives between these markers in README.md:

    <!-- certification:start -->
    <!-- certification:end -->

Usage:
  scripts/render_certification.py --write   regenerate the block
  scripts/render_certification.py --check   exit 1 when the block is stale
  scripts/render_certification.py --print   print the block

Exit code 0 means the README matches the reports. CI runs `--check`.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORTS = ROOT / "certification"
README = ROOT / "README.md"
START = "<!-- certification:start -->"
END = "<!-- certification:end -->"
BADGE_START = "<!-- certification-badge:start -->"
BADGE_END = "<!-- certification-badge:end -->"

FRAMEWORK = {
    "aspnetcore": "ASP.NET Core",
    "gin": "Gin",
    "chi": "chi",
    "net/http": "net/http",
    "fastapi": "FastAPI",
    "express": "Express",
    "fastify": "Fastify",
    "nextjs": "Next.js App Router",
    "elysia": "Elysia (Bun)",
    "spring": "Spring Boot",
    "laravel": "Laravel / Symfony",
    "starlette": "Starlette",
    "flask": "Flask (WSGI)",
    "django": "Django (WSGI)",
}
TRANSPORT = {
    "gin": "HTTP `POST /__oumv/rpc`",
    "chi": "HTTP `POST /__oumv/rpc`",
    "net/http": "HTTP `POST /__oumv/rpc`",
"aspnetcore": "ASP.NET Core `POST /__oumv/rpc`",
    "fastapi": "ASGI `POST /__oumv/rpc`",
    "express": "Node `POST /__oumv/rpc`",
    "fastify": "Node `POST /__oumv/rpc`",
    "nextjs": "Web `Request`/`Response` `POST /__oumv/rpc`",
    "elysia": "Bun `POST /__oumv/rpc` + SSE/WS",
    "spring": "JDK `POST /__oumv/rpc` + stdio",
    "laravel": "PHP `POST /__oumv/rpc` + stdio",
    "starlette": "ASGI `POST /__oumv/rpc`",
    "flask": "WSGI `POST /__oumv/rpc`",
    "django": "WSGI `POST /__oumv/rpc`",
}


def load_reports() -> list[tuple[str, dict]]:
    # `*-sim.json` files are profile evidence, not adapters: the Next browser
    # bridge certificate (spec §7.4) exercises the same adapter with a page
    # attached and is reproduced in CI, but it is not a twelfth stack.
    # `*-readonly.json` files are the §8.5 profile of an adapter already in the
    # table: they are rendered as read-only evidence, never as extra adapters.
    # `*-query-disabled.json` files are the §14.2 workspace-policy profile of the
    # same adapter and are rendered separately for the same reason.
    reports = [
        (path.name, json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(REPORTS.glob("*.json"))
        if not path.name.endswith("-sim.json")
        and not path.name.endswith("-readonly.json")
        and not path.name.endswith("-query-disabled.json")
        and not path.name.endswith("-production.json")
    ]
    if not reports:
        raise SystemExit(f"no committed reports in {REPORTS}")
    return reports


def load_policy_reports() -> list[tuple[str, dict]]:
    """§14.2 workspace-policy certificates (`*-query-disabled.json`)."""
    reports = [
        (path.name, json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(REPORTS.glob("*-query-disabled.json"))
    ]
    for name, report in reports:
        policy_cases = [c for c in report.get("cases", []) if c["id"].startswith("policy-")]
        failing = [c["id"] for c in report.get("cases", []) if c.get("status") != "passed"]
        if len(policy_cases) != 2:
            raise SystemExit(f"{name}: expected 2 policy cases, found {len(policy_cases)}")
        if failing:
            raise SystemExit(f"{name}: policy certificate has failing cases: {', '.join(failing)}")
    return reports


def load_readonly_reports() -> list[tuple[str, dict]]:
    """§8.5 read-only certificates (`*-readonly.json`), one per runtime profile."""
    reports = [
        (path.name, json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(REPORTS.glob("*-readonly.json"))
    ]
    for name, report in reports:
        read_only_cases = [c for c in report.get("cases", []) if c["id"].startswith("read-only-")]
        failing = [c["id"] for c in report.get("cases", []) if c.get("status") != "passed"]
        if len(read_only_cases) != 6:
            raise SystemExit(f"{name}: expected 6 read-only cases, found {len(read_only_cases)}")
        if failing:
            raise SystemExit(f"{name}: read-only certificate has failing cases: {', '.join(failing)}")
    return reports


def load_transport_reports() -> list[tuple[str, dict]]:
    """Optional-binding certificates (certification/transports/*.json)."""
    directory = REPORTS / "transports"
    if not directory.is_dir():
        return []
    return [
        (path.name, json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(directory.glob("*.json"))
    ]


def render(reports: list[tuple[str, dict]]) -> str:
    versions = {report.get("fixtureVersion") for _, report in reports}
    totals = {report.get("total") for _, report in reports}

    problems: list[str] = []
    # Profiles can be pinned to different fixture suites between releases (the
    # opt-in production/policy/Bun runs are re-executed separately). Render the
    # suite next to each certificate instead of refusing the whole block.
    versions_sorted = sorted(str(v) for v in versions if v is not None)
    # Totals may legitimately differ: capability cases run only for adapters that
    # advertise the claim. A Level 2 claim is legitimate when the gap is a named
    # case (a source-level adapter that does not boot the framework cannot record
    # live traces). A report below Level 2 is a broken claim and is refused.
    for name, report in reports:
        failing = [c["id"] for c in report.get("cases", []) if c.get("status") == "failed"]
        if report.get("failed") and not failing:
            problems.append(f"{name}: {report['failed']} failed case(s) without a case id")
        if report.get("attainedLevel", 0) < 2:
            problems.append(f"{name}: attained level {report.get('attainedLevel')} is below 2")
    if problems:
        raise SystemExit("cannot render a truthful block:\n  - " + "\n  - ".join(problems))

    version = versions_sorted[0] if len(versions_sorted) == 1 else ""
    total = min(totals)
    level3 = [(n, r) for n, r in reports if r.get("attainedLevel", 0) >= 3 and not r.get("failed")]
    source_level = [(n, r) for n, r in reports if (n, r) not in level3]

    if source_level:
        lead = (
            f"**{len(reports)} adapters certified against the language-neutral fixtures** "
            f"(`fixtureVersion` {', '.join(versions_sorted)}): {len(level3)} at Level 3 and {len(source_level)} "
            "source-level adapter(s) at Level 2 — each with its single L3 gap named below. "
            f"The smallest suite in the table is {total} cases: a runtime that advertises an optional "
            "capability also runs the case gated on it, and a runtime frozen on an older wire skips "
            "the newer-wire cases instead of failing them."
        )
    elif len(versions_sorted) == 1:
        lead = (
            f"**{len(reports)} adapters certified at Level 3** against {total} language-neutral "
            f"conformance fixtures (`fixtureVersion` {version}), each over the transport an agent "
            "actually uses."
        )
    else:
        lead = (
            f"**{len(reports)} adapters certified at Level 3** — {total} language-neutral cases "
            f"on `fixtureVersion` {', '.join(versions_sorted)} (the Fixtures column names each "
            "certificate's suite; opt-in profiles are re-run separately) over the transport an agent "
            "actually uses."
        )
    lines = [
        lead + " Generated from `certification/*.json` by `scripts/render_certification.py`; "
        "CI fails when this block or the header badge no longer matches the reports.",
        "",
    ]

    def table(rows: list[tuple[str, dict]]) -> list[str]:
        out = [
            "| Adapter | Framework | Transport exercised | Fixtures | Level | Cases | Report |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
        for name, report in rows:
            framework = report.get("framework", "?")
            out.append(
                f"| `{report.get('adapterName', Path(name).stem)}` "
                f"| {FRAMEWORK.get(framework, framework)} "
                f"| {TRANSPORT.get(framework, '—')} "
                f"| v{report.get('fixtureVersion', '?')} "
                f"| **{report['attainedLevel']}** "
                f"| {report['passed']}/{report['total']} "
                f"| [certification/{name}](certification/{name}) |"
            )
        return out

    lines += table(level3)
    if source_level:
        lines += [
            "",
            "Source-level adapters scan the framework's route declarations statically, apply OCC-checked "
            "edits and run a real verify command, but they do not boot the application — so they record no "
            "live request traces, `observe-l4-returns-recorded-traces` fails, and Level 3 is not claimed:",
            "",
        ]
        lines += table(source_level)
        gaps = []
        for name, report in source_level:
            for case in report.get("cases", []):
                if case.get("status") == "failed":
                    gaps.append(f"`{report['adapterName']}` → `{case['id']}`: {case.get('error', '')}")
        if gaps:
            lines += ["", "Named gaps:", ""] + [f"- {gap}" for gap in gaps]

    # Separate profiles: counted separately and never folded into the adapter
    # number. The full tables live in docs/CERTIFICATION_MATRIX.md (generated by
    # scripts/certification_matrix.py from the same reports).
    readonly_reports = load_readonly_reports()
    policy_reports = load_policy_reports()
    transport_reports = load_transport_reports()
    production_reports = [
        (path.name, json.loads(path.read_text(encoding="utf-8")))
        for path in sorted(REPORTS.glob("*-production.json"))
    ]
    summary = []
    if readonly_reports:
        summary.append(f"{len(readonly_reports)} read-only profiles (§8.5)")
    if policy_reports:
        summary.append(f"{len(policy_reports)} workspace-policy profiles (§14.2)")
    if transport_reports:
        summary.append(f"{len(transport_reports)} optional-transport certificates")
    if production_reports:
        summary.append(f"{len(production_reports)} production-gate certificates (§8)")
    if summary:
        lines += [
            "",
            "Counted separately, never folded into the adapter total: "
            + ", ".join(summary)
            + ". Per-report counts and levels: [docs/CERTIFICATION_MATRIX.md](docs/CERTIFICATION_MATRIX.md).",
        ]
    return "\n".join(lines) + "\n"


def render_badge(reports: list[tuple[str, dict]]) -> str:
    """The header badge, generated from the same reports as the table."""
    failed = [n for n, r in reports if r.get("failed")]
    if failed:
        raise SystemExit("cannot render a passing badge for failing reports: " + ", ".join(failed))
    level3 = [n for n, r in reports if r.get("attainedLevel", 0) >= 3]
    if len(level3) == len(reports):
        text = f"{len(reports)} adapters at Level 3"
        label = f"OUMV certified L3-{len(reports)} adapters".replace(" ", "_")
    else:
        text = f"{len(level3)} Level 3, {len(reports) - len(level3)} Level 2"
        label = f"OUMV certified-{len(level3)}_L3_{len(reports) - len(level3)}_L2"
    return (
        f"[![OUMV conformance: {text}](https://img.shields.io/badge/{label}-10B981)](#certification)\n"
    )


def replace_named_block(readme: str, start: str, end: str, block: str) -> str:
    if start not in readme or end not in readme:
        raise SystemExit(f"{README} is missing the {start} / {end} markers")
    head, rest = readme.split(start, 1)
    _, tail = rest.split(end, 1)
    return f"{head}{start}\n{block}{end}{tail}"


def replace_block(readme: str, block: str) -> str:
    if START not in readme or END not in readme:
        raise SystemExit(f"{README} is missing the {START} / {END} markers")
    head, rest = readme.split(START, 1)
    _, tail = rest.split(END, 1)
    return f"{head}{START}\n{block}{END}{tail}"


def main(argv: list[str]) -> int:
    reports = load_reports()
    block = render(reports)
    badge = render_badge(reports)
    current = README.read_text(encoding="utf-8")

    if "--print" in argv:
        print(badge, end="")
        print(block, end="")
        return 0

    expected = replace_block(current, block)
    expected = replace_named_block(expected, BADGE_START, BADGE_END, badge)

    if "--write" in argv:
        if expected != current:
            README.write_text(expected, encoding="utf-8")
            print("certification block regenerated")
        else:
            print("certification block already current")
        return 0

    if "--check" in argv:
        if expected == current:
            print("certification block matches certification/*.json")
            return 0
        print("certification block is stale — run scripts/render_certification.py --write")
        return 1

    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
