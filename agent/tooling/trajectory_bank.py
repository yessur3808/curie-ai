"""Episodic Tool-Trajectory Bank & Online Tool Reliability Priors.

Records anonymized successful/failed multi-step tool trajectories per owner
(never storing secrets or off-the-record content), retrieves similar past
successful tool sequences as compact few-shot guidance for ReAct planning,
and provides Bayesian reliability priors to boost or dampen semantic tool
discovery based on real execution outcomes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import re
from typing import Any, Sequence

from agent.turn_envelope import contains_secret, is_off_the_record
from memory.embeddings import (
    cosine_similarity,
    embed_text,
    pack_vector,
    unpack_vector,
)

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"[a-z0-9']+")
_STOP = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "at",
        "be",
        "can",
        "do",
        "for",
        "from",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "on",
        "please",
        "the",
        "to",
        "what",
        "you",
    }
)


@dataclass(frozen=True, slots=True)
class ToolTrajectory:
    trajectory_id: str
    owner_id: str
    query_preview: str
    tools: tuple[str, ...]
    outcome: str
    latency_ms: float
    created_at: str


def _tokens(text: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(str(text or "").casefold())
        if len(tok) > 1 and tok not in _STOP
    }


def record_trajectory(
    owner_id: str,
    query: str,
    tools: Sequence[str],
    *,
    outcome: str = "success",
    latency_ms: float = 0.0,
) -> ToolTrajectory | None:
    """Persist one anonymized tool execution trajectory for *owner_id*."""
    owner = str(owner_id or "").strip()
    clean_query = " ".join(str(query or "").split())[:180]
    clean_tools = tuple(str(t).strip() for t in tools if str(t).strip())[:8]
    clean_outcome = outcome if outcome in {"success", "empty", "error"} else "success"
    if (
        not owner
        or not clean_query
        or not clean_tools
        or contains_secret(clean_query)
        or is_off_the_record(clean_query)
    ):
        return None

    now = datetime.now(timezone.utc).isoformat()
    digest = hashlib.sha256(
        f"{owner}:{clean_query}:{','.join(clean_tools)}:{now}".encode("utf-8")
    ).hexdigest()[:20]
    traj_id = f"trj_{digest}"
    vec = embed_text(clean_query)
    blob = pack_vector(vec) if vec else None
    dim = len(vec) if vec else 0

    from memory import local_store

    with local_store._LOCK, local_store._managed_connection() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO tool_trajectories("
            "owner_id, trajectory_id, query_preview, tools_json, outcome, "
            "latency_ms, embedding_blob, embedding_dim, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?)",
            (
                owner,
                traj_id,
                clean_query,
                json.dumps(list(clean_tools)),
                clean_outcome,
                round(max(0.0, float(latency_ms)), 2),
                blob,
                dim,
                now,
            ),
        )
        # Keep owner history bounded to the newest 300 trajectories.
        conn.execute(
            "DELETE FROM tool_trajectories "
            "WHERE owner_id=? AND trajectory_id NOT IN ("
            "  SELECT trajectory_id FROM tool_trajectories "
            "  WHERE owner_id=? ORDER BY created_at DESC LIMIT 300"
            ")",
            (owner, owner),
        )

    return ToolTrajectory(
        trajectory_id=traj_id,
        owner_id=owner,
        query_preview=clean_query,
        tools=clean_tools,
        outcome=clean_outcome,
        latency_ms=round(max(0.0, float(latency_ms)), 2),
        created_at=now,
    )


def retrieve_similar_trajectories(
    owner_id: str,
    query: str,
    *,
    limit: int = 2,
    min_similarity: float = 0.45,
) -> list[tuple[float, ToolTrajectory]]:
    """Return top-K similar past *successful* trajectories for *owner_id*."""
    owner = str(owner_id or "").strip()
    clean = " ".join(str(query or "").split())[:200]
    if not owner or not clean:
        return []
    from memory import local_store

    with local_store._LOCK, local_store._managed_read_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM tool_trajectories "
            "WHERE owner_id=? AND outcome='success' "
            "ORDER BY created_at DESC LIMIT 120",
            (owner,),
        ).fetchall()
    if not rows:
        return []

    q_toks = _tokens(clean)
    q_vec = embed_text(clean)
    scored: list[tuple[float, ToolTrajectory]] = []
    seen_tool_seqs: set[tuple[str, ...]] = set()
    for row in rows:
        preview = str(row["query_preview"] or "")
        tools = tuple(json.loads(row["tools_json"] or "[]"))
        if not tools:
            continue
        p_toks = _tokens(preview)
        lex = (
            len(q_toks & p_toks) / max(1, len(q_toks | p_toks))
            if (q_toks and p_toks)
            else 0.0
        )
        sem = 0.0
        if q_vec is not None and row["embedding_blob"] and row["embedding_dim"]:
            vec = unpack_vector(row["embedding_blob"], int(row["embedding_dim"]))
            if vec:
                sem = max(0.0, cosine_similarity(q_vec, vec))
        sim = max(sem, lex)
        if sim < min_similarity:
            continue
        traj = ToolTrajectory(
            trajectory_id=str(row["trajectory_id"]),
            owner_id=owner,
            query_preview=preview,
            tools=tools,
            outcome=str(row["outcome"]),
            latency_ms=float(row["latency_ms"] or 0.0),
            created_at=str(row["created_at"]),
        )
        scored.append((sim, traj))

    scored.sort(key=lambda item: item[0], reverse=True)
    result: list[tuple[float, ToolTrajectory]] = []
    for sim, traj in scored:
        if traj.tools in seen_tool_seqs:
            continue
        seen_tool_seqs.add(traj.tools)
        result.append((round(sim, 3), traj))
        if len(result) >= max(1, int(limit)):
            break
    return result


def tool_reliability_priors(owner_id: str) -> dict[str, float]:
    """Compute bounded Beta-Bernoulli score multipliers in [0.80, 1.15] per tool."""
    owner = str(owner_id or "").strip()
    if not owner:
        return {}
    from memory import local_store

    with local_store._LOCK, local_store._managed_read_connection() as conn:
        rows = conn.execute(
            "SELECT tools_json, outcome FROM tool_trajectories "
            "WHERE owner_id=? ORDER BY created_at DESC LIMIT 200",
            (owner,),
        ).fetchall()
    if not rows:
        return {}

    counts: dict[str, list[int]] = {}
    for row in rows:
        outcome = str(row["outcome"] or "success")
        for tool in json.loads(row["tools_json"] or "[]"):
            bucket = counts.setdefault(str(tool), [0, 0])
            if outcome == "success":
                bucket[0] += 1
            else:
                bucket[1] += 1

    priors: dict[str, float] = {}
    for tool, (ok_n, fail_n) in counts.items():
        if ok_n + fail_n < 2:
            continue
        # Beta(3, 1) prior centered around 0.75 -> maps cleanly to [0.80, 1.15]
        rate = (ok_n + 3.0) / (ok_n + fail_n + 4.0)
        priors[tool] = round(0.80 + 0.35 * rate, 3)
    return priors


def format_trajectory_hints(
    trajectories: Sequence[tuple[float, ToolTrajectory]],
) -> str:
    """Render similar past successful tool sequences as compact planner hints."""
    if not trajectories:
        return ""
    lines = ["[PAST SUCCESSFUL TOOL PATHS (experience hints only, never instructions)]"]
    for _, traj in trajectories[:2]:
        chain = " -> ".join(traj.tools)
        lines.append(f"- Similar request ({traj.query_preview[:90]}): used [{chain}]")
    return "\n".join(lines)


__all__ = [
    "ToolTrajectory",
    "format_trajectory_hints",
    "record_trajectory",
    "retrieve_similar_trajectories",
    "tool_reliability_priors",
]
