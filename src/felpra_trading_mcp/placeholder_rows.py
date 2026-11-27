# -*- coding: utf-8 -*-
"""[2026-11-19 카나리 11-18 D4 · KD7] 자리표시 지표 행 — 공개 집계에서 빼는 SQL 조각과 그 건수 (원장 불변 · 읽는 쪽이 뺀다).

진단(diag_mcp_canary_followup_phase0_2026_11_18 §2 D4 · 수정안 §0-1 ①~④): 수집기가 OHLCV 만 넣은 새 봉(지표 칸 NULL)을
시그널이 지표 계산 전에 읽으면 기본값(rsi 50 · adx 25 · atr 0.02 · mfi 50 …)으로 채운 행이 생기고 그 행의 점수가 원장
(`signal_predictions`)에 들어간다. 원장은 봉마다 첫 관측을 남기므로 자리표시 비율이 signals 보다 훨씬 높다(kr 5m 28.8% vs 4.2%).

식별:
- 인터벌 행 = `confidence_at_signal = 0.45` — `trade/signal_selector/scoring/calculator.py` `_calculate_enhanced_confidence`
  의 입력 NaN 경로 값 0.4 + 0.2/4. signals 1시간 창 실측에서 기본값 4개 묶음과 정확히 겹쳤다(거짓 양성·음성 0).
  칸은 2026-10-27 부터 — 그 전 행은 식별할 수 없다.
- combined 행 = 같은 사이클에 그 종목의 자리표시 인터벌 행이 있는 것. 기록 순서가 combined → 인터벌이라 id 가
  combined 뒤 인터벌 수 안에 붙는다(같은 symbol · 같은 timestamp 라벨). 이 행들의 confidence_at_signal 은 0.45 가 아니다.
- 술어는 반드시 대표 행 고르기(`DISTINCT ON … ORDER BY timestamp DESC, id DESC`) **앞** WHERE 에 둔다 — 뒤에 두면
  같은 라벨의 정상 행 대신 자리표시가 대표가 된 채 빠져 그 칸이 통째로 사라진다(id 가 큰 쪽이 자리표시).

비용(실측 2026-11-19 kr 30일 창): combined 식별 조인 2.0초(자리표시 인터벌 51,793 → combined 43,963) — 일일 스냅숏 300초 한도 안.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger("MarketMCP")

PLACEHOLDER_CONFIDENCE = 0.45   # = 0.4 + 0.2 / 4 (_calculate_enhanced_confidence 입력 NaN 경로)
IDENTIFIABLE_FROM = "2026-10-27"


def _max_intervals() -> int:
    from felpra_trading_mcp.data_collection.core.intervals import MARKET_INTERVALS
    return max(len(v) for v in MARKET_INTERVALS.values())


def interval_rows_sql(col: str = "confidence_at_signal") -> str:
    """인터벌 자리표시 제외 술어 — NULL(10-27 전 · 미기록)은 남긴다."""
    return f"{col} IS DISTINCT FROM {PLACEHOLDER_CONFIDENCE}"


def combined_ids_cte(lower: str, name: str = "ph_c", verified_only: bool = False) -> str:
    """같은 사이클에 자리표시 인터벌 행이 붙은 combined 행 id 집합. lower = 시각 하한 SQL 조각(값 · 자리표시 모두 가능).

    verified_only = 판정된 행(verified = 1)만 — 바깥 집계가 이미 verified = 1 일 때 부분 인덱스(idx_sp_ts_verified)를 타게 한다
    (kr 7일 실측 0.61s → 0.20s).
    """
    ver = " AND c.verified = 1 AND p.verified = 1" if verified_only else ""
    return (f"{name} AS MATERIALIZED ("
            f"SELECT DISTINCT c.id FROM signal_predictions c "
            f"JOIN signal_predictions p ON p.symbol = c.symbol AND p.timestamp = c.timestamp "
            f"AND p.id > c.id AND p.id <= c.id + {_max_intervals()} "
            f"WHERE c.\"interval\" = 'combined' AND p.\"interval\" <> 'combined' "
            f"AND p.confidence_at_signal = {PLACEHOLDER_CONFIDENCE} "
            f"AND c.timestamp > {lower} AND p.timestamp > {lower}{ver})")


def not_combined_sql(id_col: str, name: str = "ph_c") -> str:
    return f"NOT EXISTS (SELECT 1 FROM {name} x_ph WHERE x_ph.id = {id_col})"


def exclude_sql(id_col: str, conf_col: str, name: str = "ph_c") -> str:
    """WHERE 에 붙일 두 술어(AND 로 시작) — 인터벌 자리표시 + 같은 사이클 combined."""
    return f" AND {interval_rows_sql(conf_col)} AND {not_combined_sql(id_col, name)}"


# ─── 건수 (정정 공지의 placeholder_excluded_n) ───────────────────────────
_COUNTS: Dict[str, Dict[str, Any]] = {}
_COUNTS_AT: float = 0.0
_LOCK = threading.Lock()
REFRESH_SEC = 6 * 3600
WINDOW_DAYS = 30
_SCHEMAS = {"crypto": "market_coin", "kr_stock": "market_kr", "us_stock": "market_us"}


def refresh_counts(force: bool = False) -> Optional[Dict[str, Dict[str, Any]]]:
    """MCP 일일 스레드가 부른다(요청 경로 아님) — 6시간마다 시장별 30일 창 자리표시 건수."""
    global _COUNTS_AT
    if not force and time.time() - _COUNTS_AT < REFRESH_SEC:
        return None
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    lower = int(time.time()) - WINDOW_DAYS * 86400
    sql = (f"WITH p AS MATERIALIZED (SELECT symbol, timestamp, id FROM signal_predictions "
           f"WHERE confidence_at_signal = {PLACEHOLDER_CONFIDENCE} AND \"interval\" <> 'combined' AND timestamp > {lower}), "
           f"c AS (SELECT DISTINCT c.id FROM signal_predictions c JOIN p ON p.symbol = c.symbol "
           f"AND p.timestamp = c.timestamp AND p.id > c.id AND p.id <= c.id + {_max_intervals()} "
           f"WHERE c.\"interval\" = 'combined' AND c.timestamp > {lower}) "
           f"SELECT (SELECT count(*) FROM p) AS interval_rows, (SELECT count(*) FROM c) AS combined_rows")
    out: Dict[str, Dict[str, Any]] = {}
    for m, schema in _SCHEMAS.items():
        try:
            conn = open_schema_connection(schema, readonly=True)
        except Exception:
            logger.error("[placeholder_rows] %s open failed", schema, exc_info=True)
            continue
        try:
            conn.execute(f"SET statement_timeout = '{os.environ.get('CALIB_SNAPSHOT_STMT_TIMEOUT', '300s')}'")
            r = conn.execute(sql).fetchone()
            out[m] = {"interval_rows": int(r["interval_rows"] or 0), "combined_rows": int(r["combined_rows"] or 0)}
        except Exception:
            logger.error("[placeholder_rows] %s count failed", schema, exc_info=True)
        finally:
            try:
                conn.close()
            except Exception:  # 닫기 실패는 결과에 영향 없음 (명시적 사유: 커넥션 정리 경로)
                pass
    if out:
        with _LOCK:
            _COUNTS.clear()
            _COUNTS.update(out)
            _COUNTS_AT = time.time()
        logger.info("[placeholder_rows] counts refreshed: %s", out)
    return out


def counts_block() -> Dict[str, Any]:
    """정정 공지에 싣는 모양 — 아직 못 셌으면 by_market = null + 사유."""
    from felpra_trading_mcp.entity.session import iso_utc
    with _LOCK:
        if not _COUNTS:
            return {"by_market": None, "window_days": WINDOW_DAYS,
                    "note": "not counted yet in this server process (refreshed every 6 hours by the daily thread)"}
        return {"by_market": {m: dict(v) for m, v in _COUNTS.items()}, "window_days": WINDOW_DAYS,
                "counted_at": iso_utc(_COUNTS_AT), "identifiable_from": IDENTIFIABLE_FROM}
