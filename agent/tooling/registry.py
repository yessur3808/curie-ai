"""One authoritative registry for discovery, routing, policy, and execution."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import importlib
import os
import re
import threading
from collections.abc import Iterable, Mapping
from typing import Any
import weakref

from agent.tooling.contracts import (
    CapabilityDefinition,
    CompensationPolicy,
    IdempotencyPolicy,
    ResourcePolicy,
    Tool,
    ToolContext,
    ToolResult,
    VerificationPolicy,
)
from services.backpressure import runtime_backpressure

_OBJECT = {"type": "object", "properties": {}}
_TEXT_INPUT = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}
_TEXT_OUTPUT = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}


def _schema_for(name: str) -> Mapping[str, Any]:
    return {
        "observatory_project_analytics": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "project": {"type": "string"},
                "days": {"type": "integer", "enum": [7, 30, 90]},
            },
        },
        "bus_arrivals": {
            "type": "object",
            "properties": {
                key: {"type": "string"}
                for key in (
                    "query",
                    "operator",
                    "route",
                    "origin",
                    "destination",
                    "direction",
                    "service_type",
                )
            },
        },
        "weather": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        "market_research": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        "calculator": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        "memory_search": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
        "research": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        "inspect_project": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
        },
        "create_directory": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
        "create_python_project": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
        "run_tests": {"type": "object", "properties": {"path": {"type": "string"}}},
        "project_change": {
            "type": "object",
            "properties": {
                "request": {"type": "string"},
                "path": {"type": "string"},
                "run_tests": {"type": "boolean"},
                "preview_id": {"type": "string"},
                "preview_hash": {"type": "string"},
            },
            "required": ["preview_id", "preview_hash"],
        },
        "organize_files": {
            "type": "object",
            "properties": {
                "preview_id": {"type": "string"},
                "preview_hash": {"type": "string"},
            },
            "required": ["preview_id", "preview_hash"],
        },
        "draft_note": {
            "type": "object",
            "properties": {
                "preview_id": {"type": "string"},
                "preview_hash": {"type": "string"},
            },
            "required": ["preview_id", "preview_hash"],
        },
        "github_contribution_scan": {
            "type": "object",
            "properties": {"topic": {"type": "string"}},
        },
        "github_contribution_publish": {
            "type": "object",
            "properties": {
                "preview_id": {"type": "string"},
                "preview_hash": {"type": "string"},
            },
            "required": ["preview_id", "preview_hash"],
        },
        "gmail_search": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["query"],
        },
        "gmail_read": {
            "type": "object",
            "properties": {"message_id": {"type": "string"}},
            "required": ["message_id"],
        },
        "gmail_send": {
            "type": "object",
            "properties": {
                "recipient": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["recipient", "subject", "body"],
        },
        "calendar_list": {
            "type": "object",
            "properties": {
                "time_min": {"type": "string"},
                "time_max": {"type": "string"},
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["time_min", "time_max"],
        },
        "calendar_create": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "timezone": {"type": "string"},
                "description": {"type": "string"},
                "location": {"type": "string"},
            },
            "required": ["summary", "start", "end", "timezone"],
        },
        "flight_track": {
            "type": "object",
            "properties": {
                "flight_number": {"type": "string"},
                "date": {"type": "string"},
            },
            "required": ["flight_number"],
        },
        "places_search": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
                "open_now": {"type": "boolean"},
                "latitude": {"type": "number"},
                "longitude": {"type": "number"},
                "radius_meters": {"type": "number"},
            },
            "required": ["query"],
        },
        "dashboard_snapshot": _OBJECT,
        "reminder_list": _OBJECT,
        "reminder_create": {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "due_at": {"type": "string"},
                "platform": {"type": "string"},
            },
            "required": ["message", "due_at"],
        },
        "reminder_delete": {
            "type": "object",
            "properties": {"index": {"type": "integer"}},
        },
        "x_search": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["query"],
        },
        "x_read": {
            "type": "object",
            "properties": {"post_id": {"type": "string"}},
            "required": ["post_id"],
        },
        "x_post": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "x_reply": {
            "type": "object",
            "properties": {"post_id": {"type": "string"}, "text": {"type": "string"}},
            "required": ["post_id", "text"],
        },
        "x_dm_read": {"type": "object", "properties": {"limit": {"type": "integer"}}},
        "x_dm_send": {
            "type": "object",
            "properties": {
                "participant_id": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["participant_id", "text"],
        },
        "browser_open": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
        "browser_snapshot": _OBJECT,
        "browser_click": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "browser_fill": {
            "type": "object",
            "properties": {"label": {"type": "string"}, "value": {"type": "string"}},
            "required": ["label", "value"],
        },
        "browser_close": _OBJECT,
        "home_status": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "provider": {"type": "string"},
            },
        },
        "home_control": {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "targets": {"type": "array"},
                "state": {"type": "string", "enum": ["on", "off"]},
                "provider": {"type": "string"},
            },
            "required": ["state"],
        },
        "home_alias": {
            "type": "object",
            "properties": {
                "device": {"type": "string"},
                "alias": {"type": "string"},
            },
            "required": ["device", "alias"],
        },
        "home_alias_reject": {
            "type": "object",
            "properties": {"alias": {"type": "string"}},
            "required": ["alias"],
        },
    }.get(name, _OBJECT)


def _validate(schema: Mapping[str, Any], value: Mapping[str, Any]) -> None:
    if schema.get("type") != "object" or not isinstance(value, Mapping):
        raise ValueError("Capability input must be an object")
    missing = [key for key in schema.get("required", ()) if key not in value]
    if missing:
        raise ValueError(f"Missing required parameters: {', '.join(missing)}")
    types = {
        "string": str,
        "boolean": bool,
        "integer": int,
        "number": (int, float),
        "array": (list, tuple),
    }
    for key, item in schema.get("properties", {}).items():
        if key in value and item.get("type") in types:
            expected = item["type"]
            val = value[key]
            if expected in {"integer", "number"} and isinstance(val, bool):
                raise ValueError(f"Parameter {key!r} must be {expected}")
            if not isinstance(val, types[expected]):
                raise ValueError(f"Parameter {key!r} must be {expected}")
        if key in value and item.get("enum") and value[key] not in item["enum"]:
            raise ValueError(
                f"Parameter {key!r} must be one of {', '.join(map(str, item['enum']))}"
            )


def _execution_policies(
    name: str, read_only: bool
) -> tuple[VerificationPolicy, IdempotencyPolicy, CompensationPolicy]:
    if read_only:
        return (
            VerificationPolicy(fallback="not_required"),
            IdempotencyPolicy("read_only", True),
            CompensationPolicy(approval_required=False),
        )
    if name == "home_control":
        return (
            VerificationPolicy(
                True,
                "home_status",
                "power == desired_state",
                5.0,
                "report_per_device_contradiction",
                "report_unverified",
            ),
            IdempotencyPolicy("state_reconciled", True),
            CompensationPolicy("home_control", True, True),
        )
    if name == "emergency_stop":
        return (
            VerificationPolicy(
                True,
                None,
                "all owner-scoped cancellable work is marked cancelled",
                0.0,
                "report_remaining_work",
                "report_unverified",
            ),
            IdempotencyPolicy("state_reconciled", True),
            CompensationPolicy(approval_required=False),
        )
    if name == "home_alias":
        return (
            VerificationPolicy(
                True,
                None,
                "alias_record reflects requested status",
                0.0,
                "reject_result",
                "report_unverified",
            ),
            IdempotencyPolicy("state_reconciled", True),
            CompensationPolicy("home_alias_reject", True, False),
        )
    if name == "home_alias_reject":
        return (
            VerificationPolicy(
                True,
                None,
                "alias record is an owner-scoped rejection tombstone",
                0.0,
                "reject_result",
                "report_unverified",
            ),
            IdempotencyPolicy("state_reconciled", True),
            CompensationPolicy("home_alias", True, True),
        )
    if name in {"gmail_send", "calendar_create", "x_post", "x_reply", "x_dm_send"}:
        return (
            VerificationPolicy(
                False,
                None,
                "provider receipt accepted",
                0.0,
                "never_claim_delivery_without_receipt",
                "report_receipt_only",
            ),
            IdempotencyPolicy("receipt_only", False),
            CompensationPolicy(),
        )
    return (
        VerificationPolicy(
            False,
            None,
            "capability-specific result evidence",
            0.0,
            "report_contradiction",
            "report_unverified",
        ),
        IdempotencyPolicy("none", False),
        CompensationPolicy(),
    )


def definition(tool: Tool, **overrides: Any) -> CapabilityDefinition:
    read_only, name = bool(getattr(tool, "read_only", True)), str(tool.name)
    verification, idempotency, compensation = _execution_policies(name, read_only)
    return CapabilityDefinition(
        name=name,
        version="1.0",
        display_name=overrides.pop("display_name", name.replace("_", " ").title()),
        description=overrides.pop(
            "description", f"Execute Curie's {name.replace('_', ' ')} capability."
        ),
        examples=tuple(overrides.pop("examples", ())),
        input_schema=overrides.pop("input_schema", _schema_for(name)),
        output_schema=overrides.pop("output_schema", _TEXT_OUTPUT),
        executor=tool,
        risk="read_only" if read_only else "mutating",
        approval_policy=overrides.pop(
            "approval_policy", "never" if read_only else "per_invocation"
        ),
        required_permissions=frozenset(overrides.pop("required_permissions", ())),
        resource_policy=overrides.pop(
            "resource_policy",
            ResourcePolicy(network=name in {"weather", "research", "bus_arrivals"}),
        ),
        verification=overrides.pop("verification", verification),
        idempotency=overrides.pop("idempotency", idempotency),
        compensation=overrides.pop("compensation", compensation),
        **overrides,
    )


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool | CapabilityDefinition] = ()):
        self._capabilities: dict[str, CapabilityDefinition] = {}
        self._routing_hints: dict[str, str] = {}
        self._semaphores_lock = threading.Lock()
        self._loop_semaphores: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[str, asyncio.Semaphore]
        ] = weakref.WeakKeyDictionary()
        for tool in tools:
            self.register(tool)

    def _semaphore_for(self, name: str, limit: int) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        with self._semaphores_lock:
            per_loop = self._loop_semaphores.setdefault(loop, {})
            sem = per_loop.get(name)
            if sem is None:
                sem = asyncio.Semaphore(limit)
                per_loop[name] = sem
            return sem

    def register(self, item: Tool | CapabilityDefinition) -> None:
        capability = (
            item if isinstance(item, CapabilityDefinition) else definition(item)
        )
        if capability.risk == "mutating" and capability.idempotency.mode == "read_only":
            verification, idempotency, compensation = _execution_policies(
                capability.name, False
            )
            capability = replace(
                capability,
                verification=verification,
                idempotency=idempotency,
                compensation=compensation,
            )
        name = capability.name.strip()
        if not name:
            raise ValueError("Capability name cannot be empty")
        if name in self._capabilities:
            raise ValueError(f"Capability {name!r} is already registered")
        if capability.risk not in {"read_only", "mutating"}:
            raise ValueError(f"Capability {name!r} has invalid risk classification")
        if not capability.input_schema or not capability.output_schema:
            raise ValueError(f"Capability {name!r} requires input and output schemas")
        for hint in capability.routing_hints:
            normalized = hint.strip().casefold()
            if normalized in self._routing_hints:
                raise ValueError(
                    f"Ambiguous route {hint!r} belongs to {self._routing_hints[normalized]!r} and {name!r}"
                )
            re.compile(hint)
            self._routing_hints[normalized] = name
        self._capabilities[name] = capability

    def reset(self) -> None:
        self._capabilities.clear()
        self._routing_hints.clear()
        with self._semaphores_lock:
            self._loop_semaphores.clear()

    def get(self, name: str) -> CapabilityDefinition:
        try:
            return self._capabilities[name]
        except KeyError as exc:
            raise KeyError(f"Unknown capability: {name}") from exc

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._capabilities))

    def all(self) -> list[CapabilityDefinition]:
        return sorted(
            self._capabilities.values(), key=lambda item: (item.category, item.name)
        )

    def available_tools(self) -> list[CapabilityDefinition]:
        return [item for item in self.all() if item.available]

    def by_category(self, category: str) -> list[CapabilityDefinition]:
        return [item for item in self.all() if item.category == category]

    def by_tag(self, tag: str) -> list[CapabilityDefinition]:
        return [item for item in self.all() if tag in item.tags]

    def reload(self) -> None:
        return None

    def summary(self) -> dict[str, Any]:
        items, categories = self.all(), {}
        for item in items:
            categories.setdefault(item.category, []).append(item.as_dict())
        return {
            "total": len(items),
            "available": sum(item.available for item in items),
            "unavailable": sum(not item.available for item in items),
            "categories": categories,
        }

    def select(self, text: str) -> CapabilityDefinition | None:
        for capability in self._capabilities.values():
            if (
                capability.chat_routable
                and capability.available
                and any(
                    re.search(hint, text, re.I) for hint in capability.routing_hints
                )
            ):
                return capability
        return None

    def diagnostics(self, context: ToolContext | None = None) -> list[dict[str, Any]]:
        rows = []
        for capability in self.all():
            available, reason = capability.availability()
            if not available:
                status = "dependency_missing"
            elif (
                context
                and context.permissions is not None
                and not capability.required_permissions <= context.permissions
            ):
                status, reason = (
                    "permission_blocked",
                    "Required permission is not granted",
                )
            elif capability.chat_routable:
                status = "reachable"
            else:
                status, reason = "registered", reason or "Not routed from normal chat"
            rows.append({"name": capability.name, "status": status, "reason": reason})
        return rows

    async def execute(
        self, name: str, params: Mapping[str, Any], context: ToolContext
    ) -> ToolResult:
        capability = self.get(name)
        available, reason = capability.availability()
        if not available:
            from agent.tooling.errors import CapabilityUnavailableError

            raise CapabilityUnavailableError(name)
        _validate(capability.input_schema, params)
        if capability.required_permissions:
            if (
                context.permissions is None
                or not capability.required_permissions <= context.permissions
            ):
                raise PermissionError(f"Missing permissions for capability {name!r}")
        if capability.approval_policy == "per_invocation" and not context.approved:
            raise PermissionError(
                f"Capability {name!r} requires per-invocation approval"
            )
        async with runtime_backpressure.tool_slot(
            owner_id=context.internal_id,
            mutating=capability.risk == "mutating",
        ):
            semaphore = self._semaphore_for(
                name, capability.resource_policy.concurrency_limit
            )
            async with semaphore:
                result = await asyncio.wait_for(
                    capability.executor.execute(params, context),
                    timeout=capability.resource_policy.timeout_seconds,
                )
        if not isinstance(result, ToolResult):
            raise TypeError(
                f"Capability {name!r} returned {type(result).__name__}, expected ToolResult"
            )
        if len(result.text.encode()) > capability.resource_policy.max_output_bytes:
            raise ValueError(f"Capability {name!r} exceeded its output limit")
        return result


def _module_probe(module: str):
    def probe() -> tuple[bool, str | None]:
        try:
            importlib.import_module(module)
            return True, None
        except ImportError as exc:
            return False, f"Dependency missing: {exc}"

    return probe


class _ComponentTool:
    read_only = True

    def __init__(self, name: str):
        self.name = name

    async def execute(self, params, context) -> ToolResult:
        return ToolResult(f"{self.name} is registered as an operational component.")


def _dependency_probe(module: str, env: tuple[str, ...] = ()):
    def probe() -> tuple[bool, str | None]:
        import os

        missing = [name for name in env if not os.getenv(name)]
        if missing:
            return False, f"Missing configuration: {', '.join(missing)}"
        return _module_probe(module)()

    return probe


def _coding_service_probe() -> tuple[bool, str | None]:
    import os

    if os.getenv("CURIE_ENABLE_LEGACY_CODING_TOOLS", "false").casefold() != "true":
        return False, "Legacy standalone coding service is quarantined by default"
    if os.getenv("RUN_CODING_SERVICE", "false").casefold() != "true":
        return False, "Standalone coding service is disabled"
    credentials = ("GITHUB_TOKEN", "GITLAB_TOKEN", "BITBUCKET_APP_PASSWORD")
    if not any(os.getenv(name) for name in credentials):
        return False, "No supported code-host credentials are configured"
    return _module_probe("services.coding_service")()


def _build_runtime_registry() -> ToolRegistry:
    from agent.tooling.account_tools import (
        CalendarCreateTool,
        CalendarListTool,
        GmailReadTool,
        GmailSearchTool,
        GmailSendTool,
        XPostTool,
        XReadDMsTool,
        XReadTool,
        XReplyTool,
        XSearchTool,
        XSendDMTool,
    )
    from agent.tooling.context_tools import (
        DashboardSnapshotTool,
        FlightTrackerTool,
        PlacesSearchTool,
    )
    from agent.tooling.browser_tools import (
        BrowserClickTool,
        BrowserCloseTool,
        BrowserFillTool,
        BrowserOpenTool,
        BrowserSnapshotTool,
    )
    from agent.tooling.project_tools import (
        CreateDirectoryTool,
        CreatePythonProjectTool,
        DraftNoteTool,
        InspectProjectTool,
        OrganizeFilesTool,
        ProjectChangeTool,
        RunTestsTool,
    )
    from agent.tooling.github_contribution_tools import (
        GitHubContributionPublishTool,
        GitHubContributionScanTool,
    )
    from agent.tooling.conversion_tool import ConversionTool
    from agent.tooling.math_tool import CalculatorTool
    from agent.tooling.control_tools import EmergencyStopTool
    from agent.tooling.research_tool import ResearchTool
    from agent.tooling.letta_tools import LettaSpecialistTool
    from services.letta_specialists import available as letta_available
    from agent.tooling.specialist_tools import (
        SpecialistTool,
        browser,
        coding,
        http_interceptor,
        navigation,
        network_analyzer,
        network_scanner,
        scheduler,
        trip_planner,
    )
    from agent.tooling.system_tools import HardwareTool, NetworkSpeedTool, RamUsageTool
    from agent.tooling.smart_home_tools import (
        HomeAliasRejectTool,
        HomeAliasTool,
        HomeControlTool,
        HomeStatusTool,
    )
    from agent.tooling.scheduler_tools import (
        ReminderCreateTool,
        ReminderDeleteTool,
        ReminderListTool,
    )
    from agent.tooling.bus_tool import BusArrivalsTool
    from agent.tooling.observatory_tool import ObservatoryProjectAnalyticsTool
    from agent.tooling.weather_tool import WeatherTool
    from agent.tooling.memory_tool import MemorySearchTool
    from agent.tooling.market_research import MarketResearchTool
    from agent.tooling.schwab_tool import SchwabPortfolioTool
    from services.observatory_analytics import observatory_analytics_available

    gmail_probe = _dependency_probe(
        "connectors.google_oauth",
        (
            "GOOGLE_OAUTH_CLIENT_ID",
            "GOOGLE_OAUTH_REDIRECT_URI",
            "CURIE_CREDENTIAL_KEY",
        ),
    )
    calendar_probe = _dependency_probe(
        "connectors.google_oauth",
        (
            "GOOGLE_OAUTH_CLIENT_ID",
            "GOOGLE_OAUTH_REDIRECT_URI",
            "CURIE_CREDENTIAL_KEY",
        ),
    )
    x_probe = _dependency_probe(
        "connectors.twitter",
        ("X_OAUTH_CLIENT_ID", "X_OAUTH_REDIRECT_URI", "CURIE_CREDENTIAL_KEY"),
    )
    capabilities = [
        definition(
            MemorySearchTool(),
            description="Search the owner's personal memory, people/places/projects entities, ongoing threads, open loops, and saved attachment notes.",
            examples=(
                "What did I tell you about Maya last week?",
                "Find that receipt photo I sent earlier",
            ),
            resource_policy=ResourcePolicy(timeout_seconds=5, concurrency_limit=4),
            tags=("memory", "personal", "search", "read"),
        ),
        definition(
            MarketResearchTool(),
            description="Read price history, trend and risk for stocks, ETFs and funds with /market SYMBOL [SYMBOL ...]. Use /options SYMBOL for option chains (owner token or historical AAPL demo), /options call|put STRIKE PREMIUM FINAL_PRICE for hypothetical long payoff. No account access or trading.",
            examples=("/market SPY QQQ", "Research NVDA stock", "/options AAPL"),
            resource_policy=ResourcePolicy(
                timeout_seconds=12, concurrency_limit=3, network=True
            ),
            tags=("markets", "stocks", "options", "etf", "read"),
        ),
        definition(
            SchwabPortfolioTool(),
            description="Read the owner's Charles Schwab portfolio balances and positions. Reports setup requirements if disconnected. No trading capability.",
            examples=("Show my Schwab portfolio", "How is my stock portfolio doing?"),
            resource_policy=ResourcePolicy(
                timeout_seconds=45, concurrency_limit=1, network=True
            ),
            tags=("schwab", "portfolio", "stocks", "read"),
        ),
        definition(
            ObservatoryProjectAnalyticsTool(),
            description="Read aggregate GA4 page views, active users, sessions, and period comparisons for projects configured in Curie Observatory.",
            examples=(
                "Did my Atmosphere website get any views lately?",
                "Show Personal website analytics for the last 7 days",
            ),
            availability_probe=observatory_analytics_available,
            resource_policy=ResourcePolicy(timeout_seconds=5, concurrency_limit=2),
            tags=("observatory", "analytics", "ga4", "projects", "read"),
        ),
        definition(
            BusArrivalsTool(),
            description="Check official live KMB and Citybus arrivals by route, boarding stop and destination, including morning and return commutes.",
            examples=(
                "Check my evening bus commute",
                "18X from Ka On Street to Healthy Village",
                "KMB 1A from Star Ferry to Sau Mau Ping",
            ),
            tags=("bus", "transit", "commute", "live"),
        ),
        definition(
            EmergencyStopTool(),
            description="Stop all owner-scoped cancellable work immediately.",
            approval_policy="never",
            tags=("control", "safety", "tasks"),
        ),
        definition(
            WeatherTool(),
            description="Get weather from a live source.",
            tags=("weather", "live"),
        ),
        definition(
            RamUsageTool(),
            description="Inspect current memory usage.",
            chat_routable=False,
            tags=("system",),
        ),
        definition(
            HardwareTool(),
            description="Inspect local hardware.",
            chat_routable=False,
            tags=("system", "hardware"),
        ),
        definition(
            NetworkSpeedTool(),
            description="Measure current download speed, upload speed, and latency from Curie's host.",
            resource_policy=ResourcePolicy(
                timeout_seconds=50, concurrency_limit=1, network=True
            ),
            tags=("system", "network", "live"),
        ),
        definition(
            GmailSearchTool(),
            availability_probe=gmail_probe,
            resource_policy=ResourcePolicy(
                timeout_seconds=45, concurrency_limit=2, network=True
            ),
            tags=("gmail", "email", "read"),
        ),
        definition(
            GmailReadTool(),
            availability_probe=gmail_probe,
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=2, network=True
            ),
            tags=("gmail", "email", "read"),
        ),
        definition(
            GmailSendTool(),
            availability_probe=gmail_probe,
            required_permissions=("gmail_send",),
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=1, network=True
            ),
            audit_redactions=frozenset({"body"}),
            tags=("gmail", "email", "write"),
        ),
        definition(
            CalendarListTool(),
            description="Read a bounded window from the owner's Google Calendar and cache it for proactive agenda reminders.",
            availability_probe=calendar_probe,
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=2, network=True
            ),
            tags=("google", "calendar", "schedule", "read", "proactive"),
        ),
        definition(
            CalendarCreateTool(),
            description="Create one Google Calendar event after a complete preview and fresh approval.",
            availability_probe=calendar_probe,
            required_permissions=("calendar_write",),
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=1, network=True
            ),
            audit_redactions=frozenset({"description"}),
            tags=("google", "calendar", "schedule", "write"),
        ),
        definition(
            FlightTrackerTool(),
            description="Track a flight with schedule, terminal, gate, delay, live-position data when configured, and current map links.",
            examples=("Track CX101", "Where is BA28 right now?"),
            resource_policy=ResourcePolicy(
                timeout_seconds=35, concurrency_limit=2, network=True
            ),
            tags=("flight", "travel", "live", "maps"),
        ),
        definition(
            PlacesSearchTool(),
            description="Find restaurants, doctors, stores, coffee shops, post offices, and other places with Google Maps links and live details when configured.",
            examples=("Find a coffee shop near Central", "Show doctors near me"),
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=2, network=True
            ),
            tags=("maps", "places", "local", "recommendations"),
        ),
        definition(
            DashboardSnapshotTool(),
            description="Read Curie AI operational health: instances, models, connectors, tasks, host resources, errors, and readiness. This is not website analytics.",
            resource_policy=ResourcePolicy(timeout_seconds=15, concurrency_limit=1),
            tags=("dashboard", "health", "telemetry", "self-awareness"),
        ),
        definition(
            ReminderListTool(),
            description="List the owner's scheduled reminders from the durable task engine.",
            tags=("schedule", "reminder", "tasks", "read"),
        ),
        definition(
            ReminderCreateTool(),
            description="Preview and schedule exactly one durable reminder after approval.",
            tags=("schedule", "reminder", "tasks", "write", "preview"),
        ),
        definition(
            ReminderDeleteTool(),
            description="Preview and remove selected durable reminders after approval.",
            tags=("schedule", "reminder", "tasks", "write", "preview"),
        ),
        definition(
            XSearchTool(),
            availability_probe=x_probe,
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=2, network=True
            ),
            tags=("x", "social", "read"),
        ),
        definition(
            XReadTool(),
            availability_probe=x_probe,
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=2, network=True
            ),
            tags=("x", "social", "read"),
        ),
        definition(
            XPostTool(),
            availability_probe=x_probe,
            required_permissions=("x_write",),
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=1, network=True
            ),
            audit_redactions=frozenset({"text"}),
            tags=("x", "social", "write"),
        ),
        definition(
            XReplyTool(),
            availability_probe=x_probe,
            required_permissions=("x_write",),
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=1, network=True
            ),
            audit_redactions=frozenset({"text"}),
            tags=("x", "social", "write"),
        ),
        definition(
            XReadDMsTool(),
            availability_probe=x_probe,
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=1, network=True
            ),
            audit_redactions=frozenset({"text"}),
            tags=("x", "dm", "read"),
        ),
        definition(
            XSendDMTool(),
            availability_probe=x_probe,
            required_permissions=("x_dm_write",),
            resource_policy=ResourcePolicy(
                timeout_seconds=30, concurrency_limit=1, network=True
            ),
            audit_redactions=frozenset({"text"}),
            tags=("x", "dm", "write"),
        ),
        definition(
            BrowserOpenTool(),
            availability_probe=_module_probe("playwright.async_api"),
            resource_policy=ResourcePolicy(
                timeout_seconds=45, concurrency_limit=2, network=True
            ),
            tags=("browser", "interactive", "read"),
        ),
        definition(
            BrowserSnapshotTool(),
            availability_probe=_module_probe("playwright.async_api"),
            resource_policy=ResourcePolicy(timeout_seconds=20, concurrency_limit=2),
            tags=("browser", "interactive", "read"),
        ),
        definition(
            BrowserClickTool(),
            availability_probe=_module_probe("playwright.async_api"),
            required_permissions=("browser_interact",),
            resource_policy=ResourcePolicy(
                timeout_seconds=45, concurrency_limit=1, network=True
            ),
            tags=("browser", "interactive", "write"),
        ),
        definition(
            BrowserFillTool(),
            availability_probe=_module_probe("playwright.async_api"),
            required_permissions=("browser_interact",),
            resource_policy=ResourcePolicy(timeout_seconds=30, concurrency_limit=1),
            audit_redactions=frozenset({"value"}),
            tags=("browser", "interactive", "write"),
        ),
        definition(
            BrowserCloseTool(),
            availability_probe=_module_probe("playwright.async_api"),
            resource_policy=ResourcePolicy(timeout_seconds=20, concurrency_limit=2),
            tags=("browser", "interactive"),
        ),
        definition(
            ResearchTool(),
            description="Research current information using live sources.",
            tags=("web", "research"),
        ),
        definition(
            InspectProjectTool(),
            description="Inspect an allowed project root.",
            tags=("coding", "filesystem"),
        ),
        definition(
            CreateDirectoryTool(),
            approval_policy="runtime",
            required_permissions=("write_project",),
            tags=("coding", "filesystem"),
        ),
        definition(
            CreatePythonProjectTool(),
            approval_policy="runtime",
            required_permissions=("write_project",),
            tags=("coding",),
        ),
        definition(
            RunTestsTool(),
            description="Run tests inside the command sandbox.",
            tags=("coding", "testing"),
        ),
        definition(
            ProjectChangeTool(),
            required_permissions=("write_project",),
            description="Generate an exact code diff, show it before approval, and apply only that immutable reviewed patch.",
            resource_policy=ResourcePolicy(timeout_seconds=180, concurrency_limit=1),
            tags=("coding", "filesystem", "preview", "approval"),
        ),
        definition(
            OrganizeFilesTool(),
            required_permissions=("write_project",),
            description="Preview exact selected-file moves and apply them only after approval.",
            tags=("filesystem", "organization", "preview", "approval"),
        ),
        definition(
            DraftNoteTool(),
            required_permissions=("write_project",),
            description="Preview an exact note diff and save it only after approval.",
            tags=("notes", "filesystem", "preview", "approval"),
        ),
        definition(
            GitHubContributionScanTool(),
            description="Find a suitable good-first issue and use separate reasoning and coding model roles to prepare a bounded patch for review.",
            availability_probe=_module_probe("github"),
            resource_policy=ResourcePolicy(
                timeout_seconds=240, concurrency_limit=1, network=True
            ),
            tags=("github", "open-source", "coding", "proactive", "preview"),
        ),
        definition(
            GitHubContributionPublishTool(),
            description="Push exactly one approved immutable contribution branch and open a pull request when GitHub permits it.",
            availability_probe=_module_probe("github"),
            required_permissions=("github_write",),
            resource_policy=ResourcePolicy(
                timeout_seconds=120, concurrency_limit=1, network=True
            ),
            audit_redactions=frozenset({"preview_hash"}),
            tags=("github", "open-source", "coding", "write", "approval"),
        ),
        definition(
            HomeStatusTool(),
            description="Read and analyze normalized status and telemetry across Curie's configured home devices.",
            examples=("What's running at home?", "Is the bedroom lamp on?"),
            resource_policy=ResourcePolicy(
                timeout_seconds=60, concurrency_limit=2, network=True
            ),
            tags=("smart-home", "iot", "status"),
        ),
        definition(
            HomeControlTool(),
            description="Turn one or more unambiguously resolved smart-home devices on or off and verify their resulting state.",
            examples=(
                "Turn off the desk plug",
                "Switch the floor lamp and TV light on",
            ),
            approval_policy="never",
            required_permissions=("home_control",),
            resource_policy=ResourcePolicy(
                timeout_seconds=60, concurrency_limit=1, network=True
            ),
            tags=("smart-home", "iot", "control"),
        ),
        definition(
            HomeAliasTool(),
            description="Remember an owner-scoped natural-language alias for a smart-home device.",
            examples=("Remember that AI Sync Box strip is the TV light",),
            approval_policy="never",
            required_permissions=("home_control",),
            resource_policy=ResourcePolicy(
                timeout_seconds=60, concurrency_limit=1, network=True
            ),
            tags=("smart-home", "iot", "memory"),
        ),
        definition(
            HomeAliasRejectTool(),
            description="Reject an incorrect owner-scoped smart-home alias immediately.",
            examples=("There is no device called DreamView",),
            approval_policy="never",
            required_permissions=("home_control",),
            resource_policy=ResourcePolicy(timeout_seconds=15, concurrency_limit=1),
            tags=("smart-home", "iot", "memory", "correction"),
        ),
        definition(
            CalculatorTool(),
            display_name="Deterministic Calculator",
            description="Compute exact arithmetic, percentages, discounts, tips, duration sums, and elapsed clock-time ranges deterministically.",
            examples=(
                "I worked 9:15am to 11:40am and 1:20pm to 4:05pm, how long total?",
                "What is 18% tip on 64.50?",
                "17 * 24 + 89",
            ),
            resource_policy=ResourcePolicy(timeout_seconds=2, concurrency_limit=8),
            tags=("math", "calculator", "time", "read"),
        ),
        definition(
            ConversionTool(),
            display_name="Unit and Currency Conversion",
            description="Convert units deterministically or currencies from a live rate source.",
            input_schema=_TEXT_INPUT,
            routing_hints=(
                # A word-count constraint is not a quantity to convert. Keep
                # the amount adjacent to its unit and conversion connector.
                r"\b[-+]?\d[\d.,]*\s*[a-z°$€£]+(?:/[a-z]+)?\s+(?:to|into|in)\s+[a-z°$€£]+\b",
                r"\bhow (?:many|much)\s+[a-z°$€£]+\s+(?:in|are in)\s+[-+]?\d[\d.,]*\s*[a-z°$€£]+\b",
            ),
            resource_policy=ResourcePolicy(
                timeout_seconds=15, concurrency_limit=4, network=True
            ),
            tags=("conversion", "utilities"),
        ),
    ]
    specs = (
        (
            "scheduler_skill",
            "Scheduler",
            scheduler,
            False,
            r"\b(?:remind|reminder|alarm|schedule|timer)\b",
            "agent.skills.scheduler",
            ("reminders",),
        ),
        (
            "navigation_skill",
            "Navigation",
            navigation,
            True,
            r"\b(?:directions?|navigate|navigation|traffic|route to|how do i get)\b",
            "agent.skills.navigation",
            ("navigation",),
        ),
        (
            "trip_planner_skill",
            "Trip Planner",
            trip_planner,
            True,
            r"\b(?:vacation|holiday|trip plan|travel plan|itinerary)\b",
            "agent.skills.trip_planner",
            ("travel",),
        ),
        (
            "browser_skill",
            "Browser",
            browser,
            True,
            r"^\s*https?://\S+\s*$|"
            r"\b(?:open|browse|visit|read|summari[sz]e|check|inspect)\b.{0,80}https?://|"
            r"\b(?:open|browse|visit)\s+(?:the\s+)?(?:webpage|website|site|url)\b",
            "agent.skills.browser",
            ("web",),
        ),
        (
            "network_scanner_skill",
            "Network Scanner",
            network_scanner,
            True,
            r"\b(?:port scan|network scan|nmap|scan hosts?)\b",
            "agent.skills.network_scanner",
            ("network", "security"),
        ),
        (
            "network_analyzer_skill",
            "Network Analyzer",
            network_analyzer,
            True,
            r"\b(?:pcap|packet capture|wireshark|network traffic|protocol analysis)\b",
            "agent.skills.network_analyzer",
            ("network", "security"),
        ),
        (
            "http_interceptor_skill",
            "HTTP Interceptor",
            http_interceptor,
            True,
            r"\b(?:http interceptor|intercept http|burp suite|web proxy|proxy request)\b",
            "agent.skills.http_interceptor",
            ("web", "security"),
        ),
        (
            "coding_skill",
            "Coding Assistant",
            coding,
            True,
            r"^(?!.*\bletta\s+(?:engineering|workflow|operations)\b)(?:.*\b(?:code(?!\s+(?:snippet|change)\b)|coding(?!\s+harness\b)|programming|python|javascript|typescript|function|algorithm|compile)\b|"
            r".*\b(?:write|implement|define)\s+(?:a\s+)?class\b)",
            "agent.skills.coding_assistant",
            ("coding",),
        ),
    )

    def _security_skill_probe(module_name: str):
        base = _module_probe(module_name)

        def probe() -> tuple[bool, str | None]:
            if os.getenv("CURIE_ENABLE_SECURITY_SKILLS", "").strip().casefold() not in {
                "1",
                "true",
                "yes",
            }:
                return False, "Security scanning skills are disabled by default"
            return base()

        return probe

    _disabled_security_skills = frozenset(
        {
            "network_scanner_skill",
            "network_analyzer_skill",
            "http_interceptor_skill",
        }
    )
    for name, display, handler, read_only, hint, module, tags in specs:
        is_security_skill = name in _disabled_security_skills
        effective_read_only = False if is_security_skill else read_only
        capabilities.append(
            CapabilityDefinition(
                name=name,
                version="1.0",
                display_name=display,
                description=f"Handle {display.lower()} requests through active chat.",
                examples=(),
                input_schema=_TEXT_INPUT,
                output_schema=_TEXT_OUTPUT,
                executor=SpecialistTool(name, handler, read_only=effective_read_only),
                risk="read_only" if effective_read_only else "mutating",
                required_permissions=frozenset(
                    {"security_ops"}
                    if is_security_skill
                    else ({"schedule_reminder"} if not read_only else ())
                ),
                approval_policy=(
                    "per_invocation"
                    if is_security_skill
                    else ("runtime" if not read_only else "never")
                ),
                availability_probe=(
                    _security_skill_probe(module)
                    if is_security_skill
                    else _module_probe(module)
                ),
                chat_routable=not is_security_skill,
                routing_hints=() if is_security_skill else (hint,),
                confidence_threshold=0.8,
                resource_policy=ResourcePolicy(
                    timeout_seconds=120,
                    concurrency_limit=2,
                    network=name
                    in {
                        "browser_skill",
                        "navigation_skill",
                        "trip_planner_skill",
                        "network_scanner_skill",
                        "network_analyzer_skill",
                        "http_interceptor_skill",
                    },
                ),
                tags=tags,
            )
        )
    for specialty, description, hint in (
        (
            "workflow",
            "Compare supplied agent tools and design practical developer workflows with a trained Letta adviser; supply current source evidence for product claims.",
            r"\b(?:compare|design|review|recommend)\b.{0,60}\b(?:agent workflow|agent setup|agent tools|coding harness)\b|\bletta workflow\b",
        ),
        (
            "engineering",
            "Review supplied code, architecture or test plans with a trained Letta engineering reviewer. Advice only; no repository reads or edits.",
            r"\b(?:review|critique)\b.{0,40}\b(?:architecture|test plan|code change|code snippet)\b|\bletta engineering\b",
        ),
        (
            "operations",
            "Diagnose supplied service symptoms and sanitized logs with a trained Letta operations reviewer. Propose checks; never restart services or change configuration.",
            r"\b(?:diagnose|triage)\b.{0,40}\b(?:service|outage|failure|latency)\b|\bletta operations\b",
        ),
    ):
        capabilities.insert(
            0,
            definition(
                LettaSpecialistTool(specialty),
                description=description,
                input_schema=_TEXT_INPUT,
                availability_probe=lambda kind=specialty: (
                    letta_available(kind),
                    (
                        None
                        if letta_available(kind)
                        else "Local Letta specialist is not configured"
                    ),
                ),
                routing_hints=(hint,),
                tags=("letta", "review", specialty),
                resource_policy=ResourcePolicy(
                    timeout_seconds=100, concurrency_limit=1
                ),
                audit_redactions=frozenset({"text"}),
            ),
        )
    components = (
        (
            "api",
            "REST API",
            "connectors.api",
            (),
            "connector",
            ("api",),
            "Receive owner-scoped chat, attachment, and optional voice-response requests through the REST API.",
        ),
        (
            "telegram",
            "Telegram",
            "connectors.telegram",
            ("TELEGRAM_BOT_TOKEN",),
            "connector",
            ("messaging",),
            "Receive and deliver Telegram text, commands, locations, attachments, and voice messages.",
        ),
        (
            "discord",
            "Discord",
            "connectors.discord_bot",
            ("DISCORD_BOT_TOKEN",),
            "connector",
            ("messaging",),
            "Receive and deliver Discord direct messages and supported media.",
        ),
        (
            "slack",
            "Slack",
            "connectors.slack",
            ("SLACK_BOT_TOKEN",),
            "connector",
            ("messaging",),
            "Receive and deliver Slack messages and supported media.",
        ),
        (
            "whatsapp",
            "WhatsApp",
            "connectors.whatsapp",
            (),
            "connector",
            ("messaging",),
            "Receive and deliver WhatsApp text and supported media.",
        ),
        (
            "cron",
            "Cron Runner",
            "services.cron_runner",
            (),
            "service",
            ("scheduling",),
            "Run durable scheduled work and reminder checks in the background.",
        ),
        (
            "sessions",
            "Session Manager",
            "memory.session_manager",
            (),
            "service",
            ("memory",),
            "Persist owner-scoped conversation history and support session history and reset controls.",
        ),
        (
            "proactive_messaging",
            "Proactive Messaging",
            "services.proactive_messaging",
            (),
            "service",
            ("proactive",),
            "Deliver opt-in, rate-limited reminders and evidence-grounded proactive suggestions.",
        ),
        (
            "x_autopost",
            "X Autopost",
            "services.x_autopost",
            (),
            "service",
            ("x", "social", "automation"),
            "Run the separately configured and bounded X autopost scheduler.",
        ),
        (
            "memory_service",
            "Long-term Memory",
            "memory.service",
            (),
            "workflow",
            ("memory", "preferences", "privacy"),
            "Store, retrieve, correct, inspect, export, and delete owner-scoped memories with provenance and conflict handling.",
        ),
        (
            "media_ingestion",
            "Media Ingestion",
            "services.media_ingestion",
            (),
            "workflow",
            ("attachments", "image", "document", "audio"),
            "Extract bounded text from documents and audio and analyze supported images from connector attachments.",
        ),
        (
            "voice_delivery",
            "Voice Delivery",
            "services.voice_delivery",
            (),
            "workflow",
            ("voice", "audio", "speech"),
            "Create owner-configured voice replies with text fallback and trained-voice isolation.",
        ),
        (
            "durable_tasks",
            "Durable Task Runtime",
            "agent.task_runtime",
            (),
            "workflow",
            ("tasks", "scheduling", "retries", "cancellation"),
            "Run owner-scoped dependency-graph tasks with leases, retries, cancellation, verification, and audit receipts.",
        ),
        (
            "capability_discovery",
            "Capability Discovery",
            "contracts.catalog",
            (),
            "workflow",
            ("capabilities", "tools", "health"),
            "Answer capability questions from the live registry instead of pretrained model assumptions.",
        ),
        (
            "governance_controls",
            "Governance Controls",
            "services.self_diagnostics",
            (),
            "workflow",
            ("audit", "privacy", "security", "diagnostics", "budgets"),
            "Expose owner-scoped audit, privacy, security, health, diagnostic, and resource-budget controls.",
        ),
        (
            "bounded_autonomy",
            "Bounded Autonomy",
            "services.bounded_autonomy",
            (),
            "workflow",
            ("maintenance", "coding", "testing", "approval"),
            "Observe Curie's repository, reproduce failures, and prepare tested immutable patches in an isolated worktree; applying changes always requires fresh owner approval and deployment is never autonomous.",
        ),
        (
            "self_enhancement",
            "Continuous Self-Enhancement",
            "services.self_enhancement",
            (),
            "workflow",
            (
                "enhancement",
                "security",
                "vulnerability",
                "quality",
                "testing",
                "approval",
            ),
            "Continuously scan Curie for security vulnerabilities, static bug hazards, runtime weaknesses, and test regressions, maintain a prioritized backlog, and prepare multi-gate verified immutable patches in isolated worktrees awaiting owner approval.",
        ),
        (
            "self_recovery",
            "Self Recovery Status",
            "services.self_recovery",
            (),
            "workflow",
            ("selfheal", "recovery", "restart", "health"),
            "Read /selfheal for the independent watchdog's live status. It can restart persistently errored Curie services within cooldown limits, respects deliberate stops, and can reboot for persistent GPU-reset failures only when its privileged policy is installed and enabled. It cannot execute arbitrary commands or edit code.",
        ),
        (
            "adaptive_learning",
            "Controlled Learning",
            "memory.adaptive",
            (),
            "workflow",
            ("learning", "preferences", "skills"),
            "Learn only from explicit corrections, verified outcomes, and owner-approved abilities without expanding permissions.",
        ),
        (
            "personal_organization",
            "Personal Organization",
            "services.personal_ops",
            (),
            "workflow",
            ("agenda", "birthdays", "personal-tasks"),
            "Manage owner-scoped agenda items, birthdays, and personal tasks with preview-first external writes.",
        ),
        (
            "canvas",
            "Live Canvas",
            "cli.canvas_webview",
            (),
            "canvas",
            ("canvas", "nodes"),
            "Render live task and agent activity in Curie's local canvas view.",
        ),
        (
            "dashboard",
            "Agent Dashboard",
            "cli.agent_webview",
            (),
            "canvas",
            ("dashboard",),
            "Display Curie's local operational status, tasks, models, connectors, and resource telemetry.",
        ),
    )
    for name, display, module, env, category, tags, description in components:
        capabilities.append(
            CapabilityDefinition(
                name=name,
                version="1.0",
                display_name=display,
                description=description,
                examples=(),
                input_schema=_OBJECT,
                output_schema=_TEXT_OUTPUT,
                executor=_ComponentTool(name),
                risk="read_only",
                availability_probe=_dependency_probe(module, env),
                dependency_explanation=f"Requires {module}",
                category=category,
                tags=tags,
                chat_routable=False,
            )
        )
    capabilities.append(
        CapabilityDefinition(
            name="coding_service",
            version="1.0",
            display_name="Optional Coding Service",
            description="Standalone code-host automation service.",
            examples=(),
            input_schema=_OBJECT,
            output_schema=_TEXT_OUTPUT,
            executor=_ComponentTool("coding_service"),
            risk="mutating",
            required_permissions=frozenset({"external_code_host"}),
            approval_policy="per_invocation",
            availability_probe=_coding_service_probe,
            dependency_explanation="Requires explicit enablement and code-host credentials",
            category="service",
            tags=("coding",),
            chat_routable=False,
        )
    )
    from services.companion import enabled

    if enabled("CURIE_PILOT_ENABLED"):
        from agent.tooling.control_tools import PilotPreviewTool
        from services.companion.pilot import Plan

        capabilities.append(
            definition(
                PilotPreviewTool(),
                description="Preview allowlisted Mac Accessibility steps. Default dry run. Live proposals need separate approval on the paired Mac.",
                input_schema=Plan.model_json_schema(),
                approval_policy="runtime",
                chat_routable=False,
                tags=("mac", "preview", "approval"),
            )
        )
    return ToolRegistry(capabilities)


_runtime_registry: ToolRegistry | None = None


def get_runtime_registry() -> ToolRegistry:
    global _runtime_registry
    if _runtime_registry is None:
        _runtime_registry = _build_runtime_registry()
    return _runtime_registry


def reset_runtime_registry() -> None:
    global _runtime_registry
    _runtime_registry = None
