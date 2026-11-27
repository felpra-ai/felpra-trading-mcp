# -*- coding: utf-8 -*-
"""[2026-10-19 카나리 후속 M-01] 자산 유형 — MCP 순위·목록 노출 전용.

목록 = `mcps/asset_classes.json`(명시 목록, 변동성 추정 금지). 엔진·매매 경로는 이 모듈을 쓰지 않는다.

- 순위에서 빼는 유형 = `ranking_excluded_classes`(현재 stablecoin_fiat — 가격이 설계상 고정이라
  방향 점수가 의미가 제한적이다. 2026-10-19 daily_brief 에서 USDT·USD1 이 |점수| 상위로 노출됐다).
- 금 담보(commodity_backed)는 금 가격을 따르므로 순위에 남기고 유형 표기만 한다.

파일이 없거나 깨지면 **조용히 빈 목록으로 가지 않는다** — 에러 로그 후 빈 목록(순위는 종전과 같다).
"""
from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from typing import Any, Dict, FrozenSet, Iterable, List, Optional

logger = logging.getLogger("MarketMCP")

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "asset_classes.json")

INTERPRETATION = {
    "stablecoin_fiat": (
        "Stablecoin pegged 1:1 to a fiat currency by design — its direction score carries little meaning, "
        "so it is excluded from score rankings."
    ),
    "commodity_backed": "Token backed by a physical commodity (gold); its price follows that commodity.",
}


@lru_cache(maxsize=1)
def _load() -> Dict[str, Any]:
    try:
        with open(_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        logger.error("asset_class: %s 읽기 실패 — 자산 유형 목록 없이 동작(스테이블코인이 순위에 남는다)",
                     _PATH, exc_info=True)
        return {}


@lru_cache(maxsize=8)
def _class_map(market: str) -> Dict[str, str]:
    m = "crypto" if market in ("crypto", "coin") else market
    out: Dict[str, str] = {}
    for cls, syms in ((_load().get(m) or {}).items()):
        for s in syms or ():
            out[str(s).upper()] = cls
    return out


def asset_class(market: str, symbol: Any) -> Optional[str]:
    if not symbol:
        return None
    return _class_map(market).get(str(symbol).upper())


def ranking_excluded_classes() -> FrozenSet[str]:
    return frozenset(_load().get("ranking_excluded_classes") or ())


def is_ranking_excluded(market: str, symbol: Any) -> bool:
    return asset_class(market, symbol) in ranking_excluded_classes()


def excluded_symbols(market: str) -> FrozenSet[str]:
    ex = ranking_excluded_classes()
    return frozenset(s for s, c in _class_map(market).items() if c in ex)


def filter_ranked(market: str, rows: Iterable[Dict[str, Any]], key: str = "symbol") -> List[Dict[str, Any]]:
    """순위 목록에서 제외 유형 심볼을 뺀다(행 순서 유지)."""
    return [r for r in rows if not (isinstance(r, dict) and is_ranking_excluded(market, r.get(key)))]
