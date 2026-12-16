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


def embedding_body_for_record(
    subject: str, predicate: str, value: Any, evidence: str = ""
) -> str:
    """Canonical embedding text shared by MemoryService and PersonalMemoryGraph."""
    return " ".join(
        part
        for part in (
            str(subject or ""),
            str(predicate or ""),
            _record_body(value, str(evidence or "")),
        )
        if part
    ).strip()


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
class MemoryRelation:
    owner_id: str
    source_entity_id: str
    source_name: str
    relation: str
    target_entity_id: str
    target_name: str
    summary: str
    confidence: float
    valid_from: str
    valid_until: str | None
    updated_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source_name,
            "relation": self.relation,
            "target": self.target_name,
            "summary": self.summary,
            "confidence": self.confidence,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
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


@dataclass(frozen=True, slots=True)
class MemoryReflection:
    reflection_id: str
    owner_id: str
    period: str
    summary: str
    themes: tuple[str, ...]
    open_loops: tuple[str, ...]
    source_count: int
    created_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "reflection_id": self.reflection_id,
            "owner_id": self.owner_id,
            "period": self.period,
            "summary": self.summary,
            "themes": list(self.themes),
            "open_loops": list(self.open_loops),
            "source_count": self.source_count,
            "created_at": self.created_at,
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

    def backfill_owner_embeddings(self, owner_id: str, *, max_records: int = 40) -> int:
        """Compute dense embeddings for active SQLite memory records missing a fresh vector."""
        from memory.embeddings import (
            active_embedding_model,
            embed_text,
            embeddings_enabled,
            text_digest,
        )

        if not embeddings_enabled():
            return 0
        owner = str(owner_id).strip()
        if not owner:
            return 0
        model_name = active_embedding_model()
        store = self._local_store()
        pending: list[tuple[str, str, str]] = []
        with store._LOCK, store._managed_read_connection() as conn:
            existing_rows = conn.execute(
                "SELECT record_id, model, text_hash FROM memory_embeddings WHERE owner_id=?",
                (owner,),
            ).fetchall()
            existing_map = {
                str(r["record_id"]): (str(r["model"]), str(r["text_hash"]))
                for r in existing_rows
            }
            rows = conn.execute(
                "SELECT record_id, subject, predicate, document_json, tombstone "
                "FROM memory_records WHERE owner_id=? ORDER BY updated_at DESC",
                (owner,),
            ).fetchall()
            for row in rows:
                if len(pending) >= max(1, int(max_records)):
                    break
                doc = json.loads(row["document_json"])
                state = str(doc.get("confirmation_state") or "confirmed")
                active = not bool(row["tombstone"]) and state not in {
                    "conflicted",
                    "invalidated",
                }
                if not active:
                    continue
                rid = str(row["record_id"])
                text = embedding_body_for_record(
                    str(row["subject"] or ""),
                    str(row["predicate"] or ""),
                    doc.get("value"),
                    str(doc.get("evidence") or ""),
                )
                if not text:
                    continue
                digest = text_digest(text)
                if existing_map.get(rid) == (model_name, digest):
                    continue
                pending.append((rid, text, digest))
        indexed = 0
        for rid, text, digest in pending:
            vec = embed_text(text)
            if vec is not None:
                self.upsert_embedding(
                    owner, rid, vec, model=model_name, text_hash=digest
                )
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

    # ── Dense semantic embeddings & hybrid RRF search ─────────────────────

    def upsert_embedding(
        self,
        owner_id: str,
        record_id: str,
        vector: Iterable[float],
        *,
        model: str,
        text_hash: str,
        connection: Any = None,
    ) -> bool:
        from memory.embeddings import normalize_vector, pack_vector

        norm = normalize_vector(list(vector))
        if not norm:
            return False
        blob = pack_vector(norm)
        now = _now_iso()
        params = (
            str(owner_id),
            str(record_id),
            str(model or "local")[:80],
            len(norm),
            blob,
            str(text_hash or "")[:64],
            now,
        )
        sql = (
            "INSERT INTO memory_embeddings"
            "(owner_id, record_id, model, dimensions, vector_blob, text_hash, updated_at) "
            "VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(owner_id, record_id) DO UPDATE SET "
            "model=excluded.model, dimensions=excluded.dimensions, "
            "vector_blob=excluded.vector_blob, text_hash=excluded.text_hash, "
            "updated_at=excluded.updated_at"
        )
        try:
            if connection is not None:
                connection.execute(sql, params)
            else:
                store = self._local_store()
                with store._LOCK, store._managed_connection() as conn:
                    conn.execute(sql, params)
            return True
        except (sqlite3.Error, RuntimeError):
            return False

    def delete_embedding(
        self, owner_id: str, record_id: str, *, connection: Any = None
    ) -> None:
        sql = "DELETE FROM memory_embeddings WHERE owner_id=? AND record_id=?"
        params = (str(owner_id), str(record_id))
        try:
            if connection is not None:
                connection.execute(sql, params)
            else:
                store = self._local_store()
                with store._LOCK, store._managed_connection() as conn:
                    conn.execute(sql, params)
        except (sqlite3.Error, RuntimeError):
            pass

    def search_vector_ids(
        self,
        owner_id: str,
        query_vector: Iterable[float],
        *,
        limit: int = 24,
        min_score: float = 0.25,
    ) -> list[tuple[str, float]]:
        """Return owner-scoped (record_id, cosine_similarity) pairs."""
        from memory.embeddings import (
            cosine_similarity,
            normalize_vector,
            unpack_vector,
        )

        qvec = normalize_vector(list(query_vector))
        if not qvec:
            return []
        qdims = len(qvec)
        store = self._local_store()
        try:
            with store._LOCK, store._managed_read_connection() as conn:
                rows = conn.execute(
                    "SELECT record_id, dimensions, vector_blob FROM memory_embeddings "
                    "WHERE owner_id=? AND dimensions=?",
                    (str(owner_id), qdims),
                ).fetchall()
        except (sqlite3.Error, RuntimeError):
            return []
        bounded_limit = max(1, min(int(limit), 200))
        candidate_ids: list[str] = []
        flat_vecs: list[float] = []
        unpacked: list[tuple[str, tuple[float, ...]]] = []
        for row in rows:
            raw_blob = row["vector_blob"]
            if not isinstance(raw_blob, (bytes, bytearray, memoryview, str)):
                continue
            vec = unpack_vector(raw_blob, int(row["dimensions"]))
            if not vec or len(vec) != qdims:
                continue
            rid = str(row["record_id"])
            candidate_ids.append(rid)
            flat_vecs.extend(vec)
            unpacked.append((rid, vec))

        if candidate_ids:
            try:
                from memory.hierarchy import native_top_k_cosine_f32

                native_hits = native_top_k_cosine_f32(
                    qvec,
                    candidate_ids,
                    flat_vecs,
                    qdims,
                    top_k=bounded_limit,
                    min_score=min_score,
                )
                if native_hits is not None:
                    return native_hits
            except Exception:
                pass

        scored: list[tuple[str, float]] = []
        for rid, vec in unpacked:
            sim = cosine_similarity(qvec, vec)
            if sim >= min_score:
                scored.append((rid, float(sim)))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:bounded_limit]

    def hybrid_search_ids(
        self,
        owner_id: str,
        query: str,
        *,
        query_vector: Iterable[float] | None = None,
        limit: int = 24,
        rrf_k: int = 60,
    ) -> list[tuple[str, float, str]]:
        """Combine FTS5 BM25 + semantic cosine hits with RRF and Ebbinghaus salience."""
        fts_hits = self.search_fts_ids(owner_id, query, limit=max(limit, 32))
        if query_vector is None:
            from memory.embeddings import embed_text, embeddings_enabled

            if embeddings_enabled():
                query_vector = embed_text(query)
        vec_hits = (
            self.search_vector_ids(owner_id, query_vector, limit=max(limit, 32))
            if query_vector is not None
            else []
        )
        scores: dict[str, float] = {}
        sources: dict[str, set[str]] = {}
        for rank, (rid, _bm25) in enumerate(fts_hits, start=1):
            scores[rid] = scores.get(rid, 0.0) + 1.0 / (rrf_k + rank)
            sources.setdefault(rid, set()).add("fts")
        for rank, (rid, sim) in enumerate(vec_hits, start=1):
            # Weight semantic rank slightly higher when similarity is strong.
            weight = 1.25 if sim >= 0.65 else 1.0
            scores[rid] = scores.get(rid, 0.0) + weight / (rrf_k + rank)
            sources.setdefault(rid, set()).add("semantic")

        # Apply spaced-retrieval salience reinforcement when records have access history.
        if scores:
            salience_map = self.get_salience_map(owner_id, scores.keys())
            if salience_map:
                now_dt = datetime.now(timezone.utc)
                for rid, (acc_count, last_acc_iso) in salience_map.items():
                    try:
                        acc_dt = datetime.fromisoformat(
                            last_acc_iso.replace("Z", "+00:00")
                        )
                        age_days = max(0.0, (now_dt - acc_dt).total_seconds() / 86400.0)
                    except ValueError:
                        age_days = 0.0
                    mult = self.salience_multiplier(acc_count, age_days)
                    scores[rid] = scores[rid] * mult

        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        return [
            (rid, round(score, 6), "+".join(sorted(sources.get(rid, {"fts"}))))
            for rid, score in ranked[: max(1, int(limit))]
        ]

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
                existing_summary = str(existing["summary"] or "").strip()
                new_summary = str(summary or "").strip()
                if new_summary and existing_summary:
                    if new_summary.casefold() in existing_summary.casefold():
                        merged_summary = existing_summary[:400]
                    elif existing_summary.casefold() in new_summary.casefold():
                        merged_summary = new_summary[:400]
                    else:
                        combined = f"{existing_summary}; {new_summary}"
                        merged_summary = combined[:400]
                else:
                    merged_summary = (new_summary or existing_summary)[:400]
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
        store = self._local_store()
        with store._LOCK, store._managed_read_connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT e.* FROM memory_entities e "
                "JOIN memory_entity_links l "
                "  ON l.owner_id=e.owner_id AND l.entity_id=e.entity_id "
                "WHERE e.owner_id=? "
                "  AND l.record_id IN (SELECT value FROM json_each(?)) "
                "ORDER BY e.mention_count DESC, e.updated_at DESC",
                (str(owner_id), json.dumps(ids)),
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
            raw_loops = json.loads(row["open_loops_json"] or "[]")
            target_tokens = {w for w in target_norm.split() if len(w) >= 3}

            def _matches_loop(candidate: str) -> bool:
                cand_norm = _canonical(candidate)
                if not cand_norm or not target_norm:
                    return False
                if cand_norm == target_norm:
                    return True
                if len(target_norm) >= 6 and (
                    target_norm in cand_norm or cand_norm in target_norm
                ):
                    return True
                cand_tokens = {w for w in cand_norm.split() if len(w) >= 3}
                if len(target_tokens) >= 2 and cand_tokens:
                    overlap = len(target_tokens & cand_tokens)
                    if overlap >= 2 and (
                        overlap / min(len(target_tokens), len(cand_tokens)) >= 0.65
                    ):
                        return True
                return False

            loops = [item for item in raw_loops if not _matches_loop(item)]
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

    def set_thread_status(
        self, owner_id: str, thread_id: str, status: str
    ) -> MemoryThread | None:
        clean_status = str(status or "").strip().casefold()
        if clean_status not in _ALLOWED_THREAD_STATUSES:
            return None
        owner = str(owner_id).strip()
        now = _now_iso()
        store = self._local_store()
        with store._LOCK, store._managed_connection() as conn:
            row = conn.execute(
                "SELECT * FROM memory_threads WHERE owner_id=? AND thread_id=?",
                (owner, str(thread_id)),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE memory_threads SET status=?, last_active_at=?, updated_at=? "
                "WHERE owner_id=? AND thread_id=?",
                (clean_status, now, now, owner, str(thread_id)),
            )
            return MemoryThread(
                thread_id=str(row["thread_id"]),
                owner_id=owner,
                title=str(row["title"]),
                status=clean_status,
                summary=str(row["summary"] or ""),
                open_loops=tuple(json.loads(row["open_loops_json"] or "[]")),
                last_active_at=now,
                updated_at=now,
            )

    # ── Episodic reflections ──────────────────────────────────────────────

    def save_reflection(
        self,
        owner_id: str,
        *,
        period: str,
        summary: str,
        themes: Iterable[str] = (),
        open_loops: Iterable[str] = (),
        source_count: int = 0,
    ) -> MemoryReflection | None:
        owner = str(owner_id).strip()
        clean_summary = str(summary or "").strip()[:1200]
        if not owner or not clean_summary:
            return None
        clean_themes = [str(t).strip()[:80] for t in themes if str(t).strip()][:10]
        clean_loops = [str(lp).strip()[:200] for lp in open_loops if str(lp).strip()][
            :10
        ]
        if _SECRET_PATTERN.search(
            f"{clean_summary} {' '.join(clean_themes)} {' '.join(clean_loops)}"
        ):
            return None
        now = _now_iso()
        reflection_id = (
            f"ref-{hashlib.sha256(f'{owner}:{period}:{now}'.encode()).hexdigest()[:16]}"
        )
        store = self._local_store()
        with store._LOCK, store._managed_connection() as conn:
            conn.execute(
                "INSERT INTO memory_reflections"
                "(owner_id, reflection_id, period, summary, themes_json, open_loops_json, "
                "source_count, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    owner,
                    reflection_id,
                    str(period or "daily")[:40],
                    clean_summary,
                    json.dumps(clean_themes),
                    json.dumps(clean_loops),
                    max(0, int(source_count)),
                    now,
                ),
            )
        return MemoryReflection(
            reflection_id=reflection_id,
            owner_id=owner,
            period=str(period or "daily")[:40],
            summary=clean_summary,
            themes=tuple(clean_themes),
            open_loops=tuple(clean_loops),
            source_count=max(0, int(source_count)),
            created_at=now,
        )

    def list_reflections(
        self, owner_id: str, *, limit: int = 5
    ) -> list[MemoryReflection]:
        store = self._local_store()
        bounded = max(1, min(int(limit), 50))
        try:
            with store._LOCK, store._managed_read_connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM memory_reflections WHERE owner_id=? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (str(owner_id), bounded),
                ).fetchall()
        except (sqlite3.Error, RuntimeError):
            return []
        return [
            MemoryReflection(
                reflection_id=str(row["reflection_id"]),
                owner_id=str(row["owner_id"]),
                period=str(row["period"]),
                summary=str(row["summary"]),
                themes=tuple(json.loads(row["themes_json"] or "[]")),
                open_loops=tuple(json.loads(row["open_loops_json"] or "[]")),
                source_count=int(row["source_count"] or 0),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    # ── Relational Knowledge Graph Edges (Bi-temporal 1-hop) ──────────────

    def upsert_relation(
        self,
        owner_id: str,
        source_name: str,
        relation: str,
        target_name: str,
        *,
        summary: str = "",
        source_kind: str = "other",
        target_kind: str = "other",
        confidence: float = 0.85,
    ) -> MemoryRelation | None:
        owner = str(owner_id or "").strip()
        src_clean = str(source_name or "").strip()[:100]
        tgt_clean = str(target_name or "").strip()[:100]
        rel_clean = re.sub(r"[^a-z0-9_]", "_", str(relation or "").strip().casefold())[
            :48
        ].strip("_")
        sum_clean = str(summary or "").strip()[:240]
        if (
            not owner
            or not src_clean
            or not tgt_clean
            or not rel_clean
            or src_clean.casefold() == tgt_clean.casefold()
            or _SECRET_PATTERN.search(
                f"{src_clean} {rel_clean} {tgt_clean} {sum_clean}"
            )
        ):
            return None

        src_ent = self.upsert_entity(owner, name=src_clean, kind=source_kind)
        tgt_ent = self.upsert_entity(owner, name=tgt_clean, kind=target_kind)
        if src_ent is None or tgt_ent is None:
            return None

        now = _now_iso()
        conf = max(0.2, min(float(confidence), 1.0))
        store = self._local_store()
        with store._LOCK, store._managed_connection() as conn:
            existing = conn.execute(
                "SELECT valid_from, confidence, summary FROM memory_entity_relations "
                "WHERE owner_id=? AND source_entity_id=? AND relation=? AND target_entity_id=?",
                (owner, src_ent.entity_id, rel_clean, tgt_ent.entity_id),
            ).fetchone()
            valid_from = str(existing["valid_from"]) if existing else now
            merged_conf = (
                min(1.0, max(float(existing["confidence"] or conf), conf) + 0.03)
                if existing
                else conf
            )
            merged_sum = sum_clean or (str(existing["summary"]) if existing else "")
            conn.execute(
                "INSERT INTO memory_entity_relations("
                "owner_id, source_entity_id, relation, target_entity_id, "
                "summary, confidence, valid_from, valid_until, updated_at"
                ") VALUES(?,?,?,?,?,?,?,NULL,?) "
                "ON CONFLICT(owner_id, source_entity_id, relation, target_entity_id) "
                "DO UPDATE SET summary=excluded.summary, confidence=excluded.confidence, "
                "valid_until=NULL, updated_at=excluded.updated_at",
                (
                    owner,
                    src_ent.entity_id,
                    rel_clean,
                    tgt_ent.entity_id,
                    merged_sum,
                    merged_conf,
                    valid_from,
                    now,
                ),
            )
        return MemoryRelation(
            owner_id=owner,
            source_entity_id=src_ent.entity_id,
            source_name=src_ent.name,
            relation=rel_clean,
            target_entity_id=tgt_ent.entity_id,
            target_name=tgt_ent.name,
            summary=merged_sum,
            confidence=merged_conf,
            valid_from=valid_from,
            valid_until=None,
            updated_at=now,
        )

    def relations_for_entities(
        self, owner_id: str, entity_ids: Iterable[str], *, limit: int = 12
    ) -> list[MemoryRelation]:
        ids = [str(eid) for eid in entity_ids if str(eid)]
        if not ids:
            return []
        store = self._local_store()
        ids_json = json.dumps(ids)
        try:
            with store._LOCK, store._managed_read_connection() as conn:
                rows = conn.execute(
                    "SELECT r.*, s.name AS source_name, t.name AS target_name "
                    "FROM memory_entity_relations r "
                    "JOIN memory_entities s ON s.owner_id=r.owner_id AND s.entity_id=r.source_entity_id "
                    "JOIN memory_entities t ON t.owner_id=r.owner_id AND t.entity_id=r.target_entity_id "
                    "WHERE r.owner_id=? AND r.valid_until IS NULL "
                    "  AND (r.source_entity_id IN (SELECT value FROM json_each(?)) "
                    "       OR r.target_entity_id IN (SELECT value FROM json_each(?))) "
                    "ORDER BY r.confidence DESC, r.updated_at DESC LIMIT ?",
                    (str(owner_id), ids_json, ids_json, max(1, int(limit))),
                ).fetchall()
        except (sqlite3.Error, RuntimeError):
            return []
        return [
            MemoryRelation(
                owner_id=str(row["owner_id"]),
                source_entity_id=str(row["source_entity_id"]),
                source_name=str(row["source_name"]),
                relation=str(row["relation"]),
                target_entity_id=str(row["target_entity_id"]),
                target_name=str(row["target_name"]),
                summary=str(row["summary"] or ""),
                confidence=float(row["confidence"] or 0.85),
                valid_from=str(row["valid_from"]),
                valid_until=row["valid_until"],
                updated_at=str(row["updated_at"]),
            )
            for row in rows
        ]

    def list_relations(self, owner_id: str, *, limit: int = 25) -> list[MemoryRelation]:
        store = self._local_store()
        try:
            with store._LOCK, store._managed_read_connection() as conn:
                rows = conn.execute(
                    "SELECT r.*, s.name AS source_name, t.name AS target_name "
                    "FROM memory_entity_relations r "
                    "JOIN memory_entities s ON s.owner_id=r.owner_id AND s.entity_id=r.source_entity_id "
                    "JOIN memory_entities t ON t.owner_id=r.owner_id AND t.entity_id=r.target_entity_id "
                    "WHERE r.owner_id=? AND r.valid_until IS NULL "
                    "ORDER BY r.confidence DESC, r.updated_at DESC LIMIT ?",
                    (str(owner_id), max(1, int(limit))),
                ).fetchall()
        except (sqlite3.Error, RuntimeError):
            return []
        return [
            MemoryRelation(
                owner_id=str(row["owner_id"]),
                source_entity_id=str(row["source_entity_id"]),
                source_name=str(row["source_name"]),
                relation=str(row["relation"]),
                target_entity_id=str(row["target_entity_id"]),
                target_name=str(row["target_name"]),
                summary=str(row["summary"] or ""),
                confidence=float(row["confidence"] or 0.85),
                valid_from=str(row["valid_from"]),
                valid_until=row["valid_until"],
                updated_at=str(row["updated_at"]),
            )
            for row in rows
        ]

    # ── Spaced-Retrieval Ebbinghaus Salience ──────────────────────────────

    def reinforce_salience(self, owner_id: str, record_ids: Iterable[str]) -> int:
        ids = [str(rid) for rid in record_ids if str(rid)]
        if not owner_id or not ids:
            return 0
        now = _now_iso()
        store = self._local_store()
        touched = 0
        try:
            with store._LOCK, store._managed_connection() as conn:
                for rid in ids[:24]:
                    conn.execute(
                        "INSERT INTO memory_salience(owner_id, record_id, access_count, last_accessed_at) "
                        "VALUES(?,?,1,?) "
                        "ON CONFLICT(owner_id, record_id) DO UPDATE SET "
                        "access_count = access_count + 1, "
                        "last_accessed_at = excluded.last_accessed_at",
                        (str(owner_id), rid, now),
                    )
                    touched += 1
        except (sqlite3.Error, RuntimeError):
            return 0
        return touched

    def get_salience_map(
        self, owner_id: str, record_ids: Iterable[str]
    ) -> dict[str, tuple[int, str]]:
        ids = [str(rid) for rid in record_ids if str(rid)]
        if not owner_id or not ids:
            return {}
        store = self._local_store()
        try:
            with store._LOCK, store._managed_read_connection() as conn:
                rows = conn.execute(
                    "SELECT record_id, access_count, last_accessed_at "
                    "FROM memory_salience WHERE owner_id=? "
                    "AND record_id IN (SELECT value FROM json_each(?))",
                    (str(owner_id), json.dumps(ids)),
                ).fetchall()
            return {
                str(r["record_id"]): (
                    int(r["access_count"] or 0),
                    str(r["last_accessed_at"]),
                )
                for r in rows
            }
        except (sqlite3.Error, RuntimeError):
            return {}

    @staticmethod
    def salience_multiplier(
        access_count: int, age_days: float, *, half_life_days: float = 90.0
    ) -> float:
        """Ebbinghaus spaced-repetition salience multiplier in [0.65, 1.35]."""
        import math

        try:
            from memory.hierarchy import native_salience_score

            score = native_salience_score(
                1.0,
                max(0.0, float(age_days)),
                max(1.0, float(half_life_days)),
                max(0, int(access_count)),
            )
            if score is not None:
                return round(max(0.65, min(1.35, float(score))), 4)
        except Exception:
            pass
        eff_half = max(1.0, float(half_life_days)) * (
            1.0 + 0.35 * math.log1p(max(0, int(access_count)))
        )
        decay = math.exp(-math.log(2.0) * max(0.0, float(age_days)) / eff_half)
        boost = 1.0 + 0.08 * math.log1p(max(0, int(access_count)))
        return round(max(0.65, min(1.35, decay * boost)), 4)


__all__ = [
    "MemoryEntity",
    "MemoryReflection",
    "MemoryRelation",
    "MemoryThread",
    "PersonalMemoryGraph",
]
