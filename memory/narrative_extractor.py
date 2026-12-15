"""Async narrative, entity, thread, and open-loop extraction for personal memory.

Captures the implicit personal context that flat regex key-value extractors miss:
- People & relationships ("my sister Maya", "met with Alex")
- Places & travel arcs ("moving to Austin", "flying to Tokyo")
- Ongoing projects & commitments ("working on the server migration")
- Open loops & deadlines ("need to decide on the lease by Friday")
- Loop resolutions ("finished the server migration", "renewed the lease")

A fast, zero-latency deterministic extractor runs on every qualifying turn,
optionally augmented by a bounded fast-model JSON pass when enabled.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Callable, Mapping

logger = logging.getLogger(__name__)

_MIN_WORDS = 3

_PERSON_NAME = (
    r"(?:(?:Dr|Prof|Mr|Mrs|Ms)\.?\s+)?" r"[A-Z][a-z]{1,24}(?:\s+[A-Z][a-z]{1,24})?"
)
_RELATION_PERSON = re.compile(
    r"\bmy\s+(sister|brother|wife|husband|partner|girlfriend|boyfriend|mom|mother|"
    r"dad|father|boss|manager|mentor|colleague|coworker|teammate|classmate|friend|"
    r"buddy|pal|bestie|mate|roommate|neighbor|neighbour|doctor|dentist|therapist|"
    r"lawyer|attorney|accountant|vet|trainer|physio|optometrist|coach|advisor|"
    r"client|son|daughter|cousin|aunt|uncle)"
    r"(?:\s+(?:appointment\s+is\s+with|is|to))?\s+"
    f"({_PERSON_NAME})",
)
_SOCIAL_PERSON = re.compile(
    r"\b(?:called|texted|emailed|messaged|met(?:\s+with)?|saw|visiting|meeting|"
    r"lunch with|dinner with|breakfast with|coffee with|ramen with|drinks with|"
    r"talked to|spoke with|catching up with|hanging out with|climbing with|"
    r"pairing with|working with|grabbed\s+[a-z]+\s+with|appointment\s+with|"
    r"recommended by|suggested by|sent by|shared by)\s+"
    f"({_PERSON_NAME})",
)
_SWITCHED_PROVIDER = re.compile(
    r"(?i:\bswitched\s+my\s+(doctor|dentist|therapist|lawyer|trainer|vet|coach|advisor)\s+to\s+)"
    f"({_PERSON_NAME})"
    r"(?i:\s+(?:on|next|this)\s+[A-Za-z0-9 ]{2,25})?",
)
_PLACE_MENTION = re.compile(
    r"\b(?:moved to|moving to|flying to|trip to|travell?ing to|visiting|vacation in|"
    r"living in|based in|headed to|going to)\s+"
    r"([A-Z][a-zA-Z]{2,24}(?:\s+[A-Z][a-zA-Z]{2,24})?)",
)
_PROJECT_MENTION = re.compile(
    r"\b(?:working on|building|launching|shipping|migrating|debugging|planning|designing|"
    r"preparing for|training for)\s+(?:(?:my|our|the|a|an)\s+)?"
    r"([a-zA-Z0-9][a-zA-Z0-9 _-]{2,55}?)(?:[.!?,;]|\s+(?:and|but|so|because|before|by|for|with|this|next|today|tomorrow)\b|$)",
    re.I,
)
_LEADING_PREPOSITION = re.compile(
    r"^(?:with|for|on|in|to|at|by|about|from|into|of|my|our|your|his|her|their)\b",
    re.I,
)
_OPEN_LOOP_CUE = re.compile(
    r"\b(?:need to|have to|gotta|must|plan to|planning to|trying to|"
    r"haven't yet|still need to|still gotta|don't forget to|remember to|"
    r"waiting on|waiting for|follow up (?:with|on)|decide (?:on|about|whether)|"
    r"figure out whether|prepare for|"
    r"appointment (?:on|with|for)|interview (?:on|with|for)|deadline (?:is|on|for))\s+"
    r"([^.!?\n]{4,140})",
    re.I,
)
_COMPOUND_LOOP_SPLIT = re.compile(
    r"(?:,\s*(?:and\s+)?|\s+and\s+)(?=(?:book|renew|call|email|text|pay|buy|finish|submit|check|"
    r"schedule|decide|fix|send|pick\s+up|order|cancel|confirm|update|review|"
    r"prepare|grab|get|set\s+up|talk\s+to|meet|write|clean|pack|apply|"
    r"compare|research|look\s+into|plan|finalize|follow\s+up|ask|tell|bring|"
    r"return|file|register|sign|sort|organize|verify|test|deploy|migrate|"
    r"refactor|debug|build|ship|sync|upload|download|backup|replace|install|"
    r"benchmark|profile|audit|upgrade)\b)",
    re.I,
)
_SLANG_AND_TIME_TAIL = re.compile(
    r"(?:\s*,\s*(?:kinda|kind of|sorta|honestly|lowkey|stressing|worried|tbh|ngl).*$|"
    r"\s+\b(?:all week|this week|all day|lately|recently|ngl|tbh|rn|fr|lol|haha|btw|imo)\b.*$)",
    re.I,
)
_RESOLUTION_CUE = re.compile(
    r"\b(?:finished|completed|done with|wrapped up|resolved|settled|renewed|"
    r"submitted|shipped|booked|canceled|cancelled|decided on|sorted out|took care of)\s+"
    r"(?:the|my|our|that)?\s*([^.!?\n]{3,100})",
    re.I,
)

_STOP_NAMES = frozenset(
    {
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "january",
        "february",
        "march",
        "april",
        "may",
        "june",
        "july",
        "august",
        "september",
        "october",
        "november",
        "december",
        "curie",
        "today",
        "tomorrow",
        "yesterday",
        "morning",
        "evening",
        "night",
        "tonight",
        "weekend",
        "work",
        "home",
        "office",
        "school",
        "gym",
        "bed",
        "sleep",
        "lunch",
        "dinner",
        "breakfast",
        "coffee",
        "python",
        "rust",
        "sqlite",
        "postgres",
        "postgresql",
        "docker",
        "linux",
        "redis",
        "mongodb",
        "vulkan",
        "react",
        "node",
        "typescript",
        "javascript",
        "java",
        "golang",
        "kubernetes",
        "nginx",
        "github",
        "git",
        "telegram",
        "whatsapp",
        "signal",
        "slack",
        "discord",
    }
)
_GENERIC_PROJECTS = frozenset(
    {
        "it",
        "this",
        "that",
        "something",
        "things",
        "stuff",
        "nothing",
        "anything",
        "everything",
        "a lot",
        "some work",
        "work",
        "the issue",
        "a bug",
        "my day",
        "night",
        "morning",
        "evening",
        "afternoon",
        "today",
        "tomorrow",
        "week",
        "weekend",
    }
)

_NARRATIVE_LLM_PROMPT = """\
Extract durable personal context from this conversation turn for a private personal memory graph.
Return ONLY a single JSON object with these keys:
- "entities": list of {"name": str, "kind": "person"|"project"|"place"|"organization"|"goal"|"topic", "summary": str}
- "threads": list of {"title": str, "summary": str, "open_loops": [str], "resolved_loops": [str]}
- "mood_note": optional brief string if the user shared an emotional arc or stress/win, else ""

Rules:
- Only extract concrete details explicitly present in the user's message.
- Never invent people, dates, or motives. Never store passwords, tokens, keys, or secrets.
- Return empty lists when the message is a simple command, trivia question, or small talk.

User message:
\"\"\"__USER_MESSAGE__\"\"\"
"""


def _clean_phrase(raw: str, max_len: int = 120) -> str:
    cleaned = re.sub(r"\s+", " ", str(raw or "")).strip(" \t\r\n.,;:!?-\"'")
    return cleaned[:max_len]


def _canonical_tokens(value: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]{2,}", str(value or "").casefold()))


def extract_narrative_deterministic(user_message: str) -> dict[str, Any]:
    """Extract entities, threads, open loops, and resolutions without an LLM call."""
    text = str(user_message or "").strip()
    if len(text.split()) < _MIN_WORDS:
        return {"entities": [], "threads": [], "resolved_cues": []}

    entities: list[dict[str, Any]] = []
    seen_entities: set[tuple[str, str]] = set()

    def _add_entity(name: str, kind: str, summary: str = "", attrs: dict | None = None):
        clean = _clean_phrase(name, 80)
        if not clean or clean.casefold() in _STOP_NAMES or len(clean) < 2:
            return
        key = (kind, clean.casefold())
        if key in seen_entities:
            return
        seen_entities.add(key)
        entities.append(
            {
                "name": clean,
                "kind": kind,
                "summary": _clean_phrase(summary, 220),
                "attributes": attrs or {},
            }
        )

    for match in _RELATION_PERSON.finditer(text):
        relation = match.group(1).strip().casefold()
        person = match.group(2).strip()
        _add_entity(
            person,
            "person",
            summary=f"User's {relation} ({text[:160]})",
            attrs={"relationship": relation},
        )

    for match in _SWITCHED_PROVIDER.finditer(text):
        relation = match.group(1).strip().casefold()
        person = match.group(2).strip()
        _add_entity(
            person,
            "person",
            summary=f"User's current {relation} ({text[:160]})",
            attrs={"relationship": relation},
        )

    for match in _SOCIAL_PERSON.finditer(text):
        person = match.group(1).strip()
        _add_entity(person, "person", summary=text[:180])

    for match in _PLACE_MENTION.finditer(text):
        place = match.group(1).strip()
        _add_entity(place, "place", summary=text[:180])

    threads: list[dict[str, Any]] = []
    seen_threads: set[str] = set()

    for clause in re.split(r"(?<=[.!?])\s+|\n+", text):
        stripped_proj_clause = clause.strip()
        if not stripped_proj_clause or stripped_proj_clause.endswith("?"):
            continue
        for match in _PROJECT_MENTION.finditer(stripped_proj_clause):
            project = _clean_phrase(_SLANG_AND_TIME_TAIL.sub("", match.group(1)), 80)
            if (
                not project
                or project.casefold() in _GENERIC_PROJECTS
                or _LEADING_PREPOSITION.search(project)
                or len(project) < 4
            ):
                continue
            _add_entity(project, "project", summary=text[:180])
            if project.casefold() not in seen_threads:
                seen_threads.add(project.casefold())
                threads.append(
                    {
                        "title": project,
                        "summary": text[:240],
                        "open_loops": [],
                        "resolved_loops": [],
                    }
                )

    open_loops: list[str] = []
    # Split into sentence clauses so questions ("should I crash early?") are never
    # misclassified as personal commitments/open loops.
    for clause in re.split(r"(?<=[.!?])\s+|\n+", text):
        stripped_clause = clause.strip()
        if not stripped_clause or stripped_clause.endswith("?"):
            continue
        if re.search(
            r"^\s*(?:should|could|would|can|do|did|am|are|is)\s+(?:i|we|you)\b",
            stripped_clause,
            re.I,
        ):
            continue
        for match in _OPEN_LOOP_CUE.finditer(stripped_clause):
            parts = _COMPOUND_LOOP_SPLIT.split(match.group(0))
            for part in parts:
                cleaned_part = _SLANG_AND_TIME_TAIL.sub("", part)
                loop = _clean_phrase(cleaned_part, 140)
                if len(loop.split()) >= 3 and loop not in open_loops:
                    open_loops.append(loop)

    for match in _SWITCHED_PROVIDER.finditer(text):
        loop = _clean_phrase(match.group(0), 140)
        if loop and loop not in open_loops:
            open_loops.append(loop)

    if open_loops:
        if threads:
            threads[0]["open_loops"] = list(
                dict.fromkeys([*threads[0]["open_loops"], *open_loops])
            )
        else:
            # Anchor standalone commitment/open loop onto a concise thread title.
            anchor_title = _clean_phrase(open_loops[0], 70)
            threads.append(
                {
                    "title": anchor_title,
                    "summary": text[:240],
                    "open_loops": open_loops,
                    "resolved_loops": [],
                }
            )

    resolved_cues: list[str] = []
    for match in _RESOLUTION_CUE.finditer(text):
        phrase = _clean_phrase(match.group(1), 100)
        if len(phrase) >= 3:
            resolved_cues.append(phrase)

    return {
        "entities": entities[:8],
        "threads": threads[:4],
        "resolved_cues": resolved_cues[:4],
    }


def _extract_narrative_via_llm(
    user_message: str, *, ask: Callable[..., str] | None = None
) -> dict[str, Any]:
    """Optional fast-tier LLM extraction for richer implicit narrative capture."""
    if len(str(user_message or "").split()) < 6:
        return {}
    if ask is None:
        if os.getenv("CURIE_NARRATIVE_LLM_EXTRACTION", "false").strip().lower() not in {
            "1",
            "true",
            "yes",
            "on",
        }:
            return {}
        try:
            from llm import manager as llm_manager
            from llm.chat_prompt import ChatPrompt

            prompt_text = _NARRATIVE_LLM_PROMPT.replace(
                "__USER_MESSAGE__",
                str(user_message)[:700].replace('"""', "'''"),
            )
            prompt = ChatPrompt(
                prompt_text,
                [{"role": "user", "content": prompt_text}],
                json_output=True,
            )
            raw = llm_manager.ask_llm(
                prompt,
                temperature=0.1,
                max_tokens=280,
                role="fast",
            )
        except Exception as exc:
            logger.debug("LLM narrative extraction unavailable: %s", exc)
            return {}
    else:
        prompt_text = _NARRATIVE_LLM_PROMPT.replace(
            "__USER_MESSAGE__",
            str(user_message)[:700].replace('"""', "'''"),
        )
        raw = ask(prompt_text)

    if not raw or not isinstance(raw, str) or raw.startswith("[Error"):
        return {}
    start = raw.find("{")
    if start < 0:
        return {}
    try:
        parsed, _ = json.JSONDecoder().raw_decode(raw[start:])
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, ValueError):
        return {}


_RELATION_PATTERNS: tuple[tuple[re.Pattern[str], str, str, str], ...] = (
    (
        re.compile(
            r"\b(?P<src>(?:(?:Dr|Prof|Mr|Ms|Mrs)\.\s+)?[A-Z][a-z']+(?:\s+[A-Z][a-z']+)?)\s+"
            r"(?:works?\s+on|is\s+leading|leads?|is\s+building|runs?)\s+"
            r"(?P<tgt>[A-Z][A-Za-z0-9'\- ]{2,45})(?=[.,;!?]|$)",
        ),
        "works_on",
        "person",
        "project",
    ),
    (
        re.compile(
            r"\b(?P<src>(?:(?:Dr|Prof|Mr|Ms|Mrs)\.\s+)?[A-Z][a-z']+(?:\s+[A-Z][a-z']+)?)\s+"
            r"(?:lives?\s+in|moved\s+to|is\s+based\s+in)\s+"
            r"(?P<tgt>[A-Z][A-Za-z'\- ]{2,40})(?=[.,;!?]|$)",
        ),
        "lives_in",
        "person",
        "place",
    ),
    (
        re.compile(
            r"\b(?P<src>(?:(?:Dr|Prof|Mr|Ms|Mrs)\.\s+)?[A-Z][a-z']+(?:\s+[A-Z][a-z']+)?)\s+"
            r"is\s+my\s+(?P<role>wife|husband|partner|sister|brother|mother|mom|father|dad|"
            r"friend|boss|manager|mentor|dentist|doctor|therapist|trainer|coworker|colleague)\b",
            re.I,
        ),
        "role_of_owner",
        "person",
        "person",
    ),
)


def _extract_relations_deterministic(text: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for pattern, rel, src_kind, tgt_kind in _RELATION_PATTERNS:
        for m in pattern.finditer(text):
            src = _clean_phrase(m.group("src"), 80)
            if rel == "role_of_owner":
                role = str(m.group("role")).strip().casefold()
                tgt = "Owner"
                rel_name = f"is_{role}_of"
            else:
                tgt = _clean_phrase(m.group("tgt"), 80)
                rel_name = rel
            key = (src.casefold(), rel_name, tgt.casefold())
            if not src or not tgt or src.casefold() == tgt.casefold() or key in seen:
                continue
            seen.add(key)
            found.append(
                {
                    "source": src,
                    "relation": rel_name,
                    "target": tgt,
                    "source_kind": src_kind,
                    "target_kind": tgt_kind,
                    "summary": _clean_phrase(m.group(0), 180),
                }
            )
    return found[:6]


def extract_and_persist_narrative(
    internal_id: str,
    user_message: str,
    assistant_reply: str = "",  # noqa: ARG001
    *,
    source_channel: str = "unknown",
    source_message_id: str = "",
    history: Any = None,  # noqa: ARG001
    llm_ask: Callable[..., str] | None = None,
) -> dict[str, Any]:
    """Extract entities, threads, open loops, and resolutions into PersonalMemoryGraph."""
    owner = str(internal_id or "").strip()
    text = str(user_message or "").strip()
    if not owner or not text:
        return {"entities": 0, "threads": 0, "resolved": 0}

    from memory.adaptive import _DO_NOT_REMEMBER, _SENSITIVE
    from memory.personal_graph import PersonalMemoryGraph

    if _DO_NOT_REMEMBER.search(text) or _SENSITIVE.search(text):
        return {"entities": 0, "threads": 0, "resolved": 0}

    det = extract_narrative_deterministic(text)
    llm_data = _extract_narrative_via_llm(text, ask=llm_ask)

    entities: list[dict[str, Any]] = list(det["entities"])
    threads: list[dict[str, Any]] = list(det["threads"])
    resolved_cues: list[str] = list(det["resolved_cues"])

    for item in llm_data.get("entities") or ():
        if isinstance(item, Mapping) and item.get("name"):
            entities.append(
                {
                    "name": _clean_phrase(str(item.get("name")), 80),
                    "kind": str(item.get("kind") or "other"),
                    "summary": _clean_phrase(str(item.get("summary") or ""), 220),
                    "attributes": (
                        dict(item["attributes"])
                        if isinstance(item.get("attributes"), Mapping)
                        else {}
                    ),
                }
            )
    for item in llm_data.get("threads") or ():
        if isinstance(item, Mapping) and item.get("title"):
            threads.append(
                {
                    "title": _clean_phrase(str(item.get("title")), 100),
                    "summary": _clean_phrase(str(item.get("summary") or ""), 300),
                    "open_loops": [
                        _clean_phrase(str(lp), 160)
                        for lp in (item.get("open_loops") or ())
                        if str(lp).strip()
                    ],
                    "resolved_loops": [
                        _clean_phrase(str(lp), 160)
                        for lp in (item.get("resolved_loops") or ())
                        if str(lp).strip()
                    ],
                }
            )

    graph = PersonalMemoryGraph()
    entity_count = 0
    relation_count = 0
    thread_count = 0
    resolved_count = 0

    record_id_hint = f"msg-{source_message_id}" if source_message_id else ""
    for ent in entities[:10]:
        saved = graph.upsert_entity(
            owner,
            name=ent["name"],
            kind=ent.get("kind", "other"),
            summary=ent.get("summary", ""),
            attributes={
                **dict(ent.get("attributes") or {}),
                "last_channel": str(source_channel or "unknown")[:32],
            },
        )
        if saved is not None:
            entity_count += 1
            if record_id_hint:
                graph.link_entity(owner, saved.entity_id, record_id_hint)

    for rel in _extract_relations_deterministic(text):
        saved_rel = graph.upsert_relation(
            owner,
            rel["source"],
            rel["relation"],
            rel["target"],
            summary=rel.get("summary", ""),
            source_kind=rel.get("source_kind", "other"),
            target_kind=rel.get("target_kind", "other"),
        )
        if saved_rel is not None:
            relation_count += 1

    for thr in threads[:5]:
        saved_thr = graph.upsert_thread(
            owner,
            title=thr["title"],
            summary=thr.get("summary", ""),
            open_loops=thr.get("open_loops", ()),
            status="active",
        )
        if saved_thr is not None:
            thread_count += 1
            for resolved_loop in thr.get("resolved_loops") or ():
                graph.resolve_thread_loop(owner, saved_thr.thread_id, resolved_loop)
                resolved_count += 1

    # Match natural completion cues ("finished the server migration") against active threads.
    if resolved_cues:
        active_threads = graph.list_threads(owner, status="active", limit=25)
        for cue in resolved_cues:
            cue_tokens = _canonical_tokens(cue)
            if not cue_tokens:
                continue
            for thread in active_threads:
                for loop in thread.open_loops:
                    loop_tokens = _canonical_tokens(loop)
                    overlap = len(cue_tokens & loop_tokens)
                    if overlap >= max(1, min(2, len(cue_tokens))):
                        updated = graph.resolve_thread_loop(
                            owner, thread.thread_id, loop
                        )
                        resolved_count += 1
                        if updated is not None and not updated.open_loops:
                            # If the thread title itself matches the completion cue, resolve it.
                            if len(cue_tokens & _canonical_tokens(thread.title)) >= 1:
                                graph.set_thread_status(
                                    owner, thread.thread_id, "resolved"
                                )
                title_tokens = _canonical_tokens(thread.title)
                if not thread.open_loops and len(cue_tokens & title_tokens) >= max(
                    1, min(2, len(title_tokens))
                ):
                    graph.set_thread_status(owner, thread.thread_id, "resolved")
                    resolved_count += 1

    return {
        "entities": entity_count,
        "relations": relation_count,
        "threads": thread_count,
        "resolved": resolved_count,
    }


__all__ = ["extract_and_persist_narrative", "extract_narrative_deterministic"]
