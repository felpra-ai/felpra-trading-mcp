# -*- coding: utf-8 -*-
"""[2026-10-20 카나리 K7 · N-08] 점수 노출 정책 B(강등 노출) — 외부 주체 응답에만 (사용자 결정 10-20).

배경: 실력 셀(mcps/skill_cells.py)에서 3시장 모두 skill_proven 0 — 점수로 24h 방향을 맞히는 실력이 입증되지 않았다.
정책 B:
  - 시그널 점수 필드는 행 안 `detail` 로 옮긴다(숨기지 않는다). 그 행의 skill_status 가 `skill_proven` 이면 그대로 둔다
    (실력 셀이 생기면 그 셀만 점수가 앞으로 나온다).
  - 요약·헤드라인·서술 문장에서 점수 숫자를 지운다. 순위 목록은 이미 skill_proven 만(M-14).
  - "|점수| 1위 예시" 류 안내(_next_actions)·질문(_followup_questions_for_user)은 뺀다.
  - get_signals 의 같은 시각 안 점수순 정렬을 종목명 순으로.
레짐·구조 점수(1~7 단계)·학습 품질 점수(hierarchy levels)·뉴스 감성 점수는 시그널 점수가 아니라 대상이 아니다.
내부 주체(대시보드·Track A·REST·맥미니)는 이 모듈을 거치지 않는다.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

POLICY_NOTE = (
    "Score exposure policy B: signal scores are shown only inside `detail` (kept at the top level only for "
    "skill_proven cells — currently none); summaries, headlines, rankings and suggested next steps do not use "
    "them. Use bias, regime and structure fields for context; scores have no proven hit-rate edge yet (see skill)."
)

# 행에서 detail 로 옮기는 키
SCORE_FIELD_KEYS = ("signal_score", "avg_signal_score", "avg_score", "final_score", "score_trace")
_RANK_INTENTS = frozenset({"deep_dive_top_ranked", "explain_top_ranked"})
TEXT_KEYS = frozenset({
    "ai_summary", "summary_for_user", "_llm_summary", "why_text", "claim", "signal_narrative", "text",
    "rationale", "reason", "action_reason_detail", "narrative",
})

_TEXT_RULES = (
    # "점수 1위: Q(1d, +0.64)" · "|점수| 1위 예시 …" — 순위 문장은 통째로
    (re.compile(r"\s*점수\s*1위\s*:\s*[^()\n]*\([^)]*\)\.?"), ""),
    (re.compile(r"\|점수\|\s*1위[^.。\n]*[.。]?"), ""),
    # 영어: score=-0.23 · Signal score -0.227 · signal_score -0.227 · avg score 0.61 · final score +0.2
    (re.compile(r"(?i)\b((?:combined\s+)?signal[ _]score|final[ _]score|avg\.?\s*score|score)\s*[=:]\s*[+\-−]?\d+(?:\.\d+)?"),
     r"\1 (in detail)"),
    (re.compile(r"(?i)\b((?:combined\s+)?signal[ _]score|final[ _]score|avg\.?\s*score)\s+[+\-−]?\d+(?:\.\d+)?"),
     r"\1 (in detail)"),
    # 한국어: 최종점수:+0.204 · 점수: 0.696 · avg점수=+0.08 · 평균 점수 0.4 · 점수는 -0.23
    (re.compile(r"(최종점수|avg점수|평균\s*점수|점수)\s*[:=]\s*[+\-−]?\d+(?:\.\d+)?"), r"\1(detail)"),
    (re.compile(r"(점수는)\s*[+\-−]?\d+(?:\.\d+)?"), r"\1 detail 참조"),
    # 부호 있는 수 + bias 라벨: "+0.10 positive" · "+0.10 양(+)" · "positive(+0.28)" · "양(+)(+0.28)"
    (re.compile(r"[+\-−]\d+\.\d+\s+(positive|negative|neutral)\b"), r"\1"),
    (re.compile(r"[+\-−]\d+\.\d+\s+(양\(\+\)|음\(−\)|중립)"), r"\1"),
    (re.compile(r"\(\s*[+\-−]\d+\.\d+\s*\)"), ""),
)


def scrub_text(s: str) -> str:
    out = s
    for rx, rep in _TEXT_RULES:
        out = rx.sub(rep, out)
    return re.sub(r"\s{2,}", " ", out).strip()


def _move_to_detail(d: Dict[str, Any]) -> None:
    if d.get("skill_status") == "skill_proven":
        return
    moved = {k: d.pop(k) for k in SCORE_FIELD_KEYS if k in d}
    # 이력 행·종합 판정의 `score` (signal_detail history {score,timestamp} · explain overall_assessment {bias,score,text})
    if "score" in d and isinstance(d.get("score"), (int, float)) and (
            "bias" in d or ("timestamp" in d and len(d) <= 4)):
        moved["score"] = d.pop("score")
    if moved:
        det = d.get("detail") if isinstance(d.get("detail"), dict) else {}
        det.update(moved)
        d["detail"] = det


def _walk(o: Any, depth: int = 0) -> None:
    if depth > 40:
        return
    if isinstance(o, dict):
        for k, v in list(o.items()):
            if isinstance(v, str) and k in TEXT_KEYS:
                o[k] = scrub_text(v)
            elif isinstance(v, (dict, list)):
                _walk(v, depth + 1)
        _move_to_detail(o)
    elif isinstance(o, list):
        for i, x in enumerate(o):
            if isinstance(x, (dict, list)):
                _walk(x, depth + 1)


def apply(out: Dict[str, Any], source: str) -> None:
    """외부 응답 제자리 변환. 점수가 하나라도 있던 응답에만 정책 문구를 붙인다."""
    had = _has_score(out)
    na = out.get("_next_actions")
    if isinstance(na, list):
        out["_next_actions"] = [a for a in na if not (isinstance(a, dict) and a.get("intent") in _RANK_INTENTS)]
    fq = out.get("_followup_questions_for_user")
    if isinstance(fq, list):
        out["_followup_questions_for_user"] = [
            q for q in fq if not (isinstance(q, str) and re.search(r"\|점수\||1위 예시|top-ranked", q))]
    if source == "get_signals":
        fd = out.get("full_data") if isinstance(out.get("full_data"), dict) else out
        rows: List[Any] = fd.get("signals") if isinstance(fd.get("signals"), list) else []
        if rows:
            common_ts = (fd.get("common") or {}).get("timestamp")
            fd["signals"] = sorted(rows, key=lambda r: (-(float(r.get("timestamp") or common_ts or 0)),
                                                        str(r.get("symbol") or "")))
            fd["signals_order"] = "newest first, then symbol (not by score)"
    _walk(out)
    if had:
        out["score_exposure_policy"] = POLICY_NOTE


def _has_score(o: Any, depth: int = 0) -> bool:
    if depth > 40:
        return False
    if isinstance(o, dict):
        return any(k in o for k in ("signal_score", "avg_signal_score")) or any(
            _has_score(v, depth + 1) for v in o.values() if isinstance(v, (dict, list)))
    if isinstance(o, list):
        return any(_has_score(x, depth + 1) for x in o[:300] if isinstance(x, (dict, list)))
    return False
