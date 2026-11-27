# -*- coding: utf-8 -*-
"""[2026-10-21 카나리 T-07 · S5] 외부 요약 헤드라인 후보 게이트 — 외부 주체 응답에만 (사용자 승인 10-21, 제외 목록 = 제안서 §2-4 초안).

증상(req T-07): MarketWatch 개인재무 칼럼("My wife says we can't afford to retire…")이 impact=high 로 us_stock
외부 요약 ai_summary 헤드라인에 올랐다. 진단(diag §3-7):
  - 헤드라인 = 템플릿 `_ai_summary_external` — 목록의 **첫 impact_level=high** 기사 제목. 다른 필터 없음.
  - impact_level=high 는 **키워드 규칙**이다(카테고리 rates/geopolitics/bonds — rates 에 "inflation" 한 단어).
  - ai_summary 는 **내부 목록**(교차 배치)으로 계산돼 외부 목록으로 바꾼 뒤에도 다시 계산되지 않았다
    — 10-21 실측: kr·us 외부 요약 헤드라인이 같은 기사였다.

규칙(S5, req T-07): 후보 = 외부 목록 ∩ 제외 패턴 통과 ∩ 중복 제거 ∩ 영향도 산출 방식이 키워드 규칙이 아닌 것.
키워드 규칙만으로 high 인 기사는 단독 헤드라인이 될 수 없다 → 지금은 후보가 없고, 헤드라인은 "확인된 고영향 기사 없음" 이다.
내부 주체(시장·글로벌 에이전트 `_llm_summary`)는 이 모듈을 거치지 않는다.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

_SOURCE_RE = re.compile(r"^market://(crypto|kr_stock|us_stock)/external/summary$")

KEYWORD_RULE_METHOD = (
    "keyword_rule: impact_level=high when the article matches the macro topic keywords for rates, geopolitics or "
    "bonds (news_market_collector._impact_level); medium/low otherwise. A topic match, not a measured market impact."
)

# 제외 패턴(제안서 §2-4 초안, 사용자 승인 10-21) — 개인재무·생활·칼럼·오피니언
_FIRST_PERSON_Q_RE = re.compile(r"(?i)(\b(i|i'm|i've|my|we|we're|our)\b.*\?\s*$|^\s*(should|can|do|does|is|are|how|what|why)\s+i\b)")
_PF_VOCAB_RE = re.compile(
    r"(?i)(\bretire(ment|d|es|ing)?\b|401\(k\)|\bsocial security\b|\bpension\b|\bmortgage\b|\bannuit(y|ies)\b|\bIRA\b"
    r"|personal finance|\bmy (wife|husband|kids|children|parents|daughter|son)\b|\bdo i\b|\bshould i\b"
    r"|은퇴|노후|연금|모기지|주택담보대출|재테크|생활비|가계부)")
_PF_SOURCES = frozenset({"yahoo personal finance", "moneywise", "marketwatch retirement"})


def exclusion_reason(row: Dict[str, Any]) -> Optional[str]:
    title = str(row.get("title") or "")
    if str(row.get("source") or "").strip().lower() in _PF_SOURCES:
        return "personal_finance_source"
    if _PF_VOCAB_RE.search(title):
        return "personal_finance_vocabulary"
    if _FIRST_PERSON_Q_RE.search(title):
        return "first_person_or_advice_question"
    return None


def _norm_title(t: str) -> str:
    return re.sub(r"\W+", "", t.lower())[:60]


def _segment(eligible: Optional[Dict[str, Any]], n_kw_high: int) -> str:
    if eligible is not None:
        return f" 고영향 후보 기사: {str(eligible.get('title') or '')[:40]}."
    return (f" 확인된 고영향 기사 없음 — high 표기 {n_kw_high}건은 키워드 규칙(주제 일치)이며 측정된 시장 영향이 아니다.")


_OLD_SEGMENT_RE = re.compile(r"\s*최신 매크로 주제 뉴스\(키워드 등급, 영향도 아님\):.*$", re.S)


def compute(fd: Dict[str, Any]):
    """(headline_gate 블록, 요약 꼬리 문장) — 순수 함수. [2026-11-19 카나리 11-18 KD20] summary_sync 가 최종 외부 판으로
    요약을 다시 만들 때 같은 꼬리를 다시 붙인다(종전 정규식 재부착은 단계 순서가 바뀌면 깨진다)."""
    rows: List[Any] = fd.get("news_events") if isinstance(fd.get("news_events"), list) else []
    seen = set()
    n_dup = n_excl = n_kw_high = 0
    excl_by: Dict[str, int] = {}
    eligible = None
    for r in rows:
        if not isinstance(r, dict) or r.get("impact_level") != "high":
            continue
        key = _norm_title(str(r.get("title") or ""))
        if key in seen:
            n_dup += 1
            continue
        seen.add(key)
        reason = exclusion_reason(r)
        if reason:
            n_excl += 1
            excl_by[reason] = excl_by.get(reason, 0) + 1
            continue
        method = str(r.get("impact_method") or "keyword_rule")
        if method.startswith("keyword_rule") or "Not a measured market reaction" in method \
                or "not a measured market reaction" in method:
            n_kw_high += 1
            continue
        if eligible is None:
            eligible = r
    gate = {
        "eligible_candidates": 1 if eligible is not None else 0,
        "high_by_rule_only": n_kw_high,
        "excluded_personal_finance_or_opinion": n_excl,
        **({"excluded_by": excl_by} if excl_by else {}),
        "duplicates": n_dup,
        "rule": ("A headline article must not be personal finance, lifestyle, column or opinion, must not be a "
                 "duplicate, and must have an impact rating that is not keyword- or size-rule only. Rows without "
                 "their own impact_method use the response-level impact_method (keyword rule)."),
    }
    return gate, _segment(eligible, n_kw_high)


def apply(out: Dict[str, Any], source: str) -> None:
    if not _SOURCE_RE.match(source or ""):
        return
    fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
    gate, seg = compute(fd)
    fd["impact_method"] = KEYWORD_RULE_METHOD
    fd["headline_gate"] = gate
    for k in ("ai_summary", "summary_for_user"):
        v = out.get(k)
        if isinstance(v, str) and v:
            out[k] = _OLD_SEGMENT_RE.sub("", v).rstrip() + seg
