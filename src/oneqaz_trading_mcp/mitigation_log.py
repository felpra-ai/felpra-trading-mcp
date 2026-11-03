# -*- coding: utf-8 -*-
"""[2026-10-28 카나리 · KD1-o] MCP 경계 완화 조치 처리 건수 — 원인(RC)별로 요청 원장에 남긴다 (사용자 승인 10-28).

req_system_rootcause_program.md §7-3 "가린 것은 계속 센다": 완화(문장 제거·null 변환·보류)가 응답에서 무엇을
몇 건 처리했는지 기록해야, 완화 덕분에 카나리에 덜 보이게 된 문제가 우선순위에서 사라지지 않는다.

경로: 완화 모듈이 `note(rc, kind, n)` → 현재 HTTP 요청 scope 의 `mcp_envelope_obs['mitigations']` 에 누적
(`resource_response._record_envelope_obs` 와 같은 회수 경로) → `server.py` 미들웨어가 `mcp_analytics.mcp_requests.mitigations`
(JSON 문자열 `{"RC2:text_number_mismatch": 2}`)로 기록.
⚠️ 사람이 읽는 관측이다 — 엔진·학습 자동 피드백 금지(CLAUDE.md 금지항목 7). HTTP 컨텍스트 밖(내부 직접 호출·테스트)은 no-op.
"""
from __future__ import annotations

import json
import logging
from typing import Dict, Optional

logger = logging.getLogger("mcps.mitigation_log")


def note(rc: str, kind: str, n: int = 1) -> None:
    if n <= 0:
        return
    try:
        from fastmcp.server.dependencies import get_http_request
        req = get_http_request()
    except Exception:   # HTTP 컨텍스트 밖 — 관측 전용이라 no-op(명시적 사유)
        return
    if req is None:
        return
    obs = req.scope.setdefault("state", {}).setdefault("mcp_envelope_obs", {})
    m = obs.setdefault("mitigations", {})
    key = f"{rc}:{kind}"
    m[key] = int(m.get(key, 0)) + int(n)


def serialize(m: Optional[Dict[str, int]]) -> Optional[str]:
    """원장 칸 값 — 처리 0 이면 NULL(=이 요청엔 완화 없음)."""
    if not m:
        return None
    return json.dumps(dict(sorted(m.items())), ensure_ascii=False, separators=(",", ":"))
