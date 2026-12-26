"""Authenticated single-owner extensions to the trained voice bridge."""

import os


def enabled(name: str) -> bool:
    return os.getenv(name, "").strip().lower() == "true"


def owner() -> str:
    return os.getenv("CURIE_COMPANION_OWNER", "").strip()
