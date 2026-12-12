"""Owner-scoped Schwab OAuth and fixed, read-only portfolio requests.

Broker tokens may carry trading permissions. Curie exposes no order or transfer
operation; only the isolated OAuth exchange uses POST.
"""

import asyncio
import os
import secrets
import threading
import time
from urllib.parse import urlencode, urlsplit
import weakref

import httpx

from services.credential_vault import get_credential, put_credential
from services.oauth_state import consume_oauth_state, save_oauth_state

BASE = "https://api.schwabapi.com"
PROVIDER = "schwab"
_REFRESH_LOCKS_GUARD = threading.Lock()
_REFRESH_LOCKS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
] = weakref.WeakKeyDictionary()


def _refresh_lock(owner: str) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    with _REFRESH_LOCKS_GUARD:
        per_loop = _REFRESH_LOCKS.setdefault(loop, {})
        lock = per_loop.get(owner)
        if lock is None:
            lock = asyncio.Lock()
            per_loop[owner] = lock
        return lock


def require_owner(owner):
    if not owner or owner != os.getenv("MASTER_USER_ID"):
        raise PermissionError("Schwab portfolio access is owner-only")


def configuration():
    keys = ("SCHWAB_CLIENT_ID", "SCHWAB_CLIENT_SECRET", "SCHWAB_REDIRECT_URI")
    if not all(os.getenv(key) for key in keys):
        raise RuntimeError(
            "Schwab is not configured. App key, app secret and callback URL are needed."
        )
    redirect = os.environ["SCHWAB_REDIRECT_URI"]
    parsed = urlsplit(redirect)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.fragment
        or parsed.query
    ):
        raise RuntimeError(
            "Schwab callback must be an HTTPS URL without query or fragment"
        )
    return os.environ["SCHWAB_CLIENT_ID"], os.environ["SCHWAB_CLIENT_SECRET"], redirect


def authorization_url(owner):
    require_owner(owner)
    key, _, redirect = configuration()
    state = secrets.token_urlsafe(32)
    save_oauth_state(
        owner,
        {
            "id": state,
            "state": state,
            "provider": PROVIDER,
            "expires_at": time.time() + 600,
            "used": False,
        },
    )
    return (
        BASE
        + "/v1/oauth/authorize?"
        + urlencode(
            {
                "client_id": key,
                "redirect_uri": redirect,
                "response_type": "code",
                "state": state,
            }
        )
    )


async def _token_request(payload):
    key, secret, _ = configuration()
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            response = await client.post(
                BASE + "/v1/oauth/token", auth=(key, secret), data=payload
            )
        if response.status_code != 200:
            raise PermissionError(
                "Schwab authorization failed or expired; reconnect the account."
            )
        token = response.json()
        if not token.get("access_token"):
            raise ValueError
        token["expires_at"] = time.time() + int(token["expires_in"]) - 60
        return token
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError(
            "Schwab token service is unavailable or returned invalid data"
        ) from None


async def exchange_authorization_code(state, code):
    owner, _ = consume_oauth_state(state, provider=PROVIDER)
    require_owner(owner)
    _, _, redirect = configuration()
    token = await _token_request(
        {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect}
    )
    put_credential(owner, PROVIDER, token)


async def portfolio(owner):
    require_owner(owner)
    configuration()
    token = get_credential(owner, PROVIDER)
    if not token:
        raise PermissionError(
            "Schwab is not connected yet. Complete the browser authorization after adding the app credentials."
        )
    if float(token.get("expires_at", 0)) <= time.time():
        async with _refresh_lock(owner):
            latest = get_credential(owner, PROVIDER)
            if latest:
                token = latest
            if float(token.get("expires_at", 0)) <= time.time():
                if not token.get("refresh_token"):
                    raise PermissionError(
                        "Schwab authorization expired; reconnect the account."
                    )
                fresh = await _token_request(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": token["refresh_token"],
                    }
                )
                token.update(fresh)
                put_credential(owner, PROVIDER, token)
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
            response = await client.get(
                BASE + "/trader/v1/accounts",
                params={"fields": "positions"},
                headers={"Authorization": "Bearer " + token["access_token"]},
            )
        if response.status_code in (401, 403):
            raise PermissionError(
                "Schwab access expired or is not permitted; reconnect or check account eligibility."
            )
        if response.status_code != 200:
            raise RuntimeError("Schwab portfolio is temporarily unavailable.")
        return normalize(response.json())
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        raise RuntimeError(
            "Schwab portfolio data could not be retrieved or validated."
        ) from None


def normalize(payload):
    """Allowlist summary fields; never return account IDs, orders or credentials."""
    if not isinstance(payload, list):
        raise ValueError("Invalid accounts response")
    accounts = []
    for index, item in enumerate(payload):
        account = item["securitiesAccount"]
        balances = account.get("currentBalances") or {}
        positions = []
        for position in account.get("positions") or []:
            instrument = position.get("instrument") or {}
            positions.append(
                {
                    "symbol": instrument.get("symbol", "Unknown"),
                    "asset_type": instrument.get("assetType", "Unknown"),
                    "long_quantity": position.get("longQuantity"),
                    "short_quantity": position.get("shortQuantity"),
                    "market_value": position.get("marketValue"),
                    "day_profit_loss": position.get("currentDayProfitLoss"),
                }
            )
        accounts.append(
            {
                "label": f"Account {index + 1}",
                "liquidation_value": balances.get("liquidationValue"),
                "cash_balance": balances.get("cashBalance"),
                "positions": positions,
            }
        )
    return {
        "accounts": accounts,
        "retrieved_at": time.time(),
        "source": "Charles Schwab",
        "currency": "USD",
    }
