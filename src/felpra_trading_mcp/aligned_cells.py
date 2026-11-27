# -*- coding: utf-8 -*-
"""[2026-11-04 WO-3] 정렬 판정 셀 + confidence_v2 coverage 곡선 — 시그널 실력의 두 번째 기준(외부 응답 전용 집계).

정본 설계 = docs/workorders/WO-3/01_design.md §1 (2026-11-04 사용자 승인). 판정 원천 = WO-1 정렬 판정
(`market_{m}.signal_predictions.is_correct_aligned` · 규칙 표 `market_{m}.signal_judgment_rules`, al-v1).

무엇을 내나
  - 셀(시장 × 인터벌, 레짐 합계만) — 적중률 · 다수 클래스 기준선 max(r, 1−r) · **호출 분포 매칭 기준선**
    q·r + (1−q)(1−r) (q = UP 호출 비율, r = 실현 상승 비율) · 두 우위와 그 일자 클러스터 부트스트랩 단측 5% 하한.
    status = skill_proven ⇔ edge_matched_ci_low > 0 (status_basis = "edge_matched"). edge(다수 클래스)는 같이 내되 판정에 쓰지 않는다.
  - coverage 곡선 — confidence_v2 의 **하루 안 순위**(UTC 일 × 인터벌, `cume_dist() DESC`)로 상위 q 만 남긴 점의 같은 통계.
    동점은 쪼개지 않는다(동점 블록 통째로 들어가거나 빠진다) → coverage_actual ≤ q. 품질 5종(§1-3 표).

표본 = mcps/skill_cells.py `_DAY_SQL` 과 같은 규칙(UP/DOWN · 판정 ∈ {0,1} · 변동 있음 · (symbol, interval, 30분 창) 최신 1행)
  + `aligned_rule_version` = 규칙 표의 활성 버전(effective_from 최대). 창 = 지난 SKILL_WINDOW_DAYS(30)일, 백필분 포함.
  + [2026-11-24] 정착 일만(`UNSETTLED_MAX_SHARE` 주석 · `settle_split`) — 창 안 구멍이 있으면 셀·곡선 상태를 거둔다(`gate_cell`·`gate_curve`).
통계 = scripts/diagnostics/signal_aligned_cells.py `cell_stats`·`bootstrap_lows` 와 같은 식(그 스크립트는 WO-1 산출물이라
  고치지 않는다 — 같은 픽스처·같은 시드에서 두 구현이 같은 값을 내는지 tests/validation/test_wo3_aligned_cells.py 가 고정한다).
문턱 = skill_cells 의 MIN_N(200) · MIN_DAYS(15) · BOOTSTRAP_B(2000) · ALPHA(0.05) 재사용(새 숫자 0). 곡선 단조성 허용오차 =
  보정 품질 가드 `_MONO_TOL`(0.05) 재사용.

계산 = mcps/ledger_integrity.py 일일 스레드가 하루 1회(UTC) `snapshot_aligned_cells()`·`snapshot_coverage_curves()` 로
  `mcp_analytics.signal_aligned_cells_daily` · `signal_coverage_daily` 에 동결. 읽기 = `aligned_block()`·`coverage_curves()`(1h 캐시).
엔진·매매·학습은 읽지 않는다. 게이팅(`skill.status`)은 여전히 24h 셀(skill_cells)이다 — 원천 전환은 W0-a 판정 뒤 별도 결정(§1-4).

⚠️ confidence_v2 는 signals 에서 (symbol, interval, timestamp) 로 붙인다 — 봉 안에서 신호 뒤에 덮어써질 수 있다(시점 값 아님,
   F-2). 응답 `source_limit` 에 적는다. signals PK 에 source_type 이 있으나 인터벌마다 한 종류뿐이라(15m·30m·5m·1d·240m = quant,
   combined = hybrid, 11-04 실측) 조인이 행을 늘리지 않는다 — 기존 v2 보정 스냅샷 조인과 같다.
"""
from __future__ import annotations

import logging
import os
import random
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from felpra_trading_mcp.skill_cells import ALPHA, BOOTSTRAP_B, MIN_DAYS, MIN_N, SKILL_WINDOW_DAYS

logger = logging.getLogger("MarketMCP")

STATUS_BASIS = "edge_matched"
SIGNAL_SELECTION = "deterministic"
COVERAGE_QS: Tuple[float, ...] = (0.1, 0.2, 0.5, 1.0)
DEGENERATE_SHARE = 0.95          # 하루 최빈값 비중 — get_signal_calibration `_DEGENERATE_SHARE` 와 같은 값
LEVELS_MAX_COVERAGE = 0.6        # insufficient_levels: coverage_actual ∈ (0, 0.6] 점이 2개 미만
MONO_TOL = 0.05                  # get_signal_calibration `_MONO_TOL` 재사용
DEDUP_WINDOW_SEC = 1800
_MARKETS = {"crypto": "market_coin", "kr_stock": "market_kr", "us_stock": "market_us"}
# [2026-11-24 정착 일 규칙 — ai_brain/main_pc_tasks/diag_us_aligned_judgment_gap_2026_11_23.md §6 P3, 사용자 "P3 … 11-25 전에 넣어줘"]
#   (UTC 일, 인터벌)은 판정과 무관한 30분 대표 UP/DOWN 호출 중 활성 규칙으로 아직 판정되지 않은 비율이 이 값 이하일 때만 셀에 들어간다.
#   = coach_loop/claims.py UNSETTLED_MAX_SHARE(같은 값 — mcps 는 coach_loop 를 import 하지 않는다, 시험이 대조한다).
#   정착 안 된 날이 마지막 정착 일보다 앞에 있으면(창 안 구멍) 셀은 상태·비율 없이 나간다(insufficient_sample · status_reason
#   unsettled_days). 마지막 정착 일 뒤의 정착 안 된 날(꼬리 — 지평이 아직 안 지난 최근 세션)은 빼기만 한다.
#   까닭: 11-23 us 셀은 30일 창 20 거래일 중 백필 구멍을 뺀 15일로 skill_proven 이 됐고, 매 스냅숏이 마지막 세션의 부분 판정
#   하루(장 초반 신호만)를 얼렸다.
UNSETTLED_MAX_SHARE = 0.05

# 하루 집계 = (n, hits, ups, upcalls)
Day = Tuple[int, int, int, int]


# ── 정착 일 (DB 0) ────────────────────────────────────────────────────────────
def settle_split(cov: Dict[str, Tuple[int, int]]) -> Tuple[set, List[str], List[str]]:
    """하루별 (대표 호출 수, 미판정 수) → (정착 일 집합, 구멍 날 목록, 꼬리 날 목록).

    정착 = 미판정 / 호출 ≤ UNSETTLED_MAX_SHARE. 구멍 = 정착 안 됐고 마지막 정착 일보다 앞. 꼬리 = 정착 안 됐고 그 뒤(정착 일이
    하나도 없으면 전부 꼬리 — 규칙이 막 바뀐 첫날처럼 아직 아무것도 판정되지 않은 경우).
    """
    settled = {d for d, (calls, unj) in cov.items() if calls > 0 and unj / calls <= UNSETTLED_MAX_SHARE}
    last = max(settled) if settled else None
    unsettled = sorted(d for d in cov if d not in settled)
    gap = [d for d in unsettled if last is not None and d < last]
    tail = [d for d in unsettled if last is None or d > last]
    return settled, gap, tail


# ── 통계 (WO-1 스크립트와 같은 식) ─────────────────────────────────────────────
def cell_stats(days: Sequence[Day]) -> Dict[str, float]:
    """일 집계 묶음 → 셀 지표. = scripts/diagnostics/signal_aligned_cells.py::cell_stats."""
    n = sum(d[0] for d in days)
    if n <= 0:
        raise ValueError("빈 셀")
    hit = sum(d[1] for d in days) / n
    r = sum(d[2] for d in days) / n
    q = sum(d[3] for d in days) / n
    base_maj = max(r, 1.0 - r)
    base_m = q * r + (1.0 - q) * (1.0 - r)
    return {
        "n": n, "days": len(days), "q_up": q, "r_up": r, "hit": hit,
        "baseline_majority": base_maj, "baseline_matched": base_m,
        "edge": hit - base_maj, "edge_matched": hit - base_m,
    }


def bootstrap_lows(days: Sequence[Day], seed: str, b: int = BOOTSTRAP_B,
                   alpha: float = ALPHA) -> Tuple[float, float]:
    """일자 클러스터 부트스트랩 단측 하한 (edge, edge_matched). = WO-1 스크립트 bootstrap_lows."""
    rnd = random.Random(seed)
    es: List[float] = []
    ems: List[float] = []
    k = len(days)
    for _ in range(b):
        s = [days[rnd.randrange(k)] for _ in range(k)]
        st = cell_stats(s)
        es.append(st["edge"])
        ems.append(st["edge_matched"])
    es.sort()
    ems.sort()
    i = int(alpha * b)
    return es[i], ems[i]


def _r4(v: Optional[float]) -> Optional[float]:
    return round(float(v), 4) if v is not None else None


def assess(days: Sequence[Day], seed: str) -> Dict[str, Any]:
    """일자별 (n, hits, ups, upcalls) → 셀 행. 점추정은 항상 낸다(저장용 — 가리기는 읽기 쪽), 하한은 문턱을 넘을 때만."""
    days = [d for d in days if d[0] > 0]
    n = sum(d[0] for d in days)
    out: Dict[str, Any] = {
        "n": n, "days": len(days), "hits": sum(d[1] for d in days), "ups": sum(d[2] for d in days),
        "upcalls": sum(d[3] for d in days),
        "hit_rate": None, "baseline_majority": None, "baseline_matched": None, "edge": None, "edge_matched": None,
        "edge_ci_low": None, "edge_matched_ci_low": None, "status": "insufficient_sample",
    }
    if n == 0:
        return out
    st = cell_stats(days)
    out.update(hit_rate=_r4(st["hit"]), baseline_majority=_r4(st["baseline_majority"]),
               baseline_matched=_r4(st["baseline_matched"]), edge=_r4(st["edge"]),
               edge_matched=_r4(st["edge_matched"]))
    if n < MIN_N or len(days) < MIN_DAYS:
        return out
    lo_e, lo_em = bootstrap_lows(days, seed=seed)
    out.update(edge_ci_low=_r4(lo_e), edge_matched_ci_low=_r4(lo_em),
               status="skill_proven" if lo_em > 0 else "no_skill")
    return out


def enough(n: Optional[int], days: Optional[int]) -> bool:
    return int(n or 0) >= MIN_N and int(days or 0) >= MIN_DAYS


# ── coverage 곡선 ────────────────────────────────────────────────────────────
def curve_quality(points: Sequence[Dict[str, Any]], day_levels: Sequence[Tuple[int, float]]) -> Dict[str, Any]:
    """점 목록(q 오름차순, coverage_actual·n·days·edge_matched 포함) + 일자별 (단계 수, 최빈값 비중) → 품질.

    처음 걸리는 것 하나: degenerate → insufficient_levels → insufficient_sample → non_monotone → ok (§1-3 표).
    """
    lv = sorted(int(x[0]) for x in day_levels)
    ts = sorted(float(x[1]) for x in day_levels)
    q_out: Dict[str, Any] = {
        "levels_median": (lv[len(lv) // 2] if lv else None),
        "top_value_share_median": (round(ts[len(ts) // 2], 4) if ts else None),
        "degenerate_days": sum(1 for x in day_levels if float(x[1]) >= DEGENERATE_SHARE),
        "window_days_with_data": len(day_levels),
    }
    if not day_levels:
        return {"status": "insufficient_sample", **q_out, "note": "no judged signal joined to a confidence_v2 value"}
    if q_out["degenerate_days"] * 2 >= len(day_levels):
        return {"status": "degenerate", **q_out,
                "note": (f"On at least half of the days one confidence_v2 value holds >= {DEGENERATE_SHARE:.0%} of the "
                         "signals, so the score carries no within-day ranking here; no curve is shown.")}
    # 서로 다른 coverage 값으로 센다 — q 0.1·0.2 가 같은 동점 블록에서 멈추면 같은 표본이라 점 하나다(11-04 kr 30m 0.0186 ×3 실측)
    partial = {round(float(p.get("coverage_actual") or 0.0), 6) for p in points
               if 0.0 < float(p.get("coverage_actual") or 0.0) <= LEVELS_MAX_COVERAGE}
    if len(partial) < 2:
        return {"status": "insufficient_levels", **q_out,
                "note": (f"Fewer than two distinct coverage levels between 0 and {LEVELS_MAX_COVERAGE:.0%} of the "
                         "signals: the within-day confidence_v2 steps are too coarse to draw a curve; no curve is shown.")}
    full = next((p for p in points if float(p["q"]) == 1.0), None)
    if full is None or not enough(full.get("n"), full.get("days")):
        return {"status": "insufficient_sample", **q_out,
                "note": f"The whole cell (q = 1.0) has fewer than {MIN_N} judged signals or {MIN_DAYS} days."}
    rated = [p for p in points if int(p.get("n") or 0) >= MIN_N and p.get("edge_matched") is not None]
    rated.sort(key=lambda p: float(p["q"]))
    worst = max((float(rated[j]["edge_matched"]) - float(rated[i]["edge_matched"])
                 for i in range(len(rated)) for j in range(i + 1, len(rated))), default=0.0)
    if worst > MONO_TOL:
        return {"status": "non_monotone", **q_out, "max_drop": round(worst, 4),
                "note": (f"A narrower (higher-confidence) point's edge_matched is more than {MONO_TOL:.2f} below a "
                         f"wider one (points with n >= {MIN_N}): confidence_v2 does not rank skill reliably here.")}
    return {"status": "ok", **q_out}


def curve_from_values(value_rows: Iterable[Dict[str, Any]], seed: str) -> Dict[str, Any]:
    """(d, cv2, n, hits, ups, upcalls) 행(한 셀) → {points, quality, n_scored, n_without_score}.

    하루 안 순위 = cume_dist() DESC 와 같다: 값 v 의 누적 비율 = (그날 confidence_v2 ≥ v 인 행 수) / 그날 점수 있는 행 수.
    누적 비율 ≤ q 인 값의 행만 그 점에 넣는다 — 동점 블록은 통째로 들어가거나 빠진다(쪼개지 않는다).
    cv2 = None 행은 곡선에서 빼고 n_without_score 로 센다. coverage_actual = 점 n / 점수 있는 행 수(창 전체).
    """
    per_day: Dict[str, Dict[float, List[int]]] = {}
    n_none = 0
    for r in value_rows:
        n = int(r["n"])
        if r.get("cv2") is None:
            n_none += n
            continue
        cur = per_day.setdefault(str(r["d"]), {}).setdefault(float(r["cv2"]), [0, 0, 0, 0])
        cur[0] += n
        cur[1] += int(r["hits"] or 0)
        cur[2] += int(r["ups"] or 0)
        cur[3] += int(r["upcalls"] or 0)
    per_q: Dict[float, Dict[str, List[int]]] = {q: {} for q in COVERAGE_QS}
    day_levels: List[Tuple[int, float]] = []
    total = 0
    for d, vals in sorted(per_day.items()):
        day_n = sum(v[0] for v in vals.values())
        if day_n <= 0:
            continue
        total += day_n
        day_levels.append((len(vals), max(v[0] for v in vals.values()) / day_n))
        cum = 0
        for _cv, agg in sorted(vals.items(), key=lambda kv: kv[0], reverse=True):
            cum += agg[0]
            cd = cum / day_n
            for q in COVERAGE_QS:
                if cd <= q + 1e-9:
                    acc = per_q[q].setdefault(d, [0, 0, 0, 0])
                    for i in range(4):
                        acc[i] += agg[i]
    pts: List[Dict[str, Any]] = []
    for q in COVERAGE_QS:
        days = [tuple(v) for _, v in sorted(per_q[q].items())]
        a = assess(days, seed=f"{seed}|q{q}")
        pts.append({"q": q, "coverage_actual": (round(a["n"] / total, 4) if total else None), **a})
    return {"points": pts, "quality": curve_quality(pts, day_levels), "n_scored": total, "n_without_score": n_none}


# ── SQL ──────────────────────────────────────────────────────────────────────
_ACTIVE_RULE_SQL = """
SELECT rule_version, max(effective_from) AS effective_from, max(backfill_from) AS backfill_from
  FROM signal_judgment_rules GROUP BY 1 ORDER BY 2 DESC LIMIT 1
"""
_RULES_SQL = """
SELECT "interval", horizon_bars, bar_sec, price_interval, effective_from, backfill_from, signal_selection
  FROM signal_judgment_rules WHERE rule_version = %s ORDER BY 1
"""
# [2026-11-19 카나리 11-18 D4 · KD7] 자리표시 지표 행을 대표 고르기 앞에서 뺀다(mcps/placeholder_rows.py) — 11-25 첫 공개분부터 깨끗하게
from felpra_trading_mcp.placeholder_rows import PLACEHOLDER_CONFIDENCE as _PHC, combined_ids_cte as _ph_cte  # noqa: E402

_DEDUP_CTE = _ph_cte("%(lower)s") + f""",
dedup AS (
    SELECT DISTINCT ON (symbol, "interval", FLOOR("timestamp" / {DEDUP_WINDOW_SEC}.0))
           symbol, "interval", "timestamp" AS ts, predicted_direction AS dir,
           is_correct_aligned AS ic, actual_change_pct_aligned AS chg
      FROM signal_predictions
     WHERE "timestamp" > %(lower)s
       AND predicted_direction IN ('UP', 'DOWN')
       AND is_correct_aligned IN (0, 1)
       AND actual_change_pct_aligned IS NOT NULL
       AND aligned_rule_version = %(rule)s
       AND confidence_at_signal IS DISTINCT FROM {_PHC}
       AND NOT EXISTS (SELECT 1 FROM ph_c x_ph WHERE x_ph.id = signal_predictions.id)
     ORDER BY symbol, "interval", FLOOR("timestamp" / {DEDUP_WINDOW_SEC}.0), "timestamp" DESC, id DESC
)"""
_CELL_DAY_SQL = f"""
WITH {_DEDUP_CTE}
SELECT "interval", to_char(to_timestamp(ts) AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS d,
       count(*) AS n, sum(ic) AS hits,
       sum(CASE WHEN chg > 0 THEN 1 ELSE 0 END) AS ups,
       sum(CASE WHEN dir = 'UP' THEN 1 ELSE 0 END) AS upcalls
  FROM dedup GROUP BY 1, 2
"""
# (인터벌, UTC 일, confidence_v2 값) 별 집계 — 순위·동점 처리는 파이썬(`curve_from_values`)이 한다(DB 무접속 시험 가능).
#   LEFT JOIN: 점수가 없는 판정 행(confidence_v2 NULL — 11-04 kr 실측 15m 2.7% · 1d 24%)도 세어 곡선에서 빠진 수를 낸다.
#   signals 하한을 ON 에 둬 하이퍼테이블 청크 가지치기를 유지한다(기존 v2 보정 조인과 같은 양쪽 하한).
_COVERAGE_VALUE_SQL = f"""
WITH {_DEDUP_CTE}
SELECT d."interval", to_char(to_timestamp(d.ts) AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS d, s.confidence_v2 AS cv2,
       count(*) AS n, sum(d.ic) AS hits,
       sum(CASE WHEN d.chg > 0 THEN 1 ELSE 0 END) AS ups,
       sum(CASE WHEN d.dir = 'UP' THEN 1 ELSE 0 END) AS upcalls
  FROM dedup d
  LEFT JOIN signals s ON s.symbol = d.symbol AND s."interval" = d."interval" AND s."timestamp" = d.ts
                     AND s."timestamp" > %(lower)s
 GROUP BY 1, 2, 3
"""
# 정착 일 판정 재료 — (인터벌, UTC 일) 별 판정과 무관한 30분 대표 UP/DOWN 호출 수와 그중 활성 규칙 미판정 수.
#   대표 고르기 = coach_loop/cells.py coverage_sql 과 같은 뜻(판정 조건이 대표 고르기 앞에 없다). 다른 규칙으로 판정된 행은
#   미판정으로 센다(규칙을 바꾸면 다시 판정될 때까지 정착 안 됨). 자리표시 combined 제외는 `id NOT IN (SELECT id FROM ph_c)`
#   (해시 하위 계획 — NOT EXISTS 는 CTE 행 수를 1로 짐작해 중첩 루프가 된다, coach_loop/cells.py 머리말 11-23 실측).
_SETTLE_DAY_SQL = "WITH " + _ph_cte("%(lower)s") + f""",
rep AS (
    SELECT DISTINCT ON (symbol, "interval", FLOOR("timestamp" / {DEDUP_WINDOW_SEC}.0))
           "interval", "timestamp" AS ts, is_correct_aligned AS ic, aligned_rule_version AS rv
      FROM signal_predictions
     WHERE "timestamp" > %(lower)s
       AND predicted_direction IN ('UP', 'DOWN')
       AND confidence_at_signal IS DISTINCT FROM {_PHC}
       AND id NOT IN (SELECT id FROM ph_c)
     ORDER BY symbol, "interval", FLOOR("timestamp" / {DEDUP_WINDOW_SEC}.0), "timestamp" DESC, id DESC
)
SELECT "interval", to_char(to_timestamp(ts) AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS d,
       count(*) AS calls,
       sum(CASE WHEN ic IS NULL OR rv IS DISTINCT FROM %(rule)s THEN 1 ELSE 0 END) AS unjudged
  FROM rep GROUP BY 1, 2
"""


def _open_market(schema: str):
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    conn = open_schema_connection(schema, readonly=True)
    conn.execute(f"SET statement_timeout = '{os.environ.get('CALIB_SNAPSHOT_STMT_TIMEOUT', '300s')}'")
    return conn


def _close_market(conn) -> None:
    try:
        conn.execute("SET statement_timeout = DEFAULT")
    except Exception:
        pass  # 원복 실패는 conn.close 가 세션을 정리 — 명시적 무해 삼킴(skill_cells 와 같은 이유)
    conn.close()


def _rows(conn, sql: str, params: Any) -> List[Dict[str, Any]]:
    return [dict(r) if not isinstance(r, dict) else r for r in conn.execute(sql, params).fetchall()]


def active_rule(conn) -> Optional[Dict[str, Any]]:
    """시장 연결 → 활성 정렬 규칙(effective_from 최대) {rule_version, effective_from, backfill_from}. 표가 없으면 None."""
    rows = _rows(conn, _ACTIVE_RULE_SQL, None)
    return rows[0] if rows else None


def settle_days(conn, lower_ts: int, rule_version: str) -> Dict[str, Dict[str, Tuple[int, int]]]:
    """한 시장 → {interval: {UTC 일: (대표 호출 수, 미판정 수)}}."""
    out: Dict[str, Dict[str, Tuple[int, int]]] = {}
    for r in _rows(conn, _SETTLE_DAY_SQL, {"lower": int(lower_ts), "rule": rule_version}):
        out.setdefault(str(r["interval"]), {})[str(r["d"])] = (int(r["calls"]), int(r["unjudged"] or 0))
    return out


def gate_cell(a: Dict[str, Any], gap: Sequence[str]) -> Dict[str, Any]:
    """창 안 구멍이 있으면 상태·하한을 거둔다(점추정은 저장용으로 남긴다 — 가리기는 읽기 쪽). assess 결과를 고쳐 돌려준다."""
    if gap and a.get("status") in ("skill_proven", "no_skill"):
        a = {**a, "status": "insufficient_sample", "edge_ci_low": None, "edge_matched_ci_low": None}
    return a


def compute_cells(conn, lower_ts: int, rule_version: str, market_id: str) -> List[Dict[str, Any]]:
    """한 시장 → 인터벌 셀 목록. 정착 일만 넣고, 창 안 구멍이 있으면 상태를 거둔다(UNSETTLED_MAX_SHARE 주석)."""
    per: Dict[str, Dict[str, List[int]]] = {}
    for r in _rows(conn, _CELL_DAY_SQL, {"lower": int(lower_ts), "rule": rule_version}):
        cur = per.setdefault(str(r["interval"]), {}).setdefault(str(r["d"]), [0, 0, 0, 0])
        cur[0] += int(r["n"])
        cur[1] += int(r["hits"] or 0)
        cur[2] += int(r["ups"] or 0)
        cur[3] += int(r["upcalls"] or 0)
    cov = settle_days(conn, lower_ts, rule_version)
    cells = []
    for iv, by_day in sorted(per.items()):
        settled, gap, tail = settle_split(cov.get(iv, {}))
        days = [tuple(v) for d, v in sorted(by_day.items()) if d in settled]
        a = gate_cell(assess(days, seed=f"aligned:{market_id}:{iv}"), gap)
        if gap or tail:
            logger.info("[aligned] %s %s: settled %d · gap %s · tail %s", market_id, iv, len(settled), gap, tail)
        cells.append({"interval": iv, **a})
    return cells


def gate_curve(curve: Dict[str, Any], gap: Sequence[str]) -> Dict[str, Any]:
    """창 안 구멍이 있으면 곡선 품질을 insufficient_sample 로(읽기 쪽이 점 비율을 가린다). 점을 숨기는 두 상태는 그대로."""
    q = curve.get("quality") or {}
    if gap and q.get("status") in ("ok", "non_monotone"):
        curve = {**curve, "quality": {**q, "status": "insufficient_sample",
                                      "note": "The window has unsettled days before the latest settled day."}}
    return curve


def compute_coverage(conn, lower_ts: int, rule_version: str, market_id: str) -> List[Dict[str, Any]]:
    """한 시장 → 인터벌별 {interval, points, quality}. 셀과 같은 정착 일 규칙."""
    by_iv: Dict[str, List[Dict[str, Any]]] = {}
    for r in _rows(conn, _COVERAGE_VALUE_SQL, {"lower": int(lower_ts), "rule": rule_version}):
        by_iv.setdefault(str(r["interval"]), []).append(r)
    cov = settle_days(conn, lower_ts, rule_version)
    out = []
    for iv, rows in sorted(by_iv.items()):
        settled, gap, _tail = settle_split(cov.get(iv, {}))
        kept = [r for r in rows if str(r["d"]) in settled]
        out.append({"interval": iv, **gate_curve(curve_from_values(kept, seed=f"coverage:{market_id}:{iv}"), gap)})
    return out


# ── 스냅샷 (일일 스레드) ──────────────────────────────────────────────────────
def _today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


_MISSING_LOGGED: set = set()


def _table_ready(ledger, table: str) -> bool:
    """마이그레이션 전(표 없음)이면 False — 매시간 예외 로그를 쌓지 않고 1회만 알린다(다른 세션의 재시작으로 코드가 먼저
    발효될 수 있다: 작업 트리 bind mount). 표가 생기면 다음 시간부터 스냅샷이 돈다."""
    row = ledger.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (f"mcp_analytics.{table}",)).fetchone()
    ledger.commit()
    ok = bool(row["ok"] if isinstance(row, dict) else row[0])
    if not ok and table not in _MISSING_LOGGED:
        _MISSING_LOGGED.add(table)
        logger.info("[aligned] mcp_analytics.%s 없음 — migrations/mcp_analytics_wo3_split_metrics.sql 적용 전, 스냅샷 건너뜀",
                    table)
    return ok


def _already(ledger, table: str, day: str, market_id: str) -> bool:
    row = ledger.execute(f"SELECT 1 FROM {table} WHERE day = %s AND market_id = %s LIMIT 1", (day, market_id)).fetchone()
    ledger.commit()  # 집계 동안 무트랜잭션 idle (idle_in_tx 60s 가드 — 다른 스냅샷과 같은 이유)
    return row is not None


def snapshot_aligned_cells() -> int:
    """하루 1회(UTC) 정렬 셀 동결 — (day, market_id) 단위 멱등(실패 시장은 다음 시간에 재시도). 반환 = INSERT 행 수."""
    from felpra_trading_mcp.ledger_integrity import _open_ledger_rw

    today = _today()
    lower = int(time.time()) - SKILL_WINDOW_DAYS * 86400
    ledger = _open_ledger_rw()
    n_ins = 0
    try:
        if not _table_ready(ledger, "signal_aligned_cells_daily"):
            return 0
        for market_id, schema in _MARKETS.items():
            if _already(ledger, "signal_aligned_cells_daily", today, market_id):
                continue
            try:
                conn = _open_market(schema)
            except Exception:
                logger.exception("[aligned] %s open failed", schema)
                continue
            try:
                rule = active_rule(conn)
                cells = compute_cells(conn, lower, rule["rule_version"], market_id) if rule else []
            except Exception:
                logger.exception("[aligned] cell aggregate failed: %s", market_id)
                continue
            finally:
                _close_market(conn)
            if not cells:
                continue   # 규칙 표가 없거나 판정 행이 아직 없다 — 빈 셀을 동결하지 않는다
            now = int(time.time())
            for c in cells:
                ledger.execute(
                    "INSERT INTO signal_aligned_cells_daily "
                    "(day, market_id, \"interval\", rule_version, n, days, hits, ups, upcalls, hit_rate, baseline_majority, "
                    " baseline_matched, edge, edge_matched, edge_ci_low, edge_matched_ci_low, status, status_basis, "
                    " window_days, snapshot_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING",
                    (today, market_id, c["interval"], rule["rule_version"], c["n"], c["days"], c["hits"], c["ups"],
                     c["upcalls"], c["hit_rate"], c["baseline_majority"], c["baseline_matched"], c["edge"],
                     c["edge_matched"], c["edge_ci_low"], c["edge_matched_ci_low"], c["status"], STATUS_BASIS,
                     SKILL_WINDOW_DAYS, now),
                )
                n_ins += 1
            ledger.commit()
        if n_ins:
            logger.info("[aligned] aligned cell snapshot %s: %d rows", today, n_ins)
        return n_ins
    finally:
        ledger.close()


def snapshot_coverage_curves() -> int:
    """하루 1회(UTC) coverage 곡선 동결 — 셀당 점 4행. 반환 = INSERT 행 수."""
    from felpra_trading_mcp.ledger_integrity import _open_ledger_rw

    today = _today()
    lower = int(time.time()) - SKILL_WINDOW_DAYS * 86400
    ledger = _open_ledger_rw()
    n_ins = 0
    try:
        if not _table_ready(ledger, "signal_coverage_daily"):
            return 0
        for market_id, schema in _MARKETS.items():
            if _already(ledger, "signal_coverage_daily", today, market_id):
                continue
            try:
                conn = _open_market(schema)
            except Exception:
                logger.exception("[aligned] %s open failed", schema)
                continue
            try:
                rule = active_rule(conn)
                curves = compute_coverage(conn, lower, rule["rule_version"], market_id) if rule else []
            except Exception:
                logger.exception("[aligned] coverage aggregate failed: %s", market_id)
                continue
            finally:
                _close_market(conn)
            if not curves:
                continue
            now = int(time.time())
            for cv in curves:
                ql = cv["quality"]
                for p in cv["points"]:
                    ledger.execute(
                        "INSERT INTO signal_coverage_daily "
                        "(day, market_id, \"interval\", rule_version, q, coverage_actual, n, days, hits, ups, upcalls, "
                        " hit_rate, baseline_matched, edge_matched, edge_matched_ci_low, levels_median, "
                        " top_value_share_median, degenerate_days, quality_status, n_scored, n_without_score, "
                        " window_days, snapshot_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                        "%s, %s) ON CONFLICT DO NOTHING",
                        (today, market_id, cv["interval"], rule["rule_version"], p["q"], p["coverage_actual"], p["n"],
                         p["days"], p["hits"], p["ups"], p["upcalls"], p["hit_rate"], p["baseline_matched"],
                         p["edge_matched"], p["edge_matched_ci_low"], ql.get("levels_median"),
                         ql.get("top_value_share_median"), ql.get("degenerate_days"), ql["status"],
                         cv["n_scored"], cv["n_without_score"], SKILL_WINDOW_DAYS, now),
                    )
                    n_ins += 1
            ledger.commit()
        if n_ins:
            logger.info("[aligned] coverage curve snapshot %s: %d rows", today, n_ins)
        return n_ins
    finally:
        ledger.close()


# ── 읽기 (MCP 응답 경로, 1h 캐시) ──────────────────────────────────────────────
_TTL = 3600.0
_FAIL_TTL = 600.0
_LOCK = threading.Lock()
_CACHE: Dict[str, Dict[str, Any]] = {}


def _cached(key: str, loader):
    # DB 무접속 정적 테스트(mcp_preflight)용 스위치 — 표 없음과 같게 동작한다(skill_cells 와 같은 env). 운영 compose 엔 두지 않는다.
    if os.environ.get("MCP_SKILL_CELLS_DISABLED") == "1":
        return None
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit["at"] < (_TTL if hit["val"] is not None else _FAIL_TTL):
            return hit["val"]
    try:
        val = loader()
    except Exception:
        # 표가 아직 없거나(마이그레이션 전) 조회 실패 — 미상으로 둔다(지어내지 않음). 경고는 남긴다.
        logger.warning("[aligned] %s unavailable", key, exc_info=True)
        val = None
    with _LOCK:
        _CACHE[key] = {"at": now, "val": val}
    return val


def _iso(ts: Optional[int]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _load_rules() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for market_id, schema in _MARKETS.items():
        from felpra_trading_mcp.shared.db.compat import open_schema_connection
        conn = open_schema_connection(schema, readonly=True)
        try:
            rule = active_rule(conn)
            if not rule:
                continue
            rows = _rows(conn, _RULES_SQL, (rule["rule_version"],))
        finally:
            conn.close()
        out[market_id] = {
            "rule_version": rule["rule_version"],
            "cutover_at": _iso(rule["effective_from"]),
            "backfill_from": _iso(rule["backfill_from"]),
            "judgment_horizon": {str(r["interval"]): {"bars": int(r["horizon_bars"]), "bar_sec": int(r["bar_sec"]),
                                                      "price_interval": r["price_interval"]} for r in rows},
            "signal_selection": sorted({str(r["signal_selection"]) for r in rows}) or [SIGNAL_SELECTION],
        }
    return out


def rules() -> Optional[Dict[str, Any]]:
    return _cached("rules", _load_rules)


def _load_cells() -> Dict[str, Any]:
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    conn = open_schema_connection("mcp_analytics", readonly=True)
    try:
        latest = _rows(conn, "SELECT market_id, max(day) AS d FROM signal_aligned_cells_daily GROUP BY 1", None)
        cells = []
        for r in latest:
            cells.extend(_rows(conn, (
                "SELECT market_id, \"interval\", rule_version, n, days, hit_rate, baseline_majority, baseline_matched, "
                "edge, edge_matched, edge_ci_low, edge_matched_ci_low, status, status_basis, window_days, day "
                "FROM signal_aligned_cells_daily WHERE market_id = %s AND day = %s ORDER BY \"interval\""),
                (r["market_id"], r["d"])))
        return {"days": {r["market_id"]: r["d"] for r in latest}, "cells": cells}
    finally:
        conn.close()


def _load_coverage() -> Dict[str, Any]:
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    conn = open_schema_connection("mcp_analytics", readonly=True)
    try:
        latest = _rows(conn, "SELECT market_id, max(day) AS d FROM signal_coverage_daily GROUP BY 1", None)
        rows = []
        for r in latest:
            rows.extend(_rows(conn, (
                "SELECT market_id, \"interval\", rule_version, q, coverage_actual, n, days, hit_rate, baseline_matched, "
                "edge_matched, edge_matched_ci_low, levels_median, top_value_share_median, degenerate_days, "
                "quality_status, n_scored, n_without_score, window_days, day "
                "FROM signal_coverage_daily WHERE market_id = %s AND day = %s "
                "ORDER BY \"interval\", q"), (r["market_id"], r["d"])))
        return {"days": {r["market_id"]: r["d"] for r in latest}, "rows": rows}
    finally:
        conn.close()


_CELL_RATE_KEYS = ("hit_rate", "baseline_majority", "baseline_matched", "edge", "edge_matched", "edge_ci_low",
                   "edge_matched_ci_low")
_POINT_RATE_KEYS = ("hit_rate", "baseline_matched", "edge_matched", "edge_matched_ci_low")


def masked_cell(r: Dict[str, Any]) -> Dict[str, Any]:
    """저장 행 → 응답 셀. 문턱 미달이면 비율은 null, n·days 는 숫자로 남긴다(signal_24h 와 같은 가리기).

    문턱을 넘는데 저장 상태가 insufficient_sample 이면 창 안 구멍으로 거둔 셀이다(gate_cell) — 같이 가리고 status_reason 에 적는다.
    """
    sized = enough(r.get("n"), r.get("days"))
    ok = sized and r.get("status") != "insufficient_sample"
    cell = {"market": r["market_id"], "interval": r["interval"], "n": int(r["n"]), "days": int(r["days"]),
            "status": r["status"] if ok else "insufficient_sample",
            "status_reason": None if ok else ("unsettled_days" if sized else "sample"),
            "status_basis": r.get("status_basis") or STATUS_BASIS}
    for k in _CELL_RATE_KEYS:
        cell[k] = (_r4(r[k]) if r.get(k) is not None else None) if ok else None
    return cell


def aligned_block() -> Dict[str, Any]:
    """system card `track_record.signal_aligned`. 표가 없으면 status=unavailable (지어내지 않는다)."""
    loaded = _cached("cells", _load_cells)
    rl = rules() or {}
    base: Dict[str, Any] = {
        "source": "mcp_analytics.signal_aligned_cells_daily (daily snapshot of the per-interval aligned judgment)",
        "signal_selection": SIGNAL_SELECTION,
        "signal_selection_note": ("every recorded signal comes from the deterministic decision path; there are no "
                                  "exploration signals, so there is no explore/exploit split for signals"),
        "baselines": {"majority": "max(r, 1-r)",
                      "matched": "q*r + (1-q)*(1-r)  (q = share of UP calls, r = share of realized ups)"},
        "status_basis": STATUS_BASIS,
        "min_n": MIN_N, "min_days": MIN_DAYS, "window_days": SKILL_WINDOW_DAYS,
        "settled_day_rule": (
            f"A UTC day enters a cell only when at most {UNSETTLED_MAX_SHARE:.0%} of that day's 30-minute representative "
            "UP/DOWN calls are still ungraded under the active rule; days counts those settled days. The most recent "
            "sessions wait until their horizon has passed. If an unsettled day lies before the latest settled day (a gap "
            "in the window), the cell has no status and no rates (status_reason = unsettled_days)."),
        "rules": rl,
    }
    versions = {v.get("rule_version") for v in rl.values()}
    cutovers = {v.get("cutover_at") for v in rl.values()}
    backfills = {v.get("backfill_from") for v in rl.values()}
    base["rule_version"] = next(iter(versions)) if len(versions) == 1 else None
    base["cutover_at"] = next(iter(cutovers)) if len(cutovers) == 1 else None
    base["backfill_from"] = next(iter(backfills)) if len(backfills) == 1 else None
    if loaded is None:
        return {**base, "status": "unavailable", "snapshot_day": None, "cells": [], "cells_reaching_min_n": 0}
    cells = [masked_cell(r) for r in loaded["cells"]]
    days = list(loaded["days"].values())
    return {**base, "snapshot_day": max(days) if days else None, "cells": cells,
            "cells_reaching_min_n": sum(1 for c in cells if c["hit_rate"] is not None)}


_HIDDEN_STATUSES = frozenset({"degenerate", "insufficient_levels"})


def coverage_curves() -> Optional[Dict[Tuple[str, str], Dict[str, Any]]]:
    """(market_id, interval) → `coverage_curve` 블록. 표가 없으면 None."""
    loaded = _cached("coverage", _load_coverage)
    if loaded is None:
        return None
    by: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in loaded["rows"]:
        by.setdefault((r["market_id"], str(r["interval"])), []).append(r)
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for key, rs in by.items():
        rs.sort(key=lambda r: float(r["q"]))
        head = rs[0]
        status = head["quality_status"]
        # 셀마다 같은 설명문은 블록에 반복하지 않는다 — meta.coverage_curve_fields(COVERAGE_CURVE_FIELDS)에 한 번
        #   (11-04 실측: 반복 시 get_signal_calibration 32,994 B > 예산 32,768 B, 빼면 약 25 KB)
        quality = {"status": status, "levels_median": head.get("levels_median"),
                   "top_value_share_median": head.get("top_value_share_median"),
                   "degenerate_days": head.get("degenerate_days")}
        pts = []
        if status not in _HIDDEN_STATUSES:
            for r in rs:
                # insufficient_sample 곡선은 점 비율을 모두 가린다 — 종전엔 q = 1.0 이 문턱 미달일 때만 그 상태라 저절로
                #   다 가려졌고, 정착 일 규칙(gate_curve)으로 문턱을 넘는 곡선도 그 상태가 될 수 있다.
                ok = enough(r.get("n"), r.get("days")) and status != "insufficient_sample"
                p = {"q": float(r["q"]), "coverage_actual": r.get("coverage_actual"), "n": int(r["n"]),
                     "days": int(r["days"])}
                for k in _POINT_RATE_KEYS:
                    p[k] = (_r4(r[k]) if r.get(k) is not None else None) if ok else None
                pts.append(p)
        out[key] = {
            "rule_version": head["rule_version"],
            "snapshot_day": head["day"],
            "points": pts,
            "quality": quality,
            "sample": {"n_scored": head.get("n_scored"), "n_without_score": head.get("n_without_score")},
        }
    return out


# get_signal_calibration meta.coverage_curve_fields — 블록 필드의 뜻(셀마다 반복하지 않는다)
COVERAGE_CURVE_FIELDS = {
    "score": "confidence_v2 for every variant (the curve ranks by confidence_v2 even when variant=v1)",
    "judgment": "al-v1 aligned horizon, the same grading as get_system_card track_record.signal_aligned",
    "ranking": "within each UTC day and interval; ties are not split, so coverage_actual can be below the nominal q",
    "points": ("q = nominal top share; coverage_actual = share actually included; hit_rate, baseline_matched, "
               f"edge_matched and edge_matched_ci_low are null below n {MIN_N} or {MIN_DAYS} days, or when quality.status "
               "is insufficient_sample; only settled days enter (track_record.signal_aligned.settled_day_rule)"),
    "sample": ("n_scored = judged signals on the curve; n_without_score = judged signals left out because they have no "
               "confidence_v2 value, so the q = 1.0 point can be smaller than the aligned cell in get_system_card"),
    "source_limit": ("confidence_v2 is joined from signals on (symbol, interval, timestamp); within a bar it can be "
                     "overwritten after the signal (not an as-of value)"),
    "snapshot": "markets[*].coverage_curve_snapshot = the daily snapshot day and judgment rule of that market's curves",
}


def coverage_status_note() -> str:
    return ("coverage_curve.quality.status — degenerate: on at least half of the days one confidence_v2 value holds "
            f">= {DEGENERATE_SHARE:.0%} of the signals (no points shown); insufficient_levels: fewer than two distinct "
            f"coverage levels between 0 and {LEVELS_MAX_COVERAGE:.0%} (no points shown); insufficient_sample: the whole cell "
            f"(q = 1.0) has fewer than {MIN_N} judged signals or {MIN_DAYS} days, or the window has an unsettled day before "
            f"its latest settled day (point rates hidden); non_monotone: a narrower point's "
            f"edge_matched is more than {MONO_TOL:.2f} below a wider one (points with n >= {MIN_N}); ok.")
