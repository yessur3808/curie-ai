"""Requested morning weather and noteworthy portfolio analytics briefs."""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import ssl
import re

import httpx
from zoneinfo import ZoneInfo

from memory import UserManager
from memory.local_store import reserve_mutation_attempt, finish_mutation_attempt
from services.proactive_policy import delivery_allowed, delivery_updates
from agent.presentation import message as presentation_message

logger = logging.getLogger(__name__)


async def refresh_portfolio_cache(projects):
    """Ask the existing private dashboard to refresh its own GA4 cache."""
    from services.observatory_analytics import observatory_data_dir

    root = observatory_data_dir()
    key_path = root / "access-key"
    ca_path = root.parent / "certs" / "ca.pem"
    if not key_path.is_file() or not ca_path.is_file():
        return
    context = ssl.create_default_context(cafile=str(ca_path))
    async with httpx.AsyncClient(verify=context, timeout=50, trust_env=False) as client:
        for project in projects:
            try:
                await client.get(
                    "https://100.104.252.183:8443/api/analytics",
                    params={"project": project, "days": 7},
                    headers={"Authorization": "Bearer " + key_path.read_text().strip()},
                )
            except httpx.HTTPError:
                # Existing snapshots remain readable and will be flagged stale.
                continue


def weather_brief(report):
    days = report["days"]
    if len(days) != 4:
        raise ValueError("Four forecast days are required")
    today = days[0]
    lines = [presentation_message("weather", city=report["city"])]
    for index, day in enumerate(days):
        label = (
            "Today"
            if index == 0
            else datetime.fromisoformat(day["date"]).strftime("%a")
        )
        rain = day.get("precipitation_probability")
        rain_text = (
            f"{rain}% rain chance" if rain is not None else "rain chance unavailable"
        )
        lines.append(
            f"{label}: {day['low']:g}–{day['high']:g}°C, {day['description'].lower()}; {rain_text}."
        )
    delta = days[-1]["high"] - today["high"]
    comparison = (
        f"By {datetime.fromisoformat(days[-1]['date']).strftime('%A')}, highs look {abs(delta):g}°C {'warmer' if delta > 0 else 'cooler'}."
        if abs(delta) >= 1
        else "Highs look fairly steady over the next three days."
    )
    advice = (
        " I’d take an umbrella today."
        if (today.get("precipitation_probability") or 0) >= 40
        else ""
    )
    lines.append(comparison + advice)
    lines.append("Open-Meteo forecast; later days may change.")
    return "\n\n".join([lines[0], "\n".join(lines[1:5]), " ".join(lines[5:])])


def _weather_mentions_rain(*values):
    text = " ".join(str(value or "") for value in values).casefold()
    return bool(
        re.search(r"\b(rain|rainy|showers?|drizzle|thunderstorms?|squally)\b", text)
    )


def _compact_weather_advisory(text):
    """Extract actionable sentences, retaining risk qualifiers and nearby timing.

    No generated facts: unknown wording falls back to a bounded excerpt. The
    detailed report retains the original bulletin.
    """
    from textwrap import shorten

    sentences = list(
        dict.fromkeys(re.split(r"(?<=[.!?])\s+", " ".join(str(text).split())))
    )
    ranked = []
    for index, sentence in enumerate(sentences):
        risk = bool(
            re.search(
                r"flood|landslide|lightning|tsunami|tornado|stay away|avoid|take shelter",
                sentence,
                re.I,
            )
        )
        temperature = bool(
            re.search(
                r"minimum temperatures?|maximum temperatures?|keep warm|heatstroke",
                sentence,
                re.I,
            )
        )
        if not (risk or temperature):
            continue
        # Temperature/flooding timing is often in the preceding sentence.
        # Carry it forward without changing certainty or making future lows today's.
        if index and (temperature or re.search(r"flood", sentence, re.I)):
            timing = re.search(
                r"\b(?:on )?(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)(?: and (?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday))?(?: night| morning| afternoon| evening)?\b",
                sentences[index - 1],
            )
            if timing and not re.search(
                r"Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday", sentence
            ):
                sentence = timing.group().removeprefix("on ") + ": " + sentence
        sentence = re.sub(
            r"The minimum temperatures will be around (\d+) degrees in the urban areas",
            r"Urban lows around \1°C",
            sentence,
            flags=re.I,
        )
        sentence = re.sub(
            r", and a couple of degrees lower in the New Territories",
            "; cooler in the New Territories",
            sentence,
            flags=re.I,
        )
        ranked.append((0 if risk else 1, index, sentence))
    selected = sorted(ranked)[:2]
    if not selected:
        return shorten(" ".join(sentences), width=150, placeholder="…")
    return " ".join(
        shorten(row[2], width=150, placeholder="…")
        for row in sorted(selected, key=lambda row: row[1])
    )


def hko_weather_brief(report, *, detailed=False):
    """Today's essentials with summarized alerts; full bulletin on request."""
    if detailed:
        return _detailed_hko_weather_brief(report)
    from textwrap import shorten

    today = report["today"]
    current = report.get("current") or {}
    low, high = today.get("low"), today.get("high")
    temperature = current.get("temperature")
    description = today.get("description") or report.get("forecast_description")
    conditions = shorten(
        description or "Forecast unavailable.", width=140, placeholder="…"
    )
    readings = []
    if low is not None and high is not None:
        readings.append(f"{low:g}–{high:g}°C")
    if temperature is not None:
        readings.append(f"currently {temperature:g}°C")
    lines = [
        f"Bonjour, Hong Kong — {'; '.join(readings) or 'Temperature unavailable'}. {conditions}"
    ]
    jacket_temp = low if low is not None else temperature
    if jacket_temp is None:
        jacket = "Temperature missing — jacket verdict unavailable."
    elif jacket_temp <= 16:
        jacket = "Take a proper jacket."
    elif jacket_temp <= 20:
        jacket = "Light jacket weather."
    elif jacket_temp <= 23:
        jacket = "Light layer optional."
    else:
        jacket = "No jacket needed."
    wet = (
        _weather_mentions_rain(
            description,
            report.get("forecast_description"),
            *report.get("warnings", []),
            *report.get("special_tips", []),
        )
        or (current.get("rainfall_max_mm") or 0) > 0
    )
    umbrella = (
        "Yes — bring an umbrella."
        if wet
        else (
            "No umbrella needed per forecast."
            if description
            else "Rain forecast missing — umbrella verdict uncertain."
        )
    )
    lines.extend([f"🧥 {jacket} ☂️ {umbrella}"])
    alerts = list(
        dict.fromkeys(
            [
                shorten(str(item), width=100, placeholder="…")
                for item in (report.get("warnings") or [])
            ]
            + [_compact_weather_advisory(" ".join(report.get("special_tips") or []))]
        )
    )
    alerts = [item for item in alerts if item]
    if alerts:
        lines.append("⚠️ " + " ".join(alerts[:3]))
        if len(alerts) > 3:
            lines.append("More alerts active — ask for details.")
    else:
        lines.append("The sky has submitted its plans. Dress accordingly, monsieur.")
    return "\n\n".join(lines)


def _detailed_hko_weather_brief(report):
    """Render a practical, personality-forward daily HKO weather briefing."""
    today = report["today"]
    current = report.get("current") or {}
    low, high = today.get("low"), today.get("high")
    temperature = current.get("temperature")
    wind = today.get("wind") or "Wind details are unavailable."
    conditions = (
        report.get("forecast_description")
        or today.get("description")
        or "Forecast details are unavailable."
    )

    jacket_temperature = low if low is not None else temperature
    if low is not None and low <= 16:
        jacket = f"Yes — take a proper jacket. The low is {low:g}°C" + (
            ", and the wind may make the morning feel sharper." if wind else "."
        )
    elif low is not None and low <= 20:
        jacket = f"Take a light jacket or cardigan; it bottoms out near {low:g}°C."
    elif low is not None and low <= 23:
        jacket = f"A light layer is optional for the {low:g}°C morning; you should not need a heavy jacket."
    elif jacket_temperature is not None and jacket_temperature <= 20:
        jacket = f"Take a light jacket or cardigan; it is currently {jacket_temperature:g}°C."
    elif jacket_temperature is not None and jacket_temperature <= 23:
        jacket = f"A light layer is optional at the current {jacket_temperature:g}°C."
    else:
        jacket = "No jacket looks necessary from the available temperature reading."

    wet = _weather_mentions_rain(
        conditions,
        today.get("description"),
        report.get("general_situation"),
        *report.get("warnings", []),
        *report.get("special_tips", []),
    )
    raining_now = (current.get("rainfall_max_mm") or 0) > 0
    if wet or raining_now:
        umbrella = "Yes — bring an umbrella; HKO is indicating rain or showers today."
    else:
        umbrella = "No umbrella looks necessary from HKO's current forecast."

    lines = [
        "Bonjour. Here is your Hong Kong weather briefing — practical version, because nobody enjoys being ambushed by the sky.",
        "",
        "🌤 Today at a glance",
    ]
    if low is not None and high is not None:
        lines.append(
            f"• Temperature: {low:g}–{high:g}°C"
            + (
                f"; currently {temperature:g}°C at HKO."
                if temperature is not None
                else "."
            )
        )
    elif temperature is not None:
        lines.append(f"• Temperature: currently {temperature:g}°C at HKO.")
    lines.extend(
        [
            f"• Conditions: {conditions}",
            f"• Wind: {wind}",
        ]
    )
    min_rh, max_rh = today.get("min_humidity"), today.get("max_humidity")
    if min_rh is not None and max_rh is not None:
        lines.append(
            f"• Humidity: {min_rh:g}–{max_rh:g}%"
            + (
                f"; currently {current['humidity']:g}%."
                if current.get("humidity") is not None
                else "."
            )
        )
    elif current.get("humidity") is not None:
        lines.append(f"• Humidity: currently {current['humidity']:g}% at HKO.")
    if current.get("uv_index") is not None:
        uv_desc = (
            f" ({current['uv_description']})" if current.get("uv_description") else ""
        )
        lines.append(
            f"• UV: {current['uv_index']:g}{uv_desc}. Use sun protection if you will be outside for long."
        )

    lines.extend(
        [
            "",
            "🧥 Jacket verdict",
            jacket,
            "",
            "☂️ Umbrella verdict",
            umbrella,
        ]
    )

    warnings = report.get("warnings") or []
    tips = report.get("special_tips") or []
    if warnings or tips:
        lines.extend(["", "⚠️ HKO alerts"])
        lines.extend(f"• {item}" for item in [*warnings, *tips])

    upcoming = [
        item for item in report.get("forecast", []) if item["date"] > today["date"]
    ][:3]
    if upcoming:
        lines.extend(["", "📅 Looking ahead"])
        for item in upcoming:
            lines.append(
                f"• {item.get('weekday') or item['date']}: {item['low']:g}–{item['high']:g}°C; {item['description']}"
            )
    if report.get("outlook"):
        lines.append(f"• HKO outlook: {report['outlook']}")

    return "\n".join(lines)


def _morning_weather_due(profile, local):
    configured = str(profile.get("morning_weather_time") or "07:00")
    try:
        hour, minute = (int(part) for part in configured.split(":", 1))
        if hour not in range(24) or minute not in range(60):
            raise ValueError
    except (TypeError, ValueError):
        hour, minute = 7, 0
    return (local.hour, local.minute) >= (hour, minute)


def analytics_brief(reports, now, *, initial=False):
    lines, signature = [], []
    for report in reports:
        name = report.get("project", {}).get("name", "Project")
        status = report.get("status")
        updated = report.get("updatedAt")
        try:
            stamp = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            stale = now - stamp > timedelta(hours=48)
        except ValueError:
            stale = True
        totals, previous = report.get("totals", {}), report.get("previous", {})
        if status != "live" or stale:
            issue = (
                status if status in {"setup", "not_cached", "error"} else "stale data"
            )
            lines.append(
                f"{name}: {issue}; I can’t judge current performance from this snapshot."
            )
            signature.append((name, issue))
            continue
        users, old = totals.get("activeUsers"), previous.get("activeUsers")
        views = totals.get("screenPageViews")
        if not isinstance(users, (int, float)) or not isinstance(views, (int, float)):
            continue
        significant = (
            isinstance(old, (int, float))
            and abs(users - old) >= 10
            and (old == 0 or abs(users - old) / old >= 0.2)
        )
        if not significant and not initial:
            continue
        if not isinstance(old, (int, float)):
            lines.append(
                f"{name}: {users:g} active users, {views:g} views over {report['days']} days; comparison unavailable."
            )
            signature.append((name, users, views))
            continue
        change = (
            f"{'up' if users > old else 'down'} {abs(users-old)/old:.0%}"
            if old
            else ("new activity" if users else "no recorded activity")
        )
        span = report.get("range", {})
        lines.append(
            f"{name}: {users:g} active users ({change} vs the previous {report['days']} days), {views:g} views. Period: {span.get('start', '?')}–{span.get('end', '?')}."
        )
        signature.append((name, users, old, views, span))
    if not lines:
        return None
    text = presentation_message("analytics") + "\n\n" + "\n\n".join(lines)
    text += "\n\nThese are analytics signals, not a diagnosis of what caused them."
    return (
        text,
        hashlib.sha256(json.dumps(signature, sort_keys=True).encode()).hexdigest(),
    )


class PersonalBriefWorker:
    def __init__(self, send):
        self.send = send

    async def run_once(self):
        from memory.repositories import get_repositories

        owners = {
            str(row["internal_id"])
            for row in get_repositories().profiles.list_with_identities()
        }
        for owner in owners:
            try:
                await self.run_owner(owner)
            except Exception as exc:
                logger.warning("PersonalBriefWorker error for %s: %s", owner, exc)

    async def _deliver(self, owner, key, text):
        from memory.repositories import get_repositories

        target = get_repositories().identities.get_external_id(owner, "telegram")
        if not target:
            return False
        if reserve_mutation_attempt(
            owner, key, "personal_brief", hashlib.sha256(text.encode()).hexdigest()
        ):
            return False
        try:
            sent = await asyncio.wait_for(
                self.send("telegram", target, text), timeout=30
            )
        except Exception:
            finish_mutation_attempt(owner, key, "failed")
            return False
        finish_mutation_attempt(owner, key, "completed" if sent else "failed")
        if sent:
            from memory.session_store import get_session_manager

            get_session_manager().add_message("telegram", owner, "assistant", text)
        return bool(sent)

    async def run_owner(self, owner, now=None):
        now = now or datetime.now(timezone.utc)
        profile = UserManager.get_user_profile(owner) or {}
        tz_name = str(profile.get("timezone") or "Asia/Hong_Kong")
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = ZoneInfo("Asia/Hong_Kong")
        local = now.astimezone(tz)
        if profile.get("morning_weather_enabled") and _morning_weather_due(
            profile, local
        ):
            date = local.date().isoformat()
            if profile.get("morning_weather_attempt_date") != date:
                attempted = profile.get("morning_weather_fetch_at")
                cooldown_active = False
                if attempted:
                    try:
                        parsed_attempted = datetime.fromisoformat(str(attempted))
                        if parsed_attempted.tzinfo is None:
                            parsed_attempted = parsed_attempted.replace(
                                tzinfo=timezone.utc
                            )
                        cooldown_active = now - parsed_attempted < timedelta(minutes=5)
                    except ValueError:
                        cooldown_active = False
                if not cooldown_active:
                    UserManager.update_user_profile(
                        owner, {"morning_weather_fetch_at": now.isoformat()}
                    )
                    from utils.weather import get_hko_weather_report

                    try:
                        report = await get_hko_weather_report(local.date())
                        text = hko_weather_brief(report)
                        # Explicit requested briefing is independent of unsolicited quiet hours.
                        if await self._deliver(owner, f"morning-weather:{date}", text):
                            UserManager.update_user_profile(
                                owner, {"morning_weather_attempt_date": date}
                            )
                    except Exception as exc:
                        logger.warning(
                            "Morning weather brief failed for %s: %s", owner, exc
                        )
        if not profile.get("portfolio_briefs_enabled"):
            return
        last = profile.get("portfolio_briefs_checked_at")
        if last:
            try:
                parsed_last = datetime.fromisoformat(str(last))
                if parsed_last.tzinfo is None:
                    parsed_last = parsed_last.replace(tzinfo=timezone.utc)
                if now - parsed_last < timedelta(hours=1):
                    return
            except ValueError:
                pass
        UserManager.update_user_profile(
            owner, {"portfolio_briefs_checked_at": now.isoformat()}
        )
        from services.observatory_analytics import read_project_analytics

        catalog = await asyncio.to_thread(read_project_analytics, "", days=7)
        reports = []
        names = catalog.get("projects", [])
        if not names and catalog.get("project"):
            reports = [catalog]
        initial = [
            await asyncio.to_thread(read_project_analytics, name, days=7)
            for name in names[:30]
        ]
        if not names:
            initial = reports
        await refresh_portfolio_cache(
            [report["project"]["id"] for report in initial if report.get("project")]
        )
        if not names and catalog.get("project"):
            reports = [
                await asyncio.to_thread(
                    read_project_analytics, catalog["project"]["id"], days=7
                )
            ]
        for name in names[:30]:
            report = await asyncio.to_thread(read_project_analytics, name, days=7)
            if report.get("status") == "not_cached" and 30 in report.get(
                "availableDays", []
            ):
                report = await asyncio.to_thread(read_project_analytics, name, days=30)
            reports.append(report)
        result = analytics_brief(
            reports, now, initial=not profile.get("portfolio_briefs_baseline_sent")
        )
        if result:
            text, fingerprint = result
            allowed, _ = delivery_allowed(profile, "portfolio analytics", now)
            if not allowed:
                return
            if await self._deliver(owner, f"portfolio-brief:{fingerprint}", text):
                UserManager.update_user_profile(
                    owner, {"portfolio_briefs_baseline_sent": True}
                )
                UserManager.update_user_profile(
                    owner,
                    delivery_updates(
                        profile,
                        "portfolio analytics",
                        "A significant analytics change or tracking gap was detected.",
                        now,
                    ),
                )
