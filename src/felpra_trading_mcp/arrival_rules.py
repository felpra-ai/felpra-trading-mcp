# -*- coding: utf-8 -*-
"""[2026-10-20 카나리 K2·K3] 일봉 도착 예정 시각 — 선행 링크 정렬(`pending_lead_data`/`late`)과 신선도(N-02) 공용.

실측 근거:
  - `ai_brain/main_pc_tasks/diag_collector_us_bar_lag_2026_10_18.md` §3·§4 (현행 수집기 `end` 배타 → 미장 D 봉은 D+1 00:00Z 이후 요청 범위)
  - `diag_mcp_canary_followup_phase0_2026_10_20.md` §2-1 (10-20 탐침: Yahoo 가 09:30 KST 무렵 최신 봉 OHLC 를 NaN 으로 비움 —
    ETF 10-19 봉이 10:05 KST 에도 미도착, ^VIX 09:42 KST 도착)
규칙은 **수집기 R1 플래그에 연동**한다 — R1(`DAILY_BAR_CLOSED_SESSION_FETCH=1`)이 켜진 분류는 마감 + settle + 수집 주기.
값은 관측 기반 추정이며(지어낸 SLA 가 아니다) 응답에 `expected_at_basis` 로 그 사실을 밝힌다.

[2026-11-04 시장 상태 단계 2 — D7] 근거 문장(`expected_at_basis()`)을 R1 플래그·수집기 마감 규칙에서 만든다 — 종전 고정 문구
("about 12:00 KST the next day … KR ETF after about 10:05 KST")는 R1 발효(10-20) 뒤 화석이었다(R-08).
같은 날 발견: 거시 계기(market_global)는 전부 미국 상장 규칙(16:00 ET)으로 봤는데 **선물(=F·DX-Y.NYB)은 17:00 ET 마감**
(깨끗한 창 ~18:00 ET, 놓치면 다음 날 복원 뒤) · **외환(=X)은 R1 밖**(D 봉이 D+1 00:00 UTC 뒤에 들어온다) — 10-20~11-03
11거래일 실측 외환 19:24~20:52 ET. 그래서 아침(07:45 KST)마다 외환 선행 링크가 'late' 로 나왔다. 심볼을 주면 그 분류
규칙(`data_collection/core/daily_session.classify`)으로 계산한다.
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
# 심볼 분류가 달력 분류(us)와 마감 규칙이 다른 것 — 이 분류만 심볼 규칙으로 계산한다
_SYMBOL_RULE_CLASSES = ("us_index", "futures", "fx")


def r1_active(cls: str) -> bool:
    # [10-20 K1] 플래그는 수집기 env 파일(market/global_regime/config_global_regime.env)에 있다 — MCP 프로세스 환경에는
    #   없어 종전 os.environ 판정은 R1 발효(10-20 13:41 KST) 뒤에도 "현행" 규칙을 냈다. 수집기와 같은 파일을 읽는다.
    from data_collection.core.daily_bar_flags import early_fetch_enabled
    return any(early_fetch_enabled(c) for c in _R1_CLASSES.get(cls, ()))


def _settle_sec() -> int:
    from data_collection.core.daily_bar_flags import settle_sec
    return settle_sec()


def _symbol_class(symbol: Optional[str]) -> Optional[str]:
    if not symbol:
        return None
    from data_collection.core import daily_session as DS
    sc = DS.classify(symbol)
    return sc if sc in _SYMBOL_RULE_CLASSES else None


def expected_arrival_utc(cls: str, session_date: date, symbol: Optional[str] = None) -> datetime:
    """선행 대상 분류(cls ∈ us/kr/crypto)의 session_date 일봉이 DB 에 들어올 것으로 보는 시각(UTC).

    symbol 을 주면 미국 지수(16:15 ET)·선물(17:00 ET)·외환(R1 밖 — D+1 00:00 UTC + 루프)은 그 분류 규칙으로 계산한다.
    """
    sc = _symbol_class(symbol)
    if sc == "fx":
        return datetime.combine(session_date + timedelta(days=1), dtime(0, 0), tzinfo=timezone.utc) \
            + timedelta(seconds=_LOOP_SEC)
    if sc is not None:
        from data_collection.core import daily_session as DS
        from data_collection.core.daily_bar_flags import early_fetch_enabled
        close = DS.session_close_utc(sc, session_date)
        if close is not None and early_fetch_enabled(sc):
            return close + timedelta(seconds=_settle_sec() + _LOOP_SEC)
    if r1_active(cls):
        from felpra_trading_mcp.entity.lead_observation import _lead_close_utc
        return _lead_close_utc(cls, session_date) + timedelta(seconds=_settle_sec() + _LOOP_SEC)
    nxt = session_date + timedelta(days=1)
    return datetime.combine(nxt, _CURRENT_RULE_UTC.get(cls, dtime(3, 0)), tzinfo=timezone.utc)


def _close_label(sc: str) -> str:
    from data_collection.core import daily_session as DS
    tz_name, (hh, mm) = DS.SESSION_RULES[sc]
    if tz_name == "UTC":
        return "00:00 UTC"
    return f"{hh:02d}:{mm:02d} {'ET' if tz_name == 'America/New_York' else 'KST'}"


def expected_at_basis() -> str:
    """expected_at 근거 문장 — 지금 수집기 플래그·마감 규칙에서 만든다(고정 시각 문구 0, R-08)."""
    from data_collection.core import daily_session as DS
    from data_collection.core.daily_bar_flags import early_fetch_enabled
    head = "expected_at is an observed-arrival estimate for the daily bar (not an SLA): "
    lag_min = round((_settle_sec() + _LOOP_SEC) / 60)
    parts = []
    names = {"us_listed": "US-listed", "us_index": "US index", "futures": "futures", "krx": "KR ETF",
             "crypto": "crypto"}
    r1 = [sc for sc in ("us_listed", "us_index", "futures", "krx", "crypto") if early_fetch_enabled(sc)]
    if r1:
        closes = ", ".join(f"{names[sc]} {_close_label(sc)}" for sc in r1)
        parts.append(f"about {lag_min} min after the session close (settle {round(_settle_sec() / 60)} min + one "
                     f"collector loop of about {round(_LOOP_SEC / 60)} min) — closes: {closes}")
        if "futures" in r1:
            ro_h, ro_m = DS._FUTURES_REOPEN
            parts.append(f"a futures bar that misses the window before the {ro_h:02d}:{ro_m:02d} ET reopen is "
                         f"inserted only after the next session settles (hours later)")
    off = [c for c in ("us", "kr", "crypto") if not r1_active(c)]
    for c in off:
        t = _CURRENT_RULE_UTC[c]
        parts.append(f"{c} bars (no closed-session fetch) after about {t.hour:02d}:{t.minute:02d} UTC the next day")
    parts.append(f"FX bars after the next 00:00 UTC plus one collector loop (about {round(_LOOP_SEC / 60)} min)")
    return head + "; ".join(parts) + "."


def kst_label(dt: Optional[datetime]) -> str:
    return dt.astimezone(_KST).strftime("%m-%d %H:%M KST") if dt else "unknown"
