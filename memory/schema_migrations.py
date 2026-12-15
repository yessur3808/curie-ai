"""Versioned forward/rollback migrations for Curie's local SQLite store."""

from __future__ import annotations

from dataclasses import dataclass
import sqlite3


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    up: tuple[str, ...]
    down: tuple[str, ...]


MIGRATIONS = (
    Migration(
        1,
        "owner_time_indexes",
        (
            "CREATE INDEX IF NOT EXISTS idx_messages_owner_time ON messages(internal_id, created_at)",
            "CREATE INDEX IF NOT EXISTS idx_audit_owner_time ON action_audit(internal_id, created_at)",
        ),
        (
            "DROP INDEX IF EXISTS idx_audit_owner_time",
            "DROP INDEX IF EXISTS idx_messages_owner_time",
        ),
    ),
    Migration(
        2,
        "adaptive_memory_owner_index",
        (
            "CREATE INDEX IF NOT EXISTS idx_adaptive_memories_owner "
            "ON adaptive_memories(internal_id)",
        ),
        ("DROP INDEX IF EXISTS idx_adaptive_memories_owner",),
    ),
    Migration(
        3,
        "session_working_context",
        (
            "CREATE TABLE IF NOT EXISTS session_metadata ("
            "platform TEXT NOT NULL, internal_id TEXT NOT NULL, key TEXT NOT NULL, "
            "value_json TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "PRIMARY KEY(platform, internal_id, key))",
            "CREATE INDEX IF NOT EXISTS idx_session_metadata_owner "
            "ON session_metadata(internal_id, platform, updated_at)",
        ),
        (
            "DROP INDEX IF EXISTS idx_session_metadata_owner",
            "DROP TABLE IF EXISTS session_metadata",
        ),
    ),
    Migration(
        4,
        "unified_memory_service",
        (
            "CREATE TABLE IF NOT EXISTS memory_records ("
            "record_id TEXT NOT NULL, owner_id TEXT NOT NULL, tier TEXT NOT NULL, "
            "type TEXT NOT NULL, subject TEXT NOT NULL, predicate TEXT NOT NULL, "
            "document_json TEXT NOT NULL, tombstone INTEGER NOT NULL DEFAULT 0, "
            "updated_at TEXT NOT NULL, PRIMARY KEY(owner_id, record_id))",
            "CREATE INDEX IF NOT EXISTS idx_memory_records_owner_tier "
            "ON memory_records(owner_id, tier, tombstone, updated_at)",
            "CREATE INDEX IF NOT EXISTS idx_memory_records_owner_predicate "
            "ON memory_records(owner_id, predicate)",
            "CREATE TABLE IF NOT EXISTS memory_retrieval_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id TEXT NOT NULL, "
            "query_hash TEXT NOT NULL, record_ids_json TEXT NOT NULL, "
            "outcome TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS idx_memory_retrieval_owner_time "
            "ON memory_retrieval_events(owner_id, created_at)",
            "CREATE TABLE IF NOT EXISTS memory_migration_backups ("
            "run_id TEXT NOT NULL, owner_id TEXT NOT NULL, backup_json TEXT NOT NULL, "
            "created_at TEXT NOT NULL, expires_at TEXT NOT NULL, "
            "PRIMARY KEY(run_id, owner_id))",
            "CREATE TABLE IF NOT EXISTS memory_owner_cutovers ("
            "owner_id TEXT PRIMARY KEY, mode TEXT NOT NULL, updated_at TEXT NOT NULL)",
        ),
        (
            "DROP TABLE IF EXISTS memory_owner_cutovers",
            "DROP TABLE IF EXISTS memory_migration_backups",
            "DROP INDEX IF EXISTS idx_memory_retrieval_owner_time",
            "DROP TABLE IF EXISTS memory_retrieval_events",
            "DROP INDEX IF EXISTS idx_memory_records_owner_predicate",
            "DROP INDEX IF EXISTS idx_memory_records_owner_tier",
            "DROP TABLE IF EXISTS memory_records",
        ),
    ),
    Migration(
        5,
        "controlled_self_learning",
        (
            "CREATE TABLE IF NOT EXISTS learning_events ("
            "id TEXT PRIMARY KEY, internal_id TEXT NOT NULL, source TEXT NOT NULL, "
            "document_json TEXT NOT NULL, created_at TEXT NOT NULL)",
            "CREATE INDEX IF NOT EXISTS idx_learning_events_owner_source "
            "ON learning_events(internal_id, source, created_at)",
            "CREATE TABLE IF NOT EXISTS learning_candidates ("
            "id TEXT PRIMARY KEY, internal_id TEXT NOT NULL, level INTEGER NOT NULL, "
            "status TEXT NOT NULL, fingerprint TEXT NOT NULL, "
            "document_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "UNIQUE(internal_id, fingerprint))",
            "CREATE INDEX IF NOT EXISTS idx_learning_candidates_owner_status "
            "ON learning_candidates(internal_id, status, updated_at)",
            "CREATE TABLE IF NOT EXISTS adaptive_config_versions ("
            "id TEXT PRIMARY KEY, internal_id TEXT NOT NULL, config_key TEXT NOT NULL, "
            "version INTEGER NOT NULL, status TEXT NOT NULL, document_json TEXT NOT NULL, "
            "created_at TEXT NOT NULL, UNIQUE(internal_id, config_key, version))",
            "CREATE INDEX IF NOT EXISTS idx_adaptive_config_owner_key "
            "ON adaptive_config_versions(internal_id, config_key, status, version)",
        ),
        (
            "DROP INDEX IF EXISTS idx_adaptive_config_owner_key",
            "DROP TABLE IF EXISTS adaptive_config_versions",
            "DROP INDEX IF EXISTS idx_learning_candidates_owner_status",
            "DROP TABLE IF EXISTS learning_candidates",
            "DROP INDEX IF EXISTS idx_learning_events_owner_source",
            "DROP TABLE IF EXISTS learning_events",
        ),
    ),
    Migration(
        6,
        "durable_task_leases",
        (
            "CREATE TABLE IF NOT EXISTS durable_task_leases ("
            "task_id TEXT NOT NULL, step_id TEXT NOT NULL, "
            "lease_token INTEGER NOT NULL, worker_id TEXT NOT NULL, "
            "lease_expires_at_ms INTEGER NOT NULL, "
            "active INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL, "
            "PRIMARY KEY(task_id, step_id))",
            "CREATE INDEX IF NOT EXISTS idx_durable_task_leases_active "
            "ON durable_task_leases(active, lease_expires_at_ms)",
        ),
        (
            "DROP INDEX IF EXISTS idx_durable_task_leases_active",
            "DROP TABLE IF EXISTS durable_task_leases",
        ),
    ),
    Migration(
        7,
        "memory_fts_entities_threads",
        (
            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_records_fts USING fts5("
            "record_id UNINDEXED, owner_id UNINDEXED, subject, predicate, body, "
            "tokenize='porter unicode61')",
            "CREATE TABLE IF NOT EXISTS memory_entities ("
            "owner_id TEXT NOT NULL, entity_id TEXT NOT NULL, kind TEXT NOT NULL, "
            "name TEXT NOT NULL, canonical_name TEXT NOT NULL, "
            "aliases_json TEXT NOT NULL DEFAULT '[]', "
            "summary TEXT NOT NULL DEFAULT '', "
            "attributes_json TEXT NOT NULL DEFAULT '{}', "
            "mention_count INTEGER NOT NULL DEFAULT 1, "
            "last_mentioned_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "PRIMARY KEY(owner_id, entity_id))",
            "CREATE INDEX IF NOT EXISTS idx_memory_entities_owner_kind "
            "ON memory_entities(owner_id, kind, updated_at)",
            "CREATE INDEX IF NOT EXISTS idx_memory_entities_owner_canonical "
            "ON memory_entities(owner_id, canonical_name)",
            "CREATE TABLE IF NOT EXISTS memory_entity_links ("
            "owner_id TEXT NOT NULL, entity_id TEXT NOT NULL, "
            "record_id TEXT NOT NULL, relation TEXT NOT NULL DEFAULT 'mentions', "
            "created_at TEXT NOT NULL, "
            "PRIMARY KEY(owner_id, entity_id, record_id, relation))",
            "CREATE INDEX IF NOT EXISTS idx_memory_entity_links_owner_record "
            "ON memory_entity_links(owner_id, record_id)",
            "CREATE TABLE IF NOT EXISTS memory_threads ("
            "owner_id TEXT NOT NULL, thread_id TEXT NOT NULL, "
            "title TEXT NOT NULL, canonical_title TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'active', "
            "summary TEXT NOT NULL DEFAULT '', "
            "open_loops_json TEXT NOT NULL DEFAULT '[]', "
            "last_active_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
            "PRIMARY KEY(owner_id, thread_id))",
            "CREATE INDEX IF NOT EXISTS idx_memory_threads_owner_status "
            "ON memory_threads(owner_id, status, last_active_at)",
        ),
        (
            "DROP INDEX IF EXISTS idx_memory_threads_owner_status",
            "DROP TABLE IF EXISTS memory_threads",
            "DROP INDEX IF EXISTS idx_memory_entity_links_owner_record",
            "DROP TABLE IF EXISTS memory_entity_links",
            "DROP INDEX IF EXISTS idx_memory_entities_owner_canonical",
            "DROP INDEX IF EXISTS idx_memory_entities_owner_kind",
            "DROP TABLE IF EXISTS memory_entities",
            "DROP TABLE IF EXISTS memory_records_fts",
        ),
    ),
    Migration(
        8,
        "memory_embeddings_and_reflections",
        (
            "CREATE TABLE IF NOT EXISTS memory_embeddings ("
            "owner_id TEXT NOT NULL, record_id TEXT NOT NULL, "
            "model TEXT NOT NULL, dimensions INTEGER NOT NULL, "
            "vector_blob BLOB NOT NULL, text_hash TEXT NOT NULL, "
            "updated_at TEXT NOT NULL, "
            "PRIMARY KEY(owner_id, record_id))",
            "CREATE INDEX IF NOT EXISTS idx_memory_embeddings_owner "
            "ON memory_embeddings(owner_id, updated_at)",
            "CREATE TABLE IF NOT EXISTS memory_reflections ("
            "owner_id TEXT NOT NULL, reflection_id TEXT NOT NULL, "
            "period TEXT NOT NULL, summary TEXT NOT NULL, "
            "themes_json TEXT NOT NULL DEFAULT '[]', "
            "open_loops_json TEXT NOT NULL DEFAULT '[]', "
            "source_count INTEGER NOT NULL DEFAULT 0, "
            "created_at TEXT NOT NULL, "
            "PRIMARY KEY(owner_id, reflection_id))",
            "CREATE INDEX IF NOT EXISTS idx_memory_reflections_owner_created "
            "ON memory_reflections(owner_id, created_at)",
        ),
        (
            "DROP INDEX IF EXISTS idx_memory_reflections_owner_created",
            "DROP TABLE IF EXISTS memory_reflections",
            "DROP INDEX IF EXISTS idx_memory_embeddings_owner",
            "DROP TABLE IF EXISTS memory_embeddings",
        ),
    ),
    Migration(
        9,
        "cognitive_learning_playbooks_relations_bandit",
        (
            "CREATE TABLE IF NOT EXISTS procedural_playbooks ("
            "owner_id TEXT NOT NULL, playbook_id TEXT NOT NULL, "
            "category TEXT NOT NULL DEFAULT 'workflow', "
            "trigger_context TEXT NOT NULL, instruction TEXT NOT NULL, "
            "fingerprint TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'active', "
            "source TEXT NOT NULL DEFAULT 'explicit_instruction', "
            "evidence_count INTEGER NOT NULL DEFAULT 1, "
            "confidence REAL NOT NULL DEFAULT 0.85, "
            "use_count INTEGER NOT NULL DEFAULT 0, "
            "positive_count INTEGER NOT NULL DEFAULT 0, "
            "negative_count INTEGER NOT NULL DEFAULT 0, "
            "embedding_blob BLOB, embedding_dim INTEGER NOT NULL DEFAULT 0, "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_used_at TEXT, "
            "PRIMARY KEY(owner_id, playbook_id), "
            "UNIQUE(owner_id, fingerprint))",
            "CREATE INDEX IF NOT EXISTS idx_procedural_playbooks_owner_status "
            "ON procedural_playbooks(owner_id, status, updated_at)",
            "CREATE TABLE IF NOT EXISTS tool_trajectories ("
            "owner_id TEXT NOT NULL, trajectory_id TEXT NOT NULL, "
            "query_preview TEXT NOT NULL, tools_json TEXT NOT NULL, "
            "outcome TEXT NOT NULL, latency_ms REAL NOT NULL DEFAULT 0.0, "
            "embedding_blob BLOB, embedding_dim INTEGER NOT NULL DEFAULT 0, "
            "created_at TEXT NOT NULL, "
            "PRIMARY KEY(owner_id, trajectory_id))",
            "CREATE INDEX IF NOT EXISTS idx_tool_trajectories_owner_created "
            "ON tool_trajectories(owner_id, created_at)",
            "CREATE TABLE IF NOT EXISTS memory_entity_relations ("
            "owner_id TEXT NOT NULL, source_entity_id TEXT NOT NULL, "
            "relation TEXT NOT NULL, target_entity_id TEXT NOT NULL, "
            "summary TEXT NOT NULL DEFAULT '', "
            "confidence REAL NOT NULL DEFAULT 0.85, "
            "valid_from TEXT NOT NULL, valid_until TEXT, "
            "updated_at TEXT NOT NULL, "
            "PRIMARY KEY(owner_id, source_entity_id, relation, target_entity_id))",
            "CREATE INDEX IF NOT EXISTS idx_memory_entity_relations_owner_src "
            "ON memory_entity_relations(owner_id, source_entity_id)",
            "CREATE INDEX IF NOT EXISTS idx_memory_entity_relations_owner_tgt "
            "ON memory_entity_relations(owner_id, target_entity_id)",
            "CREATE TABLE IF NOT EXISTS memory_salience ("
            "owner_id TEXT NOT NULL, record_id TEXT NOT NULL, "
            "access_count INTEGER NOT NULL DEFAULT 0, "
            "last_accessed_at TEXT NOT NULL, "
            "PRIMARY KEY(owner_id, record_id))",
            "CREATE INDEX IF NOT EXISTS idx_memory_salience_owner "
            "ON memory_salience(owner_id, last_accessed_at)",
            "CREATE TABLE IF NOT EXISTS proactive_bandit_stats ("
            "owner_id TEXT NOT NULL, bucket_key TEXT NOT NULL, "
            "alpha REAL NOT NULL DEFAULT 1.0, beta REAL NOT NULL DEFAULT 1.0, "
            "impressions INTEGER NOT NULL DEFAULT 0, "
            "engagements INTEGER NOT NULL DEFAULT 0, "
            "updated_at TEXT NOT NULL, "
            "PRIMARY KEY(owner_id, bucket_key))",
        ),
        (
            "DROP TABLE IF EXISTS proactive_bandit_stats",
            "DROP INDEX IF EXISTS idx_memory_salience_owner",
            "DROP TABLE IF EXISTS memory_salience",
            "DROP INDEX IF EXISTS idx_memory_entity_relations_owner_tgt",
            "DROP INDEX IF EXISTS idx_memory_entity_relations_owner_src",
            "DROP TABLE IF EXISTS memory_entity_relations",
            "DROP INDEX IF EXISTS idx_tool_trajectories_owner_created",
            "DROP TABLE IF EXISTS tool_trajectories",
            "DROP INDEX IF EXISTS idx_procedural_playbooks_owner_status",
            "DROP TABLE IF EXISTS procedural_playbooks",
        ),
    ),
)


def current_version(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
    ).fetchone()
    return int(row[0])


def apply_migrations(connection: sqlite3.Connection, target: int | None = None) -> int:
    target = target if target is not None else MIGRATIONS[-1].version
    known = {migration.version for migration in MIGRATIONS}
    if target < 0 or (target and target not in known):
        raise ValueError("Unknown SQLite schema target")
    version = current_version(connection)
    if target < version:
        return rollback_migrations(connection, target)
    for migration in MIGRATIONS:
        if version < migration.version <= target:
            for statement in migration.up:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) "
                "VALUES(?, ?, CURRENT_TIMESTAMP)",
                (migration.version, migration.name),
            )
    return current_version(connection)


def rollback_migrations(connection: sqlite3.Connection, target: int) -> int:
    if target < 0:
        raise ValueError("Schema target cannot be negative")
    version = current_version(connection)
    for migration in reversed(MIGRATIONS):
        if target < migration.version <= version:
            for statement in migration.down:
                connection.execute(statement)
            connection.execute(
                "DELETE FROM schema_migrations WHERE version=?", (migration.version,)
            )
    return current_version(connection)
