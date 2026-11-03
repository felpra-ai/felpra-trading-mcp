# -*- coding: utf-8 -*-
"""[2026-10-23 카나리 Z-06 · ZD7] 종목 lead-lag(symbol_peer_links) 응답 표기 — 후보 정의·구조적 제외·배치 신선도.

진단(§2-6): 10-15 의 NVDA 링크는 05-06 계산 행이었고 10-16·10-18 '최신 배치만' 필터가 정상 제외했다. 빈 응답이
"관계 없음" 으로 읽히지 않도록 무엇을 검정했는지(후보 쌍), 무엇은 계산 자체가 불가한지(구조적 제외), 서빙 배치가
언제 것인지를 함께 싣는다.

ZD7(b)(10-23): writer 가 실행마다 `agent_history.symbol_peer_runs` 1행(통과 0건 실행 포함)을 남긴다. 실행 원장이
있으면 '현재 배치' = 최신 실행이 기록한 링크(computed_at = 그 실행의 finished_at — 같은 트랜잭션)이고, 사유별 탈락·
구조적 제외도 그 실행의 실측이다. 원장에 이 시장 실행이 아직 없으면 종전 규칙(최신 computed_at 의 1시간 안)과
10-23 실측 상수를 쓰고 그렇다고 적는다.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from agent_history.core.symbol_peer import DEFAULTS as _W   # writer 정본 상수(하드코딩 금지)

STALE_BATCH_SEC = 24 * 3600   # writer 주기 약 6h(intel downstream) × 4

LATEST_RUN_SQL = (
    "SELECT finished_at, status, symbols_considered, symbols_with_data, tests_total, rejected_n_below_min, "
    "rejected_zero_variance, rejected_below_corr, near_threshold, kept, by_lag "
    "FROM agent_history.symbol_peer_runs WHERE market = ? ORDER BY finished_at DESC LIMIT 1"
)

# 실행 원장이 없을 때만 — 진단 실측(2026-10-23, 같은 함수 읽기 전용 재실행): 장중만 봉이 있는 시장에서 lag 240 은
# 14일 창의 표본이 min_samples 미만 — kr·us 각 870 검정(= 30×29, lag 240 전체). coin(24h)은 해당 없음.
_STRUCTURAL_MEASURED_1023 = {"kr_stock": [240], "us_stock": [240]}
_STRUCT_DETAIL = ("Every pair at this lag had fewer than min_samples aligned returns in the window, so it is never "
                  "tested (session-only 15m bars).")


def _norm(market: str) -> str:
    m = str(market or "").lower()
    return "crypto" if m in ("coin", "crypto") else m


def candidate_pairs() -> Dict[str, Any]:
    n = int(_W["top_symbols"])
    lags = list(_W["lags_minutes"])
    pairs = n * (n - 1)
    return {
        "universe": f"top {n} symbols by average {_W['interval']} volume over {_W['lookback_days']} days",
        "ordered_pairs": pairs,
        "lags_minutes": lags,
        "tests_per_run": pairs * len(lags),
        "kept_when": f"|r| >= {_W['min_abs_corr']} and n >= {_W['min_samples']} "
                     "(no p-value or multiple-testing correction)",
    }


def _epoch(v: Any) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, datetime):
        return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).timestamp()
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def _iso(v: Any) -> Any:
    return v.isoformat() if hasattr(v, "isoformat") else v


def batch_cutoff(run: Optional[Dict[str, Any]], newest_link_at: Any) -> Any:
    """'현재 배치' 하한 — 최신 실행의 finished_at(실행 원장) 또는 최신 링크 computed_at − 1h(원장 없음)."""
    if run and run.get("finished_at") is not None:
        return run["finished_at"]
    if newest_link_at is None:
        return None
    if isinstance(newest_link_at, datetime):
        return newest_link_at - timedelta(hours=1)
    t = _epoch(newest_link_at)
    return None if t is None else datetime.fromtimestamp(t - 3600, tz=timezone.utc)


def stale_gap(batch_at: Any, now: Optional[float] = None, run: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    ref = run.get("finished_at") if run else batch_at
    t = _epoch(ref)
    if t is None:
        return None
    age = (now if now is not None else datetime.now(timezone.utc).timestamp()) - t
    if age <= STALE_BATCH_SEC:
        return None
    if run:
        detail = (f"The peer-link writer last ran {age / 3600:.0f}h ago (it normally runs about every 6h); the links "
                  "shown are from that run and have not been rechecked since.")
    else:
        detail = (f"The newest stored peer-link batch is {age / 3600:.0f}h old. The writer runs about every 6h but "
                  "did not record runs that kept no pair before 2026-10-23, so later runs may have found no link "
                  "at all; these rows are the last ones that passed, not a current confirmation.")
    return {"section": "peer_links", "reason": "stale_batch", "detail": detail}


def no_links_gap(run: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """최신 실행이 통과 0건 — 빈 목록은 '관계 없음' 이 아니라 '이번 실행에서 기준을 넘은 쌍 없음'."""
    if not run or int(run.get("kept") or 0) > 0:
        return None
    st = run.get("status")
    if st and st != "ok":
        detail = f"The latest peer-link run ({_iso(run.get('finished_at'))}) could not test pairs: {st}."
    else:
        detail = (f"The latest peer-link run ({_iso(run.get('finished_at'))}) tested {run.get('tests_total')} pairs "
                  f"and kept none (|r| below {_W['min_abs_corr']}: {run.get('rejected_below_corr')}; "
                  f"n below {_W['min_samples']}: {run.get('rejected_n_below_min')}). Older links are not served.")
    return {"section": "peer_links", "reason": "no_links_latest_run", "detail": detail}


def _structural(market: str, run: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if run and isinstance(run.get("by_lag"), dict):
        lags = sorted(int(l) for l, d in run["by_lag"].items()
                      if int((d or {}).get("tests") or 0) > 0
                      and int((d or {}).get("n_below_min") or 0) == int((d or {}).get("tests") or 0))
        src = "latest_run"
    else:
        lags = _STRUCTURAL_MEASURED_1023.get(_norm(market), [])
        src = "measured_2026_10_23"
    return [{"lag_minutes": l, "reason": "n_below_min_samples", "detail": _STRUCT_DETAIL, "source": src} for l in lags]


def run_summary(run: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not run:
        return None
    return {
        "finished_at": _iso(run.get("finished_at")),
        "status": run.get("status"),
        "symbols_considered": run.get("symbols_considered"),
        "symbols_with_data": run.get("symbols_with_data"),
        "tests_total": run.get("tests_total"),
        "kept": run.get("kept"),
    }


def basis(market: str, batch_at: Any, run: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "latest_batch_at": _iso(run.get("finished_at")) if run else _iso(batch_at),
        "candidate_pairs": candidate_pairs(),
        "structural_exclusions": _structural(market, run),
        "latest_run": run_summary(run),
    }
    if run:
        out["per_reason_rejections"] = {
            "n_below_min_samples": run.get("rejected_n_below_min"),
            "zero_variance": run.get("rejected_zero_variance"),
            "below_min_abs_corr": run.get("rejected_below_corr"),
            "near_threshold_within_0_05": run.get("near_threshold"),
        }
        out["batch_rule"] = "links written by the latest writer run (same transaction as its run record)"
    else:
        out["per_reason_rejections"] = "not recorded yet for this market (run ledger started 2026-10-23)"
        out["batch_rule"] = "rows within 1h of the newest computed_at (no run recorded yet)"
    return out
