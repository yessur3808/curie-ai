"""Typed tool failures and safe conversation-facing error messages."""

from __future__ import annotations

import asyncio

from agent.capability_labels import (  # noqa: F401
    INTERNAL_TOOL_LABELS,
    NO_ARTICLE_LABELS as _NO_ARTICLE_LABELS,
    PLURAL_LABELS as _PLURAL_LABELS,
    humanize_capability_name,
    sanitize_internal_tool_identifiers,
)


class ToolExecutionError(RuntimeError):
    """An operational tool failure with a message safe to show to a user."""

    def __init__(self, message: str, *, user_message: str, retryable: bool = False):
        super().__init__(message)
        self.user_message = user_message
        self.retryable = retryable


class ProviderAccessError(ToolExecutionError):
    """Allowlisted provider diagnostics, never response bodies or auth material."""

    def __init__(self, *, provider, status, code, user_message, retryable=False):
        super().__init__(
            f"{provider}: {code} (HTTP {status})",
            user_message=user_message,
            retryable=retryable,
        )
        self.error_code = code
        self.http_status = status


class CapabilityUnavailableError(ToolExecutionError):
    """Availability changed before execution; do not expose raw probe details."""

    error_code = "capability_unavailable"

    def __init__(self, capability: str):
        label = humanize_capability_name(capability)
        subject = (
            label
            if (label[0].isupper() or label in _NO_ARTICLE_LABELS)
            else f"the {label}"
        )
        verb = "are" if label in _PLURAL_LABELS else "is"
        super().__init__(
            f"Capability {capability!r} is unavailable",
            user_message=(
                f"{subject[0].upper() + subject[1:]} {verb} currently unavailable, so it did not run. "
                "Check its connection or configuration before trying again."
            ),
        )


class SandboxCommandError(ToolExecutionError):
    """A command that failed inside, or while starting, the secure sandbox."""

    def __init__(self, command: str, exit_code: int, output: str):
        detail = output.strip() or "No diagnostic output was produced."
        namespace_failure = "creating new namespace failed" in detail.casefold()
        if namespace_failure:
            user_message = (
                "The secure command sandbox could not start because the host is "
                "temporarily out of process or namespace capacity. Nothing ran and "
                "nothing is still running. Please try again in a moment."
            )
        else:
            user_message = (
                f"The {command} command stopped with exit code {exit_code}. "
                "Nothing is still running. Check the task details or logs, then try again."
            )
        super().__init__(
            f"Command {command!r} exited with {exit_code}: {detail}",
            user_message=user_message,
            retryable=namespace_failure,
        )
        self.command = command
        self.exit_code = exit_code
        self.output = detail


def user_facing_tool_error(exc: BaseException, capability: str = "tool") -> str:
    """Return a bounded error that does not leak internals or imply background work."""
    if isinstance(exc, ToolExecutionError):
        return exc.user_message
    label = (
        "tool"
        if str(capability or "").strip().casefold() in {"", "tool"}
        else humanize_capability_name(capability)
    )
    subject = label if label[0].isupper() else f"The {label}"
    if label == "tool":
        subject = "The tool"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return (
            f"{subject} timed out before it finished. It has stopped and "
            "nothing is still running. Please try again."
        )
    if isinstance(exc, PermissionError):
        return f"{subject} was blocked by its safety policy, so nothing ran."
    return (
        f"{subject} ran into an internal error and stopped. "
        "Nothing is still running. Please try again."
    )
