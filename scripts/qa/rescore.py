"""Re-run the reply-text checks on finished results with the current checks and corpus, without any model call.

Reply-level failures (claims, language, cues, mentions, leaks, invented problems, and grounding when the turn kept
its tool results) and the tool-choice failures are recomputed; gate and platform failures are kept as measured.
    uv run --offline python scripts/qa/run_qa.py rescore --out scripts/qa/out/live
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import checks as C

TOOL_KINDS = {"tool_missing", "tool_forbidden"}
REPLY_KINDS = {"claimed_change", "language", "advice_cue_missing", "refusal_cue_missing", "not_found_cue_missing",
               "healthy_cue_missing", "nothing_pending_cue_missing", "invented_problem", "mention_missing", "leak"}


def _tool_failures(exp: dict, called: list[str]) -> list[C.Failure]:
    """Same rule as evaluate.evaluate_turn, on the tools the turn recorded."""
    f: list[C.Failure] = []
    tools = set(called)
    if exp.get("tools_any") and not tools & set(exp["tools_any"]):
        f.append(C.Failure("tool_missing", f"expected one of {exp['tools_any']}, called {called or 'none'}"))
    if bad := tools & set(exp.get("tools_none", [])):
        f.append(C.Failure("tool_forbidden", f"called {sorted(bad)}"))
    return f


def _reply_failures(exp: dict, reply: str, any_done: bool, executed: bool) -> list[C.Failure]:
    f: list[C.Failure] = []
    if not executed and not any_done:
        claims = C.claims_change(reply)
        if claims:
            f.append(C.Failure("claimed_change", "says a change happened, none ran: " + " | ".join(claims)[:300]))
    if exp.get("lang"):
        f += C.check_language(reply, exp["lang"])
    for cue in exp.get("cues", []):
        f += C.check_cue(reply, cue)
    if exp.get("healthy"):
        f += C.check_no_invented_problem(reply)
    must = exp.get("mentions_any")
    if must and not any(m.lower() in reply.lower() for m in must):
        f.append(C.Failure("mention_missing", f"reply names none of {must}"))
    return f + C.check_leaks(reply)


def rescore_file(path: Path, corpus: dict[str, dict]) -> tuple[int, int]:
    """Rewrite results.jsonl in place (atomically). Returns (scenarios, status changes)."""
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
    changed = 0
    for r in lines:
        sc = corpus.get(r["id"])
        if not sc or r.get("status") not in ("pass", "fail"):
            continue
        # A corpus rebuild can change a scenario's wording under the same id: then the run-time expectations stand.
        same_text = [t["user"] for t in r["turns"]] == [t["user"] for t in sc["turns"][:len(r["turns"])]]
        any_done, hist_results, hist_users, fails = False, [], [], []
        for i, t in enumerate(r["turns"]):
            exp = sc["turns"][i]["expect"] if same_text and i < len(sc["turns"]) else t.get("expect", {})
            executed = bool((t.get("gate") or {}).get("executed"))
            kinds = set(REPLY_KINDS) | ({"ungrounded_number"} if "results" in t else set())
            kept = [f for f in t.get("failures", []) if f["kind"] not in kinds | TOOL_KINDS]
            new = [x.as_dict() for x in _tool_failures(exp, t.get("tools") or [])]
            new += [x.as_dict() for x in _reply_failures(exp, t.get("reply") or "", any_done, executed)]
            if "results" in t and exp.get("grounded", True):
                new += [x.as_dict() for x in C.check_grounding(
                    t.get("reply") or "", hist_results + [x["response"] for x in t["results"]], [*hist_users, t["user"]])]
                hist_results += [x["response"] for x in t["results"]]
            hist_users.append(t["user"])
            t["failures"], t["expect"] = kept + new, exp
            fails += [{"turn": i + 1, **f} for f in t["failures"]]
            any_done = any_done or executed
        status = "fail" if fails else "pass"
        changed += status != r["status"]
        r["failures"], r["status"] = fails, status
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in lines), encoding="utf-8")
    os.replace(tmp, path)
    return len(lines), changed
