# -*- coding: utf-8 -*-
"""[2026-10-20 카나리 K4] 다시장 응답의 시장 단위 세션 메타 — 외부 주체 응답에만 (사용자 승인 10-20).

증상(req N-04): `market://structure/all` 의 국장 `updated_at` 이 07:30 KST 인데 세션 라벨이 없어 어제 국장 데이터가
지금 데이터처럼 읽혔다. `updated_at` 은 **분석 실행 시각**(market/market_structure/analyzer.py `datetime.now`)이지
데이터 기준 시각이 아니다. external/summary `market_metrics` 의 kr 수급 행은 전 거래일 마감 값이다.

붙이는 것: `markets.{m} = {session_state, closed_reason, basis, data_through, computed_at}`
  - computed_at  = 분석·계산 시각(원 필드 updated_at)
  - basis        = intraday(오늘 세션 중 계산 — 진행 중인 일봉 포함) | last_session | always_open(crypto)
  - data_through = 기준 세션일(현지) — last_session 이면 직전 거래일, intraday 면 오늘(진행 중)
  - market_metrics 행: `session_date` (markets.{m}.data_through 와 다르면 지난 세션 값)
structure/all · unified/cross-market · global/summary · get_cross_market_correlation 의 내부 소비자(llm_factory·
api/mcp_client)는 원 응답 그대로다 — 이 모듈은 `mcps.compliance.convert_for_caller` 외부 분기에서만 불린다.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional

_MARKETS = ("kr_stock", "us_stock", "crypto")
COMPUTED_AT_NOTE = ("computed_at = when the analysis ran (the original updated_at field), not the data time; "
                    "data_through = the market session the inputs cover (local date). A row session_date older "
                    "than data_through is a value from an earlier session.")


def _ts(v: Any) -> Optional[datetime]:
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _local_tz(market: str):
    from felpra_trading_mcp.session import _KST, _us_eastern
    return _us_eastern() if market == "us_stock" else (_KST if market == "kr_stock" else timezone.utc)


def _prev_trading(market: str, d: date) -> date:
    from felpra_trading_mcp.session import _is_holiday
    d -= timedelta(days=1)
    while d.weekday() >= 5 or _is_holiday(market, d):
        d -= timedelta(days=1)
    return d


def session_meta(market: str, computed_at: Optional[datetime], now: Optional[datetime] = None) -> Dict[str, Any]:
    from felpra_trading_mcp.session import _is_holiday, session_detail, session_times
    sd = session_detail(market, now)
    out: Dict[str, Any] = {"session_state": sd.get("session_state"), "closed_reason": sd.get("closed_reason"),
                           "computed_at": computed_at.isoformat().replace("+00:00", "Z") if computed_at else None}
    if market == "crypto":
        out.update(basis="always_open",
                   data_through=computed_at.astimezone(timezone.utc).date().isoformat() if computed_at else None)
        return out
    if computed_at is None:
        out.update(basis="unknown", data_through=None)
        return out
    local = computed_at.astimezone(_local_tz(market))
    d = local.date()
    lo, hi = session_times(market, d)   # [2026-11-01 시장 상태 1단계] 수능·새해 첫 거래일·NYSE 반일장
    trading_day = d.weekday() < 5 and not _is_holiday(market, d)
    # [2026-11-13 카나리 #20, 8일째] intraday = 그 세션이 **지금도** 열려 있을 때만. 종전엔 데이터 시각만 봐서 마감 직전 봉
    #   (16:00 ET)을 장 마감 뒤에도 intraday 라 했다 — 같은 응답 session_state=closed·meta.basis=last_session 과 어긋남.
    now_local_date = (now or datetime.now(timezone.utc)).astimezone(_local_tz(market)).date()
    if trading_day and lo <= local.time() <= hi and out["session_state"] == "open" and d == now_local_date:
        out.update(basis="intraday", data_through=d.isoformat())          # 진행 중인 세션
    elif trading_day and local.time() >= lo:
        out.update(basis="last_session", data_through=d.isoformat())      # 그 세션 안·마감 뒤 계산, 세션은 닫혔다
    else:
        out.update(basis="last_session", data_through=_prev_trading(market, d).isoformat())
    return out


def _row_session(market: str, ts: Optional[datetime], now: Optional[datetime] = None) -> Dict[str, Any]:
    # 행에는 세션일만 — markets.{m}.data_through 와 다르면 지난 세션 값이다(행마다 basis 를 반복하면 payload 1KB+)
    m = session_meta(market, ts, now)
    return {"session_date": m.get("data_through")}


_EXT_SUMMARY_RE = re.compile(r"^market://(kr_stock|us_stock|crypto)/external/summary$")


def apply(out: Dict[str, Any], source: str) -> None:
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    markets: Dict[str, Dict[str, Any]] = {}
    if source == "market://structure/all":
        upd = out.get("updated_at_by_market") or fd.get("updated_at_by_market") or {}
        for m in _MARKETS:
            if m in fd or m in upd:
                markets[m] = session_meta(m, _ts(upd.get(m)))
    elif source == "market://unified/cross-market":
        ms = fd.get("market_structure") or {}
        for m in _MARKETS:
            markets[m] = session_meta(m, _ts((ms.get(m) or {}).get("updated_at")))
    elif source in ("market://global/summary", "get_cross_market_correlation"):
        comp = _ts(fd.get("updated_at") or out.get("updated_at"))
        for m in _MARKETS:
            markets[m] = session_meta(m, comp)
    else:
        mm = _EXT_SUMMARY_RE.match(source or "")
        if mm:
            market = mm.group(1)
            for r in fd.get("market_metrics") or []:
                if isinstance(r, dict) and r.get("timestamp"):
                    r.update(_row_session(market, _ts(r.get("timestamp"))))
            markets[market] = session_meta(market, _ts(fd.get("updated_at")))
    if markets:
        out["markets"] = markets
        out["markets_note"] = COMPUTED_AT_NOTE


# [2026-10-23 카나리 ZR-04] 단일 시장 응답 중 세션 표기가 없던 5종 — signal_detail·explain_decision·positions·
#   signals/summary·unified. 데이터 시각을 알면(시그널 봉 시각) 그것으로, 모르면 계산 시각(=지금, 이 응답들은 요청 때
#   계산된다)으로 session_meta 를 산출해 `session` 블록 하나를 붙인다. 이력 집계(analyze_trades·
#   get_prediction_accuracy)는 세션 개념이 없어 대상 밖(probe 에 사유 기록).
_MKT_NORM = {"crypto": "crypto", "coin": "crypto", "coin_market": "crypto", "kr_stock": "kr_stock", "kr": "kr_stock",
             "kr_market": "kr_stock", "us_stock": "us_stock", "us": "us_stock", "us_market": "us_stock"}
# [2026-11-19 카나리 11-18 D12 · KD18 c] unified/symbol 도 — 끝 `$` 때문에 /unified 만 받아 종목 응답은 세션 블록이 없었고
#   meta.basis 가 장중 unknown 이었다. 종목 응답의 데이터 시각 = internal(시그널 행).timestamp.
_SESSION_SOURCES = re.compile(r"^(get_signal_detail|explain_decision|get_positions|"
                              r"market://(crypto|kr_stock|us_stock)/(signals/summary|unified|unified/symbol/[^/]+))$")


def _epoch_to_dt(v: Any) -> Optional[datetime]:
    if isinstance(v, (int, float)) and v > 0:
        return datetime.fromtimestamp(float(v) / (1000.0 if v > 1e12 else 1.0), tz=timezone.utc)
    return _ts(v)


def attach_session(out: Dict[str, Any], source: str, now: Optional[datetime] = None) -> None:
    m = _SESSION_SOURCES.match(source or "")
    if not m:
        return
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    if "session" in fd or "session_state" in fd:
        return
    market = _MKT_NORM.get(str(fd.get("market_id") or (m.group(2) or "")).lower())
    if not market:
        return
    data_dt: Optional[datetime] = None
    basis_note = "computed at request time from live data"
    holders = [(fd.get("latest_signal"), "timestamp"), (fd.get("signal"), "timestamp"), (fd.get("signal"), "as_of")]
    if "/unified/symbol/" in (source or ""):
        holders.append((fd.get("internal"), "timestamp"))   # 시장 단위 unified 에도 internal 이 있다 — 종목 응답에만
    for holder, key in holders:
        if isinstance(holder, dict) and holder.get(key) is not None:
            data_dt = _epoch_to_dt(holder.get(key))
            if data_dt:
                basis_note = "time of the latest signal bar"
                break
    ref = data_dt or now or datetime.now(timezone.utc)
    sm = session_meta(market, ref, now)
    sm["as_of"] = ref.isoformat().replace("+00:00", "Z")
    sm["as_of_basis"] = basis_note
    fd["session"] = sm
