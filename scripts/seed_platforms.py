"""Create the demo Meta campaigns and ad sets from scenario.json, then write the catalog.

Everything goes through the real client, so the same command seeds the local mock or the real Meta sandbox,
depending only on .env:

    uv run --env-file .env python -m scripts.seed_platforms [--status ACTIVE|PAUSED]

It is idempotent: an object whose name already exists is reused (and its status and budget are reset to the
scenario's) instead of being created again, so running it twice changes nothing and re-running after a demo
restores the starting state. The catalog (Settings.catalog_path, default var/catalog.json) holds every scenario
field plus the real ids.

Only scenario["meta"] is seeded: 8 campaigns and 42 ad sets, every one AdPilot can pause, resume or re-budget. The
scenario's "reporting_only" campaigns are background performance data: they are never created on Meta and never
written to this catalog (load_data.py and the tools append them with placeholder ids, see
adpilot.data.catalog.with_reporting_only).

Ads are data only. A sandbox ad account cannot create ads without a Page, so no Meta ad objects are made: each ad set's
"ads" and "targeting" lists stay in scenario.json (adpilot.data.catalog.adset_extras reads them by ad set key) and are
left out of the catalog with the scenario's other nested lists.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

if __package__ in (None, ""):  # run as a file (python scripts/seed_platforms.py): make the project importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from adpilot.config import IST, Settings, load_settings
from adpilot.data.catalog import SCENARIO_PATH
from adpilot.platforms.base import AdObject, PlatformError
from adpilot.platforms.meta import MetaClient

StatusArg = Literal["ACTIVE", "PAUSED"]

# Meta ad set settings chosen to be valid in a sandbox ad account, which never delivers or spends:
# REACH optimisation billed on IMPRESSIONS needs no pixel, app or conversion event (promoted_object), and it is a
# valid goal for the OUTCOME_AWARENESS objective. A sales objective would need a pixel-backed promoted_object.
# targeting_automation.advantage_audience: recent Graph versions reject new ad sets that do not say whether
# Advantage+ audience is on (not confirmed for v27; sending 0 is valid either way and keeps targeting as given).
META_TARGETING: dict[str, Any] = {"geo_locations": {"countries": ["IN"]},
                                  "targeting_automation": {"advantage_audience": 0}}
META_BILLING_EVENT = "IMPRESSIONS"
META_OPTIMIZATION_GOAL = "REACH"
META_BID_STRATEGY = "LOWEST_COST_WITHOUT_CAP"
DEFAULT_META_OBJECTIVE = "OUTCOME_AWARENESS"


@dataclass
class SeedReport:
    """What a seed run did, object by object, for the summary it prints."""

    created: list[str] = field(default_factory=list)
    reused: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _minor(inr: float) -> int:
    """Rupees to paise."""
    return round(inr * 100)


def _scalars(obj: dict[str, Any]) -> dict[str, Any]:
    """The scenario object's own fields, without its nested lists (those are rebuilt with ids)."""
    return {k: v for k, v in obj.items() if not isinstance(v, (list, dict))}


def _first_by_name[T, K](items: list[T], name_of: Callable[[T], K], report: SeedReport, what: str) -> dict[K, T]:
    """Index items by name. Platforms allow duplicate names; the first one wins and the rest are reported."""
    by_name: dict[K, T] = {}
    for item in items:
        name = name_of(item)
        if name in by_name:
            report.warnings.append(f"{what} {name!r} exists more than once; using the first one")
            continue
        by_name[name] = item
    return by_name


async def seed_meta(meta: MetaClient, scenario: dict[str, Any], *, status: StatusArg, objective: str,
                    page_id: str, report: SeedReport) -> dict[str, Any]:
    """Create or reuse every scenario campaign and ad set on Meta; returns the catalog's "meta" section."""
    account = await meta.get_ad_account()
    if account.get("currency") != scenario["currency"]:
        report.warnings.append(f"Meta ad account currency is {account.get('currency')}, not {scenario['currency']}: "
                               "budgets are sent as minor units of the account currency")
    campaigns = _first_by_name(await meta.list_campaigns(), lambda c: c["name"], report, "Meta campaign")
    adsets = _first_by_name(await meta.list_ad_sets(), lambda a: (a.campaign_id, a.name), report, "Meta ad set")
    promoted_object = {"page_id": page_id} if page_id else None

    out_campaigns = []
    for spec in scenario["meta"]["campaigns"]:
        existing = campaigns.get(spec["name"])
        campaign_id = await _ensure_campaign(meta, spec, existing, status=status, objective=objective, report=report)
        out_adsets = [await _ensure_adset(meta, a, campaign_id, adsets.get((campaign_id, a["name"])), status=status,
                                          promoted_object=promoted_object, report=report)
                      for a in spec["adsets"]]
        platform_objective = existing.get("objective") if existing else objective
        out_campaigns.append({**_scalars(spec), "id": campaign_id, "platform_objective": platform_objective,
                              "adsets": out_adsets})
    return {"ad_account_id": meta.ad_account_id, "currency": account.get("currency"), "campaigns": out_campaigns}


async def _ensure_campaign(meta: MetaClient, spec: dict[str, Any], existing: dict[str, Any] | None, *,
                           status: StatusArg, objective: str, report: SeedReport) -> str:
    """The campaign's id: the existing one (its status reset to `status`) or a newly created one."""
    if existing:
        campaign_id = existing["id"]
        report.reused.append(f"meta campaign {spec['name']!r} ({campaign_id})")
        if existing.get("status") != status:
            await meta.set_status(campaign_id, status)
            report.updated.append(f"meta campaign {spec['name']!r} status -> {status}")
        return campaign_id
    campaign_id = await meta.create_campaign(name=spec["name"], objective=objective, status=status)
    report.created.append(f"meta campaign {spec['name']!r} ({campaign_id})")
    return campaign_id


async def _ensure_adset(meta: MetaClient, a: dict[str, Any], campaign_id: str, found: AdObject | None, *,
                        status: StatusArg, promoted_object: dict[str, Any] | None,
                        report: SeedReport) -> dict[str, Any]:
    """Reuse (resetting status and budget to the scenario's) or create one ad set; returns its catalog entry."""
    budget = _minor(a["daily_budget_inr"])
    if found:
        adset_id = found.id
        report.reused.append(f"meta ad set {a['name']!r} ({adset_id})")
        if found.status != status:
            await meta.set_status(adset_id, status)
            report.updated.append(f"meta ad set {a['name']!r} status -> {status}")
        if found.daily_budget_minor != budget:
            await meta.set_daily_budget(adset_id, budget)
            report.updated.append(f"meta ad set {a['name']!r} daily budget -> {budget}")
    else:
        adset_id = await meta.create_ad_set(
            campaign_id=campaign_id, name=a["name"], daily_budget_minor=budget, targeting=META_TARGETING,
            billing_event=META_BILLING_EVENT, optimization_goal=META_OPTIMIZATION_GOAL,
            bid_strategy=META_BID_STRATEGY, status=status, promoted_object=promoted_object)
        report.created.append(f"meta ad set {a['name']!r} ({adset_id})")
    return {**_scalars(a), "id": adset_id, "daily_budget_minor": budget}


async def seed(scenario: dict[str, Any], settings: Settings, *, meta: MetaClient, status: StatusArg = "ACTIVE",
               meta_objective: str = DEFAULT_META_OBJECTIVE) -> tuple[dict[str, Any], SeedReport]:
    """Seed Meta; returns (catalog, report)."""
    report = SeedReport()
    meta_section = await seed_meta(meta, scenario, status=status, objective=meta_objective,
                                   page_id=settings.meta_page_id, report=report)
    catalog = {"generated_at": datetime.now(IST).isoformat(timespec="seconds"), "currency": scenario["currency"],
               "brand": scenario["brand"], "meta": meta_section}
    return catalog, report


def write_catalog(catalog: dict[str, Any], path: str | Path) -> Path:
    """Write the catalog atomically (a temp file moved into place); returns the path."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return target


async def _main(args: argparse.Namespace, scenario: dict[str, Any]) -> int:
    settings = load_settings()
    async with MetaClient(settings) as meta:
        try:
            catalog, report = await seed(scenario, settings, meta=meta, status=args.status,
                                         meta_objective=args.meta_objective)
        except PlatformError as e:  # str(e) never contains a token
            print(f"seed failed: {e}", file=sys.stderr)
            return 1
    path = write_catalog(catalog, args.catalog or settings.catalog_path)
    for label, lines in (("created", report.created), ("updated", report.updated), ("warning", report.warnings)):
        for line in lines:
            print(f"{label}: {line}")
    print(f"{len(report.created)} created, {len(report.reused)} reused, {len(report.updated)} updated; "
          f"catalog written to {path}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--status", choices=["ACTIVE", "PAUSED"], default="ACTIVE",
                        help="status for campaigns and ad sets (default ACTIVE; a sandbox account never delivers, "
                             "so ACTIVE spends nothing)")
    parser.add_argument("--meta-objective", default=DEFAULT_META_OBJECTIVE,
                        help=f"objective for new Meta campaigns (default {DEFAULT_META_OBJECTIVE}, valid with REACH)")
    parser.add_argument("--scenario", default=str(SCENARIO_PATH), help="scenario JSON (default: adpilot/data)")
    parser.add_argument("--catalog", default="", help="catalog output path (default: Settings.catalog_path)")
    args = parser.parse_args()
    scenario = json.loads(Path(args.scenario).read_text(encoding="utf-8"))
    sys.exit(asyncio.run(_main(args, scenario)))


if __name__ == "__main__":
    main()
