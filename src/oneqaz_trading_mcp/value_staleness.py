# -*- coding: utf-8 -*-
"""[2026-10-21 카나리 T-09 · S10] 거시 지표 값 정체 표기 — 외부 주체 응답에만 (사용자 승인 10-21, 허용 횟수 = 제안서 권고값).

배경(req T-09): USD/KRW 가 정확히 1,330.0 이라 갱신 실패가 의심됐다. 진단(diag §3-9): 정체가 아니라 10-20 봉 실측값 —
하지만 "도착은 했는데 값이 그대로" 인 경우를 data_freshness(도착 시각)는 잡지 못한다. 30일 47심볼 최장 동일 종가 런 =
CNY=X 4일(국경절) · 2일 11건(SHY·SGOV·BIL 등 현금성 ETF 는 2일 동일이 정상 범위).

규칙(S10): 1d 봉 종가가 평일 기준 연속 N 회를 넘게 같으면 그 행에 `value_unchanged_since`(같은 값이 시작된 봉 날짜)와
`quality_flags: ["possibly_stale_value"]`. N = FX·지수·선물 2, 그 밖(채권·현금성 ETF 등) 3. 주말 봉은 세지 않는다.
휴장일 동일값(예: 국경절)도 표기된다 — 그 기간 값이 실제로 변하지 않았다는 뜻이라 "possibly" 로 둔다.
대상 = market://global/category/{category} 의 by_symbol 1d 행(종가 노출 지점). 내부 주체는 거치지 않는다.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("mcps.value_staleness")

_SOURCE_RE = re.compile(r"^market://global/category/[^/]+$")
LOOKBACK_BARS = 15
_TTL = 600.0
_CACHE: Dict[str, Tuple[float, Optional[Dict[str, Any]]]] = {}
_LOCK = threading.Lock()


def allowed_repeats(symbol: str) -> int:
    s = symbol or ""
    return 2 if (s.endswith("=X") or s.endswith("=F") or s.startswith("^")) else 3


def run_info(closes: List[Tuple[int, float]]) -> Tuple[int, Optional[int]]:
    """(timestamp, close) 오름차순 — 평일 봉만 세어 마지막 값과 같은 연속 길이와 그 시작 봉 timestamp."""
    wk = [(ts, c) for ts, c in closes if datetime.fromtimestamp(ts, tz=timezone.utc).weekday() < 5]
    if not wk:
        return 0, None
    last = wk[-1][1]
    n, start = 0, None
    for ts, c in reversed(wk):
        if c is None or abs(c - last) > 1e-9 * max(1.0, abs(last)):
            break
        n += 1
        start = ts
    return n, start


def _closes(symbols: List[str]) -> Optional[Dict[str, List[Tuple[int, float]]]]:
    key = ",".join(sorted(symbols))
    now = time.time()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < _TTL:
            return hit[1]
    out: Optional[Dict[str, List[Tuple[int, float]]]] = None
    try:
        from oneqaz_trading_mcp.shared.db.compat import open_schema_connection
        conn = open_schema_connection("market_global", readonly=True)
        try:
            rows = conn.execute(
                """
                SELECT symbol, timestamp, close FROM (
                    SELECT symbol, timestamp, close,
                           row_number() OVER (PARTITION BY symbol ORDER BY timestamp DESC) AS rn
                      FROM candles
                     WHERE interval = '1d' AND symbol = ANY(%s) AND close IS NOT NULL AND close <> 'NaN'::float8
                ) x WHERE rn <= %s ORDER BY symbol, timestamp
                """,
                (list(symbols), LOOKBACK_BARS),
            ).fetchall()
        finally:
            conn.close()
        out = {}
        for r in rows:
            out.setdefault(r["symbol"], []).append((int(r["timestamp"]), float(r["close"])))
    except Exception:  # 조회 실패 — 표기하지 않는다(값을 지어내지 않는다). 경고만
        logger.warning("value_staleness: candle lookup failed", exc_info=True)
    with _LOCK:
        _CACHE[key] = (now, out)
    return out


def apply(out: Dict[str, Any], source: str) -> None:
    if not _SOURCE_RE.match(source or ""):
        return
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    by = fd.get("by_symbol")
    if not isinstance(by, dict) or not by:
        return
    closes = _closes([s for s in by if isinstance(s, str)])
    if closes is None:
        return
    flagged = 0
    for sym, rows in by.items():
        n, start = run_info(closes.get(sym) or [])
        if n <= allowed_repeats(sym) or start is None:
            continue
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and r.get("interval") == "1d":
                r["value_unchanged_since"] = datetime.fromtimestamp(start, tz=timezone.utc).date().isoformat()
                r["value_unchanged_bars"] = n
                flags = list(r.get("quality_flags") or [])
                if "possibly_stale_value" not in flags:
                    flags.append("possibly_stale_value")
                r["quality_flags"] = flags
                flagged += 1
    fd["value_change_check"] = {
        "rule": ("A 1d close repeated on more than N consecutive weekday bars is flagged possibly_stale_value "
                 "(N = 2 for FX, indices and futures; 3 for bond and cash-like ETFs). Arrival freshness is separate."),
        "flagged_rows": flagged,
    }
