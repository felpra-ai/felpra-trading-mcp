# -*- coding: utf-8 -*-
"""[2026-11-19 카나리 11-18 D1 · KD1] 실적·배당락 근접 표지 — 외부 응답 전용 (MCP 외부 판 · 매매 0).

증상(카나리 11-18, 5일째): NVDA 실적(11-17 21:00Z) 일정은 unified/external resource 에만 있었고 get_symbol_context ·
get_signals · explain_decision 에는 없었다. 실적 직후 아침에도 마감 시그널(as_of 21:00Z)에 '실적 전 시그널' 표시가 없었다.
진단 §2 D1: 판정 규칙(`external_context.core.event_tracker._VOLATILITY_WINDOWS` — earnings 전 5일·후 3일 · 배당락 전 3·후 1)은
있는데 호출처가 0 이었다(배선 없음).

규칙(수정안 §2-1):
- 원천 = `external_context.scheduled_events` 의 yfinance earnings·ex_dividend(쓸 수 있는 종목 일정은 이 둘뿐 — DART EARNINGS 는
  symbol 이 비어 있고 crypto 종목 일정은 0행).
- 창 숫자만 event_tracker 에서 가져온다. `_volatility_zone` 은 쓰지 않는다 — 당일 발표 전(day_offset 0)을 'post' 로 낸다.
- 시각 정밀도: us = datetime(장전 12:30/13:30Z · 장후 20:00/21:00Z) · kr = date(yfinance 시각이 전부 06:00Z 자리표시).
  datetime 이면 `signal_as_of <= event_at` 을 실적 전 시그널로 본다(21:00Z 봉 끝 라벨 = 발표 전 봉으로 계산된 값).
  date 이면 KST 날짜로 비교하고 같은 날은 판정하지 않는다(null + 사유).
- 같은 (symbol, type) 안에서 예정일 간격 ≤ 21일인 행 = 같은 회차(재등록으로 날짜가 미끄러진 것) → 최신 created 1건,
  밀린 날짜는 `date_changed_from`. 그보다 먼 행(다음 분기)은 다른 회차라 접지 않는다(CF11 접기를 그대로 쓰면 지운다).
- 블록에 `scheduled_at`·`status` 키를 함께 두지 않는다(mcps.event_status.apply 가 그런 dict 를 다시 쓴다).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("MarketMCP")

EVENT_TYPES = ("earnings", "ex_dividend")
FOLD_DAYS = 21
TTL_SEC = 300.0
_SCOPE = {"crypto": "coin_market", "kr_stock": "kr_market", "us_stock": "us_market"}
_KST = timezone(timedelta(hours=9))
NOTE = ("event_proximity = the symbol's scheduled earnings / ex-dividend date when it is inside the volatility window "
        "(earnings 5 days before to 3 days after; ex-dividend 3 before to 1 after). pre_event_signal = the signal was "
        "computed before the event (its data does not include the result). Dates come from yfinance and can move; "
        "kr dates carry no time of day (date precision).")


def windows() -> Dict[str, Dict[str, int]]:
    from external_context.core.event_tracker import _VOLATILITY_WINDOWS
    return {t: {"pre_days": int(_VOLATILITY_WINDOWS[t]["pre_days"]), "post_days": int(_VOLATILITY_WINDOWS[t]["post_days"])}
            for t in EVENT_TYPES if t in _VOLATILITY_WINDOWS}


def _window_rows() -> List[Dict[str, Any]]:
    """전 시장 창 후보 행(지난 7일 ~ 앞 31일) — 프로세스 캐시 300초 · 쿼리 1회(실측 index scan 293행 12.8ms)."""
    from felpra_trading_mcp.entity.sources import _cache, _rows

    def _q() -> List[Dict[str, Any]]:
        return _rows(
            "external_context",
            "SELECT id, symbol, event_type, scheduled_at, status, source, created_at, details "
            "FROM external_context.scheduled_events "
            "WHERE scheduled_at >= NOW() - INTERVAL '7 days' AND scheduled_at < NOW() + INTERVAL '31 days' "
            "AND source = 'yfinance' AND event_type IN ('earnings', 'ex_dividend') "
            "AND COALESCE(status, '') <> 'superseded'",
        )
    return _cache.get_or_set(("event_proximity_rows",), TTL_SEC, _q)


def _fold(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """같은 회차(예정일 간격 ≤ FOLD_DAYS) 접기 — 최신 created 가 대표, 나머지 예정일은 date_changed_from."""
    from felpra_trading_mcp.entity.session import epoch_from_any
    out: List[Dict[str, Any]] = []
    for r in sorted(rows, key=lambda r: epoch_from_any(r.get("created_at")) or 0.0, reverse=True):
        at = epoch_from_any(r.get("scheduled_at"))
        if at is None:
            continue
        for c in out:
            if abs(c["_at"] - at) <= FOLD_DAYS * 86400:
                if at != c["_at"]:
                    c["_moved"].append(at)
                break
        else:
            out.append({"_row": r, "_at": at, "_moved": []})
    return out


def _iso(ts: Optional[float]) -> Optional[str]:
    from felpra_trading_mcp.entity.session import iso_utc
    return iso_utc(ts)


def _judge(market: str, ev: Dict[str, Any], signal_as_of: Optional[float], now_ts: float) -> Optional[Dict[str, Any]]:
    r, at = ev["_row"], ev["_at"]
    etype = str(r.get("event_type") or "").lower()
    rule = windows().get(etype)
    if not rule:
        return None
    precision = "date" if market == "kr_stock" else "datetime"
    out: Dict[str, Any] = {"event_type": etype, "event_at": _iso(at), "time_precision": precision}
    if precision == "datetime":
        delta = at - now_ts
        out["days_to_event"] = round(delta / 86400.0, 2)
        if 0 < delta <= rule["pre_days"] * 86400:
            window = "pre"
        elif -rule["post_days"] * 86400 <= delta <= 0:
            window = "post"
        else:
            window = "none"
        pre = None if signal_as_of is None else bool(signal_as_of <= at)
        reason = None if signal_as_of is not None else "signal time unknown"
    else:
        d_ev = datetime.fromtimestamp(at, _KST).date()
        d_now = datetime.fromtimestamp(now_ts, _KST).date()
        d = (d_ev - d_now).days
        out["days_to_event"] = d
        window = ("pre" if 1 <= d <= rule["pre_days"] else "event_day" if d == 0
                  else "post" if -rule["post_days"] <= d <= -1 else "none")
        pre, reason = None, "signal time unknown"
        if signal_as_of is not None:
            d_sig = datetime.fromtimestamp(signal_as_of, _KST).date()
            if d_sig < d_ev:
                pre, reason = True, None
            elif d_sig > d_ev:
                pre, reason = False, None
            else:
                reason = "same KST date as the event; the event time of day is not recorded (date precision)"
    if window == "none":
        return None
    out.update({"window": window, "window_rule": dict(rule),
                "signal_as_of": _iso(signal_as_of), "pre_event_signal": pre})
    if reason:
        out["pre_event_signal_reason"] = reason
    out.update({"date_is_estimate": _estimate_flag(r.get("details")),
                "date_changed_from": [_iso(t) for t in sorted(ev["_moved"])],
                "source": r.get("source"), "event_id": r.get("id")})
    return out


def _estimate_flag(details: Any) -> Optional[bool]:
    """[2026-11-23 KD2] writer 가 details.is_estimate 에 담은 야후 isEarningsDateEstimate — bool 이 아니면 None(모름)."""
    import json
    if isinstance(details, str):
        try:
            details = json.loads(details)
        except ValueError:
            return None
    v = details.get("is_estimate") if isinstance(details, dict) else None
    return v if isinstance(v, bool) else None


def for_symbols(market: str, signal_as_of: Dict[str, Optional[float]],
                now: Optional[datetime] = None) -> Dict[str, Dict[str, Any]]:
    """{symbol: 근접 블록} — 창 안 일정이 있는 종목만(sparse). crypto·범위 밖 시장은 빈 dict."""
    scope = _SCOPE.get(market)
    if not scope or market == "crypto" or not signal_as_of:
        return {}
    from felpra_trading_mcp.external_context.core.news_scope import event_target_markets
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    want = {str(s).upper(): s for s in signal_as_of}
    by_key: Dict[tuple, List[Dict[str, Any]]] = {}
    for r in _window_rows():
        sym = str(r.get("symbol") or "").upper()
        if sym not in want or scope not in event_target_markets(r.get("source"), r.get("symbol")):
            continue
        by_key.setdefault((sym, str(r.get("event_type") or "").lower()), []).append(r)
    out: Dict[str, Dict[str, Any]] = {}
    for (sym, _t), rows in by_key.items():
        orig = want[sym]
        for ev in _fold(rows):
            blk = _judge(market, ev, signal_as_of.get(orig), now_ts)
            if blk is None:
                continue
            cur = out.get(orig)
            if cur is None or abs(blk["days_to_event"]) < abs(cur["days_to_event"]):
                out[orig] = blk
    return out


def for_symbol(market: str, symbol: str, signal_as_of: Optional[float],
               now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    return for_symbols(market, {symbol: signal_as_of}, now).get(symbol)
