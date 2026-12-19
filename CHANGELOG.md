# Changelog

All notable changes to this project will be documented in this file.

Format follows [Keep a Changelog](https://keepachangelog.com/).

## [Unreleased]

### Changed
- README: the hosted endpoint's plans as of 2026-12-19 — the free plan lists 17 tools; the four hit-rate
  tools (`get_prediction_accuracy`, `get_signal_calibration`, `get_structure_calibration`,
  `get_strategy_leaderboard`) are on Pro and free responses carry no hit rates; `get_regime_changes` was
  added (2026-12-01) and `get_performance_metrics` is operator-only (2026-12-14). The package code is
  unchanged (0.7.0) and keeps its 0.7.0 plan table until the next sync.
- PRIVACY.md and README follow the hosted policy as revised 2026-11-27 (it already applied): identifying
  request fields kept up to 90 days (was "IP up to 12 months" here — the hosted policy changed on
  2026-11-11 and this summary was not updated), response identifier and response contents (2026-11-04),
  API keys stored as hashes, server-log IP masking, incident notice, and the FELPRA name (2026-11-27).
- README: "How signals are generated" described the AbsoluteZero self-play loop and Thompson-sampling
  signal weights of the old signal engine, stopped on 2026-12-11. It now describes the position map
  engine (four roles judged separately under fixed rules), what AbsoluteZero does now (builds
  position maps; kept as internal comparison records) and where the old engine's records stay.
  The strategy leaderboard is described as strategy-search backtests and self-play, not paper
  trading, as the tool's own caveat says.
- README: tool descriptions follow what the hosted endpoint returns since the old signal engine
  stopped (2026-12-11): `get_signals`, `get_symbol_context`, `get_daily_brief` and `search` serve the
  position map's per-role readings, and the old engine's scores, ranked signals and `reliability`
  hit rates are not served as current values; `explain_decision` points to `get_symbol_context`;
  `get_signal_calibration` is the old engine's record. Paper trading: the old engine's book stopped
  with it, and since 2026-12-18 the Pro tools also carry the position map engine's paper book.

### Removed
- The Claude plugin marketplace in this repository (`.claude-plugin/marketplace.json` and the
  `felpra-trading` plugin under `plugins/`). The Claude plugin now lives in
  [felpra-ai/felpra-skills](https://github.com/felpra-ai/felpra-skills) as `felpra`: the same
  connector (`https://api.felpra.ai/mcp`) plus a skill. An installed `felpra-trading` stops loading
  once Claude Code refreshes this marketplace (the plugin is no longer listed); the README shows how
  to switch.

## [0.7.0] - 2026-11-27

**Renamed.** The project is now **FELPRA** (펠프라). This is the first release under the new names; the
previous PyPI project gets a final release that points here.

| | before | now |
|---|---|---|
| PyPI package | (previous name) | `felpra-trading-mcp` |
| Python module | (previous name) | `felpra_trading_mcp` |
| CLI | (previous name) | `felpra-trading-mcp` |
| Repository | (previous organization) | `github.com/felpra-ai/felpra-trading-mcp` (old URLs redirect) |
| MCP Registry | `io.github.wnsod/…` | `ai.felpra/felpra-trading-mcp` (DNS-verified namespace) |
| Hosted endpoint | previous domain | `https://api.felpra.ai/mcp` (the previous host keeps answering during the transition) |

### Changed
- Resync with the hosted server as deployed on 2026-11-27: OAuth metadata follows the host you connected to,
  the read scope is now `felpra:read` (the previous read scope is still accepted and mapped to it), the server
  card name is `ai.felpra/felpra-trading-mcp`.
- Contact addresses are `contact@felpra.ai`.

### Migration
- `pip uninstall <previous package> && pip install felpra-trading-mcp`; replace `python -m <previous module>`
  with `python -m felpra_trading_mcp` and the CLI name in your client config.

## [0.6.0] - 2026-11-10

Resync with the hosted server as deployed on 2026-11-10 (FELPRA monorepo `15c8675a`). **Breaking**: the
tool list now depends on the caller's plan, and 15 tool names were folded into parameters.

### Changed — plans (announced 2026-11-03 in the [Terms](https://felpra.ai/terms), effective 2026-11-10)
- `tools/list`, `resources/list`, `resources/templates/list` and `prompts/list` are filtered by the caller's
  plan: **21 free** (13 core + 8 verification) / **32 Pro** / **36 internal**; resources 29 / 30 / 33. The
  `market://meta/discovery` catalog, `search` / `fetch`, `market://meta/tool-chains` and `_next_actions`
  never point at something the caller cannot call. Verification evidence stays free.
- A call above the caller's plan returns `tier_blocked_pro` / `tier_blocked_internal` with an upgrade hint;
  an unregistered name gets "Unknown tool". Anything not in the plan table defaults to `internal`.
- Free plan views: `get_trade_history` publishes closed trades 24 hours after the close
  (`_meta.applied_limits`); `market://{market_id}/status` and `market://all/summary` omit the paper-position
  summary and the last-24-hour trade block; `get_system_card` adds what Pro includes.
- `_value_signals.what_pro_unlocks` describes what Pro adds (it used to say "same tools, higher volume").
- Self-host: localhost and stdio callers are `internal`; other HTTP callers without a recognized key are `free`.
  `MCP_TRUSTED_IP_PREFIXES` now also grants `internal`.

### Changed — tools folded into parameters (old names keep answering, unlisted, with `_meta.deprecated`)
- `get_positions(pnl=…)`, `get_trade_history(outcome=…)`, `get_decisions(track=…)` (new),
  `get_feature_governance(view=…)` (new), `get_prediction_accuracy(granularity="monthly")`,
  `explain_decision(include=[…])`, `get_structure_calibration(include_history=…, days=…)`; the `*_tool`
  correlation tools lose the suffix. Defaults keep the previous behavior. See README "Renamed tools".

### Added
- `reliability` block on signal items (score bucket's measured 24-hour hit rate vs. a majority-class
  baseline, Wilson CI, capped to `near_baseline` while the market cell is not proven) and
  `structure_reliability` on sector predictions.
- Modules synced since 0.5.1, including the response compliance conversion, common `meta`, the 32 KB
  payload budget and `get_system_card`.
- Runtime data files `asset_classes.json` (assets excluded from score rankings, such as fiat stablecoins) and
  `quality_gate.json` (information-quality thresholds) are synced and shipped as package data;
  `scripts/sync_from_monorepo.py` now mirrors them.

### Removed from public responses
- `market://health` no longer returns the server's `project_root`; `market://global/categories` items no
  longer carry `exists` (a legacy backup-file flag); `market://meta/pg-pool` is operator-only.
- Synthesized GLOBAL rows (median of strategies — `trades_count` there counts strategies) are withheld from
  the public strategy leaderboard.

### Dependencies
- `fastmcp>=4.0.11,<5` (was `>=2.14,!=3.*,<5`): the plan filter and the response conversion are FastMCP 4
  middleware; on FastMCP 2.x they do not load and every tool would be listed to every caller.

## [0.5.1] - 2026-10-27

### Security
- Path-based gates (rate limit / OAuth-protected tools / usage ledger, and the OAuth error handler) now read
  the routed `scope["path"]` instead of `request.url.path`, which Starlette < 1.0.1 rebuilt from the Host
  header (CVE-2026-48710, "BadHost").
- Dependency floors: `starlette>=1.3.1` (CVE-2026-48710, CVE-2026-48817, CVE-2026-48818, CVE-2026-54282,
  CVE-2026-54283) and `mcp>=1.30.0` (CVE-2026-59951).

### Changed
- README: wording no longer reads as trading advice — "signals it's acting on", "before recommending",
  the "BTC BUY 0.82" example (now a signal score) and "24/7 live" (now "updated continuously, public beta —
  no uptime guarantee") are replaced. Positioning copy itself is unchanged.
- Package classifier `Development Status :: 4 - Beta` (was `5 - Production/Stable`) — the hosted service is a
  public beta.
- PRIVACY.md summary follows the hosted policy dated 2026-10-16 (connection-URL referral label `ref`).
- Claude Code plugin: MCP server `type` is `http` (was `streamable-http`, not a documented value);
  marketplace owner contact is `contact@felpra.ai`.

## [0.5.0] - 2026-10-17

Full resync with the hosted server (`api.felpra.ai/mcp` as of 2026-10-17) — the first code sync since
0.4.0. Includes the 0.4.6 README corrections.

### Added

- Entity-context tools `get_symbol_context`, `get_group_context`, `get_market_context` (42 tools, the same
  as the hosted endpoint), plus `get_account_status` when OAuth account connection is on.
- 4 MCP prompts (entry points), OAuth account connection code (off by default: `MCP_OAUTH_MODE`,
  `MCP_OAUTH_AS`), error-envelope middleware, `/mcp/` path normalization, onboarding and verification
  helpers, and every hosted fix made since 2026-08-23.
- `self_host_auth` (public-only): the `MCP_TIER_RESOLVER` hook now lives here. A resolver can also return
  `"invalid"` to reject a key with HTTP 401, like the hosted server.
- Dependencies `holidays` (KRX / NYSE session calendars) and `tzdata` (time zones on Windows).

### Changed

- FastMCP range widened to `>=2.14,!=3.*,<5`. Tested on FastMCP 2.14.7, 4.0.11 and 4.1.0; 3.x is excluded
  as untested.
- `felpra-trading-mcp serve` sets `DB_BACKEND=postgres` when unset (an unset value was read as the retired
  SQLite backend and every query was refused), and Windows consoles no longer print a logging traceback
  for each emoji in the server log.
- `scripts/sync_from_monorepo.py` repaired and hardened: the API-key store is mapped by an import rewrite
  instead of a text patch (the old anchor stopped matching on 2026-09-23, which blocked every sync), the
  `entity/` subpackage and four helpers are mirrored, files removed upstream are removed here, and the
  sync now fails on unresolved monorepo imports, credential-shaped literals and public IP literals.

### Fixed

- Entity-context tools no longer report a database outage as "not a symbol FELPRA tracks": when the
  lookup sources cannot be read, `resolution.status` is `unavailable` (with `retryable: true` and
  `unavailable_sources`), and `not_covered` is returned only after every source was read. Sections that
  need a module this deployment does not include now say so instead of calling it a temporary failure.

### Removed

- The hosted default of `MCP_SELF_TRAFFIC_IPS` (usage-analytics configuration that only applies to the
  hosted server). The default is now empty.

### Notes

- Two data paths still depend on monorepo-only modules and degrade with explicit errors or `gaps`
  entries: `get_macro_influence_map` (and the macro links in entity context) and agent-history RAG
  context in the unified resources.

## [0.4.6] - 2026-10-17

Docs-only release. The server code is unchanged from 0.4.5.

### Fixed

- README no longer claims the package is "the exact code serving `api.felpra.ai/mcp`". The server code
  is a snapshot from 0.4.0 (2026-08-23); the README now says so and lists the known differences from the
  hosted endpoint (3 entity-context tools and `get_account_status` are hosted-only, OAuth "Connect free",
  HTTP 401 for unrecognized API keys, FastMCP 4 runtime). A full resync is being prepared.
- Hosted tool count corrected from 39 to 42 (plus `get_account_status` for connected accounts), with the
  new entity-context tools (`get_symbol_context`, `get_group_context`, `get_market_context`) documented.
- Access policy: an unrecognized API key is rejected with HTTP 401 on the hosted server (it was documented
  as falling back to the free tier); OAuth account connection documented as optional.
- Privacy summary: "no accounts" replaced — accounts are optional, and the account identifier is logged
  when one is connected (matches <https://api.felpra.ai/privacy>).

## [0.4.5] - 2026-10-16

Docs/metadata release plus hosted-page updates. The mirrored server code is otherwise unchanged from
0.4.4 (no monorepo sync in this release).

### Changed

- `/privacy`: now the hosted policy effective 2026-10-14, byte-identical to <https://felpra.ai/privacy>
  (site design; EN/KO). It adds the 2026-10-08 optional AI-app account connection (OAuth) and the
  2026-10-14 "Connect free" option — an AI app can connect on the free plan without an API key; such
  accounts are linked to no key or personal details and are deleted automatically once no connection
  remains. The page previously served the 2026-10-07 text.
- `/keys`: explains connecting from AI apps — choose **Connect free** on the FELPRA connect screen; Pro
  users can enter their key on the same screen.
- `PRIVACY.md`: summary updated to match.

### Fixed

- `/privacy`: the page body is wrapped in `<!--email_off-->` so Cloudflare Email Address
  Obfuscation no longer replaces the privacy-officer and processor contact addresses with
  "[email protected]" for readers without JavaScript. No effect when the page is not served
  through Cloudflare.
- `/terms`: replaced the 2026-07-08 Terms of Use with the Terms of Service published at
  <https://felpra.ai/terms> (byte-identical; EN/KO; site design). The live-only clauses are kept
  (derived analytics / no market-data licence, no reconstruction, no redistribution, fees & metering,
  governing law — Republic of Korea). `/privacy` gains a Terms footer link; `/keys` wording now matches
  the privacy policy (per-key usage attribution via a one-way fingerprint).

### Registry metadata

- `server.json` merged with the monorepo copy and bumped to server version `1.2.0` (the registry's current
  latest is `1.0.0` from 2026-04-07; a lower version would not become latest): adds the hosted
  `streamable-http` remote (`https://api.felpra.ai/mcp`, optional `X-API-Key`) and `websiteUrl`, keeps the
  PyPI package entry (now `0.4.5`, PostgreSQL env vars), new description. Validated against the
  2025-12-11 server schema.

### Documentation

- README brought in line with the live server (checked 2026-10-07):
  coverage ~1,300 symbols (KR universe is KOSPI 200 + KOSDAQ 150, not KOSPI 200 only) plus 40+
  macro instruments; Trust Layer walkthrough now reads accuracy against the persistence and
  majority-class baselines (`skill_ci_95`, `beats_majority_baseline`, `n_effective`) instead of
  raw hit rates; news lead-time tools are documented as `UNVERIFIED` (metrics withheld) rather
  than as pre-news detection; the ledger hash chain's scope is stated precisely (macro-regime
  predictions, sealed per UTC day — tamper-evident after the day closes, not a pre-outcome
  commitment); macro and market structure described as parallel overlays, not a serial chain;
  `_value_signals` URLs point at `api.felpra.ai`; missing `market://{market_id}/positions`
  template and `X-RateLimit-Daily-Limit` header added; the Trust Layer sample is replaced by one
  tested against the live endpoint with fastmcp 2.14 and 4.0 (the old sample used a
  non-existent `mcp.Client` API and illustrative accuracy figures).

## [0.4.4] - 2026-10-07

### Changed — privacy policy completeness (Korea PIPA)

- `/privacy` now carries the items required by Korea's Personal Information Protection Act
  (Art. 30, Enforcement Decree Art. 31) and the PIPC 2025.4 drafting guideline, in English and
  Korean: legal basis, per-item retention (incl. backups), destruction procedure and method,
  provision to third parties, outsourcing and overseas transfer (Cloudflare, GitHub Pages,
  Bunny Fonts — task, country, items, timing, retention, contact, how to refuse), security
  measures, automatic collection devices (no cookies), data-subject rights and how to exercise
  them, privacy officer, remedies for infringement, and items that do not apply.
- `PRIVACY.md` §1 is now a summary table that links to the full hosted policy.
- No other code changes.

## [0.4.3] - 2026-10-07

### Changed — `/privacy` page design

- The bundled `/privacy` page now uses the felpra.ai design system: shared theme (light/dark
  following the device setting), navigation, footer, and an **EN/KO language toggle** with a full
  Korean translation (previously English only, with a one-line Korean subtitle).
- One HTML source now serves both <https://felpra.ai/privacy> and <https://api.felpra.ai/privacy>
  byte-for-byte, so links and assets are absolute.
- Policy content is unchanged from 0.4.2. No other code changes.

## [0.4.2] - 2026-10-07

### Changed — privacy policy

- The policy served at `/privacy` (and published at <https://api.felpra.ai/privacy>) is updated:
  - **Retention is now explicit.** IP addresses and IP-derived session keys are kept for up to
    12 months, then irreversibly replaced. The previous text ("retained only as long as needed, then
    aggregated or deleted") did not describe an actual deletion process.
  - **Newly disclosed fields** on the hosted service: a one-way API-key fingerprint and the resolved
    tier, HTTP status and JSON-RPC error codes, result-shape metadata (rows returned / total available
    / truncated / empty), the MCP protocol version, the `Accept` header, and request payload size.
    The `search` keyword (≤ 60 characters) is now named explicitly instead of being implied by
    "whitelisted parameters".
  - The previous "API key — used only to determine your tier" wording is corrected: usage is also
    attributed per key via the fingerprint (never the key itself).

### Added

- `PRIVACY.md` — mirror of the hosted policy plus self-hosting notes: no telemetry to FELPRA, the two
  outbound calls the server makes, request logs go to your own PostgreSQL, and the bundled `/privacy`
  route describes FELPRA's hosted service (replace it for your own deployment).

No other code changes: 0.4.2 is 0.4.1 plus the updated policy page.

## [0.4.1] - 2026-10-06

### Security

- Removed a hard-coded PostgreSQL password default from
  `felpra_trading_mcp/shared/db/config.py`. The 0.4.0 monorepo sync copied it
  verbatim. The password now comes only from the `PG_PASSWORD` environment
  variable. When it is unset, the connection fails at authentication instead of
  silently using a built-in value.
- The credential embedded in 0.4.0 was revoked on the FELPRA side, and 0.4.0 is
  yanked on PyPI. No other code changes: 0.4.1 is 0.4.0 plus this fix.

## [0.4.0] - 2026-08-23

### Changed — the package is now a faithful production mirror

- **Source policy**: `src/felpra_trading_mcp/` is now synced 1:1 from the
  FELPRA monorepo's `mcps/` module — the exact code serving
  `api.felpra.ai/mcp` — by `scripts/sync_from_monorepo.py` (import prefixes
  rewritten, one public-only patch: the `MCP_TIER_RESOLVER` hook). The
  previous curated fork (English-translated docstrings, SQLite demo backend)
  is retired: it made every sync a manual porting project, which is how this
  repo froze between April and August 2026 while the hosted surface kept
  evolving.
- **BREAKING — PostgreSQL-only**: the local SQLite demo backend is gone.
  Self-hosting requires a FELPRA-compatible PostgreSQL (`DB_BACKEND=postgres`
  + `PG_*` env vars; a read-only role suffices). `felpra-trading-mcp init`
  now prints a deprecation notice and exits. Note: no working install is
  broken by this — PyPI 0.2.0 could not run at all (`from mcps.*` import bug,
  see 0.3.0 notes), and 0.3.0 was never uploaded.
- New dependency: `psycopg[binary,pool]>=3.1`.
- Removed dead public-only modules: `init_db.py`, `cache.py`, `response.py`.

### Added — hosted-surface catch-up (tool count 32 → 39)

- **Verifiable prediction ledger (3)** — `get_ledger_integrity` (daily
  SHA-256 hash chain over all created/resolved prediction rows, canonical
  recipe published for third-party recomputation), `get_resolved_predictions`
  (row-level created→resolved→outcome lifecycle), `get_trade_outcomes_bulk`
  (cursor-paginated prediction→trade→outcome export).
- **Portfolio analytics (1)** — `get_performance_metrics` (MDD / Sharpe /
  Sortino / Calmar per market + account type, optional daily curve).
- **Signal calibration (1)** — `get_signal_calibration` (reliability diagram
  per confidence bucket + ECE).
- **ChatGPT connector standard (2)** — `search` + `fetch`.
- Plus four months of production fixes to the existing 32 tools (universe
  PG routing, latency fixes, confidence_calibrated surfacing, honest-metric
  revisions POLICY 08-11/08-12/08-18/08-20, structured actionable errors).
- Smoke-verified from a clean venv install: 39 tools / 17 static resources /
  17 templates register, and live PG calls return real data
  (`get_positions`, `get_ledger_integrity`, `get_performance_metrics`).

## [0.3.1-unreleased] - 2026-05-08 (docs only, folded into 0.4.0)

### Added — Specialist Positioning Layer (2026-05-07/08)

- **`get_daily_brief`** (1 new tool, 32 total) — single-call market overview combining macro regime + top 5 strong signals + yesterday's paper-trading P&L + active prediction count + Korean narrative. Natural first call for "what's the market doing today?". 5-minute cache.
- **`_next_actions`** (response field) — every tool response now carries up to 3 response-data-aware next-tool recommendations with `intent`, `tool`, `args` (pre-filled), `rationale`, `priority`. Driven by **response data** (e.g. weak category detection only fires when `accuracy < 0.5 + samples >= 30`), not a static dependency graph. LLM call count: 0.
- **`_followup_questions_for_user`** (response field) — Korean natural-language questions the AI can quote verbatim to the end-user. Clicking one triggers the next call. Max 3 entries.
- **`market://meta/discovery`** v2.0 — dynamic catalog via FastMCP introspection (no static `if/else` to drift), with `data_freshness` PG probe (5 source tables), `positioning` block (specialist_domains, trust_principles, what_we_do_NOT_provide, philosophy), `template_resources[*].example` field with copy-paste-ready URIs.
- **Layer correlations (4 new tools)** — Stage 2 cross-asset structure: `get_sector_correlations_tool`, `get_macro_causality_graph_tool`, `get_symbol_peer_links_tool`, `get_feature_governance_status_tool`.
- **Admin chain-depth + client-intent-matrix metrics** — server-side measurement of `_next_actions` effect (deep_chain_pct ≥ 3 = key KPI) and per-client × per-intent breakdown.

### Changed

- Tool count: **27 → 32**. Resource shape: **17 static + 17 templates** (was: "34 endpoints").
- README rewritten — documents conversation hooks, dynamic discovery, layer correlations, daily_brief.

## [0.3.0] - 2026-04-20

### Fixed
- **Critical**: package imports — previously shipped with `from mcps.*` imports that only worked inside the private monorepo. Users installing from PyPI since 0.1.0 got `ModuleNotFoundError` at runtime. All 10 files now import from `felpra_trading_mcp.*`.
- `resources/__init__.py` and `tools/__init__.py` were empty — populated with `register_*` exports so `server.py` can wire handlers.
- Middleware consumed the request body without restoring it — Starlette's `BaseHTTPMiddleware` internally caches body reads, so downstream FastMCP handlers continue to work. Reordered middleware so body-parse runs once before tier gate + rate limiter.

### Added
- **Trust Layer (13 tools)** — previously documented as "4 tools" in 0.2.0. The public server now exposes the full set: `get_prediction_accuracy`, `get_backtest_tuning_state`, `get_monthly_accuracy_trend`, `get_news_leading_indicator_performance`, `get_news_causality_breakdown`, `get_feature_governance_state`, `get_structure_calibration`, `get_structure_validation_history`, `get_strategy_leaderboard`, `get_active_predictions`, `get_macro_influence_map`, `get_cross_market_correlation`, `get_role_analysis`.
- **Portfolio tools (11)**: position queries, trade history, analytics, LLM decisions (all gated to `internal` tier).
- **Pro tools (3)**: `get_signals`, `get_signal_detail`, `explain_decision`.
- **Tier gate** (`tier_registry.py`) — single source of truth mapping each tool/resource to its required tier (`free`/`pro`/`internal`). Enforced in middleware before the handler runs, returning HTTP 403 with JSON-RPC `error.code = -32001`. Identical policy between this public package and the internal FELPRA deployment.
- **`MCP_TIER_RESOLVER` env var** — self-hosters can plug in their own `module:function` to resolve an API key to a tier. Without a resolver, all callers are `free`.
- **Analytics writer** (`analytics.py`) — per-request SQLite audit log with client classification (`claude-code` / `chatgpt` / `cursor` / ...), intent tagging (`trust_eval` / `decision_support` / `data_query` / `discovery`), and 30-min session bucketing. Path configurable via `MCP_ANALYTICS_DB`.
- **Actionable error responses** — `mcp_error(MCPErrorCode.X, reason, action=MCPErrorAction.RETRY)` builder so errors carry an `action` + `fallback_tool` + `action_value` that an AI consumer can react to.
- **`wrap_with_ai_summary`** — response wrapper producing `{ai_summary, ai_summary_generated_at, ai_summary_ttl_seconds, full_data}` shape for consistent AI-agent consumption.

### Changed
- README rewritten — documents actual 27 tools + 34 resource endpoints across three tiers, replacing the stale "19 Resources + 4 Tools" claim.
- `pyproject.toml` Homepage URL corrected to the repository's organization path.
- `.gitattributes` added — normalizes line endings to `LF` across OS to prevent CRLF churn on Windows clones.

## [0.1.5] - 2026-04-03

### Changed
- README rewritten — positioned as "the context layer for financial AI"
- Added "Why FELPRA" comparison table and AI developer-focused use cases
- Quick Start reordered: Live API first, local install second
- Added SECURITY.md, CHANGELOG.md, CONTRIBUTING.md, CODE_OF_CONDUCT.md
- Tool annotations added (readOnlyHint, title) for MCP spec compliance
- pyproject.toml status updated to Production/Stable

### Improved
- server.json description aligned with new positioning

## [0.1.4] - 2026-04-02

### Added
- Market Coverage section in README (exchanges and symbol universe)
- Rate limiting: 1,500 requests/day + 30 requests/min per IP
- Disclaimer section (not financial advice)
- Live API connection option in README

### Changed
- Repository URL moved to felpra-trading org

## [0.1.3] - 2026-04-01

### Added
- 5 MCP prompt templates for guided usage

### Fixed
- PROJECT_ROOT alias in config.py — fixes ImportError on fresh install

## [0.1.2] - 2026-03-31

### Added
- Use Cases, Sample Response, and conversation examples in README

## [0.1.1] - 2026-03-31

### Fixed
- mcp-name ownership tag for MCP Registry
- Build backend configuration

## [0.1.0] - 2026-03-31

### Added
- Initial release
- 19 Resources: global regime, market status, market structure, indicators, signals, external context, unified context, cross-market analysis
- 4 Tool types: trade history, positions, signals, trading decisions
- Multi-market support: crypto (Bithumb), US stocks (S&P 500), Korean stocks (KOSPI 200)
- SQLite-based data layer with configurable paths
- Caching with configurable TTL per resource type
- `_llm_summary` field on every response for AI agent consumption
- CLI: `felpra-trading-mcp init` (sample data) and `felpra-trading-mcp serve`
- Docker support
- Live API at api.felpra.ai/mcp
