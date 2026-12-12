"""In-memory fake ad platform for gate/tool tests (the real Meta client is tested against the mock)."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from functools import lru_cache
from pathlib import Path

from adpilot.data.catalog import Catalog, catalog_from_scenario
from adpilot.data.simulate import Dataset, generate_dataset
from adpilot.data.store import load_sqlite
from adpilot.platforms.base import AdObject, PlatformError


class FakePlatform:
    def __init__(self, platform: str, objects: list[AdObject]):
        self.platform = platform
        self.objects = {o.id: o for o in objects}
        self.calls: list[tuple] = []
        self.fail_next_write: PlatformError | None = None
        self.apply_then_fail: bool = False
        self.ignore_writes: bool = False
        self.fail_reads: PlatformError | None = None

    async def list_ad_sets(self):
        return [replace(o) for o in self.objects.values()]

    async def get_ad_set(self, object_id):
        self.calls.append(("get", object_id))
        if self.fail_reads:
            raise self.fail_reads
        if object_id not in self.objects:
            raise PlatformError(self.platform, "not_found", f"Object {object_id} does not exist", code=100, subcode=33)
        return replace(self.objects[object_id])

    async def _write(self, object_id, **changes):
        self.calls.append(("write", object_id, changes))
        if object_id not in self.objects:
            raise PlatformError(self.platform, "not_found", "nope", code=100, subcode=33)
        err, self.fail_next_write = self.fail_next_write, None
        if err and not self.apply_then_fail:
            raise err
        if not self.ignore_writes:
            o = self.objects[object_id]
            self.objects[object_id] = replace(o, **changes)
        if err:
            raise err

    async def set_status(self, object_id, status):
        await self._write(object_id, status=status, raw_status=status)

    async def set_daily_budget(self, object_id, daily_budget_minor):
        await self._write(object_id, daily_budget_minor=daily_budget_minor)

    async def aclose(self):
        pass


def adset(i: str, name: str, status="ACTIVE", budget=1_600_000, campaign="c1", platform="meta") -> AdObject:
    return AdObject(platform=platform, id=i, name=name, status=status, campaign_id=campaign,
                    daily_budget_minor=budget, raw_status=status, effective_status=status)


async def say(gate, text, started_at=None):
    """A spoken reply heard after AdPilot started asking (its voice played), as in a real call."""
    gate.note_agent_audio()
    return await gate.record_user_utterance(text, source="voice",
                                            started_at=gate.clock() if started_at is None else started_at)


@lru_cache(maxsize=4)
def scenario_dataset(as_of: date) -> Dataset:
    """The product's dataset (ad sets, ads, breakdowns) for the scenario catalog, generated once per as_of."""
    return generate_dataset(catalog_from_scenario(), as_of)


def load_scenario_db(path: str | Path, as_of: date) -> Catalog:
    """Write the scenario dataset to a fresh SQLite file and return the catalog it was made from."""
    data = scenario_dataset(as_of)
    load_sqlite(data.adsets, path, data.ads, data.breakdowns)
    return catalog_from_scenario()


def meta_for(cat: Catalog) -> FakePlatform:
    """A fake Meta account holding every catalog ad set, ACTIVE, with its scenario budget."""
    return FakePlatform("meta", [adset(a["id"], a["name"], budget=a["daily_budget_minor"], campaign=c["id"])
                                 for c in cat["meta"]["campaigns"] for a in c["adsets"]])
