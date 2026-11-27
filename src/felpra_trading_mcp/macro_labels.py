# -*- coding: utf-8 -*-
"""[2026-10-23 카나리 Z-02 · ZD2·ZD3] 거시 카테고리 라벨의 의미 분리 — 외부 주체 응답에만 (사용자 승인 10-23, 매핑 = 제안서 §2-1).

증상(req Z-02): VIX 가 +14% 오른 날 변동성 카테고리 1d 단계 6.25 `extreme_bullish` — 지표가 오른다는 뜻인데 "bullish" 는
위험자산 강세로 읽힌다. 진단(diag_mcp_canary_followup_phase0_2026_10_23.md §2-2): 카테고리 라벨은 구성 종목 단계 평균을
그대로 쓰고 부호를 뒤집는 코드가 없다. vix(변동성 지수)·bonds(수익률+가격 혼재)·forex(달러↑·↓ 혼재)는 bullish 가 위험자산
강세가 아니다.

표기(ZD3): 카테고리마다 indicator_direction(지표 자체 방향)·indicator_stage·risk_implication(+사유)·label_basis 와 해석 고지.
매핑(ZD2, 사람 결정): 명확한 것만 — vix 지표 up = risk_off · credit 가격 up(스프레드 축소) = risk_on. 구성 종목 극성이 섞인
bonds·forex 와 단일 위험 방향이 없는 나머지는 risk_implication=null + 사유(새 거짓을 만들지 않는다).
엔진 부호(10-18 진단 L1·L2 — ah_bias·grounding·overall)는 매매 경로라 11-17 이후 별도 결정. 이 모듈은 외부 표기만 바꾼다.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

# 지표가 오를 때(up) 위험자산에 대한 함의. 지표가 내리면 반대.
_UP_MEANS = {"vix": "risk_off", "credit": "risk_on"}
_UNMAPPED_REASON = {
    "bonds": "mixed_member_polarity (Treasury yields and bond prices in one category)",
    "forex": "mixed_member_polarity (USD-up and USD-down pairs in one category)",
    "liquidity": "no_single_risk_direction (T-bill and Treasury ETF prices)",
    "inflation": "no_single_risk_direction (real-yield, inflation-expectation and farm-price instruments mixed)",
    "commodities": "no_single_risk_direction (gold, oil, copper and grains move for different reasons)",
    "energy": "no_single_risk_direction (energy futures prices)",
}
LABEL_BASIS = {
    "vix": "volatility index levels (VIX, VXN, OVX, GVZ)",
    "credit": "credit ETF prices (HYG, LQD, JNK, EMB) - price up means spreads tighter",
    "bonds": "4 Treasury yields (^TNX ^TYX ^FVX ^IRX) + 4 bond futures/ETF prices",
    "forex": "5 USD-up pairs (USDJPY, USDCHF, DXY, USDKRW, USDCNY) + 3 USD-down pairs (EUR, GBP, AUD)",
    "liquidity": "T-bill / Treasury ETF prices (BIL, SHY, SGOV, TLT)",
    "inflation": "TIP, SCHP, RINF, DBA prices",
    "commodities": "commodity futures prices (gold, oil, copper, grains and others)",
    "energy": "energy futures prices (CL, BZ, NG, RB, HO)",
}
INTERPRETATION = (
    "Category labels (bullish/bearish, regime stages 1-7) describe the direction of the indicator itself, not of "
    "risk assets: a 'bullish' volatility category means volatility is rising (risk-off). Use risk_implication for "
    "the risk-asset reading; it is null where member instruments point in different directions."
)
_DIR_FROM_LABEL = {"bullish": "up", "bearish": "down", "neutral": "flat"}
_KO_DIR = {"up": "상승", "down": "하락", "flat": "보합"}
_KO_RISK = {"risk_off": "위험회피 신호", "risk_on": "위험선호 신호"}


def indicator_direction(stage: Any) -> Optional[str]:
    """단계 평균(1~7) → up/down/flat. 경계는 headline 규칙(`compliance._stage_label`)과 같은 중간대 3.5~4.5."""
    try:
        v = float(stage)
    except (TypeError, ValueError):
        return None
    if v != v:
        return None
    return "up" if v > 4.5 else ("down" if v < 3.5 else "flat")


def risk_implication(category: str, direction: Optional[str]) -> Dict[str, Any]:
    up = _UP_MEANS.get(category)
    if up is None:
        return {"risk_implication": None,
                "risk_implication_reason": _UNMAPPED_REASON.get(category, "not_mapped")}
    if direction == "up":
        return {"risk_implication": up}
    if direction == "down":
        return {"risk_implication": "risk_on" if up == "risk_off" else "risk_off"}
    return {"risk_implication": "neutral" if direction == "flat" else None}


# [2026-11-23 방향 축 L1] 엔진 분석기가 bonds·forex 를 축으로 맞췄으면(요약 카테고리 axis.enabled + 뒤집은 종목) '구성 종목
#   극성이 섞였다' 는 사유·근거 문구는 더 이상 사실이 아니다 — 축 문구로 바꾼다. risk_implication 은 그대로 null
#   (10-23 사용자 결정 ZD2 — 명확한 것만 매핑). 표지가 없거나 꺼져 있으면 종전 문구.
#   작업지시 = docs/workorders/direction_axes_2026_11_23/README.md
_AXIS_REASON = {
    "bonds": "no_single_risk_direction (yield axis: rising yields can reflect growth or tightening)",
    "forex": "no_single_risk_direction (USD-strength axis: the effect differs by market)",
}
_AXIS_BASIS = {
    "bonds": ("yield axis: 4 Treasury yields (^TNX ^TYX ^FVX ^IRX) + 4 bond futures/ETF prices sign-flipped "
              "(price up = yield down)"),
    "forex": ("USD-strength axis: USDJPY, USDCHF, DXY, USDKRW, USDCNY + EUR, GBP, AUD pairs sign-flipped "
              "(pair up = USD down)"),
}


def _axis_on(category: str, block: Dict[str, Any]) -> bool:
    axis = block.get("axis")
    return (category in _AXIS_BASIS and isinstance(axis, dict) and bool(axis.get("enabled"))
            and bool(axis.get("inverted_symbols")))


def annotate(category: str, block: Dict[str, Any], stage_key: str = "regime_avg") -> None:
    """카테고리 블록에 의미 필드를 붙인다(제자리). per_interval 각 칸에도 지표 방향."""
    d = indicator_direction(block.get(stage_key))
    block["indicator_direction"] = d
    block["indicator_stage"] = block.get(stage_key)
    block.update(risk_implication(category, d))
    block["label_basis"] = LABEL_BASIS.get(category)
    _ax_on = _axis_on(category, block)  # [2026-11-23 방향 축 L1]
    if _ax_on:
        block["label_basis"] = _AXIS_BASIS[category]
        if block.get("risk_implication") is None:
            block["risk_implication_reason"] = _AXIS_REASON[category]
    for pi in (block.get("per_interval") or {}).values():
        if isinstance(pi, dict):
            pd = _DIR_FROM_LABEL.get(str(pi.get("direction") or "").lower()) or indicator_direction(pi.get("regime_avg"))
            pi["indicator_direction"] = pd
            pi.update(risk_implication(category, pd))
            if _ax_on and pi.get("risk_implication") is None:  # [2026-11-23 방향 축 L1]
                pi["risk_implication_reason"] = _AXIS_REASON[category]


def summary_phrase(category: str, block: Dict[str, Any], mixed: bool) -> str:
    """한국어 요약 조각 — bullish/bearish 단어를 쓰지 않는다."""
    if mixed:
        return f"{category}=시간대별 엇갈림"
    d = block.get("indicator_direction")
    risk = _KO_RISK.get(block.get("risk_implication") or "")
    return f"{category}=지표 {_KO_DIR.get(d, '?')}" + (f"({risk})" if risk else "")


def claim_phrase(category: str, block: Dict[str, Any]) -> str:
    """영문 headline claim 조각 — bullish/bearish 단어를 쓰지 않는다."""
    d = block.get("indicator_direction") or "n/a"
    r = block.get("risk_implication")
    tail = (f"risk implication {r}" if r else
            f"no single risk-asset reading ({block.get('risk_implication_reason') or 'not mapped'})")
    return f"indicator {d}; {tail}"


ROW_FIELD_NOTES = {
    "regime_label": "direction of this instrument's own price or level (see label_semantics), not of risk assets",
    "risk_level": "volatility risk grade of this instrument, not overall market risk",
}
