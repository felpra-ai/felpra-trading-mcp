# -*- coding: utf-8 -*-
"""[2026-11-04 WO-3] 페이퍼 매매 툴의 `book` 파라미터 — 해석·SQL 조건·응답 표기의 단일 소스.

정본 설계 = docs/workorders/WO-3/01_design.md §2 (2026-11-04 사용자 승인, D-6 = (a) 엄격).
북 정의 = WO-2 규칙 rb-v1 (trade/core/book_routing.py — 엔진 코드라 여기서 import 하지 않는다, 문구만 같게 둔다):
  exploit = 라이브 러너도 같은 시점 값으로 받았을 진입 · explore = 페이퍼 전용 진입 · legacy = 태그 이전 진입(book NULL).

해석 순서 (`resolve_book`)
  1. 호출자가 book 을 주면 그 값(enum 강제 — 잘못된 값 = INVALID_PARAMETER, normalize_choice 'book').
  2. 안 주면: 발효 스위치 `MCP_WO3_SPLIT_METRICS` 가 꺼져 있으면 'all'(종전과 같은 응답 — 표기도 붙이지 않는다).
     켜져 있으면 내부 호출자(mcps.caller.is_internal_caller — 대시보드·LLM 오케스트레이터·맥미니) = 'all',
     외부 호출자 = `MCP_EXTERNAL_BOOK_DEFAULT`(코드 기본 'exploit').
  ⚠️ 왜 스위치가 있나: 작업 트리가 컨테이너에 bind mount 라 **다른 세션의 restart_api.sh 한 번이면 이 코드가 발효**된다
     (메모리 shared_restart_pending_commits). 외부 기본값 변경은 11-18 W0-a 판정 뒤에만 켠다 — 스위치 기본값 = 꺼짐.
     켜기 = compose `mcp` env `MCP_WO3_SPLIT_METRICS: "1"` → `docker compose up -d --no-deps --force-recreate mcp` →
     `bash scripts/restart_api.sh` (사용자). 같은 스위치가 system card `signal_aligned`·calibration `coverage_curve` 도 연다.
  ⚠️ 결과 캐시는 내부·외부가 공유한다 — 캐시 키에는 **해석된** book 을 넣는다(mcps/caller.py 머리 경고).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger("MarketMCP")

BOOKS = ("exploit", "explore", "legacy", "all")
ROUTE_RULE_VERSION = "rb-v1"          # = trade/core/book_routing.ROUTE_RULE_VERSION (엔진 import 금지 — 문구 사본)
SWITCH_ENV = "MCP_WO3_SPLIT_METRICS"
EXTERNAL_DEFAULT_ENV = "MCP_EXTERNAL_BOOK_DEFAULT"
BOOK_SQL = "COALESCE(book, 'legacy')"  # 태그 없는 행(컷오버 이전) = legacy

BOOK_NOTE = "exploit = paper results of entries a live runner would also have taken; exit rules differ from live"
BOOK_DEFINITIONS = {
    "exploit": ("entries that pass every live-only entry filter (probation, live pre-filter, volume rank), reproduced "
                "with the values at decision time"),
    "explore": "paper-only entries (at least one live-only filter would have rejected them)",
    "legacy": "entries recorded before book tagging started (no book tag)",
    "all": "every paper entry (exploit + explore + legacy)",
}
_MARKET_SCHEMAS = {"crypto": "market_coin", "kr_stock": "market_kr", "us_stock": "market_us"}
_SCHEMA_TO_MARKET = {v: k for k, v in _MARKET_SCHEMAS.items()}


def split_metrics_enabled() -> bool:
    return os.environ.get(SWITCH_ENV, "0") == "1"


def _param_description() -> str:
    # 등록 시점(프로세스 기동)에 한 번 정해진다 — 스위치는 env 라 프로세스 안에서 바뀌지 않는다.
    head = ("Paper book (rule rb-v1): exploit = entries a live runner would also have taken; explore = paper-only "
            "entries; legacy = entries recorded before book tagging; all = every entry.")
    if split_metrics_enabled():
        return head + (f" Omitted: {external_default()} for external callers, all for the operator's own clients "
                       "(see book_scope).")
    return head + " Omitted: all."


def external_default() -> str:
    v = (os.environ.get(EXTERNAL_DEFAULT_ENV) or "exploit").strip().lower()
    return v if v in BOOKS else "exploit"


BOOK_PARAM_DESCRIPTION = _param_description()   # external_default 정의 뒤에 둔다(스위치 켜짐 판이 그것을 부른다)


def resolve_book(book: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """→ (scope, error). scope = {"book", "default_applied", "active"}.

    active = False 면 종전 응답 그대로(필터·행 칸·표기 없음). 명시 인자는 스위치와 무관하게 받는다(옵트인 — 데이터는 맞다).
    """
    from felpra_trading_mcp.resources.resource_response import normalize_choice
    val, err = normalize_choice("book", "book", book)
    if err:
        return None, err
    if val:
        return {"book": val, "default_applied": False, "active": True}, None
    if not split_metrics_enabled():
        return {"book": "all", "default_applied": True, "active": False}, None
    from felpra_trading_mcp.caller import is_internal_caller
    resolved = "all" if is_internal_caller() else external_default()
    return {"book": resolved, "default_applied": True, "active": True}, None


def sql_condition(book: str, column: str = BOOK_SQL) -> Tuple[str, Tuple[Any, ...]]:
    """`AND …` 조각(? 자리표시)과 인자. 'all' 이면 조건 없음."""
    if book == "all":
        return "", ()
    return f" AND {column} = ?", (book,)


def sql_condition_pg(book: str, column: str = BOOK_SQL) -> Tuple[str, Tuple[Any, ...]]:
    """같은 조각의 %s 판(PG-native SQL 용)."""
    if book == "all":
        return "", ()
    return f" AND {column} = %s", (book,)


# ── 시장별 첫 태그 시각 (1h 캐시) ─────────────────────────────────────────────
_CUT_LOCK = threading.Lock()
_CUT_CACHE: Dict[str, Any] = {"at": 0.0, "val": None}
_CUT_TTL = 3600.0


def _load_cutovers() -> Dict[str, Optional[str]]:
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    out: Dict[str, Optional[str]] = {}
    for market_id, schema in _MARKET_SCHEMAS.items():
        conn = open_schema_connection(schema, readonly=True)
        try:
            row = conn.execute(
                "SELECT min(created_at) AS t FROM virtual_trade_history WHERE book IS NOT NULL").fetchone()
        finally:
            conn.close()
        t = (row["t"] if isinstance(row, dict) else (row[0] if row else None)) if row else None
        if isinstance(t, datetime):
            out[market_id] = t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        else:
            out[market_id] = str(t) if t else None
    return out


def cutovers() -> Optional[Dict[str, Optional[str]]]:
    """{market_id: 첫 태그 시각 ISO | None(아직 태그 없음)}. 조회 실패 = None(10분 뒤 재시도)."""
    now = time.time()
    with _CUT_LOCK:
        ttl = _CUT_TTL if _CUT_CACHE["val"] is not None else 600.0
        if _CUT_CACHE["at"] and now - _CUT_CACHE["at"] < ttl:
            return _CUT_CACHE["val"]
    try:
        val = _load_cutovers()
    except Exception:
        logger.warning("[book] cutover lookup failed", exc_info=True)
        val = None
    with _CUT_LOCK:
        _CUT_CACHE.update(at=now, val=val)
    return val


def book_scope(scope: Dict[str, Any], market_id: Optional[str] = None) -> Dict[str, Any]:
    """응답 `book_scope` 블록. market_id 를 주면 그 시장의 컷오버만, 'all' 시장이면 셋 다."""
    book = scope["book"]
    cut = cutovers()
    if cut is not None and market_id in _MARKET_SCHEMAS:
        cut = {market_id: cut.get(market_id)}
    out: Dict[str, Any] = {
        "book": book,
        "default_applied": bool(scope.get("default_applied")),
        "default_rule": ((f"when book is omitted, external callers get {external_default()} and internal callers (the "
                          "operator's own dashboard and agents) get all") if split_metrics_enabled()
                         else "when book is omitted, every caller gets all"),
        "rule_version": ROUTE_RULE_VERSION,
        "definition": BOOK_DEFINITIONS[book],
        "note": BOOK_NOTE,
        "tagging_started_at": cut,
    }
    if book in ("exploit", "explore"):
        out["earlier_history"] = ("entries before tagging_started_at carry no book tag and are not in this book; ask for "
                                  "book=legacy (untagged entries only) or book=all (every entry) to see them")
    return out


def normalize_market_id(market_id: Optional[str]) -> Optional[str]:
    """시장 별칭(coin/kr/us·schema 명) → crypto/kr_stock/us_stock. 모르면 그대로."""
    if not market_id:
        return market_id
    m = str(market_id).strip().lower()
    if m in _SCHEMA_TO_MARKET:
        return _SCHEMA_TO_MARKET[m]
    return {"coin": "crypto", "kr": "kr_stock", "us": "us_stock", "coin_market": "crypto", "kr_market": "kr_stock",
            "us_market": "us_stock"}.get(m, m)
