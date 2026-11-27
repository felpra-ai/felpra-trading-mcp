# -*- coding: utf-8 -*-
"""[2026-10-21 카나리 T-05 · S1] 트랙레코드 정정 고지 — 외부 주체 응답에만 (사용자 승인 10-21, 문구 = 제안서 §2-1 초안).

진단(diag_mcp_canary_followup_phase0_2026_10_21.md §1): 매크로 예측 채점·부호·horizon 결함은 없다. 정정할 것은
"재채점" 이 아니라 **그 정확도가 무엇을 의미했는가** 다 — 10-01 전(약 60%)은 늘 neutral 예측 × 거의 항상 neutral 인
판정 대상, 10-01 후(약 25%)는 새 판정 대상이 낼 수 없는 neutral 예측. 두 기간 모두 실력 0.
원장(market_global.macro_regime_predictions)은 바꾸지 않는다.
판정 v4 = 2026-10-22 채택(마이그레이션·env). 행 단위 구분은 원장 judge_version.
판정 v5 + 생성 전 창 제외 = 2026-11-19 (T 3b · 11-18 사용자 승인 — `CORRECTIONS` 두 번째 항목 · `SOURCES` 에 get_backtest_tuning_state).

[2026-11-18] 구조(섹터·바스켓) 보정 정정 고지 — `STRUCTURE_CORRECTIONS` 를 구조 보정 응답(`STRUCTURE_SOURCES`)에만 붙인다
(사용자 승인 11-18 '넣기만(재시작 나중)' · 근거 = diag_struct_split_ledger_contamination_2026_11_18.md §9). 매크로 고지
(`CORRECTIONS`·`SOURCES`)와 섞지 않는다 — 매크로 쪽은 종전 그대로라 11-19 T 3b 의 v5 공지(`CORRECTIONS` 두 번째 항목 ·
`SOURCES` 에 get_backtest_tuning_state)도 runbook 지시대로 들어간다.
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
}, {
    # [2026-11-19 T 3b] 판정 v5(만기 고정 창) + 생성 전 창 제외 — measurement_and_adaptation.md 「v5 발효 절차」 초안 그대로
    "date": "2026-11-19",
    "scope": ("macro regime predictions (get_prediction_accuracy, including granularity=\"monthly\", "
              "global/summary prediction_accuracy, get_backtest_tuning_state)"),
    "finding": ("Under judge v4 each prediction was scored on the 2h window before the moment the validator ran, "
                "13-62 minutes after the prediction's due time, so it scored a different window than the one "
                "predicted. Separately, when the market was closed from creation to due time, the scored window "
                "ended before the prediction was created (about half of resolved kr/us rows), so the outcome was "
                "already observable at creation."),
    "meaning": ("Hit rates before this change mixed shifted windows, and kr/us figures included rows a persistence "
                "guess gets right by construction. Re-scoring 2026-11-02..16 changes 18% of verdicts; the measured "
                "US hit rate is expected to fall (about 37% -> 32%). This is the measurement becoming honest, not a "
                "loss of skill. Neither judge shows skill above chance."),
    "action": ("Judge v5 adopted 2026-11-19: same net-breadth rule and threshold (0.10) as v4, but the window is "
               "fixed to the 2h of intraday bars ending at the last bar close at or before the due time (resolved "
               "rows carry judge_version='v5'). Rows whose scoring window ended before creation are now treated as "
               "not testable and excluded from public cell metrics, lifecycle decisions and tuning (kr/us public "
               "samples roughly halve; persistence hit rates fall). Tuning confidence is now measured against the "
               "majority-class share of the same sample instead of 1/3, so values near 0 are expected. Ledger "
               "unchanged; earlier rows remain as recorded."),
}]

SOURCES = frozenset({"get_prediction_accuracy", "get_monthly_accuracy_trend", "market://global/summary",
                     "get_backtest_tuning_state"})

# [2026-11-18] 구조 예측 분할 단위 섞임 — 원장 불변, 파생 2표(보정 셀 11 · 일별 이력 58행)만 정정값으로 재계산
STRUCTURE_CORRECTIONS: List[Dict[str, Any]] = [{
    "date": "2026-11-18",
    "scope": ("sector / ETF-basket structure calibration (get_structure_calibration rows and its "
              "include_history daily validation history)"),
    "finding": ("38 resolved structure predictions (us_stock 33, crypto 5) had been scored with ETF closes that "
                "mixed pre-split and post-split units (ETHA 1:3 reverse split 2026-10-06; VUG 6:1 2026-04-21; "
                "IWF 4:1 2026-04-29; MTUM and QUAL 4:1 2026-11-05). Their realized returns were off by about 19 to "
                "51 percentage points."),
    "meaning": ("The affected calibration cells were mostly small-sample 1w and 1M cells of the US crypto and "
                "crypto-ETF baskets (for example us_stock crypto 1M neutral avg_return_ema 13.93 -> 4.58), and the "
                "daily history avg_return was overstated by up to about 0.5 percentage point on 2026-10-09 to "
                "2026-11-04. The negative skill versus the majority-class baseline does not change."),
    "action": ("Stored price history was put on post-split units on 2026-11-18. The affected calibration cells (11) "
               "and daily history rows (58) were recomputed with split-consistent closes. The prediction ledger "
               "itself is unchanged; those 38 records remain as first resolved. Daily history rows written from "
               "2026-11-19 to 2026-12-01 still count one of them while it stays in the 30-day window; they will be "
               "recomputed after 2026-12-02."),
}]

STRUCTURE_SOURCES = frozenset({"get_structure_calibration", "get_structure_validation_history"})

# [2026-11-19 카나리 11-18 D4 · KD7] 시그널 원장 자리표시 지표 행 — 원장 불변, 공개 집계(보정·실력·정렬 셀)에서만 뺀다.
#   문구 = proposal_mcp_canary_followup_phase1_2026_11_18.md §2-8 초안 그대로(사용자 확정 11-19 '초안대로 확정').
#   적용일 = 이 코드로 처음 계산되는 일일 스냅숏 날(UTC) — 배포가 그 날 00:00Z 를 넘기면 날짜를 고친다.
#   건수 = mcps.placeholder_rows.counts_block()(일일 스레드가 6시간마다 센다).
SIGNAL_CORRECTIONS_EFFECTIVE = "2026-11-20"
SIGNAL_CORRECTIONS: List[Dict[str, Any]] = [{
    "date": SIGNAL_CORRECTIONS_EFFECTIVE,
    "scope": "signal calibration / skill / aligned cells (get_system_card, get_signal_calibration)",
    "finding": ("Some interval-level signal calls were computed at the moment a new bar had prices but no indicators "
                "yet; default placeholder values were used (identified by confidence_at_signal = 0.45), and combined "
                "calls from the same cycle inherited them. 2026-11-12..18: at least 23,186 (kr) and 51,688 (us) "
                "interval rows; the same-cycle combined rows are additional (about 18-25% of combined rows in sampled "
                "hours)."),
    "meaning": (f"Public calibration and skill figures before {SIGNAL_CORRECTIONS_EFFECTIVE} include these rows. Rows "
                "before 2026-10-27 cannot be identified (the confidence_at_signal field starts on 2026-10-27)."),
    "action": (f"The prediction ledger is unchanged. From {SIGNAL_CORRECTIONS_EFFECTIVE}, public calibration, skill and "
               "aligned-cell figures exclude identified placeholder rows (counted as placeholder_excluded_n). The "
               "engine-side fix that stops recording such rows is scheduled separately."),
}]

SIGNAL_SOURCES = frozenset({"get_system_card", "get_signal_calibration"})


def apply(out: Dict[str, Any], source: str) -> None:
    if "corrections" in out:
        return
    if source in SOURCES:
        out["corrections"] = [dict(c) for c in CORRECTIONS]
    elif source in STRUCTURE_SOURCES:
        out["corrections"] = [dict(c) for c in STRUCTURE_CORRECTIONS]
    elif source in SIGNAL_SOURCES:
        from felpra_trading_mcp.placeholder_rows import counts_block
        out["corrections"] = [{**dict(c), "placeholder_excluded_n": counts_block()} for c in SIGNAL_CORRECTIONS]
