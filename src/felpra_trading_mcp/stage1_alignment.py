# -*- coding: utf-8 -*-
"""[2026-11-19 카나리 11-18 D3 · KD5] 역할 정렬값 stage1 병기 — 외부 판 전용 (매매 0 · 엔진 기준 불변).

증상(카나리 11-18, 8회째): 응답의 role_direction·alignment 는 엔진이 쓰는 **원시 learned_score ±0.05** 기준이고(그래서
alignment 0.85 · 1.00), 같은 응답의 stage1_role_scores(센터링·quant 블렌드·방향계수 뒤 최종 역할 점수)로 다시 재면 0.30 ·
0.35 였다. 엔진 기준을 바꾸는 일(진단 F6)은 X2 합산 입력과 한 몸이라(O-31) 지금 바꾸지 않는다 — 외부에 두 값을 나란히 싣는다.

규칙은 엔진(`trade/core/role_context.py` build_role_context_from_signal · check_alignment · get_alignment_type ·
synthesize_combined 의 position_key)과 같다. `trade.core` 를 import 하면 pandas·numpy 를 실어(0.92초) 응답 경로에 무겁다 →
상수를 복제하고 시험(tests/validation/test_mcp_canary_1118_static.py AL)이 엔진 상수·함수와의 일치를 고정한다.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

HIERARCHY_ORDER = ("regime", "swing", "trend", "timing")
ROLE_WEIGHTS = {"regime": 0.35, "swing": 0.30, "trend": 0.20, "timing": 0.15}
DIRECTION_THRESHOLD = 0.05
FULL_ALIGNED_MIN = 0.7
PARTIAL_MIN = 0.3
BASIS_NOTE = ("role_direction / alignment_score / position_key = the engine's own basis (raw learned role score, "
              "±0.05) — the same inputs the combined score uses. *_stage1 = the same rule applied to the final blended "
              "role scores (score_trace.stage1_role_scores: after centering, quant blend and direction factor); the two "
              "can differ a lot. alignment is 0-1 agreement among role directions, not agreement with the combined "
              "score's sign.")


def direction(score: float) -> int:
    return 1 if score > DIRECTION_THRESHOLD else (-1 if score < -DIRECTION_THRESHOLD else 0)


def alignment_type(a: float) -> str:
    return "full_aligned" if a >= FULL_ALIGNED_MIN else ("partial_divergent" if a >= PARTIAL_MIN else "fully_opposed")


def _trace(v: Any) -> Dict[str, Any]:
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v:
        try:
            d = json.loads(v)
            return d if isinstance(d, dict) else {}
        except ValueError:
            return {}
    return {}


def role_scores(trace: Any) -> Dict[str, float]:
    """score_trace.stage1_role_scores → {role: score}. 인터벌 키 → {role, score, …} 모양."""
    s1 = _trace(trace).get("stage1_role_scores")
    out: Dict[str, float] = {}
    if isinstance(s1, dict):
        for v in s1.values():
            if not isinstance(v, dict):
                continue
            role, sc = v.get("role"), v.get("score")
            if role in ROLE_WEIGHTS and isinstance(sc, (int, float)) and not isinstance(sc, bool):
                out[role] = float(sc)
    return out


def compute(trace: Any) -> Optional[Dict[str, Any]]:
    rs = role_scores(trace)
    if not rs:
        return None
    dirs = {r: direction(rs[r]) for r in HIERARCHY_ORDER if r in rs}
    tw = sum(ROLE_WEIGHTS[r] for r in dirs)
    a = round(abs(sum(ROLE_WEIGHTS[r] * d for r, d in dirs.items()) / tw), 3) if tw else 0.0
    key = "_".join("b" if dirs[r] > 0 else ("s" if dirs[r] < 0 else "n") for r in HIERARCHY_ORDER if r in dirs)
    return {"alignment_score_stage1": a, "alignment_type_stage1": alignment_type(a), "position_key_stage1": key or None,
            "role_direction_stage1": dirs, "role_score_stage1": {r: round(rs[r], 3) for r in dirs}}
