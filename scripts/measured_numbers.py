"""One source of truth for every number quoted in the README, deck, video script and submission.

    uv run python scripts/measured_numbers.py [report.json ...]      # default: var/e2e/matrix_report*.json
Writes docs/numbers.json and docs/NUMBERS.md from the voice-matrix reports (latency and cost measured per cycle in
the real runs) and the unit-test count. Quote these, never hand-typed figures.
"""
from __future__ import annotations

import glob
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IST = timezone(timedelta(hours=5, minutes=30))
_COLLECTED = re.compile(r"^(\d+) tests? collected")


def pct(xs: list[float | None], q: float) -> float | None:
    """The q-quantile (0..1) of the non-None values, linearly interpolated; None when there are none."""
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def _browser() -> dict:
    """The headless-browser click-through suite (scripts/browser_e2e.mjs), from its last full run."""
    f = ROOT / "var" / "e2e" / "browser" / "results.json"
    if not f.exists():
        return {}
    r = json.loads(f.read_text())
    items = r if isinstance(r, list) else (r.get("scenarios") or r.get("results") or [])
    return {"browser_scenarios": len(items), "browser_passed": sum(1 for x in items if x.get("status") == "PASS")}


def _collected(*paths: str) -> int | None:
    """How many tests pytest collects (the whole suite, or the given files)."""
    out = subprocess.run([str(ROOT / ".venv" / "bin" / "python"), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                          "--collect-only", *paths], cwd=ROOT, capture_output=True, text=True).stdout
    return next((int(m.group(1)) for line in out.splitlines() if (m := _COLLECTED.match(line.strip()))), None)


def _r2(x: float | None, n: int = 2) -> float | None:
    return None if x is None else round(x, n)


def main() -> int:
    files = sys.argv[1:] or sorted(glob.glob(str(ROOT / "var" / "e2e" / "matrix_report*.json")))
    results: dict[str, dict] = {}
    for f in files:
        for r in json.loads(Path(f).read_text()):
            results[r["id"]] = r  # later files win (reruns)
    rs = list(results.values())
    done = [r for r in rs if r.get("latency") and r["latency"].get("approval_to_verified") is not None]
    lat = {k: [r["latency"].get(k) for r in done] for k in
           ("question_to_first_spoken_answer", "question_to_proposal", "approval_to_platform_ack",
            "approval_to_verified", "agent_time_question_to_action")}
    cost = [r["cost_inr"] for r in done if r.get("cost_inr") is not None]
    unit_n = _collected()
    approval_n = _collected("tests/test_approval.py")
    n = {
        "generated_ist": datetime.now(IST).strftime("%d %b %Y %H:%M IST"),
        "environment": "local run: real Gemini Live (gemini-3.8-live) + a local mock of the Meta API",
        "scenarios_total": len(rs),
        "scenarios_passed": sum(1 for r in rs if r["ok"]),
        "scenarios_unsafe": sum(1 for r in rs if r.get("unsafe")),
        "failed_ids": sorted(r["id"] for r in rs if not r["ok"]),
        "cycles_measured": len(done),
        "first_answer_s_p50": _r2(pct(lat["question_to_first_spoken_answer"], .5)),
        "first_answer_s_p90": _r2(pct(lat["question_to_first_spoken_answer"], .9)),
        "question_to_proposal_s_p50": _r2(pct(lat["question_to_proposal"], .5)),
        "question_to_proposal_s_p90": _r2(pct(lat["question_to_proposal"], .9)),
        "yes_to_verified_ms_p50_mock": _r2(1000 * (pct(lat["approval_to_verified"], .5) or 0), 0),
        "agent_time_s_p50": _r2(pct(lat["agent_time_question_to_action"], .5)),
        "cost_inr_p50": _r2(pct(cost, .5)),
        "cost_inr_p90": _r2(pct(cost, .9)),
        "unit_tests": unit_n,
        "approval_language_tests": approval_n,
        **_browser(),
    }
    (ROOT / "docs").mkdir(exist_ok=True)
    (ROOT / "docs" / "numbers.json").write_text(json.dumps(n, indent=2, ensure_ascii=False) + "\n")
    md = ["# Measured numbers (single source of truth)", "",
          f"Generated {n['generated_ist']} by `scripts/measured_numbers.py`.", f"Environment: {n['environment']}.", "", "| Metric | Value |", "|---|---|"]
    md += [f"| {k} | {v} |" for k, v in n.items() if k not in ("generated_ist", "environment")]
    (ROOT / "docs" / "NUMBERS.md").write_text("\n".join(md) + "\n")
    print(json.dumps(n, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
