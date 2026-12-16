"""Periodic memory consolidation and Dot/Muse-style episodic reflection loop.

Runs in the background on a bounded cooldown (default every 12 hours per owner)
so Curie distills recent conversations into compact themes and open loops,
expires stale temporary facts, deduplicates records, and keeps FTS5 + semantic
embedding indexes fresh without interrupting active chat.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import logging
import os
import threading
from typing import Any, Callable

logger = logging.getLogger(__name__)
_OWNER_LOCKS_GUARD = threading.Lock()
_OWNER_LOCKS: dict[str, threading.Lock] = {}
_LAST_ATTEMPT_AT: dict[str, datetime] = {}


def _owner_lock(owner_id: str) -> threading.Lock:
    with _OWNER_LOCKS_GUARD:
        lock = _OWNER_LOCKS.get(owner_id)
        if lock is None:
            lock = threading.Lock()
            _OWNER_LOCKS[owner_id] = lock
        return lock


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _reflection_due(owner_id: str, *, interval_hours: float) -> bool:
    from memory.personal_graph import PersonalMemoryGraph

    now = datetime.now(timezone.utc)
    recent = PersonalMemoryGraph().list_reflections(owner_id, limit=1)
    if recent:
        last = _parse_iso(recent[0].created_at)
        if last is not None and now - last < timedelta(hours=interval_hours):
            return False
    last_attempt = _LAST_ATTEMPT_AT.get(str(owner_id))
    if last_attempt is not None and now - last_attempt < timedelta(
        hours=interval_hours
    ):
        return False
    return True


def _deterministic_reflection(
    *,
    entities: list[Any],
    threads: list[Any],
    episodes: list[Any],
) -> tuple[str, list[str], list[str]]:
    themes: list[str] = []
    open_loops: list[str] = []
    for thread in threads[:5]:
        if thread.title and thread.title not in themes:
            themes.append(thread.title)
        for loop in thread.open_loops:
            if loop not in open_loops:
                open_loops.append(loop)
    for ent in entities[:5]:
        label = f"{ent.name} ({ent.kind})"
        if ent.name not in themes and label not in themes and len(themes) < 8:
            themes.append(ent.name)

    parts: list[str] = []
    if threads:
        thread_bits = [t.title for t in threads[:3]]
        parts.append("Active ongoing threads: " + ", ".join(thread_bits) + ".")
    if open_loops:
        parts.append("Open loops to watch: " + "; ".join(open_loops[:3]) + ".")
    if entities:
        ent_bits = [f"{e.name} ({e.kind})" for e in entities[:4]]
        parts.append("Key people/places/projects: " + ", ".join(ent_bits) + ".")
    if episodes and not parts:
        snippets = [
            str(ep.value)[:90] for ep in episodes[:2] if getattr(ep, "value", "")
        ]
        if snippets:
            parts.append("Recent conversation highlights: " + "; ".join(snippets) + ".")
    summary = " ".join(parts).strip()
    return summary, themes[:8], open_loops[:8]


def _llm_reflection_summary(
    *,
    fallback_summary: str,
    entities: list[Any],
    threads: list[Any],
    episodes: list[Any],
    llm_ask: Callable[..., str] | None = None,
) -> str:
    if llm_ask is None:
        if os.getenv("CURIE_REFLECTION_USE_LLM", "false").strip().lower() not in {
            "1",
            "true",
            "yes",
            "on",
        }:
            return fallback_summary
        try:
            from llm.accelerators import ask_background_llm

            llm_ask = lambda prompt: ask_background_llm(  # noqa: E731
                prompt, temperature=0.2, max_tokens=180
            )
        except Exception:
            return fallback_summary

    episode_lines = [
        f"- {str(ep.value)[:140]}" for ep in episodes[:6] if getattr(ep, "value", "")
    ]
    thread_lines = [
        f"- {t.title}: {t.summary[:120]} (loops: {', '.join(t.open_loops[:3]) or 'none'})"
        for t in threads[:5]
    ]
    entity_lines = [f"- {e.name} ({e.kind}): {e.summary[:100]}" for e in entities[:6]]
    prompt = (
        "Write a concise 1-2 sentence private memory reflection summarizing what matters "
        "most in this user's recent life/work threads and open loops. Be grounded strictly "
        "in the supplied items, plain prose, no bullets or advice, and do not mention "
        "missing or empty categories.\n\n"
        f"Threads:\n{chr(10).join(thread_lines) or '- none'}\n"
        f"Entities:\n{chr(10).join(entity_lines) or '- none'}\n"
        f"Recent episodes:\n{chr(10).join(episode_lines) or '- none'}\n"
    )
    try:
        reply = llm_ask(prompt)
        if isinstance(reply, str) and reply.strip() and not reply.startswith("[Error"):
            return reply.strip()[:800]
    except Exception as exc:
        logger.debug("LLM reflection synthesis skipped: %s", exc)
    return fallback_summary


def _sleep_consolidate_semantic_and_episodes(owner: str) -> dict[str, int]:
    """Semantic deduplication + episodic-to-semantic pattern promotion."""
    from dataclasses import replace as dc_replace
    import re
    from memory import local_store
    from memory.embeddings import cosine_similarity, unpack_vector
    from memory.service import (
        ConfirmationState,
        MemoryTier,
        get_memory_service,
    )

    service = get_memory_service()
    records = [r for r in service.inspect(owner) if r.active]
    now = datetime.now(timezone.utc)
    merged_dupes = 0
    promoted_patterns = 0

    # Reuse already-indexed SQLite vectors (zero redundant embedding calls).
    vec_by_id: dict[str, tuple[float, ...]] = {}
    try:
        with local_store._LOCK, local_store._managed_read_connection() as conn:
            rows = conn.execute(
                "SELECT record_id, dimensions, vector_blob FROM memory_embeddings "
                "WHERE owner_id=?",
                (owner,),
            ).fetchall()
        for row in rows:
            blob = row["vector_blob"]
            dim = int(row["dimensions"] or 0)
            if blob and dim > 0:
                vec = unpack_vector(blob, dim)
                if vec:
                    vec_by_id[str(row["record_id"])] = vec
    except Exception:
        vec_by_id = {}

    tok_re = re.compile(r"[a-z0-9']+")
    stop = frozenset({"a", "an", "and", "in", "is", "my", "of", "the", "to", "i"})

    def _toks(text: str) -> set[str]:
        return {
            t for t in tok_re.findall(text.casefold()) if len(t) > 1 and t not in stop
        }

    # 1. Semantic near-duplicate deduplication across non-episode facts
    facts = [r for r in records if r.type != "episode" and str(r.value or "").strip()]
    facts.sort(
        key=lambda r: (r.confirmation_count, r.confidence, r.updated_at), reverse=True
    )
    kept: list[tuple[Any, set[str], set[str], tuple[float, ...] | None]] = []
    for rec in facts[:80]:
        text = f"{rec.predicate} {rec.value}".strip()
        toks = _toks(text)
        val_toks = _toks(str(rec.value))
        vec = vec_by_id.get(str(rec.record_id))
        is_dup = False
        for k_rec, k_toks, k_val_toks, k_vec in kept:
            if k_rec.record_id == rec.record_id:
                continue
            sim = cosine_similarity(vec, k_vec) if (vec and k_vec) else 0.0
            jacc = len(toks & k_toks) / len(toks | k_toks) if (toks and k_toks) else 0.0
            val_jacc = (
                len(val_toks & k_val_toks) / len(val_toks | k_val_toks)
                if (val_toks and k_val_toks)
                else 0.0
            )
            # Require substantial value overlap alongside dense similarity so distinct
            # facts (or constant test embedders) are never falsely merged.
            if (jacc >= 0.85 and len(toks) >= 2) or (sim >= 0.93 and val_jacc >= 0.50):
                is_dup = True
                break
        if is_dup:
            service.repository.upsert(
                dc_replace(
                    rec,
                    updated_at=now,
                    valid_until=now,
                    confirmation_state=ConfirmationState.INVALIDATED,
                    tombstone=True,
                )
            )
            merged_dupes += 1
        else:
            kept.append((rec, toks, val_toks, vec))

    # 2. Episodic -> Semantic promotion: >=3 similar episodes across >=2 distinct UTC days
    episodes = [
        r
        for r in records
        if (r.tier is MemoryTier.EPISODIC or r.type == "episode")
        and str(r.value or "").strip()
    ]
    clusters: list[dict[str, Any]] = []
    for ep in episodes[:100]:
        ep_text = str(ep.value).strip()
        ep_toks = _toks(ep_text)
        if len(ep_toks) < 2:
            continue
        ep_vec = vec_by_id.get(str(ep.record_id))
        ep_day = ep.created_at.date().isoformat()
        placed = False
        for cl in clusters:
            sim = (
                cosine_similarity(ep_vec, cl["vec"]) if (ep_vec and cl["vec"]) else 0.0
            )
            jacc = len(ep_toks & cl["toks"]) / max(1, len(ep_toks | cl["toks"]))
            if jacc >= 0.55 or (sim >= 0.84 and jacc >= 0.30):
                cl["items"].append(ep)
                cl["days"].add(ep_day)
                placed = True
                break
        if not placed:
            clusters.append(
                {
                    "toks": ep_toks,
                    "vec": ep_vec,
                    "items": [ep],
                    "days": {ep_day},
                }
            )

    existing_values = {str(r.value).casefold() for r in facts}
    for cl in clusters:
        if len(cl["items"]) >= 3 and len(cl["days"]) >= 2:
            rep = sorted(cl["items"], key=lambda r: r.updated_at, reverse=True)[0]
            summary_val = str(rep.value).strip()[:160]
            if summary_val.casefold() in existing_values:
                continue
            try:
                from memory.adaptive import record_memories

                digest_id = hashlib.sha256(
                    summary_val.casefold().encode("utf-8")
                ).hexdigest()[:10]
                key = f"recurring_pattern_{digest_id}"
                record_memories(
                    owner,
                    {key: summary_val},
                    evidence=f"Observed {len(cl['items'])} times across {len(cl['days'])} days",
                    source="sleep_consolidation",
                )
                existing_values.add(summary_val.casefold())
                promoted_patterns += 1
            except Exception as exc:
                logger.debug("Episodic pattern promotion skipped: %s", exc)

    return {
        "semantic_duplicates_merged": merged_dupes,
        "episodic_patterns_promoted": promoted_patterns,
    }


def run_owner_reflection(
    owner_id: str,
    *,
    force: bool = False,
    period: str = "daily",
    llm_ask: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Run memory consolidation, FTS/embedding upkeep, learning synthesis, and save a reflection."""
    owner = str(owner_id or "").strip()
    if not owner:
        return {"ran": False, "reason": "empty_owner"}

    interval_hours = max(1.0, float(os.getenv("CURIE_REFLECTION_INTERVAL_HOURS", "12")))
    lock = _owner_lock(owner)
    if not lock.acquire(blocking=False):
        return {"ran": False, "reason": "in_progress"}
    try:
        if not force and not _reflection_due(owner, interval_hours=interval_hours):
            return {"ran": False, "reason": "cooldown"}
        return _run_owner_reflection_locked(owner, period=period, llm_ask=llm_ask)
    finally:
        lock.release()


def _run_owner_reflection_locked(
    owner: str,
    *,
    period: str = "daily",
    llm_ask: Callable[..., str] | None = None,
) -> dict[str, Any]:
    _LAST_ATTEMPT_AT[owner] = datetime.now(timezone.utc)

    from memory.personal_graph import PersonalMemoryGraph
    from memory.service import MemoryTier, get_memory_service

    service = get_memory_service()
    graph = PersonalMemoryGraph()

    plan = service.consolidate(owner, dry_run=False)
    sleep_stats = {"semantic_duplicates_merged": 0, "episodic_patterns_promoted": 0}
    try:
        sleep_stats = _sleep_consolidate_semantic_and_episodes(owner)
    except Exception as exc:
        logger.debug("Sleep semantic/episodic consolidation skipped: %s", exc)

    learning_stats: dict[str, Any] = {}
    try:
        from memory.learning_loop import synthesize_learning_candidates

        learning_stats = synthesize_learning_candidates(owner)
    except Exception as exc:
        logger.debug("Closed-loop learning synthesis skipped: %s", exc)

    indexed_fts = graph.backfill_owner_fts(owner)
    indexed_embeddings = 0
    try:
        indexed_embeddings = graph.backfill_owner_embeddings(owner, max_records=40)
    except Exception as exc:
        logger.debug("Reflection embedding backfill skipped: %s", exc)

    records = [r for r in service.inspect(owner) if r.active]
    episodes = [
        r for r in records if r.tier is MemoryTier.EPISODIC or r.type == "episode"
    ]
    episodes.sort(key=lambda r: r.updated_at, reverse=True)
    entities = graph.list_entities(owner, limit=12)
    threads = graph.list_threads(owner, status="active", limit=10)

    source_count = len(episodes) + len(threads) + len(entities)
    reflection = None
    if source_count > 0:
        fallback_summary, themes, open_loops = _deterministic_reflection(
            entities=entities, threads=threads, episodes=episodes
        )
        summary = _llm_reflection_summary(
            fallback_summary=fallback_summary,
            entities=entities,
            threads=threads,
            episodes=episodes,
            llm_ask=llm_ask,
        )
        if summary:
            reflection = graph.save_reflection(
                owner,
                period=period,
                summary=summary,
                themes=themes,
                open_loops=open_loops,
                source_count=source_count,
            )

    return {
        "ran": True,
        "owner_id": owner,
        "consolidation_actions": len(plan.actions),
        **sleep_stats,
        "learning_synthesis": learning_stats,
        "fts_indexed": indexed_fts,
        "embeddings_indexed": indexed_embeddings,
        "reflection_id": reflection.reflection_id if reflection else None,
        "source_count": source_count,
    }


__all__ = ["run_owner_reflection"]
