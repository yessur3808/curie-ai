"""Periodic memory consolidation and Dot/Muse-style episodic reflection loop.

Runs in the background on a bounded cooldown (default every 12 hours per owner)
so Curie distills recent conversations into compact themes and open loops,
expires stale temporary facts, deduplicates records, and keeps FTS5 + semantic
embedding indexes fresh without interrupting active chat.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import os
from typing import Any, Callable

logger = logging.getLogger(__name__)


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

    recent = PersonalMemoryGraph().list_reflections(owner_id, limit=1)
    if not recent:
        return True
    last = _parse_iso(recent[0].created_at)
    if last is None:
        return True
    return datetime.now(timezone.utc) - last >= timedelta(hours=interval_hours)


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
            from llm import manager as llm_manager

            llm_ask = lambda prompt: llm_manager.ask_llm(  # noqa: E731
                prompt, temperature=0.2, max_tokens=180, role="fast"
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


def run_owner_reflection(
    owner_id: str,
    *,
    force: bool = False,
    period: str = "daily",
    llm_ask: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Run memory consolidation, FTS/embedding upkeep, and save a reflection."""
    owner = str(owner_id or "").strip()
    if not owner:
        return {"ran": False, "reason": "empty_owner"}

    interval_hours = max(1.0, float(os.getenv("CURIE_REFLECTION_INTERVAL_HOURS", "12")))
    if not force and not _reflection_due(owner, interval_hours=interval_hours):
        return {"ran": False, "reason": "cooldown"}

    from memory.personal_graph import PersonalMemoryGraph
    from memory.service import MemoryTier, get_memory_service

    service = get_memory_service()
    graph = PersonalMemoryGraph()

    plan = service.consolidate(owner, dry_run=False)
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
        "fts_indexed": indexed_fts,
        "embeddings_indexed": indexed_embeddings,
        "reflection_id": reflection.reflection_id if reflection else None,
        "source_count": source_count,
    }


__all__ = ["run_owner_reflection"]
