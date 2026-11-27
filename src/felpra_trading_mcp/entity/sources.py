# -*- coding: utf-8 -*-
"""
엔티티 컨텍스트 원천 읽기 — PG 읽기 전용 + 구조 요약 JSON + TTL 캐시
=====================================================================
원천별 함수 1개. 판정(필터·gap 분류)은 하지 않고 **사실(행·개수·시각)** 만 돌려준다 —
연결 객체로 바꾸는 것과 gap 이유를 정하는 것은 `links` / `context` 의 몫이다.

실패 정책: DB·파일 오류는 예외로 올린다(조용한 0 금지 — CLAUDE.md 조용한 사망 패턴 ②).
호출부(`context`)가 섹션 단위로 잡아 error 로그를 남기고 그 섹션을 gap 으로 정직하게 표기한다.

원천 선택 근거 = ai_brain/main_pc_tasks/diag_mcp_entity_context_phase0_2026_10_15.md §1·§2
"""

from __future__ import annotations

import importlib
import json
import logging
import math
import threading
import time
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Tuple

logger = logging.getLogger("MarketMCP")

MARKETS: Tuple[str, ...] = ("crypto", "kr_stock", "us_stock")
SIGNAL_SCHEMA = {"crypto": "market_coin", "kr_stock": "market_kr", "us_stock": "market_us"}
STRUCT_SCHEMA = {"crypto": "market_coin_struct", "kr_stock": "market_kr_struct", "us_stock": "market_us_struct"}
# agent_history 학습기(peer·cross_layer·sector)의 시장 키
AH_MARKET = {"crypto": "coin", "kr_stock": "kr_stock", "us_stock": "us_stock"}
# external_context.symbol_master · news_events.target_markets 의 시장 키
MASTER_SIGNAL = {"crypto": "coin_market", "kr_stock": "kr_market", "us_stock": "us_market"}
MASTER_STRUCT = {"crypto": "coin_structure", "kr_stock": "kr_structure", "us_stock": "us_structure"}
_INTERVAL_KEY = {"crypto": "coin", "kr_stock": "kr", "us_stock": "us"}

# 거시 카테고리 구성 종목 행(symbol_master.market_id = 카테고리)
MACRO_CATEGORIES: Tuple[str, ...] = (
    "bonds", "commodities", "credit", "forex", "inflation", "liquidity", "vix",
)

# symbol_master 신선 행 기준 — mcps/symbol_coverage._MASTER_FRESH_DAYS 와 같은 값
# (오등록 잔재: coin 의 KR 6자리 199행 03-24 · us 소문자 607행 04-16 을 이것으로 거른다)
MASTER_FRESH_DAYS = 3

# 원천 갱신 주기에 맞춘 캐시 수명(초)
TTL_STRUCTURE = 60.0
TTL_SIGNALS = 60.0
TTL_LINKS = 600.0       # peer · cross_layer · sector · skill — 학습기 일 1회 이하 갱신
TTL_NEWS = 120.0
TTL_CALIBRATION = 600.0


class _TTLCache:
    def __init__(self) -> None:
        self._d: Dict[Any, Tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get_or_set(self, key: Any, ttl: float, fn: Callable[[], Any]) -> Any:
        now = time.time()
        with self._lock:
            hit = self._d.get(key)
            if hit and hit[0] > now:
                return hit[1]
        val = fn()  # 실패는 캐시하지 않는다 (에러를 저장해 재반환하던 기존 캐시의 결함 — 첫접촉 진단 §2-3)
        with self._lock:
            self._d[key] = (now + ttl, val)
            if len(self._d) > 4096:  # 상한 — 오래된 것부터
                for k in sorted(self._d, key=lambda k: self._d[k][0])[:1024]:
                    self._d.pop(k, None)
        return val


_cache = _TTLCache()


def _rows(schema: str, sql: str, params: Iterable[Any] = ()) -> List[Dict[str, Any]]:
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    conn = open_schema_connection(schema, readonly=True)
    try:
        return [dict(r) for r in conn.execute(sql, tuple(params)).fetchall()]
    finally:
        try:
            conn.close()
        except Exception:  # 닫기 실패는 결과에 영향 없음 (명시적 사유: 커넥션 정리 경로)
            pass


def num(v: Any) -> Optional[float]:
    """Decimal/float/int → float. None·NaN·해석 불가 → None."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def is_nan_value(v: Any) -> bool:
    try:
        return math.isnan(float(v))
    except (TypeError, ValueError):
        return False


def timing_interval(market: str) -> str:
    """시장의 timing 인터벌 = 시장 인터벌 셋의 가장 짧은 것 (coin 15m · kr/us 5m).

    역할 매핑 정본(`resolve_market_role_map`)은 rl_pipeline 을 import 해 응답 경로에 무겁다.
    `get_market_intervals` 는 짧은 순으로 정렬돼 있고 첫 원소가 timing 역할이다(2026-10-15 실측 일치).
    """
    from felpra_trading_mcp.data_collection.core.intervals import get_market_intervals
    return get_market_intervals(_INTERVAL_KEY[market])[0]


# ─── 구조 요약 JSON (그룹 상태·멤버십) ─────────────────────────────────

def _load_structure(market: str) -> Optional[Dict[str, Any]]:
    from felpra_trading_mcp.config import get_structure_summary_path
    path = get_structure_summary_path(market)
    if path is None or not path.exists():
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _member_key(market: str, sym: str) -> str:
    """구조 멤버 표기 → 시그널 유니버스 표기. coin 구조 멤버는 yfinance 표기(BTC-USD)다."""
    s = str(sym or "").strip().upper()
    if market == "crypto" and s.endswith("-USD"):
        return s[: -len("-USD")]
    return s


def structure_index(market: str) -> Optional[Dict[str, Any]]:
    """{updated_at, updated_ts, overall, extra, groups{gid: raw}, members{gid: [(raw_sym, key, name)]},
        member_groups{key: [gid]}}. 파일 없음 → None."""
    def _build() -> Optional[Dict[str, Any]]:
        raw = _load_structure(market)
        if not raw:
            return None
        from felpra_trading_mcp.entity.session import epoch_from_any, iso_from_any
        groups = raw.get("groups") or {}
        members: Dict[str, List[Tuple[str, str, Optional[str]]]] = {}
        member_groups: Dict[str, List[str]] = {}
        for gid, g in groups.items():
            names = g.get("symbol_names_ko") or {}
            lst = []
            seen: Dict[str, int] = {}
            for sym, nm in names.items():
                key = _member_key(market, sym)
                real = nm if nm and str(nm).upper() != str(sym).upper() else None
                # [2026-11-13 카나리 #26] 대소문자만 다른 중복 멤버(AAPL·aapl — 수집 표 소문자 중복 행)를 한 번만
                if key in seen:
                    if real and not lst[seen[key]][2]:
                        lst[seen[key]] = (lst[seen[key]][0], key, real)
                    continue
                seen[key] = len(lst)
                lst.append((str(sym), key, real))
                member_groups.setdefault(key, []).append(gid)
            members[gid] = lst
        extra = {k: raw.get(k) for k in ("index_spread", "breadth", "concentration", "dominance", "alt_strength")
                 if raw.get(k) is not None}
        return {
            "updated_at": iso_from_any(raw.get("updated_at")),
            "updated_ts": epoch_from_any(raw.get("updated_at")),
            "overall": raw.get("overall") or {},
            "extra": extra,
            "groups": groups,
            "members": members,
            "member_groups": member_groups,
        }
    return _cache.get_or_set(("structure", market), TTL_STRUCTURE, _build)


def global_regime_overall() -> Optional[Dict[str, Any]]:
    def _build():
        from felpra_trading_mcp.config import GLOBAL_REGIME_SUMMARY_JSON
        if not GLOBAL_REGIME_SUMMARY_JSON.exists():
            return None
        with open(GLOBAL_REGIME_SUMMARY_JSON, "r", encoding="utf-8") as f:
            d = json.load(f)
        return {"overall": d.get("overall") or {}, "updated_at": d.get("updated_at")}
    return _cache.get_or_set(("global_overall",), TTL_STRUCTURE, _build)


# ─── 시그널 ─────────────────────────────────────────────────────────────

def latest_signal(market: str, symbol: str, interval: str) -> Optional[Dict[str, Any]]:
    """(symbol, interval) 최신 1행. (symbol, interval, timestamp DESC) 인덱스 조기 종료."""
    schema = SIGNAL_SCHEMA[market]

    def _q():
        rows = _rows(
            schema,
            f"SELECT signal_score, confidence, regime_label, timestamp FROM {schema}.signals "
            "WHERE symbol = ? AND interval = ? ORDER BY timestamp DESC LIMIT 1",
            (symbol, interval),
        )
        if rows:
            rows[0]["_read_at"] = time.time()   # [2026-11-19 카나리 11-18 D5 · KD10] 캐시(60초)된 값의 읽은 시각
        return rows[0] if rows else None
    return _cache.get_or_set(("sig", market, symbol, interval), TTL_SIGNALS, _q)


def latest_combined_many(market: str, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    """여러 심볼의 combined 최신 1행 — LATERAL 로 심볼마다 인덱스 조기 종료.

    DISTINCT ON (symbol) 한 방은 심볼 전 행 정렬이라 coin 에서 수만 행을 읽는다(signals.py:718 주석) — 쓰지 않는다.
    """
    syms = sorted({s for s in symbols if s})
    if not syms:
        return {}
    schema = SIGNAL_SCHEMA[market]

    def _q():
        rows = _rows(
            schema,
            "SELECT s.sym AS symbol, x.signal_score, x.regime_label, x.timestamp "
            "FROM unnest(?::text[]) AS s(sym) CROSS JOIN LATERAL ("
            f"  SELECT signal_score, regime_label, timestamp FROM {schema}.signals "
            "   WHERE symbol = s.sym AND interval = 'combined' ORDER BY timestamp DESC LIMIT 1"
            ") x",
            (syms,),
        )
        return {r["symbol"]: r for r in rows}
    return _cache.get_or_set(("sigmany", market, tuple(syms)), TTL_SIGNALS, _q)


# ─── 가격 (카나리 11-18 D11·D6 · KD17·KD11) ──────────────────────────────
#   종목 self.price 와 그룹 가중 수익률 — 라벨(방향·레짐) 옆에 실제 가격 변화를 함께 싣는다. 외부 판 전용(엔티티 도구는 내부
#   소비자 0). 1d 봉 라벨: kr·us = 세션 날짜 00:00Z · coin(빗썸) = KST 자정 시작(15:00Z) — 날짜는 그 규약으로 읽는다.
CLOSE_BASIS = {"crypto": "kst_day_boundary", "kr_stock": "closing_auction", "us_stock": "last_regular_trade"}
CLOSE_BASIS_NOTE = ("prev_close = the previous daily bar's close. kr = the 15:30 closing-auction price; us = the last "
                    "regular-session trade (the 16:00 closing-auction print is not included, so it can differ slightly "
                    "from the official close); crypto = the close at the KST day boundary.")
CURRENCY = {"crypto": "KRW", "kr_stock": "KRW", "us_stock": "USD"}
_DAY_LABEL_OFFSET = {"market_coin": 9 * 3600}


def _local_tz(market: str):
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/New_York") if market == "us_stock" else ZoneInfo("Asia/Seoul")


def _bar_date(schema: str, ts: Any):
    from datetime import datetime as _dt, timezone as _tz
    t = num(ts)
    return None if t is None else _dt.fromtimestamp(t + _DAY_LABEL_OFFSET.get(schema, 0), _tz.utc).date()


def _daily2_many(schema: str, syms: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """심볼마다 1d 최근 2봉(최신 먼저) — LATERAL 로 심볼마다 인덱스 조기 종료 · 15일 하한(청크 배제)."""
    if not syms:
        return {}
    rows = _rows(
        schema,
        "SELECT s.sym AS symbol, x.timestamp, x.close "
        "FROM unnest(?::text[]) AS s(sym) CROSS JOIN LATERAL ("
        f"  SELECT timestamp, close FROM {schema}.candles "
        "   WHERE symbol = s.sym AND interval = '1d' AND timestamp >= ? ORDER BY timestamp DESC LIMIT 2"
        ") x",
        (list(syms), int(time.time()) - 15 * 86400),
    )
    out: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["symbol"], []).append(r)
    for v in out.values():
        v.sort(key=lambda r: num(r.get("timestamp")) or 0.0, reverse=True)
    return out


def _latest_close(market: str, symbol: str, interval: str) -> Optional[Dict[str, Any]]:
    schema = SIGNAL_SCHEMA[market]
    rows = _rows(schema,
                 f"SELECT timestamp, close FROM {schema}.candles WHERE symbol = ? AND interval = ? AND timestamp >= ? "
                 "ORDER BY timestamp DESC LIMIT 1",
                 (symbol, interval, int(time.time()) - 7 * 86400))
    return rows[0] if rows else None


def price_block(market: str, symbol: str) -> Optional[Dict[str, Any]]:
    """{current, current_as_of, current_interval, prev_close, prev_bar_date, change_pct, change_basis, close_basis, currency}.

    current = timing 인터벌 최신 봉 close(kr·us 5m · coin 15m). prev_close = 현재 봉과 다른 세션 날짜의 가장 최근 1d 봉 종가
    (장중 = 어제 · 장 마감 뒤 = 어제 · 개장 전 = 그 전날). 캔들이 없으면 None.
    """
    schema = SIGNAL_SCHEMA[market]
    iv = timing_interval(market)

    def _q():
        return _latest_close(market, symbol, iv), _daily2_many(schema, [symbol]).get(symbol) or []
    cur, d = _cache.get_or_set(("price", market, symbol), TTL_SIGNALS, _q)
    if not cur and not d:
        return None
    from datetime import datetime as _dt
    from felpra_trading_mcp.entity.session import data_basis, iso_utc, session_state
    cur_ts = num(cur.get("timestamp")) if cur else None
    current = num(cur.get("close")) if cur else None
    prev = None
    if d:
        if cur_ts is not None and _bar_date(schema, d[0].get("timestamp")) == _dt.fromtimestamp(
                cur_ts, _local_tz(market)).date():
            prev = d[1] if len(d) > 1 else None
        elif cur_ts is not None:
            prev = d[0]
        else:
            prev = d[1] if len(d) > 1 else None
    prev_close = num(prev.get("close")) if prev else None
    change = round((current / prev_close - 1.0) * 100, 2) if current and prev_close else None
    pd = _bar_date(schema, prev.get("timestamp")) if prev else None
    return {"current": current, "current_as_of": iso_utc(cur_ts), "current_interval": iv,
            "prev_close": prev_close, "prev_bar_date": pd.isoformat() if pd else None,
            "change_pct": change, "change_basis": data_basis(market, cur_ts, session_state(market)),
            "close_basis": CLOSE_BASIS[market], "currency": CURRENCY[market]}


def group_price_change(market: str, members: List[Any], weights: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """멤버 거래대금 가중 1d 가격 변화(%) — 최빈 봉 날짜와 다른 멤버는 뺀다. 원천: 시그널 스키마 1d → 없으면 구조 스키마.

    members = structure_index()['members'][gid] 의 (raw, key, …) · weights = 그룹 volume_weights(가중 > 1% 멤버만 실린다).
    """
    from collections import Counter
    from datetime import datetime as _dt
    from felpra_trading_mcp.entity.session import session_state
    pairs = []
    for m in members or []:
        raw, key = m[0], m[1]
        w = num((weights or {}).get(raw))
        if w and w > 0:
            pairs.append((raw, key, w))
    if not pairs:
        return None
    sig_s, st_s = SIGNAL_SCHEMA[market], STRUCT_SCHEMA[market]

    def _q():
        got = {k: (sig_s, v) for k, v in _daily2_many(sig_s, sorted({k for _, k, _ in pairs})).items() if len(v) >= 2}
        miss = {raw: key for raw, key, _ in pairs if key not in got}
        if miss:
            for raw, v in _daily2_many(st_s, sorted(miss)).items():
                if len(v) >= 2:
                    got[miss[raw]] = (st_s, v)
        return got
    got = _cache.get_or_set(("grpprice", market, tuple(sorted(k for _, k, _ in pairs))), TTL_SIGNALS, _q)
    per = {}
    for key, (schema, v) in got.items():
        c0, c1 = num(v[0].get("close")), num(v[1].get("close"))
        dt0 = _bar_date(schema, v[0].get("timestamp"))
        if c0 and c1 and dt0:
            per[key] = (dt0, c0 / c1 - 1.0)
    if not per:
        return None
    mode = Counter(d for d, _ in per.values()).most_common(1)[0][0]
    inc = [(w, per[key][1]) for _, key, w in pairs if key in per and per[key][0] == mode]
    wsum = sum(w for w, _ in inc)
    if wsum <= 0:
        return None
    today = _dt.now(_local_tz(market)).date()
    forming = mode == today and session_state(market) in ("open", "always_open")
    return {"price_change_pct": round(sum(w * r for w, r in inc) / wsum * 100, 2), "bar_date": mode.isoformat(),
            "covered_weight": round(wsum, 3), "members_priced": len(inc), "members_weighted": len(pairs),
            "price_basis": "forming_daily_bar" if forming else "last_completed_daily_bar",
            "source_note": ("volume-weighted average of members' daily-bar close change versus the previous daily bar "
                            "(members whose latest bar date differs are left out). This is a price return, unlike the "
                            "regime-stage direction labels.")}


# ─── 이름 ───────────────────────────────────────────────────────────────

def _real_name(sym: str, v: Any) -> Optional[str]:
    s = str(v or "").strip()
    if not s or s.upper() == str(sym).upper() or s == "종목":
        return None
    return s


def names_for(master_ids: List[str], symbols: List[str]) -> Dict[Tuple[str, str], Dict[str, Optional[str]]]:
    """{(master_id, SYMBOL): {name_ko, name_en}} — 신선 행만(오등록 잔재 제외)."""
    syms = sorted({str(s).upper() for s in symbols if s})
    mids = sorted(set(master_ids))
    if not syms or not mids:
        return {}

    def _q():
        rows = _rows(
            "external_context",
            "SELECT market_id, symbol, name_ko, name_en FROM external_context.symbol_master "
            "WHERE market_id = ANY(?) AND upper(symbol) = ANY(?) "
            "  AND updated_at > now() - make_interval(days => ?)",
            (mids, syms, MASTER_FRESH_DAYS),
        )
        out: Dict[Tuple[str, str], Dict[str, Optional[str]]] = {}
        for r in rows:
            sym = str(r["symbol"]).upper()
            out[(r["market_id"], sym)] = {
                "name_ko": _real_name(sym, r["name_ko"]),
                "name_en": _real_name(sym, r["name_en"]),
            }
        return out
    return _cache.get_or_set(("names", tuple(mids), tuple(syms)), TTL_LINKS, _q)


# ─── 종목↔종목 lead-lag (symbol_peer_links) ─────────────────────────────

def peer_links(market: str, symbol: str) -> Dict[str, Any]:
    """{batch_at, rows(최신 배치), stale_rows(그 이전), market_has_any}.

    writer 는 매 실행 상위 30종목을 다시 계산하고 |r|≥0.30 쌍만 upsert 한다(삭제 없음).
    최신 배치에 없는 행 = 이번 실행에서 기준 미달 → 제안서 ED7 에 따라 서빙하지 않는다.
    """
    ah = AH_MARKET[market]

    def _q():
        head = _rows("agent_history",
                     "SELECT max(computed_at) AS batch_at FROM agent_history.symbol_peer_links WHERE market = ?",
                     (ah,))
        batch_at = head[0]["batch_at"] if head else None
        # [2026-10-23 ZD7(b)] 실행 원장이 있으면 '현재 배치' = 최신 실행이 쓴 링크
        from felpra_trading_mcp.peer_link_meta import LATEST_RUN_SQL, batch_cutoff
        _rr = _rows("agent_history", LATEST_RUN_SQL, (ah,))
        run = dict(_rr[0]) if _rr else None
        rows = _rows(
            "agent_history",
            "SELECT symbol_lead, symbol_follow, lag_minutes, correlation, sample_size, computed_at "
            "FROM agent_history.symbol_peer_links WHERE market = ? AND (symbol_lead = ? OR symbol_follow = ?)",
            (ah, symbol, symbol),
        )
        from felpra_trading_mcp.entity.session import epoch_from_any
        b = epoch_from_any(batch_cutoff(run, batch_at))
        cur, old = [], []
        for r in rows:
            t = epoch_from_any(r["computed_at"])
            (cur if (b is not None and t is not None and t >= b) else old).append(r)
        return {"batch_at": (run or {}).get("finished_at", batch_at), "rows": cur, "stale_rows": old,
                "market_has_any": batch_at is not None, "run": run}
    return _cache.get_or_set(("peer", market, symbol), TTL_LINKS, _q)


# ─── 상위계층(거시·ETF·바스켓) → 종목 lead-lag (cross_layer_links) ───────────

_CL_COLS = ("follow_symbol, lead_layer, lead_category, lead_symbol, lag_days, correlation, "
            "sample_size, p_value, stable, lookback_days, computed_at")


def cross_layer_for_follow(market: str, symbol: str) -> List[Dict[str, Any]]:
    ah = AH_MARKET[market]
    return _cache.get_or_set(("cl_f", market, symbol), TTL_LINKS, lambda: _rows(
        "agent_history",
        f"SELECT {_CL_COLS} FROM agent_history.cross_layer_links WHERE follow_market = ? AND follow_symbol = ?",
        (ah, symbol),
    ))


def cross_layer_for_basket(market: str, group_id: str) -> List[Dict[str, Any]]:
    ah = AH_MARKET[market]
    return _cache.get_or_set(("cl_b", market, group_id), TTL_LINKS, lambda: _rows(
        "agent_history",
        f"SELECT {_CL_COLS} FROM agent_history.cross_layer_links "
        "WHERE follow_market = ? AND lead_layer = 'basket' AND lead_symbol = ?",
        (ah, f"basket:{group_id}"),
    ))


def cross_layer_coverage(market: str) -> Dict[str, Any]:
    """학습기가 이 시장에서 follow 로 계산한 종목 수·시각 (gap 설명용)."""
    ah = AH_MARKET[market]

    def _q():
        r = _rows("agent_history",
                  "SELECT count(DISTINCT follow_symbol) AS follows, max(computed_at) AS computed_at "
                  "FROM agent_history.cross_layer_links WHERE follow_market = ?", (ah,))
        return r[0] if r else {"follows": 0, "computed_at": None}
    return _cache.get_or_set(("cl_cov", market), TTL_LINKS, _q)


def cross_layer_skill(market: str) -> Optional[Dict[str, Any]]:
    """발화→판정 원장 기반 시장 단위 전향 skill (`cross_layer_market_skill` 뷰)."""
    ah = AH_MARKET[market]

    def _q():
        r = _rows("agent_history",
                  "SELECT n_resolved, n_fire_days, skill, t_cluster, verdict_hint, last_fire_date "
                  "FROM agent_history.cross_layer_market_skill WHERE follow_market = ?", (ah,))
        return r[0] if r else None
    return _cache.get_or_set(("cl_skill", market), TTL_LINKS, _q)


# ─── 그룹↔그룹 상관 (sector_correlation_matrix 최신 스냅샷) ──────────────

def sector_pairs(market: str, group_id: str) -> Dict[str, Any]:
    """{snapshot_at, rows(최신 스냅샷·이 그룹 포함, NaN 포함 원행), in_snapshot}.

    최신 스냅샷만 본다 — 같은 표에 06-26 에 멈춘 종목(ETF) 단위 화석 행(n=8~9)과 이전 스냅샷 잔존 행이
    섞여 있다(진단 §1-1). 스냅샷 경계 = 시장 max(computed_at) − 1h.
    """
    ah = AH_MARKET[market]

    def _q():
        head = _rows("agent_history",
                     "SELECT max(computed_at) AS snap FROM agent_history.sector_correlation_matrix WHERE market = ?",
                     (ah,))
        snap = head[0]["snap"] if head else None
        if snap is None:
            return {"snapshot_at": None, "rows": [], "in_snapshot": False}
        rows = _rows(
            "agent_history",
            "SELECT symbol_a, symbol_b, correlation, sample_size, lookback_days, interval, computed_at "
            "FROM agent_history.sector_correlation_matrix "
            "WHERE market = ? AND computed_at >= ? - interval '1 hour' AND (symbol_a = ? OR symbol_b = ?) "
            "AND correlation <> 'NaN'::float8",  # [10-20 K8 ①] NaN 상관 제외
            (ah, snap, group_id, group_id),
        )
        return {"snapshot_at": snap, "rows": rows, "in_snapshot": bool(rows)}
    return _cache.get_or_set(("sector", market, group_id), TTL_LINKS, _q)


# ─── 뉴스 ───────────────────────────────────────────────────────────────

_NEWS_COLS = "id, symbol, title, title_en, published_at, source, sentiment_label, impact_level, event_type"
NEWS_COL_NAMES: Tuple[str, ...] = tuple(c.strip() for c in _NEWS_COLS.split(","))


# [2026-11-19 카나리 11-18 KD4 · 진단 D2] 미국 종목 뉴스 = 그림자 엔티티 연결(news_v2.entities)
#   레거시 news_events.symbol 은 미국 기사에 종목을 달지 않는다(수집기가 GLOBAL_NEWS 고정 — 설계상 미지원). 규칙 기반
#   별칭 연결기(news_v2.entities)를 **엔티티 도구의 종목 뉴스에만** 읽힌다(`symbol_news(…, entity_links=True)` —
#   resource 경로 external/symbol·unified/symbol 은 LLM 오케스트레이터 입력이라 기본값 False = 종전 바이트).
#   · 판 고정 = NEWS_V2_ENTITY_METHOD (연결기가 판을 올려도 따라가지 않는다 — 판을 바꾸는 것은 결정)
#   · role = 'source'(증권사 출처 표기 "— Goldman Sachs" 류) 제외
#   · article_sources(origin='news_events') 로 기존 news_events 행에 다시 붙인다 → 행 칸 = NEWS_COL_NAMES 그대로(+ link_basis)
#   · 한 기사에 news_events 행이 여럿이면(피드 중복) 창 안 가장 이른 게재 1행 — 기사 단위로 센다
#   · 범위 = 이 시장 유니버스 시가총액 상위 ENTITY_LINK_TOP_N(소형주 별칭 충돌은 아직 검증 안 됨). kr·crypto = 종전 그대로
#   · 권한 = mcp_srv 만 SELECT(migrations/news_v2_mcp_srv_symbol_news_select.sql — mcp_ro 에는 주지 않는다). 미적용이면 42501 →
#     종전 경로 + entity_link.status='permission_denied'(응답 gap) + 경고 1회(성공하면 다시 무장)
#   결정 = ai_brain/main_pc_tasks/proposal_mcp_canary_followup_phase1_2026_11_18.md §1 KD4 (승인 2026-11-19)
#   정적 가드 tests/validation/test_news_v2_raw_tap.py 의 허용 목록에 이 파일 하나만 올라 있다 — 다른 mcps 파일에 이 이름을 쓰지 말 것.
NEWS_V2_ENTITY_METHOD = "entity_link.v1.6"
ENTITY_LINK_MARKETS: Dict[str, str] = {"us_stock": "us"}   # 엔티티 도구 시장 → 연결기 entity_id 접두사
ENTITY_LINK_TOP_N = 50
ENTITY_LINK_FUND_FRESH_DAYS = 7     # fundamentals 신선 행(일 1회 갱신 — 11-19 실측 503/1,239 행이 당일, 나머지는 04-16 소문자 잔재 등)
# 연결 계산 시각 사전 필터의 여유(일). 기사 행 게재 시각이 연결 계산보다 늦을 수 있다(재게재가 옛 기사에 붙는 경우) —
# 11-01~11-19 us 1,843쌍 실측 최대 3일 9시간. 그 두 배 남짓 = 7일. 이 필터가 없으면 종목의 전 기간 연결을 매번 훑는다.
ENTITY_LINK_COMPUTE_SLACK_DAYS = 7
ENTITY_LINK_PERMISSION_SQLSTATE = "42501"

_ENTITY_LINK_COLS = ", ".join("n." + c for c in NEWS_COL_NAMES)
ENTITY_LINK_NEWS_SQL = (
    "WITH linked AS ("
    f"SELECT DISTINCT ON (e.article_id) {_ENTITY_LINK_COLS}, e.method_version, e.match_reason, e.confidence, "
    "e.role AS link_role, e.in_title "
    "FROM news_v2.entities e "
    "JOIN news_v2.article_sources s ON s.article_id = e.article_id AND s.origin = 'news_events' "
    "JOIN external_context.news_events n ON n.id = s.origin_id "
    "WHERE e.entity_id = ? AND e.method_version = ? AND e.role IS DISTINCT FROM 'source' "
    "AND e.computed_at > now() - make_interval(days => ?) "
    "AND n.published_at > now() - make_interval(days => ?) "
    "ORDER BY e.article_id, n.published_at, n.id) "
    "SELECT *, count(*) OVER () AS total_n FROM linked ORDER BY published_at DESC, id LIMIT ?"
)

_el_warn_lock = threading.Lock()
_el_warned = False


def _is_permission_denied(e: BaseException) -> bool:
    return (getattr(e, "sqlstate", None) == ENTITY_LINK_PERMISSION_SQLSTATE
            or "permission denied" in str(e).lower())


def _entity_link_denied(e: BaseException) -> None:
    """권한 미적용 — 프로세스당 경고 1회(성공하면 다시 무장). 조용히 넘기지 않되 호출마다 찍지도 않는다."""
    global _el_warned
    with _el_warn_lock:
        first, _el_warned = not _el_warned, True
    if first:
        logger.warning("entity.sources: symbol news entity links unreadable (%s: %s) — serving legacy symbol tags; "
                       "apply migrations/news_v2_mcp_srv_symbol_news_select.sql (mcp_srv SELECT). Further denials are not logged "
                       "until a read succeeds.", type(e).__name__, str(e).strip().splitlines()[0][:200])


def _entity_link_ok() -> None:
    global _el_warned
    if _el_warned:
        with _el_warn_lock:
            _el_warned = False


def entity_link_universe(market: str) -> FrozenSet[str]:
    """엔티티 연결을 서빙하는 종목 = 이 시장 시그널 유니버스(신선 symbol_master) 중 시가총액 상위 ENTITY_LINK_TOP_N.

    원천 = external_context.fundamentals(market_id 행, 신선 행만 — 04-16 소문자 잔재 행이 상위를 차지한다). 비면 빈 집합.
    """
    mid = MASTER_SIGNAL[market]

    def _q():
        rows = _rows(
            "external_context",
            "SELECT f.symbol FROM external_context.fundamentals f "
            "JOIN external_context.symbol_master m ON m.market_id = f.market_id AND m.symbol = f.symbol "
            " AND m.updated_at > now() - make_interval(days => ?) "
            "WHERE f.market_id = ? AND f.market_cap > 0 AND f.updated_at > now() - make_interval(days => ?) "
            "ORDER BY f.market_cap DESC, f.symbol LIMIT ?",
            (MASTER_FRESH_DAYS, mid, ENTITY_LINK_FUND_FRESH_DAYS, ENTITY_LINK_TOP_N),
        )
        return frozenset(str(r["symbol"]).upper() for r in rows)
    return _cache.get_or_set(("el_scope", market), TTL_LINKS, _q)


def _entity_link_news(market: str, symbol: str, days: int, limit: int) -> Optional[Dict[str, Any]]:
    """연결기 경로. 권한 거부(42501) = None(호출부가 종전 경로로) — 그 밖의 오류는 올린다(섹션 gap)."""
    eid = f"{ENTITY_LINK_MARKETS[market]}:{symbol}"

    def _q():
        try:
            rows = _rows("external_context", ENTITY_LINK_NEWS_SQL,
                         (eid, NEWS_V2_ENTITY_METHOD, int(days) + ENTITY_LINK_COMPUTE_SLACK_DAYS, int(days), int(limit)))
        except Exception as e:
            if not _is_permission_denied(e):
                raise
            _entity_link_denied(e)
            return None
        _entity_link_ok()
        out = []
        for r in rows:
            row = {c: r.get(c) for c in NEWS_COL_NAMES}
            row["link_basis"] = {
                "method": "entity_link", "method_version": r.get("method_version"),
                "match_reason": r.get("match_reason"), "confidence": num(r.get("confidence")),
                "role": r.get("link_role"), "in_title": r.get("in_title"),
            }
            out.append(row)
        total = int(rows[0]["total_n"]) if rows else 0
        return {"total": total, "rows": out,
                "entity_link": {"status": "served", "method_version": NEWS_V2_ENTITY_METHOD,
                                "top_n": ENTITY_LINK_TOP_N}}
    return _cache.get_or_set(("snews_el", market, symbol, days, limit), TTL_NEWS, _q)


def symbol_news(market: str, symbol: str, days: int, limit: int, *, entity_links: bool = False) -> Dict[str, Any]:
    """{total, rows[, entity_link]} — 그 종목의 뉴스(최근 days 일).

    기본 = 수집 파이프라인의 종목 태그(news_events.symbol) ∧ 시장 범위(target_markets — 티커 충돌을 막는다).
    entity_links=True(엔티티 도구만) ∧ ENTITY_LINK_MARKETS = 위 KD4 경로. 그때만 `entity_link` 상태가 붙는다:
      served(연결기 행) · outside_scope(시가총액 상위 N 밖) · ranking_unavailable(순위 원천 빔) · permission_denied(권한 미적용)
    — served 밖은 종전 경로의 결과에 상태만 덧붙인다(캐시된 dict 는 건드리지 않는다).
    """
    if not (entity_links and market in ENTITY_LINK_MARKETS):
        return _legacy_symbol_news(market, symbol, days, limit)
    scope = entity_link_universe(market)
    state: Dict[str, Any] = {"top_n": ENTITY_LINK_TOP_N, "method_version": NEWS_V2_ENTITY_METHOD}
    if not scope:
        state["status"] = "ranking_unavailable"
    elif str(symbol).upper() not in scope:
        state["status"] = "outside_scope"
    else:
        got = _entity_link_news(market, str(symbol).upper(), days, limit)
        if got is not None:
            return got
        state["status"] = "permission_denied"
    out = dict(_legacy_symbol_news(market, symbol, days, limit))
    out["entity_link"] = state
    return out


def _legacy_symbol_news(market: str, symbol: str, days: int, limit: int) -> Dict[str, Any]:
    """{total, rows} — 그 종목으로 태깅된 뉴스. 시장 범위(target_markets)로 티커 충돌을 막는다."""
    mid = MASTER_SIGNAL[market]

    def _q():
        where = ("symbol = ? AND ? = ANY(target_markets) "
                 "AND published_at > now() - make_interval(days => ?)")
        params = (symbol, mid, days)
        total = _rows("external_context",
                      f"SELECT count(*) AS n FROM external_context.news_events WHERE {where}", params)
        rows = _rows("external_context",
                     f"SELECT {_NEWS_COLS} FROM external_context.news_events WHERE {where} "
                     "ORDER BY published_at DESC LIMIT ?", (*params, limit))
        return {"total": int(total[0]["n"]) if total else 0, "rows": rows}
    return _cache.get_or_set(("snews", market, symbol, days, limit), TTL_NEWS, _q)


# [2026-11-13 카나리 #19·#28] 거시 계기 뉴스 피드 행 — id 가 `{category}:{ticker}:…`(external_context/core/macro_news.py).
#   yfinance 검색 키(CL=F 등)를 symbol 에 그대로 넣어 일반 시황 기사(NVDA CEO 퇴진 포함)가 원자재 '종목 태그' 로 보였고,
#   3시장 target_markets 가 붙어 시장 뉴스 상위를 채웠다. 원천 정리는 뉴스 재설계 트랙 — 여기서는 서빙만 바로잡는다.
MACRO_FEED_ID_PREFIXES = ("commodities", "forex", "bonds", "vix", "credit", "liquidity", "inflation")
_MACRO_FEED_SQL = "split_part(id, ':', 1) = ANY(ARRAY['" + "','".join(MACRO_FEED_ID_PREFIXES) + "'])"


def market_news(market: str, hours: int, limit: int) -> Dict[str, Any]:
    mid = MASTER_SIGNAL[market]

    def _q():
        where = "? = ANY(target_markets) AND published_at > now() - make_interval(hours => ?)"
        params = (mid, hours)
        total = _rows("external_context",
                      f"SELECT count(*) AS n FROM external_context.news_events WHERE {where}", params)
        # [2026-11-13 카나리 #28] 거시 계기 피드 행은 같은 창의 다른 기사 뒤로(빼지는 않는다 — 창이 비면 그것뿐이다)
        rows = _rows("external_context",
                     f"SELECT {_NEWS_COLS} FROM external_context.news_events WHERE {where} "
                     f"ORDER BY ({_MACRO_FEED_SQL}) ASC, published_at DESC LIMIT ?", (*params, limit))
        return {"total": int(total[0]["n"]) if total else 0, "rows": rows}
    return _cache.get_or_set(("mnews", market, hours, limit), TTL_NEWS, _q)


def news_tagging_coverage(market: str) -> int:
    """최근 30일 이 시장 시그널 유니버스 종목 중 뉴스 태깅이 1건 이상인 종목 수.

    0 이면 "이 시장 종목은 태깅 파이프라인 대상이 아니다" (gap = data_unavailable, not_linked 아님).
    2026-10-15 실측: kr 308/349 · us 0/503 · coin 0/467.
    """
    mid = MASTER_SIGNAL[market]

    def _q():
        r = _rows(
            "external_context",
            "SELECT count(DISTINCT n.symbol) AS k FROM external_context.news_events n "
            "JOIN external_context.symbol_master m ON m.symbol = n.symbol AND m.market_id = ? "
            " AND m.updated_at > now() - make_interval(days => ?) "
            "WHERE ? = ANY(n.target_markets) AND n.published_at > now() - interval '30 days'",
            (mid, MASTER_FRESH_DAYS, mid),
        )
        return int(r[0]["k"]) if r else 0
    return _cache.get_or_set(("ncov", market), TTL_LINKS, _q)


# ─── 보정 (headline.calibration) ────────────────────────────────────────

def signal_calibration_cell(market: str, interval: str) -> Optional[Dict[str, Any]]:
    """`get_signal_calibration` 과 같은 계산(v1 = raw confidence 버킷 — confidence_calibrated 의 기반)."""
    def _q():
        from felpra_trading_mcp.tools.signal_calibration import _get_signal_calibration
        d = _get_signal_calibration(market_id=market)
        if not isinstance(d, dict) or d.get("error"):
            return None
        m = (d.get("markets") or {}).get(market) or {}
        cell = (m.get("intervals") or {}).get(interval)
        if not cell:
            return None
        return {
            "ece": cell.get("ece"),
            "n": cell.get("n_total"),
            "status": (cell.get("quality") or {}).get("status"),
            "snapshot_day": m.get("snapshot_day"),
        }
    return _cache.get_or_set(("calib", market, interval), TTL_CALIBRATION, _q)


def structure_skill(market: str, interval: str = "1d", days: int = 30) -> Dict[str, Any]:
    """구조 예측 판정(시장 × 인터벌, 최근 days): n · 적중률 · 최빈 클래스 기준선 · skill."""
    schema = STRUCT_SCHEMA[market]

    def _q():
        rows = _rows(
            schema,
            f"SELECT actual_direction, count(*) AS n, sum(is_correct) AS hits FROM {schema}.structure_predictions "
            "WHERE interval = ? AND validated_at IS NOT NULL "
            "  AND validated_at > extract(epoch FROM now() - make_interval(days => ?)) "
            "GROUP BY actual_direction",
            (interval, days),
        )
        n = sum(int(r["n"] or 0) for r in rows)
        hits = sum(int(r["hits"] or 0) for r in rows)
        if n == 0:
            return {"n": 0, "hit_rate": None, "baseline": None, "skill": None}
        base = max(int(r["n"] or 0) for r in rows) / n
        hr = hits / n
        return {"n": n, "hit_rate": round(hr, 3), "baseline": round(base, 3), "skill": round(hr - base, 3)}
    return _cache.get_or_set(("sskill", market, interval, days), TTL_CALIBRATION, _q)


# ─── 거시 → 시장 가설 (influence map) ───────────────────────────────────

def macro_hypotheses(market: str) -> Dict[str, Any]:
    """{cells: {category: cell}, as_of(튜닝 시각), status}. 셀 = get_macro_influence_map 과 같은 계산."""
    def _q():
        # 프로파일 모듈이 이 배포에 없으면(공개 패키지) ImportError 를 그대로 올린다. 아래 경로는 그 실패를
        # 에러 dict 로 감싸 RuntimeError(일시 장애)로 보이게 하므로, 상시 부재를 여기서 먼저 가른다.
        # ⚠️ `import market.global_regime.profiles` 문장으로 쓰지 말 것 — 그 문장은 이 함수 안에 지역 이름 `market`
        #    (패키지 모듈)을 묶어 바깥 인자 `market` 을 가린다. 2026-10-17 e53dadf 이후 시장 3곳 전부
        #    "Invalid market_id=<module 'market'>" 로 실패해 get_market_context upstream 이 비어 있었다(10-18 probe 적발).
        importlib.import_module("market.global_regime.profiles")
        from felpra_trading_mcp.tools.trust_layer import _get_macro_influence_map
        d = _get_macro_influence_map(market)
        if not isinstance(d, dict) or d.get("error"):
            raise RuntimeError(f"macro influence map unavailable: {d.get('reason') if isinstance(d, dict) else d}")
        target = MASTER_SIGNAL[market]
        cells = {cat: v.get(target) for cat, v in (d.get("influence_map") or {}).items() if v.get(target)}
        tun = _rows("market_global",
                    "SELECT category, max(last_backtest) AS t FROM market_global.backtest_tuning "
                    "WHERE target_market = ? GROUP BY category", (target,))
        return {
            "cells": cells,
            "tuned_at": {r["category"]: r["t"] for r in tun},
            "status": (d.get("meta") or {}).get("effective_status"),
        }
    return _cache.get_or_set(("macro_h", market), TTL_LINKS, _q)


def macro_category_members() -> Dict[str, Dict[str, Optional[str]]]:
    """{SYMBOL: {category, name_ko}} — symbol_master 의 거시 카테고리 구성 종목 (HYG → credit 등)."""
    def _q():
        rows = _rows(
            "external_context",
            "SELECT market_id, symbol, name_ko FROM external_context.symbol_master WHERE market_id = ANY(?) "
            "AND updated_at > now() - make_interval(days => ?)",
            (list(MACRO_CATEGORIES), MASTER_FRESH_DAYS),
        )
        return {str(r["symbol"]).upper(): {"category": r["market_id"], "name_ko": _real_name(r["symbol"], r["name_ko"])}
                for r in rows}
    return _cache.get_or_set(("macro_members",), TTL_LINKS, _q)


# ─── 거시 카테고리 (get_macro_context, 2026-10-18 2차 묶음) ──────────────────

MASTER_TO_MARKET = {v: k for k, v in MASTER_SIGNAL.items()}
AH_TO_MARKET = {v: k for k, v in AH_MARKET.items()}

# 뉴스 주제 태그(news_events.macro_categories) → FELPRA 거시 카테고리. 어휘가 다르다(모듈 경계 계약 —
# CLAUDE.md 조용한 사망 ⑤). 뉴스 어휘 = bonds·commodities·equity·forex·general_macro·geopolitics·growth·rates
# (2026-10-18 30일 실측). 정확 일치는 exact, 의미가 겹치는 것은 related 로 표기한다.
#   rates = FOMC·기준금리·CPI·인플레이션 키워드(external_context/core/news_feed.py _macro_category_map) → bonds·inflation 에 related.
#   credit·liquidity·vix·energy 에 해당하는 뉴스 주제 태그는 없다 → 이 카테고리의 뉴스는 gap(data_unavailable).
MACRO_NEWS_TAGS: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "bonds": (("bonds", "exact"), ("rates", "related")),
    "commodities": (("commodities", "exact"),),
    "forex": (("forex", "exact"),),
    "inflation": (("rates", "related"),),
    "credit": (),
    "liquidity": (),
    "vix": (),
    "energy": (),
}


def global_regime_categories() -> Optional[Dict[str, Any]]:
    """{categories: {cat: block}, updated_at} — global_regime_summary.json (거시 카테고리 8종의 정본 목록)."""
    def _build():
        from felpra_trading_mcp.config import GLOBAL_REGIME_SUMMARY_JSON
        if not GLOBAL_REGIME_SUMMARY_JSON.exists():
            return None
        with open(GLOBAL_REGIME_SUMMARY_JSON, "r", encoding="utf-8") as f:
            d = json.load(f)
        return {"categories": d.get("categories") or {}, "updated_at": d.get("updated_at")}
    return _cache.get_or_set(("global_categories",), TTL_STRUCTURE, _build)


def macro_graph_edges(category: str) -> List[Dict[str, Any]]:
    """이 카테고리가 원인 또는 결과인 거시↔거시 lag 상관 행(NaN 포함 원행 — 거르기는 links 에서)."""
    return _cache.get_or_set(("macro_graph", category), TTL_LINKS, lambda: _rows(
        "agent_history",
        "SELECT cause_category, effect_category, lag_days, correlation, sample_size, p_value, computed_at "
        "FROM agent_history.macro_causality_graph WHERE cause_category = ? OR effect_category = ?",
        (category, category),
    ))


def macro_influence_for_category(category: str) -> Dict[str, Any]:
    """{cells: {master_market_id: cell}, tuned_at: {master_market_id: ts}} — get_macro_influence_map 과 같은 계산."""
    def _q():
        from felpra_trading_mcp.tools.trust_layer import _get_macro_influence_map
        d = _get_macro_influence_map(None)
        if not isinstance(d, dict) or d.get("error"):
            raise RuntimeError(f"macro influence map unavailable: {d.get('reason') if isinstance(d, dict) else d}")
        cells = (d.get("influence_map") or {}).get(category) or {}
        tun = _rows("market_global",
                    "SELECT target_market, max(last_backtest) AS t FROM market_global.backtest_tuning "
                    "WHERE category = ? GROUP BY target_market", (category,))
        return {"cells": cells, "tuned_at": {r["target_market"]: r["t"] for r in tun}}
    return _cache.get_or_set(("macro_infl", category), TTL_LINKS, _q)


def cross_layer_for_macro(category: str) -> List[Dict[str, Any]]:
    """이 거시 카테고리의 구성 종목이 앞서는 종목 링크(전 시장). follow_market 은 행마다 다르다."""
    return _cache.get_or_set(("cl_macro", category), TTL_LINKS, lambda: _rows(
        "agent_history",
        f"SELECT follow_market, {_CL_COLS} FROM agent_history.cross_layer_links "
        "WHERE lead_layer = 'macro' AND lead_category = ?",
        (category,),
    ))


def macro_news(tags: List[str], hours: int, limit: int) -> Dict[str, Any]:
    """주제 태그가 붙은 뉴스. ⚠️ jsonb `?|` 연산자는 `?` 자리표시자 변환과 충돌한다 → jsonb_exists_any()."""
    tags = sorted(set(tags))
    if not tags:
        return {"total": 0, "rows": []}

    def _q():
        where = ("jsonb_typeof(macro_categories) = 'array' AND jsonb_exists_any(macro_categories, ?::text[]) "
                 "AND published_at > now() - make_interval(hours => ?)")
        params = (tags, hours)
        total = _rows("external_context",
                      f"SELECT count(*) AS n FROM external_context.news_events WHERE {where}", params)
        rows = _rows("external_context",
                     f"SELECT {_NEWS_COLS}, macro_categories FROM external_context.news_events WHERE {where} "
                     "ORDER BY published_at DESC LIMIT ?", (*params, limit))
        return {"total": int(total[0]["n"]) if total else 0, "rows": rows}
    return _cache.get_or_set(("macro_news", tuple(tags), hours, limit), TTL_NEWS, _q)


# ─── 뉴스 (get_news_context) ────────────────────────────────────────────

_NEWS_FULL_COLS = _NEWS_COLS + ", target_markets, macro_categories, cluster_id, macro_event_id"
NEWS_KEYWORD_MIN = 2
NEWS_KEYWORD_MAX = 60


def news_by_id(news_id: str) -> Optional[Dict[str, Any]]:
    def _q():
        rows = _rows("external_context",
                     f"SELECT {_NEWS_FULL_COLS} FROM external_context.news_events WHERE id = ?", (news_id,))
        return rows[0] if rows else None
    return _cache.get_or_set(("news_id", news_id), TTL_NEWS, _q)


def news_cluster(cluster_id: str) -> Optional[Dict[str, Any]]:
    def _q():
        rows = _rows("external_context",
                     "SELECT cluster_id, representative_news_id, event_count, first_published_at, last_published_at, "
                     "updated_at FROM external_context.news_clusters WHERE cluster_id = ?", (cluster_id,))
        return rows[0] if rows else None
    return _cache.get_or_set(("news_cluster", cluster_id), TTL_NEWS, _q)


def _like_pattern(keyword: str) -> str:
    """ILIKE 패턴 — 입력의 와일드카드(%·_)와 이스케이프 문자를 글자 그대로 만든다(사용자 입력이 패턴이 되지 않게)."""
    bs = chr(92)  # 백슬래시 — 셸·문자열 이스케이프를 거치며 개수가 바뀌는 사고를 막으려고 리터럴로 쓰지 않는다
    k = keyword.replace(bs, bs + bs).replace("%", bs + "%").replace("_", bs + "_")
    return f"%{k}%"


def news_keyword(keyword: str, days: int, limit: int) -> Dict[str, Any]:
    """{agg: [{k, v, n, last_at}], rows} — 제목(원문·영문)에 키워드가 든 뉴스의 태그 집계 + 최신 행.

    비용 실측(2026-10-18, 실제 SQL): 7일 창 인덱스 스캔 67~171ms, 버퍼 약 2만(캐시). 창 상한 14일.
    """
    pat = _like_pattern(keyword)
    # [2026-11-19 카나리 11-18 D2 · KD3] 영문 키워드는 단어 경계 — 'apple' 이 "Warsh grapples…" 에 걸렸다(7.5일 25건 중
    #   grapple 9). 규칙의 단일 원천 = external_context.core.keyword_match(contains_term: 소유격·복수 허용, 앞뒤 영숫자 금지).
    #   PG `~*` 가 같은 패턴 문자열(lookbehind 포함)을 받는다(9문장 대조 일치 · \m/\y 는 결과가 달라 쓰지 않는다).
    #   ILIKE 는 값싼 사전 필터로 남기고, 한글은 종전 부분 문자열.
    from felpra_trading_mcp.external_context.core.keyword_match import _is_ascii, _pattern
    _kw = keyword.strip().lower()
    word_rx = _pattern(_kw).pattern if _kw and _is_ascii(_kw) else None

    def _q():
        esc = "ESCAPE '" + chr(92) + "'"  # SQL: ESCAPE '\' (standard_conforming_strings=on 이라 백슬래시 1개가 글자 그대로)
        where = ("published_at > now() - make_interval(days => ?) "
                 f"AND (title ILIKE ? {esc} OR title_en ILIKE ? {esc})")
        params = (days, pat, pat)
        if word_rx:
            where += " AND (coalesce(title, '') ~* ? OR coalesce(title_en, '') ~* ?)"
            params = params + (word_rx, word_rx)
        agg = _rows(
            "external_context",
            "WITH m AS MATERIALIZED (SELECT id, symbol, target_markets, macro_categories, published_at, source "
            f"  FROM external_context.news_events WHERE {where}) "
            "SELECT 'total' AS k, NULL::text AS v, count(*) AS n, max(published_at) AS last_at FROM m "
            "UNION ALL SELECT 'market', t, count(*), max(m.published_at) FROM m, unnest(m.target_markets) t GROUP BY t "
            "UNION ALL SELECT 'symbol', m.symbol || '|' || coalesce(m.target_markets[1], ''), count(*), "
            "  max(m.published_at) FROM m WHERE coalesce(m.symbol, '') NOT IN ('', 'GLOBAL', 'GLOBAL_NEWS') "
            # [2026-11-13 카나리 #19] 거시 계기 피드의 조회 키(CL=F 등)는 종목 태그가 아니다 — 'feed' 로 따로 센다
            f"  AND NOT ({_MACRO_FEED_SQL.replace('id', 'm.id', 1)}) GROUP BY 2 "
            "UNION ALL SELECT 'feed', m.symbol, count(*), max(m.published_at) FROM m "
            f"  WHERE {_MACRO_FEED_SQL.replace('id', 'm.id', 1)} GROUP BY 2 "
            "UNION ALL SELECT 'tag', t, count(*), max(m.published_at) FROM m, jsonb_array_elements_text("
            "  CASE WHEN jsonb_typeof(m.macro_categories) = 'array' THEN m.macro_categories ELSE '[]'::jsonb END) t "
            "  GROUP BY t",
            params,
        )
        rows = _rows("external_context",
                     f"SELECT {_NEWS_FULL_COLS} FROM external_context.news_events WHERE {where} "
                     "ORDER BY published_at DESC LIMIT ?", (*params, limit))
        return {"agg": agg, "rows": rows}
    return _cache.get_or_set(("news_kw", keyword.lower(), days, limit), TTL_NEWS, _q)
