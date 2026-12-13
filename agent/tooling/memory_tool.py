"""Read-only owner-scoped tool for searching personal memory, entities, threads, and media notes."""

from __future__ import annotations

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
        sections: list[str] = []
        if payload["active_threads"]:
            thread_lines = []
            for thr in payload["active_threads"][:6]:
                loops = [
                    str(lp).strip()
                    for lp in (thr.get("open_loops") or ())
                    if str(lp).strip()
                ]
                loop_bit = f" | open loops: {'; '.join(loops[:3])}" if loops else ""
                summary_bit = (
                    f" — {str(thr.get('summary') or '')[:140]}"
                    if thr.get("summary")
                    else ""
                )
                thread_lines.append(
                    f"- {thr.get('title', 'thread')}{summary_bit}{loop_bit}"
                )
            sections.append("Active threads & open loops:\n" + "\n".join(thread_lines))
        if payload["entities"]:
            ent_lines = [
                f"- {ent.get('name')} ({ent.get('kind', 'entity')}): {str(ent.get('summary') or '')[:140]}"
                for ent in payload["entities"][:6]
            ]
            sections.append("People, places & projects:\n" + "\n".join(ent_lines))
        if payload["core_facts"]:
            fact_lines = [
                f"- {f.get('subject')}.{f.get('predicate')}: {f.get('value')}"
                for f in payload["core_facts"][:6]
            ]
            sections.append("Core facts:\n" + "\n".join(fact_lines))
        mem_seen: set[str] = set()
        mem_lines: list[str] = []
        for item in (*payload["relevant_memories"], *payload["fulltext_matches"]):
            rid = str(item.get("record_id") or "")
            if rid and rid in mem_seen:
                continue
            if rid:
                mem_seen.add(rid)
            mem_lines.append(
                f"- [{item.get('tier', 'memory')}] {item.get('predicate')}: {str(item.get('value') or '')[:180]}"
            )
            if len(mem_lines) >= 6:
                break
        if mem_lines:
            sections.append("Matching memories:\n" + "\n".join(mem_lines))
        if payload["recent_reflections"]:
            ref_lines = [
                f"- {str(r.get('summary') or '')[:200]}"
                for r in payload["recent_reflections"][:2]
            ]
            sections.append("Recent reflections:\n" + "\n".join(ref_lines))

        summary = (
            "\n\n".join(sections)[:2400]
            if sections
            else f"No personal memory matches found for '{query}'."
        )
        return ToolResult(text=summary, data=payload, source="personal_memory")


__all__ = ["MemorySearchTool"]
