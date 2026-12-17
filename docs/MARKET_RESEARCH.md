# Market research

Curie can check public prices, compare risk and evaluate a hypothetical long option. These tools do not place trades or retrieve your holdings. Use [Schwab portfolio](SCHWAB_PORTFOLIO.md) separately for private balances and positions.

| Ask Curie | What you get |
| --- | --- |
| `Research NVDA stock` or `/market NVDA` | A price snapshot, trend, risk and up to two related headlines from the last week |
| `Compare SPY and QQQ` or `/market SPY QQQ VTI` | Up to three reports in the order requested |
| `/market 0700.HK BTC-USD` | Exchange-qualified stocks and other supported Yahoo Finance symbols in their quoted currencies |
| `/options AAPL` | Up to three nearby strikes for calls and puts, subject to data access |
| `/options NVDA 2027-01-15 put` | Filter the chain by expiration and side. Omit either filter as needed |
| `/options call 100 3.50 110` | Long call with a $100 strike and $3.50 premium at a hypothetical $110 expiry price |
| `/options put 100 2 90` | Long put with a $100 strike and $2 premium at a hypothetical $90 expiry price |

Use explicit commands for unusual symbols or ambiguous names. Send a command without arguments for help.

## Reading the results

Yahoo Finance supplies daily history and headlines. The regular-session quote can be newer than the last daily bar. The 1, 21 and 63 session changes use the last available daily bar and adjusted closes when present. The trend compares that close to the last 20 closes. Daily volatility is the sample standard deviation of 20 log returns. Drawdown is the largest peak-to-trough decline in the available year of data. Different exchanges observe different trading days. No currency conversion is applied. Prices may be delayed, and the latest bar may still be forming. Observations older than 36 hours are flagged even on weekends.

Option chain rows show bid, ask, spread, long break-even at the ask, implied volatility, delta, volume and open interest when available. A hypothetical payoff uses the supplied premium per share and a 100-share multiplier. Check the actual contract deliverable, especially for adjusted contracts. Results exclude commissions and taxes and do not estimate early exercise or pre-expiry value.

## Data access

The price reports and local payoff calculator need no credentials. [Market Data](https://www.marketdata.app/docs/api/authentication/) provides historical AAPL demo contracts without a token. Other chains require an appropriate provider plan. Set `MARKETDATA_TOKEN` in the private runtime environment of the chat worker with `MASTER_USER_ID` set to the owner's internal ID, then restart that worker. Never put a token in chat or version control. Only the owner uses the key. [Chain requests](https://www.marketdata.app/docs/api/options/chain/) can consume account credits. No background polling occurs.

With no token, other tickers show underlying history instead. Unavailable data is labeled and no missing option quotes are invented. The public feeds can change or rate-limit requests. Only ticker symbols and filter values are needed by the data providers. The payoff calculator runs locally.
