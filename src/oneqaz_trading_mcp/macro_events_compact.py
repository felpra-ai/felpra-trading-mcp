# -*- coding: utf-8 -*-
"""[2026-10-26 카나리 payload · WD3] global/macro_events 외부 압축 (사용자 승인 10-26).

진단(10-26 §3): 응답 27.4KB 중 `recent_developments` 7.1KB 가 description 이 빈 상태 전이 행 35/35 였다
(from_state·to_state·민감도만). 같은 제목 이벤트(event_id = hash(제목+감지 시각)라 재감지 = 새 이벤트)도
목록에 나란히 실릴 수 있다.

외부 규칙: 이벤트마다 description 빈 전이 행 → `latest_transition`(가장 최근 1건) + `state_transitions_count`,
description 있는 행은 `recent_developments` 에 그대로. 같은 응답 안 제목(정규화) 일치 → 뒤 이벤트에
`duplicate_of: <앞 event_id>`(목록·건수는 그대로). 내부 주체(대시보드)는 원 응답.
근본(제목 생성·중복 감지) = 뉴스 재설계 세션(WD5).
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

SOURCE = "market://global/macro_events"
_NORM = re.compile(r"[\s\W_]+", re.UNICODE)


def _norm_title(t: Any) -> str:
    return _NORM.sub("", str(t or "")).lower()


def _ts(row: Dict[str, Any]) -> str:
    return str(row.get("timestamp") or "")


def _compact_event(evt: Dict[str, Any]) -> None:
    devs = evt.get("recent_developments")
    if not isinstance(devs, list):
        return
    empty = [d for d in devs if isinstance(d, dict) and not str(d.get("description") or "").strip()]
    if not empty:
        return
    kept = [d for d in devs if d not in empty]
    last = max(empty, key=_ts)
    evt["recent_developments"] = kept
    # 민감도(sensitivity_before/after)는 싣지 않는다 — 10-20 품질 게이트 보류 필드(quality_gate 가 전이 행에서 지운다).
    #   이 모듈이 그보다 먼저 돌아 새 경로로 옮기면 보류가 우회된다(1020 H-02 blocking).
    evt["latest_transition"] = {k: last.get(k) for k in ("timestamp", "from_state", "to_state", "trigger_type")}
    evt["state_transitions_count"] = len(empty)


def apply(out: Dict[str, Any], source: str) -> None:
    if source != SOURCE:
        return
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    events: List[Any] = fd.get("events") if isinstance(fd.get("events"), list) else []
    seen: Dict[str, str] = {}
    n_dup = 0
    for evt in events:
        if not isinstance(evt, dict):
            continue
        _compact_event(evt)
        key = _norm_title(evt.get("title"))
        if not key:
            continue
        if key in seen:
            evt["duplicate_of"] = seen[key]
            n_dup += 1
        else:
            seen[key] = evt.get("event_id")
    fd["developments_basis"] = (
        "recent_developments keeps only rows with a description; state changes without one are summarised as "
        "latest_transition + state_transitions_count. duplicate_of marks an event whose title matches an earlier "
        "event in this list (the detector opens a new event when the same headline is seen again)."
    )
    if n_dup:
        fd["duplicate_title_events"] = n_dup
