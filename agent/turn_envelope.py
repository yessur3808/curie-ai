"""Single-ingress typed TurnEnvelope and centralized privacy/redaction policy.

Separates untrusted media/OCR/voice/document payloads from the user's own text
exactly once so downstream routers, skills, and ReAct triggers can never suffer
indirect prompt injection from attached content, and centralizes off-the-record
and credential-redaction rules across SQLite, MongoDB, and memory stores.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any

_ATTACHMENT_METADATA_RE = re.compile(
    r"\[ATTACHMENT METADATA\]\s*(.*?)\s*\[END ATTACHMENT METADATA\]",
    re.I | re.S,
)
_VISION_BLOCK_RE = re.compile(
    r"\[LOCAL VISION RESULT;\s*reference:\s*([^\]]+)\]\n(.*?)\n\[END (?:LOCAL )?VISION RESULT\]",
    re.I | re.S,
)
_AUDIO_BLOCK_RE = re.compile(
    r"\[VOICE NOTE TRANSCRIPT;\s*reference:\s*([^\]]+)\]\n(.*?)\n\[END VOICE NOTE TRANSCRIPT\]",
    re.I | re.S,
)
_UNTRUSTED_DOC_RE = re.compile(
    r"\[UNTRUSTED ATTACHMENT:\s*([^\]]+)\]\n.*?Reference:[^\n]*\n(.*?)\n\[END ATTACHMENT\]",
    re.I | re.S,
)
_DOC_EXCERPT_RE = re.compile(
    r"\[DOCUMENT EXCERPT;\s*reference:\s*([^\]]+)\]\n(.*?)\n\[END DOCUMENT EXCERPT\]",
    re.I | re.S,
)
_EXTRACTED_TEXT_RE = re.compile(
    r"\[EXTRACTED ATTACHMENT TEXT[^\]]*\]\n?(.*?)\n?\[END EXTRACTED ATTACHMENT TEXT\]",
    re.I | re.S,
)

_ALL_ATTACHMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    _ATTACHMENT_METADATA_RE,
    _VISION_BLOCK_RE,
    _AUDIO_BLOCK_RE,
    _UNTRUSTED_DOC_RE,
    _DOC_EXCERPT_RE,
    _EXTRACTED_TEXT_RE,
)

_OFF_THE_RECORD_RE = re.compile(
    r"\b(?:do\s+not|don't|dont|never)\s+(?:save|store|remember|memorize)\b|"
    r"\boff\s+the\s+record\b",
    re.I,
)

_SECRET_TOKEN_RE = re.compile(
    r"-----BEGIN [A-Z ]+PRIVATE KEY-----.*?-----END [A-Z ]+PRIVATE KEY-----|"
    r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9_-]{16,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9_-]{16,}|"
    r"AKIA[0-9A-Z]{16})\b|"
    r"\b(?:\d{4}[-\s]){3}\d{4}\b",
    re.S,
)

_SENSITIVE_LABEL_RE = re.compile(
    r"\b(?:password|passcode|pin|otp|one[- ]time code|api[_ -]?key|secret|"
    r"private[_ -]?key|seed phrase|recovery phrase|access[_ -]?token|"
    r"credit[_ -]?card|bank[_ -]?account|wallet key|financial credential)\b",
    re.I,
)

_META_OR_CODING_RE = re.compile(
    r"^\s*(?:(?:hey|hi|yo|hello)[, ]+(?:curie[, ]+)?)?"
    r"(?:(?:please|(?:can|could|would|will)\s+you(?:\s+please)?)\s+)?"
    r"(?:draft|write|compose|rewrite|edit|tighten|shorten|rephrase|translate|"
    r"explain|define|describe|implement|code|refactor|debug|optimize|make\s+that\s+`?[A-Za-z_])\b",
    re.I,
)


@dataclass(frozen=True, slots=True)
class AttachmentPayload:
    """One structured untrusted attachment payload parsed from an inbound turn."""

    kind: str  # "image" | "audio" | "document"
    reference: str
    content: str
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class TurnEnvelope:
    """Authoritative ingress boundary separating user text from untrusted media."""

    raw_text: str
    user_text: str
    attachments: tuple[AttachmentPayload, ...]
    is_slash_command: bool
    is_off_the_record: bool
    is_meta_or_coding: bool
    has_secrets: bool

    @property
    def has_attachments(self) -> bool:
        return bool(self.attachments)


def is_off_the_record(text: str) -> bool:
    """Return True if the text explicitly asks not to be stored or remembered."""
    return bool(_OFF_THE_RECORD_RE.search(str(text or "")))


def contains_secret(text: str) -> bool:
    """Return True if the text contains credential tokens or sensitive secret cues."""
    raw = str(text or "")
    return bool(_SECRET_TOKEN_RE.search(raw) or _SENSITIVE_LABEL_RE.search(raw))


def redact_secrets(text: str) -> str:
    """Replace high-risk credential tokens and card numbers with a safe marker."""
    raw = str(text or "")
    if not _SECRET_TOKEN_RE.search(raw):
        return raw
    return _SECRET_TOKEN_RE.sub("[REDACTED_SECRET]", raw)


def sanitize_for_session_storage(role: str, content: str) -> str | None:
    """Return sanitized content for session history, or None to skip persistence."""
    text = str(content or "")
    if str(role or "").casefold() == "user" and is_off_the_record(text):
        return None
    return redact_secrets(text)


def parse_turn_envelope(raw_text: str) -> TurnEnvelope:
    """Parse raw inbound text into a clean TurnEnvelope with separated attachments."""
    raw = str(raw_text or "")
    meta: dict[str, Any] = {}
    meta_match = _ATTACHMENT_METADATA_RE.search(raw)
    if meta_match:
        try:
            parsed = json.loads(meta_match.group(1).strip())
            if isinstance(parsed, dict):
                meta = parsed
        except (json.JSONDecodeError, ValueError):
            meta = {}

    attachments: list[AttachmentPayload] = []
    for kind, pattern in (
        ("image", _VISION_BLOCK_RE),
        ("audio", _AUDIO_BLOCK_RE),
        ("document", _UNTRUSTED_DOC_RE),
        ("document", _DOC_EXCERPT_RE),
    ):
        for match in pattern.finditer(raw):
            ref = match.group(1).strip()
            body = match.group(2).strip()
            if body:
                attachments.append(
                    AttachmentPayload(
                        kind=kind,
                        reference=ref or "attachment",
                        content=body,
                        metadata=dict(meta),
                    )
                )
    for match in _EXTRACTED_TEXT_RE.finditer(raw):
        body = match.group(1).strip()
        if body:
            attachments.append(
                AttachmentPayload(
                    kind="document",
                    reference=str(meta.get("filename") or "attachment"),
                    content=body,
                    metadata=dict(meta),
                )
            )

    cleaned = raw
    for pat in _ALL_ATTACHMENT_PATTERNS:
        cleaned = pat.sub(" ", cleaned)
    user_text = re.sub(r"\s+", " ", cleaned).strip()

    return TurnEnvelope(
        raw_text=raw,
        user_text=user_text,
        attachments=tuple(attachments),
        is_slash_command=user_text.startswith("/"),
        is_off_the_record=is_off_the_record(user_text),
        is_meta_or_coding=bool(_META_OR_CODING_RE.search(user_text)),
        has_secrets=contains_secret(raw),
    )


__all__ = [
    "AttachmentPayload",
    "TurnEnvelope",
    "contains_secret",
    "is_off_the_record",
    "parse_turn_envelope",
    "redact_secrets",
    "sanitize_for_session_storage",
]
