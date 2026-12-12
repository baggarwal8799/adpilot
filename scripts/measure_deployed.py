"""Measure the DEPLOYED stack end to end: the Cloud Run voice app (Gemini Live on Vertex AI) driving the Meta sandbox.

Run it after deploying, from a machine whose .env reaches the same ad accounts (only needed for --reset-cmd):

    uv run python scripts/measure_deployed.py --url 'wss://<host>/ws?key=<passcode>' --runs 10 \
        [--reset-cmd "uv run python scripts/seed_platforms.py"]
    uv run python scripts/measure_deployed.py --url 'wss://<host>/ws?key=<passcode>' --dry-run   # checks only

Each run opens a fresh WebSocket exactly like the browser page (a mic that streams silence between utterances, the
answer spoken only after AdPilot's question has finished playing), says the English question clip, says
"Yes, go ahead." after AdPilot has asked, and keeps the server's own per-cycle metrics message (latency marks and
cost are measured by the server, in adpilot/metrics.py). Then it puts the ad sets back: by voice ("Undo that." and
a yes), or with --reset-cmd, which is run after every run (and once before the first) instead.

A run that fails (cannot connect, wrong passcode, no proposal, not executed, timeout, quota) is recorded with its
reason and the next run goes ahead. Results: docs/numbers_deployed.json (rewritten after every run, "complete": false
until the end) and a short table on the console. The passcode is never printed or written.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import voice_e2e
from measured_numbers import pct

IST = timezone(timedelta(hours=5, minutes=30))
CLIPS = voice_e2e.CLIPS
DEFAULT_ENV = "Cloud Run asia-south1 + Vertex AI + Meta sandbox"
DEFAULT_OUT = ROOT / "docs" / "numbers_deployed.json"
WS_CLOSE_PASSCODE = 4401  # adpilot/server.py: a missing or wrong ?key= is told with this close code
FINAL_STATES = ("DONE", "PARTIAL", "FAILED", "DENIED", "EXPIRED", "SUPERSEDED")
QUOTA_HINTS = ("1011", "429", "quota", "resource_exhausted", "resource exhausted")
QUOTA_BACKOFF_S = 30.0  # wait this long before the next run after a quota error
FINAL_STATE_WAIT_S = 30.0  # after the yes: how long the proposal may take to reach a final state
# summary key -> (report["latency_s"] key, label for the console)
LATENCY = {
    "first_answer_s": ("question_to_first_spoken_answer", "Question -> first spoken answer"),
    "question_to_proposal_s": ("question_to_proposal", "Question -> proposal on screen"),
    "yes_to_platform_ack_s": ("approval_to_platform_ack", "Yes -> Meta accepted the change"),
    "yes_to_verified_s": ("approval_to_verified", "Yes -> change verified on Meta"),
    "agent_time_s": ("agent_time_question_to_action", "Agent time (excl. human)"),
}


class RunFailed(Exception):
    """A run could not be measured; the message is the reason recorded in the report."""


# ------------------------------------------------------------------------------------------------ url and checks
def redact(url: str) -> str:
    """The URL with the passcode replaced, safe to print and to write to the report."""
    u = urlsplit(url)
    q = [(k, "***" if k == "key" and v else v) for k, v in parse_qsl(u.query, keep_blank_values=True)]
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(q, safe="*"), ""))


def passcode(url: str) -> str:
    """The ?key= passcode in the URL ("" when there is none)."""
    return dict(parse_qsl(urlsplit(url).query, keep_blank_values=True)).get("key", "")


def scrub(text: str, url: str) -> str:
    """Remove the passcode (and the full URL) from an error message before it is printed or saved."""
    text = text.replace(url, redact(url))
    key = passcode(url)
    return text.replace(key, "***") if key else text


def _is_local(host: str) -> bool:
    return host in ("localhost", "127.0.0.1", "::1") or host.startswith("127.")


def check_args(args: argparse.Namespace) -> tuple[list[str], list[str]]:
    """(errors, warnings). Errors stop the run; warnings are printed."""
    errors, warnings = [], []
    u = urlsplit(args.url)
    if u.scheme not in ("ws", "wss"):
        errors.append(f"--url must start with ws:// or wss:// (got {u.scheme or 'no scheme'}://)")
    if not u.hostname:
        errors.append("--url has no host")
    if u.path.rstrip("/") != "/ws":
        warnings.append(f"--url path is {u.path or '/'!r}; the voice endpoint is /ws")
    remote = bool(u.hostname) and not _is_local(u.hostname)
    if remote and u.scheme == "ws":
        warnings.append("plain ws:// to a remote host: Cloud Run serves wss:// only")
    if remote and not passcode(args.url):
        warnings.append("no ?key= in --url: fine only if DEMO_PASSCODE is not set on the service")
    if args.runs < 1:
        errors.append("--runs must be at least 1")
    for name in ("turn_timeout", "run_timeout", "connect_timeout", "metrics_wait"):
        if getattr(args, name) <= 0:
            errors.append(f"--{name.replace('_', '-')} must be positive")
    if args.gap < 0:
        errors.append("--gap cannot be negative")
    clips = [args.question, args.yes] + ([] if args.reset_cmd else [args.undo])
    for c in clips:
        f = CLIPS / f"{c}.pcm"
        if not f.is_file():
            errors.append(f"clip missing: {f} (make it with: uv run python scripts/voice_matrix.py --make-clips)")
        elif f.stat().st_size < 3200 or f.stat().st_size % 2:
            errors.append(f"clip {f} is not 16 kHz 16-bit mono PCM of at least 0.1 s")
    if args.reset_cmd:
        try:
            argv = shlex.split(args.reset_cmd)
        except ValueError as e:
            argv = []
            errors.append(f"--reset-cmd does not parse: {e}")
        if argv and not shutil.which(argv[0]):
            errors.append(f"--reset-cmd: {argv[0]!r} not found on PATH")
        elif not argv and not errors:
            errors.append("--reset-cmd is empty")
    out = Path(args.out)
    parent = next((p for p in [out.parent, *out.parent.parents] if p.exists()), None)
    if out.is_dir():
        errors.append(f"--out {out} is a directory")
    elif parent is None or not parent.is_dir() or not _writable(parent):
        errors.append(f"--out {out}: cannot create it")
    return errors, warnings


def _writable(d: Path) -> bool:
    return os.access(d, os.W_OK)


# ------------------------------------------------------------------------------------------------ one run
def _runner_class():
    import websockets
    from voice_matrix import MRun  # imports websockets and httpx; only needed when really connecting

    class DeployedRun(MRun):
        """MRun (the browser-like client) that reports why a connection was refused or dropped."""

        def __init__(self, url: str, connect_timeout: float):
            super().__init__(url)
            self.connect_timeout = connect_timeout

        async def __aenter__(self):
            try:
                self.ws = await websockets.connect(self.url, max_size=None, open_timeout=self.connect_timeout)
            except Exception as e:  # DNS, TLS, HTTP 403/404/503 from the load balancer, timeout
                raise RunFailed(f"could not connect: {type(e).__name__}: {e}") from None
            self.reader = asyncio.create_task(self._read())
            ok = await self._wait_or_closed(lambda m: m.get("type") == "status" and m.get("state") == "connected",
                                            self.connect_timeout)
            if not ok:
                await self.ws.close()
                raise RunFailed(self.closed_reason() or "connected, but the server never said the session was ready")
            self._mic = asyncio.create_task(self._idle_mic())
            return self

        async def _wait_or_closed(self, pred, timeout: float) -> dict | None:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                hit = next((m for m in self.msgs if pred(m)), None)
                if hit or self.reader.done():
                    return hit
                await asyncio.sleep(0.05)
            return None

        def closed_reason(self) -> str:
            if not (self.reader and self.reader.done()):
                return ""
            if not self.reader.cancelled():
                self.reader.exception()  # retrieved: the close code below says why
            code, reason = getattr(self.ws, "close_code", None), getattr(self.ws, "close_reason", "") or ""
            errs = [m.get("message", "") for m in self.msgs if m.get("type") == "error"]
            if code == WS_CLOSE_PASSCODE:
                return f"passcode refused by the server ({reason or 'wrong or missing ?key='})"
            return f"connection closed (code {code}{', ' + reason if reason else ''})" + (
                f": {errs[-1]}" if errs else "")

        def check_open(self) -> None:
            why = self.closed_reason()
            if why:
                raise RunFailed(why)

        def proposals(self) -> list[dict]:
            return [m["proposal"] for m in self.msgs if m.get("type") == "proposal" and m.get("proposal")]

        async def wait_final(self, proposal_id: str, timeout: float) -> dict | None:
            m = await self._wait_or_closed(lambda m: m.get("type") == "proposal" and (m.get("proposal") or {}).get("id")
                                           == proposal_id and m["proposal"].get("state") in FINAL_STATES, timeout)
            return m["proposal"] if m else None

    return DeployedRun


def pick_report(msgs: list[dict]) -> dict | None:
    """The executed cycle's final metrics: the latest non-partial report that reached "verified" (the server
    re-sends a cycle's report when late token usage arrives, so the latest one with that cycle id wins)."""
    done = [m["report"] for m in msgs if m.get("type") == "metrics" and not m.get("partial") and m.get("report")
            and (m["report"].get("latency_s") or {}).get("approval_to_verified") is not None]
    if not done:
        return None
    cid = done[0].get("cycle_id")
    same = [r for r in done if r.get("cycle_id") == cid]
    return same[-1]


async def measure_once(rec: dict, args: argparse.Namespace, Runner) -> None:
    """One question -> proposal -> yes -> verified cycle (then the voice undo). Fills rec as it goes, so a timeout
    still leaves what was measured so far. Raises RunFailed with the reason."""
    async with Runner(args.url, args.connect_timeout) as r:
        await r.say(args.question)
        r.check_open()
        rec["tools"] = r.tools_called()
        props = r.proposals()
        if not props:
            raise RunFailed("no proposal after the question (agent said: "
                            f"{r.agent_text()[-200:] or 'nothing'})")
        p = props[-1]
        rec["proposal_id"], rec["proposal_items"] = p.get("id"), len(p.get("items") or [])
        start = len(r.msgs)
        await r.say(args.yes)
        r.check_open()
        final = await r.wait_final(p["id"], FINAL_STATE_WAIT_S)
        rec["tools"] = r.tools_called()
        rec["user"], rec["agent"] = r.user_text(), r.agent_text()
        if final is None:
            last = next((x for x in reversed(r.proposals()) if x.get("id") == p["id"]), p)
            raise RunFailed(f"the yes did not execute the proposal (state {last.get('state')})")
        rec["state"] = final["state"]
        rec["executed"] = final["state"] in ("DONE", "PARTIAL")
        if not rec["executed"]:
            raise RunFailed(f"proposal ended {final['state']} after the yes")
        deadline = time.monotonic() + args.metrics_wait
        report = None
        while time.monotonic() < deadline and report is None:
            report = pick_report(r.msgs[start:])
            await asyncio.sleep(0.2)
        await asyncio.sleep(1.5)  # a late token-usage update re-sends the same cycle's report
        report = pick_report(r.msgs[start:]) or report
        if report is None:
            raise RunFailed("executed, but the server sent no final metrics for the cycle")
        rec["report"] = report
        if args.reset_cmd:
            return
        # Put the ad sets back by voice, in the same session (a proposal never outlives its session).
        try:
            before = {x.get("id") for x in r.proposals()}
            await r.say(args.undo)
            r.check_open()
            undo = next((x for x in reversed(r.proposals()) if x.get("id") not in before and x.get("kind") == "undo"),
                        None)
            if undo is None:
                rec["cleanup"] = "voice undo: AdPilot did not propose an undo"
                return
            await r.say(args.yes)
            fin = await r.wait_final(undo["id"], FINAL_STATE_WAIT_S)
            rec["cleanup"] = f"voice undo: {fin['state'] if fin else 'not executed'}"
        except Exception as e:  # the measurement above is already good; only the clean-up failed
            rec["cleanup"] = scrub(f"voice undo failed: {type(e).__name__}: {e}", args.url)


async def run_reset(cmd: str, timeout: float) -> str:
    """Run the --reset-cmd (in a thread, killing its whole process group on timeout); returns a one-line result."""
    def go() -> str:
        try:
            proc = subprocess.Popen(shlex.split(cmd), cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, start_new_session=True)
        except OSError as e:
            return f"reset command could not start: {e}"
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)  # the whole group: `uv run` leaves its python child otherwise
            proc.communicate()
            return f"reset command timed out after {timeout:.0f}s"
        p = subprocess.CompletedProcess(proc.args, proc.returncode, out, err)
        tail = (p.stdout or p.stderr or "").strip().splitlines()[-1:] or [""]
        return f"reset command exit {p.returncode}" + (f": {tail[0][:160]}" if p.returncode else "")

    return await asyncio.to_thread(go)


# ------------------------------------------------------------------------------------------------ report
def _round(x: float | None, digits: int = 3) -> float | None:
    return None if x is None else round(x, digits)


def summarise(runs: list[dict], args: argparse.Namespace, complete: bool) -> dict:
    """The report: run counts, failures, p50/p90 of each latency and of the cost, and every run's record."""
    ok = [r for r in runs if r.get("ok")]

    def series(key: str) -> list[float]:
        return [x for x in ((r["report"].get("latency_s") or {}).get(key) for r in ok) if x is not None]

    out: dict = {
        "generated_ist": datetime.now(IST).strftime("%d %b %Y %H:%M IST"),
        "environment": args.environment,
        "endpoint": redact(args.url),
        "complete": complete,
        "runs_requested": args.runs,
        "runs_attempted": len(runs),
        "n": len(ok),
        "runs_failed": len(runs) - len(ok),
        "failures": [{"run": r["run"], "reason": r.get("error", "")} for r in runs if not r.get("ok")],
        "question_clip": args.question,
        "yes_clip": args.yes,
        "cleanup": "reset command" if args.reset_cmd else f"voice undo ({args.undo} + {args.yes})",
    }
    for name, (key, _) in LATENCY.items():
        xs = series(key)
        out[f"{name}_p50"], out[f"{name}_p90"] = _round(pct(xs, .5)), _round(pct(xs, .9))
        out[f"{name}_n"] = len(xs)
    cost_inr = [r["report"]["cost"].get("total_inr") for r in ok if r["report"].get("cost")]
    cost_usd = [r["report"]["cost"].get("total_usd") for r in ok if r["report"].get("cost")]
    cost_inr, cost_usd = [x for x in cost_inr if x is not None], [x for x in cost_usd if x is not None]
    out["cost_inr_p50"], out["cost_inr_p90"] = _round(pct(cost_inr, .5)), _round(pct(cost_inr, .9))
    out["cost_usd_p50"], out["cost_usd_p90"] = _round(pct(cost_usd, .5), 6), _round(pct(cost_usd, .9), 6)
    out["cost_n"] = len(cost_inr)
    models = sorted({r["report"].get("model") for r in ok if r["report"].get("model")})
    out["models"] = models
    pricing = next((r["report"]["cost"] for r in ok if r["report"].get("cost")), {})
    out["pricing_source"], out["usd_inr"] = pricing.get("pricing_source"), pricing.get("usd_inr")
    out["runs"] = runs
    return out


def _cell(v: float | None, unit: str) -> str:
    return "—" if v is None else (f"₹{v:.2f}" if unit == "INR" else f"{v:.2f}s")


def table(s: dict) -> str:
    """The console summary: p50 / p90 / n per metric, then the failed runs."""
    rows = [(label, s.get(f"{k}_p50"), s.get(f"{k}_p90"), s.get(f"{k}_n"), "s") for k, (_, label) in LATENCY.items()]
    rows.append(("Cost per optimisation", s.get("cost_inr_p50"), s.get("cost_inr_p90"), s.get("cost_n"), "INR"))
    w = max(len(r[0]) for r in rows)
    lines = [f"{s['environment']}  ·  {s['endpoint']}",
             f"{'Metric':<{w}}  {'p50':>9}  {'p90':>9}  {'n':>3}", "-" * (w + 28)]
    for label, p50, p90, n, unit in rows:
        lines.append(f"{label:<{w}}  {_cell(p50, unit):>9}  {_cell(p90, unit):>9}  {n:>3}")
    lines.append(f"{s['n']}/{s['runs_attempted']} runs measured, {s['runs_failed']} failed")
    lines += [f"  run {x['run']}: {x['reason']}" for x in s["failures"]]
    return "\n".join(lines)


def write(path: Path, summary: dict) -> None:
    """Write the report atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str) + "\n")
    tmp.replace(path)


# ------------------------------------------------------------------------------------------------ main
def parse(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True, help="wss://<host>/ws?key=<passcode> (quote it in the shell)")
    ap.add_argument("--runs", type=int, default=10)
    ap.add_argument("--reset-cmd", default="", help="run after every run (and once before the first) instead of the "
                                                    "voice undo, e.g. \"uv run python scripts/seed_platforms.py\"")
    ap.add_argument("--question", default="q_en_ye", help="question clip in var/clips (default: q_en_ye, "
                                                         "'Why did the Wedding Season Sale ROAS drop yesterday?')")
    ap.add_argument("--yes", default="yes_en", help="approval clip (default yes_en 'Yes, go ahead.'; "
                                                    "yes_hi = 'Haan, kar do.')")
    ap.add_argument("--undo", default="undo_en", help="undo clip for the voice clean-up (default undo_en 'Undo that.')")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--environment", default=DEFAULT_ENV)
    ap.add_argument("--connect-timeout", type=float, default=30.0, help="seconds to connect (Cloud Run cold start)")
    ap.add_argument("--turn-timeout", type=float, default=60.0, help="max seconds to wait for one agent turn")
    ap.add_argument("--run-timeout", type=float, default=300.0, help="max seconds for one whole run")
    ap.add_argument("--metrics-wait", type=float, default=10.0, help="seconds to wait for the cycle's metrics")
    ap.add_argument("--gap", type=float, default=3.0, help="seconds between runs")
    ap.add_argument("--dry-run", action="store_true", help="check the arguments and clips, connect to nothing")
    return ap.parse_args(argv)


async def _measure_run(i: int, args: argparse.Namespace, Runner: type) -> dict:
    """Measure run number i and clean up after it; returns its record (never raises)."""
    rec: dict = {"run": i, "ok": False, "started_ist": datetime.now(IST).strftime("%H:%M:%S IST")}
    t0 = time.monotonic()
    try:
        await asyncio.wait_for(measure_once(rec, args, Runner), args.run_timeout)
        rec["ok"] = True
    except RunFailed as e:
        rec["error"] = scrub(str(e), args.url)
    except TimeoutError:
        if rec.get("report") and rec.get("executed"):
            rec["ok"] = True  # measured; the run timeout hit during the clean-up only
            rec.setdefault("cleanup", f"voice undo: timed out after {args.run_timeout:.0f}s")
        else:
            rec["error"] = f"run timed out after {args.run_timeout:.0f}s"
    except Exception as e:  # a crash in one run is recorded; the next run still goes ahead
        rec["error"] = scrub(f"crashed: {type(e).__name__}: {e}", args.url)
    rec["secs"] = round(time.monotonic() - t0, 1)
    if rec.get("report"):
        lat = rec["report"].get("latency_s") or {}
        rec["latency_s"] = {k: lat.get(v) for k, (v, _) in LATENCY.items()}
        rec["cost_inr"] = (rec["report"].get("cost") or {}).get("total_inr")
    if args.reset_cmd:
        rec["cleanup"] = await run_reset(args.reset_cmd, args.run_timeout)
    elif rec.get("executed") and "cleanup" not in rec:
        rec["cleanup"] = "voice undo: not reached (run failed after the change); restore the ad sets by hand"
    return rec


def _progress_line(i: int, args: argparse.Namespace, rec: dict) -> str:
    lat = rec.get("latency_s") or {}
    return (f"[{i}/{args.runs}] {'OK  ' if rec['ok'] else 'FAIL'} {rec['secs']:>6}s"
            + (f"  answer {lat.get('first_answer_s')}s · proposal {lat.get('question_to_proposal_s')}s · "
               f"yes->verified {lat.get('yes_to_verified_s')}s · ₹{rec.get('cost_inr')}" if rec["ok"] else
               f"  {rec.get('error')}")
            + (f"  [{rec['cleanup']}]" if rec.get("cleanup") else ""))


async def amain(args: argparse.Namespace) -> int:
    """Run the measurements, rewriting the report after each run; returns 0 if at least one run was measured."""
    voice_e2e.MAX_TURN_WAIT_S = args.turn_timeout  # read by Run._wait_turns_settle
    Runner = _runner_class()
    out = Path(args.out)
    runs: list[dict] = []
    if args.reset_cmd:
        print("reset before the first run:", await run_reset(args.reset_cmd, args.run_timeout), flush=True)
    for i in range(1, args.runs + 1):
        rec = await _measure_run(i, args, Runner)
        runs.append(rec)
        write(out, summarise(runs, args, complete=False))
        print(_progress_line(i, args, rec), flush=True)
        if (not args.reset_cmd and rec.get("executed")
                and not str(rec.get("cleanup", "")).startswith(("voice undo: DONE", "voice undo: PARTIAL"))):
            # The ad sets may still be paused: every later run would find nothing to pause. Stop here.
            print("Stopping: the last run changed the ad sets and the undo did not complete. Restore them (say "
                  "'Undo that', or run scripts/seed_platforms.py), then run again, or use --reset-cmd.", flush=True)
            break
        if i < args.runs:
            quota = any(h in (rec.get("error") or "").lower() for h in QUOTA_HINTS)
            await asyncio.sleep(QUOTA_BACKOFF_S if quota else args.gap)  # back off once on a quota error
    summary = summarise(runs, args, complete=True)
    write(out, summary)
    print()
    print(table(summary))
    print(f"report: {out}")
    return 0 if summary["n"] else 1


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    errors, warnings = check_args(args)
    for w in warnings:
        print("warning:", w)
    for e in errors:
        print("error:", e)
    if errors:
        return 2
    if args.dry_run:
        clean = f"run {args.reset_cmd!r} before the first run and after every run" if args.reset_cmd else \
            f"undo by voice ({args.undo} then {args.yes})"
        print(f"dry run OK: {args.runs} run(s) against {redact(args.url)}\n"
              f"  each run: say {args.question}, then {args.yes} once AdPilot has asked; then {clean}\n"
              f"  timeouts: connect {args.connect_timeout:.0f}s, turn {args.turn_timeout:.0f}s, "
              f"run {args.run_timeout:.0f}s\n  report: {args.out}  (environment: {args.environment})")
        return 0
    return asyncio.run(amain(args))


if __name__ == "__main__":
    raise SystemExit(main())
