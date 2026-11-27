# -*- coding: utf-8 -*-
"""[2026-10-28] 공통 응답 meta — 첫접촉 Phase 2 Stage 1-b 항목 7 (D16, 제안서 §3-1).

외부 주체 응답(`mcps.compliance.convert_for_caller` 외부 분기)의 최상위에 `meta` 하나를 붙인다. 엔티티 tool 의 meta
(`mcps/tools/entity_context.py` — data_type·execution·served_at·data_as_of·data_age_seconds·session_state·basis)를
전 tool·resource 로 일반화한 것이다. 이미 meta 가 있으면(엔티티) **없는 키만** 채운다.

| 키 | 소스 |
|---|---|
| data_type · execution · market_data | `compliance.SOURCE_DATA_TYPES` 분류표(§3-2) — 혼합 응답은 data_type_sections |
| served_at | 이 응답을 내보내는 시각(미들웨어 `_stamp` 가 최상위 timestamp 와 같은 값으로 맞춘다) |
| computed_at | 결과 계산 시각 — 원천 시각 키(아래 _COMPUTED_KEYS)가 있으면 그것, 없으면 envelope 조립 시각 |
| data_as_of | 시장 관측 끝 시각 — 명시 경로만 본다(full_data 재귀 스캔 금지, D16). 모르면 None(= 미측정) |
| data_age_seconds | served_at − data_as_of, 모르면 None |
| session_state · basis | `mcps.session` 단일 소스. 다시장 응답은 시장별 dict. 이력·서비스 응답은 not_applicable |
| next_update_at | 시그널 계층 단일 시장·장중일 때만 data_as_of + 사이클(coin 15분·kr/us 5분), 그 밖 None |
| cache | {hit, age_sec} — envelope 조립 뒤 경과(캐시된 envelope 면 0 보다 크다) |
| interpretation | `compliance.OUTPUT_NATURE[data_type]` (description 의 Output nature 와 같은 문장) |

필드 정의 문장(`compliance.META_NOTE`)은 응답마다 싣지 않는다(약 400B) — `get_system_card.field_definitions` 에 한 번.

에러 envelope(error=true)에는 붙이지 않는다(데이터가 없다). 내부 주체 응답은 이 모듈을 거치지 않는다.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger("MarketMCP")

_MARKETS = ("crypto", "kr_stock", "us_stock")
_MKT_NORM = {"crypto": "crypto", "coin": "crypto", "coin_market": "crypto", "kr_stock": "kr_stock", "kr": "kr_stock",
             "kr_market": "kr_stock", "us_stock": "us_stock", "us": "us_stock", "us_market": "us_stock"}
_SOURCE_MARKET_RE = re.compile(r"^market://(crypto|kr_stock|us_stock)/")
# 계산 시각 후보 — full_data(또는 평면 envelope) 최상위의 원천 시각 키(진단 §11-2). 순서 = 우선순위.
_COMPUTED_KEYS = ("computed_at", "snapshot_at", "batch_at", "generated_at", "updated_at")
_HISTORY_TYPES = ("resolved_history", "service_meta")


def _parse_dt(v: Any) -> Optional[datetime]:
    """ISO 문자열 · epoch(초/ms) · datetime → aware UTC. 해석 불가면 None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, datetime):
        return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    if isinstance(v, (int, float)):
        if v <= 0:
            return None
        try:
            return datetime.fromtimestamp(float(v) / (1000.0 if v > 1e12 else 1.0), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(v, str) and v:
        s = v.strip()
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    return None


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def _fd(out: Dict[str, Any]) -> Dict[str, Any]:
    fd = out.get("full_data")
    return fd if isinstance(fd, dict) else out


def _market_of(out: Dict[str, Any], fd: Dict[str, Any], source: str) -> Optional[str]:
    m = _SOURCE_MARKET_RE.match(source or "")
    if m:
        return m.group(1)
    for holder in (fd, out, fd.get("meta") if isinstance(fd.get("meta"), dict) else {}):
        for k in ("market_id", "market"):
            v = holder.get(k) if isinstance(holder, dict) else None
            if isinstance(v, str) and v.lower() in _MKT_NORM:
                return _MKT_NORM[v.lower()]
    return None


def _computed_at(out: Dict[str, Any], fd: Dict[str, Any], assembled: Optional[datetime]):
    meta = out.get("meta") if isinstance(out.get("meta"), dict) else {}
    if meta.get("computed_at"):
        return _parse_dt(meta.get("computed_at")), "source"
    for k in _COMPUTED_KEYS:
        dt = _parse_dt(fd.get(k))
        if dt:
            return dt, f"full_data.{k}" if fd is not out else k
    sess = fd.get("session") if isinstance(fd.get("session"), dict) else None
    if sess and str(sess.get("as_of_basis") or "").startswith("time of the latest signal"):
        dt = _parse_dt(sess.get("computed_at"))
        if dt:
            return dt, "latest signal bar"
    return assembled, "response_assembled"


def _max_ts(rows: Any, key: str = "timestamp") -> Optional[datetime]:
    best = None
    if isinstance(rows, list):
        for r in rows[:500]:
            dt = _parse_dt(r.get(key)) if isinstance(r, dict) else None
            if dt and (best is None or dt > best):
                best = dt
    return best


def _data_as_of(out: Dict[str, Any], fd: Dict[str, Any], source: str,
                market: Optional[str] = None) -> Optional[datetime]:
    """명시 경로만(D16 — 재귀 스캔 금지). 못 찾으면 None = 미측정."""
    meta = out.get("meta") if isinstance(out.get("meta"), dict) else {}
    for v in (meta.get("data_as_of"), (fd.get("meta") or {}).get("data_as_of") if isinstance(fd.get("meta"), dict)
              else None, fd.get("data_as_of")):
        dt = _parse_dt(v)
        if dt:
            return dt
    sess = fd.get("session") if isinstance(fd.get("session"), dict) else None
    if sess and str(sess.get("as_of_basis") or "").startswith("time of the latest signal"):
        dt = _parse_dt(sess.get("as_of"))
        if dt:
            return dt
    if source == "get_signals":
        common = fd.get("common") if isinstance(fd.get("common"), dict) else {}
        return _parse_dt(common.get("timestamp")) or _max_ts(fd.get("signals"))
    if source == "get_signal_detail":
        sig = fd.get("latest_signal") if isinstance(fd.get("latest_signal"), dict) else {}
        return _parse_dt(sig.get("timestamp"))
    if source == "get_daily_brief" and market:
        # [2026-11-19 카나리 11-18 D12 · KD18 d] 단일 시장 브리프 = 그 시장 최신 시그널 사이클 시각
        return _brief_cycle_dt(fd, market)
    # 평면 envelope(served_at 이 따로 있으면 timestamp 는 데이터 시각 — compliance_middleware._stamp 와 같은 규칙)
    #   resource 평면 envelope(all/summary 등)의 timestamp 는 조립 시각이라 쓰지 않는다 — tool(get_role_analysis)만.
    if "served_at" in out and not source.startswith("market://"):
        return _parse_dt(out.get("timestamp"))
    return None


def _brief_cycle_dt(fd: Dict[str, Any], market: str) -> Optional[datetime]:
    """daily_brief `meta.windows.<목록>[market].cycles_utc[0]` — 외부 판은 KEY_RENAMES 가 키를 바꿔 두 이름을 다 본다."""
    meta = fd.get("meta") if isinstance(fd.get("meta"), dict) else {}
    wins = meta.get("windows") if isinstance(meta.get("windows"), dict) else {}
    for key in ("top_ranked_signals", "strong_signals"):
        w = wins.get(key)
        blk = w.get(market) if isinstance(w, dict) else None
        cyc = blk.get("cycles_utc") if isinstance(blk, dict) else None
        if isinstance(cyc, list) and cyc:
            return _parse_dt(cyc[0])
    return None


# [2026-11-19 카나리 11-18 D12 · KD18 a] 구조(그룹) 산출물 = 일봉 기반 — 데이터 나이(600초 규칙)가 아니라 '어느 세션의
#   봉인가' 로 판정한다(entity.session.structure_basis). 종전엔 장중 market://{m}/structure 가 늘 delayed 였다.
_STRUCTURE_SOURCE_RE = re.compile(r"^market://(crypto|kr_stock|us_stock)/structure(/group/[^/]+)?$")
# [2026-11-19 카나리 11-18 D5 · KD10] 데이터 시각이 시그널 봉 끝 라벨인 출처
_BAR_LABEL_SOURCES = frozenset({"get_signals", "get_signal_detail", "get_role_analysis", "explain_decision"})
_UNIFIED_SYMBOL_RE = re.compile(r"^market://(crypto|kr_stock|us_stock)/unified/symbol/[^/]+$")


def _session(market: Optional[str], data_type: str, data_dt: Optional[datetime], now: datetime,
             source: str = ""):
    """(session_state, basis). 다시장이면 시장별 dict."""
    if data_type in _HISTORY_TYPES:
        return "not_applicable", "not_applicable"
    from felpra_trading_mcp.session import data_basis, session_state
    if market is None:
        states = {m: session_state(m, now) for m in _MARKETS}
        return states, "per_market"
    st = session_state(market, now)
    if market == "crypto":
        return st, "always_open"
    ts = data_dt.timestamp() if data_dt else None
    if _STRUCTURE_SOURCE_RE.match(source or ""):
        from felpra_trading_mcp.entity.session import structure_basis
        basis = structure_basis(market, ts, st, now)
    else:
        basis = data_basis(market, ts, st, now.timestamp())
    if basis == "unknown":
        # [2026-11-19 카나리 11-18 D12 · KD18 a] 시각을 못 찾았으면 세션 시계로 — 닫힘 = last_session · 열림 = intraday_unverified
        #   (장중이지만 데이터 시각을 확인하지 못함). 종전 'unknown' 은 META_NOTE 어휘 밖이었다(3회째 재발).
        basis = "last_session" if st == "closed" else "intraday_unverified"
    return st, basis


def _market_data(data_type: str, state: Any, real_time_types) -> Any:
    """[2026-11-04 시장 상태 단계 2 — D5·KQ7 a] 시세 계층의 장 상태 — real_time(장중·crypto) | last_session_close(마감·휴장).

    종전 'real-time' 은 data_type 만 보고 붙여 토요일·휴장·마감 뒤 kr/us 도 real-time 이었다(카나리 10-31, R-02).
    다시장 응답(state 가 시장별 dict)은 시장별 dict 로 낸다 — session_state 와 같은 모양.
    """
    if data_type not in real_time_types:
        return None

    def one(st: Any) -> Optional[str]:
        if st in ("open", "always_open"):
            return "real_time"
        return "last_session_close" if st == "closed" else None

    if isinstance(state, dict):
        return {m: one(s) for m, s in state.items()}
    return one(state)


def build(out: Dict[str, Any], source: str, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """외부 응답에 붙일 meta dict. 에러 envelope 이면 None."""
    from felpra_trading_mcp.compliance import (
        HOLIDAY_CALENDAR_NOTE, OUTPUT_NATURE, REAL_TIME_DATA_TYPES, SIGNAL_CYCLE_SEC,
        SIMULATED_DATA_TYPES, data_type_of, mixed_sections_of,
    )
    if not isinstance(out, dict) or out.get("error") is True:
        return None
    now = now or datetime.now(timezone.utc)
    fd = _fd(out)
    existing = out.get("meta") if isinstance(out.get("meta"), dict) else {}
    data_type = existing.get("data_type") or data_type_of(source) or "unclassified"
    # 평면 envelope 는 served_at 이 조립 시각, 표준 envelope 는 timestamp 가 조립 시각(캐시 hit 이면 과거)
    assembled = _parse_dt(out.get("served_at")) or _parse_dt(out.get("timestamp"))
    if "served_at" not in out and assembled is None:
        assembled = now
    computed, computed_basis = _computed_at(out, fd, assembled)
    market = _market_of(out, fd, source)
    data_dt = _data_as_of(out, fd, source, market)
    # [2026-11-13 카나리 #25] 데이터 시각을 못 찾으면 장중 basis 가 'unknown'(META_NOTE 어휘 밖)이 됐다 — 산출 시각이
    #   원천 필드에서 왔으면(조립 시각이 아니면) 그 시각으로 판정한다. data_as_of 자체는 종전대로(측정 안 함 = null).
    basis_dt = data_dt
    if basis_dt is None and computed is not None and computed_basis != "response_assembled":
        basis_dt = computed
    state, basis = _session(market, data_type, basis_dt, now, source)

    execution = out.get("execution") or existing.get("execution")
    if not execution and data_type in SIMULATED_DATA_TYPES:
        execution = "simulated"
    meta: Dict[str, Any] = {
        "data_type": data_type,
        "execution": execution or None,
        "market_data": _market_data(data_type, state, REAL_TIME_DATA_TYPES),
        "served_at": _iso(now),
        "computed_at": _iso(computed),
        "computed_at_basis": computed_basis,
        "data_as_of": _iso(data_dt),
        "data_age_seconds": int((now - data_dt).total_seconds()) if data_dt else None,
        "session_state": state,
        "basis": basis,
        "next_update_at": None,
        "holiday_calendar": HOLIDAY_CALENDAR_NOTE if market in ("kr_stock", "us_stock") else None,
        "cache": None,
        "interpretation": OUTPUT_NATURE.get(data_type),
    }
    if data_dt is not None and (source in _BAR_LABEL_SOURCES or _UNIFIED_SYMBOL_RE.match(source or "")):
        # [2026-11-19 카나리 11-18 D5 · KD10] data_as_of = 시그널 봉의 끝 라벨 — 그 봉이 아직 형성 중이면(라벨 > 지금) 봉 끝까지
        #   같은 라벨의 점수가 다시 계산된다(그래서 data_age_seconds 가 음수일 수 있다 — 0 으로 깎지 않는다)
        meta["data_as_of_kind"] = "bar_end_label"
        meta["bar_state"] = "forming" if data_dt > now else "closed"
    if source == "get_daily_brief" and isinstance(state, dict):
        # [2026-11-19 카나리 11-18 D12 · KD18 d] 다시장 브리프 — basis 문자열(per_market)은 그대로(R-01 전제), 시장별 값을 따로
        meta["basis_by_market"] = {m: _session(m, data_type, _brief_cycle_dt(fd, m), now, source)[1] for m in state}
    sections = mixed_sections_of(source) if data_type == "mixed" else None
    if sections:
        # [2026-11-02 노출 표면 3-3] 응답에 실제로 있는 섹션만 — 무료 status 는 포지션·24h 블록을 뺀다(티어 보기)
        _secs_in = fd if isinstance(fd, dict) else {}
        sections = {k: v for k, v in sections.items() if k in _secs_in or k in out} or None
    if sections:
        meta["data_type_sections"] = sections
    if assembled is not None:
        age = max(0, int((now - assembled).total_seconds()))
        meta["cache"] = {"hit": age >= 2, "age_sec": age}
    if (data_type in ("signal_observation", "entity_context") and market and data_dt
            and state in ("open", "always_open")):
        meta["next_update_at"] = _iso(datetime.fromtimestamp(data_dt.timestamp() + SIGNAL_CYCLE_SEC[market],
                                                             tz=timezone.utc))
    # 엔티티 meta 등 이미 있는 값은 덮지 않는다(그쪽이 원천에 더 가깝다)
    for k, v in existing.items():
        meta[k] = v
    # [2026-11-04 D5 보정] market_data 는 **최종** session_state 와 같은 모양이어야 한다 — 엔티티 응답은 시장을 entity 블록에만
    #   두어 위 _market_of 가 못 찾고(market=None → 3시장 dict), session_state 는 엔티티 meta 의 단일 값이 덮는다.
    #   배포 직후 공개 경로 점검에서 get_market_context(us_stock)·get_symbol_context 가 3시장 dict 를 냈다.
    if "market_data" not in existing:
        meta["market_data"] = _market_data(data_type, meta.get("session_state"), REAL_TIME_DATA_TYPES)
    return meta


def apply(out: Any, source: str, now: Optional[datetime] = None) -> None:
    if not isinstance(out, dict):
        return
    try:
        meta = build(out, source, now)
    except Exception:
        # 코드 결함은 크게 — 하지만 meta 하나 때문에 외부 응답 전체를 막지는 않는다(meta 부재는 probe 8 이 잡는다)
        logger.error("[response_meta] meta 생성 실패 — source=%s", source, exc_info=True)
        return
    if meta is not None:
        out["meta"] = meta
