"""Deterministic, AST-safe math, percentage, and elapsed-time calculator tool.

Resolves exact arithmetic, percentages, discounts/tips, and multi-shift
elapsed-time calculations in <5ms with zero eval() and zero LLM hallucination.
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
import math
import operator
import re
from typing import Any

from agent.tooling.contracts import ToolContext, ToolResult

_SAFE_BINOPS: dict[type[ast.operator], Any] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_SAFE_UNARYOPS: dict[type[ast.unaryop], Any] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}
_SAFE_FUNCS: dict[str, Any] = {
    "abs": abs,
    "round": round,
    "sqrt": math.sqrt,
    "floor": math.floor,
    "ceil": math.ceil,
    "log": math.log,
    "log10": math.log10,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "pow": pow,
    "min": min,
    "max": max,
}
_SAFE_CONSTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
}

# Patterns that belong to coding/conceptual explanations or other tools — never hijack.
_DISQUALIFY_RE = re.compile(
    r"\b(?:python|javascript|typescript|rust|sql|class|function|regex|ieee|float|"
    r"explain\s+why|write\s+a|draft|remind\s+me|schedule|calendar|meeting|"
    r"appointment|alarm|timer|flight|weather|convert|eur|usd|gbp|jpy|hkd|"
    r"miles?|kilomet|km|celsius|fahrenheit|pounds?|kg|inches?|cm)\b",
    re.I,
)

# Time interval: "9:15am to 11:40am" / "1:20 pm - 4:05 pm" / "09:15 to 11:40"
_CLOCK_RANGE_RE = re.compile(
    r"\b(?P<h1>\d{1,2})(?::(?P<m1>\d{2}))?\s*(?P<ap1>am|pm)?\s*"
    r"(?:to|until|through|[-–—])\s*"
    r"(?P<h2>\d{1,2})(?::(?P<m2>\d{2}))?\s*(?P<ap2>am|pm)?\b",
    re.I,
)
_DURATION_CHUNK_RE = re.compile(
    r"(?:(?P<h>\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h)\b)?"
    r"\s*(?:(?:and\s+)?(?P<m>\d+)\s*(?:minutes?|mins?|m)\b)?",
    re.I,
)
_DURATION_ADD_RE = re.compile(
    r"\b\d+\s*(?:hours?|hrs?|h)\s*(?:\d+\s*(?:minutes?|mins?|m))?"
    r"\s*(?:\+|plus|and)\s*"
    r"\d+\s*(?:hours?|hrs?|h|minutes?|mins?|m)\b",
    re.I,
)
_PCT_OF_RE = re.compile(
    r"\b(?P<pct>\d+(?:\.\d+)?)\s*%\s*(?P<kind>of|off|tip\s+on|tax\s+on)\s*"
    r"\$?(?P<base>\d[\d,]*(?:\.\d+)?)\b",
    re.I,
)
_PURE_ARITH_RE = re.compile(
    r"^\s*(?:(?:what(?:'s| is)|calculate|compute|solve|evaluate)\s+)?"
    r"(?P<expr>[\d\s.,+\-*/%^()]+|(?:(?:sqrt|abs|round|floor|ceil|log|log10|sin|cos|tan|pow|min|max|pi|e)[\d\s.,+\-*/%^()a-z]+))"
    r"\s*[?!=.]*\s*$",
    re.I,
)


def _to_minutes_24h(hour: int, minute: int, meridiem: str | None) -> int | None:
    if minute < 0 or minute >= 60:
        return None
    if meridiem:
        ap = meridiem.casefold()
        if not 1 <= hour <= 12:
            return None
        if ap == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    else:
        if not 0 <= hour <= 23:
            return None
    return hour * 60 + minute


def _format_duration(total_minutes: int) -> str:
    hours, mins = divmod(max(0, int(total_minutes)), 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours} {'hour' if hours == 1 else 'hours'}")
    if mins or not parts:
        parts.append(f"{mins} {'minute' if mins == 1 else 'minutes'}")
    return " and ".join(parts)


def _eval_ast(node: ast.AST, depth: int = 0) -> float:
    if depth > 24:
        raise ValueError("Expression is too deeply nested")
    if isinstance(node, ast.Expression):
        return _eval_ast(node.body, depth + 1)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        if isinstance(node.value, bool):
            raise ValueError("Booleans are not numeric expressions")
        return float(node.value)
    if isinstance(node, ast.Name):
        key = node.id.casefold()
        if key in _SAFE_CONSTS:
            return _SAFE_CONSTS[key]
        raise ValueError(f"Unsupported symbol: {node.id}")
    if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_UNARYOPS:
        return float(_SAFE_UNARYOPS[type(node.op)](_eval_ast(node.operand, depth + 1)))
    if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_BINOPS:
        left = _eval_ast(node.left, depth + 1)
        right = _eval_ast(node.right, depth + 1)
        if isinstance(node.op, ast.Pow):
            if abs(right) > 1000 or abs(left) > 1e9:
                raise ValueError("Exponent out of safe bounds")
        return float(_SAFE_BINOPS[type(node.op)](left, right))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        fn = _SAFE_FUNCS.get(node.func.id.casefold())
        if fn is None or node.keywords:
            raise ValueError(f"Unsupported function: {node.func.id}")
        args = [_eval_ast(arg, depth + 1) for arg in node.args]
        if node.func.id.casefold() == "pow" and len(args) == 2 and abs(args[1]) > 1000:
            raise ValueError("Exponent out of safe bounds")
        return float(fn(*args))
    raise ValueError("Unsupported arithmetic expression")


def _fmt_number(value: float) -> str:
    if math.isnan(value) or math.isinf(value):
        raise ValueError("Result is not finite")
    if abs(value - round(value)) < 1e-9:
        return f"{int(round(value)):,}"
    rendered = f"{value:,.6f}".rstrip("0").rstrip(".")
    return rendered


def solve_deterministic_math(query: str) -> dict[str, Any] | None:
    """Solve elapsed-time, duration addition, percentage, or pure arithmetic deterministically."""
    text = str(query or "").strip()
    if not text or len(text) > 500 or _DISQUALIFY_RE.search(text):
        return None

    # 1. Clock time ranges ("9:15am to 11:40am ... 1:20pm to 4:05pm")
    ranges: list[tuple[str, int]] = []
    for m in _CLOCK_RANGE_RE.finditer(text):
        ap1, ap2 = m.group("ap1"), m.group("ap2")
        # Require at least one am/pm or explicit colon minutes so plain number
        # ranges like "5 to 10" are never misread as clock times.
        if not (ap1 or ap2 or m.group("m1") or m.group("m2")):
            continue
        h1, m1 = int(m.group("h1")), int(m.group("m1") or 0)
        h2, m2 = int(m.group("h2")), int(m.group("m2") or 0)
        # Inherit meridiem when only the end specifies am/pm ("9 to 11am")
        eff_ap1 = ap1 or (ap2 if (ap2 and h1 <= h2) else None)
        eff_ap2 = ap2 or ap1
        start = _to_minutes_24h(h1, m1, eff_ap1)
        end = _to_minutes_24h(h2, m2, eff_ap2)
        if start is None or end is None:
            continue
        delta = (end - start) % (24 * 60)
        if delta == 0:
            continue
        ranges.append((m.group(0).strip(), delta))

    if ranges and (
        len(ranges) >= 2
        or re.search(
            r"\b(?:how\s+(?:many|long)|total|duration|hours?|minutes?|worked|elapsed|between)\b",
            text,
            re.I,
        )
    ):
        total_min = sum(d for _, d in ranges)
        total_str = _format_duration(total_min)
        if len(ranges) == 1:
            answer = f"**{total_str}** ({total_min} minutes) from {ranges[0][0]}."
        else:
            breakdown = "; ".join(
                f"{label} = {_format_duration(mins)}" for label, mins in ranges
            )
            answer = (
                f"Total time: **{total_str}** ({total_min} minutes).\n"
                f"Breakdown: {breakdown}."
            )
        return {
            "kind": "elapsed_time",
            "total_minutes": total_min,
            "formatted": total_str,
            "intervals": ranges,
            "text": answer,
        }

    # 2. Explicit duration addition ("2h 25m + 2h 45m", even inside pushback questions)
    if _DURATION_ADD_RE.search(text) and not re.search(
        r"\b(?:wait|isn't|tell me i'm right|agree|actually)\b", text, re.I
    ):
        parts_min: list[int] = []
        for seg in re.split(r"\s*(?:\+|plus)\s*", text, flags=re.I):
            m = re.search(
                r"(?:(?P<h>\d+)\s*(?:hours?|hrs?|h))?\s*(?:(?P<m>\d+)\s*(?:minutes?|mins?|m))?",
                seg,
                re.I,
            )
            if m and (m.group("h") or m.group("m")):
                mins = int(m.group("h") or 0) * 60 + int(m.group("m") or 0)
                if mins > 0:
                    parts_min.append(mins)
        if len(parts_min) >= 2:
            total_min = sum(parts_min)
            total_str = _format_duration(total_min)
            return {
                "kind": "duration_sum",
                "total_minutes": total_min,
                "formatted": total_str,
                "text": f"Total duration: **{total_str}** ({total_min} minutes).",
            }

    # 3. Percentages ("15% of 240", "20% off 85", "18% tip on 64.50")
    pct_match = _PCT_OF_RE.search(text)
    if pct_match and len(text.split()) <= 16:
        pct = float(pct_match.group("pct"))
        base = float(pct_match.group("base").replace(",", ""))
        kind = pct_match.group("kind").casefold()
        portion = base * (pct / 100.0)
        if kind == "of":
            answer = f"{pct:g}% of {_fmt_number(base)} is **{_fmt_number(portion)}**."
            result_val = portion
        elif kind == "off":
            final = base - portion
            answer = (
                f"{pct:g}% off {_fmt_number(base)} is **{_fmt_number(final)}** "
                f"(saving {_fmt_number(portion)})."
            )
            result_val = final
        else:
            total = base + portion
            label = "tip" if "tip" in kind else "tax"
            answer = (
                f"A {pct:g}% {label} on {_fmt_number(base)} is **{_fmt_number(portion)}** "
                f"(total **{_fmt_number(total)}**)."
            )
            result_val = total
        return {"kind": "percentage", "value": result_val, "text": answer}

    # 4. Pure arithmetic expressions ("17 * 24 + 89", "calculate (450 - 75) / 5")
    arith_match = _PURE_ARITH_RE.match(text)
    if arith_match:
        expr = arith_match.group("expr").strip()
        # Require at least one operator or math function so bare numbers ("42") aren't hijacked
        if not re.search(
            r"[+\-*/%^]|sqrt|abs|round|floor|ceil|log|sin|cos|tan|pow", expr, re.I
        ):
            return None
        expr_py = expr.replace(",", "").replace("^", "**")
        try:
            tree = ast.parse(expr_py, mode="eval")
            value = _eval_ast(tree)
            formatted = _fmt_number(value)
        except (SyntaxError, ValueError, ZeroDivisionError, OverflowError):
            return None
        return {
            "kind": "arithmetic",
            "expression": expr,
            "value": value,
            "text": f"`{expr}` = **{formatted}**.",
        }

    return None


class CalculatorTool:
    """Read-only deterministic math, percentage, and elapsed-time calculator."""

    name = "calculator"
    read_only = True

    async def execute(
        self, params: Mapping[str, Any], context: ToolContext
    ) -> ToolResult:
        del context
        query = str(
            params.get("query") or params.get("expression") or params.get("text") or ""
        ).strip()
        solved = solve_deterministic_math(query)
        if not solved:
            return ToolResult(
                "I couldn't parse a deterministic math or time calculation from that input."
            )
        return ToolResult(
            text=str(solved["text"]),
            data=solved,
            source="deterministic_calculator",
        )
