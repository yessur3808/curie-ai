"""Muse/Dot-style SQLite FTS5 indexing, entity knowledge graph, and ongoing threads.

Keeps Curie's personal memory structured, owner-scoped, and searchable in O(log N)
via SQLite FTS5 BM25 alongside persistent entities (people, places, projects)
and ongoing life/work threads with open loops across channels.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
from typing import Any, Iterable, Mapping

_SECRET_PATTERN = re.compile(
    r"\b(?:password|passcode|pin|otp|one.time code|api[_ -]?key|secret|"
    r"private[_ -]?key|seed phrase|recovery phrase|access[_ -]?token|"
    r"credit[_ -]?card|bank[_ -]?account|wallet key|financial credential)\b|"
    r"-----BEGIN [A-Z ]+PRIVATE KEY-----|"
    r"\b(?:sk|ghp|xox[baprs])[-_][A-Za-z0-9_-]{16,}\b",
    re.I,
)
_FTS_TOKEN = re.compile(r"[A-Za-z0-9]{2,}")
_ALLOWED_ENTITY_KINDS = frozenset(
    {"person", "project", "place", "organization", "topic", "device", "goal", "other"}
)
_ALLOWED_THREAD_STATUSES = frozenset({"active", "paused", "resolved", "archived"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _fts_query(raw: str) -> str:
    """Build a safe FTS5 MATCH query from arbitrary user text."""
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _FTS_TOKEN.findall(str(raw or "").casefold()):
        if match not in seen:
            seen.add(match)
            tokens.append(f'"{match}"*')
        if len(tokens) >= 12:
            break
    return " OR ".join(tokens)


def _record_body(value: Any, evidence: str = "") -> str:
    if isinstance(value, (dict, list, tuple)):
        rendered = json.dumps(value, sort_keys=True, default=str)
    else:
        rendered = str(value or "")
    parts = [rendered.strip(), str(evidence or "").strip()]
    return " ".join(p for p in parts if p)[:4000]


@dataclass(frozen=True, slots=True)
class MemoryEntity:
    entity_id: str
    owner_id: str
    kind: str
    name: str
    aliases: tuple[str, ...]
    summary: str
    attributes: Mapping[str, Any]
    mention_count: int
    last_mentioned_at: str
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "owner_id": self.owner_id,
            "kind": self.kind,
            "name": self.name,
            "aliases": list(self.aliases),
            "summary": self.summary,
            "attributes": dict(self.attributes),
            "mention_count": self.mention_count,
            "last_mentioned_at": self.last_mentioned_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class MemoryThread:
    thread_id: str
    owner_id: str
    title: str
    status: str
    summary: str
    open_loops: tuple[str, ...]
    last_active_at: str
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "thread_id": self.thread_id,
            "owner_id": self.owner_id,
            "title": self.title,
            "status": self.status,
            "summary": self.summary,
            "open_loops": list(self.open_loops),
            "last_active_at": self.last_active_at,
            "updated_at": self.updated_at,
        }


class PersonalMemoryGraph:
    """Owner-scoped SQLite FTS5 index, entity graph, and ongoing threads."""

    @staticmethod
    def _local_store():
        from memory import local_store

        return local_store

    # ── FTS5 record index ─────────────────────────────────────────────────

    def sync_record_fts(
        self,
        connection: Any,
        *,
        owner_id: str,
        record_id: str,
        subject: str,
        predicate: str,
        value: Any,
        evidence: str = "",
        active: bool = True,
    ) -> None:
        """Keep memory_records_fts synchronized inside an existing transaction."""
        try:
            connection.execute(
                "DELETE FROM memory_records_fts WHERE owner_id=? AND record_id=?",
                (str(owner_id), str(record_id)),
            )
            if active:
                connection.execute(
                    "INSERT INTO memory_records_fts(record_id, owner_id, subject, predicate, body) "
                    "VALUES(?,?,?,?,?)",
                    (
                        str(record_id),
                        str(owner_id),
                        str(subject or "")[:200],
                        str(predicate or "")[:200],
                        _record_body(value, evidence),
                    ),
                )
        except (sqlite3.Error, RuntimeError):
            # Never fail a memory write if FTS5 is absent on a stripped SQLite build.
            pass

    def backfill_owner_fts(self, owner_id: str) -> int:
        """Populate FTS5 entries for any existing SQLite memory_records rows."""
        store = self._local_store()
        indexed = 0
        with store._LOCK, store._managed_connection() as conn:
            rows = conn.execute(
                "SELECT record_id, subject, predicate, document_json, tombstone "
                "FROM memory_records WHERE owner_id=?",
                (str(owner_id),),
            ).fetchall()
            for row in rows:
                doc = json.loads(row["document_json"])
                state = str(doc.get("confirmation_state") or "confirmed")
                active = not bool(row["tombstone"]) and state not in {
                    "conflicted",
                    "invalidated",
                }
                self.sync_record_fts(
                    conn,
                    owner_id=str(owner_id),
                    record_id=str(row["record_id"]),
                    subject=str(row["subject"]),
                    predicate=str(row["predicate"]),
                    value=doc.get("value"),
                    evidence=str(doc.get("evidence") or ""),
                    active=active,
                )
                if active:
                    indexed += 1
        return indexed

    def search_fts_ids(
        self, owner_id: str, query: str, *, limit: int = 32
    ) -> list[tuple[str, float]]:
        """Return owner-scoped (record_id, bm25_score) pairs via FTS5."""
        fts_expr = _fts_query(query)
        if not fts_expr:
            return []
        store = self._local_store()
        bounded = max(1, min(int(limit), 200))
        try:
            with store._LOCK, store._managed_read_connection() as conn:
                rows = conn.execute(
                    "SELECT record_id, bm25(memory_records_fts) AS score "
                    "FROM memory_records_fts "
                    "WHERE owner_id=? AND memory_records_fts MATCH ? "
                    "ORDER BY score LIMIT ?",
                    (str(owner_id), fts_expr, bounded),
                ).fetchall()
        except (sqlite3.Error, RuntimeError):
            return []
        return [(str(row["record_id"]), float(row["score"])) for row in rows]

    # ── Entity knowledge graph ────────────────────────────────────────────

    def upsert_entity(
        self,
        owner_id: str,
        *,
        name: str,
        kind: str = "other",
        aliases: Iterable[str] = (),
        summary: str = "",
        attributes: Mapping[str, Any] | None = None,
    ) -> MemoryEntity | None:
        owner = str(owner_id).strip()
        clean_name = str(name or "").strip()[:120]
        canonical = _canonical(clean_name)
        if not owner or not canonical:
            return None
        clean_kind = str(kind or "other").strip().casefold()
        if clean_kind not in _ALLOWED_ENTITY_KINDS:
            clean_kind = "other"
        material = (
            f"{clean_name} {summary} {json.dumps(dict(attributes or {}), default=str)}"
        )
        if _SECRET_PATTERN.search(material):
            return None

        entity_id = f"ent-{hashlib.sha256(f'{owner}:{clean_kind}:{canonical}'.encode()).hexdigest()[:16]}"
        now = _now_iso()
        clean_aliases = [
            str(a).strip()[:80]
            for a in aliases
            if str(a).strip() and _canonical(str(a)) != canonical
        ]
        store = self._local_store()
        with store._LOCK, store._managed_connection() as conn:
            existing = conn.execute(
                "SELECT aliases_json, summary, attributes_json, mention_count "
                "FROM memory_entities WHERE owner_id=? AND entity_id=?",
                (owner, entity_id),
            ).fetchone()
            if existing:
                merged_aliases = list(
                    dict.fromkeys(
                        [*json.loads(existing["aliases_json"] or "[]"), *clean_aliases]
                    )
                )[:20]
                merged_attrs = {
                    **json.loads(existing["attributes_json"] or "{}"),
                    **dict(attributes or {}),
                }
                merged_summary = str(summary or existing["summary"] or "")[:400]
                mentions = int(existing["mention_count"] or 0) + 1
            else:
                merged_aliases = list(dict.fromkeys(clean_aliases))[:20]
                merged_attrs = dict(attributes or {})
                merged_summary = str(summary or "")[:400]
                mentions = 1

            conn.execute(
                "INSERT INTO memory_entities(owner_id, entity_id, kind, name, canonical_name, "
                "aliases_json, summary, attributes_json, mention_count, last_mentioned_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(owner_id, entity_id) DO UPDATE SET "
                "name=excluded.name, aliases_json=excluded.aliases_json, "
                "summary=excluded.summary, attributes_json=excluded.attributes_json, "
                "mention_count=excluded.mention_count, last_mentioned_at=excluded.last_mentioned_at, "
                "updated_at=excluded.updated_at",
                (
                    owner,
                    entity_id,
                    clean_kind,
                    clean_name,
                    canonical,
                    json.dumps(merged_aliases),
                    merged_summary,
                    json.dumps(merged_attrs, default=str),
                    mentions,
                    now,
                    now,
                ),
            )
        return MemoryEntity(
            entity_id=entity_id,
            owner_id=owner,
            kind=clean_kind,
            name=clean_name,
            aliases=tuple(merged_aliases),
            summary=merged_summary,
            attributes=merged_attrs,
            mention_count=mentions,
            last_mentioned_at=now,
            updated_at=now,
        )

    def link_entity(
        self,
        owner_id: str,
        entity_id: str,
        record_id: str,
        *,
        relation: str = "mentions",
    ) -> None:
        owner = str(owner_id).strip()
        if not owner or not entity_id or not record_id:
            return
        store = self._local_store()
        with store._LOCK, store._managed_connection() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO memory_entity_links"
                "(owner_id, entity_id, record_id, relation, created_at) VALUES(?,?,?,?,?)",
                (
                    owner,
                    str(entity_id),
                    str(record_id),
                    str(relation or "mentions")[:48],
                    _now_iso(),
                ),
            )

    def list_entities(
        self, owner_id: str, *, kind: str | None = None, limit: int = 50
    ) -> list[MemoryEntity]:
        store = self._local_store()
        bounded = max(1, min(int(limit), 200))
        with store._LOCK, store._managed_read_connection() as conn:
            if kind:
                rows = conn.execute(
                    "SELECT * FROM memory_entities WHERE owner_id=? AND kind=? "
                    "ORDER BY mention_count DESC, updated_at DESC LIMIT ?",
                    (str(owner_id), str(kind).casefold(), bounded),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memory_entities WHERE owner_id=? "
                    "ORDER BY mention_count DESC, updated_at DESC LIMIT ?",
                    (str(owner_id), bounded),
                ).fetchall()
        return [self._row_to_entity(row) for row in rows]

    def search_entities(
        self, owner_id: str, query: str, *, limit: int = 10
    ) -> list[MemoryEntity]:
        query_norm = _canonical(query)
        query_tokens = set(query_norm.split())
        if not query_tokens:
            return []
        matches: list[tuple[int, MemoryEntity]] = []
        for entity in self.list_entities(owner_id, limit=200):
            haystack_names = [entity.name, *entity.aliases]
            score = 0
            for candidate in haystack_names:
                c_norm = _canonical(candidate)
                if not c_norm:
                    continue
                if c_norm in query_norm or query_norm in c_norm:
                    score += 4
                else:
                    overlap = len(query_tokens & set(c_norm.split()))
                    score += overlap * 2
            if entity.summary:
                score += len(query_tokens & set(_canonical(entity.summary).split()))
            if score > 0:
                matches.append((score, entity))
        matches.sort(
            key=lambda item: (item[0], item[1].mention_count, item[1].updated_at),
            reverse=True,
        )
        return [item[1] for item in matches[: max(1, int(limit))]]

    def entities_for_records(
        self, owner_id: str, record_ids: Iterable[str]
    ) -> list[MemoryEntity]:
        ids = [str(rid) for rid in record_ids if str(rid)]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        store = self._local_store()
        with store._LOCK, store._managed_read_connection() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT e.* FROM memory_entities e "
                f"JOIN memory_entity_links l "
                f"  ON l.owner_id=e.owner_id AND l.entity_id=e.entity_id "
                f"WHERE e.owner_id=? AND l.record_id IN ({placeholders}) "
                f"ORDER BY e.mention_count DESC, e.updated_at DESC",
                (str(owner_id), *ids),
            ).fetchall()
        return [self._row_to_entity(row) for row in rows]

    @staticmethod
    def _row_to_entity(row: Mapping[str, Any]) -> MemoryEntity:
        return MemoryEntity(
            entity_id=str(row["entity_id"]),
            owner_id=str(row["owner_id"]),
            kind=str(row["kind"]),
            name=str(row["name"]),
            aliases=tuple(json.loads(row["aliases_json"] or "[]")),
            summary=str(row["summary"] or ""),
            attributes=dict(json.loads(row["attributes_json"] or "{}")),
            mention_count=int(row["mention_count"] or 1),
            last_mentioned_at=str(row["last_mentioned_at"]),
            updated_at=str(row["updated_at"]),
        )

    # ── Ongoing threads & open loops ──────────────────────────────────────

    def upsert_thread(
        self,
        owner_id: str,
        *,
        title: str,
        summary: str = "",
        open_loops: Iterable[str] = (),
        status: str = "active",
    ) -> MemoryThread | None:
        owner = str(owner_id).strip()
        clean_title = str(title or "").strip()[:140]
        canonical = _canonical(clean_title)
        if not owner or not canonical:
            return None
        clean_status = str(status or "active").strip().casefold()
        if clean_status not in _ALLOWED_THREAD_STATUSES:
            clean_status = "active"
        clean_loops = [
            str(loop).strip()[:200] for loop in open_loops if str(loop).strip()
        ]
        material = f"{clean_title} {summary} {' '.join(clean_loops)}"
        if _SECRET_PATTERN.search(material):
            return None

        thread_id = (
            f"thr-{hashlib.sha256(f'{owner}:{canonical}'.encode()).hexdigest()[:16]}"
        )
        now = _now_iso()
        store = self._local_store()
        with store._LOCK, store._managed_connection() as conn:
            existing = conn.execute(
                "SELECT summary, open_loops_json FROM memory_threads "
                "WHERE owner_id=? AND thread_id=?",
                (owner, thread_id),
            ).fetchone()
            if existing:
                prior_loops = json.loads(existing["open_loops_json"] or "[]")
                merged_loops = list(dict.fromkeys([*prior_loops, *clean_loops]))[:15]
                merged_summary = str(summary or existing["summary"] or "")[:500]
            else:
                merged_loops = list(dict.fromkeys(clean_loops))[:15]
                merged_summary = str(summary or "")[:500]

            conn.execute(
                "INSERT INTO memory_threads(owner_id, thread_id, title, canonical_title, "
                "status, summary, open_loops_json, last_active_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(owner_id, thread_id) DO UPDATE SET "
                "title=excluded.title, status=excluded.status, summary=excluded.summary, "
                "open_loops_json=excluded.open_loops_json, last_active_at=excluded.last_active_at, "
                "updated_at=excluded.updated_at",
                (
                    owner,
                    thread_id,
                    clean_title,
                    canonical,
                    clean_status,
                    merged_summary,
                    json.dumps(merged_loops),
                    now,
                    now,
                ),
            )
        return MemoryThread(
            thread_id=thread_id,
            owner_id=owner,
            title=clean_title,
            status=clean_status,
            summary=merged_summary,
            open_loops=tuple(merged_loops),
            last_active_at=now,
            updated_at=now,
        )

    def resolve_thread_loop(
        self, owner_id: str, thread_id: str, loop_text: str
    ) -> MemoryThread | None:
        """Remove a completed open loop from an owner's thread."""
        owner = str(owner_id).strip()
        target_norm = _canonical(loop_text)
        store = self._local_store()
        with store._LOCK, store._managed_connection() as conn:
            row = conn.execute(
                "SELECT * FROM memory_threads WHERE owner_id=? AND thread_id=?",
                (owner, str(thread_id)),
            ).fetchone()
            if not row:
                return None
            loops = [
                item
                for item in json.loads(row["open_loops_json"] or "[]")
                if _canonical(item) != target_norm
            ]
            now = _now_iso()
            conn.execute(
                "UPDATE memory_threads SET open_loops_json=?, last_active_at=?, updated_at=? "
                "WHERE owner_id=? AND thread_id=?",
                (json.dumps(loops), now, now, owner, str(thread_id)),
            )
            return MemoryThread(
                thread_id=str(row["thread_id"]),
                owner_id=owner,
                title=str(row["title"]),
                status=str(row["status"]),
                summary=str(row["summary"] or ""),
                open_loops=tuple(loops),
                last_active_at=now,
                updated_at=now,
            )

    def list_threads(
        self, owner_id: str, *, status: str | None = "active", limit: int = 20
    ) -> list[MemoryThread]:
        store = self._local_store()
        bounded = max(1, min(int(limit), 100))
        with store._LOCK, store._managed_read_connection() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM memory_threads WHERE owner_id=? AND status=? "
                    "ORDER BY last_active_at DESC LIMIT ?",
                    (str(owner_id), str(status).casefold(), bounded),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM memory_threads WHERE owner_id=? "
                    "ORDER BY last_active_at DESC LIMIT ?",
                    (str(owner_id), bounded),
                ).fetchall()
        return [
            MemoryThread(
                thread_id=str(row["thread_id"]),
                owner_id=str(row["owner_id"]),
                title=str(row["title"]),
                status=str(row["status"]),
                summary=str(row["summary"] or ""),
                open_loops=tuple(json.loads(row["open_loops_json"] or "[]")),
                last_active_at=str(row["last_active_at"]),
                updated_at=str(row["updated_at"]),
            )
            for row in rows
        ]


__all__ = ["MemoryEntity", "MemoryThread", "PersonalMemoryGraph"]
