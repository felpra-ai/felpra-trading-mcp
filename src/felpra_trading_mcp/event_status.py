# -*- coding: utf-8 -*-
"""[2026-10-23 카나리 Z-07 · ZD8] 일정 상태를 응답 시점에 산출 — 외부 주체 응답에만 (사용자 승인 10-23).

증상(req Z-07): BOK 금통위(10-22)·미국 GDP 가 지난 뒤에도 `status: upcoming`. 진단(diag §2-7): 저장 status 를 그대로 싣는다 —
`economic_calendar` 는 UTC 날짜 단위(그 날 UTC 자정까지 upcoming), `event_tracker` 는 발표 후 24h 유예라 카나리 시각엔
upcoming 이 저장 규칙상 정상 산출이었다. 외부 표기는 시간을 따라가야 한다.

규칙: 일정 행(scheduled_at + status)의 `status` = 응답 시점 기준 past(이미 지남) · today(아직 안 지났고 오늘 — KST 날짜) ·
upcoming(그 뒤). 저장값은 `stored_status` 로 남긴다. 다가오는 일정 목록(scheduled_events·upcoming_events)에서 past 행은 빼서
`recent_past_events` 로 옮긴다(중복 없이). 근본(적재 시 상태 갱신·공식 소스)은 [NEWS] 6.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

_KST = timezone(timedelta(hours=9))
UPCOMING_LIST_KEYS = ("scheduled_events", "upcoming_events")
PAST_LIST_KEY = "recent_past_events"
NOTE = ("Event status is computed at response time from scheduled_at (past / today / upcoming); the stored "
        "pipeline status is kept as stored_status. Past events are listed under recent_past_events, never as upcoming.")


def _ts(v: Any) -> Optional[float]:
    try:
        from felpra_trading_mcp.resources.external_context import _event_ts
        return _event_ts(v)
    except Exception:  # 파서 import 실패 — 판정 불가(행을 건드리지 않는다)
        return None


def status_now(scheduled_at: Any, now: Optional[datetime] = None) -> Optional[str]:
    ts = _ts(scheduled_at)
    if ts is None:
        return None
    now = now or datetime.now(timezone.utc)
    if ts <= now.timestamp():
        return "past"
    ev = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(_KST).date()
    return "today" if ev == now.astimezone(_KST).date() else "upcoming"


def _is_event(d: Dict[str, Any]) -> bool:
    return "scheduled_at" in d and "status" in d


def _row_key(d: Dict[str, Any]) -> Any:
    return d.get("id") or (d.get("title"), str(d.get("scheduled_at")))


def apply(out: Dict[str, Any], source: str = "", now: Optional[datetime] = None) -> None:
    touched = {"n": 0}

    def walk(o: Any, depth: int) -> None:
        if depth > 30:
            return
        if isinstance(o, list):
            for x in o:
                if isinstance(x, (dict, list)):
                    walk(x, depth + 1)
            return
        if not isinstance(o, dict):
            return
        if _is_event(o):
            st = status_now(o.get("scheduled_at"), now)
            if st is not None:
                if "stored_status" not in o:
                    o["stored_status"] = o.get("status")
                o["status"] = st
                touched["n"] += 1
        for v in list(o.values()):
            if isinstance(v, (dict, list)):
                walk(v, depth + 1)
        for key in UPCOMING_LIST_KEYS:
            rows = o.get(key)
            if not isinstance(rows, list):
                continue
            past = [r for r in rows if isinstance(r, dict) and r.get("status") == "past"]
            if not past:
                continue
            o[key] = [r for r in rows if not (isinstance(r, dict) and r.get("status") == "past")]
            dest: List[Any] = o.get(PAST_LIST_KEY) if isinstance(o.get(PAST_LIST_KEY), list) else []
            seen = {_row_key(r) for r in dest if isinstance(r, dict)}
            dest += [r for r in past if _row_key(r) not in seen]
            o[PAST_LIST_KEY] = dest

    walk(out, 0)
    if touched["n"]:
        out["event_status_basis"] = NOTE
