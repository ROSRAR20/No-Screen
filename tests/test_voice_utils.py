"""Unit tests for voice normalizer utilities and voice agent imports."""

from __future__ import annotations

from voice.normalizer import format_paise_for_speech, parse_indian_currency_to_paise


def test_parse_indian_currency_to_paise():
    assert parse_indian_currency_to_paise("thirty-five thousand") == 3_500_000
    assert parse_indian_currency_to_paise("1.2 lakhs") == 12_000_000
    assert parse_indian_currency_to_paise("fourteen hundred fifty") == 145_000
    assert parse_indian_currency_to_paise("14 hundred fifty") == 145_000
    assert parse_indian_currency_to_paise("₹28,500") == 2_850_000
    assert parse_indian_currency_to_paise("2.5k") == 250_000
    assert parse_indian_currency_to_paise("no budget mentioned") is None


def test_format_paise_for_speech():
    assert format_paise_for_speech(1_983_000) == "19,830 rupees"
    assert format_paise_for_speech(1_983_050) == "19,830 rupees and 50 paise"
    assert format_paise_for_speech(100) == "1 rupee"
    assert format_paise_for_speech(101) == "1 rupee and 1 paisa"


def test_voice_agent_imports_cleanly(monkeypatch):
    from livekit.agents import llm

    import voice.agent as agent_mod

    assert hasattr(agent_mod, "TravelBookingAgent")
    assert hasattr(agent_mod, "entrypoint")

    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google-key")
    monkeypatch.setenv("LLM_PROVIDER", "groq")
    adapter = agent_mod._build_llm()
    assert isinstance(adapter, llm.FallbackAdapter)

    a1 = agent_mod.TravelBookingAgent()
    a2 = agent_mod.TravelBookingAgent()
    assert "Current session trip_id prefix: trip-" in a1.instructions
    assert a1.instructions != a2.instructions
