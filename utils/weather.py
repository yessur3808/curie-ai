"""Keyless live weather and forecast data from public official providers."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import asyncio
import aiohttp
import httpx
import re
from utils.ttl_cache import TTLCache
from agent.tooling.errors import ProviderAccessError

_TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
_REQUEST_DEADLINE = 12.0
_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_HKO_URL = "https://data.weather.gov.hk/weatherAPI/opendata/weather.php"
_HKO_HOME_URL = "https://www.hko.gov.hk/en/index.html"
_WMO = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Rime fog",
    51: "Light drizzle",
    53: "Drizzle",
    55: "Heavy drizzle",
    56: "Light freezing drizzle",
    57: "Freezing drizzle",
    61: "Light rain",
    63: "Rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Light snow",
    73: "Snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Light rain showers",
    81: "Rain showers",
    82: "Heavy rain showers",
    85: "Light snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with hail",
    99: "Severe thunderstorm with hail",
}
_WET_CODES = frozenset({51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82, 95, 96, 99})
_GEOCODE_CACHE = TTLCache(
    ttl_seconds=3600,
    max_size=256,
    name="public_geocoding",
    owner_scope="public",
    invalidation_event="TTL expiry or geocoder configuration change",
    sensitivity="public",
)


def reset_cache() -> None:
    """Clear process-local geocoding results for tests and runtime reloads."""
    _GEOCODE_CACHE.clear()


def is_hong_kong_location(city: str) -> bool:
    """Return whether a user/profile location should use the official HKO feed."""
    normalized = re.sub(r"[^a-z]", "", str(city or "").casefold())
    return normalized in {"hk", "hksar", "hongkong", "hongkongsar"}


async def _get(client, url, *, params):
    """Retry public read-only requests once, with a total per-stage deadline."""
    stage = "geocoding" if url == _GEOCODE_URL else "forecast"
    try:
        async with asyncio.timeout(_REQUEST_DEADLINE):
            for attempt in range(2):
                try:
                    response = await client.get(url, params=params)
                    response.raise_for_status()
                    return response
                except httpx.HTTPStatusError as exc:
                    status = exc.response.status_code
                    transient = status in {408, 502, 503, 504}
                    if not transient or attempt:
                        raise ProviderAccessError(
                            provider="Open-Meteo",
                            status=status,
                            code=f"weather_{stage}_http_{status}",
                            user_message="The weather provider is currently unavailable. Please try again later.",
                            retryable=transient or status == 429,
                        ) from exc
                except (
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.RemoteProtocolError,
                ) as exc:
                    if attempt:
                        raise ProviderAccessError(
                            provider="Open-Meteo",
                            status=None,
                            code=f"weather_{stage}_{type(exc).__name__}",
                            user_message="I couldn't reach the weather provider after two attempts. Please try again later.",
                            retryable=True,
                        ) from exc
                await asyncio.sleep(0.25)
    except TimeoutError as exc:
        raise ProviderAccessError(
            provider="Open-Meteo",
            status=None,
            code=f"weather_{stage}_deadline",
            user_message="The weather provider took too long to respond. The check has stopped; please try again later.",
            retryable=True,
        ) from exc


async def _geocode(client: httpx.AsyncClient, city: str) -> dict:
    key = city.strip().casefold()
    cached = _GEOCODE_CACHE.get(key)
    if cached is not None:
        return cached
    geo = await _get(
        client,
        _GEOCODE_URL,
        params={"name": city, "count": 1, "language": "en", "format": "json"},
    )
    geo.raise_for_status()
    matches = geo.json().get("results") or []
    if not matches:
        raise ValueError(f"Could not find a location named {city!r}")
    place = matches[0]
    _GEOCODE_CACHE.set(key, place)
    return place


async def get_weather(city: str, unit: str = "metric", day_offset: int = 0):
    """Return current conditions or a daily forecast with hard network timeouts."""
    if is_hong_kong_location(city):
        return await get_hko_weather(day_offset=day_offset)
    temp_unit = "fahrenheit" if unit == "imperial" else "celsius"
    async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False) as client:
        place = await _geocode(client, city)
        common = {
            "latitude": place["latitude"],
            "longitude": place["longitude"],
            "temperature_unit": temp_unit,
            "timezone": "auto",
        }
        if day_offset:
            response = await _get(
                client,
                _FORECAST_URL,
                params={
                    **common,
                    "forecast_days": max(2, day_offset + 1),
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,rain_sum",
                },
            )
            response.raise_for_status()
            daily = response.json()["daily"]
            if day_offset >= len(daily["time"]):
                raise ValueError("Forecast is not available that far ahead")
            code = int(daily["weather_code"][day_offset])
            rain = float(daily["rain_sum"][day_offset] or 0)
            low, high = (
                daily["temperature_2m_min"][day_offset],
                daily["temperature_2m_max"][day_offset],
            )
            temperature = round((float(low) + float(high)) / 2)
            result = {
                "date": daily["time"][day_offset],
                "low": low,
                "high": high,
                "precipitation_probability": daily["precipitation_probability_max"][
                    day_offset
                ],
            }
        else:
            response = await _get(
                client,
                _FORECAST_URL,
                params={
                    **common,
                    "current": (
                        "temperature_2m,apparent_temperature,relative_humidity_2m,"
                        "precipitation,rain,showers,weather_code"
                    ),
                },
            )
            response.raise_for_status()
            payload = response.json()
            current = payload["current"]
            code = int(current["weather_code"])
            rain = float(current.get("rain", 0) or 0) + float(
                current.get("showers", 0) or 0
            )
            temperature = current["temperature_2m"]
            result = {
                "observed_at": (
                    datetime.fromisoformat(current["time"])
                    .replace(
                        tzinfo=timezone(
                            timedelta(seconds=int(payload.get("utc_offset_seconds", 0)))
                        )
                    )
                    .isoformat()
                    if current.get("time")
                    else None
                ),
                "apparent_temperature": current.get("apparent_temperature"),
                "relative_humidity": current.get("relative_humidity_2m"),
            }
    is_raining = rain > 0 or code in _WET_CODES
    temp_c = (
        (float(temperature) - 32.0) * 5.0 / 9.0
        if unit == "imperial"
        else float(temperature)
    )
    tips = []
    if temp_c < 16:
        tips.append("Take a jacket.")
    elif temp_c > 30:
        tips.append("Stay hydrated.")
    if is_raining:
        tips.append("Bring an umbrella.")
    result.update(
        {
            "city": place.get("name", city),
            "country": place.get("country"),
            "temperature": temperature,
            "description": _WMO.get(code, "Unknown conditions"),
            "weather_code": code,
            "rain_mm": rain,
            "is_raining": is_raining,
            "tips": tips,
            "source": "Open-Meteo",
        }
    )
    return result


def extract_city_from_message(message):
    """Compatibility wrapper around the canonical city recognizer."""
    from utils.datetime_info import extract_city_from_message as extract_city

    return extract_city(message)


async def get_weather_range(
    city: str, start_date: date, end_date: date, unit: str = "metric"
) -> dict:
    """Return one bounded daily forecast range in a single provider request."""
    if is_hong_kong_location(city):
        return await get_hko_weather_range(start_date, end_date)
    if end_date < start_date:
        raise ValueError("Forecast end date must not be before its start date")
    temp_unit = "fahrenheit" if unit == "imperial" else "celsius"
    async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False) as client:
        place = await _geocode(client, city)
        today = datetime.now(ZoneInfo(place.get("timezone") or "UTC")).date()
        start_offset = (start_date - today).days
        end_offset = (end_date - today).days
        if start_offset < 0:
            raise ValueError(
                "Historical weather is not available through this forecast tool"
            )
        if end_offset > 15:
            raise ValueError("Forecast is not available that far ahead")
        response = await _get(
            client,
            _FORECAST_URL,
            params={
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "temperature_unit": temp_unit,
                "timezone": "auto",
                "forecast_days": end_offset + 1,
                "daily": (
                    "weather_code,temperature_2m_max,temperature_2m_min,"
                    "precipitation_probability_max,rain_sum"
                ),
            },
        )
        response.raise_for_status()
        daily = response.json()["daily"]

    days = []
    indices = [
        index
        for index, value in enumerate(daily["time"])
        if start_date.isoformat() <= value <= end_date.isoformat()
    ]
    if len(indices) != (end_date - start_date).days + 1:
        raise ValueError("Provider did not return every requested forecast date")
    for index in indices:
        code = int(daily["weather_code"][index])
        rain = float(daily["rain_sum"][index] or 0)
        days.append(
            {
                "date": daily["time"][index],
                "low": daily["temperature_2m_min"][index],
                "high": daily["temperature_2m_max"][index],
                "precipitation_probability": daily["precipitation_probability_max"][
                    index
                ],
                "description": _WMO.get(code, "Unknown conditions"),
                "rain_mm": rain,
                "is_raining": rain > 0 or code in _WET_CODES,
            }
        )
    return {
        "city": place.get("name", city),
        "country": place.get("country"),
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "days": days,
        "source": "Open-Meteo",
    }


def _hko_value(items: list[dict], place: str, key: str = "value"):
    """Return one named HKO station value, falling back to the first value."""
    for item in items:
        if item.get("place") == place and item.get(key) is not None:
            return item[key]
    for item in items:
        if item.get(key) is not None:
            return item[key]
    return None


def _hko_date(value: str) -> date:
    return datetime.strptime(value, "%Y%m%d").date()


def _hko_today() -> date:
    return datetime.now(ZoneInfo("Asia/Hong_Kong")).date()


async def get_hko_weather_report(for_date: date | None = None) -> dict:
    """Return an HKO-only Hong Kong morning report with official provenance.

    The five payloads are the public feeds behind the Hong Kong Observatory
    website: local forecast, nine-day forecast, current readings, warning
    summary, and special weather tips. No third-party fallback is used.
    """
    requested_date = for_date or _hko_today()
    data_types = ("flw", "fnd", "rhrread", "warnsum", "swt")

    async def fetch(client: httpx.AsyncClient, data_type: str) -> dict:
        try:
            response = await client.get(
                _HKO_URL, params={"dataType": data_type, "lang": "en"}
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("HKO returned a non-object payload")
            return payload
        except (httpx.HTTPError, ValueError) as exc:
            status = (
                exc.response.status_code
                if isinstance(exc, httpx.HTTPStatusError)
                else None
            )
            raise ProviderAccessError(
                provider="Hong Kong Observatory",
                status=status,
                code=f"hko_{data_type}_unavailable",
                user_message=(
                    "I couldn't reach the Hong Kong Observatory weather feed. "
                    "Please try again later."
                ),
                retryable=True,
            ) from exc

    async with httpx.AsyncClient(
        timeout=_TIMEOUT,
        follow_redirects=False,
        headers={"User-Agent": "Curie-AI weather brief"},
    ) as client:
        flw, fnd, current, warnsum, special = await asyncio.gather(
            *(fetch(client, data_type) for data_type in data_types)
        )

    forecasts = []
    for item in fnd.get("weatherForecast") or []:
        forecast_date = _hko_date(str(item["forecastDate"]))
        forecasts.append(
            {
                "date": forecast_date.isoformat(),
                "weekday": item.get("week"),
                "low": (item.get("forecastMintemp") or {}).get("value"),
                "high": (item.get("forecastMaxtemp") or {}).get("value"),
                "min_humidity": (item.get("forecastMinrh") or {}).get("value"),
                "max_humidity": (item.get("forecastMaxrh") or {}).get("value"),
                "description": item.get("forecastWeather") or "",
                "wind": item.get("forecastWind") or "",
                "significant_rain_probability": item.get("PSR"),
            }
        )
    today = next(
        (item for item in forecasts if item["date"] == requested_date.isoformat()),
        None,
    )
    if today is None:
        # HKO's afternoon nine-day bulletin can begin with tomorrow while the
        # separate local forecast still covers this afternoon and tonight.
        # Preserve that official same-day forecast instead of substituting a
        # third-party provider or failing a routine "weather today" request.
        forecast_text = str(flw.get("forecastDesc") or "").strip()
        if requested_date == _hko_today() and forecast_text:
            wind = next(
                (
                    sentence.strip()
                    for sentence in re.split(r"(?<=[.!?])\s+", forecast_text)
                    if "wind" in sentence.casefold()
                ),
                "",
            )
            today = {
                "date": requested_date.isoformat(),
                "weekday": requested_date.strftime("%A"),
                "low": None,
                "high": None,
                "min_humidity": None,
                "max_humidity": None,
                "description": forecast_text,
                "wind": wind,
                "significant_rain_probability": None,
            }
            forecasts.insert(0, today)
        else:
            raise ProviderAccessError(
                provider="Hong Kong Observatory",
                status=None,
                code="hko_today_missing",
                user_message=(
                    "The Hong Kong Observatory has not published the requested "
                    "forecast yet."
                ),
                retryable=True,
            )

    temperatures = (current.get("temperature") or {}).get("data") or []
    humidities = (current.get("humidity") or {}).get("data") or []
    rainfall = (current.get("rainfall") or {}).get("data") or []
    uv_data = (current.get("uvindex") or {}).get("data") or []

    warnings = [
        str(value).strip()
        for value in current.get("warningMessage") or []
        if str(value).strip()
    ]
    for warning in warnsum.values():
        if not isinstance(warning, dict):
            continue
        name = str(warning.get("name") or "").strip()
        kind = str(warning.get("type") or "").strip()
        summary = " ".join(value for value in (kind, name) if value)
        if summary and not any(
            (name and name.casefold() in item.casefold())
            or summary.casefold() in item.casefold()
            for item in warnings
        ):
            warnings.append(summary)

    special_tips = []
    for item in special.get("swt") or []:
        if isinstance(item, dict):
            value = item.get("desc") or item.get("content")
        else:
            value = item
        if value and str(value).strip():
            special_tips.append(str(value).strip())

    return {
        "city": "Hong Kong",
        "source": "Hong Kong Observatory",
        "source_url": _HKO_HOME_URL,
        "forecast_date": requested_date.isoformat(),
        "forecast_period": flw.get("forecastPeriod"),
        "forecast_description": flw.get("forecastDesc"),
        "general_situation": flw.get("generalSituation"),
        "outlook": flw.get("outlook"),
        "update_time": flw.get("updateTime") or fnd.get("updateTime"),
        "today": today,
        "forecast": forecasts,
        "current": {
            "temperature": _hko_value(temperatures, "Hong Kong Observatory"),
            "temperature_time": (current.get("temperature") or {}).get("recordTime"),
            "humidity": _hko_value(humidities, "Hong Kong Observatory"),
            "rainfall_max_mm": max(
                (float(item.get("max") or 0) for item in rainfall), default=0.0
            ),
            "rainfall_start": (current.get("rainfall") or {}).get("startTime"),
            "rainfall_end": (current.get("rainfall") or {}).get("endTime"),
            "uv_index": _hko_value(uv_data, "King's Park"),
            "uv_description": next(
                (
                    item.get("desc")
                    for item in uv_data
                    if item.get("place") == "King's Park"
                ),
                None,
            ),
        },
        "warnings": warnings,
        "special_tips": special_tips,
    }


def _hko_forecast_is_wet(item: dict) -> bool:
    text = " ".join(
        str(item.get(key) or "") for key in ("description", "forecast_description")
    ).casefold()
    return bool(
        re.search(r"\b(rain|rainy|showers?|drizzle|thunderstorms?|squally)\b", text)
    )


async def get_hko_weather(day_offset: int = 0) -> dict:
    """Adapt official HKO data to Curie's normal single-day weather contract."""
    local_today = _hko_today()
    target = local_today + timedelta(days=day_offset)
    report = await get_hko_weather_report(local_today)
    day = next(
        (item for item in report["forecast"] if item["date"] == target.isoformat()),
        None,
    )
    if day is None:
        raise ValueError(
            "Hong Kong Observatory forecast is not available that far ahead"
        )

    current = report["current"] if day_offset == 0 else {}
    low, high = day.get("low"), day.get("high")
    temperature = current.get("temperature")
    if temperature is None and low is not None and high is not None:
        temperature = round((float(low) + float(high)) / 2)
    raining_now = bool(day_offset == 0 and (current.get("rainfall_max_mm") or 0) > 0)
    forecast_wet = _hko_forecast_is_wet(day)
    tips = []
    if low is not None:
        if float(low) <= 16:
            tips.append("Take a proper jacket.")
        elif float(low) <= 20:
            tips.append("Take a light jacket or cardigan.")
    if forecast_wet:
        tips.append("Bring an umbrella.")

    return {
        "city": "Hong Kong",
        "country": "Hong Kong",
        "date": target.isoformat(),
        "low": low,
        "high": high,
        "temperature": temperature,
        "description": day.get("description") or report.get("forecast_description"),
        "rain_mm": current.get("rainfall_max_mm"),
        "is_raining": raining_now,
        "forecast_is_wet": forecast_wet,
        "precipitation_probability": None,
        "observed_at": current.get("temperature_time"),
        "apparent_temperature": None,
        "relative_humidity": current.get("humidity"),
        "tips": tips,
        "warnings": report.get("warnings") or [],
        "source": "Hong Kong Observatory",
        "source_url": _HKO_HOME_URL,
        "hko_report": report,
    }


async def get_hko_weather_range(start_date: date, end_date: date) -> dict:
    """Adapt HKO's official nine-day forecast to the normal range contract."""
    if end_date < start_date:
        raise ValueError("Forecast end date must not be before its start date")
    local_today = _hko_today()
    if start_date < local_today:
        raise ValueError(
            "Historical weather is not available through this forecast tool"
        )
    report = await get_hko_weather_report(local_today)
    days = []
    for item in report["forecast"]:
        if start_date.isoformat() <= item["date"] <= end_date.isoformat():
            days.append(
                {
                    **item,
                    "precipitation_probability": None,
                    "rain_mm": None,
                    "is_raining": _hko_forecast_is_wet(item),
                }
            )
    expected = (end_date - start_date).days + 1
    if len(days) != expected:
        raise ValueError(
            "Hong Kong Observatory's nine-day forecast does not cover every requested date"
        )
    return {
        "city": "Hong Kong",
        "country": "Hong Kong",
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "days": days,
        "source": "Hong Kong Observatory",
        "source_url": _HKO_HOME_URL,
    }


async def get_hko_typhoon_signal():
    url = "https://data.weather.gov.hk/weatherAPI/opendata/weather.php"
    async with httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False) as client:
        resp = await client.get(url, params={"dataType": "warnsum", "lang": "en"})
        resp.raise_for_status()
        data = resp.json()
    if not isinstance(data, dict):
        return None
    signals = []
    tc = data.get("WTCSGNL") or data.get("tcSignal")
    if isinstance(tc, dict):
        label = " ".join(
            str(tc.get(k) or "").strip() for k in ("type", "name") if tc.get(k)
        )
        if label:
            signals.append(f"Typhoon Signal: {label}")
    elif tc:
        signals.append(f"Typhoon Signal: {tc}")
    wfire = data.get("WFIRE")
    if isinstance(wfire, dict):
        label = " ".join(
            str(wfire.get(k) or "").strip() for k in ("type", "name") if wfire.get(k)
        )
        if label:
            signals.append(f"Fire Danger Warning: {label}")
    elif wfire:
        signals.append(f"Fire Danger Warning: {wfire}")
    return " | ".join(signals) if signals else None
