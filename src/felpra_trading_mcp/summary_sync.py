# -*- coding: utf-8 -*-
"""[2026-11-19 카나리 11-18 D14 · KD20] 외부 요약 재생성 — 등록한 출처만, 최종 외부 판으로.

증상(카나리 11-18, 7~8일째): 요약 문장이 같은 응답의 데이터와 달랐다.
  - crypto external/summary "예정이벤트 20건" — 외부 배열 0
  - get_strategy_leaderboard "실제 거래로 검증된 상위 전략 20개" — 외부 배열 0(최소 표본 게이트가 20건 전부 제외)
  - 월별 정확도 "지속적 성과 검증 가능" — 포인트 대부분이 기준선 없음으로 보류
  - global/macro_events "매크로 이벤트 20건(미해결 20건)" — 잘린 목록 길이 · 보류된 상태값에서 나온 수
뿌리(진단 §2 D14 · 원인 묶음 R6): 템플릿 요약은 래퍼(wrap_with_ai_summary·wrap_tool_response)에서 **내부 판** 데이터로
계산되고, 외부 변환(`_external` 덮어쓰기 · 매크로 뉴스 필터 · 품질 게이트 · 최소 표본 게이트 · 정확도 보류)은 모두 그 뒤에
돈다. wrap 시점의 `_external` 요약으로는 뒤 단계를 볼 수 없다 → 파이프라인 끝(예산 절단 **앞**)에서 다시 만든다.

왜 전부가 아니라 등록제인가: 요약 함수 약 79곳이 내부 모양을 전제로 쓰였다 — 외부 KEY_RENAMES 가 바꾼 키를 읽으면 0건이
되고, 클로저 요약은 다시 부를 수 없다. 등록한 출처만 '최종 외부 판 전용' 함수로 다시 만든다.
예산 절단(payload_budget)보다 앞이라 요약은 "게이트 뒤 · 절단 전" 결과를 말한다(compliance.PAYLOAD_BUDGET_NOTE 계약).
내부 주체(LLM 입력)는 convert_for_caller 의 internal 분기라 이 모듈을 거치지 않는다 — 바이트 불변.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("MarketMCP")

_NA = "summary unavailable (N/A) — read full_data"
_EXT_SUMMARY_RE = re.compile(r"^market://(crypto|kr_stock|us_stock)/external/summary$")
BASIS = "regenerated from the final external payload (after gates, before the payload-size cut)"


def _list(fd: Dict[str, Any], key: str) -> List[Any]:
    v = fd.get(key)
    return v if isinstance(v, list) else []


def _external_summary(fd: Dict[str, Any], out: Dict[str, Any]) -> Tuple[str, str]:
    from felpra_trading_mcp.headline_gate import compute as _headline
    news = _list(fd, "news_events")
    sched = _list(fd, "scheduled_events")
    counts = fd.get("counts")
    if isinstance(counts, dict) and "news_events" in counts:
        counts["news_events"] = len(news)          # 배열 길이 의미 — 매크로 뉴스 필터가 행을 지운 뒤에도 맞춘다
    by = fd.get("scheduled_events_by_type") if isinstance(fd.get("scheduled_events_by_type"), dict) else {}
    mac = (by.get("macro") or {}).get("returned") if isinstance(by.get("macro"), dict) else None
    corp = (by.get("corporate") or {}).get("returned") if isinstance(by.get("corporate"), dict) else None
    split = f"(매크로 {mac} · 기업 {corp})" if mac is not None and corp is not None else ""
    funds = fd.get("fundamentals")
    fund = f"펀더멘탈 {len(funds)}건" if isinstance(funds, list) else "펀더멘탈은 external/symbol 참조"
    s = f"{fd.get('market_id', '')} 외부: 뉴스 {len(news)}건, 예정이벤트 {len(sched)}건{split}, {fund}."
    s += _headline(fd)[1]
    return s, s


def _macro_events(fd: Dict[str, Any], out: Dict[str, Any]) -> Tuple[str, str]:
    events = _list(fd, "events")
    top = str((events[0] or {}).get("title") or "")[:40] if events and isinstance(events[0], dict) else ""
    lead = f" 최근 전개: {top}." if top else ""
    s = (f"최근 전개 순 상위 {len(events)}건(목록 상한 · 전체 활성 이벤트 수 아님).{lead} "
         "민감도·생애 상태 값은 외부 응답에서 보류한다(data_quality 참조 — 감지 때 1.0 근처에서 줄어드는 모델 가중치이고 "
         "측정된 시장 반응이 아니다).")
    return s, s


def _withheld(p: Any) -> bool:
    return isinstance(p, dict) and any(str(k).endswith("_status") and v == "no_baseline" for k, v in p.items())


def _monthly(fd: Dict[str, Any], out: Dict[str, Any]) -> Tuple[str, str]:
    trend = _list(fd, "trend")
    n = len(trend)
    nw = sum(1 for p in trend if _withheld(p))
    nb = n - nw
    ai = (f"Monthly accuracy trend — {n} (cell, month) entries; {nb} with a baseline (hit rate published), "
          f"{nw} withheld (no baseline).")
    if not trend:
        return ai, "월별 정확도 추이 데이터가 아직 부족합니다."
    return ai, (f"월별 정확도 포인트 {n}개 중 기준선이 있는 {nb}개만 적중률을 싣고, 기준선이 없는 {nw}개는 보류했습니다"
                f"(기준선 대비로만 해석).")


def _leaderboard(fd: Dict[str, Any], out: Dict[str, Any]) -> Tuple[str, str]:
    from felpra_trading_mcp.compliance import STRATEGY_METRIC_MIN_N
    lb = _list(fd, "leaderboard")
    per_sym = _list(fd, "per_symbol_leaderboard")
    meta = fd.get("meta") if isinstance(fd.get("meta"), dict) else {}
    withheld = meta.get("synthesized_entries_withheld")
    ai = (f"Leaderboard (backtest / self-play research) — GLOBAL: {len(lb)} measured entries"
          + (f" ({withheld} synthesized entries withheld)" if withheld is not None else "")
          + f"; per-symbol with >= {STRATEGY_METRIC_MIN_N} trades: {len(per_sym)}")
    if per_sym:
        user = (f"백테스트·셀프플레이 탐색에서 거래 {STRATEGY_METRIC_MIN_N}회 이상인 종목별 상위 전략 {len(per_sym)}개가 "
                f"있습니다(실제 거래 아님).")
    elif lb:
        user = (f"백테스트·셀프플레이 탐색 기준 GLOBAL 상위 전략 {len(lb)}개가 있고, 종목별 목록은 거래 "
                f"{STRATEGY_METRIC_MIN_N}회 이상 전략이 없어 비어 있습니다(최소 표본 게이트).")
    else:
        user = (f"표시할 전략이 없습니다 — 종목별 목록은 거래 {STRATEGY_METRIC_MIN_N}회 이상 전략만 싣습니다"
                f"(최소 표본 게이트).")
    return ai, user


# (출처 판정, 최종 외부 판 → (ai_summary, summary_for_user))
_REGEN: Tuple[Tuple[Callable[[str, Dict[str, Any]], bool], Callable[..., Tuple[str, str]]], ...] = (
    (lambda s, fd: bool(_EXT_SUMMARY_RE.match(s or "")), _external_summary),
    (lambda s, fd: s == "market://global/macro_events", _macro_events),
    (lambda s, fd: s in ("get_prediction_accuracy", "get_monthly_accuracy_trend") and isinstance(fd.get("trend"), list),
     _monthly),
    (lambda s, fd: s == "get_strategy_leaderboard", _leaderboard),
)


def registered(source: str, fd: Dict[str, Any]) -> Optional[Callable[..., Tuple[str, str]]]:
    for pred, fn in _REGEN:
        if pred(source, fd):
            return fn
    return None


def apply(out: Any, source: str) -> None:
    """외부 응답 제자리 — 등록된 출처의 요약 3종(ai_summary · summary_for_user · `_llm_summary` 사본)을 다시 만든다."""
    if not isinstance(out, dict) or out.get("error") is True:
        return
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    fn = registered(source, fd)
    if fn is None:
        return
    try:
        ai, user = fn(fd, out)
    except Exception:
        logger.error("[summary_sync] %s 요약 재생성 실패", source, exc_info=True)
        ai = user = _NA
    out["ai_summary"] = ai
    out["summary_for_user"] = user
    out["ai_summary_basis"] = BASIS
    for h in (out, fd):
        if isinstance(h, dict) and "_llm_summary" in h:
            h["_llm_summary"] = ai
    from felpra_trading_mcp.compliance import _replace_explanation_text
    _replace_explanation_text(out, ai)
