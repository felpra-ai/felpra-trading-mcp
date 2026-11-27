# -*- coding: utf-8 -*-
"""
거래 내역 조회 Tool
===================
시장별 거래 내역을 조건에 맞게 조회

파라미터:
- market_id: 시장 (crypto, kr_stock, us_stock)
- limit: 조회 개수
- action: 필터 (buy, sell, all)
- min_pnl, max_pnl: 수익률 필터
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple

from pydantic import Field

from felpra_trading_mcp.config import (
    CACHE_TTL_TRADE_HISTORY,
    get_market_db_path,
    connect_readonly,
)

# FastMCP 2.14 introspects function return annotations to build outputSchema.
# Importing the pinned envelope here gives external clients the precise shape
# of `full_data.trades / stats / filters` instead of a free-form `object`.
try:
    from felpra_trading_mcp.schemas import TradeHistoryEnvelope, TradeAnalysisEnvelope
except ImportError:  # pragma: no cover
    TradeHistoryEnvelope = Dict[str, Any]  # type: ignore[assignment,misc]
    TradeAnalysisEnvelope = Dict[str, Any]  # type: ignore[assignment,misc]
from felpra_trading_mcp.resources.resource_response import (
    mcp_error, MCPErrorCode, MCPErrorAction, wrap_tool_response, normalize_choice,
    clamp_limit, hoist_constant_fields, truncation_fields,
)

# [2026-09-22] 통계 표본과 반환 행수를 분리한다.
# ⚠️ win_rate/avg_pnl/total_pnl 은 **반환된 행에서** 계산된다. limit 만 1000→50
# 으로 내리면 요약이 "50건" 이라고 말하는 수준의 문제가 아니라, **승률 자체가
# 50표본 통계로 바뀌어** 시장 승률인 것처럼 제시된다.
# ⇒ SQL 은 스캔 상한까지 그대로 읽어 통계를 내고, 응답에는 limit 만큼만 싣는다.
# 통계의 의미는 종전(최근 1000건)과 **동일하게 유지**되고 wire 만 줄어든다.
_TH_STATS_SCAN_CAP = 1000


def free_trade_history_limits(action_filter: Optional[str], hours_back: Optional[int]) -> Optional[Dict[str, Any]]:
    """[2026-11-02 노출 표면 3-3] 호출자 티어가 pro 미만이면 무료 공개 규칙(청산 거래만 · 청산 후 24시간 지연)을 돌려준다.

    반환: None(pro 이상 — 종전과 같음) 또는 {"cutoff_epoch", "changes": [...]}. cutoff 는 5분 단위로 내림 —
    캐시 키가 매초 바뀌지 않게 하면서 지연은 항상 24시간 이상이다.
    """
    import time as _time
    from felpra_trading_mcp.tier_registry import FREE_TRADE_DELAY_SEC, current_caller_tier, tier_satisfies
    if tier_satisfies(current_caller_tier(), "pro"):
        return None
    cutoff = (int(_time.time()) - FREE_TRADE_DELAY_SEC) // 300 * 300
    changes: List[Dict[str, Any]] = [{
        "rule": "publication_delay",
        "delay_hours": FREE_TRADE_DELAY_SEC // 3600,
        "closed_before": datetime.utcfromtimestamp(cutoff).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": "free plan: closed paper trades are published 24 hours after the close",
    }]
    if (action_filter or "all").lower() != "sell":
        changes.append({"param": "action_filter", "requested": action_filter, "applied": "sell",
                        "note": "free plan: closed trades only"})
    if hours_back is not None:
        changes.append({"param": "hours_back", "requested": hours_back,
                        "note": "counted back from the publication cutoff, not from now"})
    return {"cutoff_epoch": cutoff, "changes": changes}
_TH_LIMIT_DEFAULT = 50
_TH_LIMIT_MAX = 1000
# 저엔트로피 필드 — 차원키가 아닌 부수 상수만 (step1b 함정 ②)
_TH_HOISTABLE = ("confidence_level", "ai_score", "ai_reason", "mtf_score")
# [2026-11-04 WO-3] 북 파라미터 설명 — 정의 단일 소스 = mcps/book_param.py (긴 문구는 응답 book_scope 에)
from felpra_trading_mcp.book_param import BOOK_PARAM_DESCRIPTION  # noqa: E402

logger = logging.getLogger("MarketMCP")

_MARKET_LABEL_KO = {"crypto": "암호화폐", "kr_stock": "한국 주식", "us_stock": "미국 주식"}


def _market_label_th(market_id: str) -> str:
    return _MARKET_LABEL_KO.get(market_id, market_id)


def _pnl_filter_label(data: dict) -> str:
    """[2026-10-18 첫접촉 T3] P&L 필터(get_winning/losing_trades)면 그 조건 문구 — 필터 결과의 승률(100%/0%)은
    동어반복이라 요약에 싣지 않는다."""
    f = data.get("filters") or {}
    lo, hi = f.get("min_pnl"), f.get("max_pnl")
    if lo is not None and hi is not None:
        return f"P&L {lo:+.2f}%~{hi:+.2f}%"
    if lo is not None:
        return f"P&L ≥ {lo:+.2f}%"
    if hi is not None:
        return f"P&L ≤ {hi:+.2f}%"
    return ""


def _count_phrase(data: dict, total: int) -> str:
    """[2026-10-18 첫접촉 T7] 스캔 상한에 걸리면 '최근 N건(전체는 더 많음)' — 종전엔 상한 1000 을 총량처럼 말했다."""
    if data.get("total_available_is_lower_bound"):
        return f"최근 {total}건(스캔 상한 — 전체는 더 많음)"
    return f"{total}건"


# [2026-10-18 카나리 후속 F7·CF11] 합계 정의 — total_pnl 은 거래별 % 의 단순 합이라 '총 수익률' 로 읽히면 안 된다
#   (실측 crypto -1,218% = 체결 1,000건의 합). 외부 응답에서만 개명한다(`_external`) — ReactAgent 가 이 tool 을
#   부르므로 10-20 판정 동결 기간엔 내부 모양을 바꾸지 않는다(카나리 MCP_INTERNAL_INPUT_FREEZE 와 같은 원칙).
SUM_AGGREGATION_TRADES = (
    "sum_of_trade_pct = plain sum of per-trade % returns; mean_trade_pct = their mean (same as avg_pnl). "
    "Not a portfolio return — trades differ in size and overlap in time. Portfolio-level returns: get_performance_metrics."
)
SUM_AGGREGATION_POSITIONS = (
    "sum_of_trade_pct = plain sum of per-position open P&L %; mean_trade_pct = their mean (same as avg_pnl). "
    "Not a portfolio return — positions differ in size. Portfolio-level returns: get_performance_metrics."
)


def sum_fields_external(total: float, mean: float, aggregation: str) -> Dict[str, Any]:
    """stats 에 붙일 `_external` — 외부 주체에겐 total_pnl 대신 정의가 붙은 합·평균을 낸다."""
    return {"total_pnl": None, "sum_of_trade_pct": round(total, 2), "mean_trade_pct": round(mean, 2),
            "aggregation": aggregation}


def _ai_summary_trades(data: dict, external: bool = False) -> str:
    market_id = data.get("market_id", "")
    stats = data.get("stats", {}) or {}
    total = stats.get("total_trades", 0)
    flt = _pnl_filter_label(data)
    if flt:
        return (f"{market_id} 시뮬레이션 체결 중 {flt} 조건 {_count_phrase(data, total)} — "
                f"avg {stats.get('avg_pnl', 0):+.2f}% (필터 결과 — 전체 성과는 get_trade_history)")
    sum_txt = (f"거래별 수익률 합 {stats.get('total_pnl', 0):+.2f}%(포트폴리오 수익률 아님)" if external
               else f"total {stats.get('total_pnl', 0):+.2f}%")
    return (
        f"{market_id} 시뮬레이션 체결 {_count_phrase(data, total)} — "
        f"승률 {stats.get('win_rate', 0):.1f}%, {sum_txt}, "
        f"avg {stats.get('avg_pnl', 0):+.2f}%"
    )


def _user_summary_trades(data: dict) -> str:
    label = _market_label_th(data.get("market_id", ""))
    stats = data.get("stats", {}) or {}
    total = stats.get("total_trades", 0)
    flt = _pnl_filter_label(data)
    if total == 0:
        return f"{label} 시장에 조건에 맞는 시뮬레이션 체결 내역이 없습니다."
    if flt:
        return (f"{label} 시장의 시뮬레이션 체결 중 {flt} 조건에 맞는 것은 {_count_phrase(data, total)}, "
                f"평균 수익률 {stats.get('avg_pnl', 0):+.2f}%입니다(필터 결과 — 전체 성과는 get_trade_history).")
    return (
        f"{label} 시장의 시뮬레이션 체결 {_count_phrase(data, total)}: 승률 {stats.get('win_rate', 0):.1f}%, "
        f"평균 수익률 {stats.get('avg_pnl', 0):+.2f}%입니다."
    )


def _ai_summary_analysis(data: dict) -> str:
    market_id = data.get("market_id", "")
    days = data.get("days", 0)
    total = data.get("total_trades", 0)
    return f"{market_id} 최근 {days}일 분석 — 총 {total}건"


def _user_summary_analysis(data: dict) -> str:
    label = _market_label_th(data.get("market_id", ""))
    days = data.get("days", 0)
    total = data.get("total_trades", 0)
    if total == 0:
        return f"{label} 시장에 최근 {days}일 동안 거래가 없었습니다."
    return f"{label} 시장에서 최근 {days}일 동안 총 {total}건의 거래가 분석되었습니다."


# ---------------------------------------------------------------------------
# 거래 내역 조회 함수
# ---------------------------------------------------------------------------

def _get_trade_history(
    market_id: str,
    limit: Optional[int] = None,
    action_filter: Optional[str] = None,
    min_pnl: Optional[float] = None,
    max_pnl: Optional[float] = None,
    hours_back: Optional[int] = None,
    symbol: Optional[str] = None,
    exit_before: Optional[int] = None,
    book_scope: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """거래 내역 조회

    exit_before: [2026-11-02 노출 표면] 이 epoch 초 이전에 청산된 행만(무료 지연 공개). 주면 hours_back 은
        이 시각부터 거꾸로 센다. 기본 None = 종전과 같음.
    book_scope: [2026-11-04 WO-3] mcps.book_param.resolve_book 결과. active 일 때만 북 조건·행 `book` 칸·응답 book_scope 를
        붙인다(None·비활성 = 종전과 같음). 무료 지연 공개 조건 **뒤에** 더해진다(같은 WHERE 의 AND — 순서 무관한 교집합).
    """
    # [2026-09-22] limit 상한 — 종전에는 상한이 없어 외부가 limit=100000 으로
    # 전 구간을 한 응답에 긁을 수 있었다 (prediction_ledger/bulk_export 는 이미
    # _MAX_PAGE 로 막고 있었고, 이 두 툴만 뚫려 있었다).
    limit = clamp_limit(limit, _TH_LIMIT_DEFAULT, _TH_LIMIT_MAX)
    # [2026-09-22] action_filter='yolo' 는 아래 분기 어디에도 안 걸려 필터가
    # 통째로 무시됐다 — 잘못된 값이 "필터 없음" 으로 둔갑하는, 0건보다 나쁜 경우다.
    action_filter, _err = normalize_choice("trade_action", "action_filter", action_filter)
    if _err:
        return _err
    db_path = get_market_db_path(market_id)
    logger.info("[MCP] get_trade_history market_id=%s db_path=%s", market_id, db_path)
    # [2026-08-10] .exists() 게이트 제거 — db_path 는 PG 라우팅용 논리 키일 뿐이라
    # (connect_readonly 가 market_coin 등 PG 스키마로 라우팅, SQLite 안 엶)
    # 레거시 백업 파일을 archive 하는 순간 PG 정상인데 DB_NOT_FOUND 가 되는 지뢰였다.
    # 미등록 시장은 get_market_db_path 가 None, 미등록 경로는 connect_readonly fail-loud.
    if not db_path:
        return mcp_error(MCPErrorCode.DB_NOT_FOUND, f"Trading DB not found for market: {market_id}", fallback_tool="market://all/summary", available_markets=["crypto", "kr_stock", "us_stock"])
    
    try:
        with connect_readonly(db_path, timeout=10) as conn:
            # 테이블에 존재하는 컬럼만 SELECT (시장별 스키마 차이 대응)
            cursor_info = conn.execute(
                "SELECT name FROM pragma_table_info('virtual_trade_history')"
            )
            existing_columns = {row[0] for row in cursor_info.fetchall()}
            wanted = [
                "symbol", "action", "profit_loss_pct", "entry_price", "exit_price",
                "entry_timestamp", "exit_timestamp", "holding_duration",
                "ai_score", "ai_reason", "signal_pattern",
                "created_at", "entry_confidence",
                "fractal_score", "mtf_score", "cross_score",
            ]
            split = bool(book_scope and book_scope.get("active"))
            if split:
                wanted.append("book")   # [WO-3] 행에 북 표기 — 컬럼 표현식이 아니라 원 칸(NULL = legacy, 아래에서 채운다)
            select_cols = [c for c in wanted if c in existing_columns]
            if not select_cols:
                return mcp_error(MCPErrorCode.TABLE_NOT_FOUND, "virtual_trade_history has no expected columns", action=MCPErrorAction.CHECK, action_value="market://info", market_id=market_id)
            cols_str = ", ".join(select_cols)
            query = f"""
                SELECT {cols_str}
                FROM virtual_trade_history
                WHERE 1=1
            """
            params: List[Any] = []

            if split:
                from felpra_trading_mcp.book_param import sql_condition
                _bsql, _bparams = sql_condition(book_scope["book"])
                query += _bsql
                params.extend(_bparams)

            # symbol 필터 (AX: 외부 AI 가 "BTC 체결만" 요청할 때 필요)
            if symbol and "symbol" in existing_columns:
                query += " AND UPPER(symbol) = UPPER(?)"
                params.append(symbol)

            # 액션 필터
            if action_filter and action_filter.lower() != "all":
                if action_filter.lower() == "buy":
                    query += " AND action LIKE 'buy%'"
                elif action_filter.lower() in ("sell", "close", "exit"):
                    query += " AND action NOT LIKE 'buy%'"
            
            # 수익률 필터
            if min_pnl is not None:
                query += " AND profit_loss_pct >= ?"
                params.append(min_pnl)
            if max_pnl is not None:
                query += " AND profit_loss_pct <= ?"
                params.append(max_pnl)
            
            # [2026-11-02 노출 표면] 지연 공개 상한 — 청산 시각이 이 시각 이전인 행만
            if exit_before is not None:
                query += " AND exit_timestamp <= ?"
                params.append(int(exit_before))

            # 시간 필터
            if hours_back is not None:
                import time
                cutoff = (int(exit_before) if exit_before is not None else int(time.time())) - (hours_back * 3600)
                query += " AND exit_timestamp >= ?"
                params.append(cutoff)
            
            query += " ORDER BY exit_timestamp DESC LIMIT ?"
            # 통계 표본용 스캔 — 사용자 limit 과 분리 (위 상수 주석 참조)
            params.append(max(limit, _TH_STATS_SCAN_CAP))
            
            cursor = conn.execute(query, params)
            trades = []
            col_names = [d[0] for d in cursor.description] if cursor.description else select_cols

            for row in cursor.fetchall():
                if isinstance(row, dict):
                    trade = dict(row)
                else:
                    trade = {col_names[i]: row[i] for i in range(len(col_names))}
                # symbol 우선 (coin 컬럼 제거됨)
                sym = trade.get("symbol") or trade.get("coin", "UNKNOWN")
                trade["symbol"] = sym

                # 보유 시간 포맷
                duration = trade.get("holding_duration", 0) or 0
                hours = duration // 3600
                mins = (duration % 3600) // 60
                trade["holding_time_str"] = f"{hours}h {mins}m"
                
                # 타임스탬프 포맷
                if trade.get("exit_timestamp"):
                    trade["exit_time_str"] = datetime.fromtimestamp(
                        trade["exit_timestamp"]
                    ).strftime("%Y-%m-%d %H:%M")
                
                # created_at 포맷 (대시보드용)
                created_at = trade.get("created_at")
                if created_at:
                    if 'T' in str(created_at):
                        trade["time"] = str(created_at).split('T')[1][:5]
                    elif ' ' in str(created_at):
                        trade["time"] = str(created_at).split(' ')[1][:5]
                    else:
                        trade["time"] = str(created_at)[:5]
                elif trade.get("exit_timestamp"):
                    trade["time"] = datetime.fromtimestamp(
                        trade["exit_timestamp"]
                    ).strftime("%H:%M")
                else:
                    trade["time"] = ""
                
                # entry_confidence 확신도 레벨
                conf = trade.get("entry_confidence", 0) or 0
                if conf >= 0.8:
                    trade["confidence_level"] = "High"
                elif conf >= 0.5:
                    trade["confidence_level"] = "Medium"
                else:
                    trade["confidence_level"] = "Low"
                
                # None 값 기본값 처리
                trade["fractal_score"] = trade.get("fractal_score") or 0.5
                trade["mtf_score"] = trade.get("mtf_score") or 0.5
                trade["cross_score"] = trade.get("cross_score") or 0.5
                trade["ai_score"] = trade.get("ai_score") or 0.0
                if split:
                    trade["book"] = trade.get("book") or "legacy"

                trades.append(trade)
            
            # 통계 계산
            if trades:
                total_pnl = sum(t.get("profit_loss_pct", 0) for t in trades)
                wins = sum(1 for t in trades if t.get("profit_loss_pct", 0) > 0)
                losses = len(trades) - wins
                avg_pnl = total_pnl / len(trades)
                
                stats = {
                    "total_trades": len(trades),
                    "wins": wins,
                    "losses": losses,
                    "win_rate": round(wins / len(trades) * 100, 1) if trades else 0,
                    "total_pnl": round(total_pnl, 2),
                    "avg_pnl": round(avg_pnl, 2),
                    "_external": sum_fields_external(total_pnl, avg_pnl, SUM_AGGREGATION_TRADES),
                }
            else:
                stats = {
                    "total_trades": 0,
                    "wins": 0,
                    "losses": 0,
                    "win_rate": 0,
                    "total_pnl": 0,
                    "avg_pnl": 0,
                    "_external": sum_fields_external(0.0, 0.0, SUM_AGGREGATION_TRADES),
                }
            
            # [2026-09-22] 행만 페이지로 자른다. stats 는 위에서 스캔 전체 기준으로
            # 이미 계산됐으므로 승률·평균수익률의 표본은 종전과 같다.
            page = trades[:limit]
            common = hoist_constant_fields(page, _TH_HOISTABLE)
            trunc = truncation_fields(
                returned=len(page),
                total=len(trades),
                limit=limit,
                maximum=_TH_LIMIT_MAX,
                hint=("symbol / action_filter / hours_back 로 범위를 좁히세요 "
                      "(stats 는 스캔 전체 기준입니다)."),
                total_is_lower_bound=len(trades) >= _TH_STATS_SCAN_CAP,
            )

            # LLM 요약
            summary_lines = [
                f"[{market_id.upper()} 거래 내역] {len(trades)}건 집계 / {len(page)}건 반환",
                f"- 승률: {stats['win_rate']}% ({stats['wins']}승 {stats['losses']}패)",
                f"- 평균 수익률: {stats['avg_pnl']:+.2f}%",
            ]

            for t in page[:5]:
                sym = t.get("symbol") or t.get("coin", "?")
                pnl = t.get("profit_loss_pct", 0)
                action = t.get("action", "?")
                summary_lines.append(f"  - {sym}: {pnl:+.2f}% ({action})")
            
            _book_block = {}
            if split:
                from felpra_trading_mcp.book_param import book_scope as _book_scope_block, normalize_market_id
                _book_block = {"book_scope": _book_scope_block(book_scope, normalize_market_id(market_id))}
            return {
                "market_id": market_id,
                "trades": page,
                "stats": stats,
                **_book_block,
                # stats 표본 범위 명시 — 반환 행수와 다르다는 사실 자체가 정보다
                "stats_scope": (
                    f"stats are aggregated over the {len(trades)} most recent matching "
                    f"trades (scan cap {_TH_STATS_SCAN_CAP}); trades[] carries the first "
                    f"{len(page)} of them"
                ),
                **trunc,
                **({"common": common,
                    "common_note": ("common 의 값은 trades 의 모든 행에 적용됩니다"
                                    "(행에서는 생략). 행에 같은 키가 있으면 행 값이 우선합니다.")}
                   if common else {}),
                "filters": {
                    "action": action_filter,
                    "min_pnl": min_pnl,
                    "max_pnl": max_pnl,
                    "hours_back": hours_back,
                    "limit": limit,
                },
                "_llm_summary": "\n".join(summary_lines),
            }
            
    except Exception as e:
        logger.error(f"Failed to get trade history for {market_id}: {e}")
        return mcp_error(MCPErrorCode.NO_DATA, str(e), market_id=market_id)

# [2026-10-23 카나리 Z-03 · ZD4] analyze_trades — 세션 날짜 키 + 상위 N (10-16 CF11 승인분 중 누락된 top_n 포함).
#   종전 날짜 키 = 컨테이너 로컬(KST) → us 의 "2026-10-23" 이 실제로는 10-22 미국 세션 청산분이었다.
#   coin_stats 는 전 종목(약 330~490)이라 응답의 83%. 내부 소비자 0(마켓플레이스 등록만) — 원천에서 고친다.
ANALYZE_SORT_KEYS = ("trades", "sum_of_trade_pct", "mean_trade_pct")
ANALYZE_TOP_N_DEFAULT = 10
_SESSION_TZ_NAME = {"us_stock": "America/New_York", "kr_stock": "Asia/Seoul", "crypto": "UTC"}


def _norm_trade_market(market_id: str) -> str:
    m = str(market_id or "").lower()
    if m in ("crypto", "coin", "coin_market"):
        return "crypto"
    if m in ("kr", "kr_stock", "kr_market"):
        return "kr_stock"
    if m in ("us", "us_stock", "us_market"):
        return "us_stock"
    return m


def _session_date(market: str, ts: float) -> str:
    """청산 시각 → 그 시장의 현지 거래일(us = 미 동부, kr = KST, crypto = UTC)."""
    from datetime import timedelta as _td, timezone as _tz
    if market == "us_stock":
        from felpra_trading_mcp.session import _us_eastern
        z = _us_eastern()
    elif market == "kr_stock":
        z = _tz(_td(hours=9))
    else:
        z = _tz.utc
    return datetime.fromtimestamp(float(ts), tz=_tz.utc).astimezone(z).strftime("%Y-%m-%d")


def _ranked(stats: Dict[str, Dict[str, Any]], top_n: int, sort_by: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    def key(item):
        v = item[1]
        if sort_by == "sum_of_trade_pct":
            return v["pnl"]
        if sort_by == "mean_trade_pct":
            return v["pnl"] / v["trades"] if v["trades"] else 0.0
        return v["trades"]
    items = sorted(stats.items(), key=key, reverse=True)
    kept = items[:top_n]
    page = {"total": len(items), "returned": len(kept), "truncated": len(kept) < len(items),
            "sort_by": sort_by, "top_n": top_n}
    return {k: {**v, "pnl": round(v["pnl"], 2)} for k, v in kept}, page


def _get_trade_analysis(market_id: str, days: int = 7, top_n: int = ANALYZE_TOP_N_DEFAULT,
                        sort_by: str = "trades", book_scope: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """거래 분석 (일별/패턴별 통계). book_scope = [WO-3] resolve_book 결과(active 일 때만 북 조건·book_scope 표기)."""
    market = _norm_trade_market(market_id)
    sort_by = sort_by if sort_by in ANALYZE_SORT_KEYS else "trades"
    top_n = max(0, min(int(top_n if top_n is not None else ANALYZE_TOP_N_DEFAULT), 500))
    db_path = get_market_db_path(market_id)

    # [2026-08-10] .exists() 게이트 제거 — 위 _get_trade_history 와 동일한 이유
    if not db_path:
        return mcp_error(MCPErrorCode.DB_NOT_FOUND, f"DB not found for market: {market_id}", fallback_tool="market://all/summary", available_markets=["crypto", "kr_stock", "us_stock"])
    
    try:
        import time
        from collections import defaultdict
        
        cutoff = int(time.time()) - (days * 86400)
        
        with connect_readonly(db_path, timeout=10) as conn:
            cursor_info = conn.execute("SELECT name FROM pragma_table_info('virtual_trade_history')")
            cols = {r[0] for r in cursor_info.fetchall()}
            sym_col = "symbol" if "symbol" in cols else "coin"
            split = bool(book_scope and book_scope.get("active"))
            _bsql, _bparams = "", ()
            if split:
                from felpra_trading_mcp.book_param import sql_condition
                _bsql, _bparams = sql_condition(book_scope["book"])
            cursor = conn.execute(f"""
                SELECT {sym_col}, action, profit_loss_pct, exit_timestamp,
                       signal_pattern, ai_score
                FROM virtual_trade_history
                WHERE exit_timestamp >= ?{_bsql}
                ORDER BY exit_timestamp
            """, (cutoff, *_bparams))
            _book_block = {}
            if split:
                from felpra_trading_mcp.book_param import book_scope as _book_scope_block, normalize_market_id
                _book_block = {"book_scope": _book_scope_block(book_scope, normalize_market_id(market_id))}
            
            trades = [dict(row) for row in cursor.fetchall()]
            
            if not trades:
                return {
                    "market_id": market_id,
                    "days": days,
                    "analysis": {},
                    **_book_block,
                    "_llm_summary": f"[{market_id.upper()} 분석] 최근 {days}일 거래 내역 없음",
                }
            
            # 일별 통계
            daily_stats = defaultdict(lambda: {"trades": 0, "pnl": 0, "wins": 0})
            pattern_stats = defaultdict(lambda: {"trades": 0, "pnl": 0, "wins": 0})
            coin_stats = defaultdict(lambda: {"trades": 0, "pnl": 0, "wins": 0})
            
            for t in trades:
                # 일별
                ts = t.get("exit_timestamp", 0)
                day = _session_date(market, ts) if ts else "unknown"   # [ZD4] 시장 현지 거래일
                daily_stats[day]["trades"] += 1
                daily_stats[day]["pnl"] += t.get("profit_loss_pct", 0)
                if t.get("profit_loss_pct", 0) > 0:
                    daily_stats[day]["wins"] += 1
                
                # 패턴별
                pattern = t.get("signal_pattern", "unknown") or "unknown"
                pattern_stats[pattern]["trades"] += 1
                pattern_stats[pattern]["pnl"] += t.get("profit_loss_pct", 0)
                if t.get("profit_loss_pct", 0) > 0:
                    pattern_stats[pattern]["wins"] += 1
                
                # 종목별
                sym = t.get("symbol") or t.get("coin", "unknown")
                coin_stats[sym]["trades"] += 1
                coin_stats[sym]["pnl"] += t.get("profit_loss_pct", 0)
                if t.get("profit_loss_pct", 0) > 0:
                    coin_stats[sym]["wins"] += 1
            
            # 상위 5개 코인
            top_coins = sorted(
                coin_stats.items(),
                key=lambda x: x[1]["pnl"],
                reverse=True
            )[:5]
            
            # 상위 5개 패턴
            top_patterns = sorted(
                pattern_stats.items(),
                key=lambda x: x[1]["pnl"],
                reverse=True
            )[:5]
            
            # LLM 요약
            summary_lines = [
                f"[{market_id.upper()} 거래 분석] 최근 {days}일",
                f"- 총 거래: {len(trades)}건",
            ]
            
            total_pnl = sum(t.get("profit_loss_pct", 0) for t in trades)
            total_wins = sum(1 for t in trades if t.get("profit_loss_pct", 0) > 0)
            summary_lines.append(f"- 거래별 수익률 합계: {total_pnl:+.2f}%p(포트폴리오 수익률 아님), "
                                 f"승률: {total_wins/len(trades)*100:.1f}%")
            
            summary_lines.append("- 상위 코인:")
            for coin, stats in top_coins[:3]:
                summary_lines.append(f"  - {coin}: {stats['pnl']:+.2f}% ({stats['trades']}건)")
            
            _coin_ranked, _coin_page = _ranked(coin_stats, top_n, sort_by)
            _pat_ranked, _pat_page = _ranked(pattern_stats, top_n, sort_by)
            return {
                "market_id": market_id,
                "days": days,
                "total_trades": len(trades),
                **_book_block,
                # [2026-10-18 F7] 기간 합계 — 내부 소비자 없는 tool 이라 바로 싣는다(daily/pattern/coin pnl 도 같은 합)
                "sum_of_trade_pct": round(total_pnl, 2),
                "mean_trade_pct": round(total_pnl / len(trades), 2),
                "aggregation": SUM_AGGREGATION_TRADES + " daily_stats / pattern_stats / coin_stats pnl are the same per-trade % sums.",
                "pnl_kind": "sum_of_trade_pct",
                "daily_stats": {d: {**v, "pnl": round(v["pnl"], 2)} for d, v in sorted(daily_stats.items())},
                "daily_stats_basis": {
                    "key": "session_date",
                    "timezone": _SESSION_TZ_NAME.get(market, "UTC"),
                    "bucket_basis": "trade exit time converted to the market's local trading date "
                                    "(us_stock = US Eastern, kr_stock = KST, crypto = UTC)",
                },
                "pattern_stats": _pat_ranked,
                "pattern_stats_page": _pat_page,
                "coin_stats": _coin_ranked,
                "coin_stats_page": _coin_page,
                "top_coins": top_coins,
                "top_patterns": top_patterns,
                "_llm_summary": "\n".join(summary_lines),
            }
            
    except Exception as e:
        logger.error(f"Failed to analyze trades for {market_id}: {e}")
        return mcp_error(MCPErrorCode.NO_DATA, str(e), market_id=market_id)

# ---------------------------------------------------------------------------
# Tool 등록 함수
# ---------------------------------------------------------------------------

def register_trade_history_tools(mcp, cache):
    """거래 내역 관련 Tool 등록"""
    # Phase 5+B (2026-05-07): 응답 데이터 기반 _next_actions 추천.
    from felpra_trading_mcp.tools.next_actions import (
        for_trade_history, for_analyze_trades,
        for_winning_trades, for_losing_trades,
    )
    # Phase D-E (2026-05-07): user-facing followup questions.
    from felpra_trading_mcp.tools.followup_questions import (
        fq_trade_history, fq_analyze_trades,
        fq_winning_trades, fq_losing_trades,
    )

    async def _trade_history_impl(
        market_id: str,
        limit: int = _TH_LIMIT_DEFAULT,
        action_filter: str = "all",
        min_pnl: Optional[float] = None,
        max_pnl: Optional[float] = None,
        hours_back: Optional[int] = None,
        symbol: Optional[str] = None,
        outcome: str = "all",
        book: Optional[str] = None,
    ) -> Dict[str, Any]:
        """get_trade_history 와 숨김 별칭(get_winning_trades·get_losing_trades)이 같이 쓰는 본문.

        outcome='win' = P&L ≥ +0.01% (min_pnl 을 주면 그 값), 'loss' = P&L ≤ −0.01% (max_pnl 을 주면 그 값).
        'all' + 기본값 = 종전 get_trade_history 와 같은 결과(pro 이상 — 무료는 아래 지연 공개 규칙).
        """
        if outcome == "win" and min_pnl is None:
            min_pnl = 0.01
        if outcome == "loss" and max_pnl is None:
            max_pnl = -0.01
        # [2026-11-02 노출 표면 3-3] 무료 = 청산된 거래만, 청산 후 24시간 지난 것만(지연 공개). 요청이 그보다 넓으면
        #   조용히 좁히고 무엇을 바꿨는지 _meta.applied_limits 에 적는다. pro 이상은 종전과 같다.
        applied_limits = free_trade_history_limits(action_filter, hours_back)
        exit_before = None
        if applied_limits is not None:
            action_filter = "sell"
            exit_before = applied_limits["cutoff_epoch"]
        # [2026-11-04 WO-3] 북 — 무료 지연 공개를 먼저 정하고 그 위에 북 조건을 더한다(01_design §2-1 티어 규칙)
        from felpra_trading_mcp.book_param import resolve_book
        book_scope, _book_err = resolve_book(book)
        if _book_err:
            return _book_err

        # 캐시 키 생성 — 해석된 북과 활성 여부를 넣는다(내부·외부가 같은 캐시를 쓴다)
        cache_key = (f"trade_history_{market_id}_{limit}_{action_filter}_{min_pnl}_{max_pnl}_{hours_back}_{symbol}"
                     f"_{exit_before}_{outcome}_{book_scope['book']}_{int(book_scope['active'])}")
        cached = cache.get(cache_key, ttl=CACHE_TTL_TRADE_HISTORY)
        if cached:
            logger.debug(f"Cache hit: {cache_key}")
            return cached

        # 파라미터 검증
        limit = min(max(1, limit), 1000)

        result = await asyncio.to_thread(
            _get_trade_history,
            market_id=market_id,
            limit=limit,
            action_filter=action_filter,
            min_pnl=min_pnl,
            max_pnl=max_pnl,
            hours_back=hours_back,
            symbol=symbol,
            exit_before=exit_before,
            book_scope=book_scope,
        )

        na_fn, fq_fn = {
            "win": (for_winning_trades, fq_winning_trades),
            "loss": (for_losing_trades, fq_losing_trades),
        }.get(outcome, (for_trade_history, fq_trade_history))
        wrapped = wrap_tool_response(
            result, "trade_history",
            _ai_summary_trades, _user_summary_trades,
            next_actions_fn=na_fn,
            followup_questions_fn=fq_fn,
        )
        # [2026-10-18 F7] 외부 요약은 합계를 '거래별 수익률 합(포트폴리오 수익률 아님)' 으로 말한다(내부는 동결 중 그대로)
        if isinstance(wrapped, dict) and isinstance(result, dict) and not result.get("error"):
            # 덮어쓰지 않고 합친다 — wrap 이 넣은 외부 전용 키(paper_trading_notice 등)를 지우지 않게(2026-10-19)
            prev_ext = wrapped.get("_external") if isinstance(wrapped.get("_external"), dict) else {}
            wrapped["_external"] = {**prev_ext, "ai_summary": _ai_summary_trades(result, external=True)}
        if applied_limits is not None and isinstance(wrapped, dict):
            _changes = list(applied_limits["changes"])
            # [2026-11-13 카나리 #24] 통계 스캔 상한도 적용된 제한이다 — 종전엔 stats_scope 문장에만 있었다
            if isinstance(result, dict) and result.get("total_available_is_lower_bound"):
                _changes.append({"param": "stats_scan_cap", "value": _TH_STATS_SCAN_CAP,
                                 "scope": "most recent matching trades per market",
                                 "note": "stats and total_available cover at most this many trades; the requested "
                                         "hours_back window may not be fully covered"})
            wrapped["_meta"] = {**(wrapped.get("_meta") or {}), "applied_limits": _changes}
        cache.set(cache_key, wrapped)
        return wrapped

    @mcp.tool(title='Trade History', annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "idempotentHint": True})
    async def get_trade_history(
        market_id: Annotated[str, Field(
            description='Market ID (crypto, kr_stock, us_stock; aliases coin/kr/us accepted)', json_schema_extra={'enum': ['crypto', 'kr_stock', 'us_stock']}
        )],
        outcome: Annotated[Literal["all", "win", "loss"], Field(
            description='Realized outcome filter: all (default), win (P&L >= +0.01%), loss (P&L <= -0.01%). '
                        'min_pnl / max_pnl override the threshold.'
        )] = "all",
        limit: Annotated[int, Field(
            description=('Max rows returned (default 50, max 1000). Rows are paginated; '
                         'see total_available / truncated. NOTE: stats (win_rate, avg_pnl) '
                         'are aggregated over the scanned set, not over the returned rows — '
                         'see stats_scope.')
        )] = _TH_LIMIT_DEFAULT,
        action_filter: Annotated[str, Field(
            description='Filter simulated executions by side (all, buy = position opens, sell = closes)', json_schema_extra={'enum': ['all', 'buy', 'sell']}
        )] = 'all',
        min_pnl: Annotated[Optional[float], Field(
            description='Min P&L % filter (e.g., -5.0)'
        )] = None,
        max_pnl: Annotated[Optional[float], Field(
            description='Max P&L % filter (e.g., 10.0)'
        )] = None,
        hours_back: Annotated[Optional[int], Field(
            description='Only trades within last N hours'
        )] = None,
        symbol: Annotated[Optional[str], Field(
            description='Filter by ticker symbol (e.g., "BTC", "AAPL"); case-insensitive'
        )] = None,
        book: Annotated[Optional[str], Field(
            description=BOOK_PARAM_DESCRIPTION, json_schema_extra={'enum': ['exploit', 'explore', 'legacy', 'all']}
        )] = None,
    ) -> TradeHistoryEnvelope:
        """
        Call this to check how the paper-trading book's closed trades actually turned out — realized P&L per
            trade with action / P&L / time / symbol filters, and outcome="win" | "loss" for winners or losers.
        Triggers (casual questions too): "what trades happened lately?", "최근 거래 내역 보여줘",
            "how did the BTC trades go?", "승률 어때?", "show me the trade log", "어디서 잃었어?",
            "how many trades won this week?".
        When to call: past trade review, single-symbol post-mortem, win-rate audits.
        Prerequisites: none.
        Next steps: market://{market_id}/signals/summary for the current signals.
        Caveats: paper-trading data only (not real money). limit capped at 1000. On the free plan only closed
            trades are returned, published 24 hours after the close (the response's _meta.applied_limits says
            what was adjusted).
        """
        return await _trade_history_impl(market_id=market_id, limit=limit, action_filter=action_filter,
                                         min_pnl=min_pnl, max_pnl=max_pnl, hours_back=hours_back, symbol=symbol,
                                         outcome=outcome, book=book)

    @mcp.tool(title='Trade Analysis', annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "idempotentHint": True})
    async def analyze_trades(
        market_id: Annotated[str, Field(
            description='Market ID (crypto, kr_stock, us_stock; aliases coin/kr/us accepted)', json_schema_extra={'enum': ['crypto', 'kr_stock', 'us_stock']}
        )],
        days: Annotated[int, Field(
            description='Analysis period in days (default 7, max 30)'
        )] = 7,
        top_n: Annotated[int, Field(
            description='How many symbols / patterns to list in coin_stats and pattern_stats (default 10, max 500); '
                        'the response carries total / returned / truncated.', ge=0, le=500
        )] = 10,
        sort_by: Annotated[str, Field(
            description='Ordering for coin_stats and pattern_stats: trades (default), sum_of_trade_pct or mean_trade_pct.',
            json_schema_extra={'enum': ['trades', 'sum_of_trade_pct', 'mean_trade_pct']}
        )] = "trades",
        book: Annotated[Optional[str], Field(
            description=BOOK_PARAM_DESCRIPTION, json_schema_extra={'enum': ['exploit', 'explore', 'legacy', 'all']}
        )] = None,
    ) -> TradeAnalysisEnvelope:
        """
        Purpose: Aggregate paper trades by day / pattern / symbol.
        Triggers (casual questions too): "how's the week been?", "이번 주 매매 성적 어때?",
            "which patterns are working?", "어떤 종목이 제일 잘 벌었어?", "break down the trades",
            "daily P&L summary?".
        When to call: pattern audits, period-over-period performance review.
        Prerequisites: get_trade_history is useful first for raw rows.
        Next steps: market://{market_id}/signals/feedback for the upstream signals.
        Caveats: max 30 days; empty result when no trades in the window.

        """
        from felpra_trading_mcp.book_param import resolve_book
        book_scope, _book_err = resolve_book(book)
        if _book_err:
            return _book_err
        cache_key = (f"trade_analysis_{market_id}_{days}_{top_n}_{sort_by}"
                     f"_{book_scope['book']}_{int(book_scope['active'])}")
        cached = cache.get(cache_key, ttl=CACHE_TTL_TRADE_HISTORY * 3)  # 분석은 좀 더 캐싱
        if cached:
            return cached

        days = min(max(1, days), 30)
        result = await asyncio.to_thread(_get_trade_analysis, market_id, days, top_n, sort_by, book_scope)

        wrapped = wrap_tool_response(
            result, "trade_history",
            _ai_summary_analysis, _user_summary_analysis,
            next_actions_fn=for_analyze_trades,
            followup_questions_fn=fq_analyze_trades,
        )
        cache.set(cache_key, wrapped)
        return wrapped
    
    # [2026-11-02 노출 표면 P2] 숨김 별칭 — 본문 = get_trade_history(outcome=...) 와 같은 호출(같은 캐시·같은 결과).
    @mcp.tool(title='Winning Trades (deprecated)', annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "idempotentHint": True})
    async def get_winning_trades(
        market_id: Annotated[str, Field(
            description='Market ID (crypto, kr_stock, us_stock; aliases coin/kr/us accepted)', json_schema_extra={'enum': ['crypto', 'kr_stock', 'us_stock']}
        )],
        limit: Annotated[int, Field(
            description='Max results (default 10)'
        )] = 10,
    ) -> Dict[str, Any]:
        """Deprecated alias — use get_trade_history(outcome="win")."""
        return await _trade_history_impl(market_id=market_id, limit=limit, outcome="win")

    @mcp.tool(title='Losing Trades (deprecated)', annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "idempotentHint": True})
    async def get_losing_trades(
        market_id: Annotated[str, Field(
            description='Market ID (crypto, kr_stock, us_stock; aliases coin/kr/us accepted)', json_schema_extra={'enum': ['crypto', 'kr_stock', 'us_stock']}
        )],
        limit: Annotated[int, Field(
            description='Max results (default 10)'
        )] = 10,
    ) -> Dict[str, Any]:
        """Deprecated alias — use get_trade_history(outcome="loss")."""
        return await _trade_history_impl(market_id=market_id, limit=limit, outcome="loss")

    logger.info("  [OK] Trade History tools registered")
