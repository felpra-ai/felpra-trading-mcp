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

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional

from felpra_trading_mcp.entity.session import (  # noqa: F401 — 재수출(단일 소스)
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


_SHORT = {"kr_stock": "kr", "us_stock": "us"}


def _local(market: str, now_utc: datetime) -> datetime:
    return now_utc.astimezone(_KST if market == "kr_stock" else _us_eastern())


def _trading_day(market: str, d: date) -> bool:
    return d.weekday() < 5 and not _is_holiday(market, d)


def _open_dt(market: str, d: date) -> datetime:
    tz = _KST if market == "kr_stock" else _us_eastern()
    return datetime.combine(d, session_times(market, d)[0], tzinfo=tz)


def last_completed_session(market: str, now: Optional[datetime] = None) -> Optional[date]:
    """[2026-11-04 시장 상태 단계 2 — D9] 마지막으로 끝난 정규장의 현지 날짜(kr_stock·us_stock).

    오늘 거래일이고 마감 뒤면 오늘, 그 밖(장중·개장 전·휴장)은 직전 거래일. daily_brief '어제' 의 기준이다
    (종전 롤링 24h 는 월요일·연휴 다음 날 아침 0건이었다). crypto 는 세션이 없다 → None.
    """
    if market not in _SHORT:
        return None
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    local = _local(market, now_utc)
    d = local.date()
    if _trading_day(market, d) and local.time() > session_times(market, d)[1]:
        return d
    d -= timedelta(days=1)
    while not _trading_day(market, d):
        d -= timedelta(days=1)
    return d


def next_session_open_at(market: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """지금보다 뒤의 가장 이른 정규장 개장(UTC, aware) — 장중이면 다음 거래일 개장. crypto = None."""
    if market not in _SHORT:
        return None
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    d = _local(market, now_utc).date()
    for _ in range(30):
        if _trading_day(market, d):
            o = _open_dt(market, d)
            if o > now_utc:
                return o.astimezone(timezone.utc)
        d += timedelta(days=1)
    return None


def current_session_close_at(market: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """[2026-11-13 카나리 #25] 지금 열린 정규장의 마감(UTC, aware) — 장 밖·crypto = None.
    종전 장중 응답은 next_session_open_at(다음 거래일 개장)만 있어 현재 세션이 언제 끝나는지 알 수 없었다.
    마감 시각은 session_times(반일장·수능 특례 포함)를 그대로 쓴다."""
    if market not in _SHORT or session_state(market, now) != "open":
        return None
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    d = _local(market, now_utc).date()
    tz = _KST if market == "kr_stock" else _us_eastern()
    return datetime.combine(d, session_times(market, d)[1], tzinfo=tz).astimezone(timezone.utc)


def brief_mode(scope: str, now: Optional[datetime] = None) -> str:
    """[D9 · R-10] daily_brief 가 지금 어느 국면에 서 있는가 — 'all' 은 국장 → 미장 순으로 본다.

    1) 열린 시장 → kr_session | us_session  2) 현지 오늘이 거래일인 시장 → pre_open_{kr,us} | post_close_{kr,us}
    3) 둘 다 쉼 → 국장(단일 시장이면 그 시장) 현지 날짜가 주말이면 weekend, 아니면 holiday. crypto 단독 = always_open.
    같은 정의의 표준 라이브러리 판 = shared/market_state/expect.brief_mode (시험이 동치를 단언).
    """
    if scope == "crypto":
        return "always_open"
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    mkts = ("kr_stock", "us_stock") if scope == "all" else (scope,)
    for m in mkts:
        if session_state(m, now_utc) == "open":
            return f"{_SHORT[m]}_session"
    for m in mkts:
        local = _local(m, now_utc)
        if _trading_day(m, local.date()):
            before = local.time() < session_times(m, local.date())[0]
            return ("pre_open_" if before else "post_close_") + _SHORT[m]
    return "weekend" if _local(mkts[0], now_utc).weekday() >= 5 else "holiday"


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
