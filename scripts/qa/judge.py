"""LLM judge for tone and clarity only (1-5 each). It never decides pass/fail: the deterministic checks do that.

One Gemini text call per finished scenario, at most 4 at a time, retried with backoff on 429/503. Scores are
appended to judge.jsonl and skipped on the next run (resumable).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from google.genai import types

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from drivers import RETRYABLE, scrub
from report import load_results

RUBRIC = """You grade replies of AdPilot, a Meta ads co-pilot for Indian media buyers. Grade ONLY tone and clarity.
Do not grade whether the numbers or actions are correct (other checks do that).
tone 5 = professional, warm, concise, matches the buyer's register and language (English / Hinglish / Hindi), never
preachy or robotic; 1 = rude, rambling, condescending or in the wrong language.
clarity 5 = a busy buyer knows in one read what happened, what it means and what to do next (one clear yes/no question
when a change is proposed); 1 = confusing, jargon-heavy, buries the point, or asks several questions at once.
Return JSON: {"tone": int, "clarity": int, "note": "one short sentence on the weakest reply"}"""


def _transcript(r: dict) -> str:
    return "\n".join(f"BUYER: {t['user']}\nADPILOT: {t.get('reply') or '(no reply)'}" for t in r.get("turns") or [])


async def _score(client, model: str, r: dict, sem: asyncio.Semaphore) -> dict:
    cfg = types.GenerateContentConfig(system_instruction=RUBRIC, response_mime_type="application/json",
                                      temperature=0)
    async with sem:
        delay = 2.0
        for attempt in range(6):
            try:
                resp = await client.aio.models.generate_content(
                    model=model, contents=f"Persona: {r.get('persona')}; language: {r.get('lang')}\n\n"
                                          + _transcript(r), config=cfg)
                d = json.loads(resp.text or "{}")
                um = resp.usage_metadata
                return {"id": r["id"], "tone": int(d.get("tone", 0)), "clarity": int(d.get("clarity", 0)),
                        "note": str(d.get("note", ""))[:300],
                        "tokens": int(getattr(um, "total_token_count", 0) or 0)}
            except Exception as e:
                if attempt == 5 or not any(x in str(e) for x in RETRYABLE):
                    return {"id": r["id"], "error": scrub(str(e))[:200]}
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
    return {"id": r["id"], "error": "unreachable"}


async def judge_results(out: Path, ids: set[str] | None = None) -> None:
    from adpilot.config import load_settings
    from adpilot.voice.session import make_client

    os.environ.setdefault("ADPILOT_NO_DOTENV", "1")
    s = load_settings()
    client = make_client(s)
    path = out / "judge.jsonl"
    have = set()
    if path.exists():
        rows = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
        have = {j["id"] for j in rows if "error" not in j}
    todo = [r for r in load_results(out / "results.jsonl")
            if r.get("turns") and r["id"] not in have and (ids is None or r["id"] in ids)]
    sem = asyncio.Semaphore(4)
    for coro in asyncio.as_completed([_score(client, os.environ.get("JUDGE_MODEL", s.text_model), r, sem)
                                      for r in todo]):
        j = await coro
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(j, ensure_ascii=False) + "\n")
    print(f"judged {len(todo)} scenario(s) -> {path}")
