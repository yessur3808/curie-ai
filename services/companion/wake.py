"""Offline speaker verification with a short-lived spoken replay challenge."""

import asyncio
import hashlib
from functools import lru_cache
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
import time
import wave

from fastapi import HTTPException
from utils.instance_paths import assistant_state_dir

from . import enabled, owner

REQUIRED = 3
WORDS = "apple silver window garden river yellow basket morning winter forest lemon purple cloud ocean paper tiger mountain summer candle planet".split()


def _words(text):
    return re.findall(r"[a-z]+", text.lower())


def _phrase():
    return os.getenv("CURIE_WAKE_PHRASE", "").strip() or "Curie"


def _path():
    directory = assistant_state_dir() / "voiceprints"
    name = hashlib.sha256(owner().encode()).hexdigest()
    return directory / f"{name}.json"


def _private(path, kind):
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise HTTPException(503, "Unsafe voiceprint storage")


def _load():
    path = _path()
    try:
        _private(path.parent, stat.S_ISDIR)
        _private(path, stat.S_ISREG)
        return json.loads(path.read_text())
    except FileNotFoundError:
        return []


def _save(samples):
    path = _path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(path.parent, stat.S_ISDIR)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        try:
            json.dump(samples, f, allow_nan=False)
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def _pcm(data):
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            size = wav.getnframes()
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (
                1,
                2,
                16000,
            ) or not 16000 <= size <= 128000:
                raise ValueError
            pcm = wav.readframes(size)
            if len(pcm) != size * 2:
                raise ValueError
            return pcm
    except (EOFError, ValueError, wave.Error) as exc:
        raise HTTPException(
            422, "Expected 1–8 seconds of 16 kHz mono PCM16 WAV"
        ) from exc


@lru_cache(maxsize=1)
def _extractor(path):
    import sherpa_onnx

    config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=path, num_threads=1, provider="cpu"
    )
    if not config.validate():
        raise RuntimeError("Invalid speaker model")
    return sherpa_onnx.SpeakerEmbeddingExtractor(config)


def _embedding(pcm):
    import numpy as np

    path = Path(os.getenv("CURIE_SPEAKER_MODEL", ""))
    if not path.is_file():
        raise RuntimeError("Local speaker model missing")
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    if samples.std() < 0.003:
        raise HTTPException(422, "Insufficient voice signal")
    extractor = _extractor(str(path))
    stream = extractor.create_stream()
    stream.accept_waveform(sample_rate=16000, waveform=samples)
    stream.input_finished()
    if not extractor.is_ready(stream):
        raise HTTPException(422, "Insufficient speech")
    vector = extractor.compute(stream)
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm <= 0:
        raise ValueError("Invalid embedding")
    return [float(v / norm) for v in vector]


async def _recognize(pcm):
    # Use only the local_files_only worker. Re-encode PCM before decoding so
    # container metadata, attachments and any trailing bytes are discarded.
    from services.speech_runtime import _environment
    from services.trained_voice.paths import VoicePaths
    from services.trained_voice.warm_worker import recognition_worker

    root = Path(os.getenv("CURIE_ROOT") or Path(__file__).resolve().parents[2])
    worker = recognition_worker(
        root, VoicePaths.from_root(root).transcription_python, _environment()
    )
    with tempfile.NamedTemporaryFile(suffix=".wav") as f:
        with wave.open(f, "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(pcm)
        f.flush()
        return _words((await worker.transcribe(f.name, "en", timeout=15))["text"])


def _match(samples, vector):
    threshold = float(os.getenv("CURIE_SPEAKER_THRESHOLD", "0.65"))
    if not 0.5 <= threshold < 1:
        raise RuntimeError("Invalid threshold")
    return all(
        len(sample["vector"]) == len(vector)
        and sum(a * b for a, b in zip(sample["vector"], vector)) >= threshold
        for sample in samples
    )


class Wake:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.challenge = None

    def status(self):
        count = len(_load())
        return {
            "enabled": enabled("CURIE_WAKE_ENABLED"),
            "phrase": _phrase(),
            "enrolled": count == REQUIRED,
            "samples": count,
            "required": REQUIRED,
            "push_to_talk": True,
        }

    async def clear(self):
        async with self.lock:
            self.challenge = None
            if _path().parent.exists():
                _private(_path().parent, stat.S_ISDIR)
                _path().unlink(missing_ok=True)
            return self.status()

    async def evaluate(self, mode, data, source, playback_active):
        if not enabled("CURIE_WAKE_ENABLED"):
            raise HTTPException(403, "Wake disabled")
        if self.lock.locked():
            raise HTTPException(429, "Voice verification busy")
        async with self.lock:
            challenge, self.challenge = self.challenge, None
            if source != "microphone" or playback_active:
                raise HTTPException(403, "Live microphone required without playback")
            samples = _load()
            if mode == "enroll" and len(samples) >= REQUIRED:
                raise HTTPException(409, "Clear enrollment before replacing it")
            if mode != "enroll" and len(samples) != REQUIRED:
                raise HTTPException(409, "Enrollment required")
            rejected = {"accepted": False}
            if mode == "verify" and (not challenge or time.monotonic() >= challenge[1]):
                return rejected
            pcm = _pcm(data)
            vector = await asyncio.to_thread(_embedding, pcm)
            if not _match(samples, vector):
                if mode == "enroll":
                    raise HTTPException(422, "Inconsistent enrollment")
                return rejected
            words = await _recognize(pcm)
            if mode == "enroll":
                digest = hashlib.sha256(" ".join(words).encode()).hexdigest()
                if len(words) < 3 or any(s["phrase_hash"] == digest for s in samples):
                    raise HTTPException(
                        422, "Use a different phrase of at least three words"
                    )
                _save(samples + [{"vector": vector, "phrase_hash": digest}])
                return self.status()
            if mode == "verify":
                return {
                    "accepted": words == challenge[0]
                    and time.monotonic() < challenge[1]
                }
            phrase = _words(_phrase())
            if not phrase or words[: len(phrase)] != phrase:
                return rejected
            prompt = secrets.SystemRandom().sample(WORDS, 5)
            self.challenge = (prompt, time.monotonic() + 30)
            return {"accepted": False, "challenge": " ".join(prompt)}
