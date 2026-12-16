"""Shared, local-only outbound voice synthesis and preference handling."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import shutil
import time
import asyncio
import logging
import re

logger = logging.getLogger(__name__)

_FRENCH_WORDS = frozenset(
    {
        "bonjour",
        "salut",
        "merci",
        "oui",
        "non",
        "voilà",
        "alors",
        "donc",
        "bien",
        "sûr",
        "mon",
        "ami",
        "amie",
        "cœur",
        "chérie",
        "compris",
        "d’accord",
        "avec",
        "pour",
        "très",
        "bonne",
        "bon",
        "soir",
        "matin",
        "je",
        "tu",
        "vous",
        "nous",
        "est",
        "suis",
        "comment",
        "encore",
    }
)
_VOICE_REQUEST = re.compile(
    r"\b(?:reply|respond|answer|send|say|read)(?:\s+me)?(?:\s+(?:that|this|it|the answer))?\s+"
    r"(?:as|in|with|using|by)?\s*(?:a\s+)?(?:voice|audio)(?:\s+message|\s+reply|\s+note)?\b|"
    r"\b(?:voice|audio)\s+(?:message|reply|response|note)\b",
    re.I,
)


def detect_language_spans(text: str, accent: str = "subtle") -> list[tuple[str, str]]:
    """Split prose into English/French spans without sending text off-device."""
    if accent == "strong":
        return [("fr", text)]
    if accent == "neutral":
        return [("en", text)]
    pieces = re.findall(r"[^.!?\n]+(?:[.!?]+|\n|$)", text)
    spans: list[tuple[str, str]] = []
    for piece in pieces:
        if not piece.strip():
            continue
        words = re.findall(r"[a-zà-ÿ’']+", piece.casefold())
        french_hits = sum(word in _FRENCH_WORDS for word in words)
        accented = bool(re.search(r"[àâçéèêëîïôûùüÿœæ]", piece, re.I))
        language = "fr" if accented or french_hits >= max(1, len(words) // 3) else "en"
        if spans and spans[-1][0] == language:
            spans[-1] = (language, spans[-1][1] + piece)
        else:
            spans.append((language, piece))
    return spans or [("en", text)]


def _profile_config(preferences: dict, history: list[dict] | None = None) -> dict:
    profile = preferences.get("voice_profile", "soft")
    presets = {
        "clear": {"speed": "normal", "warmth": "neutral", "expressiveness": "calm"},
        "soft": {"speed": "normal", "warmth": "warm", "expressiveness": "calm"},
        "expressive": {
            "speed": "normal",
            "warmth": "gentle",
            "expressiveness": "expressive",
        },
        "french": {
            "speed": "slow",
            "warmth": "warm",
            "expressiveness": "balanced",
            "accent": "strong",
        },
    }
    configured = dict(presets.get(profile, presets["soft"]))
    explicit = {str(item.get("setting")) for item in (history or [])}
    for setting, key in (
        ("voice_speed", "speed"),
        ("voice_warmth", "warmth"),
        ("voice_expressiveness", "expressiveness"),
        ("voice_accent", "accent"),
    ):
        if setting in explicit:
            configured[key] = preferences.get(setting, configured.get(key))
    configured.update(
        {
            "accent": configured.get("accent", "subtle"),
            "profile": profile,
            "custom_voice_consent": preferences.get("custom_voice_consent", False),
            "custom_voice_reference": preferences.get("custom_voice_reference", ""),
        }
    )
    return configured


def _delivery_mode(text: str) -> str:
    if re.search(r"\b(?:urgent|emergency|danger|warning|failed)\b", text, re.I):
        return "urgent"
    if len(text) > 320 or "\n" in text:
        return "professional"
    return "casual"


async def _encode_trained_wav(source: str, destination: str) -> bool:
    """Move WAV directly or encode Telegram-compatible Opus locally."""
    if destination.endswith(".wav"):
        shutil.move(source, destination)
        return True
    from services.media_transport import encode_opus
    from utils.voice import get_ffmpeg_executable

    ffmpeg = get_ffmpeg_executable()
    if not ffmpeg:
        return False
    return await encode_opus(source, destination, ffmpeg)


def voice_replies_enabled(internal_id: str, channel: str | None = None) -> bool:
    from memory.adaptation import get_preferences

    preferences = get_preferences(str(internal_id))
    if channel in set(preferences.get("voice_quiet_channels", [])):
        return False
    return bool(
        preferences.get("voice_reply_channels", {}).get(
            channel, preferences.get("voice_reply", False)
        )
    )


def voice_input_reply_allowed(internal_id: str, channel: str) -> bool:
    """Audio input must not override an explicitly saved text-only channel."""
    from memory.adaptation import get_preferences

    preferences = get_preferences(internal_id)
    return (
        channel not in preferences.get("voice_quiet_channels", [])
        and preferences.get("voice_reply_channels", {}).get(channel) is not False
    )


def voice_reply_requested(text: str) -> bool:
    """Recognize an explicit one-shot request without changing saved preferences."""
    from memory.adaptation import text_reply_requested

    text = str(text or "")
    if text_reply_requested(text):
        return False
    if re.search(
        r"\b(?:do not|don’t|don't|never)\s+(?:send|reply|respond|answer|use|read|say)\b[^.!?]{0,60}\b(?:voice|audio)\b|\b(?:text only|no (?:voice|audio)(?: messages?| notes?| replies)?)\b",
        text,
        re.I,
    ):
        return False
    return bool(_VOICE_REQUEST.search(text))


def trained_voice_id(persona: dict | None) -> str:
    """Resolve a stable model assignment from the active personality."""
    persona = persona or {}
    voice = persona.get("voice") if isinstance(persona.get("voice"), dict) else {}
    value = str(voice.get("trained_id") or persona.get("name") or "curie")
    selected = re.sub(r"[^a-z0-9_-]+", "-", value.casefold()).strip("-")
    return selected or "curie"


def voice_health() -> dict:
    """Report local voice readiness without loading or downloading a model."""
    from services.trained_voice.runtime import (
        trained_voice_health,
        trained_voice_required,
    )
    from utils.voice import get_ffmpeg_executable, get_piper_executable

    trained = trained_voice_health()
    required = trained_voice_required()
    piper_model = os.getenv("PIPER_MODEL_PATH", "").strip()
    english_model = os.getenv("PIPER_ENGLISH_MODEL_PATH", "").strip()
    piper_ready = bool(
        get_piper_executable() and piper_model and Path(piper_model).is_file()
    )
    espeak_ready = bool(shutil.which("espeak-ng") or shutil.which("espeak"))
    allow_espeak = os.getenv("LOCAL_TTS_ALLOW_ESPEAK", "true").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    legacy_ready = piper_ready or (allow_espeak and espeak_ready)
    return {
        "ready": trained["ready"] or (not required and legacy_ready),
        "backend": (
            trained["backend"]
            if trained["ready"]
            else (
                "piper"
                if not required and piper_ready
                else (
                    "espeak" if not required and allow_espeak and espeak_ready else None
                )
            )
        ),
        "trained_voice": trained,
        "trained_voice_required": required,
        "piper_ready": piper_ready,
        "bilingual_ready": bool(
            piper_ready and english_model and Path(english_model).is_file()
        ),
        "offline_fallback_ready": allow_espeak and espeak_ready,
        "espeak_installed": espeak_ready,
        "quality_fallback_policy": (
            "text"
            if required
            else "espeak" if allow_espeak and espeak_ready else "text"
        ),
        "opus_encoder_ready": bool(get_ffmpeg_executable()),
    }


async def synthesize_reply(
    text: str, persona: dict, internal_id: str | None = None, *, voice_cues=None
) -> str | None:
    """Generate one local audio file; caller owns and must delete the result."""
    from utils.voice import (
        get_ffmpeg_executable,
        get_voice_config_from_persona,
        text_to_speech,
    )

    suffix = ".ogg" if get_ffmpeg_executable() else ".wav"
    fd, path = tempfile.mkstemp(prefix="curie_reply_", suffix=suffix)
    os.close(fd)
    started = time.perf_counter()
    try:
        config = get_voice_config_from_persona(persona)
        config.setdefault("accent", "french")
        preferences = {}
        if internal_id:
            from memory.adaptation import get_adaptation_state

            state = get_adaptation_state(str(internal_id))
            preferences = state["preferences"] if state["enabled"] else {}
            config.update(_profile_config(preferences, state.get("history", [])))
        from services.trained_voice.runtime import (
            TrainedVoiceError,
            synthesize_trained_voice,
            trained_voice_health,
            trained_voice_required,
        )
        from services.trained_voice.voice_persona import delivery_settings

        voice_id = trained_voice_id(persona)
        trained = (
            trained_voice_health()
            if voice_id in {"curie", "default"}
            else trained_voice_health(voice_id=voice_id)
        )
        if trained["ready"]:
            trained_fd, trained_wav = tempfile.mkstemp(
                prefix="curie_trained_voice_", suffix=".wav"
            )
            os.close(trained_fd)
            try:
                from services.trained_voice.affect import expressive_delivery

                delivery = expressive_delivery(
                    delivery_settings(persona, _delivery_mode(text)), text, voice_cues
                )
                speed = str(config.get("speed") or "normal")
                delivery["rate"] = round(
                    float(delivery.get("rate") or 1.0)
                    * {"slow": 0.94, "normal": 1.0, "fast": 1.06}.get(speed, 1.0),
                    4,
                )
                try:
                    if voice_id in {"curie", "default"}:
                        await synthesize_trained_voice(text, trained_wav, delivery)
                    else:
                        await synthesize_trained_voice(
                            text, trained_wav, delivery, voice_id=voice_id
                        )
                except TrainedVoiceError:
                    Path(path).unlink(missing_ok=True)
                    return None
                if not await _encode_trained_wav(trained_wav, path):
                    Path(path).unlink(missing_ok=True)
                    return None
                from agent.observability import latency_metrics

                latency_metrics.observe(
                    {
                        "voice_synthesize": round(
                            (time.perf_counter() - started) * 1000, 2
                        )
                    }
                )
                return path
            finally:
                Path(trained_wav).unlink(missing_ok=True)
        if trained_voice_required():
            Path(path).unlink(missing_ok=True)
            return None
        produced = False
        try:
            if config.get("profile") == "custom":
                from services.custom_voice import synthesize_custom_voice

                custom_fd, custom_wav = tempfile.mkstemp(
                    prefix="curie_custom_voice_", suffix=".wav"
                )
                os.close(custom_fd)
                try:
                    if await synthesize_custom_voice(text, custom_wav, config):
                        if not await _encode_trained_wav(custom_wav, path):
                            return None
                        produced = True
                        return path
                finally:
                    Path(custom_wav).unlink(missing_ok=True)
            english_model = os.getenv("PIPER_ENGLISH_MODEL_PATH", "").strip()
            french_model = (
                os.getenv("PIPER_FRENCH_MODEL_PATH", "").strip()
                or os.getenv("PIPER_MODEL_PATH", "").strip()
            )
            spans = detect_language_spans(text, str(config.get("accent", "subtle")))
            if (
                english_model
                and french_model
                and all(Path(item).is_file() for item in (english_model, french_model))
            ):
                wav_paths = []
                try:
                    for language, span in spans:
                        chunk_fd, chunk_path = tempfile.mkstemp(
                            prefix="curie_voice_span_", suffix=".wav"
                        )
                        os.close(chunk_fd)
                        wav_paths.append(chunk_path)
                        span_config = {
                            **config,
                            "model_path": (
                                french_model if language == "fr" else english_model
                            ),
                        }
                        if not await text_to_speech(span, chunk_path, span_config):
                            return None
                    if len(wav_paths) == 1:
                        if not await _encode_trained_wav(wav_paths[0], path):
                            return None
                        if path.endswith(".wav"):
                            wav_paths.clear()
                    else:
                        from services.media_transport import concatenate_pcm_wav

                        combined_fd, combined_wav = tempfile.mkstemp(
                            prefix="curie_voice_combined_", suffix=".wav"
                        )
                        os.close(combined_fd)
                        Path(combined_wav).unlink(missing_ok=True)
                        try:
                            await asyncio.to_thread(
                                concatenate_pcm_wav, wav_paths, combined_wav
                            )
                            if not await _encode_trained_wav(combined_wav, path):
                                return None
                        finally:
                            Path(combined_wav).unlink(missing_ok=True)
                finally:
                    for wav_path in wav_paths:
                        Path(wav_path).unlink(missing_ok=True)
                generated = Path(path).is_file() and Path(path).stat().st_size > 0
            else:
                generated = await text_to_speech(text, path, config)
            if generated:
                from agent.observability import latency_metrics

                latency_metrics.observe(
                    {
                        "voice_synthesize": round(
                            (time.perf_counter() - started) * 1000, 2
                        )
                    }
                )
                produced = True
                return path
        finally:
            if not produced:
                Path(path).unlink(missing_ok=True)
    except Exception as exc:
        logger.debug("Voice synthesis failed: %s", exc)
    Path(path).unlink(missing_ok=True)
    return None
