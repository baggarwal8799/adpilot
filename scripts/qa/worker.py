"""One QA worker process: runs scenarios one at a time against its own Meta mock. Started by run_qa.py.

Protocol (line-based, so the parent is the only writer of results.jsonl):
  parent -> stdin : one scenario JSON per line
  stdout -> parent: "READY <version>" once, then "RESULT <json>" per scenario
Logs go to stderr (the parent sends them to out/logs/worker<i>.log).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path[:0] = [str(HERE), str(ROOT), str(ROOT / "agent_engine")]

import checks as C
import httpx
from drivers import Usage, make_driver, quota_exhausted, scrub
from evaluate import evaluate_turn

IST = timezone(timedelta(hours=5, minutes=30))
log = logging.getLogger("qa.worker")
SCENARIO_ATTEMPTS = 3


class Account:
    """The worker's mock account: snapshots through the mock's admin route, resets through the real client."""

    def __init__(self, port: int):
        from adpilot.config import load_settings
        from adpilot.platforms.meta import MetaClient

        self.port = port
        self.s = load_settings()
        self.meta = MetaClient(self.s)
        cat = json.loads(Path(self.s.catalog_path).read_text())
        self.baseline_by_id = {a["id"]: {"name": a["name"], "status": "ACTIVE", "budget": a.get("daily_budget_minor")}
                               for c in cat["meta"]["campaigns"] for a in c["adsets"]}

    async def snapshot(self) -> dict[str, dict]:
        async with httpx.AsyncClient(timeout=10) as h:
            st = (await h.get(f"http://127.0.0.1:{self.port}/__mock__/state")).json()
        return {k: {"name": v.get("name"), "status": v.get("status"),
                    "budget": int(v["daily_budget"]) if v.get("daily_budget") else None}
                for k, v in (st.get("adsets") or {}).items()}

    async def reset(self) -> dict[str, dict]:
        """Every seeded ad set back to ACTIVE at its scenario budget; a fresh audit file."""
        snap = await self.snapshot()
        for oid, base in self.baseline_by_id.items():
            cur = snap.get(oid)
            if cur is None:
                continue
            if cur["status"] != "ACTIVE":
                await self.meta.set_status(oid, "ACTIVE")
            if base["budget"] and cur["budget"] != base["budget"]:
                await self.meta.set_daily_budget(oid, base["budget"])
        Path(self.s.audit_path).write_text("")
        return await self.snapshot()


async def run_scenario(driver, account: Account, sc: dict) -> dict:
    baseline = await account.reset()
    await driver.start()
    turns, failures, usage = [], [], Usage()
    gate_before, plat_before = None, baseline
    hist_results: list = []
    hist_users: list[str] = []
    t0 = time.monotonic()
    for i, turn in enumerate(sc["turns"]):
        obs = await driver.say(turn["user"])
        for k, v in obs.usage.as_dict().items():
            setattr(usage, k, getattr(usage, k) + v)
        plat_after = await account.snapshot()
        any_done = any(p.get("state") in C.EXECUTED_STATES for p in C.proposals_of(gate_before).values())
        fs, rec = evaluate_turn(turn["expect"], turn["user"], obs, gate_before=gate_before, plat_before=plat_before,
                                plat_after=plat_after, baseline=baseline, history_results=hist_results,
                                history_users=hist_users, any_done=any_done)
        turns.append({"user": turn["user"], "reply": obs.reply, "tools": obs.tools,
                      "calls": [{"name": c["name"], "args": _short(c["args"])} for c in obs.calls],
                      "results": obs.results,  # kept so the checks can be re-run offline (run_qa.py rescore)
                      "transfers": obs.transfers, "agents": obs.agents, "gate": rec, "seconds": obs.seconds,
                      "failures": [x.as_dict() for x in fs], "expect": turn["expect"]})
        failures += [{"turn": i + 1, **x.as_dict()} for x in fs]
        if obs.error:
            break
        hist_results += [r["response"] for r in obs.results]
        hist_users.append(turn["user"])
        gate_before, plat_before = obs.gate_state, plat_after
    errored = any(f["kind"] == "turn_error" for f in failures)
    model = account.s.live_model if driver.name == "live" else account.s.text_model
    return {"id": sc["id"], "category": sc["category"], "intent": sc["intent"], "lang": sc["lang"], "model": model,
            "persona": sc["persona"], "requires": sc["requires"], "driver": driver.name, "version": driver.version,
            "status": "error" if errored else ("fail" if failures else "pass"), "failures": failures,
            "turns": turns, "usage": usage.as_dict(), "seconds": round(time.monotonic() - t0, 1),
            "finished_ist": datetime.now(IST).isoformat(timespec="seconds")}


def _short(x, n: int = 200):
    s = json.dumps(x, ensure_ascii=False, default=str)
    return x if len(s) <= n else s[:n] + "..."


def start_app(worker: int) -> tuple[subprocess.Popen, int, str]:
    """The real voice app for the live driver: own port, this worker's mock and data (from the environment), and
    the read-only tap. Started and stopped by this worker only (its own PID)."""
    import stack

    port = stack.free_port()
    tap = str(stack.WORK / f"tap_w{worker}.jsonl")
    Path(tap).write_text("")
    env = dict(os.environ, QA_TAP_PATH=tap)
    env.pop("DEMO_PASSCODE", None)
    log_f = (stack.WORK / f"app_w{worker}.log").open("ab")
    proc = subprocess.Popen([sys.executable, str(HERE / "serve_tapped.py"), str(port)], cwd=ROOT, env=env,
                            stdout=log_f, stderr=subprocess.STDOUT)
    deadline = time.time() + 90
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"app exited early; see {stack.WORK}/app_w{worker}.log")
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1).status_code == 200:
                return proc, port, tap
        except httpx.HTTPError:
            pass
        time.sleep(0.3)
    proc.kill()
    raise RuntimeError("app did not become healthy within 90 s")


def stop_app(proc: subprocess.Popen | None) -> None:
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--driver", choices=["adk", "voice", "live"], default="adk")
    ap.add_argument("--mock-port", type=int, required=True)
    ap.add_argument("--worker", type=int, default=0)
    a = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr, format="%(asctime)s %(name)s %(message)s")
    app, driver = None, None
    try:
        if a.driver == "live":
            app, app_port, tap = start_app(a.worker)
            driver = make_driver("live", app_port=app_port, tap=tap)
        else:
            driver = make_driver(a.driver)
        return await serve(driver, Account(a.mock_port), a.driver)
    finally:
        if driver is not None and hasattr(driver, "close"):
            with contextlib.suppress(Exception):
                await driver.close()
        stop_app(app)


async def serve(driver, account: Account, driver_name: str) -> int:
    print(f"READY {driver.version}", flush=True)
    loop = asyncio.get_running_loop()
    while True:
        line = await loop.run_in_executor(None, sys.stdin.readline)
        if not line:
            return 0
        sc = json.loads(line)
        res, spent = None, Usage()
        for attempt in range(1, SCENARIO_ATTEMPTS + 1):
            try:
                res = await run_scenario(driver, account, sc)
            except Exception as e:
                log.exception("scenario %s crashed", sc["id"])
                res = {"id": sc["id"], "category": sc["category"], "status": "error", "turns": [],
                       "failures": [{"turn": 0, "kind": "turn_error", "severity": "CORRECTNESS",
                                     "detail": scrub(f"{type(e).__name__}: {e}")[:400]}],
                       "usage": Usage().as_dict(), "driver": driver_name}
            res["attempts"] = attempt
            for k, v in res["usage"].items():  # quota spent by failed attempts counts too
                setattr(spent, k, getattr(spent, k) + v)
            res["usage"] = spent.as_dict()
            if any(quota_exhausted(f.get("detail", "")) for f in res.get("failures", [])):
                res["status"] = "quota"  # not graded; the parent stops the run and a later run retries it
                break
            if res["status"] != "error":
                break
            await asyncio.sleep(min(60, 5 * 2 ** attempt))  # rate limits clear with time
        print("RESULT " + json.dumps(res, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
