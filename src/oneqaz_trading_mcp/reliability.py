# -*- coding: utf-8 -*-
"""[2026-11-02] 시그널·섹터 예측의 신뢰도 블록 — 노출 표면 재설계 P3 (req `ai_brain/main_pc_tasks/req_mcp_surface_tiering.md` §4 P3).

에이전트가 검증 도구를 따로 부르지 않아도 "이 값이 과거에 얼마나 맞았나" 를 같은 응답에서 보게 한다.
**외부 응답에만** 붙인다(경계 변환 `compliance.convert_for_caller` 의 `_apply_skill` 바로 뒤 — score_exposure 가 점수를
`detail` 로 옮기기 전). 내부 소비자(대시보드·LLM)의 응답 모양은 그대로다.

## 근거 (요청마다 다시 계산하지 않는다 — 기존 보정 표를 캐시해 조회만)

- 시그널: `mcp_analytics.signal_calibration_daily` variant `score_raw_h24` (ledger_integrity.snapshot_score_calibration,
  하루 1회 적재) — combined 인터벌 · 위쪽(점수 ≥ 0) 예측 · (종목, 30분 창) 최신 1행 · 최근 30일 · 24시간 판정.
  읽기 = `confidence_calibration._get_score_evidence()`(600초 캐시). 버킷 = signal_score 0.1 단위(0.6 이상은 한 칸).
  기준선 = 같은 스냅샷·같은 시장 표본의 다수 결과 비율 max(p, 1-p) (skill_cells 와 같은 정의 — '항상 더 흔한 쪽을
  찍었을 때' 의 적중률). 아래쪽(음수) 점수·combined 밖 인터벌은 측정되지 않는다 → insufficient.
- 섹터(구조) 예측: `trust_layer._structure_skill_baseline` — 시장별 적중률 vs 다수 클래스 기준선(get_structure_calibration
  과 같은 계산), 600초 캐시.

## 판정 (요청서 §4 P3-3)

ci95 하한 > 기준선 → skill · ci95 상한 < 기준선 → below_baseline · 그 사이 → near_baseline · n < MIN_N → insufficient.
ci95 = Wilson(명목 n). ⚠️ 겹치는 24시간 창이라 명목 n 은 독립 표본보다 크다 — 그래서 시장 단위 skill 셀
(skill_cells, 일자 클러스터 부트스트랩)이 skill_proven 이 아니면 버킷 판정 'skill' 은 near_baseline 으로 낮추고
`capped_by` 에 적는다(구간 하나가 우연히 기준선 위로 나오는 것을 실력으로 말하지 않게).

## 크기

단일 항목(explain_decision·get_symbol_context)은 전체 블록, 목록(get_signals·get_daily_brief)은 행마다 bucket·verdict·n
압축형 + 최상위 `reliability_table` 에 버킷별 전체 블록 1번(32KB 예산 — payload_budget).
"""
from __future__ import annotations

import logging
import math
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("MarketMCP")

_CACHE_TTL_SEC = 600
_lock = threading.Lock()
_STRUCT_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}

SIGNAL_SOURCES = frozenset({"get_signals", "explain_decision", "get_symbol_context", "get_daily_brief"})
_LIST_SOURCES = frozenset({"get_signals", "get_daily_brief"})
_STRUCTURE_SOURCE_RE = re.compile(r"^(get_group_context|market://(structure/all|[^/]+/structure(/group/[^/]+)?))$")
_MARKET_ALIASES = {"crypto": "crypto", "coin": "crypto", "kr_stock": "kr_stock", "kr": "kr_stock",
                   "us_stock": "us_stock", "us": "us_stock"}
# combined 행이라고 볼 수 있는 부모 키(행에 interval 이 없을 때) — explain_decision.signal · symbol_context.combined
_COMBINED_PARENT_KEYS = frozenset({"combined", "signal"})
# 행에 interval 이 없으면 combined 로 보는 출처 — 둘 다 combined 행 하나를 설명·요약한다
_COMBINED_SOURCES = frozenset({"explain_decision", "get_daily_brief"})
# combined 가 아닌 인터벌·역할 이름(부모 키로 나타난다 — symbol_context.signal.{5m,timing,...})
_OTHER_INTERVALS = frozenset({"5m", "15m", "30m", "240m", "1d", "timing", "trend", "swing", "regime"})
_STRUCTURE_DIRECTIONS = frozenset({"bullish", "bearish", "neutral"})

DEFINITION = (
    "reliability = how often signals in the same score bucket were right 24 hours later (combined interval, "
    "up-side scores, last 30 days), against baseline_24h = the hit rate of always guessing the more common "
    "outcome in the same market and window. verdict: skill (ci95 above baseline), near_baseline, below_baseline "
    "(ci95 below baseline), insufficient (n below the minimum sample or not measured). ci95 is a Wilson interval "
    "on overlapping 24-hour windows, so it is optimistic; a bucket is not called skill unless the market-level "
    "skill cell is skill_proven."
)
STRUCTURE_DEFINITION = (
    "reliability = hit rate of sector / ETF-group direction calls in this market against the majority-class "
    "baseline (always predicting the most common outcome), all judged intervals — the same numbers as "
    "get_structure_calibration.baseline."
)


def _min_n() -> int:
    from oneqaz_trading_mcp.skill_cells import MIN_N
    return int(MIN_N)


def wilson_ci95(hits: int, n: int) -> Optional[List[float]]:
    if n <= 0:
        return None
    z = 1.959964
    p = hits / n
    den = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


def verdict(n: int, ci: Optional[List[float]], baseline: Optional[float]) -> str:
    if n < _min_n() or ci is None or baseline is None:
        return "insufficient"
    if ci[0] > baseline:
        return "skill"
    if ci[1] < baseline:
        return "below_baseline"
    return "near_baseline"


def _pretty_bucket(label: str) -> str:
    m = re.match(r"^x2\[([0-9.]+),([0-9.]+|inf)\)$", label or "")
    if not m:
        return label
    return f"{m.group(1)}+" if m.group(2) == "inf" else f"{m.group(1)}-{m.group(2)}"


def _market_capped(market: str) -> Optional[str]:
    """시장 단위 skill 셀이 skill_proven 이 아니면 그 상태(버킷 'skill' 을 낮추는 이유). 표가 없으면 'unknown'."""
    try:
        from oneqaz_trading_mcp.skill_cells import cell_status
        st = cell_status(market, "combined", None).get("status")
    except Exception:
        logger.error("[reliability] skill cell 조회 실패 — %s", market, exc_info=True)
        st = "unknown"
    return None if st == "skill_proven" else f"market_skill_cell_{st}"


def signal_table(market: str) -> Optional[Dict[str, Dict[str, Any]]]:
    """시장의 버킷별 전체 블록 {label: block}. 근거 표가 없으면 None."""
    from oneqaz_trading_mcp.confidence_calibration import _get_score_evidence
    ev = _get_score_evidence().get(market)
    if not ev or not ev.get("n"):
        return None
    pool = ev["hits"] / ev["n"]
    baseline = round(max(pool, 1 - pool), 4)
    cap = _market_capped(market)
    out: Dict[str, Dict[str, Any]] = {}
    for label, (n, hits) in sorted(ev["buckets"].items()):
        ci = wilson_ci95(int(hits), int(n))
        v = verdict(int(n), ci, baseline)
        blk: Dict[str, Any] = {
            "bucket": _pretty_bucket(label), "bucket_basis": "signal_score",
            "hit_rate_24h": round(hits / n, 4) if n else None, "baseline_24h": baseline,
            "baseline_kind": "majority_class", "n": int(n), "ci95": ci, "verdict": v, "as_of": ev["day"],
        }
        if v == "skill" and cap:
            blk["verdict"] = "near_baseline"
            blk["capped_by"] = cap
        out[label] = blk
    return out


def signal_block(market: Optional[str], score: Any, interval: Optional[str]) -> Dict[str, Any]:
    """신호 1건의 블록. 측정 밖이면 insufficient + reason (숫자를 지어내지 않는다)."""
    from oneqaz_trading_mcp.confidence_calibration import score_bucket_label
    if market is None:
        return {"verdict": "insufficient", "n": 0, "reason": "market unknown"}
    if interval in _OTHER_INTERVALS:
        return {"verdict": "insufficient", "n": 0,
                "reason": "only the combined interval is measured at the 24-hour horizon"}
    if interval != "combined":
        return {"verdict": "insufficient", "n": 0, "reason": "interval not identified for this score"}
    try:
        s = float(score)
    except (TypeError, ValueError):
        return {"verdict": "insufficient", "n": 0, "reason": "no score"}
    if s != s:  # NaN
        return {"verdict": "insufficient", "n": 0, "reason": "no score"}
    if s < 0:
        return {"verdict": "insufficient", "n": 0, "reason": "down-side (negative) scores are not measured"}
    table = signal_table(market) or {}
    label = score_bucket_label(s)
    blk = table.get(label or "")
    if blk is None:
        return {"bucket": _pretty_bucket(label or ""), "verdict": "insufficient", "n": 0,
                "reason": "no judged signals in this score bucket"}
    return dict(blk)


def _structure_baselines() -> Dict[str, Any]:
    now = time.time()
    with _lock:
        if _STRUCT_CACHE["data"] is not None and now - float(_STRUCT_CACHE["ts"]) < _CACHE_TTL_SEC:
            return _STRUCT_CACHE["data"]  # type: ignore[return-value]
    try:
        from oneqaz_trading_mcp.tools.trust_layer import _structure_skill_baseline
        data = (_structure_skill_baseline(None) or {}).get("by_market") or {}
    except Exception:
        logger.error("[reliability] 구조 기준선 조회 실패", exc_info=True)
        data = {}
    with _lock:
        _STRUCT_CACHE["ts"], _STRUCT_CACHE["data"] = now, data
    return data


def structure_block(market: Optional[str]) -> Dict[str, Any]:
    if market is None:
        return {"verdict": "insufficient", "n": 0, "reason": "market unknown"}
    b = _structure_baselines().get(market)
    if not b:
        return {"verdict": "insufficient", "n": 0, "reason": "no judged structure predictions"}
    n = int(b.get("n") or 0)
    acc = float(b.get("accuracy") or 0.0)
    base = b.get("majority_class_baseline")
    ci = wilson_ci95(int(round(acc * n)), n)
    return {"basis": "sector_direction_calls", "hit_rate": round(acc, 4), "baseline": base,
            "baseline_kind": "majority_class", "n": n, "ci95": ci, "verdict": verdict(n, ci, base)}


# ---------------------------------------------------------------------------
# 경계 변환 단계 (외부 응답)
# ---------------------------------------------------------------------------
def _norm(v: Any) -> Optional[str]:
    return _MARKET_ALIASES.get(str(v).lower()) if v else None


def _root_market(out: Dict[str, Any], source: str) -> Optional[str]:
    m = re.match(r"^market://([^/]+)/", source or "")
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else {}
    ent = out.get("entity") if isinstance(out.get("entity"), dict) else {}
    return ((_norm(m.group(1)) if m else None) or _norm(fd.get("market_id")) or _norm(ent.get("market"))
            or _norm(out.get("market_id")) or _norm(out.get("market")))


def apply(out: Any, source: str) -> None:
    """외부 응답에 신뢰도 블록을 붙인다(제자리). 실패는 크게 로그하되 응답은 막지 않는다(블록 부재 = 정보 없음)."""
    if not isinstance(out, dict):
        return
    try:
        if source in SIGNAL_SOURCES:
            _apply_signals(out, source)
        elif _STRUCTURE_SOURCE_RE.match(source or ""):
            _apply_structure(out, source)
    except Exception:
        logger.error("[reliability] 블록 부착 실패 — source=%s", source, exc_info=True)


def _apply_signals(out: Dict[str, Any], source: str) -> None:
    compact = source in _LIST_SOURCES
    used: Dict[str, Dict[str, Dict[str, Any]]] = {}

    def walk(o: Any, market: Optional[str], parent: Optional[str], depth: int) -> None:
        if depth > 30:
            return
        if isinstance(o, list):
            for x in o[:500]:
                walk(x, market, parent, depth + 1)
            return
        if not isinstance(o, dict):
            return
        market = _norm(o.get("market_id")) or _norm(o.get("market")) or market
        if "signal_score" in o and "reliability" not in o:
            iv = o.get("interval") or ("combined" if parent in _COMBINED_PARENT_KEYS or source in _COMBINED_SOURCES
                                       else parent)
            blk = signal_block(market, o.get("signal_score"), iv)
            if compact and blk.get("hit_rate_24h") is not None:
                used.setdefault(market or "?", {})[blk["bucket"]] = blk
                o["reliability"] = {"bucket": blk["bucket"], "verdict": blk["verdict"], "n": blk["n"]}
            else:
                o["reliability"] = blk
        for k, v in o.items():
            if k != "reliability" and isinstance(v, (dict, list)):
                walk(v, market, k, depth + 1)

    walk(out, _root_market(out, source), None, 0)
    if used:
        out["reliability_table"] = {"definition": DEFINITION,
                                    "by_market": {m: list(b.values()) for m, b in used.items()}}
    elif _has_key(out, "reliability"):
        out["reliability_definition"] = DEFINITION


def _apply_structure(out: Dict[str, Any], source: str) -> None:
    markets: Dict[str, Dict[str, Any]] = {}

    def walk(o: Any, market: Optional[str], depth: int) -> None:
        if depth > 30:
            return
        if isinstance(o, list):
            for x in o[:2000]:
                walk(x, market, depth + 1)
            return
        if not isinstance(o, dict):
            return
        market = _norm(o.get("market_id")) or _norm(o.get("market")) or market
        # 섹터 방향 값 — 인터벌별 direction(구조 예측 원장이 판정하는 값)과 그룹 요약 regime_dominant(structure/all)
        d = o.get("direction") if "direction" in o else o.get("regime_dominant")
        if isinstance(d, str) and d.lower() in _STRUCTURE_DIRECTIONS and "reliability" not in o \
                and ("regime_avg" in o or "symbol_count" in o or "confidence" in o):
            if market not in markets:
                markets[market or "?"] = structure_block(market)
            b = markets[market or "?"]
            o["reliability"] = {"verdict": b["verdict"], "n": b["n"]}
        for k, v in o.items():
            if k == "reliability" or not isinstance(v, (dict, list)):
                continue
            walk(v, _norm(k) or market, depth + 1)

    walk(out, _root_market(out, source), 0)
    if markets:
        out["structure_reliability"] = {"definition": STRUCTURE_DEFINITION, "by_market": markets}


def _has_key(obj: Any, key: str, depth: int = 0) -> bool:
    if depth > 40:
        return False
    if isinstance(obj, dict):
        return key in obj or any(_has_key(v, key, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_key(v, key, depth + 1) for v in obj)
    return False
