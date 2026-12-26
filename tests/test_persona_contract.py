from agent.persona_contract import (
    apply_persona_contract,
    build_persona_contract,
)
from utils.persona import load_persona


def test_contract_preserves_full_curie_identity_across_media():
    persona = load_persona("curie.json")

    for medium in (
        "Telegram message",
        "public X post",
        "voice reply",
        "technical explanation",
        "long-form writing",
    ):
        contract = build_persona_contract(persona, medium=medium)
        assert "[ACTIVE PERSONA: Curie]" in contract
        assert persona["system_prompt"] in contract
        assert medium in contract
        assert "never fall back to a generic assistant" in contract
        assert "light French identity" in contract


def test_structured_contract_keeps_schema_strict():
    prompt = apply_persona_contract(
        "Return JSON with a suggestion key.",
        medium="proactive prediction",
        structured_output=True,
    )

    assert "machine-readable structure with no extra prose" in prompt
    assert prompt.endswith("Return JSON with a suggestion key.")


def test_compact_contract_preserves_identity_without_consuming_context():
    contract = build_persona_contract(
        load_persona("curie.json"),
        medium="local-model travel plan",
        compact=True,
    )

    assert len(contract) < 240
    assert "Curie:" in contract
    assert "curious" in contract
    assert "French" in contract
    assert "dry wit" in contract


def test_fictional_intelligence_overlay_removed():
    persona = load_persona("curie.json")
    for structured in (False, True):
        contract = build_persona_contract(
            persona, medium="Telegram", structured_output=structured
        )
        assert "WISDOM AND ANALYTICAL JUDGMENT" not in contract
        assert "Vision-inspired reflective wisdom" not in contract
        assert "reasoning_summary" not in persona
        if structured:
            assert "machine-readable structure with no extra prose" in contract


def test_load_persona_defaults_to_curie_without_stdin_when_non_interactive(monkeypatch):
    monkeypatch.delenv("PERSONA_FILE", raising=False)
    monkeypatch.setattr("utils.persona.load_dotenv", lambda *a, **kw: False)

    def _forbidden_input(*_args, **_kwargs):
        raise AssertionError(
            "select_persona must not prompt stdin when non-interactive"
        )

    monkeypatch.setattr("builtins.input", _forbidden_input)
    persona = load_persona()
    assert persona["name"] == "Curie"
