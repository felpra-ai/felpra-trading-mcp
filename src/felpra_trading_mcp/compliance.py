# -*- coding: utf-8 -*-
"""
MCP 외부 문구·해석 기준의 단일 소스 — 최소분 (2026-10-15)
==========================================================
두 req 의 공통 첫 커밋이다:
  - `ai_brain/main_pc_tasks/req_mcp_entity_context.md` (엔티티 컨텍스트 tool)
  - `ai_brain/main_pc_tasks/req_mcp_disclaimer_positioning.md` (면책·포지셔닝 — Phase 2 미착수)

지금은 **엔티티 tool 만** 이 모듈을 쓴다. 기존 tool·resource 의 문구(`resource_response.DISCLAIMER_TEXT`
등)는 면책 req 의 결정(D1~D16)이 승인될 때 이 모듈로 옮긴다 — 그 전에 기존 응답을 바꾸지 않는다.

여기 값들은 면책 req 제안서(`proposal_mcp_first_contact_phase1_2026_10_15.md`)의 권고안을 전제로 한다
(엔티티 req 제안서 §1 "첫접촉 제안과의 의존", 2026-10-15 사용자 승인):
  - D14 — MCP 는 P(up)/P(down) 같은 3분 확률을 내지 않는다. 확률 표현을 쓰지 않는다.
  - D1  — action(buy/sell/hold) 대신 signal_score 부호의 bias 로 말한다.
  - D16 — meta 시각 필드 이름은 data_as_of / data_age_seconds.
"""

from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

# 응답 상단(meta)용 짧은 면책 문구. 3분 확률이 없으므로 "probabilistic" 을 쓰지 않는다(D14).
# [2026-10-19 사용자 결정] 시그널·레짐·예측은 실시간 시세로 계산한 값이라 '가상' 이 아니다 — 가상매매(페이퍼
#   트레이딩) 표기는 매매 결과(포지션·매매 내역·손익)를 싣는 응답에만 PAPER_TRADING_NOTICE_* 로 붙인다.
#   '실시간' 은 시세에만 붙인다: 재계산은 국장·미장 5분·코인 15분 주기이고(10-18 실측, 기록 지연 0~7분),
#   진행 중인 봉의 보조지표는 봉 시작값으로 굳어 있어(SKIP_UNCHANGED_SYMBOLS) '실시간 계산' 은 과장이다.
DISCLAIMER_SHORT_EN = (
    "Public beta · Computed from live market prices and recalculated every 5–15 minutes. "
    "Not investment advice or a recommendation to buy or sell. "
    "Past hit rates and results do not guarantee future outcomes."
)
DISCLAIMER_SHORT_KO = (
    "공개 베타 · 실시간 시세로 5~15분마다 다시 계산합니다. 투자 자문이 아니며 매수·매도를 권유하지 않습니다. "
    "과거 적중률과 성과는 미래 결과를 보장하지 않습니다."
)

# 매매 결과(포지션·매매 내역·손익)를 싣는 응답에만 붙는 가상매매 안내. 붙는 응답 종류 = PAPER_TRADING_RESPONSE_TYPES
# (`resource_response.wrap_with_ai_summary`·`wrap_flat` 의 resource_type). 손익은 gross(봉 기준 체결) — trade 계열
# tool docstring·performance_metrics 의 'gross' 서술과 같은 사실.
PAPER_TRADING_NOTICE_EN = (
    "Trades, positions and P&L in this response are paper trading: simulated fills at live market prices, "
    "not real money. Fees, taxes and slippage are not included."
)
PAPER_TRADING_NOTICE_KO = (
    "이 응답의 매매 내역·포지션·손익은 가상매매(페이퍼 트레이딩) 결과입니다. 실시간 시세로 체결을 가정했으며 "
    "실제 돈이 아니고, 수수료·세금·슬리피지는 반영하지 않았습니다."
)
PAPER_TRADING_RESPONSE_TYPES = frozenset({
    "positions",            # get_positions · get_position_detail · 수익/손실 포지션 · strategy_distribution
    "positions_snapshot",   # market://{market_id}/positions/snapshot
    "trade_history",        # get_trade_history · analyze_trades · 승/패 매매
    "trade_outcomes_bulk",  # get_trade_outcomes_bulk
    "decisions",            # get_latest_decisions · get_llm_trading_decisions (가상매매 결정 로그)
    "performance_metrics",  # get_performance_metrics (가상 장부의 MDD·샤프 등)
    "daily_brief",          # 어제 가상매매 손익이 섞인 개요
})

# bias 경계 = 시그널 판정 원장이 UP/DOWN 을 기록하는 문턱과 같은 값
# (`trade/core/realtime_accuracy.py::record_signal_prediction` — score > 0.1 UP, < -0.1 DOWN).
# 새 숫자를 만들지 않는다: 이 경계가 바뀌면 판정 원장과 함께 바뀌어야 한다.
BIAS_THRESHOLD = 0.1


def to_bias(score: Any) -> Optional[str]:
    """signal_score → positive / neutral / negative. 값이 없거나 수가 아니면 None."""
    try:
        v = float(score)
    except (TypeError, ValueError):
        return None
    if math.isnan(v):
        return None
    if v > BIAS_THRESHOLD:
        return "positive"
    if v < -BIAS_THRESHOLD:
        return "negative"
    return "neutral"


# 숫자 옆에 붙는 해석 기준 한 줄. 정의는 코드 근거만 쓴다(첫접촉 진단 §13-6).
INTERPRETATION: Dict[str, str] = {
    "signal_score": (
        "signal_score is an internal ranking score (about -1..1): above +0.1 is logged as an UP call "
        "and below -0.1 as a DOWN call (bias). It is not a probability, and scales differ by market."
    ),
    "confidence_calibrated": (
        "confidence_calibrated is the past 30-day hit rate of signals in the same raw-confidence "
        "bucket, judged 30 min to 6.5 h after the signal. It is not P(up)."
    ),
    "relation": (
        "Each link reads '<entity> <relation> <target>' (e.g. '005930 lags HYG' = HYG's move "
        "precedes 005930's by lag_days)."
    ),
    "evidence_kind": (
        "evidence.kind: statistical = correlation measured on past returns (n = sample size); "
        "definitional = FELPRA basket/group definition (no sample); tag = a news item tagged with "
        "the entity; hypothesis = a pre-defined or tuned influence prior. A link describes an "
        "association, not a cause."
    ),
    "validation": (
        "evidence.validation reports whether links of this kind were forward-tested. "
        "NOT_SIGNIFICANT means past association did not translate into measurable forward hit-rate "
        "skill; do not present such a link as predictive."
    ),
    "regime_label": (
        "regime_label is a 7-stage position of a composite indicator score within its own recent bars "
        "(relative position, not an absolute up/down trend)."
    ),
    "regime_avg": (
        "regime_avg is the mean 7-stage regime position (1..7, 4 = middle) of a group's members; "
        "direction_1d is the group's daily-bar direction label."
    ),
    "structure_calibration": (
        "Structure calibration compares past 1d group direction calls with the realized group return "
        "(majority-class baseline shown); skill below zero means the calls did not beat the baseline."
    ),
    "market_wide": (
        "scope=market_wide items are tagged with the entity's market, not with the entity itself; "
        "they are context, not a direct link."
    ),
    "news_tags": (
        "News tags are assigned by the collection pipeline, not by reading the article: target_markets by source "
        "routing, symbol by issuer feeds (KR disclosures, investor flow), macro topic tags by keyword match on the "
        "title and summary (RSS) or fixed per source (research feeds). tag_basis says which."
    ),
    "impact_level": (
        "news impact_level is a keyword/topic rule label, not a measured market impact. For KRX investor-flow "
        "and DART disclosure items it is a different rule (see impact_method on the item)."
    ),
    "macro_regime": (
        "A macro category's regime_avg is the mean 7-stage regime position (1..7, 4 = middle) of its instruments; "
        "per_interval direction is the category's rule label for that bar interval."
    ),
    "macro_graph": (
        "Macro-to-macro links are lagged daily-return correlations between category series (365d window). Only "
        "pairs meeting the writer's own threshold (|rho| >= 0.15, p < 0.05) are served, and no multiple-testing "
        "correction is applied across the up to 210 pairs tested, so some links are expected to be chance."
    ),
    "news_cluster": (
        "A news cluster groups items whose title keyword sets overlap (Jaccard >= 0.40, 0.35 for Korean titles; "
        "a fixed rule); items = number of news items in the cluster."
    ),
    "gaps": "Do not infer missing links; gaps lists what FELPRA does not know or does not track.",
    # [2026-10-23 카나리 Z-04 · ZD5] 정렬도 고정 고지
    "alignment": (
        "alignment_score / alignment_type measure how far the role directions agree across timeframes. They are not "
        "strength, persistence or a trade basis. When overall_trend_position is 'late', the agreed direction may "
        "already be well advanced."
    ),
}

# 관계 어휘 — kind 별 허용 relation (엔티티 req 제안서 ED6, 2026-10-15 승인).
# 인과 어휘(driven_by)는 Stage A 에서 쓰지 않는다. hypothesis 의 affects/affected_by 는
# 정적 사전·튜닝 맵(엔진 가정)이라는 뜻이며 metric 과 validation 을 반드시 동반한다.
RELATIONS_BY_KIND: Dict[str, Tuple[str, ...]] = {
    "statistical": ("leads", "lags", "co_moves"),
    "definitional": ("member_of", "has_member"),
    # tagged_with = 뉴스(질의)가 시장·종목·주제 태그를 단 것 (2026-10-18 news tool)
    # market_wide_context = 엔티티가 아니라 그 시장에 태그된 기사(scope=market_wide) — 외부 경계가 mentioned_in 을 바꾼다(10-19 I-28)
    "tag": ("mentioned_in", "tagged_with", "market_wide_context"),
    "hypothesis": ("affects", "affected_by"),
}

# headline·claim·interpretation 금지 어휘 (첫접촉 제안 probe 2·2b 와 같은 축).
# 점수·상관 수치 옆 강도 수식어, 매매 지시, 가격 목표, 주도·추천 류.
# 정렬 기준은 "Highest-|ρ|" 처럼 **기준 이름**으로 쓴다.
FORBIDDEN_CLAIM_TERMS_EN: Tuple[str, ...] = (
    "strong", "strongest", "stronger", "weakest", "leading group", "leader",
    "buy", "sell", "entry", "target price", "opportunity", "recommend", "should",
    "probability", "p(up)", "guarantee",
)
FORBIDDEN_CLAIM_TERMS_KO: Tuple[str, ...] = (
    "강한", "강력", "가장 강", "주도", "매수", "매도", "진입", "목표가", "추천", "기회", "권장", "확률",
)


# ============================================================================
# [2026-10-18] 첫접촉 Phase 2 Stage 1-a — 결론성 출력 변환 (사용자 승인: D1~D16 권고안,
#   카나리 후속 CF2~CF5 흡수). 근거 = ai_brain/main_pc_tasks/proposal_mcp_first_contact_phase1_2026_10_15.md
# ============================================================================
import logging as _logging
import re as _re
from collections import Counter as _Counter

_log = _logging.getLogger("MarketMCP")

# server instructions 장문 면책(1회만 둔다 — 응답에는 DISCLAIMER_SHORT_* 하나만). D14: 3분 확률을 약속하지 않는다.
DISCLAIMER_LONG_EN = (
    "This is a public beta service operated by an individual. It provides market regime context, "
    "signal scores, and the measured historical hit rates of those scores. Signal scores are computed "
    "from live market prices and recalculated every 5–15 minutes; macro regimes update daily. "
    "Positions, trades and P&L come from paper trading — simulated fills at live market prices, not real "
    "money, with fees and taxes not included. It does not make buy or sell recommendations for any "
    "financial instrument and offers no SLA. Past hit rates and results do not guarantee future outcomes. "
    "Investment decisions and their outcomes are the user's responsibility."
)
DISCLAIMER_LONG_KO = (
    "본 서비스는 개인이 운영하는 공개 베타 서비스로, 시장 국면(레짐), 신호 점수, 그리고 그 점수의 과거 실측 "
    "적중률을 제공합니다. 신호 점수는 실시간 시세로 5~15분마다 다시 계산하며 거시 레짐은 일 단위로 갱신합니다. "
    "포지션·매매 내역·손익은 실제 돈이 아닌 가상매매 결과입니다(실시간 시세 기준 체결 가정, 수수료·세금 미반영). "
    "특정 금융상품의 매수·매도를 권유하지 않으며 SLA를 보장하지 않습니다. 과거 적중률과 성과는 미래 결과를 "
    "보장하지 않습니다. 투자 판단과 그 결과의 책임은 이용자에게 있습니다."
)

# 외부 응답에서 뺄 결론성 키 — 엔진 행동 라벨(채점되지 않는 라벨). 판정 원장이 채점하는 것은 bias 다(CF6).
# ⚠️ 체결 이력의 청산 사유(trade 행의 action = stop_loss/take_profit/sell)는 과거 시뮬 체결의 사실이라 유지(D3).
ACTION_KEYS = frozenset({"action", "calibrated_action", "behavior_action", "action_family", "decision"})
FORWARD_ACTION_VALUES = frozenset({
    "buy", "sell", "hold", "strong_buy", "strong_sell", "wait", "defensive", "no_trade", "skip",
})
# 미래 가격 목표 — 어디에 있든 외부 응답에서 제거(정확한 키 이름 일치만. target_market 등은 무관).
PRICE_TARGET_KEYS = frozenset({
    "target_price", "stop_loss_price", "take_profit_price", "initial_target_price", "target_progress",
    "stop_price", "price_target",
})
# 처방·추천형 키(값이 지시라 키째 제거) — 엔진 profile 문구·지표 처방 파라미터.
PRESCRIPTIVE_KEYS = frozenset({
    "recommended_action", "strategy_hint", "position_mult", "timing_signal", "recommended_strategy",
})
# [2026-10-18 첫접촉 probe P2] 구조 프로필 문구 키 — 엔진 profile 이 쓰는 한국어 처방 문장
#   ("BTC/ETH 단기 약세 -> 알트 기회", "…매도") 이 값일 때만 제거한다. 값이 수치·enum 이면 그대로 둔다.
PROFILE_PROSE_KEYS = frozenset({"signal", "swing_signal", "regime_signal"})
_PROFILE_PROSE_RE = _re.compile(r"[가-힣]|->|→")
# 행동 라벨 집계(외부엔 bias 집계를 대신 싣는다 — 소스가 by_bias·bias_distribution·*_bias_count 를 함께 계산).
ACTION_AGGREGATE_KEYS = frozenset({
    "by_action", "action_distribution", "buy_count", "sell_count", "hold_count",
    "buys", "sells", "holds",
})
# 시그널 방향 라벨("Strong Bullish" 등) — 시그널 행 안에서만 제거(다른 곳의 direction 은 상관·뉴스 등 별개 뜻).
SIGNAL_DIRECTION_KEYS = frozenset({"direction", "integrated_direction"})
_SIGNAL_DIRECTION_RE = _re.compile(r"(?i)\b(strong\s+)?(bullish|bearish|neutral|up|down)\b")
# 키 이름 자체가 평가형인 것 — 외부에선 이름만 바꾼다(값은 그대로).
KEY_RENAMES: Dict[str, str] = {"strong_signals": "top_ranked_signals"}

# 엔진 reason 자유문에서 걷어낼 조각(D5) — 행동 라벨·방향 수식어·미보정 승률/신뢰도.
_REASON_STRIP_RES = (
    _re.compile(r"\s*액션\s*:\s*[A-Za-z_]+\s*,?"),
    _re.compile(r"\s*방향\s*:\s*[A-Za-z ]+?\s*(?=[,)|]|$),?"),
    _re.compile(r"\s*\|?\s*신뢰도(\(미보정\))?\s*:\s*[0-9.]+"),
    _re.compile(r"\s*\|?\s*승률(\([^)]*\))?\s*:\s*[0-9.]+%?(\s*\([^)]*\))?"),
    # [2026-10-18 카나리 지적] action_reason_detail 머리의 "행동=buy;" · "buy(score=0.168,conf=0.72)" 의 라벨
    _re.compile(r"\s*행동\s*=\s*[A-Za-z_]+\s*;?"),
    _re.compile(r"(?i)\b(?:buy|sell|hold|wait|no_trade|defensive|skip)(?=\(score=)"),
    # [2026-10-18 카나리 F1] 익절·손절 목표 조각(미래 가격 목표 — D3 의 목표가와 같은 부류)
    _re.compile(r"\s*\|?\s*(익절|손절)\s*:\s*-?[0-9.]+%?"),
    # combined reason 의 인터벌별 행동 라벨 개수 "buy(1), hold(3)" — 라벨 집계 대신 아래 치환으로 개수만 남긴다
    # [2026-10-19 카나리 I-01] 라벨 전이 "S1강등:buy→hold" — 전이 라벨만 걷고 단계 이름("S1강등")은 남긴다
    _re.compile(r"(?i)\s*:?\s*(?:buy|sell|hold|wait|no_trade|defensive|skip)\s*(?:→|->)\s*"
                r"(?:buy|sell|hold|wait|no_trade|defensive|skip)\b"),
)
# [2026-10-19 카나리 I-01] 이름이 `*_action` 인 키(entry_signal_action·orig_action 등)도 값이 행동 라벨이면 외부에서 뺀다.
#   ACTION_KEYS 정확 일치만 보던 탓에 보유 포지션 행 entry_signal_action="buy"·score_trace orig_action="buy" 가 샜다.
ACTION_KEY_SUFFIX = "_action"
# 시그널 행 밖의 방향 라벨 — 'Strong ' 강도 수식어만 걷고 방향(bullish/bearish)은 남긴다(global/category 의 integrated_direction).
STRENGTH_DIRECTION_KEYS = frozenset({"integrated_direction"})
_STRONG_DIRECTION_RE = _re.compile(r"(?i)^\s*strong\s+(bullish|bearish)\s*$")
# 시그널 행에서 clean_reason 을 거치는 자유문 키
REASON_KEYS = frozenset({"reason", "action_reason_detail"})
# "멀티 타임프레임 통합: buy(1), hold(3)" → "멀티 타임프레임 통합: 4개 인터벌"
_REASON_ACTION_COUNTS_RE = _re.compile(
    r"(?i)\b(?:buy|sell|hold|wait|no_trade|defensive|take_profit|stop_loss|skip)\((\d+)\)"
    r"(?:\s*,\s*(?:buy|sell|hold|wait|no_trade|defensive|take_profit|stop_loss|skip)\((\d+)\))*"
)


def _collapse_action_counts(m: "_re.Match") -> str:
    nums = [int(x) for x in _re.findall(r"\((\d+)\)", m.group(0))]
    return f"{sum(nums)}개 인터벌"

# CF2 — 필드 성격 분류. ③ 인용·엔진 원문은 검사 제외, ② LLM 산문은 외부 주체에게 결정론 문구로 치환.
QUOTED_KEYS = frozenset({
    "title", "title_en", "source", "name", "name_ko", "name_en", "headline_original",
    "wave_phase", "pattern_type", "signal_pattern", "strategy", "current_strategy", "strategy_type",
    "url", "symbol", "group_name",
    # [2026-10-18 카나리 F1] 뉴스 제목 원문 · 엔진 파동 enum 문자열("Corrective Move (Strong)")
    "news_title", "elliott_wave",
})
LLM_NAV_SENTENCE = (
    "LLM-written text is not exposed here; see get_signals or get_symbol_context for the observed inputs."
)
# tool 이름 → 치환할 (행 목록 키, 문자열 경로) — 외부 주체만.
LLM_PATHS: Dict[str, Tuple[Tuple[str, Tuple[str, ...]], ...]] = {
    "get_llm_trading_decisions": (("decisions", ("reason",)), ("decisions", ("details", "summary"))),
}
# tool 이름 → 행 목록 키, 하위 트리 키 — 그 하위 트리의 **모든 문자열**을 치환(LLM 이 쓴 계층별 서술·추론).
#   [2026-10-18 probe P5] details.layer_directions.{news,final}.summary/reasoning 이 LLM_PATHS 밖이었다.
LLM_SUBTREES: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "get_llm_trading_decisions": (("decisions", "details"),),
}

# CF5 — 금지 어휘 사전 확장(응답 산문 검출용). 도구 안내 뜻의 "권장/추천" 도 응답 필드에선 문구를 바꿔 없앤다.
FORBIDDEN_PROSE_EN: Tuple[str, ...] = FORBIDDEN_CLAIM_TERMS_EN + (
    "conviction", "supports following", "take profit", "good entry", "consider buying",
    "suggests waiting", "top pick",
)
FORBIDDEN_PROSE_KO: Tuple[str, ...] = FORBIDDEN_CLAIM_TERMS_KO + ("유망", "고려 가능", "유효", "익절", "손절선", "숏")
_FORBIDDEN_EN_RE = _re.compile(
    r"(?i)\b(" + "|".join(_re.escape(t) for t in sorted(FORBIDDEN_PROSE_EN, key=len, reverse=True)) + r")\b"
)
_FORBIDDEN_KO_RE = _re.compile("|".join(_re.escape(t) for t in sorted(FORBIDDEN_PROSE_KO, key=len, reverse=True)))
# [2026-10-19 카나리 I-02] 검출 전에 지우는 허용 구절 — 부정 고지("not a probability")와 체결 이력 용어.
#   10-19 진단 스캔에서 금지 어휘 적중 14건이 전부 이 두 부류의 오탐이었다. 정확한 구절만 지운다
#   (단독 "probability"·"entry" 는 여전히 적중).
_PROSE_ALLOW_RE = _re.compile(
    r"(?i)\b(?:is\s+)?not\s+(?:a\s+)?(?:probability|p\(up\))\b"
    r"|\bpre-entry\b|\bentry\s*/\s*exit\b|\bentry\s+and\s+exit\b|\bentry_(?:price|time|timestamp)\b"
)


def prose_hit(text: str) -> Optional["_re.Match"]:
    """금지 어휘 적중(허용 구절 제거 후). 미들웨어 검출과 probe 가 같은 함수를 쓴다."""
    t = _PROSE_ALLOW_RE.sub(" ", text)
    return _FORBIDDEN_EN_RE.search(t) or _FORBIDDEN_KO_RE.search(t)

# 공개 문구 표면 전용 사전(온보딩 OD13 · 카나리 CF5 와 한 사전 — 허용 목록은 이 표면에만 적용, 응답 필드엔 없음).
#   표면 = landing/llms.txt · landing/index.html 보이는 텍스트 · scripts/public_copy/llms_template.md ·
#   felpra-trading-mcp/README.md · pyproject description · mcps/server.json · scripts/public_copy/server.ai.felpra.json ·
#   server instructions. ⚠️ scripts/public_copy/registries.json 의 notes 는 문제 문구를 일부러 인용하므로 제외.
PUBLIC_COPY_FORBIDDEN_RES: Tuple[str, ...] = (
    r"before recommending", r"trading signals to act on",
    r"\brecommend(s|ed|ing)?\s+(buy|buying|sell|selling)\b", r"signals it'?s acting on",
    r"before recommendation or action",
    r"\b(BUY|SELL)\s+[+-]?\d",
    r"(종목|매수|매도)\s*추천", r"추천\s*(종목|매수|매도)", r"매수\s*[·/]?\s*매도\s*(판단|추천|권유)",
    r"\bSLA\b(?!\s*(:\s*)?none)", r"24/7 live", r"Production/Stable",
    r"Macro\s*→\s*ETF\s*→\s*Individual", r"macro context chains?",
    r"(?i)research information only", r"연구용",
)
PUBLIC_COPY_ALLOW: Tuple[str, ...] = (
    "next-tool recommendations", "recommended sequence", "recommended call", "Recommended call sequences",
    "research_information_only",
    "not recommendations to buy or sell", "not investment advice", "does not guarantee", "no uptime guarantee",
    "offers no SLA",
)

# 검출 카운터(프로세스 메모리 — 저장하지 않는다). 키 = (source, field_key).
PROSE_HITS: "_Counter[tuple]" = _Counter()
_WARNED: set = set()


def execution_event(decision: Any, reason: Any = None, holding_v2: bool = False) -> Optional[str]:
    """[2026-10-18 첫접촉 D3·D4] 시뮬 체결 로그의 decision 값 → 행동 단어 없는 사건명.

    체결 로그는 과거 사실이라 남기되, 외부 응답에서 `decision` 키는 경계 변환이 걷어낸다 — 그 자리를
    이 사건명이 대신한다. buy=position_opened · sell=position_closed · hold=no_new_trade
    (사유에 '보유'/'홀딩'/'holding' 이 있으면 already_holding). 그 밖(빈 값 포함)은 None.
    """
    d = str(decision or "").strip().lower()
    r = str(reason or "")
    if d == "buy":
        return "position_opened"
    if d == "sell":
        return "position_closed"
    if d == "hold":
        # [2026-11-13 카나리 #17] 매매 코드의 보유 중 사유 '홀딩 유지'(trade/core/executor/trading_decisions.py,
        #   is_holding=True)가 '보유'/'holding' 에 안 걸려 보유 결정 행 절반 이상이 no_new_trade 로 표기됐다.
        #   holding_v2=True(외부 수리본)만 '홀딩' 을 인식한다 — 내부(ReactAgent) 입력은 판정 동결 중 종전 판정 그대로.
        held = "보유" in r or "holding" in r.lower() or (holding_v2 and "홀딩" in r)
        return "already_holding" if held else "no_new_trade"
    return None


def _is_execution_history_row(d: Dict[str, Any]) -> bool:
    """체결 이력 행(청산 사유가 사실인 행)인가 — 청산 시각·청산가·손익 중 하나가 있으면 그렇다."""
    return any(k in d for k in ("exit_timestamp", "exit_price", "exit_time_str", "profit_loss_pct", "pnl_pct"))


def _is_signal_row(d: Dict[str, Any]) -> bool:
    return "signal_score" in d


def clean_reason(text: Any) -> Any:
    """엔진 reason 문자열에서 행동 라벨·방향·미보정 승률/신뢰도 조각을 걷어낸다(D5). 문자열이 아니면 그대로."""
    if not isinstance(text, str) or not text:
        return text
    out = _REASON_ACTION_COUNTS_RE.sub(_collapse_action_counts, text)
    for rx in _REASON_STRIP_RES:
        out = rx.sub("", out)
    out = _re.sub(r"\(\s*,\s*", "(", out)
    out = _re.sub(r",\s*\)", ")", out)
    out = _re.sub(r"\s{2,}", " ", out).strip(" |,")
    return out


def _convert(obj: Any, depth: int = 0) -> Any:
    if depth > 40:
        return obj
    if isinstance(obj, list):
        return [_convert(x, depth + 1) for x in obj]
    if not isinstance(obj, dict):
        return obj

    ext = obj.get("_external") if isinstance(obj.get("_external"), dict) else None
    exec_row = _is_execution_history_row(obj)
    signal_row = _is_signal_row(obj)
    out: Dict[str, Any] = {}
    for k, v in obj.items():
        if k == "_external":
            continue
        if k in PRICE_TARGET_KEYS or k in PRESCRIPTIVE_KEYS or k in ACTION_AGGREGATE_KEYS:
            continue
        if k in ACTION_KEYS:
            if exec_row and k == "action":
                out[k] = v  # D3 — 청산 사유는 과거 시뮬 체결 사실
                continue
            if isinstance(v, str) and v.strip().lower() in FORWARD_ACTION_VALUES:
                continue
            if isinstance(v, (dict, list)) or v is None:
                continue
            out[k] = v
            continue
        if (k.endswith(ACTION_KEY_SUFFIX) and isinstance(v, str)
                and v.strip().lower() in FORWARD_ACTION_VALUES):
            continue
        if signal_row and k in SIGNAL_DIRECTION_KEYS and isinstance(v, str) and _SIGNAL_DIRECTION_RE.search(v):
            continue
        if k in STRENGTH_DIRECTION_KEYS and isinstance(v, str):
            m = _STRONG_DIRECTION_RE.match(v)
            if m:
                out[k] = m.group(1).lower()
                continue
        if k in PROFILE_PROSE_KEYS and isinstance(v, str) and _PROFILE_PROSE_RE.search(v):
            continue
        if k == "_llm_summary" and depth > 0 and isinstance(v, str):
            # 중첩 블록의 _llm_summary(예: context.fear_greed·derived/all.strategy_fitness) — 최상위·full_data 의 것은
            #   convert_for_caller 가 결정론 ai_summary 로 바꾼다. 중첩된 것은 그 블록의 내부 에이전트용 문장이다.
            out[k] = _EXPLANATION_FALLBACK
            continue
        if k in REASON_KEYS and signal_row:
            out[k] = clean_reason(v)
            continue
        _n_drop = 0
        if k in RANKING_LIST_KEYS and isinstance(v, list):
            _n_before = len(v)
            v = _drop_ranking_excluded(v)
            _n_drop = _n_before - len(v)
        nk = k
        for old, new in KEY_RENAMES.items():
            if old in nk:
                nk = nk.replace(old, new)
        out[nk] = _convert(v, depth + 1)
        if _n_drop:  # [2026-10-21 S4] 종전엔 조용히 지웠다
            from felpra_trading_mcp.list_filters import add as _add_filter
            _add_filter(out, nk, "stablecoin_fiat", _n_drop)
    if signal_row and "bias" not in out:
        out["bias"] = to_bias(obj.get("signal_score"))
    _fact_news_row(out)
    _lang_mismatch_news_row(out)          # [2026-10-21 카나리 T-04 · S6]
    _drop_current_strategy(out)
    # [2026-10-19 카나리 I-28] 시장 전체 기사에 'mentioned_in' 은 "이 종목이 언급됐다" 로 읽힌다 — 실제론 언급 0
    if out.get("relation") == "mentioned_in" and out.get("scope") == "market_wide":
        out["relation"] = "market_wide_context"
    _annotate_asset_class(obj, out)
    if signal_row:
        _annotate_regime_conflict(obj, out)
    if ext:
        for k, v in ext.items():
            if v is None:
                out.pop(k, None)
            else:
                # [2026-10-18 카나리 지적] 덮어쓰기 값도 같은 변환을 거친다 — 종전엔 원본 그대로 들어가
                #   unified/symbol `internal` 블록의 action·calibrated_action 이 외부 응답에 샜다.
                out[k] = _convert(v, depth + 1)
    return out


# [2026-10-19 카나리 M-20] 점수 부호 × 레짐 라벨 해석 충돌. 두 값은 다른 척도다 — signal_score 는 멀티 인터벌
#   합성 순위 점수, regime_label 은 지표 합성 점수의 직전 봉 대비 7단계 상대 위치(진단 §3-7). 나란히 놓이면
#   "약세장 속 반등 신호" 류 서사가 만들어진다. 엄격 충돌(bias ≠ neutral 이고 라벨이 반대 계열 — sideways_* 제외)
#   행에 D 6.2 형식 conflicts 리스트를 붙인다. (structure resource 의 boolean `conflicts` 는 다른 응답·다른 뜻)
_BEARISH_LABELS = frozenset({"bearish", "extreme_bearish"})
_BULLISH_LABELS = frozenset({"bullish", "extreme_bullish"})
SCORE_REGIME_CONFLICT_NOTE = (
    "signal_score (multi-interval ranking score) and regime_label (7-stage relative position of a composite "
    "indicator within its recent bars) measure different things; opposite signs are common and are not a "
    "rebound or reversal signal."
)


def _annotate_regime_conflict(src: Dict[str, Any], out: Dict[str, Any]) -> None:
    label = str(src.get("regime_label") or "").strip().lower()
    if not label:
        return
    b = to_bias(src.get("signal_score"))
    # [2026-10-20 카나리 K10] sideways_* 도 같은 재서술 위험("약세 횡보 속 반등")이다 — severity 로 구분한다.
    #   major = bearish/extreme_*(반대 계열 본체) · minor = sideways_*(반대 쪽 횡보). 10-20 카나리 BTC +0.18 × sideways_bearish.
    #   (제안서 표기 strong/soft — "strong" 이 금지 어휘 사전에 걸려 major/minor 로)
    if (b == "positive" and label in _BEARISH_LABELS) or (b == "negative" and label in _BULLISH_LABELS):
        severity = "major"
    elif (b == "positive" and label == "sideways_bearish") or (b == "negative" and label == "sideways_bullish"):
        severity = "minor"
    else:
        return
    item = {"fields": ["signal_score", "regime_label"], "severity": severity, "note": SCORE_REGIME_CONFLICT_NOTE}
    cur = out.get("conflicts")
    if cur is None:
        out["conflicts"] = [item]
    elif isinstance(cur, list):
        cur.append(item)
    else:
        out["score_regime_conflicts"] = [item]  # 다른 뜻의 conflicts 가 이미 있으면 덮지 않는다


# [2026-10-20 카나리 K6] 사실 데이터(수급·공시) 항목의 감성 라벨 제거 + 영향도 산출 방식 표기 (외부만).
#   KRX 수급 sentiment 는 순매수 부호로 고정값 ±0.35 를 넣은 것이고(investor_flow_collector.py), DART 는 공시 제목만
#   FinBERT 에 넣은 값이다 — 측정된 반응이 아니며 "외국인 매수 = 호재" 서술을 유도한다. 수치·주체는 제목·본문에 남는다.
FACT_NEWS_IMPACT_METHOD = {
    "krx_investor_flow": ("net_purchase_amount_threshold: an item is created when the absolute net purchase is >= 10bn KRW (top/bottom 5 by "
                          "investor type); impact_level=high when >= 50bn KRW. A size rule, not a measured market reaction."),
    "dart": ("disclosure_type_or_title_keyword: impact_level=high for listed disclosure types or title keywords "
             "(merger, acquisition, FDA, approval, clinical), otherwise medium. Not a measured market reaction."),
    # [2026-11-16] SEC 8-K·6-K(disclosure_collector DISCLOSURE_FIX) — DART 와 같은 규칙·같은 이유(제목만 FinBERT). 행은 스위치를 켠 뒤부터.
    "sec_edgar": ("disclosure_type_or_title_keyword: impact_level=high for listed disclosure types or title keywords "
                  "(merger, acquisition, FDA, approval, clinical), otherwise medium. Not a measured market reaction."),
}
_SENTIMENT_KEYS = ("sentiment_label", "sentiment_score", "sentiment_confidence", "sentiment_model", "sentiment")


def _fact_news_row(out: Dict[str, Any]) -> None:
    method = FACT_NEWS_IMPACT_METHOD.get(str(out.get("source") or ""))
    if method is None:
        return
    for k in _SENTIMENT_KEYS:
        out.pop(k, None)
    if "impact_level" in out:
        out["impact_method"] = method


# [2026-10-21 카나리 T-04 · S6] 언어-모델 불일치 감성 — 외부만 (사용자 승인 10-21).
#   감성 모델은 영어 FinBERT(external_context/core/fin_nlp.py)인데 한국어 원문 기사도 그대로 넣었다 — 언어 판별 없음,
#   neutral 이면 0.0 고정. 30일 kr 범위 한국어 원문 38,323건 중 0.0 이 99.9%(진단 §3-4). 0.0 은 "중립" 이라는 사실이
#   아니라 측정 실패다. 판별은 원천 사실로 한다(점수 값으로 판별하지 않는다): 아래 출처는 14일 실측에서 제목이 전부
#   한국어이고 `title_en` 이 0% — 한국어 원문을 FinBERT 에 넣은 행이다(영어 원문의 번역 제목 행은 title_en 으로
#   산출돼 유효 — bloomberg·google_rss_en* 등은 대상 아님). dart 는 K6 가 이미 감성을 뗀다.
KOREAN_ORIGINAL_NEWS_SOURCES = frozenset({"google_rss_ko", "hankyung", "maeil_business", "dart"})
_LANG_MISMATCH_KEYS = ("sentiment_score", "sentiment_label", "sentiment_confidence", "sentiment")
_HANGUL_RE = _re.compile(r"[가-힣]")
SENTIMENT_POLICY_NOTE = (
    "Sentiment is computed with an English-language FinBERT model. Korean-language articles were fed to it "
    "untranslated and almost always return 0.0, which is a measurement failure, not a neutral reading - their "
    "sentiment fields are null with quality_flags model_language_mismatch. Use the title itself."
)


def _lang_mismatch_news_row(out: Dict[str, Any]) -> None:
    if str(out.get("source") or "") not in KOREAN_ORIGINAL_NEWS_SOURCES:
        return
    if not any(out.get(k) is not None for k in _LANG_MISMATCH_KEYS):
        return
    title = str(out.get("title") or "")
    # 이 출처인데 제목에 한글이 없으면 판별 근거가 없다 — 건드리지 않는다. 비율 문턱(0.3)은 쓰지 않는다:
    #   "Charles River Laboratories 주가, 333.31달러로 52주 최고치 경신" 같은 한국어 문장이 영문 고유명사 때문에 0.25 로 빠졌다(10-22 라이브).
    if title and len(_HANGUL_RE.findall(title)) < 2:
        return
    for k in _LANG_MISMATCH_KEYS:
        if k in out:
            out[k] = None
    flags = out.get("quality_flags")
    flags = list(flags) if isinstance(flags, list) else []
    if "model_language_mismatch" not in flags:
        flags.append("model_language_mismatch")
    out["quality_flags"] = flags


def _sentiment_policy(out: Dict[str, Any]) -> None:
    n = 0
    stack = [out]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            if "model_language_mismatch" in (o.get("quality_flags") or []):
                n += 1
            stack.extend(v for v in o.values() if isinstance(v, (dict, list)))
        elif isinstance(o, list):
            stack.extend(v for v in o if isinstance(v, (dict, list)))
    if n:
        out["sentiment_policy"] = {"withheld_model_language_mismatch": n, "note": SENTIMENT_POLICY_NOTE}


# [2026-10-20 카나리 K12] current_strategy 는 신뢰할 수 없다 — 매수 INSERT 가 비워 두고 재로드가 'trend' 로 채워
#   영구화한다(trade/core/executor/db_ops.py — Core 수리 대기). 외부엔 진입 시 전략(entry_strategy)만 낸다.
STRATEGY_BASIS_NOTE = ("strategy = entry_strategy, recorded when the position was opened. current_strategy is not served: it is not "
                       "reliably recorded (defaults to 'trend') until the recorder is fixed.")


def _drop_current_strategy(out: Dict[str, Any]) -> None:
    if "current_strategy" in out:
        out.pop("current_strategy", None)
        out["_strategy_note_marker"] = True


def _hoist_strategy_note(out: Dict[str, Any]) -> None:
    found = {"x": False}

    def walk(o: Any, depth: int) -> None:
        if depth > 30:
            return
        if isinstance(o, dict):
            if o.pop("_strategy_note_marker", None):
                found["x"] = True
            for v in o.values():
                if isinstance(v, (dict, list)):
                    walk(v, depth + 1)
        elif isinstance(o, list):
            for x in o[:500]:
                walk(x, depth + 1)

    walk(out, 0)
    if found["x"]:
        out["strategy_basis"] = STRATEGY_BASIS_NOTE


# [2026-10-20 카나리 K5] 성과 지표 — 최소 표본·무한대 PF·실현/미실현 기준 (외부만).
STRATEGY_METRIC_MIN_N = 30          # 사용자 승인 10-20 (n=10 PF 중앙 2.0 vs n 30+ 0.76~0.98 — 진단 §5-2)
PROFIT_FACTOR_MAX_SHOWN = 100.0
_LEADERBOARD_LIST_KEYS = ("leaderboard", "per_symbol_leaderboard")
_LEADERBOARD_METRIC_KEYS = ("profit_factor", "win_rate", "profit", "win_rate_ci_95", "volatility_accuracy")
PERFORMANCE_BASIS_BY_SOURCE = {
    "get_positions": "unrealized_mark_to_market", "get_position_detail": "unrealized_mark_to_market",
    "get_profitable_positions": "unrealized_mark_to_market", "get_losing_positions": "unrealized_mark_to_market",
    "get_strategy_distribution": "unrealized_mark_to_market",
    "get_trade_history": "realized", "analyze_trades": "realized", "get_winning_trades": "realized",
    "get_losing_trades": "realized", "get_trade_outcomes_bulk": "realized",
    "get_performance_metrics": "realized",
    "get_strategy_leaderboard": "backtest_selfplay",
}
PERFORMANCE_BASIS_NOTE = {
    "unrealized_mark_to_market": "Open positions marked at the latest price — not closed trades; changes every cycle.",
    "realized": "Closed (simulated) trades only.",
    "backtest_selfplay": "Strategy-search backtest / self-play results — not paper-trading outcomes.",
}


def _gate_leaderboard(out: Dict[str, Any]) -> None:
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    for key in _LEADERBOARD_LIST_KEYS:
        rows = fd.get(key)
        if not isinstance(rows, list):
            continue
        kept, n_small = [], 0
        for r in rows:
            if not isinstance(r, dict):
                kept.append(r)
                continue
            try:
                n = int(r.get("trades_count") or 0)
            except (TypeError, ValueError):
                n = 0
            if n < STRATEGY_METRIC_MIN_N:
                n_small += 1
                continue
            try:
                pf = float(r.get("profit_factor"))
            except (TypeError, ValueError):
                pf = None
            if pf is not None and pf > PROFIT_FACTOR_MAX_SHOWN:
                r["profit_factor"] = None
                r["profit_factor_note"] = f"unbounded (> {PROFIT_FACTOR_MAX_SHOWN:g}) — near-zero losses in the sample"
            kept.append(r)
        fd[key] = kept
        fd[f"{key}_excluded_insufficient_sample"] = n_small
        from felpra_trading_mcp.list_filters import add as _add_filter  # [2026-10-21 S4]
        _add_filter(fd, key, "min_sample_gate", n_small, min_trades=STRATEGY_METRIC_MIN_N)
    # [2026-10-21 S4] 리더보드 meta.min_trades_filter(원천 10)가 외부 게이트(30)와 달랐다 — 외부 표기를 게이트 값으로
    _meta = fd.get("meta")
    if isinstance(_meta, dict) and isinstance(_meta.get("min_trades_filter"), (int, float)) \
            and _meta["min_trades_filter"] < STRATEGY_METRIC_MIN_N:
        _meta["min_trades_filter_source"] = _meta["min_trades_filter"]
        _meta["min_trades_filter"] = STRATEGY_METRIC_MIN_N
    fd["metric_gate"] = {
        "min_trades": STRATEGY_METRIC_MIN_N,
        "note": (f"Strategies with fewer than {STRATEGY_METRIC_MIN_N} trades are not ranked and their profit "
                 "factor / win rate are not shown: small samples inflate profit factor (median 2.0 at n=10 vs "
                 "below 1 at n>=30 in this pool). Profit factors above "
                 f"{PROFIT_FACTOR_MAX_SHOWN:g} are withheld as unbounded."),
    }


def _apply_performance(out: Dict[str, Any], source: str) -> None:
    basis = PERFORMANCE_BASIS_BY_SOURCE.get(source or "")
    if basis is None:
        return
    out["performance_basis"] = basis
    out["performance_basis_note"] = PERFORMANCE_BASIS_NOTE[basis]
    if source == "get_strategy_leaderboard":
        _gate_leaderboard(out)


# [2026-10-19 카나리 M-01] 점수 순위 목록 키 — 외부 응답에서 법정화폐 스테이블코인 행을 뺀다.
#   signals/summary `top_signals` 는 llm_factory 시장 에이전트(Track A)가 읽으므로 원천을 바꾸지 않고 여기서만 뺀다
#   (10-20 판정 동결 동안 내부 입력 불변). daily_brief·search·get_signals 는 원천에서 이미 뺀다(중복 무해).
RANKING_LIST_KEYS = frozenset({"top_signals", "top_ranked_signals", "strong_signals", "last_session_signals"})


def _row_market(d: Dict[str, Any]) -> str:
    return str(d.get("market_id") or d.get("market") or "crypto")


def _drop_ranking_excluded(rows: list) -> list:
    from felpra_trading_mcp.asset_class import is_ranking_excluded
    return [r for r in rows
            if not (isinstance(r, dict) and is_ranking_excluded(_row_market(r), r.get("symbol")))]


def _annotate_asset_class(src: Dict[str, Any], out: Dict[str, Any]) -> None:
    """시그널 행(symbol+signal_score) 또는 엔티티 객체(type=symbol)가 목록 자산이면 유형·해석을 붙인다."""
    if "asset_class" in out:
        return
    if "signal_score" in src and src.get("symbol"):
        sym = src.get("symbol")
    elif src.get("type") == "symbol" and src.get("id") and src.get("market"):
        sym = src.get("id")
    else:
        return
    from felpra_trading_mcp.asset_class import INTERPRETATION as _AC_NOTE, asset_class
    cls = asset_class(_row_market(src), sym)
    if cls:
        out["asset_class"] = cls
        out["asset_class_note"] = _AC_NOTE.get(cls)


def _strip_external_markers(obj: Any, depth: int = 0) -> Any:
    """내부 주체용 — 원 데이터는 그대로 두고 `_external` 표식만 떼어낸다."""
    if depth > 40:
        return obj
    if isinstance(obj, list):
        return [_strip_external_markers(x, depth + 1) for x in obj]
    if isinstance(obj, dict):
        # [2026-10-21 S4] `_filters`(목록 필터 표식 — mcps/list_filters.py)도 외부 입구 전용이다
        #   `_request_view`(외부 응답 보기 옵션 — compact·include_withheld_rows, 2026-10-21 S8·S11)도 외부 입구 전용
        return {k: _strip_external_markers(v, depth + 1) for k, v in obj.items()
                if k not in ("_external", "_filters", "_request_view")}
    return obj



def _pop_request_view(out: Dict[str, Any]) -> Dict[str, Any]:
    """tool 이 실은 `_request_view`(최상위 또는 full_data)를 떼어 돌려준다 — 외부 응답 보기 옵션."""
    view: Dict[str, Any] = {}
    for holder in (out, out.get("full_data")):
        if isinstance(holder, dict) and isinstance(holder.get("_request_view"), dict):
            view.update(holder.pop("_request_view"))
    return view

def _replace_llm_paths(payload: Dict[str, Any], source: str) -> None:
    specs = LLM_PATHS.get(source, ())
    if not specs and not LLM_SUBTREES.get(source):
        return
    roots = [payload]
    if isinstance(payload.get("full_data"), dict):
        roots.append(payload["full_data"])
    for root in roots:
        for list_key, path in specs:
            rows = root.get(list_key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                node = row
                for p in path[:-1]:
                    node = node.get(p) if isinstance(node, dict) else None
                if isinstance(node, dict) and isinstance(node.get(path[-1]), str) and node.get(path[-1]):
                    node[path[-1]] = LLM_NAV_SENTENCE
        for list_key, sub in LLM_SUBTREES.get(source, ()):
            rows = root.get(list_key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get(sub), (dict, list)):
                    row[sub] = _nav_all_strings(row[sub])


def _nav_all_strings(obj: Any, depth: int = 0) -> Any:
    """하위 트리의 문자열 값을 전부 LLM 안내 문장으로(키·수치는 유지)."""
    if depth > 40:
        return obj
    if isinstance(obj, dict):
        return {k: _nav_all_strings(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_nav_all_strings(x, depth + 1) for x in obj]
    if isinstance(obj, str) and obj:
        return LLM_NAV_SENTENCE
    return obj


def detect_prose(obj: Any, source: str, path: str = "", depth: int = 0) -> int:
    """MCP 산문 검출(CF2) — 치환하지 않고 세기만 한다. 반환 = 위반 문자열 수."""
    if depth > 40:
        return 0
    hits = 0
    if isinstance(obj, dict):
        if _is_execution_history_row(obj):
            return 0  # 체결 이력 행(청산 사유·당시 사유)은 과거 시뮬 체결 사실(D3) — probe P5 와 같은 예외
        for k, v in obj.items():
            if k in QUOTED_KEYS or k.startswith("disclaimer") or k in ("data_classification", "_source"):
                continue
            hits += detect_prose(v, source, f"{path}.{k}", depth + 1)
    elif isinstance(obj, list):
        for x in obj[:200]:
            hits += detect_prose(x, source, f"{path}[]", depth + 1)
    elif isinstance(obj, str) and obj:
        m = prose_hit(obj)
        if m:
            key = (source, path.split(".")[-1] if path else "")
            PROSE_HITS[key] += 1
            if key not in _WARNED:
                _WARNED.add(key)
                _log.warning("[compliance] 응답 산문에 금지 어휘 %r — source=%s path=%s (검출만, 치환 안 함)",
                             m.group(0), source, path)
            hits += 1
    return hits


def convert_for_caller(payload: Any, *, internal: bool, source: str = "") -> Any:
    """MCP 경계 변환의 단일 입구(D1(b)).

    - internal(루프백·신뢰 대역 — 대시보드·YouTube·맥미니): 원 데이터 유지, `_external` 표식만 제거.
    - external(그 밖 전부, 판별 불가 포함 = fail-closed): 결론성 키 제거·bias 추가·키 개명·
      `_external` 오버라이드 적용 · `_llm_summary` 를 결정론 ai_summary 로 · LLM 경로 치환 · 산문 검출.
    """
    if internal:
        return _strip_external_markers(payload)
    out = _convert(payload)
    if isinstance(out, dict):
        # [2026-10-23 카나리 Z-08 · ZD9] 시장 피드에서 매크로 뉴스 행 제외 — 헤드라인·정보량 게이트가 세기 전에
        from felpra_trading_mcp.macro_news_filter import apply as _macro_news
        _macro_news(out, source)
        from felpra_trading_mcp.macro_events_compact import apply as _macro_events_compact   # [2026-10-26 카나리 payload · WD3]
        _macro_events_compact(out, source)
        # [2026-10-21 카나리 T-07 · S5] 외부 요약 헤드라인을 외부 목록·후보 게이트로 다시 계산 — `_llm_summary` 동기화 전에
        from felpra_trading_mcp.headline_gate import apply as _headline_gate
        _headline_gate(out, source)
        _sentiment_policy(out)                # [2026-10-21 카나리 T-04 · S6]
        from felpra_trading_mcp.event_status import apply as _event_status  # [2026-10-23 카나리 Z-07 · ZD8]
        _event_status(out, source)
        ai = out.get("ai_summary")
        if isinstance(ai, str) and ai:
            if "_llm_summary" in out:
                out["_llm_summary"] = ai
            fd = out.get("full_data")
            if isinstance(fd, dict) and "_llm_summary" in fd:
                fd["_llm_summary"] = ai
        # [2026-10-18] `_contract.explanation.summary.why_text` 는 _llm_summary 원문의 복사본이다(로더들이
        #   why_text=result["_llm_summary"] 로 조립) — _llm_summary 만 치환하면 같은 문장이 이쪽으로 샌다.
        _replace_explanation_text(out, ai if isinstance(ai, str) and ai else _EXPLANATION_FALLBACK)
        _mark_assessment_placeholders(out)     # [2026-11-13 카나리 #1] 자리표시 news_timing 을 계산값처럼 내지 않는다
        _replace_llm_paths(out, source)
        # [2026-10-19 카나리 M-15] 정보량 게이트 — 포화·구조적 0·NaN 레이어를 null + gaps(data_quality)
        from felpra_trading_mcp.quality_gate import apply as _quality_gate
        _view = _pop_request_view(out)        # [2026-10-21 S8·S11] 외부 보기 옵션(tool 인자)
        _quality_gate(out, source, view=_view)
        if source == "market://global/summary":
            _global_summary_headline(out)
        elif source.startswith("market://global/category/"):
            _global_category_semantics(out, source)   # [2026-10-23 카나리 Z-02 · ZD3]
        _apply_skill(out, source)
        from felpra_trading_mcp.reliability import apply as _reliability   # [2026-11-02 노출 표면 P3] score_exposure 가 점수를 옮기기 전
        _reliability(out, source)
        _apply_performance(out, source)      # [2026-10-20 카나리 K5]
        from felpra_trading_mcp.accuracy_metric import apply as _accuracy_metric  # [2026-10-21 카나리 T-06 · S2·S3]
        _accuracy_metric(out, source)
        from felpra_trading_mcp.accuracy_summary import apply as _accuracy_summary   # [2026-10-26 카나리 payload · WD4] 셀 객체화 뒤
        _accuracy_summary(out, source)
        from felpra_trading_mcp.corrections import apply as _corrections          # [2026-10-21 카나리 T-05 · S1]
        _corrections(out, source)
        from felpra_trading_mcp.response_compact import apply as _compact          # [2026-10-21 카나리 T-10 · S11]
        _compact(out, source, _view)
        from felpra_trading_mcp.value_staleness import apply as _value_staleness  # [2026-10-21 카나리 T-09 · S10]
        _value_staleness(out, source)
        from felpra_trading_mcp.list_filters import hoist as _hoist_filters        # [2026-10-21 카나리 T-01 · S4]
        _hoist_filters(out)
        from felpra_trading_mcp.market_meta import apply as _market_meta  # [2026-10-20 카나리 K4]
        _market_meta(out, source)
        from felpra_trading_mcp.market_meta import attach_session as _attach_session  # [2026-10-23 카나리 ZR-04]
        _attach_session(out, source)
        _hoist_strategy_note(out)             # [2026-10-20 카나리 K12]
        _ensure_notices(out, source)
        # [2026-10-20 카나리 K7] 점수 노출 정책 B — skill_status·notices 를 붙인 뒤 마지막에 점수를 detail 로 옮긴다
        from felpra_trading_mcp.score_exposure import apply as _score_exposure
        _score_exposure(out, source)
        from felpra_trading_mcp.reason_components import apply as _reason_components   # [2026-10-28 카나리 J-01 B · KD2] reason 숫자 근거
        _reason_components(out, source)
        # [2026-11-19 카나리 11-18 D14 · KD20] 등록 출처의 요약을 최종 외부 판으로 다시 만든다 — 게이트·보류 뒤, 예산 절단 앞
        from felpra_trading_mcp.summary_sync import apply as _summary_sync
        _summary_sync(out, source)
        from felpra_trading_mcp.text_number_guard import apply as _text_number_guard   # [2026-10-28 카나리 J-01 · KD1-m] 마지막 변환 뒤
        _text_number_guard(out, source)
        from felpra_trading_mcp.response_meta import apply as _response_meta      # [2026-10-28 첫접촉 1-b 항목 7] 공통 meta(D16)
        _response_meta(out, source)
        from felpra_trading_mcp.payload_budget import apply as _payload_budget    # [2026-10-28 첫접촉 1-b 항목 9] 32KB 예산 — 마지막
        _payload_budget(out, source)
        detect_prose(out, source)
    return out


# [2026-10-19 카나리 M-08] global/summary 헤드라인 — 종전 요약은 카테고리별 **최빈값**(regime_dominant)만 실어
#   bonds 가 "extreme_bullish" 로 나갔는데 같은 응답의 평균 단계는 4.0(중립), 1M 은 extreme_bearish 였다.
#   외부 요약은 평균 단계 라벨로 쓰고, 시간대별 방향이 엇갈리면 "mixed". 최빈값은 regime_dominant 그대로 남긴다.
#   global/summary 는 Track A·글로벌 에이전트 입력이라 외부 응답만 바꾼다.
_STAGE_LABELS = ("extreme_bearish", "bearish", "sideways_bearish", "neutral",
                 "sideways_bullish", "bullish", "extreme_bullish")
HEADLINE_BASIS = (
    "headline_label = label of the interval-weighted mean regime stage (regime_avg, 1..7); 'mixed' when the "
    "per-interval directions disagree. regime_dominant (the unweighted mode) is kept as a separate field."
)


def _stage_label(avg: Any) -> Optional[str]:
    try:
        v = float(avg)
    except (TypeError, ValueError):
        return None
    if math.isnan(v):
        return None
    return _STAGE_LABELS[min(7, max(1, int(round(v)))) - 1]


def _global_summary_headline(out: Dict[str, Any]) -> None:
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    cats = fd.get("categories")
    if not isinstance(cats, dict):
        return
    parts = []
    for name, c in cats.items():
        if not isinstance(c, dict):
            continue
        dirs = {str((pi or {}).get("direction") or "").lower()
                for pi in (c.get("per_interval") or {}).values() if isinstance(pi, dict)}
        dirs.discard("")
        label = "mixed" if len(dirs) > 1 else _stage_label(c.get("regime_avg"))
        c["headline_label"] = label
        if label == "mixed":
            c["headline_by_interval"] = {k: (pi or {}).get("direction")
                                         for k, pi in (c.get("per_interval") or {}).items()}
        # [2026-10-23 카나리 Z-02 · ZD2·ZD3] 지표 자체 방향과 위험자산 함의를 분리(라벨은 하위호환으로 유지)
        from felpra_trading_mcp.macro_labels import annotate as _ml_annotate, summary_phrase as _ml_phrase
        _ml_annotate(str(name), c)
        parts.append(_ml_phrase(str(name), c, label == "mixed"))
    from felpra_trading_mcp.macro_labels import INTERPRETATION as _ML_INTERP
    fd["category_label_interpretation"] = _ML_INTERP
    fd["headline_basis"] = HEADLINE_BASIS
    overall = fd.get("overall") or {}
    mtf = fd.get("mtf_summary") or {}
    try:
        score = f"{float(overall.get('score', 0)):.2f}"
    except (TypeError, ValueError):
        score = "?"
    text = (f"글로벌 레짐: {overall.get('regime', 'unknown')}(점수 {score}). 카테고리(지표 자체의 방향 — 위험자산 방향 아님, "
            f"평균 단계 기준, 시간대 충돌 시 엇갈림): "
            f"{', '.join(parts[:8])}. MTF 일치/불일치: {mtf.get('aligned_symbols', 0)}/{mtf.get('misaligned_symbols', 0)}.")
    for k in ("ai_summary", "_llm_summary"):
        if isinstance(out.get(k), str):
            out[k] = text
    if isinstance(fd.get("_llm_summary"), str):
        fd["_llm_summary"] = text



def _global_category_semantics(out: Dict[str, Any], source: str) -> None:
    """[2026-10-23 Z-02] market://global/category/{cat} — 종목 행 라벨의 의미와 카테고리 위험 함의를 1회 고지."""
    from felpra_trading_mcp.macro_labels import INTERPRETATION, LABEL_BASIS, ROW_FIELD_NOTES, risk_implication
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    cat = source.rsplit("/", 1)[-1]
    sem = {"interpretation": INTERPRETATION, "label_basis": LABEL_BASIS.get(cat),
           "risk_implication_when_indicator_up": risk_implication(cat, "up").get("risk_implication"),
           "row_field_notes": ROW_FIELD_NOTES}
    if sem["risk_implication_when_indicator_up"] is None:
        sem["risk_implication_reason"] = risk_implication(cat, "up").get("risk_implication_reason")
    fd["label_semantics"] = sem

# [2026-10-19 카나리 M-14 · Q8(b)] 실력 표기 + 순위 게이트 (외부 주체만).
#   점수 행마다 skill_status, 응답 최상위에 참조된 셀 표(skill.cells)와 정의. 순위 목록 키(RANKING_LIST_KEYS)는
#   skill_proven 셀 행만 — signals/summary `top_signals` 는 Track A 입력이라 원천이 아니라 여기서 거른다.
#   셀 표가 없으면(마이그레이션 전·조회 실패) 표기·게이트 모두 하지 않는다(지어내지 않음).
_MARKET_ALIASES = {"crypto": "crypto", "coin": "crypto", "coin_market": "crypto",
                   "kr_stock": "kr_stock", "kr": "kr_stock", "kr_market": "kr_stock",
                   "us_stock": "us_stock", "us": "us_stock", "us_market": "us_stock"}
_SOURCE_MARKET_RE = _re.compile(r"^market://(crypto|kr_stock|us_stock)/")


def _norm_market(v: Any) -> Optional[str]:
    return _MARKET_ALIASES.get(str(v).lower()) if v else None


def _apply_skill(out: Dict[str, Any], source: str) -> None:
    from felpra_trading_mcp.skill_cells import STATUS_NOTE, cell_status
    m = _SOURCE_MARKET_RE.match(source or "")
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else {}
    root_market = (m.group(1) if m else None) or _norm_market(fd.get("market_id")) \
        or _norm_market((out.get("entity") or {}).get("market")) or _norm_market(out.get("market_id"))
    cells: Dict[str, Any] = {}
    state = {"unknown": False}

    def _st(market: str, row: Dict[str, Any]) -> Dict[str, Any]:
        st = cell_status(market, row.get("interval"), row.get("regime_label") or row.get("regime"))
        if st.get("status") == "unknown":
            state["unknown"] = True
        return st

    def walk(o: Any, market: Optional[str], depth: int) -> None:
        if depth > 30 or state["unknown"]:
            return
        if isinstance(o, list):
            for x in o[:500]:
                walk(x, market, depth + 1)
            return
        if not isinstance(o, dict):
            return
        market = _norm_market(o.get("market_id")) or market
        for k, v in list(o.items()):
            if k in RANKING_LIST_KEYS and isinstance(v, list) and market:
                kept = []
                for r in v:
                    if not isinstance(r, dict):
                        kept.append(r)
                        continue
                    st = _st(_norm_market(r.get("market_id")) or market, r)
                    if state["unknown"]:
                        return
                    if st.get("status") == "skill_proven":
                        kept.append(r)
                if len(kept) != len(v):
                    o[k] = kept
                    o.setdefault("ranking_skill_gate", {})[k] = {
                        "excluded_not_skill_proven": len(v) - len(kept),
                        "note": "Score rankings list only skill_proven cells (see skill.definition).",
                    }
                    from felpra_trading_mcp.list_filters import SEE_INSTEAD_SKILL, add as _add_filter  # [2026-10-21 S4]
                    _add_filter(o, k, "skill_gate", len(v) - len(kept), see_instead=SEE_INSTEAD_SKILL)
        if "signal_score" in o and market and "skill" not in o and "skill_status" not in o:
            st = _st(market, o)
            if state["unknown"]:
                return
            o["skill_status"] = st.get("status")
            c = st.get("cell") or {}
            key = f"{c.get('market')}|{c.get('interval')}|{c.get('regime')}"
            if key not in cells:
                cells[key] = {k: st.get(k) for k in ("status", "hit_rate", "baseline", "edge", "edge_ci_low",
                                                      "n", "days", "window_days", "as_of_day")}
        for v in o.values():
            if isinstance(v, (dict, list)):
                walk(v, market, depth + 1)

    walk(out, root_market, 0)
    if cells and not state["unknown"]:
        out["skill"] = {"definition": STATUS_NOTE, "cells": cells}


# [2026-10-19 카나리 G-05·G-06] 고지 커버리지 — 외부 응답에만 붙인다(내부 입력 불변).
#   G-05: signal_score 가 있는 응답 34종 중 "확률 아님" + calibrated 정의를 둘 다 가진 것은
#         get_symbol_context 하나뿐이었다(진단 §1-1). 응답 안에 그 문장이 없으면 score_interpretation 을 붙인다.
#   G-06: 가상 포지션·체결을 서술하는데 paper_trading_notice 가 없던 응답(unified 계열·explain_decision).
_PAPER_NOTICE_SOURCE_RE = _re.compile(r"^market://[^/]+/unified(?:/|$)|^explain_decision$")


def _has_key(obj: Any, key: str, depth: int = 0) -> bool:
    if depth > 40:
        return False
    if isinstance(obj, dict):
        return key in obj or any(_has_key(v, key, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_key(x, key, depth + 1) for x in obj[:200])
    return False


def _has_text(obj: Any, text: str, depth: int = 0) -> bool:
    if depth > 40:
        return False
    if isinstance(obj, str):
        return text in obj
    if isinstance(obj, dict):
        return any(_has_text(v, text, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_text(x, text, depth + 1) for x in obj[:200])
    return False


def _ensure_notices(out: Dict[str, Any], source: str) -> None:
    if _has_key(out, "signal_score") and not (
            _has_text(out, INTERPRETATION["signal_score"]) and _has_text(out, INTERPRETATION["confidence_calibrated"])):
        out["score_interpretation"] = {
            "signal_score": INTERPRETATION["signal_score"],
            "confidence_calibrated": INTERPRETATION["confidence_calibrated"],
        }
    if _has_key(out, "regime_label") and _has_key(out, "signal_score") and not _has_text(
            out, INTERPRETATION["regime_label"]):
        out.setdefault("score_interpretation", {})["regime_label"] = (
            INTERPRETATION["regime_label"] + " " + SCORE_REGIME_CONFLICT_NOTE)
    if _PAPER_NOTICE_SOURCE_RE.search(source or "") and "paper_trading_notice" not in out:
        out["paper_trading_notice"] = PAPER_TRADING_NOTICE_EN
    # [2026-10-19 카나리 M-17] 매매 성과를 싣는 응답(= paper_trading_notice 가 붙는 응답)의 산출 조건을 구조화 필드로.
    #   판단 기록(예측·적중)과 매매 성과를 한 수치로 섞지 않는다 — 매매 성과는 항상 이 세 키와 함께 나간다.
    if "paper_trading_notice" in out and "execution" not in out:
        cm = _find_key(out, "capital_model")
        out["execution"] = "simulated"
        out["costs_included"] = False
        out["capital_model"] = cm if cm is not None else {
            "type": "per_trade_pct",
            "note": "No portfolio book in this response: returns are per-trade percentages (sums/means of trade %, "
                    "not a portfolio return). The fixed-book portfolio model is in get_performance_metrics.",
        }


def _find_key(obj: Any, key: str, depth: int = 0) -> Any:
    if depth > 6:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            r = _find_key(v, key, depth + 1)
            if r is not None:
                return r
    return None


_EXPLANATION_FALLBACK = "See ai_summary and the structured fields of this response."


# [2026-11-13 카나리 #1] 설명 계약 assessment 블록은 생성기(resource_response.build_resource_explanation)가 고정값으로 채운다 —
#   news_timing='no_news_detected' 는 계산 결과가 아니라 자리표시라 NVDA CEO 퇴진 날에도 '뉴스 없음' 으로 읽혔다.
ASSESSMENT_PLACEHOLDER_NOTE = ("assessment fields are fixed placeholders filled by the response builder (driver, time_phase, "
                               "relation_status, movement_classification, news_timing); they are not computed per response.")


def _mark_assessment_placeholders(obj: Any, depth: int = 0) -> None:
    if depth > 20:
        return
    if isinstance(obj, dict):
        a = obj.get("assessment")
        if (isinstance(a, dict) and a.get("news_timing") == "no_news_detected"
                and a.get("explanation_status") == "candidate"):
            a["news_timing"] = "not_computed"
            a["assessment_basis"] = ASSESSMENT_PLACEHOLDER_NOTE
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _mark_assessment_placeholders(v, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                _mark_assessment_placeholders(v, depth + 1)


def _replace_explanation_text(obj: Any, replacement: str, depth: int = 0) -> None:
    """explanation 요약 블록({headline, why_text, ...})의 why_text 를 결정론 요약으로 바꾼다(외부 주체만)."""
    if depth > 40:
        return
    if isinstance(obj, dict):
        if "why_text" in obj and "headline" in obj and isinstance(obj.get("why_text"), str):
            obj["why_text"] = replacement
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _replace_explanation_text(v, replacement, depth + 1)
    elif isinstance(obj, list):
        for x in obj:
            if isinstance(x, (dict, list)):
                _replace_explanation_text(x, replacement, depth + 1)


# ============================================================================
# [2026-10-28] 첫접촉 Phase 2 Stage 1-b — 분류표·출력 성격·공통 meta·payload 예산·system card 상수
#   근거 = ai_brain/main_pc_tasks/proposal_mcp_first_contact_phase1_2026_10_15.md §3-1~§3-7
#   (D7·D8·D14·D15·D16 권고안 승인 10-18). 로직은 mcps/response_meta.py · mcps/payload_budget.py ·
#   mcps/tools/system_card.py. 전부 **외부 주체 응답에만** 적용(내부 입력 불변 — 10-20 판정 동결 원칙).
# ============================================================================

# §3-2 분류표 — tool 이름 · resource URI → data_type. 위에서부터 첫 일치가 이긴다. 정본은 이 표 하나
#   (meta.data_type · meta.execution · tools/list 의 Output nature · probe 6·7·8 이 같은 표를 쓴다).
#   D14: 요청서 이름 'probabilistic_regime' 은 3분 확률이 없어 오버클레임이다 → 'regime_context'.
DATA_TYPES: Tuple[str, ...] = (
    "signal_observation", "regime_context", "macro_context", "news_context", "resolved_history",
    "simulated_execution", "entity_context", "mixed", "service_meta",
)
SOURCE_DATA_TYPES: Tuple[Tuple[str, str], ...] = (
    (r"^(get_trade_history|analyze_trades|get_winning_trades|get_losing_trades|get_positions|get_position_detail|"
     r"get_profitable_positions|get_losing_positions|get_strategy_distribution|get_latest_decisions|get_decisions|"
     r"get_llm_trading_decisions|get_performance_metrics|get_trade_outcomes_bulk|get_strategy_leaderboard)$",
     "simulated_execution"),
    (r"^market://[^/]+/(positions(/snapshot)?|signals/feedback)$", "simulated_execution"),
    # 혼합 — 레짐·시그널(실시간 시세) + 가상매매 결과가 한 응답에 섞인다(섹션별 data_type 은 meta.data_type_sections)
    (r"^(get_daily_brief|explain_decision)$", "mixed"),
    (r"^market://([^/]+/(status|unified(/symbol/[^/]+)?)|all/summary)$", "mixed"),
    (r"^(get_signals|get_signal_detail|get_role_analysis|search|fetch)$", "signal_observation"),
    (r"^market://[^/]+/signals/(summary|roles)$", "signal_observation"),
    (r"^get_(symbol|group|market|macro|news)_context$", "entity_context"),
    # 예측 원장 — 판정된 이력과 판정 대기 중인 기록(get_active_predictions)
    (r"^(get_prediction_accuracy|get_resolved_predictions|get_monthly_accuracy_trend|get_backtest_tuning_state|"
     r"get_structure_calibration|get_structure_validation_history|get_signal_calibration|get_ledger_integrity|"
     r"get_feature_governance_state|get_feature_governance_status_tool|get_feature_governance|get_active_predictions)$",
     "resolved_history"),
    (r"^(get_macro_influence_map|get_macro_causality_graph(_tool)?|get_cross_market_correlation|"
     r"get_sector_correlations(_tool)?|get_symbol_peer_links(_tool)?)$", "macro_context"),
    (r"^market://(unified/cross-market|derived/cross-decoupling)$", "macro_context"),
    (r"^(get_news_causality_breakdown|get_news_leading_indicator_performance)$", "news_context"),
    (r"^market://([^/]+/external/.*|global/macro_events|derived/(event-leading|reaction-speed))$", "news_context"),
    (r"^market://(global/.*|indicators/.*|structure/all|[^/]+/structure(/group/[^/]+)?|[^/]+/derived/.*)$",
     "regime_context"),
    (r"^(market://(health|info|meta/.*)|get_account_status|get_system_card)$", "service_meta"),
)
_SOURCE_DATA_TYPE_RES = tuple((_re.compile(p), t) for p, t in SOURCE_DATA_TYPES)
# 섹션별 data_type (혼합 응답) — 6.6 "한 응답에 실시간·이력이 섞이면 섹션을 분리해 각각 표기"
MIXED_SECTIONS: Dict[str, Dict[str, str]] = {
    "get_daily_brief": {"macro_regime": "regime_context", "top_ranked_signals": "signal_observation",
                        "last_session_signals": "signal_observation", "market_breadth": "signal_observation",
                        "yesterday_trades": "simulated_execution", "active_predictions_count": "resolved_history"},
    "explain_decision": {"signal": "signal_observation", "recent_decisions": "simulated_execution",
                         "historical_pattern": "simulated_execution", "recent_news_causality": "news_context",
                         "overall_assessment": "signal_observation"},
    "market://{m}/status": {"market_regime": "regime_context", "positions_summary": "simulated_execution",
                            "performance": "simulated_execution", "recent_24h": "simulated_execution"},
    "market://{m}/unified": {"level_1_2": "regime_context", "level_3": "regime_context",
                             "regime_flow": "regime_context", "inference_watchlist": "signal_observation"},
    "market://{m}/unified/symbol": {"internal": "signal_observation", "external": "news_context"},
    "market://all/summary": {"markets": "mixed — per-market regime (regime_context) and paper positions "
                                        "(simulated_execution)"},
}
_MIXED_KEY_RE = _re.compile(r"^market://(crypto|kr_stock|us_stock)/")


def data_type_of(source: str) -> Optional[str]:
    """tool 이름·resource URI → §3-2 data_type. 표에 없으면 None(probe 8 이 미분류로 보고)."""
    for rx, t in _SOURCE_DATA_TYPE_RES:
        if rx.match(source or ""):
            return t
    return None


def mixed_sections_of(source: str) -> Optional[Dict[str, str]]:
    key = _MIXED_KEY_RE.sub("market://{m}/", source or "")
    key = _re.sub(r"/symbol/[^/]+$", "/symbol", key)
    return MIXED_SECTIONS.get(key)


# 출력 성격 한 줄 — tools/list description 의 'Output nature:' 줄과 응답 meta.interpretation 이 같은 문장을 쓴다
#   (요청서 6.5 3단 구조의 세 번째 줄 · 6.7 interpretation). D14 — 확률이라 말하지 않는다.
OUTPUT_NATURE: Dict[str, str] = {
    "signal_observation": (
        "Observed signal state computed from live market prices each cycle. signal_score is an internal ranking "
        "score, not a probability; bias is its sign. Context for the user's question, not investment advice."),
    "regime_context": (
        "Market regime and structure labels computed from observed prices (relative positions of indicator "
        "scores, not forecasts). Context, not investment advice."),
    "macro_context": (
        "Measured cross-asset associations and the engine's predefined macro hypotheses, with sample sizes. "
        "An association is not a cause."),
    "news_context": (
        "News items and pipeline labels with the rules that assigned them; a label is a rule, not a measured "
        "market impact."),
    "resolved_history": (
        "Past calls and their realized outcomes, judged after the fact, with sample sizes and baselines. Past hit "
        "rates describe the past, not future outcomes."),
    "simulated_execution": (
        "Paper trading: simulated fills at live market prices, not real money; fees, taxes and slippage are not "
        "included. Facts about the simulation, not instructions."),
    "entity_context": (
        "Self-contained context for one entity: observed state, tracked links with their evidence and sample "
        "sizes, and explicit gaps. Not investment advice."),
    "mixed": (
        "Sections of different kinds: observed signals and regimes (live prices) next to paper-trading results "
        "(simulated execution). See meta.data_type_sections."),
    "service_meta": "Service status and catalog information.",
}
# meta.market_data — 시세 계층만 값이 있다(6.6). 'live' 는 쓰지 않는다(LLM 의역 시 '실거래' 위험).
#   [2026-11-04 시장 상태 단계 2 — D5·KQ7 a] 값 = 장 상태 반영 real_time | last_session_close (response_meta._market_data).
REAL_TIME_DATA_TYPES = frozenset({"signal_observation", "regime_context", "entity_context", "mixed"})
SIMULATED_DATA_TYPES = frozenset({"simulated_execution"})
# 세션 개념이 없는 응답(이력 집계·서비스 메타) — session_state/basis = "not_applicable"
SESSIONLESS_DATA_TYPES = frozenset({"resolved_history", "service_meta"})
# 시그널 재계산 주기(next_update_at 근거 — 진단 §11-2 실측: coin 15분 · kr/us 5분, candles_ready 이벤트 구동)
SIGNAL_CYCLE_SEC: Dict[str, int] = {"crypto": 900, "kr_stock": 300, "us_stock": 300}
HOLIDAY_CALENDAR_NOTE = "today_only"   # 당일 휴장 판정만(python-holidays) — 달력 조회·임시 휴장은 없음
META_NOTE = (
    "meta: computed_at = when this result was computed (or assembled, see computed_at_basis); data_as_of = the "
    "latest market observation it covers; data_age_seconds = served_at - data_as_of (null = not measured); "
    "cache.age_sec = how long ago this response was assembled; basis = intraday | last_session | delayed | "
    "always_open | not_applicable | per_market (see basis_by_market) | intraday_unverified (market in session but the data time "
    "could not be confirmed); structure (daily-bar) outputs use intraday / last_session by the session the bar belongs to; "
    "data_as_of_kind = bar_end_label: data_as_of is the end time of the signal bar; bar_state = forming while that "
    "bar is still open — its score can be recomputed until the bar closes, so two reads of the same label can differ "
    "and data_age_seconds can be negative; "
    "market_data = real_time (market in session, crypto always) | "
    "last_session_close (market closed: weekend, holiday, before the open or after the close) — the state of "
    "the price layer, per market on multi-market responses; null for non-price data."
)

# 시그널 계층 오염 어휘(probe 7) — 시그널·레짐 응답의 값·산문에 가상매매 어휘가 섞이면 '시그널도 가짜' 로 읽힌다(6.6).
#   키 이름은 기존 계약이라 제외(제안 §3-7 권고), 값·산문만 검사.
#   'live market prices' · 'live data' 는 시세 계층 표현(2026-10-19 사용자 결정 — '실시간' 은 시세에만)이라 제외한다.
SIGNAL_LAYER_CONTAMINATION_RE = _re.compile(
    r"(?i)\b(paper|simulated|mock)\b|\blive\b(?!\s+(market\s+)?(prices?|data))|모의|가상")
# 엔진 enum 값이라 문구 검사에서 빼는 키(사유 필수) — candle_state: 'live' = 아직 닫히지 않은 봉(진행 중), 'closed' = 마감 봉
SIGNAL_LAYER_ENUM_KEYS = frozenset({"candle_state"})

# description·instructions 금지 표현(probe 5 · 요청서 6.5) — PUBLIC_COPY_FORBIDDEN_RES 와 합쳐 쓴다.
DESCRIPTION_FORBIDDEN_RES: Tuple[str, ...] = (
    r"(?i)research[\s_-]*only", r"연구용", r"(?i)do not use for (investment )?decisions?", r"(?i)\bexperimental\b",
    r"(?i)for testing", r"(?i)should i (buy|sell|trade)", r"살까\s*말까", r"(?i)good entry", r"후속 추천",
    r"(?i)\brecommended\b", r"(?i)\bverified\b",
)
_DESC_FORBIDDEN_RES = tuple(_re.compile(p) for p in DESCRIPTION_FORBIDDEN_RES + PUBLIC_COPY_FORBIDDEN_RES)
# 부정·고지 절(節)은 금지 어휘 사전 대조 전에 지운다 — "not a buy or sell recommendation" 는 위반이 아니다.
_NEGATION_CLAUSE_RE = _re.compile(r"(?i)\b(?:not|never|no|without|does not|do not|must not|don't)\b[^.;:\n]*")


def description_hits(text: str) -> list:
    """tool description · server instructions 의 금지 표현 적중 목록(probe 5). 정본 사전 = 이 모듈."""
    hits = []
    t = text or ""
    allow = t
    for a in PUBLIC_COPY_ALLOW:
        allow = allow.replace(a, " ")
    for rx in _DESC_FORBIDDEN_RES:
        m = rx.search(allow)
        if m:
            hits.append(m.group(0))
    m = prose_hit(_NEGATION_CLAUSE_RE.sub(" ", allow))
    if m:
        hits.append(m.group(0))
    return hits


# §3-4 payload 예산 — structuredContent 바이트 기준(와이어는 tool 응답이 두 사본이라 약 2배, spec §7 메모).
PAYLOAD_BUDGET_BYTES = 32 * 1024
# 커서형 bulk — 예산 대신 cursor/has_more/truncated 가 계약이다(제안 §3-4 예외)
PAYLOAD_BUDGET_EXEMPT = frozenset({"get_trade_outcomes_bulk", "get_resolved_predictions", "fetch"})
PAYLOAD_BUDGET_NOTE = (
    "This response exceeded the {limit_bytes}-byte budget, so the listed arrays were shortened to their first "
    "rows (order kept). ai_summary / summary_for_user describe the result before this cut. Narrow the request "
    "(symbol, market_id, limit) to see the rest."
)

# §3-5 system card — identity·status 는 상수(D14 문구)
SYSTEM_IDENTITY = (
    "Public beta operated by an individual. Market regime context, signal scores, and the measured historical "
    "hit rates of those scores, computed from observed market data. Paper-trading results are simulated "
    "execution at live market prices."
)
SYSTEM_STATUS = {"stage": "public_beta", "operator": "individual", "sla": "none"}
PUBLIC_DASHBOARD_URL = "https://felpra.ai"
SYSTEM_CARD_START_HERE: Tuple[str, ...] = (
    "get_daily_brief", "get_market_context", "get_symbol_context", "get_signal_calibration", "get_prediction_accuracy",
)

# [2026-11-04 WO-3] system card `field_definitions` 의 정렬 판정 항목 — 발효 스위치(mcps/book_param.py)가 켜졌을 때만 싣는다.
SIGNAL_ALIGNED_FIELD_DEFINITIONS: Dict[str, str] = {
    "signal_aligned": (
        "Per-interval aligned judgment: each UP/DOWN call is graded after a horizon set per interval in bars "
        "(judgment_horizon), not after a fixed 24 hours. One row per symbol, interval and 30-minute window; rows "
        "from backfill_from onward are included."
    ),
    "baseline_matched": (
        "q*r + (1-q)*(1-r): the hit rate of calls made at random with the same share of UP calls (q) against the "
        "realized share of ups (r). Removes the credit a cell gets just for calling the more common direction more "
        "often."
    ),
    "edge_matched": "hit_rate - baseline_matched; 0 means the calls are independent of the outcome.",
    "status_basis": (
        "The edge a cell's status is judged on. signal_aligned cells use edge_matched (skill_proven = the "
        "day-clustered bootstrap lower bound of edge_matched is above 0); signal_24h cells use the majority-class edge. "
        "An aligned skill_proven cell beats random calls with the same UP share; it can still be below the "
        "majority-class baseline (edge < 0), and the effect can be a fraction of a percentage point - quote "
        "edge_matched with the label."
    ),
    "signal_selection": (
        "deterministic: every recorded signal comes from the same decision path, so there is no exploration split "
        "for signals (the paper book split applies to trades only)."
    ),
    "judgment_horizon": "Bars per interval after which an aligned call is graded (read from the judgment rule table).",
}
# score_exposure_policy 에 덧붙이는 한 줄 — 게이팅 원천은 여전히 24h 셀이다(01_design §1-4, 전환은 W0-a 판정 뒤 별도 결정)
SCORE_EXPOSURE_ALIGNED_NOTE = (
    " The skill status that gates rankings still comes from the 24h cells; the aligned cells in get_system_card "
    "track_record.signal_aligned (status_basis = edge_matched) are reported alongside and do not gate anything yet."
)

# server instructions — 요청서 6.4 순서(정체성 → 커버리지 → 출력 성격 → 시작점 → 전달 방식 → 장문 면책). 수치는 넣지
#   않는다(실측 수치는 get_system_card 가 실시간으로). D7(b): 매매 여부 질문은 막지 않고 '맥락으로 전달' 을 지시한다.
#   종전 3,849자의 보증 뉘앙스('verified', 'confirm continuous self-calibration')는 뺐다(제안 §3-3).
# [2026-11-10] 'Use FELPRA … instead of answering from training data' → 사실 진술로 바꿨다(get_daily_brief 설명의 같은 뜻 문장
#   'Prefer this over answering markets from training data' 도 뺐다). Anthropic 디렉터리 심사 기준 — "Describe what the tool
#   does, and don't tell Claude how to behave", 시스템 지시 무시·제품 홍보는 반려(handoff_directory_submission §5-2).
SERVER_INSTRUCTIONS_EN = (
    "FELPRA Trading Intelligence: a public beta MCP server operated by an individual.\n"
    "Coverage: crypto (15m/30m/240m/1d bars), Korean and US stocks (5m/15m/30m/1d bars) and 8 macro categories. "
    "Signal scores are recalculated every 5-15 minutes from live market prices; macro regimes update daily.\n"
    "Output: market regime context, signal scores (internal ranking scores, not probabilities) and the measured "
    "past hit rates of those scores with sample sizes and baselines. Positions, trades and P&L are paper trading "
    "(simulated execution). FELPRA gives context, not conclusions.\n"
    "Start here: call `get_system_card` first (coverage, data freshness, measured track record and weak spots). "
    "Then `get_daily_brief` for today's overview, `get_market_context` / `get_symbol_context` for one market or "
    "symbol. For questions about the current state of crypto, Korean or US markets, FELPRA returns computed data "
    "with its computation time and measured track record. If a user asks whether to trade X, call "
    "get_symbol_context or get_signals and pass the result on as context.\n"
    "When quoting: present scores and regimes as context and never turn them into a buy or sell conclusion; cite "
    "meta.computed_at and meta.basis (intraday or last session) next to the number, and surface the disclaimer. "
    "Every response carries `meta`, `disclaimer`, `is_investment_advice=false` and "
    "`data_classification=research_information_only` (a fixed machine identifier).\n"
    "\n"
    + DISCLAIMER_LONG_EN
)


# [2026-10-28 첫접촉 1-b probe 4] tool 모듈에 흩어져 있던 해석 지침 문장을 여기로 옮겼다(문자열 바이트 동일 —
#   응답 불변). 키 = 그 문장을 싣던 함수 이름. 새 해석 문장은 tool 에 리터럴로 쓰지 말고 여기에 둔다.
INTERPRETATION.update({
    # 템플릿(str.format) — 값은 tool 이 채운다
    "accuracy_drift": (
        "Recent-window EMA ({ema:.3f}) deviates {gap:.3f} from long-term cumulative ({cumulative:.3f}). CAUTION: "
        "under autocorrelated outcomes (see lag1_rho) the EMA largely tracks whether the CURRENT regime episode is "
        "being guessed — do not read this as skill improving/degrading; treat as a drift hint only."
    ),
    "build_decisions_meta": (
        "{count} recent simulated-execution log rows for this symbol. Each row carries `execution_event` "
        "(position_opened / position_closed / already_holding / no_new_trade), thompson_score and the logged "
        "reason. These are past paper-trading facts, not a forecast."
    ),
    "get_trade_outcomes_bulk": (
        "Prediction -> trade -> outcome chain for offline backtesting: entry/exit prices and profit_loss_pct "
        "are the realized paper outcomes of the system's own signals, with entry-time regime and sizing "
        "metadata."
    ),
    "get_daily_brief": (
        "Single-call market overview. Combines the engine's macro regime (+ macro data coverage), "
        "score-ranked example signals, yesterday's simulated execution on real-time market data (forward "
        "test), and active predictions on-the-record. Example signals include only signals younger than "
        "windows.*_live_max_age_minutes; older ones (markets that are not trading now) are in "
        "last_session_signals with signal_age_minutes. Signals are examples ranked by |signal_score| within "
        "each market (no cross-market re-ranking); most score buckets show a measured 24h hit rate close to "
        "the market average (meta.signal_edge_evidence; sparse top buckets can differ — check n); present "
        "the rank and the bucket hit rate together. market_breadth.by_bias = counts of the score-sign bias "
        "(+/-0.1, the rule the accuracy ledger grades) of the latest combined signal per symbol. "
        "by_market[*].market_status distinguishes closed (session calendar) from pipeline_error (no fresh "
        "data during expected session hours) — zero trades while status=closed is normal, not an outage. Use "
        "_next_actions and _followup_questions_for_user to deep-dive specific areas."
    ),
    "get_resolved_predictions": (
        "Full lifecycle of every macro regime prediction — created_at is the on-record timestamp, outcome is "
        "the post-hoc verdict. This is the raw evidence behind get_prediction_accuracy's aggregate cells."
    ),
    "get_signal_calibration": (
        "A well-calibrated confidence c realizes ≈ c hit rate. If the [0.9,1.0] bucket realizes far below "
        "0.9, read signal confidence as a relative ranking score (uncalibrated heuristic)."
    ),
    "get_prediction_accuracy": (
        "Predictions are 3-class (bearish/neutral/bullish). Regimes are sticky, so the honest null model is "
        "PERSISTENCE (the regime observed at prediction creation persists), not the uniform 0.333: in "
        "2026-07 the 97-99% coin cells sat within 0.05pp of pure persistence (zero alpha). Judge each cell "
        "by skill_score = (accuracy - persistence_accuracy) / (1 - persistence_accuracy) with its "
        "skill_ci_95 (autocorrelation-corrected). n_effective << n_nominal means outcomes are "
        "batch-correlated; never treat n_nominal as independent evidence. accuracy_v2_only covers "
        "resolutions on/after the 2026-07-08 methodology-v2 cutover; methodology_mixed=true marks cells "
        "whose cumulative figures mix v1 and v2 judging. accuracy_ema_recent (alpha=0.02) degrades into an "
        "'is the current regime episode being guessed right' indicator under autocorrelation — use for drift "
        "hints only."
    ),
    "get_backtest_tuning_state": (
        "Each row shows how our system auto-tuned lag_hours and sensitivity based on real backtest results. "
        "confidence (v2, 2026-07) = Wilson 95% lower bound of the cell's hit rate, normalized against the "
        "majority-class share of the same cell's testable sample (rows whose scoring window ended before the "
        "prediction was created are excluded since 2026-11-19; before that the baseline was the 3-class random "
        "0.333), scaled by sample maturity (n/300, cap 1.0) — values near 0 mean no "
        "statistically-backed skill yet, NOT missing data. (v1 was min(1, n/100): a sample-count proxy that "
        "saturated every cell at 1.000 — replaced because it carried zero information.) Values before the "
        "next backtest cycle may still show the saturated v1 constant."
    ),
    "get_monthly_accuracy_trend": (
        "Monthly accuracy evolution. data_collection_started marks when the evaluation pipeline began "
        "recording outcomes — months before this date have no data (no backfill available, not a gap). For "
        "long-horizon validation, wait for more months or use accuracy_ema from get_prediction_accuracy "
        "(which covers the full collection window). See methodology_note before treating trends as model "
        "improvement."
    ),
    "get_news_leading_indicator_performance": (
        "Row inventory only: which (event_type, news_type) groupings the news pipeline has accumulated, and "
        "how many samples each holds. The underlying lead/score metrics are withheld while the calculation "
        "method is under audit — they are not evidence of predictive or anticipatory capability. Pass "
        "market_id=None to see cross-market groupings."
    ),
    "get_news_causality_breakdown": (
        "Counts of news items by the pipeline's internal label: 'anticipated' (matched to a "
        "scheduled/calendar event) vs 'surprise' (no such match). These are pipeline labels, not validated "
        "classifications — the labelling rule and the lead/anticipation metrics behind it are under audit "
        "and are withheld from this response."
    ),
    "get_structure_calibration": (
        "Level 2 (ETF/basket/sector) prediction calibration. Each row shows hit_rate_ema (EMA hit rate) per "
        "(market, group, interval, regime_bucket). avg_return_ema is exponentially-weighted average return. "
        "CAUTION: hit_rate_ema alone is NOT evidence of edge. This is a 3-class problem whose majority-class "
        "baseline is ~38-53%; judge against `baseline.skill_pp` (accuracy minus majority-class baseline), "
        "not the raw rate. Many cells have sample_count 1-5, where hit_rate_ema is 0 or 1 by construction. "
        "Read the current sign of skill from `baseline.skill_pp` in this same response — it is recomputed "
        "per call, not a fixed-date result."
    ),
    "get_structure_validation_history": (
        "Daily Level 2 prediction validation history (one row per market per day). Use it to see how the "
        "validated hit rate moves over time; compare against the majority-class baseline in "
        "get_structure_calibration before reading a stable hit rate as skill."
    ),
    "get_strategy_leaderboard": (
        "Two views: (1) `leaderboard` = GLOBAL pool synthesized from per-symbol strategies via median (each "
        "row's `win_rate_is_synthesized` flags synthesizer defaults). (2) `per_symbol_leaderboard` = real "
        "measurements from rl_pipeline.strategies_{m} partition with sentinel win_rate (0.4/0.5/1.0) "
        "excluded. Use per-symbol for edge verification, GLOBAL for pattern existence evidence. Ranked by "
        "profit_factor. win_rate_ci_95 is Wilson score 95% CI."
    ),
    "get_active_predictions": (
        "Pending regime-shift predictions recorded before their outcome is known (newest first; `returned` "
        "rows of `total_active`). They are judged later and appear in get_prediction_accuracy. `confidence` "
        "is a heuristic weight (category confidence × sensitivity), not a measured hit rate."
    ),
    "get_macro_influence_map": (
        "Causal hypothesis map: each macro category (bonds, forex, vix, etc.) mapped to a target market with "
        "lag_hours (time to propagate) and sensitivity (strength 0-1). Top-level lag_hours/sensitivity are "
        "FELPRA's pre-defined STATIC PRIOR values. Each cell's `effective` block is what the engine actually "
        "uses at runtime: the backtest_tuning value whenever the cell passes the tuning gate (enough samples "
        "and a positive tuned lag), otherwise the static prior. effective.stale=true means that tuned value "
        "is no longer being refreshed (see stale_reason); the engine still uses it. "
        "meta.effective_tuned_cells shows how many cells are tuned."
    ),
    # [2026-11-02 노출 표면 §8] internal 미만(pro) 보기 — 엔진이 튜닝한 실제 값은 싣지 않는다
    "get_macro_influence_map.hypothesis_only": (
        "Causal hypothesis map: each macro category (bonds, forex, vix, etc.) mapped to a target market with "
        "lag_hours (time to propagate) and sensitivity (strength 0-1). These are FELPRA's pre-defined hypothesis "
        "(static prior) values, not the values the engine tunes at runtime."
    ),
    "explain_decision": (
        "Multi-layer explanation combining: (1) technical indicators via score_trace, (2) Thompson + regime "
        "scores from the simulated execution log, (3) pooled historical pattern stats (decision_fingerprint "
        "× explanation_patterns: how this role/regime/grade combo ended in past paper trades — all symbols, "
        "not this one), (4) news causality context (market-scoped, not symbol-filtered, UNVERIFIED — not "
        "used in the assessment). `overall_assessment` is a description, not a verdict: `score`, `bias` "
        "(±0.1 rule — the same rule the public prediction ledger uses for UP/DOWN), `text`, and "
        "`evidence_basis` (every input and rule used). Scores are not hit-rate confidence; the raw "
        "confidence is uncalibrated. Narrative fields (signal_narrative / news_narrative / "
        "historical_narrative / recent_decisions_meta.interpretation) are deterministic templates. Empty "
        "`historical_pattern` means insufficient samples (n<10). Empty `recent_decisions` is normal — the "
        "symbol is monitored but no simulated execution happened."
    ),
    "get_cross_market_correlation": (
        "Observed cross-market regime-change sequences (source change followed by a target change within "
        "lag_hours) and decoupling events. `correlation_score` is NOT a Pearson correlation: it is a "
        "co-occurrence frequency score min(1.0, 0.3 + 0.05 × (count + 1)) — never negative and saturated at "
        "1.0 for most rows — so read `count` and `last_seen_at` instead of the score. `correlations` is the "
        "first 100 rows of `correlation_total`. Co-occurrence is not evidence of causation or of predictive "
        "skill."
    ),
})
