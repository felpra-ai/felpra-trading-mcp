# Privacy

This document covers two different situations:

1. **You call the hosted FELPRA service** at `api.felpra.ai` (directly or through an AI client such
   as Claude, ChatGPT or Gemini). FELPRA processes your request data as described in
   [§1](#1-the-hosted-service-apifelpraai).
2. **You run this package yourself.** FELPRA receives nothing from your deployment — see
   [§2](#2-self-hosting-this-package).

---

## 1. The hosted service (`api.felpra.ai`)

**The full policy (English / 한국어) is <https://api.felpra.ai/privacy>**, published identically at
<https://felpra.ai/privacy> and served by this package's `health_route.py`. It is written to meet
Korea's Personal Information Protection Act (PIPA) and to inform users in the EU/EEA and UK.
This section is a summary only; the hosted page governs. Last updated: **2026-11-27** (service name changed to FELPRA — served at felpra.ai and api.felpra.ai, contact contact@felpra.ai; no change to how personal information is processed; 2026-11-11: identifying request fields kept up to 90 days, server-log IPs masked, API keys stored as hashes, incident notification; 2026-11-04: response identifier and response contents kept up to 90 days, free-text arguments masked; 2026-10-19: service description clarified: market information computed from live market prices, with only trades, positions and P&L being paper trading — no change to how personal information is processed; 2026-10-16: connection-URL referral label `ref`, fixed list; 2026-10-14: AI apps can connect on the free plan without an API key — "Connect free"; 2026-10-08: optional account connection for AI apps — OAuth).

FELPRA is a market-information service: signal scores are computed from live market prices, and the trades,
positions and P&L it shows are paper trading. It is **not investment advice** and does not make buy or sell
recommendations. FELPRA does not execute trades, hold funds, or accept financial transactions.

| Topic | Summary |
|---|---|
| Items | Per request: IP address, user-agent, tool/resource name, outcome metadata (HTTP / JSON-RPC codes, short redacted error text, latency, result shape), derived session key, API-key fingerprint + tier (never the key; issued keys are stored only as hashes), whitelisted arguments (`search` keyword ≤ 60 chars), MCP client & protocol metadata (including a referral label `ref` from the connection URL — fixed list only, anything else recorded as `other`), traffic class. API-key holders: contact email. Anonymous use needs no account; no names, no payment details. **Responses:** each request record keeps the response's `request_id`, and the response contents are kept (volatile fields removed, identical responses stored once; free-text argument values a response repeats, and whitelisted values over 60 chars, are masked — fixed-option values are kept). **If you connect an AI app to a FELPRA account (optional, OAuth):** a random account identifier (linked to the API key you signed in with, or — if you choose **Connect free** — to no key, email or other information about you), the connected app's identifier, the connection record (app, access granted, when, withdrawal), token hashes only, and failed sign-in IP (last part masked) and time in server logs. The API key typed on the sign-in screen is checked only — never stored or logged. |
| Purpose & legal basis | Operate and secure the service, diagnose compatibility, check reported problems against the responses we sent, measure aggregate usage, manage API keys. Request logs and stored responses: legitimate interest (PIPA Art. 15(1)(6); GDPR Art. 6(1)(f)). Key-holder email and account-connection data: providing the key or the AI-app connection you asked for, including a free connection without a key (PIPA Art. 15(1)(4); GDPR Art. 6(1)(b)). Not sold, not used for advertising profiles, AI-model training or automated decisions. |
| Retention & destruction | Identifying request fields (IP address, IP-derived session key, user-agent, protocol session ID, API-key fingerprint, account identifier, `search` keyword): up to **90 days**, then the IP address and session key are irreversibly replaced (one-way transformation, random key discarded each run) and the rest deleted. Server logs mask IP addresses and are emptied within 90 days. Incidents: affected users are notified within 72 hours (by notice on the hosted page where they cannot be reached) and reported to the regulator where the law requires. Key-holder email: until the key is revoked or you ask for deletion. Account connection: sign-in codes 1 day, token hashes 7 days after expiry/revocation, connection records 30 days after withdrawal or 12 months after last use, unconnected app registrations 30 days; an account created with Connect free is deleted automatically the day after its last connection record is deleted; an account linked to an API key stays until you ask for deletion (daily cleanup job). Response contents: up to **90 days** after the same response was last sent (six-hourly job; the request keeps only a hash). Database backups rotate out within about four weeks. |
| Outsourcing & overseas transfer | Cloudflare, Inc. (US — CDN, DDoS protection, tunnel), GitHub, Inc. (US — website hosting), BunnyWay d.o.o. (Slovenia — web fonts). Basis: PIPA Art. 28-8(1)(3). Contacts and items are listed on the hosted page. |
| Third parties | None, except where the law requires it. |
| Cookies | None — including the account sign-in screen. The website keeps only your language choice in the browser's local storage. |
| Your rights | Access, correction, deletion, suspension (PIPA Arts. 35–37; GDPR rights where applicable) via **contact@felpra.ai**; answered within 10 days. A connected AI app can be disconnected in the app or by asking us; its tokens stop working immediately. For a request about a connected account, include its account identifier (your AI app can show it by calling the `get_account_status` tool). |
| Privacy officer | FELPRA Privacy Office — contact@felpra.ai |
| Remedies (Korea) | Personal Information Dispute Mediation Committee 1833-6972 · KISA Infringement Report Center 118 · Supreme Prosecutors' Office 1301 · National Police Agency 182 |

---

## 2. Self-hosting this package

When you run `felpra-trading-mcp` yourself, **you** are the operator of everything it records.

- **No telemetry to FELPRA.** The package does not send request data, usage logs or analytics to
  FELPRA. The `felpra.ai` URLs that appear in responses are links, not calls.
- **Outbound network calls** made by the server itself:
  - the vLLM endpoint you configure in `VLLM_BASE_URL` (optional; used to phrase market-state
    narratives — it receives market-state summaries, not your callers' request data);
  - `https://api.alternative.me/fng/` (public crypto Fear & Greed index; a plain GET with no caller
    data).
- **Request logging goes to your own PostgreSQL.** The request middleware writes request metadata of
  the kind listed in §1 (the exact column set depends on the package version — see `analytics.py`)
  to the `mcp_analytics.mcp_requests` table of the database you point it at. If that table does not
  exist, the write fails and is logged as a warning; nothing is stored elsewhere.
- **Retention is yours to implement.** The 90-day job described in §1 (IP addresses and session keys
  irreversibly replaced, the other identifying fields deleted) runs in FELPRA's own infrastructure and is
  not part of this package. Response capture (`MCP_RESPONSE_CAPTURE`) is off by default; if you turn it
  on, response bodies go to `mcp_analytics.mcp_response_bodies` and the package's writer clears each body
  once that response has not been sent for 90 days.
- **Replace `/privacy`.** The bundled `/privacy` route serves *FELPRA's hosted-service policy*. If you
  expose your deployment to other people, serve your own privacy notice there instead.
