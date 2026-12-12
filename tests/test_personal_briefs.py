from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from services.personal_briefs import (
    PersonalBriefWorker,
    analytics_brief,
    hko_weather_brief,
    weather_brief,
)


def forecast():
    return {
        "city": "Hong Kong",
        "days": [
            {
                "date": f"2026-11-{15+i}",
                "low": 20,
                "high": 25 + i,
                "description": "Cloudy",
                "precipitation_probability": 60 if i == 0 else 10,
            }
            for i in range(4)
        ],
    }


def test_weather_compares_four_days_and_gives_grounded_advice():
    text = weather_brief(forecast())
    assert "Today: 20–25°C" in text
    assert "3°C warmer" in text and "umbrella" in text
    assert "Open-Meteo" in text


@pytest.mark.asyncio
async def test_requested_weather_window_overrides_quiet_hours_once():
    profile = {
        "morning_weather_enabled": True,
        "morning_weather_time": "07:00",
        "timezone": "Asia/Hong_Kong",
    }
    worker = PersonalBriefWorker(AsyncMock())
    with (
        patch(
            "services.personal_briefs.UserManager.get_user_profile",
            return_value=profile,
        ),
        patch(
            "services.personal_briefs.UserManager.update_user_profile",
            side_effect=lambda _, changes: profile.update(changes),
        ),
        patch(
            "utils.weather.get_hko_weather_report",
            new=AsyncMock(return_value=hko_forecast()),
        ) as fetch,
        patch.object(worker, "_deliver", new=AsyncMock(return_value=True)) as send,
    ):
        morning = datetime(2026, 11, 14, 23, 0, tzinfo=timezone.utc)
        await worker.run_owner("owner", morning - timedelta(minutes=1))
        send.assert_not_called()
        await worker.run_owner("owner", morning)
        await worker.run_owner("owner", morning + timedelta(minutes=1))
        send.assert_awaited_once()
        fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_weather_delivery_retries_after_five_minutes():
    profile = {
        "morning_weather_enabled": True,
        "morning_weather_time": "07:00",
        "timezone": "Asia/Hong_Kong",
    }
    worker = PersonalBriefWorker(AsyncMock())
    with (
        patch(
            "services.personal_briefs.UserManager.get_user_profile",
            return_value=profile,
        ),
        patch(
            "services.personal_briefs.UserManager.update_user_profile",
            side_effect=lambda _, changes: profile.update(changes),
        ),
        patch(
            "utils.weather.get_hko_weather_report",
            new=AsyncMock(return_value=hko_forecast()),
        ) as fetch,
        patch.object(
            worker, "_deliver", new=AsyncMock(side_effect=[False, True])
        ) as send,
    ):
        morning = datetime(2026, 11, 14, 23, 0, tzinfo=timezone.utc)
        await worker.run_owner("owner", morning)
        assert profile.get("morning_weather_attempt_date") is None
        await worker.run_owner("owner", morning + timedelta(minutes=4))
        await worker.run_owner("owner", morning + timedelta(minutes=6))

        assert send.await_count == 2
        assert fetch.await_count == 2
        assert profile["morning_weather_attempt_date"] == "2026-11-15"


def hko_forecast():
    return {
        "city": "Hong Kong",
        "source": "Hong Kong Observatory",
        "source_url": "https://www.hko.gov.hk/en/index.html",
        "update_time": "2026-11-15T06:20:00+08:00",
        "forecast_description": "Cloudy with a few rain patches. Fresh easterly winds.",
        "general_situation": "An easterly airstream is affecting Hong Kong.",
        "outlook": "Sunny periods in the following couple of days.",
        "today": {
            "date": "2026-11-15",
            "weekday": "Sunday",
            "low": 16,
            "high": 21,
            "min_humidity": 70,
            "max_humidity": 95,
            "description": "Cloudy with a few rain patches.",
            "wind": "East force 4 to 5.",
        },
        "forecast": [
            {
                "date": f"2026-11-{15+i}",
                "weekday": ("Sunday", "Monday", "Tuesday", "Wednesday")[i],
                "low": 16 + i,
                "high": 21 + i,
                "description": (
                    "Cloudy with a few rain patches." if i == 0 else "Sunny periods."
                ),
            }
            for i in range(4)
        ],
        "current": {
            "temperature": 17,
            "humidity": 86,
            "rainfall_max_mm": 0,
            "uv_index": 2,
            "uv_description": "low",
        },
        "warnings": ["Strong Monsoon Signal"],
        "special_tips": [],
    }


def test_hko_weather_brief_is_practical_personal_and_source_specific():
    text = hko_weather_brief(hko_forecast())
    assert "16–21°C" in text and "currently 17°C" in text
    assert "proper jacket" in text
    assert "bring an umbrella" in text
    assert "Strong Monsoon Signal" in text
    assert "Hong Kong Observatory" not in text
    assert "https://" not in text
    assert len(text.split()) < 100
    assert "Looking ahead" not in text
    assert "Humidity" not in text


def test_brief_weather_preserves_alerts_and_can_expand():
    report = hko_forecast()
    report["special_tips"] = ["Stay away from the shoreline. " * 30]
    assert hko_weather_brief(report).count("Stay away from the shoreline.") == 1
    assert report["special_tips"][0] in hko_weather_brief(report, detailed=True)
    assert "Looking ahead" in hko_weather_brief(report, detailed=True)


def test_missing_weather_does_not_pretend_clothing_advice_is_known():
    report = hko_forecast()
    report["today"] = {"date": "2026-11-15"}
    report["current"] = {}
    report["forecast_description"] = ""
    report["warnings"] = []
    text = hko_weather_brief(report)
    assert "jacket verdict unavailable" in text
    assert "umbrella verdict uncertain" in text


def test_long_cold_front_bulletin_is_summarized_not_pasted():
    report = hko_forecast()
    report["special_tips"] = [
        "A cold front has moved across the coast of Guangdong. "
        "Under the influence of the northeast monsoon associated with the cold front, local weather will become cooler progressively today. "
        "There will be a few rain patches. "
        "The weather will be cool in the morning and at night on Wednesday and Thursday. "
        "The minimum temperatures will be around 16 degrees in the urban areas, and a couple of degrees lower in the New Territories. "
        "Members of the public please be aware of the change in weather and are reminded to keep warm. "
        "Besides, under the combined effect of spring tide and the northeast monsoon, water levels over local coastal areas are expected to be slightly higher than normal on Wednesday night. "
        "Minor flooding may occur over some low-lying areas."
    ]
    text = hko_weather_brief(report)
    assert len(text.split()) < 85
    assert "Urban lows around 16°C" in text
    assert "Wednesday and Thursday: Urban lows" in text
    assert "New Territories" in text
    assert "Wednesday night: Minor flooding may occur" in text
    assert "Strong Monsoon Signal" in text
    assert "cold front has moved" not in text
    assert "https://" not in text


def test_advisory_excerpt_keeps_negation_and_uncertainty():
    from services.personal_briefs import _compact_weather_advisory

    assert "not expected" in _compact_weather_advisory(
        "Flooding is not expected tonight."
    )
    assert "may" in _compact_weather_advisory(
        "Lightning may occur. Avoid exposed areas."
    )


def test_analytics_ignores_noise_but_reports_change_and_stale_data():
    now = datetime.now(timezone.utc)
    report = {
        "project": {"name": "App"},
        "status": "live",
        "days": 7,
        "updatedAt": now.isoformat(),
        "totals": {"activeUsers": 102, "screenPageViews": 200},
        "previous": {"activeUsers": 100},
    }
    assert analytics_brief([report], now) is None
    report["totals"]["activeUsers"] = 150
    text, signature = analytics_brief([report], now)
    assert "up 50%" in text
    report["updatedAt"] = (now - timedelta(days=3)).isoformat()
    text, other = analytics_brief([report], now)
    assert "stale data" in text and "150" not in text
    assert signature != other
