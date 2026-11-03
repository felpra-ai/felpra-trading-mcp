# -*- coding: utf-8 -*-
"""[2026-10-20 카나리 K2·K3] 일봉 도착 예정 시각 — 선행 링크 정렬(`pending_lead_data`/`late`)과 신선도(N-02) 공용.

실측 근거:
  - `ai_brain/main_pc_tasks/diag_collector_us_bar_lag_2026_10_18.md` §3·§4 (현행 수집기 `end` 배타 → 미장 D 봉은 D+1 00:00Z 이후 요청 범위)
  - `diag_mcp_canary_followup_phase0_2026_10_20.md` §2-1 (10-20 탐침: Yahoo 가 09:30 KST 무렵 최신 봉 OHLC 를 NaN 으로 비움 —
    ETF 10-19 봉이 10:05 KST 에도 미도착, ^VIX 09:42 KST 도착)
규칙은 **수집기 R1 플래그에 연동**한다 — R1(`DAILY_BAR_CLOSED_SESSION_FETCH=1`)이 켜진 분류는 마감 + settle + 수집 주기.
값은 관측 기반 추정이며(지어낸 SLA 가 아니다) 응답에 `expected_at_basis` 로 그 사실을 밝힌다.
"""
from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Optional

_KST = timezone(timedelta(hours=9))
_LOOP_SEC = 3700            # global_collector 루프 약 61.6분(config_global_regime.env LOOP_WAIT_SECONDS=3600 + 실행)

# R1 꺼짐(현행) — 다음 날 UTC 자정 이후 요청 범위 + Yahoo 최신 봉 NaN 공백(10-20 실측 ~11:30 KST 까지)
_CURRENT_RULE_UTC = {
    "us": dtime(3, 0),       # D+1 12:00 KST
    "kr": dtime(1, 5),       # D+1 10:05 KST (09:00 이후 첫 수집 루프)
    "crypto": dtime(7, 0),   # D+1 16:00 KST (Yahoo 쪽 지연, 10-18 진단 §1-3)
}
_R1_CLASSES = {"us": ("us_listed", "us_index"), "kr": ("krx",), "crypto": ("crypto",)}

EXPECTED_AT_BASIS = (
    "expected_at is an observed-arrival estimate for the daily bar (not an SLA): with the current collector, "
    "US-listed and index bars arrive after about 12:00 KST the next day (the source blanks the newest bar around "
    "09:30 KST), KR ETF bars after about 10:05 KST, crypto structure bars after about 16:00 KST."
)


def r1_active(cls: str) -> bool:
    # [10-20 K1] 플래그는 수집기 env 파일(market/global_regime/config_global_regime.env)에 있다 — MCP 프로세스 환경에는
    #   없어 종전 os.environ 판정은 R1 발효(10-20 13:41 KST) 뒤에도 "현행" 규칙을 냈다. 수집기와 같은 파일을 읽는다.
    from data_collection.core.daily_bar_flags import early_fetch_enabled
    return any(early_fetch_enabled(c) for c in _R1_CLASSES.get(cls, ()))


def _settle_sec() -> int:
    from data_collection.core.daily_bar_flags import settle_sec
    return settle_sec()


def expected_arrival_utc(cls: str, session_date: date) -> datetime:
    """선행 대상 분류(cls ∈ us/kr/crypto)의 session_date 일봉이 DB 에 들어올 것으로 보는 시각(UTC)."""
    if r1_active(cls):
        from oneqaz_trading_mcp.entity.lead_observation import _lead_close_utc
        return _lead_close_utc(cls, session_date) + timedelta(seconds=_settle_sec() + _LOOP_SEC)
    nxt = session_date + timedelta(days=1)
    return datetime.combine(nxt, _CURRENT_RULE_UTC.get(cls, dtime(3, 0)), tzinfo=timezone.utc)


def kst_label(dt: Optional[datetime]) -> str:
    return dt.astimezone(_KST).strftime("%m-%d %H:%M KST") if dt else "unknown"
