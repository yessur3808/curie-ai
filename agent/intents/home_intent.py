"""Smart-home target parsing, alias rules, and retry/correction intent helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import re
from typing import Any


def home_target(value: str) -> str:
    target = re.sub(r"^[\s,]*(?:the\s+)?", "", value.strip(), flags=re.I)
    target = re.sub(
        r"[\s,]*(?:please|now|for me|at home|in the house|too|also|as well)[.!?\s]*$",
        "",
        target,
        flags=re.I,
    )
    named = re.search(
        r"\b(?:which\s+is\s+)?(?:called|named)\s+(?:the\s+)?(.+)$", target, re.I
    )
    if named:
        target = named.group(1)
    return target.strip(" \t.,!?\"'“”‘’")


def is_home_group_target(value: str) -> bool:
    """Return whether a target names a bounded device category, not one device."""
    words = [
        word
        for word in home_target(value).casefold().split()
        if word not in {"all", "every", "each", "both", "the", "my", "our"}
    ]
    return words in (["light"], ["lights"], ["lamp"], ["lamps"], ["bulb"], ["bulbs"])


def home_status_target(value: str) -> str:
    """Normalize natural whole-light phrases for a live inventory read."""
    target = home_target(value)
    if re.fullmatch(
        r"(?:both(?:\s+of)?|all|every|each)\s+(?:(?:the|my|our)\s+)?"
        r"(?:(?:controllable|connected|available|known|smart)\s+)?"
        r"(?:lights?|lamps?|bulbs?)",
        target,
        re.I,
    ):
        return "all lights"
    return target


def split_home_targets(value: str) -> list[str]:
    """Split an explicit list while preserving the single-target API."""
    target = home_target(value)
    parts = [
        home_target(part)
        for part in re.split(r"\s*(?:,|\band\b|&)\s*", target, flags=re.I)
        if part.strip()
    ]
    return [part for part in parts if part]


def home_control_params(target: str, state: str) -> dict[str, Any]:
    targets = split_home_targets(target)
    if len(targets) > 1:
        return {"target": "", "targets": targets, "state": state, "provider": ""}
    return {
        "target": targets[0] if targets else home_target(target),
        "state": state,
        "provider": "",
    }


def pronoun_kind(target: str) -> str | None:
    normalized = home_target(target).casefold()
    if not normalized or normalized in {
        "it",
        "that",
        "that one",
        "this",
        "this one",
        "device",
        "the device",
    }:
        return "singular"
    if normalized in {
        "them",
        "those",
        "those devices",
        "these",
        "these devices",
        "both",
        "both devices",
        "both of them",
        "all of them",
        "those two",
        "these two",
    }:
        return "plural"
    return None


def home_alias_request(command: str):
    """Recognize explicit owner instructions that teach Curie a device alias."""
    from agent.intent_router import ToolRequest, validate_tool_request

    patterns = (
        r"^(?:please\s+)?call\s+(?P<device>.+?)\s+(?P<quote>[\"'])(?P<alias>(?:(?!(?P=quote)).)+)(?P=quote)[.!?]?$",
        r"^(?P<device>.+?)\s+is\s+(?:the\s+)?(?P<alias>.+?)\s*,?\s*(?:please\s+)?(?:correlate|remember|associate|map)\b.+$",
        r"^(?:please\s+)?(?:remember|correlate|associate|map)\s+(?:that\s+)?(?P<device>.+?)\s+(?:is|means|with|to)\s+(?:the\s+)?(?P<alias>.+?)[.!?]?$",
    )
    for pattern in patterns:
        match = re.fullmatch(pattern, command.strip(), re.I | re.S)
        if not match:
            continue
        device = home_target(match.group("device"))
        if match.groupdict().get("quote"):
            alias = match.group("alias").strip()
        else:
            alias = home_target(match.group("alias"))
            alias = re.sub(
                r"\s+(?:when|from now on|in the future)\b.*$", "", alias, flags=re.I
            ).strip(" \t.,!?")
        params, error = validate_tool_request(
            "home_alias", {"device": device, "alias": alias}
        )
        return (
            ToolRequest("clarify", {"message": error})
            if error
            else ToolRequest(
                "home_alias",
                params or {},
                explanation=f"remember {alias!r} as an alias for {device!r}",
            )
        )
    if re.fullmatch(
        r"(?:please\s+)?call\s+.+\s+[\w.\"'-]{2,64}[.!?]?", command.strip(), re.I
    ):
        return ToolRequest(
            "clarify",
            {
                "message": (
                    "Please put the new alias in matching quotes so I can distinguish it from "
                    'the device name, for example: Call the desk lamp "Reading Light".'
                )
            },
        )
    return None


def home_control_request(command: str):
    from agent.intent_router import ToolRequest, validate_tool_request

    polite = (
        r"(?:(?:please|could you|can(?: you)?|would you)\s+)?"
        r"(?:(?:go ahead and|go on and)\s+)?"
    )
    kill = re.fullmatch(
        rf"^{polite}kill\s+(?:all\s+|the\s+)?(?P<target>.+?)(?:\s+please)?[.!?]?$",
        command.strip(),
        re.I | re.S,
    )
    if kill:
        target = home_target(kill.group("target"))
        params, error = validate_tool_request(
            "home_control", home_control_params(target, "off")
        )
        return (
            ToolRequest("clarify", {"message": error})
            if error
            else ToolRequest(
                "home_control", params or {}, explanation=f"turn {target} off"
            )
        )
    patterns = (
        rf"^{polite}(?P<target>.+?)\s+(?:can\s+)?(?:stay|remain)\s+"
        rf"(?P<state>on|off)(?:\s+please)?[.!?]?$",
        rf"^{polite}(?:turn|switch|power)\s+(?P<state>on|off)\s+(?P<target>.+)$",
        rf"^{polite}(?:turn|switch|power)\s+(?P<target>.+?)\s+(?P<state>on|off)(?:\s+please)?[.!?]?$",
    )
    for pattern in patterns:
        match = re.fullmatch(pattern, command.strip(), re.I | re.S)
        if not match:
            continue
        target = home_target(match.group("target"))
        if pronoun_kind(target):
            return ToolRequest(
                "clarify",
                {"message": "Which home device should I control? Please use its name."},
            )
        state = match.group("state").casefold()
        params, error = validate_tool_request(
            "home_control", home_control_params(target, state)
        )
        return (
            ToolRequest("clarify", {"message": error})
            if error
            else ToolRequest(
                "home_control", params or {}, explanation=f"turn {target} {state}"
            )
        )
    return None


def recent_explicit_home_targets(history: Iterable[Any] | None) -> list[str]:
    """Recover the most recent explicitly named device set from user turns."""
    from agent.intent_router import classify_request

    for item in reversed(list(history or [])[-8:]):
        if isinstance(item, Mapping):
            role, content = item.get("role"), item.get("content")
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            role, content = item[0], item[1]
        else:
            continue
        if str(role).casefold() != "user" or not isinstance(content, str):
            continue
        previous = classify_request(content)
        if previous and previous.action in {"home_status", "home_control"}:
            targets = [
                home_target(str(value)) for value in previous.params.get("targets", ())
            ]
            target = home_target(str(previous.params.get("target") or ""))
            if target:
                targets.insert(0, target)
            targets = [value for value in targets if value and not pronoun_kind(value)]
            if targets:
                return targets
    return []


def retry_home_request(command: str, history: Iterable[Any] | None):
    from agent.intent_router import ToolRequest, classify_request

    if not re.fullmatch(
        r"(?:please\s+)?(?:try|do|send)(?:\s+(?:it|that|the command))?\s+again[.!?]?",
        command.strip(),
        re.I,
    ):
        return None
    recent = list(history or [])[-8:]
    assistant_messages: list[str] = []
    for item in recent[-4:]:
        if isinstance(item, Mapping):
            role, content = item.get("role"), item.get("content")
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            role, content = item[0], item[1]
        else:
            continue
        if str(role).casefold() == "assistant":
            assistant_messages.append(str(content or ""))
    assistant_text = " ".join(assistant_messages).casefold()
    if not re.search(
        r"didn.?t take effect|still reports|couldn.?t verify|couldn.?t find|can.?t reach|failed|not yet",
        assistant_text,
    ):
        return None
    for item in reversed(recent):
        if isinstance(item, Mapping):
            role, content = item.get("role"), item.get("content")
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            role, content = item[0], item[1]
        else:
            continue
        if str(role).casefold() != "user" or not isinstance(content, str):
            continue
        previous = classify_request(content)
        if previous and previous.action == "home_control":
            return ToolRequest(
                "home_control",
                dict(previous.params),
                explanation="retry the most recent failed smart-home command",
            )
    return None


def corrective_home_request(command: str, history: Iterable[Any] | None):
    """Retry a recent device goal when the user reports the opposite state."""
    from agent.intent_router import ToolRequest, classify_request

    report = re.fullmatch(
        r"(?:the\s+)?(?P<target>.+?)\s+(?:is|stayed|remains?)\s+"
        r"(?:still\s+)?(?P<state>on|off)[.!?]?",
        command.strip(),
        re.I | re.S,
    )
    if not report:
        return None
    reported_state = report.group("state").casefold()
    for item in reversed(list(history or [])[-8:]):
        if isinstance(item, Mapping):
            role, content = item.get("role"), item.get("content")
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            role, content = item[0], item[1]
        else:
            continue
        if str(role).casefold() != "user" or not isinstance(content, str):
            continue
        previous = classify_request(content)
        if not previous or previous.action != "home_control":
            continue
        requested_state = str(previous.params.get("state") or "")
        if requested_state and requested_state != reported_state:
            return ToolRequest(
                "home_control",
                dict(previous.params),
                explanation="retry the active smart-home goal after a contradictory state report",
            )
        return None
    return None


__all__ = [
    "corrective_home_request",
    "home_alias_request",
    "home_control_params",
    "home_control_request",
    "home_status_target",
    "home_target",
    "is_home_group_target",
    "pronoun_kind",
    "recent_explicit_home_targets",
    "retry_home_request",
    "split_home_targets",
]
