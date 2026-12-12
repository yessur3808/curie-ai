"""Read-only owner portfolio summary, with explicit setup and data gaps."""

from agent.tooling.contracts import ToolResult


def money(value):
    return (
        f"${value:,.2f}"
        if isinstance(value, (float, int)) and not isinstance(value, bool)
        else "unavailable"
    )


class SchwabPortfolioTool:
    name, read_only = "schwab_portfolio", True

    async def execute(self, params, context):
        from connectors.schwab import portfolio, require_owner

        require_owner(context.internal_id)
        try:
            report = await portfolio(context.internal_id)
        except (RuntimeError, PermissionError) as exc:
            return ToolResult(str(exc), {"status": "unavailable"}, "Charles Schwab")
        lines = ["Here is your Schwab portfolio snapshot (USD)."]
        for account in report["accounts"]:
            lines.append(
                f"{account['label']}: value {money(account['liquidation_value'])}; cash {money(account['cash_balance'])}."
            )
            for position in account["positions"]:
                lines.append(
                    f"• {position['symbol']}: value {money(position['market_value'])}; day's P&L {money(position['day_profit_loss'])}."
                )
        if not report["accounts"]:
            lines.append("Schwab returned no accessible accounts.")
        lines.append(
            "Source: Charles Schwab, fetched just now. Broker valuations can lag market prices."
        )
        return ToolResult("\n".join(lines), report, "Charles Schwab")
