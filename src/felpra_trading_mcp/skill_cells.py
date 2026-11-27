# -*- coding: utf-8 -*-
"""[2026-10-19 카나리 후속 M-14] 시그널 실력 셀 — (시장 × 인터벌 × 레짐) 별 24h 적중의 기준선 대비 우위.

사용자 승인 Q8(b): **점수는 숨기지 않고 실력 상태를 표기**하며, 재서술 위험이 가장 큰 **순위·"주목" 목록만**
`skill_proven` 셀로 제한한다. 진단(`diag_mcp_canary_followup_phase0_2026_10_19.md` §3-4): 30일 셀 거의 전부가
기준선 이하였다 — 원안(점수 숨김)이면 점수가 사실상 전부 사라진다.

정의 (제안서 §2-8):
  - 표본: market_{m}.signal_predictions, 최근 30일(`SKILL_WINDOW_DAYS`), predicted_direction ∈ {UP, DOWN},
    is_correct_24h ∈ {0,1}, actual_change_pct_24h 있음. 이 조건으로 **먼저 거른 뒤** (symbol, interval, 30분 창) 당
    최신 1행 — 같은 판정을 공유하는 사이클 중복 행 보정. [2026-11-10 정정] score 스냅샷 `_DEDUP_CTE`
    (mcps/ledger_integrity.py)와 v2 대표 행(mcps/judge24_v2.py)은 순서가 반대(창 최신 행 먼저, 그다음 판정)라 같은 규칙이
    아니다 — 창의 최신 행이 미판정·탈락이면 여기서는 앞선 판정 행이 대신 들어간다(11-09 실측 combined 셀 창의 8~13%,
    ai_brain/main_pc_tasks/report_signal_skill_auc_brier_2026_11_09.md §3-1). 공개 셀 정의라 순서는 바꾸지 않는다 —
    통일은 v2 전환(W0-a A6 판정 뒤) 몫.
  - 적중 = is_correct_24h. 기준선 = 셀 안 실제 부호(actual_change_pct_24h > 0)의 **다수 클래스** 비율
    ("항상 더 흔한 쪽을 찍는" 적중률). 우위 = 적중률 − 기준선.
  - 유의성 = **일자 클러스터 부트스트랩** 단측 95% — 날짜를 복원 추출해 (적중률 − 기준선) 을 다시 계산,
    5% 분위가 0 초과면 유의. 하루 안의 행들은 같은 시장 움직임을 공유하므로 행 단위 검정은 표본을 과대평가한다.
  - 최소 표본: n ≥ 200 이고 서로 다른 날짜 ≥ 15 (첫접촉 D15 와 같은 값). 미달 = insufficient_sample.
  - 상태: skill_proven / no_skill / insufficient_sample. 레짐 합계 셀은 regime='*'.

계산 = `mcps/ledger_integrity.py` 일일 스레드가 하루 1회(UTC 일자) `snapshot_skill_cells()` 로
`mcp_analytics.signal_skill_cells_daily` 에 동결 저장. 읽기 = `cell_status()`(1h 캐시). 엔진·매매는 읽지 않는다.

[2026-11-04 W0-a] v2 정의 병행 — 같은 셀·같은 판정(assess)을 24h 재판정 v2 원장(`mcp_analytics.signal_24h_judgment_v2`,
mcps/judge24_v2.py)에서 집계해 `signal_skill_cells_daily_v2`(skill_def='24h_v2')에 따로 동결한다. 표본 = outcome ∈ {'1','0'}
(대표 행이라 창 중복 보정이 이미 돼 있다), 적중 = '1', 상승 = change_pct > 0. 창 = D+7 패스를 마친 마지막 날까지 30일(그 뒤 날짜는
D+2 정착분만 있어 편향 — `_V2_LAST_COMPLETE_SQL`), 단 v2 원장 첫 날짜 이후로 자른다. 같은 창의 legacy 셀(skill_def='legacy_24h')을
함께 동결해 A6 이 정의 차이만 비교하게 한다. 읽기(`cell_status`)는 병행 14일(A6) 동안 legacy
그대로 — 전환은 판정 뒤 별도 결정. 별도 표인 이유 = mcps/tools/system_card.py 가 기존 표를 skill_def 구분 없이 직접 읽는다.
"""
from __future__ import annotations

import calendar
import logging
import os
import random
import threading
import time
from datetime import timedelta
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

# [2026-11-19 카나리 11-18 D4 · KD7] 자리표시 지표 행(인터벌 confidence_at_signal 0.45 · 같은 사이클 combined)을 대표 고르기
#   **앞**에서 뺀다 — mcps/placeholder_rows.py. {ph_lower} = 그 식별 조인의 시각 하한(창 하한과 같은 값).
from felpra_trading_mcp.placeholder_rows import PLACEHOLDER_CONFIDENCE as _PHC, combined_ids_cte as _ph_cte  # noqa: E402

_LEGACY_DAY_SQL = """
WITH """ + _ph_cte("{ph_lower}") + """,
dedup AS (
    SELECT DISTINCT ON (symbol, "interval", FLOOR(timestamp / 1800.0))
           "interval", COALESCE(NULLIF(regime, ''), 'unknown') AS regime, timestamp,
           is_correct_24h, actual_change_pct_24h
      FROM signal_predictions
     WHERE {window}
       AND predicted_direction IN ('UP', 'DOWN')
       AND is_correct_24h IN (0, 1)
       AND actual_change_pct_24h IS NOT NULL
       AND confidence_at_signal IS DISTINCT FROM """ + str(_PHC) + """
       AND NOT EXISTS (SELECT 1 FROM ph_c x_ph WHERE x_ph.id = signal_predictions.id)
     ORDER BY symbol, "interval", FLOOR(timestamp / 1800.0), timestamp DESC, id DESC
)
SELECT "interval", regime,
       to_char(to_timestamp(timestamp) AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS d,
       COUNT(*) AS n, SUM(is_correct_24h) AS hits,
       SUM(CASE WHEN actual_change_pct_24h > 0 THEN 1 ELSE 0 END) AS ups
  FROM dedup GROUP BY 1, 2, 3
"""
_DAY_SQL = _LEGACY_DAY_SQL.replace("{window}", "timestamp > {lower}").replace("{ph_lower}", "{lower}")
# A6 대조용 — v2 셀과 같은 [lo, hi) 창의 legacy 셀(같은 스냅샷 일자에 기간 차이가 섞이지 않게, 리뷰 지적 11-04)
_DAY_SQL_WINDOW = (_LEGACY_DAY_SQL.replace("{window}", "timestamp >= {lo} AND timestamp < {hi}")
                   .replace("{ph_lower}", "{lo}"))
LEGACY_SKILL_DEF = "legacy_24h"

V2_SKILL_DEF = "24h_v2"   # = mcps/judge24_v2.JUDGE_VERSION (import 하지 않는다 — 읽기 경로가 판정기 모듈을 끌어오지 않게)
V2_SNAPSHOT_AFTER_HOUR_UTC = 3
_V2_DAY_SQL = """
SELECT "interval", COALESCE(NULLIF(regime, ''), 'unknown') AS regime,
       to_char(to_timestamp(ts) AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS d,
       COUNT(*) AS n, SUM(CASE WHEN outcome = '1' THEN 1 ELSE 0 END) AS hits,
       SUM(CASE WHEN change_pct > 0 THEN 1 ELSE 0 END) AS ups
  FROM signal_24h_judgment_v2
 WHERE market_id = %s AND judge_version = %s AND ts >= %s AND ts < %s AND outcome IN ('1', '0')
 GROUP BY 1, 2, 3
"""
# 창 끝 = D+7 패스를 마친 마지막 신호 날짜의 다음 자정. 그 뒤 날짜는 D+2 에 정착 봉이 있던 행만 들어 있어(늦은 봉·무캔들 행은
# D+7 까지 없다) 탈락이 손실 쪽에 쏠리는 W0-a 가설과 같은 방향의 선택 편향이 남는다 — 그래서 셀에 넣지 않는다(리뷰 지적 11-04).
_V2_LAST_COMPLETE_SQL = ("SELECT max(day) AS d FROM signal_24h_judgment_v2_runs "
                         "WHERE market_id = %s AND judge_version = %s AND pass = 7")
# 창 시작 = max(창 끝 − 30일, v2 원장 첫 날짜) — 발효 뒤 첫 30일에 legacy 만 30일치를 세면 A6 이 기간 차이를 재게 된다
_V2_FIRST_DAY_SQL = "SELECT min(day) AS d FROM signal_24h_judgment_v2_runs WHERE market_id = %s AND judge_version = %s"
_V2_GAP_LOGGED: set = set()
# 창 안 D+7 을 마친 날 수 — 창 길이보다 적으면 결손(D+2 정착분만 있는 날 또는 runs 가 아예 없는 날). 판정기는 신호가 없는 날
# (주말 등)에도 runs 행을 남기므로 창 [첫 날, 마지막 완료일] 안은 전부 D+7 기록이 있어야 한다. 결손이 있으면 v2 쪽엔 그날이
# 비거나 편향되는데 legacy 대조는 그날을 그대로 세어 A6 에 기간 차이가 섞인다 — 그날 셀을 동결하지 않는다
_V2_COMPLETE_DAYS_SQL = ("SELECT count(DISTINCT day) AS n FROM signal_24h_judgment_v2_runs "
                         "WHERE market_id = %s AND judge_version = %s AND pass = 7 AND day >= %s AND day < %s")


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
    return cells_from_rows(conn.execute(_DAY_SQL.format(lower=int(lower_ts))).fetchall())


def cells_from_rows(rows) -> List[Dict[str, Any]]:
    """(interval, regime, d, n, hits, ups) 일자 행 → 셀 목록. legacy·v2 공통."""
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
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    from felpra_trading_mcp.ledger_integrity import _open_ledger_rw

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
    finally:
        ledger.close()
    try:
        snapshot_skill_cells_v2()
    except Exception:
        logger.exception("[skill] v2 skill cell snapshot failed")   # legacy 스냅샷은 이미 커밋됐다 — v2 실패가 그것을 되돌리지 않는다
    return n_ins


def _legacy_cells_window(schema: str, lo: int, hi: int) -> List[Dict[str, Any]]:
    """legacy 정의(signal_predictions.is_correct_24h)의 셀을 v2 와 같은 [lo, hi) 창으로 — A6 대조용."""
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    conn = open_schema_connection(schema, readonly=True)
    try:
        conn.execute(f"SET statement_timeout = '{os.environ.get('CALIB_SNAPSHOT_STMT_TIMEOUT', '120s')}'")
        return cells_from_rows(conn.execute(_DAY_SQL_WINDOW.format(lo=int(lo), hi=int(hi))).fetchall())
    finally:
        try:
            conn.execute("SET statement_timeout = DEFAULT")
        except Exception:
            pass  # 원복 실패는 conn.close 가 세션을 정리 — 명시적 무해 삼킴
        conn.close()


def snapshot_skill_cells_v2() -> int:
    """v2 원장 셀 + 같은 창의 legacy 셀 — 하루 1회(UTC) signal_skill_cells_daily_v2 에 동결(W0-a 병행).
    A6(|edge_v2 − edge_legacy| ≤ 0.03)는 같은 (day, market, interval, regime) 의 두 skill_def 행을 비교한다 — 창이 같다. 반환 = INSERT 행 수."""
    from felpra_trading_mcp.ledger_integrity import _open_ledger_rw

    if os.environ.get("JUDGE24_V2_DISABLED", "0") == "1":
        return 0   # 판정기 킬스위치와 같은 env — 판정이 멈추면 정체된 창의 v2 셀을 매일 다시 동결하지 않는다
    if time.gmtime().tm_hour < V2_SNAPSHOT_AFTER_HOUR_UTC:
        return 0   # 그날 D+7 패스(02:00 UTC 이후)가 끝난 뒤 동결 — 앞 시간에 찍으면 하루 짧은 창이 그날 셀로 고정된다
    today = time.strftime("%Y-%m-%d", time.gmtime())
    ledger = _open_ledger_rw()
    n_ins = 0
    try:
        for market_id, schema in _MARKETS.items():
            exists = ledger.execute(
                "SELECT 1 FROM signal_skill_cells_daily_v2 WHERE day = %s AND market_id = %s LIMIT 1",
                (today, market_id),
            ).fetchone()
            last = ledger.execute(_V2_LAST_COMPLETE_SQL, (market_id, V2_SKILL_DEF)).fetchone()
            first = ledger.execute(_V2_FIRST_DAY_SQL, (market_id, V2_SKILL_DEF)).fetchone()
            ledger.commit()
            if exists or last is None or last["d"] is None:
                continue   # 오늘 이미 동결했거나, D+7 을 마친 날이 아직 없다(발효 첫 주)
            hi_day = last["d"] + timedelta(days=1)
            lo_day = max(hi_day - timedelta(days=SKILL_WINDOW_DAYS), first["d"])
            window_days = (hi_day - lo_day).days
            gap = window_days - int(ledger.execute(_V2_COMPLETE_DAYS_SQL, (market_id, V2_SKILL_DEF, lo_day, hi_day)).fetchone()["n"])
            ledger.commit()
            if gap:
                if (market_id, lo_day, hi_day) not in _V2_GAP_LOGGED:   # 창이 같은 동안 1회 — 매시간 같은 ERROR 를 쌓지 않는다
                    _V2_GAP_LOGGED.add((market_id, lo_day, hi_day))
                    logger.error("[skill] v2 셀 %s: 창 [%s, %s) 안 %d일이 D+7 기록 없음(D+2 정착분만 있거나 판정 누락) — 셀을 동결하지 않는다(백필 필요)",
                                 market_id, lo_day, hi_day, gap)
                continue
            hi = int(calendar.timegm(hi_day.timetuple()))
            lo = int(calendar.timegm(lo_day.timetuple()))
            rows = ledger.execute(_V2_DAY_SQL, (market_id, V2_SKILL_DEF, lo, hi)).fetchall()
            ledger.commit()
            if not rows:
                continue   # v2 원장이 아직 비었다(발효 직후) — 빈 셀을 동결하지 않는다
            try:
                legacy = _legacy_cells_window(schema, lo, hi)
            except Exception:
                logger.exception("[skill] legacy aligned cells failed: %s — v2 셀도 오늘은 동결하지 않는다(짝 없이 남기지 않게)", market_id)
                continue
            window_end = time.strftime("%Y-%m-%d", time.gmtime(hi))
            now = int(time.time())
            for skill_def, cells in ((V2_SKILL_DEF, cells_from_rows(rows)), (LEGACY_SKILL_DEF, legacy)):
                for c in cells:
                    ledger.execute(
                        "INSERT INTO signal_skill_cells_daily_v2 "
                        "(day, market_id, \"interval\", regime, skill_def, n, hits, ups, days, hit_rate, baseline, baseline_kind, "
                        " edge, edge_ci_low, status, window_days, window_end, snapshot_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                        (today, market_id, c["interval"], c["regime"], skill_def, c["n"], c["hits"], c["ups"], c["days"],
                         c["hit_rate"], c["baseline"], BASELINE_KIND, c["edge"], c["edge_ci_low"], c["status"],
                         window_days, window_end, now),
                    )
                    n_ins += 1
            ledger.commit()
        if n_ins:
            logger.info("[skill] v2 skill cell snapshot %s: %d rows", today, n_ins)
        return n_ins
    finally:
        ledger.close()


# ── 읽기 (MCP 응답 경로) ───────────────────────────────────────────────────
_CACHE: Dict[str, Any] = {"at": 0.0, "cells": None, "day": None}  # 실패 시 cells=None 을 10분 캐시
_LOCK = threading.Lock()
_TTL = 3600.0


def _load() -> Tuple[Optional[str], Dict[Tuple[str, str, str], Dict[str, Any]]]:
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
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
