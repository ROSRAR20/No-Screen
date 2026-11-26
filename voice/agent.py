"""LiveKit voice agent for Hear It, Pick It, Book It."""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv
from livekit.agents import Agent, AgentSession, JobContext, WorkerOptions, cli, llm, mcp
from livekit.plugins import deepgram, google, groq, silero

from voice.prompts import DEEPGRAM_KEYTERMS, SYSTEM_PROMPT

load_dotenv()

logger = logging.getLogger("hipb.voice_agent")


class TravelBookingAgent(Agent):
    """Voice-first travel booking agent backed by the MCP server."""

    def __init__(self) -> None:
        super().__init__(instructions=SYSTEM_PROMPT)


def _build_llm():
    provider = os.getenv("LLM_PROVIDER", "groq").strip().lower()
    has_groq = bool(os.getenv("GROQ_API_KEY", "").strip())
    has_google = bool(os.getenv("GOOGLE_API_KEY", "").strip())

    if has_groq and has_google:
        groq_llm = groq.LLM(model=os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"))
        gemini_llm = google.LLM(model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"))
        ordered = [gemini_llm, groq_llm] if provider == "gemini" else [groq_llm, gemini_llm]
        return llm.FallbackAdapter(ordered)

    if provider == "gemini" or (has_google and not has_groq):
        return google.LLM(model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    return groq.LLM(model=os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"))


async def entrypoint(ctx: JobContext) -> None:
    """LiveKit worker entrypoint wiring VAD, STT, LLM, TTS, and MCP tools."""
    await ctx.connect()

    mcp_url = os.getenv("MCP_SERVER_URL", "http://127.0.0.1:8000/mcp")
    session = AgentSession(
        vad=silero.VAD.load(),
        stt=deepgram.STT(
            model="nova-3",
            language="en-IN",
            keyterm=DEEPGRAM_KEYTERMS,
        ),
        llm=_build_llm(),
        tts=deepgram.TTS(model="aura-2-thalia-en"),
        mcp_servers=[mcp.MCPServerHTTP(url=mcp_url)],
        preemptive_generation=False,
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
        agent=TravelBookingAgent(),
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
