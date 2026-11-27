# -*- coding: utf-8 -*-
"""[2026-10-28 카나리 J-01 B · KD2] 시그널 reason 의 통합분석 숫자 → 같은 행의 구조값 (사용자 승인 10-28).

증상(진단 §1-2 B): get_signals·explain_decision 의 `reason` "통합분석:MTF↑(0.80), 앙상블↑(0.69)" 숫자는 응답 어디에도
근거 값이 없어 대조·검증이 불가했다. 숫자는 시그널 생성 시점의 종목 통합분석 점수(0~1)이고 signals 행에는 이 문자열로만
남는다(생산자 `trade/signal_selector/analysis/integrated.py` `apply_integrated_analysis_adjustment` ·
`trade/strategy_signal_generator.py` 같은 규칙). 외부 응답에서 같은 행의 `detail.integrated_components` 에 성분별 값을
싣고, 정의·문턱은 응답 최상위 `integrated_components_definition` 에 한 번만 둔다(행 반복 = payload 낭비).

모듈 경계를 넘는 문자열 계약이다(CLAUDE.md 조용한 사망 ⑤) — 등록되지 않은 라벨은 프로세스당 1회 경고한다.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, Optional, Set

logger = logging.getLogger("mcps.reason_components")

# 생산자 라벨 → 외부 키 (생산자: integrated.py · strategy_signal_generator.py)
LABELS = {"프랙탈": "fractal", "MTF": "multi_timeframe", "교차": "indicator_cross", "앙상블": "ensemble"}
_ITEM = re.compile(r"([^\s,:|()↑↓]+)(↑|↓)([^\s,(]*)\((-?\d+(?:\.\d+)?)\)")
_SEGMENT = "통합분석:"
_WARNED: Set[str] = set()

DEFINITION = {
    "meaning": "Per-symbol integrated-analysis scores (0-1) read at signal time; the numbers in `reason` "
               "'통합분석:' are these values. Not probabilities.",
    "components": {"fractal": "fractal pattern score", "multi_timeframe": "multi-timeframe agreement",
                   "indicator_cross": "indicator cross score", "ensemble": "ensemble score"},
    "reason_marks": "↑ shown when fractal/multi_timeframe/indicator_cross >= 0.7 (or ensemble >= 0.6 with an upward "
                    "adjustment); ↓ when <= 0.3 (ensemble <= 0.4). Components between the marks are not listed.",
    "source": "parsed from the same row's reason (the signal row stores no separate columns for these scores)",
    # [2026-11-13 카나리 #23] "MTF↑·앙상블↑" 인데 최종 점수 −0.057 — 표시는 방향이 아니라 크기 배수다
    "marks_are_magnitude": "↑/↓ scale |score| (score × factor), not its sign",
}


def parse(reason: Any) -> Optional[Dict[str, float]]:
    """reason 문자열 → {component: value}. 통합분석 성분이 없으면 None."""
    if not isinstance(reason, str) or "↑" not in reason and "↓" not in reason:
        return None
    seg = reason.split(_SEGMENT, 1)[1] if _SEGMENT in reason else reason
    out: Dict[str, float] = {}
    for label, _arrow, _suffix, val in _ITEM.findall(seg):
        key = LABELS.get(label)
        if key is None:
            if label not in _WARNED:
                _WARNED.add(label)
                logger.warning("reason_components: 미등록 라벨 %r (생산자 어휘 변경?) — reason=%r", label, reason[:120])
            continue
        out[key] = float(val)
    return out or None


def apply(out: Dict[str, Any], source: str) -> int:
    """`reason` 이 있는 dict 마다 detail.integrated_components 를 붙인다. 붙인 행 수를 반환."""
    n = 0

    def walk(o: Any, depth: int) -> None:
        nonlocal n
        if depth > 30:
            return
        if isinstance(o, list):
            for x in o[:500]:
                walk(x, depth + 1)
            return
        if not isinstance(o, dict):
            return
        comps = parse(o.get("reason"))
        if comps:
            det = o.get("detail")
            if det is None:
                det = o["detail"] = {}
            if isinstance(det, dict) and "integrated_components" not in det:
                det["integrated_components"] = comps
                n += 1
        for k, v in o.items():
            if k != "detail" and isinstance(v, (dict, list)):
                walk(v, depth + 1)

    walk(out, 0)
    if n:
        out.setdefault("integrated_components_definition", DEFINITION)
    return n
