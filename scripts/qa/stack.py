"""The local, fully mocked stack the QA harness runs against: one Meta mock per worker, one seeded catalog and one
SQLite database shared read-only by all workers. Nothing here touches the real Meta API, BigQuery or Cloud Run.

Setup (cached in scripts/qa/.work, rebuilt when the scenario, simulator, store, loader, seeder or mock change):
  1. start a throwaway mock, run scripts/seed_platforms.py against it (writes catalog.json), stop it;
  2. run scripts/load_data.py into .work/adpilot.db with that catalog (so data and mock share object ids);
  3. per worker: copy the seeded mock state and start a mock on a free port (never 8092/8765/8080/8781).
Every worker gets its own mock so concurrent scenarios never see each other's pauses.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
WORK = HERE / ".work"
RESERVED_PORTS = {8092, 8765, 8080, 8781}
MOCK_TOKEN = "mock-meta-token"
MOCK_ACCOUNT = "act_1000000000000001"
FINGERPRINT_FILES = ["adpilot/data/scenario.json", "adpilot/data/simulate.py", "adpilot/data/catalog.py",
                     "adpilot/data/store.py", "adpilot/data/schema.py", "scripts/load_data.py",
                     "scripts/seed_platforms.py", "mock/meta_graph.py"]
# Never passed to the mock, seeder or loader: they need no model.
SECRET_ENV = ("GEMINI_API_KEY", "GOOGLE_API_KEY")


def free_port() -> int:
    for _ in range(50):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port not in RESERVED_PORTS:
            return port
    raise RuntimeError("no free port")


def base_env(*, mock_port: int, work: Path, worker: int | None = None, secrets: bool = False) -> dict[str, str]:
    """Settings for every child: local mock, local SQLite, a private audit file, .env never read by the app
    (the model key arrives only through `uv run --env-file .env` in the parent, and only workers get it)."""
    env = {k: v for k, v in os.environ.items() if secrets or k not in SECRET_ENV}
    env.pop("AS_OF", None)  # today in IST; the store rolls the data so its last day is yesterday
    tag = f"w{worker}" if worker is not None else "setup"
    env.update({
        "ADPILOT_NO_DOTENV": "1", "KEEP_AS_OF": "1", "PYTHONUNBUFFERED": "1",
        "META_GRAPH_BASE": f"http://127.0.0.1:{mock_port}/v27.0", "META_ACCESS_TOKEN": MOCK_TOKEN,
        "META_AD_ACCOUNT_ID": MOCK_ACCOUNT, "META_APP_SECRET": "", "META_PAGE_ID": "",
        "DATA_BACKEND": "sqlite", "SQLITE_PATH": str(work / "adpilot.db"), "AUDIT_BACKEND": "jsonl",
        "AUDIT_PATH": str(work / f"audit_{tag}.jsonl"), "CATALOG_PATH": str(work / "catalog.json"),
        "PLATFORM_READ_CACHE_S": "0",   # a reset between scenarios must be seen at once
        "PROPOSAL_TTL_S": "600",        # model retries on a borrowed key can be slow; expiry is not under test
        "DEMO_RESET_ON_CLOSE": "false", "GOOGLE_GENAI_USE_VERTEXAI": "FALSE",
        "MOCK_META_TOKEN": MOCK_TOKEN, "MOCK_META_AD_ACCOUNT_ID": MOCK_ACCOUNT, "MOCK_FAULT_SLEEP_S": "1",
    })
    return env


@dataclass
class Mock:
    port: int
    proc: subprocess.Popen
    state: Path

    def stop(self) -> None:
        """Stop exactly this mock (its own PID), never by pattern."""
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


def start_mock(state: Path, work: Path, log: Path) -> Mock:
    port = free_port()
    env = base_env(mock_port=port, work=work)
    env["MOCK_META_STATE"] = str(state)
    with log.open("ab") as f:
        proc = subprocess.Popen([sys.executable, "scripts/run_mocks.py", "--meta-port", str(port)], cwd=ROOT,
                                env=env, stdout=f, stderr=subprocess.STDOUT)
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"mock on {port} exited early; see {log}")
        try:
            if httpx.get(f"http://127.0.0.1:{port}/__mock__/state", timeout=1).status_code == 200:
                return Mock(port, proc, state)
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    proc.kill()
    raise RuntimeError(f"mock on {port} did not start; see {log}")


def _fingerprint() -> str:
    h = hashlib.sha256()
    for rel in FINGERPRINT_FILES:
        p = ROOT / rel
        h.update(rel.encode())
        h.update(p.read_bytes() if p.exists() else b"-")
    return h.hexdigest()[:16]


def _run(cmd: list[str], env: dict[str, str], log: Path) -> None:
    with log.open("ab") as f:
        r = subprocess.run(cmd, cwd=ROOT, env=env, stdout=f, stderr=subprocess.STDOUT, timeout=900, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd[1:3])} failed ({r.returncode}); see {log}")


def prepare(work: Path = WORK, *, force: bool = False) -> None:
    """Seed a mock and load the data once per code fingerprint."""
    work.mkdir(parents=True, exist_ok=True)
    stamp = work / "fingerprint"
    fp = _fingerprint()
    ready = all((work / n).exists() for n in ("mock_seed.json", "catalog.json", "adpilot.db"))
    if ready and not force and stamp.exists() and stamp.read_text() == fp:
        return
    log = work / "setup.log"
    seed_state = work / "mock_seed.json"
    seed_state.unlink(missing_ok=True)
    (work / "catalog.json").unlink(missing_ok=True)
    m = start_mock(seed_state, work, log)
    try:
        _run([sys.executable, "scripts/seed_platforms.py"], base_env(mock_port=m.port, work=work), log)
    finally:
        m.stop()
    data_dir = work / "data"
    data_dir.mkdir(exist_ok=True)
    _run([sys.executable, "scripts/load_data.py", "--out-dir", str(data_dir)],
         base_env(mock_port=m.port, work=work), log)
    stamp.write_text(fp)


@dataclass
class Stack:
    work: Path
    mocks: list[Mock] = field(default_factory=list)

    def stop(self) -> None:
        for m in self.mocks:
            m.stop()


def start(n_workers: int, work: Path = WORK, *, force: bool = False) -> Stack:
    prepare(work, force=force)
    st = Stack(work)
    try:
        for i in range(n_workers):
            state = work / f"mock_w{i}.json"
            shutil.copyfile(work / "mock_seed.json", state)
            st.mocks.append(start_mock(state, work, work / f"mock_w{i}.log"))
    except Exception:
        st.stop()
        raise
    return st
