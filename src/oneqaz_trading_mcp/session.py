# -*- coding: utf-8 -*-
"""장 상태 판정 단일 소스 — 엔티티 사본(`mcps/entity/session.py`)을 MCP 공용으로 승격 (2026-10-19 카나리 Q5·CF7).

종전에는 `daily_brief._market_status` 가 별도 구현(평일·시간만, 휴장 달력 없음)이라 공휴일을 `pipeline_error` 로
냈고(카나리가 본 "no holiday calendar" 문구), 엔티티 tool 은 같은 날을 `closed` 로 냈다(F3 이 그 차이를 못 잡았다).
이제 둘 다 여기를 쓴다. 판정 규칙 본체는 `mcps.entity.session` 에 그대로 두고(옛 경로 import 호환) 여기서 재수출한다.

`session_detail` 은 사유까지 돌려준다:
  closed_reason  : weekend | holiday | pre_open | after_hours (열려 있거나 crypto 면 None) — 경계는 그 날짜의 개장 시각
  holiday_calendar: 휴장 달력 출처 — python-holidays(KR + NYSE financial). 임시 휴장은 못 잡는다.
  early_close    : (us_stock) NYSE 반일장이면 {close_local, tz, source} 블록, 아니면 False.
  special_session: (kr_stock) 특례 세션(수능·새해 첫 거래일)이면 {open_local, close_local, tz, reason, source} 블록 — 그날만 붙는다.
  [2026-11-01 시장 상태 1단계 — D3·KQ8 a] 종전 early_close 는 후보일 규칙("possible_13:00_ET_unverified")이었다. 반일장은
  엔진 시간표(data_collection/market_hours.us_is_early_close — holidays.NYSE half_day, NYSE 공식 2026-11~2027-03 일치 10-31 대조)로
  확정되므로 블록으로 낸다. closed_reason 어휘는 그대로 두고(외부 계약 불변) 블록만 더한다.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from oneqaz_trading_mcp.entity.session import (  # noqa: F401 — 재수출(단일 소스)
    _INTRADAY_MAX_AGE,
    _KR_CLOSE,
    _KR_OPEN,
    _KST,
    _US_CLOSE,
    _US_OPEN,
    _is_holiday,
    _us_eastern,
    data_basis,
    epoch_from_any,
    iso_from_any,
    iso_utc,
    kst_label,
    session_special,
    session_state,
    session_times,
    structure_basis,
)


def _holiday_source() -> str:
    try:
        import holidays as _h
        return f"python-holidays {getattr(_h, '__version__', '?')} (KR public holidays + 5/1, 12/31; NYSE financial)"
    except ImportError:
        return "unavailable"


def session_detail(market: str, now: Optional[datetime] = None) -> Dict[str, Any]:
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    st = session_state(market, now_utc)
    out: Dict[str, Any] = {"session_state": st, "closed_reason": None}
    if market == "crypto":
        return out
    local = now_utc.astimezone(_KST if market == "kr_stock" else _us_eastern())
    if st == "closed":
        if local.weekday() >= 5:
            out["closed_reason"] = "weekend"
        elif _is_holiday(market, local.date()):
            out["closed_reason"] = "holiday"
        elif local.time() < session_times(market, local.date())[0]:   # 수능·새해 첫 거래일 10:00 개장
            out["closed_reason"] = "pre_open"
        else:
            out["closed_reason"] = "after_hours"                         # 반일장 13:00 ET 뒤 포함
    src = _holiday_source()
    out["holiday_calendar"] = {
        "source": src,
        "status": "available" if src != "unavailable" else "unavailable",
        "not_modeled": "ad-hoc closures (e.g. elections, disasters)",
    }
    special = session_special(market, local.date())
    if market == "us_stock":
        out["early_close"] = special or False
    elif special:
        out["special_session"] = special
    return out
