# -*- coding: utf-8 -*-
"""[2026-10-21 카나리 T-06 · S2·S3] 정확도 지표의 단일 정의 — 외부 주체 응답에만 (사용자 승인 10-21).

증상(req T-06): global/summary 가 기준선 없는 원시 EMA(credit→us 73.6%)를 "accuracy" 로 내고, 같은 셀을
get_prediction_accuracy 는 "10-01 이후 25.4% vs 다수군 기준선 57.9%" 로 낸다 — 이름은 같고 결론이 반대다.
진단(diag_mcp_canary_followup_phase0_2026_10_21.md §1·§3-6): 정확도 노출 12곳 중 기준선이 있는 곳 4.

규칙(S3):
  - 정확도 값은 기준선과 함께만 나간다. 기준선이 같은 응답 안에 있으면 그 행에 붙이고(baseline),
    없으면 값을 null 로 두고 `{key}_status: "no_baseline"` 을 남긴다(필드는 지우지 않는다 — T-01 원칙).
  - 매크로 예측 셀은 T-06 객체(metric·definition·window·n·value·baseline·skill·status)로 낸다.
  - status 판정(S2 = 둘 다, 엄한 쪽): n < MIN_N → insufficient_sample · value 가 persistence·다수군 **모두**보다
    높으면 skill_proven · 어느 쪽보다도 낮으면 below_baseline · 그 사이 no_skill.
내부 주체(대시보드·Track A·REST·맥미니)는 이 모듈을 거치지 않는다.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("mcps.accuracy_metric")

MIN_N = 30
REQUIRED_FIELDS = ("metric", "definition", "window", "n", "value", "baseline", "skill", "status")
STATUSES = ("skill_proven", "no_skill", "below_baseline", "insufficient_sample", "no_baseline")

# 정확도·적중률로 읽히는 키(성과 지표 win_rate 는 K5 performance_basis 소관이라 제외)
ACCURACY_KEYS = frozenset({
    "accuracy", "hit_rate", "hit_rate_ema", "observed_accuracy", "success_rate", "historical_win_rate",
    "historical_hit_rate", "up_hit_rate", "overall_hit_rate", "accuracy_ema_recent",
    "accuracy_since_label_change", "accuracy_v2_only", "accuracy_window",
})


def has_baseline(d: Dict[str, Any]) -> bool:
    return any(k == "baseline" or k.startswith("baseline_") or k.startswith("base_rate")
               or k in ("persistence_accuracy", "majority_class_baseline") for k in d)


POLICY_NOTE = (
    "Accuracy policy: an accuracy or hit-rate value is shown only together with a baseline. Values without a "
    "baseline in this response are set to null with `<field>_status: no_baseline` (see get_prediction_accuracy "
    "for baselined macro hit rates and skill.cells for signal hit rates)."
)
CELL_DEFINITION = (
    "Hit rate of macro-category regime calls on the target market since the 2026-10-01 label-definition change. "
    "Baselines: persistence (target state at call time kept; cumulative window) and majority class (most common "
    "realized outcome in the same cell and window). status uses the stricter of the two."
)


def status_of(value: Optional[float], n: Optional[int], baselines: List[Optional[float]]) -> str:
    bs = [b for b in baselines if isinstance(b, (int, float))]
    if value is None or not bs:
        return "no_baseline"
    if not n or n < MIN_N:
        return "insufficient_sample"
    if value > max(bs):
        return "skill_proven"
    if value < min(bs):
        return "below_baseline"
    return "no_skill"


def metric_object(*, metric: str, definition: str, window: str, n: Optional[int], value: Optional[float],
                  persistence: Optional[float] = None, majority: Optional[float] = None,
                  persistence_window: Optional[str] = None, n_effective: Optional[float] = None) -> Dict[str, Any]:
    bs = [b for b in (persistence, majority) if isinstance(b, (int, float))]
    st = status_of(value, n, bs)
    obj: Dict[str, Any] = {
        "metric": metric,
        "definition": definition,
        "window": window,
        "n": n,
        "value": value if st != "no_baseline" else None,
        "baseline": {"persistence": persistence, "majority_class": majority, "primary": "max",
                     **({"persistence_window": persistence_window} if persistence_window else {})},
        "skill": round(value - max(bs), 4) if (value is not None and bs) else None,
        "status": st,
    }
    if n_effective is not None:
        obj["n_effective"] = n_effective
    return obj


# 셀마다 반복되는 짧은 정의 — 전문은 응답 최상위 accuracy_definition 에 한 번(셀 25개 × 전문이면 payload 15KB+)
CELL_DEFINITION_SHORT = "macro call hit rate since 2026-10-01 vs persistence and majority baselines (see accuracy_definition)"


def from_prediction_cell(cell: Dict[str, Any]) -> Dict[str, Any]:
    """get_prediction_accuracy summary 셀 → T-06 객체(10-01 이후 창)."""
    return metric_object(
        metric="hit_rate", definition=CELL_DEFINITION_SHORT, window="since_2026-10-01",
        n=cell.get("samples_since_label_change"), value=cell.get("accuracy_since_label_change"),
        persistence=cell.get("persistence_accuracy"), majority=cell.get("majority_class_baseline"),
        persistence_window="cumulative")


# [2026-10-28 카나리 J-01 · KD1] 문구 생성기용 셀 선택 — 외부 셀과 **같은 정의**(T-06 객체)에서 고른다.
#   종전 생성기(followup_questions·next_actions)는 셀 원본의 `accuracy`(기준선 없는 EMA)를 문구에 숫자로 넣어
#   "inflation×coin accuracy=0.23" 이 같은 응답 셀 value 0.037 과 어긋났고, DEPRECATED 셀(commodities→coin
#   "69%")도 인용했다. 숫자는 status 가 below_baseline / skill_proven 인 활성 셀만, 기준선·n 과 함께.
def pick_phrase_cells(summary: Dict[str, Any]) -> Dict[str, Any]:
    """{'weakest': (cat, tgt, lag, obj) | None, 'strongest': … | None} — DEPRECATED·no_baseline·insufficient_sample 제외."""
    weakest = strongest = None
    for cat, targets in (summary or {}).items():
        if not isinstance(targets, dict):
            continue
        for tgt, lags in targets.items():
            if not isinstance(lags, dict):
                continue
            for lag, info in lags.items():
                if not isinstance(info, dict) or info.get("lifecycle_state") == "DEPRECATED":
                    continue
                obj = from_prediction_cell(info)
                if obj.get("skill") is None:
                    continue
                if obj["status"] == "below_baseline" and (weakest is None or obj["skill"] < weakest[3]["skill"]):
                    weakest = (cat, tgt, lag, obj)
                if obj["status"] == "skill_proven" and (strongest is None or obj["skill"] > strongest[3]["skill"]):
                    strongest = (cat, tgt, lag, obj)
    return {"weakest": weakest, "strongest": strongest}


def cell_phrase(obj: Dict[str, Any]) -> str:
    """'10-01 이후 적중 3.7% vs 기준선 53.3%, n=353' — 기준선(엄한 쪽)·n 을 늘 함께."""
    b = obj.get("baseline") or {}
    base = max(v for v in (b.get("persistence"), b.get("majority_class")) if isinstance(v, (int, float)))
    return f"10-01 이후 적중 {obj['value'] * 100:.1f}% vs 기준선 {base * 100:.1f}%, n={obj['n']}"


# ── 매크로 예측 셀 캐시 (global/summary 치환용) ─────────────────────────────
_TTL = 300.0
_CACHE: Dict[str, Any] = {"at": 0.0, "summary": None}
_LOCK = threading.Lock()


def _prediction_cells() -> Optional[Dict[str, Any]]:
    now = time.time()
    with _LOCK:
        if _CACHE["at"] and now - _CACHE["at"] < _TTL:
            return _CACHE["summary"]
    summary = None
    try:
        from felpra_trading_mcp.tools.trust_layer import _get_prediction_accuracy
        data = _get_prediction_accuracy()
        s = data.get("summary") if isinstance(data, dict) else None
        summary = s if isinstance(s, dict) else None
    except Exception:  # 조회 실패 — 셀은 no_baseline 으로 낸다(값을 지어내지 않는다)
        logger.warning("accuracy_metric: prediction cells unavailable", exc_info=True)
    with _LOCK:
        _CACHE.update(at=now, summary=summary)
    return summary


def _global_summary_cells(fd: Dict[str, Any]) -> None:
    pa = fd.get("prediction_accuracy")
    if not isinstance(pa, dict):
        return
    cells = _prediction_cells() or {}
    for cat, by_tgt in pa.items():
        if not isinstance(by_tgt, dict):
            continue
        for tgt, by_lag in by_tgt.items():
            if not isinstance(by_lag, dict):
                continue
            for lag, c in list(by_lag.items()):
                if not isinstance(c, dict):
                    continue
                src = (((cells.get(cat) or {}).get(tgt) or {}).get(lag)) if isinstance(cells, dict) else None
                if isinstance(src, dict):
                    obj = from_prediction_cell(src)
                else:
                    obj = metric_object(metric="ema_hit_rate", definition=CELL_DEFINITION_SHORT, window="ema(~50 calls)",
                                        n=c.get("samples"), value=None)
                obj["ema_recent"] = {"value": c.get("accuracy"), "status": "no_baseline"}
                by_lag[lag] = obj
    fd["accuracy_definition"] = CELL_DEFINITION + " ema_recent = EMA over about the last 50 calls; drift only, not skill."


def _prediction_accuracy_cells(fd: Dict[str, Any]) -> None:
    s = fd.get("summary")
    if not isinstance(s, dict):
        return
    for by_tgt in s.values():
        for by_lag in (by_tgt or {}).values() if isinstance(by_tgt, dict) else ():
            for c in (by_lag or {}).values() if isinstance(by_lag, dict) else ():
                if isinstance(c, dict) and "accuracy_since_label_change" in c:
                    c["accuracy_metric"] = from_prediction_cell(c)
    fd["accuracy_definition"] = CELL_DEFINITION


def _attach_parent_baseline(fd: Dict[str, Any]) -> None:
    """같은 응답 안에 기준선이 있는 경우 그 행에 붙인다 — daily_brief 점수 버킷(시장 base rate) ·
    signal_calibration 버킷(명시 신뢰도) · structure_calibration 행(시장 다수군)."""
    ev = (fd.get("meta") or {}).get("signal_edge_evidence") if isinstance(fd.get("meta"), dict) else None
    if isinstance(ev, dict):
        for blk in ev.values():
            if isinstance(blk, dict) and isinstance(blk.get("base_rate_24h"), (int, float)):
                for b in blk.get("buckets") or []:
                    if isinstance(b, dict) and "hit_rate" in b and not has_baseline(b):
                        b["baseline"] = {"method": "base_rate_24h", "value": blk["base_rate_24h"]}
    markets = fd.get("markets")
    if isinstance(markets, dict):
        for mk in markets.values():
            if not isinstance(mk, dict):
                continue
            blocks = [mk.get("all_intervals")] + list((mk.get("intervals") or {}).values())
            for blk in blocks:
                for b in (blk or {}).get("buckets") or [] if isinstance(blk, dict) else []:
                    if isinstance(b, dict) and "observed_accuracy" in b and not has_baseline(b):
                        mid = _bucket_mid(b.get("bucket"))
                        if mid is not None:
                            b["baseline"] = {"method": "stated_confidence_midpoint", "value": mid}
    base = fd.get("baseline")
    if isinstance(base, dict) and isinstance(base.get("by_market"), dict):
        for r in fd.get("calibration") or []:
            if isinstance(r, dict) and "hit_rate_ema" in r and not has_baseline(r):
                bm = base["by_market"].get(r.get("market_id"))
                if isinstance(bm, dict) and isinstance(bm.get("majority_class_baseline"), (int, float)):
                    r["baseline"] = {"method": "majority_class", "value": bm["majority_class_baseline"],
                                     "window": "market-level validation window (not the EMA window)"}


def _bucket_mid(label: Any) -> Optional[float]:
    if not isinstance(label, str):
        return None
    s = label.strip().lstrip("x0123456789").strip("[]()")
    try:
        lo, hi = (float(x) for x in s.split(","))
    except ValueError:
        return None
    return round((lo + hi) / 2, 3)


def _withhold_unbaselined(o: Any, depth: int = 0) -> int:
    if depth > 40:
        return 0
    n = 0
    if isinstance(o, list):
        for x in o:
            if isinstance(x, (dict, list)):
                n += _withhold_unbaselined(x, depth + 1)
        return n
    if not isinstance(o, dict):
        return 0
    if not has_baseline(o) and "metric" not in o:
        for k in [k for k in o if k in ACCURACY_KEYS]:
            v = o.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                o[k] = None
                o[f"{k}_status"] = "no_baseline"
                n += 1
    for v in o.values():
        if isinstance(v, (dict, list)):
            n += _withhold_unbaselined(v, depth + 1)
    return n


def apply(out: Dict[str, Any], source: str) -> None:
    """외부 응답 제자리 변환."""
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    if source == "market://global/summary":
        _global_summary_cells(fd)
    elif source == "get_prediction_accuracy":
        _prediction_accuracy_cells(fd)
    _attach_parent_baseline(fd)
    n = _withhold_unbaselined(out)
    if n:
        out["accuracy_policy"] = {"withheld_without_baseline": n, "note": POLICY_NOTE}
