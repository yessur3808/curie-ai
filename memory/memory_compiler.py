"""Async CPU-tier Structured Memory Compiler (Phase 3).

Runs off the main GPU critical path on ``role="fast"`` (e.g. Qwen3-4B on CPU)
inside Curie's background learning worker. Given the owner's current message
plus a compact snapshot of their active facts and open loops, it compiles a
typed ``MemoryDelta``:

- ``upsert_facts``: new or updated personal facts (multilingual, implicit,
  or nuanced updates that brittle English regexes miss)
- ``supersede_record_ids``: active memory record IDs explicitly replaced,
  contradicted, or quit by the user
- ``upsert_entities``: people (preserving honorifics like ``Dr. O'Brien``),
  places, organizations, projects, or pets
- ``add_open_loops`` / ``resolve_loops``: new or completed personal threads

Security & privacy invariants:
1. Enforces ``parse_turn_envelope`` + ``is_off_the_record`` + ``contains_secret``
   BEFORE any LLM call or storage mutation.
2. Never passes untrusted attachment payloads into the compiler prompt, blocking
   indirect prompt injection from images/PDFs/voice notes into long-term memory.
3. Validates every returned record_id/thread_id against the owner's actual
   snapshot so the model can never invent IDs or mutate another owner's records.
"""

from __future__ import annotations

from dataclasses import dataclass, replace as dc_replace
from datetime import datetime, timezone
import json
import logging
import os
import re
from typing import Any, Callable, Mapping

from agent.turn_envelope import (
    contains_secret,
    is_off_the_record,
    parse_turn_envelope,
)

logger = logging.getLogger(__name__)

_PURE_QUESTION_RE = re.compile(
    r"^\s*(?:what|who|where|when|why|how|can|could|would|will|is|are|do|does|did)\b.*\?\s*$",
    re.I,
)
_NOISE_ONLY_RE = re.compile(
    r"^\s*(?:hi|hello|hey|yo|ok|okay|thanks|thank you|got it|cool|great|nice|"
    r"sure|yes|no|yep|nope|sounds good|bye|goodbye)[!.?]*\s*$",
    re.I,
)

_ALLOWED_ENTITY_KINDS = frozenset(
    {"person", "place", "organization", "project", "pet", "device", "other"}
)
_ALLOWED_RULE_CATEGORIES = frozenset(
    {"formatting", "workflow", "reasoning", "tone", "communication", "proactive"}
)


@dataclass(frozen=True, slots=True)
class CompiledEntity:
    name: str
    kind: str = "other"
    summary: str = ""


@dataclass(frozen=True, slots=True)
class CompiledRelation:
    source: str
    relation: str
    target: str
    source_kind: str = "other"
    target_kind: str = "other"
    summary: str = ""


@dataclass(frozen=True, slots=True)
class CompiledRule:
    trigger_context: str
    instruction: str
    category: str = "workflow"


@dataclass(frozen=True, slots=True)
class CompiledLoop:
    thread_title: str
    loop_text: str


@dataclass(frozen=True, slots=True)
class ResolvedLoop:
    thread_id: str
    loop_text: str


@dataclass(frozen=True, slots=True)
class MemoryDelta:
    upsert_facts: Mapping[str, Any]
    supersede_record_ids: tuple[str, ...] = ()
    upsert_entities: tuple[CompiledEntity, ...] = ()
    add_open_loops: tuple[CompiledLoop, ...] = ()
    resolve_loops: tuple[ResolvedLoop, ...] = ()
    upsert_relations: tuple[CompiledRelation, ...] = ()
    procedural_rules: tuple[CompiledRule, ...] = ()
    compiler_error: bool = False

    @property
    def is_empty(self) -> bool:
        return not (
            self.upsert_facts
            or self.supersede_record_ids
            or self.upsert_entities
            or self.add_open_loops
            or self.resolve_loops
            or self.upsert_relations
            or self.procedural_rules
        )


def memory_compiler_enabled() -> bool:
    """Return True when the async CPU-tier memory compiler is enabled."""
    return os.getenv("CURIE_MEMORY_COMPILER_ENABLED", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def should_compile_memory(user_text: str) -> bool:
    """Fast local pre-filter skipping trivial greetings and pure questions."""
    clean = " ".join(str(user_text or "").split())
    if len(clean.split()) < 4:
        return False
    if _NOISE_ONLY_RE.match(clean):
        return False
    # Pure questions rarely declare personal updates unless they also contain
    # first-person life/update statements (e.g. "I moved to Lisbon — what's the weather?").
    if _PURE_QUESTION_RE.match(clean) and not re.search(
        r"\b(?:i|my|me|we|our|je|j'|mon|ma|mes|yo|mi|ich|mein)\b",
        clean,
        re.I,
    ):
        return False
    return True


def _snapshot_owner_state(
    owner_id: str,
    *,
    query_text: str = "",
    max_facts: int = 24,
    max_threads: int = 12,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Read hybrid semantic-relevant + recently updated active facts and open loops."""
    active_facts: list[dict[str, str]] = []
    active_threads: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    try:
        from memory.service import get_memory_service

        service = get_memory_service()
        records = [rec for rec in service.inspect(str(owner_id)) if rec.active]
        by_id = {str(rec.record_id): rec for rec in records}

        # 1. Prioritize semantically & lexically relevant active facts so older
        # facts being corrected or updated are ALWAYS visible for supersession.
        if query_text.strip() and records:
            try:
                from memory.personal_graph import PersonalMemoryGraph

                graph = PersonalMemoryGraph()
                hits = graph.hybrid_search_ids(str(owner_id), query_text, limit=14)
                for rid, _score, _src in hits:
                    rec = by_id.get(str(rid))
                    if rec is None or str(rid) in seen_ids:
                        continue
                    seen_ids.add(str(rid))
                    key_name = getattr(rec, "predicate", None) or getattr(
                        rec, "key", ""
                    )
                    active_facts.append(
                        {
                            "record_id": str(rid),
                            "key": str(key_name)[:60],
                            "value": str(rec.value)[:140],
                        }
                    )
            except Exception as exc:
                logger.debug("Memory compiler semantic snapshot fallback: %s", exc)

        # 2. Fill remaining budget with most-recently updated facts.
        records.sort(
            key=lambda r: getattr(
                r, "updated_at", datetime.min.replace(tzinfo=timezone.utc)
            ),
            reverse=True,
        )
        for rec in records:
            if len(active_facts) >= max_facts:
                break
            rid = str(rec.record_id)
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            key_name = getattr(rec, "predicate", None) or getattr(rec, "key", "")
            active_facts.append(
                {
                    "record_id": rid,
                    "key": str(key_name)[:60],
                    "value": str(rec.value)[:140],
                }
            )
    except Exception as exc:
        logger.debug("Memory compiler fact snapshot unavailable: %s", exc)

    try:
        from memory.personal_graph import PersonalMemoryGraph

        graph = PersonalMemoryGraph()
        for thr in graph.list_threads(
            str(owner_id), status="active", limit=max_threads
        ):
            active_threads.append(
                {
                    "thread_id": str(thr.thread_id),
                    "title": str(thr.title)[:100],
                    "open_loops": [str(loop)[:140] for loop in thr.open_loops[:8]],
                }
            )
    except Exception as exc:
        logger.debug("Memory compiler thread snapshot unavailable: %s", exc)

    return active_facts, active_threads


def _build_compiler_prompt(
    user_text: str,
    active_facts: list[dict[str, str]],
    active_threads: list[dict[str, Any]],
    *,
    assistant_reply: str = "",
) -> str:
    facts_json = json.dumps(active_facts, ensure_ascii=False)[:2200]
    threads_json = json.dumps(active_threads, ensure_ascii=False)[:1600]
    sanitized_msg = str(user_text or "")[:800]
    sanitized_reply = (
        " ".join(str(assistant_reply or "").split())[:320]
        if assistant_reply and not contains_secret(str(assistant_reply))
        else ""
    )
    reply_block = (
        f"Assistant reply context: {sanitized_reply}\n" if sanitized_reply else ""
    )
    return (
        "You are Curie's structured personal memory compiler. Analyze the owner's "
        "message below and emit ONLY a single JSON object representing durable "
        "personal memory updates.\n"
        "JSON schema:\n"
        "{\n"
        '  "upsert_facts": {"snake_case_key": "concise value or list of primitives"},\n'
        '  "supersede_record_ids": ["existing record_id explicitly replaced or quit"],\n'
        '  "upsert_entities": [{"name": "exact name incl. title like Dr. O\'Brien", "kind": "person|place|organization|project|pet|device|other", "summary": "brief context"}],\n'
        '  "upsert_relations": [{"source": "entity A", "relation": "snake_case_verb e.g. works_on|lives_in|partner_of", "target": "entity B", "summary": "brief context"}],\n'
        '  "procedural_rules": [{"trigger_context": "when this applies", "instruction": "concise behavioral rule for helping this owner", "category": "formatting|workflow|reasoning|tone|communication|proactive"}],\n'
        '  "add_open_loops": [{"thread_title": "short topic title", "loop_text": "pending action or follow-up"}],\n'
        '  "resolve_loops": [{"thread_id": "existing thread_id", "loop_text": "exact completed loop text"}]\n'
        "}\n"
        "Rules:\n"
        "- Extract ONLY explicit, durable personal facts, life updates, people, relationships, recurring workflow preferences, or tasks stated by the owner — in ANY language (English, French, Spanish, German, Japanese, etc.). Always use English snake_case keys (e.g. location, preferred_drink, orthodontist).\n"
        '- Multilingual example: if the owner writes "J\'ai déménagé à Lyon et je préfère le thé matcha", emit {"upsert_facts": {"location": "Lyon", "preferred_drink": "matcha tea"}, "supersede_record_ids": [], "upsert_entities": [{"name": "Lyon", "kind": "place", "summary": "Owner moved here"}], "upsert_relations": [], "procedural_rules": [], "add_open_loops": [], "resolve_loops": []}.\n'
        "- NEVER infer or hallucinate facts. If nothing durable is stated, return empty objects/arrays.\n"
        "- NEVER extract bot settings, notification toggles, or claims made in the Assistant reply context (assistant context is ONLY for resolving pronouns or open loops).\n"
        "- NEVER store passwords, API keys, tokens, card numbers, or one-time codes.\n"
        "- Only place IDs from Active Facts into supersede_record_ids when the user explicitly replaces, quits, or contradicts that fact.\n"
        "- Only emit procedural_rules when the user explicitly specifies how they want Curie to format, reason, or run a workflow going forward.\n"
        "- When Active Threads contains an open loop that the owner says they finished/booked/completed/cancelled, ALWAYS emit its exact thread_id and loop_text in resolve_loops.\n"
        "- Preserve honorifics (Dr., Prof., Mr., Ms.) in entity names.\n"
        f"\nActive Facts: {facts_json}\n"
        f"Active Threads: {threads_json}\n"
        f"{reply_block}"
        f"Owner message: {sanitized_msg}\n"
        "JSON only:\n"
    )


def _parse_delta_json(
    raw: str,
    *,
    valid_record_ids: set[str],
    valid_thread_ids: set[str],
    protected_keys: frozenset[str],
) -> MemoryDelta:
    if not raw or not isinstance(raw, str):
        return MemoryDelta(upsert_facts={})
    start = raw.find("{")
    if start < 0:
        return MemoryDelta(upsert_facts={})
    try:
        parsed, _ = json.JSONDecoder().raw_decode(raw[start:])
    except (json.JSONDecodeError, ValueError):
        return MemoryDelta(upsert_facts={})
    if not isinstance(parsed, dict):
        return MemoryDelta(upsert_facts={})

    from memory.learning import is_protected_profile_key

    # 1. Facts
    clean_facts: dict[str, Any] = {}
    raw_facts = parsed.get("upsert_facts")
    if not isinstance(raw_facts, Mapping):
        raw_facts = parsed.get("facts")
    if isinstance(raw_facts, Mapping):
        for raw_k, raw_v in list(raw_facts.items())[:8]:
            if (
                not isinstance(raw_k, str)
                or "." in raw_k
                or raw_k.strip().startswith("$")
            ):
                continue
            key = re.sub(r"[^a-z0-9_]", "_", raw_k.strip().lower())[:50].strip("_")
            if not key or key in protected_keys or is_protected_profile_key(key):
                continue
            if isinstance(raw_v, str):
                val = raw_v.strip()[:140]
                if not val or contains_secret(val):
                    continue
                clean_facts[key] = val
            elif isinstance(raw_v, (int, float, bool)):
                clean_facts[key] = raw_v
            elif isinstance(raw_v, list):
                items = [
                    str(item).strip()[:80] if isinstance(item, str) else item
                    for item in raw_v[:10]
                    if isinstance(item, (str, int, float, bool))
                    and not (isinstance(item, str) and contains_secret(item))
                ]
                if items:
                    clean_facts[key] = items

    # 2. Superseded record IDs (strictly validated against owner's snapshot)
    superseded: list[str] = []
    raw_sup = parsed.get("supersede_record_ids")
    if not isinstance(raw_sup, list):
        raw_sup = parsed.get("superseded_ids")
    if isinstance(raw_sup, list):
        for rid in raw_sup[:8]:
            srid = str(rid or "").strip()
            if srid and srid in valid_record_ids and srid not in superseded:
                superseded.append(srid)

    # 3. Entities
    entities: list[CompiledEntity] = []
    raw_entities = parsed.get("upsert_entities")
    if not isinstance(raw_entities, list):
        raw_entities = parsed.get("entities")
    if isinstance(raw_entities, list):
        for item in raw_entities[:6]:
            if not isinstance(item, Mapping):
                continue
            name = str(item.get("name") or "").strip()[:100]
            summary = str(item.get("summary") or "").strip()[:240]
            kind = str(item.get("kind") or "other").strip().casefold()
            if kind not in _ALLOWED_ENTITY_KINDS:
                kind = "other"
            if not name or contains_secret(f"{name} {summary}"):
                continue
            entities.append(CompiledEntity(name=name, kind=kind, summary=summary))

    # 4. Open loops to add
    added_loops: list[CompiledLoop] = []
    raw_add = parsed.get("add_open_loops")
    if not isinstance(raw_add, list):
        raw_add = parsed.get("open_loops")
    if isinstance(raw_add, list):
        for item in raw_add[:6]:
            if not isinstance(item, Mapping):
                continue
            title = str(item.get("thread_title") or item.get("title") or "").strip()[
                :120
            ]
            loop_text = str(item.get("loop_text") or item.get("text") or "").strip()[
                :180
            ]
            if not title or not loop_text or contains_secret(f"{title} {loop_text}"):
                continue
            added_loops.append(CompiledLoop(thread_title=title, loop_text=loop_text))

    # 5. Resolved loops (strictly validated against owner's active thread IDs)
    resolved: list[ResolvedLoop] = []
    raw_res = parsed.get("resolve_loops")
    if not isinstance(raw_res, list):
        raw_res = parsed.get("resolved_loops")
    if isinstance(raw_res, list):
        for item in raw_res[:6]:
            if not isinstance(item, Mapping):
                continue
            tid = str(item.get("thread_id") or "").strip()
            loop_text = str(item.get("loop_text") or item.get("text") or "").strip()[
                :180
            ]
            if tid and tid in valid_thread_ids and loop_text:
                resolved.append(ResolvedLoop(thread_id=tid, loop_text=loop_text))

    # 6. Relations (typed graph edges)
    relations: list[CompiledRelation] = []
    raw_rels = parsed.get("upsert_relations")
    if not isinstance(raw_rels, list):
        raw_rels = parsed.get("relations")
    if isinstance(raw_rels, list):
        for item in raw_rels[:6]:
            if not isinstance(item, Mapping):
                continue
            src = str(item.get("source") or "").strip()[:100]
            rel = re.sub(
                r"[^a-z0-9_]",
                "_",
                str(item.get("relation") or "").strip().lower(),
            )[:40].strip("_")
            tgt = str(item.get("target") or "").strip()[:100]
            summary = str(item.get("summary") or "").strip()[:200]
            src_kind = str(item.get("source_kind") or "other").strip().casefold()
            tgt_kind = str(item.get("target_kind") or "other").strip().casefold()
            if src_kind not in _ALLOWED_ENTITY_KINDS:
                src_kind = "other"
            if tgt_kind not in _ALLOWED_ENTITY_KINDS:
                tgt_kind = "other"
            if (
                not src
                or not rel
                or not tgt
                or src.casefold() == tgt.casefold()
                or contains_secret(f"{src} {rel} {tgt} {summary}")
            ):
                continue
            relations.append(
                CompiledRelation(
                    source=src,
                    relation=rel,
                    target=tgt,
                    source_kind=src_kind,
                    target_kind=tgt_kind,
                    summary=summary,
                )
            )

    # 7. Procedural rules (learned working preferences/workflows)
    rules: list[CompiledRule] = []
    raw_rules = parsed.get("procedural_rules")
    if isinstance(raw_rules, list):
        for item in raw_rules[:4]:
            if not isinstance(item, Mapping):
                continue
            trigger = str(item.get("trigger_context") or "").strip()[:140]
            instruction = str(item.get("instruction") or "").strip()[:240]
            category = str(item.get("category") or "workflow").strip().casefold()
            if category not in _ALLOWED_RULE_CATEGORIES:
                category = "workflow"
            if (
                not trigger
                or not instruction
                or contains_secret(f"{trigger} {instruction}")
            ):
                continue
            rules.append(
                CompiledRule(
                    trigger_context=trigger,
                    instruction=instruction,
                    category=category,
                )
            )

    return MemoryDelta(
        upsert_facts=clean_facts,
        supersede_record_ids=tuple(superseded),
        upsert_entities=tuple(entities),
        add_open_loops=tuple(added_loops),
        resolve_loops=tuple(resolved),
        upsert_relations=tuple(relations),
        procedural_rules=tuple(rules),
    )


def compile_memory_delta(
    owner_id: str,
    user_message: str,
    assistant_reply: str = "",
    *,
    llm_ask: Callable[..., str] | None = None,
) -> MemoryDelta:
    """Compile a typed ``MemoryDelta`` on the background cognitive plane."""
    if not owner_id or not user_message:
        return MemoryDelta(upsert_facts={})

    envelope = parse_turn_envelope(user_message)
    user_text = envelope.user_text
    if (
        not user_text
        or is_off_the_record(user_text)
        or contains_secret(user_text)
        or contains_secret(user_message)
    ):
        return MemoryDelta(upsert_facts={})

    if not should_compile_memory(user_text):
        return MemoryDelta(upsert_facts={})

    active_facts, active_threads = _snapshot_owner_state(
        str(owner_id), query_text=user_text
    )
    prompt_text = _build_compiler_prompt(
        user_text,
        active_facts,
        active_threads,
        assistant_reply=assistant_reply,
    )

    try:
        if llm_ask is not None:
            raw = llm_ask(prompt_text)
        else:
            from llm.accelerators import ask_background_llm

            raw = ask_background_llm(
                prompt_text,
                temperature=0.1,
                max_tokens=420,
                owner_scope=str(owner_id),
                json_output=True,
            )
    except Exception as exc:
        logger.debug("Memory compiler inference skipped: %s", exc)
        return MemoryDelta(upsert_facts={}, compiler_error=True)

    from memory.learning import _PROTECTED_KEYS

    return _parse_delta_json(
        raw,
        valid_record_ids={f["record_id"] for f in active_facts},
        valid_thread_ids={t["thread_id"] for t in active_threads},
        protected_keys=_PROTECTED_KEYS,
    )


def apply_memory_delta(
    owner_id: str,
    delta: MemoryDelta,
    *,
    evidence: str = "",
    source_message_id: str = "",
    source_channel: str = "unknown",
) -> dict[str, int]:
    """Deterministically apply a compiled ``MemoryDelta`` to Curie's memory stores."""
    counts = {
        "superseded": 0,
        "facts_upserted": 0,
        "entities_upserted": 0,
        "relations_upserted": 0,
        "rules_upserted": 0,
        "loops_added": 0,
        "loops_resolved": 0,
    }
    if not owner_id or delta.is_empty:
        return counts

    owner = str(owner_id)
    now = datetime.now(timezone.utc)

    # 1. Bi-temporal supersession: close valid_until so historical timeline is preserved
    if delta.supersede_record_ids:
        try:
            from memory.service import ConfirmationState, get_memory_service

            service = get_memory_service()
            target_ids = set(delta.supersede_record_ids)
            for rec in service.inspect(owner):
                if rec.active and str(rec.record_id) in target_ids:
                    service.repository.upsert(
                        dc_replace(
                            rec,
                            updated_at=now,
                            valid_until=now,
                            confirmation_state=ConfirmationState.INVALIDATED,
                            tombstone=True,
                        )
                    )
                    counts["superseded"] += 1
        except Exception as exc:
            logger.debug("Memory compiler supersession skipped: %s", exc)

    # 2. Upsert compiled facts
    if delta.upsert_facts:
        try:
            from memory.adaptive import record_memories
            from memory.learning import _filter_facts
            from memory.users import UserManager

            existing = UserManager.get_user_profile(owner) or {}
            filtered = _filter_facts(existing, dict(delta.upsert_facts))
            if filtered:
                fact_source = (
                    "explicit_correction"
                    if delta.supersede_record_ids
                    else "explicit_user_statement"
                )
                record_memories(
                    owner,
                    filtered,
                    evidence=evidence[:500],
                    source=fact_source,
                    source_message_id=source_message_id,
                    source_channel=source_channel,
                )
                counts["facts_upserted"] = len(filtered)
        except Exception as exc:
            logger.debug("Memory compiler fact upsert skipped: %s", exc)

    # 3. Upsert entities, relations, and threads/open loops
    if (
        delta.upsert_entities
        or delta.upsert_relations
        or delta.add_open_loops
        or delta.resolve_loops
    ):
        try:
            from memory.personal_graph import PersonalMemoryGraph

            graph = PersonalMemoryGraph()
            for ent in delta.upsert_entities:
                if graph.upsert_entity(
                    owner, name=ent.name, kind=ent.kind, summary=ent.summary
                ):
                    counts["entities_upserted"] += 1
            for rel in delta.upsert_relations:
                upsert_rel = getattr(graph, "upsert_relation", None)
                if callable(upsert_rel) and upsert_rel(
                    owner,
                    rel.source,
                    rel.relation,
                    rel.target,
                    summary=rel.summary,
                    source_kind=rel.source_kind,
                    target_kind=rel.target_kind,
                ):
                    counts["relations_upserted"] += 1
            for loop in delta.add_open_loops:
                if graph.upsert_thread(
                    owner,
                    title=loop.thread_title,
                    open_loops=[loop.loop_text],
                ):
                    counts["loops_added"] += 1
            for res in delta.resolve_loops:
                if graph.resolve_thread_loop(owner, res.thread_id, res.loop_text):
                    counts["loops_resolved"] += 1
        except Exception as exc:
            logger.debug("Memory compiler graph update skipped: %s", exc)

    # 4. Upsert procedural working preferences / playbooks
    if delta.procedural_rules:
        try:
            from memory.procedural_playbooks import upsert_playbook

            for rule in delta.procedural_rules:
                if upsert_playbook(
                    owner,
                    trigger_context=rule.trigger_context,
                    instruction=rule.instruction,
                    category=rule.category,
                    source="memory_compiler",
                    evidence=evidence[:240],
                ):
                    counts["rules_upserted"] += 1
        except Exception as exc:
            logger.debug("Memory compiler procedural rule skipped: %s", exc)

    return counts


def compile_and_apply_memory_delta(
    owner_id: str,
    user_message: str,
    assistant_reply: str = "",
    *,
    source_message_id: str = "",
    source_channel: str = "unknown",
    llm_ask: Callable[..., str] | None = None,
) -> dict[str, int]:
    """End-to-end compile + apply helper invoked from background learning."""
    delta = compile_memory_delta(
        owner_id, user_message, assistant_reply, llm_ask=llm_ask
    )
    if delta.is_empty:
        return {
            "superseded": 0,
            "facts_upserted": 0,
            "entities_upserted": 0,
            "relations_upserted": 0,
            "rules_upserted": 0,
            "loops_added": 0,
            "loops_resolved": 0,
            **({"compiler_error": 1} if delta.compiler_error else {}),
        }
    envelope = parse_turn_envelope(user_message)
    return apply_memory_delta(
        owner_id,
        delta,
        evidence=envelope.user_text,
        source_message_id=source_message_id,
        source_channel=source_channel,
    )


__all__ = [
    "CompiledEntity",
    "CompiledLoop",
    "CompiledRelation",
    "CompiledRule",
    "MemoryDelta",
    "ResolvedLoop",
    "apply_memory_delta",
    "compile_and_apply_memory_delta",
    "compile_memory_delta",
    "memory_compiler_enabled",
    "should_compile_memory",
]
