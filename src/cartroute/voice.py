"""Voice input: speech → text with OpenAI transcription, so users can talk to the chat instead of typing.

The transcript goes through exactly the same pipeline as typed text (extraction, validation, confirmation),
so voice adds no new trust path. Audio is sent to OpenAI for transcription and is not stored.
"""

from __future__ import annotations

import hashlib
import io

from cartroute.config import Settings
from cartroute.llm import LLMConfigError, llm_available
from cartroute.observability import traced

# Vocabulary hints improve recognition of store and card names.
PROMPT_HINT = (
    "Grocery shopping assistant. Stores: Costco, Walmart, Target, Safeway, QFC, Fred Meyer, Trader Joe's, "
    "Whole Foods. Cards: Prime Visa, Costco Anywhere Visa, Apple Card, Chase Sapphire, Amex Gold."
)


def audio_fingerprint(data: bytes) -> str:
    """Stable id for a recording, so a rerun of the page never transcribes the same clip twice."""
    return hashlib.sha256(data).hexdigest()[:16]


@traced("voice.transcribe")
def transcribe(audio: bytes, settings: Settings, filename: str = "speech.wav") -> str:
    if not llm_available(settings):
        raise LLMConfigError("voice input needs OPENAI_API_KEY")
    if not audio:
        return ""
    from openai import OpenAI

    from cartroute.llm import gateway_kwargs

    client = OpenAI(api_key=settings.openai_api_key, **gateway_kwargs(settings))
    buf = io.BytesIO(audio)
    buf.name = filename  # the API infers the format from the file name
    result = client.audio.transcriptions.create(model=settings.model_transcribe, file=buf, prompt=PROMPT_HINT)
    charge_transcription(result, settings.model_transcribe)
    return (result.text or "").strip()


def charge_transcription(result: object, model: str) -> float:
    """Add the transcription's cost (audio tokens, or duration) to the current monitored run."""
    from cartroute.gateways.llm_gateway import meter
    from cartroute.monitoring import charge, load_prices

    usage = getattr(result, "usage", None)
    raw = usage.model_dump() if hasattr(usage, "model_dump") else (usage or {})
    usd = meter({"usage": raw}, model, load_prices(), "/v1/audio/transcriptions")["cost_usd"]
    charge("audio_usd", usd)
    return usd
