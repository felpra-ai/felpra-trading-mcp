# -*- coding: utf-8 -*-
"""[2026-10-26 카나리 payload · WD4] global/summary `prediction_accuracy` 외부 요약 (사용자 승인 10-26).

진단(10-26 §6): global/summary 35.9KB 중 prediction_accuracy 11.0KB — 카테고리 × 시장 × 지평 셀마다 같은 정의 문장·
기준선 객체·ema_recent 를 반복한 get_prediction_accuracy 와 같은 원표다(10-21 S2·S3 accuracy_metric 이 만든 객체).

외부 규칙: accuracy_metric 이 셀을 T-06 객체로 바꾼 **뒤**에, 셀마다 한 행
{category, target_market, horizon, n, value, baseline, skill, status} 로 줄이고 원표는 get_prediction_accuracy 포인터로.
정의는 응답 1회(`accuracy_definition` — accuracy_metric 이 이미 싣는다). baseline = 엄한 쪽(persistence·다수군 중 큰 값,
accuracy_metric 의 status 판정과 같은 기준). 값을 새로 계산하지 않는다 — 셀의 값을 옮길 뿐.
global/summary 는 Track A·글로벌 에이전트가 JSON 파일로 직접 읽는다 — 이 모듈은 외부 응답만 바꾼다.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

SOURCE = "market://global/summary"
SEE = "get_prediction_accuracy (full cells with both baselines and the recent EMA)"


def _baseline(b: Any) -> Optional[float]:
    if not isinstance(b, dict):
        return b if isinstance(b, (int, float)) else None
    vals = [b.get(k) for k in ("persistence", "majority_class") if isinstance(b.get(k), (int, float))]
    return round(max(vals), 4) if vals else None


def summarize(pa: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for cat, by_tgt in pa.items():
        if not isinstance(by_tgt, dict):
            continue
        for tgt, by_lag in by_tgt.items():
            if not isinstance(by_lag, dict):
                continue
            for lag, c in by_lag.items():
                if not isinstance(c, dict):
                    continue
                rows.append({"category": cat, "target_market": tgt, "horizon": lag, "n": c.get("n"),
                             "value": c.get("value"), "baseline": _baseline(c.get("baseline")),
                             "skill": c.get("skill"), "status": c.get("status")})
    return rows


def apply(out: Dict[str, Any], source: str) -> None:
    if source != SOURCE:
        return
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    pa = fd.get("prediction_accuracy")
    if not isinstance(pa, dict):
        return
    rows = summarize(pa)
    if not rows:
        return
    del fd["prediction_accuracy"]
    fd["prediction_accuracy_summary"] = rows
    counts: Dict[str, int] = {}
    for r in rows:
        counts[str(r["status"])] = counts.get(str(r["status"]), 0) + 1
    fd["prediction_accuracy_summary_basis"] = {
        "row": "one row per category x target market x horizon; baseline = the stricter of persistence and "
               "majority class (the same rule that sets status)",
        "status_counts": counts,
        "see": SEE,
    }
