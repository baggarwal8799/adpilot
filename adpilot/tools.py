"""The agent's tools. Shared by the voice server (Gemini Live) and the ADK agent (Agent Engine / Gemini Enterprise).

Read-only tools: list_campaigns, get_performance, diagnose_roas_change, get_ad_set_status.
Write tools (all gated, see gate.py): propose_action, execute_approved_action, propose_undo.

Every tool returns a JSON-safe dict with "ok". Failures are returned as {"ok": False, "error": "..."} with a
message the model can say out loud; tools never raise into the model loop.
Numbers come from analytics.py; the model is told to only repeat them, never compute or invent its own.
"""
from __future__ import annotations

import asyncio
import math
import logging
import re
import os
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from google.genai import types

from . import analytics as an
from .config import IST, ROOT, Settings
from .data.catalog import Catalog, catalog_from_scenario, load_catalog, scenario_aliases, with_reporting_only
from .data.store import PerformanceStore
from .gate import ActionGate, GateError, ItemSpec
from .platforms.base import AdPlatform, PlatformError

log = logging.getLogger(__name__)
SCENARIO = ROOT / "adpilot" / "data" / "scenario.json"
ADS_NOTE = ("'ads' is ad-level performance: each ad set runs one ad at a time, named by its creative (say 'Video 07', "
            "never the id). Use it for any question about ads or creatives (best ad, worst ad, which ad to stop). The "
            "ad table is spoken, not on screen. AdPilot can read ads but changes only ad sets (pause, resume, budget): "
            "to stop one ad, offer to pause the ad sets running it, or suggest doing it in Ads Manager. An ad has no "
            "budget of its own on Meta (the budget is on the ad set): for an ad's budget, offer its ad sets' budgets.")
NOT_CONNECTED = "NOT_CONNECTED"  # live status of a reporting-only object: it does not exist on the platform


def load_catalog_or_scenario(s: Settings) -> Catalog:
    """The seeded catalog (real platform ids). CATALOG_JSON (used on Agent Engine) wins over CATALOG_PATH.

    The scenario's reporting-only campaigns (performance data only, never on the platforms) are appended, as
    scripts/load_data.py does, so the tools know every campaign the data has.
    """
    inline = os.environ.get("CATALOG_JSON", "").strip()
    if inline:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            f.write(inline)
        try:
            return with_reporting_only(load_catalog(f.name), SCENARIO)
        finally:
            os.unlink(f.name)
    if Path(s.catalog_path).exists():
        return with_reporting_only(load_catalog(s.catalog_path), SCENARIO)
    log.warning("No catalog at %s: using scenario ids. Run scripts/seed_platforms.py first.", s.catalog_path)
    return with_reporting_only(catalog_from_scenario(SCENARIO), SCENARIO)



PLATFORM_NAMES = {"meta": "Meta", "google_ads": "Google Ads"}

class AgentTools:
    def __init__(self, settings: Settings, store: PerformanceStore, platforms: dict[str, AdPlatform],
                 gate: ActionGate, catalog: Catalog, hooks: dict | None = None):
        self.s = settings
        self.store = store
        self.platforms = platforms
        self.gate = gate
        self.catalog = catalog
        self.hooks = hooks if hooks is not None else {}
        self.objects = self._index_objects(catalog)
        self.campaigns = self._index_campaigns(catalog)
        # A platform with no connection here (Google Ads off) has performance data only: its campaigns are
        # reporting-only, so the agent says "not connected in this demo" instead of reading a status that fails.
        for ref in [*self.objects.values(), *self.campaigns]:
            if ref["platform"] not in platforms:
                ref["reporting_only"] = True
        # A platform switched off is left out of the demo entirely (its rows are hidden in the store too); a request
        # that names one of its campaigns is told plainly that it is not connected.
        self.offline_campaigns = [c for c in self.campaigns if c["platform"] not in platforms]
        self.campaigns = [c for c in self.campaigns if c["platform"] in platforms]
        self.campaigns.sort(key=lambda r: bool(r.get("reporting_only")))

    # ------------------------------------------------------------------ catalog indexes
    @staticmethod
    def _index_objects(c: Catalog) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for camp in c["meta"]["campaigns"]:
            for a in camp["adsets"]:
                out[a["id"]] = {"platform": "meta", "id": a["id"], "name": a["name"], "campaign_id": camp["id"],
                                "campaign_name": camp["name"]}
                if camp.get("reporting_only") or a.get("reporting_only"):
                    out[a["id"]]["reporting_only"] = True
        for camp in (c.get("google_ads") or {}).get("campaigns", []):
            for g in camp["ad_groups"]:
                out[g["id"]] = {"platform": "google_ads", "id": g["id"], "name": g["name"], "campaign_id": camp["id"],
                                "campaign_name": camp["name"]}
                if camp.get("reporting_only") or g.get("reporting_only"):
                    out[g["id"]]["reporting_only"] = True
        return out

    @staticmethod
    def _index_campaigns(c: Catalog) -> list[dict]:
        """Campaign refs for name resolution. Aliases (older names, e.g. 'Diwali Sale' for 'Wedding Season Sale') come
        from the catalog, or from scenario.json by campaign key when the catalog was seeded before aliases existed."""
        fallback = scenario_aliases(SCENARIO)
        out = []
        for platform, camps in (("meta", c["meta"]["campaigns"]), ("google_ads", (c.get("google_ads") or {}).get("campaigns", []))):
            for x in camps:
                ref = {"id": x["id"], "name": x["name"], "platform": platform}
                if x.get("reporting_only"):
                    ref["reporting_only"] = True
                aliases = x.get("aliases") or fallback.get((platform, x.get("key", "")), [])
                if aliases:
                    ref["aliases"] = list(aliases)
                out.append(ref)
        # Seeded campaigns first (in catalog order), then the reporting-only background ones.
        return sorted(out, key=lambda r: bool(r.get("reporting_only")))

    def _resolve_object(self, ref: str) -> dict | None:
        ref = str(ref).strip()
        if ref in self.objects:
            return self.objects[ref]
        low = ref.lower()
        exact = [o for o in self.objects.values() if o["name"].lower() == low]
        if len(exact) == 1:
            return exact[0]
        part = [o for o in self.objects.values() if low and low in o["name"].lower()]
        return part[0] if len(part) == 1 else None

    def _platform_for(self, platform: str) -> AdPlatform:
        if platform not in self.platforms:
            raise GateError(f"{platform} is not connected.")
        return self.platforms[platform]

    async def _hook(self, name: str, *args) -> None:
        sess = self.hooks.get("session")
        fn = getattr(sess, name, None) if sess else None
        if fn:
            try:
                await fn(*args)
            except Exception as e:  # UI updates must never break a tool
                log.warning("hook %s failed: %s", name, e)

    def _resolve_campaign(self, query: str) -> tuple[dict | None, str | None]:
        r = an.resolve_campaign(query or "", self.campaigns)
        if r.get("match"):
            return r["match"], None
        if self.offline_campaigns and (off := an.resolve_campaign(query or "", self.offline_campaigns).get("match")):
            name = PLATFORM_NAMES.get(off["platform"], off["platform"])
            return None, (f"'{off['name']}' is a {name} campaign, and {name} is not connected in this demo: only "
                          f"{', '.join(sorted(PLATFORM_NAMES.get(p, p) for p in self.platforms))} is. Say so plainly.")
        cands = [c["name"] for c in r.get("candidates", [])]
        if cands:
            return None, f"'{query}' could match {', '.join(cands)}. Ask the user which one."
        names = ", ".join(c["name"] for c in self.campaigns)
        return None, f"No campaign called '{query}'. Campaigns are: {names}."

    # ------------------------------------------------------------------ read-only tools
    async def list_campaigns(self) -> dict:
        """Campaigns with their ad set / ad group names and ids (ids are for tools, never read them aloud)."""
        by_campaign: dict[str, list[dict]] = {}
        for o in self.objects.values():
            by_campaign.setdefault(o["campaign_id"], []).append({"id": o["id"], "name": o["name"]})
        note = ("A campaign's also_called names are its older names: the buyer may use them; it is the same "
                "campaign. Answer with its current name.")
        if any(c.get("reporting_only") for c in self.campaigns):
            note += (" A campaign marked reporting_only is in the performance data only: it is not connected to the ad "
                     "platform in this demo, so you can report on it but cannot change it. Say that in plain words "
                     "(\"it is only in the performance data, not in the connected Meta account, so I can't change it in "
                     "this demo\"); never say \"reporting only\".")
        ads: dict[str, set] = {}  # campaign id -> ad names running in the last 7 days (performance data)
        try:
            per = an.resolve_period("last 7 days", self.s.as_of_date())
            for r in await self.store.fetch_rows(per.start, per.end):
                if r.get("creative_id"):
                    ads.setdefault(str(r["campaign_id"]), set()).add(_ad_name(r["creative_id"]))
            note += (" 'ads' are the ads (creatives) each campaign ran in the last 7 days: a name like 'Video 07' or "
                     "'Catalog ad 01' is an ad, not an ad set. An ad has no budget or switch of its own here: changes "
                     "go to the ad sets running it.")
        except Exception:
            log.warning("ads for list_campaigns failed", exc_info=True)
        return {"ok": True, "currency": self.catalog.get("currency", "INR"),
                "campaigns": [{"name": c["name"], "platform": c["platform"],
                               **({"ads": sorted(ads[str(c["id"])])} if ads.get(str(c["id"])) else {}),
                               **({"also_called": c["aliases"]} if c.get("aliases") else {}),
                               **({"reporting_only": True} if c.get("reporting_only") else {}),
                               "ad_sets" if c["platform"] == "meta" else "ad_groups": by_campaign.get(c["id"], [])}
                              for c in self.campaigns],
                "note": note}

    async def get_performance(self, campaign: str = "", period: str = "last 7 days") -> dict:
        as_of = self.s.as_of_date()
        try:
            per = an.resolve_period(period or "last 7 days", as_of)
        except an.PeriodError as e:
            return {"ok": False, "error": str(e)}
        start, end, label = per.start, per.end, per.label
        camp = None
        if campaign:
            camp, err = self._resolve_campaign(campaign)
            if err:
                return {"ok": False, "error": err}
        rows = await self.store.fetch_rows(start, end, campaign_ids=[camp["id"]] if camp else None)
        if not rows:
            return {"ok": False, "error": f"No data for {label} ({start} to {end})."}
        on_screen = ("These numbers are now shown on the buyer's screen as a table in the Diagnosis panel. If they ask to "
                     "see them on screen, say they are there.")
        if camp:
            summ = an.summarize(rows, start, end)
            by_adset = _by_adset(rows)
            await self._hook("on_performance", _performance_for_ui(
                camp["name"], camp["platform"], label, start, end, summ, _by_adset_numbers(rows)))
            return {"ok": True, "campaign": camp["name"], "platform": camp["platform"], "period": label,
                    "period_note": per.note, "start": str(start), "end": str(end), "summary": _speakable(summ),
                    "ad_sets": by_adset[:10], "ads": _by_ad(rows), "ads_note": ADS_NOTE, "on_screen": on_screen}
        ov = an.account_overview(rows, start, end)
        await self._hook("on_performance", _performance_for_ui(
            "Whole account", None, label, start, end, ov["total"],
            [{"name": c["campaign_name"], "platform": c["platform"], "spend": c["spend"], "revenue": c["revenue"],
              "roas": c["roas"], "purchases": c["purchases"]} for c in ov["campaigns"]], rows_are="campaigns"))
        return {"ok": True, "period": label, "period_note": per.note, "start": str(start), "end": str(end),
                "overview": ov, "ads": _by_ad(rows), "ads_note": ADS_NOTE, "on_screen": on_screen}

    async def diagnose_roas_change(self, campaign: str, day: str = "yesterday") -> dict:
        camp, err = self._resolve_campaign(campaign)
        if err:
            return {"ok": False, "error": err}
        as_of = self.s.as_of_date()
        try:
            per = an.resolve_period(day or "yesterday", as_of)
        except an.PeriodError as e:
            return {"ok": False, "error": str(e)}
        target = per.end  # a range ("last week") is explained by its last full day
        # Whole account, so the diagnosis can say whether the rest of the account moved too.
        rows = await self.store.fetch_rows(target - timedelta(days=BASELINE_DAYS), target)
        d = dict(an.diagnose_roas_change(rows, camp["id"], target, baseline_days=BASELINE_DAYS))
        if d.get("status") != "ok":
            return {"ok": False, "error": d.get("message", "Could not diagnose this change.")}
        # Attach live statuses so we never propose pausing something already paused.
        recs = d.get("recommended_actions", [])
        statuses = await self._live_statuses([r["object_id"] for r in recs])
        for r in recs:
            r["current_status"] = statuses.get(r["object_id"], "unknown")
        d["day_label"], d["period_note"] = per.label, per.note
        await self._hook("on_findings", d)
        out = {"ok": True, **_for_model(d)}
        todo = [r for r in recs if r.get("current_status") == "ACTIVE"]
        if todo:
            # Create the proposal here, in the same tool call: the model can speak the cause and the question at once,
            # one round trip sooner. Nothing changes until the buyer's later yes (the gate checks it).
            ids = [r["object_id"] for r in todo]
            imp, sc = d.get("cause_impact") or {}, d.get("shared_creative") or {}
            bits = []
            if imp.get("roas") is not None and imp.get("spend") is not None:
                bits.append(f"ROAS {imp['roas']:.1f} on {an.format_inr(imp['spend'])} spent {per.label}")
            if sc.get("creative_id"):
                bits.append(f"after switching to creative {sc['creative_id']}")
            reason = (", ".join(bits) + ".") if bits else "Recommended by the ROAS diagnosis."
            try:
                prop = await self.propose_action("PAUSE", ids, reason[:1].upper() + reason[1:])
            except (GateError, PlatformError) as e:  # keep the diagnosis; the model can propose again
                prop = {"ok": False, "error": str(e)}
            if prop.get("ok"):
                out["proposal"] = {k: prop[k] for k in ("proposal_id", "items", "expires_in_s") if k in prop}
                out["next_step"] = (f"A proposal to pause these {len(ids)} ad sets already exists (proposal_id "
                                    f"{prop['proposal_id']}). Do NOT call propose_action. Now explain the cause in one or "
                                    "two sentences and ask the yes/no question; after the buyer answers, call "
                                    "execute_approved_action with this proposal_id.")
            else:
                out["next_step"] = ("In this same turn, BEFORE speaking, call propose_action with action PAUSE and "
                                    f"ad_set_ids {ids}. Then explain the cause in one or two sentences and ask the yes/no "
                                    "question. Never ask the question before the proposal exists.")
        elif recs and all(r.get("current_status") == NOT_CONNECTED for r in recs):
            out["next_step"] = ("Explain the cause from the data, then say this campaign is reporting data only: it is not "
                                "connected to the ad platform in this demo, so AdPilot cannot pause these ad sets; the "
                                "buyer would change them in the platform directly. Do not propose anything.")
        elif recs and any(r.get("current_status") not in ("PAUSED", "OTHER") for r in recs):
            # Live status could not be read (token expired, rate limit, platform down): never guess it.
            plain = {"auth": "the access token has expired or is invalid, so the account needs reconnecting",
                     "permission": "the account does not have permission", "rate_limit": "the platform is rate-limiting us",
                     "network": "the platform could not be reached", "server": "the platform had an error"}
            reasons = sorted({next((v for k, v in plain.items() if f"({k})" in str(r.get("current_status"))),
                                   "the live status could not be read")
                              for r in recs if r.get("current_status") != "PAUSED"})
            out["live_status_error"] = reasons
            out["next_step"] = ("Explain the cause from the data, then say you could not reach the ad platform right now to "
                                "check or change these ad sets (" + ", ".join(reasons) + "), so nothing was changed, and "
                                "suggest trying again shortly or reconnecting the account. Do NOT say they are paused or "
                                "active. Do not propose anything now.")
        elif recs:
            out["next_step"] = ("The recommended ad sets are no longer running (already paused, or archived); say so. "
                                "Do not propose anything.")
        else:
            out["next_step"] = "Explain the finding. There is nothing to pause."
        return out

    async def get_ad_set_status(self, ad_set_ids: list[str]) -> dict:
        objs = [self._resolve_object(x) for x in ad_set_ids or []]
        unknown = [x for x, o in zip(ad_set_ids or [], objs) if o is None]
        statuses = await self._live_statuses([o["id"] for o in objs if o])
        out = {"ok": True, "ad_sets": [{"name": o["name"], "platform": o["platform"], "status": statuses.get(o["id"], "unknown")}
                                       for o in objs if o], "unknown": unknown}
        if NOT_CONNECTED in statuses.values():
            out["note"] = ("NOT_CONNECTED is not an error: that ad set is in the performance data only, its platform is "
                           "not connected in this demo, so its live status cannot be read and AdPilot cannot change it. "
                           "Say so plainly, and still give its performance numbers if the buyer wants them.")
        return out

    async def _live_statuses(self, ids: list[str]) -> dict[str, str]:
        async def one(i: str) -> tuple[str, str]:
            o = self.objects.get(i)
            if not o:
                return i, "unknown"
            if o.get("reporting_only"):
                return i, NOT_CONNECTED
            try:
                return i, (await self._platform_for(o["platform"]).get_ad_set(i)).status
            except (PlatformError, GateError) as e:
                return i, f"unavailable ({getattr(e, 'kind', 'error')})"
        return dict(await asyncio.gather(*(one(i) for i in ids)))

    # ------------------------------------------------------------------ write tools (gated)
    async def propose_action(self, action: str, ad_set_ids: list[str], reason: str, budget_change_pct: float = 0.0) -> dict:
        action = (action or "").upper().strip()
        if action not in ("PAUSE", "ACTIVATE", "SET_BUDGET"):
            return {"ok": False, "error": "action must be PAUSE, ACTIVATE or SET_BUDGET."}
        specs, unknown, not_connected, capped = [], [], [], None
        off_platforms: set[str] = set()
        limit = float(self.s.max_budget_change_pct)
        if action == "SET_BUDGET" and budget_change_pct and abs(budget_change_pct) > limit:
            # Over the per-action limit: propose the largest allowed step now and say so, instead of a round trip.
            capped = (budget_change_pct, limit if budget_change_pct > 0 else -limit)
            budget_change_pct = capped[1]
        for ref in ad_set_ids or []:
            o = self._resolve_object(ref)
            if o is None:
                unknown.append(str(ref))
                continue
            if o.get("reporting_only"):
                not_connected.append(o["name"])
                if o["platform"] not in self.platforms:
                    off_platforms.add(o["platform"])
                continue
            new_budget = None
            if action == "SET_BUDGET":
                if not budget_change_pct:
                    return {"ok": False, "error": "Say by what percentage to change the budget."}
                cur = await self._platform_for(o["platform"]).get_ad_set(o["id"])
                if cur.daily_budget_minor is None:
                    return {"ok": False, "error": f"'{o['name']}' has no daily budget of its own."}
                new_budget = _whole_rupees_toward(cur.daily_budget_minor, budget_change_pct)
            specs.append(ItemSpec(o["platform"], o["id"], action, new_budget))
        if not_connected and not specs:
            return {"ok": False, "error": f"{', '.join(not_connected)} {'is' if len(not_connected) == 1 else 'are'} in the "
                                          "reporting data only: not connected to the ad platform in this demo, so AdPilot "
                                          "cannot change "
                                          f"{'it' if len(not_connected) == 1 else 'them'}. Tell the buyer in plain "
                                          "words: only in the performance data, not in the connected Meta account; "
                                          "never say \"reporting only\"."
                                          + (f" Say plainly that {' and '.join(sorted(PLATFORM_NAMES.get(x, x) for x in off_platforms))}"
                                             f" {'is' if len(off_platforms) == 1 else 'are'} not connected in this demo, so "
                                             "nothing was changed there." if off_platforms else "")
                                          + (f" Unknown ad sets: {', '.join(unknown)}." if unknown else "")}
        if unknown and not specs:
            ads = await self._ads_named(unknown)
            if ads:  # "Catalog ad 01 ka budget badha do": an ad, not an ad set
                return {"ok": False, "error": "These are ads, not ad sets: " + "; ".join(
                    f"{n} runs in {', '.join(sets)}" for n, sets in ads.items()) + ". Tell the buyer in one sentence "
                    "that on Meta an ad has no budget or switch of its own here: AdPilot changes the ad set it runs "
                    "in. Offer to make this change on those ad sets instead (call propose_action with them if they "
                    "agree). If an ad set is not connected in this demo, say so plainly."}
            return {"ok": False, "error": f"Unknown ad sets: {', '.join(unknown)}."}
        losing = await self._losing_money(specs) if action == "SET_BUDGET" and budget_change_pct > 0 else []
        p = await self.gate.propose(specs, reason)
        pub = p.public()
        await self._hook("on_proposal", pub)
        return {"ok": True, "proposal_id": p.id, "expires_in_s": int(self.s.proposal_ttl_s),
                "items": [{"name": i.name, "platform": i.platform, "action": i.action,
                           **({"new_daily_budget": an.format_inr(i.new_daily_budget_minor / 100),
                               "old_daily_budget": an.format_inr((i.before_daily_budget_minor or 0) / 100)}
                              if i.action == "SET_BUDGET" else {})} for i in p.items],
                "notes": p.notes + ([f"Unknown ad sets ignored: {', '.join(unknown)}"] if unknown else [])
                + ([f"Reporting-only, not connected (cannot be changed), ignored: {', '.join(not_connected)}"]
                   if not_connected else [])
                + ([f"Asked for {capped[0]:+.0f}%, capped at {capped[1]:+.0f}%: changes are limited to {limit:.0f}% per "
                    "action. Tell the buyer it was capped and ask yes/no for the capped change."] if capped else [])
                + ([f"Losing money yesterday: {', '.join(f'{n} (ROAS {r:.2f})' for n, r in losing)}. Before the yes/no "
                    "question, warn the buyer in one short clause that raising the budget spends more on "
                    f"{'this ad set' if len(losing) == 1 else 'these ad sets'}, then ask yes/no as usual: it is their "
                    "call, and a yes still goes ahead."] if losing else []),
                "next_step": "Ask the user a clear yes/no question. Do not execute until they answer."}

    async def recent_changes(self, day: str = "today") -> dict:
        """Read-only oversight: what was changed on the ad platforms on a day, who approved each change, in what
        words and how (voice, typed, button), from the audit log. Also counts the proposals people said no to."""
        day = (day or "today").strip().lower()
        today = datetime.now(IST).date()
        if day in ("today", "aaj"):
            want = today
        elif day in ("yesterday", "kal"):
            want = today - timedelta(days=1)
        else:
            try:
                want = date.fromisoformat(day)
            except ValueError:
                return {"ok": False, "error": "Say 'today', 'yesterday' or a date like 2026-12-05."}
        recs = [r for r in await self.gate.audit.read_recent() if str(r.get("at_ist", "")).startswith(want.isoformat())]
        changes, denied = [], 0
        for r in recs:
            ev = r.get("event")
            if ev == "execution_finished":
                p = r.get("proposal") or {}
                done = [i for i in p.get("items", []) if i.get("result") == "done"]
                if not done:
                    continue
                changes.append({"time_ist": str(r.get("at_ist", ""))[11:16], "approved_by": r.get("actor") or "unknown",
                                "approved_with": p.get("approval_text", ""), "via": p.get("approval_source", ""),
                                "kind": p.get("kind", "change"),
                                "changes": [f"{i.get('action', '').lower()} {i.get('name', '')}" for i in done]})
            elif ev == "demo_reset":
                changes.append({"time_ist": str(r.get("at_ist", ""))[11:16], "approved_by": "automatic demo reset",
                                "approved_with": "", "via": "page closed", "kind": "reset",
                                "changes": [f"restore {n}" for n in (r.get("restored") or [])] or ["restore"]})
            elif ev == "approval_deny":
                denied += 1
        return {"ok": True, "day": want.isoformat(), "changes": changes[-20:], "changes_total": len(changes),
                "proposals_declined": denied,
                "note": "Each change ran only after the named person approved it. approved_by is the signed-in user "
                        "(in the voice demo, the operator name). Times are IST. If there are no changes, say so."}

    async def _ads_named(self, refs: list[str]) -> dict[str, list[str]]:
        """Which of these names are ads (creatives, e.g. "Video 07" / "WS-VID-07"), with the ad sets that ran them in
        the last 7 days. Read from the performance data (cached); any failure just means none."""
        try:
            per = an.resolve_period("last 7 days", self.s.as_of_date())
            rows = await self.store.fetch_rows(per.start, per.end)
        except Exception:
            log.warning("ad lookup failed", exc_info=True)
            return {}
        want = {re.sub(r"[^a-z0-9]", "", str(r).lower()): str(r) for r in refs}
        found: dict[str, set] = {}
        for r in rows:
            cid = r.get("creative_id")
            if not cid:
                continue
            name = _ad_name(cid)
            for key in (re.sub(r"[^a-z0-9]", "", name.lower()), re.sub(r"[^a-z0-9]", "", cid.lower())):
                if key in want:
                    found.setdefault(name, set()).add(r["adset_name"])
        return {n: sorted(v) for n, v in found.items()}

    async def _losing_money(self, specs: list[ItemSpec]) -> list[tuple[str, float]]:
        """The ad sets of a budget increase whose ROAS yesterday was below 1 (they lost money), for a warning. Read
        from the performance data (cached), never from the ad platform; any failure just means no warning."""
        try:
            per = an.resolve_period("yesterday", self.s.as_of_date())
            rows = await self.store.fetch_rows(per.start, per.end)
            ids = {str(sp.object_id) for sp in specs}
            agg: dict[str, list] = {}
            for r in rows:
                if str(r["adset_id"]) in ids:
                    a = agg.setdefault(str(r["adset_id"]), [r["adset_name"], 0.0, 0.0])
                    a[1] += r["spend"]; a[2] += r["revenue"]
            return [(n, rev / sp) for n, sp, rev in agg.values() if sp > 0 and rev / sp < 1.0]
        except Exception:  # a warning is a nicety: never block the proposal over it
            log.warning("losing-money check failed", exc_info=True)
            return []

    async def execute_approved_action(self, proposal_id: str) -> dict:
        p = await self.gate.execute(proposal_id)
        pub = p.public()
        await self._hook("on_executed", pub, p.first_ack(), p.last_verified())
        return {"ok": p.state in ("DONE", "PARTIAL"), "state": p.state,
                "items": [{"name": i.name, "action": i.action, "result": i.result, "detail": i.detail} for i in p.items],
                "approved_by_words": p.approval_text, "approved_via": p.approval_source}

    async def propose_undo(self) -> dict:
        p = await self.gate.propose_undo()
        pub = p.public()
        await self._hook("on_proposal", pub)
        return {"ok": True, "proposal_id": p.id, "kind": "undo",
                "items": [{"name": i.name, "action": i.action} for i in p.items],
                "next_step": "Ask the user a clear yes/no question. Do not execute until they answer."}

    # ------------------------------------------------------------------ dispatch + declarations
    async def dispatch(self, name: str, args: dict) -> dict:
        fn = {
            "list_campaigns": self.list_campaigns, "get_performance": self.get_performance,
            "diagnose_roas_change": self.diagnose_roas_change, "get_ad_set_status": self.get_ad_set_status,
            "propose_action": self.propose_action, "execute_approved_action": self.execute_approved_action,
            "propose_undo": self.propose_undo, "recent_changes": self.recent_changes,
        }.get(name)
        if fn is None:
            return {"ok": False, "error": f"Unknown tool {name}."}
        try:
            return await fn(**_clean_args(fn, args))
        except GateError as e:
            return {"ok": False, "error": str(e)}
        except PlatformError as e:
            return {"ok": False, "error": _platform_msg(e)}
        except (TypeError, ValueError) as e:
            return {"ok": False, "error": f"Bad arguments for {name}: {e}"}
        except Exception as e:  # last resort: never crash the conversation
            log.exception("tool %s failed", name)
            return {"ok": False, "error": f"{name} failed unexpectedly ({type(e).__name__})."}

    def declarations(self) -> list[types.FunctionDeclaration]:
        S, T = types.Schema, types.Type
        return [
            types.FunctionDeclaration(name="list_campaigns", description="List the campaigns on Meta and Google Ads with their ad sets / ad groups (names and ids).",
                                      parameters=S(type=T.OBJECT, properties={})),
            types.FunctionDeclaration(
                name="get_performance",
                description="Read-only. Spend, revenue, ROAS, purchases and CPA for one campaign (with its ad sets and ads) or the whole account (with its campaigns and top ads). Use it for questions about ads / creatives too.",
                parameters=S(type=T.OBJECT, properties={
                    "campaign": S(type=T.STRING, description="Campaign name as the user said it, e.g. 'Wedding Season Sale'. Empty = whole account."),
                    "period": S(type=T.STRING, description="'yesterday', 'last 7 days', 'last 30 days', 'this week', or 'YYYY-MM-DD to YYYY-MM-DD'."),
                })),
            types.FunctionDeclaration(
                name="diagnose_roas_change",
                description="Read-only. Explains why a campaign's ROAS changed on a day versus its previous 7 days: which ad sets caused it, the shared creative, money burned, and recommended actions with object ids.",
                parameters=S(type=T.OBJECT, required=["campaign"], properties={
                    "campaign": S(type=T.STRING, description="Campaign name as the user said it."),
                    "day": S(type=T.STRING, description="Day to explain, default 'yesterday'. Hindi 'kal' in a past-tense question means yesterday."),
                })),
            types.FunctionDeclaration(
                name="get_ad_set_status", description="Read-only. Current live status of ad sets / ad groups.",
                parameters=S(type=T.OBJECT, required=["ad_set_ids"], properties={
                    "ad_set_ids": S(type=T.ARRAY, items=S(type=T.STRING), description="Object ids (preferred) or exact names."),
                })),
            types.FunctionDeclaration(
                name="propose_action",
                description="Prepare a change for the user's approval. Changes NOTHING yet. Returns a proposal_id. After calling it, ask the user a yes/no question. ad_set_ids may be ids or (partial) ad set names, e.g. 'Retargeting'.",
                parameters=S(type=T.OBJECT, required=["action", "ad_set_ids", "reason"], properties={
                    "action": S(type=T.STRING, enum=["PAUSE", "ACTIVATE", "SET_BUDGET"]),
                    "ad_set_ids": S(type=T.ARRAY, items=S(type=T.STRING), description="Object ids from the diagnosis or list_campaigns, or ad set names."),
                    "reason": S(type=T.STRING, description="One sentence: why, with the key numbers."),
                    "budget_change_pct": S(type=T.NUMBER, description="Only for SET_BUDGET: e.g. -20 for a 20% cut."),
                })),
            types.FunctionDeclaration(
                name="execute_approved_action",
                description="Carry out a proposal AFTER the user answered it. The server checks the user's own words; if they did not clearly say yes, it refuses and nothing changes.",
                parameters=S(type=T.OBJECT, required=["proposal_id"], properties={"proposal_id": S(type=T.STRING)})),
            types.FunctionDeclaration(
                name="propose_undo", description="Prepare the reverse of the last completed change (needs a yes/no like any change).",
                parameters=S(type=T.OBJECT, properties={})),
            types.FunctionDeclaration(
                name="recent_changes",
                description="Read-only. What was changed on a day, who approved each change, in what words and how; and how many proposals were declined. For 'what changed today?', 'aaj kya badla?'.",
                parameters=S(type=T.OBJECT, properties={
                    "day": S(type=T.STRING, description="'today', 'yesterday' or 'YYYY-MM-DD'."),
                })),
        ]


# ---------------------------------------------------------------------- helpers
def _whole_rupees_toward(current_minor: int, change_pct: float) -> int:
    """The new daily budget in paise, a whole number of rupees, rounded TOWARD the current budget.

    Rounding to the nearest rupee can overshoot the gate's limit (₹515 +30% = ₹669.50 → ₹670 = +30.1%,
    refused). Truncating the change keeps a ±N% request within N%.
    """
    target = round(current_minor * (1 + change_pct / 100) / 100.0, 6)  # rupees; round() drops float noise
    rupees = math.floor(target) if target >= current_minor / 100.0 else math.ceil(target)
    return int(rupees) * 100


def _clean_args(fn, args: dict) -> dict:
    import inspect

    allowed = set(inspect.signature(fn).parameters)
    return {k: v for k, v in (args or {}).items() if k in allowed}


BASELINE_DAYS = 7
_MODEL_KEYS = ("message", "campaign_name", "platform", "target_day", "day_label", "period_note", "baseline_start",
               "baseline_end", "roas", "baseline_roas", "roas_change_pct", "pattern", "causes", "not_the_cause",
               "shared_creative", "rest_of_account", "recommended_actions", "confidence", "explanation")


def _for_model(d: dict) -> dict:
    """The diagnosis without the per-ad-set table (the UI gets that), plus money already worded for speech."""
    out = {k: d[k] for k in _MODEL_KEYS if k in d}
    ci = d.get("cause_impact")
    if ci:
        out["cause_impact"] = {**ci, **{f"{k}_spoken": an.format_inr(ci[k], spoken=True)
                                        for k in ("spend", "revenue", "net_loss", "revenue_shortfall", "projected_daily_waste")
                                        if isinstance(ci.get(k), (int, float))}}
    return out


_CREATIVE_KINDS = {"VID": "Video", "STA": "Static", "UGC": "UGC", "CAR": "Carousel", "DPA": "Catalog ad", "IMG": "Image",
                   "REL": "Reel", "COL": "Collection", "CRT": "Creator video"}


def _ad_name(creative_id: str) -> str:
    """'WS-VID-07' -> 'Video 07': how a buyer says an ad's creative (ids are never read aloud)."""
    parts = str(creative_id).split("-")
    if len(parts) >= 3 and parts[-2] in _CREATIVE_KINDS:
        return f"{_CREATIVE_KINDS[parts[-2]]} {parts[-1]}"
    return str(creative_id)


def _by_ad(rows: list[dict], limit: int = 12) -> list[dict]:
    """Ad-level numbers: each ad set runs one ad at a time, identified by its creative, so rows are grouped by
    creative. Sorted by spend; rows without a creative (other platforms) are left out."""
    agg: dict[str, dict] = {}
    for r in rows:
        cid = r.get("creative_id")
        if not cid:
            continue
        a = agg.setdefault(cid, {"ad": _ad_name(cid), "creative_id": cid, "campaign": r["campaign_name"],
                                 "spend": 0.0, "revenue": 0.0, "purchases": 0, "ad_sets": set()})
        a["spend"] += r["spend"]; a["revenue"] += r["revenue"]; a["purchases"] += r["purchases"]
        a["ad_sets"].add(r["adset_name"])
    out = sorted(agg.values(), key=lambda a: -a["spend"])[:limit]
    return [{"ad": a["ad"], "creative_id": a["creative_id"], "campaign": a["campaign"],
             "spend": an.format_inr(a["spend"]), "revenue": an.format_inr(a["revenue"]),
             "roas": round(a["revenue"] / a["spend"], 2) if a["spend"] else None, "purchases": a["purchases"],
             "ad_sets": sorted(a["ad_sets"])} for a in out]


def _by_adset(rows: list[dict]) -> list[dict]:
    agg: dict[str, dict] = {}
    for r in rows:
        a = agg.setdefault(r["adset_id"], {"name": r["adset_name"], "spend": 0.0, "revenue": 0.0, "purchases": 0})
        a["spend"] += r["spend"]; a["revenue"] += r["revenue"]; a["purchases"] += r["purchases"]
    out = []
    for a in agg.values():
        roas = round(a["revenue"] / a["spend"], 2) if a["spend"] else None
        out.append({"name": a["name"], "spend": an.format_inr(a["spend"]), "revenue": an.format_inr(a["revenue"]),
                    "roas": roas, "purchases": a["purchases"], "_spend": a["spend"]})
    out.sort(key=lambda x: -x["_spend"])
    for o in out:
        o.pop("_spend")
    return out


def _by_adset_numbers(rows: list[dict]) -> list[dict]:
    """Per ad set sums as numbers (for the screen), highest spend first."""
    agg: dict[str, dict] = {}
    for r in rows:
        a = agg.setdefault(r["adset_id"], {"name": r["adset_name"], "platform": r.get("platform"), "spend": 0.0,
                                           "revenue": 0.0, "purchases": 0})
        a["spend"] += r["spend"]; a["revenue"] += r["revenue"]; a["purchases"] += r["purchases"]
    out = [{**a, "spend": round(a["spend"], 2), "revenue": round(a["revenue"], 2),
            "roas": round(a["revenue"] / a["spend"], 2) if a["spend"] else None} for a in agg.values()]
    out.sort(key=lambda x: (-x["spend"], x["name"]))
    return out


def _performance_for_ui(title: str, platform: str | None, label: str, start, end, total: dict, rows: list[dict],
                        rows_are: str = "ad_sets") -> dict:
    return {"title": title, "platform": platform, "period": label, "start": str(start), "end": str(end),
            "total": {k: total.get(k) for k in ("spend", "revenue", "roas", "purchases")},
            "rows_are": rows_are, "rows": rows[:12]}


def _speakable(summ: dict) -> dict:
    out = dict(summ)
    for k in ("spend", "revenue", "cpa", "aov"):
        if isinstance(out.get(k), (int, float)):
            out[k + "_inr"] = an.format_inr(out[k])
    return out


def _platform_msg(e: PlatformError) -> str:
    name = "Meta" if e.platform == "meta" else "Google Ads"
    return {
        "auth": f"{name} rejected the access token (it may have expired). Reconnect the {name} account.",
        "permission": f"The {name} account does not allow this change (missing permission).",
        "rate_limit": f"{name} is rate-limiting us right now. Try again in a minute.",
        "not_found": f"{name} could not find that object.",
        "network": f"Could not reach {name}.",
        "server": f"{name} had a temporary error.",
    }.get(e.kind, f"{name} error: {e.message}")
