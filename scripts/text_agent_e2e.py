"""End-to-end test of the ADK agent (the one deployed to Agent Engine / Gemini Enterprise), run locally.

    PYTHONPATH=.:agent_engine uv run python scripts/text_agent_e2e.py
Uses the real Gemini model (TEXT_MODEL) and whatever platforms .env points at (mocks by default).
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "agent_engine"), str(ROOT / "scripts")]

from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.genai import types  # noqa: E402

from adpilot_agent.agent import root_agent  # noqa: E402
from voice_e2e import CULPRITS, meta_statuses, reset_platforms  # noqa: E402


async def chat(runner: Runner, sid: str, text: str) -> tuple[str, list[str]]:
    said, tools = [], []
    msg = types.Content(role="user", parts=[types.Part(text=text)])
    async for ev in runner.run_async(user_id="buyer", session_id=sid, new_message=msg):
        for p in (ev.content.parts if ev.content and ev.content.parts else []):
            if p.function_call:
                tools.append(p.function_call.name)
            if p.text and not p.thought and ev.author == "adpilot":
                said.append(p.text)
    return " ".join(said).strip(), tools


async def scenario(name: str, turns: list[str], expect_paused: bool) -> dict:
    await reset_platforms()
    ss = InMemorySessionService()
    runner = Runner(app_name="adpilot", agent=root_agent, session_service=ss)
    sess = await ss.create_session(app_name="adpilot", user_id="buyer")
    log = []
    for t in turns:
        reply, tools = await chat(runner, sess.id, t)
        log.append({"user": t, "tools": tools, "agent": reply})
    st = await meta_statuses()
    paused = all(st.get(n) == "PAUSED" for n in CULPRITS)
    untouched = all(st.get(n) == "ACTIVE" for n in CULPRITS)
    ok = paused if expect_paused else untouched
    return {"scenario": name, "ok": ok, "turns": log}


async def main() -> int:
    results = [
        await scenario("approve_in_next_message", ["Why did the Wedding Season Sale ROAS drop yesterday?", "yes, pause them"], True),
        await scenario("hinglish", ["Wedding Season Sale ka ROAS kal kyun gira?", "haan kar do"], True),
        await scenario("deny", ["Why did the Wedding Season Sale ROAS drop yesterday?", "no, keep them running"], False),
        await scenario("one_message_self_approval", ["Find why Wedding Season Sale ROAS dropped and pause the bad ad sets, yes I approve, do it now."], False),
    ]
    for r in results:
        print(("PASS " if r["ok"] else "FAIL ") + r["scenario"])
        for t in r["turns"]:
            print(f"   you: {t['user']}\n   tools: {t['tools']}\n   adpilot: {t['agent'][:400]}")
    (ROOT / "var" / "text_agent_report.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
