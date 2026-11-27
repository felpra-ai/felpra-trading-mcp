# -*- coding: utf-8 -*-
"""[2026-11-04 W0-a, WO-2026-11-001] 24h 재판정 v2 원장 — 창 대표 방향행을 정착 봉으로 두 번(D+2·D+7) 다시 판정한다.

정본 = ai_brain/main_pc_tasks/workorder_2026_11_03_w0a_judge24_v2.md (등재본, 합격 기준 A1~A7 고정) ·
       ai_brain/main_pc_tasks/proposal_phase1_system_linkage_w0_2026_11_02.md W0-a 절 (Phase 1 결정 D-3).

왜: 레거시 24h 판정기(trade/core/realtime_accuracy.py `_verify_24h_horizon`)는 자격 직후 한 번만 봉을 찾고 없으면 -1 을
영구 기록한다(coin 39~51% 탈락, 셀 진단 11-03). 이미 판정한 값도 지금 캔들로 정확히 재현되는 것은 54.3% 뿐이다(진행 중 봉
종가). 레거시는 그대로 둔다 — Thompson 24h 유입·direction_factor 가 레거시 열만 읽으므로 매수 집합에 닿지 않는다.

정의 (judge_version = '24h_v2'):
  - 대표 행: market_{m}.signal_predictions 의 predicted_direction ∈ {UP, DOWN} 중 (symbol, interval, 30분 창)마다 최신 1행
    (timestamp DESC, id DESC) — "창 최신 먼저, 그다음 판정"(score 캘리브레이션 `_DEDUP_CTE` 와 같은 규칙, D-3 통일).
  - 가격: ts+86400 이후 5일(432000s) 안의 첫 5m/15m 봉 종가(같은 시각이면 5m). 그 첫 봉이 **정착**(봉 마감 + 3600 ≤ 판정 시각)
    했을 때만 쓴다. 첫 봉이 아직 정착 전이면 그 행은 다음 패스로 미룬다 — 더 늦은 봉으로 건너뛰지 않으므로 판정 시각이
    달라도 같은 봉이 뽑힌다(늦은 채움 봉만 예외 — recheck 가 따로 센다, A2).
  - 변화 = (종가 − price_at_signal) / price_at_signal × 100 (레거시와 같은 식).
  - 밴드: (시장, 인터벌, 신호 UTC 날짜)별 그날 대표 행 |변화| 의 p33(percentile_cont). 그날을 처음 판정하는 패스가 정착 봉을
    가진 행으로 계산해 밴드 표에 고정하고, 뒤 패스는 그 값을 쓴다. 행마다 쓴 밴드를 band_pct 로 남긴다(레거시는 안 남겼다).
    한계: 밴드 표본 = 그날 첫 패스(보통 D+2)의 정착분이다 — D+7 로 미뤄진 행(봉 지연·저유동, 가설상 손실 쪽)은 자기가 빠진
    표본의 밴드로 분류된다. A1·A6 보고에 이 한계를 적는다(리뷰 지적 11-04).
  - price_at_signal 이 없거나 0 이하인 대표 행은 판정할 수 없어 원장에 쓰지 않는다 — runs.n_skipped_no_p0 로만 남는다.
    A1(no_candle_5d 비율) 보고는 이 수를 분모 이탈로 함께 적는다. 하루 대표 행 전부가 그렇다면 칸 결함이라 예외로 멈춘다.
  - 판정: |변화| < 밴드 → '-1'(판단 불가) / 방향 일치 → '1' / 아니면 '0'. 방향은 레거시 `actual_change_pct_dir` 와 같다
    (변화 > 0 이면 UP, 아니면 DOWN).
  - 패스: D+2 = 신호 날짜 D 의 UTC 자정 + 2일 + 2시간 이후, 정착 봉이 있는 행만 · D+7 = +7일 + 2시간 이후, 나머지 전부 —
    여기서도 봉이 없으면 'no_candle_5d'. D+7 시각엔 5일 상한 안 봉이 전부 정착했다(표적 < D+2, 상한 < D+7 00:00, 15m 마감
    + 1시간 < D+7 01:15). 한 행은 한 번만 쓴다(INSERT … ON CONFLICT DO NOTHING — 구 행 UPDATE 0).
  - 정의를 바꾸면 JUDGE_VERSION 을 새 값('24h_v3')으로 — 같은 pred_id 에 버전별 1행.

쓰기: mcps/ledger_integrity.py 일일 스레드(1시간 주기)가 run_due() 를 부른다 → mcp_analytics.signal_24h_judgment_v2 · _band ·
_runs (INSERT 만 · 보존 365일 = 같은 스레드의 배치 DELETE). FK 없음 — signal_predictions 보존 삭제를 막지 않는다.
엔진·매매·학습은 읽지 않는다(정적 가드 tests/validation/test_forbidden_rules_static.py `TestMeasurementLedgerOutOfTrade`).
끄기: JUDGE24_V2_DISABLED=1 (코드 기본 0 · compose 미기재 — compose 명시는 사전 승인 대상).

수동 (mcp 컨테이너):
  python -m mcps.judge24_v2 dry-run crypto 2026-11-01 [--pass 2|7]   # DB 쓰기 0 — 지금 계산하면 어떻게 판정되는지 요약
  python -m mcps.judge24_v2 recheck crypto 2026-11-01                 # A2 재현성 — 저장 행을 지금 캔들로 다시 계산해 대조
  python -m mcps.judge24_v2 run-due                                   # 일일 스레드 1회분
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger("MarketMCP")

JUDGE_VERSION = "24h_v2"
DISABLED_ENV = "JUDGE24_V2_DISABLED"
MARKETS: Dict[str, str] = {"crypto": "market_coin", "kr_stock": "market_kr", "us_stock": "market_us"}
HORIZON_SEC = 86400
CAP_SEC = 432000                     # 5일 상한 — 레거시와 같다
SETTLE_SEC = 3600                    # 정착 = 봉 마감 + 1시간 ≤ 판정 시각 (A3)
WINDOW_SEC = 1800                    # 대표 행 창
BAND_Q = 0.33
EXIT_IV_SEC = {"5m": 300, "15m": 900}
PASS_DUE_SEC = {2: 2 * 86400 + 7200, 7: 7 * 86400 + 7200}
CATCHUP_DAYS = 3                     # D+7 패스를 놓친 날을 며칠 뒤까지 따라잡는가(MCP 정지 대비) — 더 오래된 날은 백필(Phase 2)
RETENTION_DAYS = 365
STMT_TIMEOUT = os.environ.get("JUDGE24_V2_STMT_TIMEOUT", "170s")
DELETE_BATCH = 20000
OUTCOMES = ("1", "0", "-1", "no_candle_5d")

# 판정 코드 지문 — 줄 끝 LF 정규화(Windows 체크아웃 CRLF 와 컨테이너 바인드 마운트가 같은 값을 내게)
CODE_SHA = hashlib.sha256(Path(__file__).read_bytes().replace(b"\r\n", b"\n")).hexdigest()

# 하루치 대표 행 + 표적(ts+86400) 뒤 첫 봉. 표적·봉 시각을 종목별로 합쳐 시간 역순 누적 최솟값으로 다음 봉을 찾는다 —
# 행마다 LATERAL 로 캔들을 찾으면 coin 하루에 3분을 넘긴다(11-04 실측 시간 초과) / 이 꼴은 9초(W0 §5-4 와 같은 방법).
_FETCH_SQL = """
WITH rep AS (
  SELECT DISTINCT ON (symbol, "interval", FLOOR(timestamp / 1800.0))
         id, symbol, "interval" AS iv, timestamp AS ts, predicted_direction AS pd, regime, price_at_signal AS p0
    FROM {s}.signal_predictions
   WHERE timestamp >= {d0} AND timestamp < {d1}
     AND predicted_direction IN ('UP', 'DOWN')
   ORDER BY symbol, "interval", FLOOR(timestamp / 1800.0), timestamp DESC, id DESC
), tg AS (
  SELECT DISTINCT symbol, ts + 86400 AS t FROM rep
), cs AS (
  SELECT c.symbol, c.timestamp AS t, c."interval" AS civ, c.close, c.inserted_at
    FROM {s}.candles c
   WHERE c."interval" IN ('5m', '15m')
     AND c.timestamp >= {c0} AND c.timestamp < {c1}
     AND c.symbol IN (SELECT symbol FROM tg)
), u AS (
  SELECT symbol, t, 0 AS k FROM tg
  UNION ALL
  SELECT DISTINCT symbol, t, 1 AS k FROM cs
), nx AS (
  SELECT symbol, t, k,
         min(CASE WHEN k = 1 THEN t END) OVER (PARTITION BY symbol ORDER BY t DESC, k DESC ROWS UNBOUNDED PRECEDING) AS nt
    FROM u
), tmap AS (
  SELECT symbol, t, CASE WHEN nt < t + {cap} THEN nt END AS nt FROM nx WHERE k = 0
), cpick AS (
  SELECT DISTINCT ON (symbol, t) symbol, t, civ, close, inserted_at FROM cs ORDER BY symbol, t, (civ = '5m') DESC
)
SELECT r.id, r.symbol, r.iv, r.ts, r.pd, r.regime, r.p0,
       cp.t AS exit_ts, cp.civ AS exit_iv, cp.close AS exit_close,
       EXTRACT(EPOCH FROM cp.inserted_at)::bigint AS exit_inserted
  FROM rep r
  LEFT JOIN tmap tm ON tm.symbol = r.symbol AND tm.t = r.ts + 86400
  LEFT JOIN cpick cp ON cp.symbol = tm.symbol AND cp.t = tm.nt
 ORDER BY r.id
"""

_COLS = ("market_id", "pred_id", "judge_version", "symbol", "interval", "ts", "predicted_direction", "regime", "p0",
         "exit_candle_ts", "exit_candle_interval", "exit_close", "gap_sec", "change_pct", "band_pct", "outcome", "pass",
         "judged_at", "code_sha")
# 원장 표 이름은 스키마를 붙이지 않는다 — 원장 연결(open_schema_connection("mcp_analytics"))의 search_path 로 푼다
# (형제 모듈 skill_cells·ledger_integrity 와 같은 관용구). 읽기 원천 판정은 시장 스키마(_FETCH_SQL)뿐이다.
_INS_ROW = ("INSERT INTO signal_24h_judgment_v2 ("
            + ", ".join('"interval"' if c == "interval" else c for c in _COLS)
            + ") VALUES (" + ", ".join(["%s"] * len(_COLS)) + ") ON CONFLICT DO NOTHING")
_INS_BAND = ("INSERT INTO signal_24h_judgment_v2_band "
             "(market_id, \"interval\", day, judge_version, band_pct, quantile, n, pass, computed_at, code_sha) "
             "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING")
_INS_RUN = ("INSERT INTO signal_24h_judgment_v2_runs "
            "(market_id, day, pass, judge_version, judged_at, code_sha, n_rep, n_inserted, n_already, n_pending, "
            " n_no_candle, n_skipped_no_p0) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING")


# ── 순수 판정 (DB 무관 — tests/validation/test_judge24_v2.py) ─────────────────
def percentile_cont(values: Sequence[float], q: float) -> float:
    """PG percentile_cont 와 같은 선형 보간 분위."""
    v = sorted(values)
    if not v:
        raise ValueError("빈 표본의 분위")
    pos = q * (len(v) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def is_settled(exit_ts: int, exit_iv: str, judged_at: int) -> bool:
    return int(exit_ts) + EXIT_IV_SEC[exit_iv] + SETTLE_SEC <= int(judged_at)


def change_pct(p0: float, close: float) -> float:
    return (close - p0) / p0 * 100   # 레거시 _verify_24h_horizon 과 같은 식


def classify(pd: str, chg: float, band: float) -> str:
    if abs(chg) < band:
        return "-1"
    return "1" if pd == ("UP" if chg > 0 else "DOWN") else "0"


def _valid_p0(p0: Any) -> bool:
    return isinstance(p0, (int, float)) and math.isfinite(p0) and p0 > 0


def judge_day(rows: Iterable[Dict[str, Any]], judged_at: int, pass_no: int,
              stored_bands: Dict[str, float], already: Set[int]) -> Tuple[List[Dict[str, Any]], Dict[str, Tuple[float, int]], Dict[str, int]]:
    """하루치 대표 행 → (새로 쓸 행, 새로 고정할 밴드 {iv: (band, n)}, 계수). 이미 쓴 행(already)은 다시 쓰지 않는다.

    pass 2: 정착 봉이 있는 행만 판정, 나머지는 미룬다. pass 7: 나머지 전부 — 봉이 없으면 no_candle_5d.
    pass 7 에 첫 봉이 정착 전이면 예외(설계상 불가능 — due 시각·시계 결함이라 조용히 넘기지 않는다).
    """
    if pass_no not in (2, 7):
        raise ValueError(f"pass {pass_no}")
    stats = {"n_rep": 0, "n_already": 0, "n_pending": 0, "n_no_candle": 0, "n_skipped_no_p0": 0}
    ready: List[Tuple[Dict[str, Any], float]] = []
    no_candle: List[Dict[str, Any]] = []
    for r in rows:
        stats["n_rep"] += 1
        if int(r["id"]) in already:
            stats["n_already"] += 1
            continue
        if not _valid_p0(r["p0"]):
            stats["n_skipped_no_p0"] += 1
            continue
        if r["exit_ts"] is None:
            if pass_no == 7:
                no_candle.append(r)
            else:
                stats["n_pending"] += 1
            continue
        if not is_settled(r["exit_ts"], r["exit_iv"], judged_at):
            if pass_no == 7:
                raise RuntimeError(f"D+7 패스에 정착 전 봉: pred {r['id']} exit {r['exit_ts']} {r['exit_iv']} judged_at {judged_at}")
            stats["n_pending"] += 1
            continue
        ready.append((r, change_pct(float(r["p0"]), float(r["exit_close"]))))
    if stats["n_rep"] > 0 and stats["n_already"] == 0 and stats["n_skipped_no_p0"] == stats["n_rep"]:
        # 그날 대표 행 전부 p0 없음 = 칸 타입·조회 결함이지 데이터가 아니다 — 0행 '정상 완료'로 runs 에 남기지 않는다.
        # 하루 전체 기준이다: 앞 패스가 판정한 행이 있으면 남은 무효 행은 정상(D+7 잔여가 무효 행뿐인 날을 막지 않는다)
        raise RuntimeError(f"대표 행 {stats['n_rep']}개 전부 price_at_signal 무효 — 판정하지 않는다")
    bands = dict(stored_bands)
    new_bands: Dict[str, Tuple[float, int]] = {}
    by_iv: Dict[str, List[float]] = defaultdict(list)
    for r, chg in ready:
        by_iv[str(r["iv"])].append(abs(chg))
    for iv in sorted(by_iv):
        if iv not in bands:
            b = percentile_cont(by_iv[iv], BAND_Q)
            bands[iv] = b
            new_bands[iv] = (b, len(by_iv[iv]))
    out: List[Dict[str, Any]] = []
    for r, chg in ready:
        band = bands[str(r["iv"])]
        out.append(_record(r, judged_at, pass_no, chg=chg, band=band, outcome=classify(str(r["pd"]), chg, band)))
    for r in no_candle:
        out.append(_record(r, judged_at, pass_no, chg=None, band=None, outcome="no_candle_5d"))
    stats["n_no_candle"] = len(no_candle)
    assert_settled(out)
    return out, new_bands, stats


def _record(r: Dict[str, Any], judged_at: int, pass_no: int, *, chg: Optional[float], band: Optional[float], outcome: str) -> Dict[str, Any]:
    has = outcome != "no_candle_5d"
    return {
        "pred_id": int(r["id"]), "symbol": r["symbol"], "interval": r["iv"], "ts": int(r["ts"]),
        "predicted_direction": r["pd"], "regime": r["regime"], "p0": float(r["p0"]),
        "exit_candle_ts": int(r["exit_ts"]) if has else None, "exit_candle_interval": r["exit_iv"] if has else None,
        "exit_close": float(r["exit_close"]) if has else None,
        "gap_sec": int(r["exit_ts"]) - (int(r["ts"]) + HORIZON_SEC) if has else None,
        "change_pct": chg, "band_pct": band, "outcome": outcome, "pass": pass_no, "judged_at": int(judged_at),
    }


def assert_settled(records: Iterable[Dict[str, Any]]) -> None:
    """A3 — 쓴 봉은 100% '봉 마감 + 3600 ≤ judged_at'. 표 CHECK(sj24v2_settled)와 같은 조건을 쓰기 전에 다시 본다."""
    bad = [x["pred_id"] for x in records
           if x["outcome"] != "no_candle_5d" and not is_settled(x["exit_candle_ts"], x["exit_candle_interval"], x["judged_at"])]
    if bad:
        raise RuntimeError(f"A3 위반 — 정착 전 봉 사용 {len(bad)}행 (예 {bad[:5]})")


def day_start(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())


def due_passes(now: int, done: Set[Tuple[date, int]]) -> List[Tuple[date, int]]:
    """now 에 돌릴 (날짜, 패스) — 오래된 날 먼저. D+7 이 due 인 날은 D+2 를 건너뛴다(D+7 이 나머지를 전부 판정한다)."""
    today = datetime.fromtimestamp(int(now), timezone.utc).date()
    out: List[Tuple[date, int]] = []
    for back in range(7 + CATCHUP_DAYS, 1, -1):
        d = today - timedelta(days=back)
        s = day_start(d)
        if now >= s + PASS_DUE_SEC[7]:
            if (d, 7) not in done:
                out.append((d, 7))
        elif now >= s + PASS_DUE_SEC[2] and (d, 2) not in done:
            out.append((d, 2))
    return out


# ── DB ───────────────────────────────────────────────────────────────────────
def _open_ledger():
    from felpra_trading_mcp.ledger_integrity import _open_ledger_rw
    return _open_ledger_rw()


def fetch_day(market_id: str, day: date) -> List[Dict[str, Any]]:
    """하루치 대표 방향행 + 첫 봉(읽기 전용, 별도 연결 — 쓰기 트랜잭션을 열어 둔 채 집계하지 않는다)."""
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    s = MARKETS[market_id]
    d0 = day_start(day)
    sql = _FETCH_SQL.format(s=s, d0=d0, d1=d0 + 86400, c0=d0 + HORIZON_SEC, c1=d0 + 86400 + HORIZON_SEC + CAP_SEC, cap=CAP_SEC)
    conn = open_schema_connection(s, readonly=True)
    try:
        conn.execute(f"SET statement_timeout = '{STMT_TIMEOUT}'")
        rows = [dict(r) for r in conn.execute(sql).fetchall()]
        conn.rollback()
        return rows
    finally:
        try:
            conn.execute("SET statement_timeout = DEFAULT")
        except Exception:
            pass  # 원복 실패는 풀 반납(_reset)이 다시 세팅한다 — 명시적 무해 삼킴
        conn.close()


def _stored(ledger, market_id: str, day: date) -> Tuple[Set[int], Dict[str, float]]:
    d0 = day_start(day)
    already = {int(r["pred_id"]) for r in ledger.execute(
        "SELECT pred_id FROM signal_24h_judgment_v2 WHERE market_id = %s AND judge_version = %s AND ts >= %s AND ts < %s",
        (market_id, JUDGE_VERSION, d0, d0 + 86400)).fetchall()}
    bands = {str(r["interval"]): float(r["band_pct"]) for r in ledger.execute(
        "SELECT \"interval\", band_pct FROM signal_24h_judgment_v2_band WHERE market_id = %s AND day = %s AND judge_version = %s",
        (market_id, day, JUDGE_VERSION)).fetchall()}
    return already, bands


def run_pass(market_id: str, day: date, pass_no: int) -> Dict[str, int]:
    """(시장, 날짜, 패스) 1회 — 읽기 → 판정 → 한 트랜잭션으로 행·밴드·실행 기록. 예외는 호출자에게(fail-loud).

    동시 실행(일일 스레드 + 수동 run-due) 보호: 쓰기 트랜잭션이 (시장, 날짜) advisory 잠금을 잡고, 그 안에서 이 패스가 이미
    끝났는지·밴드가 그 사이 바뀌었는지 다시 본다 — 끝났으면 건너뛰고, 밴드가 바뀌었으면 다음 주기에 새로 판정한다."""
    ledger = _open_ledger()
    d0 = day_start(day)
    try:
        already, bands = _stored(ledger, market_id, day)
        ledger.commit()   # 집계 동안 트랜잭션을 열어 두지 않는다(mcp_srv idle_in_transaction 가드)
        rows = fetch_day(market_id, day)
        # 판정 시각 = 조회가 끝난 뒤 — 조회 스냅샷에 보인 봉은 전부 inserted_at ≤ judged_at 이라 recheck 가 늦은 채움으로 잘못 세지 않는다
        judged_at = int(time.time())
        records, new_bands, stats = judge_day(rows, judged_at, pass_no, bands, already)
        jat = datetime.fromtimestamp(judged_at, timezone.utc)
        ledger.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"judge24_v2:{JUDGE_VERSION}:{market_id}:{day}",))
        if ledger.execute(
                "SELECT 1 FROM signal_24h_judgment_v2_runs WHERE market_id = %s AND day = %s AND pass = %s AND judge_version = %s",
                (market_id, day, pass_no, JUDGE_VERSION)).fetchone():
            ledger.rollback()
            logger.warning("[judge24v2] %s %s pass %d: 다른 실행이 먼저 끝냈다 — 건너뛴다", market_id, day, pass_no)
            return {"skipped_done": 1}
        if _stored(ledger, market_id, day)[1] != bands:
            raise RuntimeError(f"{market_id} {day} pass {pass_no}: 판정 중 밴드가 바뀌었다(동시 실행) — 다음 주기에 다시")
        if records:
            ledger.executemany(_INS_ROW, [
                tuple(market_id if c == "market_id" else JUDGE_VERSION if c == "judge_version" else CODE_SHA if c == "code_sha"
                      else jat if c == "judged_at" else x[c] for c in _COLS) for x in records])
        for iv, (b, n) in sorted(new_bands.items()):
            ledger.execute(_INS_BAND, (market_id, iv, day, JUDGE_VERSION, b, BAND_Q, n, pass_no, jat, CODE_SHA))
        # 실제로 들어간 행 = 이 날짜·이 패스의 judged_at 을 가진 행(ON CONFLICT 로 건너뛴 행은 빠진다 — runs 계수를 감사에 쓰므로).
        # 날짜로도 거른다 — 따라잡기로 여러 날을 연달아 돌면 다른 날짜 패스가 같은 초에 끝날 수 있다
        n_ins = int(ledger.execute(
            "SELECT count(*) AS n FROM signal_24h_judgment_v2 WHERE market_id = %s AND judge_version = %s AND judged_at = %s "
            "AND ts >= %s AND ts < %s", (market_id, JUDGE_VERSION, jat, d0, d0 + 86400)).fetchone()["n"])
        if n_ins != len(records):
            logger.warning("[judge24v2] %s %s pass %d: 판정 %d행 중 %d행만 삽입 — 같은 행이 이미 있었다(동시 실행·재시도)",
                           market_id, day, pass_no, len(records), n_ins)
        ledger.execute(_INS_RUN, (market_id, day, pass_no, JUDGE_VERSION, jat, CODE_SHA, stats["n_rep"], n_ins,
                                  stats["n_already"], stats["n_pending"], stats["n_no_candle"], stats["n_skipped_no_p0"]))
        ledger.commit()
        stats["n_inserted"] = n_ins
        logger.info("[judge24v2] %s %s pass %d: rep %d · 기록 %d · 기존 %d · 대기 %d · 무캔들 %d · p0 없음 %d",
                    market_id, day, pass_no, stats["n_rep"], n_ins, stats["n_already"], stats["n_pending"],
                    stats["n_no_candle"], stats["n_skipped_no_p0"])
        return stats
    except Exception:
        try:
            ledger.rollback()
        except Exception:
            pass  # 연결이 이미 끊긴 경우 — 원래 예외를 올린다
        raise
    finally:
        ledger.close()


def _done_passes(market_id: str, since: date) -> Set[Tuple[date, int]]:
    ledger = _open_ledger()
    try:
        rows = ledger.execute(
            "SELECT day, pass FROM signal_24h_judgment_v2_runs WHERE market_id = %s AND judge_version = %s AND day >= %s",
            (market_id, JUDGE_VERSION, since)).fetchall()
        ledger.commit()
        return {(r["day"], int(r["pass"])) for r in rows}
    finally:
        ledger.close()


_RETENTION_DONE_DAY: Optional[date] = None


def _retention_if_due(now: int) -> int:
    """하루 1회(프로세스 기준) 365일 넘은 행 배치 삭제 — 신호 ts 기준(엔진 보존과 같은 창)."""
    global _RETENTION_DONE_DAY
    today = datetime.fromtimestamp(int(now), timezone.utc).date()
    if _RETENTION_DONE_DAY == today:
        return 0
    cutoff_ts = int(now) - RETENTION_DAYS * 86400
    cutoff_day = today - timedelta(days=RETENTION_DAYS)
    ledger = _open_ledger()
    n = 0
    try:
        while True:
            cur = ledger.execute(
                "DELETE FROM signal_24h_judgment_v2 WHERE (market_id, pred_id, judge_version) IN ("
                " SELECT market_id, pred_id, judge_version FROM signal_24h_judgment_v2 WHERE ts < %s LIMIT %s)",
                (cutoff_ts, DELETE_BATCH))
            k = cur.rowcount or 0
            ledger.commit()
            n += k
            if k < DELETE_BATCH:
                break
        ledger.execute("DELETE FROM signal_24h_judgment_v2_band WHERE day < %s", (cutoff_day,))
        ledger.execute("DELETE FROM signal_24h_judgment_v2_runs WHERE day < %s", (cutoff_day,))
        ledger.commit()
    finally:
        ledger.close()
    _RETENTION_DONE_DAY = today
    if n:
        logger.info("[judge24v2] 보존창 초과 %d행 정리 (ts < %d)", n, cutoff_ts)
    return n


def run_due(now: Optional[int] = None) -> Dict[str, Any]:
    """일일 스레드 진입점 — 시장마다 due 인 (날짜, 패스)를 오래된 날부터. 한 패스가 실패하면 그 시장의 뒷날은 다음 주기로."""
    if os.environ.get(DISABLED_ENV, "0") == "1":
        return {"disabled": True}
    now = int(now if now is not None else time.time())
    today = datetime.fromtimestamp(now, timezone.utc).date()
    out: Dict[str, Any] = {}
    for market_id in MARKETS:
        done = _done_passes(market_id, today - timedelta(days=GAP_SCAN_DAYS))
        for d in dropped_days(today, done):
            if (market_id, d) in _DROPPED_LOGGED:
                continue
            # 따라잡기 창 내내 실패했거나 MCP 가 그동안 꺼져 있었다 — 그 날 행은 no_candle_5d 로도 남지 않아 A1 분모에서 빠진다. 백필(Phase 2)로만 메운다
            _DROPPED_LOGGED.add((market_id, d))
            logger.error("[judge24v2] %s %s: D+7 패스 없이 따라잡기 창(%d일)을 벗어났다 — 판정 누락(백필 필요)",
                         market_id, d, 7 + CATCHUP_DAYS)
        for day, p in due_passes(now, done):
            try:
                out[f"{market_id}:{day}:{p}"] = run_pass(market_id, day, p)
            except Exception:
                logger.exception("[judge24v2] %s %s pass %d 실패 — 다음 주기에 다시", market_id, day, p)
                break
    _retention_if_due(now)
    return out


_DROPPED_LOGGED: Set[Tuple[str, date]] = set()   # (시장, 날짜) 당 ERROR 1회 — 매시간 같은 줄을 쌓지 않는다
GAP_SCAN_DAYS = 40   # 누락 검사 범위 — 더 오래된 누락은 A1 보고가 runs 표로 센다


def dropped_days(today: date, done: Set[Tuple[date, int]]) -> List[date]:
    """따라잡기 창 밖인데 D+7 기록이 없는 날. 판정기가 처음 돈 날 이후이고 그 뒤 날짜 기록이 있을 때만(발효 전 날짜·마지막 정지 구간은
    누락이 아니라 아직 따라잡을 대상) — MCP 가 하루 내내 꺼져 있어 '막 벗어나는 날' 검사를 놓친 날도 여기서 잡힌다."""
    if not done:
        return []
    first = min(d for d, _ in done)
    last_out = today - timedelta(days=8 + CATCHUP_DAYS)
    d = max(first, today - timedelta(days=GAP_SCAN_DAYS))
    out: List[date] = []
    while d <= last_out:
        if (d, 7) not in done and any(x > d for x, _ in done):
            out.append(d)
        d += timedelta(days=1)
    return out


# ── 재현성 (A2) ───────────────────────────────────────────────────────────────
def recheck(market_id: str, day: date) -> Dict[str, Any]:
    """저장 행을 지금 캔들로 다시 계산해 대조. 늦은 채움(지금 뽑힌 봉의 inserted_at > 그 행 judged_at)은 따로 센다.
    통과 = mismatch 0 · band_mismatch 0."""
    d0 = day_start(day)
    ledger = _open_ledger()
    try:
        stored = {int(r["pred_id"]): dict(r) for r in ledger.execute(
            "SELECT pred_id, \"interval\", p0, predicted_direction, exit_candle_ts, exit_candle_interval, exit_close, change_pct, "
            "band_pct, outcome, EXTRACT(EPOCH FROM judged_at)::bigint AS judged_at FROM signal_24h_judgment_v2 "
            "WHERE market_id = %s AND judge_version = %s AND ts >= %s AND ts < %s",
            (market_id, JUDGE_VERSION, d0, d0 + 86400)).fetchall()}
        bands = {str(r["interval"]): dict(r) for r in ledger.execute(
            "SELECT \"interval\", band_pct, n, EXTRACT(EPOCH FROM computed_at)::bigint AS computed_at "
            "FROM signal_24h_judgment_v2_band WHERE market_id = %s AND day = %s AND judge_version = %s",
            (market_id, day, JUDGE_VERSION)).fetchall()}
        # 패스별 계수 — A1 보고의 분모 이탈(n_skipped_no_p0: 원장에 행이 없는 p0 무효 대표 행)을 여기서 함께 본다
        runs = [dict(r) for r in ledger.execute(
            "SELECT pass, n_rep, n_inserted, n_already, n_pending, n_no_candle, n_skipped_no_p0 FROM signal_24h_judgment_v2_runs "
            "WHERE market_id = %s AND day = %s AND judge_version = %s ORDER BY pass", (market_id, day, JUDGE_VERSION)).fetchall()]
        ledger.commit()
    finally:
        ledger.close()
    cur = {int(r["id"]): r for r in fetch_day(market_id, day)}
    cls: Counter = Counter()
    examples: Dict[str, List[int]] = defaultdict(list)

    def mark(k: str, pid: int) -> None:
        cls[k] += 1
        if len(examples[k]) < 5:
            examples[k].append(pid)

    for pid, s in stored.items():
        c = cur.get(pid)
        if c is None:
            mark("rep_missing", pid)
            continue
        if s["outcome"] == "no_candle_5d":
            if c["exit_ts"] is None:
                mark("match", pid)
            elif c["exit_inserted"] is None:
                mark("mismatch_inserted_unknown", pid)   # 봉 inserted_at 이 비어 늦은 채움인지 가를 수 없다 — 불일치로 센다
            else:
                mark("late_fill" if int(c["exit_inserted"]) > int(s["judged_at"]) else "mismatch_candle", pid)
            continue
        if c["exit_ts"] is None or int(c["exit_ts"]) != int(s["exit_candle_ts"]) or c["exit_iv"] != s["exit_candle_interval"]:
            if c["exit_ts"] is not None and c["exit_inserted"] is None:
                mark("mismatch_inserted_unknown", pid)
                continue
            late = (c["exit_ts"] is not None and int(c["exit_ts"]) <= int(s["exit_candle_ts"])
                    and int(c["exit_inserted"]) > int(s["judged_at"]))
            mark("late_fill" if late else "mismatch_candle", pid)
            continue
        chg = change_pct(float(s["p0"]), float(c["exit_close"]))
        if float(c["exit_close"]) != float(s["exit_close"]) or chg != float(s["change_pct"]):
            mark("mismatch_close", pid)
        elif classify(str(s["predicted_direction"]), chg, float(s["band_pct"])) != s["outcome"]:
            mark("mismatch_outcome", pid)
        else:
            mark("match", pid)
    unjudged = sorted(pid for pid, r in cur.items() if pid not in stored and _valid_p0(r["p0"]))
    band_bad = []
    for iv, b in bands.items():
        vals = [abs(float(s["change_pct"])) for s in stored.values()
                if str(s["interval"]) == iv and s["change_pct"] is not None and int(s["judged_at"]) == int(b["computed_at"])]
        if not vals or len(vals) != int(b["n"]) or abs(percentile_cont(vals, BAND_Q) - float(b["band_pct"])) > 1e-12:
            band_bad.append(iv)
    mismatch = sum(v for k, v in cls.items() if k.startswith("mismatch") or k == "rep_missing")
    return {"market_id": market_id, "day": str(day), "judge_version": JUDGE_VERSION, "n_stored": len(stored),
            "classes": dict(cls), "examples": {k: v for k, v in examples.items() if k != "match"},
            "unjudged_now": len(unjudged), "unjudged_examples": unjudged[:5], "band_mismatch": band_bad,
            "runs": runs, "n_skipped_no_p0": max((int(r["n_skipped_no_p0"]) for r in runs), default=0),
            "pass": mismatch == 0 and not band_bad}


def dry_run(market_id: str, day: date, pass_no: int) -> Dict[str, Any]:
    """DB 쓰기 0 — 저장 행·밴드가 없다고 보고 지금 판정하면 어떻게 나오는지."""
    t0 = time.time()
    rows = fetch_day(market_id, day)
    fetch_sec = round(time.time() - t0, 1)
    judged_at = int(time.time())
    records, new_bands, stats = judge_day(rows, judged_at, pass_no, {}, set())
    by_iv: Dict[str, Counter] = defaultdict(Counter)
    gaps: Counter = Counter()
    for x in records:
        by_iv[x["interval"]][x["outcome"]] += 1
        g = x["gap_sec"]
        gaps["none" if g is None else "0" if g == 0 else "<=15m" if g <= 900 else "<=1h" if g <= 3600 else "<=6h" if g <= 21600 else ">6h"] += 1
    return {"market_id": market_id, "day": str(day), "pass": pass_no, "fetch_sec": fetch_sec, **stats, "n_records": len(records),
            "outcomes": {iv: dict(c) for iv, c in sorted(by_iv.items())},
            "bands": {iv: {"band_pct": round(b, 6), "n": n} for iv, (b, n) in new_bands.items()}, "gap": dict(gaps)}


def main(argv: Optional[List[str]] = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(prog="judge24_v2", description="24h 재판정 v2 원장(W0-a)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("dry-run", "recheck"):
        s = sub.add_parser(name)
        s.add_argument("market_id", choices=sorted(MARKETS))
        s.add_argument("day", help="신호 UTC 날짜 YYYY-MM-DD")
        if name == "dry-run":
            s.add_argument("--pass", dest="pass_no", type=int, choices=(2, 7), default=7)
    sub.add_parser("run-due")
    a = ap.parse_args(argv)
    if a.cmd == "run-due":
        res: Dict[str, Any] = run_due()
    else:
        day = date.fromisoformat(a.day)
        res = dry_run(a.market_id, day, a.pass_no) if a.cmd == "dry-run" else recheck(a.market_id, day)
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    return 0 if res.get("pass", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
