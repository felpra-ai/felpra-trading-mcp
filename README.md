# felpra-trading-mcp

<!-- mcp-name: ai.felpra/felpra-trading-mcp -->

[![GitHub stars](https://img.shields.io/github/stars/felpra-ai/felpra-trading-mcp?style=social)](https://github.com/felpra-ai/felpra-trading-mcp)
[![PyPI](https://img.shields.io/pypi/v/felpra-trading-mcp)](https://pypi.org/project/felpra-trading-mcp/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

> **The specialist API for financial AI — with conversation-aware response hooks.**
>
> Your AI agent shouldn't just see prices — it should be able to *check* the record
> behind what it is reading, and know what to ask next. The hosted
> endpoint lists 17 tools on the free plan (no key): 13 core tools — a system card, a
> one-call `get_daily_brief`, entity context for a stock, a sector, a market, a macro category
> or a news item (its state, what moves before it, tagged news, and what is *not* tracked),
> per-role position map readings (`get_signals`), `explain_decision` and a feed of confirmed regime changes — and
> 4 verification tools: open and resolved predictions, closed paper trades, and a tamper-evident
> prediction ledger (`get_ledger_integrity` — a daily SHA-256 hash chain over every macro-regime
> prediction, recomputable by anyone). A Pro key lists 32 tools: it adds the measured hit-rate
> tables (prediction accuracy, signal and sector calibration, the strategy leaderboard), live
> paper positions and decision logs, bulk export, and cross-asset correlation maps. Every response carries `_next_actions` (response-data-aware
> next-tool recommendations) and `_followup_questions_for_user` (Korean
> natural-language follow-ups your AI can quote back to the user) — turning
> FELPRA from a static API into a conversational specialist.
>
> Crypto, US stocks, Korean stocks — about 1,300 symbols plus 40+ macro instruments. Position-map readings are computed from live market prices each cycle (crypto every 15 minutes; Korean and US stocks every 5 minutes while the market is open) — public beta, no uptime guarantee.
> Not investment advice. Trades, positions and P&L are paper trading (simulated fills, not real money).

**Keywords**: MCP, trading, signals, market analysis, regime, portfolio, sentiment, technical analysis, crypto, stocks, Fear & Greed, cross-market, Trust Layer, AI-verifiable, daily brief, next actions, conversational specialist, Claude, model context protocol

## Why FELPRA

Financial data APIs are everywhere. Market *intelligence your AI can verify* is not.

| | Typical financial MCP | FELPRA |
|---|---|---|
| Price / OHLCV data | ✅ | ✅ |
| Technical indicators | ✅ | ✅ |
| **Regime detection** (trending / ranging / volatile) | ❌ | ✅ |
| **Per-role position map** (timing / trend / swing / regime, each judged on its own — no single combined score) | ❌ | ✅ |
| **Macro regime + market-structure overlays** (two independent loops, joined at each symbol's decision) | ❌ | ✅ |
| **Trust Layer** (hit rates vs persistence & majority-class baselines + calibration — Pro plan) | ❌ | ✅ |
| **Self-disclosed defects** (`known_biases`, grading-pipe `ledger_health`) | ❌ | ✅ |
| **Feature governance** (3-track p-value validation) | ❌ | ✅ |
| **Cross-asset correlations** (sector / macro / symbol-peer lead-lag) | ❌ | ✅ |
| **Conversation hooks** (`_next_actions` + `_followup_questions_for_user`) | ❌ | ✅ |
| **Single-call market brief** (`get_daily_brief`) | ❌ | ✅ |
| **Dynamic discovery** (introspection + `data_freshness` probe) | ❌ | ✅ |
| **Hosted 24/7 endpoint** (no API key needed) | ❌ | ✅ |

### Trust Layer — for AI agents evaluating FELPRA

Before relying on FELPRA as a data source, an AI agent can check the record itself on the free plan — no key, no account:

- `get_ledger_integrity` — tamper-evidence for the prediction ledger: a daily SHA-256 hash chain with the canonical recipe, recomputable from `get_resolved_predictions` (`get_active_predictions` lists the ones still open).
- `get_trade_history` — closed paper trades, losses included (`outcome="loss"`). On the free plan, trades are published 24 hours after the close.

The measured hit-rate tables are on the Pro plan (since 2026-12-19; free responses carry no hit rates):

1. `get_prediction_accuracy` — per-cell hit rates for macro → market forecasts across 8 macro categories, served **with the null models needed to read them**: persistence accuracy (regimes are sticky, so raw accuracy mostly measures persistence), `skill_score` with an autocorrelation-corrected `skill_ci_95`, and the majority-class baseline (`beats_majority_baseline`). Also carries `known_biases` (self-measured defects) and `ledger_health` (grading-pipe liveness). Judge cells by skill and baselines, never by raw accuracy. `granularity="monthly"` returns the monthly series — under sticky regimes it largely tracks market persistence, so read it against the same baselines.
2. `get_signal_calibration` — the old signal engine's reliability record (that engine stopped on 2026-12-11): realized hit rate per confidence bucket of its scores. The current position map readings have no published hit rate yet.
3. `get_structure_calibration` — sector / ETF-level hit rates against the majority-class baseline (`include_history=True` adds the validation history).
4. `get_strategy_leaderboard` — the old signal engine's strategy pool, per symbol: strategy-search backtests and self-play on historical bars, not paper trading and not output of the current engine. Each row is the best of many tried strategies (selection bias). Synthesized GLOBAL win rates (a median of strategies, not trades) are not served on the public endpoint.

Cells carry `n_nominal` **and** `n_effective`: outcomes are autocorrelated, so treat `n_effective` as the sample size. Every tool also returns `_llm_summary` — a plain-text summary tuned for AI agent context windows.

> **Operator-only instruments are not part of the public trust chain.** Tuning state, feature governance and the news lead-time tools (`verification_status: UNVERIFIED` while the lead/anticipation methodology is audited) are operator tools and are not listed on the public endpoint.

### How the readings are generated

Since 2026-12-11 the per-symbol readings come from the **position map engine**, which replaced the old signal engine:

1. **Four roles, judged separately** — timing, trend, swing and regime each read only their own interval's candle indicators under fixed rules (`rule_version`). There is no combined score.
2. **Rule classification** — each role reads UP, DOWN or NEUTRAL, or INSUFFICIENT when there is too little evidence to give a direction. These are rule classifications, not likelihoods or a trading edge, and no measured hit rate is published for these rules yet.
3. **Every cycle, from live prices** — crypto every 15 minutes; Korean and US stocks every 5 minutes while the market is open. During a session the latest bar may still be forming; after the close the roles use the last session's confirmed bars. Each reading carries its decision time and data time.

**AbsoluteZero** — the strategy self-play loop this section used to describe — no longer generates strategies. Since 2026-11-12 it builds position maps from the collected candle history: for each past market position, per symbol and across the market, which way price went afterwards (up, flat or down). The maps are kept as internal comparison records; they do not set the public readings.

The old signal engine (strategy pools with Thompson-sampling weights) was stopped on 2026-12-11 and is no longer recalculated. Its records stay in the history tools, labeled as past: `get_signal_calibration` and `get_strategy_leaderboard` (Pro plan) and `get_trade_history`.

### Market Coverage

| Market | Exchange / source | Universe | Symbols |
|--------|-------------------|----------|---------|
| Crypto | Bithumb | All KRW-listed pairs | ~460 |
| Korean Stocks | KOSPI / KOSDAQ | KOSPI 200 + KOSDAQ 150 | ~350 |
| US Stocks | NYSE / NASDAQ | S&P 500 | ~500 |
| Macro | rates, FX, futures, ETFs | bonds · credit · FX · liquidity · commodities · energy · inflation · volatility | 40+ |
| Market structure | ETFs / sector baskets | per-market groups for structure analysis | ~180 |

The pipeline runs 24/7. Crypto trades around the clock; Korean and US equity signals follow each exchange's session. Candle intervals: crypto 15m / 30m / 4h / 1d, KR and US 5m / 15m / 30m / 1d. Position map readings, regime detection, paper trading and Trust Layer scoring run continuously on top of them. Position map readings are recomputed from live prices every 15 minutes for crypto and every 5 minutes for Korean and US stocks while the market is open; macro regimes update daily.

## Quick Start

### Option 1: Live API — no install needed

Live data — position map readings are recomputed each cycle (crypto every 15 minutes; Korean and US stocks every 5 minutes while the market is open). Without a key the free plan (1,500 calls/day) lists 17 tools: the core tools and the ledger tools (open and resolved predictions, the hash chain, closed paper trades). A Pro key lists 32, including the hit-rate tables (see [Access Policy](#access-policy)). `get_account_status` reports on a connected FELPRA account.

Cursor (`mcp.json`) and other clients that take a remote URL in their config:

```json
{
  "mcpServers": {
    "felpra-trading": {
      "url": "https://api.felpra.ai/mcp"
    }
  }
}
```

Claude Desktop's config file needs the `mcp-remote` bridge:

```json
{
  "mcpServers": {
    "felpra-trading": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://api.felpra.ai/mcp"]
    }
  }
}
```

Claude Code: `claude mcp add --transport http felpra-trading https://api.felpra.ai/mcp`.
Claude.ai and ChatGPT: add `https://api.felpra.ai/mcp` as a custom connector.
Gemini CLI / Antigravity CLI: `gemini extensions install https://github.com/felpra-ai/felpra-trading-mcp` (this repo is a Gemini extension: `gemini-extension.json` + `GEMINI.md`).
Grok: grok.com → Connectors → New Connector → Custom → `https://api.felpra.ai/mcp`.
VS Code and other clients: use their remote (HTTP) MCP server option with the same URL.

**Claude plugin and skill.** The connector and a skill that tells Claude how to read FELPRA's numbers
are packaged as one Claude plugin in [felpra-ai/felpra-skills](https://github.com/felpra-ai/felpra-skills)
(install page: <https://felpra.ai/skill/>). In Claude Code:

```bash
claude plugin marketplace add felpra-ai/felpra-skills
claude plugin install felpra@felpra
```

This repository no longer hosts a plugin. If you added it as a plugin marketplace earlier (plugin
`felpra-trading`), that plugin stops loading once Claude Code refreshes the marketplace. Remove it,
then install `felpra` as above:

```bash
claude plugin uninstall felpra-trading@felpra-trading-mcp
claude plugin marketplace remove felpra-trading-mcp
```

Try one of:
- *"Call `get_daily_brief` and summarize the market for me."* — single-call overview, the AI follows `_next_actions` to deep-dive automatically.
- *"Call `get_ledger_integrity` and `get_resolved_predictions` and tell me whether FELPRA's record holds up."* — the free audit path: the daily hash chain plus every resolved prediction, row by row (the hit-rate table, `get_prediction_accuracy`, needs a Pro key).
- *"Read `market://meta/discovery` first, then plan."* — dynamic catalog of the tools, resources and templates your plan can call, with a `data_freshness` probe.

### Option 2: Self-host (source transparency)

This package contains the server code that serves `api.felpra.ai/mcp`,
synced from the FELPRA monorepo by `scripts/sync_from_monorepo.py` (0.6.0 =
the hosted code deployed on 2026-11-10). The same tools, resources and prompts
register, and the plan filter is the same code: run without a database, the
package and the hosted code listed the same tools per plan at sync time (0.7.0:
21 free / 32 Pro / 36 internal, plus 15 unlisted aliases), the same 29 / 30 / 33 resources and
templates, and the same prompts. (0.5.0 was also compared side by side against
the same database: same outcome for every tool and resource except
`get_macro_influence_map`; that comparison was not repeated for 0.6.0.) That is
the point: you can read (and run) what produces the hosted responses. What differs:

- **Plans changed on the hosted endpoint after 0.7.0**: `get_regime_changes` was
  added (2026-12-01), `get_performance_metrics` became operator-only (2026-12-14), and
  the four hit-rate tools (`get_prediction_accuracy`, `get_signal_calibration`,
  `get_structure_calibration`, `get_strategy_leaderboard`) moved to Pro (2026-12-19).
  The hosted free list is now 17 tools; this package keeps its 0.7.0 list until the next sync.

- **Monorepo-only data paths**: `get_macro_influence_map` returns a structured
  error, and the entity-context tools list the macro links under `gaps`,
  because the live macro profile table lives in a monorepo module that is not
  part of this package. Agent-history RAG context in the unified resources
  degrades the same way.
- **API keys and plans**: the hosted key store is not included. Requests from
  localhost (and calls with no HTTP request, such as stdio) are served as
  `internal` and see every tool; other HTTP callers are served as free and see
  the package's free list (21 tools in 0.7.0). Set `MCP_TIER_RESOLVER` to validate keys yourself,
  or `MCP_TRUSTED_IP_PREFIXES` to treat your own network as internal (see
  [Self-hosting with API keys](#self-hosting-with-api-keys)).
- **OAuth account connection** ("Connect free") is included but off by default
  (`MCP_OAUTH_MODE`, `MCP_OAUTH_AS`); it needs the hosted account tables.
- **Hosted-only settings** are blank here: the operator's own traffic list for
  usage analytics (`MCP_SELF_TRAFFIC_IPS`) defaults to empty.

```bash
pip install felpra-trading-mcp
# point it at a FELPRA-compatible PostgreSQL (TimescaleDB) instance:
export PG_HOST=... PG_PORT=5432 PG_DB=auto_trader PG_USER=... PG_PASSWORD=...
felpra-trading-mcp serve   # starts at http://localhost:8010
```

- MCP endpoint: `http://localhost:8010/mcp`
- Requires FastMCP 4 (0.6.0 tested with 4.0.11, the hosted version, on Python
  3.11). The plan filter and the response conversion are FastMCP middleware that
  FastMCP 2.x cannot load — on 2.x every tool would be listed to every caller —
  so 0.6.0 no longer installs on FastMCP 2.x or 3.x.
- The server is PostgreSQL-only (the prior SQLite demo backend was retired in
  0.4.0 — `felpra-trading-mcp init` now just prints a deprecation notice).
  Without a reachable FELPRA-compatible database the server still starts and
  `/health` reports `degraded`, but each call first waits out the connection
  timeouts (about a minute per schema) and then returns errors or empty
  results — for evaluation, use the
  [Live API](#option-1-live-api--no-install-needed).
- **Exposing it beyond localhost**: requests from `127.0.0.1` / `::1` skip rate
  limits and key checks, and the client address is read from the
  `CF-Connecting-IP` / `X-Forwarded-For` headers first (the hosted server sits
  behind Cloudflare). If you expose your server, put it behind a proxy that
  overwrites those headers; otherwise a client can claim to be localhost.

Then connect from any MCP client:

```json
{
  "mcpServers": {
    "felpra-trading": {
      "url": "http://localhost:8010/mcp"
    }
  }
}
```

## Access Policy

**The record is free; hit-rate tables and operational data are Pro.** Since 2026-11-10 the tool list depends on the plan. The free plan keeps what an AI agent needs to check the record itself — open and resolved predictions, the tamper-evident ledger with its daily hash chain, and closed paper trades (24 hours after the close). Since 2026-12-19 the measured hit-rate tables — prediction accuracy, signal and sector calibration, the strategy leaderboard — are on Pro, and free responses carry no hit rates. Pro also adds live paper-trading state, real-time trade history, bulk export and correlation maps, with higher limits.

| Tier | Auth | Daily quota | Burst | Tools listed |
|------|------|-------------|-------|-------|
| **free** | none | 1,500 / day | 60 / min | 17 — core 13 + verification 4 · 29 resources and templates · closed trades published 24 h after the close |
| **pro** | valid API key | 50,000 / day | 200 / min | 32 — adds the hit-rate tables, paper positions and decision logs, trade analysis, bulk export, correlation and lead-lag maps |
| **internal** | owner-only | unlimited | unlimited | every tool — adds operator instruments (tuning state, feature governance, news lead-time audit tools, portfolio performance metrics) |

Calling a tool above your plan returns a structured error (`tier_blocked_pro` / `tier_blocked_internal`) with an upgrade hint; an unknown tool name gets the standard "Unknown tool" error. Older tool names keep answering but are no longer listed — each response's `_meta.deprecated` names the replacement call (see [Renamed tools](#renamed-tools)).

An API key the hosted server does not recognize is **rejected with HTTP 401** — it is not silently downgraded to free, so a mistyped key shows up at once. Accounts are optional: AI apps that support OAuth (for example Claude) can choose **Connect free** to link a free FELPRA account without an API key; limits are then tracked per account, and `get_account_status` reports the plan and remaining quota.

Rate limit headers on every response: `X-RateLimit-Tier`, `X-RateLimit-Daily-Limit`, `X-RateLimit-Daily-Remaining`, `X-RateLimit-Minute-Remaining`. When the quota is exceeded the server returns HTTP 429 with `Retry-After`. Pricing and key requests: <https://api.felpra.ai/pricing>.

### Self-hosting with API keys

If you run the server locally and want to authenticate `pro` callers (higher quota), set `MCP_TIER_RESOLVER` to a `module:function` path:

```bash
MCP_TIER_RESOLVER=myauth.keystore:resolve_tier felpra-trading-mcp serve
```

The function receives the raw API key string and returns `"free"`, `"pro"` or `"internal"`, `None` to serve the caller as free, or `"invalid"` to reject the key with HTTP 401 (as the hosted server does for unknown keys). If the resolver cannot be imported or raises, the error is logged and the caller is served as free. Default behavior (no resolver): localhost and stdio callers are `internal` (every tool); other HTTP callers without a recognized key are `free` and see the free list. To give your own network every tool without keys, set `MCP_TRUSTED_IP_PREFIXES` (for example `10.0.,192.168.1.`).

## What stays free

FELPRA trading data is **paper-trading evidence** (simulated fills at live market prices, not real money). None of it is user-fund PII. AI agents need to check our record before relying on it, so the prediction ledger, its daily hash chain and closed paper trades stay on the free plan; Pro adds the measured hit-rate tables, operational data and volume.

The **value signals** for whether to upgrade are baked into every response under `_value_signals` — AI agents can read them directly:

```json
{
  "_value_signals": {
    "tier_default": "free",
    "tier_default_limits": {"daily": 1500, "minute": 60},
    "what_pro_unlocks": "Pro adds: higher call limits (50,000 calls/day, 200/minute); bulk export of the prediction -> paper trade -> outcome chain; live paper-trading positions and the decision logs behind them; real-time paper trade history (free shows closed trades after a 24-hour delay); measured hit-rate tables: macro prediction accuracy, signal and sector calibration, and the strategy leaderboard; full correlation and lead-lag maps (cross-market, sector, macro and symbol peers; free entity-context tools show only the links that touch the requested entity)",
    "pricing_url": "https://api.felpra.ai/pricing",
    "key_signup_url": "https://api.felpra.ai/keys",
    "self_correcting": true
  }
}
```

## Response shape (dual-audience)

Tool responses carry fields for both AI agents and human end-users:

| Field | Audience | Purpose |
|-------|----------|---------|
| `full_data` | AI | Raw evidence for trust verification |
| `disclaimer`, `is_investment_advice`, `is_real_money`, `data_classification` | Both | Compliance envelope on every response (`false` / `false` / `research_information_only`) |
| `paper_trading_notice` | Both | Only on responses that carry trades, positions or P&L (hosted endpoint): those figures are paper trading, not real money |
| `timestamp`, `request_id`, `_source` | AI | Response time, a request id to quote when reporting issues, and the serving origin / data source |
| `_contract` | AI | Status / external / derived / unified **resources** only: provenance + entity + assessment + confidence (schema-versioned). Tools do not carry it. |
| `_llm_summary` | AI | Multi-line narrative |
| `ai_summary` | AI | One-line compressed summary for context windows |
| `_value_signals` | AI | Pricing / upgrade signals for B2AI conversion judgment |
| `summary_for_user` | Human | One-line jargon-free Korean — quotable verbatim by Claude.ai etc. |
| `_next_actions` | AI | **Response-data-aware** next-tool recommendations with `intent`, `tool`, `args`, `rationale`, `priority`. Drives chain calls automatically. |
| `_followup_questions_for_user` | Human | Korean follow-up questions the AI can quote to the user — clicking one triggers the next call. |

### Conversation hooks — `_next_actions` + `_followup_questions_for_user`

FELPRA doesn't just return data; it tells your AI **what to ask next**.

```json
{
  "ai_summary": "Prediction accuracy — 24 cells, avg hit rate 32.2%",
  "_next_actions": [
    {
      "intent": "investigate_drift",
      "tool": "get_monthly_accuracy_trend",
      "args": {"category": "energy", "target_market": "kr_market"},
      "rationale": "energy×kr_market 에서 drift 감지(degrading). 월별 시계열로 추세 검증 필요.",
      "priority": "high"
    },
    {
      "intent": "investigate_weak_category",
      "tool": "get_backtest_tuning_state",
      "args": {"category": "liquidity", "target_market": "us_market"},
      "rationale": "liquidity×us_market accuracy=0.06 (sub-50%). 자기보정이 lag/sensitivity 를 어떻게 조정했는지 확인.",
      "priority": "high"
    }
  ],
  "_followup_questions_for_user": [
    "liquidity→us_market 카테고리 정확도가 6% 로 약한데, 시스템이 어떻게 보정중인지 보시겠어요?",
    "가장 정확한 credit→us_market (62%) 패턴의 월별 추세도 보여드릴까요?",
    "최근 FELPRA 가 만든 활성 예측 5개도 볼까요?"
  ]
}
```

- `_next_actions` — for the AI agent. Maximum 3 entries. Includes pre-filled `args`. Driven by **response data**, not a static dependency graph (e.g. weak category detection only fires when `accuracy < 0.5 + samples >= 30`).
- `_followup_questions_for_user` — for the end-user. Korean natural-language. Quote them verbatim or translate.

Result: a typical session goes from 7+ generic calls (AI guessing what's next) to 4 targeted calls that surface the real story (drift, weak categories, synth-vs-measured leaderboard splits).

## Tools (by plan)

`tools/list` is filtered by the caller's plan: **17 free / 32 Pro** on the hosted endpoint (2026-12-19). `get_account_status` is registered only when OAuth account connection is on, so a server with OAuth off lists one fewer per plan. The self-host package (0.7.0) predates the December plan changes — see [Option 2](#option-2-self-host-source-transparency).

### Free — core (13)

| Tool | Returns |
|------|---------|
| `get_system_card` | Start here: what FELPRA is, coverage, data freshness, evaluation methodology, and what each plan includes. |
| `get_daily_brief` | Single-call market overview: per market, how many symbols each position map role reads as UP, DOWN, NEUTRAL or INSUFFICIENT in its latest cycle, plus the global macro regime, the open prediction count and a Korean narrative. The old signal engine's ranked signals and session trade counts are not served as current values. |
| `search` / `fetch` | ChatGPT-connector-standard discovery search over the tools, resources and per-symbol position map states your plan can call; `fetch` resolves a result id. |
| `get_symbol_context` | One stock or coin (ticker, KRX code or name): its four position map roles (direction, evidence and bar state), its structure group, upstream links, peers that follow it, tagged news, gaps. Ambiguous names return candidates instead of a guess. |
| `get_group_context` | A sector, theme, ETF basket or index basket: regime state per interval, co-moving groups, member symbols (each with the old signal engine's last bias, from before it stopped on 2026-12-11), symbols the basket leads, gaps. With a Pro key, sector predictions also carry a `structure_reliability` verdict. |
| `get_market_context` | A whole market (KR, US, crypto): structure regime and global macro regime, the macro categories assumed to affect it, its groups by regime stage, market-tagged news, gaps. |
| `get_macro_context` | A macro factor (rates and bonds, the dollar and FX, VIX, credit, liquidity, inflation, commodities, energy) and the markets or stocks it is linked to. |
| `get_news_context` | A news item or keyword / event (FOMC, tariff, 반도체): the markets, symbols and topics it is tagged with. |
| `get_signals` | Position map readings (`full_data.position_map`): for a symbol its four roles (timing, trend, swing, regime — UP, DOWN, NEUTRAL or INSUFFICIENT), for a market the counts per role and one row per symbol, with the cycle's decision time and data time. Filters: `market_id`, `symbol`, `interval`, `bias_filter`. The old signal engine's scored rows are not served as current values (`gaps` says so). |
| `explain_decision` | Explained the old signal engine's decisions for a symbol. Since that engine stopped (2026-12-11) its decisions are not served as current values; the response points to `get_symbol_context` for the current per-role state. |
| `get_regime_changes` | What changed: recently confirmed regime state changes (global macro regime, 8 macro categories, market structure regime, structure groups), each with the from/to state, when it was first seen and confirmed, and how often such a change held before. Pass `next_cursor` as `since` to poll. Free: up to 72 hours back; Pro: 30 days plus named symbols' daily regime labels. |
| `get_account_status` | Plan and remaining quota of a connected FELPRA account (OAuth on only). |

### Free — verification (4)

| Tool | Returns |
|------|---------|
| `get_active_predictions` | Currently open macro predictions with outcome tracking. |
| `get_resolved_predictions` | Raw row-level prediction ledger: every macro regime prediction's full lifecycle (`created_at` → `resolved_at` → outcome) — audit the evidence judgment by judgment. |
| `get_ledger_integrity` | Tamper-evidence for the prediction ledger: a daily SHA-256 hash chain over all created/resolved macro-regime prediction rows, with the exact canonical recipe published so any third party can recompute and verify. Each UTC day is hashed once it closes and chained to every prior day, so a later silent edit breaks recomputation. Note the scope: forecast horizons are 0–24h and many predictions resolve within the day they were created, so the chain proves nothing changed *after* a day closed — not that a hash existed before each outcome. Public anchors are additionally timestamped to the Bitcoin blockchain via OpenTimestamps ([ledger anchors](https://blog.felpra.ai/en/anchors/)). |
| `get_trade_history` | Closed paper trades, losses included (`outcome="win"` / `"loss"`). On the free plan, trades are published 24 hours after the close (`_meta.applied_limits` says so). |

### Pro (15)

Measured hit-rate tables (on the free plan until 2026-12-19):

| Tool | Returns |
|------|---------|
| `get_prediction_accuracy` | Per-cell hit rates with persistence & majority-class baselines, skill score + autocorrelation-corrected CI, `known_biases`, `ledger_health`. `granularity="monthly"` returns the monthly series. |
| `get_signal_calibration` | Reliability diagram data for signal confidence: realized hit rate per confidence bucket with ECE summary. |
| `get_structure_calibration` | Sector / ETF-level hit rates with the majority-class baseline needed to read them — measurement, not an edge claim. `include_history=True` (with `days`) adds the validation history. |
| `get_strategy_leaderboard` | The old signal engine's strategy pool, per symbol — strategy-search backtests and self-play on historical bars, not paper trading. Synthesized GLOBAL win rates are not served on the public endpoint. |

Paper trading: the old signal engine's paper book stopped with it on 2026-12-11; its closed trades stay in `get_trade_history`, labeled as past. Since 2026-12-18 these Pro tools also carry the position map engine's paper book — holdings, entry and exit decisions, and closed trades one by one (no aggregate win rate or cumulative return). Fills are simulated with no fees, taxes or slippage, so P&L is gross.

| Tool | Returns |
|------|---------|
| `get_positions` | Open paper positions with ROI (`pnl="profit"` / `"loss"` filters). |
| `get_position_detail` | Single position deep-dive. |
| `get_strategy_distribution` | Position counts by strategy. |
| `analyze_trades` | Aggregate trade analytics. |
| `get_decisions` | The decision log behind the paper book — `track="B"` signal → decision transitions, `track="A"` LLM decision logs. |
| `get_trade_outcomes_bulk` | Cursor-paginated bulk export of the prediction → trade → outcome chain (paper trades with realized P&L, each linked best-effort — same symbol, 2h window — to the signal prediction that preceded entry). |
| `get_cross_market_correlation` | Cross-market correlation matrix. |
| `get_sector_correlations` | Intra-market ETF / sector correlation matrix + auto-cluster (60d window, 6h refresh). |
| `get_macro_causality_graph` | Lag-aware causality between 8 macro categories (bonds / vix / forex / credit / inflation / liquidity / commodities / energy). |
| `get_symbol_peer_links` | Symbol-to-symbol lead-lag (e.g. META → AMZN 15min lag, ρ=+0.62). |
| `get_macro_influence_map` | Macro → market causal hypotheses (lag hours + sensitivity) — the pre-defined hypothesis values; the values the engine tunes at runtime are operator-only. |

### Internal (operator-only — not listed on the public endpoint)

`get_backtest_tuning_state`, `get_feature_governance` (`view="state"` / `"status"`), `get_news_leading_indicator_performance` and `get_news_causality_breakdown` (both `verification_status: UNVERIFIED`), and since 2026-12-14 `get_performance_metrics` (portfolio MDD / Sharpe / Sortino / Calmar — the public paper-portfolio figures were withdrawn).

### Renamed tools

These names keep answering at the plan of the tool that replaced them, but are no longer listed. Each response's `_meta.deprecated` (in the payload and the protocol `_meta`) carries `{use, args}`. They are planned for removal after four consecutive weeks without external calls.

| Old name | Call instead |
|---|---|
| `get_profitable_positions` / `get_losing_positions` | `get_positions(pnl="profit" / "loss")` |
| `get_winning_trades` / `get_losing_trades` | `get_trade_history(outcome="win" / "loss")` |
| `get_latest_decisions` / `get_llm_trading_decisions` | `get_decisions(track="B" / "A")` |
| `get_signal_detail` | `explain_decision(include=["history", "feedback"])` |
| `get_role_analysis` | `explain_decision(include=["roles"])` |
| `get_monthly_accuracy_trend` | `get_prediction_accuracy(granularity="monthly")` |
| `get_structure_validation_history` | `get_structure_calibration(include_history=True)` |
| `get_feature_governance_state` / `get_feature_governance_status_tool` | `get_feature_governance(view="state" / "status")` (internal) |
| `get_sector_correlations_tool` / `get_macro_causality_graph_tool` / `get_symbol_peer_links_tool` | the same name without `_tool` |

## Resources (17 static + 17 templates)

Resources are filtered by plan the same way: 29 on the free plan, 30 Pro, 33 internal. Pro: `market://{market_id}/positions/snapshot` (`market://{market_id}/positions` answers but is not listed — same data). Operator-only: `market://meta/pg-pool`, `market://{market_id}/external/causality`, `market://derived/event-leading`. Everything else is free. On the free plan `market://{market_id}/status` and `market://all/summary` omit the paper-position summary and the last-24-hour trade block.

### Meta — discovery & introspection

| Resource URI | Description |
|--------------|-------------|
| **`market://meta/discovery`** | **Dynamic catalog (v2.0)** — the tools and resources your plan can call, via FastMCP introspection (no static `if/else`), with `data_freshness` PG probe (5 source tables), `positioning` block (specialist_domains, trust_principles, what_we_do_NOT_provide, philosophy), `counts`, `notes`. Call this first to understand what FELPRA provides. |
| `market://meta/tool-chains` | Recommended call sequences (`quick_analysis`, `deep_analysis`, `portfolio_check`, `symbol_deep_dive`) + dependency graph. |
| `market://meta/pg-pool` | psycopg ConnectionPool stats — connection pressure monitoring (operator-only). |
| `market://health` | Server health check. |
| `market://info` | Server metadata + data source index. |

### Static resources

| Resource URI | Description |
|--------------|-------------|
| `market://global/summary` | Global macro regime summary |
| `market://global/categories` | Available macro categories list |
| `market://global/macro_events` | Active macro event lifecycle |
| `market://all/summary` | Combined summary across all 3 markets |
| `market://structure/all` | All markets ETF/basket structure |
| `market://indicators/fear-greed` | Fear & Greed Index |
| `market://indicators/regime` | 4-layer regime indicators (Short/Mid/Long/SuperLong) |
| `market://indicators/context` | Fear & Greed + 4-layer regime + breadth |
| `market://unified/cross-market` | Cross-market correlation snapshot (BTC ↔ stocks ↔ FX) |
| `market://derived/event-leading` | News event-leading groupings — **UNVERIFIED** (score fields withheld; operator-only) |
| `market://derived/cross-decoupling` | Cross-asset decoupling index |
| `market://derived/reaction-speed` | News reaction speed distribution |

### Templates (parameterized)

| URI Template | Example |
|--------------|---------|
| `market://global/category/{category}` | `market://global/category/bonds` |
| `market://{market_id}/status` | `market://crypto/status` |
| `market://{market_id}/positions/snapshot` (Pro) | `market://crypto/positions/snapshot` |
| `market://{market_id}/structure` | `market://kr_stock/structure` |
| `market://{market_id}/structure/group/{group_id}` | `market://kr_stock/structure/group/SEMICONDUCTOR` |
| `market://{market_id}/signals/summary` | `market://crypto/signals/summary` |
| `market://{market_id}/signals/roles` | `market://crypto/signals/roles` |
| `market://{market_id}/signals/feedback` | `market://crypto/signals/feedback` |
| `market://{market_id}/external/summary` | `market://crypto/external/summary` |
| `market://{market_id}/external/symbol/{symbol}` | `market://crypto/external/symbol/BTC` |
| `market://{market_id}/external/causality` (operator-only) | `market://crypto/external/causality` |
| `market://{market_id}/unified` | `market://crypto/unified` |
| `market://{market_id}/unified/symbol/{symbol}` | `market://crypto/unified/symbol/BTC` |
| `market://{market_id}/derived/regime-transitions` | `market://crypto/derived/regime-transitions` |
| `market://{market_id}/derived/strategy-fitness` | `market://crypto/derived/strategy-fitness` |
| `market://{market_id}/derived/all` | `market://crypto/derived/all` |

`template_resources[*].example` field in `market://meta/discovery` is **copy-paste ready** — the AI gets concrete URIs without having to fill placeholders manually.

**Market IDs**: `crypto`, `kr_stock`, `us_stock` (aliases: `coin`, `kr`, `us`)

## Sample: Trust Layer query

`get_prediction_accuracy` is on the Pro plan since 2026-12-19: without a key the call below returns a
`tier_blocked_pro` error. With a Pro key, send it as `X-API-Key: <your-key>` (or `Authorization: Bearer <your-key>`).
The free audit path is `get_ledger_integrity` + `get_resolved_predictions`.
The code was tested against the live endpoint with `fastmcp` 2.14 and 4.0 (`pip install fastmcp`) before that change:

```python
import asyncio, json
from fastmcp import Client

async def main():
    async with Client("https://api.felpra.ai/mcp") as client:
        result = await client.call_tool("get_prediction_accuracy", {})
    resp = json.loads(result.content[0].text)

    print(resp["ai_summary"])
    for cat, markets in resp["full_data"]["summary"].items():
        for market, lags in markets.items():
            for lag, cell in lags.items():
                if cell.get("horizon_type") != "forecast":
                    continue  # lag 0h cells are same-cycle nowcast checks, not forecasts
                lo, hi = cell.get("skill_ci_95") or (float("nan"), float("nan"))
                print(f"{cat:12} -> {market:10} {lag:>4}  hit {cell['accuracy']:.1%}"
                      f"  persistence {cell.get('persistence_accuracy', float('nan')):.1%}"
                      f"  skill CI [{lo:+.2f}, {hi:+.2f}]"
                      f"  beats majority baseline: {cell.get('beats_majority_baseline')}")
    print("edge cells:", len(resp["full_data"]["edge_cells"]))
    print(resp["full_data"]["meta"].get("persistence_null_caveat", ""))
    print(resp["disclaimer"])

asyncio.run(main())
```

It prints one line per forecast cell: raw hit rate, the persistence null, the skill
confidence interval, and whether the cell beats a constant "most common outcome" guess.
A conservative reading treats a cell as evidence only when its skill CI lower bound is above 0
**and** it beats the majority baseline — and read `meta.persistence_null_caveat` before trusting `edge_cells`.
`ai_summary` / `_llm_summary` state the same comparison in one line, and every response
carries the `disclaimer` envelope.

## Configuration

All configuration is via environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `MCP_SERVER_PORT` | `8010` | Server port |
| `MCP_SERVER_HOST` | `0.0.0.0` | Bind host |
| `MCP_LOG_LEVEL` | `INFO` | Log level |
| `MCP_TIER_RESOLVER` | _unset_ | `module:function` returning tier for an API key (self-host hook) |
| `MCP_TRUSTED_IP_PREFIXES` | _unset_ | Comma-separated address prefixes treated like localhost (no rate limit, `internal` plan — every tool) |
| `MCP_SELF_TRAFFIC_IPS` | _unset_ | Comma-separated addresses excluded from usage analytics (your own monitors) |
| `MCP_LEDGER_THREAD_DISABLED` | `0` | `1` stops the hourly prediction-ledger hash writer (use on a second instance) |
| `MCP_OAUTH_MODE` / `MCP_OAUTH_AS` | `off` | OAuth account connection; needs the hosted account tables |
| `DB_BACKEND` | `postgres` | Must be `postgres` (SQLite backend retired in 0.4.0); `serve` sets it if unset |
| `PG_HOST` / `PG_PORT` | `postgres` / `5432` | PostgreSQL host / port |
| `PG_DB` / `PG_USER` / `PG_PASSWORD` | `auto_trader` / … | PostgreSQL database / credentials (a read-only role is enough) |
| `PG_POOL_MIN` / `PG_POOL_MAX` | `0` / `50` | Per-schema connection pool bounds |
| `PG_STATEMENT_TIMEOUT_MS` | `30000` | Server-side statement timeout |
| `MCP_COIN_DATA_DIR` / `MCP_KR_DATA_DIR` / `MCP_US_DATA_DIR` | auto | Override *logical* data-path roots (see below) |
| `MCP_EXTERNAL_CONTEXT_DATA_DIR` | auto | Override external-context logical root |

## Docker

```bash
docker build -t felpra-trading-mcp .
docker run -p 8010:8010 -e DB_BACKEND=postgres -e PG_HOST=... -e PG_PASSWORD=... felpra-trading-mcp
```

## Data backend (PostgreSQL)

All data lives in **PostgreSQL 16 + TimescaleDB**, one schema per domain
(`market_coin` / `market_kr` / `market_us`, `market_*_struct`,
`external_context`, `rl_pipeline`, `mcp_analytics`, …). The code still
constructs legacy SQLite-style paths (`.../coin_market/data_storage/trading_system.db`)
but these are **logical routing keys only**: `connect_readonly()` maps each
path to its PG schema and returns a shim connection, so no `.db` files are
read or written. This mirrors the production Wave-I "PG-only" migration —
queries fail loudly instead of silently falling back.

## Rate Limits

Authoritative quotas live in [Access Policy](#access-policy) above. Quick recap:

| Tier | Daily Quota | Burst | Auth |
|------|-------------|-------|------|
| **Free** | 1,500 / day | 60 / min | none (an unrecognized key gets HTTP 401) |
| **Pro** (beta) | 50,000 / day | 200 / min | valid API key |
| **Internal** (owner) | Unlimited | Unlimited | owner-only |
| **Local** (self-hosted) | Unlimited | Unlimited | n/a |

**Response headers** on every request:
- `X-RateLimit-Tier`: resolved tier (`free`/`pro`/`internal`)
- `X-RateLimit-Daily-Limit`: today's ceiling for the resolved tier
- `X-RateLimit-Daily-Remaining`: requests left today
- `X-RateLimit-Minute-Remaining`: requests left this minute
- Exceeding limits returns HTTP 429 with `Retry-After` header.

## Privacy

- **Hosted service** (`api.felpra.ai`): the authoritative policy is <https://api.felpra.ai/privacy>.
  In short — no account is needed (connecting an AI app to a free FELPRA account is optional);
  per-request metadata (IP, user-agent, tool name, outcome, whitelisted arguments, client/protocol
  metadata, API-key fingerprint, and the account identifier if you connected one) is logged;
  **identifying fields are kept up to 90 days** — then IP addresses and session keys are irreversibly
  replaced and the rest deleted (the hosted policy has the exact list); data is never sold.
- **Self-hosting**: the package sends no telemetry to FELPRA, and request logs go to *your* PostgreSQL.
  Replace the bundled `/privacy` page with your own notice if you expose your deployment.

Details: [PRIVACY.md](PRIVACY.md).

## Disclaimer

This software is provided for **informational and educational purposes only**. It is **not financial advice**.

- All signals, regime analysis, and market data are generated by automated systems and may contain errors.
- Position-map readings are computed from live market prices each cycle (crypto every 15 minutes; Korean and US stocks every 5 minutes while the market is open); they are not tick-by-tick data.
- Trade, position and P&L figures come from **paper trading** (simulated, candle-based fills with no fees, taxes or slippage). Real-money results would be lower.
- Past hit rates and results do not guarantee future outcomes.
- **You are solely responsible for your own investment decisions.** The authors and contributors are not liable for any financial losses incurred from using this software.
- This is not a registered investment advisor, broker-dealer, or financial planner.
- Always do your own research (DYOR) before making any investment decisions.

By using this software, you acknowledge that you understand and accept these terms.

## License

MIT
