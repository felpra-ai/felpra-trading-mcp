# -*- coding: utf-8 -*-
"""
Market MCP Server
=================
FastMCP 기반 시장 데이터 REST API 서버

실행:
    # Docker 환경 (auto_trader 컨테이너 내부)
    docker exec -it auto_trader bash
    cd /workspace
    python -m mcps.server

    # 또는
    python mcps/run_mcp.py

엔드포인트 (포트 8010):
    - GET  /mcp/resources  : 사용 가능한 Resource 목록
    - GET  /mcp/tools      : 사용 가능한 Tool 목록
    - POST /mcp/resources/read : Resource 읽기
    - POST /mcp/tools/call     : Tool 호출

    # OpenAPI 문서 (REST 스타일 접근용)
    - GET  /docs           : Swagger UI
    - GET  /openapi.json   : OpenAPI 스키마
"""

from __future__ import annotations

import logging
import sys
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from functools import lru_cache
import time
import threading

# FastMCP import (PyPI의 mcp 패키지와 충돌 방지를 위해 mcps 로 실행)
try:
    from fastmcp import FastMCP, Context
except ImportError as e:
    import traceback
    print("[ERROR] fastmcp import 실패:", e)
    traceback.print_exc()
    print()
    print("  pip install fastmcp  또는  python -m pip install fastmcp")
    sys.exit(1)

# 프로젝트 경로 추가
sys.path.insert(0, str(__file__).rsplit("mcps", 1)[0].rstrip("/\\"))

from felpra_trading_mcp.config import (
    MCP_SERVER_HOST,
    MCP_SERVER_PORT,
    MCP_STATELESS,
    MCP_JSON_RESPONSE,
    MCP_SERVER_NAME,
    MCP_SERVER_VERSION,
    LOG_LEVEL,
    LOG_FORMAT,
    PROJECT_ROOT,
    EXTERNAL_CONTEXT_DATA_DIR,
)
from felpra_trading_mcp.resources.resource_response import MCPErrorCode, mcp_error, to_resource_text
from felpra_trading_mcp.rate_limiter import rate_limiter
from felpra_trading_mcp.analytics import analytics_writer
from felpra_trading_mcp.log_privacy import is_ip as _is_ip, mask_ip  # [2026-11-10] 로그에 원 IP 를 남기지 않는다(원장 90일에만)

# ---------------------------------------------------------------------------
# 로깅 설정
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format=LOG_FORMAT,
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger("MarketMCP")

# ---------------------------------------------------------------------------
# FastMCP 서버 인스턴스 생성 (버전 호환성 처리)
# ---------------------------------------------------------------------------

def _create_mcp_server() -> FastMCP:
    """FastMCP 버전에 따라 지원되는 생성자 인자만 골라 서버 생성"""
    # FastMCP 3.x: host/port 등은 생성자가 아닌 run() 또는 global settings에서 설정
    # 생성자에는 name/version/instructions만 전달
    # Single source of truth for the disclaimer that must lead every response.
    # [2026-10-18 첫접촉 D2·D14] 장문 면책은 instructions 에 1회만(응답에는 짧은 disclaimer 하나).
    #   data_classification 값은 외부 계약 식별자라 유지(D2(a)) — 산문의 "research/paper" 계열만 교체.
    from felpra_trading_mcp.compliance import SERVER_INSTRUCTIONS_EN

    base_kwargs = {
        # [2026-11-18] 단일 원천 = mcps/config.py — 서버 카드(mcps/server_card.py)가 같은 값을 실어야 한다(SEP-2127 일치)
        "name": MCP_SERVER_NAME,
        "version": MCP_SERVER_VERSION,
        # [2026-10-28 첫접촉 1-b 항목 8] 정본 = compliance.SERVER_INSTRUCTIONS_EN (6.4 순서 · D7(b) · probe 5 대상)
        "instructions": SERVER_INSTRUCTIONS_EN,
    }

    try:
        server = FastMCP(**base_kwargs)
    except TypeError:
        server = FastMCP(name=MCP_SERVER_NAME)

    # Global settings 설정 (FastMCP 2.14+ / 3.x 호환)
    try:
        import fastmcp
        fastmcp.settings.host = MCP_SERVER_HOST
        fastmcp.settings.port = MCP_SERVER_PORT
        fastmcp.settings.streamable_http_path = "/mcp"
        fastmcp.settings.stateless_http = MCP_STATELESS
        fastmcp.settings.json_response = MCP_JSON_RESPONSE
        # 배너 출력 비활성화 — 2.x show_cli_banner / 4.x show_server_banner. 4.x 는 없는 필드 대입이
        # ValidationError(기동 실패)라 실재 필드에만 대입한다 (mcps/fastmcp_compat.py).
        from felpra_trading_mcp.fastmcp_compat import disable_banner
        disable_banner(fastmcp.settings)
        # MCP 세션 write stream 로그 핸들러 비활성화
        # (stateless 모드에서 ClientDisconnect 후 ClosedResourceError 방지)
        try:
            fastmcp.settings.log_level = "CRITICAL"
        except AttributeError:
            pass
    except (AttributeError, ImportError):
        pass

    logger.info(
        "FastMCP settings: host=%s port=%s path=/mcp stateless=%s json_response=%s",
        MCP_SERVER_HOST, MCP_SERVER_PORT, MCP_STATELESS, MCP_JSON_RESPONSE,
    )
    return server

mcp = _create_mcp_server()

# [2026-09-23 ERR-001] 인자 검증 에러가 envelope 을 우회하던 사각지대 수리.
# FastMCP 는 tool 함수를 부르기 **전에** inputSchema 로 검증하므로, 그 단계 에러는
# mcp_error() 를 거치지 않아 disclaimer·request_id·error_code 가 통째로 빠지고
# pydantic 내부 표현이 그대로 외부로 나갔다. 금지항목 5 는 응답 쪽 규정이고
# 에러 응답도 응답이다.
try:
    from felpra_trading_mcp.error_envelope_middleware import install as _install_error_envelope
    _install_error_envelope(mcp)
    # [2026-10-18 첫접촉 D1(b)] 외부 주체 응답의 결론성 출력 변환 — 캐시 뒤·요청마다 (mcps/compliance_middleware.py)
    from felpra_trading_mcp.compliance_middleware import install as _install_compliance
    _install_compliance(mcp)
    # [2026-11-02 노출 표면 P1] 호출자 티어 목록 필터·호출 게이트·티어 보기 — 경계 변환보다 안쪽(나중 등록)
    from felpra_trading_mcp.tier_middleware import install as _install_tier
    _install_tier(mcp)
except Exception:  # pragma: no cover — 미들웨어 실패가 서버 기동을 막지 않게
    logger.error("ERR-001 미들웨어 설치 실패", exc_info=True)

# ---------------------------------------------------------------------------
# 간단한 인메모리 캐시 (TTL 기반)
# ---------------------------------------------------------------------------

class SimpleCache:
    """TTL 기반 캐시 — 자동 cleanup + 크기 제한으로 메모리 누수 방지"""

    _MAX_ENTRIES = 500          # 최대 캐시 항목 수
    _CLEANUP_INTERVAL = 300     # 자동 cleanup 주기 (초)
    _DEFAULT_TTL = 60           # 기본 TTL (초)

    def __init__(self):
        self._cache: Dict[str, tuple[Any, float, int]] = {}  # key → (value, timestamp, ttl)
        self._lock = threading.Lock()
        self._last_cleanup = time.time()

    def get(self, key: str, ttl: int = 0) -> Optional[Any]:
        """캐시에서 값 가져오기 (TTL 초과 시 None)"""
        with self._lock:
            if key not in self._cache:
                return None
            value, timestamp, stored_ttl = self._cache[key]
            effective_ttl = ttl if ttl > 0 else stored_ttl
            if time.time() - timestamp > effective_ttl:
                del self._cache[key]
                return None
            return value

    def set(self, key: str, value: Any, ttl: int = 0) -> None:
        """캐시에 값 저장"""
        with self._lock:
            self._cache[key] = (value, time.time(), ttl if ttl > 0 else self._DEFAULT_TTL)
            self._maybe_cleanup()

    def clear(self) -> None:
        """캐시 전체 삭제"""
        with self._lock:
            self._cache.clear()

    def _maybe_cleanup(self) -> None:
        """주기적으로 만료 항목 삭제 + 크기 제한 적용. lock 이미 잡힌 상태에서 호출."""
        now = time.time()
        if now - self._last_cleanup < self._CLEANUP_INTERVAL:
            return
        self._last_cleanup = now
        # 만료 항목 삭제
        expired = [k for k, (_, ts, ttl) in self._cache.items() if now - ts > ttl]
        for k in expired:
            del self._cache[k]
        # 크기 제한 초과 시 가장 오래된 항목 삭제
        if len(self._cache) > self._MAX_ENTRIES:
            sorted_keys = sorted(self._cache, key=lambda k: self._cache[k][1])
            for k in sorted_keys[:len(self._cache) - self._MAX_ENTRIES]:
                del self._cache[k]
        if expired:
            logger.info("[Cache] cleanup: %d expired, %d remaining", len(expired), len(self._cache))

# 글로벌 캐시 인스턴스
cache = SimpleCache()

# ---------------------------------------------------------------------------
# 헬스체크 및 메타 Resource
# ---------------------------------------------------------------------------

@mcp.resource("market://health")
def health_check() -> Dict[str, Any]:
    """
    서버 헬스체크

    Returns:
        서버 상태 정보 (status, timestamp, version)
    [출력 스키마] status(str), timestamp(str:ISO8601), version(str), server(str), project_root(str — 내부 주체만).
    """
    from felpra_trading_mcp.compliance import DISCLAIMER_SHORT_EN
    return to_resource_text({
        "status": "healthy",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "version": MCP_SERVER_VERSION,   # [2026-11-23 버전 통일] 운영 서버 버전 단일 원천(mcps/config.py) — 종전 "1.0.0" 문자열
        "server": MCP_SERVER_NAME,
        "project_root": str(PROJECT_ROOT),
        # [2026-10-18 첫접촉 §2-5] 운영 메타 resource — 짧은 disclaimer 만
        "disclaimer": DISCLAIMER_SHORT_EN,
        # [2026-11-02 노출 표면 P0] 컨테이너 경로는 외부에 내지 않는다(내부 대시보드·LLM 은 그대로 받는다)
        "_external": {"project_root": None},
    })

@mcp.resource("market://info")
def server_info() -> Dict[str, Any]:
    """
    서버 정보 — 정적 자기소개 + 전체 카탈로그로의 포인터

    [2026-07-08] 스테일 정리: 종전엔 레거시 SQLite 경로(SIGNAL_DIR_PATHS 등)를
    데이터 소스로 소개하고 endpoints 를 축약판(18개)으로 나열해 meta/discovery 와
    불일치했다 (Wave I 이후 실데이터는 전부 PG). 이제 데이터 소스는 PG 스키마
    기준으로 서술하고, 카탈로그는 introspection 기반 단일 소스로 위임한다.

    Returns:
        서버 메타 정보 + 카탈로그 포인터
    [출력 스키마] name(str), description(str), version(str), data_backend{...},
    catalog{discovery,tool_chains}, public_endpoints{...}.
    """
    from felpra_trading_mcp.compliance import DISCLAIMER_SHORT_EN
    return to_resource_text({
        "name": MCP_SERVER_NAME,
        "description": "FELPRA Trading Intelligence MCP — live crypto/KR/US market data + Trust Layer",
        "version": MCP_SERVER_VERSION,   # [2026-11-23 버전 통일] 종전 "1.1.1" — serverInfo·카드와 같은 값
        "data_backend": {
            "storage": "PostgreSQL 16 + TimescaleDB (single live instance)",
            "schemas": {
                "market_coin / market_kr / market_us": "candles, signals, paper trades, signal prediction ledger + daily immutable archive",
                "market_global": "macro regime prediction ledger (created→resolved, on-record)",
                "external_context": "news/events, causality, KR investor flows",
                "mcp_analytics": "request analytics, prediction ledger hash chain, SLA history",
            },
            "freshness_probe": "market://meta/discovery (live PG lag probes)",
        },
        "catalog": {
            "full_tool_and_resource_manifest": "market://meta/discovery",
            "call_order_graph": "market://meta/tool-chains",
            "note": "Both are runtime-introspected — always current. This info resource is a static pointer only.",
        },
        "public_endpoints": {
            "mcp": "https://api.felpra.ai/mcp",
            "health": "https://api.felpra.ai/health",
            "ledger_integrity": "https://api.felpra.ai/ledger",
            "sla_history": "https://api.felpra.ai/sla",
            "privacy": "https://api.felpra.ai/privacy",
            "pricing": "https://api.felpra.ai/pricing",
        },
        "disclaimer": DISCLAIMER_SHORT_EN,  # [2026-10-18 첫접촉 §2-5] 운영 메타 — 짧은 disclaimer 만
    })

# ---------------------------------------------------------------------------
# AX: Tool Dependency Meta (AI가 호출 순서를 판단할 수 있도록)
# ---------------------------------------------------------------------------

TOOL_META = {
    "version": "1.0",
    "tool_chains": {
        "quick_analysis": {
            "name": "빠른 시장 분석",
            "description": "시장 현황을 최소 호출로 파악하는 체인",
            "steps": [
                {"order": 1, "call": "market://all/summary", "type": "resource", "purpose": "3개 시장 현황 한눈에"},
                {"order": 2, "call": "market://indicators/context", "type": "resource", "purpose": "시장 심리+레짐 지표"},
                {"order": 3, "call": "market://global/summary", "type": "resource", "purpose": "매크로 레짐 확인"},
            ],
        },
        "deep_analysis": {
            "name": "심층 시장 분석",
            "description": "특정 시장의 내부+외부+시그널을 종합 분석하는 체인",
            "steps": [
                {"order": 1, "call": "market://{market_id}/unified", "type": "resource", "purpose": "통합 컨텍스트"},
                {"order": 2, "call": "market://{market_id}/signals/summary", "type": "resource", "purpose": "시그널 현황"},
                {"order": 3, "call": "market://{market_id}/signals/roles", "type": "resource", "purpose": "역할별 시그널"},
                {"order": 4, "call": "market://{market_id}/derived/all", "type": "resource", "purpose": "파생 시그널 5종"},
                {"order": 5, "call": "get_positions", "type": "tool", "args": {"market_id": "{market_id}"}, "purpose": "포지션 확인"},
            ],
        },
        "portfolio_check": {
            "name": "포트폴리오 점검",
            "description": "보유 포지션과 거래 성과를 점검하는 체인",
            "steps": [
                {"order": 1, "call": "market://all/summary", "type": "resource", "purpose": "전체 시장 현황"},
                {"order": 2, "call": "get_positions", "type": "tool", "args": {"market_id": "{market_id}"}, "purpose": "전체 포지션 조회"},
                {"order": 3, "call": "get_positions", "type": "tool", "args": {"market_id": "{market_id}", "pnl": "loss"}, "purpose": "손실 포지션 점검"},
                {"order": 4, "call": "get_strategy_distribution", "type": "tool", "args": {"market_id": "{market_id}"}, "purpose": "전략 다각화 점검"},
                {"order": 5, "call": "analyze_trades", "type": "tool", "args": {"market_id": "{market_id}", "days": 7}, "purpose": "최근 7일 거래 분석"},
            ],
        },
        "symbol_deep_dive": {
            "name": "종목 심층 분석",
            "description": "특정 종목의 시그널+포지션+외부맥락을 종합 분석하는 체인",
            "steps": [
                {"order": 1, "call": "market://{market_id}/unified/symbol/{symbol}", "type": "resource", "purpose": "종목 통합 컨텍스트"},
                {"order": 2, "call": "explain_decision", "type": "tool", "args": {"market_id": "{market_id}", "symbol": "{symbol}", "include": ["roles"]}, "purpose": "역할별 시그널"},
                {"order": 3, "call": "explain_decision", "type": "tool", "args": {"market_id": "{market_id}", "symbol": "{symbol}", "include": ["history", "feedback"]}, "purpose": "시그널 상세+이력"},
                {"order": 4, "call": "get_position_detail", "type": "tool", "args": {"market_id": "{market_id}", "coin": "{symbol}"}, "purpose": "포지션 상세"},
            ],
        },
        # [2026-10-15] 엔티티 컨텍스트 — 시장→그룹→종목 연결을 근거·gaps 와 함께 한 호출씩 (req_mcp_entity_context)
        "entity_context": {
            "name": "엔티티 연결 컨텍스트",
            "description": "시장·그룹·종목 중 질문 대상 하나로 시작해 연결(근거·표본 수·검증 상태)과 빈 구간(gaps)을 받는 체인",
            "steps": [
                {"order": 1, "call": "get_market_context", "type": "tool", "args": {"market": "{market_id}"}, "purpose": "시장 구조 국면·거시 가설·그룹"},
                {"order": 2, "call": "get_group_context", "type": "tool", "args": {"group": "{group_id}", "market_id": "{market_id}"}, "purpose": "그룹 상태·멤버·동행 그룹"},
                {"order": 3, "call": "get_symbol_context", "type": "tool", "args": {"symbol": "{symbol}", "market_id": "{market_id}"}, "purpose": "종목 상태·소속 그룹·lead-lag·뉴스"},
                {"order": 4, "call": "get_macro_context", "type": "tool", "args": {"macro": "{category}"}, "purpose": "거시 카테고리 상태·거시 간 lead-lag·시장 가설·앞서는 종목·주제 뉴스"},
                {"order": 5, "call": "get_news_context", "type": "tool", "args": {"news": "{news_id_or_keyword}"}, "purpose": "뉴스 1건 또는 키워드의 시장·종목·주제 태그와 클러스터"},
            ],
        },
    },
    "dependency_graph": {
        "market://global/summary": {"requires": [], "recommended": [], "next": ["market://global/category/{category}", "market://{market_id}/unified"]},
        "market://global/category/{category}": {"requires": [], "recommended": ["market://global/summary"], "next": ["market://derived/cross-decoupling"]},
        "market://{market_id}/status": {"requires": [], "recommended": [], "next": ["get_positions", "market://{market_id}/signals/summary"]},
        "market://all/summary": {"requires": [], "recommended": [], "next": ["market://{market_id}/status", "market://unified/cross-market"]},
        "market://{market_id}/signals/summary": {"requires": [], "recommended": [], "next": ["get_signals", "market://{market_id}/signals/roles"]},
        "market://{market_id}/unified": {"requires": [], "recommended": [], "next": ["market://{market_id}/unified/symbol/{symbol}", "get_signals"], "note": "내부+외부+교차시장을 한번에 반환. 개별 resource 3-4개 호출 대체."},
        "market://unified/cross-market": {"requires": [], "recommended": ["market://global/summary"], "next": ["market://derived/cross-decoupling"]},
        "get_positions": {"requires": [], "recommended": ["market://{market_id}/status"], "next": ["get_position_detail", "get_strategy_distribution"]},
        "get_signals": {"requires": [], "recommended": ["market://{market_id}/signals/summary"], "next": ["explain_decision"]},
        "explain_decision": {"requires": [], "recommended": ["get_signals"], "next": ["market://{market_id}/unified/symbol/{symbol}"],
                             "note": "include=[\"history\",\"feedback\"] 시그널 상세·이력, include=[\"roles\"] 역할별 분석"},
        "get_trade_history": {"requires": [], "recommended": [], "next": ["analyze_trades"]},
        "analyze_trades": {"requires": [], "recommended": ["get_trade_history"], "next": ["market://{market_id}/signals/feedback"]},
        "get_decisions": {"requires": [], "recommended": ["market://{market_id}/status"], "next": ["get_trade_history", "get_signals"]},
        "get_market_context": {"requires": [], "recommended": [], "next": ["get_group_context"]},
        "get_group_context": {"requires": [], "recommended": [], "next": ["get_symbol_context", "get_market_context"]},
        "get_symbol_context": {"requires": [], "recommended": [], "next": ["get_group_context", "explain_decision"]},
        "get_macro_context": {"requires": [], "recommended": [], "next": ["get_market_context", "get_symbol_context"]},
        "get_news_context": {"requires": [], "recommended": [], "next": ["get_symbol_context", "get_market_context", "get_macro_context"]},
    },
    "usage_hint": {
        "start_here": "market://all/summary 또는 market://indicators/context 에서 시작하세요.",
        "unified_vs_individual": "market://{market_id}/unified는 내부+외부+교차시장을 한번에 반환하지만 캐시 TTL이 120초로 짧고 컴포넌트별 갱신 주기가 다릅니다. 정밀 분석이 필요하면 개별 resource를 직접 호출하세요.",
        "signal_depth": "시그널 분석 깊이: signals/summary(시장 전체) → get_signals(종목 필터) → explain_decision(종목 판단 근거, include 로 이력·역할별 분석)",
    },
}


@mcp.resource("market://meta/pg-pool")
def pg_pool_stats_resource() -> str:
    """
    [역할] MCP 프로세스의 psycopg ConnectionPool 통계 (스키마별 in-use/avail/waiter).
    [호출 시점] 풀 고갈 의심 시. waiter>0 가 연속되면 pool 크기 or 쿼리 지연 문제.
    [출력 스키마] pools{schema→{pool_size,available,requests_queued,requests_waiting,...}}.
    [티어] internal 전용(2026-11-02 노출 표면 P0 — 내부 스키마 이름·실시간 부하는 정찰 정보다). mcps/tier_registry.py
    """
    try:
        from felpra_trading_mcp.shared.db.pg_pool import stats as pool_stats
        from felpra_trading_mcp.compliance import DISCLAIMER_SHORT_EN
        return to_resource_text({
            "pools": pool_stats(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "disclaimer": DISCLAIMER_SHORT_EN,  # [2026-10-18 첫접촉 §2-5] 운영 메타 — 짧은 disclaimer 만
        })
    except Exception:
        # [2026-11-02] 종전엔 예외 원문(str(e))을 disclaimer 없이 응답에 실었다 — 원문은 로그로만.
        logger.error("meta/pg-pool 통계 조회 실패", exc_info=True)
        return to_resource_text(mcp_error(MCPErrorCode.INTERNAL_ERROR, "pool statistics unavailable"))


@mcp.resource("market://meta/tool-chains")
def get_tool_chains_meta() -> str:
    """
    [역할] 도구/리소스 의존관계, 호출 체인 예시, 사용 가이드를 반환합니다.
    [호출 시점] 어떤 도구를 어떤 순서로 호출해야 하는지 안내 필요 시. 세션 시작 시 한 번 호출.
    [선행 조건] 없음.
    [후속 단계] usage_hint.start_here에 명시된 Resource부터 시작.
    [주의] 메타 정보이므로 실시간 데이터가 아닙니다.
    [출력 스키마] version(str), tool_chains{chain_id→{name,description,steps[{order,call,type,purpose}]}}, dependency_graph{uri→{requires,recommended,next,note}}, usage_hint{start_here,unified_vs_individual,signal_depth}.
    """
    from felpra_trading_mcp.compliance import DISCLAIMER_SHORT_EN
    from felpra_trading_mcp.tier_registry import current_caller_tier
    # [2026-10-18 첫접촉 §2-5] 운영 메타 — 짧은 disclaimer 만(상수 TOOL_META 는 복사본에 붙인다)
    # [2026-11-02 노출 표면 P1] 호출자 티어가 볼 수 없는 단계·의존 항목은 뺀다
    return to_resource_text({**tool_chains_for_tier(TOOL_META, current_caller_tier()),
                             "disclaimer": DISCLAIMER_SHORT_EN})


def tool_chains_for_tier(meta: Dict[str, Any], tier: str) -> Dict[str, Any]:
    """TOOL_META 의 티어 보기 — 볼 수 없는 tool·resource 단계와 의존 항목을 빼고, 단계가 2개 미만인 체인은 뺀다.

    internal 은 그대로. 별칭 이름이 남아 있으면 새 이름(+인자)으로 바꾼다.
    """
    if tier == "internal":
        return dict(meta)
    from felpra_trading_mcp.tier_registry import TOOL_ALIASES, is_classified_tool, resolve_tool, resource_visible, tool_visible

    def _visible(ref: str) -> bool:
        if ref.startswith("market://"):
            return resource_visible(ref, tier)
        return tool_visible(resolve_tool(ref), tier) if is_classified_tool(ref) else False

    chains: Dict[str, Any] = {}
    for cid, chain in (meta.get("tool_chains") or {}).items():
        steps = []
        for st in chain.get("steps") or []:
            st = dict(st)
            call = str(st.get("call") or "")
            if call in TOOL_ALIASES:
                a = TOOL_ALIASES[call]
                st["call"] = a["use"]
                st["args"] = {**(st.get("args") or {}), **a["args"]}
            if not _visible(str(st["call"])):
                continue
            steps.append({**st, "order": len(steps) + 1})
        if len(steps) >= 2:
            chains[cid] = {**chain, "steps": steps}
    graph: Dict[str, Any] = {}
    for key, node in (meta.get("dependency_graph") or {}).items():
        if not _visible(key):
            continue
        graph[key] = {k: ([resolve_tool(x) for x in v if _visible(x)] if isinstance(v, list) else v)
                      for k, v in node.items()}
    return {**meta, "tool_chains": chains, "dependency_graph": graph}


@mcp.resource("market://meta/discovery")
async def discovery_manifest() -> str:
    """
    [역할] 전체 Resource(static+template)와 Tool 카탈로그 + FELPRA positioning 을 한 번에 반환.
           카탈로그는 등록된 tool/resource 의 introspection 결과로 동적 생성되어
           시스템이 진화해도 항상 최신. data_freshness 는 PG 실측값.
    [호출 시점] 세션 시작 시 한 번. Tool/Resource 탐색 출발점이며
                 거대 AI 가 FELPRA 를 언제 쓸지 판단하는 기초 자료로 쓴다.
    [선행 조건] 없음.
    [후속 단계] specialist_domains 와 manifest.tools_by_category 보고 목적에 맞는 tool 선택,
                 또는 market://meta/tool-chains 의 호출 체인 예시에서 선택.
    [출력 스키마] version, generated_at, positioning{specialist_domains,trust_principles,
                 what_we_do_NOT_provide,philosophy}, catalog{tools_by_category,static_resources,
                 template_resources,counts}, data_freshness{label→{status,lag_seconds,last_ts,
                 source,ts_basis,stale_after_seconds}},
                 market_ids[], common_categories[], notes.
    """
    from datetime import datetime, timezone
    from felpra_trading_mcp.discovery_helpers import (
        introspect_catalog,
        data_freshness_snapshot,
        positioning_block,
    )

    catalog = await introspect_catalog(mcp)
    freshness = data_freshness_snapshot()

    manifest = {
        "version": "2.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "positioning": positioning_block(),
        "catalog": {
            # [2026-11-02 노출 표면 P1] 안내 순서 — core 먼저, 그다음 verify (호출자 티어가 보는 묶음만)
            "tool_groups": catalog.get("tool_groups") or {},
            "tools_by_category": catalog["tools_by_category"],
            "static_resources": catalog["static_resources"],
            "template_resources": catalog["template_resources"],
            "counts": {
                "tools": catalog["tools_count"],
                "resources": catalog["resources_count"],
                "templates": catalog["templates_count"],
            },
        },
        "data_freshness": freshness,
        "market_ids": ["crypto", "coin", "kr_stock", "kr", "us_stock", "us"],
        "common_categories": [
            "bonds", "commodities", "forex", "vix",
            "credit", "liquidity", "inflation", "energy",
        ],
        "notes": {
            "start_point": "market://meta/tool-chains 의 호출 체인 예시에서 고르거나, catalog.tools_by_category 에서 직접 선택.",
            "templates_hint": "template_resources[*].example 필드를 그대로 붙여 쓰면 즉시 호출 가능.",
            "trust_for_AX": "B2AI credibility 검증용 전용 체인: trust_layer_B_macro → A_leading → E_edge.",
            "freshness_policy": (
                "data_freshness.{label}.lag_seconds < stale_after_seconds 이면 status=ok "
                "(임계는 label 별 — ts_basis 가 bucket_start 인 label 은 기간 시작 시각이라 "
                "정상이어도 lag 가 기간 길이만큼 커진다). "
                "stale 이면 해당 카테고리 응답에 추가 지연이 있을 수 있음."
            ),
            "introspection_note": (
                "catalog 는 부팅 시 hardcoded 가 아니라 등록된 tool/resource introspection. "
                "tool 추가/제거 시 자동 반영."
            ),
        },
    }
    return to_resource_text(manifest)


# ---------------------------------------------------------------------------
# Resource 및 Tool 등록 (별도 모듈에서 import)
# ---------------------------------------------------------------------------

def register_all_resources():
    """모든 Resource 등록"""
    from felpra_trading_mcp.resources import (
        register_global_regime_resources,
        register_market_status_resources,
        register_market_structure_resources,
        register_indicator_resources,
        register_signal_resources,
        register_external_context_resources,
        register_unified_context_resources,
        register_derived_signals_resources,
    )

    register_global_regime_resources(mcp, cache)
    register_market_status_resources(mcp, cache)
    register_market_structure_resources(mcp, cache)
    register_indicator_resources(mcp, cache)
    register_signal_resources(mcp, cache)
    register_external_context_resources(mcp, cache)
    register_unified_context_resources(mcp, cache)
    register_derived_signals_resources(mcp, cache)

    logger.info("✅ All Resources registered")

def register_all_tools():
    """모든 Tool 등록"""
    from felpra_trading_mcp.tools import (
        register_trade_history_tools,
        register_position_tools,
        register_decision_tools,
        register_signal_tools,
        register_trust_layer_tools,
        register_layer_correlation_tools,
    )
    from felpra_trading_mcp.tools.daily_brief import register_daily_brief_tool
    from felpra_trading_mcp.tools.prediction_ledger import register_prediction_ledger_tools
    from felpra_trading_mcp.tools.bulk_export import register_bulk_export_tools
    from felpra_trading_mcp.tools.search_fetch import register_search_fetch_tools
    # [2026-07-20 RCA T5] confidence 캘리브레이션 (reliability diagram)
    from felpra_trading_mcp.tools.signal_calibration import register_signal_calibration_tools
    # [2026-07-23 R3] 트랙레코드 성과 지표 — 블로그·외부 공용 단일 계산 경로 (A안)
    from felpra_trading_mcp.tools.performance_metrics import register_performance_metrics_tools
    # [2026-10-15] 엔티티 컨텍스트 1차 묶음 (get_symbol/group/market_context) — req_mcp_entity_context Stage A
    from felpra_trading_mcp.tools.entity_context import register_entity_context_tools

    register_trade_history_tools(mcp, cache)
    register_position_tools(mcp, cache)
    register_decision_tools(mcp, cache)
    register_signal_tools(mcp, cache)
    register_trust_layer_tools(mcp, cache)
    register_layer_correlation_tools(mcp, cache)
    register_daily_brief_tool(mcp, cache)
    register_prediction_ledger_tools(mcp, cache)
    register_bulk_export_tools(mcp, cache)
    register_search_fetch_tools(mcp, cache)
    register_signal_calibration_tools(mcp, cache)
    register_performance_metrics_tools(mcp, cache)
    register_entity_context_tools(mcp, cache)
    # [2026-10-28 첫접촉 1-b 항목 10] get_system_card — 첫 호출용 한 장(정체성·커버리지·신선도·실측 트랙레코드·약점)
    from felpra_trading_mcp.tools.system_card import register_system_card_tools
    register_system_card_tools(mcp, cache)

    # [2026-10-08 OAuth P3a] 보호 시험 tool — MCP_OAUTH_MODE=on 일 때만(그 외 tools/list 42 불변 — 10-15 엔티티 컨텍스트 3종 추가 후).
    from felpra_trading_mcp.auth_principal import OAUTH_MODE as _OAUTH_MODE
    if _OAUTH_MODE == "on":
        from felpra_trading_mcp.tools.account_tools import register_account_tools
        register_account_tools(mcp, cache)

    logger.info("✅ All Tools registered")

# ---------------------------------------------------------------------------
# 서버 실행
# ---------------------------------------------------------------------------

def create_app():
    """FastMCP 앱 생성 및 초기화"""
    logger.info(f"🚀 MarketMCP Server initializing...")
    logger.info(f"   Project Root: {PROJECT_ROOT}")
    logger.info(f"   Host: {MCP_SERVER_HOST}:{MCP_SERVER_PORT}")

    # Resource/Tool 등록
    register_all_resources()
    register_all_tools()

    # [2026-09-23 PROMPT-001] prompts capability 는 FastMCP 가 **무조건 광고**하는데
    # 등록이 0건이라 "있다고 해놓고 없는" 상태였다. 진입점 prompt 를 실제로 등록해
    # 광고와 실물을 일치시킨다.
    try:
        from felpra_trading_mcp.prompts import install as _install_prompts
        _install_prompts(mcp)
    except Exception:
        logger.error("PROMPT-001 prompts 등록 실패", exc_info=True)

    # 공개 /health, /status, /metrics endpoint —
    # cloudflared 2025.8.1 local config path 회귀 우회 (api/routers/health.py 와 동일 응답).
    try:
        from felpra_trading_mcp.health_route import register_health_routes
        register_health_routes(mcp)
    except Exception as e:
        logger.warning(f"   Health routes 등록 실패 (서버는 계속 실행): {e}")

    # [2026-11-18] SEP-2127 서버 카드(/mcp/server-card) + AI Catalog(/.well-known/ai-catalog.json).
    #   실패해도 MCP 본체는 뜬다(발견 문서 때문에 서비스 전체를 내리지 않는다 — 명시적 사유) · 대신 ERROR 로 남기고,
    #   배포 전 점검(test_mcp_server_card, scripts/mcp_preflight.sh)이 같은 실패를 재시작 전에 막는다.
    try:
        from felpra_trading_mcp.server_card import register_server_card_routes
        register_server_card_routes(mcp)
    except Exception:
        logger.error("[server-card] 발견 문서 라우트 등록 실패 — 카드 없이 계속 실행", exc_info=True)

    # [2026-10-07 OAuth P2] 인가 서버 라우트 — MCP_OAUTH_AS=on 일 때만(기본 off = 등록 0, 종전과 동일).
    #   켜기 전 선행: AS 쓰기 롤 권한(G2) · 처리방침 갱신(G3). PRM 은 여기서 내지 않는다(설계 D4).
    if os.getenv("MCP_OAUTH_AS", "off").strip().lower() == "on":
        try:
            from felpra_trading_mcp.oauth_as import register_oauth_as
            register_oauth_as(mcp)
        except Exception:
            logger.error("[OAUTH] 인가 서버 라우트 등록 실패 — AS 없이 계속 실행", exc_info=True)

    return mcp

# ── B2AI 수요 원장 (2026-07-08) ──────────────────────────────────────────
# tools/call arguments 중 저장 허용 키 (화이트리스트 외 전부 폐기 — 원문 저장 금지).
# "거대 AI가 어떤 심볼/시장/기간을 묻는가"의 유일한 원천. append-only 라 소급 불가.
_ARGS_WHITELIST = (
    "symbol", "coin", "market", "market_id", "interval", "category",
    "days", "hours", "limit", "group_id", "event_type", "source_category",
    "target_market", "query", "cursor", "strategy_id", "month", "role",
)


def _summarize_args(arguments) -> str | None:
    """tools/call arguments → 화이트리스트 요약 JSON 문자열 (최대 8키, 값 60자).

    [2026-10-06 R6 — 사용자 결정: 화이트리스트 유지] 반환값의 의미:
      - '{}'   : 인자 없이 호출 (종전엔 NULL 이라 "미기록" 과 구분되지 않았다)
      - JSON   : 화이트리스트 키 요약
      - None   : 인자는 있으나 화이트리스트 키가 없음 (값을 남기지 않는다)
    ⚠️ 화이트리스트 확장은 landing/privacy.html 고지 갱신과 짝이다 — 고지 없이 넓히지 말 것.
    """
    from felpra_trading_mcp.analytics import _ARGS_SUMMARY_MAX
    if arguments is None or (isinstance(arguments, dict) and not arguments):
        return "{}"
    if not isinstance(arguments, dict):
        return None
    import json as _json
    picked = {}
    for k in _ARGS_WHITELIST:
        if k in arguments and arguments[k] is not None:
            picked[k] = str(arguments[k])[:60]
            if len(picked) >= 8:
                break
    if not picked:
        return None
    try:
        out = _json.dumps(picked, ensure_ascii=False)
        # 문자열 절단은 JSON 을 깨뜨려 소비자(admin demand·Mac mini)가 행을 버린다 → 키 단위로 줄인다.
        while len(out) > _ARGS_SUMMARY_MAX and picked:
            picked.popitem()
            out = _json.dumps(picked, ensure_ascii=False)
        return out if picked else None
    except Exception:
        return None


# 프로토콜 세션 내 호출 순서 카운터 (bounded — 오래된 세션부터 축출)
_SESSION_SEQ: dict[str, int] = {}
_SESSION_SEQ_LOCK = threading.Lock()
_SESSION_SEQ_MAX = 4096


def _next_session_seq(mcp_session_id: str | None) -> int | None:
    if not mcp_session_id:
        return None
    with _SESSION_SEQ_LOCK:
        if mcp_session_id not in _SESSION_SEQ and len(_SESSION_SEQ) >= _SESSION_SEQ_MAX:
            # 삽입 순서 = 오래된 순 (py3.7+ dict) — 앞에서 1/4 축출
            for k in list(_SESSION_SEQ.keys())[: _SESSION_SEQ_MAX // 4]:
                _SESSION_SEQ.pop(k, None)
        _SESSION_SEQ[mcp_session_id] = _SESSION_SEQ.get(mcp_session_id, 0) + 1
        return _SESSION_SEQ[mcp_session_id]


# ── 프로토콜 실패 관측 (2026-10-06, Mac mini 요청서 R1~R4) ─────────────────
# 종전엔 HTTP 4xx 실패 행의 error_code 가 99.6% NULL 이었다 — 미들웨어가 tool
# envelope 오류만 회수하고 트랜스포트가 낸 거절 사유는 버렸기 때문이다.
# 2026-10-06 재현(127.0.0.1 경유, 원장 미기록):
#   Accept: */*                     → 406 / -32600 "Not Acceptable"
#   MCP-Protocol-Version: 2026-07-28 → 400 / -32600 "Unsupported protocol version"
#   Content-Type 누락                → 400 / (평문) "Invalid Content-Type header"
#   잘못된 JSON·빈 본문              → 400 / -32700
#   JSON 배열(batch)                 → 400 / -32602
#   server/discover                  → **200** / -32602  ← HTTP 만 보면 성공으로 보인다

# 이 크기 이하의 성공 응답만 본문을 열어본다 — JSON-RPC 오류·tool isError 는 작다.
# tools/list(수십 KB)·대형 tool 응답은 열지 않는다(관측이 응답 경로를 무겁게 하면 안 됨).
_PEEK_MAX_BYTES = 16384


from felpra_trading_mcp.analytics import api_key_client_id as _api_key_client_id  # noqa: E402
from felpra_trading_mcp.analytics import classify_traffic as _classify_traffic_for_capture  # noqa: E402
from felpra_trading_mcp import response_capture as _rc  # noqa: E402  [2026-11-04 재현 로깅 2단계]

_INPUT_VALUE_RE = None


def _scrub_detail(msg: str | None) -> str | None:
    """오류 메시지에서 호출자 입력값 에코(pydantic input_value=...)를 가린다.

    error_detail 은 결과 메타데이터이지 요청 페이로드 보관소가 아니다
    (landing/privacy.html §1·§3).
    """
    global _INPUT_VALUE_RE
    if not msg:
        return None
    import re
    if _INPUT_VALUE_RE is None:
        _INPUT_VALUE_RE = re.compile(r"input_value=('[^']*'|\"[^\"]*\"|[^,\]\s]+)")
    return _INPUT_VALUE_RE.sub("input_value=<redacted>", msg)


def _jsonrpc_outcome(body: bytes) -> tuple[int | None, str | None, bool]:
    """응답 본문 → (JSON-RPC error.code, 메시지, tool isError 여부).

    json_response 모드(현행)는 순수 JSON 이고, SSE 모드면 마지막 data: 프레임을 본다.
    본문이 JSON 이 아니면(예: 'Invalid Content-Type header') 평문을 메시지로 돌려준다.
    """
    import json as _json
    text = body.decode("utf-8", "replace").strip() if body else ""
    if not text:
        return None, None, False
    if text.startswith(("event:", "data:")):
        frames = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
        text = frames[-1] if frames else ""
    try:
        obj = _json.loads(text)
    except ValueError:
        return None, text[:300], False
    if not isinstance(obj, dict):
        return None, None, False
    err = obj.get("error")
    if isinstance(err, dict):
        code = err.get("code")
        return (code if isinstance(code, int) else None), str(err.get("message") or "")[:300], False
    res = obj.get("result")
    if isinstance(res, dict) and res.get("isError") is True:
        msg = ""
        for c in res.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "text":
                msg = str(c.get("text") or "")
                break
        return None, msg[:300], True
    return None, None, False


def _body_request_id(body: bytes) -> str | None:
    """[2026-11-03 재현 로깅 1단계] 응답 본문 → 클라이언트가 받은 최상위 request_id (없으면 None).

    tools/call 은 result.structuredContent 또는 result.content[0].text(JSON), resources/read 는
    result.contents[0].text(JSON) 의 최상위 키만 본다. 중첩 섹션의 id 는 보지 않는다.
    """
    import json as _json
    text = body.decode("utf-8", "replace").strip() if body else ""
    if text.startswith(("event:", "data:")):
        frames = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
        text = frames[-1] if frames else ""
    try:
        obj = _json.loads(text) if text else None
    except ValueError:
        return None
    res = obj.get("result") if isinstance(obj, dict) else None
    if not isinstance(res, dict):
        return None
    candidates = [res.get("structuredContent")]
    for key in ("content", "contents"):
        blocks = res.get(key)
        if isinstance(blocks, list) and blocks and isinstance(blocks[0], dict):
            candidates.append(blocks[0].get("text"))
    for c in candidates:
        if isinstance(c, str):
            try:
                c = _json.loads(c)
            except ValueError:
                continue
        if isinstance(c, dict) and isinstance(c.get("request_id"), str) and c["request_id"]:
            return c["request_id"]
    return None


def _failure_cause(http_status: int, rpc_code: int | None, msg: str | None) -> str:
    """실패 원인 코드. 메시지 판별이 우선이고, 판별 불가면 http_<status>/rpc_<code>."""
    m = (msg or "").lower()
    if "protocol version" in m:
        return "protocol_version_unsupported"
    if http_status == 406 or "not acceptable" in m:
        return "not_acceptable"
    if "content-type" in m:
        return "invalid_content_type"
    # HTTP 상태로 원인이 확정되는 경우는 RPC 코드보다 먼저 본다 — 트랜스포트가 405·404 에도
    # -32600 을 붙여 보내므로, 순서가 뒤면 HEAD 405 가 'invalid_request' 로 뭉개진다(10-07 실측 23건).
    if http_status == 405:
        return "method_not_allowed"
    if http_status == 404 and "session" in m:
        return "session_not_found"
    # [2026-10-07] MCP 2026-07-28 (mcp SDK 2.x / fastmcp 4) 신규 코드 — 2.14 에서는 나오지 않는다(기존 분류 불변).
    #   -32022 UNSUPPORTED_PROTOCOL_VERSION / -32020 HEADER_MISMATCH(Mcp-Method·Mcp-Name 헤더 ≠ 본문) /
    #   -32021 MISSING_REQUIRED_CLIENT_CAPABILITY. 매핑이 없으면 -32020 은 'http_400' 으로 뭉개진다(스테이징 실측).
    if rpc_code == -32022:
        return "protocol_version_unsupported"
    if rpc_code == -32020:
        return "routing_header_mismatch"
    if rpc_code == -32021:
        return "client_capability_missing"
    # 4.x 는 미지원·2026 버전 헤더를 단 요청에 _meta 봉투(protocolVersion·clientCapabilities)를 요구하며
    # -32602 로 거절한다. 그대로 두면 'invalid_params'(도구 인자 오류)와 섞인다 — 원인이 다르다.
    if rpc_code == -32602 and "params._meta" in m:
        return "protocol_envelope_missing"
    if rpc_code == -32700:
        return "parse_error"
    if rpc_code == -32601:
        return "method_not_found"
    if rpc_code == -32602:
        return "invalid_params"
    if rpc_code == -32600:
        return "invalid_request"
    if http_status >= 400:
        return f"http_{http_status}"
    return f"rpc_{rpc_code}" if rpc_code is not None else "unclassified"


def _identity_for_log(identity: str, api_key: str, client_id: str | None) -> str:
    """레이트리밋 로그용 식별자 — API 키 원문(앞부분 포함)을 로그에 남기지 않는다.

    키 식별자면 키 지문(`client_id`, sha256 앞 16자), 계정(`acct:…`)은 그대로,
    IP 는 가린다([2026-11-10] `mcps/log_privacy.py` — 원 IP 는 원장 90일에만).
    """
    if api_key and identity == api_key:
        return f"key:{client_id or '?'}"
    if _is_ip(identity):
        return mask_ip(identity)
    return identity


def _create_rate_limit_middleware():
    """Rate limiting ASGI middleware for external API access (tier-aware)."""
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    from felpra_trading_mcp.onboarding import resolve_path_label, resolve_ref
    from felpra_trading_mcp.server_card import GATED_EXTRA_PATHS as _GATED_EXTRA_PATHS, LEDGER_NAMES as _DISCOVERY_LEDGER_NAMES
    from felpra_trading_mcp.rate_limiter import bucket_for, rate_limit_error_body
    from felpra_trading_mcp.caller import rate_key_for_ip
    from felpra_trading_mcp.tier_registry import SCOPE_NO_UPSELL_KEY, SCOPE_TIER_KEY, no_upsell_for
    from felpra_trading_mcp.compliance import DISCLAIMER_SHORT_EN as _DISCLAIMER_SHORT  # 403·429·503 본문용

    from felpra_trading_mcp.auth_principal import (
        OAUTH_MODE,
        build_auth_failed_401,
        build_oauth_401,
        classify_credential,
        legacy_api_key,
        note_shadow_divergence,
        protected_tools,
        resolve_oauth_token,
        shadow_divergence,
    )

    def _set_rate_limit_headers(response, tier_name: str, info: dict) -> None:
        """X-RateLimit-* 표준 헤더 + 트랜스포트가 헤더를 stripping 하는 케이스 대비
        body 변조 없이 외부에서 식별 가능한 헤더를 일관되게 박는다."""
        response.headers["X-RateLimit-Tier"] = tier_name
        response.headers["X-RateLimit-Daily-Limit"] = str(info.get("daily_limit", 0))
        response.headers["X-RateLimit-Daily-Remaining"] = str(info.get("remaining_daily", 0))
        response.headers["X-RateLimit-Minute-Remaining"] = str(info.get("remaining_minute", 0))

    class RateLimitMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            # [2026-10-26 SEC] request.url.path 는 Host 헤더로 재구성된다(Starlette<1.0.1 BadHost,
            # CVE-2026-48710) — 라우터가 실제로 매칭하는 scope["path"] 로 게이트해야 인증/티어 우회가 불가.
            # [2026-11-18] `/mcp` 밖이지만 게이트에 넣는 경로(정확 일치) = 레거시 서버 카드 — 분당 한도 + 원장(mcps/server_card.py)
            _gate_path = request.scope.get("path", "")
            if not (_gate_path.startswith("/mcp") or _gate_path in _GATED_EXTRA_PATHS):
                return await call_next(request)

            # Cloudflare sends CF-Connecting-IP
            ip = (
                request.headers.get("cf-connecting-ip")
                or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                or (request.client.host if request.client else "local")
            )

            # Phase 1: AI Agent Behavior Analytics — capture user-agent
            user_agent = request.headers.get("user-agent", "")
            # [2026-10-06 R2] 406(Accept)·400(미지원 버전) 실패를 가르는 1차 사실
            protocol_version = request.headers.get("mcp-protocol-version") or None
            accept_header = request.headers.get("accept") or None

            # Skip rate limiting + analytics for localhost (internal services).
            # MCP_TRUSTED_IP_PREFIXES (comma-separated) extends the trust list to
            # docker-compose bridge peers (e.g. "172.20.,172.21."), so admin/engine
            # containers calling MCP via service DNS aren't downgraded to free tier.
            # 단, 헤더는 박아준다 — internal 호출도 캐시/디버깅 용도로 식별 가능해야 한다.
            # [2026-11-02 노출 표면 P1] 호출자 티어를 scope state 에 싣는다 — FastMCP 쪽 목록 필터·호출 게이트가
            #   get_http_request() 로 같은 scope 를 다시 읽는다(mcps/tier_registry.py current_caller_tier).
            _state = request.scope.setdefault("state", {})
            if ip in ("127.0.0.1", "::1", "local"):
                _state[SCOPE_TIER_KEY] = "internal"
                response = await call_next(request)
                _set_rate_limit_headers(response, "internal", {"daily_limit": 0, "remaining_daily": 0, "remaining_minute": 0})
                return response
            _trusted_prefixes = os.getenv("MCP_TRUSTED_IP_PREFIXES", "")
            if _trusted_prefixes:
                for _p in (p.strip() for p in _trusted_prefixes.split(",")):
                    if _p and ip.startswith(_p):
                        _state[SCOPE_TIER_KEY] = "internal"
                        response = await call_next(request)
                        _set_rate_limit_headers(response, "internal", {"daily_limit": 0, "remaining_daily": 0, "remaining_minute": 0})
                        return response

            # Parse JSON-RPC body for analytics metadata + tier gate.
            # 주의: body 는 한 번만 소진되지만 Starlette 가 내부적으로 캐시하므로
            # downstream FastMCP 핸들러에서 재호출해도 문제없다.
            # [2026-10-06 R4] 인증보다 앞으로 옮겼다 — 401 거절 행도 무엇을 시도했는지 남긴다.
            # 파싱 실패는 'unknown' 한 덩어리 대신 원인별 'unparsed:*' 로 기록한다.
            req_type, req_name = "mcp", f"unparsed:{request.method.lower()}"
            # [2026-07-08] B2AI 수요 원장 필드 — 소급 생성 불가라 지금부터 축적
            args_summary: str | None = None
            client_name: str | None = None
            client_version: str | None = None
            request_bytes: int | None = None
            rpc_id = None  # [2026-10-16] 429 본문 id 반사(req_mcp_onboarding OD4) — 알림·파싱 불가면 None
            mcp_session_id = request.headers.get("mcp-session-id") or None
            # [2026-10-16 OD6] 유입 표시 — 연결 URL ?ref=<id> 를 고정 목록으로 정규화(direct / id / other).
            ref = resolve_ref(request.scope.get("query_string"))
            if request.method == "POST":
                try:
                    import json as _json
                    body = await request.body()
                    request_bytes = len(body)
                    if not body.strip():
                        req_name = "unparsed:empty_body"
                    else:
                        try:
                            payload = _json.loads(body)
                        except ValueError:
                            payload = None
                            req_name = "unparsed:invalid_json"
                        if isinstance(payload, list):
                            req_name = "unparsed:batch"
                        elif payload is not None and not isinstance(payload, dict):
                            req_name = "unparsed:non_object"
                        elif isinstance(payload, dict):
                            rpc_id = payload.get("id")
                            method = payload.get("method")
                            method = method.strip() if isinstance(method, str) else ""
                            params = payload.get("params")
                            params = params if isinstance(params, dict) else {}
                            # [2026-10-07 S1/I2] 2026-07-28 스펙 클라이언트는 initialize 없이 **매 요청**
                            # params._meta["io.modelcontextprotocol/clientInfo"] 로 자기소개한다. 종전엔
                            # initialize 행에만 client_name 이 있어 세션 식별률 77.7%(Mac 실측).
                            # 이미 처리방침 고지 항목(clientInfo)이라 새 수집이 아니다.
                            _meta = params.get("_meta")
                            if isinstance(_meta, dict):
                                _mci = _meta.get("io.modelcontextprotocol/clientInfo")
                                if isinstance(_mci, dict):
                                    client_name = str(_mci.get("name") or "") or None
                                    client_version = str(_mci.get("version") or "") or None
                            if not method:
                                # 서버 요청에 대한 클라이언트 응답(result/error)은 정상 프로토콜이다.
                                req_name = ("unparsed:jsonrpc_response"
                                            if ("result" in payload or "error" in payload)
                                            else "unparsed:no_method")
                            elif method == "resources/read":
                                uri = params.get("uri")
                                req_type = "resource"
                                req_name = uri.strip() if isinstance(uri, str) and uri.strip() else "unparsed:no_uri"
                            elif method == "tools/call":
                                tname = params.get("name")
                                req_type = "tool"
                                req_name = tname.strip() if isinstance(tname, str) and tname.strip() else "unparsed:no_tool_name"
                                args_summary = _summarize_args(params.get("arguments"))
                            else:
                                req_type, req_name = "mcp", method
                                if method == "initialize":
                                    # clientInfo = UA 보다 정확한 클라이언트 신원 (기존엔 폐기됐음)
                                    ci = params.get("clientInfo") or {}
                                    if isinstance(ci, dict):
                                        client_name = str(ci.get("name") or "") or None
                                        client_version = str(ci.get("version") or "") or None
                                    # 헤더가 없으면 협상 요청 버전을 기록 (initialize 는 헤더 이전 단계)
                                    pv = params.get("protocolVersion")
                                    if not protocol_version and isinstance(pv, str):
                                        protocol_version = pv
                except Exception:
                    # 관측 전용 파싱 — 실패해도 요청은 그대로 하위 핸들러로 간다(명시적 사유).
                    req_name = "unparsed:body_read_failed"
            elif request.method in ("GET", "HEAD") and request.scope.get("path") in _DISCOVERY_LEDGER_NAMES:
                # [2026-11-18] 서버 카드 GET 은 성공하면 경로 표시가 붙지 않아 `unparsed:get` 에 묻힌다 → 이름을 준다
                #   (표준 위치 · 레거시 위치를 이름으로 가른다). req_type 은 'mcp' 그대로 = 프로토콜 버킷(일 한도 미소모).
                #   404 시절 수요 = 14일 39건·8 IP(11-14 진단 D9).
                req_name = _DISCOVERY_LEDGER_NAMES[request.scope.get("path")]
            session_seq = _next_session_seq(mcp_session_id)

            # Resolve tier from API key
            # [2026-10-07 OAuth P1] 추출은 현행 규칙(legacy_api_key) 그대로 — 응답 동작 불변.
            #   shadow 모드만 설계 §4-3 접두사 판별을 병행해 차이를 세고, 401 원장 행 주체 칸을 §4-4 로 적는다.
            api_key = legacy_api_key(request.headers)
            _cred = None
            if OAUTH_MODE == "shadow":
                _cred = classify_credential(request.headers)
                _div = shadow_divergence(request.headers, _cred)
                if _div:
                    note_shadow_divergence(_div, ip)
            # [2026-10-08 OAuth P3a] on: OAuth Bearer(`oqzat_`·그 외 비-API키 Bearer)는 토큰 저장소로 검증한다 —
            #   API 키로 조회하지 않는다(그러면 미상 키 401 → 클라이언트 재인가 → 401 루프). X-API-Key 와 함께 와도 OAuth 우선(설계 §4-3).
            _oauth = None
            _oauth_store_down = False
            if OAUTH_MODE == "on":
                _cred = classify_credential(request.headers)
                if _cred.kind in ("oauth", "unknown_bearer"):
                    api_key = ""
                    _ost, _oauth = (resolve_oauth_token(_cred.secret) if _cred.kind == "oauth" else ("invalid", None))
                    if _ost == "invalid":
                        try:
                            analytics_writer.log_request(
                                ip=ip, request_type=req_type, name=req_name, success=False, response_ms=0,
                                error_code="auth_failed", error_detail="http_401: invalid_token",
                                user_agent=user_agent, args_summary=args_summary,
                                client_name=client_name, client_version=client_version,
                                mcp_session_id=mcp_session_id, session_seq=session_seq,
                                http_status=401, protocol_version=protocol_version, accept_header=accept_header,
                                client_id=None, request_bytes=request_bytes, principal_type="oauth", ref=ref,
                            )
                        except Exception:
                            pass  # fire-and-forget
                        return build_oauth_401("invalid_token")
                    _oauth_store_down = _ost == "unavailable"
            _pf = ({"principal_type": "oauth", "oauth_client_id": _oauth.oauth_client_id, "account_id": _oauth.account_id}
                   if _oauth is not None else {})
            # [2026-11-10] 업셀 금지 호출자(ChatGPT·dots — OpenAI 플러그인 디렉터리 규정) 판정을 scope 에 싣는다.
            #   FastMCP 쪽 응답 모양(mcps/tier_middleware.py)이 current_caller_no_upsell() 로 다시 읽는다.
            #   판정 = UA · clientInfo 이름 · OAuth 클라이언트(CIMD URL) 호스트 — mcps/tier_registry.py '업셀 금지 호출자'.
            _no_upsell = (no_upsell_for(user_agent, _oauth.oauth_client_id if _oauth is not None else None)
                          or no_upsell_for(client_name))
            _state[SCOPE_NO_UPSELL_KEY] = _no_upsell
            client_id = _api_key_client_id(api_key)
            tier = "free"
            plan = None  # None = tier 와 같은 이름의 플랜
            if api_key:
                # [2026-09-23 AUTH-001] **키 없음**과 **키가 틀림**을 구분한다.
                # 키 없음 → free 는 정책이다(공개 discovery 단계, 개인 회원 미수용).
                # 그러나 키를 **보냈는데** 해석되지 않으면 종전에는 조용히 free 로
                # 강등돼 200 을 돌려줬다 — 도입자 입장에서 "키 오타 → 원인불명 제한"
                # 이 되고, 오타를 영영 모른다. 이것이 fail-open 이다.
                # (get_tier_for_key 는 미상 키에도 "free" 를 돌려주므로 여기서
                #  키 실재 여부를 직접 확인해야 한다.)
                from felpra_trading_mcp.self_host_auth import KeyStoreUnavailable, lookup_key
                try:
                    _key_status, _info = lookup_key(api_key)
                except KeyStoreUnavailable:
                    # 키 저장소 장애 — 이때는 401 을 주면 안 된다. 서버 사정으로 남의
                    # 유효 키를 거부하는 꼴이라 free 로 통과시킨다. 장애 ERROR 로그는
                    # key_store 가 스로틀해 남긴다(명시적 사유 — 여기서 또 찍으면 장애 중
                    # 요청마다 트레이스백이 쌓인다).
                    # [2026-10-06] 종전엔 get_key_info 가 DB 예외를 삼키고 None 을 돌려줘
                    # 이 분기가 **도달 불가**였다 — PG 장애 순간 유효 pro 키가 401 이었다.
                    # 코드 결함(KeyStoreUnavailable 외 예외)은 잡지 않는다 — 숨기면 안 된다.
                    _key_status, _info = "store_unavailable", None
                if _info is not None:
                    tier = _info.tier
                    # [2026-10-07 S2] 한도는 키의 플랜(api.plans), tier gate 는 계속 tier.
                    plan = _info.effective_plan
                elif _key_status != "store_unavailable":
                    logger.warning("[AUTH-001] API 키 거부 (%s, len=%d, ip=%s)", _key_status, len(api_key), mask_ip(ip))
                    # shadow: Bearer 로 온 비-API키 값은 설계 §4-4 대로 주체 'oauth'·키 지문 NULL (off = None → 현행 파생)
                    _ptype = _cred.ledger_principal_override if _cred is not None else None
                    # [2026-10-06] 종전엔 원장 기록 전에 반환해 키 오류가 원장에 0건이었다.
                    try:
                        analytics_writer.log_request(
                            ip=ip, request_type=req_type, name=req_name,
                            success=False, response_ms=0,
                            error_code="auth_failed", error_detail=f"http_401: {_key_status} API key",
                            user_agent=user_agent, args_summary=args_summary,
                            client_name=client_name, client_version=client_version,
                            mcp_session_id=mcp_session_id, session_seq=session_seq,
                            http_status=401, protocol_version=protocol_version,
                            accept_header=accept_header,
                            client_id=(None if _ptype == "oauth" else client_id),
                            request_bytes=request_bytes, principal_type=_ptype, ref=ref,
                        )
                    except Exception:
                        pass  # fire-and-forget
                    # 본문·헤더는 mcps/auth_principal.py 로 옮겼다 — 바이트 동일(골든 회귀 테스트).
                    return build_auth_failed_401(_key_status)

            if _oauth is not None:
                # 계정 플랜이 한도(api.plans)·tier gate 둘 다의 기준이다(플랜 id = tier 이름 free/pro/internal).
                plan = _oauth.plan
                tier = _oauth.plan if _oauth.plan in ("free", "pro", "internal") else "free"

            # [2026-10-08 OAuth P3a] 보호 도구의 무자격 호출 → 401 + PRM 포인터 = Claude 의 "계정 연결" 트리거(설계 D3 #3).
            #   API 키 보유자는 통과. 토큰 저장소 장애면 401 이 재인가 폭주로 번지므로 503(설계 D3 #10).
            if (OAUTH_MODE == "on" and req_type == "tool" and req_name in protected_tools()
                    and _oauth is None and not api_key):
                if _oauth_store_down:
                    return JSONResponse(status_code=503, headers={"Retry-After": "30"}, content={
                        "error": True, "error_code": "temporarily_unavailable",
                        "reason": "Account verification is temporarily unavailable. Try again shortly.",
                        "retryable": True, "is_investment_advice": False,
                        "data_classification": "research_information_only",
                        # [2026-10-18 첫접촉 §2-4] instructions "every response carries disclaimer" 를 사실로
                        "disclaimer": _DISCLAIMER_SHORT})
                try:
                    analytics_writer.log_request(
                        ip=ip, request_type=req_type, name=req_name, success=False, response_ms=0,
                        error_code="account_required", error_detail="http_401: account required (PRM pointer)",
                        user_agent=user_agent, args_summary=args_summary,
                        client_name=client_name, client_version=client_version,
                        mcp_session_id=mcp_session_id, session_seq=session_seq,
                        http_status=401, protocol_version=protocol_version, accept_header=accept_header,
                        client_id=None, request_bytes=request_bytes, ref=ref,
                    )
                except Exception:
                    pass  # fire-and-forget
                return build_oauth_401(None)

            _state[SCOPE_TIER_KEY] = tier
            # Tier gate — 민감 tool/resource 는 상위 티어만 통과.
            # [2026-11-02] 표에 있는 이름만 여기서 막는다 — 표에 없는 이름(오타·미등록)은 FastMCP 로 넘겨
            #   '없는 도구' 로 답하게 하고, 등록됐는데 표에 없는 것은 tier_middleware 가 fail-closed 로 막는다.
            from felpra_trading_mcp.tier_registry import (check_access, is_classified_resource, is_classified_tool,
                                            tier_blocked_data, tier_blocked_message)
            _classified = ((req_type == "tool" and is_classified_tool(req_name))
                           or (req_type == "resource" and is_classified_resource(req_name)))
            tier_ok, required_tier = check_access(req_type, req_name, tier) if _classified else (True, None)
            if not tier_ok:
                logger.warning(
                    "Tier blocked: %s=%s (caller=%s, required=%s, ip=%s)",
                    req_type, req_name, tier, required_tier, mask_ip(ip),
                )
                try:
                    analytics_writer.log_request(
                        ip=ip, request_type=req_type, name=req_name,
                        success=False, response_ms=0,
                        error_code=f"tier_blocked_{required_tier}",
                        user_agent=user_agent,
                        http_status=403, rpc_error_code=-32001,
                        protocol_version=protocol_version, accept_header=accept_header,
                        client_id=client_id, tier=tier, request_bytes=request_bytes, ref=ref, **_pf,
                    )
                except Exception:
                    pass
                tg_response = JSONResponse(
                    status_code=403,
                    content={
                        "jsonrpc": "2.0",
                        "error": {
                            "code": -32001,
                            # [2026-11-02] 종전 형식 + 업그레이드 안내 한 줄(필요 티어별) — mcps/tier_registry.py
                            "message": tier_blocked_message(req_type, required_tier, tier, upsell=not _no_upsell),
                            "data": {
                                **tier_blocked_data(req_type, req_name, required_tier, tier, upsell=not _no_upsell),
                                "disclaimer": _DISCLAIMER_SHORT,  # [2026-10-18 첫접촉 §2-4]
                            },
                        }
                    },
                )
                _set_rate_limit_headers(tg_response, tier, {"daily_limit": 0, "remaining_daily": 0, "remaining_minute": 0})
                return tg_response

            # Rate limit by API key (if pro) or IP (if free). OAuth = 계정 단위(플랫폼 egress IP 공유 문제 해소 — 설계 D3).
            # [2026-11-15] IP 키는 정규화 — IPv6 는 /64 하나(mcps/caller.rate_key_for_ip, Phase 0 D6)
            identity = (f"acct:{_oauth.account_id}" if _oauth is not None
                        else (api_key if (api_key and tier != "free") else rate_key_for_ip(ip)))
            # [2026-10-16 OD3] 데이터 호출(tools/call·resources/read·prompts/get)만 플랜 한도(일·분)를 쓰고,
            #   프로토콜 왕복(initialize·notifications·*/list·ping·파싱 불가)은 별도 분당 버킷 — 일 한도 불소모.
            _bucket = bucket_for(req_type, req_name)
            if _bucket == "data":
                allowed, info = rate_limiter.check(identity, tier=(plan or tier))
            else:
                allowed, info = rate_limiter.check_protocol(identity, tier=(plan or tier))
            if not allowed:
                # [2026-10-16 진단 X2] 종전 identity[:16] 은 pro 키면 키 앞 16자를 로그에 남겼다 → 키 지문으로.
                logger.warning("Rate limited: %s (tier=%s) — %s/%s",
                               _identity_for_log(identity, api_key, client_id), tier,
                               info.get("bucket"), info.get("limit_type"))
                rl_body = rate_limit_error_body(rpc_id, info)  # disclaimer 는 rate_limiter 가 이미 싣는다(온보딩 OD4)
                _rl_request_id = rl_body["error"]["data"].get("request_id")   # [2026-11-15] 본문·헤더·원장 같은 값
                try:
                    # [2026-10-16] 원래 대상(tool·method 이름)을 남긴다 — 종전 name='rate_limited' 는 무엇이 막혔는지
                    #   지웠다. 구분은 rate_limited=true · error_code='rate_limited'(종전과 같음).
                    analytics_writer.log_request(
                        ip=ip, request_type=req_type, name=req_name,
                        success=False, response_ms=0,
                        error_code="rate_limited", rate_limited=True,
                        error_detail=f"http_429 {info.get('bucket')}/{info.get('limit_type')}",
                        user_agent=user_agent, args_summary=args_summary,
                        client_name=client_name, client_version=client_version,
                        mcp_session_id=mcp_session_id, session_seq=session_seq,
                        http_status=429, rpc_error_code=-32000,
                        protocol_version=protocol_version, accept_header=accept_header,
                        client_id=client_id, tier=tier, request_bytes=request_bytes, ref=ref, **_pf,
                        request_id=_rl_request_id,
                    )
                except Exception:
                    pass
                rl_response = JSONResponse(
                    status_code=429,
                    content=rl_body,
                    headers={"Retry-After": str(rl_body["error"]["data"]["retry_after_sec"]),
                             "X-Request-Id": str(_rl_request_id or ""),
                             "X-RateLimit-Bucket": str(info.get("bucket") or "data")},
                )
                # [2026-11-15] 프로토콜 버킷 429 는 분당 잔여가 0 이다 — 종전엔 데이터 버킷 잔여(예: 100)를 실어
                #   "막혔는데 남았다" 로 읽혔다(Phase 0 D5). 200 응답의 헤더 의미(데이터 버킷 잔여)는 그대로.
                _hdr_info = ({**info, "remaining_minute": 0} if info.get("bucket") == "protocol" else info)
                _set_rate_limit_headers(rl_response, tier, _hdr_info)
                return rl_response

            # Time the request + log analytics
            t0 = time.time()
            try:
                response = await call_next(request)
                elapsed_ms = int((time.time() - t0) * 1000)
                success = response.status_code < 400

                # [2026-07-08] envelope 관측 회수 — tool 내부에서 mcp_error()가
                # HTTP 200 으로 나가면 종전엔 success=true 만 남아 품질 문제가
                # 로그에 안 보였다. resource_response 가 request.scope['state']에
                # 심은 관측(에러코드/페이로드 크기)을 여기서 회수한다.
                env_error_code: str | None = None
                env_payload_bytes: int | None = None
                result_shape: dict = {}
                response_request_id: str | None = None
                try:
                    obs = (request.scope.get("state") or {}).get("mcp_envelope_obs") or {}
                    env_error_code = obs.get("error_code") or None
                    env_payload_bytes = obs.get("payload_bytes") or None
                    result_shape = obs.get("result_shape") or {}
                    response_request_id = obs.get("request_id") or None   # [2026-11-03 재현 로깅 1단계]
                except Exception:
                    pass
                response_bytes = env_payload_bytes
                content_length: int | None = None
                try:
                    cl = response.headers.get("content-length")
                    if cl:
                        content_length = int(cl)
                        response_bytes = content_length
                except Exception:
                    pass

                # [2026-11-04 재현 로깅 2단계] 응답 본문 수집 — 스위치(MCP_RESPONSE_CAPTURE) on · external/self 만.
                # tool 응답은 가장 바깥 FastMCP 층이 가림 대상을 맡겼을 때만(못 맡겼으면 가리지 못한 본문이라 버린다).
                capture = False
                capture_mask: list | None = None
                capture_drop: str | None = None
                response_body: bytes | None = None
                if _rc.capture_enabled() and _rc.should_capture(_classify_traffic_for_capture(ip, user_agent)):
                    if req_type == "tool":
                        capture_mask = ((request.scope.get("state") or {}).get("mcp_envelope_obs") or {}).get(_rc.MASK_KEY)
                        if not isinstance(capture_mask, list):
                            capture_drop = "mask_missing"
                    if capture_drop is None and content_length is not None and content_length > _rc.MAX_BODY_BYTES:
                        capture_drop = "too_large"
                    capture = capture_drop is None

                # [2026-10-06 R1] 실패 사유 회수 — 실패 응답과 작은 성공 응답만 본문을 연다.
                # 본문은 소진 후 그대로 재생하므로 클라이언트가 받는 바이트는 불변이다.
                rpc_code: int | None = None
                err_code = env_error_code
                err_detail: str | None = None
                peek = response.status_code >= 400 or (
                    content_length is not None and content_length <= _PEEK_MAX_BYTES
                )
                if peek or capture:
                    # 소진 실패는 원 응답도 어차피 깨진 경우다 → 바깥 except 가 'exception' 으로 기록.
                    chunks = [c async for c in response.body_iterator]

                    async def _replay(_chunks=chunks):
                        for _c in _chunks:
                            yield _c

                    response.body_iterator = _replay()
                    _body = b"".join(c if isinstance(c, bytes) else str(c).encode("utf-8") for c in chunks)
                    if capture:
                        # 파싱·정규화·해시는 기록 스레드 — 요청 경로는 바이트만 넘긴다(16KB 넘는 본문은 아래 판독도 하지 않는다)
                        if len(_body) > _rc.MAX_BODY_BYTES:
                            capture_drop = "too_large"
                        elif _body.strip():
                            response_body = _body
                if peek:
                    try:
                        rpc_code, rpc_msg, tool_is_error = _jsonrpc_outcome(_body)
                        # [2026-11-03 재현 로깅 1단계] 연 본문이 있으면 나간 바이트가 정본이다. 미들웨어가 심은 값과
                        # 다르면 기록 지점(compliance `_stamp`·EnvelopeErrorMiddleware) 결함 — 0 이어야 한다.
                        _rid = _body_request_id(_body)
                        if _rid is not None:
                            if response_request_id is not None and response_request_id != _rid:
                                logger.error("[replay] request_id 기록 불일치 (%s %s) obs=%s body=%s",
                                             req_type, req_name, response_request_id, _rid)
                            response_request_id = _rid
                        if response.status_code >= 400 or rpc_code is not None:
                            err_code = _failure_cause(response.status_code, rpc_code, rpc_msg)
                            err_detail = _scrub_detail(
                                f"http_{response.status_code} rpc={rpc_code}: {rpc_msg or ''}"
                            )[:200]
                        elif tool_is_error:
                            # FastMCP ToolError(인자 검증 실패 등)는 HTTP 200 + result.isError.
                            err_code = env_error_code or "tool_error"
                            err_detail = _scrub_detail(f"tool_error: {rpc_msg or ''}")[:200]
                    except Exception:
                        # 판독(파싱·분류) 결함 — 응답 자체는 재생 iterator 로 그대로 나간다.
                        # 관측 결함이 정상 응답을 죽이면 안 되므로 삼키되, 코드 결함이라 ERROR.
                        logger.error("[R1] 응답 본문 판독 실패 (%s %s)", req_type, req_name, exc_info=True)
                # [2026-11-06 Mac 사건 #2] 비-POST(unparsed:<method>) 실패에 경로 표시 — 고정 목록·(other) 만(onboarding §3)
                if request.method != "POST" and err_detail is not None:
                    _sfx = f" | path={resolve_path_label(request.scope.get('path'))}"
                    err_detail = err_detail[:200 - len(_sfx)] + _sfx

                from felpra_trading_mcp.mitigation_log import serialize as _serialize_mitigations   # [2026-10-28 KD1-o]
                try:
                    analytics_writer.log_request(
                        ip=ip, request_type=req_type, name=req_name,
                        success=success, response_ms=elapsed_ms,
                        error_code=err_code,
                        error_detail=err_detail,
                        user_agent=user_agent,
                        args_summary=args_summary,
                        client_name=client_name, client_version=client_version,
                        mcp_session_id=mcp_session_id, session_seq=session_seq,
                        response_bytes=response_bytes,
                        http_status=response.status_code, rpc_error_code=rpc_code,
                        protocol_version=protocol_version, accept_header=accept_header,
                        client_id=client_id, tier=tier, request_bytes=request_bytes,
                        result_count=result_shape.get("result_count"),
                        result_truncated=result_shape.get("result_truncated"),
                        total_available=result_shape.get("total_available"),
                        empty_result=result_shape.get("empty_result"),
                        envelope_error_code=env_error_code, ref=ref, **_pf,
                        request_id=response_request_id,
                        response_body=response_body, capture_mask=capture_mask, capture_drop=capture_drop,
                        # [2026-10-28 KD1-o] 경계 완화 처리 건수(원인 RC별) — 사람이 읽는 관측(금지항목 7)
                        mitigations=_serialize_mitigations(
                            ((request.scope.get("state") or {}).get("mcp_envelope_obs") or {}).get("mitigations")),
                    )
                except Exception:
                    pass  # fire-and-forget

                # [2026-10-15] 엔티티 컨텍스트 호출 원장 (req_mcp_entity_context ED8) — tool 이 scope 에 맡긴 요약을
                # mcp_requests 와 같은 IP 규칙(위에서 127.0.0.1·신뢰 대역은 이미 빠졌다)으로 기록한다. IP 는 넘기지 않는다.
                # 스위치(MCP_ENTITY_CALLS_LOG)가 off 면 tool 이 요약을 만들지 않아 여기 도달하지 않는다.
                try:
                    _ec = ((request.scope.get("state") or {}).get("mcp_envelope_obs") or {}).get("entity_call")
                    if _ec:
                        from felpra_trading_mcp.analytics import classify_traffic as _classify_traffic
                        from felpra_trading_mcp.entity.calls_log import entity_calls_writer
                        entity_calls_writer.log_entry(_ec, ts=int(t0),
                                                      traffic_class=_classify_traffic(ip, user_agent))
                except Exception:
                    logger.error("entity calls: 원장 기록 넘김 실패", exc_info=True)

                # Enhanced rate limit headers (body meta는 streaming response 위험으로 헤더만 사용)
                _set_rate_limit_headers(response, tier, info)
                return response
            except Exception as exc:
                elapsed_ms = int((time.time() - t0) * 1000)
                try:
                    analytics_writer.log_request(
                        ip=ip, request_type=req_type, name=req_name,
                        success=False, response_ms=elapsed_ms,
                        error_detail=(_scrub_detail(str(exc)) or "")[:200],
                        error_code="exception",
                        user_agent=user_agent,
                        args_summary=args_summary,
                        client_name=client_name, client_version=client_version,
                        mcp_session_id=mcp_session_id, session_seq=session_seq,
                        protocol_version=protocol_version, accept_header=accept_header,
                        client_id=client_id, tier=tier, request_bytes=request_bytes, ref=ref, **_pf,
                    )
                except Exception:
                    pass  # fire-and-forget
                raise

    return RateLimitMiddleware


def run_server():
    """서버 실행 (FastMCP 버전 호환)"""
    create_app()

    # [2026-07-08] 예측 원장 해시 체인 — 시간당 due-check (완결된 UTC 일자만 계산).
    # append-only 증거는 소급 생성이 불가능하므로 서버 기동마다 자동 재개된다.
    # [2026-10-07] 스테이징(두 번째 MCP 인스턴스)은 이 스레드를 켜면 안 된다 — prediction_ledger_hashes
    #   INSERT 에 ON CONFLICT 가 없어 운영 인스턴스와 경합한다. 기본은 켜짐(운영 동작 불변).
    if os.getenv("MCP_LEDGER_THREAD_DISABLED", "0") == "1":
        logger.warning("Prediction ledger hash thread 비활성 (MCP_LEDGER_THREAD_DISABLED=1 — 스테이징 전용)")
    else:
        try:
            from felpra_trading_mcp.ledger_integrity import start_daily_thread
            start_daily_thread()
        except Exception as e:
            logger.warning(f"Prediction ledger hash thread 시작 실패 (서버는 계속 실행): {e}")

    # [2026-10-08] OAuth 표 보존 정리 — 하루 1회(첫 실행 10분 뒤). 표가 비어 있으면 0건.
    #   설계 §4-5 · 처리방침 초안 03절의 약속을 지키는 유일한 경로. 끄기 = OAUTH_RETENTION_DISABLED=1.
    try:
        from felpra_trading_mcp.oauth_store import start_oauth_retention_thread
        start_oauth_retention_thread()
    except Exception:
        logger.error("[OAUTH] 보존 정리 스레드 시작 실패 (서버는 계속 실행)", exc_info=True)

    # Rate limiting middleware 생성
    _middleware_list = []
    # [2026-10-16 req_mcp_onboarding OD2] `/mcp/` → `/mcp` 를 라우팅 전에 바꾼다(가장 바깥).
    #   종전엔 Starlette redirect_slashes 가 터널 뒤에서 `Location: http://…` 307 을 내 평문으로 강등됐다.
    #   레이트리밋 미들웨어와 분리한다 — 그쪽 생성이 실패해도 이 수리는 남아야 한다.
    try:
        from starlette.middleware import Middleware as _StarletteMiddleware
        from felpra_trading_mcp.onboarding import McpPathNormalizeMiddleware
        _middleware_list.append(_StarletteMiddleware(McpPathNormalizeMiddleware))
    except Exception:
        logger.error("[onboarding] /mcp/ 경로 정규화 미들웨어 생성 실패 — 끝 슬래시 요청이 http 307 로 강등된다",
                     exc_info=True)
    # [2026-11-27 FELPRA 전환] 공개 원점 인식 — api.felpra.ai · api.felpra.ai 병행. OAuth issuer·resource·PRM 포인터가
    #   연결한 주소를 따라가게 한다(mcps/public_origin.py). 실패하면 두 번째 주소의 OAuth 연결만 깨진다(나머지 무관).
    try:
        from starlette.middleware import Middleware as _StarletteMiddleware
        from felpra_trading_mcp.public_origin import PublicOriginMiddleware
        _middleware_list.insert(0, _StarletteMiddleware(PublicOriginMiddleware))
    except Exception:
        logger.error("[oauth] 공개 원점 미들웨어 생성 실패 — OAuth 메타데이터가 OAUTH_ISSUER 하나로 고정된다", exc_info=True)
    try:
        from starlette.middleware import Middleware as _StarletteMiddleware
        RateLimitMiddleware = _create_rate_limit_middleware()
        _middleware_list.append(_StarletteMiddleware(RateLimitMiddleware))
        logger.info(f"   Rate limits: {rate_limiter.daily_limit}/day, {rate_limiter.minute_limit}/min per IP")
        logger.info(f"   Localhost bypass: enabled (internal services exempt)")
    except Exception as e:
        logger.warning(f"Rate limit middleware 생성 실패 (서버는 계속 실행): {e}")

    # ClientDisconnect / ClosedResourceError 로그 억제
    # stateless 모드에서 클라이언트 연결 끊김은 정상 동작이므로 ERROR 로그 불필요
    try:
        import logging as _logging
        from anyio import ClosedResourceError as _CRE
        from starlette.requests import ClientDisconnect as _CD

        _SUPPRESS_MSGS = ("ClientDisconnect", "Received exception from stream", "Stateless session crashed", "Terminating session")

        class _DisconnectFilter(_logging.Filter):
            def filter(self, record):
                # exc_info에 ClientDisconnect 또는 ClosedResourceError가 있으면 억제
                if record.exc_info and record.exc_info[1]:
                    exc = record.exc_info[1]
                    if isinstance(exc, (_CD, _CRE)):
                        return False
                    # ExceptionGroup 내부의 ClosedResourceError 억제
                    if isinstance(exc, BaseExceptionGroup):
                        _, rest = exc.split(_CRE)
                        if rest is None:
                            return False
                msg = record.getMessage()
                return not any(s in msg for s in _SUPPRESS_MSGS)

        _filt = _DisconnectFilter()
        for _name in ("mcp.server.streamable_http", "mcp.server.lowlevel.server",
                       "mcp.server.streamable_http_manager", "mcp"):
            _logging.getLogger(_name).addFilter(_filt)
    except Exception:
        pass

    logger.info(f"Starting MarketMCP Server on {MCP_SERVER_HOST}:{MCP_SERVER_PORT}")
    logger.info(f"   Swagger UI: http://localhost:{MCP_SERVER_PORT}/docs")
    logger.info(f"   OpenAPI JSON: http://localhost:{MCP_SERVER_PORT}/openapi.json")

    # log_level="CRITICAL" — FastMCP가 세션 write stream으로 로그를 전달하는
    # MCP logging handler를 실질적으로 비활성화.
    # stateless 모드에서 클라이언트 연결이 끊긴 후 로그 발생 시
    # ClosedResourceError → "Stateless session crashed" 를 방지한다.
    mcp.run(
        transport="streamable-http",
        host=MCP_SERVER_HOST,
        port=MCP_SERVER_PORT,
        path="/mcp",
        json_response=MCP_JSON_RESPONSE,
        stateless_http=MCP_STATELESS,
        show_banner=False,
        log_level="CRITICAL",
        middleware=_middleware_list or None,
    )

# ---------------------------------------------------------------------------
# 메인 진입점
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    run_server()
