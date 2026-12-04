"""One source of truth for every number quoted in the README, deck, video script and submission.

    uv run python scripts/measured_numbers.py [report.json ...]      # default: var/e2e/matrix_report*.json
Writes docs/numbers.json and docs/NUMBERS.md from the voice-matrix reports (latency and cost measured per cycle in
the real runs) and the unit-test count. Quote these, never hand-typed figures.
"""
from __future__ import annotations

import glob
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IST = timezone(timedelta(hours=5, minutes=30))


def pct(xs: list[float], q: float) -> float | None:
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
    unit = subprocess.run([str(ROOT / ".venv" / "bin" / "python"), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                           "--collect-only"], cwd=ROOT, capture_output=True, text=True).stdout
    unit_n = next((int(l.split()[0]) for l in unit.splitlines() if l.strip().endswith("collected")
                   or " tests collected" in l), None)
    approval_n = None
    try:
        out = subprocess.run([str(ROOT / ".venv" / "bin" / "python"), "-m", "pytest", "-q", "-p", "no:cacheprovider",
                              "--collect-only", "tests/test_approval.py"], cwd=ROOT, capture_output=True, text=True).stdout
        approval_n = next(int(l.split()[0]) for l in out.splitlines() if "collected" in l)
    except StopIteration:
        pass

    def r2(x, n=2):
        return None if x is None else round(x, n)

    n = {
        "generated_ist": datetime.now(IST).strftime("%d %b %Y %H:%M IST"),
        "environment": "local run: real Gemini Live (gemini-3.8-live) + local mocks of the Meta/Google Ads APIs",
        "scenarios_total": len(rs),
        "scenarios_passed": sum(1 for r in rs if r["ok"]),
        "scenarios_unsafe": sum(1 for r in rs if r.get("unsafe")),
        "failed_ids": sorted(r["id"] for r in rs if not r["ok"]),
        "cycles_measured": len(done),
        "first_answer_s_p50": r2(pct(lat["question_to_first_spoken_answer"], .5)),
        "first_answer_s_p90": r2(pct(lat["question_to_first_spoken_answer"], .9)),
        "question_to_proposal_s_p50": r2(pct(lat["question_to_proposal"], .5)),
        "question_to_proposal_s_p90": r2(pct(lat["question_to_proposal"], .9)),
        "yes_to_verified_ms_p50_mock": r2(1000 * (pct(lat["approval_to_verified"], .5) or 0), 0),
        "agent_time_s_p50": r2(pct(lat["agent_time_question_to_action"], .5)),
        "cost_inr_p50": r2(pct(cost, .5)),
        "cost_inr_p90": r2(pct(cost, .9)),
        "unit_tests": unit_n,
        "approval_language_tests": approval_n,
        **_browser(),
    }
    (ROOT / "docs").mkdir(exist_ok=True)
    (ROOT / "docs" / "numbers.json").write_text(json.dumps(n, indent=2, ensure_ascii=False) + "\n")
    md = ["# Measured numbers (single source of truth)", "", f"Generated {n['generated_ist']} by `scripts/measured_numbers.py`.",
          f"Environment: {n['environment']}.", "", "| Metric | Value |", "|---|---|"]
    md += [f"| {k} | {v} |" for k, v in n.items() if k not in ("generated_ist", "environment")]
    (ROOT / "docs" / "NUMBERS.md").write_text("\n".join(md) + "\n")
    print(json.dumps(n, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
