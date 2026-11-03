# -*- coding: utf-8 -*-
"""[2026-10-21 카나리 T-01 · S4] 필터로 줄거나 비워진 목록의 사유 — `{key}_filter` 단일 모양 (사용자 승인 10-21).

증상(req T-01): 실력 게이트가 daily_brief `top_ranked_signals`·`last_session_signals` 를 전부 걸러 빈 목록이 됐는데
사유가 없어 "데이터 없음·장애" 로 읽혔다. 사유 모양은 5갈래였다(excluded_from_ranking · ranking_skill_gate ·
*_excluded_insufficient_sample · excluded · withheld_*).

구조(진단 §3-1 함정): daily_brief 는 원천에서 거르므로 외부 입구에 도착할 때 이미 비어 있다 — 입구는 무엇이 빠졌는지
모른다. 그래서 필터가 같은 dict 에 `_filters: {list_key: [spec, ...]}` 표식을 싣고, 외부 입구(compliance.convert_for_caller)가
`hoist` 로 `{list_key}_filter` 로 올린다. 외부 경계 안의 필터(compliance·quality_gate)는 `add` 로 바로 붙인다.
기존 5갈래 키는 한 릴리스 병존(제안서 S4) — 제거는 다음 릴리스.
내부 주체는 `_filters` 를 떼고 받는다(compliance._strip_external_markers).
"""
from __future__ import annotations

from typing import Any, Dict, Optional

MARKER = "_filters"
SEE_INSTEAD_SKILL = "get_market_context (regime and structure)"


def add(container: Dict[str, Any], key: str, by: str, removed: int, **extra: Any) -> None:
    """container[key] 목록 옆에 `{key}_filter` 를 붙이거나 합친다. removed = 이 필터가 뺀 행 수(0 도 기록)."""
    fk = f"{key}_filter"
    f = container.get(fk)
    if not isinstance(f, dict):
        f = {"by": by, "removed_count": 0, "removed_by": {}}
    elif by not in str(f.get("by", "")).split("+"):
        f["by"] = f"{f['by']}+{by}" if f.get("by") else by
    n = int(removed or 0)
    f["removed_count"] = int(f.get("removed_count") or 0) + n
    rb = f.setdefault("removed_by", {})
    rb[by] = int(rb.get(by) or 0) + n
    for k, v in extra.items():
        if v is not None:
            f[k] = v
    container[fk] = f


def hoist(obj: Any, depth: int = 0) -> None:
    """`_filters` 표식을 `{key}_filter` 로 올리고 표식을 지운다(외부 입구 전용)."""
    if depth > 40:
        return
    if isinstance(obj, list):
        for x in obj:
            if isinstance(x, (dict, list)):
                hoist(x, depth + 1)
        return
    if not isinstance(obj, dict):
        return
    marks = obj.pop(MARKER, None)
    if isinstance(marks, dict):
        for key, specs in marks.items():
            for spec in specs if isinstance(specs, list) else [specs]:
                if isinstance(spec, dict) and spec.get("by"):
                    extra = {k: v for k, v in spec.items() if k not in ("by", "removed")}
                    add(obj, key, spec["by"], spec.get("removed") or 0, **extra)
    for v in obj.values():
        if isinstance(v, (dict, list)):
            hoist(v, depth + 1)


def strip(obj: Any, depth: int = 0) -> Any:
    """내부 주체용 — 표식만 뗀다."""
    if depth > 40:
        return obj
    if isinstance(obj, list):
        return [strip(x, depth + 1) for x in obj]
    if isinstance(obj, dict):
        return {k: strip(v, depth + 1) for k, v in obj.items() if k != MARKER}
    return obj


def removed_total(f: Optional[Dict[str, Any]]) -> int:
    return int((f or {}).get("removed_count") or 0)
