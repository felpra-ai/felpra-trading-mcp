# -*- coding: utf-8 -*-
"""
포지션 조회 Tool
================
시장별 현재 포지션을 조건에 맞게 조회

파라미터:
- market_id: 시장 (crypto, kr_stock, us_stock)
- min_roi, max_roi: 수익률 필터
- strategy: 전략 필터
- sort_by: 정렬 기준
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Annotated, Any, Dict, List, Optional, Literal

from pydantic import Field

from felpra_trading_mcp.config import (
    CACHE_TTL_POSITIONS,
    get_market_db_path,
    connect_readonly,
)
from felpra_trading_mcp.resources.resource_response import (
    mcp_error, MCPErrorCode, MCPErrorAction, wrap_tool_response,
    clamp_limit, hoist_constant_fields, truncation_fields,
)
from felpra_trading_mcp.tools.trade_history import SUM_AGGREGATION_POSITIONS, sum_fields_external

# [2026-09-22] 통계 표본과 반환 행수 분리 (trade_history 와 동일한 이유).
# ⚠️ profitable/losing/avg_pnl/avg_ai_score 는 **반환된 행에서** 계산된다.
# limit 만 내리면 "보유 종목 중 이익 비율" 이 50표본 통계로 바뀐다.
# ⇒ SQL 은 스캔 상한까지 읽어 통계를 내고, 응답에는 limit 만큼만 싣는다.
_POS_STATS_SCAN_CAP = 1000
_POS_LIMIT_DEFAULT = 50
_POS_LIMIT_MAX = 1000
# 저엔트로피 부수 상수만. 차원키(symbol 등)는 금지 (step1b 함정 ②)
_POS_HOISTABLE = ("entry_strategy", "current_strategy", "strategy_match", "ai_reason")
# [2026-11-04 WO-3] 북 파라미터 — 정의 단일 소스 = mcps/book_param.py
from felpra_trading_mcp.book_param import BOOK_PARAM_DESCRIPTION  # noqa: E402

# FastMCP introspects the function return annotation to build outputSchema.
try:
    from felpra_trading_mcp.schemas import LosingPositionsEnvelope, PositionDetailEnvelope, PositionsEnvelope, ProfitablePositionsEnvelope, StrategyDistributionEnvelope
except ImportError:  # pragma: no cover
    PositionsEnvelope = Dict[str, Any]  # type: ignore[assignment,misc]

logger = logging.getLogger("MarketMCP")

_MARKET_LABEL_KO = {"crypto": "암호화폐", "kr_stock": "한국 주식", "us_stock": "미국 주식"}


def _market_label(market_id: str) -> str:
    return _MARKET_LABEL_KO.get(market_id, market_id)


# ---------------------------------------------------------------------------
# AI / 사용자 요약
# ---------------------------------------------------------------------------

def _positions_total(data: dict) -> int:
    stats = data.get("stats", {}) or {}
    # _get_positions 는 total_positions, 단축 호출은 길이 기반. 둘 다 대응.
    if "total_positions" in stats:
        return int(stats.get("total_positions") or 0)
    if "total" in stats:
        return int(stats.get("total") or 0)
    return len(data.get("positions", []) or [])


def _roi_filter_label(data: dict) -> str:
    """[2026-10-18 첫접촉 T2] ROI 필터가 걸린 호출(get_profitable/losing_positions)이면 그 조건 문구.

    종전 요약은 필터를 보지 않아 이익 포지션만 고른 결과를 '69개 보유, 그중 69개(100%)가 이익' 으로 말했다
    (실제 보유 213). 필터가 있으면 '조건에 맞는 N개' 로만 말하고 비율은 내지 않는다.
    """
    f = data.get("filters") or {}
    lo, hi = f.get("min_roi"), f.get("max_roi")
    if lo is not None and hi is not None:
        return f"ROI {lo:+.2f}%~{hi:+.2f}%"
    if lo is not None:
        return f"ROI ≥ {lo:+.2f}%"
    if hi is not None:
        return f"ROI ≤ {hi:+.2f}%"
    return ""


def _ai_summary_positions(data: dict) -> str:
    market_id = data.get("market_id", "")
    stats = data.get("stats", {}) or {}
    total = _positions_total(data)
    flt = _roi_filter_label(data)
    if flt:
        return (f"{market_id} 시뮬레이션 포지션 중 {flt} 조건 {total}개 — avg {stats.get('avg_pnl', 0):+.2f}% "
                "(필터 결과 — 전체 보유 수·이익 비율은 get_positions)")
    return (
        f"{market_id} 시뮬레이션 포지션 {total}개 — "
        f"이익 {stats.get('profitable', 0)} / 손실 {stats.get('losing', 0)}, "
        f"avg {stats.get('avg_pnl', 0):+.2f}%"
    )


def _user_summary_positions(data: dict) -> str:
    market_id = data.get("market_id", "")
    label = _market_label(market_id)
    stats = data.get("stats", {}) or {}
    total = _positions_total(data)
    flt = _roi_filter_label(data)
    if total == 0:
        if flt:
            return f"{label} 시장에 {flt} 조건의 시뮬레이션 포지션이 없습니다."
        return f"{label} 시장에 현재 보유 중인 시뮬레이션 포지션이 없습니다."
    if flt:
        return (f"{label} 시장의 시뮬레이션 포지션 중 {flt} 조건에 맞는 것은 {total}개, "
                f"평균 수익률 {stats.get('avg_pnl', 0) or 0:+.2f}%입니다(필터 결과 — 전체 보유 현황은 get_positions).")
    profitable = stats.get("profitable", 0)
    avg = stats.get("avg_pnl", 0) or 0
    win_pct = round(profitable / total * 100) if total else 0
    return (
        f"{label} 시장에서 현재 {total}개 종목을 보유 중이며, 그 중 {profitable}개({win_pct}%)가 이익 상태이고 "
        f"평균 수익률은 {avg:+.2f}%입니다."
    )


def _ai_summary_position_detail(data: dict) -> str:
    coin = data.get("coin", "?")
    pos = data.get("position", {}) or {}
    return (
        f"{coin} 포지션 — 수익률 {pos.get('profit_loss_pct', 0):+.2f}%, "
        f"개시 시 전략 {pos.get('entry_strategy') or '?'}, AI 점수 {pos.get('ai_score', 0):.2f}"
    )


def _user_summary_position_detail(data: dict) -> str:
    coin = data.get("coin", "?")
    pos = data.get("position", {}) or {}
    pnl = pos.get("profit_loss_pct", 0) or 0
    holding = pos.get("holding_time_str", "?")
    state = "이익" if pnl > 0 else ("손실" if pnl < 0 else "보합")
    return f"{coin} 종목은 현재 {pnl:+.2f}% {state} 상태이며 {holding} 동안 보유 중입니다."


def _ai_summary_strategy_dist(data: dict) -> str:
    dist = data.get("distribution", []) or []
    if not dist:
        return f"{data.get('market_id', '')} 전략 분포 — 비어있음"
    top = dist[0]
    return (
        f"{data.get('market_id', '')} 보유 포지션 개시 시 전략 {len(dist)}종 — "
        f"top: {top.get('strategy', '?')} {top.get('count', 0)}개 (평균 미실현 {top.get('avg_unrealized_pnl_pct', 0):+.2f}%, "
        f"현재 이익 중 {top.get('share_in_profit_unrealized_pct', 0):.1f}% — 미실현, 승률 아님)"
    )


def _user_summary_strategy_dist(data: dict) -> str:
    label = _market_label(data.get("market_id", ""))
    dist = data.get("distribution", []) or []
    if not dist:
        return f"{label} 시장에 현재 활성화된 전략이 없습니다."
    top = dist[0]
    return (f"{label} 시장 보유 포지션의 개시 시 전략은 '{top.get('strategy', '?')}'가 {top.get('count', 0)}개로 가장 많습니다"
            f"(수익률은 미실현 평가).")


# ---------------------------------------------------------------------------
# 포지션 조회 함수
# ---------------------------------------------------------------------------

def _get_positions(
    market_id: str,
    min_roi: Optional[float] = None,
    max_roi: Optional[float] = None,
    strategy: Optional[str] = None,
    sort_by: str = "profit_loss_pct",
    sort_order: str = "desc",
    limit: Optional[int] = None,
    book_scope: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """포지션 조회 (필터링 및 정렬 지원). book_scope = [WO-3] resolve_book 결과(active 일 때만 북 조건·행 book·표기)."""
    # [2026-09-22] limit 상한 — 종전에는 상한이 없어 외부가 limit=100000 으로
    # 전 구간을 한 응답에 긁을 수 있었다 (prediction_ledger/bulk_export 는 이미
    # _MAX_PAGE 로 막고 있었고, 이 두 툴만 뚫려 있었다).
    limit = clamp_limit(limit, _POS_LIMIT_DEFAULT, _POS_LIMIT_MAX)
    db_path = get_market_db_path(market_id)
    logger.info("[MCP] get_positions market_id=%s db_path=%s", market_id, db_path)
    # [2026-08-10] .exists() 게이트 제거 — db_path 는 PG 라우팅용 논리 키
    # (connect_readonly 가 PG 스키마로 라우팅, 실파일 안 엶 — trade_history.py 동일 수리)
    if not db_path:
        return mcp_error(MCPErrorCode.DB_NOT_FOUND, f"Trading DB not found for market: {market_id}", fallback_tool="market://all/summary", available_markets=["crypto", "kr_stock", "us_stock"])

    try:
        with connect_readonly(db_path) as conn:

            # 테이블에 존재하는 컬럼만 SELECT (시장별 스키마 차이 대응)
            cursor_info = conn.execute(
                "SELECT name FROM pragma_table_info('virtual_positions')"
            )
            existing_columns = {row[0] for row in cursor_info.fetchall()}
            wanted = [
                "symbol", "entry_price", "current_price", "profit_loss_pct",
                "quantity", "entry_timestamp", "holding_duration",
                "target_price", "stop_loss_price", "max_profit_pct",
                "ai_score", "ai_reason", "entry_strategy", "current_strategy",
                "strategy_match", "strategy_switch_count", "evolution_level",
                "fractal_score", "mtf_score", "cross_score", "entry_confidence",
            ]
            split = bool(book_scope and book_scope.get("active"))
            if split:
                wanted.append("book")
            select_cols = [c for c in wanted if c in existing_columns]
            if not select_cols:
                return mcp_error(MCPErrorCode.TABLE_NOT_FOUND, "virtual_positions has no expected columns", action=MCPErrorAction.CHECK, action_value="market://info", market_id=market_id)
            cols_str = ", ".join(select_cols)
            query = f"""
                SELECT {cols_str}
                FROM virtual_positions
                WHERE 1=1
            """
            params: List[Any] = []
            if split:
                from felpra_trading_mcp.book_param import sql_condition
                _bsql, _bparams = sql_condition(book_scope["book"])
                query += _bsql
                params.extend(_bparams)
            
            # 수익률 필터
            if min_roi is not None:
                query += " AND profit_loss_pct >= ?"
                params.append(min_roi)
            if max_roi is not None:
                query += " AND profit_loss_pct <= ?"
                params.append(max_roi)
            
            # 전략 필터
            if strategy:
                query += " AND (current_strategy = ? OR entry_strategy = ?)"
                params.append(strategy)
                params.append(strategy)
            
            # 정렬
            valid_sort_cols = ["profit_loss_pct", "entry_timestamp", "holding_duration", "ai_score"]
            if sort_by not in valid_sort_cols:
                sort_by = "profit_loss_pct"
            order = "DESC" if sort_order.lower() == "desc" else "ASC"
            query += f" ORDER BY {sort_by} {order} LIMIT ?"
            # 통계 표본용 스캔 — 사용자 limit 과 분리 (위 상수 주석 참조)
            params.append(max(limit, _POS_STATS_SCAN_CAP))
            
            cursor = conn.execute(query, params)
            positions = []
            
            for row in cursor.fetchall():
                pos = dict(row)
                # symbol 우선 (coin 컬럼 제거됨)
                sym = pos.get("symbol") or pos.get("coin", "?")
                pos["symbol"] = sym
                
                # 보유 시간 포맷
                duration = pos.get("holding_duration", 0) or 0
                hours = duration // 3600
                mins = (duration % 3600) // 60
                pos["holding_time_str"] = f"{hours}h {mins}m"
                
                # 진입 시간 포맷
                if pos.get("entry_timestamp"):
                    pos["entry_time_str"] = datetime.fromtimestamp(
                        pos["entry_timestamp"]
                    ).strftime("%m/%d %H:%M")
                
                # 목표 달성률 계산
                target = pos.get("target_price", 0) or 0
                current = pos.get("current_price", 0) or 0
                entry = pos.get("entry_price", 0) or 0
                
                if target > entry and entry > 0:
                    progress = (current - entry) / (target - entry) * 100
                    pos["target_progress"] = round(min(progress, 100), 1)
                else:
                    pos["target_progress"] = None
                if split:
                    pos["book"] = pos.get("book") or "legacy"

                positions.append(pos)
            
            # 통계 계산
            if positions:
                total_pnl = sum(p.get("profit_loss_pct", 0) for p in positions)
                profitable = sum(1 for p in positions if p.get("profit_loss_pct", 0) > 0)
                avg_pnl = total_pnl / len(positions)
                avg_ai_score = sum(p.get("ai_score", 0) or 0 for p in positions) / len(positions)
                
                stats = {
                    "total_positions": len(positions),
                    "profitable": profitable,
                    "losing": len(positions) - profitable,
                    "total_pnl": round(total_pnl, 2),
                    "avg_pnl": round(avg_pnl, 2),
                    "avg_ai_score": round(avg_ai_score, 2),
                    # [2026-10-18 카나리 후속 F7] 외부엔 정의가 붙은 합·평균(내부 모양은 동결 중 그대로)
                    "_external": sum_fields_external(total_pnl, avg_pnl, SUM_AGGREGATION_POSITIONS),
                }
            else:
                stats = {
                    "total_positions": 0,
                    "profitable": 0,
                    "losing": 0,
                    "total_pnl": 0,
                    "avg_pnl": 0,
                    "avg_ai_score": 0,
                    "_external": sum_fields_external(0.0, 0.0, SUM_AGGREGATION_POSITIONS),
                }
            
            # [2026-09-22] 행만 페이지로 자른다. stats 는 스캔 전체 기준 유지.
            page = positions[:limit]
            common = hoist_constant_fields(page, _POS_HOISTABLE)
            trunc = truncation_fields(
                returned=len(page),
                total=len(positions),
                limit=limit,
                maximum=_POS_LIMIT_MAX,
                hint=("strategy / min_roi / max_roi 로 범위를 좁히세요 "
                      "(stats 는 보유 전체 기준입니다)."),
                total_is_lower_bound=len(positions) >= _POS_STATS_SCAN_CAP,
            )

            # LLM용 요약
            summary_lines = [
                f"[{market_id.upper()} 포지션] {len(positions)}개 보유 / {len(page)}개 반환",
                f"- 이익/손실: {stats['profitable']}개 / {stats['losing']}개",
                f"- 평균 수익률: {stats['avg_pnl']:+.2f}%",
                f"- 평균 AI 점수: {stats['avg_ai_score']:.2f}",
            ]
            
            for p in page[:5]:
                sym = p.get("symbol") or p.get("coin", "?")
                pnl = p.get("profit_loss_pct", 0)
                strategy = p.get("entry_strategy") or "?"  # [10-20 K12] current_strategy 는 기록 결함
                progress = p.get("target_progress")
                progress_str = f", 목표 {progress}%" if progress else ""
                summary_lines.append(f"  - {sym}: {pnl:+.2f}% ({strategy}{progress_str})")
            
            _book_block = {}
            if split:
                from felpra_trading_mcp.book_param import book_scope as _book_scope_block, normalize_market_id
                _book_block = {"book_scope": _book_scope_block(book_scope, normalize_market_id(market_id))}
            return {
                "market_id": market_id,
                "positions": page,
                "stats": stats,
                **_book_block,
                "stats_scope": (
                    f"stats are aggregated over all {len(positions)} open positions "
                    f"(scan cap {_POS_STATS_SCAN_CAP}); positions[] carries the first "
                    f"{len(page)} of them"
                ),
                **trunc,
                **({"common": common,
                    "common_note": ("common 의 값은 positions 의 모든 행에 적용됩니다"
                                    "(행에서는 생략). 행에 같은 키가 있으면 행 값이 우선합니다.")}
                   if common else {}),
                "filters": {
                    "min_roi": min_roi,
                    "max_roi": max_roi,
                    "strategy": strategy,
                    "sort_by": sort_by,
                    "sort_order": sort_order,
                    "limit": limit,
                },
                "_llm_summary": "\n".join(summary_lines),
            }
            
    except Exception as e:
        logger.error(f"Failed to get positions for {market_id}: {e}")
        return mcp_error(MCPErrorCode.NO_DATA, str(e), market_id=market_id)

def _get_position_detail(market_id: str, coin: str) -> Dict[str, Any]:
    """특정 코인의 포지션 상세 정보"""
    db_path = get_market_db_path(market_id)

    # [2026-08-10] .exists() 게이트 제거 — 위 _get_positions 와 동일한 이유
    if not db_path:
        return mcp_error(MCPErrorCode.DB_NOT_FOUND, f"DB not found for market: {market_id}", fallback_tool="market://all/summary", available_markets=["crypto", "kr_stock", "us_stock"])

    try:
        with connect_readonly(db_path) as conn:

            # 포지션 정보 (virtual_positions는 symbol 컬럼 사용)
            cursor = conn.execute("""
                SELECT * FROM virtual_positions WHERE symbol = ?
            """, (coin.upper(),))
            
            row = cursor.fetchone()
            if not row:
                return mcp_error(MCPErrorCode.SYMBOL_NOT_FOUND, f"Position not found for {coin} in {market_id}", action=MCPErrorAction.FALLBACK, action_value=f"get_positions(market_id='{market_id}')", fallback_tool=f"get_signals(market_id='{market_id}', coin='{coin}')", market_id=market_id)
            
            position = dict(row)
            # [2026-11-04 WO-3] SELECT * 라 WO-2 태그 6칸(book·book_reasons·route_rule_version·signal_ts·exec_propensity·
            #   joint_propensity)이 이미 실린다. 발효 스위치가 켜지면 태그 없는 포지션의 book 을 'legacy' 로 적는다(목록 툴과 같은 표기).
            from felpra_trading_mcp.book_param import split_metrics_enabled
            if split_metrics_enabled() and "book" in position:
                position["book"] = position.get("book") or "legacy"

            # 보유 시간 포맷
            duration = position.get("holding_duration", 0) or 0
            hours = duration // 3600
            mins = (duration % 3600) // 60
            position["holding_time_str"] = f"{hours}h {mins}m"
            
            # 최근 거래 내역 (해당 코인)
            cursor = conn.execute("""
                SELECT action, profit_loss_pct, exit_timestamp, ai_reason
                FROM virtual_trade_history
                WHERE symbol = ?
                ORDER BY exit_timestamp DESC
                LIMIT 5
            """, (coin.upper(),))
            
            recent_trades = [dict(r) for r in cursor.fetchall()]
            
            # 최근 매매 판단
            cursor = conn.execute("""
                SELECT decision, ai_reason, regime_name, timestamp
                FROM virtual_trade_decisions
                WHERE symbol = ?
                ORDER BY timestamp DESC
                LIMIT 3
            """, (coin.upper(),))
            
            recent_decisions = [dict(r) for r in cursor.fetchall()]
            
            # LLM 요약
            pnl = position.get("profit_loss_pct", 0)
            strategy = position.get("entry_strategy") or "?"  # [10-20 K12] current_strategy 는 기록 결함
            ai_score = position.get("ai_score", 0)
            ai_reason = position.get("ai_reason", "")
            
            summary_lines = [
                f"[{coin.upper()} 포지션 상세]",
                f"- 현재 수익률: {pnl:+.2f}%",
                f"- 전략: {strategy}",
                f"- AI 점수: {ai_score:.2f}",
                f"- AI 판단: {ai_reason[:100] if ai_reason else 'N/A'}",
                f"- 보유 시간: {position['holding_time_str']}",
            ]
            
            if recent_trades:
                summary_lines.append(f"- 최근 {len(recent_trades)}건 거래 이력 있음")
            
            return {
                "market_id": market_id,
                "coin": coin.upper(),
                "position": position,
                "recent_trades": recent_trades,
                "recent_decisions": recent_decisions,
                "_llm_summary": "\n".join(summary_lines),
            }
            
    except Exception as e:
        logger.error(f"Failed to get position detail for {coin} in {market_id}: {e}")
        return mcp_error(MCPErrorCode.NO_DATA, str(e), market_id=market_id, symbol=coin)

def _get_strategy_distribution(market_id: str) -> Dict[str, Any]:
    """전략별 포지션 분포"""
    db_path = get_market_db_path(market_id)

    # [2026-08-10] .exists() 게이트 제거 — 위 _get_positions 와 동일한 이유
    if not db_path:
        return mcp_error(MCPErrorCode.DB_NOT_FOUND, f"DB not found for market: {market_id}", fallback_tool="market://all/summary", available_markets=["crypto", "kr_stock", "us_stock"])

    try:
        with connect_readonly(db_path) as conn:

            # [2026-10-20 카나리 K5·K12] 묶음 기준 = entry_strategy(진입 시 기록). current_strategy 는 매수 INSERT 가
            #   비워 두고 재로드가 'trend' 로 채워 3시장 사실상 전부 'trend' 였다(기록 결함, Core 수리 대기).
            #   보유 비율은 **미실현**(현재가 평가)이다 — 종전 'win_rate'(승률) 표기는 10-19 76.2% → 10-20 16.2% 로
            #   하루 사이 뒤집혔다. 실현 승률은 analyze_trades·get_performance_metrics.
            cursor = conn.execute("""
                SELECT COALESCE(NULLIF(entry_strategy, ''), 'unknown') AS strategy,
                       COUNT(*) as count,
                       AVG(profit_loss_pct) as avg_pnl,
                       SUM(CASE WHEN profit_loss_pct > 0 THEN 1 ELSE 0 END) as in_profit
                FROM virtual_positions
                GROUP BY 1
                ORDER BY count DESC
            """)

            distribution = []
            for row in cursor.fetchall():
                d = dict(row)
                d["avg_unrealized_pnl_pct"] = round(d.pop("avg_pnl") or 0, 2)
                d["share_in_profit_unrealized_pct"] = (
                    round(d["in_profit"] / d["count"] * 100, 1) if d["count"] > 0 else 0)
                distribution.append(d)

            # LLM 요약
            summary_lines = [f"[{market_id.upper()} 보유 포지션 개시 시 전략 분포 — 미실현]"]
            for d in distribution:
                summary_lines.append(
                    f"- {d.get('strategy', 'unknown')}: {d.get('count', 0)}개, 평균 미실현 "
                    f"{d.get('avg_unrealized_pnl_pct', 0):+.2f}%, 현재 이익 중 {d.get('share_in_profit_unrealized_pct', 0):.1f}%")

            return {
                "market_id": market_id,
                "distribution": distribution,
                "distribution_basis": ("Open positions grouped by entry_strategy. avg_unrealized_pnl_pct and "
                                       "share_in_profit_unrealized_pct are mark-to-market on open positions — not a win "
                                       "rate of closed trades (see analyze_trades / get_performance_metrics)."),
                "_llm_summary": "\n".join(summary_lines),
            }

    except Exception as e:
        logger.error(f"Failed to get strategy distribution for {market_id}: {e}")
        return mcp_error(MCPErrorCode.NO_DATA, str(e), market_id=market_id)

# ---------------------------------------------------------------------------
# Tool 등록 함수
# ---------------------------------------------------------------------------

def register_position_tools(mcp, cache):
    """포지션 관련 Tool 등록"""
    # Phase 5+B (2026-05-07): 응답 데이터 기반 _next_actions 추천.
    from felpra_trading_mcp.tools.next_actions import (
        for_positions, for_position_detail, for_profitable_positions,
        for_losing_positions, for_strategy_distribution,
    )
    # Phase D-E (2026-05-07): user-facing followup questions.
    from felpra_trading_mcp.tools.followup_questions import (
        fq_positions, fq_position_detail, fq_profitable_positions,
        fq_losing_positions, fq_strategy_distribution,
    )
    
    async def _positions_impl(
        market_id: str,
        min_roi: Optional[float] = None,
        max_roi: Optional[float] = None,
        strategy: Optional[str] = None,
        sort_by: str = "profit_loss_pct",
        sort_order: Optional[str] = None,
        limit: int = _POS_LIMIT_DEFAULT,
        pnl: str = "all",
        book: Optional[str] = None,
    ) -> Dict[str, Any]:
        """get_positions 와 숨김 별칭(get_profitable_positions·get_losing_positions)이 같이 쓰는 본문.

        pnl='profit' = ROI ≥ +0.01% (min_roi 를 주면 그 값), 'loss' = ROI ≤ −0.01% (max_roi 를 주면 그 값)·
        기본 정렬 오름차순(손실 큰 것부터). 'all' + 기본값 = 종전 get_positions 와 같은 결과.
        """
        if pnl == "profit" and min_roi is None:
            min_roi = 0.01
        if pnl == "loss" and max_roi is None:
            max_roi = -0.01
        if sort_order is None:
            sort_order = "asc" if pnl == "loss" else "desc"
        from felpra_trading_mcp.book_param import resolve_book
        book_scope, _book_err = resolve_book(book)
        if _book_err:
            return _book_err
        # 해석된 북과 활성 여부를 키에 넣는다 — 내부·외부가 같은 캐시를 쓴다(mcps/caller.py 머리 경고)
        cache_key = (f"positions_{market_id}_{min_roi}_{max_roi}_{strategy}_{sort_by}_{sort_order}_{limit}_{pnl}"
                     f"_{book_scope['book']}_{int(book_scope['active'])}")
        cached = cache.get(cache_key, ttl=CACHE_TTL_POSITIONS)
        if cached:
            logger.debug(f"Cache hit: {cache_key}")
            return cached

        limit = min(max(1, limit), 1000)

        result = await asyncio.to_thread(
            _get_positions,
            market_id=market_id,
            min_roi=min_roi,
            max_roi=max_roi,
            strategy=strategy,
            sort_by=sort_by,
            sort_order=sort_order,
            limit=limit,
            book_scope=book_scope,
        )

        na_fn, fq_fn = {
            "profit": (for_profitable_positions, fq_profitable_positions),
            "loss": (for_losing_positions, fq_losing_positions),
        }.get(pnl, (for_positions, fq_positions))
        wrapped = wrap_tool_response(
            result, "positions",
            _ai_summary_positions, _user_summary_positions,
            next_actions_fn=na_fn,
            followup_questions_fn=fq_fn,
        )
        cache.set(cache_key, wrapped)
        return wrapped

    @mcp.tool(title='Positions', annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "idempotentHint": True})
    async def get_positions(
        market_id: Annotated[str, Field(
            description='Market ID (crypto, kr_stock, us_stock). Aliases coin/kr/us and any letter case are accepted.', json_schema_extra={'enum': ['crypto', 'kr_stock', 'us_stock']}
        )],
        pnl: Annotated[Literal["all", "profit", "loss"], Field(
            description='Open P&L filter: all (default), profit (ROI >= +0.01%), loss (ROI <= -0.01%, worst first). '
                        'min_roi / max_roi override the threshold.'
        )] = "all",
        min_roi: Annotated[Optional[float], Field(
            description='Min ROI % filter (e.g., -5.0)'
        )] = None,
        max_roi: Annotated[Optional[float], Field(
            description='Max ROI % filter (e.g., 10.0)'
        )] = None,
        strategy: Annotated[Optional[str], Field(
            description='Strategy filter (e.g., trend, scalping)'
        )] = None,
        sort_by: Annotated[str, Field(
            description='Sort field (profit_loss_pct, entry_timestamp, holding_duration, ai_score)'
        )] = 'profit_loss_pct',
        sort_order: Annotated[Optional[str], Field(
            description='Sort direction (desc, asc). Default: desc, or asc when pnl=loss.'
        )] = None,
        limit: Annotated[int, Field(
            description=('Max rows returned (default 50, max 1000). Rows are paginated; '
                         'see total_available / truncated. NOTE: stats (profitable, '
                         'avg_pnl, avg_ai_score) are aggregated over all open positions, '
                         'not over the returned rows — see stats_scope.')
        )] = _POS_LIMIT_DEFAULT,
        book: Annotated[Optional[str], Field(
            description=BOOK_PARAM_DESCRIPTION, json_schema_extra={'enum': ['exploit', 'explore', 'legacy', 'all']}
        )] = None,
    ) -> PositionsEnvelope:
        """
        Call this when the user asks what the paper-trading book holds right now — open positions with their
            unrealized P&L, filterable by profit / loss, ROI range and strategy.
        Triggers (casual questions too): "what are you holding?", "current positions?",
            "뭐 들고 있어?", "what's the exposure / portfolio?", "any winners / losers right now?",
            "지금 뭐가 물려 있어?", "how's the book doing?". Paper-trading positions (NOT real money).
        When to call: position dashboards, drawdown checks, exposure audits; pnl="loss" for "what's underwater?",
            pnl="profit" for "what's winning?".
        Prerequisites: market://{market_id}/status is useful first for context.
        Next steps: get_position_detail, get_strategy_distribution.
        Caveats: paper-trading data only. Positions are not real money holdings.
        """
        return await _positions_impl(market_id=market_id, min_roi=min_roi, max_roi=max_roi, strategy=strategy,
                                     sort_by=sort_by, sort_order=sort_order, limit=limit, pnl=pnl, book=book)

    @mcp.tool(title='Position Detail', annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "idempotentHint": True})
    async def get_position_detail(
        market_id: Annotated[str, Field(
            description='Market ID (crypto, kr_stock, us_stock; aliases coin/kr/us accepted)', json_schema_extra={'enum': ['crypto', 'kr_stock', 'us_stock']}
        )],
        coin: Annotated[Optional[str], Field(
            description='Legacy alias of symbol (kept for backward compatibility)'
        )] = None,
        symbol: Annotated[Optional[str], Field(
            description='Asset identifier (preferred; e.g., BTC, ETH, AAPL)'
        )] = None,
    ) -> PositionDetailEnvelope:
        """
        Purpose: Per-symbol paper position deep-dive (position + recent trades + decisions).
        Triggers (casual questions too): "how's the BTC position doing?", "삼성전자 얼마나 벌고 있어?",
            "why are you holding X?", "그 종목 지금 수익률 어때?", "tell me about the AAPL position".
        When to call: full context for one ticker.
        Prerequisites: confirm the symbol holds a position via get_positions.
        Next steps: explain_decision (include=["history","roles"]).
        Caveats: returns an error envelope when no position exists for the symbol.

        """
        _symbol = symbol or coin
        if not _symbol:
            return mcp_error(
                MCPErrorCode.MISSING_REQUIRED_FIELD,
                "Provide 'symbol' (preferred) or legacy alias 'coin'",
                action=MCPErrorAction.FALLBACK,
                action_value=f"get_positions(market_id='{market_id}')",
                fallback_tool="get_positions",
            )
        cache_key = f"position_detail_{market_id}_{_symbol}"
        cached = cache.get(cache_key, ttl=CACHE_TTL_POSITIONS)
        if cached:
            return cached

        result = await asyncio.to_thread(_get_position_detail, market_id, _symbol)
        wrapped = wrap_tool_response(
            result, "positions",
            _ai_summary_position_detail, _user_summary_position_detail,
            next_actions_fn=for_position_detail,
            followup_questions_fn=fq_position_detail,
        )
        cache.set(cache_key, wrapped)
        return wrapped
    
    # [2026-11-02 노출 표면 P2] 숨김 별칭 — 목록에 나오지 않고 호출은 받는다(tier_registry.TOOL_ALIASES · 응답 _meta.deprecated).
    #   본문 = get_positions(pnl=...) 와 같은 호출(같은 캐시·같은 결과).
    @mcp.tool(title='Profitable Positions (deprecated)', annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "idempotentHint": True})
    async def get_profitable_positions(
        market_id: Annotated[str, Field(
            description='Market ID (crypto, kr_stock, us_stock; aliases coin/kr/us accepted)', json_schema_extra={'enum': ['crypto', 'kr_stock', 'us_stock']}
        )],
        limit: Annotated[int, Field(
            description='Max results (default 20)'
        )] = 20,
    ) -> Dict[str, Any]:
        """Deprecated alias — use get_positions(pnl="profit")."""
        return await _positions_impl(market_id=market_id, pnl="profit", limit=limit)

    @mcp.tool(title='Losing Positions (deprecated)', annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "idempotentHint": True})
    async def get_losing_positions(
        market_id: Annotated[str, Field(
            description='Market ID (crypto, kr_stock, us_stock; aliases coin/kr/us accepted)', json_schema_extra={'enum': ['crypto', 'kr_stock', 'us_stock']}
        )],
        limit: Annotated[int, Field(
            description='Max results (default 20)'
        )] = 20,
    ) -> Dict[str, Any]:
        """Deprecated alias — use get_positions(pnl="loss")."""
        return await _positions_impl(market_id=market_id, pnl="loss", limit=limit)

    @mcp.tool(title='Strategy Distribution', annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "idempotentHint": True})
    async def get_strategy_distribution(
        market_id: Annotated[str, Field(
            description='Market ID (crypto, kr_stock, us_stock; aliases coin/kr/us accepted)', json_schema_extra={'enum': ['crypto', 'kr_stock', 'us_stock']}
        )],
    ) -> StrategyDistributionEnvelope:
        """
        Purpose: Per-strategy breakdown across current paper positions (count, avg P&L, win rate per strategy).
        Triggers (casual questions too): "what strategies are you running?", "무슨 전략 돌리고 있어?",
            "which strategy holds the most positions?", "전략별 성적 어때?", "is one strategy dominating?".
        When to call: diversification audit, per-strategy performance check.
        Prerequisites: get_positions is useful first for raw rows.
        Next steps: market://{market_id}/derived/strategy-fitness, signals/feedback.
        Caveats: empty distribution when no positions are open.

        """
        cache_key = f"strategy_distribution_{market_id}"
        cached = cache.get(cache_key, ttl=CACHE_TTL_POSITIONS)
        if cached:
            return cached

        result = await asyncio.to_thread(_get_strategy_distribution, market_id)
        wrapped = wrap_tool_response(
            result, "positions",
            _ai_summary_strategy_dist, _user_summary_strategy_dist,
            next_actions_fn=for_strategy_distribution,
            followup_questions_fn=fq_strategy_distribution,
        )
        cache.set(cache_key, wrapped)
        return wrapped
    
    logger.info("  [OK] Position tools registered")
