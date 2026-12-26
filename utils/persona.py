# utils/persona.py

import os
import json
import sys
from dotenv import load_dotenv
from typing import Dict, List


def list_available_personas(assets_dir="assets/personality") -> List[Dict]:
    """List all available personas from JSON files in the personality directory"""
    personas = []
    # Create directory if it doesn't exist
    os.makedirs(assets_dir, exist_ok=True)

    for filename in os.listdir(assets_dir):
        if filename.endswith(".json"):
            try:
                with open(
                    os.path.join(assets_dir, filename), "r", encoding="utf-8"
                ) as f:
                    persona_data = json.load(f)
                    personas.append(
                        {
                            "filename": filename,
                            "name": persona_data.get("name", "Unknown"),
                            "description": persona_data.get(
                                "description", "No description available"
                            ),
                        }
                    )
            except json.JSONDecodeError:
                print(f"Warning: Could not parse {filename} as JSON")
            except Exception as e:
                print(f"Warning: Error reading {filename}: {str(e)}")

    return personas


def _default_persona_filename(personas: List[Dict]) -> str:
    for entry in personas:
        if entry.get("filename") == "curie.json":
            return "curie.json"
    return personas[0]["filename"]


def select_persona() -> str:
    """Interactive persona selection if no default is set; defaults safely when non-interactive."""
    personas = list_available_personas()

    if not personas:
        raise RuntimeError("No persona files found in assets/personality directory!")

    default_filename = _default_persona_filename(personas)
    if not sys.stdin or not getattr(sys.stdin, "isatty", lambda: False)():
        return default_filename

    print("\nAvailable Personas:")
    for idx, persona in enumerate(personas, 1):
        print(f"\n{idx}. {persona['name']}")
        print(f"   {persona['description']}")

    while True:
        try:
            choice = input(
                "\nSelect persona number (or press Enter for default): "
            ).strip()
            if not choice:  # Empty input, use default
                return default_filename

            choice_idx = int(choice) - 1
            if 0 <= choice_idx < len(personas):
                return personas[choice_idx]["filename"]
            else:
                print("Invalid selection. Please try again.")
        except (EOFError, OSError):
            return default_filename
        except ValueError:
            print("Please enter a valid number.")


def validate_persona(persona: Dict) -> bool:
    """Validate required persona fields"""
    required_fields = ["name", "description", "system_prompt"]
    return all(field in persona for field in required_fields)


def normalize_persona(persona: Dict) -> Dict:
    """Backfill optional persona fields so runtime modules can rely on a stable shape."""
    normalized = dict(persona or {})

    # Promote fields from nested 'personality' sub-dict when absent or empty at top level.
    # This handles persona files that store runtime-relevant keys under a 'personality' object.
    _PROMOTABLE_KEYS = (
        "speech_pattern",
        "style_modulation",
        "decision_profile",
        "settings",
        "memory_preferences",
        "relationship_dynamics",
        "human_traits",
    )
    personality_block = normalized.get("personality")
    if isinstance(personality_block, dict):
        for key in _PROMOTABLE_KEYS:
            top_val = normalized.get(key)
            if (top_val is None or top_val == {}) and key in personality_block:
                normalized[key] = personality_block[key]

    normalized.setdefault("core_values", [])
    normalized.setdefault("beliefs", {})
    normalized.setdefault("emotional_profile", {})
    normalized.setdefault("language_profile", {})
    normalized.setdefault("style_modulation", {})
    normalized.setdefault("decision_profile", {})
    normalized.setdefault("memory_preferences", {})
    normalized.setdefault("relationship_dynamics", {})
    normalized.setdefault("settings", {})
    from agent.human_traits import normalize_human_traits

    normalized["human_traits"] = normalize_human_traits(normalized)

    # Ensure response_style is a dict before calling setdefault
    response_style = normalized.get("response_style")
    if not isinstance(response_style, dict):
        response_style = {}
    response_style.setdefault("tone", "warm")
    response_style.setdefault("humor", "balanced")
    response_style.setdefault("brevity", "concise")
    response_style.setdefault("clarity", "prioritized")
    normalized["response_style"] = response_style

    # Ensure settings is a dict before calling setdefault
    settings = normalized.get("settings")
    if not isinstance(settings, dict):
        settings = {}
    settings.setdefault("language", "en")
    settings.setdefault("default_temperature", 0.7)
    settings.setdefault("personality_depth", "standard")
    normalized["settings"] = settings

    if normalized.get("name", "").strip().lower() == "curie":
        language_profile = normalized.get("language_profile")
        if not isinstance(language_profile, dict):
            language_profile = {}
        language_profile.setdefault("primary_language", "english")
        language_profile.setdefault("secondary_language", "french")
        french_cfg = language_profile.get("french_integration")
        if not isinstance(french_cfg, dict):
            french_cfg = {}
        french_cfg.setdefault("enabled", True)
        french_cfg.setdefault("target_frequency", "light")
        french_cfg.setdefault(
            "rule",
            "Keep English dominant and add short French phrases naturally.",
        )
        language_profile["french_integration"] = french_cfg
        normalized["language_profile"] = language_profile

    return normalized


def load_persona(filename=None, assets_dir="assets/personality") -> Dict:
    """Load persona from JSON file, with environment variable fallback"""
    # Load environment variables
    load_dotenv()

    # If no filename provided, check .env or ask user
    if not filename:
        filename = os.getenv("PERSONA_FILE")
        if not filename:
            filename = select_persona()

    # Ensure .json extension
    if not filename.endswith(".json"):
        filename += ".json"

    persona_path = os.path.join(assets_dir, filename)

    # Check if file exists
    if not os.path.isfile(persona_path):
        available = list_available_personas()
        print(f"\nWarning: Persona file '{filename}' not found!")
        print("Available personas:", [p["filename"] for p in available])

        if available:
            print(f"\nFalling back to first available persona: {available[0]['name']}")
            persona_path = os.path.join(assets_dir, available[0]["filename"])
        else:
            raise FileNotFoundError("No persona files available!")

    try:
        with open(persona_path, "r", encoding="utf-8") as f:
            persona = json.load(f)

            # Validate persona
            if not validate_persona(persona):
                raise ValueError("Invalid persona format: missing required fields")

            persona = normalize_persona(persona)

            print(f"\nLoaded persona: {persona.get('name', 'Unknown')}")
            return persona

    except json.JSONDecodeError as e:
        raise RuntimeError(f"Error parsing persona file: {str(e)}")
    except Exception as e:
        raise RuntimeError(f"Error loading persona file: {str(e)}")
