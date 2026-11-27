# -*- coding: utf-8 -*-
"""
External Context Resources
==========================
external_context DB(시장별 외부 데이터) 조회 Resource.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from felpra_trading_mcp.config import CACHE_TTL_MARKET_STATUS, get_external_db_path, connect_readonly
from felpra_trading_mcp.resources.resource_response import (
    build_resource_explanation,
    to_resource_text,
    with_explanation_contract,
    mcp_error,
    MCPErrorCode,
    MCPErrorAction,
    wrap_with_ai_summary,
)

logger = logging.getLogger("MarketMCP")


def _table_exists(conn: object, table_name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _fetch_all(conn: object, query: str, params: tuple = ()) -> List[Dict[str, Any]]:
    rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


# [2026-06-15] market_id 라우팅 — SQLite 시절엔 시장별 DB 파일이 물리 분리라 테이블
# read 에 market_id 필터가 불필요했다. PG 통합 후 external_context 한 스키마에 전 시장이
# 모이면서, 필터 없는 'FROM fundamentals' 가 시총 큰 KR 종목을 코인/미국 시장에도 노출
# (실측: coin/kr/us 모두 005930 삼성전자 반환). 펀더멘털 값을 발화에 노출하기 시작하면
# '코인장인데 삼성전자' 환각이 되므로 함께 차단. fundamentals/symbol_master 만 market_id
# 컬럼 보유(market_metrics/scheduled_events 는 미보유 → 필터 불가, 별도 이슈).
_MKT_ID_NORM = {
    "crypto": "coin_market", "coin": "coin_market", "coin_market": "coin_market",
    "kr": "kr_market", "kr_stock": "kr_market", "kr_market": "kr_market",
    "us": "us_market", "us_stock": "us_market", "us_market": "us_market",
}


# [2026-10-13] 뉴스 시장 범위 어휘(news_events.target_markets) — external_context/core/news_scope.py::MARKETS 와 같다.
_NEWS_MARKETS = ("coin_market", "kr_market", "us_market")
METRIC_ROWS_PER_TYPE = 3
_MULTI_TARGET_MIN = 3   # 대상이 이만큼 이상인 지표 = 종목 단위 지표(종목별 수급 등) — 목록 뒤로 보낸다
# 예산에 잘려도 남겨야 할 머리 지표(시장 공통 접미사) — 시장 요약·전략 재고·주체별 수급 주요 3종
_METRIC_HEAD_SUFFIXES = ("_strategy_total", "_strategy_production_count", "_strategy_degraded_count",
                         "_internal_breadth", "_structure_regime_score", "_structure_breadth", "_structure_index_spread",
                         "_investor_net_foreign", "_investor_net_individual", "_investor_net_pension")


def _cap_metric_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """[2026-11-13 카나리 #12] 지표별 행 상한 — 대상이 많은 지표(종목별 수급 등)는 |값| 큰 순 METRIC_ROWS_PER_TYPE 행.

    순서 = 대상 1개 지표(시장 요약) → 2개(지수 쌍 — KOSPI·KOSDAQ) → 종목 단위 지표. 32KB 예산(payload_budget)은 배열의
    앞 행을 남기므로 종목 단위 행이 늘어도 시장 단위 지표(전략 재고·breadth 등)가 밀려나지 않는다."""
    by: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows or []:
        by.setdefault(str(r.get("metric_type")), []).append(r)

    def _mag(r: Dict[str, Any]) -> float:
        try:
            return abs(float(r.get("value")))
        except (TypeError, ValueError):
            return -1.0
    out: List[Dict[str, Any]] = []
    # 순서 = 머리 지표(_METRIC_HEAD_SUFFIXES 순) → 대상 1개(시장 요약) → 2개(지수 쌍) → 다수(종목 단위).
    #   32KB 예산은 배열을 비례로 줄이며 앞 행을 남긴다(11-13 kr 실측 56행 → 19행) — 순서가 곧 우선순위다.
    def _head_rank(mt: str) -> int:
        return next((i for i, suf in enumerate(_METRIC_HEAD_SUFFIXES) if mt.endswith(suf)), len(_METRIC_HEAD_SUFFIXES))
    order = sorted(by, key=lambda mt: (_head_rank(mt), min(len(by[mt]), _MULTI_TARGET_MIN), mt))
    for mt in order:
        grp = by[mt]
        if len(grp) > METRIC_ROWS_PER_TYPE:
            grp = sorted(grp, key=_mag, reverse=True)[:METRIC_ROWS_PER_TYPE]
        for r in grp:
            if _FROZEN_STRATEGY_METRIC_RE.search(str(r.get("metric_type") or "")):
                # 설명은 _strategy_total 행에만(32KB 예산 — 세 행에 같은 문장을 반복하지 않는다)
                r = {**r, "status": "frozen_by_design",
                     **({"note": FROZEN_STRATEGY_METRIC_NOTE} if str(r.get("metric_type")).endswith("_total") else {})}
            out.append(r)
    return out


# [2026-11-13 카나리 #11] 전략 재고 지표 — 2026-11-12 결정(AZ 실행 = 위치 지도 생성, 전략 생성 제거)으로 rl_pipeline.strategies
#   쓰기가 멈춰 값이 고정이다(수집기는 시간마다 다시 센다 → timestamp 만 갱신). 정지가 아니라 설계임을 행에 적는다.
_FROZEN_STRATEGY_METRIC_RE = re.compile(r"_strategy_(total|production_count|degraded_count)$")
FROZEN_STRATEGY_METRIC_NOTE = ("Legacy strategy inventory: strategy generation was retired on 2026-11-12 (the learning "
                               "engine now builds position-direction maps), so this count no longer changes; the "
                               "timestamp is the hourly recount, not new activity.")


# [2026-10-18 카나리 후속] market_metrics.metric_type 접두사 = 시장(쓰는 쪽: market_breadth_analyzer·구조 루프·
#   글로벌 레짐 — 실측 coin_/kr_/us_/macro_/<category>_). 매크로 카테고리 id 는 그대로 '<id>_'.
_METRIC_PREFIX = {"coin_market": "coin_", "kr_market": "kr_", "us_market": "us_"}
# fundamentals.dominance 는 이름과 달리 CoinGecko **시총 순위**다(`coin_market_collector.py:70`
#   `"dominance": fd.get("market_cap_rank")`, 실측 1~1913). 비중으로 읽히지 않게 응답에서는 market_cap_rank 로 낸다.
#   tvl·active_addresses·dominance 는 crypto 전용 컬럼이라 값이 없으면(주식 시장) 키째 뺀다.
FUNDAMENTALS_BASIS = (
    "market_cap_rank = CoinGecko market-cap rank (1 = largest; crypto only), not a market-share percentage. "
    "per/pbr/roe as collected from the source; crypto-only fields are omitted when empty."
)
_CRYPTO_ONLY_FIELDS = ("tvl", "active_addresses")

# [2026-10-18 카나리 후속] 내부 입력 동결 — 10-20 판정 코호트 보호(CLAUDE.md 🧊).
#   external/summary·external/causality 는 시장 에이전트(Track A 결정 프롬프트)·글로벌 레짐/카테고리 에이전트가
#   읽는다. 이 파일의 수리(일정 미래 우선·시장 범위·인과 시장 키)가 내부에도 닿으면 그 프롬프트 입력이 바뀌고,
#   토론 합의 캡(±0.05)을 거쳐 매수 임계에 닿을 수 있다. 동결 중엔 **내부 = 종전 그대로, 외부 = 수리본**
#   (수리본은 `_external` 치환 — 첫접촉 미들웨어가 외부 주체에게만 적용). 10-20 판정 뒤 사용자 승인으로 0.
INTERNAL_INPUT_FREEZE = os.getenv("MCP_INTERNAL_INPUT_FREEZE", "1").strip() != "0"
# symbol_master.name_ko 의 수집기 자리표시 — kr_market 2,836행 중 1,112행(10-16 실측). 이름이 아니므로 비운다.
_NAME_PLACEHOLDERS = ("종목",)


def _clean_master_names(rows: List[Dict[str, Any]]) -> None:
    for r in rows:
        if str(r.get("name_ko") or "").strip() in _NAME_PLACEHOLDERS:
            r["name_ko"] = None


def _clean_fundamentals(rows: List[Dict[str, Any]]) -> None:
    for r in rows:
        if "dominance" in r:
            rank = r.pop("dominance")
            if rank is not None:
                r["market_cap_rank"] = int(rank) if isinstance(rank, (int, float)) and not isinstance(rank, bool) else rank
        for k in _CRYPTO_ONLY_FIELDS:
            if k in r and r[k] is None:
                r.pop(k)
# [2026-10-29 crosswalk A6 — 완화, 근본 = WS1 기준 데이터 레이어] 크립토 펀더멘털(시총·순위)은 CoinGecko 매핑이
#   가격 대조로 확정된 종목만 노출한다. 10-29 진단: 현행 매핑 80/463 이 다른 코인(BTC→batcat 등)이라 시총·순위가 남의 값이었다.
#   확정 근거 = scripts/diagnostics/coin_id_map_build.py 의 coin_id_verification.json(빗썸 상장 목록 id ∧ 가격 ±10%).
#   파일이 없거나 3일보다 오래됐거나 종목이 confirmed 가 아니면 값은 null + quality_flags. 외부 응답 전용(내부 입력 동결).
CRYPTO_VERIFICATION_MAX_AGE_SEC = 3 * 86400
_VERIFY_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}


def _crypto_verification() -> Optional[Dict[str, Any]]:
    import time as _t
    if _t.time() - _VERIFY_CACHE["at"] < 600:
        return _VERIFY_CACHE["data"]
    data = None
    try:
        from market.coin_market.market_analyzer import COIN_ID_VERIFICATION_JSON
        if os.path.exists(COIN_ID_VERIFICATION_JSON):
            with open(COIN_ID_VERIFICATION_JSON, encoding="utf-8") as fh:
                data = json.load(fh)
    except Exception:
        logger.error("crypto mapping verification unreadable", exc_info=True)
        data = None
    _VERIFY_CACHE.update(at=_t.time(), data=data)
    return data


_REFDATA_MARKET = {"coin_market": "crypto", "kr_market": "kr", "us_market": "us"}


def _external_sectors(mkt: Optional[str], master_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """외부 응답용 섹터 분포 — 정해진 섹터만 세고, 비어 있는 종목은 'sectors_unclassified' 건수로(RX-06: 'UNKNOWN' 문자열 0).
    kr_market 은 refdata.instrument_attributes(sector · KRX 업종)를 우선 쓴다 — symbol_master 의 kr 섹터는 전부 비어 있다."""
    syms = [str(r.get("symbol") or "") for r in master_rows if r.get("symbol")]
    ref: Dict[str, str] = {}
    basis = "symbol_master.sector (collector source per market)"
    if mkt == "kr_market" and syms:
        try:
            from felpra_trading_mcp.shared.db.compat import open_schema_connection
            conn = open_schema_connection("refdata", readonly=True)
            try:
                for row in conn.execute(
                        "SELECT split_part(instrument_id, ':', 2) AS code, value_text FROM refdata.instrument_attributes "
                        "WHERE attribute = 'sector' AND instrument_id = ANY(?)", ([f"kr:{s}" for s in syms],)).fetchall():
                    ref[str(row["code"])] = row["value_text"]
            finally:
                conn.close()
            basis = "KRX industry classification via refdata.instrument_attributes (symbol_master kr sector is empty)"
        except Exception:
            logger.error("external summary: refdata sector lookup failed (%s)", mkt, exc_info=True)
    counts: Dict[str, int] = {}
    unclassified = 0
    for r in master_rows:
        sec = ref.get(str(r.get("symbol"))) or (r.get("sector") or "").strip()
        if not sec or sec.upper() == "UNKNOWN":
            unclassified += 1
            continue
        counts[sec] = counts.get(sec, 0) + 1
    return {"sectors": dict(sorted(counts.items(), key=lambda x: x[1], reverse=True)[:20]),
            "sectors_unclassified": unclassified,
            "sectors_basis": basis + "; symbols without a sector are counted in sectors_unclassified (no source), not labeled"}


def _gate_crypto_fundamentals(rows: List[Dict[str, Any]], mkt: Optional[str]) -> int:
    """coin_market 행의 market_cap·market_cap_rank 를 확정 매핑만 남긴다. 가린 행 수를 반환(완화 건수)."""
    if mkt != "coin_market" or not rows:
        return 0
    from datetime import datetime as _dt, timezone as _tz
    v = _crypto_verification()
    status_by_sym: Dict[str, str] = {}
    flag_all = None
    if not v:
        flag_all = "mapping_unverified"
    else:
        try:
            age = (_dt.now(_tz.utc) - _dt.fromisoformat(str(v.get("generated_at")))).total_seconds()
        except (TypeError, ValueError):
            age = None
        if age is None or age > CRYPTO_VERIFICATION_MAX_AGE_SEC:
            flag_all = "mapping_verification_stale"
        status_by_sym = {str(k).upper(): (r or {}).get("status") for k, r in (v.get("rows") or {}).items()}
    n = 0
    for r in rows:
        st = status_by_sym.get(str(r.get("symbol") or "").upper())
        flag = flag_all or (None if st == "confirmed" else f"mapping_{st or 'unverified'}")
        if flag is None:
            continue
        hid = False
        for k in ("market_cap", "market_cap_rank", "dominance"):
            if r.get(k) is not None:
                r[k] = None
                hid = True
        r["quality_flags"] = sorted(set((r.get("quality_flags") or []) + [flag]))
        n += hid
    if n:
        from felpra_trading_mcp.mitigation_log import note
        note("RC1", "crypto_fundamentals_unverified_withheld", n)
    return n


# [2026-10-13] impact_level 근거 — 실측 시장 영향도가 아니라 매크로 주제 키워드 일치 등급이다
#   (실측: GLOBAL 뉴스 약 90% 가 high, high/medium/low 간 시그널 반응 크기 차이 없음).
#   응답에 함께 실어 소비자(AI·사람)가 '고영향' 으로 인용하지 않게 한다.
IMPACT_LEVEL_BASIS = "keyword_topic_rule_not_measured_impact"


# [2026-10-13] 시장 전용 뉴스 몫. 전역 매크로 피드(하루 수백 건)가 범위 내 최신 목록을 채워, 크립토 요약의
#   최신 30건에 크립토 출처 기사가 거의 없었다(크립토 RSS 하루 약 25건). 시장 전용 = 3시장 공통이 아닌 행.
_MARKET_SPECIFIC_LOOKBACK_H = 72


def fetch_market_news(
    conn: object, scope: str, cols: str, limit: int, quota: int, order: str = "interleave",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """시장 범위 뉴스 — 시장 전용(최근 72h, quota 까지)과 범위 내 최신을 **번갈아** 섞는다.

    번갈아 섞는 이유: 소비자(LLM 시장 에이전트 '[최근 관련 뉴스]', _llm_summary)는 앞의 5건만 쓴다 —
    시간순 병합이면 전용 기사가 뒤로 밀려 다시 안 보이고, 전용 우선이면 연준 같은 전역 매크로가 빠진다.
    cols 에는 id·target_markets 가 있어야 한다. 반환 = (행, 구성 메타).
    """
    specific = _fetch_all(
        conn,
        f"SELECT {cols} FROM news_events "
        "WHERE ? = ANY(target_markets) AND cardinality(target_markets) < 3 "
        "  AND COALESCE(published_at, created_at) > NOW() - make_interval(hours => ?) "
        "ORDER BY COALESCE(published_at, created_at) DESC LIMIT ?",
        (scope, _MARKET_SPECIFIC_LOOKBACK_H, quota),
    )
    recent = _fetch_all(
        conn,
        f"SELECT {cols} FROM news_events WHERE ? = ANY(target_markets) "
        "ORDER BY COALESCE(published_at, created_at) DESC LIMIT ?",
        (scope, limit),
    )
    taken = {r["id"] for r in specific}
    rest = [r for r in recent if r["id"] not in taken]
    if order == "specific_first":
        # [2026-10-20 카나리 K11 · N-07] 외부 응답용 — 시장 전용 기사 먼저, 3시장 공통 기사는 `scope` 표기로 뒤.
        #   번갈아 섞으면 짝수 자리가 3시장 공통 슬롯이라 세 시장 상위 목록이 구조적으로 겹쳤다
        #   (10-13~10-20 07:45 재현 top-20 coin-us Jaccard 0.21~0.38). 내부(시장 에이전트)는 종전 교차 배치 그대로.
        # 값이 null 인 키는 뺀다(외부 payload 예산 40KB — null 과 '없음' 은 같은 뜻, 손실 없음)
        merged = [{k: v for k, v in r.items() if v is not None} for r in (list(specific) + list(rest))[:limit]]
        for r in merged:
            r["scope"] = ("all_markets" if len(r.get("target_markets") or ()) >= len(_NEWS_MARKETS)
                          else "market_specific")
        n_specific = sum(1 for r in merged if r["scope"] == "market_specific")
        return merged, {
            "order": "market-specific first (last 72h, up to quota), then items shared by all markets (scope label)",
            "market_specific_quota": quota,
            "market_specific": n_specific,
            "multi_market": len(merged) - n_specific,
        }
    merged: List[Dict[str, Any]] = []
    si = ri = 0
    while len(merged) < limit and (si < len(specific) or ri < len(rest)):
        if si < len(specific):
            merged.append(specific[si])
            si += 1
        if len(merged) < limit and ri < len(rest):
            merged.append(rest[ri])
            ri += 1
    n_specific = sum(1 for r in merged if len(r.get("target_markets") or ()) < len(_NEWS_MARKETS))
    return merged, {
        "order": "interleaved: market-specific (last 72h, up to quota) / most recent in scope",
        "market_specific_quota": quota,
        "market_specific": n_specific,
        "multi_market": len(merged) - n_specific,
    }


# [2026-10-14 H7#2-b, Mac rev.3] 예정 이벤트 — 종전 `status='upcoming' OR scheduled_at >= now ORDER BY scheduled_at ASC`
#   는 날짜가 지났는데 상태가 'upcoming' 으로 남은 행(10-14 실측 475: dart 441 · yfinance 34)이 오름차순 맨 앞을
#   독점해 "예정 이벤트" 20건이 지난 DART 공시로 채워졌고(Mac 실측 19/20), 시장 필터도 없어 미장 요약에도 나왔다.
#   ⇒ 창 = scheduled_at ≥ 지금 − 1일(방금 발표된 이벤트는 남긴다) · 시장 범위 = external_context/core/news_scope.py
#   ::event_target_markets(읽기 시점 — 테이블에 시장 컬럼 없음). 'upcoming' 이 전진하지 않는 writer 결함은 별도.
SCHEDULED_EVENTS_WINDOW = "scheduled_at >= now() - 1 day"
# [2026-10-18 카나리 후속 CF11] 1일 창의 과거 몫이 오름차순 앞자리를 먼저 차지해 kr·us "예정 이벤트" 20건 중
#   4·12건이 이미 지난 일정이었다(10-16 실측). 미래 일정을 앞에, 지난 24h 는 뒤(요약에선 별도 키)로 둔다.
#   yfinance 일정 id 에 날짜가 들어가(`external_context/.../event_fetchers.py`) 예정일이 바뀌면 같은 이벤트가
#   두 행이 된다(창 안 (symbol, type) 중복 149쌍) → yfinance 행만 (symbol, event_type) 최신 수집 1건으로 접는다.
#   경제 캘린더는 같은 제목이 매주 반복되는 정상 일정이 있어 접지 않는다. writer 수리(id·status)는 Core 몫.
SCHEDULED_EVENTS_ORDER = "future first (ascending), then the past 24h"
_DEDUPE_EVENT_SOURCES = ("yfinance",)


def _event_ts(v: Any) -> float | None:
    if v is None:
        return None
    if hasattr(v, "timestamp"):
        return v.timestamp()
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _scheduled_rows(
    conn: object, scope: Any, cols: str, extra_where: str = "", params: tuple = (), dedupe: bool = True,
) -> List[Dict[str, Any]]:
    """1일 창 · scope(시장 어휘) 범위 · yfinance 중복 접기까지 한 행 목록(일정 오름차순).

    dedupe=False = 종전 목록(내부 입력 동결용, INTERNAL_INPUT_FREEZE).
    """
    from felpra_trading_mcp.external_context.core.news_scope import event_target_markets
    # [2026-11-19 카나리 11-18 D1 · KD2] 수리본(dedupe=True)은 같은 회차의 옛 행(superseded)을 뺀다 — 내부 동결판은 종전 그대로
    _sup = "AND COALESCE(status, '') <> 'superseded' " if dedupe else ""
    rows = _fetch_all(
        conn,
        f"SELECT {cols} FROM scheduled_events "
        f"WHERE scheduled_at >= NOW() - INTERVAL '1 day' {_sup}{extra_where} "
        "ORDER BY scheduled_at ASC LIMIT 1000",
        params,
    )
    if scope:
        rows = [r for r in rows if scope in event_target_markets(r.get("source"), r.get("symbol"))]
    if not dedupe:
        return rows

    def _key(r: Dict[str, Any]) -> tuple | None:
        if r.get("source") in _DEDUPE_EVENT_SOURCES and r.get("event_type"):
            return (r.get("source"), str(r.get("symbol") or "").upper(), r.get("event_type"))
        return None

    latest: Dict[tuple, Dict[str, Any]] = {}
    for r in rows:
        k = _key(r)
        if k is None:
            continue
        prev = latest.get(k)
        if prev is None or (_event_ts(r.get("created_at")) or 0) > (_event_ts(prev.get("created_at")) or 0):
            latest[k] = r
    return [r for r in rows if _key(r) is None or latest[_key(r)] is r]


def split_scheduled_events(rows: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """(미래, 지난 24h). scheduled_at 이 없거나 해석 불가인 행은 미래 쪽에 둔다(종전 순서 보존)."""
    now = datetime.now(timezone.utc).timestamp()
    future: List[Dict[str, Any]] = []
    past: List[Dict[str, Any]] = []
    for r in rows:
        ts = _event_ts(r.get("scheduled_at"))
        (past if ts is not None and ts < now else future).append(r)
    return future, past


# [2026-10-28 카나리 J-02 · KD3] 일정 유형 분리 (사용자 승인 10-28).
#   종전 = 미래 오름차순 '앞 20건' 하나 — 실적 시즌에 us 는 FOMC 가 26번째(GDP·PCE·ECB 89~96번째)로 밀려 빠졌다
#   (10-28 실측, 진단 §2). 매크로(기업 출처가 아닌 일정)는 7일 안 전량(상한 30), 기업(실적·공시)은 별도 쿼터.
CORPORATE_EVENT_SOURCES = ("yfinance", "dart")
MACRO_EVENT_WINDOW_DAYS = 7
MACRO_EVENT_CAP = 30
SCHEDULED_EVENTS_BY_TYPE_ORDER = (
    "macro events (non-corporate sources) within the next 7 days first, in time order; then corporate events "
    "(earnings, filings) in time order. Each type has its own quota — see the matching *_by_type field."
)


def split_events_by_type(
    future: List[Dict[str, Any]], *, corporate_cap: int = 20, macro_cap: int = MACRO_EVENT_CAP,
    macro_days: int = MACRO_EVENT_WINDOW_DAYS, now: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """미래 일정 → (매크로 먼저 + 기업, 유형별 total/returned/truncated). 입력 순서(오름차순)를 유지한다."""
    t0 = now if now is not None else datetime.now(timezone.utc).timestamp()
    horizon = t0 + macro_days * 86400
    macro_all = [r for r in future if r.get("source") not in CORPORATE_EVENT_SOURCES
                 and (_event_ts(r.get("scheduled_at")) or 0) <= horizon]
    corp_all = [r for r in future if r.get("source") in CORPORATE_EVENT_SOURCES]
    macro, corp = macro_all[:macro_cap], corp_all[:corporate_cap]
    by_type = {
        "macro": {"total": len(macro_all), "returned": len(macro), "truncated": len(macro) < len(macro_all),
                  "window_days": macro_days},
        "corporate": {"total": len(corp_all), "returned": len(corp), "truncated": len(corp) < len(corp_all)},
    }
    return macro + corp, by_type


def fetch_scheduled_events(
    conn: object, scope: Any, cols: str, limit: int, extra_where: str = "", params: tuple = (),
) -> List[Dict[str, Any]]:
    """예정 이벤트 — 지난 'upcoming' 잔재를 빼고(1일 창) scope(시장 어휘) 범위만, 미래 우선 limit 건.

    scope 가 None(매크로 카테고리 등)이면 시장 필터 없이 창만 적용한다.
    순서 = 미래(오름차순) → 지난 24h(오름차순). 과거를 아예 빼려면 split_scheduled_events 를 쓴다.
    """
    future, past = split_scheduled_events(_scheduled_rows(conn, scope, cols, extra_where, params))
    return (future + past)[:limit]


def _norm_market_id(market_id: str) -> str:
    """입력 market_id 를 fundamentals/symbol_master 의 정규형으로. 매크로 카테고리
    (bonds/forex/...)는 그대로 통과(테이블 값과 동일)."""
    return _MKT_ID_NORM.get((market_id or "").lower(), (market_id or "").lower())


def _col_exists(conn: object, table: str, column: str) -> bool:
    """테이블에 컬럼이 있는지. PG(통합)엔 market_id 있음, SQLite 폴백엔 없을 수 있어
    필터 주입 전 가드. compat shim 이 PRAGMA 를 번역하므로 PRAGMA 우선, 실패 시 False."""
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        for r in rows:
            d = dict(r) if not isinstance(r, dict) else r
            if (d.get("name") or "").lower() == column.lower():
                return True
        return False
    except Exception:
        return False


def _latest_updated_at(conn: object) -> str | None:
    if not _table_exists(conn, "pipeline_runs"):
        return None
    row = conn.execute(
        "SELECT fetched_at FROM pipeline_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if not row:
        return None
    value = row[0]
    # PG는 datetime 객체, SQLite는 TEXT — ExplanationPayloadV1(str) 계약을 맞춤
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value) if value is not None else None


def _load_external_summary(market_id: str) -> Dict[str, Any]:
    db_path = get_external_db_path(market_id)
    if not db_path:  # [2026-07-03] PG 논리 키 — 파일 존재 검사 제거
        return mcp_error(
            MCPErrorCode.DB_NOT_FOUND,
            f"external_context DB not found for market: {market_id}",
            action=MCPErrorAction.CHECK,
            action_value=f"market://{market_id}/status",
            market_id=market_id,
            db_path=str(db_path) if db_path else None,
        )

    try:
        # Read-only URI: external_context writer와 lock contention 없이 동시 read
        with connect_readonly(db_path, timeout=20) as conn:
            _mkt = _norm_market_id(market_id)
            # market_id 컬럼이 있으면(PG 통합) 필터 주입, 없으면(SQLite 폴백) 무필터
            _sm_flt = _col_exists(conn, "symbol_master", "market_id")
            symbol_master = _fetch_all(
                conn,
                (
                    """
                    SELECT symbol, name_ko, name_en, sector, industry, is_active, updated_at
                    FROM symbol_master
                    WHERE is_active = 1 AND market_id = ?
                    ORDER BY symbol ASC
                    LIMIT 100
                    """ if _sm_flt else
                    """
                    SELECT symbol, name_ko, name_en, sector, industry, is_active, updated_at
                    FROM symbol_master
                    WHERE is_active = 1
                    ORDER BY symbol ASC
                    LIMIT 100
                    """
                ),
                (_mkt,) if _sm_flt else (),
            ) if _table_exists(conn, "symbol_master") else []

            _f_flt = _col_exists(conn, "fundamentals", "market_id")
            fundamentals = _fetch_all(
                conn,
                (
                    """
                    SELECT symbol, market_cap, per, pbr, roe, tvl, active_addresses, dominance,
                           sector, industry, updated_at
                    FROM fundamentals
                    WHERE market_id = ?
                    ORDER BY COALESCE(market_cap, 0) DESC, symbol ASC
                    LIMIT 50
                    """ if _f_flt else
                    """
                    SELECT symbol, market_cap, per, pbr, roe, tvl, active_addresses, dominance,
                           sector, industry, updated_at
                    FROM fundamentals
                    ORDER BY COALESCE(market_cap, 0) DESC, symbol ASC
                    LIMIT 50
                    """
                ),
                (_mkt,) if _f_flt else (),
            ) if _table_exists(conn, "fundamentals") else []

            # news_events → news_churn DB 분리 대응
            news_events = []
            _ext_news = None  # [2026-10-20 K11] 외부용 뉴스(시장 전용 우선) — 범위 없으면 None
            try:
                from external_context.core.db_utils import resolve_db_path
                _news_db = resolve_db_path(market_id, "news_events")
            except ImportError:
                _news_db = db_path
            # [2026-10-13] 시장 범위 필터 — news_events 는 시장 컬럼 없는 단일 전역 테이블이라 종전엔
            #   3시장 요약이 같은 전역 최신 30건이었다(미장 요약 1위 = 국내 '5만원권 환수율' 기사).
            #   target_markets = external_context/core/news_scope.py 산출(분배 단계가 기록).
            #   매크로 카테고리 id(bonds/forex…)는 시장이 아니므로 종전대로 무필터.
            _news_scope = _mkt if _mkt in _NEWS_MARKETS else None
            news_composition: Dict[str, Any] = {}
            _news_cols = (
                "id, symbol, title, sentiment_score, sentiment_label, sentiment_confidence, "
                "sentiment_model, risk_flags, impact_level, status, source, published_at, "
                "sector, event_type, lifecycle_stage, target_markets"
            )
            if _news_db:  # [2026-07-03] PG 논리 키 — 파일 존재 검사 제거
                _news_conn = connect_readonly(_news_db, timeout=20) if _news_db != db_path else conn
                try:
                    if not _table_exists(_news_conn, "news_events"):
                        news_events = []
                    elif _news_scope:
                        news_events, news_composition = fetch_market_news(
                            _news_conn, _news_scope, _news_cols, limit=30, quota=10,
                        )
                        try:
                            _ext_news = fetch_market_news(
                                _news_conn, _news_scope, _news_cols, limit=30, quota=30, order="specific_first",
                            )
                        except Exception:  # 외부 재배열 실패 — 외부도 종전 배치로(경고만, 응답은 유지)
                            logger.warning("external summary: specific-first news failed (%s)", _news_scope,
                                           exc_info=True)
                            _ext_news = None
                    else:
                        news_events = _fetch_all(
                            _news_conn,
                            f"SELECT {_news_cols} FROM news_events "
                            "ORDER BY COALESCE(published_at, created_at) DESC LIMIT 30",
                        )
                finally:
                    if _news_db != db_path:
                        _news_conn.close()

            _sched_cols = ("id, symbol, event_type, title, status, confidence, expected_impact, "
                           "scheduled_at, source, created_at")
            scheduled_events: List[Dict[str, Any]] = []
            scheduled_events_by_type: Dict[str, Any] = {}
            recent_past_events: List[Dict[str, Any]] = []
            legacy_scheduled: List[Dict[str, Any]] = []
            if _table_exists(conn, "scheduled_events"):
                _raw = _scheduled_rows(conn, _news_scope, _sched_cols, dedupe=False)
                legacy_scheduled = _raw[:20]  # 종전 목록(오름차순, 지난 24h 포함, 중복 그대로)
                _future, _past = split_scheduled_events(_scheduled_rows(conn, _news_scope, _sched_cols))
                scheduled_events, scheduled_events_by_type = split_events_by_type(_future)   # [10-28 KD3]
                recent_past_events = _past[-10:]

            # [2026-10-18 카나리 후속] 종전 = 시장 무관 최신 50행이라 3시장 응답이 바이트 단위로 같았다
            #   (kr·us 요약에 coin_structure_* 가 실림). metric_type 접두사가 곧 시장이다(coin_/kr_/us_,
            #   매크로 카테고리는 '<category>_'). 지표별 최신 1행, 인터벌 세부(_1d/_1w/_1M)는 뺀다.
            market_metrics: List[Dict[str, Any]] = []
            legacy_metrics: List[Dict[str, Any]] = []
            if _table_exists(conn, "market_metrics"):
                # [2026-11-13 카나리 #12, 3회째] 종전 DISTINCT ON (metric_type) 은 지표당 1행만 남겨 같은 시각의
                #   KOSPI·KOSDAQ 두 행 중 하나가 임의로 빠졌다(kr_investor_net_foreign = KOSDAQ 만). 지표 × 대상(symbol)
                #   마다 최신 1행, 종목 단위 지표(_sym_ 등 대상 다수)는 |값| 상위 METRIC_ROWS_PER_TYPE 행까지.
                _mm_rows = _fetch_all(
                    conn,
                    """
                    SELECT DISTINCT ON (metric_type, symbol) symbol, metric_type, value, timestamp
                    FROM market_metrics
                    WHERE timestamp > NOW() - INTERVAL '26 hours'
                      AND metric_type LIKE ?
                      AND metric_type !~ '_(1d|1w|1M)$'
                    ORDER BY metric_type, symbol, timestamp DESC
                    LIMIT 400
                    """,
                    (_METRIC_PREFIX.get(_mkt, f"{_mkt}_") + "%",),
                )
                market_metrics = _cap_metric_rows(_mm_rows)
                if INTERNAL_INPUT_FREEZE:
                    legacy_metrics = _fetch_all(
                        conn,
                        "SELECT symbol, metric_type, value, timestamp FROM market_metrics "
                        "ORDER BY timestamp DESC LIMIT 50",
                    )

            # news_reaction_history → news_churn DB 분리 대응
            news_reaction_history: List[Dict[str, Any]] = []
            legacy_reactions: List[Dict[str, Any]] = []
            _nrh_cols = ("news_id, market_id, window_minutes, reaction_score, confidence, "
                         "lag_minutes, sample_size, direction, news_published_at, computed_at")
            try:
                from external_context.core.db_utils import resolve_db_path
                _nrh_db = resolve_db_path(market_id, "news_reaction_history")
            except ImportError:
                _nrh_db = db_path
            if _nrh_db:  # [2026-07-03] PG 논리 키 — 파일 존재 검사 제거
                _nrh_conn = connect_readonly(_nrh_db, timeout=20) if _nrh_db != db_path else conn
                try:
                    if _table_exists(_nrh_conn, "news_reaction_history"):
                        # [2026-10-18 카나리 후속] 시장 범위 — 종전엔 3시장 응답이 같은 30행이었다
                        if _news_scope:
                            news_reaction_history = _fetch_all(
                                _nrh_conn,
                                f"SELECT {_nrh_cols} FROM news_reaction_history WHERE market_id = ? "
                                "ORDER BY computed_at DESC LIMIT 30",
                                (_news_scope,),
                            )
                        if INTERNAL_INPUT_FREEZE or not _news_scope:
                            legacy_reactions = _fetch_all(
                                _nrh_conn,
                                f"SELECT {_nrh_cols} FROM news_reaction_history ORDER BY computed_at DESC LIMIT 30",
                            )
                            if not _news_scope:
                                news_reaction_history = legacy_reactions
                finally:
                    if _nrh_db != db_path:
                        _nrh_conn.close()

            latest_updated = _latest_updated_at(conn)
            # 수리본(외부용) — 이름 자리표시 비움 · 시총 순위 개명. 종전본은 원 행 그대로(내부용).
            master_fixed = copy.deepcopy(symbol_master)
            funds_fixed = copy.deepcopy(fundamentals)
            _clean_master_names(master_fixed)
            _clean_fundamentals(funds_fixed)
            _gate_crypto_fundamentals(funds_fixed, _mkt)

            sector_counts: Dict[str, int] = {}
            for row in symbol_master:
                sector = (row.get("sector") or "UNKNOWN").strip() or "UNKNOWN"
                sector_counts[sector] = sector_counts.get(sector, 0) + 1

            fixed = {
                "scheduled_events": scheduled_events,
                # [2026-10-18 카나리 후속] 지난 24h 일정은 '예정' 목록에서 분리(미래 우선)
                "recent_past_events": recent_past_events,
                "scheduled_events_order": SCHEDULED_EVENTS_BY_TYPE_ORDER,
                "scheduled_events_by_type": scheduled_events_by_type,
                "market_metrics": market_metrics,
                "market_metrics_basis": ("latest value per metric and target (symbol) for this market's metric prefix "
                                         f"(last 26h); metrics with many targets keep the {METRIC_ROWS_PER_TYPE} "
                                         "largest |value| rows"),
                "news_reaction_history": news_reaction_history,
                "fundamentals_basis": FUNDAMENTALS_BASIS,
                "per_symbol_detail": f"market://{market_id}/external/symbol/{{symbol}}",
            }
            base_sched = legacy_scheduled if INTERNAL_INPUT_FREEZE else scheduled_events
            summary = {
                "market_id": market_id,
                "updated_at": latest_updated,
                "counts": {
                    "symbol_master": len(symbol_master),
                    "fundamentals": len(fundamentals),
                    "news_events": len(news_events),
                    "scheduled_events": len(base_sched),
                    "market_metrics": len(legacy_metrics if INTERNAL_INPUT_FREEZE else market_metrics),
                    "news_reaction_history": len(legacy_reactions if INTERNAL_INPUT_FREEZE else news_reaction_history),
                },
                "sectors": dict(sorted(sector_counts.items(), key=lambda x: x[1], reverse=True)[:20]),
                "symbol_master": symbol_master if INTERNAL_INPUT_FREEZE else master_fixed,
                "fundamentals": fundamentals if INTERNAL_INPUT_FREEZE else funds_fixed,
                "news_events": news_events,
                # [2026-10-13] 뉴스 목록의 범위와 impact_level 의 의미를 명시 (additive)
                "news_scope": _news_scope or "unfiltered",
                "news_composition": news_composition,
                # [2026-10-14 H7#2-b] 예정 이벤트도 같은 시장 범위 + 1일 창
                "scheduled_events_filter": {
                    "window": SCHEDULED_EVENTS_WINDOW,
                    "scope": _news_scope or "unfiltered",
                },
                "impact_level_basis": IMPACT_LEVEL_BASIS,
                "scheduled_events": base_sched,
                "market_metrics": legacy_metrics if INTERNAL_INPUT_FREEZE else market_metrics,
                "news_reaction_history": legacy_reactions if INTERNAL_INPUT_FREEZE else news_reaction_history,
            }
            if not INTERNAL_INPUT_FREEZE:
                summary.update(fixed)
            # _llm_summary 는 내부 소비자(시장·글로벌 에이전트 프롬프트) 입력 — 위 base 값으로 만든다.
            summary["_llm_summary"] = _to_llm_summary(summary)
            # [2026-10-18 카나리 후속 CF11] 외부 응답에서만 종목 마스터·펀더멘털 덤프를 뺀다(페이로드 약 40%).
            #   내부(market_agent:866 · global_category_agent:546)는 이 배열을 읽으므로 그대로 둔다 —
            #   첫접촉 미들웨어(`mcps/compliance_middleware.py`)가 캐시 뒤·요청마다 외부 주체에게만 적용한다.
            ext: Dict[str, Any] = {"symbol_master": None, "fundamentals": None}
            # [2026-10-20 카나리 K11] 외부 응답 뉴스 = 시장 전용 우선 + 공통 표기(내부·_llm_summary 는 교차 배치 그대로)
            if _news_db and _news_scope and _ext_news is not None:
                ext["news_events"], ext["news_composition"] = _ext_news
            if INTERNAL_INPUT_FREEZE:
                ext.update(fixed)
                ext["counts"] = {
                    **summary["counts"],
                    "scheduled_events": len(scheduled_events),
                    "market_metrics": len(market_metrics),
                    "news_reaction_history": len(news_reaction_history),
                }
            # [2026-10-30 crosswalk 단계 F · RX-06] 외부 섹터 분포 — 'UNKNOWN' 문자열 대신 미분류 건수 + 사유. 국장은 symbol_master
            #   섹터가 전부 비어 있어(수집기 결함, 진단 §4-1) refdata 의 KRX 업종으로 채운다. 내부(_llm_summary·base)는 종전 그대로.
            ext.update(_external_sectors(_mkt, symbol_master))
            summary["_external"] = ext
            explanation = build_resource_explanation(
                market=market_id,
                entity_type="market",
                explanation_type="mcp_external_summary",
                as_of_time=latest_updated or datetime.now(timezone.utc).isoformat(),
                headline=f"{market_id} external context snapshot",
                why_text=summary["_llm_summary"],
                bullet_points=[
                    f"news_events={len(news_events)}",
                    f"scheduled_events={len(scheduled_events)}",
                    f"market_metrics={len(market_metrics)}",
                ],
                market_context_refs={
                    "counts": summary["counts"],
                    "updated_at": latest_updated,
                },
                note="derived from external_context MCP resource",
            )
            return with_explanation_contract(
                summary,
                resource_type="external_summary",
                explanation=explanation,
            )
    except Exception as e:
        logger.error("Failed to load external summary for %s: %s", market_id, e)
        return mcp_error(
            MCPErrorCode.DB_NOT_FOUND,
            str(e),
            action=MCPErrorAction.RETRY,
            action_value="30",
            market_id=market_id,
        )


# [2026-10-18 카나리 후속 F3 · 엔티티 제안 §8 #1] 종목 뉴스의 정식 조회 = 엔티티 tool 과 같은 함수
#   (`mcps.entity.sources.symbol_news`: 종목 태그 ∧ 시장 범위 ∧ 최근 N일). 종전엔 시장 요약(최신 뉴스 LIMIT 30 ·
#   master LIMIT 100 · fundamentals LIMIT 50)을 먼저 만들고 그 안에서 종목을 걸러, 005930 처럼 태깅 뉴스가 있는
#   종목도 뉴스 0건 · 마스터 [] 로 나왔다(같은 시각 get_symbol_context 는 KRX 수급 기사 5건).
SYMBOL_NEWS_DAYS = 7
SYMBOL_NEWS_LIMIT = 10
_ENTITY_MARKET = {"coin_market": "crypto", "kr_market": "kr_stock", "us_market": "us_stock"}
SYMBOL_NEWS_BASIS = (
    "news tagged with this symbol by the collection pipeline, within this market's news scope, last "
    f"{SYMBOL_NEWS_DAYS} days — the same rule get_symbol_context uses"
)


def _symbol_news_rows(conn: object, mkt: str, sym: str) -> Tuple[List[Dict[str, Any]], int, str]:
    """(rows, total, basis). 시장이 3시장이 아니면(매크로 카테고리) 태그 일치만 — 종전과 같은 무범위."""
    entity_market = _ENTITY_MARKET.get(mkt)
    if entity_market:
        from felpra_trading_mcp.entity.sources import symbol_news
        got = symbol_news(entity_market, sym, SYMBOL_NEWS_DAYS, SYMBOL_NEWS_LIMIT)
        rows = [dict(r) for r in got.get("rows") or []]
        ids = [r.get("id") for r in rows if r.get("id")]
        if ids:
            # 정식 함수는 판정 열만 준다 — 이 resource 계약의 감성·위험 열은 같은 id 로 덧붙인다(규칙은 한 곳)
            extra = {e["id"]: e for e in _fetch_all(
                conn,
                "SELECT id, sentiment_score, sentiment_confidence, sentiment_model, risk_flags, status, target_markets "
                "FROM news_events WHERE id = ANY(?)",
                (ids,),
            )}
            for r in rows:
                for k, v in (extra.get(r.get("id")) or {}).items():
                    r.setdefault(k, v)
        return rows, int(got.get("total") or 0), SYMBOL_NEWS_BASIS
    rows = _fetch_all(
        conn,
        "SELECT id, symbol, title, sentiment_score, sentiment_label, impact_level, source, published_at, event_type "
        "FROM news_events WHERE UPPER(symbol) = ? "
        "AND COALESCE(published_at, created_at) > NOW() - make_interval(days => ?) "
        "ORDER BY COALESCE(published_at, created_at) DESC LIMIT ?",
        (sym, SYMBOL_NEWS_DAYS, SYMBOL_NEWS_LIMIT),
    )
    return rows, len(rows), f"news tagged with this symbol, last {SYMBOL_NEWS_DAYS} days (no market scope)"


def _load_external_symbol(market_id: str, symbol: str) -> Dict[str, Any]:
    sym = (symbol or "").strip().upper()
    if not sym:
        return mcp_error(
            MCPErrorCode.SYMBOL_NOT_FOUND,
            "symbol is required",
            action=MCPErrorAction.CHECK,
            market_id=market_id,
        )
    db_path = get_external_db_path(market_id)
    if not db_path:
        return mcp_error(
            MCPErrorCode.DB_NOT_FOUND,
            f"external_context DB not found for market: {market_id}",
            action=MCPErrorAction.CHECK,
            action_value=f"market://{market_id}/status",
            market_id=market_id,
        )
    mkt = _norm_market_id(market_id)
    news_scope = mkt if mkt in _NEWS_MARKETS else None
    try:
        with connect_readonly(db_path, timeout=20) as conn:
            symbol_master = _fetch_all(
                conn,
                "SELECT symbol, name_ko, name_en, sector, industry, is_active, updated_at FROM symbol_master "
                "WHERE market_id = ? AND UPPER(symbol) = ? ORDER BY updated_at DESC LIMIT 3",
                (mkt, sym),
            ) if _table_exists(conn, "symbol_master") else []
            fundamentals = _fetch_all(
                conn,
                "SELECT symbol, market_cap, per, pbr, roe, tvl, active_addresses, dominance, sector, industry, updated_at "
                "FROM fundamentals WHERE market_id = ? AND UPPER(symbol) = ? ORDER BY updated_at DESC LIMIT 3",
                (mkt, sym),
            ) if _table_exists(conn, "fundamentals") else []
            news_events, news_total, news_basis = (
                _symbol_news_rows(conn, mkt, sym) if _table_exists(conn, "news_events") else ([], 0, "")
            )
            scheduled_events: List[Dict[str, Any]] = []
            recent_past_events: List[Dict[str, Any]] = []
            if _table_exists(conn, "scheduled_events"):
                _future, _past = split_scheduled_events(_scheduled_rows(
                    conn, news_scope,
                    "id, symbol, event_type, title, status, confidence, expected_impact, scheduled_at, source, created_at",
                    extra_where="AND UPPER(symbol) = ?", params=(sym,),
                ))
                scheduled_events, recent_past_events = _future[:10], _past[-5:]
            updated_at = _latest_updated_at(conn)
    except Exception as e:
        logger.error("Failed to load external symbol %s/%s: %s", market_id, sym, e, exc_info=True)
        return mcp_error(
            MCPErrorCode.DB_NOT_FOUND,
            str(e),
            action=MCPErrorAction.RETRY,
            action_value="30",
            market_id=market_id,
        )
    # symbol_master·fundamentals 에 대소문자만 다른 오염 행이 있다(us 소문자 607 · crypto 'btc' 등 — Core 정리 대상).
    #   정확히 같은 표기가 있으면 그것만, 없으면 최신 1행.
    symbol_master = [r for r in symbol_master if r.get("symbol") == sym] or symbol_master[:1]
    fundamentals = [r for r in fundamentals if r.get("symbol") == sym] or fundamentals[:1]
    _clean_master_names(symbol_master)
    _clean_fundamentals(fundamentals)
    _gate_crypto_fundamentals(fundamentals, mkt)
    news_coverage = None
    if news_total == 0 and mkt in _ENTITY_MARKET:
        # 0건이 '관련 뉴스 없음' 인지 '이 시장 종목은 태깅 대상이 아님' 인지 가른다(엔티티 gaps 와 같은 구분)
        from felpra_trading_mcp.entity.sources import news_tagging_coverage
        if news_tagging_coverage(_ENTITY_MARKET[mkt]) == 0:
            news_coverage = ("data_unavailable: the collection pipeline does not tag news with individual "
                             "symbols in this market (tagging covers KR disclosures and investor flow)")
        else:
            news_coverage = "not_linked: no news tagged with this symbol in the window"

    result = {
        "market_id": market_id,
        "symbol": sym,
        "updated_at": updated_at,
        "symbol_master": symbol_master,
        "fundamentals": fundamentals,
        "fundamentals_basis": FUNDAMENTALS_BASIS,
        "news_events": news_events,
        "news_total": news_total,
        "news_window_days": SYMBOL_NEWS_DAYS,
        "news_basis": news_basis,
        **({"news_coverage": news_coverage} if news_coverage else {}),
        "impact_level_basis": IMPACT_LEVEL_BASIS,
        "scheduled_events": scheduled_events,
        "recent_past_events": recent_past_events,
        "scheduled_events_order": SCHEDULED_EVENTS_ORDER,
        # 종목 단위 지표는 없다(market_metrics 는 시장·그룹 단위) — 키는 계약 유지
        "market_metrics": [],
    }
    result["_llm_summary"] = _to_llm_symbol_summary(result)
    explanation = build_resource_explanation(
        market=market_id,
        symbol=sym,
        entity_type="symbol",
        explanation_type="mcp_external_symbol",
        as_of_time=result.get("updated_at") or datetime.now(timezone.utc).isoformat(),
        headline=f"{sym} external context snapshot",
        why_text=result["_llm_summary"],
        bullet_points=[
            f"fundamentals={len(result.get('fundamentals', []))}",
            f"news_events={len(result.get('news_events', []))}",
            f"scheduled_events={len(result.get('scheduled_events', []))}",
        ],
        market_context_refs={
            "updated_at": result.get("updated_at"),
        },
        note="derived from external symbol MCP resource",
    )
    return with_explanation_contract(
        result,
        resource_type="external_symbol",
        explanation=explanation,
    )


# [2026-06-15] 펀더멘털 값 렌더 — 기존엔 fundamentals 50행을 로드해놓고 LLM 요약엔
# "fundamentals: 50" 개수만 출력했다(수집-발화 폭 압축의 대표 누수). 발화가 늘 같은
# grounding 5-튜플만 반복하던 원인 중 하나. 이미 페이로드에 실려오는 값(시총/PER/PBR/
# dominance/sector)을 시장 특성에 맞게 top-N 렌더해 거의 공짜로 발화 소재를 넓힌다.
# 회전(매번 같은 top5 방지)은 호출부 turn 오프셋으로 처리 — 여기선 sector 다양성 우선.
# 시장별 시총 통화 — KR=원(조/억), US/coin=달러($T/B). 통화 환각 방지(원화를 $로 찍던 버그).
_CAP_CCY = {"kr_stock": "krw", "kr_market": "krw"}


def _fmt_cap(v, ccy: str = "usd") -> str:
    """시총을 사람이 읽는 단위로. KR=원(조/억), 그 외=달러(T/B/M). None 이면 빈 문자열."""
    try:
        n = float(v)
    except (TypeError, ValueError):
        return ""
    if ccy == "krw":
        if n >= 1e12:
            return f"{n/1e12:.1f}조원"
        if n >= 1e8:
            return f"{n/1e8:.0f}억원"
        return f"{n:,.0f}원"
    if n >= 1e12:
        return f"${n/1e12:.2f}T"
    if n >= 1e9:
        return f"${n/1e9:.1f}B"
    if n >= 1e6:
        return f"${n/1e6:.0f}M"
    return f"${n:,.0f}"


def _render_fundamentals(funds: list, *, offset: int = 0, limit: int = 6,
                         market_id: str = "") -> list[str]:
    """펀더멘털 top-N 을 값과 함께 렌더. 대소문자 심볼 중복 제거 + offset 회전.
    주식: 시총·PER·PBR / 코인: 시총·dominance(순위) / 공통: sector. 빈 필드는 생략.
    market_id 로 시총 통화 결정(KR=원, 그 외=달러)."""
    ccy = _CAP_CCY.get(market_id, "usd")
    if not funds:
        return []
    seen: set = set()
    uniq = []
    for f in funds:  # funds 는 이미 market_cap DESC 정렬
        sym = (f.get("symbol") or "").upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        uniq.append(f)
    if not uniq:
        return []
    n = len(uniq)
    picked = [uniq[(offset + i) % n] for i in range(min(limit, n))]
    out = ["- 펀더멘털(시총 상위):"]
    for f in picked:
        sym = (f.get("symbol") or "").upper()
        parts = []
        cap = _fmt_cap(f.get("market_cap"), ccy)
        if cap:
            parts.append(f"시총 {cap}")
        per = f.get("per")
        if isinstance(per, (int, float)) and per > 0:
            parts.append(f"PER {per:.1f}")
        pbr = f.get("pbr")
        if isinstance(pbr, (int, float)) and pbr > 0:
            parts.append(f"PBR {pbr:.1f}")
        # 값은 CoinGecko 시총 순위다(_clean_fundamentals). 원 키(dominance)일 때 문구는 종전 그대로 —
        #   이 렌더는 내부 프롬프트 입력(_llm_summary)이라 동결 중 바이트를 바꾸지 않는다(INTERNAL_INPUT_FREEZE).
        rank = f.get("market_cap_rank")
        dom = f.get("dominance")
        if isinstance(rank, (int, float)) and rank > 0:
            parts.append(f"시총 순위 {int(rank)}위")
        elif isinstance(dom, (int, float)) and dom > 0:
            parts.append(f"도미넌스 {int(dom)}위")
        tvl = f.get("tvl")
        if isinstance(tvl, (int, float)) and tvl > 0:
            parts.append(f"TVL {_fmt_cap(tvl, 'usd')}")  # TVL 은 항상 달러
        sector = (f.get("sector") or "").strip()
        sec_tag = f" [{sector}]" if sector and sector != "UNKNOWN" else ""
        body = ", ".join(parts) if parts else "값 없음"
        out.append(f"  * {sym}: {body}{sec_tag}")
    return out


def _to_llm_summary(data: Dict[str, Any]) -> str:
    counts = data.get("counts", {})
    sectors = data.get("sectors", {})
    top_sectors = ", ".join([f"{k}:{v}" for k, v in list(sectors.items())[:5]]) if sectors else "N/A"

    lines = [
        f"[{data.get('market_id')} external_context]",
        f"- symbols: {counts.get('symbol_master', 0)}",
        f"- fundamentals: {counts.get('fundamentals', 0)}",
        f"- confirmed_news: {counts.get('news_events', 0)}",
        f"- upcoming_events: {counts.get('scheduled_events', 0)}",
        f"- news_reactions: {counts.get('news_reaction_history', 0)}",
        f"- top_sectors: {top_sectors}",
        f"- updated_at: {data.get('updated_at')}",
    ]

    # [2026-06-15] 펀더멘털 값 노출 — updated_at 기반 결정적 오프셋으로 회전(매 갱신마다
    # 다른 종목 셋). 워커 무관·랜덤 미사용(결정적). 갱신이 없으면 같은 셋 유지(안정).
    funds = data.get("fundamentals") or []
    if funds:
        _stamp = str(data.get("updated_at") or "")
        _off = sum(ord(c) for c in _stamp[-6:]) if _stamp else 0
        lines.extend(_render_fundamentals(
            funds, offset=_off, limit=6, market_id=data.get("market_id", "")))

    news = data.get("news_events") or []
    top_news = [n for n in news if n.get("title")][:5]
    if top_news:
        # [2026-10-13] 태그는 '주제' 등급이다 — 실측 영향도 아님(IMPACT_LEVEL_BASIS)
        lines.append("- 최근 뉴스 (태그 = 매크로 주제 키워드 등급, 실측 시장 영향도 아님):")
        for n in top_news:
            title = (n.get("title") or "")[:80]
            score = n.get("sentiment_score")
            label = n.get("sentiment_label", "")
            model = n.get("sentiment_model", "")
            impact = n.get("impact_level", "")
            risk_raw = n.get("risk_flags", "")
            tag = f" [주제:{impact}]" if impact else ""
            score_tag = ""
            if isinstance(score, (int, float)):
                model_tag = f" [{model}]" if model and model != "keyword_fallback" else ""
                score_tag = f" ({label}={score:+.2f}){model_tag}"
            risk_tag = ""
            if risk_raw and risk_raw not in ("[]", "null", "", None):
                risk_tag = f" ⚠{risk_raw}"
            lines.append(f"  * {title}{tag}{score_tag}{risk_tag}")

    events = data.get("scheduled_events") or []
    upcoming = [e for e in events if e.get("title") and e.get("status") == "upcoming"][:3]
    if upcoming:
        lines.append("- 예정 이벤트:")
        for e in upcoming:
            title = (e.get("title") or "")[:60]
            scheduled = e.get("scheduled_at", "")
            # PG는 datetime 객체, SQLite는 TEXT — 둘 다 안전하게 처리
            scheduled_str = scheduled.isoformat() if hasattr(scheduled, "isoformat") else str(scheduled or "")
            date_tag = f" ({scheduled_str[:10]})" if scheduled_str else ""
            lines.append(f"  * {title}{date_tag}")

    return "\n".join(lines)


def _to_llm_symbol_summary(data: Dict[str, Any]) -> str:
    f_count = len(data.get("fundamentals", []))
    n_count = len(data.get("news_events", []))
    n_total = data.get("news_total", n_count)
    e_count = len(data.get("scheduled_events", []))
    sm = data.get("symbol_master", [])
    name = ""
    if sm:
        name = sm[0].get("name_ko") or sm[0].get("name_en") or ""
    # 제3자 텍스트(뉴스 제목)는 산문 요약에 섞지 않는다 — 제목은 news_events[].title 에 인용 데이터로만 있다
    #   (discovery GENERATED_TEXT_POLICY · 첫접촉 CF2 성격 분류).
    lines = [
        f"[{data.get('market_id')}:{data.get('symbol')} external]",
        f"- name: {name or data.get('symbol')}",
        f"- fundamentals_rows: {f_count}",
        f"- symbol_news (last {data.get('news_window_days', SYMBOL_NEWS_DAYS)}d): {n_count} of {n_total}",
        f"- upcoming_events_rows: {e_count}",
    ]
    return "\n".join(lines)


def _load_causality_summary(market_id: str, normalize: bool = True) -> Dict[str, Any]:
    """뉴스-시장 인과관계 분석 결과를 로드한다.

    normalize=False = 종전 조회(요청 market_id 를 그대로 키로 — 3시장 모두 0건). 내부 입력 동결용.
    """
    # news DB에서 해당 마켓의 causality 분석 결과 조회
    try:
        from external_context.core.db_utils import resolve_db_path
        news_db_path = resolve_db_path("news", "news_causality_analysis")
    except ImportError:
        news_db_path = get_external_db_path("news")
    if not news_db_path:  # [2026-07-03] PG 논리 키 — 파일 존재 검사 제거
        return mcp_error(
            MCPErrorCode.DB_NOT_FOUND,
            "news DB not found",
            action=MCPErrorAction.CHECK,
            market_id=market_id,
        )

    try:
        with connect_readonly(news_db_path, timeout=10) as conn:
            if not _table_exists(conn, "news_causality_analysis"):
                return mcp_error(
                    MCPErrorCode.NO_DATA,
                    "news_causality_analysis 테이블 없음 — 데이터 축적 필요",
                    action=MCPErrorAction.CHECK,
                    market_id=market_id,
                )

            # [2026-10-18 엔티티 제안 §8 #2] 테이블 값은 coin_market/kr_market/us_market — 종전엔 요청 market_id
            #   (crypto/kr_stock/us_stock)를 그대로 넣어 3시장 모두 0건이었다.
            scope = _norm_market_id(market_id) if normalize else market_id
            # 최근 분석 결과
            causality_rows = _fetch_all(
                conn,
                """
                SELECT nca.news_id, nca.market_id, nca.news_type,
                       nca.anticipation_ratio, nca.lead_time_minutes,
                       nca.precursor_score,
                       nca.precursor_global_regime, nca.precursor_etf_flow, nca.precursor_stock_signal,
                       nca.cascade_macro_lead_min, nca.cascade_sector_lead_min, nca.cascade_stock_lead_min,
                       nca.is_calendar_event, nca.confidence, nca.sample_size,
                       nca.pre_240m_delta, nca.pre_1440m_delta,
                       nca.post_5m_delta, nca.post_30m_delta, nca.post_240m_delta,
                       nca.computed_at,
                       ne.title AS news_title, ne.event_type AS news_event_type,
                       ne.published_at
                FROM news_causality_analysis nca
                LEFT JOIN news_events ne ON nca.news_id = ne.id
                WHERE nca.market_id = ?
                ORDER BY nca.computed_at DESC
                LIMIT 30
                """,
                (scope,),
            )
            # [2026-10-26 AUDIT §2-3 ③] 표본 5건 미만의 confidence(= sample_size/5) 는 라벨이지 측정이 아니다 — 행마다 low_sample 을 붙인다(additive, 행 제거 없음).
            for _r in causality_rows:
                try:
                    _r["low_sample"] = (int(_r.get("sample_size") or 0) < 5)
                except (TypeError, ValueError):
                    _r["low_sample"] = True

            # 타입 분포
            type_dist = _fetch_all(
                conn,
                """
                SELECT news_type, COUNT(*) as cnt,
                       AVG(anticipation_ratio) as avg_ratio,
                       AVG(precursor_score) as avg_precursor
                FROM news_causality_analysis
                WHERE market_id = ?
                GROUP BY news_type
                """,
                (scope,),
            )

            # [2026-09-18 Ticket A] avg_anticipation_ratio 는 선행 성과 주장 성분이라
            # 집계에서 제외한다 (per-row raw 컬럼은 이 resource 의 본래 용도라 유지).
            type_distribution = {}
            for row in type_dist:
                nt = row.get("news_type", "unknown")
                type_distribution[nt] = {
                    "count": row.get("cnt", 0),
                    "avg_precursor_score": round(float(row.get("avg_precursor") or 0), 3),
                }

        result = {
            "market_id": market_id,
            "market_scope": scope,
            "total_analyses": len(causality_rows),
            "type_distribution": type_distribution,
            "causality": causality_rows,
            "low_sample_rows": sum(1 for _r in causality_rows if _r.get("low_sample")),
            "low_sample_note": "sample_size<5 rows carry confidence=sample_size/5 (a label, not a measurement) — exclude them when citing causality strength",
        }
        result["_llm_summary"] = _to_causality_llm_summary(result)

        explanation = build_resource_explanation(
            market=market_id,
            entity_type="market",
            explanation_type="mcp_causality_summary",
            as_of_time=causality_rows[0]["computed_at"] if causality_rows else datetime.now(timezone.utc).isoformat(),
            headline=f"{market_id} 뉴스-시장 인과관계 분석",
            why_text=result["_llm_summary"],
            bullet_points=[
                f"total={len(causality_rows)}",
                f"types={list(type_distribution.keys())}",
            ],
            market_context_refs={"type_distribution": type_distribution},
            note="derived from news_causality_analysis",
        )
        return with_explanation_contract(
            result,
            resource_type="causality_summary",
            explanation=explanation,
        )
    except Exception as e:
        logger.error("Failed to load causality summary for %s: %s", market_id, e)
        return mcp_error(
            MCPErrorCode.DB_NOT_FOUND,
            str(e),
            action=MCPErrorAction.RETRY,
            action_value="30",
            market_id=market_id,
        )


def _to_causality_llm_summary(data: Dict[str, Any]) -> str:
    """인과관계 분석 결과를 LLM 친화적 텍스트로 변환."""
    market_id = data.get("market_id", "?")
    type_dist = data.get("type_distribution", {})
    causality = data.get("causality", [])

    # [2026-09-18 Ticket A] "예견"/"선행비율" 표현 제거 — 라벨 타당성 감사 중.
    lines = [
        f"[{market_id} 뉴스 인과 라벨] UNVERIFIED — 라벨 산출 방법 감사 중. "
        "선행·예측 능력의 근거로 사용할 수 없음."
    ]

    # 타입 분포
    if type_dist:
        lines.append("- 뉴스 라벨 분포:")
        for nt, info in type_dist.items():
            cnt = info.get("count", 0)
            label = {
                "anticipated": "캘린더 매칭",
                "surprise": "미매칭",
                "surprise_with_precursor": "미매칭(전조 플래그)",
            }.get(nt, nt)
            lines.append(f"  * {label}: {cnt}건")

    # 최근 분석 (상위 5건)
    recent = [c for c in causality if c.get("news_title")][:5]
    if recent:
        lines.append("- 최근 분석:")
        for c in recent:
            title = (c.get("news_title") or "")[:60]
            nt = c.get("news_type", "?")
            conf = c.get("confidence", 0)
            pre_score = c.get("precursor_score", 0)
            tag = f" [전조={pre_score:.1f}]" if nt == "surprise_with_precursor" else ""
            lines.append(f"  * [{nt}] {title} (신뢰={conf:.2f}){tag}")

    return "\n".join(lines)


MACRO_SENSITIVITY_BASIS = (
    "current_sensitivity and market_sensitivities are model weights, not measured market reactions: every event "
    "starts at 1.0 when detected and decays with the category half-life (half_life_hours); it rises again only on "
    "a re-escalation. lifecycle_state names follow the same model."
)


def _load_macro_events() -> Dict[str, Any]:
    """활성 매크로 이벤트 라이프사이클 목록 로드."""
    news_db_path = get_external_db_path("news")
    if not news_db_path:  # [2026-07-03] PG 논리 키 — 파일 존재 검사 제거
        return mcp_error(
            MCPErrorCode.DB_NOT_FOUND,
            "news DB not found",
            action=MCPErrorAction.CHECK,
        )

    try:
        with connect_readonly(news_db_path, timeout=10) as conn:
            if not _table_exists(conn, "macro_event_narratives"):
                return mcp_error(
                    MCPErrorCode.NO_DATA,
                    "macro_event_narratives 테이블 없음 — 이벤트 데이터 축적 필요",
                    action=MCPErrorAction.CHECK,
                )

            # 활성 이벤트 (RESOLVED 제외)
            events = _fetch_all(
                conn,
                """
                SELECT event_id, title, title_en, category, lifecycle_state,
                       current_sensitivity, peak_sensitivity,
                       key_entities, keywords, macro_categories,
                       affected_markets, escalation_count,
                       article_count, cluster_count,
                       first_detected_at, last_development_at, resolved_at,
                       half_life_hours, updated_at
                FROM macro_event_narratives
                ORDER BY
                    CASE lifecycle_state
                        WHEN 'RESOLVED' THEN 1 ELSE 0
                    END,
                    last_development_at DESC NULLS LAST,
                    current_sensitivity DESC
                LIMIT 20
                """,
            )
            # [2026-10-18 카나리 후속] 민감도는 측정값이 아니다 — 감지 시 peak=1.0(리터럴,
            #   `external_context/core/macro_event_lifecycle.py` INSERT)에서 반감기 감쇠(S = peak·0.5^(t/half_life)),
            #   재충격 때만 올라간다(36k 이벤트 중 escalation 합 31). 종전 정렬(current_sensitivity DESC)은 막 감지된
            #   이벤트가 늘 1.0 으로 위를 차지해 "20건 전부 민감도 약 1.0" 이 됐다 → 최근 전개 순으로 바꾼다.
            #   peak_sensitivity 는 상수라 외부 응답에서 뺀다(내부 소비자용 원본은 유지 — 첫접촉 미들웨어가 처리).
            for evt in events:
                evt["_external"] = {"peak_sensitivity": None}

            # 보조 테이블은 PG 에는 항상 있지만 SQLite 로 export 된 레이아웃에는
            # narratives 만 있는 경우가 있다. 없으면 graceful degrade.
            has_dev = _table_exists(conn, "macro_event_developments")
            has_impact = _table_exists(conn, "macro_event_market_impact")

            # 각 이벤트의 최근 전개
            for evt in events:
                event_id = evt.get("event_id", "")
                developments = _fetch_all(
                    conn,
                    """
                    SELECT timestamp, from_state, to_state,
                           sensitivity_before, sensitivity_after,
                           description, trigger_type
                    FROM macro_event_developments
                    WHERE event_id = ?
                    ORDER BY timestamp DESC
                    LIMIT 5
                    """,
                    (event_id,),
                ) if has_dev else []
                evt["recent_developments"] = developments

                # 시장별 최신 민감도
                market_impact = _fetch_all(
                    conn,
                    """
                    SELECT market_id, sensitivity, snapshot_at
                    FROM macro_event_market_impact
                    WHERE event_id = ?
                    ORDER BY snapshot_at DESC
                    LIMIT 9
                    """,
                    (event_id,),
                ) if has_impact else []
                # 시장별 최신만
                seen = {}
                for mi in market_impact:
                    mid = mi.get("market_id", "")
                    if mid not in seen:
                        seen[mid] = mi
                evt["market_sensitivities"] = seen

            active_count = sum(1 for e in events if e.get("lifecycle_state") != "RESOLVED")
            result = {
                "total_events": len(events),
                "active_events": active_count,
                "events_order": "unresolved first, then most recent development",
                "sensitivity_basis": MACRO_SENSITIVITY_BASIS,
                "events": events,
            }
            result["_llm_summary"] = _to_macro_events_llm_summary(result)

            explanation = build_resource_explanation(
                market="global",
                entity_type="system",
                explanation_type="mcp_macro_events",
                as_of_time=datetime.now(timezone.utc).isoformat(),
                headline="매크로 이벤트 라이프사이클 현황",
                why_text=result["_llm_summary"],
                bullet_points=[
                    f"active={active_count}",
                    f"total={len(events)}",
                ],
                market_context_refs={},
                note="derived from macro_event_narratives",
            )
            return with_explanation_contract(
                result,
                resource_type="macro_events",
                explanation=explanation,
            )
    except Exception as e:
        logger.error("Failed to load macro events: %s", e)
        return mcp_error(
            MCPErrorCode.DB_NOT_FOUND,
            str(e),
            action=MCPErrorAction.RETRY,
            action_value="30",
        )


def _to_macro_events_llm_summary(data: Dict[str, Any]) -> str:
    """매크로 이벤트를 LLM 친화적 텍스트로 변환."""
    events = data.get("events", [])
    if not events:
        return "[매크로 이벤트] 활성 이벤트 없음"

    lines = [f"[매크로 이벤트 현황] 활성={data.get('active_events', 0)}개"]

    # 상태 한국어 매핑
    state_ko = {
        "EMERGING": "감지됨",
        "ESCALATING": "확대중",
        "PEAK_IMPACT": "최고영향",
        "ADAPTING": "시장적응중",
        "DORMANT": "소강상태",
        "RE_ESCALATION": "재충격",
        "RESOLVING": "해결중",
        "RESOLVED": "해결됨",
    }

    for evt in events[:5]:
        title = (evt.get("title") or "")[:50]
        state = evt.get("lifecycle_state", "?")
        state_label = state_ko.get(state, state)
        sensitivity = evt.get("current_sensitivity", 0)
        esc_count = evt.get("escalation_count", 0)
        category = evt.get("category", "")

        line = f"- [{state_label}] {title} (민감도={sensitivity:.2f}, 카테고리={category}"
        if esc_count > 0:
            line += f", 재충격={esc_count}회"
        line += ")"
        lines.append(line)

        # 시장별 민감도
        ms = evt.get("market_sensitivities", {})
        if ms:
            parts = []
            for mid, info in ms.items():
                s = info.get("sensitivity", 0)
                short = mid.replace("_market", "")
                parts.append(f"{short}={s:.2f}")
            lines.append(f"  시장별: {', '.join(parts)}")

    return "\n".join(lines)


def _ai_summary_external(data: dict) -> str:
    counts = data.get("counts", {})
    news = counts.get("news_events", 0)
    fund = counts.get("fundamentals", 0)
    events = counts.get("scheduled_events", 0)
    market_id = data.get("market_id", "")
    news_list = data.get("news_events", [])
    headline = ""
    if news_list:
        # [2026-10-13] 종전 "고영향:" 은 사실이 아니었다 — impact_level=high 는 매크로 주제 키워드 일치다.
        topical = [n for n in news_list if n.get("impact_level") == "high"]
        if topical:
            headline = f" 최신 매크로 주제 뉴스(키워드 등급, 영향도 아님): {topical[0].get('title', '')[:30]}."
    return f"{market_id} 외부: 뉴스 {news}건, 펀더멘탈 {fund}건, 예정이벤트 {events}건.{headline}"


def _flat_envelope(data: Dict[str, Any], resource_type: str, summary_fn) -> Dict[str, Any]:
    """평면 envelope — 데이터 키는 최상위 그대로 두고 금지항목 5 의 3키 + 관측 키를 꼬리에 붙인다.

    표준 `wrap_with_ai_summary` 는 데이터를 `full_data` 아래로 내리는데, 이 resource 들은 내부 소비자가
    최상위 키를 읽는다(대시보드 `ExternalContext.tsx` 의 data.news_events · 시장/글로벌 레짐 에이전트의
    `_llm_summary`). 엔티티 tool 의 `wrap_entity_response` 와 같은 꼴(2026-10-15 ED11 선례).
    """
    from felpra_trading_mcp.resources.resource_response import (
        DISCLAIMER_TEXT, _new_request_id, _serving_source, _utc_now_iso,
    )
    try:
        summary = summary_fn(data)
    except Exception:  # 요약 실패를 빈 문자열로 숨기지 않는다(조용한 사망 ②) — 상태를 남긴다
        logger.error("summary_fn failed for %s", resource_type, exc_info=True)
        summary, data["summary_status"] = "N/A", "error"
    out = dict(data)
    out.setdefault("ai_summary", summary)
    out.setdefault("summary_for_user", summary)
    out.update({
        "disclaimer": DISCLAIMER_TEXT,
        "is_investment_advice": False,
        "data_classification": "research_information_only",
        "request_id": _new_request_id(),
        "timestamp": _utc_now_iso(),
        "_source": _serving_source(),
    })
    return out


def _ai_summary_external_symbol(data: dict) -> str:
    sym, market = data.get("symbol", ""), data.get("market_id", "")
    n, total = len(data.get("news_events") or []), data.get("news_total", 0)
    days = data.get("news_window_days", SYMBOL_NEWS_DAYS)
    events = len(data.get("scheduled_events") or [])
    funds = len(data.get("fundamentals") or [])
    return (f"{sym} ({market}) 외부: 종목 태깅 뉴스 최근 {days}일 {total}건 중 {n}건, "
            f"예정 일정 {events}건, 펀더멘털 {funds}행.")


def _ai_summary_causality(data: dict) -> str:
    return (f"{data.get('market_id', '')} 뉴스 인과 라벨 원시 행 {data.get('total_analyses', 0)}건 "
            f"(최근 30건 한도, 범위 {data.get('market_scope', '')}). UNVERIFIED — 선행 능력의 근거가 아니다.")


def _ai_summary_macro_events(data: dict) -> str:
    events = data.get("events") or []
    top = events[0].get("title", "")[:40] if events else ""
    lead = f" 최근 전개: {top}." if top else ""
    return (f"매크로 이벤트 {data.get('total_events', 0)}건(미해결 {data.get('active_events', 0)}건, 최근 전개 순)."
            f"{lead} 민감도 값은 감지 시 1.0 에서 반감기로 줄어드는 모델 가중치다(측정된 시장 반응 아님).")


def register_external_context_resources(mcp, cache):
    """external_context Resource 등록."""

    @mcp.resource("market://{market_id}/external/summary")
    async def get_external_summary(market_id: str) -> Dict[str, Any]:
        """[역할] 시장별 외부 컨텍스트(뉴스, 펀더멘탈, 예정이벤트, 메트릭) 요약. [호출 시점] 기술적 분석 외 뉴스/이벤트 영향 파악 시. [선행 조건] 없음. [후속 단계] market://{market_id}/external/symbol/{symbol}. [주의] TTL=60초. [출력 스키마] ai_summary 래핑. full_data: market_id(str), counts{symbol_master,fundamentals,news_events,scheduled_events,market_metrics,news_reaction_history}, sectors{sector→count}, news_events[{title,sentiment_score,sentiment_label,impact_level,source}], scheduled_events[{event_type,title,status,scheduled_at}], _contract{...}, _llm_summary(str)."""
        cache_key = f"external_summary_{market_id}"
        cached = cache.get(cache_key, ttl=CACHE_TTL_MARKET_STATUS)
        if cached:
            return to_resource_text(cached)
        data = await asyncio.to_thread(_load_external_summary, market_id)
        if not data.get("error"):
            data = wrap_with_ai_summary(data, "external_summary", _ai_summary_external)
        cache.set(cache_key, data)
        return to_resource_text(data)

    @mcp.resource("market://{market_id}/external/symbol/{symbol}")
    async def get_external_symbol(market_id: str, symbol: str) -> Dict[str, Any]:
        """[역할] 특정 종목의 펀더멘탈/뉴스/예정이벤트. [호출 시점] 특정 종목 외부 요인 분석 시. [선행 조건] external/summary 을(를) 먼저 보면 좋다(선택). [후속 단계] get_signal_detail과 교차 분석, market://{market_id}/unified/symbol/{symbol}. [주의] 종목별 데이터 없을 수 있음. [출력 스키마] _contract 포함. market_id(str), symbol(str), symbol_master[{name_ko,sector,industry}], fundamentals[{market_cap,per,pbr}], news_events[{title,sentiment_score,impact_level}], scheduled_events[{event_type,status}], _llm_summary(str)."""
        cache_key = f"external_symbol_{market_id}_{symbol}"
        cached = cache.get(cache_key, ttl=CACHE_TTL_MARKET_STATUS)
        if cached:
            return to_resource_text(cached)
        data = await asyncio.to_thread(_load_external_symbol, market_id, symbol)
        # [2026-10-18] 금지항목 5 — 종전엔 disclaimer envelope 없이 나갔다(첫접촉 진단 §2-5).
        #   평면 envelope: 대시보드 외부 탭이 최상위 news_events·fundamentals 를 읽는다.
        if not data.get("error"):
            data = _flat_envelope(data, "external_symbol", _ai_summary_external_symbol)
        cache.set(cache_key, data)
        return to_resource_text(data)

    @mcp.resource("market://{market_id}/external/causality")
    async def get_causality_summary(market_id: str) -> Dict[str, Any]:
        """[역할] 뉴스 인과 라벨 원시 행(캘린더 매칭/미매칭/전조 플래그) — UNVERIFIED. 라벨 산출 방법과 lead/anticipation 수치는 감사 중이며 선행·예측 능력의 근거가 아니다. [호출 시점] 뉴스 인과 분석의 raw 행 점검 시. [선행 조건] external/summary 후. [후속 단계] market://derived/event-leading, market://derived/reaction-speed. [주의] 데이터 축적 필요. type_distribution 의 avg_anticipation_ratio 는 비노출. [출력 스키마] _contract 포함. market_id(str), total_analyses(int), type_distribution{news_type→{count,avg_precursor_score}}, causality[{news_type,anticipation_ratio,lead_time_minutes,precursor_score,confidence,title,published_at}], _llm_summary(str). 최상위: verification_status(str), verification_note(str)."""
        cache_key = f"causality_summary_{market_id}"
        cached = cache.get(cache_key, ttl=CACHE_TTL_MARKET_STATUS)
        if cached:
            return to_resource_text(cached)
        fixed = await asyncio.to_thread(_load_causality_summary, market_id)
        data, ext_summary = fixed, None
        # [2026-10-18] 내부 입력 동결 — 시장 키 수리는 지금까지 늘 비어 있던 인과 블록을 시장·글로벌 레짐
        #   에이전트 프롬프트에 새로 넣는다. 동결 중엔 내부 = 종전(빈 결과), 외부 = 수리본(_external 치환).
        if (INTERNAL_INPUT_FREEZE and not fixed.get("error")
                and fixed.get("market_scope") != market_id):
            legacy = await asyncio.to_thread(_load_causality_summary, market_id, False)
            if not legacy.get("error"):
                legacy["_external"] = {k: fixed[k] for k in
                                       ("market_scope", "total_analyses", "type_distribution", "causality", "_contract")
                                       if k in fixed}
                data, ext_summary = legacy, _ai_summary_causality(fixed)
        # [2026-10-18] 금지항목 5 — 종전 envelope 부재. 평면 envelope: 시장·글로벌 레짐 에이전트가
        #   최상위 `_llm_summary` 를 읽는다(market_agent.py:351 · global_regime_agent.py:148).
        if not data.get("error"):
            data = _flat_envelope(data, "causality_summary", _ai_summary_causality)
            if ext_summary and isinstance(data.get("_external"), dict):
                data["_external"].update({"ai_summary": ext_summary, "summary_for_user": ext_summary})
        # [2026-09-18 Ticket A] per-row raw 는 유지하되 검증 상태를 명시.
        from felpra_trading_mcp.verification import mark_unverified
        data = mark_unverified(data)
        cache.set(cache_key, data)
        return to_resource_text(data)

    @mcp.resource("market://global/macro_events")
    async def get_macro_events() -> Dict[str, Any]:
        """[역할] 활성 매크로 이벤트의 라이프사이클 상태(전쟁/금융위기 등 장기 이벤트). [호출 시점] 진행 중인 글로벌 매크로 이벤트 확인 시. [선행 조건] market://global/summary 을(를) 먼저 보면 좋다(선택). [후속 단계] market://unified/cross-market. [주의] 이벤트 없으면 빈 배열. [출력 스키마] _contract 포함. total_events(int), active_events(int), events[{event_id,title,category,lifecycle_state,current_sensitivity,peak_sensitivity,affected_markets,recent_developments[],market_sensitivities{}}], _llm_summary(str)."""
        cache_key = "macro_events_global"
        cached = cache.get(cache_key, ttl=CACHE_TTL_MARKET_STATUS)
        if cached:
            return to_resource_text(cached)
        data = await asyncio.to_thread(_load_macro_events)
        # [2026-10-18] 금지항목 5 — 종전 envelope 부재
        if not data.get("error"):
            data = wrap_with_ai_summary(data, "macro_events", _ai_summary_macro_events)
        cache.set(cache_key, data)
        return to_resource_text(data)

    logger.info("  🌍 External Context resources registered")

