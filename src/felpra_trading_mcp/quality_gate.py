# -*- coding: utf-8 -*-
"""[2026-10-19 카나리 후속 M-15] 정보량 게이트 — 외부 주체 응답에만 적용 (사용자 승인 Q6).

"NaN 노출" 은 10-18 에 막혔다. 남은 문제는 **정보가 없는 값을 정상인 것처럼 내보내는 것**이다:
포화(전 행 1.0)·구조적 0·전 행 동일값·화석 행. 이 모듈은 그런 필드를 null 로 바꾸고 `gaps` 에
`reason:"data_quality"` 를 남긴다. 값을 지어내지 않고, 원천(엔진·writer)은 건드리지 않는다.

적용 위치 = `mcps.compliance.convert_for_caller`(외부 주체만). 이 레이어들 다수(cross-decoupling·
cross-market·macro_events·external/summary)는 llm_factory 가 읽는 내부 입력이라 10-20 판정 동결 동안
내부 응답을 바꾸지 않는다(MCP_INTERNAL_INPUT_FREEZE 와 같은 원칙).

레이어는 **행 모양**으로 알아본다(경로·URI 하드코딩 없이 — 같은 블록이 여러 resource 에 실린다):
  decoupling      : 행에 correlation_breakdown·timing_lag_divergence
  cross_market    : 행에 correlation_score·source_regime_change·count
  macro_events    : 행에 current_sensitivity·lifecycle_state
  news_reaction   : 키 news_reaction_history 의 행(reaction_score·confidence)
  sector_clusters : 키 clusters 의 행(intra_corr)
  accuracy_cell   : dict 에 accuracy_ema_recent·samples
  macro_graph     : dict 에 nan_edges_excluded·total_edges
  sector_graph    : dict 에 excluded.nan_correlation·total_pairs
"""
from __future__ import annotations

import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Dict, List, Optional

logger = logging.getLogger("MarketMCP")

_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "quality_gate.json")
_DEFAULTS = {
    "nan_ratio_max": 0.20, "saturation_ratio_max": 0.50, "same_value_min_rows": 3, "stale_days": 30,
    "macro_sensitivity_saturated_at": 0.99, "accuracy_near_zero": 0.05, "accuracy_near_zero_min_samples": 30,
}


@lru_cache(maxsize=1)
def thresholds() -> Dict[str, float]:
    try:
        with open(_PATH, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except (OSError, ValueError):
        logger.error("quality_gate: %s 읽기 실패 — 코드 기본값으로 동작", _PATH, exc_info=True)
        cfg = {}
    return {k: float(cfg.get(k, v)) for k, v in _DEFAULTS.items()}


def _num(v: Any) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) else x


def _ts(v: Any) -> Optional[datetime]:
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _field_failure(rows: List[Dict[str, Any]], field: str, saturated: List[float]) -> Optional[str]:
    """필드가 정보를 담지 못하면 사유 문자열, 아니면 None."""
    t = thresholds()
    vals = [r.get(field) for r in rows if field in r]
    if not vals:
        return None
    nums = [_num(v) for v in vals]
    n_nan = sum(1 for x in nums if x is None)
    if n_nan / len(vals) > t["nan_ratio_max"]:
        return f"{field}: {n_nan}/{len(vals)} NaN or missing"
    ok = [x for x in nums if x is not None]
    if ok and saturated:
        n_sat = sum(1 for x in ok if any(abs(x - s) < 1e-9 for s in saturated))
        if n_sat / len(ok) > t["saturation_ratio_max"]:
            return f"{field}: {n_sat}/{len(ok)} rows at the bound {saturated}"
    if len(ok) >= t["same_value_min_rows"] and len({round(x, 9) for x in ok}) == 1:
        return f"{field}: all {len(ok)} rows equal {ok[0]}"
    return None


class _Gate:
    def __init__(self, include_withheld_rows: bool = False) -> None:
        self.gaps: List[Dict[str, Any]] = []
        self.include_withheld_rows = include_withheld_rows

    def gap(self, section: str, detail: str) -> None:
        g = {"section": section, "reason": "data_quality", "detail": detail}
        if g not in self.gaps:
            self.gaps.append(g)

    # ── 행 목록 레이어 ──
    def decoupling(self, rows: List[Dict[str, Any]], parent: Dict[str, Any]) -> None:
        fails = [f for f in (_field_failure(rows, "correlation_breakdown", [0.0, 1.0]),
                             _field_failure(rows, "timing_lag_divergence", [1.0])) if f]
        if not fails:
            return
        for r in rows:
            for k in ("correlation_breakdown", "timing_lag_divergence", "decoupling_index"):
                if k in r:
                    r[k] = None
            r["quality_flags"] = ["inputs_saturated"]
        if "overall_decoupling" in parent:
            parent["overall_decoupling"] = None
        self.gap("decoupling", "; ".join(fails) + " — the composite decoupling_index is withheld. Its inputs are "
                 "the saturated cross-market correlation_score and a lag history that still includes rows from "
                 "before the 2026-09-22 lag fix. regime_divergence is kept.")

    def cross_market(self, rows: List[Dict[str, Any]], key: str, parent: Dict[str, Any]) -> List[Dict[str, Any]]:
        t = thresholds()
        cutoff = datetime.now(timezone.utc) - timedelta(days=t["stale_days"])
        seen = set()
        kept: List[Dict[str, Any]] = []
        n_dup = n_stale = 0
        for r in rows:
            k = tuple(sorted([(str(r.get("source_market")), str(r.get("source_regime_change"))),
                              (str(r.get("target_market")), str(r.get("target_regime_change")))]))
            if k in seen:
                n_dup += 1
                continue
            seen.add(k)
            ls = _ts(r.get("last_seen_at"))
            if ls is not None and ls < cutoff:
                n_stale += 1
                continue
            kept.append(r)
        fail = _field_failure(rows, "correlation_score", [1.0])
        if fail:
            for r in kept:
                r["correlation_score"] = None
            self.gap("cross_market_correlation", fail + " — correlation_score is withheld (it saturates once a "
                     "sequence repeats 13 times, and repeats are re-counted every cycle). count is an inflated "
                     "co-occurrence tally, not an independent sample size.")
            # [2026-10-21 카나리 T-03 · S8] 핵심 값이 보류된 레이어는 행 목록 대신 보류 요약만(정보 없는 행이 컨텍스트를 차지하고,
            #   남은 count·lag 를 근거로 오용될 수 있다). 진단용 행은 include_withheld_rows=true.
            parent[f"{key}_withheld"] = {
                "withheld": True,
                "reason": fail,
                "rows_withheld": len(kept),
                "quality": {"correlation_score": "saturated at 1.0", "count": "inflated co-occurrence tally"},
                "include_withheld_rows": "pass include_withheld_rows=true to list the rows (values stay null)",
            }
            if not self.include_withheld_rows:
                from felpra_trading_mcp.list_filters import add as _add_filter
                _add_filter(parent, key, "quality_gate_withheld", len(kept))
                kept = []
        if (n_dup or n_stale) and "excluded" not in parent:
            parent["excluded"] = {}
        if (n_dup or n_stale) and isinstance(parent.get("excluded"), dict):
            parent["excluded"].update({"reverse_direction_duplicates": n_dup,
                                       f"last_seen_over_{int(t['stale_days'])}d": n_stale})
        if n_dup or n_stale:  # [2026-10-21 S4] 목록 옆 사유 단일 모양
            from felpra_trading_mcp.list_filters import add as _add_filter
            _add_filter(parent, key, "dedup_and_staleness", n_dup + n_stale,
                        detail={"reverse_direction_duplicates": n_dup,
                                f"last_seen_over_{int(t['stale_days'])}d": n_stale})
        return kept

    def macro_events(self, rows: List[Dict[str, Any]]) -> None:
        """[2026-11-19 카나리 11-18 D13 · KD19] 외부엔 **늘** 보류 — 종전엔 응답에 실린 행의 ≥0.99 비율이 0.50 을 넘을 때만
        20건 전부를 비워서, 목록이 '최근 전개 순' 이라 응답마다 숨김·노출이 갈렸다(22:46Z 15/20 숨김 → 01:22Z 9/20 노출).
        10-19 의도 = 이 층 민감도·상태는 내보내지 않는다(감지 때 1.0 근처 상수 · 상태는 감지 몇 분 안에 오른다).
        같은 사유로 전이 상태값(from_state·to_state — compact 의 latest_transition · recent_developments)도 비운다:
        lifecycle_state 를 비워도 to_state 가 같은 값을 냈다(10-20 K9 의 전이 유지 결정을 이 결정이 대체한다).
        `saturation_ratio_max` 는 다른 레이어(decoupling·cross_market)가 함께 쓰므로 그대로 둔다."""
        t = thresholds()
        vals = [_num(r.get("current_sensitivity")) for r in rows]
        vals = [v for v in vals if v is not None]
        n_sat = sum(1 for v in vals if v >= t["macro_sensitivity_saturated_at"])
        for r in rows:
            for k in ("current_sensitivity", "peak_sensitivity", "lifecycle_state", "market_sensitivities"):
                if k in r:
                    r[k] = None
            for d in r.get("recent_developments") or []:
                if isinstance(d, dict):
                    for k in ("sensitivity_before", "sensitivity_after", "from_state", "to_state"):
                        if k in d:
                            d[k] = None
            lt = r.get("latest_transition")
            if isinstance(lt, dict):
                for k in ("from_state", "to_state"):
                    if k in lt:
                        lt[k] = None
        seen = (f" In this response {n_sat}/{len(vals)} events were at >= {t['macro_sensitivity_saturated_at']}."
                if vals else "")
        self.gap("macro_events", f"sensitivity and lifecycle state are withheld for all {len(rows)} events (policy: "
                 "the sensitivity starts near 1.0 at detection and decays by a half-life model weight, and states "
                 f"escalate within minutes of detection, so neither is a measured market reaction).{seen} Event "
                 "titles, categories, dates, trigger types and transition counts are kept.")

    def news_reaction(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        groups: Dict[tuple, Dict[str, Any]] = {}
        for r in rows:
            k = (r.get("market_id"), r.get("window_minutes"), r.get("reaction_score"), r.get("sample_size"),
                 r.get("lag_minutes"))
            g = groups.get(k)
            if g is None:
                groups[k] = g = {
                    "market_id": r.get("market_id"), "window_minutes": r.get("window_minutes"),
                    "lag_minutes": r.get("lag_minutes"),
                    "market_window_move": r.get("reaction_score"), "symbols_in_window": r.get("sample_size"),
                    "n_articles": 0, "news_ids": [], "first_published_at": r.get("news_published_at"),
                    "reaction_basis": "market_window",
                }
            g["n_articles"] += 1
            if len(g["news_ids"]) < 5:
                g["news_ids"].append(r.get("news_id"))
            p = r.get("news_published_at")
            if isinstance(p, str) and (g["first_published_at"] is None or p < g["first_published_at"]):
                g["first_published_at"] = p
        if rows and len(groups) < len(rows):
            self.gap("news_reaction_history", f"{len(rows)} article rows shared {len(groups)} market-window values "
                     "(confidence was a constant 1.0) — served once per window as market_window_move; it is the "
                     "average signal change of the whole market in that window, not the reaction to one article.")
        return list(groups.values())

    def sector_clusters(self, rows: List[Dict[str, Any]], parent: Dict[str, Any]) -> List[Dict[str, Any]]:
        kept = [r for r in rows if _num(r.get("intra_corr")) is not None]
        n = len(rows) - len(kept)
        if n:
            if isinstance(parent.get("excluded"), dict):
                parent["excluded"]["clusters_without_intra_corr"] = n
            self.gap("clusters", f"{n} cluster(s) without a numeric intra_corr withheld (NaN correlations merge "
                     "every group into one cluster).")
        return kept

    # ── dict 레이어 ──
    def accuracy_cell(self, d: Dict[str, Any]) -> None:
        t = thresholds()
        ema = _num(d.get("accuracy_ema_recent"))
        n = _num(d.get("samples_cumulative", d.get("samples")))
        if ema is None or n is None or ema >= t["accuracy_near_zero"] or n < t["accuracy_near_zero_min_samples"]:
            return
        flags = d.setdefault("quality_flags", [])
        if "near_zero_recent_accuracy" not in flags:
            flags.append("near_zero_recent_accuracy")
        d["quality_note"] = ("Recent accuracy near 0 is mostly a judging artifact: under the current judging rule "
                             "a 'neutral' forecast can never be scored a hit (fix implemented, not yet live). "
                             "The value is shown, not hidden.")
        self.gap("prediction_accuracy", "cells with recent accuracy < "
                 f"{t['accuracy_near_zero']} carry quality_flags=near_zero_recent_accuracy (judging artifact)")

    def macro_graph(self, d: Dict[str, Any]) -> None:
        nan = _num(d.get("nan_edges_excluded")) or 0
        tot = (_num(d.get("total_edges")) or 0) + nan
        if tot and nan / tot > thresholds()["nan_ratio_max"]:
            self.gap("macro_graph", f"{int(nan)}/{int(tot)} macro pairs are NaN in the stored graph (NaN closing "
                     "prices in the writer's 365-day input) — the served edges cover only the remaining pairs.")

    def sector_graph(self, d: Dict[str, Any]) -> None:
        ex = d.get("excluded") or {}
        nan = _num(ex.get("nan_correlation")) or 0
        tot = (_num(d.get("total_pairs")) or 0) + nan
        if tot and nan / tot > thresholds()["nan_ratio_max"]:
            self.gap("sector_graph", f"{int(nan)}/{int(tot)} pairs in the latest snapshot are NaN (NaN closing "
                     "prices in the writer's input) — not a lack of correlation.")


def _walk(obj: Any, gate: _Gate, depth: int = 0) -> None:
    if depth > 30:
        return
    if isinstance(obj, list):
        for x in obj:
            _walk(x, gate, depth + 1)
        return
    if not isinstance(obj, dict):
        return
    if "accuracy_ema_recent" in obj and ("samples" in obj or "samples_cumulative" in obj):
        gate.accuracy_cell(obj)
    if "nan_edges_excluded" in obj and "total_edges" in obj:
        gate.macro_graph(obj)
    if isinstance(obj.get("excluded"), dict) and "nan_correlation" in obj["excluded"] and "total_pairs" in obj:
        gate.sector_graph(obj)
    for k, v in list(obj.items()):
        if isinstance(v, list) and v and all(isinstance(r, dict) for r in v):
            r0 = v[0]
            if "correlation_breakdown" in r0 and "timing_lag_divergence" in r0:
                gate.decoupling(v, obj)
            elif "correlation_score" in r0 and "source_regime_change" in r0:
                obj[k] = v = gate.cross_market(v, k, obj)
            elif "current_sensitivity" in r0 and "lifecycle_state" in r0:
                gate.macro_events(v)
            elif k == "news_reaction_history" and "reaction_score" in r0:
                obj[k] = v = gate.news_reaction(v)
            elif k == "clusters" and "intra_corr" in r0:
                obj[k] = v = gate.sector_clusters(v, obj)
        _walk(v, gate, depth + 1)


def _sync_counts(payload: Dict[str, Any]) -> None:
    """[2026-10-21 S8] meta.correlation_count 는 게이트 전 값(100)이었다 — 실제로 나가는 행 수로 맞추고 원값은 _source 로."""
    fd = payload.get("full_data") if isinstance(payload.get("full_data"), dict) else payload
    meta = fd.get("meta")
    if isinstance(meta, dict) and isinstance(fd.get("correlations"), list) and "correlation_count" in meta:
        if meta["correlation_count"] != len(fd["correlations"]):
            meta["correlation_count_source"] = meta["correlation_count"]
            meta["correlation_count"] = len(fd["correlations"])

def apply(payload: Any, source: str = "", view: Optional[Dict[str, Any]] = None) -> Any:
    """외부 응답에 게이트를 적용하고 gaps 를 최상위에 붙인다(제자리 수정)."""
    if not isinstance(payload, dict):
        return payload
    gate = _Gate(include_withheld_rows=bool((view or {}).get("include_withheld_rows")))
    _walk(payload, gate)
    _sync_counts(payload)
    if gate.gaps:
        cur = payload.get("gaps")
        if isinstance(cur, list):
            for g in gate.gaps:
                if g not in cur:
                    cur.append(g)
        else:
            payload["quality_gaps" if cur is not None else "gaps"] = gate.gaps
        if "decoupling" in {g["section"] for g in gate.gaps} and "cross-decoupling" in (source or ""):
            # I-07 — 종전 요약 "디커플링 3쌍" 은 본문(평균 0.24, 내부 등급 '낮음')과 어긋났다. 산출 불가로 결정론 서술.
            msg = ("Cross-market decoupling: composite index withheld — inputs saturated (see gaps); "
                   "regime_divergence per pair is shown.")
            for k in ("ai_summary", "summary_for_user", "_llm_summary"):
                if isinstance(payload.get(k), str):
                    payload[k] = msg
            fd = payload.get("full_data")
            if isinstance(fd, dict) and isinstance(fd.get("_llm_summary"), str):
                fd["_llm_summary"] = msg
            # [2026-11-13 카나리 #22, 5회째] 설명 계약 bullet 의 "평균 디커플링=0.23" 은 보류한 지수의 평균이다 —
            #   요약 3종만 바꾸고 이 줄을 남겨 같은 응답의 regime_divergence 평균(0.13)과 어긋났다.
            _withhold_decoupling_bullets(payload)
    return payload


_DECOUPLING_BULLET_PREFIX = "평균 디커플링="


def _withhold_decoupling_bullets(obj: Any, depth: int = 0) -> None:
    if depth > 20:
        return
    if isinstance(obj, dict):
        for v in obj.values():
            _withhold_decoupling_bullets(v, depth + 1)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, str) and v.startswith(_DECOUPLING_BULLET_PREFIX):
                obj[i] = _DECOUPLING_BULLET_PREFIX + "보류(입력 포화 — gaps 참조)"
            else:
                _withhold_decoupling_bullets(v, depth + 1)
