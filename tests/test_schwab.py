import time
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock

import httpx
import pytest

from connectors import schwab


@pytest.mark.parametrize(
    "text", ["Show my Schwab portfolio", "How is my stock portfolio doing?"]
)
def test_portfolio_routing(text):
    from agent.intent_router import classify_request

    assert classify_request(text).action == "schwab_portfolio"


@pytest.mark.asyncio
async def test_setup_endpoint_guards(configured, monkeypatch):
    from connectors.api import schwab_oauth_start
    from fastapi import HTTPException

    monkeypatch.setenv("CURIE_SETUP_TOKEN", "setup-secret")
    with pytest.raises(HTTPException) as error:
        await schwab_oauth_start("owner", "wrong")
    assert error.value.status_code == 403
    with pytest.raises(HTTPException):
        await schwab_oauth_start("other", "setup-secret")
    result = await schwab_oauth_start("owner", "setup-secret")
    assert result["authorization_url"].startswith(schwab.BASE)


@pytest.fixture
def configured(monkeypatch):
    for key, value in {
        "MASTER_USER_ID": "owner",
        "SCHWAB_CLIENT_ID": "test-key",
        "SCHWAB_CLIENT_SECRET": "test-secret",  # pragma: allowlist secret
        "SCHWAB_REDIRECT_URI": "https://example.com/oauth/schwab/callback",
    }.items():
        monkeypatch.setenv(key, value)


def mock_http(monkeypatch, handler):
    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        schwab.httpx,
        "AsyncClient",
        lambda **kw: client_class(transport=httpx.MockTransport(handler), **kw),
    )


@pytest.mark.asyncio
async def test_owner_and_missing_config(monkeypatch):
    monkeypatch.setenv("MASTER_USER_ID", "owner")
    monkeypatch.delenv("SCHWAB_CLIENT_ID", raising=False)
    with pytest.raises(PermissionError):
        await schwab.portfolio("other")
    with pytest.raises(RuntimeError, match="not configured"):
        await schwab.portfolio("owner")


@pytest.mark.asyncio
async def test_not_connected(configured, monkeypatch):
    monkeypatch.setattr(schwab, "get_credential", lambda *a: None)
    with pytest.raises(PermissionError, match="not connected"):
        await schwab.portfolio("owner")


@pytest.mark.asyncio
async def test_fixed_get_and_redaction(configured, monkeypatch):
    monkeypatch.setattr(
        schwab,
        "get_credential",
        lambda *a: {"access_token": "private-token", "expires_at": time.time() + 3600},
    )

    def handler(request):
        assert request.method == "GET"
        assert str(request.url) == schwab.BASE + "/trader/v1/accounts?fields=positions"
        return httpx.Response(
            200,
            json=[
                {
                    "securitiesAccount": {
                        "accountNumber": "private-account",
                        "currentBalances": {"liquidationValue": 120},
                        "positions": [
                            {"instrument": {"symbol": "XYZ"}, "marketValue": 100}
                        ],
                    }
                }
            ],
        )

    mock_http(monkeypatch, handler)
    report = await schwab.portfolio("owner")
    assert report["accounts"][0]["positions"][0]["symbol"] == "XYZ"
    assert "private-" not in str(report)
    assert report["accounts"][0]["cash_balance"] is None


@pytest.mark.asyncio
async def test_refresh_preserves_refresh_token(configured, monkeypatch):
    monkeypatch.setattr(
        schwab,
        "get_credential",
        lambda *a: {"access_token": "old", "refresh_token": "refresh", "expires_at": 0},
    )
    saved = []
    monkeypatch.setattr(schwab, "put_credential", lambda *args: saved.append(args[2]))
    methods = []

    def handler(request):
        methods.append(request.method)
        if request.method == "POST":
            assert request.url.path == "/v1/oauth/token"
            return httpx.Response(200, json={"access_token": "new", "expires_in": 1800})
        assert request.headers["Authorization"] == "Bearer new"
        return httpx.Response(200, json=[])

    mock_http(monkeypatch, handler)
    await schwab.portfolio("owner")
    assert methods == ["POST", "GET"]
    assert saved[0]["refresh_token"] == "refresh"


@pytest.mark.asyncio
async def test_oauth_state_single_use(configured, monkeypatch):
    url = schwab.authorization_url("owner")
    state = parse_qs(urlsplit(url).query)["state"][0]
    monkeypatch.setattr(
        schwab, "_token_request", AsyncMock(return_value={"access_token": "test"})
    )
    saved = []
    monkeypatch.setattr(schwab, "put_credential", lambda *args: saved.append(args))
    await schwab.exchange_authorization_code(state, "code")
    assert saved[0][0:2] == ("owner", "schwab")
    with pytest.raises(PermissionError):
        await schwab.exchange_authorization_code(state, "code")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,payload",
    [(403, {"secret": "private"}), (200, None)],  # pragma: allowlist secret
)
async def test_provider_errors_are_safe(configured, monkeypatch, status, payload):
    monkeypatch.setattr(
        schwab,
        "get_credential",
        lambda *a: {"access_token": "private-token", "expires_at": time.time() + 3600},
    )
    mock_http(monkeypatch, lambda r: httpx.Response(status, json=payload))
    with pytest.raises((RuntimeError, PermissionError)) as error:
        await schwab.portfolio("owner")
    assert "private" not in str(error.value)
