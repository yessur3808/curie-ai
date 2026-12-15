# utils/conversions.py
"""
Currency conversion utilities using real-time exchange rates.
Uses exchangerate.host API (free, no authentication required).
"""

import logging
import httpx
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from utils.ttl_cache import TTLCache

logger = logging.getLogger(__name__)

# Cache exchange rates to minimize API calls
# Format: {base_currency: {'rates': {...}, 'timestamp': datetime}}
_rate_cache = TTLCache(
    ttl_seconds=3600,
    max_size=32,
    name="public_exchange_rates",
    owner_scope="public",
    invalidation_event="TTL expiry or currency provider change",
    sensitivity="public",
)


def reset_cache() -> None:
    """Clear process-local exchange rates for tests and runtime reloads."""
    _rate_cache.clear()


async def get_exchange_rates(base_currency: str = "USD") -> Optional[Dict[str, float]]:
    """
    Fetch current exchange rates from exchangerate.host API.

    Args:
        base_currency: Base currency code (e.g., 'USD', 'EUR')

    Returns:
        Dictionary of currency codes to exchange rates, or None if failed
    """
    base_currency = base_currency.upper()
    cached = _rate_cache.get(base_currency)
    if cached is not None:
        logger.debug("Using cached exchange rates for %s", base_currency)
        return cached

    try:
        from urllib.parse import urlparse
        from utils.circuit_breaker import get_circuit_breaker

        # Put working keyless FX providers first; api.exchangerate.host now requires
        # an access key on most tiers and stays last as a fallback.
        fallback_urls = (
            f"https://open.er-api.com/v6/latest/{base_currency.upper()}",
            f"https://api.frankfurter.app/latest?from={base_currency.upper()}",
            f"https://api.exchangerate.host/latest?base={base_currency.upper()}",
        )
        endpoints = [
            (
                url,
                get_circuit_breaker(
                    f"fx:{urlparse(url).hostname or url}",
                    failure_threshold=2,
                    recovery_timeout_seconds=300.0,
                ),
            )
            for url in fallback_urls
        ]
        # Prefer endpoints whose circuits are closed/half_open; if every circuit
        # is open simultaneously, still allow probing the primary fallbacks so
        # we never permanently lock out currency conversion.
        eligible = [(url, brk) for url, brk in endpoints if brk.allow_request()]
        if not eligible:
            eligible = endpoints

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(10.0), follow_redirects=True
        ) as client:
            for url, breaker in eligible:
                try:
                    response = await client.get(url)
                    if response.status_code != 200:
                        breaker.record_failure(f"http_{response.status_code}")
                        logger.warning(
                            "Exchange rate endpoint %s returned HTTP %s",
                            url,
                            response.status_code,
                        )
                        continue
                    data = response.json()
                except Exception as exc:
                    breaker.record_failure(type(exc).__name__)
                    logger.warning(
                        "Exchange rate endpoint %s failed (%s), trying fallback",
                        url,
                        exc,
                    )
                    continue
                if not isinstance(data, dict):
                    breaker.record_failure("non_dict_payload")
                    continue
                ok = (
                    data.get("success", False)
                    or data.get("result") == "success"
                    or ("rates" in data and "base" in data and "success" not in data)
                )
                if ok and isinstance(data.get("rates"), dict):
                    breaker.record_success()
                    rates = data["rates"]
                    _rate_cache.set(base_currency, rates)
                    logger.info(
                        "Fetched %d exchange rates for %s", len(rates), base_currency
                    )
                    return rates
                breaker.record_failure("unsuccessful_payload")
                logger.warning(
                    "Exchange rate endpoint %s returned unsuccessful payload", url
                )
        return None
    except httpx.TimeoutException as e:
        logger.error(f"Timeout fetching exchange rates: {e}")
        return None
    except httpx.HTTPError as e:
        logger.error(f"HTTP error fetching exchange rates: {e}")
        return None
    except Exception as e:
        logger.error(f"Unexpected error fetching exchange rates: {e}")
        return None


async def convert_currency(
    amount: float, from_currency: str, to_currency: str
) -> Optional[Dict[str, Any]]:
    """
    Convert an amount from one currency to another.

    Args:
        amount: Amount to convert
        from_currency: Source currency code (e.g., 'USD')
        to_currency: Target currency code (e.g., 'EUR')

    Returns:
        Dictionary with conversion details:
        {
            'original_amount': float,
            'original_currency': str,
            'converted_amount': float,
            'converted_currency': str,
            'exchange_rate': float,
            'timestamp': datetime
        }
        Or None if conversion failed
    """
    from_currency = from_currency.upper()
    to_currency = to_currency.upper()

    # Handle same currency
    if from_currency == to_currency:
        return {
            "original_amount": amount,
            "original_currency": from_currency,
            "converted_amount": amount,
            "converted_currency": to_currency,
            "exchange_rate": 1.0,
            "timestamp": datetime.now(timezone.utc),
        }

    # Fetch exchange rates with from_currency as base
    rates = await get_exchange_rates(from_currency)
    if not rates:
        logger.error(f"Could not fetch exchange rates for {from_currency}")
        return None

    # Check if target currency exists in rates
    if to_currency not in rates:
        logger.error(f"Target currency {to_currency} not found in exchange rates")
        return None

    exchange_rate = rates[to_currency]
    converted_amount = amount * exchange_rate

    return {
        "original_amount": amount,
        "original_currency": from_currency,
        "converted_amount": round(converted_amount, 2),
        "converted_currency": to_currency,
        "exchange_rate": round(exchange_rate, 6),
        "timestamp": datetime.now(timezone.utc),
    }


def get_popular_currencies() -> list:
    """Return a list of popular currency codes."""
    return [
        "USD",
        "EUR",
        "GBP",
        "JPY",
        "CHF",
        "CAD",
        "AUD",
        "NZD",
        "CNY",
        "INR",
        "BRL",
        "ZAR",
        "MXN",
        "SGD",
        "HKD",
        "KRW",
        "SEK",
        "NOK",
        "DKK",
        "RUB",
        "TRY",
        "THB",
        "IDR",
        "MYR",
    ]


def format_currency_result(conversion: Dict[str, Any]) -> str:
    """
    Format a currency conversion result for display.

    Args:
        conversion: Result from convert_currency()

    Returns:
        Formatted string for display
    """
    original = conversion["original_amount"]
    from_cur = conversion["original_currency"]
    converted = conversion["converted_amount"]
    to_cur = conversion["converted_currency"]
    rate = conversion["exchange_rate"]

    result = f"💱 Currency Conversion:\n"
    result += f"{original:,.2f} {from_cur} = {converted:,.2f} {to_cur}\n"
    result += f"Exchange rate: 1 {from_cur} = {rate:.6f} {to_cur}"

    return result
