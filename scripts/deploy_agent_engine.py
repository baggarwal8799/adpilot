"""Deploy the AdPilot ADK agent to Vertex AI Agent Engine (for Gemini Enterprise).

    uv run --group deploy python scripts/deploy_agent_engine.py --project P --region us-central1 \
        --bucket gs://P-adpilot-staging [--service-account adpilot-agent@P.iam.gserviceaccount.com] [--update RESOURCE]

Reads .env for the Meta / data settings and var/catalog.json for the seeded ids, and passes them
to the agent as environment variables. The Meta token is passed as a Secret Manager reference, never as a plain
value. Prints the resource name to paste into Gemini Enterprise.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "agent_engine"))

from adpilot.config import load_dotenv  # same .env rules as the app (quotes, trailing comments; the shell wins)

PLAIN_ENV = ["META_GRAPH_BASE", "META_AD_ACCOUNT_ID", "TEXT_MODEL", "TEXT_MODEL_LOCATION", "BQ_DATASET", "BQ_TABLE",
             "BQ_AD_TABLE", "BQ_BREAKDOWN_TABLE",
             "FIRESTORE_COLLECTION", "PROPOSAL_TTL_S", "MAX_BUDGET_CHANGE_PCT", "MIN_DAILY_BUDGET_MINOR", "OPERATOR_NAME",
             "APPROVERS"]
# AS_OF is never forwarded: the agent uses the real date and the store rolls the data forward (data/store.py).
SECRET_ENV = {"META_ACCESS_TOKEN": "adpilot-meta-token"}
PINNED_PACKAGES = ["google-adk", "google-cloud-aiplatform", "httpx", "google-cloud-bigquery", "google-cloud-firestore",
                   "pydantic"]
AGENT_DESCRIPTION = ("Finds what changed in Meta ad performance and why; pauses, resumes and re-budgets ad sets only "
                     "after the buyer approves.")


def stage_packages() -> list[str]:
    """Copy both packages into a fresh folder and chdir there, so Agent Engine sees them at the top level."""
    stage = Path(tempfile.mkdtemp(prefix="adpilot-stage-"))
    for src in (ROOT / "adpilot", ROOT / "agent_engine" / "adpilot_agent"):
        shutil.copytree(src, stage / src.name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    os.chdir(stage)
    return ["adpilot", "adpilot_agent"]


def _locked_version(lock: str, name: str) -> str:
    """The version uv.lock pins for a package, or "" when it is not in the lock."""
    i = lock.find(f'name = "{name}"\nversion = "')
    return lock[i:].split('version = "', 1)[1].split('"', 1)[0] if i >= 0 else ""


def requirements() -> list[str]:
    """The agent's runtime requirements, pinned to the versions in uv.lock."""
    lock = (ROOT / "uv.lock").read_text()
    pins = {n: _locked_version(lock, n) for n in PINNED_PACKAGES}
    req = [f"google-cloud-aiplatform[agent_engines,adk]=={pins['google-cloud-aiplatform']}"]
    req += [f"{n}=={v}" for n, v in pins.items() if n != "google-cloud-aiplatform" and v]
    return req


def agent_env(catalog_path: Path) -> dict[str, Any]:
    """Environment for the deployed agent: plain settings from .env, the catalog, and secrets by reference only."""
    env: dict[str, Any] = {k: os.environ[k] for k in PLAIN_ENV if os.environ.get(k)}
    env.update(DATA_BACKEND="bigquery", AUDIT_BACKEND="firestore", GOOGLE_GENAI_USE_VERTEXAI="TRUE",
               CATALOG_JSON=json.dumps(json.loads(catalog_path.read_text()), separators=(",", ":")))
    for k, secret in SECRET_ENV.items():
        env[k] = {"secret": secret, "version": "latest"}
    return env


def _parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--region", default="us-central1")
    ap.add_argument("--bucket", required=True, help="gs://... staging bucket")
    ap.add_argument("--service-account", default="", help="runtime service account (recommended)")
    ap.add_argument("--update", default="", help="existing resource name to update instead of creating")
    ap.add_argument("--display-name", default="AdPilot")
    return ap.parse_args()


def main() -> None:
    args = _parse_args()
    if not args.bucket.startswith("gs://"):
        sys.exit("--bucket must start with gs://")

    load_dotenv(ROOT / ".env")
    catalog_path = ROOT / "var" / "catalog.json"
    if not catalog_path.exists():
        sys.exit("var/catalog.json is missing: run scripts/seed_platforms.py against the sandbox first.")
    env = agent_env(catalog_path)

    import vertexai
    from vertexai.agent_engines import AdkApp

    os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")
    from adpilot_agent.agent import root_agent  # imported only now: it reads the environment set above

    client = vertexai.Client(project=args.project, location=args.region)
    config = {
        "display_name": args.display_name,
        "description": AGENT_DESCRIPTION,
        "staging_bucket": args.bucket,
        "requirements": requirements(),
        # Agent Engine unpacks extra_packages into /code keeping the paths AS GIVEN, and the agent is pickled by
        # reference to `adpilot_agent.agent`. So both packages must sit at the top level: stage them and use
        # relative names from there.
        "extra_packages": stage_packages(),
        "env_vars": env,
    }
    if args.service_account:
        config["service_account"] = args.service_account
    app = AdkApp(agent=root_agent)
    print("Deploying (this takes 3–8 minutes)…", flush=True)
    if args.update:
        remote = client.agent_engines.update(name=args.update, agent=app, config=config)
    else:
        remote = client.agent_engines.create(agent=app, config=config)
    print("\nDeployed. Resource name (paste this into Gemini Enterprise):")
    print(remote.api_resource.name)


if __name__ == "__main__":
    main()
