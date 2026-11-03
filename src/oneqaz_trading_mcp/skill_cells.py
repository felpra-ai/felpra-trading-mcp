# -*- coding: utf-8 -*-
"""[2026-10-19 카나리 후속 M-14] 시그널 실력 셀 — (시장 × 인터벌 × 레짐) 별 24h 적중의 기준선 대비 우위.

사용자 승인 Q8(b): **점수는 숨기지 않고 실력 상태를 표기**하며, 재서술 위험이 가장 큰 **순위·"주목" 목록만**
`skill_proven` 셀로 제한한다. 진단(`diag_mcp_canary_followup_phase0_2026_10_19.md` §3-4): 30일 셀 거의 전부가
기준선 이하였다 — 원안(점수 숨김)이면 점수가 사실상 전부 사라진다.

정의 (제안서 §2-8):
  - 표본: market_{m}.signal_predictions, 최근 30일(`SKILL_WINDOW_DAYS`), predicted_direction ∈ {UP, DOWN},
    is_correct_24h ∈ {0,1}, actual_change_pct_24h 있음. (symbol, interval, 30분 창) 당 최신 1행 — 같은 판정을 공유하는
    사이클 중복 행 보정(score 스냅샷 `_DEDUP_CTE` 와 같은 규칙).
  - 적중 = is_correct_24h. 기준선 = 셀 안 실제 부호(actual_change_pct_24h > 0)의 **다수 클래스** 비율
    ("항상 더 흔한 쪽을 찍는" 적중률). 우위 = 적중률 − 기준선.
  - 유의성 = **일자 클러스터 부트스트랩** 단측 95% — 날짜를 복원 추출해 (적중률 − 기준선) 을 다시 계산,
    5% 분위가 0 초과면 유의. 하루 안의 행들은 같은 시장 움직임을 공유하므로 행 단위 검정은 표본을 과대평가한다.
  - 최소 표본: n ≥ 200 이고 서로 다른 날짜 ≥ 15 (첫접촉 D15 와 같은 값). 미달 = insufficient_sample.
  - 상태: skill_proven / no_skill / insufficient_sample. 레짐 합계 셀은 regime='*'.

계산 = `mcps/ledger_integrity.py` 일일 스레드가 하루 1회(UTC 일자) `snapshot_skill_cells()` 로
`mcp_analytics.signal_skill_cells_daily` 에 동결 저장. 읽기 = `cell_status()`(1h 캐시). 엔진·매매는 읽지 않는다.
"""
from __future__ import annotations

import logging
import os
import random
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("MarketMCP")

SKILL_WINDOW_DAYS = int(os.environ.get("SKILL_WINDOW_DAYS", "30"))
MIN_N = 200
MIN_DAYS = 15
BOOTSTRAP_B = 2000
ALPHA = 0.05
BASELINE_KIND = "majority_class_of_realized_24h_sign"

_MARKETS = {"crypto": "market_coin", "kr_stock": "market_kr", "us_stock": "market_us"}

STATUS_NOTE = (
    "skill.status compares the 24h hit rate of this (market, interval, regime) cell over the last "
    f"{SKILL_WINDOW_DAYS} days with a majority-class baseline (always calling the more common realized "
    "direction), using a day-clustered bootstrap (one-sided 95%). skill_proven = the hit rate beats the baseline "
    f"significantly with n >= {MIN_N} and >= {MIN_DAYS} distinct days; no_skill = it does not; insufficient_sample "
    "= too few judged signals. Scores are still shown; score rankings list only skill_proven cells."
)

_DAY_SQL = """
WITH dedup AS (
    SELECT DISTINCT ON (symbol, "interval", FLOOR(timestamp / 1800.0))
           "interval", COALESCE(NULLIF(regime, ''), 'unknown') AS regime, timestamp,
           is_correct_24h, actual_change_pct_24h
      FROM signal_predictions
     WHERE timestamp > {lower}
       AND predicted_direction IN ('UP', 'DOWN')
       AND is_correct_24h IN (0, 1)
       AND actual_change_pct_24h IS NOT NULL
     ORDER BY symbol, "interval", FLOOR(timestamp / 1800.0), timestamp DESC, id DESC
)
SELECT "interval", regime,
       to_char(to_timestamp(timestamp) AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS d,
       COUNT(*) AS n, SUM(is_correct_24h) AS hits,
       SUM(CASE WHEN actual_change_pct_24h > 0 THEN 1 ELSE 0 END) AS ups
  FROM dedup GROUP BY 1, 2, 3
"""


def _rate_edge(days: List[Tuple[int, int, int]]) -> Tuple[float, float, float]:
    n = sum(d[0] for d in days)
    hits = sum(d[1] for d in days)
    ups = sum(d[2] for d in days)
    hit = hits / n
    up = ups / n
    base = max(up, 1.0 - up)
    return hit, base, hit - base


def assess(days: List[Tuple[int, int, int]], seed: str = "") -> Dict[str, Any]:
    """일자별 (n, hits, ups) → 셀 지표·상태. 결정론(시드 = 셀 키)."""
    n = sum(d[0] for d in days)
    g = sum(1 for d in days if d[0] > 0)
    out: Dict[str, Any] = {"n": n, "days": g, "hits": sum(d[1] for d in days), "ups": sum(d[2] for d in days)}
    if n == 0:
        out.update(status="insufficient_sample", hit_rate=None, baseline=None, edge=None, edge_ci_low=None)
        return out
    hit, base, edge = _rate_edge(days)
    out.update(hit_rate=round(hit, 4), baseline=round(base, 4), edge=round(edge, 4))
    if n < MIN_N or g < MIN_DAYS:
        out.update(status="insufficient_sample", edge_ci_low=None)
        return out
    rng = random.Random(f"skill:{seed}")
    k = len(days)
    stats = []
    for _ in range(BOOTSTRAP_B):
        sample = [days[rng.randrange(k)] for _ in range(k)]
        if sum(d[0] for d in sample) == 0:
            continue
        stats.append(_rate_edge(sample)[2])
    stats.sort()
    lo = stats[int(ALPHA * len(stats))] if stats else None
    out["edge_ci_low"] = round(lo, 4) if lo is not None else None
    out["status"] = "skill_proven" if (lo is not None and lo > 0) else "no_skill"
    return out


def compute_market(conn, lower_ts: int) -> List[Dict[str, Any]]:
    """한 시장 스키마 연결 → 셀 목록 (interval × regime + interval × '*')."""
    rows = conn.execute(_DAY_SQL.format(lower=int(lower_ts))).fetchall()
    by_cell: Dict[Tuple[str, str], Dict[str, List[int]]] = {}
    for r in rows:
        r = dict(r) if not isinstance(r, dict) else r
        iv, rg, d = str(r["interval"]), str(r["regime"]), str(r["d"])
        n, hits, ups = int(r["n"]), int(r["hits"] or 0), int(r["ups"] or 0)
        for key in ((iv, rg), (iv, "*")):
            acc = by_cell.setdefault(key, {})
            cur = acc.setdefault(d, [0, 0, 0])
            cur[0] += n
            cur[1] += hits
            cur[2] += ups
    cells = []
    for (iv, rg), per_day in sorted(by_cell.items()):
        days = [tuple(v) for _, v in sorted(per_day.items())]
        a = assess(days, seed=f"{iv}|{rg}")
        cells.append({"interval": iv, "regime": rg, **a})
    return cells


def snapshot_skill_cells() -> int:
    """하루 1회(UTC) 동결 저장 — ledger_integrity 일일 스레드가 부른다. 반환 = INSERT 행 수."""
    from oneqaz_trading_mcp.shared.db.compat import open_schema_connection
    from oneqaz_trading_mcp.ledger_integrity import _open_ledger_rw

    today = time.strftime("%Y-%m-%d", time.gmtime())
    lower = int(time.time()) - SKILL_WINDOW_DAYS * 86400
    ledger = _open_ledger_rw()
    n_ins = 0
    try:
        for market_id, schema in _MARKETS.items():
            exists = ledger.execute(
                "SELECT 1 FROM signal_skill_cells_daily WHERE day = ? AND market_id = ? LIMIT 1",
                (today, market_id),
            ).fetchone()
            ledger.commit()  # 집계 동안 무트랜잭션 idle (idle_in_tx 60s 가드 — 다른 스냅샷과 같은 이유)
            if exists:
                continue
            try:
                conn = open_schema_connection(schema, readonly=True)
            except Exception:
                logger.exception("[skill] %s open failed", schema)
                continue
            try:
                conn.execute(f"SET statement_timeout = '{os.environ.get('CALIB_SNAPSHOT_STMT_TIMEOUT', '120s')}'")
                cells = compute_market(conn, lower)
            except Exception:
                logger.exception("[skill] aggregate failed: %s", market_id)
                continue
            finally:
                try:
                    conn.execute("SET statement_timeout = DEFAULT")
                except Exception:
                    pass  # 원복 실패는 conn.close 가 세션을 정리 — 명시적 무해 삼킴
                conn.close()
            now = int(time.time())
            for c in cells:
                ledger.execute(
                    "INSERT OR IGNORE INTO signal_skill_cells_daily "
                    "(day, market_id, \"interval\", regime, n, hits, ups, days, hit_rate, baseline, baseline_kind, "
                    " edge, edge_ci_low, status, window_days, snapshot_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (today, market_id, c["interval"], c["regime"], c["n"], c["hits"], c["ups"], c["days"],
                     c["hit_rate"], c["baseline"], BASELINE_KIND, c["edge"], c["edge_ci_low"], c["status"],
                     SKILL_WINDOW_DAYS, now),
                )
                n_ins += 1
            ledger.commit()
        if n_ins:
            logger.info("[skill] skill cell snapshot %s: %d rows", today, n_ins)
        return n_ins
    finally:
        ledger.close()


# ── 읽기 (MCP 응답 경로) ───────────────────────────────────────────────────
_CACHE: Dict[str, Any] = {"at": 0.0, "cells": None, "day": None}  # 실패 시 cells=None 을 10분 캐시
_LOCK = threading.Lock()
_TTL = 3600.0


def _load() -> Tuple[Optional[str], Dict[Tuple[str, str, str], Dict[str, Any]]]:
    from oneqaz_trading_mcp.shared.db.compat import open_schema_connection
    conn = open_schema_connection("mcp_analytics", readonly=True)
    try:
        latest = conn.execute(
            "SELECT market_id, MAX(day) AS d FROM signal_skill_cells_daily GROUP BY market_id"
        ).fetchall()
        out: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        day = None
        for r in latest:
            r = dict(r) if not isinstance(r, dict) else r
            day = max(day or r["d"], r["d"])
            for c in conn.execute(
                "SELECT \"interval\", regime, n, days, hit_rate, baseline, edge, edge_ci_low, status, window_days "
                "FROM signal_skill_cells_daily WHERE market_id = ? AND day = ?", (r["market_id"], r["d"])
            ).fetchall():
                c = dict(c) if not isinstance(c, dict) else c
                out[(r["market_id"], str(c["interval"]), str(c["regime"]))] = {**c, "day": r["d"]}
        return day, out
    finally:
        conn.close()


def _cells() -> Optional[Dict[Tuple[str, str, str], Dict[str, Any]]]:
    # DB 무접속 정적 테스트(mcp_preflight)용 스위치 — 표 없음과 같게(unknown) 동작한다. 운영 compose 엔 두지 않는다.
    if os.environ.get("MCP_SKILL_CELLS_DISABLED") == "1":
        return None
    now = time.time()
    with _LOCK:
        # 실패(None)도 TTL 동안 캐시한다 — 표가 없을 때 행마다 재조회·경고하지 않도록(실패 재시도 = 다음 TTL)
        if _CACHE["at"] and now - _CACHE["at"] < (_TTL if _CACHE["cells"] is not None else 600.0):
            return _CACHE["cells"]
    try:
        day, cells = _load()
    except Exception:
        # 표가 아직 없거나(마이그레이션 전) 조회 실패 — 실력 미상으로 둔다(지어내지 않음). 경고는 남긴다.
        logger.warning("[skill] skill cell table unavailable", exc_info=True)
        cells, day = None, None
    with _LOCK:
        _CACHE.update(at=now, cells=cells, day=day)
    return cells


def cell_status(market: str, interval: Optional[str], regime: Optional[str] = None) -> Dict[str, Any]:
    """행 표기용 skill 블록. 표가 없으면 status='unknown'."""
    cells = _cells()
    m = "crypto" if market in ("coin", "crypto") else market
    iv = interval or "combined"
    if cells is None:
        return {"status": "unknown", "reason": "skill cell table not available"}
    c = None
    if regime:
        c = cells.get((m, iv, str(regime)))
    if c is None:
        c = cells.get((m, iv, "*"))
        if c is not None:
            c = {**c, "regime": "*"}
    if c is None:
        return {"status": "insufficient_sample", "cell": {"market": m, "interval": iv, "regime": regime or "*"},
                "reason": "no judged signals for this cell in the window"}
    return {
        "status": c["status"], "hit_rate": c["hit_rate"], "baseline": c["baseline"], "edge": c["edge"],
        "edge_ci_low": c["edge_ci_low"], "n": c["n"], "days": c["days"], "window_days": c["window_days"],
        "cell": {"market": m, "interval": iv, "regime": c.get("regime", regime)}, "as_of_day": c["day"],
    }


def is_proven(market: str, interval: Optional[str], regime: Optional[str] = None) -> bool:
    return cell_status(market, interval, regime).get("status") == "skill_proven"


def distribution() -> Dict[str, Dict[str, int]]:
    """시장별 상태 분포(레짐 셀만 — '*' 합계 셀 제외). 표가 없으면 {}."""
    cells = _cells() or {}
    out: Dict[str, Dict[str, int]] = {}
    for (m, _iv, rg), c in cells.items():
        if rg == "*":
            continue
        d = out.setdefault(m, {"skill_proven": 0, "no_skill": 0, "insufficient_sample": 0})
        d[c["status"]] = d.get(c["status"], 0) + 1
    return out
