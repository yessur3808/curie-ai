"""Live current-weather and forecast presentation."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
import re
from typing import Any

from agent.tooling.contracts import ToolContext, ToolResult

_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            (),
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        )
    )
    for name in names
}
_DATE_RANGE = re.compile(
    r"\b(?:from\s+)?(?P<m1>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
    r"nov(?:ember)?|dec(?:ember)?)\s+(?P<d1>\d{1,2})(?:st|nd|rd|th)?"
    r"\s*(?:to|through|until|[-–])\s*"
    r"(?:(?P<m2>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
    r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
    r"nov(?:ember)?|dec(?:ember)?)\s+)?(?P<d2>\d{1,2})(?:st|nd|rd|th)?\b",
    re.IGNORECASE,
)


def _requested_range(query: str, today: date | None = None) -> tuple[date, date] | None:
    # Telegram shorthand and speech transcripts commonly put the day first.
    query = re.sub(
        r"\b(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b",
        r"\2 \1",
        query,
        flags=re.I,
    )
    match = _DATE_RANGE.search(query)
    if not match:
        return None
    today = today or date.today()
    first_month = _MONTHS[match.group("m1").casefold()]
    second_month = _MONTHS[(match.group("m2") or match.group("m1")).casefold()]
    year = today.year
    start = date(year, first_month, int(match.group("d1")))
    end_year = year + (second_month < first_month)
    end = date(end_year, second_month, int(match.group("d2")))
    explicit_year = re.search(r"\b(20\d{2})\b", query)
    if explicit_year:
        year = int(explicit_year.group(1))
        start = start.replace(year=year)
        end = end.replace(year=year + (second_month < first_month))
    elif re.search(r"\bnext year\b", query, re.I):
        start = start.replace(year=start.year + 1)
        end = end.replace(year=end.year + 1)
    return start, end


def _recent_weather_context(
    context: ToolContext,
) -> tuple[str | None, tuple[date, date] | None]:
    if context.platform == "unknown":
        return None, None
    try:
        from memory.session_store import get_session_manager
        from utils.datetime_info import extract_city_from_message

        rows = get_session_manager().get_history(context.platform, context.internal_id)
        city = None
        requested = None
        from utils.temporal_context import local_now, parse_time, recent_rows

        today = local_now(context.profile).date()

        for row in reversed(recent_rows(rows[-12:])):
            if row.get("role") != "user":
                continue
            content = str(row.get("content", ""))
            city = city or extract_city_from_message(content)
            # Relative years belong to the historical request's local date,
            # not the date on which a later city correction is received.
            stamp = parse_time(row.get("created_at") or row.get("timestamp"))
            requested_on = local_now(context.profile, stamp).date() if stamp else today
            requested = requested or _requested_range(content, requested_on)
            if requested is None and re.search(
                r"\b(?:weather|forecast|rain|umbrella)\b", content, re.I
            ):
                relative = re.search(r"\b(today|tomorrow)\b", content, re.I)
                if relative:
                    target = requested_on + timedelta(
                        days=int(relative.group(1).lower() == "tomorrow")
                    )
                    requested = (target, target)
            if city and requested:
                break
        return city, requested
    except Exception:
        pass
    return None, None


_BARE_CITY_NOISE = re.compile(
    r"\b(?:weather|forecast|temperature|temp|rain|raining|umbrella|conditions?|"
    r"climate|humidity|wind|check|get|show|tell|me|what(?:'s| is)?|how(?:'s| is)?|"
    r"about|instead|though|either|too|actually|maybe|also|try|"
    r"like|right now|currently|today|tomorrow|tonight|this week|next week|"
    r"outside|there|here|in|for|at|of|the|a|an|please|now|will|it|be|going|to|"
    r"gonna|pour|storm|chilly|cold|hot|warm|dry|wet)\b",
    re.I,
)
_BARE_CITY_NON_PLACES = frozenset(
    {
        "home",
        "my",
        "city",
        "location",
        "area",
        "local",
        "locally",
        "outside",
        "there",
        "here",
        "weekend",
        "morning",
        "afternoon",
        "evening",
        "night",
    }
)


def _extract_bare_city_candidate(raw: str) -> str | None:
    """Resolve short tool-call inputs like 'Lisbon' or 'Lisbon weather'."""
    cleaned = _BARE_CITY_NOISE.sub(" ", str(raw or ""))
    cleaned = re.sub(r"[^A-Za-zÀ-ÿ'\-\s]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" '-")
    if not cleaned:
        return None
    words = cleaned.split()
    if not 1 <= len(words) <= 3:
        return None
    if any(w.casefold() in _BARE_CITY_NON_PLACES for w in words):
        return None
    if all(len(w) >= 2 for w in words):
        return cleaned.title()
    return None


_SELF_CORRECTION_PIVOT = re.compile(
    r"\b(?:(?:actually\s+)?(?:scratch\s+that|never\s*mind)|"
    r"wait\s+no|no\s+wait|actually\s+make\s+it|make\s+it|"
    r"i\s+meant|change\s+that\s+to|instead\s+(?:check|make\s+it))\b",
    re.I,
)


def _resolve_self_corrected_city(query: str, extract_city_fn: Any) -> str | None:
    """When spoken/chat input self-corrects a city, prefer the latest correction."""
    if not _SELF_CORRECTION_PIVOT.search(query):
        return None
    segments = [
        seg.strip(" ,.!?;:-")
        for seg in _SELF_CORRECTION_PIVOT.split(query)
        if seg and seg.strip(" ,.!?;:-")
    ]
    for seg in reversed(segments[1:]):
        found = extract_city_fn(seg)
        if found:
            return found
        bare = _extract_bare_city_candidate(seg)
        if bare:
            return extract_city_fn(f"weather in {bare}") or bare
    return None


class WeatherTool:
    name = "weather"
    read_only = True

    async def execute(
        self, params: Mapping[str, Any], context: ToolContext
    ) -> ToolResult:
        from utils.datetime_info import extract_city_from_message
        from utils.weather import (
            get_weather,
            get_weather_range,
            is_hong_kong_location,
        )

        query = str(params.get("query", "")).strip()
        explicit_place = str(params.get("city") or params.get("location") or "").strip()
        city = (
            extract_city_from_message(f"weather in {explicit_place}")
            or (explicit_place.title() if explicit_place else None)
            if explicit_place
            else (
                _resolve_self_corrected_city(query, extract_city_from_message)
                or extract_city_from_message(query)
            )
        )
        if not city and query and len(query.split()) <= 5:
            bare = _extract_bare_city_candidate(query)
            if bare:
                city = extract_city_from_message(f"weather in {bare}") or bare
        from utils.temporal_context import local_now

        today = local_now(context.profile).date()
        requested = _requested_range(query, today)
        refers_back = bool(
            re.search(
                r"\b(?:there|that city|those dates|the trip|that trip)\b", query, re.I
            )
        )
        if refers_back:
            recent_city, recent_range = _recent_weather_context(context)
            city = city or recent_city
            if re.search(r"\b(?:those dates|the trip|that trip)\b", query, re.I):
                requested = requested or recent_range
        city = city or context.profile.get("location")
        if not city:
            return ToolResult(
                "Which city should I check? I can remember it for future forecasts."
            )
        uses_hko = is_hong_kong_location(city)
        provider_name = "Hong Kong Observatory" if uses_hko else "Open-Meteo"
        forecast_window_days = 8 if uses_hko else 15

        if requested:
            start, end = requested
            if end < today:
                return ToolResult(
                    f"Those dates have passed. This tool provides forecasts, not historical weather, for {city}."
                )
            if (end - today).days > forecast_window_days:
                available_on = end - timedelta(days=forecast_window_days)
                label = f"{start.strftime('%b %-d')} to {end.strftime('%b %-d')}"
                return ToolResult(
                    f"A reliable daily forecast for {city} from {label} is not available yet. "
                    f"{provider_name}'s live forecast window is {forecast_window_days + 1} days. "
                    "Ask again on or after "
                    f"{available_on.strftime('%b %-d')} for the complete range; I won’t substitute "
                    "your home location or invent conditions.",
                    data={
                        "city": city,
                        "start_date": start.isoformat(),
                        "end_date": end.isoformat(),
                        "available_on": available_on.isoformat(),
                    },
                    source=provider_name,
                )
            try:
                forecast = await get_weather_range(city, start, end)
            except ValueError:
                return ToolResult(
                    f"I couldn't find a weather location matching {city!r}. "
                    "Try a city name (or add a country)."
                )
            days = list(forecast["days"])
            lows = [float(day["low"]) for day in days]
            highs = [float(day["high"]) for day in days]
            probabilities = [
                int(day["precipitation_probability"])
                for day in days
                if day.get("precipitation_probability") is not None
            ]
            rain_chance = max(probabilities) if probabilities else None
            wet_forecast = any(day.get("is_raining") for day in days)
            tip = " Bring a light jacket." if min(lows) < 16 else ""
            if (rain_chance is not None and rain_chance >= 40) or wet_forecast:
                tip += " Pack an umbrella."
            rain_summary = (
                f"with up to {rain_chance}% precipitation chance"
                if rain_chance is not None
                else (
                    "with rain in HKO's forecast"
                    if wet_forecast
                    else "with no rain indicated by HKO"
                )
            )
            source = forecast.get("source") or provider_name
            text = (
                f"{forecast['city']} forecast for {start.strftime('%b %-d')} to "
                f"{end.strftime('%b %-d')}: lows {round(min(lows))}–{round(max(lows))}°C, "
                f"highs {round(min(highs))}–{round(max(highs))}°C, {rain_summary}.{tip} "
                f"Source: {source}."
            )
            return ToolResult(text=text, data=forecast, source=forecast.get("source"))

        forward_rain_query = bool(
            re.search(
                r"\b(?:will|forecast|chance|likely|later|today|tomorrow)\b", query, re.I
            )
            and re.search(r"\b(?:rain|umbrella|precipitation)\b", query, re.I)
        )
        if forward_rain_query:
            offset = 1 if "tomorrow" in query.casefold() else 0
            target = today + timedelta(days=offset)
            try:
                forecast = await get_weather_range(city, target, target)
            except ValueError:
                return ToolResult(
                    f"I couldn't find a weather location matching {city!r}. "
                    "Try a city name (or add a country)."
                )
            day = forecast["days"][0]
            raw_probability = day.get("precipitation_probability")
            probability = int(raw_probability) if raw_probability is not None else None
            raw_amount = day.get("rain_mm")
            amount = float(raw_amount) if raw_amount is not None else None
            timing = "tomorrow" if offset else "today"
            if probability is None:
                wet = bool(day.get("is_raining"))
                opening = (
                    "Rain is in HKO's forecast" if wet else "HKO is not indicating rain"
                )
                detail = str(day.get("description") or "").strip()
                text = f"{opening} in Hong Kong {timing}."
                if detail:
                    text += f" {detail}"
                text += " Source: Hong Kong Observatory."
                return ToolResult(
                    text=text, data=forecast, source=forecast.get("source")
                )
            if probability >= 60:
                opening = "Rain is likely"
            elif probability >= 30:
                opening = "Rain is possible"
            elif probability > 0:
                opening = "Rain looks unlikely, but it is not ruled out"
            else:
                opening = "No rain is currently forecast"
            text = (
                f"{opening} in {forecast['city']} {timing}: the daily forecast shows "
                f"up to a {probability}% precipitation chance and {amount or 0:g} mm of rain. "
                "Source: Open-Meteo."
            )
            return ToolResult(text=text, data=forecast, source=forecast.get("source"))

        day_offset = 1 if "tomorrow" in query.lower() else 0
        try:
            weather = await get_weather(city, day_offset=day_offset)
        except ValueError:
            return ToolResult(
                f"I couldn't find a weather location matching {city!r}. "
                "Try a city name (or add a country)."
            )
        preferences = " ".join(
            str(context.profile.get(key, ""))
            for key in (
                "jacket_preference",
                "temperature_preference",
                "clothing_preferences",
            )
        ).strip()
        tip = " ".join(weather.get("tips", []))
        if preferences:
            tip += f" I also considered your saved preference: {preferences}."
        if re.search(r"\bhumid(?:ity)?\b", query, re.IGNORECASE):
            humidity = weather.get("relative_humidity")
            if humidity is None:
                text = (
                    f"Live humidity for {weather['city']} is unavailable from the current "
                    f"weather response. Conditions are {weather['description'].lower()} at "
                    f"{weather['temperature']}°C."
                )
            else:
                text = (
                    f"Current humidity in {weather['city']} is {humidity}%, with "
                    f"{weather['description'].lower()} and {weather['temperature']}°C. "
                    f"Source: {weather.get('source', 'the weather provider')}."
                )
        elif re.search(r"\brain(?:ing)?\b", query, re.IGNORECASE):
            answer = "Yes" if weather.get("is_raining") else "No"
            source = weather.get("source", "the weather provider")
            text = f"{answer}. Current conditions from {source} show {weather['description'].lower()} in {weather['city']} at {weather['temperature']}°C. {tip}".strip()
        elif weather.get("source") == "Hong Kong Observatory" and day_offset == 0:
            from services.personal_briefs import hko_weather_brief

            text = hko_weather_brief(
                weather["hko_report"],
                detailed=bool(
                    re.search(
                        r"\b(?:detailed|full breakdown|deep dive|all the details)\b",
                        query,
                        re.I,
                    )
                ),
            )
        else:
            source = weather.get("source", "the weather provider")
            text = (
                f"Weather for {weather['city']}: {weather['description']}, "
                f"{weather['temperature']}°C. {tip} Source: {source}."
            ).strip()
        return ToolResult(text=text, data=weather, source=weather.get("source"))
