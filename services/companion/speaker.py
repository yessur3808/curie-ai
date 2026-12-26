"""Pluggable local-only speaker embedding backends (zero cloud, zero pickle)."""

from __future__ import annotations

from functools import lru_cache
import importlib.util
import math
import os
from pathlib import Path

from fastapi import HTTPException

from services.trained_voice.paths import VoicePaths

SAMPLE_RATE = 16000
_VE_NUM_MELS = 40
_VE_N_FFT = 400
_VE_HOP = 160
_VE_WIN = 400
_VE_PARTIAL_FRAMES = 160
_VE_HIDDEN = 256
_VE_EMBED = 256
_VE_RATE = 1.3
_VE_MIN_COVERAGE = 0.8


def _l2_normalize(values) -> list[float]:
    vector = [float(v) for v in values]
    norm = math.hypot(*vector)
    if not vector or not math.isfinite(norm) or norm <= 0:
        raise ValueError("Invalid embedding")
    return [v / norm for v in vector]


def _default_ve_path() -> Path | None:
    root = Path(os.getenv("CURIE_ROOT") or Path(__file__).resolve().parents[2])
    home = VoicePaths.from_root(root).home
    candidate = home / "chatterbox-nano" / "ve.safetensors"
    if candidate.is_file():
        return candidate
    return None


def resolve_backend() -> tuple[str, Path]:
    """Resolve the active local speaker backend and model path without downloads."""
    explicit_backend = os.getenv("CURIE_SPEAKER_BACKEND", "").strip().lower()
    raw_model = os.getenv("CURIE_SPEAKER_MODEL", "").strip()

    if explicit_backend and explicit_backend not in {
        "auto",
        "sherpa-onnx",
        "onnxruntime",
        "chatterbox-ve",
    }:
        raise RuntimeError("Invalid speaker backend")

    if raw_model:
        path = Path(raw_model)
        if not path.is_file():
            raise RuntimeError("Local speaker model missing")
        suffix = path.suffix.lower()
        if explicit_backend in {"sherpa-onnx", "onnxruntime", "chatterbox-ve"}:
            return explicit_backend, path
        if suffix == ".safetensors":
            return "chatterbox-ve", path
        if suffix == ".onnx":
            if importlib.util.find_spec("sherpa_onnx") is not None:
                return "sherpa-onnx", path
            return "onnxruntime", path
        raise RuntimeError("Unsupported local speaker model format")

    if explicit_backend == "chatterbox-ve":
        discovered = _default_ve_path()
        if discovered is not None:
            return "chatterbox-ve", discovered
    raise RuntimeError("Local speaker model missing")


def active_backend_name() -> str:
    try:
        name, _ = resolve_backend()
        return name
    except RuntimeError:
        return "unconfigured"


def default_threshold(backend: str | None = None) -> float:
    chosen = backend or active_backend_name()
    return 0.82 if chosen == "chatterbox-ve" else 0.65


@lru_cache(maxsize=1)
def _sherpa_extractor(path: str):
    import sherpa_onnx

    config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=path, num_threads=1, provider="cpu"
    )
    if not config.validate():
        raise RuntimeError("Invalid speaker model")
    return sherpa_onnx.SpeakerEmbeddingExtractor(config)


@lru_cache(maxsize=1)
def _onnx_session(path: str):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    return ort.InferenceSession(
        path, sess_options=options, providers=["CPUExecutionProvider"]
    )


@lru_cache(maxsize=1)
def _mel_basis():
    import librosa

    return librosa.filters.mel(
        sr=SAMPLE_RATE,
        n_fft=_VE_N_FFT,
        n_mels=_VE_NUM_MELS,
        fmin=0,
        fmax=SAMPLE_RATE // 2,
    )


@lru_cache(maxsize=1)
def _chatterbox_ve_model(path: str):
    from safetensors.torch import load_file
    import torch
    import torch.nn as nn
    import torch.nn.functional as F

    class _VoiceEncoder(nn.Module):
        def __init__(self):
            super().__init__()
            self.lstm = nn.LSTM(
                _VE_NUM_MELS, _VE_HIDDEN, num_layers=3, batch_first=True
            )
            self.proj = nn.Linear(_VE_HIDDEN, _VE_EMBED)
            self.similarity_weight = nn.Parameter(torch.tensor([10.0]))
            self.similarity_bias = nn.Parameter(torch.tensor([-5.0]))

        def forward(self, mels):
            _, (hidden, _) = self.lstm(mels)
            projected = F.relu(self.proj(hidden[-1]))
            return projected / torch.linalg.norm(projected, dim=1, keepdim=True).clamp(
                min=1e-12
            )

    model = _VoiceEncoder()
    state = load_file(path, device="cpu")
    model.load_state_dict(state, strict=True)
    model.eval()
    return model


def _embed_chatterbox_ve(samples, path: str) -> list[float]:
    import librosa
    import numpy as np
    import torch

    trimmed, _ = librosa.effects.trim(samples, top_db=20)
    wav = trimmed if len(trimmed) >= _VE_WIN else samples
    stft = librosa.stft(
        wav,
        n_fft=_VE_N_FFT,
        hop_length=_VE_HOP,
        win_length=_VE_WIN,
        center=True,
        pad_mode="reflect",
    )
    magnitudes = np.abs(stft) ** 2.0
    mel = np.dot(_mel_basis(), magnitudes).T.astype(np.float32)
    n_frames = mel.shape[0]
    if n_frames <= 0:
        raise HTTPException(422, "Insufficient speech")

    step = int(round((SAMPLE_RATE / _VE_RATE) / _VE_PARTIAL_FRAMES))
    n_wins, remainder = divmod(max(n_frames - _VE_PARTIAL_FRAMES + step, 0), step)
    if (
        n_wins == 0
        or (remainder + (_VE_PARTIAL_FRAMES - step)) / _VE_PARTIAL_FRAMES
        >= _VE_MIN_COVERAGE
    ):
        n_wins += 1
    target_n = _VE_PARTIAL_FRAMES + step * (n_wins - 1)
    if target_n > n_frames:
        pad = np.zeros((target_n - n_frames, _VE_NUM_MELS), dtype=np.float32)
        mel = np.concatenate([mel, pad], axis=0)

    partials = np.stack(
        [mel[i * step : i * step + _VE_PARTIAL_FRAMES] for i in range(n_wins)],
        axis=0,
    )
    model = _chatterbox_ve_model(path)
    with torch.inference_mode():
        partial_embeds = model(torch.from_numpy(partials))
        mean_embed = partial_embeds.mean(dim=0).cpu().numpy()
    return _l2_normalize(mean_embed)


def _embed_onnxruntime(samples, path: str) -> list[float]:
    import numpy as np
    import torch
    import torchaudio.compliance.kaldi as kaldi

    waveform = torch.from_numpy(samples.astype(np.float32)).unsqueeze(0) * 32768.0
    feats = kaldi.fbank(
        waveform,
        num_mel_bins=80,
        frame_length=25.0,
        frame_shift=10.0,
        sample_frequency=float(SAMPLE_RATE),
        dither=0.0,
        window_type="hamming",
    )
    feats = feats - feats.mean(dim=0, keepdim=True)
    session = _onnx_session(path)
    input_meta = session.get_inputs()[0]
    shape = input_meta.shape
    array = feats.unsqueeze(0).numpy().astype(np.float32)
    if len(shape) == 3 and shape[1] == 80 and shape[2] != 80:
        array = np.transpose(array, (0, 2, 1))
    outputs = session.run(None, {input_meta.name: array})
    flat = np.asarray(outputs[0], dtype=np.float32).reshape(-1)
    return _l2_normalize(flat)


def _embed_sherpa(samples, path: str, extractor_fn=None) -> list[float]:
    extractor = (extractor_fn or _sherpa_extractor)(path)
    stream = extractor.create_stream()
    stream.accept_waveform(sample_rate=SAMPLE_RATE, waveform=samples)
    stream.input_finished()
    if not extractor.is_ready(stream):
        raise HTTPException(422, "Insufficient speech")
    return _l2_normalize(extractor.compute(stream))


def extract_embedding(pcm: bytes, *, sherpa_factory=None) -> tuple[str, list[float]]:
    import numpy as np

    backend, path = resolve_backend()
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    if float(samples.std()) < 0.003:
        raise HTTPException(422, "Insufficient voice signal")
    if backend == "chatterbox-ve":
        return backend, _embed_chatterbox_ve(samples, str(path))
    if backend == "onnxruntime":
        if sherpa_factory is not None and sherpa_factory is not _sherpa_extractor:
            # Preserve test monkeypatching of wake._extractor when sherpa_onnx is absent.
            return "sherpa-onnx", _embed_sherpa(
                samples, str(path), extractor_fn=sherpa_factory
            )
        return backend, _embed_onnxruntime(samples, str(path))
    return backend, _embed_sherpa(samples, str(path), extractor_fn=sherpa_factory)
