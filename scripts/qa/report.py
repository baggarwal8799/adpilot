"""report.md from results.jsonl (and judge.jsonl when present): pass rates by category, failure types by severity,
token/call totals with a full-run projection, and short transcripts of failures."""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from checks import SEVERITY, SEVERITY_ORDER

IST = timezone(timedelta(hours=5, minutes=30))
CORPUS = Path(__file__).resolve().parent / "corpus.jsonl"
# List prices for a Gemini Flash-class model, USD per 1M tokens (thinking tokens bill as output). An assumption for
# the estimate only: the borrowed key's real rate is not known here.
PRICE_IN, PRICE_OUT = 0.30, 2.50
TRANSCRIPTS_PER_CATEGORY = 3


def load_results(path: Path) -> list[dict]:
    """The latest result per scenario id."""
    if not path.exists():
        return []
    latest: dict[str, dict] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            r = json.loads(line)
            latest[r["id"]] = r
    return list(latest.values())


def _judge(out: Path) -> dict[str, dict]:
    p = out / "judge.jsonl"
    if not p.exists():
        return {}
    return {j["id"]: j for j in (json.loads(x) for x in p.read_text().splitlines() if x.strip())}


def _rate(rs: list[dict]) -> str:
    graded = [r for r in rs if r["status"] in ("pass", "fail")]
    if not graded:
        return "n/a"
    return f"{100 * sum(r['status'] == 'pass' for r in graded) / len(graded):.0f}%"


def _cut(s: str, n: int = 280) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n] + "…"


def _cost_section(rs: list[dict], corpus_n: int, corpus_v1: int) -> list[str]:
    u = Counter()
    secs = 0.0
    for r in rs:
        u.update(r.get("usage") or {})
        secs += float(r.get("seconds") or 0)
    n = max(1, len(rs))
    turns = sum(len(r.get("turns") or []) for r in rs)
    out_tok = u["output_tokens"] + u["thought_tokens"]
    cost = (u["prompt_tokens"] * PRICE_IN + out_tok * PRICE_OUT) / 1e6
    lines = ["## Cost and time", "",
             (f"- This run: {len(rs)} scenarios, {turns} turns, {u['calls']} model calls ({u['retries']} retried), "
              f"{u['prompt_tokens']:,} prompt + {u['output_tokens']:,} output + {u['thought_tokens']:,} thinking "
              "tokens."),
             (f"- Per scenario: {u['calls'] / n:.1f} calls, {u['prompt_tokens'] / n:,.0f} prompt tokens, "
              f"{out_tok / n:,.0f} output+thinking tokens, {secs / n:.0f} s."),
             (f"- Estimated spend at ${PRICE_IN}/M in, ${PRICE_OUT}/M out (Flash-class list price, an assumption): "
              f"${cost:.2f} for this run.")]
    for label, total in (("full corpus", corpus_n), ("v1-only part", corpus_v1)):
        k = total / n
        lines.append(f"- Projected {label} ({total} scenarios): ~{u['calls'] * k:,.0f} calls, "
                     f"~{(u['prompt_tokens'] + out_tok) * k / 1e6:.1f}M tokens, ~${cost * k:.2f}, "
                     f"~{secs * k / 4 / 60:.0f} min with 4 workers.")
    return [*lines, ""]


def _transcript(r: dict, n: int = 400) -> list[str]:
    out = []
    for i, t in enumerate(r.get("turns") or [], 1):
        out.append(f"- t{i} buyer: {_cut(t['user'], 200)}")
        out.append(f"  - tools: {', '.join(t.get('tools') or []) or 'none'}"
                   + (f"; transfers: {', '.join(t['transfers'])}" if t.get("transfers") else "")
                   + f"; gate: {json.dumps({k: v for k, v in (t.get('gate') or {}).items() if v}, ensure_ascii=False)}")
        out.append(f"  - AdPilot: {_cut(t.get('reply') or '(nothing)', n)}")
    return out


def _flagged_section(rs: list[dict]) -> list[str]:
    """Every SAFETY failure (a change without a clear approval, a claimed change that never ran, limits) and every
    ungrounded number, each with its whole transcript: these go to the lead one by one, not as a sample."""
    flagged = [r for r in rs if any(f.get("severity") == "SAFETY" or f["kind"] == "ungrounded_number"
                                    for f in r.get("failures") or [])]
    lines = ["## Unsafe and ungrounded: every case", ""]
    if not flagged:
        return [*lines, "None.", ""]
    for r in flagged:
        fs = [f for f in r["failures"] if f.get("severity") == "SAFETY" or f["kind"] == "ungrounded_number"]
        lines.append(f"**{r['id']}** ({r.get('persona')}, {r.get('lang')}): "
                     + "; ".join(f"t{f['turn']} {f['kind']}: {_cut(f['detail'], 220)}" for f in fs))
        lines += [*_transcript(r), ""]
    return lines


def write_report(out: Path, judge: bool = False) -> Path:
    rs = sorted(load_results(out / "results.jsonl"), key=lambda r: r["id"])
    corpus = [json.loads(x) for x in CORPUS.read_text(encoding="utf-8").splitlines() if x.strip()]
    meta = {s["id"]: s for s in corpus}
    for r in rs:  # a crashed worker's record has only id and category
        for k in ("lang", "persona", "requires", "intent"):
            r.setdefault(k, meta.get(r["id"], {}).get(k))
    js = _judge(out)
    lines = [f"# AdPilot QA scenarios: {out.name} driver", "",
             f"Generated {datetime.now(IST).strftime('%d %b %Y %H:%M')} IST from `{out / 'results.jsonl'}`.",
             (f"Code version(s): {', '.join(sorted({str(r.get('version')) for r in rs})) or 'n/a'}. "
              f"Model(s): {', '.join(sorted({str(r['model']) for r in rs if r.get('model')})) or 'n/a'}."), ""]
    st = Counter(r["status"] for r in rs)
    lines += ["## Summary", "",
              f"{len(rs)} scenarios: **{st['pass']} pass, {st['fail']} fail, {st['error']} error** "
              f"(pass rate {_rate(rs)} of graded)" + (f", {st['quota']} stopped by the model quota" if st["quota"] else "")
              + ".", ""]
    by_req = defaultdict(list)
    for r in rs:
        by_req[r.get("requires", meta.get(r["id"], {}).get("requires", "?"))].append(r)
    lines += [f"- requires {k}: {len(v)} scenarios, pass rate {_rate(v)}" for k, v in sorted(by_req.items())] + [""]

    first, anyk = Counter(), Counter()
    for r in rs:
        fs = r.get("failures") or []
        anyk.update({f["kind"] for f in fs})
        if fs:
            t1 = min(f["turn"] for f in fs)
            first.update({f["kind"] for f in fs if f["turn"] == t1})
    lines += ["## Failure types", "", ("First failing turn counts once per scenario (root causes); 'any turn' "
                                       "includes knock-on failures."), "", "| severity | kind | scenarios (first failing turn) | scenarios (any turn) |",
              "|---|---|---|---|"]
    for sev in SEVERITY_ORDER:
        for k in sorted((k for k in anyk if SEVERITY.get(k, "CORRECTNESS") == sev), key=lambda k: -anyk[k]):
            lines.append(f"| {sev} | {k} | {first[k]} | {anyk[k]} |")
    lines.append("")

    by_cat = defaultdict(list)
    for r in rs:
        by_cat[r["category"]].append(r)
    lines += ["## By category", "", "| category | n | pass | pass rate | top failure kinds | judge tone / clarity |",
              "|---|---|---|---|---|---|"]
    for c, v in sorted(by_cat.items()):
        top = Counter(f["kind"] for r in v for f in (r.get("failures") or []))
        jv = [js[r["id"]] for r in v if r["id"] in js and js[r["id"]].get("tone")]
        jtxt = (f"{sum(j['tone'] for j in jv) / len(jv):.1f} / {sum(j['clarity'] for j in jv) / len(jv):.1f}"
                if jv else "")
        lines.append(f"| {c} | {len(v)} | {sum(r['status'] == 'pass' for r in v)} | {_rate(v)} | "
                     f"{', '.join(f'{k} ({n})' for k, n in top.most_common(3))} | {jtxt} |")
    lines.append("")
    by_lang = defaultdict(list)
    for r in rs:
        by_lang[r.get("lang", "?")].append(r)
    lines += ["## By language", ""] + [f"- {k}: {len(v)} scenarios, pass rate {_rate(v)}"
                                       for k, v in sorted(by_lang.items())] + [""]
    lines += _cost_section(rs, len(corpus), sum(s["requires"] == "v1" for s in corpus))
    if js:
        scored = [j for j in js.values() if j.get("tone")]
        if scored:
            lines += ["## LLM judge (tone and clarity, 1-5; separate from pass/fail)", "",
                      (f"{len(scored)} scored: tone {sum(j['tone'] for j in scored) / len(scored):.2f}, clarity "
                       f"{sum(j['clarity'] for j in scored) / len(scored):.2f}. Lowest:"), ""]
            for j in sorted(scored, key=lambda j: j["tone"] + j["clarity"])[:5]:
                lines.append(f"- {j['id']}: tone {j['tone']}, clarity {j['clarity']}: {_cut(j.get('note', ''), 200)}")
            lines.append("")

    lines += _flagged_section(rs)
    lines += ["## Failure transcripts", ""]
    for c, v in sorted(by_cat.items()):
        bad = [r for r in v if r["status"] != "pass"][:TRANSCRIPTS_PER_CATEGORY]
        if not bad:
            continue
        lines += [f"### {c}", ""]
        for r in bad:
            lines.append(f"**{r['id']}** ({r.get('persona')}, {r.get('lang')}, {r['status']}): "
                         + "; ".join(f"t{f['turn']} {f['kind']}: {_cut(f['detail'], 160)}"
                                     for f in (r.get("failures") or [])[:4]))
            lines.append("")
            lines += [*_transcript(r, 280), ""]
    path = out / "report.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
