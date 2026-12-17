from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.tooling import market_research as market
from agent.tooling.contracts import ToolContext
from agent.intent_router import classify_request

NOW = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)


def chart(symbol, prices):
    return {
        "chart": {
            "result": [
                {
                    "meta": {"currency": "USD", "symbol": symbol},
                    "timestamp": [
                        int(NOW.timestamp()) - 86400 * i
                        for i in reversed(range(len(prices)))
                    ],
                    "indicators": {"quote": [{"close": prices}]},
                }
            ]
        }
    }


def chain():
    return {
        "s": "ok",
        "underlying": ["AAPL"],
        "side": ["call"],
        "strike": [100],
        "expiration": [1797627600],
        "updated": [1797282000],
        "bid": [3],
        "ask": [3.5],
        "iv": [0.22],
        "delta": [0.5],
    }


@pytest.mark.parametrize(
    "text",
    [
        "Research AAPL stock",
        "Compare SPY and QQQ",
        "/market 0700.HK",
        "/options AAPL",
        "Show me NVDA calls",
        "Analyze $TSLA",
        "market research on MSFT",
    ],
)
def test_market_intent(text):
    assert classify_request(text).action == "market_research"


@pytest.mark.parametrize(
    "text",
    [
        "Research AI",
        "compare RAM and SSD",
        "options for dinner",
        "what are my options",
        "stop portfolio briefs",
        "buy 10 AAPL shares",
        "/research robotics",
        "order stock",
        "show my stock portfolio",
        "call mom",
        "in stock",
        "research climate change",
    ],
)
def test_no_market_capture(text):
    assert market.market_command(text) is None


def test_history_adjusted_returns_and_missing_data():
    data = chart("ABC", [100, 50, 55])
    data["chart"]["result"][0]["indicators"]["adjclose"] = [{"adjclose": [50, 50, 55]}]
    out = market._history("ABC", data, NOW)
    assert "+10.00%" in out and "drawdown 0.00%" in out and "21 sessions n/a" in out
    assert "drawdown -50.00%" in market._history(
        "ABC", chart("ABC", [100, 50, 55]), NOW
    )
    with pytest.raises(ValueError):
        market._history("ABC", chart("XYZ", [1]), NOW)
    with pytest.raises(ValueError):
        market._history("ABC", chart("ABC", [float("nan")]), NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,profit,breakeven",
    [
        ("/options call 100 3.50 110", "+650.00", "103.50"),
        ("/options put 100 2 90", "+800", "98"),
        ("/options put 100 2 110", "-200", "98"),
    ],
)
async def test_payoff_no_network(query, profit, breakeven, monkeypatch):
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: pytest.fail("unexpected network")
    )
    out = await market.MarketResearchTool().execute(
        {"query": query}, ToolContext("user")
    )
    assert profit in out.text and "Break-even $" + breakeven in out.text


@pytest.mark.asyncio
async def test_options_access_and_stale_data(monkeypatch):
    seen = []

    async def get(client, url, params, headers):
        seen.append((url, params, headers))
        return chain()

    monkeypatch.setattr(market, "_get", get)
    monkeypatch.setenv("MASTER_USER_ID", "owner")
    monkeypatch.setenv("MARKETDATA_TOKEN", "fixture")
    monkeypatch.setattr(
        market, "_snapshot", AsyncMock(return_value="NVDA price history")
    )
    missing = await market._options(None, ["NVDA"], "guest", NOW)
    assert "token" in missing and "NVDA price history" in missing
    assert not seen
    demo = await market._options(None, ["AAPL"], "guest", NOW)
    assert "HISTORICAL DEMO" in demo and "stale" in demo and not seen[-1][2]
    report = await market._options(None, ["AAPL", "2026-12-18", "call"], "owner", NOW)
    assert "IV 22.0%" in report and "spread 0.50" in report and "OI n/a" in report
    assert (
        seen[-1][2]["Authorization"].startswith("Bearer ") and "fixture" not in report
    )
    assert "break-even $103.50" in report
    assert seen[-1][1]["expiration"] == "2026-12-18"


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,fragment",
    [
        ("/market SPY QQQ", "QQQ • USD"),
        ("Compare SPY and QQQ", "SPY • USD"),
        ("Research NVDA stock", "NVDA • USD"),
        ("/options AAPL", "HISTORICAL DEMO"),
        ("/options put 100 2 90", "Break-even $98"),
    ],
)
async def test_chat_workflow(query, fragment, monkeypatch):
    from agent.chat_workflow import ChatWorkflow
    from memory.users import UserManager

    async def get(client, url, params, headers=None):
        if "marketdata.app" in url:
            return {**chain(), "updated": [1600000000]}
        data = chart(url.split("/")[-1], [100, 105, 102])
        data["chart"]["result"][0]["timestamp"] = [1600000000, 1600086400, 1600172800]
        return data

    monkeypatch.setattr(market, "_get", get)
    monkeypatch.setattr(market, "_headlines", AsyncMock(return_value="No headlines"))
    monkeypatch.delenv("MARKETDATA_TOKEN", raising=False)
    owner = UserManager.get_or_create_user_internal_id("telegram", "market-user")
    result = await ChatWorkflow().process_message(
        dict(
            platform="telegram",
            external_user_id="market-user",
            external_chat_id="market-user",
            internal_id=owner,
            message_id="market-1",
            text=query,
            timestamp=datetime.now(timezone.utc),
        )
    )
    assert fragment in result["text"], result["text"]


@pytest.mark.asyncio
async def test_news_keeps_only_recent_matching_yahoo_links():
    xml = "<rss><channel>"
    for title, domain in [
        ("Apple earnings", "finance.yahoo.com"),
        ("Other company", "finance.yahoo.com"),
        ("Apple earnings", "example.org"),
    ]:
        xml += f"<item><title>{title}</title><link>https://{domain}/news/one</link><pubDate>Wed, 16 Dec 2026 10:00:00 +0000</pubDate></item>"
    xml += "</channel></rss>"
    client = AsyncMock()
    client.get.return_value = httpx.Response(
        200, text=xml, request=httpx.Request("GET", "https://finance.yahoo.com")
    )
    report = await market._headlines(client, "AAPL", NOW)
    assert (
        report.count("Apple earnings") == 1
        and "Other company" not in report
        and "example.org" not in report
    )


@pytest.mark.asyncio
async def test_partial_outage_and_invalid_symbols(monkeypatch):
    async def get(client, url, params):
        if url.endswith("/MSFT"):
            raise httpx.ReadTimeout("timeout")
        data = chart("AAPL", [1, 2])
        data["chart"]["result"][0]["timestamp"] = [1600000000, 1600086400]
        return data

    monkeypatch.setattr(market, "_get", get)
    tool = market.MarketResearchTool()
    report = await tool.execute({"query": "/market MSFT AAPL"}, ToolContext("user"))
    assert "MSFT • no usable" in report.text and "AAPL • USD" in report.text
    for query in (
        "/market ../AAPL",
        "/market A B C D",
        "/options AAPL 2026-99-01",
        "/options put -1 2 3",
    ):
        assert (
            await tool.execute({"query": query}, ToolContext("user"))
        ).text == market.HELP
