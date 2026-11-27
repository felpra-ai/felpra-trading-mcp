# -*- coding: utf-8 -*-
"""
MCP Tier Registry
==================
MCP Server / MCP API / Claude.ai Integration 이 노출하는 모든 tool 과
resource 의 접근 티어를 한 곳에서 관리한다.

티어 정의 (rate_limiter.TIER_LIMITS · PG api.plans 와 일치):
    - free     : 인증 없음. 1500/day, 60/min.
    - pro      : 유효 키·pro 계정. 50K/day, 200/min.
    - internal : 운영자 전용(루프백·신뢰 대역·internal 키). 상품 요금제가 아니다.

정책 (2026-11-02, 노출 표면 재설계 — req `ai_brain/main_pc_tasks/req_mcp_surface_tiering.md`)
    목록(tools/list·resources/list)과 호출(tools/call·resources/read)을 **같은 티어 표**로 거른다.
    - free 기본 목록 = core 13 + verify 8. 검증 증거(예측 원장·보정·리더보드·지연 공개 체결 이력)는 무료 목록에 둔다 —
      사람이 끼지 않는 자율 에이전트도 설정 없이 이 서버를 믿을지 평가할 수 있어야 하기 때문이다.
    - pro = 실시간 가상매매 표면(보유 포지션·판단 로그·대량 내보내기)과 상관관계 계열.
    - internal = 운영 계측·검증 미완 산출물(튜닝 상태·피처 거버넌스·뉴스 선행/인과 — 뉴스 계산 감사 뒤 재판단).
    - 외부 요금제는 free·pro 둘뿐이다.
    - 등록 표에 없는 tool·resource 는 DEFAULT_TIER = internal (fail-closed) — 새 도구가 표 등록 없이 외부에 새지 않는다.
      `_self_check()` 와 `missing_from_registry()`(테스트 강제)가 등록 누락을 잡는다.
    - 숨김 별칭(TOOL_ALIASES)은 어느 티어의 목록에도 나오지 않고, 호출은 새 도구의 티어를 따른다.
    왜 바꿨나: 46개 평면 목록은 무료 호출자의 도구 선택을 흐렸고(중복·옛 이름·운영 계측이 섞임), 실시간 가상매매
    표면은 신뢰 평가에 필요하지 않으며, 운영 정보(연결 풀 등)가 같은 무료 표면으로 나가고 있었다.

정책 기록 (2026-04-27 → 2026-11-02 대체): 방안 B "이중 청중 노출"
    FELPRA 의 모든 trading 데이터는 paper trading 결과 (가상매매) — 사용자 본인 자금 아님.
    AI 신뢰 funnel 의 핵심은 raw evidence + provenance 노출이라, paywall 뒤에 두면 self-defeat.
    → 모든 도구 free, 차등은 호출량만. 응답 자체에서 청중을 분리(AI = full_data + ai_summary, 인간 = summary_for_user).
    이 판단 중 "검증 증거는 paywall 뒤에 두지 않는다" 는 새 정책의 verify 묶음으로 이어진다.

사용처:
    - mcps/server.py RateLimitMiddleware : HTTP 단계 조기 차단(분류된 이름만) + 호출자 티어를 scope state 에 싣는다.
    - mcps/tier_middleware.py            : FastMCP 단계 목록 필터·호출 게이트·티어 보기(_tier_view)·추천 정리.
    - discovery / tool-chains / system card / prompts : visible_tools(tier) 로 보이지 않는 항목을 나열·추천하지 않는다.

판정 규칙:
    - tools 는 이름(string) 기준. 별칭은 새 도구의 티어.
    - resources 는 URI 기준 — 시장 세그먼트(crypto/coin/kr_stock/kr/us_stock/us/{market_id})를 `{m}` 으로 정규화한 뒤
      경로 경계 최장 prefix 매칭. concrete URI 와 템플릿 URI 를 같은 표로 판정한다.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 티어 서열 (숫자가 높을수록 상위)
# ---------------------------------------------------------------------------
TIER_RANK: Dict[str, int] = {
    "free": 0,
    "pro": 1,
    "internal": 2,
}
PUBLIC_TIERS: Tuple[str, ...] = ("free", "pro")  # 외부 요금제 — internal 은 운영자용

DEFAULT_TIER = "internal"  # [2026-11-02] fail-closed — 등록 안 된 신규는 외부에 노출하지 않는다(종전 free).


def tier_satisfies(caller_tier: str, required_tier: str) -> bool:
    """caller_tier 가 required_tier 이상인지."""
    return TIER_RANK.get(caller_tier, -1) >= TIER_RANK.get(required_tier, 99)


# ---------------------------------------------------------------------------
# Tool 묶음 · 티어 (2026-11-02)
# ---------------------------------------------------------------------------
# 묶음은 노출 범위가 아니라 안내 순서·분류 메타데이터다(system card · meta/discovery 가 이 순서로 안내한다).
TOOL_GROUPS: Dict[str, Tuple[str, ...]] = {
    "core": (
        "get_system_card", "get_daily_brief", "search", "fetch",
        "get_symbol_context", "get_group_context", "get_market_context", "get_macro_context", "get_news_context",
        "get_signals", "explain_decision",
        # [2026-07-23 R3] 트랙레코드 지표 — 블로그·외부 검증 루프의 키스톤
        "get_performance_metrics",
        # OAuth P3a — MCP_OAUTH_MODE=on 일 때만 등록된다. 계정 연결 게이트는 RateLimitMiddleware 가 따로 건다.
        "get_account_status",
    ),
    "verify": (
        "get_prediction_accuracy", "get_active_predictions", "get_resolved_predictions", "get_ledger_integrity",
        "get_signal_calibration", "get_structure_calibration", "get_strategy_leaderboard",
        # free 는 청산 후 24시간 지난 청산 거래만(지연 공개) — mcps/tools/trade_history.py
        "get_trade_history",
    ),
    "pro": (
        "get_positions", "get_position_detail", "get_strategy_distribution", "analyze_trades", "get_decisions",
        "get_trade_outcomes_bulk", "get_cross_market_correlation", "get_sector_correlations",
        "get_macro_causality_graph", "get_symbol_peer_links", "get_macro_influence_map",
    ),
    "internal": (
        "get_backtest_tuning_state", "get_feature_governance",
        # 뉴스 계산 감사가 끝나면 다시 판단
        "get_news_leading_indicator_performance", "get_news_causality_breakdown",
    ),
}
GROUP_TIER: Dict[str, str] = {"core": "free", "verify": "free", "pro": "pro", "internal": "internal"}

TOOL_TIERS: Dict[str, str] = {name: GROUP_TIER[g] for g, names in TOOL_GROUPS.items() for name in names}
TOOL_GROUP: Dict[str, str] = {name: g for g, names in TOOL_GROUPS.items() for name in names}

# 숨김 별칭 — 목록에 나오지 않고 호출은 받는다. 티어 = 새 도구의 티어. 응답 meta.deprecated = {"use", "args"}.
# 제거 = analytics 원장에서 외부 호출 4주 연속 0건 확인 뒤 별도 PR (요청서 §3-2).
# ⚠️ 내부 소비자(api/mcp_client.py · api/routers/data_api.py · llm_factory)가 아직 옛 이름을 부른다 — 제거 전에 옮길 것.
TOOL_ALIASES: Dict[str, Dict[str, Any]] = {
    # defaults = 별칭의 기본 인자 중 새 도구 기본값과 다른 것 — deprecated.args 에 실어 그대로 옮기면 같은 결과가 나오게
    "get_profitable_positions": {"use": "get_positions", "args": {"pnl": "profit"}, "defaults": {"limit": 20}},
    "get_losing_positions": {"use": "get_positions", "args": {"pnl": "loss"}, "defaults": {"limit": 20}},
    "get_winning_trades": {"use": "get_trade_history", "args": {"outcome": "win"}, "defaults": {"limit": 10}},
    "get_losing_trades": {"use": "get_trade_history", "args": {"outcome": "loss"}, "defaults": {"limit": 10}},
    "get_latest_decisions": {"use": "get_decisions", "args": {"track": "B"}},
    "get_llm_trading_decisions": {"use": "get_decisions", "args": {"track": "A"}},
    "get_signal_detail": {"use": "explain_decision", "args": {"include": ["history", "feedback"]}},
    "get_role_analysis": {"use": "explain_decision", "args": {"include": ["roles"]}},
    "get_monthly_accuracy_trend": {"use": "get_prediction_accuracy", "args": {"granularity": "monthly"}},
    "get_structure_validation_history": {"use": "get_structure_calibration", "args": {"include_history": True}},
    "get_feature_governance_state": {"use": "get_feature_governance", "args": {"view": "state"}},
    "get_feature_governance_status_tool": {"use": "get_feature_governance", "args": {"view": "status"}},
    "get_sector_correlations_tool": {"use": "get_sector_correlations", "args": {}},
    "get_macro_causality_graph_tool": {"use": "get_macro_causality_graph", "args": {}},
    "get_symbol_peer_links_tool": {"use": "get_symbol_peer_links", "args": {}},
}

# 무료 호출자에게 도구 이름 없이 알리는 pro 추가 제공 범위(system card · 403 본문)
PRO_ADDS: Tuple[str, ...] = (
    "higher call limits (50,000 calls/day, 200/minute)",
    "bulk export of the prediction -> paper trade -> outcome chain",
    "live paper-trading positions and the decision logs behind them",
    "real-time paper trade history (free shows closed trades after a 24-hour delay)",
    # [2026-11-13 카나리 #14] 무료 엔티티 도구(get_symbol/group/market/macro_context)는 그 엔티티에 닿는 링크만 싣는다 —
    #   "Pro 전용" 으로만 읽히면 무료 응답의 lead-lag 링크가 게이트 누수로 보인다(4회째). 경계를 문장에 적는다.
    "full correlation and lead-lag maps (cross-market, sector, macro and symbol peers; free entity-context tools "
    "show only the links that touch the requested entity)",
)
# 응답 _value_signals.what_pro_unlocks 단일 소스 — 종전 "same tools, higher volume" 은 티어 분리 뒤 거짓이 된다
WHAT_PRO_UNLOCKS = "Pro adds: " + "; ".join(PRO_ADDS)
UPGRADE_URL = "https://api.felpra.ai/pricing"
# 무료 체결 이력 지연 공개 — 청산 후 이 시간이 지난 청산 거래만(get_trade_history · 요청서 §3-3)
FREE_TRADE_DELAY_SEC = 24 * 3600
KEY_SIGNUP_URL = "https://api.felpra.ai/keys"


# 통합 도구의 보기 인자 → 응답 모양이 같은 종전 도구 이름(경계 변환 규칙이 이름으로 걸려 있다 — compliance·response_meta 등)
_VIEW_SOURCES: Dict[str, Tuple[str, str, Dict[str, str]]] = {
    "get_decisions": ("track", "B", {"B": "get_latest_decisions", "A": "get_llm_trading_decisions"}),
    "get_prediction_accuracy": ("granularity", "cell", {"monthly": "get_monthly_accuracy_trend"}),
    "get_feature_governance": ("view", "state", {"state": "get_feature_governance_state",
                                                 "status": "get_feature_governance_status_tool"}),
}
_RENAMED_SOURCES: Dict[str, str] = {
    "get_sector_correlations": "get_sector_correlations_tool",
    "get_macro_causality_graph": "get_macro_causality_graph_tool",
    "get_symbol_peer_links": "get_symbol_peer_links_tool",
}


# [2026-11-13 카나리 #15] 추천(_next_actions 등) 계약 — 호출 인자 필수 목록·개명. 실제 inputSchema 와의 일치는
#   tests/validation/test_mcp_canary_1113_static.py 가 create_app() 의 tools/list 로 고정한다(어긋나면 FAIL).
#   필수 인자를 못 채운 추천은 외부 티어에서 뺀다 — 종전엔 symbol 없는 explain_decision 추천이 나가 호출이 거부됐다.
TOOL_REQUIRED_ARGS: Dict[str, Tuple[str, ...]] = {
    "search": ("query",), "fetch": ("id",),
    "get_symbol_context": ("symbol",), "get_group_context": ("group",), "get_market_context": ("market",),
    "get_macro_context": ("macro",), "get_news_context": ("news",),
    "get_signals": ("market_id",), "explain_decision": ("market_id", "symbol"),
    "get_performance_metrics": ("market", "account_type"), "get_trade_history": ("market_id",),
    "get_positions": ("market_id",), "get_position_detail": ("market_id",), "get_strategy_distribution": ("market_id",),
    "analyze_trades": ("market_id",), "get_decisions": ("market_id",),
}
# 추천 인자 개명(새 도구에 없는 종전 인자 이름) — explain_decision 은 additionalProperties=false 라 `coin` 이면 거부된다
TOOL_ARG_RENAMES: Dict[str, Dict[str, str]] = {"explain_decision": {"coin": "symbol"}}

# [2026-11-19 카나리 11-18 D7 · KD13] 추천 인자 **값** 계약 — free·pro tools/list 의 enum 그대로(배열 인자는 원소 enum).
#   종전 수리(#15)는 인자 이름·필수 여부만 봐서 get_prediction_accuracy(target_market="us_market")·
#   get_group_context(market_id="coin") 같은 내부 어휘가 그대로 나갔다(서버는 별칭으로 받지만 스키마를 검증하는 클라이언트는 거부).
#   실제 inputSchema 와의 일치는 tests/validation/test_mcp_canary_1118_static.py 가 create_app() 의 tools/list 로 고정한다.
_MKT3 = ("crypto", "kr_stock", "us_stock")
_BOOK = ("exploit", "explore", "legacy", "all")
TOOL_ARG_ENUMS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "get_daily_brief": {"market": ("all",) + _MKT3},
    "get_symbol_context": {"market_id": _MKT3},
    "get_group_context": {"market_id": _MKT3},
    "get_signals": {"market_id": _MKT3, "interval": ("5m", "15m", "30m", "240m", "1d", "combined"),
                    "action_filter": ("buy", "sell", "hold")},
    "explain_decision": {"market_id": _MKT3, "include": ("history", "feedback", "roles")},
    "get_performance_metrics": {"book": _BOOK},
    "get_prediction_accuracy": {"target_market": _MKT3, "granularity": ("cell", "monthly")},
    "get_active_predictions": {"target_market": _MKT3},
    "get_resolved_predictions": {"target_market": _MKT3},
    "get_structure_calibration": {"market_id": _MKT3},
    "get_strategy_leaderboard": {"market_id": _MKT3, "target_market": _MKT3},
    "get_trade_history": {"market_id": _MKT3, "outcome": ("all", "win", "loss"), "action_filter": ("all", "buy", "sell"),
                          "book": _BOOK},
    "get_positions": {"market_id": _MKT3, "pnl": ("all", "profit", "loss"), "book": _BOOK},
    "get_position_detail": {"market_id": _MKT3},
    "get_strategy_distribution": {"market_id": _MKT3},
    "analyze_trades": {"market_id": _MKT3, "sort_by": ("trades", "sum_of_trade_pct", "mean_trade_pct"), "book": _BOOK},
    "get_decisions": {"market_id": _MKT3, "track": ("B", "A")},
    "get_trade_outcomes_bulk": {"book": _BOOK},
    "get_cross_market_correlation": {"source_market": _MKT3, "target_market": _MKT3},
    "get_sector_correlations": {"market_id": _MKT3},
    "get_symbol_peer_links": {"market_id": _MKT3},
    "get_macro_influence_map": {"market_id": _MKT3},
}


def alias_call(name: str, args: Optional[Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
    """별칭 호출 → (새 도구 이름, 새 호출 인자). 별칭이 아니면 그대로. 응답 _meta.deprecated 에 싣는 값."""
    a = TOOL_ALIASES.get(name)
    if not a:
        return name, dict(args or {})
    new_args = {**(a.get("defaults") or {}), **dict(args or {})}
    if a["use"] == "explain_decision":  # 종전 시그널 도구의 coin·interval 은 새 도구 인자가 아니다
        if "coin" in new_args and "symbol" not in new_args:
            new_args["symbol"] = new_args.pop("coin")
        new_args.pop("coin", None)
        new_args.pop("interval", None)
    new_args.update(a["args"])
    return a["use"], new_args


def compliance_source(name: str, args: Optional[Dict[str, Any]], internal: bool) -> str:
    """경계 변환(compliance)이 쓸 출처 이름 — 응답 모양이 같은 종전 도구 이름으로 맞춘다.

    외부 주체의 별칭 호출 = 새 호출과 같은 응답이므로 새 호출 기준. 내부 주체는 변환이 표식 제거뿐이라 무관.
    """
    if name in TOOL_ALIASES and not internal:
        name, args = alias_call(name, args)
    v = _VIEW_SOURCES.get(name)
    if v:
        key, default, table = v
        return table.get(str((args or {}).get(key, default)), name)
    return _RENAMED_SOURCES.get(name, name)


def resolve_tool(name: str) -> str:
    """별칭이면 새 도구 이름, 아니면 그대로."""
    a = TOOL_ALIASES.get(name)
    return a["use"] if a else name


def is_alias(name: str) -> bool:
    return name in TOOL_ALIASES


def is_classified_tool(name: str) -> bool:
    return name in TOOL_TIERS or name in TOOL_ALIASES


def tier_required_for_tool(name: str) -> str:
    """tool 이름으로 필요한 티어 반환 (별칭은 새 도구의 티어, 등록 안 되면 DEFAULT_TIER)."""
    return TOOL_TIERS.get(resolve_tool(name), DEFAULT_TIER)


def tool_visible(name: str, tier: str) -> bool:
    """목록·추천에 보여도 되는가 — 별칭·미등록은 어느 티어에도 안 보인다(미등록은 internal 에만)."""
    if name in TOOL_ALIASES:
        return False
    if name not in TOOL_TIERS:
        return tier == "internal"
    return tier_satisfies(tier, TOOL_TIERS[name])


def visible_tools(tier: str) -> List[str]:
    """호출자 티어가 볼 수 있는 도구 — 묶음 순서(core → verify → pro → internal)."""
    return [n for names in TOOL_GROUPS.values() for n in names if tier_satisfies(tier, TOOL_TIERS[n])]


def tool_group(name: str) -> Optional[str]:
    return TOOL_GROUP.get(resolve_tool(name))


# ---------------------------------------------------------------------------
# Resource tier map (시장 세그먼트 정규화 + 경로 경계 최장 prefix)
# ---------------------------------------------------------------------------
_MARKET_SEGMENTS = frozenset({"crypto", "coin", "kr_stock", "kr", "us_stock", "us", "{market_id}"})
_URI_RE = re.compile(r"^market://([^/]+)(/.*)?$")

RESOURCE_TIERS: Dict[str, str] = {
    # ---- internal — 운영 계측·검증 미완 ----
    # [2026-11-02 노출 표면 P0] 연결 풀 통계 = 내부 스키마 이름 + 실시간 부하 — 정찰 정보
    "market://meta/pg-pool": "internal",
    "market://{m}/external/causality": "internal",
    "market://derived/event-leading": "internal",

    # ---- pro — 실시간 가상매매 포지션 ({m}/positions 는 positions/snapshot 의 중복 주소 — 목록에서 숨김) ----
    "market://{m}/positions": "pro",

    # ---- free ----
    "market://health": "free",
    "market://info": "free",
    "market://meta/": "free",
    "market://global/": "free",
    "market://all/": "free",
    "market://indicators/": "free",
    "market://structure/": "free",
    "market://unified/": "free",
    "market://derived/": "free",
    # free 응답은 포지션 요약·24시간 거래 블록을 뺀다(_tier_view — mcps/resources/market_status.py)
    "market://{m}/status": "free",
    "market://{m}/signals": "free",
    "market://{m}/derived": "free",
    "market://{m}/external": "free",
    "market://{m}/unified": "free",
    "market://{m}/structure": "free",
}

# prompt 티어 — 본문이 부르는 도구가 모두 그 티어 이상이어야 볼 수 있는 prompt 만 적는다(없으면 free).
PROMPT_TIERS: Dict[str, str] = {
    "portfolio_review": "pro",  # get_positions · analyze_trades — 실시간 가상매매 표면
}


def prompt_visible(name: str, tier: str) -> bool:
    return tier_satisfies(tier, PROMPT_TIERS.get(name, "free"))


# 목록에서 숨기는 resource(정확히 이 주소만 — 하위 경로는 해당 없음). 호출은 티어대로 받는다.
HIDDEN_RESOURCES = frozenset({"market://{m}/positions"})


def normalize_resource_uri(uri: str) -> str:
    """시장 세그먼트를 `{m}` 으로 — concrete URI 와 템플릿 URI 를 같은 키로."""
    m = _URI_RE.match(uri or "")
    if not m:
        return uri or ""
    seg, rest = m.group(1), m.group(2) or ""
    if seg.lower() in _MARKET_SEGMENTS:
        return f"market://{{m}}{rest}"
    return uri


def _prefix_matches(norm: str, prefix: str) -> bool:
    if not norm.startswith(prefix):
        return False
    if prefix.endswith("/") or len(norm) == len(prefix):
        return True
    return norm[len(prefix)] == "/"


def _resource_match(uri: str) -> Optional[Tuple[str, str]]:
    norm = normalize_resource_uri(uri)
    best: Optional[Tuple[str, str]] = None
    for prefix, tier in RESOURCE_TIERS.items():
        if _prefix_matches(norm, prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, tier)
    return best


def is_classified_resource(uri: str) -> bool:
    return _resource_match(uri) is not None


def tier_required_for_resource(uri: str) -> str:
    """resource uri(또는 템플릿)의 최장 prefix match 로 티어 반환 (매칭 없으면 DEFAULT_TIER)."""
    hit = _resource_match(uri)
    return hit[1] if hit else DEFAULT_TIER


def resource_visible(uri: str, tier: str) -> bool:
    if normalize_resource_uri(uri) in HIDDEN_RESOURCES:
        return False
    if not is_classified_resource(uri):
        return tier == "internal"
    return tier_satisfies(tier, tier_required_for_resource(uri))


def check_access(
    req_type: str,
    name: str,
    caller_tier: str,
) -> Tuple[bool, Optional[str]]:
    """
    요청이 허용되는지 판정.

    Returns:
        (allowed, required_tier_or_None)
        allowed=True 면 required_tier=None, False 면 필요한 티어를 반환.
    """
    if req_type == "tool":
        required = tier_required_for_tool(name)
    elif req_type == "resource":
        required = tier_required_for_resource(name)
    else:
        # mcp.method (initialize, tools/list, resources/list 등) 은 항상 통과 — 목록은 tier_middleware 가 거른다.
        return True, None

    if tier_satisfies(caller_tier, required):
        return True, None
    return False, required


def tier_blocked_message(req_type: str, required_tier: str, caller_tier: str,
                         upsell: Optional[bool] = None) -> str:
    """403 본문·FastMCP 오류 공통 문장(종전 형식 유지 + 업그레이드 안내 한 줄).

    upsell=None 이면 현재 요청으로 정한다(`current_caller_no_upsell`). 업셀 금지 호출자에게는 접근 사실만 말하고
    Pro 안내·신청 링크를 뺀다(아래 '업셀 금지 호출자' 절). HTTP 미들웨어처럼 FastMCP 요청 밖에서 부를 때는 명시한다.
    """
    if upsell is None:
        upsell = not current_caller_no_upsell()
    if not upsell:
        tail = " This item is operator-only." if required_tier == "internal" else ""
        return f"This {req_type} requires '{required_tier}' tier. Your tier: '{caller_tier}'.{tail}"
    if required_tier == "internal":
        hint = "This item is operator-only and is not offered on public plans."
    else:
        hint = f"Pro adds {', '.join(PRO_ADDS[:3])} and more — see {UPGRADE_URL}."
    return (f"This {req_type} requires '{required_tier}' tier. Your tier: '{caller_tier}'. "
            f"Request access: https://felpra.ai/mcp/access. {hint}")


def tier_blocked_data(req_type: str, name: str, required_tier: str, caller_tier: str,
                      upsell: Optional[bool] = None) -> Dict[str, Any]:
    if upsell is None:
        upsell = not current_caller_no_upsell()
    d: Dict[str, Any] = {
        "error_code": f"tier_blocked_{required_tier}",
        "required_tier": required_tier,
        "caller_tier": caller_tier,
        "resource": name,
    }
    if not upsell:
        return d
    d["upgrade_url"] = UPGRADE_URL
    d["key_signup_url"] = KEY_SIGNUP_URL
    if required_tier == "pro":
        d["pro_adds"] = list(PRO_ADDS)
    return d


# ---------------------------------------------------------------------------
# 호출자 티어 (요청마다)
# ---------------------------------------------------------------------------
# RateLimitMiddleware 가 request.scope["state"][SCOPE_TIER_KEY] 에 싣는다 — 루프백·신뢰 대역 = internal,
# 외부 = 키·OAuth 플랜으로 정한 티어. FastMCP 쪽은 get_http_request() 로 같은 scope 를 다시 읽는다
# (resource_response 의 mcp_envelope_obs 와 같은 경로 — stateless·stateful 모두 transport 가 요청마다 Request 를 싣는다).
SCOPE_TIER_KEY = "mcp_caller_tier"

# 시험 전용 — HTTP 요청이 없을 때(메모리 클라이언트·stdio)만 읽는다. HTTP 요청이 있으면 무시하므로 운영 경로에 닿지 않는다.
# contextvar 가 아니라 모듈 변수인 이유: 메모리 클라이언트의 서버 측 핸들러는 클라이언트 진입 시점에 복사된 컨텍스트로
# 별도 task 에서 돌아, 진입 뒤에 바꾼 contextvar 를 보지 못한다.
_TEST_TIER_OVERRIDE: Optional[str] = None


def current_caller_tier() -> str:
    """현재 요청의 호출자 티어. HTTP 없음(stdio·메모리) = internal, HTTP 인데 티어 미상 = free."""
    try:
        from fastmcp.server.dependencies import get_http_request
        req = get_http_request()
    except Exception:
        req = None
    if req is None:
        ov = _TEST_TIER_OVERRIDE
        return ov if ov in TIER_RANK else "internal"
    try:
        t = (req.scope.get("state") or {}).get(SCOPE_TIER_KEY)
    except Exception:
        t = None
    return t if t in TIER_RANK else "free"


@contextmanager
def caller_tier_override(tier: str) -> Iterator[None]:
    """시험용 — HTTP 없는 호출의 티어를 잠시 바꾼다(중첩 가능)."""
    global _TEST_TIER_OVERRIDE
    if tier not in TIER_RANK:
        raise ValueError(f"unknown tier {tier!r}")
    prev = _TEST_TIER_OVERRIDE
    _TEST_TIER_OVERRIDE = tier
    try:
        yield
    finally:
        _TEST_TIER_OVERRIDE = prev


# ---------------------------------------------------------------------------
# 업셀 금지 호출자 (요청마다) — [2026-11-10] ChatGPT 플러그인 디렉터리 제출 준비
# ---------------------------------------------------------------------------
# OpenAI 플러그인 디렉터리(ChatGPT · dots 공용) 규정이 "Plugins that sell or upsell digital products, subscriptions,
# or credits, or that initiate checkout or upgrades" 를 금지한다(developers.openai.com/apps-sdk/app-submission-guidelines,
# 11-09 열람). 그 호출자에게는 Pro 안내를 싣지 않는다 — 응답의 `_value_signals`(what_pro_unlocks·pricing_url·
# key_signup_url) · system card 의 plans(`_tier_view`) · 차단 문장의 'Pro adds …'·신청 링크 · market://info 의 pricing.
# 다른 호출자(Claude·Cursor·Grok 등)의 응답은 바이트 그대로다. 실제로 걷어 내는 곳 = mcps/tier_middleware.py
# (shape_for_tier) 와 위 두 차단 함수, 판정을 싣는 곳 = mcps/server.py RateLimitMiddleware.
# 판정 = User-Agent 표지 또는 OAuth 클라이언트(CIMD 문서 URL) 호스트. 실제 ChatGPT 요청의 UA 는 공개 원장에 아직 없다
# (11-10 실측 60일 0건) → 제출 전에 개발자 모드 연결로 원장에서 확인한다
# (ai_brain/main_pc_tasks/handoff_directory_submission_2026_11_09.md §6).
SCOPE_NO_UPSELL_KEY = "mcp_caller_no_upsell"
NO_UPSELL_UA_MARKERS: Tuple[str, ...] = ("openai", "chatgpt")
NO_UPSELL_CLIENT_HOSTS: Tuple[str, ...] = ("chatgpt.com", "openai.com")
# `_tier_view` 덮어쓰기 중 Pro 안내 키(system card) — 업셀 금지 호출자에게는 더하지 않는다
UPSELL_VIEW_KEYS = frozenset({"plans"})
# 부모 키 → 그 dict 안에서 뺄 키(응답 어디에 있든)
UPSELL_STRIP: Dict[str, Tuple[str, ...]] = {
    "_value_signals": ("what_pro_unlocks", "pricing_url", "key_signup_url"),
    "public_endpoints": ("pricing",),
}

# 시험 전용 — HTTP 요청이 없을 때만 읽는다(위 _TEST_TIER_OVERRIDE 와 같은 이유로 모듈 변수).
_TEST_NO_UPSELL_OVERRIDE: bool = False


def no_upsell_for(user_agent: Optional[str], oauth_client_id: Optional[str] = None) -> bool:
    """업셀 금지 호출자인가 — UA 에 표지가 있거나 OAuth 클라이언트(CIMD URL)가 OpenAI 호스트면 True."""
    ua = (user_agent or "").lower()
    if any(m in ua for m in NO_UPSELL_UA_MARKERS):
        return True
    cid = oauth_client_id or ""
    if not cid.startswith("https://"):
        return False
    from urllib.parse import urlsplit
    host = (urlsplit(cid).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in NO_UPSELL_CLIENT_HOSTS)


def current_caller_no_upsell() -> bool:
    """현재 요청이 업셀 금지 호출자인가(RateLimitMiddleware 가 scope state 에 싣는다). HTTP 없음 = 시험 값."""
    try:
        from fastmcp.server.dependencies import get_http_request
        req = get_http_request()
    except Exception:
        req = None
    if req is None:
        return bool(_TEST_NO_UPSELL_OVERRIDE)
    try:
        return bool((req.scope.get("state") or {}).get(SCOPE_NO_UPSELL_KEY))
    except Exception:
        return False


@contextmanager
def caller_no_upsell_override(value: bool = True) -> Iterator[None]:
    """시험용 — HTTP 없는 호출을 업셀 금지 호출자로 잠시 바꾼다(중첩 가능)."""
    global _TEST_NO_UPSELL_OVERRIDE
    prev = _TEST_NO_UPSELL_OVERRIDE
    _TEST_NO_UPSELL_OVERRIDE = bool(value)
    try:
        yield
    finally:
        _TEST_NO_UPSELL_OVERRIDE = prev


# ---------------------------------------------------------------------------
# 자체 점검 (import 시 실행) · 등록 누락 점검 (테스트 강제)
# ---------------------------------------------------------------------------
def _self_check() -> None:
    for t, tier in TOOL_TIERS.items():
        assert tier in TIER_RANK, f"{t}: unknown tier {tier}"
    for p, tier in RESOURCE_TIERS.items():
        assert tier in TIER_RANK, f"{p}: unknown tier {tier}"
    seen: Dict[str, str] = {}
    for g, names in TOOL_GROUPS.items():
        for n in names:
            assert n not in seen, f"{n}: in both {seen[n]} and {g}"
            seen[n] = g
    for old, a in TOOL_ALIASES.items():
        assert old not in TOOL_TIERS, f"{old}: alias and tool at once"
        assert a["use"] in TOOL_TIERS, f"{old}: alias target {a['use']} not classified"
    for h in HIDDEN_RESOURCES:
        assert h in RESOURCE_TIERS, f"{h}: hidden resource not classified"


def missing_from_registry(tool_names: Iterable[str], resource_uris: Iterable[str]) -> Dict[str, List[str]]:
    """실제로 등록된 tool·resource(템플릿 포함) 중 이 표에 없는 것 — 0 이어야 한다(테스트가 강제)."""
    return {
        "tools": sorted(n for n in tool_names if not is_classified_tool(n)),
        "resources": sorted(u for u in resource_uris if not is_classified_resource(u)),
    }


_self_check()
