# -*- coding: utf-8 -*-
"""[2026-10-23 카나리 Z-08 · ZD9] 시장 뉴스 피드에서 매크로 뉴스 분리 (외부 입구 전용, 사용자 승인 10-23).

증상(req Z-08): 매크로 뉴스(id `{category}:{symbol}:{sha1}` — `external_context/core/macro_news.py`)는
`news_scope` 가 매크로 접두사면 3시장 전부에 배정한다(정의상 공용). CL=F yfinance 뉴스에 원유와 무관한
기사(성장주 목록 등)가 섞여 시장 피드의 '최근 뉴스' 로 실렸다.

규칙(제안서 §2-3): 시장 피드(external/summary `news_events`·`news_reaction_history`, unified `recent_news`)에서
id 가 매크로 접두사인 행을 빼고 그 dict 에 `macro_news_excluded{count, see}` 를 싣는다. 매크로 뉴스는
get_macro_context · get_news_context 가 서빙한다. 내부 주체(대시보드·LLM 오케스트레이터)는 원 응답 그대로.
근본(뉴스 태깅·시장 배정 정의)은 [NEWS] S4·S5.
"""
from __future__ import annotations

from typing import Any, Dict, List

from felpra_trading_mcp.external_context.core.news_scope import _MACRO_ID_PREFIX   # 생산자와 같은 판별식(단일 출처)

FEED_KEYS = ("news_events", "recent_news", "news_reaction_history")
SEE = "get_macro_context / get_news_context"
NOTE = ("Macro-category news (ids '{category}:{symbol}:…' from the macro symbol feeds) is shared by all markets "
        "and is not market news; it is served by the macro and news tools instead.")


def is_macro_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_MACRO_ID_PREFIX.match(value))


def _row_is_macro(row: Any) -> bool:
    return isinstance(row, dict) and (is_macro_id(row.get("id")) or is_macro_id(row.get("news_id")))


def _filter(container: Dict[str, Any], depth: int = 0) -> None:
    if depth > 12:
        return
    removed = 0
    for k in FEED_KEYS:
        rows = container.get(k)
        if isinstance(rows, list):
            kept: List[Any] = [r for r in rows if not _row_is_macro(r)]
            removed += len(rows) - len(kept)
            for r in kept:   # 집계 행의 id 목록(news_ids)도 같은 규칙
                ids = r.get("news_ids") if isinstance(r, dict) else None
                if isinstance(ids, list):
                    keep_ids = [x for x in ids if not is_macro_id(x)]
                    removed += len(ids) - len(keep_ids)
                    r["news_ids"] = keep_ids
            container[k] = kept
    if removed:
        prev = container.get("macro_news_excluded") or {}
        container["macro_news_excluded"] = {"count": int(prev.get("count") or 0) + removed, "see": SEE, "note": NOTE}
    for v in container.values():
        if isinstance(v, dict):
            _filter(v, depth + 1)
        elif isinstance(v, list):
            for x in v:
                if isinstance(x, dict):
                    _filter(x, depth + 1)


def applies(source: str) -> bool:
    """시장 피드 resource 만 — 거시·뉴스 tool 과 global resource 는 매크로 뉴스가 본래 내용이다."""
    s = source or ""
    return s.startswith("market://") and not s.startswith("market://global")


def apply(out: Dict[str, Any], source: str) -> None:
    if applies(source):
        _filter(out)
