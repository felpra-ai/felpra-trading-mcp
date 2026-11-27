# -*- coding: utf-8 -*-
"""[2026-10-21 카나리 T-10 · S11] get_prediction_accuracy 외부 기본 응답 축소 — 외부 주체 응답에만 (사용자 승인 10-21).

증상(req T-10): 기본 응답 55KB(1단계 T-06 객체 추가 후 66KB)로 클라이언트 한도를 넘어 파일로 빠졌다. 구성(진단 §3-10):
summary 셀 25 × 약 1.7KB(셀당 필드 33개) · meta 8.2KB(정의·changelog 문장) · known_biases 3.6KB · anti_predictive_cells 3.9KB.

규칙(S11): `compact`(기본 true) — 셀 = T-06 객체(accuracy_metric) + 판정에 필요한 4필드, meta·known_biases·ledger_health·
signal_gauge_v2 는 포인터(`compact=false` 로 전체), anti_predictive_cells 는 skill 하위 5개 요약. `forecast_only`·`limit` ·
`total/returned/truncated`. 예산 = 12KB([D 6.9]).
내부 주체(ReactAgent `llm_factory/agentic/tool_registry.py` 등)는 요청 표식을 떼고 원 응답 그대로 받는다.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

BUDGET_BYTES = 12_000
FULL_POINTER = "Compact view; compact=false returns every per-cell field and the omitted blocks."


# 셀마다 같은 값은 응답 최상위 accuracy_metric_common 에 한 번만(셀 25개 × 반복이 예산의 1/3 이었다)
_COMMON_BASELINE = {"primary": "max", "persistence_window": "cumulative"}


def _compact_cell(c: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if c.get("horizon_type") not in (None, "forecast"):
        out["horizon_type"] = c.get("horizon_type")       # 기본값(forecast)은 생략
    if c.get("lifecycle_state") not in (None, "ACTIVE"):
        out["lifecycle_state"] = c.get("lifecycle_state")  # 기본값(ACTIVE)은 생략
    m = c.get("accuracy_metric")
    if isinstance(m, dict):
        m = dict(m)
        m["definition"] = "ref:top"   # 전문 = 응답 accuracy_definition
        m["window"] = "ref:top"       # = accuracy_metric_common.window
        if isinstance(m.get("baseline"), dict):
            m["baseline"] = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in m["baseline"].items()
                             if _COMMON_BASELINE.get(k) != v}
        out["accuracy_metric"] = m
    elif "skill_score" in c:
        out["skill_score"] = c.get("skill_score")          # 지표 객체가 없는 셀(nowcast)만
    return out


def apply(out: Dict[str, Any], source: str, view: Optional[Dict[str, Any]]) -> None:
    if source != "get_prediction_accuracy":
        return
    v = view or {}
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    s = fd.get("summary")
    if not isinstance(s, dict):
        return
    compact = v.get("compact", True) is not False
    forecast_only = bool(v.get("forecast_only"))
    try:
        limit = int(v["limit"]) if v.get("limit") is not None else None
    except (TypeError, ValueError):
        limit = None
    cells: List[tuple] = []
    for cat, by_tgt in s.items():
        for tgt, by_lag in (by_tgt or {}).items() if isinstance(by_tgt, dict) else ():
            for lag, c in (by_lag or {}).items() if isinstance(by_lag, dict) else ():
                if isinstance(c, dict) and not (forecast_only and c.get("horizon_type") != "forecast"):
                    cells.append((cat, tgt, lag, c))
    total = len(cells)
    kept = cells[:limit] if limit is not None and limit >= 0 else cells
    new: Dict[str, Any] = {}
    for cat, tgt, lag, c in kept:
        new.setdefault(cat, {}).setdefault(tgt, {})[lag] = _compact_cell(c) if compact else c
    fd["summary"] = new
    fd["cells"] = {"total": total, "returned": len(kept), "truncated": len(kept) < total,
                   "forecast_only": forecast_only, "limit": limit}
    if not compact:
        out["response_view"] = {"compact": False}
        return
    meta = fd.get("meta") if isinstance(fd.get("meta"), dict) else {}
    lab = meta.get("label_definition_change")
    # 출력 스키마(mcps/schemas.py PredictionAccuracyMeta) 필수 키는 남긴다 — interpretation 만 포인터로 줄인다
    fd["meta"] = {
        "total_category_target_lag_cells": meta.get("total_category_target_lag_cells", total),
        "total_samples": meta.get("total_samples", 0),
        "sample_count_filter": meta.get("sample_count_filter", ""),
        "source": meta.get("source", ""),
        "baseline_accuracy": meta.get("baseline_accuracy", 0.333),
        "interpretation": "Judge each cell by accuracy_metric.status (baselines inside). Full text: compact=false.",
        "schema_version": meta.get("schema_version"),
        "primary_baseline": meta.get("primary_baseline"),
        "label_definition_change_at": lab.get("at") if isinstance(lab, dict) else None,
        "docs_ref": FULL_POINTER,
    }
    # anti_predictive_cells 는 셀 status(below_baseline)와 같은 정보 — compact 에선 개수만(예산 12KB 여유 확보, 10-22)
    anti = fd.get("anti_predictive_cells")
    if isinstance(anti, list):
        fd["anti_predictive_cells"] = {"omitted_in_compact_view": True, "count": len(anti)}
    for k in ("known_biases", "ledger_health", "signal_gauge_v2"):
        if k in fd:
            fd[k] = {"omitted_in_compact_view": True}
    fd["accuracy_metric_common"] = {"window": "since_2026-10-01", "baseline": dict(_COMMON_BASELINE),
                                    "omitted_defaults": {"horizon_type": "forecast", "lifecycle_state": "ACTIVE"}}
    # 정확도 정책 고지는 남은 응답에 실제로 보류된 값이 있을 때만(생략된 블록 때문이면 뗀다)
    if isinstance(out.get("accuracy_policy"), dict) and '_status": "no_baseline"' not in _dumps(fd):
        out.pop("accuracy_policy", None)
    out["response_view"] = {"compact": True, "budget_bytes": BUDGET_BYTES}


def _dumps(o: Any) -> str:
    return json.dumps(o, ensure_ascii=False, default=str)
