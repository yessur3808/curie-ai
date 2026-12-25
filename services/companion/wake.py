"""Offline speaker verification with risk-tiered challenge and anti-replay."""

import asyncio
from collections import deque
import hashlib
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
from . import speaker as speaker_backend

REQUIRED = 3
# Concrete, ASR-distinct words avoiding common faster-whisper base homophones.
WORDS = (
    "apple silver window garden river yellow basket morning winter forest "
    "lemon purple ocean paper tiger mountain summer marble copper anchor "
    "velvet cedar quartz harbor lantern".split()
)
_GREETING_PREFIXES = frozenset({"hey", "ok", "okay", "hi", "yo"})
_MAX_ACTIVE_CHALLENGES = 4
_REPLAY_TTL_SECONDS = 600.0
_REPLAY_CACHE_MAX = 32


def _words(text):
    return re.findall(r"[a-z]+", text.lower())


def _phrase():
    return os.getenv("CURIE_WAKE_PHRASE", "").strip() or "Curie"


def _aliases():
    raw = os.getenv("CURIE_WAKE_ALIASES", "").strip()
    if not raw:
        return []
    aliases = []
    for item in raw.split(","):
        tokens = _words(item)
        if tokens and tokens not in aliases:
            aliases.append(tokens)
    return aliases


def _challenge_mode():
    mode = os.getenv("CURIE_WAKE_CHALLENGE", "short").strip().lower()
    if mode not in {"off", "short", "strict"}:
        raise RuntimeError("Invalid wake challenge mode")
    return mode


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


def _load_cohort(dim: int) -> list[list[float]]:
    raw = os.getenv("CURIE_SPEAKER_COHORT_PATH", "").strip()
    if not raw:
        return []
    path = Path(raw)
    try:
        _private(path, stat.S_ISREG)
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    if not isinstance(data, list):
        raise HTTPException(503, "Invalid speaker cohort file")
    vectors = []
    for item in data:
        vec = item["vector"] if isinstance(item, dict) else item
        if isinstance(vec, list) and len(vec) == dim:
            vectors.append([float(v) for v in vec])
    return vectors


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


def _extractor(path):
    """Compatibility wrapper for tests and sherpa-onnx extraction."""
    return speaker_backend._sherpa_extractor(path)


def _embedding(pcm):
    _, vector = speaker_backend.extract_embedding(pcm, sherpa_factory=_extractor)
    return vector


def _acoustic_digest(pcm: bytes) -> str:
    """Short-lived energy/shape digest for replay detection; never stores raw audio."""
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    chunks = np.array_split(samples, 16)
    profile = []
    for chunk in chunks:
        if len(chunk) == 0:
            profile.append((0, 0))
            continue
        rms = int(round(float(np.sqrt(np.mean(chunk * chunk))) * 1000))
        zcr = int(round(float(np.mean(chunk[1:] * chunk[:-1] < 0)) * 1000))
        profile.append((rms, zcr))
    return hashlib.sha256(json.dumps(profile).encode()).hexdigest()[:32]


def _edit_distance_at_most_one(a: str, b: str) -> bool:
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    short, long = (a, b) if len(a) < len(b) else (b, a)
    i = j = diffs = 0
    while i < len(short) and j < len(long):
        if short[i] == long[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


def _challenge_matches(spoken: list[str], expected: list[str], mode: str) -> bool:
    if len(spoken) != len(expected):
        return False
    if mode == "strict":
        return spoken == expected
    return all(
        s == e or (len(e) >= 5 and _edit_distance_at_most_one(s, e))
        for s, e in zip(spoken, expected)
    )


def _phrase_matches(words: list[str]) -> bool:
    targets = [_words(_phrase())] + _aliases()
    targets = [t for t in targets if t]
    if not targets or not words:
        return False
    candidates = [words]
    if len(words) > 1 and words[0] in _GREETING_PREFIXES:
        candidates.append(words[1:])
    for cand in candidates:
        for target in targets:
            if cand[: len(target)] == target:
                return True
    return False


def _private_tmp_dir() -> Path:
    directory = assistant_state_dir() / "tmp"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(directory, stat.S_ISDIR)
    return directory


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
    tmp_dir = _private_tmp_dir()
    with tempfile.NamedTemporaryFile(suffix=".wav", dir=tmp_dir) as f:
        with wave.open(f, "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(pcm)
        f.flush()
        return _words((await worker.transcribe(f.name, "en", timeout=15))["text"])


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _centroid(samples: list[dict]) -> list[float]:
    dim = len(samples[0]["vector"])
    avg = [sum(s["vector"][i] for s in samples) / len(samples) for i in range(dim)]
    norm = math.hypot(*avg)
    if not math.isfinite(norm) or norm <= 0:
        raise ValueError("Invalid voiceprint centroid")
    return [v / norm for v in avg]


def _threshold() -> float:
    raw = os.getenv("CURIE_SPEAKER_THRESHOLD", "").strip()
    value = float(raw) if raw else speaker_backend.default_threshold()
    if not 0.5 <= value < 1:
        raise RuntimeError("Invalid threshold")
    return value


def _match(samples, vector, *, enrolling: bool = False):
    if not samples:
        return True
    threshold = _threshold()
    if any(len(sample["vector"]) != len(vector) for sample in samples):
        return False
    scores = [_dot(sample["vector"], vector) for sample in samples]
    if enrolling:
        return all(score >= threshold for score in scores)
    centroid_score = _dot(_centroid(samples), vector)
    floor = max(0.5, threshold - 0.05)
    if centroid_score < threshold or min(scores) < floor:
        return False
    cohort = _load_cohort(len(vector))
    if cohort:
        margin = float(os.getenv("CURIE_SPEAKER_MARGIN", "0.05"))
        max_imposter = max(_dot(imp, vector) for imp in cohort)
        if centroid_score - max_imposter < margin:
            return False
    return True


class Wake:
    def __init__(self):
        self.lock = asyncio.Lock()
        self._challenges: dict[str, tuple[list[str], float]] = {}
        self._latest_challenge_id: str | None = None
        self._legacy_challenge = None
        self._tts_until = 0.0
        self._replay_cache: deque[tuple[float, str, str, list[float]]] = deque(
            maxlen=_REPLAY_CACHE_MAX
        )

    @property
    def challenge(self):
        if self._legacy_challenge is not None:
            return self._legacy_challenge
        if self._latest_challenge_id and self._latest_challenge_id in self._challenges:
            return self._challenges[self._latest_challenge_id]
        return None

    @challenge.setter
    def challenge(self, value):
        self._legacy_challenge = value
        if value is None:
            self._challenges.clear()
            self._latest_challenge_id = None
        else:
            cid = secrets.token_hex(8)
            self._challenges[cid] = value
            self._latest_challenge_id = cid

    def mark_tts_activity(self, cooldown_seconds: float | None = None):
        if cooldown_seconds is None:
            cooldown_seconds = float(
                os.getenv("CURIE_WAKE_TTS_COOLDOWN_SECONDS", "2.5")
            )
        if cooldown_seconds > 0:
            self._tts_until = max(self._tts_until, time.monotonic() + cooldown_seconds)

    def tts_active(self) -> bool:
        return time.monotonic() < self._tts_until

    def _prune_challenges(self, now: float):
        expired = [cid for cid, (_, exp) in self._challenges.items() if now >= exp]
        for cid in expired:
            self._challenges.pop(cid, None)
        if self._latest_challenge_id not in self._challenges:
            self._latest_challenge_id = next(reversed(self._challenges), None)
        if self._legacy_challenge and now >= self._legacy_challenge[1]:
            self._legacy_challenge = None

    def _pop_challenge(self, challenge_id: str | None, now: float):
        self._prune_challenges(now)
        if challenge_id:
            entry = self._challenges.pop(challenge_id, None)
            if self._latest_challenge_id == challenge_id:
                self._latest_challenge_id = next(reversed(self._challenges), None)
            self._legacy_challenge = None
            return entry
        if self._legacy_challenge is not None:
            entry = self._legacy_challenge
            self._legacy_challenge = None
            if self._latest_challenge_id:
                self._challenges.pop(self._latest_challenge_id, None)
                self._latest_challenge_id = next(reversed(self._challenges), None)
            return entry
        if self._latest_challenge_id:
            cid = self._latest_challenge_id
            entry = self._challenges.pop(cid, None)
            self._latest_challenge_id = next(reversed(self._challenges), None)
            return entry
        return None

    def _is_replay(
        self, digest: str, words_digest: str, vector: list[float], now: float
    ) -> bool:
        while (
            self._replay_cache and now - self._replay_cache[0][0] > _REPLAY_TTL_SECONDS
        ):
            self._replay_cache.popleft()
        for _, prev_digest, prev_words, prev_vec in self._replay_cache:
            if (
                prev_digest == digest
                and prev_words == words_digest
                and len(prev_vec) == len(vector)
                and _dot(prev_vec, vector) >= 0.995
            ):
                return True
        return False

    def _record_accepted(
        self, digest: str, words_digest: str, vector: list[float], now: float
    ):
        self._replay_cache.append((now, digest, words_digest, list(vector)))

    def status(self):
        count = len(_load())
        return {
            "enabled": enabled("CURIE_WAKE_ENABLED"),
            "phrase": _phrase(),
            "aliases": [" ".join(a) for a in _aliases()],
            "enrolled": count == REQUIRED,
            "samples": count,
            "required": REQUIRED,
            "push_to_talk": True,
            "backend": speaker_backend.active_backend_name(),
            "challenge_mode": _challenge_mode(),
        }

    async def clear(self):
        async with self.lock:
            self._challenges.clear()
            self._latest_challenge_id = None
            self._legacy_challenge = None
            self._replay_cache.clear()
            if _path().parent.exists():
                _private(_path().parent, stat.S_ISDIR)
                _path().unlink(missing_ok=True)
            return self.status()

    async def evaluate(self, mode, data, source, playback_active, *, challenge_id=None):
        if not enabled("CURIE_WAKE_ENABLED"):
            raise HTTPException(403, "Wake disabled")
        if self.lock.locked():
            raise HTTPException(429, "Voice verification busy")
        async with self.lock:
            if source != "microphone" or playback_active or self.tts_active():
                raise HTTPException(403, "Live microphone required without playback")
            samples = _load()
            if mode == "enroll" and len(samples) >= REQUIRED:
                raise HTTPException(409, "Clear enrollment before replacing it")
            if mode != "enroll" and len(samples) != REQUIRED:
                raise HTTPException(409, "Enrollment required")
            now = time.monotonic()
            rejected = {"accepted": False}
            active_challenge = None
            if mode == "verify":
                active_challenge = self._pop_challenge(challenge_id, now)
                if not active_challenge or now >= active_challenge[1]:
                    return rejected
            pcm = _pcm(data)
            vector = await asyncio.to_thread(_embedding, pcm)
            if not _match(samples, vector, enrolling=(mode == "enroll")):
                if mode == "enroll":
                    raise HTTPException(422, "Inconsistent enrollment")
                return rejected
            words = await _recognize(pcm)
            words_digest = hashlib.sha256(" ".join(words).encode()).hexdigest()
            if mode == "enroll":
                if len(words) < 3 or any(
                    s["phrase_hash"] == words_digest for s in samples
                ):
                    raise HTTPException(
                        422, "Use a different phrase of at least three words"
                    )
                _save(samples + [{"vector": vector, "phrase_hash": words_digest}])
                return self.status()

            acoustic_digest = _acoustic_digest(pcm)
            if self._is_replay(acoustic_digest, words_digest, vector, now):
                return rejected

            challenge_mode = _challenge_mode()
            if mode == "verify":
                ok = (
                    _challenge_matches(words, active_challenge[0], challenge_mode)
                    and time.monotonic() < active_challenge[1]
                )
                if ok:
                    self._record_accepted(acoustic_digest, words_digest, vector, now)
                return {"accepted": ok}

            if not _phrase_matches(words):
                return rejected
            if challenge_mode == "off":
                self._record_accepted(acoustic_digest, words_digest, vector, now)
                return {"accepted": True}

            word_count = 5 if challenge_mode == "strict" else 3
            prompt = secrets.SystemRandom().sample(WORDS, word_count)
            self._prune_challenges(now)
            while len(self._challenges) >= _MAX_ACTIVE_CHALLENGES:
                oldest = next(iter(self._challenges))
                self._challenges.pop(oldest, None)
            cid = secrets.token_hex(8)
            entry = (prompt, time.monotonic() + 30)
            self._challenges[cid] = entry
            self._latest_challenge_id = cid
            self._legacy_challenge = None
            return {
                "accepted": False,
                "challenge": " ".join(prompt),
                "challenge_id": cid,
            }
