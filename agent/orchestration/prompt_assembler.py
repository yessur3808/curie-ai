"""Prefix-cache-friendly PromptAssembler for dynamic cognitive turn context.

Separates Curie's immutable static system prefix (persona, policies, tool
guidelines — cached by llama.cpp's LlamaRAMCache across turns) from per-turn
dynamic cognitive additions (procedural playbooks, 1-hop knowledge-graph
relations, and spaced-retrieval salience reinforcement).
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
from typing import Any, Mapping, Sequence

logger = logging.getLogger(__name__)

DYNAMIC_SUFFIX_MARKER = "\n[PERSONALITY STATE]"


@dataclass(frozen=True, slots=True)
class CognitivePromptContext:
    lines: tuple[str, ...] = ()
    playbook_ids: tuple[str, ...] = ()
    relations_included: int = 0
    salience_reinforced: int = 0


def split_prefix_and_suffix(system_prompt: str) -> tuple[str, str]:
    """Split a rendered system prompt into its cacheable static prefix and dynamic suffix."""
    text = str(system_prompt or "")
    if DYNAMIC_SUFFIX_MARKER in text:
        prefix, tail = text.split(DYNAMIC_SUFFIX_MARKER, 1)
        return prefix, DYNAMIC_SUFFIX_MARKER + tail
    return text, ""


def prefix_cache_fingerprint(system_prompt: str) -> str:
    """Return a short SHA-256 fingerprint of the static KV-cacheable prefix."""
    prefix, _ = split_prefix_and_suffix(system_prompt)
    return hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:16]


def assemble_dynamic_cognitive_context(
    owner_id: str,
    user_text: str,
    *,
    adaptive_memories: Sequence[Mapping[str, Any]] = (),
    max_playbooks: int = 3,
    max_relations: int = 6,
) -> CognitivePromptContext:
    """Gather procedural playbooks + 1-hop graph relations and reinforce salience."""
    owner = str(owner_id or "").strip()
    query = str(user_text or "").strip()
    if not owner:
        return CognitivePromptContext()

    lines: list[str] = []
    playbook_ids: list[str] = []
    relations_included = 0
    salience_reinforced = 0

    # 1. Reinforce Ebbinghaus spaced-retrieval salience for memories actually recalled
    recalled_ids = [
        str(m.get("id") or m.get("record_id") or "")
        for m in adaptive_memories
        if isinstance(m, Mapping) and (m.get("id") or m.get("record_id"))
    ]
    if recalled_ids:
        try:
            from memory.personal_graph import PersonalMemoryGraph

            salience_reinforced = PersonalMemoryGraph().reinforce_salience(
                owner, recalled_ids
            )
        except Exception as exc:
            logger.debug("Salience reinforcement skipped: %s", exc)

    # 2. Retrieve matching learned Procedural Playbooks for this owner & turn
    try:
        from memory.procedural_playbooks import (
            format_playbooks_for_prompt,
            retrieve_playbooks,
        )

        playbooks = retrieve_playbooks(owner, query, limit=max_playbooks, touch=True)
        if playbooks:
            playbook_ids = [pb.playbook_id for pb in playbooks]
            rendered = format_playbooks_for_prompt(playbooks)
            if rendered:
                lines.append("\n[LEARNED WORKING PREFERENCES]")
                lines.append(rendered)
                lines.append(
                    "- Apply these owner-specific formatting/workflow habits naturally "
                    "without mentioning them unless asked."
                )
    except Exception as exc:
        logger.debug("Procedural playbook assembly skipped: %s", exc)

    # 3. 1-hop Relational Knowledge Graph neighborhood for mentioned entities
    if query:
        try:
            from memory.personal_graph import PersonalMemoryGraph

            graph = PersonalMemoryGraph()
            matched_entities = graph.search_entities(owner, query, limit=4)
            if matched_entities:
                relations = graph.relations_for_entities(
                    owner,
                    [e.entity_id for e in matched_entities],
                    limit=max_relations,
                )
                if relations:
                    lines.append("\n[RELATIONAL CONTEXT]")
                    for rel in relations:
                        rel_label = rel.relation.replace("_", " ")
                        extra = f" ({rel.summary})" if rel.summary else ""
                        lines.append(
                            f"- {rel.source_name} {rel_label} {rel.target_name}{extra}"
                        )
                        relations_included += 1
                    lines.append(
                        "- Reference these relationships only when relevant to the current turn."
                    )
        except Exception as exc:
            logger.debug("Relational context assembly skipped: %s", exc)

    return CognitivePromptContext(
        lines=tuple(lines),
        playbook_ids=tuple(playbook_ids),
        relations_included=relations_included,
        salience_reinforced=salience_reinforced,
    )


__all__ = [
    "CognitivePromptContext",
    "DYNAMIC_SUFFIX_MARKER",
    "assemble_dynamic_cognitive_context",
    "prefix_cache_fingerprint",
    "split_prefix_and_suffix",
]
