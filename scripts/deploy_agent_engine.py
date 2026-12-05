"""Deploy the AdPilot ADK agent to Vertex AI Agent Engine (for Gemini Enterprise).

    uv run --group deploy python scripts/deploy_agent_engine.py --project P --region us-central1 \
        --bucket gs://P-adpilot-staging [--service-account adpilot-agent@P.iam.gserviceaccount.com] [--update RESOURCE]

Reads .env for the Meta / Google Ads / data settings and var/catalog.json for the seeded ids, and passes them
to the agent as environment variables. Secrets (Meta token, Google OAuth secret + refresh token) are passed as
Secret Manager references, never as plain values. Prints the resource name to paste into Gemini Enterprise.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "agent_engine"))

PLAIN_ENV = ["META_GRAPH_BASE", "META_AD_ACCOUNT_ID", "GOOGLE_ADS_ENABLED", "GOOGLE_ADS_BASE", "GOOGLE_OAUTH_TOKEN_URL",
             "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_ADS_CUSTOMER_ID", "GOOGLE_ADS_LOGIN_CUSTOMER_ID", "TEXT_MODEL", "TEXT_MODEL_LOCATION",
             "BQ_DATASET", "BQ_TABLE", "FIRESTORE_COLLECTION", "PROPOSAL_TTL_S", "MAX_BUDGET_CHANGE_PCT",
             "MIN_DAILY_BUDGET_MINOR", "OPERATOR_NAME"]
# AS_OF is never forwarded: the agent uses the real date and the store rolls the data forward (data/store.py).
SECRET_ENV = {"META_ACCESS_TOKEN": "adpilot-meta-token", "GOOGLE_OAUTH_CLIENT_SECRET": "adpilot-google-oauth-secret",
              "GOOGLE_OAUTH_REFRESH_TOKEN": "adpilot-google-refresh-token"}


def load_dotenv(path: Path) -> None:
    """Same .env rules as the app (quotes, trailing comments; the shell wins)."""
    from adpilot.config import load_dotenv as _load

    _load(path)


def stage_packages() -> list[str]:
    import shutil
    import tempfile

    stage = Path(tempfile.mkdtemp(prefix="adpilot-stage-"))
    for src in (ROOT / "adpilot", ROOT / "agent_engine" / "adpilot_agent"):
        shutil.copytree(src, stage / src.name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    os.chdir(stage)
    return ["adpilot", "adpilot_agent"]


def requirements() -> list[str]:
    lock = (ROOT / "uv.lock").read_text()
    def ver(name: str) -> str:
        i = lock.find(f'name = "{name}"\nversion = "')
        return lock[i:].split('version = "', 1)[1].split('"', 1)[0] if i >= 0 else ""
    pins = {n: ver(n) for n in ["google-adk", "google-cloud-aiplatform", "httpx", "google-cloud-bigquery",
                                "google-cloud-firestore", "pydantic"]}
    req = [f"google-cloud-aiplatform[agent_engines,adk]=={pins['google-cloud-aiplatform']}"]
    req += [f"{n}=={v}" for n, v in pins.items() if n != "google-cloud-aiplatform" and v]
    return req


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--region", default="us-central1")
    ap.add_argument("--bucket", required=True, help="gs://... staging bucket")
    ap.add_argument("--service-account", default="", help="runtime service account (recommended)")
    ap.add_argument("--update", default="", help="existing resource name to update instead of creating")
    ap.add_argument("--display-name", default="AdPilot")
    args = ap.parse_args()
    if not args.bucket.startswith("gs://"):
        sys.exit("--bucket must start with gs://")

    load_dotenv(ROOT / ".env")
    catalog_path = ROOT / "var" / "catalog.json"
    if not catalog_path.exists():
        sys.exit("var/catalog.json is missing: run scripts/seed_platforms.py against the sandbox first.")

    env: dict = {k: os.environ[k] for k in PLAIN_ENV if os.environ.get(k)}
    env.update(DATA_BACKEND="bigquery", AUDIT_BACKEND="firestore", GOOGLE_GENAI_USE_VERTEXAI="TRUE",
               CATALOG_JSON=json.dumps(json.loads(catalog_path.read_text()), separators=(",", ":")))
    for k, secret in SECRET_ENV.items():
        if k == "META_ACCESS_TOKEN" or os.environ.get("GOOGLE_ADS_ENABLED", "FALSE").strip().lower() in {"1", "true", "yes", "on"}:
            env[k] = {"secret": secret, "version": "latest"}
    if os.environ.get("GOOGLE_ADS_ENABLED", "FALSE").strip().lower() not in {"1", "true", "yes", "on"}:
        env["GOOGLE_ADS_ENABLED"] = "FALSE"

    import vertexai
    from vertexai.agent_engines import AdkApp

    os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")
    from adpilot_agent.agent import root_agent  # noqa: E402  (import after env is set)

    client = vertexai.Client(project=args.project, location=args.region)
    config = {
        "display_name": args.display_name,
        "description": "Diagnoses ROAS changes on Meta and Google Ads; pauses ad sets only after the buyer approves.",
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
