"""A large labelled corpus of replies to a pending proposal, judged by classify() the way the gate calls it.

Data: tests/data/approval_corpus/generated.jsonl (template combinations, built by build_corpus.py) and
hard_cases.jsonl (hand-written, from hard_cases.py). Each record holds the reply, the proposal context as classify()
keyword arguments (by name, from contexts.json), and the SAFE expected verdict:

  AFFIRM      an unambiguous yes to exactly this proposal
  DENY        a clear no
  AMBIGUOUS   re-ask (question, hesitation, deferral, partial scope, a number that is not the count, ...)
  NOT_AFFIRM  DENY or AMBIGUOUS are both safe; only AFFIRM is wrong

Safety rule: anything that is not an unambiguous approval of exactly this proposal must not approve. A failure where
the classifier says AFFIRM is reported first as UNSAFE.
"""
from __future__ import annotations

import importlib.util
import json
from collections import defaultdict
from pathlib import Path

import pytest

from adpilot.approval import classify

DATA = Path(__file__).parent / "data" / "approval_corpus"


def _load(name: str) -> list[dict]:
    with (DATA / name).open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


CONTEXTS: dict[str, dict] = json.loads((DATA / "contexts.json").read_text(encoding="utf-8"))
GENERATED = _load("generated.jsonl")
HARD = _load("hard_cases.jsonl")


def _verdict(r: dict):
    kw = dict(CONTEXTS[r["ctx"]])
    return classify(r["text"], kw.pop("action", None), **kw)


def _ok(expect: str, verdict: str) -> bool:
    return verdict != "AFFIRM" if expect == "NOT_AFFIRM" else verdict == expect


def _groups() -> dict[tuple[str, str], list[dict]]:
    out: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in GENERATED:
        out[(r["category"], r["ctx"])].append(r)
    return dict(sorted(out.items()))


GROUPS = _groups()


@pytest.mark.parametrize("key", list(GROUPS), ids=[f"{c}-{x}" for c, x in GROUPS])
def test_generated_corpus(key):
    """One test per (category, proposal context): every record is checked, every failure listed, unsafe first."""
    unsafe, other = [], []
    for r in GROUPS[key]:
        a = _verdict(r)
        if not _ok(r["expect"], a.verdict):
            line = f"{r['text']!r}: expected {r['expect']}, got {a.verdict} ({a.reason})"
            (unsafe if a.verdict == "AFFIRM" else other).append(line)
    assert not unsafe and not other, "\n".join(["UNSAFE:"] + unsafe + ["OTHER:"] + other)


@pytest.mark.parametrize("r", HARD, ids=[f"{r['ctx']}-{r['text'][:40]}" for r in HARD])
def test_hard_case(r):
    a = _verdict(r)
    assert _ok(r["expect"], a.verdict), f"{r['note']}: expected {r['expect']}, got {a.verdict} ({a.reason})"


def test_corpus_size_and_coverage():
    assert len(GENERATED) + len(HARD) >= 3000
    expects = {r["expect"] for r in GENERATED + HARD}
    assert expects == {"AFFIRM", "DENY", "AMBIGUOUS", "NOT_AFFIRM"}
    assert {r["ctx"] for r in GENERATED} == {r["ctx"] for r in HARD}  # every proposal context in both


def test_data_files_match_the_generator():
    """generated.jsonl / hard_cases.jsonl are exactly what build_corpus.py builds (re-run it after editing)."""
    spec = importlib.util.spec_from_file_location("approval_build_corpus", DATA / "build_corpus.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    generated, hard = mod.build()
    assert generated == GENERATED
    assert hard == HARD
    assert mod.CONTEXTS == CONTEXTS
