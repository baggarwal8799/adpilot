from types import SimpleNamespace as NS

from adpilot.metrics import Cycle, TokenUsage, usage_from_metadata


def test_usage_from_live_metadata_shape():
    um = NS(prompt_token_count=776, response_token_count=283, thoughts_token_count=70,
            prompt_tokens_details=[NS(modality="TEXT", token_count=334), NS(modality="AUDIO", token_count=392)],
            response_tokens_details=[NS(modality="AUDIO", token_count=283)])
    u = usage_from_metadata(um)
    # 50 prompt tokens were not attributed to a modality → counted as text input
    assert (u.in_text, u.in_audio, u.out_audio, u.out_text) == (334 + 50, 392, 283, 70)


def test_usage_none_and_totals_only():
    assert usage_from_metadata(None).total() == 0
    u = usage_from_metadata(NS(prompt_token_count=100, response_token_count=40))
    assert u.in_text == 100 and u.out_audio == 40


def test_cost_and_report():
    c = Cycle(id="c", model="gemini-3.8-live", started_wall_ist="x")
    c.usage.add(TokenUsage(in_text=1_000_000))
    c.usage.add(TokenUsage(out_audio=1_000_000))
    for i, st in enumerate(["question_end", "first_answer_audio", "proposal_created", "approval_heard", "platform_ack", "verified"]):
        c.mark(st, at=10.0 + [0, 1.2, 3.0, 20.0, 21.0, 21.5][i])
    r = c.report(usd_inr=84.0)
    assert r["cost"]["gemini_usd"] == 0.75 + 12.0
    assert r["latency_s"]["question_to_first_spoken_answer"] == 1.2
    assert r["latency_s"]["approval_to_platform_ack"] == 1.0
    assert r["latency_s"]["agent_time_question_to_action"] == 4.5  # 3.0 + 1.5, human think time excluded
    assert r["latency_s"]["wall_clock_including_human"] == 21.5
    # Cloud Run bills the open WebSocket for the whole cycle, thinking time included: 21.5 s, not 4.5 s.
    from adpilot.metrics import CLOUD_RUN_USD_PER_SECOND
    assert r["cost"]["cloud_run_billed_s"] == 21.5
    assert r["cost"]["cloud_run_usd"] == round(21.5 * CLOUD_RUN_USD_PER_SECOND, 6)
    assert "thinking time" in r["cost"]["cloud_run_basis"]


def test_mark_first_wins_and_bad_stage():
    c = Cycle(id="c", model="m", started_wall_ist="x")
    c.mark("question_end", at=1.0)
    c.mark("question_end", at=2.0)
    assert c.marks["question_end"] == 1.0
    import pytest
    with pytest.raises(ValueError):
        c.mark("nope")


def test_missing_stages_give_none():
    c = Cycle(id="c", model="m", started_wall_ist="x")
    c.mark("question_end", at=5.0)
    r = c.report(84.0)
    assert r["latency_s"]["approval_to_platform_ack"] is None
    assert r["cost"]["cloud_run_billed_s"] == 0.0
    c.mark("approval_heard", at=17.0)  # e.g. a denied proposal: billed up to the latest mark
    assert c.report(84.0)["cost"]["cloud_run_billed_s"] == 12.0
    assert Cycle(id="e", model="m", started_wall_ist="x").report(84.0)["cost"]["cloud_run_usd"] == 0


def test_dotenv_parsing(tmp_path, monkeypatch):
    import os

    from adpilot import config

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    for k in ("T_A", "T_B", "T_C", "T_D", "T_E"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("T_E", "shell wins")
    f = tmp_path / ".env"
    f.write_text('T_A="Media buyer"\nT_B=          # just a note\nT_C=v # c\nT_D=a#b\nT_E=file\n# T_F=x\n')
    config.load_dotenv(f)
    assert [os.environ[k] for k in ("T_A", "T_B", "T_C", "T_D", "T_E")] == ["Media buyer", "", "v", "a#b", "shell wins"]


def test_gemini_38_live_prices_match_checked_list_price():
    # Vertex AI "Gemini 3.8 Live API" (non-global) and Gemini API paid tier, both checked 4 Dec 2026.
    from adpilot.metrics import prices_for
    assert prices_for("gemini-3.8-live") == {"in_text": 0.75, "in_audio": 3.00, "in_image": 1.00,
                                             "out_text": 4.50, "out_audio": 12.00}
    # Measured happy_en cycle (var/voice_e2e_report.json): 13,056 text in, 1,437 audio in, 531 text out, 533 audio out.
    u = TokenUsage(in_text=13_056, in_audio=1_437, out_text=531, out_audio=533)
    import pytest
    assert u.cost_usd("gemini-3.8-live") == pytest.approx(0.0228885)


def test_pricing_source_follows_backend(monkeypatch):
    from adpilot.metrics import PRICING_SOURCE_GEMINI_API, PRICING_SOURCE_VERTEX
    c = Cycle(id="c", model="gemini-3.8-live", started_wall_ist="x")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "TRUE")
    cost = c.report(84.0)["cost"]
    assert cost["pricing_source"] == PRICING_SOURCE_VERTEX
    assert cost["pricing_source"].startswith("https://cloud.google.com/")  # the UI only links https:// URLs
    assert cost["pricing_checked"] == "4 Dec 2026"
    for off in ("FALSE", ""):
        monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", off)
        assert c.report(84.0)["cost"]["pricing_source"] == PRICING_SOURCE_GEMINI_API
    monkeypatch.delenv("GOOGLE_GENAI_USE_VERTEXAI")
    assert c.report(84.0)["cost"]["pricing_source"] == PRICING_SOURCE_GEMINI_API
    assert {"gemini_usd", "cloud_run_usd", "total_usd", "total_inr", "pricing_source",
            "pricing_checked", "usd_inr"} <= set(cost)
