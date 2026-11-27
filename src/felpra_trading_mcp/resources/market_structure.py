# -*- coding: utf-8 -*-
"""
시장 구조 Resource
===================
ETF/바스켓/도미넌스 구조 분석 데이터 제공

데이터 소스:
- market_structure_summary.json: 시장별 구조 요약
- group_analysis.db: 그룹별 상세 분석
"""

from __future__ import annotations

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional
from pathlib import Path

from felpra_trading_mcp.config import (
    STRUCTURE_SUMMARY_PATHS,
    ANALYSIS_DB_PATHS,
    get_structure_summary_path,
    get_analysis_db_path,
    connect_readonly,
)
from felpra_trading_mcp.resources.resource_response import to_resource_text, mcp_error, MCPErrorCode, MCPErrorAction, wrap_with_ai_summary, wrap_flat

logger = logging.getLogger("MarketMCP")

# 경량 파일 I/O 전용 스레드풀 — 시그널 DB 스캔 등 무거운 작업이
# 기본 스레드풀을 점유해도 구조 요약(JSON 20KB) 읽기가 차단되지 않도록 분리
_light_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mkt_structure")


def _load_structure_summary(market_id: str) -> Dict[str, Any]:
    path = get_structure_summary_path(market_id)
    if not path or not path.exists():
        return mcp_error(
            MCPErrorCode.DB_NOT_FOUND,
            f"Structure summary not found for {market_id}",
            action=MCPErrorAction.FALLBACK,
            fallback_tool="market://structure/all",
            fallback_note="전체 구조 요약에서 해당 시장 확인",
        )
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data["_llm_summary"] = _generate_structure_summary_text(data)
        return data
    except Exception as e:
        logger.error("Failed to load structure summary for %s: %s", market_id, e)
        return mcp_error(
            MCPErrorCode.DB_NOT_FOUND,
            str(e),
            action=MCPErrorAction.RETRY,
            action_value="30",
        )


def _generate_structure_summary_text(data: Dict[str, Any]) -> str:
    try:
        market = data.get("market", "unknown")
        overall = data.get("overall", {})
        groups = data.get("groups", {})

        lines = [
            f"[{market} 시장 구조 요약] 업데이트: {data.get('updated_at', 'N/A')}",
            f"- 전체 구조: {overall.get('regime', 'N/A')} (점수: {overall.get('score', 0):.2f})",
        ]

        for gid, ginfo in groups.items():
            dominant = ginfo.get("regime_dominant", "N/A")
            avg = ginfo.get("regime_avg", 0)
            confidence = ginfo.get("confidence", 0)
            lines.append(
                f"- {gid}: {dominant}, avg={avg:.2f}, confidence={confidence:.2f}"
            )
            timing = ginfo.get("timing_signal", "")
            if timing:
                lines.append(f"  timing: {timing}")

        for extra_key, label in [
            ("concentration", "집중도"),
            ("index_spread", "지수확산"),
            ("dominance", "도미넌스"),
            ("breadth", "시장폭"),
            ("alt_strength", "알트강도"),
        ]:
            extra = data.get(extra_key)
            if isinstance(extra, dict):
                state = extra.get("state", "N/A")
                lines.append(f"- {label}: {state}")

        return "\n".join(lines)
    except Exception as e:
        return f"요약 생성 실패: {e}"


def _load_group_analysis(market_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    key = f"{market_id.replace('_stock', '_structure').replace('crypto', 'coin_structure')}"
    db_path = get_analysis_db_path(key)
    if not db_path:  # [2026-07-03] PG 논리 키 — 파일 존재 검사 제거
        return []
    try:
        # Read-only URI: analysis pipeline writer와 lock contention 없이 동시 read
        with connect_readonly(db_path, timeout=10) as conn:
            rows = conn.execute(
                """SELECT symbol, interval, timestamp,
                          regime_stage, regime_label, sentiment, sentiment_label,
                          integrated_direction
                   FROM analysis
                   ORDER BY timestamp DESC
                   LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
    except Exception as e:
        logger.error("Group analysis query failed for %s: %s", market_id, e)
        return []


# ---------------------------------------------------------------------------
# AI Summary
# ---------------------------------------------------------------------------

def _ai_summary_structure(data: dict) -> str:
    market = data.get("market", "unknown")
    overall = data.get("overall", {})
    regime = overall.get("regime", "unknown")
    score = overall.get("score", 0)
    groups = data.get("groups", {})
    group_count = len(groups)
    top = list(groups.items())[:2]
    top_parts = [f"{k}({v.get('regime_dominant', '?')})" for k, v in top]
    return f"{market} 구조: 레짐={regime}(점수 {score:.2f}), 그룹 {group_count}개. 상위: {', '.join(top_parts)}."


def _ai_summary_structure_group(data: dict) -> str:
    """[2026-11-13 카나리 #26] 그룹 화면 요약 — 종전엔 시장 요약 함수를 그대로 써 그룹 화면에 없는 `overall` 을 읽고
    "레짐=unknown(점수 0.00)" 이라 했다(본문 regime_avg 3.83). 그룹 자신의 값으로 쓴다."""
    market = data.get("market", "unknown")
    gid, g = next(iter((data.get("groups") or {}).items()), (None, {}))
    if not gid:
        return f"{market} 구조 그룹: 데이터 없음."
    ra = g.get("regime_avg")
    ra_txt = f"{float(ra):.2f}" if isinstance(ra, (int, float)) else "n/a"
    n = len(g.get("symbol_names_ko") or {}) or g.get("symbols")
    return (f"{market} 구조 그룹 {gid}: 우세 레짐={g.get('regime_dominant', 'n/a')}, regime_avg={ra_txt}"
            f"(7단계 평균, 중립 4), 신뢰도={g.get('confidence', 'n/a')}, 종목 {n}개.")


def _dedupe_case(d: Any) -> Any:
    """[2026-11-13 카나리 #26] 대소문자만 다른 중복 종목 키(AAPL·aapl)를 하나로 — 원천은 수집 표(fundamentals)의
    소문자 중복 행(us 607행)이고 분석기 멤버 수집이 대소문자를 구분한다(market_structure/runner.py — 11-17 뒤 수리).
    대문자 키를 남기고, 대문자 키 이름이 코드 그대로면 소문자 쪽 이름을 쓴다."""
    if not isinstance(d, dict):
        return d
    out: Dict[str, Any] = {}
    for k, v in d.items():
        ku = str(k).upper()
        if ku in out:
            if out[ku] == ku and v and v != k:
                out[ku] = v
            continue
        out[ku] = v
    return out


# ---------------------------------------------------------------------------
# 공개 함수 (server.py에서 호출)
# ---------------------------------------------------------------------------

def read_market_structure(market_id: str) -> str:
    """시장 구조 요약 조회."""
    data = _load_structure_summary(market_id)
    if data.get("error"):
        return to_resource_text(data)
    data = wrap_with_ai_summary(data, "market_structure", _ai_summary_structure)
    return to_resource_text(data)


def read_market_structure_group(market_id: str, group_id: str) -> str:
    """특정 그룹의 구조 분석 상세."""
    data = _load_structure_summary(market_id)
    if data.get("error"):
        return to_resource_text(data)
    groups = data.get("groups", {})
    group_data = groups.get(group_id)
    if not group_data:
        return to_resource_text(mcp_error(
            MCPErrorCode.NO_DATA,
            f"Group '{group_id}' not found in {market_id}",
            action=MCPErrorAction.FALLBACK,
            fallback_tool=f"market://{market_id}/structure",
            fallback_note="시장 구조에서 사용 가능한 group_id 목록 확인",
        ))
    # [2026-10-18 첫접촉 §2-5] 종전 group_data["groups"] = {group_id: group_data} 는 자기 자신을 담아
    #   JSON 직렬화가 순환 참조로 실패했고, 로더 결과(캐시 공유 가능)를 제자리에서 바꿨다 → 새 dict 로 조립.
    view = dict(group_data)
    # [2026-11-13 카나리 #26] 이 그룹 화면은 내부 LLM 이 읽지 않는다(llm_factory 호출 0) — 중복 키를 여기서 합친다
    if isinstance(view.get("symbol_names_ko"), dict):
        view["symbol_names_ko"] = _dedupe_case(view["symbol_names_ko"])
        if isinstance(view.get("symbols"), int) and view["symbols"] > len(view["symbol_names_ko"]):
            view["symbols_raw_count"] = view["symbols"]
            view["symbols"] = len(view["symbol_names_ko"])
    _inner = dict(view)
    view["market"] = market_id
    # [2026-11-19 카나리 11-18 D12 · KD18 b] 요약 JSON 최상위의 산출 시각 — 그룹 항목엔 없어 meta.basis 가 장중 unknown 이었다
    view["updated_at"] = data.get("updated_at")
    # [2026-11-19 카나리 11-18 D6 · KD11] 단계 평균 라벨 옆 멤버 가중 가격 변화(get_group_context self.price_change 와 같은 함수)
    try:
        from felpra_trading_mcp.entity import sources as _S
        _mk = {"coin": "crypto", "kr": "kr_stock", "us": "us_stock"}.get(str(market_id).lower(), str(market_id).lower())
        if _mk in _S.SIGNAL_SCHEMA:
            _idx = _S.structure_index(_mk) or {}
            _pc = _S.group_price_change(_mk, (_idx.get("members") or {}).get(group_id, []),
                                        group_data.get("volume_weights") or {})
            if _pc:
                view["price_change"] = _pc
    except Exception:
        logger.error("structure group price change failed (%s/%s)", market_id, group_id, exc_info=True)
    view["groups"] = {group_id: _inner}
    wrapped = wrap_with_ai_summary(view, "market_structure", _ai_summary_structure_group)
    return to_resource_text(wrapped)


def read_all_market_structures() -> str:
    """모든 시장의 구조 요약 조회."""
    result: Dict[str, Any] = {}
    updated: Dict[str, Any] = {}
    for key in ("us_stock", "kr_stock", "crypto"):
        data = _load_structure_summary(key)
        if not data.get("error"):
            updated[key] = data.get("updated_at")
            result[key] = {
                "overall": data.get("overall"),
                "groups": {
                    gid: {
                        "regime_dominant": g.get("regime_dominant"),
                        "regime_avg": g.get("regime_avg"),
                        "confidence": g.get("confidence"),
                        "timing_signal": g.get("timing_signal"),
                    }
                    for gid, g in data.get("groups", {}).items()
                },
            }
    # [2026-10-18 첫접촉 §2-5] 금지항목 5 envelope + 시장별 계산 시각 — 외부 주체에게만(내부 = 글로벌 에이전트
    #   프롬프트 입력이라 10-20 동결 기간에 모양 불변). 최상위 키가 시장 id 라 envelope 는 평면·외부 전용.
    result = wrap_flat(result, "market_structure_all", _ai_summary_structure_all)
    if isinstance(result.get("_external"), dict):
        result["_external"]["updated_at_by_market"] = updated
    return to_resource_text(result)


def _ai_summary_structure_all(data: dict) -> str:
    parts = []
    for mid in ("us_stock", "kr_stock", "crypto"):
        d = data.get(mid)
        if isinstance(d, dict):
            ov = d.get("overall") or {}
            parts.append(f"{mid} 레짐={ov.get('regime', '?')} 그룹 {len(d.get('groups') or {})}개")
    return "시장 구조(그룹·ETF 계층) 요약: " + ("; ".join(parts) if parts else "데이터 없음") + "."


# ---------------------------------------------------------------------------
# Resource 등록
# ---------------------------------------------------------------------------

def register_market_structure_resources(mcp, cache):
    """시장 구조 Resource 등록"""

    @mcp.resource("market://structure/all")
    async def get_all_structures() -> str:
        """[역할] 모든 시장의 ETF/바스켓 구조 분석 요약. [호출 시점] 시장 구조 전체 파악 시. [선행 조건] 없음. [후속 단계] market://{market_id}/structure, market://global/summary. [주의] 구조 요약 JSON 없는 시장은 건너뜀. [출력 스키마] market_id→{overall{regime,score}, groups{group_id→{regime_dominant,regime_avg,confidence,timing_signal}}}."""
        cache_key = "all_market_structures"
        cached = cache.get(cache_key, ttl=60)
        if cached:
            return cached
        try:
            loop = asyncio.get_running_loop()
            result = await asyncio.wait_for(
                loop.run_in_executor(_light_executor, read_all_market_structures),
                timeout=30,
            )
        except asyncio.TimeoutError:
            logger.error("all_market_structures read timed out")
            result = to_resource_text(mcp_error(
                MCPErrorCode.TIMEOUT,
                "All market structures read timed out",
                action=MCPErrorAction.RETRY,
                action_value="30",
            ))
        cache.set(cache_key, result)
        return result

    @mcp.resource("market://{market_id}/structure")
    async def get_market_structure(market_id: str) -> str:
        """[역할] 특정 시장의 ETF/바스켓 그룹 구조 분석. [호출 시점] 시장 내부 섹터/그룹 분석 시. [선행 조건] market://structure/all 을 먼저 확인하면 좋다. [후속 단계] market://{market_id}/structure/group/{group_id}. [주의] market_id=us_stock,kr_stock,crypto. [출력 스키마] ai_summary 래핑. full_data: market(str), overall{regime,score}, groups{group_id→{regime_dominant,regime_avg,confidence}}, concentration/index_spread/dominance/breadth/alt_strength{state,...}, _llm_summary(str)."""
        cache_key = f"structure_{market_id}"
        cached = cache.get(cache_key, ttl=60)
        if cached:
            return cached
        try:
            loop = asyncio.get_running_loop()
            result = await asyncio.wait_for(
                loop.run_in_executor(_light_executor, read_market_structure, market_id),
                timeout=30,
            )
        except asyncio.TimeoutError:
            logger.error("market_structure read timed out for %s", market_id)
            result = to_resource_text(mcp_error(
                MCPErrorCode.TIMEOUT,
                f"Structure read timed out for {market_id}",
                action=MCPErrorAction.RETRY,
                action_value="30",
            ))
        cache.set(cache_key, result)
        return result

    @mcp.resource("market://{market_id}/structure/group/{group_id}")
    async def get_structure_group(market_id: str, group_id: str) -> str:
        """[역할] 특정 그룹의 상세 구조 분석(심볼별 레짐/점수/방향). [호출 시점] 특정 섹터/그룹 개별 종목 현황 시. [선행 조건] market://{market_id}/structure에서 group_id 확인. [후속 단계] get_signals(market_id, coin). [주의] group_analysis.db 기반. [출력 스키마] ai_summary 래핑. full_data: market(str), groups{group_id→{regime_dominant,regime_avg,confidence,...}}, _llm_summary(str)."""
        try:
            loop = asyncio.get_running_loop()
            return await asyncio.wait_for(
                loop.run_in_executor(_light_executor, read_market_structure_group, market_id, group_id),
                timeout=30,
            )
        except asyncio.TimeoutError:
            logger.error("structure_group read timed out for %s/%s", market_id, group_id)
            return to_resource_text(mcp_error(
                MCPErrorCode.TIMEOUT,
                f"Structure group read timed out for {market_id}/{group_id}",
                action=MCPErrorAction.RETRY,
                action_value="30",
            ))

    logger.info("  🏗️ Market Structure resources registered")
