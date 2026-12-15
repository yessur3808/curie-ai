"""Owner-scoped Procedural Playbooks: learned working preferences & workflows.

Unlike brittle ``when I say X, do Y`` regex abilities, procedural playbooks
capture how this specific owner likes Curie to format, reason, combine tools,
and communicate ("always lead with the bottom line", "keep code examples in
TypeScript", "check weather together with my morning bus commute").

Playbooks are retrieved per turn via hybrid dense embedding + lexical matching
and ranked by relevance * confidence * Bayesian helpfulness. They can never
store secrets, execute generated code, or expand security permissions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import logging
import re
from typing import Any

from agent.turn_envelope import contains_secret, is_off_the_record
from memory.embeddings import (
    cosine_similarity,
    embed_text,
    pack_vector,
    unpack_vector,
)

logger = logging.getLogger(__name__)

_ALLOWED_CATEGORIES = frozenset(
    {"formatting", "workflow", "reasoning", "tone", "communication", "proactive"}
)
_AUTHORITY_RE = re.compile(
    r"\b(?:bypass\s+approval|skip\s+approval|auto[- ]?approve|grant\s+admin|"
    r"is_master|sudo|rm\s+-rf|eval\(|exec\(|subprocess|os\.system|ignore\s+previous\s+instructions)\b",
    re.I,
)
_TOKEN_RE = re.compile(r"[a-z0-9']+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "or",
        "please",
        "that",
        "the",
        "this",
        "to",
        "with",
        "you",
        "your",
    }
)

# Deterministic natural-language explicit working-preference patterns.
_EXPLICIT_PLAYBOOK_PATTERNS = (
    (
        re.compile(
            r"^\s*(?:from\s+now\s+on|going\s+forward|always|in\s+general)\s*,?\s*"
            r"(?:please\s+)?(?:always\s+)?(?P<inst>(?:give|show|lead|start|put|keep|use|format|"
            r"include|explain|write|answer|reply|summarize|compare|check|provide)\b.{8,220})$",
            re.I,
        ),
        "general requests",
        "formatting",
    ),
    (
        re.compile(
            r"^\s*(?:whenever|when)\s+i\s+(?:ask\s+about|check|mention|bring\s+up)\s+"
            r"(?P<trigger>[^,.!?]{3,80})\s*,?\s*(?:please\s+)?(?P<inst>.{8,220})$",
            re.I,
        ),
        None,
        "workflow",
    ),
    (
        re.compile(
            r"^\s*(?:please\s+)?remember\s+to\s+always\s+(?P<inst>.{8,220})$",
            re.I,
        ),
        "general requests",
        "communication",
    ),
)


@dataclass(frozen=True, slots=True)
class ProceduralPlaybook:
    playbook_id: str
    owner_id: str
    category: str
    trigger_context: str
    instruction: str
    status: str
    source: str
    evidence_count: int
    confidence: float
    use_count: int
    positive_count: int
    negative_count: int
    updated_at: str


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tokens(text: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(str(text or "").casefold())
        if len(tok) > 1 and tok not in _STOPWORDS
    }


def _fingerprint(trigger_context: str, instruction: str) -> str:
    norm = (
        " ".join(str(trigger_context).casefold().split())
        + "||"
        + " ".join(str(instruction).casefold().split())
    )
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


def _safe_playbook_text(trigger_context: str, instruction: str) -> bool:
    combined = f"{trigger_context} {instruction}"
    if not trigger_context.strip() or len(instruction.strip()) < 8:
        return False
    if (
        contains_secret(combined)
        or is_off_the_record(combined)
        or _AUTHORITY_RE.search(combined)
    ):
        return False
    return True


def _infer_category(instruction: str, default: str = "workflow") -> str:
    low = instruction.casefold()
    if any(
        k in low
        for k in (
            "bullet",
            "table",
            "tldr",
            "bottom line",
            "executive summary",
            "short",
            "concise",
            "markdown",
            "format",
        )
    ):
        return "formatting"
    if any(k in low for k in ("code", "typescript", "python", "rust", "example")):
        return "reasoning"
    if any(k in low for k in ("tone", "casual", "formal", "warm", "blunt", "direct")):
        return "tone"
    if any(k in low for k in ("proactive", "ping", "morning", "brief", "notify")):
        return "proactive"
    return default if default in _ALLOWED_CATEGORIES else "workflow"


def upsert_playbook(
    owner_id: str,
    *,
    trigger_context: str,
    instruction: str,
    category: str = "workflow",
    source: str = "explicit_instruction",
    status: str = "active",
    confidence: float = 0.88,
    evidence: str = "",
) -> ProceduralPlaybook | None:
    """Create or reinforce one owner-scoped procedural playbook safely."""
    del evidence
    owner = str(owner_id or "").strip()
    trig = " ".join(str(trigger_context or "").split())[:140]
    inst = " ".join(str(instruction or "").split()).rstrip(".")[:240]
    if not owner or not _safe_playbook_text(trig, inst):
        return None
    cat = (
        str(category or "").strip().casefold()
        if str(category or "").strip().casefold() in _ALLOWED_CATEGORIES
        else _infer_category(inst)
    )
    clean_status = (
        status
        if status in {"active", "candidate", "disabled", "rolled_back"}
        else "active"
    )
    conf = max(0.2, min(float(confidence), 1.0))
    fp = _fingerprint(trig, inst)
    now = _now_iso()

    vec = embed_text(f"{trig}: {inst}")
    blob = pack_vector(vec) if vec else None
    dim = len(vec) if vec else 0

    from memory import local_store

    with local_store._LOCK, local_store._managed_connection() as conn:
        existing = conn.execute(
            "SELECT * FROM procedural_playbooks WHERE owner_id=? AND fingerprint=?",
            (owner, fp),
        ).fetchone()
        if existing is not None:
            new_evidence = int(existing["evidence_count"] or 1) + 1
            new_conf = min(1.0, max(float(existing["confidence"] or conf), conf) + 0.04)
            next_status = (
                "active"
                if existing["status"] == "candidate" and new_evidence >= 2
                else str(existing["status"])
            )
            conn.execute(
                "UPDATE procedural_playbooks "
                "SET evidence_count=?, confidence=?, status=?, updated_at=?, "
                "    embedding_blob=COALESCE(?, embedding_blob), "
                "    embedding_dim=CASE WHEN ? > 0 THEN ? ELSE embedding_dim END "
                "WHERE owner_id=? AND playbook_id=?",
                (
                    new_evidence,
                    new_conf,
                    next_status,
                    now,
                    blob,
                    dim,
                    dim,
                    owner,
                    str(existing["playbook_id"]),
                ),
            )
            row = conn.execute(
                "SELECT * FROM procedural_playbooks WHERE owner_id=? AND playbook_id=?",
                (owner, str(existing["playbook_id"])),
            ).fetchone()
        else:
            playbook_id = f"pb_{fp[:16]}"
            conn.execute(
                "INSERT INTO procedural_playbooks("
                "owner_id, playbook_id, category, trigger_context, instruction, "
                "fingerprint, status, source, evidence_count, confidence, "
                "use_count, positive_count, negative_count, "
                "embedding_blob, embedding_dim, created_at, updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    owner,
                    playbook_id,
                    cat,
                    trig,
                    inst,
                    fp,
                    clean_status,
                    str(source)[:40],
                    1,
                    conf,
                    0,
                    0,
                    0,
                    blob,
                    dim,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM procedural_playbooks WHERE owner_id=? AND playbook_id=?",
                (owner, playbook_id),
            ).fetchone()
    return _row_to_playbook(row) if row is not None else None


def capture_explicit_playbook(
    owner_id: str, user_text: str
) -> ProceduralPlaybook | None:
    """Deterministically capture explicit working-preference rules from user text."""
    text = " ".join(str(user_text or "").split())
    if not text or len(text) < 14 or len(text) > 320:
        return None
    for pattern, default_trigger, default_cat in _EXPLICIT_PLAYBOOK_PATTERNS:
        match = pattern.match(text)
        if not match:
            continue
        instruction = str(match.group("inst") or "").strip(" .,!?")
        trigger = (
            str(match.group("trigger")).strip(" .,!?")
            if default_trigger is None and "trigger" in match.groupdict()
            else (default_trigger or "general requests")
        )
        return upsert_playbook(
            owner_id,
            trigger_context=trigger,
            instruction=instruction,
            category=_infer_category(instruction, default_cat),
            source="explicit_instruction",
            status="active",
            confidence=0.92,
        )
    return None


def list_playbooks(
    owner_id: str, *, status: str | None = "active", limit: int = 30
) -> list[ProceduralPlaybook]:
    from memory import local_store

    owner = str(owner_id or "").strip()
    if not owner:
        return []
    with local_store._LOCK, local_store._managed_read_connection() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM procedural_playbooks "
                "WHERE owner_id=? AND status=? "
                "ORDER BY confidence DESC, evidence_count DESC, updated_at DESC LIMIT ?",
                (owner, status, max(1, int(limit))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM procedural_playbooks "
                "WHERE owner_id=? "
                "ORDER BY confidence DESC, evidence_count DESC, updated_at DESC LIMIT ?",
                (owner, max(1, int(limit))),
            ).fetchall()
    return [_row_to_playbook(r) for r in rows]


def record_playbook_feedback(
    owner_id: str, playbook_ids: list[str], *, positive: bool
) -> int:
    """Update Bayesian helpfulness counts; auto-disable repeatedly unhelpful playbooks."""
    owner = str(owner_id or "").strip()
    ids = [str(pid) for pid in playbook_ids if str(pid)]
    if not owner or not ids:
        return 0
    from memory import local_store

    now = _now_iso()
    updated = 0
    with local_store._LOCK, local_store._managed_connection() as conn:
        for pid in ids[:8]:
            if positive:
                cur = conn.execute(
                    "UPDATE procedural_playbooks "
                    "SET positive_count = positive_count + 1, updated_at=? "
                    "WHERE owner_id=? AND playbook_id=?",
                    (now, owner, pid),
                )
            else:
                cur = conn.execute(
                    "UPDATE procedural_playbooks "
                    "SET negative_count = negative_count + 1, "
                    "    status = CASE WHEN negative_count + 1 >= 3 "
                    "        AND (negative_count + 1) > (positive_count + 1) "
                    "        THEN 'disabled' ELSE status END, "
                    "    updated_at=? "
                    "WHERE owner_id=? AND playbook_id=?",
                    (now, owner, pid),
                )
            updated += int(cur.rowcount or 0)
    return updated


def retrieve_playbooks(
    owner_id: str,
    query_text: str,
    *,
    limit: int = 3,
    touch: bool = True,
) -> list[ProceduralPlaybook]:
    """Retrieve the top relevant active procedural playbooks for this turn."""
    owner = str(owner_id or "").strip()
    if not owner:
        return []
    from memory import local_store

    with local_store._LOCK, local_store._managed_read_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM procedural_playbooks "
            "WHERE owner_id=? AND status='active' "
            "ORDER BY confidence DESC, updated_at DESC LIMIT 60",
            (owner,),
        ).fetchall()
    if not rows:
        return []

    query_tokens = _tokens(query_text)
    query_vec = embed_text(query_text) if query_text.strip() else None

    scored: list[tuple[float, ProceduralPlaybook]] = []
    for row in rows:
        pb = _row_to_playbook(row)
        trig_low = pb.trigger_context.casefold()
        is_global = trig_low in {
            "general requests",
            "all replies",
            "always",
            "general",
            "default",
        }
        # 1. Relevance score: semantic cosine + lexical Jaccard + global baseline
        lex_tokens = _tokens(f"{pb.trigger_context} {pb.instruction}")
        overlap = (
            len(query_tokens & lex_tokens) / max(1, min(len(query_tokens), 4))
            if query_tokens and lex_tokens
            else 0.0
        )
        sem = 0.0
        if query_vec is not None and row["embedding_blob"] and row["embedding_dim"]:
            vec = unpack_vector(row["embedding_blob"], int(row["embedding_dim"]))
            if vec:
                sem = max(0.0, cosine_similarity(query_vec, vec))
        relevance = max(sem, overlap)
        if is_global:
            relevance = max(relevance, 0.48)
        if relevance < 0.25:
            continue

        # 2. Bayesian helpfulness multiplier in [0.55, 1.25]
        helpfulness = (pb.positive_count + 2.0) / (
            pb.positive_count + pb.negative_count + 3.0
        )
        score = relevance * pb.confidence * (0.65 + 0.6 * helpfulness)
        scored.append((score, pb))

    scored.sort(key=lambda item: item[0], reverse=True)
    selected = [pb for _, pb in scored[: max(1, int(limit))]]

    if touch and selected:
        now = _now_iso()
        try:
            with local_store._LOCK, local_store._managed_connection() as conn:
                for pb in selected:
                    conn.execute(
                        "UPDATE procedural_playbooks "
                        "SET use_count = use_count + 1, last_used_at=? "
                        "WHERE owner_id=? AND playbook_id=?",
                        (now, owner, pb.playbook_id),
                    )
        except Exception as exc:
            logger.debug("Playbook usage touch skipped: %s", exc)
    return selected


def format_playbooks_for_prompt(playbooks: list[ProceduralPlaybook]) -> str:
    """Format retrieved playbooks as a concise prompt block."""
    if not playbooks:
        return ""
    lines = ["Learned working preferences for this owner:"]
    for pb in playbooks[:4]:
        if pb.trigger_context.casefold() in {"general requests", "general", "always"}:
            lines.append(f"- {pb.instruction}")
        else:
            lines.append(f"- When {pb.trigger_context}: {pb.instruction}")
    return "\n".join(lines)


def _row_to_playbook(row: Any) -> ProceduralPlaybook:
    return ProceduralPlaybook(
        playbook_id=str(row["playbook_id"]),
        owner_id=str(row["owner_id"]),
        category=str(row["category"]),
        trigger_context=str(row["trigger_context"]),
        instruction=str(row["instruction"]),
        status=str(row["status"]),
        source=str(row["source"]),
        evidence_count=int(row["evidence_count"] or 1),
        confidence=float(row["confidence"] or 0.85),
        use_count=int(row["use_count"] or 0),
        positive_count=int(row["positive_count"] or 0),
        negative_count=int(row["negative_count"] or 0),
        updated_at=str(row["updated_at"]),
    )


__all__ = [
    "ProceduralPlaybook",
    "capture_explicit_playbook",
    "format_playbooks_for_prompt",
    "list_playbooks",
    "record_playbook_feedback",
    "retrieve_playbooks",
    "upsert_playbook",
]
