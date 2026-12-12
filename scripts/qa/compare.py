"""Before/after tables for two result sets over the same scenario ids (markdown on stdout).

    uv run --offline python scripts/qa/compare.py scripts/qa/out/live scripts/qa/out/live-r2
"""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path


def load(d: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for line in (d / "results.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            out[r["id"]] = r
    return out


def first_kind(r: dict) -> str | None:
    f = r.get("failures") or []
    if not f:
        return None
    t = min(x["turn"] for x in f)
    return next(x["kind"] for x in f if x["turn"] == t)


def main(before_dir: str, after_dir: str) -> None:
    a, b = load(Path(before_dir)), load(Path(after_dir))
    ids = [i for i in a if i in b and a[i]["status"] in ("pass", "fail") and b[i]["status"] in ("pass", "fail")]
    skipped = sorted(set(a) ^ set(b) | {i for i in a if i in b and i not in ids})
    pa = sum(a[i]["status"] == "pass" for i in ids)
    pb = sum(b[i]["status"] == "pass" for i in ids)
    print(f"Compared {len(ids)} scenario ids present and graded in both runs"
          + (f" (not compared: {', '.join(skipped)})" if skipped else "") + ".\n")
    print(f"**Pass: {pa}/{len(ids)} ({pa / max(1, len(ids)):.0%}) before, {pb}/{len(ids)} "
          f"({pb / max(1, len(ids)):.0%}) after.**\n")
    fixed = sorted(i for i in ids if a[i]["status"] == "fail" and b[i]["status"] == "pass")
    broke = sorted(i for i in ids if a[i]["status"] == "pass" and b[i]["status"] == "fail")
    print(f"- Fixed (fail before, pass after): {len(fixed)}")
    print(f"- Newly failing (pass before, fail after): {len(broke)}" + (f": {', '.join(broke)}" if broke else ""))
    print()
    cat: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for i in ids:
        c = cat[a[i]["category"]]
        c[0] += 1
        c[1] += a[i]["status"] == "pass"
        c[2] += b[i]["status"] == "pass"
    print("| category | n | pass before | pass after | change |\n|---|---|---|---|---|")
    for k in sorted(cat):
        n, x, y = cat[k]
        print(f"| {k} | {n} | {x} | {y} | {y - x:+d} |")
    print()
    ka = Counter(first_kind(a[i]) for i in ids if a[i]["status"] == "fail")
    kb = Counter(first_kind(b[i]) for i in ids if b[i]["status"] == "fail")
    anyb: Counter = Counter()
    anya: Counter = Counter()
    for i in ids:
        anya.update({f["kind"] for f in a[i].get("failures") or []})
        anyb.update({f["kind"] for f in b[i].get("failures") or []})
    print("| failure kind | first failing turn, before | after | any turn, before | after |\n|---|---|---|---|---|")
    for k in sorted(set(ka) | set(kb) | set(anya) | set(anyb)):
        print(f"| {k} | {ka.get(k, 0)} | {kb.get(k, 0)} | {anya.get(k, 0)} | {anyb.get(k, 0)} |")


if __name__ == "__main__":
    main(*sys.argv[1:3])
