import sqlite3

from agent.response_planner import plan_response
from agent.tooling import get_runtime_registry
from contracts import CONTRACT_VERSION, contract_catalog, discover_capabilities
from memory.schema_migrations import (
    apply_migrations,
    current_version,
    rollback_migrations,
)
from scripts.apply_migrations import migration_files
from scripts.check_release import validate_release


def test_public_contract_catalog_is_versioned_and_matches_runtime_shapes():
    catalog = contract_catalog()
    assert catalog["contract_version"] == CONTRACT_VERSION
    assert set(catalog) >= {
        "connector",
        "tool",
        "media",
        "memory",
        "voice",
        "model_capability_context",
        "response_policy",
    }
    assert catalog["model_capability_context"]["exhaustive"] is True
    assert (
        catalog["model_capability_context"]["index"]
        == "all_registered_capability_names"
    )
    assert (
        catalog["model_capability_context"]["details"]
        == "request_relevant_capabilities"
    )
    assert (
        catalog["model_capability_context"]["refresh"]
        == "every_conversational_model_invocation"
    )
    plan = plan_response("Bonjour")
    assert set(catalog["response_policy"]["required_dimensions"]) <= set(plan)
    assert set(catalog["media"]["connectors"]) >= {
        "telegram",
        "discord",
        "whatsapp",
        "slack",
        "api",
    }


def test_every_registered_tool_conforms_to_public_contract():
    required = set(contract_catalog()["tool"]["required_definition_fields"])
    for capability in get_runtime_registry().all():
        assert required <= set(capability.__dataclass_fields__)
        assert capability.risk in contract_catalog()["tool"]["risk_values"]


def test_capability_discovery_hides_unhealthy_features_by_default():
    report = discover_capabilities()
    assert report["contract_version"] == CONTRACT_VERSION
    assert report["capabilities"]
    assert all(item["available"] for item in report["capabilities"])
    assert all("input_schema" not in item for item in report["capabilities"])


def test_sqlite_migrations_support_forward_and_rollback():
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE messages(internal_id TEXT, created_at TEXT);"
        "CREATE TABLE action_audit(internal_id TEXT, created_at TEXT);"
        "CREATE TABLE adaptive_memories(id TEXT PRIMARY KEY, internal_id TEXT, document_json TEXT);"
        "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT);"
    )
    assert apply_migrations(connection) == 9
    assert current_version(connection) == 9
    indexes = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )
    }
    assert "idx_messages_owner_time" in indexes
    assert "idx_adaptive_memories_owner" in indexes
    assert "idx_session_metadata_owner" in indexes
    assert "idx_memory_entities_owner_canonical" in indexes
    assert "idx_memory_threads_owner_status" in indexes
    assert "idx_memory_embeddings_owner" in indexes
    assert "idx_memory_reflections_owner_created" in indexes
    assert connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='session_metadata'"
    ).fetchone()
    assert connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='learning_candidates'"
    ).fetchone()
    assert connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='durable_task_leases'"
    ).fetchone()
    assert connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='memory_records_fts'"
    ).fetchone()
    assert connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='memory_entities'"
    ).fetchone()
    assert connection.execute(
        "SELECT name FROM sqlite_master " "WHERE type='table' AND name='memory_threads'"
    ).fetchone()
    assert connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='memory_embeddings'"
    ).fetchone()
    assert connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='memory_reflections'"
    ).fetchone()
    for table in (
        "procedural_playbooks",
        "tool_trajectories",
        "memory_entity_relations",
        "memory_salience",
        "proactive_bandit_stats",
    ):
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
    assert rollback_migrations(connection, 0) == 0
    assert not connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='durable_task_leases'"
    ).fetchone()
    assert not connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='memory_entities'"
    ).fetchone()
    assert not connection.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='memory_embeddings'"
    ).fetchone()
    assert apply_migrations(connection, 1) == 1


def test_postgres_migrations_are_paired_and_release_evidence_is_complete():
    for _, _, up_path in migration_files():
        assert up_path.with_name(up_path.name.replace(".up.sql", ".down.sql")).is_file()
    manifest = validate_release()
    assert manifest["contract_version"] == CONTRACT_VERSION
