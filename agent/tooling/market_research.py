"""Bounded, read-only market research. Only validated symbols leave the process."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
import math
import os
import re
from statistics import fmean, stdev
from zoneinfo import ZoneInfo

import httpx
from defusedxml import ElementTree

from agent.tooling.contracts import ToolResult

HELP = """Market research • read-only
/market AAPL — price, performance, trend and risk
/market SPY QQQ VTI — compare up to three tickers
/options AAPL — nearby calls and puts
/options AAPL 2027-01-15 call — filter by expiry and side
/options call 100 3.50 110 — long option payoff at expiration (strike, premium, final price)
Use exchange tickers such as 0700.HK or BTC-USD. Quotes can lag. No orders are placed."""
_SYMBOL = re.compile(r"[A-Z0-9]{1,10}(?:[.-][A-Z0-9]{1,5})?")
_ALIASES = {
    "apple": "AAPL",
    "microsoft": "MSFT",
    "tesla": "TSLA",
    "nvidia": "NVDA",
    "amazon": "AMZN",
    "bitcoin": "BTC-USD",
    "ethereum": "ETH-USD",
}
_NY = ZoneInfo("America/New_York")


# Bare acronyms are ambiguous outside an explicit finance request.
_COMMON = set(
    "AAPL NVDA TSLA GOOG GOOGL META AMZN MSFT NFLX AMD INTC TSM AVGO PLTR JPM VOO SPY QQQ VTI VXUS SCHD BND TLT GLD SLV DIA IWM ARKK BRK-B BTC-USD ETH-USD".split()
)


def _looks_like_symbol(word):
    return bool(_SYMBOL.fullmatch(word.removeprefix("$").upper())) and (
        word.startswith("$")
        or word.upper() in _COMMON
        or word.lower() in _ALIASES
        or bool(re.fullmatch(r"[0-9]{1,6}\.[A-Za-z]{1,4}", word))
    )


def market_command(text: str) -> str | None:
    """Keep ambiguous research, portfolio requests and trading instructions out."""
    text = text.strip()
    if re.match(r"^/(market|options)(?:\s|$)", text, re.I):
        return text
    if len(text) > 180:
        return None
    text = re.sub(
        r"^(?:(?:can|could|would) you |please )+", "", text.rstrip("?!."), flags=re.I
    )
    symbol = r"(\$?[\w.-]+)"
    lead = r"(?:(?:show(?: me)?|research|analy[sz]e|check|look up|get)(?: the)? )?"
    match = re.fullmatch(
        lead
        + r"(options?|option chain|calls|puts) (?:on |for )?"
        + symbol
        + r"(?: (?:expiring )?(\d{4}-\d\d-\d\d))?",
        text,
        re.I,
    )
    if not match:
        match = re.fullmatch(
            lead
            + symbol
            + r" (options?|option chain|calls|puts)(?: (?:expiring )?(\d{4}-\d\d-\d\d))?",
            text,
            re.I,
        )
        if match:
            ticker, kind, expiry = match.groups()
    else:
        kind, ticker, expiry = match.groups()
    if match:
        side = {"calls": "call", "puts": "put"}.get(kind.lower(), "")
        if not _looks_like_symbol(ticker) and not (
            ticker.isupper() and kind.lower() in {"option chain", "calls", "puts"}
        ):
            return None
        return " ".join(filter(None, ["/options", ticker, expiry, side]))
    match = re.fullmatch(
        r"(?:compare|research|analy[sz]e(?: market trends for)?|"
        r"(?:do|run) (?:some |a )?market research (?:report )?(?:on|for)) (.+)",
        text,
        re.I,
    )
    if match:
        parts = re.split(
            r"\s*(?:,\s*(?:and )?| (?:vs\.?|versus|and|with) )\s*", match[1], flags=re.I
        )
        if 1 <= len(parts) <= 3 and all(_looks_like_symbol(p) for p in parts):
            return "/market " + " ".join(parts)
    match = re.fullmatch(
        lead
        + symbol
        + r" (?:stock|ETF|shares|stock price|share price|price)(?: today)?",
        text,
        re.I,
    )
    if not match:
        match = re.fullmatch(
            r"(?:(?:what is|what's|show me|check|research|analy[sz]e) )?(?:the )?(?:stock price|share price|stock|ETF|market research|stock analysis) (?:of |on |for )?"
            + symbol
            + r"(?: today)?",
            text,
            re.I,
        )
    if match and (
        _looks_like_symbol(match[1])
        or (
            match[1].isupper()
            and match[1]
            not in {
                "MY",
                "IN",
                "THE",
                "BUY",
                "SELL",
                "ORDER",
                "STOCK",
                "MARKET",
                "ETF",
                "PRICE",
                "NEWS",
                "PORTFOLIO",
            }
        )
    ):
        return "/market " + match[1]
    return None


def _number(value):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
    ):
        raise ValueError("missing numeric observation")
    return float(value)


def _stamp(value):
    return datetime.fromtimestamp(_number(value), timezone.utc)


def _asof(stamp, now):
    if (stamp - now).total_seconds() > 300:
        raise ValueError("future observation")
    warning = " • stale" if (now - stamp).total_seconds() > 36 * 3600 else ""
    return stamp.strftime("%Y-%m-%d %H:%M UTC") + warning


async def _get(client, url, params, headers=None):
    response = await client.get(url, params=params, headers=headers)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("invalid response")
    return payload


def _history(symbol, payload, now):
    result = payload["chart"]["result"][0]
    meta = result["meta"]
    if meta["symbol"].upper() != symbol:
        raise ValueError("unexpected symbol")
    currency = meta["currency"]
    if not re.fullmatch(r"[A-Za-z]{3,5}", currency):
        raise ValueError("unknown currency")
    indicators = result["indicators"]
    timestamps = result["timestamp"]
    closes = indicators["quote"][0]["close"]
    adjusted = (indicators.get("adjclose") or [{}])[0].get("adjclose")
    prices = adjusted if adjusted else closes
    rows = []
    for ts, close, price in zip(timestamps, closes, prices, strict=True):
        if close is None or price is None:
            continue
        if _number(price) <= 0 or _number(close) <= 0 or (rows and ts <= rows[-1][0]):
            raise ValueError("invalid price series")
        rows.append((_number(ts), close, price))
    if not rows:
        raise ValueError("no prices")
    series = [row[2] for row in rows]
    latest = series[-1]
    stamp = _stamp(rows[-1][0])

    def change(n):
        return f"{latest/series[-n-1]-1:+.2%}" if len(series) > n else "n/a"

    lines = [
        f"{symbol} • {currency} {rows[-1][1]:,.6g} • last daily bar {_asof(stamp, now)}",
        f"1 session {change(1)} | 21 sessions {change(21)} | 63 sessions {change(63)}",
    ]
    if meta.get("regularMarketTime") and meta.get("regularMarketPrice"):
        quote_time = _stamp(meta["regularMarketTime"])
        price = _number(meta["regularMarketPrice"])
        if quote_time > stamp and price > 0:
            lines.insert(
                0,
                f"{symbol} • {currency} {price:,.7g} • regular session {_asof(quote_time, now)}",
            )
    if len(series) >= 21:
        average = fmean(series[-20:])
        returns = [math.log(b / a) for a, b in zip(series[-21:-1], series[-20:])]
        lines.append(
            f"Vs 20-session average {latest/average-1:+.2%} • daily volatility (20 sessions) {stdev(returns):.2%}"
        )
    if len(series) >= 2:
        peak, worst = series[0], 0
        for price in series:
            peak = max(price, peak)
            worst = min(worst, price / peak - 1)
        lines.append(
            f"Max drawdown {worst:.2%} since {_stamp(rows[0][0]).date()} ({len(rows)} bars, {'adjusted' if adjusted else 'unadjusted'} closes)"
        )
    lines.append(f"https://finance.yahoo.com/quote/{symbol}/")
    return "\n".join(lines)


async def _headlines(client, symbol, now):
    """Use only dated Yahoo links, never send article text to model/tool planning."""
    try:
        response = await client.get(
            "https://feeds.finance.yahoo.com/rss/2.0/headline",
            params={"s": symbol, "region": "US", "lang": "en-US"},
        )
        response.raise_for_status()
        feed = ElementTree.fromstring(response.content, forbid_dtd=True)
        items = []
        names = [
            symbol,
            *(name for name, ticker in _ALIASES.items() if ticker == symbol),
        ]
        names.extend(
            {
                "GOOG": ["Alphabet", "Google"],
                "GOOGL": ["Alphabet", "Google"],
                "META": ["Meta Platforms"],
                "TSM": ["TSMC"],
            }.get(symbol, [])
        )
        for item in feed.findall("./channel/item")[:20]:
            link = (item.findtext("link") or "").split("?")[0]
            if not re.fullmatch(
                r"https://finance\.yahoo\.com/[a-zA-Z0-9_./%-]{1,240}", link
            ):
                continue
            try:
                stamp = parsedate_to_datetime(item.findtext("pubDate") or "")
                if not 0 <= (now - stamp).total_seconds() <= 7 * 86400:
                    continue
            except (ValueError, TypeError, OverflowError):
                continue
            title = " ".join((item.findtext("title") or "").split())[:140]
            if not any(
                re.search(r"\b" + re.escape(name) + r"\b", title, re.I)
                for name in names
            ):
                continue
            if title and not re.search(r"[<>\[\]`]|https?://", title, re.I):
                items.append(f"{stamp.date()} • {title}\n{link}")
            if len(items) == 2:
                break
        if items:
            return "Related headlines from Yahoo Finance\n" + "\n".join(items)
    except (httpx.HTTPError, ValueError, ElementTree.ParseError):
        pass
    return "No recent headlines available."


async def _snapshot(client, symbol, now):
    try:
        payload = await _get(
            client,
            f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}",
            {"range": "1y", "interval": "1d"},
        )
        return _history(symbol, payload, now)
    except (
        httpx.HTTPError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        ArithmeticError,
        OSError,
        AttributeError,
    ):
        return f"{symbol} • no usable price history. Check the exchange ticker or try again later."


def _payoff(parts):
    if len(parts) != 4 or not all(
        re.fullmatch(r"\d{1,8}(?:\.\d{1,6})?", v) for v in parts[1:]
    ):
        return HELP
    strike, premium, spot = map(Decimal, parts[1:])
    if strike <= 0 or premium <= 0:
        return HELP
    call = parts[0] == "call"
    intrinsic = max(Decimal(0), spot - strike if call else strike - spot)
    breakeven = strike + premium if call else strike - premium
    profit = intrinsic - premium
    return (
        f"Hypothetical long {parts[0]} at expiration • strike ${strike}, premium ${premium} per share\n"
        f"At ${spot}, intrinsic value ${intrinsic} per share. Net P/L {profit:+f} USD per share "
        f"({profit*100:+f} USD for 100 shares).\n"
        f"Break-even {'$'+str(breakeven) if breakeven >= 0 else 'unreachable at a nonnegative price'}. "
        f"Maximum loss ${premium*100} assuming a standard 100-share contract. Excludes fees and taxes."
    )


def _chain(symbol, payload, now, expiry, side, demo):
    if payload.get("s") != "ok":
        raise ValueError("chain unavailable")
    rows = []
    for i, underlying in enumerate(payload["underlying"]):
        if underlying != symbol:
            raise ValueError("unexpected underlying")

        def field(key):
            return payload[key][i]

        kind = field("side")
        exp = _stamp(field("expiration")).astimezone(_NY).date()
        if (
            kind not in ("call", "put")
            or (side and side != kind)
            or (expiry and expiry != exp)
        ):
            continue
        stamp = _stamp(field("updated"))
        strike = _number(field("strike"))
        if strike <= 0:
            continue

        def metric(key, fmt, minimum=0, maximum=math.inf):
            try:
                value = _number(field(key))
                return format(value, fmt) if minimum <= value <= maximum else "n/a"
            except (TypeError, IndexError, KeyError, ValueError):
                return "n/a"

        bid, ask = metric("bid", ".2f"), metric("ask", ".2f")
        spread = "n/a"
        breakeven = "n/a"
        if "n/a" not in (bid, ask) and 0 < float(bid) <= float(ask):
            spread = f"{float(ask)-float(bid):.2f}"
            level = strike + float(ask) if kind == "call" else strike - float(ask)
            if level >= 0:
                breakeven = f"${level:.2f}"
        expired = " (past expiry)" if exp < now.astimezone(_NY).date() else ""
        rows.append(
            f"{exp}{expired} {kind} ${strike:g} • bid/ask {bid}/{ask} • spread {spread} • break-even {breakeven}\n"
            f"IV {metric('iv', '.1%')} • Δ {metric('delta', '+.2f', -1, 1)} • volume {metric('volume', ',.0f')} • OI {metric('openInterest', ',.0f')} • {_asof(stamp, now)}"
        )
        if len(rows) >= 6:
            break
    if not rows:
        raise ValueError("no matching contracts")
    label = "HISTORICAL DEMO" if demo else "may be delayed"
    return "\n".join(
        [
            f"{symbol} options • {label} • USD per share",
            *rows,
            "Long break-even assumes paying the ask and holding to expiration, before fees. IV = implied volatility. OI = open interest. Wider spreads increase trading costs. Long options can lose the full premium.",
            "Market Data • https://www.marketdata.app/docs/api/options/chain/",
        ]
    )


async def _options(client, parts, owner, now):
    symbol = parts[0]
    if not re.fullmatch("[A-Z]{1,6}", symbol):
        return HELP
    side = parts.pop() if parts[-1] in ("call", "put") else None
    if len(parts) > 2:
        return HELP
    params = {"strikeLimit": 3}
    if side:
        params["side"] = side
    expiry = None
    if len(parts) == 2:
        try:
            expiry = date.fromisoformat(parts[1])
        except ValueError:
            return HELP
        params["expiration"] = expiry.isoformat()
    token = (
        os.getenv("MARKETDATA_TOKEN", "").strip()
        if owner and owner == os.getenv("MASTER_USER_ID")
        else ""
    )
    if not token and symbol != "AAPL":
        underlying = await _snapshot(client, symbol, now)
        return (
            f"{symbol} chains need an owner-configured Market Data token. Without it, only historical AAPL demo contracts are available.\n"
            f"Underlying only • Yahoo Finance, possibly delayed. Realized volatility differs from implied volatility.\n{underlying}\n"
            "For a hypothetical payoff, try /options call 100 3.50 110."
        )
    try:
        payload = await _get(
            client,
            f"https://api.marketdata.app/v1/options/chain/{symbol}/",
            params,
            {"Authorization": "Bearer " + token} if token else {},
        )
        return _chain(symbol, payload, now, expiry, side, not token)
    except (
        httpx.HTTPError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        ArithmeticError,
        OSError,
        AttributeError,
    ):
        return f"{symbol} • no usable option chain. Check expiry, data access and provider limits. No premiums estimated."


class MarketResearchTool:
    name, read_only = "market_research", True

    async def execute(self, params, context):
        query = str(params.get("query") or "").strip()
        command = market_command(query)
        if command is None:
            if not _looks_like_symbol(query):
                return ToolResult(HELP)
            command = "/market " + query
        mode, *parts = command.split()
        if not parts or len(command) > 160:
            return ToolResult(HELP)
        parts = [p.lower() for p in parts]
        if mode.lower() == "/options" and parts[0] in ("call", "put"):
            return ToolResult(_payoff(parts))
        now = datetime.now(timezone.utc)
        async with httpx.AsyncClient(
            timeout=7, headers={"User-Agent": "CurieAI/1.0 (market research)"}
        ) as client:
            if mode.lower() == "/options":
                parts[0] = _ALIASES.get(parts[0], parts[0].lstrip("$").upper())
                return ToolResult(
                    await _options(client, parts, context.internal_id, now)
                )
            symbols = list(
                dict.fromkeys(_ALIASES.get(p, p.lstrip("$").upper()) for p in parts)
            )
            if len(symbols) > 3 or not all(
                _SYMBOL.fullmatch(s) and re.search("[A-Z]", s) for s in symbols
            ):
                return ToolResult(HELP)
            requests = [_snapshot(client, s, now) for s in symbols]
            if len(symbols) == 1:
                requests.append(_headlines(client, symbols[0], now))
            reports = await asyncio.gather(*requests)
        return ToolResult(
            "\n\n".join(
                [
                    *reports,
                    "Yahoo Finance • may be delayed or intraday. Session dates can differ. Historical risk and returns are not forecasts.",
                ]
            ),
            source="Yahoo Finance",
        )
