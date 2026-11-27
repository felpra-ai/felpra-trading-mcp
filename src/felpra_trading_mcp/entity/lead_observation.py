# -*- coding: utf-8 -*-
"""
선행 대상의 직전 세션 실현 변동 — 엔티티 연결의 target_observation (2026-10-18 카나리 후속 CF9)
==============================================================================================
`<symbol> lags <HYG>` 같은 상위계층 연결은 지금까지 대상의 관측값이 없었다(승인된 엔티티 제안 §2-4 의 예시에는
있었다 — 진단 `diag_mcp_canary_followup_phase0_2026_10_16.md` §6-1). 여기서는 대상의 **확정된 마지막 일봉 세션**의
종가 대 종가 수익률을 DB 실값으로 붙인다. 없으면 null 과 gaps 다.

사실(진단 §6-3~§6-5)을 그대로 반영한 규칙:
  - 원천: macro_instrument → market_global.candles · ETF → .KS/.KQ = market_kr_struct, -USD = market_coin_struct,
    그 밖 = market_us_struct · 국장 바스켓 → 구조 JSON 멤버 + market_{m}.candles 1d 동일가중 로그수익률(학습기와 같은 합성).
  - 봉 timestamp = 세션 현지 날짜 00:00 UTC. 주말 날짜 봉은 유령봉(외환 토요일·선물/DXY 일요일)이라 뺀다(crypto 제외).
    장중 진행봉(국장 당일 15:40 KST 전 · 미장 당일 16:00 ET 전 · crypto 당일 UTC)도 뺀다.
  - 미장 세션 D 의 봉은 수집기 yfinance `end` 배타 때문에 D+1 09:00 KST 이후에야 들어온다. 그래서 국장 개장 전
    아침엔 '간밤' 세션이 아직 없다 → 직전에 도착한 세션 값을 싣고 stale=true · gap 'stale' 로 밝힌다.
  - lag_days 는 **달력 일수**(cross_layer_leadlag.py). [2026-10-19 M-03] 짝은 세션 기준(선행 세션 마감 뒤 처음 열리는
    뒤따르는 쪽 세션) — alignment_state ∈ aligned / misaligned / pending_follow_session(aligned=null)
    (+ pending_lead_data·late 10-20 · no_new_lead_session 11-04 — 선행 시장 휴장으로 짝이 없음). 달력 lag 표본에
    이 짝이 들어갈 수 있었는지는 pairing_in_link_sample(금→월 = false).
  - 최신 봉이 30일보다 오래된 대상(예: 455030.KS 마지막 03-27)은 관측값 null + gap 'data_quality'.
결론("오늘 오른다")은 만들지 않는다 — 실현값과 연결의 검증 상태(evidence.validation)를 나란히 둘 뿐이다.
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from felpra_trading_mcp.entity import sources as S
from felpra_trading_mcp.entity.assembler import gap
from felpra_trading_mcp.entity.session import _KST, _is_holiday, _us_eastern, session_times

logger = logging.getLogger("MarketMCP")

TTL_OBS = 600.0
DEAD_AFTER_DAYS = 30
_LOOKBACK_DAYS = 20
_KR_FINAL_GRACE = timedelta(minutes=10)   # 마감 + 2분 최종 패스 + 여유 (평상일 15:40)
# 미장 **선행** 봉의 확정 시각은 반일장에도 16:00 ET 로 둔다 — 수집기 1d R1 규칙(data_collection/core/daily_session.py
#   SESSION_RULES us_listed 16:00 + settle)이 반일장에도 16:00 을 기다리므로, 13:00 으로 당기면 도착 예정(arrival_rules)이
#   실제 도착보다 3시간 일러 '늦음' 으로 잘못 나온다. 뒤따르는 쪽(follow) 세션은 실제 시간표(session_times)를 쓴다.
_US_LEAD_CLOSE = dtime(16, 0)


def _kr_final(d: date) -> dtime:
    """국장 d 세션 봉을 확정으로 볼 시각 — 그날 마감(수능 16:30) + 10분."""
    close = session_times("kr_stock", d)[1]
    return (datetime.combine(d, close) + _KR_FINAL_GRACE).time()
_SIGNAL_SCHEMA = {"crypto": "market_coin", "kr_stock": "market_kr", "us_stock": "market_us"}

INTERPRETATION = (
    "target_observation on a lead link = the lead target's last confirmed daily session, close to close "
    "(DB values only). stale=true means the expected latest session has not been collected yet. "
    "lag_alignment pairs that session with the first follower session that opens after it closes: "
    "alignment_state=pending_follow_session means that follower session has not started yet (aligned=null), "
    "pending_lead_data means the expected lead session bar has not arrived yet (aligned=null, see expected_at), "
    "late means it is past expected_at and still missing, "
    "aligned means it is the current or just-finished follower session, misaligned means the realized move "
    "belongs to an earlier pairing and a newer lead session has opened or is due before the next follower "
    "session (e.g. the overnight session is not collected yet), no_new_lead_session means the lead market has "
    "had no session since that pairing (holiday or weekend; aligned=null, lead_market_closed_on lists lead "
    "holidays) so the next follower session has no new lead move to pair with. "
    "pairing_in_link_sample=false means the link was measured on calendar-day lags that exclude this pairing "
    "(e.g. Friday US -> Monday KR). A realized move does not change the link's measured validity "
    "(evidence.validation)."
)


def _source(target: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """(schema, calendar class) — calendar class ∈ us / kr / crypto. 그 밖 대상은 None."""
    t, i = target.get("type"), str(target.get("id") or "")
    if t == "macro_instrument":
        return "market_global", "us"
    if t == "etf":
        if i.endswith((".KS", ".KQ")):
            return "market_kr_struct", "kr"
        if i.endswith("-USD"):
            return "market_coin_struct", "crypto"
        return "market_us_struct", "us"
    return None


def _session_date(ts: Any) -> Optional[date]:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).date()
    except (TypeError, ValueError, OverflowError):
        return None


def _in_progress(cls: str, d: date, now: datetime) -> bool:
    if cls == "crypto":
        return d >= now.astimezone(timezone.utc).date()
    if cls == "kr":
        local = now.astimezone(_KST)
        return d >= local.date() and local.time() < _kr_final(local.date())
    local = now.astimezone(_us_eastern())
    return d >= local.date() and local.time() < _US_LEAD_CLOSE


def _valid(cls: str, d: date, now: datetime) -> bool:
    if cls != "crypto" and d.weekday() >= 5:   # 유령봉
        return False
    return not _in_progress(cls, d, now)


def _prev_trading(d: date, market: str) -> date:
    d -= timedelta(days=1)
    while d.weekday() >= 5 or _is_holiday(market, d):
        d -= timedelta(days=1)
    return d


def expected_session(cls: str, now: datetime) -> date:
    """지금 시점에 확정돼 있어야 할 대상 쪽 최신 세션 날짜."""
    if cls == "crypto":
        return now.astimezone(timezone.utc).date() - timedelta(days=1)
    tz, market = (_KST, "kr_stock") if cls == "kr" else (_us_eastern(), "us_stock")
    local = now.astimezone(tz)
    d = local.date()
    close = _kr_final(d) if cls == "kr" else _US_LEAD_CLOSE
    if d.weekday() < 5 and not _is_holiday(market, d) and local.time() >= close:
        return d
    return _prev_trading(d, market)


def follow_session(follow_market: str, now: datetime) -> date:
    """뒤따르는 쪽(엔티티 시장)의 '다음에 끝날' 세션 날짜 — 실현값이 짝지어질 세션."""
    if follow_market == "crypto":
        return now.astimezone(timezone.utc).date()
    local = now.astimezone(_KST if follow_market == "kr_stock" else _us_eastern())
    d = local.date()
    if (d.weekday() < 5 and not _is_holiday(follow_market, d)
            and local.time() < session_times(follow_market, d)[1]):   # 수능 16:30 · 반일장 13:00
        return d
    d += timedelta(days=1)
    while d.weekday() >= 5 or _is_holiday(follow_market, d):
        d += timedelta(days=1)
    return d


def _bars(schema: str, symbol: str) -> List[Dict[str, Any]]:
    since = int((datetime.now(timezone.utc) - timedelta(days=_LOOKBACK_DAYS)).timestamp())

    def _q():
        return S._rows(
            schema,
            "SELECT timestamp, close, inserted_at FROM candles WHERE symbol = ? AND interval = '1d' "
            "AND timestamp > ? ORDER BY timestamp DESC LIMIT 15",
            (symbol, since),
        )
    return S._cache.get_or_set(("lead_bars", schema, symbol), TTL_OBS, _q)


def _last_bar_date(schema: str, symbol: str) -> Optional[date]:
    def _q():
        r = S._rows(schema, "SELECT MAX(timestamp) AS m FROM candles WHERE symbol = ? AND interval = '1d'", (symbol,))
        return r[0]["m"] if r else None
    return _session_date(S._cache.get_or_set(("lead_last", schema, symbol), TTL_OBS, _q))


def _iso(v: Any) -> Optional[str]:
    if v is None:
        return None
    if hasattr(v, "isoformat"):
        return v.isoformat().replace("+00:00", "Z")
    return str(v)


def _realized(schema: str, cls: str, symbol: str, now: datetime) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(관측, gap 사유). 관측이 None 이면 사유 문자열을 준다."""
    rows = []
    for r in _bars(schema, symbol):
        d = _session_date(r.get("timestamp"))
        c = S.num(r.get("close"))
        if d is None or c is None or c <= 0 or not _valid(cls, d, now):
            continue
        rows.append((d, c, r.get("inserted_at")))
        if len(rows) == 2:
            break
    if len(rows) < 2:
        last = _last_bar_date(schema, symbol)
        if last is None:
            return None, f"{symbol}: no daily candles in {schema}.candles"
        if (now.date() - last).days > DEAD_AFTER_DAYS:
            return None, f"{symbol}: no daily candles since {last.isoformat()} ({schema}.candles)"
        return None, f"{symbol}: fewer than two confirmed sessions in the last {_LOOKBACK_DAYS} days"
    (d1, c1, ins), (d0, c0, _) = rows
    return {
        "last_session_return": round(c1 / c0 - 1.0, 5),
        "session_date": d1.isoformat(),
        "prior_session_date": d0.isoformat(),
        "received_at": _iso(ins),
        "source_table": f"{schema}.candles",
    }, None


def _basket_realized(market: str, gid: str, structure: Optional[Dict[str, Any]],
                     now: datetime) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    schema = _SIGNAL_SCHEMA.get(market)
    members = [k for _, k, _ in ((structure or {}).get("members") or {}).get(gid, [])]
    if not schema or not members:
        return None, f"{gid}: no member list to synthesize a basket return"
    cls = {"crypto": "crypto", "kr_stock": "kr", "us_stock": "us"}[market]
    since = int((datetime.now(timezone.utc) - timedelta(days=_LOOKBACK_DAYS)).timestamp())

    def _q():
        return S._rows(
            schema,
            "SELECT symbol, timestamp, close FROM candles WHERE symbol = ANY(?) AND interval = '1d' "
            "AND timestamp > ? ORDER BY symbol, timestamp",
            (members, since),
        )
    rows = S._cache.get_or_set(("lead_basket", schema, gid), TTL_OBS, _q)
    by_sym: Dict[str, List[Tuple[date, float]]] = {}
    for r in rows:
        d = _session_date(r.get("timestamp"))
        c = S.num(r.get("close"))
        if d is None or c is None or c <= 0 or not _valid(cls, d, now):
            continue
        by_sym.setdefault(str(r.get("symbol")), []).append((d, c))
    latest: Dict[date, int] = {}
    for bars in by_sym.values():
        if len(bars) >= 2:
            latest[bars[-1][0]] = latest.get(bars[-1][0], 0) + 1
    if not latest:
        return None, f"{gid}: members have fewer than two confirmed sessions"
    d1 = max(latest, key=lambda d: (latest[d], d))
    logs, prior = [], None
    for bars in by_sym.values():
        for i in range(1, len(bars)):
            if bars[i][0] == d1:
                logs.append(math.log(bars[i][1] / bars[i - 1][1]))
                prior = bars[i - 1][0] if prior is None else max(prior, bars[i - 1][0])
                break
    if not logs:
        return None, f"{gid}: no member has a bar on {d1.isoformat()}"
    return {
        "last_session_return": round(math.exp(sum(logs) / len(logs)) - 1.0, 5),
        "session_date": d1.isoformat(),
        "prior_session_date": prior.isoformat() if prior else None,
        "source_table": f"synthetic: equal-weight log return of {len(logs)}/{len(members)} members ({schema}.candles)",
        "members_used": len(logs),
    }, None


def _lead_close_utc(cls: str, d: date) -> datetime:
    """대상(선행) 세션 d 의 마감 시각(UTC). 국장 = 그날 마감(수능 16:30) · 미장 = 16:00 ET(위 _US_LEAD_CLOSE 주석)."""
    if cls == "crypto":
        return datetime.combine(d + timedelta(days=1), dtime(0, 0), tzinfo=timezone.utc)
    if cls == "kr":
        return datetime.combine(d, session_times("kr_stock", d)[1], tzinfo=_KST).astimezone(timezone.utc)
    return datetime.combine(d, _US_LEAD_CLOSE, tzinfo=_us_eastern()).astimezone(timezone.utc)


def _follow_open_utc(follow_market: str, d: date) -> datetime:
    """뒤따르는 쪽 세션 d 의 개장 시각(UTC) — 수능·새해 첫 거래일 국장 10:00."""
    if follow_market == "crypto":
        return datetime.combine(d, dtime(0, 0), tzinfo=timezone.utc)
    tz = _KST if follow_market == "kr_stock" else _us_eastern()
    return datetime.combine(d, session_times(follow_market, d)[0], tzinfo=tz).astimezone(timezone.utc)


def paired_follow_session(cls: str, lead_date: date, follow_market: str) -> date:
    """세션 기준 짝 — 선행 세션 마감 **뒤에 처음 열리는** 뒤따르는 쪽 거래 세션.

    [2026-10-19 카나리 M-03] 종전 짝은 `lead + lag_days(달력)` 이라 금요일 미장 → 월요일 국장이 구조상 항상
    어긋남(false)으로 나왔다. 세션 기준으로는 금요일 미장의 짝이 월요일 국장이다.
    """
    close = _lead_close_utc(cls, lead_date)
    d = lead_date - timedelta(days=1)
    for _ in range(14):
        d += timedelta(days=1)
        if follow_market != "crypto" and (d.weekday() >= 5 or _is_holiday(follow_market, d)):
            continue
        if _follow_open_utc(follow_market, d) >= close:
            return d
    return d


_CLS_MARKET = {"kr": "kr_stock", "us": "us_stock"}


def _newer_lead_before(cls: str, lead_date: date, follow_market: str, follow_date: date) -> bool:
    """lead_date 뒤에 열리는 선행 세션 중 뒤따르는 세션 follow_date 개장 전에 마감하는 것이 있는가.

    있으면(또는 곧 마감하면) 그 세션이 다음 짝 → 지금 실현값은 지난 짝(misaligned). 없으면 선행 시장이 그 사이
    쉬었다(no_new_lead_session). 같은 정의의 표준 라이브러리 판 = shared/market_state/expect.newer_lead_session_before.
    """
    open_fs = _follow_open_utc(follow_market, follow_date)
    lead_market = _CLS_MARKET.get(cls)
    d = lead_date
    for _ in range(14):
        d += timedelta(days=1)
        if _lead_close_utc(cls, d) > open_fs:
            return False
        if lead_market and (d.weekday() >= 5 or _is_holiday(lead_market, d)):
            continue
        return True
    return True


def _lead_closed_days(cls: str, lead_date: date, follow_date: date) -> List[str]:
    """선행 세션과 뒤따르는 세션 사이 선행 시장의 평일 휴장일(주말 제외)."""
    lead_market = _CLS_MARKET.get(cls)
    if not lead_market:
        return []
    out, d = [], lead_date + timedelta(days=1)
    while d <= follow_date:
        if d.weekday() < 5 and _is_holiday(lead_market, d):
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _finish(obs: Dict[str, Any], cls: str, follow_market: str, lag_days: Optional[int], now: datetime,
            symbol: Optional[str] = None) -> None:
    exp = expected_session(cls, now)
    sd = date.fromisoformat(obs["session_date"])
    obs["expected_session_date"] = exp.isoformat()
    obs["stale"] = sd < exp
    if obs["stale"]:
        from felpra_trading_mcp.arrival_rules import expected_arrival_utc
        obs["expected_at"] = expected_arrival_utc(cls, exp, symbol).isoformat().replace("+00:00", "Z")
    if lag_days is not None:
        fs = follow_session(follow_market, now)
        pf = paired_follow_session(cls, sd, follow_market)
        # [2026-10-19 카나리 M-03] 상태값 — 아직 시작 전인 짝 세션을 '어긋남' 으로 말하지 않는다.
        # [2026-10-20 카나리 K2] 기대한 선행 세션 봉이 아직 안 온 경우(stale)를 진짜 어긋남과 구분한다:
        #   기대 세션이 들어오면 맞는 짝이 되면 pending_lead_data(도착 예정 전) / late(예정 지남). 10-20 07:45 의
        #   'misaligned' 는 이 경우였다(EWY·HYG 10-19 봉 미도착).
        from felpra_trading_mcp.arrival_rules import expected_arrival_utc
        exp_at = expected_arrival_utc(cls, exp, symbol) if obs["stale"] else None
        if obs["stale"] and paired_follow_session(cls, exp, follow_market) >= fs:
            state = "late" if now > exp_at else "pending_lead_data"
            pf = paired_follow_session(cls, exp, follow_market)
        elif pf < fs:
            # 이 실현값의 짝 세션은 이미 지났다. [2026-11-04 시장 상태 단계 2 — D6·KQ6 a] 그런데 그 뒤 선행 시장이
            #   쉬어(휴장·주말) 다음 뒤따르는 세션과 짝지을 새 선행 세션이 아예 없으면 어긋남이 아니다 — 종전엔
            #   misaligned 로 나와 "간밤 세션 미수집" 으로 읽혔다(11-27 아침 미장 추수감사절 다음 날 등).
            state = ("misaligned" if _newer_lead_before(cls, sd, follow_market, fs)
                     else "no_new_lead_session")
        elif now < _follow_open_utc(follow_market, pf):
            state = "pending_follow_session"
        else:
            state = "aligned"
        shown_fs = fs if state in ("misaligned", "no_new_lead_session") else pf
        obs["lag_alignment"] = {
            "lag_days": int(lag_days),
            "lead_session": sd.isoformat(),
            "follow_session": shown_fs.isoformat(),
            "alignment_state": state,
            "aligned": (None if state in ("pending_follow_session", "pending_lead_data", "no_new_lead_session")
                        else (state == "aligned")),
            # 링크는 달력 lag 로 측정됐다 — 이 실현값의 짝(예: 금→월 = 3일)이 그 표본에 들어갈 수 있었는가
            "pairing_in_link_sample": (pf - sd).days == int(lag_days),
        }
        if state == "no_new_lead_session":
            obs["lag_alignment"]["lead_market_closed_on"] = _lead_closed_days(cls, sd, fs)


def observe_target(target: Dict[str, Any], follow_market: str, lag_days: Optional[int],
                   structure: Optional[Dict[str, Any]], now: Optional[datetime] = None
                   ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    now = now or datetime.now(timezone.utc)
    symbol: Optional[str] = None
    if target.get("type") == "group":
        obs, why = _basket_realized(follow_market, str(target.get("id")), structure, now)
        cls = {"crypto": "crypto", "kr_stock": "kr", "us_stock": "us"}.get(follow_market, "us")
    else:
        src = _source(target)
        if src is None:
            return None, None
        schema, cls = src
        symbol = str(target.get("id"))
        obs, why = _realized(schema, cls, symbol, now)
    if obs:
        _finish(obs, cls, follow_market, lag_days, now, symbol)
    return obs, why


def attach_lead_observations(follow_market: str, links: List[Dict[str, Any]], gaps: List[Dict[str, Any]],
                             section: str, structure: Optional[Dict[str, Any]] = None,
                             now: Optional[datetime] = None) -> int:
    """`<entity> lags <target>` 상위계층 연결에 target_observation 을 붙이고 비는 칸을 gaps 로 밝힌다.

    반환 = 관측값을 붙인 연결 수. 섹션당 gap 은 사유별 1줄로 묶는다(응답 크기).
    """
    now = now or datetime.now(timezone.utc)
    stale, missing, done = [], [], 0
    for lk in links:
        if lk.get("relation") != "lags" or "target_observation" in lk:
            continue
        t = lk.get("target") or {}
        lag = (lk.get("evidence") or {}).get("lag_days")
        try:
            obs, why = observe_target(t, follow_market, lag, structure, now)
        except Exception as e:  # 한 대상의 조회 실패가 응답 전체를 깨지 않게 — 사유는 gap 으로 드러낸다
            logger.error("lead_observation %s/%s failed: %s", follow_market, t.get("id"), e, exc_info=True)
            obs, why = None, f"{t.get('id')}: lookup failed ({type(e).__name__})"
        if obs:
            lk["target_observation"] = obs
            done += 1
            if obs.get("stale"):
                stale.append(f"{t.get('id')} (latest {obs['session_date']}, expected {obs['expected_session_date']}"
                             f" by {obs.get('expected_at') or '?'})")
        elif why:
            lk["target_observation"] = None
            missing.append(why)
    if stale:
        from felpra_trading_mcp.arrival_rules import expected_at_basis
        # [2026-10-20 카나리 K2] 종전 문구 "arrive after 09:00 KST" 는 실측과 달랐다(10-20 ETF 10:05 KST 에도 미도착).
        # [2026-11-04 D7] 근거 문장도 고정 KST 시각이 아니라 R1 플래그·마감 규칙에서 만든다(R-08).
        gaps.append(gap(section, "stale",
                        "Expected latest session not collected yet for: " + "; ".join(stale[:8])
                        + ". Values shown are the last collected session. " + expected_at_basis()))
    if missing:
        gaps.append(gap(section, "data_quality", "No realized move for: " + "; ".join(missing[:8]) + "."))
    return done


def attach_macro_lead_observations(links: List[Dict[str, Any]], now: Optional[datetime] = None) -> int:
    """거시 → 종목 연결(direction='macro')의 앞선 계기(evidence.lead_symbol)에 lead_observation 을 붙인다.

    이 연결의 표적은 뒤따르는 종목이라 target_observation 은 그 종목의 시그널이다 — 앞선 쪽 실현값은 따로 둔다.
    """
    now = now or datetime.now(timezone.utc)
    done = 0
    for lk in links:
        ev = lk.get("evidence") or {}
        lead = ev.get("lead_symbol")
        if not lead or "lead_observation" in lk:
            continue
        follow_market = (lk.get("target") or {}).get("market")
        try:
            obs, _why = observe_target({"id": lead, "type": "macro_instrument"}, follow_market, ev.get("lag_days"),
                                       None, now)
        except Exception as e:  # 개별 실패는 그 연결만 비운다(명시적 사유: 관측 보조 필드)
            logger.error("macro lead_observation %s failed: %s", lead, e, exc_info=True)
            obs = None
        lk["lead_observation"] = obs
        done += 1 if obs else 0
    return done
