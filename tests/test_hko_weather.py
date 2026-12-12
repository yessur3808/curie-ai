from datetime import date, datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.tooling.contracts import ToolContext
from agent.tooling.weather_tool import WeatherTool
from utils import weather
from utils.weather import get_hko_weather_report


def _payload(data_type):
    if data_type == "flw":
        return {
            "forecastPeriod": "Weather forecast for today",
            "forecastDesc": "Sunny periods. Very dry during the day.",
            "generalSituation": "A dry northeast monsoon is affecting Guangdong.",
            "outlook": "Cloudier tomorrow.",
            "updateTime": "2026-11-21T06:45:00+08:00",
        }
    if data_type == "fnd":
        return {
            "weatherForecast": [
                {
                    "forecastDate": "20261121",
                    "week": "Saturday",
                    "forecastWind": "Northeast force 4 to 5.",
                    "forecastWeather": "Sunny periods. Very dry during the day.",
                    "forecastMaxtemp": {"value": 20, "unit": "C"},
                    "forecastMintemp": {"value": 15, "unit": "C"},
                    "forecastMaxrh": {"value": 75, "unit": "percent"},
                    "forecastMinrh": {"value": 35, "unit": "percent"},
                    "PSR": "Low",
                }
            ]
        }
    if data_type == "rhrread":
        return {
            "temperature": {
                "recordTime": "2026-11-21T07:00:00+08:00",
                "data": [{"place": "Hong Kong Observatory", "value": 16, "unit": "C"}],
            },
            "humidity": {
                "data": [
                    {"place": "Hong Kong Observatory", "value": 50, "unit": "percent"}
                ]
            },
            "rainfall": {"data": [{"place": "Wan Chai", "max": 0, "unit": "mm"}]},
            "uvindex": {"data": [{"place": "King's Park", "value": 1, "desc": "low"}]},
            "warningMessage": ["The Fire Danger Warning is Red."],
        }
    if data_type == "warnsum":
        return {"WFIRE": {"name": "Fire Danger Warning", "type": "Red"}}
    return {"swt": [{"desc": "Drink more water."}]}


@pytest.mark.asyncio
async def test_hko_report_combines_official_feeds(monkeypatch):
    async def fake_get(_self, _url, *, params):
        return httpx.Response(
            200,
            json=_payload(params["dataType"]),
            request=httpx.Request("GET", _url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    report = await get_hko_weather_report(date(2026, 11, 21))

    assert report["source"] == "Hong Kong Observatory"
    assert report["today"]["low"] == 15
    assert report["current"]["temperature"] == 16
    assert report["current"]["humidity"] == 50
    assert report["warnings"] == ["The Fire Danger Warning is Red."]
    assert report["special_tips"] == ["Drink more water."]


@pytest.mark.asyncio
async def test_hko_afternoon_feed_uses_local_today_when_nine_day_starts_tomorrow(
    monkeypatch,
):
    async def fake_get(_self, _url, *, params):
        payload = _payload(params["dataType"])
        if params["dataType"] == "fnd":
            payload["weatherForecast"][0]["forecastDate"] = "20261122"
        return httpx.Response(200, json=payload, request=httpx.Request("GET", _url))

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    monkeypatch.setattr(weather, "_hko_today", lambda: date(2026, 11, 21))
    report = await get_hko_weather_report(date(2026, 11, 21))

    assert report["today"]["date"] == "2026-11-21"
    assert report["today"]["low"] is None
    assert report["today"]["description"] == _payload("flw")["forecastDesc"]
    assert report["forecast"][1]["date"] == "2026-11-22"


def _combined_report(*, rainy=False):
    description = (
        "Cloudy with a few rain patches." if rainy else "Sunny periods. Very dry."
    )
    days = [
        {
            "date": f"2026-11-{21 + index}",
            "weekday": ("Saturday", "Sunday", "Monday")[index],
            "low": 15 + index,
            "high": 20 + index,
            "min_humidity": 35,
            "max_humidity": 75,
            "description": description if index == 0 else "Cloudy.",
            "wind": "Northeast force 4 to 5.",
            "significant_rain_probability": "Low",
        }
        for index in range(3)
    ]
    return {
        "city": "Hong Kong",
        "source": "Hong Kong Observatory",
        "source_url": "https://www.hko.gov.hk/en/index.html",
        "forecast_date": "2026-11-21",
        "forecast_description": description,
        "general_situation": "A northeast monsoon is affecting Guangdong.",
        "outlook": "Cloudier tomorrow.",
        "update_time": "2026-11-21T06:45:00+08:00",
        "today": days[0],
        "forecast": days,
        "current": {
            "temperature": 16,
            "temperature_time": "2026-11-21T07:00:00+08:00",
            "humidity": 50,
            "rainfall_max_mm": 0,
            "uv_index": 1,
            "uv_description": "low",
        },
        "warnings": [],
        "special_tips": [],
    }


@pytest.mark.asyncio
async def test_hong_kong_single_day_and_range_default_to_hko(monkeypatch):
    fetch = AsyncMock(return_value=_combined_report())
    monkeypatch.setattr(weather, "_hko_today", lambda: date(2026, 11, 21))
    monkeypatch.setattr(weather, "get_hko_weather_report", fetch)

    current = await weather.get_weather("Hong Kong")
    forecast = await weather.get_weather_range(
        "Hong Kong", date(2026, 11, 21), date(2026, 11, 22)
    )

    assert current["source"] == "Hong Kong Observatory"
    assert current["temperature"] == 16
    assert forecast["source"] == "Hong Kong Observatory"
    assert [day["date"] for day in forecast["days"]] == [
        "2026-11-21",
        "2026-11-22",
    ]


@pytest.mark.asyncio
async def test_general_today_question_uses_profile_hong_kong_and_full_hko_brief(
    monkeypatch,
):
    monkeypatch.setattr(weather, "_hko_today", lambda: date(2026, 11, 21))
    monkeypatch.setattr(
        weather, "get_hko_weather_report", AsyncMock(return_value=_combined_report())
    )
    monkeypatch.setattr(
        "utils.temporal_context.local_now",
        lambda *_args, **_kwargs: datetime(2026, 11, 21, 7, 0),
    )

    result = await WeatherTool().execute(
        {"query": "What's the weather today?"},
        ToolContext("owner", profile={"location": "Hong Kong"}),
    )

    assert result.source == "Hong Kong Observatory"
    assert "Bonjour, Hong Kong" in result.text
    assert len(result.text.split()) < 100
    assert "proper jacket" in result.text
    assert "https://" not in result.text


@pytest.mark.asyncio
async def test_hong_kong_rain_question_uses_hko_words_without_fake_percentage(
    monkeypatch,
):
    monkeypatch.setattr(weather, "_hko_today", lambda: date(2026, 11, 21))
    monkeypatch.setattr(
        weather,
        "get_hko_weather_report",
        AsyncMock(return_value=_combined_report(rainy=True)),
    )
    monkeypatch.setattr(
        "utils.temporal_context.local_now",
        lambda *_args, **_kwargs: datetime(2026, 11, 21, 7, 0),
    )

    result = await WeatherTool().execute(
        {"query": "Will it rain today?"},
        ToolContext("owner", profile={"location": "Hong Kong"}),
    )

    assert result.source == "Hong Kong Observatory"
    assert "Rain is in HKO's forecast" in result.text
    assert "%" not in result.text
