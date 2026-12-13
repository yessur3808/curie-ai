"""Read-only owner-scoped tool for searching personal memory, entities, threads, and media notes."""

from __future__ import annotations

import json
from typing import Any, Mapping

from agent.tooling.contracts import ToolContext, ToolResult


class MemorySearchTool:
    name = "memory_search"
    description = (
        "Search the owner's personal memory records, people/places/projects entities, "
        "ongoing threads, open loops, multimodal attachment notes, and recent reflections."
    )
    read_only = True

    async def execute(
        self, params: Mapping[str, Any], context: ToolContext
    ) -> ToolResult:
        query = str(params.get("query") or params.get("text") or "").strip()
        owner_id = str(context.internal_id or "").strip()
        if not owner_id:
            return ToolResult(
                text="Memory search requires an authenticated owner.",
                data={"error": "missing_owner"},
                source="personal_memory",
            )
        try:
            limit = max(1, min(12, int(params.get("limit", 6))))
        except (TypeError, ValueError):
            limit = 6

        from memory.service import get_memory_service

        service = get_memory_service()
        dossier = service.build_dossier(owner_id, query, limit=limit)
        fulltext = (
            [
                {
                    "record_id": rec.record_id,
                    "subject": rec.canonical_subject,
                    "predicate": rec.predicate,
                    "value": rec.value,
                    "tier": rec.tier.value,
                }
                for rec in service.search_fulltext(owner_id, query, limit=limit)
            ]
            if query
            else []
        )
        payload = {
            "query": query,
            "core_facts": dossier.get("core_facts", []),
            "relevant_memories": dossier.get("relevant_memories", []),
            "fulltext_matches": fulltext,
            "entities": dossier.get("mentioned_entities", []),
            "active_threads": dossier.get("active_threads", []),
            "recent_reflections": dossier.get("recent_reflections", []),
        }
        has_any = any(
            payload[k]
            for k in (
                "core_facts",
                "relevant_memories",
                "fulltext_matches",
                "entities",
                "active_threads",
                "recent_reflections",
            )
        )
        summary = (
            json.dumps(payload, ensure_ascii=False, default=str)[:3500]
            if has_any
            else f"No personal memory matches found for '{query}'."
        )
        return ToolResult(text=summary, data=payload, source="personal_memory")


__all__ = ["MemorySearchTool"]
