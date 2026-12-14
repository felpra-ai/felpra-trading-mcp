# FELPRA Trading Intelligence — how to use it

FELPRA is a remote MCP server (`https://api.felpra.ai/mcp`) for crypto, US stocks and Korean stocks (about 1,300 symbols plus 40+ macro instruments). The free plan needs no key and lists 21 tools. Signals are recalculated every 5–15 minutes.

Not investment advice. Trades, positions and P&L are paper trading (simulated, gross of fees).

## Where to start

- **Overview:** `get_daily_brief` — one call for the macro regime, the strongest signals, yesterday's paper P&L and open predictions.
- **What FELPRA is and how good it is:** `get_system_card`.
- **Catalog:** read `market://meta/discovery` to see what your plan can call, with a `data_freshness` probe.

## Go top-down

1. Market: `get_market_context` (KR, US, crypto) and `get_macro_context` (rates, dollar/FX, VIX, credit, liquidity, inflation, commodities, energy).
2. Sector / ETF / basket: `get_group_context`.
3. Single symbol: `get_symbol_context`, then `explain_decision` for why the signal reads that way.
4. News or event: `get_news_context` (e.g. FOMC, tariff, 반도체).
5. Filtered scores: `get_signals`.

Every response carries `_next_actions` (the next tools worth calling) and `_followup_questions_for_user` (Korean follow-up questions). Follow `_next_actions` instead of guessing.

## Before trusting a number

- Judge forecasts by `skill_score` and the baselines in `get_prediction_accuracy`, never by raw accuracy — regimes are sticky, so raw accuracy mostly measures persistence.
- Signal items carry a `reliability` block; `get_signal_calibration` and `get_structure_calibration` show measured hit rates against baselines.
- `get_ledger_integrity` lets anyone recompute the SHA-256 hash chain over the prediction ledger.
- Paper-trading results (`get_trade_history`, `get_strategy_leaderboard`) come from a deliberately diverse experimental book. Do not present them as a strategy's expected win rate.

## Rules

- Never turn FELPRA output into a buy/sell instruction for the user.
- Don't invent prices; report the regimes, scores and % changes FELPRA returns.
- If data is missing or stale, say so.
