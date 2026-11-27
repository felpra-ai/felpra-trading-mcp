# -*- coding: utf-8 -*-
"""get_system_card — 첫접촉 Phase 2 Stage 1-b 항목 10 (요청서 6.10, 제안서 §3-5·§3-6, D15).

처음 연결한 에이전트가 **먼저** 부르는 한 장: 정체성·커버리지·데이터 신선도·실측 트랙레코드·약점.

원칙
  - 모든 수치는 DB 실값이다(probe 10 이 같은 원장을 따로 읽어 대조한다). 하드코딩 수치 0.
  - 새 백그라운드 잡 없이 요청 시 계산 + TTL 900s 캐시(제안 §3-5 — 월 호출 수십 건 규모, 이동 부품을 늘리지 않는다).
  - MIN_N(§3-6) — 새 숫자를 만들지 않고 기존 문턱을 재사용한다:
      시그널 24h 판정 셀  = `mcps.skill_cells.MIN_N`(dedup n ≥ 200) · `MIN_DAYS`(서로 다른 날짜 ≥ 15)
      시그널 보정(ECE) 셀 = 같은 n ≥ 200 + 셀 품질 ok(`get_signal_calibration` 의 withheld/degenerate/non_monotone 제외)
      구조 예측 셀       = n ≥ 30 (구조 밴드 블렌딩 상한 — 진단 §12-4)
    미달 셀은 **값만 가린다**(n·days 는 숫자로 남긴다 — 셀이 왜 비었는지 판단할 수 있게).
  - 보정 지표 = ECE(버킷 중앙값 근사, 근사임을 명시). Brier 는 원천이 없어 내지 않는다(D15).
  - weak_spots = MIN_N 을 넘는 **전 셀**을 기준선 대비 우위가 나쁜 순으로 — 상위 k 를 자르지 않는다(cherry-picking 금지).
  - freshness 는 ok/degraded 와 구성요소 상태만. 재시작 횟수·호스트·사이클 세부 타이밍은 내지 않는다(6.10).
  - 손익률(EV·PF)은 넣지 않는다 — 이항 표본 공식이 맞지 않는다(제안 §3-6).
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("MarketMCP")

STRUCTURE_MIN_N = 30          # 구조 밴드 블렌딩 상한 30 (진단 §12-4) — 새 숫자 아님
SYSTEM_CARD_TTL_SEC = 900
_MARKETS = {"crypto": ("coin", "market_coin_struct"), "kr_stock": ("kr", "market_kr_struct"),
            "us_stock": ("us", "market_us_struct")}
# 파이프라인 상태로 보지 않는 탐침 — MCP 사용 원장은 서비스 이용 기록이지 데이터 파이프라인이 아니다
_FRESHNESS_EXCLUDE = frozenset({"mcp_requests"})
_DEGRADED_STATUSES = frozenset({"stale", "unknown", "empty", "late"})
_MACRO_CATEGORIES = ("bonds", "commodities", "forex", "vix", "credit", "liquidity", "inflation", "energy")


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _coverage() -> Dict[str, Any]:
    from felpra_trading_mcp.data_collection.core.intervals import MARKET_INTERVALS
    from felpra_trading_mcp.config import PROJECT_ROOT
    markets: Dict[str, Any] = {}
    for mid, (short, _) in _MARKETS.items():
        entry: Dict[str, Any] = {"intervals": list(MARKET_INTERVALS.get(short) or [])}
        path = os.path.join(str(PROJECT_ROOT), "market", f"{short}_market", "data_storage", "valid_universe.json")
        try:
            with open(path, encoding="utf-8") as fh:
                uni = json.load(fh)
            entry["symbols"] = int(uni.get("count") or len(uni.get("symbols") or []))
            entry["universe_updated_at"] = uni.get("updated_at")
        except (OSError, ValueError, TypeError):
            logger.warning("system_card: %s 유니버스 파일 읽기 실패 — %s", mid, path, exc_info=True)
            entry["symbols"] = None
        markets[mid] = entry
    return {"markets": markets, "macro_categories": list(_MACRO_CATEGORIES),
            "signal_recalculation": "crypto every 15 minutes; Korean and US stocks every 5 minutes while the market "
                                    "is open (no new bars when it is closed)"}


def _freshness() -> Dict[str, Any]:
    from felpra_trading_mcp.discovery_helpers import data_freshness_snapshot
    snap = data_freshness_snapshot()
    comps = {k: v.get("status") for k, v in snap.items() if k not in _FRESHNESS_EXCLUDE}
    degraded = sorted(k for k, s in comps.items() if s in _DEGRADED_STATUSES)
    last_cycle = {m: _iso((snap.get(f"signals_{short}") or {}).get("last_ts"))
                  for m, (short, _) in _MARKETS.items()}
    return {
        "pipeline": "degraded" if degraded else "ok",
        "degraded_components": degraded,
        "components": comps,
        "last_signal_cycle_at": last_cycle,
        "status_vocabulary": "ok / on_time / pending / market_closed = healthy; stale / late / empty / unknown = degraded",
    }


def _signal_cells() -> Dict[str, Any]:
    from felpra_trading_mcp.skill_cells import BASELINE_KIND, MIN_DAYS, MIN_N, SKILL_WINDOW_DAYS
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    conn = open_schema_connection("mcp_analytics", readonly=True)
    try:
        day_row = conn.execute("SELECT MAX(day) AS d FROM signal_skill_cells_daily").fetchone()
        day = (day_row["d"] if isinstance(day_row, dict) else day_row[0]) if day_row else None
        rows = [dict(r) for r in conn.execute(
            "SELECT market_id, \"interval\", n, days, hit_rate, baseline, edge, edge_ci_low, status "
            "FROM signal_skill_cells_daily WHERE day = ? AND regime = '*' ORDER BY market_id, \"interval\"",
            [day]).fetchall()] if day else []
    finally:
        conn.close()
    cells = []
    for r in rows:
        enough = int(r["n"]) >= MIN_N and int(r["days"]) >= MIN_DAYS
        cell = {"market": r["market_id"], "interval": r["interval"], "n": int(r["n"]), "days": int(r["days"]),
                "status": r["status"] if enough else "insufficient_sample",
                "hit_rate": None, "baseline": None, "edge": None, "edge_ci_low": None}
        if enough:
            for k in ("hit_rate", "baseline", "edge", "edge_ci_low"):
                cell[k] = round(float(r[k]), 4) if r[k] is not None else None
        cells.append(cell)
    return {
        "source": "mcp_analytics.signal_skill_cells_daily (daily snapshot of the signal judgment ledger)",
        "snapshot_day": day,
        "window_days": SKILL_WINDOW_DAYS,
        "judgment": "24h: the realized sign 24 hours after an UP/DOWN call (score above +0.1 / below -0.1); one row "
                    "per symbol, interval and 30-minute window",
        "baseline_kind": BASELINE_KIND,
        "min_n": MIN_N,
        "min_days": MIN_DAYS,
        "cells": cells,
    }


def _calibration_cells() -> Dict[str, Any]:
    from felpra_trading_mcp.skill_cells import MIN_N
    from felpra_trading_mcp.tools.signal_calibration import _get_signal_calibration
    data = _get_signal_calibration(variant="v1")
    if data.get("error"):
        return {"status": "unavailable", "reason": data.get("reason") or data.get("error_code")}
    cells = []
    for mid, m in sorted((data.get("markets") or {}).items()):
        for itv, blk in sorted((m.get("intervals") or {}).items()):
            n = int(blk.get("n_total") or 0)
            q = (blk.get("quality") or {}).get("status")
            ok = n >= MIN_N and q == "ok"
            cells.append({"market": mid, "interval": itv, "n": n,
                          "status": "ok" if ok else ("insufficient_sample" if n < MIN_N else q),
                          "ece": blk.get("ece") if ok else None})
    return {
        "source": "mcp_analytics.signal_calibration_daily variant v1 (raw signal confidence)",
        "snapshot_day": data.get("snapshot_day"),
        "metric": "ECE, bucket-midpoint approximation (not exact). Brier score is not computed: there is no source "
                  "for it.",
        "judgment": "30 minutes after the signal for every interval (see get_signal_calibration meta.judgment_horizon)",
        "min_n": MIN_N,
        "cells": cells,
    }


def _structure_cells(window_days: int) -> Dict[str, Any]:
    from felpra_trading_mcp.shared.db.compat import open_schema_connection
    lower = time.time() - window_days * 86400
    cells: List[Dict[str, Any]] = []
    for mid, (_, schema) in _MARKETS.items():
        conn = open_schema_connection(schema, readonly=True)
        try:
            agg = {r["interval"]: dict(r) for r in conn.execute(
                "SELECT \"interval\", COUNT(*) AS n, SUM(is_correct) AS hits, "
                "COUNT(DISTINCT to_char(to_timestamp(validated_at) AT TIME ZONE 'UTC', 'YYYY-MM-DD')) AS days "
                "FROM structure_predictions WHERE validated_at > ? AND is_correct IN (0, 1) GROUP BY 1",
                [lower]).fetchall()}
            dist: Dict[str, Dict[str, int]] = {}
            for r in conn.execute(
                    "SELECT \"interval\", actual_direction, COUNT(*) AS c FROM structure_predictions "
                    "WHERE validated_at > ? AND is_correct IN (0, 1) GROUP BY 1, 2", [lower]).fetchall():
                dist.setdefault(r["interval"], {})[str(r["actual_direction"])] = int(r["c"])
        finally:
            conn.close()
        for itv in sorted(agg):
            n = int(agg[itv]["n"])
            cell = {"market": mid, "interval": itv, "n": n, "days": int(agg[itv]["days"]),
                    "status": "ok" if n >= STRUCTURE_MIN_N else "insufficient_sample",
                    "hit_rate": None, "baseline": None, "edge": None}
            if n >= STRUCTURE_MIN_N:
                hit = int(agg[itv]["hits"] or 0) / n
                base = max((dist.get(itv) or {}).values() or [0]) / n
                cell.update(hit_rate=round(hit, 4), baseline=round(base, 4), edge=round(hit - base, 4))
            cells.append(cell)
    return {
        "source": "market_{m}_struct.structure_predictions (validated group direction calls)",
        "window_days": window_days,
        "baseline_kind": "majority_class_of_realized_direction (3 classes)",
        "min_n": STRUCTURE_MIN_N,
        "significance": "not tested here; see get_structure_calibration",
        "cells": cells,
    }


def _weak_spots(signal: Dict[str, Any], structure: Dict[str, Any]) -> Dict[str, Any]:
    spots = []
    for layer, blk in (("signal_24h", signal), ("structure", structure)):
        for c in blk.get("cells") or []:
            if c.get("edge") is None:
                continue
            spots.append({"layer": layer, "market": c["market"], "interval": c["interval"], "n": c["n"],
                          "hit_rate": c["hit_rate"], "baseline": c["baseline"], "edge": c["edge"]})
    spots.sort(key=lambda s: (s["edge"], s["layer"], s["market"], s["interval"]))
    return {
        "weak_spots": spots,
        "weak_spots_status": "ok" if spots else "insufficient_sample",
        "weak_spots_order": "edge = hit_rate - baseline, ascending (worst first). Every cell that meets its MIN_N "
                            "is listed; none is filtered out.",
        "total": len(spots),
    }


def build_system_card() -> Dict[str, Any]:
    from felpra_trading_mcp.compliance import (
        META_NOTE, PUBLIC_DASHBOARD_URL, SYSTEM_CARD_START_HERE, SYSTEM_IDENTITY, SYSTEM_STATUS,
    )
    out: Dict[str, Any] = {
        "identity": SYSTEM_IDENTITY,
        "status": dict(SYSTEM_STATUS),
        "coverage": _coverage(),
    }
    gaps: List[Dict[str, str]] = []
    try:
        out["freshness"] = _freshness()
    except Exception as exc:
        logger.error("system_card: freshness 실패", exc_info=True)
        out["freshness"] = {"pipeline": "unknown"}
        gaps.append({"section": "freshness", "reason": f"unavailable: {type(exc).__name__}"})
    tr: Dict[str, Any] = {}
    for key, fn in (("signal_24h", _signal_cells), ("signal_calibration_30m", _calibration_cells)):
        try:
            tr[key] = fn()
        except Exception as exc:
            logger.error("system_card: %s 실패", key, exc_info=True)
            tr[key] = {"status": "unavailable", "cells": []}
            gaps.append({"section": f"track_record.{key}", "reason": f"unavailable: {type(exc).__name__}"})
    try:
        tr["structure"] = _structure_cells(int((tr.get("signal_24h") or {}).get("window_days") or 30))
    except Exception as exc:
        logger.error("system_card: structure 실패", exc_info=True)
        tr["structure"] = {"status": "unavailable", "cells": []}
        gaps.append({"section": "track_record.structure", "reason": f"unavailable: {type(exc).__name__}"})
    # [2026-11-04 WO-3] 정렬 판정 셀 — signal_24h 는 모양·경로 그대로 두고 새 블록으로 더한다(01_design D-2).
    #   발효 스위치(mcps/book_param.py MCP_WO3_SPLIT_METRICS)가 꺼져 있으면 블록 자체를 싣지 않는다.
    from felpra_trading_mcp.book_param import split_metrics_enabled
    if split_metrics_enabled():
        try:
            from felpra_trading_mcp.aligned_cells import aligned_block
            tr["signal_aligned"] = aligned_block()
        except Exception as exc:
            logger.error("system_card: signal_aligned 실패", exc_info=True)
            tr["signal_aligned"] = {"status": "unavailable", "cells": []}
            gaps.append({"section": "track_record.signal_aligned", "reason": f"unavailable: {type(exc).__name__}"})
    tr["macro"] = {"see": "get_prediction_accuracy",
                   "reason": "macro calls are gated per (category, market, lag) cell with n_effective there"}
    tr.update(_weak_spots(tr.get("signal_24h") or {}, tr.get("structure") or {}))
    out["track_record"] = tr
    out["start_here"] = list(SYSTEM_CARD_START_HERE)
    out["public_dashboard_url"] = PUBLIC_DASHBOARD_URL
    # [2026-11-02 노출 표면 P1] pro 도구는 무료 목록에 보이지 않는다 — 존재와 범위만 알린다(도구 이름 없이).
    #   에이전트가 운영자(사람)에게 전할 수 있게. pro 이상 호출자는 받지 않는다(_tier_view — mcps/tier_middleware.py).
    from felpra_trading_mcp.tier_registry import KEY_SIGNUP_URL, PRO_ADDS, UPGRADE_URL
    out["_tier_view"] = {"pro": {"plans": {
        "your_plan": "free",
        "free_includes": "the core context tools and every verification tool (prediction ledger, calibration, "
                         "strategy leaderboard, closed paper trades after a 24-hour delay).",
        "pro_adds": list(PRO_ADDS),
        "how_to_get_pro": f"A person who operates this agent can request a key at {KEY_SIGNUP_URL} "
                          f"(plans: {UPGRADE_URL}). Pro tools are not listed on the free plan.",
    }}}
    out["field_definitions"] = {"meta": META_NOTE}
    if "signal_aligned" in tr:
        from felpra_trading_mcp.compliance import SIGNAL_ALIGNED_FIELD_DEFINITIONS
        out["field_definitions"].update(SIGNAL_ALIGNED_FIELD_DEFINITIONS)
    out["computed_at"] = _iso(time.time())
    if gaps:
        out["gaps"] = gaps
    return out


def _ai_summary(d: Dict[str, Any]) -> str:
    tr = d.get("track_record") or {}
    cells = (tr.get("signal_24h") or {}).get("cells") or []
    measured = [c for c in cells if c.get("edge") is not None]
    # [2026-11-13 카나리 #7] 종전 edge > 0 만 셌다 — 신뢰구간이 0 을 걸친 no_skill 셀(us +0.0012, ci_low −0.02)이
    #   "beat their baseline" 으로 세였다(4회째). '기준선보다 낫다' 는 셀 판정이 skill_proven 일 때만 쓴다.
    above = [c for c in measured if c.get("status") == "skill_proven"]
    out = (f"FELPRA system card (public beta, SLA: none). Pipeline {(d.get('freshness') or {}).get('pipeline')}. "
           f"Signal 24h cells meeting MIN_N: {len(measured)} of {len(cells)}, of which {len(above)} are skill_proven "
           f"(beat their baseline beyond the confidence interval). Weak spots listed worst first: {tr.get('total', 0)}.")
    al = tr.get("signal_aligned")
    if isinstance(al, dict) and al.get("cells") is not None and al.get("status") != "unavailable":
        # [WO-3] 정렬 판정 한 줄 — 셀 수는 응답 값에서 센다(하드코딩 0)
        acells = al.get("cells") or []
        proven = [c for c in acells if c.get("status") == "skill_proven"]
        out += (f" Aligned judgment since {al.get('cutover_at')} (+ backfill from {al.get('backfill_from')}): cells "
                f"reaching min_n {al.get('cells_reaching_min_n', 0)} of {len(acells)}, skill_proven on edge_matched "
                f"{len(proven)}.")
        out += _aligned_effect_note(proven)
    return out


def _aligned_effect_note(proven: List[Dict[str, Any]]) -> str:
    """[2026-11-19 WO-3 발효 전 점검] skill_proven 라벨만 인용되지 않도록 효과 크기와 다수 기준선 대비를 같이 적는다.

    11-19 미리보기(스위치 켜면 나갈 값): coin·kr combined 이 skill_proven 인데 edge_matched 는 +0.005·+0.010 이고,
    다수 방향 기준선 대비 edge 는 둘 다 음수였다. 라벨만 보면 '실력 입증' 으로 읽힌다(카나리 #7 과 같은 부류).
    값은 응답 셀에서 센다(하드코딩 0). 판정 규칙(status)은 건드리지 않는다 — 문장만 더한다.
    """
    sized = [c for c in proven if isinstance(c.get("edge_matched"), (int, float))]
    if not sized:
        return ""
    top = max(sized, key=lambda c: c["edge_matched"])
    below_majority = sum(1 for c in sized if isinstance(c.get("edge"), (int, float)) and c["edge"] < 0)
    note = (f" Largest edge_matched among them {top['edge_matched']:+.4f} ({top.get('market')} {top.get('interval')}): "
            f"the hit rate is {abs(top['edge_matched']) * 100:.1f} pp above random calls with the same UP share")
    if below_majority:
        note += (f"; {below_majority} of {len(sized)} are still below the majority-class baseline "
                 f"(always calling the more common direction)")
    return note + ". Quote edge_matched with the label; the 24h cells still gate rankings."


def _user_summary(d: Dict[str, Any]) -> str:
    tr = d.get("track_record") or {}
    cells = (tr.get("signal_24h") or {}).get("cells") or []
    measured = [c for c in cells if c.get("edge") is not None]
    above = [c for c in measured if c.get("status") == "skill_proven"]   # [11-13 카나리 #7] _ai_summary 와 같은 규칙
    return (f"서비스 개요(공개 베타)를 반환했습니다. 파이프라인 {(d.get('freshness') or {}).get('pipeline')}, "
            f"시그널 24시간 판정 셀 {len(cells)}개 중 표본 기준 충족 {len(measured)}개, 그중 신뢰구간 밖에서 기준선보다 "
            f"나은(skill_proven) 셀 {len(above)}개입니다.")


def register_system_card_tools(mcp, cache):
    """get_system_card 등록 (첫접촉 1-b 항목 10)."""
    import asyncio

    from felpra_trading_mcp.resources.resource_response import wrap_tool_response

    @mcp.tool(title="System Card", annotations={"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False,
                                                "idempotentHint": True})
    async def get_system_card() -> Dict[str, Any]:
        """
        Purpose: Start here. One-page card for an agent meeting FELPRA for the first time: what it is (public
            beta, operated by an individual, SLA: none), coverage (markets, bar intervals, universe sizes), data
            freshness (ok / degraded per pipeline component), and the measured track record with weak spots.
        When to call: first, before any other FELPRA tool, or when asked how reliable FELPRA is.
        Next steps: get_daily_brief, get_market_context, get_symbol_context, get_signal_calibration,
            get_prediction_accuracy.
        Caveats: on the free plan the card also lists what the Pro plan adds (no tool names). Every number is read from the judgment ledgers at request time (cached 15 minutes). Cells below
            their minimum sample (track_record.*.min_n) show n and days but no rates. Calibration is ECE with a
            bucket-midpoint approximation; Brier is not computed. Profit metrics are not in this card.
        Output nature: Service status, coverage and past measured hit rates against baselines, judged after the
            fact. Past hit rates do not guarantee future outcomes.
        """
        cached = cache.get("system_card", ttl=SYSTEM_CARD_TTL_SEC)
        if cached is not None:
            return cached

        def _build():
            return wrap_tool_response(build_system_card(), "trust_layer", _ai_summary, _user_summary)

        result = await asyncio.to_thread(_build)
        if isinstance(result, dict) and not result.get("error"):
            cache.set("system_card", result, ttl=SYSTEM_CARD_TTL_SEC)
        return result
