# -*- coding: utf-8 -*-
"""[2026-10-28 카나리 J-01 · KD1-m] 정확도 문맥 숫자 대조 — 외부 입구 회귀 방지 완화 (사용자 승인 10-28).

증상(J-01): `get_prediction_accuracy` 안내 문구가 같은 응답 셀과 다른 정의의 숫자를 말했다("accuracy=0.23" vs 셀 0.037).
근본 수정은 생성기(`accuracy_metric.pick_phrase_cells`·`cell_phrase`)다. 이 모듈은 **다시 생겨도 밖으로 나가지 않게** 막는다.

규칙
- 대상 = 에이전트 안내 문구: `_followup_questions_for_user[*]`(11-13 키 정정 — 구 `_followup_questions` 도) · `_next_actions[*].rationale`(불일치 문장 제거). J-01 이 난 곳이다.
  요약(`ai_summary` 등)은 대상이 아니다 — 셀 평균·비율(782/1544) 같은 **파생 집계**를 정상으로 쓰므로 leaf 대조가 거짓 양성만 낸다
  (10-28 98응답 실측: 요약 검출 10건 전부 거짓 양성).
- 문장 단위로, **정확도·적중·승률 문맥**(아래 키워드)이 있는 문장의 숫자만 본다. 진단 §1-2 의 거짓 양성(인터벌·창·정의 상수·목록 길이)을 피하려고
  범위를 좁혔다.
- 숫자 x 가 같은 응답의 어떤 수치 leaf v 와도 맞지 않으면(표시 자릿수 허용오차, x = v · v×100) 불일치.
- 숫자 = 퍼센트(…%) 또는 소수(0.23)만 — 정수(셀 수·24h·표본 수)는 정확도 값이 아니다. 천 단위 구분(9,565,484)은 한 토큰.
- 불일치 문장은 제거하고 건수를 `mitigation_log.note("RC2", "text_number_mismatch_removed", n)` 로 남긴다.
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Tuple

ACC_CONTEXT = re.compile(r"(?i)accuracy|hit[ _]rate|win[ _]rate|적중|정확도|승률")
_NUM = re.compile(r"(?<![\w.,])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(\s?%)?")
_SENT = re.compile(r"(?<=[.!?。])\s+")


def _leaves(o: Any, out: List[float]) -> None:
    if isinstance(o, bool):
        return
    if isinstance(o, (int, float)):
        if not (isinstance(o, float) and (math.isnan(o) or math.isinf(o))):
            out.append(float(o))
    elif isinstance(o, dict):
        for v in o.values():
            _leaves(v, out)
    elif isinstance(o, list):
        for v in o:
            _leaves(v, out)


def _ok(tok: str, pct: bool, pool: List[float]) -> bool:
    x = float(tok.replace(",", ""))
    dec = len(tok.split(".")[1]) if "." in tok else 0
    tol = 0.5 * 10 ** (-dec) + 1e-9
    for v in pool:
        if abs(abs(v) - x) <= tol or abs(abs(v) * 100 - x) <= tol:
            return True
        if pct and abs(v - x / 100) <= tol / 100:
            return True
    return False


def sentence_mismatches(sentence: str, pool: List[float]) -> List[str]:
    if not ACC_CONTEXT.search(sentence):
        return []
    bad = []
    for m in _NUM.finditer(sentence):
        tok, pct = m.group(1), bool(m.group(2))
        if not pct and "." not in tok:      # 정수(개수·창·연도) — 정확도 값이 아니다
            continue
        if not _ok(tok, pct, pool):
            bad.append(tok + ("%" if pct else ""))
    return bad


def _clean_text(text: str, pool: List[float]) -> Tuple[str, int]:
    parts = _SENT.split(text)
    kept = [p for p in parts if not sentence_mismatches(p, pool)]
    return " ".join(kept), len(parts) - len(kept)


def apply(out: Dict[str, Any], source: str) -> int:
    """안내 문구의 불일치 문장 제거. 처리 건수를 RC2 로 기록하고 반환한다."""
    pool: List[float] = []
    _leaves(out, pool)
    removed = 0
    # [2026-11-13 카나리 진단] 실제 응답 키는 `_followup_questions_for_user`(resource_response) — 종전엔
    #   `_followup_questions` 만 봐서 후속 질문 검사 분기가 한 번도 돌지 않았다. 두 키 모두 본다(구 키는 시험·하위호환).
    for _fq_key in ("_followup_questions_for_user", "_followup_questions"):
        fq = out.get(_fq_key)
        if isinstance(fq, list):
            keep = []
            for q in fq:
                if isinstance(q, str) and sentence_mismatches(q, pool):
                    removed += 1
                    continue
                keep.append(q)
            out[_fq_key] = keep
    na = out.get("_next_actions")
    if isinstance(na, list):
        keep_a = []
        for a in na:
            r = a.get("rationale") if isinstance(a, dict) else None
            if isinstance(r, str):
                cleaned, n = _clean_text(r, pool)
                if n:
                    removed += n
                    if not cleaned.strip():
                        continue          # 근거 문장이 전부 틀렸으면 그 안내 자체를 뺀다
                    a["rationale"] = cleaned
            keep_a.append(a)
        out["_next_actions"] = keep_a
    if removed:
        from felpra_trading_mcp.mitigation_log import note
        note("RC2", "text_number_mismatch_removed", removed)
    return removed
