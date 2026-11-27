# -*- coding: utf-8 -*-
"""MCP Server Card(SEP-2127) + AI Catalog — 기계용 발견 문서 2종 (2026-11-18).

근거: 작업지시서 'MCP Server Card (SEP-2127)'(11-18) 검증 결과 · 진단
`ai_brain/main_pc_tasks/diag_mcp_surface_hardening_phase0_2026_11_14.md` D9·D10 · 결정
`ai_brain/main_pc_tasks/proposal_mcp_onboarding_phase1_2026_10_16.md` OD8(a)·OD10(a).
스펙 원문(11-18 열람): https://github.com/modelcontextprotocol/ext-server-card `schema.json`(`$defs/ServerCard`)·
`docs/discovery.md` · AI Catalog = https://github.com/Agent-Card/ai-catalog `specification/ai-catalog.md`.

## 경로 — 이 3개뿐이다

- `GET /mcp/server-card` — SEP-2127 예약 위치(`<streamable-http-url>/server-card`). FastMCP 는 MCP 를
  `Route("/mcp")` 정확 일치로 등록하므로 이 경로를 삼키지 않는다. `/mcp` 접두라 `RateLimitMiddleware` 를 지난다
  = 프로토콜 분당 버킷(일 한도 미소모 — 스펙 'rate limit SHOULD') + 원장 1행(name `LEDGER_NAME`).
- `GET /.well-known/mcp/server-card.json` — **레거시 스캐너 호환용**(사용자 결정 2026-11-18 — 같은 날 앞선 권고
  'OD8(a) 대로 두지 않음' 을 뒤집었다). 내용은 위 카드와 **같은 바이트·같은 ETag** — 원천이 둘로 갈리지 않는다.
  SEP-2127 요건이 아니고 discovery.md 는 `.well-known` 카드를 'not recommended' 로 적었다. 옛 형식(SEP-1649:
  serverInfo·capabilities·tools)을 기대하는 스캐너는 항목을 못 찾을 수 있다 — 감수. `/mcp` 밖이지만 같은 게이트에
  넣었다(`mcps/server.py` RateLimitMiddleware) = 분당 한도 + 원장 name `LEGACY_LEDGER_NAME` — 이 경로 수요를 세서
  유지 여부를 판정한다(지시서 '나중에 바꿀 조건').
- `GET /.well-known/ai-catalog.json` — 도메인 단위 탐색. 게이트 밖(리미터·원장 없음 — `/health` 등 다른
  공개 정적 경로와 같다). 루트 도메인 사본 = `landing/.well-known/ai-catalog.json`(GitHub Pages 정적 파일 —
  `build_catalog` 출력과 같아야 한다, 시험이 대조).

## 값의 원천 — 손으로 쓴 값은 `CARD_NAME` 하나

- `name` = `ai.felpra/felpra-trading-mcp` — OD10(a) 레지스트리 이전 대상 이름(`scripts/public_copy/server.ai.felpra.json`).
  레지스트리는 아직 구 이름이다(이전은 사람 수행). serverInfo.name 은 역도메인이 아니라 모순 아님(스펙).
- `version` = 올라간 FastMCP 인스턴스의 version = initialize·server/discover 의 serverInfo.version
  (원천 `mcps/config.py` `MCP_SERVER_VERSION`). 카드가 따로 숫자를 갖지 않는다.
- `title`·`description`·`websiteUrl`·remote URL = `mcps/server.json`(공개 문구 원천 — description ≤100자).
- `supportedProtocolVersions` = 설치된 MCP SDK 가 **서버 쪽에서** 받는 값 — initialize 경로(HANDSHAKE)
  + `server/discover` 경로(MODERN). 스펙의 일치 대조 기준은 `server/discover` 의 `supportedVersions` 다.
- 도구·리소스·프롬프트·capabilities·인증 헤더는 싣지 않는다(SEP-2127 제외 항목 · 지시서 범위).
  `repository` 도 싣지 않는다 — 공개 미러 코드가 운영 서버와 같은 판이 아니다(진단 D9 llms.txt 어긋남 ③).

## 응답

- Content-Type `application/mcp-server-card+json` / `application/ai-catalog+json` · CORS 4종(discovery.md §CORS 원문)
  · `Cache-Control: public, max-age=3600` · ETag(본문 sha256, 강한 검증자) · `If-None-Match` 일치 → 304
  (`W/` 접두·`*` 허용 — 엣지가 약한 ETag 로 바꿔 돌려보내도 맞는다).
- 본문은 기동 때 한 번 만든다 — 값이 바뀌는 길은 재시작(버전 상수·server.json·SDK)뿐이다.
- 만드는 중 스펙 제약을 어기면 `ValueError` — `create_app` 은 카드 없이 서버를 띄우고 ERROR 를 남기며,
  배포 전 점검(`scripts/mcp_preflight.sh` → `tests/validation/test_mcp_server_card.py`)이 재시작을 막는다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("MarketMCP.server_card")

CARD_SCHEMA_URL = "https://static.modelcontextprotocol.io/schemas/v1/server-card.schema.json"  # 스키마 패턴 고정값
CARD_NAME = "ai.felpra/felpra-trading-mcp"   # OD10(a)
CARD_PATH = "/mcp/server-card"
LEGACY_CARD_PATH = "/.well-known/mcp/server-card.json"   # 레거시 스캐너 호환(11-18 사용자 결정) — 같은 카드
CATALOG_PATH = "/.well-known/ai-catalog.json"
# RateLimitMiddleware 가 `/mcp` 접두 밖에서 추가로 게이트에 넣는 경로(정확 일치) — 분당 한도 + 원장
GATED_EXTRA_PATHS = frozenset({LEGACY_CARD_PATH})
CARD_MEDIA_TYPE = "application/mcp-server-card+json"
CATALOG_MEDIA_TYPE = "application/ai-catalog+json"
CATALOG_SPEC_VERSION = "1.0"
LEDGER_NAME = "discovery:server-card"           # 원장 mcp_requests.name — 종전 `unparsed:get` 에 묻히지 않게
LEGACY_LEDGER_NAME = "discovery:server-card-legacy"
# 원장 이름 표 — GET/HEAD 의 경로(정확 일치) → name. RateLimitMiddleware 가 읽는다.
LEDGER_NAMES: Dict[str, str] = {CARD_PATH: LEDGER_NAME, LEGACY_CARD_PATH: LEGACY_LEDGER_NAME}

SERVER_JSON = Path(__file__).with_name("server.json")

# discovery.md §CORS Requirements·§Caching 원문 값. 기존 `health_route._CORS_HEADERS`(no-store)는 쓰지 않는다.
DISCOVERY_HEADERS: Dict[str, str] = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET",
    "Access-Control-Allow-Headers": "Content-Type, If-None-Match",
    "Access-Control-Expose-Headers": "ETag",
    "Cache-Control": "public, max-age=3600",
}

# schema.json `$defs/ServerCard` 제약(11-18 열람). 루트 스키마에는 `$ref` 가 없어 파일째 검증하면 무엇이든 통과한다
# — 그래서 제약을 여기서 직접 건다.
_NAME_RE = re.compile(r"^[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+$")
_REMOTE_URL_RE = re.compile(r"^(https?://[^\s]+|\{[a-zA-Z_][a-zA-Z0-9_]*\}[^\s]*)$")
_VERSION_RANGE_RE = re.compile(r"[\^~<>=*]|(^|\.)x($|\.)")   # '^1.2.3' '~1.2.3' '>=1.2.3' '1.x' '1.*' 거부(스키마 설명)


def supported_protocol_versions() -> List[str]:
    """서버가 실제로 받는 프로토콜 버전 — initialize(HANDSHAKE) + server/discover(MODERN), SDK 순서(옛것→새것).

    mcp SDK 1.x(롤백 모드 public 이미지)는 `mcp.shared.version` 이 서버의 목록이다 — **먼저 본다**: 그 이미지에도
    `mcp_types` 가 깔려 있어(11-18 실측) 그쪽을 먼저 보면 서버가 못 받는 2026-07-28 을 싣는다. SDK 2.x(FastMCP 4
    이미지)에는 `mcp.shared.version` 이 없고, 서버(`streamable_http_manager`·`lowlevel.server`)가 `mcp_types.version`
    의 HANDSHAKE·MODERN 으로 거른다. 둘 다 없으면 ImportError — 추정값을 싣지 않는다.
    """
    try:
        from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS  # mcp SDK 1.x — initialize 만 있다
        versions = list(SUPPORTED_PROTOCOL_VERSIONS)
    except ImportError:
        from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS, MODERN_PROTOCOL_VERSIONS
        versions = [*HANDSHAKE_PROTOCOL_VERSIONS, *MODERN_PROTOCOL_VERSIONS]
    out = list(dict.fromkeys(str(v) for v in versions))
    if not out:
        raise ValueError("MCP SDK 가 지원 프로토콜 버전을 하나도 내지 않았다")
    return out


def catalog_identifier(card_name: str) -> str:
    """`ai.felpra/felpra-trading-mcp` → `urn:air:felpra.ai:mcp:felpra-trading-mcp` (discovery.md 예시 규칙)."""
    namespace, _, server = card_name.partition("/")
    publisher = ".".join(reversed(namespace.split(".")))
    return f"urn:air:{publisher}:mcp:{server}"


def validate_card(card: Dict[str, Any]) -> None:
    """`$defs/ServerCard` 필수·제약 위반이면 ValueError. 반환 없음."""
    for key in ("$schema", "name", "version", "description"):
        if not isinstance(card.get(key), str) or not card[key]:
            raise ValueError(f"서버 카드 필수 필드 없음: {key}")
    if card["$schema"] != CARD_SCHEMA_URL:
        raise ValueError(f"$schema 는 {CARD_SCHEMA_URL} 고정이다: {card['$schema']!r}")
    name = card["name"]
    if not (3 <= len(name) <= 200) or not _NAME_RE.match(name) or name.count("/") != 1:
        raise ValueError(f"name 은 역도메인/이름(슬래시 1개, 3~200자): {name!r}")
    if not (1 <= len(card["description"]) <= 100):
        raise ValueError(f"description 은 1~100자: {len(card['description'])}자")
    title = card.get("title")
    if title is not None and not (isinstance(title, str) and 1 <= len(title) <= 100):
        raise ValueError(f"title 은 1~100자: {title!r}")
    version = card["version"]
    if len(version) > 255 or _VERSION_RANGE_RE.search(version):
        raise ValueError(f"version 범위 표기 금지: {version!r}")
    remotes = card.get("remotes") or []
    if not isinstance(remotes, list) or not remotes:
        raise ValueError("remotes 가 비었다 — 원격 서버 카드는 연결 주소가 있어야 한다")
    for r in remotes:
        if r.get("type") not in ("sse", "streamable-http") or not _REMOTE_URL_RE.match(str(r.get("url") or "")):
            raise ValueError(f"remote type·url 위반: {r!r}")
        if not str(r["url"]).startswith("https://"):
            raise ValueError(f"운영 remote 는 HTTPS 여야 한다: {r['url']!r}")
        spv = r.get("supportedProtocolVersions")
        if spv is not None and (not isinstance(spv, list) or not all(isinstance(v, str) and v for v in spv)):
            raise ValueError(f"supportedProtocolVersions 는 문자열 목록: {spv!r}")
    banned = {"tools", "resources", "prompts", "capabilities"} & set(card)
    if banned:
        raise ValueError(f"SEP-2127 제외 항목을 실었다: {sorted(banned)}")


def _load_server_json(path: Optional[Path] = None) -> Dict[str, Any]:
    with open(path or SERVER_JSON, encoding="utf-8") as f:
        return json.load(f)


def _streamable_url(src: Dict[str, Any]) -> str:
    urls = [r.get("url") for r in (src.get("remotes") or []) if r.get("type") == "streamable-http"]
    if len(urls) != 1 or not urls[0]:
        raise ValueError(f"server.json streamable-http remote 는 정확히 1개여야 한다: {urls!r}")
    return str(urls[0])


def build_card(server_version: str, src: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """서버 카드 dict. server_version = 올라간 FastMCP 의 version(= serverInfo.version)."""
    src = src if src is not None else _load_server_json()
    card: Dict[str, Any] = {
        "$schema": CARD_SCHEMA_URL,
        "name": CARD_NAME,
        "version": server_version,
        "title": src["title"],
        "description": src["description"],
        "websiteUrl": src["websiteUrl"],
        "remotes": [{
            "type": "streamable-http",
            "url": _streamable_url(src),
            "supportedProtocolVersions": supported_protocol_versions(),
        }],
    }
    validate_card(card)
    return card


def card_url(card: Dict[str, Any]) -> str:
    """카드가 게시되는 절대 URL = `<streamable-http-url>/server-card` (CARD_PATH 와 같은 위치)."""
    return card["remotes"][0]["url"].rstrip("/") + "/server-card"


def build_catalog(card: Dict[str, Any]) -> Dict[str, Any]:
    """AI Catalog — 항목 1개(이 서버 카드). 사람이 읽는 필드는 반복하지 않는다(discovery.md — 어긋남 방지)."""
    return {
        "specVersion": CATALOG_SPEC_VERSION,
        "entries": [{
            "identifier": catalog_identifier(card["name"]),
            "type": CARD_MEDIA_TYPE,
            "url": card_url(card),
        }],
    }


def encode(payload: Dict[str, Any]) -> Tuple[bytes, str]:
    """(본문 바이트, ETag) — 같은 내용이면 같은 ETag(재시작 사이에도)."""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return body, '"' + hashlib.sha256(body).hexdigest()[:32] + '"'


def etag_matches(header: Optional[str], etag: str) -> bool:
    """If-None-Match 비교 — 약한 비교(RFC 9110 §13.1.2: GET 의 If-None-Match 는 W/ 를 떼고 본다)."""
    if not header:
        return False
    tags = [t.strip() for t in header.split(",")]
    tags = [t[2:] if t.startswith("W/") else t for t in tags]
    return "*" in tags or etag in tags


def _register_static(mcp, path: str, payload: Dict[str, Any], media_type: str) -> str:
    from starlette.requests import Request
    from starlette.responses import Response

    body, etag = encode(payload)
    headers = {**DISCOVERY_HEADERS, "ETag": etag}

    # GET 을 주면 Starlette Route 가 HEAD 를 함께 받는다. OPTIONS = CORS 사전 요청.
    @mcp.custom_route(path, methods=["GET", "OPTIONS"])
    async def _discovery_doc(request: Request) -> Response:
        if request.method == "OPTIONS":
            return Response(status_code=204, headers=headers)
        if etag_matches(request.headers.get("if-none-match"), etag):
            return Response(status_code=304, headers=headers)
        return Response(content=body, media_type=media_type, headers=headers)

    return etag


def register_server_card_routes(mcp) -> Dict[str, Any]:
    """FastMCP 인스턴스에 카드·카탈로그 등록. 반환 = 실린 카드(로그·시험용)."""
    version = getattr(mcp, "version", None)
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"FastMCP 인스턴스에 serverInfo.version 이 없다: {version!r}")
    card = build_card(version)
    catalog = build_catalog(card)
    card_etag = _register_static(mcp, CARD_PATH, card, CARD_MEDIA_TYPE)
    legacy_etag = _register_static(mcp, LEGACY_CARD_PATH, card, CARD_MEDIA_TYPE)   # 같은 바이트
    if legacy_etag != card_etag:
        raise ValueError("레거시 카드 경로가 카드와 다른 바이트를 낸다")
    _register_static(mcp, CATALOG_PATH, catalog, CATALOG_MEDIA_TYPE)
    logger.info("[server-card] %s · %s · %s 등록 (name=%s version=%s protocols=%s etag=%s)",
                CARD_PATH, LEGACY_CARD_PATH, CATALOG_PATH, card["name"], card["version"],
                ",".join(card["remotes"][0]["supportedProtocolVersions"]), card_etag)
    return card
