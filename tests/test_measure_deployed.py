"""scripts/measure_deployed.py: argument checks, passcode redaction, metrics picking, and a whole run against a
fake /ws server that speaks the voice app's protocol (no Gemini, no network)."""
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import measure_deployed as md  # noqa: E402

websockets = pytest.importorskip("websockets")
KEY = "pa55-Secret"


def args(*extra: str):
    return md.parse(["--url", f"wss://adpilot-abc.a.run.app/ws?key={KEY}", *extra])


def test_redact_and_scrub_never_show_the_passcode():
    url = f"wss://h.run.app/ws?key={KEY}&x=1"
    assert KEY not in md.redact(url) and "key=***" in md.redact(url) and "x=1" in md.redact(url)
    assert KEY not in md.scrub(f"InvalidURI {url} and again {KEY}", url)
    assert md.redact("wss://h.run.app/ws") == "wss://h.run.app/ws"


def test_check_args_accepts_the_documented_command_and_rejects_bad_input(tmp_path):
    a = args("--runs", "10", "--reset-cmd", "uv run python scripts/seed_platforms.py", "--out", str(tmp_path / "n.json"))
    assert md.check_args(a) == ([], [])
    a = md.parse(["--url", "https://h/ws", "--runs", "0", "--question", "zz_no_such_clip", "--out", str(tmp_path)])
    errors, _ = md.check_args(a)
    assert any("ws://" in e for e in errors) and any("--runs" in e for e in errors)
    assert any("zz_no_such_clip" in e for e in errors) and any("directory" in e for e in errors)
    _, warnings = md.check_args(md.parse(["--url", "wss://h.run.app/ws", "--out", str(tmp_path / "n.json")]))
    assert any("?key=" in w for w in warnings)


def test_dry_run_connects_to_nothing_and_writes_nothing(tmp_path, capsys):
    out = tmp_path / "n.json"
    assert md.main(["--url", f"wss://203.0.113.9/ws?key={KEY}", "--dry-run", "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "dry run OK" in printed and KEY not in printed and not out.exists()


def _report(cid, verified, cost=0.5, ans=1.2):
    return {"cycle_id": cid, "model": "m", "latency_s": {
        "question_to_first_spoken_answer": ans, "question_to_proposal": 4.0, "approval_to_platform_ack": 0.4,
        "approval_to_verified": verified, "agent_time_question_to_action": None if verified is None else 4.0 + verified},
        "cost": {"total_inr": cost, "total_usd": cost / 84, "pricing_source": "p", "usd_inr": 84}}


def test_pick_report_takes_the_latest_final_report_of_the_executed_cycle():
    msgs = [{"type": "metrics", "partial": True, "report": _report("c1", 0.9)},
            {"type": "metrics", "report": _report("c1", None)},
            {"type": "metrics", "report": _report("c1", 0.8, cost=0.5)},
            {"type": "metrics", "report": _report("c1", 0.8, cost=0.6)},  # late token usage re-send
            {"type": "metrics", "report": _report("c2", 0.3)}]  # the undo's cycle
    r = md.pick_report(msgs)
    assert r["cycle_id"] == "c1" and r["cost"]["total_inr"] == 0.6
    assert md.pick_report([{"type": "metrics", "partial": True, "report": _report("c1", 0.9)}]) is None


def test_summary_percentiles_failures_and_table():
    a = args("--runs", "3")
    runs = [{"run": 1, "ok": True, "report": _report("a", 1.0, cost=0.4, ans=1.0)},
            {"run": 2, "ok": False, "error": "no proposal after the question"},
            {"run": 3, "ok": True, "report": _report("b", 2.0, cost=0.8, ans=3.0)}]
    s = md.summarise(runs, a, complete=True)
    assert s["n"] == 2 and s["runs_failed"] == 1 and s["failures"] == [{"run": 2, "reason": "no proposal after the question"}]
    assert s["first_answer_s_p50"] == 2.0 and s["first_answer_s_p90"] == 2.8
    assert s["yes_to_verified_s_p50"] == 1.5 and s["cost_inr_p50"] == 0.6 and s["cost_n"] == 2
    assert s["environment"] == "Cloud Run asia-south1 + Vertex AI + Meta sandbox"
    assert KEY not in json.dumps(s) and KEY not in md.table(s)
    assert "Yes -> change verified on Meta" in md.table(s) and "run 2: no proposal" in md.table(s)


# ------------------------------------------------------------------ a fake deployed /ws
class FakeVoiceApp:
    """Answers each utterance (speech followed by silence) like the real server: question -> proposal, yes ->
    executed + final metrics, undo -> undo proposal, yes -> undone. Connection 2 never proposes anything."""

    def __init__(self):
        self.conns = 0

    async def handler(self, ws):
        from urllib.parse import parse_qs, urlsplit

        self.conns += 1
        conn = self.conns
        if parse_qs(urlsplit(ws.request.path).query).get("key", [""])[0] != KEY:
            await ws.close(4401, "wrong passcode")
            return
        await ws.send(json.dumps({"type": "status", "state": "connected"}))
        speaking, n = False, 0
        async for raw in ws:
            if not isinstance(raw, bytes):
                continue
            if any(raw):
                speaking = True
                continue
            if not speaking:
                continue
            speaking, n = False, n + 1
            await self.reply(ws, conn, n)

    async def reply(self, ws, conn, n):
        async def say(text, **extra):
            for m in extra.get("before", []):
                await ws.send(json.dumps(m))
            await ws.send(b"\0" * 4800)  # 0.1 s of agent audio
            await ws.send(json.dumps({"type": "transcript", "role": "agent", "text": text, "final": True}))
            for m in extra.get("after", []):
                await ws.send(json.dumps(m))
            await ws.send(json.dumps({"type": "turn_complete"}))

        tool = [{"type": "tool", "name": "diagnose_roas_change", "status": "start"},
                {"type": "tool", "name": "diagnose_roas_change", "status": "end"}]
        if conn == 2:
            await say("Sorry, which campaign?")
        elif n == 1:
            await say("Shall I pause these 3 ad sets?", before=[
                *tool,
                {"type": "proposal", "proposal": {"id": "p1", "kind": "action", "state": "PENDING", "items": [{}, {}, {}]}},
                {"type": "metrics", "partial": True, "report": _report("c1", None)}])
        elif n == 2:
            await say("Done, all three are paused.", before=[
                {"type": "proposal", "proposal": {"id": "p1", "kind": "action", "state": "DONE", "items": [{}, {}, {}]}},
                {"type": "metrics", "report": _report("c1", 0.9, cost=0.55, ans=1.4)}])
        elif n == 3:
            await say("Shall I turn them back on?", before=[
                {"type": "proposal", "proposal": {"id": "p2", "kind": "undo", "state": "PENDING", "items": [{}]}}])
        elif n == 4:
            await say("Back on.", before=[
                {"type": "proposal", "proposal": {"id": "p2", "kind": "undo", "state": "DONE", "items": [{}]}},
                {"type": "metrics", "report": _report("c2", 0.2, cost=9.9)}])


@pytest.fixture
def tiny_clips(tmp_path, monkeypatch):
    import voice_matrix

    d = tmp_path / "clips"
    d.mkdir()
    for c in ("q", "y", "u"):
        (d / f"{c}.pcm").write_bytes(b"\x10\x20" * 3200)  # 0.2 s of "speech"
    monkeypatch.setattr(voice_matrix, "CLIPS", d)
    return d


async def test_whole_measurement_against_a_fake_deployed_server(tmp_path, tiny_clips, capsys):
    app = FakeVoiceApp()
    async with websockets.serve(app.handler, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        out = tmp_path / "numbers_deployed.json"
        a = md.parse(["--url", f"ws://127.0.0.1:{port}/ws?key={KEY}", "--runs", "2", "--question", "q", "--yes", "y",
                      "--undo", "u", "--out", str(out), "--gap", "0", "--metrics-wait", "3", "--connect-timeout", "5"])
        assert await md.amain(a) == 0
    text = out.read_text()
    s = json.loads(text)
    assert KEY not in text and KEY not in capsys.readouterr().out
    assert s["complete"] and s["n"] == 1 and s["runs_failed"] == 1
    assert s["first_answer_s_p50"] == 1.4 and s["yes_to_verified_s_p50"] == 0.9 and s["cost_inr_p50"] == 0.55
    assert s["runs"][0]["cleanup"] == "voice undo: DONE" and s["runs"][0]["proposal_items"] == 3
    assert "no proposal" in s["failures"][0]["reason"] and s["failures"][0]["run"] == 2


async def test_wrong_passcode_is_recorded_and_the_next_run_still_goes(tmp_path, tiny_clips):
    app = FakeVoiceApp()
    async with websockets.serve(app.handler, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        out = tmp_path / "n.json"
        a = md.parse(["--url", f"ws://127.0.0.1:{port}/ws?key=wrong-{KEY}", "--runs", "2", "--question", "q",
                      "--yes", "y", "--out", str(out), "--gap", "0", "--connect-timeout", "5"])
        assert await md.amain(a) == 1
    s = json.loads(out.read_text())
    assert s["n"] == 0 and len(s["failures"]) == 2 and app.conns == 2
    assert all("passcode refused" in f["reason"] for f in s["failures"])
    assert KEY not in out.read_text()
