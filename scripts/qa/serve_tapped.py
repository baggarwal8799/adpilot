"""Run the real voice app (adpilot.server:app) for the QA `live` driver, with a read-only tap.

    python scripts/qa/serve_tapped.py <port>        (env: QA_TAP_PATH, plus the harness's local settings)

The browser never sees tool results, the gate's full state or the Live token counts, but the checks need them
(number grounding, "was a change executed in this turn"). The tap wraps three methods and appends what they saw to
QA_TAP_PATH as JSON lines; it changes no argument and no return value, so the app behaves exactly as in production:
  AgentTools.dispatch                -> {"kind": "tool", name, args, result, gate}
  ActionGate.record_user_utterance   -> {"kind": "utterance", text, verdict, gate}
  VoiceSession._on_message           -> {"kind": "usage", prompt, response, thoughts}  (one per Live usage message)
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

import uvicorn

from adpilot import gate as gate_mod
from adpilot import tools as tools_mod
from adpilot.voice import session as session_mod

TAP = Path(os.environ["QA_TAP_PATH"])


def _write(rec: dict) -> None:
    rec["t"] = time.time()
    with TAP.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


_dispatch = tools_mod.AgentTools.dispatch
_record = gate_mod.ActionGate.record_user_utterance
_on_message = session_mod.VoiceSession._on_message


async def dispatch(self, name: str, args: dict) -> dict:
    result = await _dispatch(self, name, args)
    _write({"kind": "tool", "name": name, "args": args, "result": result, "gate": self.gate.to_state()})
    return result


async def record_user_utterance(self, text: str, **kw):
    verdict = await _record(self, text, **kw)
    _write({"kind": "utterance", "text": text, "source": kw.get("source"),
            "verdict": getattr(verdict, "verdict", None), "gate": self.to_state()})
    return verdict


async def on_message(self, msg) -> bool:
    um = getattr(msg, "usage_metadata", None)
    if um is not None:
        _write({"kind": "usage", "prompt": int(getattr(um, "prompt_token_count", 0) or 0),
                "response": int(getattr(um, "response_token_count", 0) or 0),
                "thoughts": int(getattr(um, "thoughts_token_count", 0) or 0)})
    return await _on_message(self, msg)


tools_mod.AgentTools.dispatch = dispatch
gate_mod.ActionGate.record_user_utterance = record_user_utterance
session_mod.VoiceSession._on_message = on_message

if __name__ == "__main__":
    uvicorn.run("adpilot.server:app", host="127.0.0.1", port=int(sys.argv[1]), log_level="warning",
                ws_ping_interval=20, ws_ping_timeout=30)
