"""AdPilot QA scenario harness: runs the corpus at TEXT level through the real tool core and the real Gemini model,
against local Meta mocks and local SQLite data. Deterministic checks decide pass/fail; an optional LLM judge
scores tone and clarity separately.

Always launch it with the memory cap and the key loaded by uv (the harness never reads .env itself):

    ~/.local/bin/safe.sh -m 3G uv run --env-file .env python scripts/qa/run_qa.py run --sample 20
    ... run --only perf_lookup-001,undo-003          # exact scenarios
    ... run --category budget_shift --limit 5        # first 5 of a category
    ... run --driver voice --sample 20               # the voice prompt on the text model instead of the ADK agent
    ... run --sample 60 --judge                      # also score tone/clarity (one extra model call per scenario)
    uv run --offline python scripts/qa/run_qa.py report [--out DIR]   # rebuild report.md from results.jsonl

Results go to scripts/qa/out/<driver>/results.jsonl (one line per scenario; a rerun skips ids already there
unless --rerun, and always retries errors). report.md is rewritten after every run.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path[:0] = [str(HERE), str(ROOT)]

import stack
from report import load_results, write_report

CORPUS = HERE / "corpus.jsonl"
OUT = HERE / "out"
WORKER_TIMEOUT_S = 900


def detect_version() -> str:
    tools = (ROOT / "adpilot" / "tools.py").read_text()
    agent = (ROOT / "agent_engine" / "adpilot_agent" / "agent.py").read_text()
    return "v2" if "def morning_brief" in tools and "sub_agents" in agent else "v1"


def select(corpus: list[dict], a: argparse.Namespace, version: str) -> list[dict]:
    xs = corpus
    if a.only:
        want = set(a.only.split(","))
        return [s for s in xs if s["id"] in want]
    if a.category:
        cats = set(a.category.split(","))
        xs = [s for s in xs if s["category"] in cats]
    req = version if a.requires == "auto" else a.requires
    if req == "v1":
        xs = [s for s in xs if s["requires"] == "v1"]
    if a.sample:
        xs = stratified(xs, a.sample, a.seed)
    if a.limit:
        xs = xs[:a.limit]
    return xs


def stratified(xs: list[dict], n: int, seed: int) -> list[dict]:
    """n scenarios spread over the categories (round-robin over a seeded shuffle of each), so a small sample still
    touches every kind of conversation."""
    rng = random.Random(seed)
    by: dict[str, list[dict]] = defaultdict(list)
    for s in xs:
        by[s["category"]].append(s)
    for v in by.values():
        rng.shuffle(v)
    cats = sorted(by)
    rng.shuffle(cats)
    out: list[dict] = []
    while len(out) < n and any(by[c] for c in cats):
        for c in cats:
            if by[c] and len(out) < n:
                out.append(by[c].pop())
    return out


class Worker:
    def __init__(self, i: int, port: int, driver: str, logs: Path):
        self.i, self.port, self.driver, self.logs = i, port, driver, logs
        self.proc: asyncio.subprocess.Process | None = None
        self.version = ""

    async def start(self) -> None:
        env = stack.base_env(mock_port=self.port, work=stack.WORK, worker=self.i, secrets=True)
        err = (self.logs / f"worker{self.i}.log").open("ab")
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-u", str(HERE / "worker.py"), "--driver", self.driver, "--mock-port", str(self.port),
            "--worker", str(self.i),
            cwd=ROOT, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=err,
            limit=2 ** 24)
        line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=180)
        if not line.startswith(b"READY"):
            raise RuntimeError(f"worker {self.i} failed to start; see {self.logs}/worker{self.i}.log")
        self.version = line.decode().split()[1]

    async def run(self, sc: dict) -> dict:
        assert self.proc and self.proc.stdin and self.proc.stdout
        self.proc.stdin.write((json.dumps(sc, ensure_ascii=False) + "\n").encode())
        await self.proc.stdin.drain()
        while True:
            line = await asyncio.wait_for(self.proc.stdout.readline(), timeout=WORKER_TIMEOUT_S)
            if not line:
                raise RuntimeError(f"worker {self.i} exited")
            if line.startswith(b"RESULT "):
                return json.loads(line[7:])

    async def stop(self) -> None:
        """Close stdin (the worker exits by itself); kill only this worker's own PID if it hangs."""
        if self.proc is None or self.proc.returncode is not None:
            return
        if self.proc.stdin:
            self.proc.stdin.close()
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=20)
        except TimeoutError:
            self.proc.kill()
            await self.proc.wait()


async def run(a: argparse.Namespace) -> int:
    version = detect_version()
    corpus = [json.loads(line) for line in CORPUS.read_text(encoding="utf-8").splitlines() if line.strip()]
    todo = select(corpus, a, version)
    out = a.out or OUT / a.driver
    out.mkdir(parents=True, exist_ok=True)
    (out / "logs").mkdir(exist_ok=True)
    results_path = out / "results.jsonl"
    done = {r["id"] for r in load_results(results_path) if r.get("status") in ("pass", "fail")}
    if not a.rerun:
        todo = [s for s in todo if s["id"] not in done]
    print(f"code version {version}; {len(todo)} scenario(s) to run with driver {a.driver}, "
          f"{min(a.workers, len(todo))} worker(s)", flush=True)
    if not todo:
        write_report(out, judge=a.judge)
        return 0
    n = max(1, min(a.workers, len(todo), 4))  # concurrency limit 4: a borrowed key, rate limits
    st = await asyncio.to_thread(stack.start, n, force=a.fresh_data)
    workers = [Worker(i, m.port, a.driver, out / "logs") for i, m in enumerate(st.mocks)]
    queue: asyncio.Queue[dict] = asyncio.Queue()
    for s in todo:
        queue.put_nowait(s)
    t0, counts = time.monotonic(), defaultdict(int)
    lock = asyncio.Lock()
    budget = {"calls": 0, "stop": ""}

    async def drive(w: Worker) -> None:
        await w.start()
        restarts = 0
        while not queue.empty() and not budget["stop"]:
            sc = queue.get_nowait()
            try:
                res = await w.run(sc)
            except (TimeoutError, RuntimeError) as e:
                res = {"id": sc["id"], "category": sc["category"], "status": "error", "turns": [], "usage": {},
                       "failures": [{"turn": 0, "kind": "turn_error", "severity": "CORRECTNESS",
                                     "detail": f"worker: {type(e).__name__} {e}"[:300]}]}
                await w.stop()
                restarts += 1
                if restarts > 2:
                    budget["stop"] = budget["stop"] or f"worker {w.i} keeps dying; see its log"
                    break
                await w.start()
            async with lock:
                budget["calls"] += int((res.get("usage") or {}).get("calls", 0))
                if res["status"] == "quota":
                    budget["stop"] = "the model's daily quota is exhausted (429 per-day / free tier)"
                elif a.max_calls and budget["calls"] >= a.max_calls:
                    budget["stop"] = f"call budget reached ({budget['calls']} >= --max-calls {a.max_calls})"
                with results_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(res, ensure_ascii=False) + "\n")
                counts[res["status"]] += 1
                done_n = sum(counts.values())
                kinds = sorted({x["kind"] for x in res.get("failures", [])})
                print(f"[{done_n}/{len(todo)} {time.monotonic() - t0:5.0f}s] {res['status']:5s} {sc['id']:28s} "
                      f"calls={res.get('usage', {}).get('calls', 0)} {','.join(kinds)}", flush=True)

    try:
        await asyncio.gather(*(drive(w) for w in workers))
    finally:
        for w in workers:
            await w.stop()
        st.stop()
    print(f"done in {time.monotonic() - t0:.0f}s: {dict(counts)}; {budget['calls']} model calls", flush=True)
    if budget["stop"]:
        print(f"STOPPED EARLY: {budget['stop']}. {queue.qsize()} scenario(s) not started; rerun to resume.",
              flush=True)
    if a.judge and not budget["stop"]:
        from judge import judge_results
        await judge_results(out, ids={s["id"] for s in todo})
    path = write_report(out, judge=a.judge)
    print(f"report: {path}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="AdPilot QA scenario harness")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run scenarios")
    r.add_argument("--driver", choices=["adk", "voice", "live"], default="adk")
    r.add_argument("--sample", type=int, default=0, help="stratified sample of N scenarios across categories")
    r.add_argument("--limit", type=int, default=0, help="at most N scenarios (after the other filters)")
    r.add_argument("--only", default="", help="comma-separated scenario ids")
    r.add_argument("--category", default="", help="comma-separated categories")
    r.add_argument("--requires", choices=["auto", "v1", "v2"], default="auto",
                   help="auto: v1-only scenarios on v1 code, everything on v2 code")
    r.add_argument("--workers", type=int, default=4)
    r.add_argument("--seed", type=int, default=7)
    r.add_argument("--out", type=Path, default=None)
    r.add_argument("--rerun", action="store_true", help="run ids that already have a result")
    r.add_argument("--fresh-data", action="store_true", help="re-seed the mock and reload the data")
    r.add_argument("--judge", action="store_true", help="LLM-judge tone/clarity (1-5) after the run")
    r.add_argument("--max-calls", type=int, default=0,
                   help="stop dispatching once this many model calls were spent (borrowed-key budget)")
    p = sub.add_parser("report", help="rewrite report.md from results.jsonl")
    p.add_argument("--driver", choices=["adk", "voice", "live"], default="adk")
    p.add_argument("--out", type=Path, default=None)
    q = sub.add_parser("rescore", help="re-run the reply checks on results.jsonl with the current checks (no model)")
    q.add_argument("--driver", choices=["adk", "voice", "live"], default="adk")
    q.add_argument("--out", type=Path, default=None)
    j = sub.add_parser("judge", help="LLM-judge finished scenarios that have no score yet")
    j.add_argument("--driver", choices=["adk", "voice", "live"], default="adk")
    j.add_argument("--out", type=Path, default=None)
    a = ap.parse_args()
    if a.cmd == "run":
        return asyncio.run(run(a))
    out = a.out or OUT / a.driver
    if a.cmd == "rescore":
        from rescore import rescore_file
        corpus = {s["id"]: s for s in (json.loads(x) for x in CORPUS.read_text(encoding="utf-8").splitlines() if x)}
        n, changed = rescore_file(out / "results.jsonl", corpus)
        print(f"rescored {n} result(s), {changed} changed status")
    if a.cmd == "judge":
        from judge import judge_results
        asyncio.run(judge_results(out))
    print(write_report(out, judge=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
