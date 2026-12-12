"""The agent's tools. Shared by the voice server (Gemini Live) and the ADK agent (Agent Engine / Gemini Enterprise).

Read-only tools: list_campaigns, get_performance, diagnose_roas_change, get_ad_set_status, recent_changes,
drill_down, get_breakdown, find_creative_fatigue, find_budget_winners, morning_brief, fix_plan.
Write tools (all gated, see gate.py): propose_action, propose_budget_shift, propose_fix, execute_approved_action,
propose_undo. A propose_* tool only prepares a change; nothing happens until the gate accepts the buyer's yes.

Every tool returns a JSON-safe dict with "ok". Failures are returned as {"ok": False, "error": "..."} with a
message the model can say out loud; tools never raise into the model loop.
Numbers come from analytics.py; the model is told to only repeat them, never compute or invent its own.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from google.genai import types

from . import analytics as an
from .config import IST, ROOT, Settings
from .data.catalog import Catalog, catalog_from_scenario, load_catalog, scenario_aliases, with_reporting_only
from .data.schema import BREAKDOWN_VALUES
from .data.store import DataNotLoadedError, PerformanceStore
from .gate import ActionGate, GateError, ItemSpec, Proposal, ProposalItem
from .language import LANG_NAMES, Lang, detect_language
from .platforms.base import AdPlatform, PlatformError

log = logging.getLogger(__name__)
SCENARIO = ROOT / "adpilot" / "data" / "scenario.json"
ADS_NOTE = ("'ads' is ad-level performance: each ad set runs 2-4 ads; 'ads' groups them by creative (say 'Video 07', "
            "never the id). Use it for any question about ads or creatives (best ad, worst ad, which ad to stop). The "
            "ad table is spoken, not on screen. AdPilot can read ads but changes only ad sets (pause, resume, budget): "
            "to stop one ad, offer to pause the ad sets running it, or suggest doing it in Ads Manager. An ad has no "
            "budget of its own on Meta (the budget is on the ad set): for an ad's budget, offer its ad sets' budgets.")
DayNumbers = tuple[str, float, float]  # an ad set's (name, spend, revenue) on one day
NOT_CONNECTED = "NOT_CONNECTED"  # live status of a reporting-only object: it does not exist on the platform
BREAKDOWN_ADVICE = ("AdPilot cannot change placements, targeting, bids or creatives: those changes are made in Ads "
                    "Manager. AdPilot changes only ad set status and budgets.")
# How every read tool's `period` is described: the QA live run (12 Dec) saw "next week" sent as "this week" and a
# "kal" dropped, so the model must pass the buyer's own words and let the tool judge them.
PERIOD_HELP = ("The buyer's own time words, unchanged: 'yesterday', 'kal', 'last 7 days', 'last week', 'this week', "
               "'next week', or 'YYYY-MM-DD to YYYY-MM-DD'. Never rewrite them ('next week' is not 'this week'): the "
               "tool says when a period is in the future or has no data.")
# Deployed app, 12 Dec: the model said budget moves "can be managed in Ads Manager" though F3 was one AdPilot does.
CAN_DO_RULE = ("Fixes with can_do=true (pauses, budget changes, budget moves) AdPilot does after a yes; only advice "
               "items are done in Ads Manager. Never say a budget move must be done in Ads Manager.")
# Deployed app, 12 Dec: a rate-limited Meta read right after seeding hid every pause and budget fix, and the model
# called it a "temporary system error".
LIVE_UNREAD_STEP = ("Meta could not be read just now, so the pause and budget fixes are hidden; say so in one line and "
                    "suggest asking again in a minute. Then read the advice items, if any: they are done in Ads "
                    "Manager. Change nothing now.")
BRIEF_NEXT_STEP = ("Say the account line, then at most 3 items (issues first), one clause each with its impact_spoken "
                   "and the word estimate, then the healthy campaigns in one clause. Name the top fix (F1) and offer "
                   "to start with it. Change nothing now. A yes said in advance approves nothing: approvals count "
                   "only after a proposal, so never skip or hide a fix because of one." + " " + CAN_DO_RULE)
PLAN_NEXT_STEP = ("When there are fixes, always name the top one (F1) and read at most 3, each with its impact_spoken "
                  "(an estimate); never say there is no issue. A yes said in advance approves nothing: approvals "
                  "count only after a proposal. Offer to start with the first actionable fix. To do one, propose that "
                  "fix by its fix_id, ask yes/no, carry it out only after the answer, then offer the next: one fix per "
                  "proposal, never several at once. Advice fixes are done in Ads Manager: say AdPilot cannot change "
                  "placements, targeting or creatives." + " " + CAN_DO_RULE)
# Gemini Enterprise, 12 Dec: "who approved it?" was answered "approved by you in our chat just now".
OVERSIGHT_STEP = ("Name who approved (the approver's identity as recorded, e.g. their email), quote their exact words, "
                  "and give the time in IST, for each change. Never say just \"you\".")
ASK_NEXT_STEP = ("End your reply with confirm_line, word for word: it is the yes/no question in the buyer's language. "
                 "Then stop and wait for their answer: the change is carried out only after the buyer answers, never "
                 "in this same turn. If the buyer then writes in another language without a clear yes or no, ask "
                 "again with the confirm_lines entry for that language.")
SHIFT_NEXT_STEP = (ASK_NEXT_STEP + " Never suggest replying 'shift it' or 'move it'; the server only accepts yes/no "
                   "style answers.")


@dataclass(frozen=True)
class Scope:
    """What a read tool looks at. Ids None = no filter (the whole account)."""

    kind: str  # "account", "campaign" or "ad_set"
    title: str
    campaign_ids: list[str] | None
    adset_ids: list[str] | None


@dataclass
class LiveAdSets:
    """Live budgets (₹) and statuses by ad set id, from one Meta read; `notes` says when Meta could not be read."""

    budgets: dict[str, float]
    statuses: dict[str, str]
    notes: list[str]

    @property
    def unavailable(self) -> bool:
        return bool(self.notes)

    def active_budgets(self) -> dict[str, float]:
        return {k: v for k, v in self.budgets.items() if self.statuses.get(k) == "ACTIVE"}


@dataclass
class PlanInputs:
    """The rows and live state one brief or plan is computed from."""

    end: date
    adset_rows: list[dict]
    ad_rows: list[dict]
    breakdowns: dict[str, list[dict]]
    live: LiveAdSets

    def findings(self) -> list[an.Finding]:
        return an.collect_findings(adset_rows=self.adset_rows, ad_rows=self.ad_rows, breakdown_rows=self.breakdowns,
                                   budgets_inr=self.live.budgets, statuses=self.live.statuses, end=self.end)

    def last_7_days(self) -> list[dict]:
        start = (self.end - timedelta(days=6)).isoformat()
        return [r for r in self.adset_rows if r["date"] >= start]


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
        # The latest ranked fix plan (fix_plan / morning_brief), so "do fix 1" can be proposed on its own later.
        self.plan: list[an.Fix] = []
        self.plan_scope = ""
        # The language of the buyer's latest message that had one (see note_buyer_text): confirmation questions and
        # refusals are worded in it.
        self.buyer_language: Lang = "en"
        # The buyer's last two messages: an ad set the model picks is checked against the words they used.
        self.recent_buyer_text: list[str] = []

    def note_buyer_text(self, text: str) -> Lang:
        """Read the language of one buyer message (typed or transcribed); a message with no signal ("ok") keeps the
        last one. Returns the language now in use. The message is also kept for the ad set name check."""
        self.buyer_language = detect_language(text) or self.buyer_language
        if text and text.strip():
            self.recent_buyer_text = [*self.recent_buyer_text, text.strip()][-2:]
        return self.buyer_language

    def _named_elsewhere(self, chosen: list[dict]) -> str | None:
        """A speakable refusal when the buyer's own words name a DIFFERENT ad set clearly better than one the model
        chose, competing for the same words (full voice run, 12 Dec, M13: "Past Purchasers" became "CR | Past
        Customers 180d"). None when the buyer named no ad set ("pause them") or the choice fits their words."""
        said = set(_name_words(" ".join(self.recent_buyer_text)))
        if not said or not chosen:
            return None
        names = {o["id"]: _name_words(o["name"]) for o in self.objects.values()}
        df: dict[str, int] = {}
        for words in names.values():
            for w in set(words):
                df[w] = df.get(w, 0) + 1

        def hits(oid: str) -> set[str]:
            return {w for w in names.get(oid, []) if any(an._similarity(q, w) >= 0.8 for q in said)}

        def score(ws: set[str]) -> float:
            return sum(1 / df[w] for w in ws)

        chosen_ids = {o["id"] for o in chosen}
        if not any(hits(o["id"]) for o in chosen):
            # None of the chosen ad sets is in the buyer's words: refuse only when the words clearly name one other
            # ad set ("pause the Men one" proposed for Women); "pause them" names none and passes.
            named = sorted(((score(h), oid) for oid in names if oid not in chosen_ids and (h := hits(oid))),
                           reverse=True)
            if named and named[0][0] >= 1.0 and (len(named) == 1 or named[1][0] < named[0][0]):
                other = self.objects[named[0][1]]["name"]
                return (f"Did you mean {other}? The buyer's words name it, not "
                        f"{', '.join(o['name'] for o in chosen)}. Nothing was proposed: ask which one they mean, "
                        "then propose it with that ad set.")
            return None
        for o in chosen:
            mine = hits(o["id"])
            rivals = sorted(((score(h), oid) for oid in names if oid not in chosen_ids
                             and (h := hits(oid)) & mine), reverse=True)
            if not rivals:
                continue
            best, oid = rivals[0]
            runner_up = rivals[1][0] if len(rivals) > 1 else 0.0
            if best >= score(mine) + 0.5 and best > runner_up:
                other = self.objects[oid]["name"]
                return (f"Did you mean {other}? The buyer's words name it rather than {o['name']}. Nothing was "
                        "proposed: ask which one they mean, then propose it with that ad set.")
        return None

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
        return out

    @staticmethod
    def _index_campaigns(c: Catalog) -> list[dict]:
        """Campaign refs for name resolution. Aliases (older names, e.g. 'Diwali Sale' for 'Wedding Season Sale') come
        from the catalog, or from scenario.json by campaign key when the catalog was seeded before aliases existed."""
        fallback = scenario_aliases(SCENARIO)
        out = []
        for x in c["meta"]["campaigns"]:
            ref = {"id": x["id"], "name": x["name"], "platform": "meta"}
            if x.get("reporting_only"):
                ref["reporting_only"] = True
            aliases = x.get("aliases") or fallback.get(x.get("key", ""), [])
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
        cands = [c["name"] for c in r.get("candidates", [])]
        if cands:
            return None, f"'{query}' could match {', '.join(cands)}. Ask the buyer which one."
        names = ", ".join(c["name"] for c in self.campaigns)
        return None, f"No campaign called '{query}'. Campaigns are: {names}."

    def _find_adset(self, ref: str) -> tuple[dict | None, str | None]:
        """An ad set by id, exact name or a unique part of its name; else a speakable error naming the candidates."""
        o = self._resolve_object(ref)
        if o is not None:
            return o, None
        low = str(ref).strip().lower()
        many = [x["name"] for x in self.objects.values() if low and low in x["name"].lower()]
        if many:
            return None, f"'{ref}' could be {', '.join(many[:5])}. Ask the buyer which one."
        return None, f"No ad set called '{ref}'. The campaign list gives every ad set name."

    def _scope(self, campaign: str, ad_set: str) -> tuple[Scope | None, str | None]:
        """What a read tool looks at: one ad set, one campaign or (both empty) the whole account."""
        if ad_set:
            o, err = self._find_adset(ad_set)
            if o is None:
                return None, err
            return Scope("ad_set", o["name"], [o["campaign_id"]], [o["id"]]), None
        if campaign:
            camp, err = self._resolve_campaign(campaign)
            if camp is None:
                return None, err
            return Scope("campaign", camp["name"], [camp["id"]], None), None
        return Scope("account", "Whole account", None, None), None

    async def _ad_rows(self, start: date, end: date, campaign_ids: list[str] | None = None) -> list[dict]:
        """Ad rows for the 'ads' side answers. A deployment whose ad table is not loaded yet answers without them."""
        try:
            return list(await self.store.fetch_ad_rows(start, end, campaign_ids=campaign_ids))
        except DataNotLoadedError:
            log.warning("ad_daily is not loaded: answering without ad-level rows")
            return []

    # ------------------------------------------------------------------ read-only tools
    async def list_campaigns(self) -> dict:
        """Campaigns with their ad set names and ids (ids are for tools, never read them aloud)."""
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
        ads: dict[str, set] = {}  # campaign id -> ad names running in the last 7 days (ad-level data)
        try:
            per = an.resolve_period("last 7 days", self.s.as_of_date())
            for r in await self._ad_rows(per.start, per.end):
                ads.setdefault(str(r["campaign_id"]), set()).add(r["ad_name"])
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
                               "ad_sets": by_campaign.get(c["id"], [])}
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
        ids = [camp["id"]] if camp else None
        rows, ad_rows = await asyncio.gather(self.store.fetch_rows(start, end, campaign_ids=ids),
                                             self._ad_rows(start, end, ids))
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
                    "ad_sets": by_adset[:10], "ads": _by_ad(ad_rows), "ads_note": ADS_NOTE, "on_screen": on_screen}
        ov = an.account_overview(rows, start, end)
        await self._hook("on_performance", _performance_for_ui(
            "Whole account", None, label, start, end, ov["total"],
            [{"name": c["campaign_name"], "platform": c["platform"], "spend": c["spend"], "revenue": c["revenue"],
              "roas": c["roas"], "purchases": c["purchases"]} for c in ov["campaigns"]], rows_are="campaigns"))
        return {"ok": True, "period": label, "period_note": per.note, "start": str(start), "end": str(end),
                "overview": ov, "ads": _by_ad(ad_rows), "ads_note": ADS_NOTE, "on_screen": on_screen}

    async def diagnose_roas_change(self, campaign: str, day: str = "yesterday", auto_propose: bool = True) -> dict:
        """Why a campaign's ROAS moved. With auto_propose (the voice path) the pause proposal is created in the same
        call, one model round trip sooner; the ADK analyst passes False because only the operator may propose."""
        camp, err = self._resolve_campaign(campaign)
        if err:
            return {"ok": False, "error": err}
        as_of = self.s.as_of_date()
        try:
            per = an.resolve_period(day or "yesterday", as_of)
        except an.PeriodError as e:
            return {"ok": False, "error": str(e)}
        target = per.end  # a range ("last week") is explained by its last full day
        # Whole account, so the diagnosis can say whether the rest of the account moved too; the campaign's ads on the
        # day show which creative inside the causes took the money. Both reads run at once.
        rows, ad_rows = await asyncio.gather(
            self.store.fetch_rows(target - timedelta(days=BASELINE_DAYS), target),
            self._ad_rows(target, target, [camp["id"]]))
        d = dict(an.diagnose_roas_change(rows, camp["id"], target, baseline_days=BASELINE_DAYS))
        if d.get("status") != "ok":
            return {"ok": False, "error": d.get("message", "Could not diagnose this change.")}
        d["creative_split"] = an.creative_split(ad_rows, d.get("causes", []), target) if d.get("causes") else []
        # Attach live statuses so we never propose pausing something already paused.
        recs = d.get("recommended_actions", [])
        statuses = await self._live_statuses([r["object_id"] for r in recs])
        for r in recs:
            r["current_status"] = statuses.get(r["object_id"], "unknown")
        d["day_label"], d["period_note"] = per.label, per.note
        await self._hook("on_findings", d)
        out = {"ok": True, **_for_model(d)}
        todo = [r for r in recs if r.get("current_status") == "ACTIVE"]
        first = _first_sentence_rule(d)
        if todo and not auto_propose:  # the ADK analyst: it cannot propose, so it hands over in this same reply
            out["next_step"] = (f"Explain the cause in one or two sentences. {first} Do not ask a yes/no question. "
                                "Now, in this same reply, transfer to the operator agent so it proposes PAUSE of "
                                f"ad_set_ids {[r['object_id'] for r in todo]}.")
        elif todo:
            # Create the proposal here, in the same tool call: the model can speak the cause and the question at once,
            # one round trip sooner. Nothing changes until the buyer's later yes (the gate checks it).
            ids = [r["object_id"] for r in todo]
            imp, sc = d.get("cause_impact") or {}, d.get("shared_creative") or {}
            bits = []
            if imp.get("roas") is not None and imp.get("spend") is not None:
                bits.append(f"ROAS {imp['roas']:.1f} on {an.format_inr(imp['spend'])} spent {per.label}")
            if sc.get("creative_id"):
                bits.append(f"after switching to {creative_display(sc['creative_id'])}")
            reason = (", ".join(bits) + ".") if bits else "Recommended by the ROAS diagnosis."
            try:
                day = {a["adset_id"]: (a["name"], a["spend"], a["revenue"]) for a in d.get("ad_sets", [])}
                prop = await self._link_to_plan(await self._propose_action(  # the plan's F1 chip follows it too
                    "PAUSE", ids, reason[:1].upper() + reason[1:], day_numbers=day, day_label=per.label))
            except (GateError, PlatformError) as e:  # keep the diagnosis; the model can propose again
                prop = {"ok": False, "error": str(e)}
            if prop.get("ok"):
                out["proposal"] = {k: prop[k] for k in ("proposal_id", "items", "expires_in_s", "figures_day",
                                                        "confirm_line", "confirm_lines")
                                   if k in prop}
                out["next_step"] = (f"A proposal to pause these {len(ids)} ad sets already exists (proposal_id "
                                    f"{prop['proposal_id']}). Do NOT propose it again. Now explain the cause in one or "
                                    f"two sentences. {first} End with the proposal's confirm_line, word for word, and "
                                    "wait: carry it out with this proposal_id only after the buyer answers, in a later "
                                    "turn.")
            else:
                out["next_step"] = ("In this same turn, BEFORE speaking, make the pause proposal: action PAUSE, "
                                    f"ad_set_ids {ids}. Then explain the cause in one or two sentences. {first} "
                                    "End with that result's confirm_line. Never ask the question before the proposal "
                                    "exists.")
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
            out["next_step"] = " ".join(x for x in ("Explain the finding.", first, "There is nothing to pause.") if x)
        return out

    async def get_ad_set_status(self, ad_set_ids: list[str]) -> dict:
        objs = [self._resolve_object(x) for x in ad_set_ids or []]
        unknown = [x for x, o in zip(ad_set_ids or [], objs, strict=True) if o is None]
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

    # ------------------------------------------------------------------ v2 read-only tools: drill-down to the plan
    async def drill_down(self, campaign: str = "", ad_set: str = "", level: str = "",
                         period: str = "last 7 days") -> dict:
        """A period against the one before it, one level down from the scope (account -> campaigns -> ad sets -> ads)."""
        scope, err = self._scope(campaign, ad_set)
        if scope is None:
            return {"ok": False, "error": err}
        level = _LEVEL_ALIASES.get((level or "").strip().lower(), (level or "").strip().lower()) or _BELOW[scope.kind]
        if level not in _LEVELS_UNDER[scope.kind]:
            return {"ok": False, "error": f"Level '{level}' is not below {scope.title}: choose "
                                          f"{' or '.join(_LEVELS_UNDER[scope.kind])}."}
        try:
            per = an.resolve_period(period or "last 7 days", self.s.as_of_date())
        except an.PeriodError as e:
            return {"ok": False, "error": str(e)}
        prev = an.previous_period(per.start, per.end)
        rows = await self._level_rows(level, prev[0], per.end, scope)
        cur_rows = [r for r in rows if r["date"] >= per.start.isoformat()]
        if not cur_rows:
            return {"ok": False, "error": f"No data for {scope.title} in {per.label}."}
        lines = an.compare_periods(rows, _ANALYTICS_LEVEL[level], (per.start, per.end), prev)
        prev_label = an.resolve_period(f"{prev[0]} to {prev[1]}", self.s.as_of_date()).label
        title = f"{scope.title} by {_LEVEL_WORDS[level]}"
        await self._hook("on_drilldown", _drilldown_for_ui(title, level, per, prev_label, lines))
        return {"ok": True, "level": level, "scope": scope.title, "period": per.label, "period_note": per.note,
                "start": str(per.start), "end": str(per.end),
                "previous": {"start": str(prev[0]), "end": str(prev[1]), "label": prev_label},
                "total": _speakable(an.summarize(rows, per.start, per.end)),
                "total_before": _speakable(an.summarize(rows, prev[0], prev[1])),
                "lines": [_line_for_model(x, level) for x in lines[:12]], **_best_and_worst(lines),
                "on_screen": "This table is now on the buyer's screen in the Diagnosis panel."}

    async def _level_rows(self, level: str, start: date, end: date, scope: Scope) -> list[dict]:
        if level == "ad":
            return list(await self.store.fetch_ad_rows(start, end, campaign_ids=scope.campaign_ids,
                                                       adset_ids=scope.adset_ids))
        return list(await self.store.fetch_rows(start, end, campaign_ids=scope.campaign_ids))

    async def get_breakdown(self, dimension: str, campaign: str = "", ad_set: str = "",
                            period: str = "last 14 days") -> dict:
        """Spend and ROAS by placement, age, gender, device or region, with leaks and strong slices flagged."""
        dimension = (dimension or "").strip().lower()
        if dimension not in BREAKDOWN_VALUES:
            return {"ok": False, "error": "dimension must be placement, age, gender, device or region."}
        scope, err = self._scope(campaign, ad_set)
        if scope is None:
            return {"ok": False, "error": err}
        try:
            per = an.resolve_period(period or "last 14 days", self.s.as_of_date())
        except an.PeriodError as e:
            return {"ok": False, "error": str(e)}
        rows = await self.store.fetch_breakdown_rows(per.start, per.end, dimension, campaign_ids=scope.campaign_ids,
                                                     adset_ids=scope.adset_ids)
        if not rows:
            return {"ok": False, "error": f"No {dimension} breakdown for {scope.title} in {per.label}: breakdowns "
                                          "cover only the most recent weeks."}
        start = max(per.start, min(date.fromisoformat(r["date"]) for r in rows))  # breakdowns may start later
        result = an.breakdown_skew(rows, dimension, start, per.end)
        message = _breakdown_message(result, scope.title)
        await self._hook("on_breakdown", _breakdown_for_ui(scope.title, result, per.label, message))
        return {"ok": True, "dimension": dimension, "scope": scope.title, "period": per.label,
                "start": result["start"], "end": result["end"],
                **({"period_note": f"Breakdowns start on {start}, so this covers {start} to {per.end}."}
                   if start > per.start else {}),
                "values": [_slice_for_model(v) for v in result["values"]],
                "leaks": [_label(v) for v in result["leaks"]], "strong": [_label(v) for v in result["strong"]],
                "message": message, "advice_note": BREAKDOWN_ADVICE}

    async def find_creative_fatigue(self, campaign: str = "") -> dict:
        """Ads wearing out over the last 21 days."""
        scope, err = self._scope(campaign, "")
        if scope is None:
            return {"ok": False, "error": err}
        end = self._yesterday()
        start = end - timedelta(days=an.FATIGUE_WINDOW - 1)
        rows = await self.store.fetch_ad_rows(start, end, campaign_ids=scope.campaign_ids)
        ads = an.creative_fatigue(rows, end)
        where = "" if scope.kind == "account" else f" in {scope.title}"
        if ads:
            message = f"{len(ads)} ad{'s are' if len(ads) != 1 else ' is'} wearing out{where}: " + "; ".join(
                f"{a['ad_name']} in {an.short_adset_name(a['adset_name'])}: frequency {a['first_week']['frequency']:.2f} "
                f"to {a['last_week']['frequency']:.2f}, ROAS {a['first_week']['roas']:.2f} to {a['last_week']['roas']:.2f}, "
                f"worth {_spoken(a['impact_inr_per_day'])} (estimate)" for a in ads[:3]) + "."
        else:
            message = (f"No ad is wearing out{where}: none shows frequency rising while CTR and ROAS fall over the "
                       "last 21 days.")
        return {"ok": True, "window": {"start": str(start), "end": str(end)},
                "ads": [{**a, "impact_spoken": _spoken(a["impact_inr_per_day"])} for a in ads], "message": message,
                "advice_note": BREAKDOWN_ADVICE}

    async def find_budget_winners(self) -> dict:
        """Ad sets spending their whole budget every day at a ROAS far above the account."""
        live = await self._live_adsets()
        if live.unavailable:
            return {"ok": False, "error": "Meta's live budgets could not be read right now, so I can't tell which ad "
                                          "sets are held back by their budget. Try again shortly."}
        end = self._yesterday()
        rows = await self.store.fetch_rows(end - timedelta(days=6), end)
        winners = an.budget_capped_winners(rows, live.active_budgets(), end)
        step = float(self.s.max_budget_change_pct)
        out = [{**w, "step_inr": an.format_inr(math.floor(w["daily_budget"] * step / 100))} for w in winners]
        if out:
            message = "; ".join(f"{an.short_adset_name(w['adset_name'])} spends {w['utilisation_pct']:.0f}% of its "
                                f"{an.format_inr(w['daily_budget'])} budget daily at ROAS {w['roas']:.2f} (account "
                                f"{w['account_roas']:.2f})" for w in out) + "."
        else:
            message = "No ad set is held back by its budget: none spends its full budget daily at a ROAS well above " \
                      "the account."
        return {"ok": True, "winners": out, "message": message,
                "next_step": ("Answer the question: say which ad sets are held back by their budget, with their ROAS. "
                              "Then offer to find where the money should come from (the fix plan). Do not prepare "
                              "any change until the buyer asks for one." if out else "Say so plainly. Change nothing.")}

    async def morning_brief(self) -> dict:
        """What broke overnight: the whole account yesterday vs the 7 days before, every issue and opportunity."""
        inputs = await self._plan_inputs()
        findings = inputs.findings()
        fixes = self._plan_fixes(inputs, findings)
        brief = an.morning_brief(findings, fixes, inputs.adset_rows, inputs.end)
        await self._set_plan(fixes, "Whole account")
        await self._hook("on_brief", _brief_for_ui(brief))
        doable = {x["fix_id"] for x in fixes if x["actionable"]}
        for item in [*brief["issues"], *brief["opportunities"]]:
            item["impact_spoken"] = _spoken(item["impact_inr_per_day"])  # type: ignore[typeddict-unknown-key]
            item["can_do"] = item.get("fix_id") in doable  # type: ignore[typeddict-unknown-key]
        day_label = an.resolve_period("yesterday", self.s.as_of_date()).label
        return {"ok": True, **brief, "day_label": day_label, "notes": inputs.live.notes,
                "next_step": LIVE_UNREAD_STEP if inputs.live.notes else BRIEF_NEXT_STEP}

    async def fix_plan(self, campaign: str = "") -> dict:
        """Ranked fixes with estimated rupee impact, for the account or one campaign."""
        scope, err = self._scope(campaign, "")
        if scope is None:
            return {"ok": False, "error": err}
        inputs = await self._plan_inputs()
        every = inputs.findings()
        # Planned from every finding, so a campaign's plan picks the same donor as the account plan (it must never
        # take money from an ad set another fix pauses or refreshes); only the fixes are limited to the campaign.
        fixes = self._plan_fixes(inputs, every, scope.campaign_ids)
        findings = [f for f in every if scope.campaign_ids is None or f["campaign_id"] in scope.campaign_ids]
        await self._set_plan(fixes, scope.title)
        healthy = not findings
        if healthy:
            message = _healthy_message(scope.title, inputs.adset_rows, scope.campaign_ids, inputs.end)
        elif fixes:
            message = f"{len(fixes)} fix{'es' if len(fixes) != 1 else ''}, biggest estimated gain first: " + "; ".join(
                f"{x['fix_id']} {x['title']}{_about(x['impact_inr_per_day'])}" for x in fixes[:3]) + "."
        else:
            message = "Nothing to change: " + "; ".join(f["headline"] for f in findings[:2]) + "."
        return {"ok": True, "scope": scope.title, "healthy": healthy,
                "fixes": [_fix_for_model(x) for x in fixes], "message": message, "notes": inputs.live.notes,
                "next_step": LIVE_UNREAD_STEP if inputs.live.notes else PLAN_NEXT_STEP if fixes
                else "Say plainly there is nothing to fix; never invent a problem."}

    def _plan_fixes(self, inputs: PlanInputs, findings: list[an.Finding],
                    campaign_ids: list[str] | None = None) -> list[an.Fix]:
        """The ranked fixes, within this deployment's budget limits (the same ones the gate enforces)."""
        return an.plan_fixes(findings, inputs.last_7_days(), inputs.live.budgets, inputs.live.statuses,
                             max_step_pct=float(self.s.max_budget_change_pct),
                             floor_inr=self.s.min_daily_budget_minor / 100, campaign_ids=campaign_ids)

    def _yesterday(self) -> date:
        return self.s.as_of_date() - timedelta(days=1)

    async def _plan_inputs(self) -> PlanInputs:
        """Everything the brief and the plan read: 21 days of ad set and ad rows, 14 days of each breakdown (all at
        once), and the live budgets and statuses from one Meta read."""
        end = self._yesterday()
        start = end - timedelta(days=an.FATIGUE_WINDOW - 1)
        bd_start = end - timedelta(days=an.BREAKDOWN_FINDING_DAYS - 1)
        dims = list(BREAKDOWN_VALUES)
        adset_rows, ad_rows, *bds = await asyncio.gather(
            self.store.fetch_rows(start, end), self.store.fetch_ad_rows(start, end),
            *(self.store.fetch_breakdown_rows(bd_start, end, d) for d in dims))
        return PlanInputs(end, list(adset_rows), list(ad_rows), dict(zip(dims, bds, strict=True)),
                          await self._live_adsets())

    async def _live_adsets(self) -> LiveAdSets:
        """Live budgets (₹) and statuses of every ad set from one Meta read. If Meta cannot be read, nothing counts as
        ACTIVE, so no change is planned on a guess."""
        try:
            objs = await self._platform_for("meta").list_ad_sets()
        except (PlatformError, GateError) as e:
            log.warning("live budgets unavailable: %s", e)
            return LiveAdSets({}, {}, ["live budgets unavailable: no budget or pause fixes until Meta can be read"])
        return LiveAdSets({o.id: o.daily_budget_minor / 100 for o in objs if o.daily_budget_minor},
                          {o.id: o.status for o in objs}, [])

    async def _set_plan(self, fixes: list[an.Fix], scope: str) -> None:
        """Replace the plan. A fix whose proposal is still waiting keeps its link to it, so the buyer's yes after a
        re-run of the brief or plan still marks the fix done."""
        self._sync_plan()
        waiting = {_fix_identity(x): x for x in self.plan if x["status"] == "proposed"}
        for x in fixes:
            if (old := waiting.get(_fix_identity(x))) is not None:
                x["status"], x["proposal_id"] = old["status"], old["proposal_id"]
        self.plan, self.plan_scope = fixes, scope
        await self._hook("on_plan", self._plan_for_ui())

    def _plan_for_ui(self) -> dict:
        self._sync_plan()
        return {"scope": self.plan_scope, "fixes": [{k: x[k] for k in _PLAN_UI_KEYS} for x in self.plan]}

    def _sync_plan(self) -> None:
        """A proposed fix follows its proposal: declined, expired, or back to open when a newer proposal replaced it."""
        self.gate.current()  # marks the waiting proposal EXPIRED once its time is up
        for x in self.plan:
            p = self.gate.proposals.get(x["proposal_id"] or "")
            if x["status"] != "proposed" or p is None:
                continue
            if p.state == "SUPERSEDED":
                x["status"], x["proposal_id"] = "open", None
            elif p.state in _FIX_STATE:
                x["status"] = _FIX_STATE[p.state]

    def plan_state(self) -> dict:
        """The plan as JSON-safe data, so the ADK agent can keep it in session state between messages."""
        self._sync_plan()
        return {"scope": self.plan_scope, "fixes": [dict(x) for x in self.plan]}

    def load_plan_state(self, state: dict | None) -> None:
        state = state or {}
        self.plan = [dict(x) for x in state.get("fixes") or []]  # type: ignore[misc]
        self.plan_scope = str(state.get("scope") or "")

    # ------------------------------------------------------------------ write tools (gated)
    async def propose_action(self, action: str, ad_set_ids: list[str], reason: str, budget_change_pct: float = 0.0) -> dict:
        chosen = [o for ref in ad_set_ids or [] if (o := self._resolve_object(ref)) is not None]
        if err := self._named_elsewhere(chosen):
            return {"ok": False, "error": err}
        return await self._link_to_plan(await self._propose_action(action, ad_set_ids, reason, budget_change_pct))

    async def propose_budget_shift(self, from_ad_set: str, to_ad_set: str, amount_inr: float, reason: str = "") -> dict:
        chosen = [o for ref in (from_ad_set, to_ad_set) if (o := self._find_adset(ref)[0]) is not None]
        if err := self._named_elsewhere(chosen):
            return {"ok": False, "error": err}
        return await self._link_to_plan(await self._propose_budget_shift(from_ad_set, to_ad_set, amount_inr, reason))

    async def _link_to_plan(self, r: dict) -> dict:
        """A proposal made by name ("move budget from Advantage+ to Past Purchasers") that is exactly an open plan
        fix's change is that fix: link it, so the fix's chip follows the proposal to done like propose_fix does."""
        p = self.gate.proposals.get(r.get("proposal_id") or "") if r.get("ok") else None
        if p is None or not self.plan:
            return r
        was = [(x["status"], x["proposal_id"]) for x in self.plan]
        self._sync_plan()  # a fix whose proposal this one replaced is open again
        fix = next((x for x in self.plan if x["actionable"] and x["action"] and x["status"] not in ("done", "partial")
                    and _is_fix_change(x["action"], p, self.s)), None)
        if fix is not None:
            fix["status"], fix["proposal_id"] = "proposed", p.id
            r = {**r, "fix_id": fix["fix_id"]}
        if was != [(x["status"], x["proposal_id"]) for x in self.plan]:
            await self._hook("on_plan", self._plan_for_ui())
        return r

    async def _propose_action(self, action: str, ad_set_ids: list[str], reason: str, budget_change_pct: float = 0.0,
                              day_numbers: dict[str, DayNumbers] | None = None, day_label: str = "yesterday") -> dict:
        """propose_action. day_numbers: each ad set's spend and revenue on the diagnosed day, when the caller already
        has them (the diagnosis), so the result can quote them without another read."""
        action = (action or "").upper().strip()
        if action not in ("PAUSE", "ACTIVATE", "SET_BUDGET"):
            return {"ok": False, "error": "action must be PAUSE, ACTIVATE or SET_BUDGET."}
        specs, unknown, not_connected, capped = [], [], [], None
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
                                          + (f" Unknown ad sets: {', '.join(unknown)}." if unknown else "")}
        if unknown and not specs:
            ads = await self._ads_named(unknown)
            if ads:  # "Catalog ad 01 ka budget badha do": an ad, not an ad set
                return {"ok": False, "error": "These are ads, not ad sets: " + "; ".join(
                    f"{n} runs in {', '.join(sets)}" for n, sets in ads.items()) + ". Tell the buyer in one sentence "
                    "that on Meta an ad has no budget or switch of its own here: AdPilot changes the ad set it runs "
                    "in. Offer to make this change on those ad sets instead (propose it on them only if they agree). "
                    "If an ad set is not connected in this demo, say so plainly."}
            return {"ok": False, "error": f"Unknown ad sets: {', '.join(unknown)}."}
        raising = action == "SET_BUDGET" and budget_change_pct > 0
        if day_numbers is None and (action == "PAUSE" or raising):
            day_numbers = await self._yesterday_numbers([sp.object_id for sp in specs])
        losing = [(n, rev / sp) for n, sp, rev in (day_numbers or {}).values()
                  if raising and sp > 0 and rev / sp < 1.0]
        p = await self.gate.propose(specs, creative_display(reason),
                                    capped_from=f"{abs(capped[0]):.0f}%" if capped else "")
        pub = p.public()
        await self._hook("on_proposal", pub)
        return {**_proposal_result(p, self.s, self.buyer_language, day_numbers if action == "PAUSE" else None,
                                 day_label),
                "notes": p.notes + ([f"Unknown ad sets ignored: {', '.join(unknown)}"] if unknown else [])
                + ([f"Reporting-only, not connected (cannot be changed), ignored: {', '.join(not_connected)}"]
                   if not_connected else [])
                + ([(f"Asked for {capped[0]:+.0f}%, capped at {capped[1]:+.0f}%: changes are limited to {limit:.0f}% "
                     "per action. Tell the buyer it was capped and ask yes/no for the capped change.")] if capped else [])
                + ([(f"Losing money yesterday: {', '.join(f'{n} (ROAS {r:.2f})' for n, r in losing)}. Before the yes/no "
                    "question, warn the buyer in one short clause that raising the budget spends more on "
                    f"{'this ad set' if len(losing) == 1 else 'these ad sets'}, then ask yes/no as usual: it is their "
                    "call, and a yes still goes ahead.")] if losing else []),
                "next_step": ASK_NEXT_STEP}

    async def _propose_budget_shift(self, from_ad_set: str, to_ad_set: str, amount_inr: float,
                                    reason: str = "") -> dict:
        """Prepare moving daily budget from one ad set to another: ONE proposal with two SET_BUDGET items, so the buyer
        approves (and undoes) the move as one change. Both sides stay within the step limit and the floor."""
        src, err = self._find_adset(from_ad_set)
        dst, err2 = self._find_adset(to_ad_set) if src else (None, None)
        if src is None or dst is None:
            return {"ok": False, "error": err or err2}
        if src["id"] == dst["id"]:
            return {"ok": False, "error": "The money must move between two different ad sets."}
        if src.get("reporting_only") or dst.get("reporting_only"):
            return {"ok": False, "error": "One of these ad sets is in the performance data only, not in the connected "
                                          "Meta account, so AdPilot cannot change its budget."}
        try:
            want = math.floor(float(amount_inr)) * 100
        except (TypeError, ValueError, OverflowError):
            want = 0
        if want <= 0:
            return {"ok": False, "error": "Say how many rupees a day to move, e.g. 2400."}
        a, b = await asyncio.gather(*(self._platform_for(o["platform"]).get_ad_set(o["id"]) for o in (src, dst)))
        if a.daily_budget_minor is None or b.daily_budget_minor is None:
            return {"ok": False, "error": "Both ad sets need a daily budget of their own to move money between them."}
        amount = min(want, _shift_cap_minor(a.daily_budget_minor, b.daily_budget_minor,
                                            float(self.s.max_budget_change_pct), self.s.min_daily_budget_minor))
        if amount <= 0:
            return {"ok": False, "error": "These budgets are too small to move money within the "
                                          f"{self.s.max_budget_change_pct:.0f}% / "
                                          f"₹{self.s.min_daily_budget_minor // 100:,} limits."}
        why = creative_display(reason) or (f"Move {an.format_inr(amount / 100)} a day from {an.short_adset_name(src['name'])} to "
                         f"{an.short_adset_name(dst['name'])}.")
        p = await self.gate.propose([ItemSpec("meta", src["id"], "SET_BUDGET", a.daily_budget_minor - amount),
                                     ItemSpec("meta", dst["id"], "SET_BUDGET", b.daily_budget_minor + amount)], why,
                                    capped_from=an.format_inr(want / 100) if amount < want else "")
        await self._hook("on_proposal", p.public())
        capped = ([(f"Asked for {an.format_inr(want / 100)}, capped at {an.format_inr(amount / 100)}: each budget "
                    f"may change at most {self.s.max_budget_change_pct:.0f}% per step and none may go below "
                    f"₹{self.s.min_daily_budget_minor // 100:,} a day. Tell the buyer it was capped.")]
                  if amount < want else [])
        return {**_proposal_result(p, self.s, self.buyer_language), "kind": "budget_shift", "amount": an.format_inr(amount / 100),
                "notes": p.notes + capped, "next_step": SHIFT_NEXT_STEP}

    async def propose_fix(self, fix_id: str) -> dict:
        """Prepare ONE fix of the latest plan as its own proposal; advice-only fixes are refused honestly."""
        if not self.plan:
            return {"ok": False, "error": "There is no fix plan yet. Make the fix plan or the morning brief first."}
        self._sync_plan()
        fix_id, corrected = _fix_id(fix_id), None
        said = _fix_said(self.recent_buyer_text[-1]) if self.recent_buyer_text else None
        if said and said != fix_id and any(x["fix_id"] == said for x in self.plan):
            # The buyer's own words win over the model's pick (voice run, 12 Dec: "teesra fix" was sent as F4).
            fix_id, corrected = said, f"The buyer asked for {said}, so {said} was proposed, not {fix_id}."
        fix = next((x for x in self.plan if x["fix_id"] == fix_id), None)
        if fix is None:
            return {"ok": False, "error": f"There is no fix {fix_id}; the plan has "
                                          f"{', '.join(x['fix_id'] for x in self.plan)}."}
        if not fix["actionable"]:
            return {"ok": False, "error": f"{fix['title']} is advice only: AdPilot cannot change placements, targeting "
                                          "or creatives; say so and suggest Ads Manager."}
        if fix["status"] == "done":
            return {"ok": False, "error": f"{fix['fix_id']} is already done; nothing was proposed again."}
        if fix["status"] == "partial" and fix["action"] and fix["action"]["action"] in ("SHIFT_BUDGET", "SET_BUDGET"):
            # Proposing it again would change a budget that already moved a second time (the giver cut twice).
            return {"ok": False, "error": f"{fix['fix_id']} was only partly done: some of its budget changes ran and "
                                          "some did not, so proposing it again would change a budget twice. Nothing "
                                          "was proposed. Tell the buyer which part ran (today's changes show it); a "
                                          "new budget change for the rest needs its own request."}
        r = await self._propose_action_of(fix)
        if r.get("ok"):
            fix["status"], fix["proposal_id"] = "proposed", r["proposal_id"]
            await self._hook("on_plan", self._plan_for_ui())
        return {**r, "fix_id": fix["fix_id"], **({"fix_id_note": corrected} if corrected else {})}

    async def _propose_action_of(self, fix: an.Fix) -> dict:
        act = fix["action"]
        assert act is not None
        reason = f"{fix['title']}{_about(fix['impact_inr_per_day'])}."
        if act["action"] == "SHIFT_BUDGET":
            return await self._propose_budget_shift(act["from_ad_set_id"], act["to_ad_set_id"], act["amount_inr"],
                                                    reason)
        return await self._propose_action(act["action"], act["ad_set_ids"], reason, act.get("budget_change_pct", 0.0))

    async def recent_changes(self, day: str = "today") -> dict:
        """Read-only oversight: what was changed on Meta on a day, who approved each change, in what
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
                changes.append({"time_ist": f"{str(r.get('at_ist', ''))[11:16]} IST",
                                "approved_by": r.get("actor") or "unknown",
                                "approved_with": p.get("approval_text", ""), "via": p.get("approval_source", ""),
                                "kind": p.get("kind", "change"),
                                "changes": [f"{i.get('action', '').lower()} {i.get('name', '')}" for i in done]})
            elif ev == "demo_reset":
                changes.append({"time_ist": f"{str(r.get('at_ist', ''))[11:16]} IST",
                                "approved_by": "automatic demo reset",
                                "approved_with": "", "via": "page closed", "kind": "reset",
                                "changes": [f"restore {n}" for n in (r.get("restored") or [])] or ["restore"]})
            elif ev == "approval_deny":
                denied += 1
        return {"ok": True, "day": want.isoformat(), "changes": changes[-20:], "changes_total": len(changes),
                "proposals_declined": denied,
                "note": "Each change ran only after the named person approved it. approved_by is the signed-in user "
                        "(in the voice demo, the operator name). Times are IST. If there are no changes, say so.",
                "next_step": OVERSIGHT_STEP}

    async def _ads_named(self, refs: list[str]) -> dict[str, list[str]]:
        """Which of these names are ads (creatives, e.g. "Video 07" / "WS-VID-07"), with the ad sets that ran them in
        the last 7 days. Read from the ad-level data (cached); any failure just means none."""
        try:
            per = an.resolve_period("last 7 days", self.s.as_of_date())
            rows = await self._ad_rows(per.start, per.end)
        except Exception:  # a nicer error message is optional: never fail the proposal over it
            log.warning("ad lookup failed", exc_info=True)
            return {}
        want = {re.sub(r"[^a-z0-9]", "", str(r).lower()): str(r) for r in refs}
        found: dict[str, set] = {}
        for r in rows:
            cid, name = str(r["creative_id"]), str(r["ad_name"])
            for key in (re.sub(r"[^a-z0-9]", "", name.lower()), re.sub(r"[^a-z0-9]", "", cid.lower())):
                if key in want:
                    found.setdefault(name, set()).add(r["adset_name"])
        return {n: sorted(v) for n, v in found.items()}

    async def _yesterday_numbers(self, ids: list[str]) -> dict[str, DayNumbers]:
        """Each ad set's (name, spend, revenue) yesterday, for the proposal result (the figures the buyer hears) and
        the losing-money warning on a budget increase. Read from the performance data (cached), never from the ad
        platform; any failure just means no figures."""
        try:
            per = an.resolve_period("yesterday", self.s.as_of_date())
            rows = await self.store.fetch_rows(per.start, per.end)
            want = {str(i) for i in ids}
            out: dict[str, DayNumbers] = {}
            for r in rows:
                if (oid := str(r["adset_id"])) in want:
                    name, spend, revenue = out.get(oid, (r["adset_name"], 0.0, 0.0))
                    out[oid] = (name, spend + r["spend"], revenue + r["revenue"])
            return out
        except Exception:  # figures are a nicety: never block the proposal over them
            log.warning("yesterday's numbers for the proposal failed", exc_info=True)
            return {}

    async def execute_approved_action(self, proposal_id: str) -> dict:
        try:
            p = await self.gate.execute(proposal_id)
        except GateError as e:
            return {"ok": False, "error": self._refusal(str(proposal_id), str(e))}
        pub = p.public()
        await self._hook("on_executed", pub, p.first_ack(), p.last_verified())
        fix = next((x for x in self.plan if x["proposal_id"] == p.id), None)
        if fix is not None and p.state in _FIX_STATE:
            fix["status"] = _FIX_STATE[p.state]
            await self._hook("on_plan", self._plan_for_ui())
        elif p.kind == "undo" and p.state == "DONE" and (undone := self._fix_undone_by(p)) is not None:
            undone["status"], undone["proposal_id"] = "open", None  # reversed: it can be proposed again
            await self._hook("on_plan", self._plan_for_ui())
        return {"ok": p.state in ("DONE", "PARTIAL"), "state": p.state,
                "items": [{"name": i.name, "action": i.action, "result": i.result, "detail": i.detail} for i in p.items],
                "approved_by_words": p.approval_text, "approved_via": p.approval_source}

    def _fix_undone_by(self, undo: Proposal) -> an.Fix | None:
        """The done fix this undo reversed: the gate builds an undo from the last completed proposal ("Undo: <its
        reason>", its done items), so a fix matches when its proposal has that reason and those ad sets."""
        undone_ids = {i.object_id for i in undo.items}
        for x in self.plan:
            q = self.gate.proposals.get(x["proposal_id"] or "")
            if (x["status"] in ("done", "partial") and q is not None and undo.reason == f"Undo: {q.reason}"
                    and {i.object_id for i in q.items if i.result == "done"} == undone_ids):
                return x
        return None

    def _refusal(self, proposal_id: str, why: str) -> str:
        """The gate's refusal, plus what to do next in plain words. The QA live run (12 Dec) saw the model call
        execute_approved_action in the same turn as propose_*, then repeat or garble the question; and an English
        "Nothing was changed." spoken to a Hindi buyer."""
        speak = f" Speak to the buyer in {LANG_NAMES[self.buyer_language]}."
        p = self.gate.proposals.get(proposal_id)
        if p is None or p.state != "PENDING" or self.gate.current() is not p or p.lone_yes_heard:
            return why + speak
        ask = confirm_line(p, self.buyer_language, self.s)
        if not p.last_verdict:
            return ("Nothing was changed: no answer from the buyer has been heard for this proposal yet. A change is "
                    "never carried out in the same turn as its proposal. Ask the buyer and wait for their "
                    f'answer, with this question said once: "{ask}" (gate: {why})' + speak)
        return f'{why} Ask the buyer and wait for their answer, with this question said once: "{ask}"' + speak

    async def propose_undo(self) -> dict:
        p = await self.gate.propose_undo()
        pub = p.public()
        await self._hook("on_proposal", pub)
        return {"ok": True, "proposal_id": p.id, "kind": "undo",
                "items": [{"name": i.name, "action": i.action} for i in p.items],
                "confirm_line": confirm_line(p, self.buyer_language, self.s), "confirm_lines": confirm_lines(p, self.s),
                "next_step": ASK_NEXT_STEP}

    # ------------------------------------------------------------------ dispatch + declarations
    async def dispatch(self, name: str, args: dict) -> dict:
        fn = {
            "list_campaigns": self.list_campaigns, "get_performance": self.get_performance,
            "diagnose_roas_change": self.diagnose_roas_change, "get_ad_set_status": self.get_ad_set_status,
            "propose_action": self.propose_action, "execute_approved_action": self.execute_approved_action,
            "propose_undo": self.propose_undo, "recent_changes": self.recent_changes,
            "drill_down": self.drill_down, "get_breakdown": self.get_breakdown,
            "find_creative_fatigue": self.find_creative_fatigue, "find_budget_winners": self.find_budget_winners,
            "morning_brief": self.morning_brief, "fix_plan": self.fix_plan,
            "propose_budget_shift": self.propose_budget_shift, "propose_fix": self.propose_fix,
        }.get(name)
        if fn is None:
            return {"ok": False, "error": f"Unknown tool {name}."}
        try:
            return await fn(**_clean_args(fn, args))
        except GateError as e:
            return {"ok": False, "error": str(e)}
        except DataNotLoadedError:
            return {"ok": False, "error": "Ad-level data is not loaded yet."}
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
            types.FunctionDeclaration(name="list_campaigns", description="List the Meta campaigns with their ad sets (names and ids).",
                                      parameters=S(type=T.OBJECT, properties={})),
            types.FunctionDeclaration(
                name="get_performance",
                description="Read-only. Spend, revenue, ROAS, purchases and CPA for one campaign (with its ad sets and ads) or the whole account (with its campaigns and top ads). Use it for questions about ads / creatives too.",
                parameters=S(type=T.OBJECT, properties={
                    "campaign": S(type=T.STRING, description="Campaign name as the user said it, e.g. 'Wedding Season Sale'. Empty = whole account."),
                    "period": S(type=T.STRING, description=PERIOD_HELP + " Default 'last 7 days'."),
                })),
            types.FunctionDeclaration(
                name="diagnose_roas_change",
                description="Read-only. Explains why a campaign's ROAS changed on a day versus its previous 7 days: which ad sets caused it, the shared creative, money burned, and recommended actions with object ids.",
                parameters=S(type=T.OBJECT, required=["campaign"], properties={
                    "campaign": S(type=T.STRING, description="Campaign name as the user said it."),
                    "day": S(type=T.STRING, description="Day to explain, as the buyer said it; default 'yesterday'. "
                                                        "Hindi 'kal' in a past-tense question means yesterday."),
                })),
            types.FunctionDeclaration(
                name="get_ad_set_status", description="Read-only. Current live status of ad sets.",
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
            *_v2_declarations(),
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
    allowed = set(inspect.signature(fn).parameters)
    return {k: v for k, v in (args or {}).items() if k in allowed}


BASELINE_DAYS = 7
_MODEL_KEYS = ("message", "campaign_name", "platform", "target_day", "day_label", "period_note", "baseline_start",
               "baseline_end", "roas", "baseline_roas", "roas_change_pct", "pattern", "causes", "not_the_cause",
               "shared_creative", "creative_split", "rest_of_account", "recommended_actions", "confidence",
               "explanation")


def _fix_identity(x: an.Fix) -> tuple:
    """What a fix changes, ignoring amounts that move with the live budgets: its kind and the ad sets it acts on."""
    act = x["action"] or {}
    return (x["kind"], act.get("action"), tuple(sorted(act.get("ad_set_ids") or [])), act.get("from_ad_set_id"),
            act.get("to_ad_set_id"))


# Words that name no ad set ("from", "budget", "pause"), and Devanagari spellings of ad set words the name check
# should understand ("पास्ट परचेज़र्स" = Past Purchasers).
_NOT_A_NAME = frozenset({"the", "and", "from", "into", "with", "this", "that", "them", "these", "those", "one", "ones",
                         "set", "sets", "adset", "adsets", "budget", "pause", "move", "shift", "transfer", "daily",
                         "please", "kar", "karo", "mein", "daal", "laga", "wala", "wali", "wale", "campaign"})
_AD_SET_DEVANAGARI = {"पास्ट": "past", "परचेजर्स": "purchasers", "परचेसर्स": "purchasers", "कस्टमर्स": "customers",
                      "कस्टमर": "customers", "एडवांटेज": "advantage", "ऑडियंस": "audience", "वीडियो": "video",
                      "मेन": "men", "विमेन": "women", "वीमेन": "women", "वुमेन": "women", "मेट्रोज": "metros",
                      "मेट्रो": "metros", "लुकअलाइक": "lookalike", "रीटार्गेटिंग": "retargeting"}


def _name_words(text: str) -> list[str]:
    """The words of an ad set name or a buyer message that can name an ad set: 3+ letters, not filler."""
    text = " ".join(_AD_SET_DEVANAGARI.get(w.replace("़", ""), w) for w in re.split(r"[\s,.;:!?।|]+", text))
    words = an._tokens(text)
    return [w for w in words if len(w) >= 3 and w not in _NOT_A_NAME and not w.isdigit()]


_ORDINALS = {"first": 1, "1st": 1, "pehla": 1, "pahla": 1, "pehle": 1, "pehli": 1, "पहला": 1, "पहले": 1, "पहली": 1,
             "second": 2, "2nd": 2, "doosra": 2, "dusra": 2, "doosri": 2, "dusri": 2, "दूसरा": 2, "दूसरी": 2,
             "third": 3, "3rd": 3, "teesra": 3, "tisra": 3, "teesri": 3, "tisri": 3, "तीसरा": 3, "तीसरी": 3,
             "fourth": 4, "4th": 4, "chautha": 4, "chauthi": 4, "चौथा": 4, "चौथी": 4,
             "fifth": 5, "5th": 5, "paanchva": 5, "panchva": 5, "पांचवां": 5, "पाँचवाँ": 5}


_CREATIVE_KINDS = {"VID": "Video", "STA": "Static", "CAR": "Carousel", "UGC": "UGC", "REL": "Reel", "IMG": "Image",
                   "DPA": "Catalog", "COL": "Collection", "CRT": "Creator"}
_CREATIVE_ID_RE = re.compile(r"\b[A-Z]{2,4}-(" + "|".join(_CREATIVE_KINDS) + r")-(\d+)\b")


def creative_display(text: str) -> str:
    """Creative ids in user-facing text said as the plan and brief say them: "DIW-VID-07" -> "Video 07" (deployed
    app, 12 Dec: the approval card read "Three ad sets on creative DIW-VID-07 fell to a ROAS of 0.70")."""
    return _CREATIVE_ID_RE.sub(lambda m: f"{_CREATIVE_KINDS[m.group(1)]} {m.group(2)}", text or "")


def _fix_id(raw: str) -> str:
    """"F3", "3", "fix 3", "third", "teesra", "तीसरा" -> "F3": an ordinal is the fix's number, never the position in a
    list read aloud (voice run, 12 Dec: a brief read F1, F2, F4, and "teesra fix" became F4)."""
    text = str(raw or "").strip()
    if m := re.fullmatch(r"(?i)\s*(?:fix\s*)?f?\s*(\d+)\s*", text):
        return f"F{int(m.group(1))}"
    for word in re.split(r"[\s,.!?।]+", text.lower()):
        if word in _ORDINALS:
            return f"F{_ORDINALS[word]}"
    return text.upper()


# "pehle" is left out of what the buyer says: it is usually "before" ("pehle batao").
_SAID_ORDINALS = {w: n for w, n in _ORDINALS.items() if w not in ("pehle", "पहले")}
_FIX_WORD = r"(?:fix|fixes|wala|wale|waala|waale|wali|waali|one|item|वाला|वाले|वाली|फिक्स)"


def _fix_said(text: str) -> str | None:
    """The fix the buyer named in their own message ("teesra fix", "the third one", "F3", "fix number 3",
    "तीसरा वाला"), or None when they named none or more than one."""
    low = str(text or "").lower()
    found = {int(m) for m in re.findall(r"\b(?:fix|f)\s*(?:no\.?|number|#)?\s*(\d)\b", low)}
    found |= {int(m) for m in re.findall(r"(?:\bnumber|\bno\.|नंबर)\s*(\d)\b", low)}
    words = re.split(r"[\s,.!?।]+", low)
    for i, w in enumerate(words):
        n = _SAID_ORDINALS.get(w)
        if n is None:
            continue
        after = " ".join(words[i + 1:i + 3])
        if re.match(rf"(?:\S+ )?{_FIX_WORD}(?:\s|$)", after) or (i > 0 and words[i - 1] == "the"):
            found.add(n)
    return f"F{found.pop()}" if len(found) == 1 else None


def _is_fix_change(act: an.FixAction, p: Proposal, s: Settings) -> bool:
    """True when proposal `p` makes exactly the change `act` would make from the same live budgets: the same ad sets
    and action, and for budgets the same new amounts (an asked amount capped to the fix's capped amount counts)."""
    got = {it.object_id: (it.action, it.new_daily_budget_minor) for it in p.items}
    before = {it.object_id: it.before_daily_budget_minor for it in p.items}
    kind, limit = act.get("action"), float(s.max_budget_change_pct)
    if kind == "SHIFT_BUDGET":
        src, dst = act.get("from_ad_set_id"), act.get("to_ad_set_id")
        a, b = before.get(src or ""), before.get(dst or "")
        if set(got) != {src, dst} or a is None or b is None:
            return False
        amount = min(math.floor(float(act.get("amount_inr") or 0)) * 100,
                     _shift_cap_minor(a, b, limit, s.min_daily_budget_minor))
        return amount > 0 and got == {src: ("SET_BUDGET", a - amount), dst: ("SET_BUDGET", b + amount)}
    if set(got) != set(act.get("ad_set_ids") or []):
        return False
    if kind == "PAUSE":
        return all(a == "PAUSE" for a, _ in got.values())
    if kind != "SET_BUDGET":
        return False
    pct = max(-limit, min(limit, float(act.get("budget_change_pct") or 0)))
    return all(a == "SET_BUDGET" and before[i] is not None and new == _whole_rupees_toward(before[i], pct)
               for i, (a, new) in got.items())


def _first_sentence_rule(d: dict) -> str:
    """Q6 of the QA live run: the first spoken sentence of a diagnosis must name the cause, never only the context."""
    causes = [a for a in d.get("ad_sets", []) if a.get("is_cause")]
    if not causes:
        return ""
    sc = (d.get("shared_creative") or {}).get("creative_id")
    label = next((c["ad_label"] for c in d.get("creative_split") or [] if c.get("creative_id") == sc), None) or sc
    what = f"the creative {label} and the {len(causes)} ad set{'s' if len(causes) != 1 else ''} running it" if label \
        else f"the {len(causes)} ad set{'s' if len(causes) != 1 else ''} that caused it"
    return f"Your FIRST sentence names {what}, with their spend and ROAS; context comes after."


def _for_model(d: dict) -> dict:
    """The diagnosis without the per-ad-set table (the UI gets that), plus money already worded for speech."""
    out = {k: d[k] for k in _MODEL_KEYS if k in d}
    # Each cause's own spend and ROAS on the day, from rows already read: the figures the model may quote per ad
    # set (QA 12 Dec: without them the analyst invented per-ad-set spends).
    out["cause_ad_sets"] = [{"name": a["name"], "object_id": a["adset_id"], "spend_day": an.format_inr(a["spend"]),
                             "roas_day": a["roas"]} for a in d.get("ad_sets", []) if a.get("is_cause")]
    if out["cause_ad_sets"]:
        out["figures_day"] = d.get("day_label") or d.get("target_day")
    ci = d.get("cause_impact")
    if ci:
        out["cause_impact"] = {**ci, **{f"{k}_spoken": an.format_inr(ci[k], spoken=True)
                                        for k in ("spend", "revenue", "net_loss", "revenue_shortfall", "projected_daily_waste")
                                        if isinstance(ci.get(k), (int, float))}}
    return out


def _by_ad(rows: list[dict], limit: int = 12) -> list[dict]:
    """Ad-level numbers from ad rows, grouped by creative: the same creative runs in several ad sets, and a buyer asks
    about "Video 07", not about each copy of it. Sorted by spend."""
    agg: dict[str, dict] = {}
    for r in rows:
        cid = str(r["creative_id"])
        a = agg.setdefault(cid, {"ad": r["ad_name"], "creative_id": cid, "campaign": r["campaign_name"],
                                 "spend": 0.0, "revenue": 0.0, "purchases": 0, "ad_sets": set()})
        a["spend"] += r["spend"]
        a["revenue"] += r["revenue"]
        a["purchases"] += r["purchases"]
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
        a["spend"] += r["spend"]
        a["revenue"] += r["revenue"]
        a["purchases"] += r["purchases"]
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
        a["spend"] += r["spend"]
        a["revenue"] += r["revenue"]
        a["purchases"] += r["purchases"]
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
    name = "Meta"
    return {
        "auth": f"{name} rejected the access token (it may have expired). Reconnect the {name} account.",
        "permission": f"The {name} account does not allow this change (missing permission).",
        "rate_limit": f"{name} is rate-limiting us right now. Try again in a minute.",
        "not_found": f"{name} could not find that object.",
        "network": f"Could not reach {name}.",
        "server": f"{name} had a temporary error.",
    }.get(e.kind, f"{name} error: {e.message}")


# ---------------------------------------------------------------------- v2 helpers: levels, payloads, wording
_LEVELS_UNDER = {"account": ("campaign", "ad_set", "ad"), "campaign": ("ad_set", "ad"), "ad_set": ("ad",)}
_BELOW = {scope: levels[0] for scope, levels in _LEVELS_UNDER.items()}
_LEVEL_ALIASES = {"adset": "ad_set", "ad set": "ad_set", "adsets": "ad_set", "ad sets": "ad_set", "ads": "ad",
                  "creative": "ad", "creatives": "ad", "campaigns": "campaign"}
_ANALYTICS_LEVEL: dict[str, an.Level] = {"campaign": "campaign", "ad_set": "adset", "ad": "ad"}
_LEVEL_WORDS = {"campaign": "campaign", "ad_set": "ad set", "ad": "ad"}
_DIMENSION_WORDS = {"placement": "placement", "age": "age band", "gender": "gender", "device": "device",
                    "region": "region"}
_FIX_STATE: dict[str, an.FixStatus] = {"DONE": "done", "PARTIAL": "partial", "FAILED": "failed", "DENIED": "declined",
                                       "EXPIRED": "expired"}
_PLAN_UI_KEYS = ("fix_id", "rank", "kind", "title", "campaign_name", "impact_inr_per_day", "actionable", "status",
                 "proposal_id")


def _proposal_result(p: Proposal, s: Settings, lang: Lang, day: dict[str, DayNumbers] | None = None,
                     day_label: str = "yesterday") -> dict:
    """What every propose_* tool returns about the proposal it created, with the yes/no question ready in the buyer's
    language. Each item carries its live status and budget as read when proposed and, for a pause, its spend and ROAS
    on the day (`day`): the figures the buyer may be told, so none is ever made up (ADK QA run, 12 Dec: the operator
    quoted two different spends for the same ad set)."""
    def item(i: ProposalItem) -> dict:
        out = {"name": i.name, "platform": i.platform, "action": i.action, "status_now": i.before_status}
        if i.before_daily_budget_minor is not None:
            out["daily_budget_now"] = an.format_inr(i.before_daily_budget_minor / 100)
        if i.action == "SET_BUDGET":
            out |= {"new_daily_budget": an.format_inr((i.new_daily_budget_minor or 0) / 100),
                    "old_daily_budget": an.format_inr((i.before_daily_budget_minor or 0) / 100)}
        if day and (n := day.get(i.object_id)):
            out |= {"spend_day": an.format_inr(n[1]), "roas_day": round(n[2] / n[1], 2) if n[1] else None}
        return out

    return {"ok": True, "proposal_id": p.id, "expires_in_s": int(s.proposal_ttl_s),
            "items": [item(i) for i in p.items], **({"figures_day": day_label} if day else {}),
            "confirm_line": confirm_line(p, lang, s), "confirm_lines": confirm_lines(p, s)}


_COUNT_WORDS: dict[Lang, list[str]] = {
    "en": ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"],
    "hinglish": ["zero", "ek", "do", "teen", "chaar", "paanch", "chhah", "saat", "aath", "nau", "das"],
    "hi": ["शून्य", "एक", "दो", "तीन", "चार", "पाँच", "छह", "सात", "आठ", "नौ", "दस"],
}
# The yes/no question per kind of change and language. {what}: the ad sets; {it}: "it" / "them".
_ASK: dict[str, dict[Lang, str]] = {
    "PAUSE": {"en": "Shall I pause {what}? Say yes to pause, or no to keep {it} running.",
              "hinglish": "Kya main {what} pause kar doon? Haan ya nahi boliye.",
              "hi": "क्या मैं {what} pause कर दूँ? हाँ या नहीं बोलिए।"},
    "ACTIVATE": {"en": "Shall I turn {what} back on? Say yes or no.",
                 "hinglish": "Kya main {what} wapas chalu kar doon? Haan ya nahi boliye.",
                 "hi": "क्या मैं {what} वापस चालू कर दूँ? हाँ या नहीं बोलिए।"},
    "BUDGET": {"en": "Shall I change the daily budget of {what} from {old} to {new}? Say yes or no.",
               "hinglish": "Kya main {what} ka daily budget {old} se {new} kar doon? Haan ya nahi boliye.",
               "hi": "क्या मैं {what} का daily budget {old} से {new} कर दूँ? हाँ या नहीं बोलिए।"},
    "BUDGETS": {"en": "Shall I change the daily budgets of {what} as shown? Say yes or no.",
                "hinglish": "Kya main {what} ke daily budgets aise badal doon? Haan ya nahi boliye.",
                "hi": "क्या मैं {what} के daily budget ऐसे बदल दूँ? हाँ या नहीं बोलिए।"},
    "SHIFT": {"en": "Shall I move {amount} a day from {giver} to {taker}? Say yes to go ahead, or no.",
              "hinglish": "Kya main roz {amount} {giver} se {taker} mein laga doon? Haan ya nahi boliye.",
              "hi": "क्या मैं रोज़ {amount} {giver} से {taker} में लगा दूँ? हाँ या नहीं बोलिए।"},
    "CHANGE": {"en": "Shall I make these changes to {what}? Say yes or no.",
               "hinglish": "Kya main {what} mein ye badlav kar doon? Haan ya nahi boliye.",
               "hi": "क्या मैं {what} में ये बदलाव कर दूँ? हाँ या नहीं बोलिए।"},
    "UNDO_SHIFT": {"en": "Shall I undo the budget move, putting {giver} back to {giver_new} and {taker} back to "
                         "{taker_new} a day? Say yes or no.",
                   "hinglish": "Kya main budget move wapas kar doon: {giver} ka budget {giver_new} aur {taker} ka "
                               "{taker_new}? Haan ya nahi boliye.",
                   "hi": "क्या मैं budget move वापस कर दूँ: {giver} का budget {giver_new} और {taker} का {taker_new}? "
                         "हाँ या नहीं बोलिए।"},
}


def _ad_sets_said(p: Proposal, lang: Lang) -> str:
    """'the Women 25-44 Metros ad set' / 'these three ad sets', as said in the buyer's language."""
    n = len(p.items)
    if n == 1:
        short = an.short_adset_name(p.items[0].name)
        return {"en": f"the {short} ad set", "hinglish": f"{short} ad set", "hi": f"{short} ad set"}[lang]
    count = _COUNT_WORDS[lang][n] if n < len(_COUNT_WORDS[lang]) else str(n)
    return {"en": f"these {count} ad sets", "hinglish": f"ye {count} ad sets", "hi": f"ये {count} ad sets"}[lang]


_CAPPED: dict[str, dict[Lang, str]] = {
    "STEP": {"en": "I can change a daily budget by at most {limit} at a time, not {asked}. ",
             "hinglish": "Ek baar mein daily budget zyada se zyada {limit} badal sakta hoon, {asked} nahi. ",
             "hi": "एक बार में daily budget ज़्यादा से ज़्यादा {limit} बदल सकता हूँ, {asked} नहीं। "},
    "SHIFT": {"en": "Within the budget limits I can move at most {amount} a day, not {asked}. ",
              "hinglish": "Budget limits ke andar roz zyada se zyada {amount} hi move kar sakta hoon, {asked} nahi. ",
              "hi": "Budget limits के अंदर रोज़ ज़्यादा से ज़्यादा {amount} ही move कर सकता हूँ, {asked} नहीं। "},
}


def confirm_line(p: Proposal, lang: Lang, s: Settings | None = None) -> str:
    """The yes/no question for this proposal in the buyer's language, built from the proposal itself so the model
    can say it word for word (QA live run, 12 Dec: English buyers heard the Hinglish example question). A change the
    limits made smaller says so first (QA rerun, 12 Dec: "raise by 50%" was asked as "₹9,000 to ₹11,700?")."""
    question = _question(p, lang)
    if not p.capped_from or p.kind == "undo":
        return question
    if _is_shift_proposal(p):
        giver = next(i for i in p.items if (i.new_daily_budget_minor or 0) < (i.before_daily_budget_minor or 0))
        amount = an.format_inr(((giver.before_daily_budget_minor or 0) - (giver.new_daily_budget_minor or 0)) / 100)
        return _CAPPED["SHIFT"][lang].format(amount=amount, asked=p.capped_from) + question
    limit = f"{(s.max_budget_change_pct if s else 30.0):.0f}%"
    return _CAPPED["STEP"][lang].format(limit=limit, asked=p.capped_from) + question


def confirm_lines(p: Proposal, s: Settings | None = None) -> dict[str, str]:
    """The question in every language, so a buyer who switches language before answering is asked again in theirs."""
    return {lang: confirm_line(p, lang, s) for lang in ("en", "hinglish", "hi")}


def _is_shift_proposal(p: Proposal) -> bool:
    items = p.items
    if len(items) != 2 or any(i.action != "SET_BUDGET" for i in items):
        return False
    moves = sorted((i.new_daily_budget_minor or 0) > (i.before_daily_budget_minor or 0) for i in items)
    return moves == [False, True] and all(i.new_daily_budget_minor != i.before_daily_budget_minor for i in items)


def _question(p: Proposal, lang: Lang) -> str:
    items = p.items
    money = {i.object_id: (an.format_inr((i.before_daily_budget_minor or 0) / 100),
                           an.format_inr((i.new_daily_budget_minor or 0) / 100)) for i in items}
    if len(items) == 2 and all(i.action == "SET_BUDGET" for i in items):
        down = [i for i in items if (i.new_daily_budget_minor or 0) < (i.before_daily_budget_minor or 0)]
        up = [i for i in items if (i.new_daily_budget_minor or 0) > (i.before_daily_budget_minor or 0)]
        if len(down) == 1 and len(up) == 1:  # a budget move between two ad sets
            giver, taker = down[0], up[0]
            names = {"giver": an.short_adset_name(giver.name), "taker": an.short_adset_name(taker.name)}
            if p.kind == "undo":
                return _ASK["UNDO_SHIFT"][lang].format(**names, giver_new=money[giver.object_id][1],
                                                       taker_new=money[taker.object_id][1])
            amount = an.format_inr(((giver.before_daily_budget_minor or 0) - (giver.new_daily_budget_minor or 0)) / 100)
            return _ASK["SHIFT"][lang].format(**names, amount=amount)
    actions = {i.action for i in items}
    what = _ad_sets_said(p, lang)
    if actions == {"SET_BUDGET"}:
        if len(items) == 1:
            old, new = money[items[0].object_id]
            return _ASK["BUDGET"][lang].format(what=what, old=old, new=new)
        return _ASK["BUDGETS"][lang].format(what=what)
    kind = "ACTIVATE" if actions == {"ACTIVATE"} else "PAUSE" if actions == {"PAUSE"} else "CHANGE"
    return _ASK[kind][lang].format(what=what, it="it" if len(items) == 1 else "them")


def _shift_cap_minor(from_minor: int, to_minor: int, step_pct: float, floor_minor: int) -> int:
    """The most that may move between two budgets, in paise, as whole rupees: at most `step_pct` of either budget,
    and the giver keeps at least the floor. The gate checks both items against the same limits again."""
    cap = min(int(from_minor * step_pct // 100), int(to_minor * step_pct // 100), from_minor - floor_minor)
    return max(0, cap // 100 * 100)


def _label(value: str) -> str:
    return an.value_label(value)


def _spoken(impact: float | None) -> str | None:
    return None if impact is None else f"about {an.format_inr(impact, spoken=True)} a day"


def _about(impact: float | None) -> str:
    return "" if impact is None else f" (about {an.format_inr(impact, spoken=True)} a day, estimate)"


def _line_for_model(x: an.PeriodLine, level: str) -> dict:
    now, before = x["now"], x["before"]
    out = {"name": x["name"], **({"parent": x["parent"]} if x["parent"] else {}),
           "spend_inr": an.format_inr(now["spend"]), "roas": now["roas"], "roas_before": before["roas"],
           "roas_change_pct": x["roas_change_pct"], "spend_change_pct": x["spend_change_pct"],
           "share_of_spend_pct": x["share_of_spend_pct"], "ctr_pct": now["ctr_pct"], "purchases": now["purchases"]}
    if level == "ad":
        out |= {"frequency": x["frequency"], "frequency_before": x["frequency_before"]}
    return out


def _best_and_worst(lines: list[an.PeriodLine]) -> dict:
    """The best and worst ROAS among lines with at least 5% of spend (tiny lines swing wildly), if 2+ qualify."""
    big = [x for x in lines if x["share_of_spend_pct"] >= 5 and x["now"]["roas"] is not None]
    if len(big) < 2:
        return {}

    def pick(x: an.PeriodLine) -> dict:
        return {"name": x["name"], **({"parent": x["parent"]} if x["parent"] else {}), "roas": x["now"]["roas"]}

    return {"best": pick(max(big, key=lambda x: (x["now"]["roas"], x["name"]))),
            "worst": pick(min(big, key=lambda x: (x["now"]["roas"], x["name"])))}


def _drilldown_for_ui(title: str, level: str, per: an.Period, compare_label: str, lines: list[an.PeriodLine]) -> dict:
    return {"title": title, "level": level, "period": per.label, "start": str(per.start), "end": str(per.end),
            "compare_label": compare_label,
            "rows": [{"name": x["name"], "parent": x["parent"], "creative_id": x["creative_id"], "format": x["format"],
                      "spend": x["now"]["spend"], "roas": x["now"]["roas"], "roas_before": x["before"]["roas"],
                      "roas_change_pct": x["roas_change_pct"], "ctr_pct": x["now"]["ctr_pct"],
                      "frequency": x["frequency"], "share_of_spend_pct": x["share_of_spend_pct"]} for x in lines[:12]]}


def _breakdown_message(result: an.BreakdownResult, scope: str) -> str:
    """One code-built sentence about the slices: the leaks, then the strong ones, or plainly that none stands out."""
    dim = _DIMENSION_WORDS[result["dimension"]]
    vals = {v["value"]: v for v in result["values"]}
    if result["concentrated"]:
        top = result["values"][0]
        return (f"{top['label']} takes {top['share_of_spend_pct']:.0f}% of {scope}'s spend, so there is no other "
                f"{dim} to compare it with.")
    parts = [f"{vals[v]['label']} took {vals[v]['share_of_spend_pct']:.0f}% of the spend at ROAS {vals[v]['roas']:.2f} "
             f"vs {vals[v]['rest_roas']:.2f} for the rest: a leak{_about(vals[v]['impact_inr_per_day'])}"
             for v in result["leaks"]]
    parts += [f"{vals[v]['label']} returned ROAS {vals[v]['roas']:.2f}, {vals[v]['roas_vs_rest']:.1f} times the rest, "
              f"on {vals[v]['share_of_spend_pct']:.0f}% of the spend" for v in result["strong"]]
    if not parts:
        return (f"No {dim} stands out in {scope}: none takes 10% of the spend at under 0.6 times the others' ROAS, "
                "and none is 1.4 times better.")
    return f"{scope} by {dim}: " + "; ".join(parts) + "."


def _breakdown_for_ui(scope: str, result: an.BreakdownResult, period: str, note: str) -> dict:
    return {"title": f"{scope} by {_DIMENSION_WORDS[result['dimension']]}", "dimension": result["dimension"],
            "period": period, "start": result["start"], "end": result["end"],
            "values": [{k: v[k] for k in ("value", "label", "spend", "share_of_spend_pct", "roas", "roas_vs_rest",
                                          "flag")} for v in result["values"]],
            "note": note}


def _slice_for_model(v: an.BreakdownLine) -> dict:
    return {"label": v["label"], "spend_inr": an.format_inr(v["spend"]), "share_of_spend_pct": v["share_of_spend_pct"],
            "roas": v["roas"], "roas_vs_rest": v["roas_vs_rest"], "flag": v["flag"],
            **({"impact_spoken": _spoken(v["impact_inr_per_day"])} if v["flag"] == "leak" else {})}


def _brief_for_ui(b: an.Brief) -> dict:
    return {k: b[k] for k in ("day", "account", "issues", "opportunities", "healthy_campaigns")}  # type: ignore[literal-required]


def _fix_for_model(x: an.Fix) -> dict:
    return {"fix_id": x["fix_id"], "title": x["title"], "campaign": x["campaign_name"], "kind": x["kind"],
            "can_do": x["actionable"], "impact_spoken": _spoken(x["impact_inr_per_day"]),
            "impact_formula": x["impact_formula"], "status": x["status"],
            **({"advice": x["advice"]} if x["advice"] else {})}


def _healthy_message(title: str, adset_rows: list[dict], campaign_ids: list[str] | None, end: date) -> str:
    rows = [r for r in adset_rows if campaign_ids is None or r["campaign_id"] in campaign_ids]
    now = an.summarize(rows, end - timedelta(days=6), end)
    before = an.summarize(rows, end - timedelta(days=13), end - timedelta(days=7))
    return (f"{title}: nothing to fix. ROAS {now['roas_label']} over the last 7 days vs {before['roas_label']} the week "
            "before; no leak, no tired creative, no ad set held back by its budget.")


def _v2_declarations() -> list[types.FunctionDeclaration]:
    S, T = types.Schema, types.Type
    campaign = S(type=T.STRING, description="Campaign name as the user said it. Empty = whole account.")
    ad_set = S(type=T.STRING, description="Ad set name (or a unique part of it). Overrides campaign.")
    return [
        types.FunctionDeclaration(
            name="drill_down",
            description="Read-only. Compares a period with the one before it, one level down: the account by campaign, "
                        "a campaign by ad set, an ad set (or level 'ad') by ad, with spend, ROAS, CTR, change and, for "
                        "ads, frequency.",
            parameters=S(type=T.OBJECT, properties={
                "campaign": campaign, "ad_set": ad_set,
                "level": S(type=T.STRING, enum=["campaign", "ad_set", "ad"],
                           description="Default: one level below the scope. 'ad' for which ad / creative."),
                "period": S(type=T.STRING, description=PERIOD_HELP + " Default 'last 7 days'; compared with the same "
                                                                     "number of days before."),
            })),
        types.FunctionDeclaration(
            name="get_breakdown",
            description="Read-only. Splits the account, a campaign or an ad set by placement, age, gender, device or "
                        "region over a period (a single day such as yesterday works too) and flags leaks (>= 10% of spend at <= 60% of the rest's ROAS) and strong slices.",
            parameters=S(type=T.OBJECT, required=["dimension"], properties={
                "dimension": S(type=T.STRING, enum=list(BREAKDOWN_VALUES)), "campaign": campaign, "ad_set": ad_set,
                "period": S(type=T.STRING, description=PERIOD_HELP + " Default 'last 14 days'. 'Kerala ka kal ka "
                                                                     "ROAS' is dimension region, period 'kal'."),
            })),
        types.FunctionDeclaration(
            name="find_creative_fatigue",
            description="Read-only. Ads whose frequency climbed while CTR and ROAS fell over the last 21 days.",
            parameters=S(type=T.OBJECT, properties={"campaign": campaign})),
        types.FunctionDeclaration(
            name="find_budget_winners",
            description="Read-only. Ad sets spending their full daily budget at a ROAS well above the account.",
            parameters=S(type=T.OBJECT, properties={})),
        types.FunctionDeclaration(
            name="morning_brief",
            description="Read-only. What broke overnight and what to know: yesterday vs the 7 days before, plus every "
                        "issue and opportunity, ranked by estimated rupee impact per day.",
            parameters=S(type=T.OBJECT, properties={})),
        types.FunctionDeclaration(
            name="fix_plan",
            description="Read-only. Ranked fixes with estimated ₹/day impact. Each fix is either a change AdPilot can "
                        "make (its own yes) or advice for Ads Manager. Says plainly when nothing needs fixing.",
            parameters=S(type=T.OBJECT, properties={"campaign": campaign})),
        types.FunctionDeclaration(
            name="propose_budget_shift",
            description="Prepare moving daily budget from one ad set to another: ONE proposal with two budget changes. "
                        "Changes NOTHING yet. The amount is capped so both budgets stay within the 30% per step and "
                        "₹500 floor limits (the result says so). Then ask one yes/no question.",
            parameters=S(type=T.OBJECT, required=["from_ad_set", "to_ad_set", "amount_inr"], properties={
                "from_ad_set": S(type=T.STRING, description="Ad set to take budget from (name or id)."),
                "to_ad_set": S(type=T.STRING, description="Ad set to give it to (name or id)."),
                "amount_inr": S(type=T.NUMBER, description="Rupees per day to move, e.g. 2400."),
                "reason": S(type=T.STRING, description="One sentence: why, with the key numbers."),
            })),
        types.FunctionDeclaration(
            name="propose_fix",
            description="Prepare ONE fix from the latest fix_plan or morning_brief by its id, e.g. 'F1'. Changes "
                        "nothing yet; then ask yes/no. Advice-only fixes are refused: they are done in Ads Manager.",
            parameters=S(type=T.OBJECT, required=["fix_id"], properties={"fix_id": S(type=T.STRING)})),
    ]
