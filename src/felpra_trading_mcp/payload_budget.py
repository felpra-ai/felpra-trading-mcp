# -*- coding: utf-8 -*-
"""[2026-10-28] payload 예산 — 첫접촉 Phase 2 Stage 1-b 항목 9 (제안서 §3-4, 요청서 6.9).

외부 주체 응답이 `compliance.PAYLOAD_BUDGET_BYTES`(32KB, structuredContent 기준 — spec_mcp_payload_contract §7 바이트 메모)를
넘으면 **큰 배열부터 앞쪽 행만 남기고** 줄인다(순서 유지 — 각 tool 의 정렬 기준이 그대로 '상위 N건' 이 된다).
일반 채팅 클라이언트는 큰 응답을 파일로 받아 파싱할 수 없다는 전제(6.9)라, 예산 안에서 잘림을 정직하게 표기한다.

줄이는 순서(한 배열에 손실이 몰리지 않게, 의미 필드보다 이름표 먼저):
  1) 배열마다 원래 길이의 25%(최소 1행)까지만 — 가장 큰 배열부터 돌아가며. 원래 3행 이하인 짧은 배열은 건드리지 않는다
     (10-28 라이브: us structure 가 그룹별 market_effect 2→1 로 깎였다 — 이름표보다 먼저 의미 필드가 잘린 결함)
  2) 스칼라 값만 담은 큰 이름표 dict(키 ≥ 10개 — 예: 그룹별 symbol_names_ko)를 25% 하한까지
  3) 그래도 넘으면 하한 해제(배열·이름표 모두 1개까지, 짧은 배열 포함)
- 줄인 것마다 기존 잘림 필드 이름을 재사용한다(새 이름 금지 — 제안 §3-4): 응답 최상위 `payload_budget` 에
  `{truncated, over_budget, limit_bytes, bytes_before, bytes_after, trimmed[{path, returned, total_available}],
  truncated_note}`. 배열의 부모 dict 가 그 배열 길이를 `returned` 로 이미 싣고 있었다면 `returned`·`truncated` 도
  함께 고친다(get_signals 류 — 안 고치면 '50건 반환' 이 거짓이 된다).
- 커서형 bulk(`compliance.PAYLOAD_BUDGET_EXEMPT`)는 건드리지 않는다 — cursor·has_more·truncated 가 계약이다.
- 다 줄여도 넘으면 `over_budget: true` 로 남긴다(probe 14 가 '예산 초과인데 표기 없음' 을 잡는다).
- 내부 주체 응답은 이 모듈을 거치지 않는다(10-20 판정 동결 — 내부 입력 불변).
"""
from __future__ import annotations

import json
import logging
import math
import re as _re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("MarketMCP")

# 줄이지 않는 키 — 컴플라이언스 꼬리·meta·고지·내비게이션은 응답 의미의 일부다.
_SKIP_KEYS = frozenset({"meta", "disclaimer", "gaps", "notices", "corrections", "payload_budget", "_value_signals",
                        "_next_actions", "_followup_questions_for_user", "score_interpretation", "markets"})
_MAX_DEPTH = 5
_MAX_ROUNDS = 80
_MIN_MAP_KEYS = 10
_BLOCK_RESERVE = 1024
# (하한 비율, 이름표 dict 포함)
_PASSES = ((0.25, False), (0.25, True), (0.0, True))
_SHORT_LIST = 3        # 하한 비율이 있는 단계에서는 원래 길이가 이 이하인 항목을 줄이지 않는다


def size_of(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"))


def _is_scalar_map(v: Any) -> bool:
    return (isinstance(v, dict) and len(v) >= _MIN_MAP_KEYS
            and all(not isinstance(x, (dict, list)) for x in v.values()))


def _candidates(obj: Any, path: str, depth: int, maps: bool,
                out: List[Tuple[str, Dict[str, Any], str, Any]]) -> None:
    if depth > _MAX_DEPTH or not isinstance(obj, dict):
        return
    for k, v in obj.items():
        if k in _SKIP_KEYS:
            continue
        p = f"{path}.{k}" if path else str(k)
        if isinstance(v, list):
            if len(v) >= 2:                        # 행 안의 배열은 보지 않는다(행마다 다르게 자르지 않는다)
                out.append((p, obj, k, v))
        elif maps and _is_scalar_map(v):
            out.append((p, obj, k, v))
        elif isinstance(v, dict):
            _candidates(v, p, depth + 1, maps, out)


def _cut(v: Any, keep: int) -> Any:
    return v[:keep] if isinstance(v, list) else dict(list(v.items())[:keep])


def _trim(out: Dict[str, Any], target: int, orig_len: Dict[str, int],
          holders: Dict[str, Tuple[Dict[str, Any], str]]) -> None:
    size = size_of(out)
    for frac, maps in _PASSES:
        for _ in range(_MAX_ROUNDS):
            if size <= target:
                return
            cands: List[Tuple[str, Dict[str, Any], str, Any]] = []
            _candidates(out, "", 0, maps, cands)
            sized = []
            for p, parent, k, v in cands:
                n0 = orig_len.get(p, len(v))
                if frac > 0 and n0 <= _SHORT_LIST:
                    continue
                floor = max(1, math.ceil(frac * n0))
                if len(v) > floor:
                    sized.append((size_of(v), p, parent, k, v, floor))
            if not sized:
                break
            sized.sort(key=lambda t: -t[0])
            vb, p, parent, k, v, floor = sized[0]
            orig_len.setdefault(p, len(v))
            holders[p] = (parent, k)
            # 넘친 바이트를 항목 평균 크기로 나눈 만큼(+1) 뒤에서 뺀다 — 크기가 고르지 않으면 다음 라운드가 마저 줄인다
            drop = int((size - target) / (vb / len(v))) + 1
            parent[k] = _cut(v, max(floor, len(v) - drop))
            size = size_of(out)


def _block(before: int, orig_len: Dict[str, int], holders: Dict[str, Tuple[Dict[str, Any], str]],
           limit: int, note: str) -> Dict[str, Any]:
    trimmed = []
    for p, n0 in orig_len.items():
        parent, k = holders[p]
        n1 = len(parent.get(k) or [])
        if n1 < n0:
            trimmed.append({"path": p, "returned": n1, "total_available": n0})
    block: Dict[str, Any] = {"truncated": bool(trimmed), "over_budget": None, "limit_bytes": limit,
                             "bytes_before": before, "bytes_after": None, "trimmed": trimmed}
    if trimmed:
        block["truncated_note"] = note.format(limit_bytes=limit)
    return block


def apply(out: Any, source: str) -> Optional[Dict[str, Any]]:
    from felpra_trading_mcp.compliance import PAYLOAD_BUDGET_BYTES, PAYLOAD_BUDGET_EXEMPT, PAYLOAD_BUDGET_NOTE
    if not isinstance(out, dict) or out.get("error") is True or source in PAYLOAD_BUDGET_EXEMPT:
        return None
    before = size_of(out)
    if before <= PAYLOAD_BUDGET_BYTES:
        return None
    target = PAYLOAD_BUDGET_BYTES - _BLOCK_RESERVE      # payload_budget 블록 자체가 들어갈 자리
    orig_len: Dict[str, int] = {}
    holders: Dict[str, Tuple[Dict[str, Any], str]] = {}
    block: Dict[str, Any] = {}
    for _ in range(4):
        out.pop("payload_budget", None)
        _trim(out, target, orig_len, holders)
        block = _block(before, orig_len, holders, PAYLOAD_BUDGET_BYTES, PAYLOAD_BUDGET_NOTE)
        out["payload_budget"] = block
        after = size_of(out)                        # 블록을 넣은 뒤의 실제 크기 — 블록(잘린 경로 목록)도 예산에 든다
        if after <= PAYLOAD_BUDGET_BYTES:
            break
        target -= (after - PAYLOAD_BUDGET_BYTES) + 256
    # 부모가 그 배열 길이를 returned 로 싣고 있었다면 함께 고친다(거짓 '반환 건수' 방지) — 마지막에 한 번
    for t in block.get("trimmed") or []:
        parent, _k = holders[t["path"]]
        if parent.get("returned") == t["total_available"]:
            parent["returned"] = t["returned"]
            parent["truncated"] = True
            # [2026-11-13 카나리 #24] 같은 부모의 문장도 함께 — 종전엔 returned 만 51 로 고치고 truncated_note
            #   "상위 200건만 반환"·stats_scope "first 200" 이 남아 반환 건수를 거짓으로 말했다.
            if isinstance(parent.get("truncated_note"), str):
                parent["truncated_note"] = (f"응답 크기 예산({PAYLOAD_BUDGET_BYTES // 1024}KB)으로 {t['total_available']}건 중 "
                                            f"앞 {t['returned']}건만 실었습니다(payload_budget.trimmed 참조).")
            if isinstance(parent.get("stats_scope"), str):
                parent["stats_scope"] = _re.sub(r"first \d+ of them", f"first {t['returned']} of them",
                                                parent["stats_scope"])
    # [2026-11-19 카나리 11-18 C · KD20] 요약은 절단 전 결과를 말한다(PAYLOAD_BUDGET_NOTE 계약) — 그 사실을 요약 끝에도
    if block.get("trimmed"):
        tail = " (응답 크기 예산으로 일부 목록은 앞쪽만 실음 — payload_budget 참조)"
        fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else None
        for h, k in ((out, "ai_summary"), (out, "summary_for_user"), (out, "_llm_summary"), (fd, "_llm_summary")):
            v = h.get(k) if isinstance(h, dict) else None
            if isinstance(v, str) and v and not v.endswith(tail):
                h[k] = v + tail
    after = size_of(out)
    block["bytes_after"] = after
    block["over_budget"] = after > PAYLOAD_BUDGET_BYTES
    if block["over_budget"]:
        logger.warning("[payload_budget] %s 예산 초과 유지 %dB → %dB (줄일 항목 소진)", source, before, after)
    return block
