# -*- coding: utf-8 -*-
"""[2026-10-21 카나리 T-05 · S1] 트랙레코드 정정 고지 — 외부 주체 응답에만 (사용자 승인 10-21, 문구 = 제안서 §2-1 초안).

진단(diag_mcp_canary_followup_phase0_2026_10_21.md §1): 매크로 예측 채점·부호·horizon 결함은 없다. 정정할 것은
"재채점" 이 아니라 **그 정확도가 무엇을 의미했는가** 다 — 10-01 전(약 60%)은 늘 neutral 예측 × 거의 항상 neutral 인
판정 대상, 10-01 후(약 25%)는 새 판정 대상이 낼 수 없는 neutral 예측. 두 기간 모두 실력 0.
원장(market_global.macro_regime_predictions)은 바꾸지 않는다.
판정 v4 = 2026-10-22 채택(마이그레이션·env). 행 단위 구분은 원장 judge_version.
"""
from __future__ import annotations

from typing import Any, Dict, List

CORRECTIONS: List[Dict[str, Any]] = [{
    "date": "2026-10-21",
    # [2026-11-02 노출 표면 P2] 월별 추이는 get_prediction_accuracy(granularity="monthly") — 옛 이름은 숨김 별칭
    "scope": ("macro regime predictions (get_prediction_accuracy, including granularity=\"monthly\", "
              "global/summary prediction_accuracy)"),
    "finding": ("No scoring defect. Predictions are near-constant within each category x market cell, and the "
                "scored target changed definition on 2026-10-01 (legacy -> PKL labels)."),
    "meaning": ("Hit rates before 2026-10-01 (about 60%) reflected an always-neutral prediction against an "
                "almost-always-neutral target; hit rates after (about 25%) reflect neutral predictions that the "
                "new target cannot produce. Neither period shows predictive skill."),
    # [2026-10-22] v4 채택(마이그레이션·env 적용) — 실제 해소 전환은 글로벌 레짐 루프 재기동 시점부터(행의 judge_version 으로 구분)
    "action": ("Judge v4 (net-breadth rule: |bullish share - bearish share| < 0.10 -> neutral) adopted 2026-10-22; it "
               "applies to predictions resolved after that switch (resolved rows carry judge_version='v4'). This "
               "removes the cannot-be-neutral artifact; it does not create skill. Ledger unchanged; records before v4 "
               "remain as recorded."),
}]

SOURCES = frozenset({"get_prediction_accuracy", "get_monthly_accuracy_trend", "market://global/summary"})


def apply(out: Dict[str, Any], source: str) -> None:
    if source in SOURCES and "corrections" not in out:
        out["corrections"] = [dict(c) for c in CORRECTIONS]
