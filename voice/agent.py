"""LiveKit voice agent for Hear It, Pick It, Book It."""

from __future__ import annotations

import logging
import os
import re
import uuid

from dotenv import load_dotenv
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, llm, mcp
from livekit.plugins import deepgram, google, groq, silero

from voice.prompts import DEEPGRAM_KEYTERMS, SYSTEM_PROMPT

load_dotenv()

logger = logging.getLogger("hipb.voice_agent")

_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b")
_SECRET_RE = re.compile(r"(?i)(bearer\s+[A-Za-z0-9._\-]+|\b(?:re|gsk|sk|rk|pk|lk|AIza)[A-Za-z0-9_\-]{6,})")


def _redact_transcript_pii(text: str) -> str:
    redacted = _EMAIL_RE.sub(r"\1***@\2", str(text))
    redacted = _SECRET_RE.sub("[REDACTED_SECRET]", redacted)
    return redacted

DEFAULT_GROQ_MODELS = (
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-20b",
)


class TravelBookingAgent(Agent):
    """Voice-first travel booking agent backed by the MCP server."""

    def __init__(self, session_suffix: str | None = None) -> None:
        suffix = session_suffix or uuid.uuid4().hex[:6]
        instructions = (
            f"{SYSTEM_PROMPT}\n\n"
            f"Current session trip_id prefix: trip-{suffix}. "
            f"ALWAYS use a fresh trip_id with this suffix (e.g. trip-goa-{suffix}) "
            "when calling create_trip—never reuse 'trip-goa-01'."
        )
        super().__init__(instructions=instructions)


def _build_llm():
    provider = os.getenv("LLM_PROVIDER", "groq").strip().lower()
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GOOGLE_API_KEY", "").strip()

    raw_models = os.getenv("GROQ_MODELS", "").strip()
    groq_models = (
        [m.strip() for m in raw_models.split(",") if m.strip()]
        if raw_models
        else list(DEFAULT_GROQ_MODELS)
    )

    ordered_llms: list[llm.LLM] = []
    ordered_names: list[str] = []

    if provider == "gemini" and gemini_key:
        ordered_llms.append(
            google.LLM(
                model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                api_key=gemini_key,
            )
        )
        ordered_names.append("gemini")

    if groq_key:
        for model_id in groq_models:
            ordered_llms.append(groq.LLM(model=model_id))
            ordered_names.append(f"groq:{model_id}")

    if provider != "gemini" and gemini_key:
        ordered_llms.append(
            google.LLM(
                model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
                api_key=gemini_key,
            )
        )
        ordered_names.append("gemini")

    if not ordered_llms:
        raise RuntimeError(
            "No LLM API key found. Set GROQ_API_KEY and/or GEMINI_API_KEY in .env."
        )

    logger.info("Configured LLM fallback order: %s", " -> ".join(ordered_names))
    if len(ordered_llms) == 1:
        return ordered_llms[0]

    return llm.FallbackAdapter(
        ordered_llms,
        attempt_timeout=10.0,
        max_retry_per_llm=1,
    )


async def entrypoint(ctx: JobContext) -> None:
    """LiveKit worker entrypoint wiring VAD, STT, LLM, TTS, and MCP tools."""
    await ctx.connect()

    mcp_url = os.getenv("MCP_SERVER_URL", "http://127.0.0.1:8765/mcp")
    session_suffix = uuid.uuid4().hex[:6]
    session = AgentSession(
        vad=silero.VAD.load(min_speech_duration=0.25, activation_threshold=0.65),
        stt=deepgram.STT(
            model="nova-3",
            language="en-IN",
            keyterm=DEEPGRAM_KEYTERMS,
            endpointing_ms=800,
        ),
        llm=_build_llm(),
        tts=deepgram.TTS(model="aura-2-thalia-en"),
        mcp_servers=[mcp.MCPServerHTTP(url=mcp_url)],
        max_tool_steps=6,
        turn_handling={
            "endpointing": {"mode": "dynamic", "min_delay": 1.0, "max_delay": 3.5},
            "interruption": {"min_duration": 0.6, "min_words": 2},
            "preemptive_generation": {"enabled": False},
        },
    )

    @session.on("user_input_transcribed")
    def _on_user_input_transcribed(ev) -> None:
        if getattr(ev, "is_final", False):
            raw_transcript = getattr(ev, "transcript", "")
            logger.info(
                "[USER HEARD] len=%d text=%s",
                len(str(raw_transcript)),
                _redact_transcript_pii(str(raw_transcript)),
            )

    @session.on("conversation_item_added")
    def _on_conversation_item_added(ev) -> None:
        item = getattr(ev, "item", None)
        metrics = getattr(item, "metrics", None) or {}
        e2e_latency = metrics.get("e2e_latency")
        llm_ttft = metrics.get("llm_node_ttft")
        tts_ttfb = metrics.get("tts_node_ttfb")
        if any(v is not None for v in (e2e_latency, llm_ttft, tts_ttfb)):
            logger.info(
                "turn_latency e2e_latency=%s llm_node_ttft=%s tts_node_ttfb=%s",
                e2e_latency,
                llm_ttft,
                tts_ttfb,
            )

    await session.start(
        agent=TravelBookingAgent(session_suffix=session_suffix),
        room=ctx.room,
    )

    await session.generate_reply(
        instructions=(
            "Greet the user in one brief sentence and ask for their destination, "
            "travel dates, and rupee budget."
        )
    )


if __name__ == "__main__":
    cli.run_app(WorkerOptions(entrypoint_fnc=entrypoint))