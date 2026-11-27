# -*- coding: utf-8 -*-
"""
엔티티 타입별 조립 — symbol · group · market (Stage A 1차 묶음, 제안서 ED3) · macro · news (2차 묶음, 2026-10-18)
===========================================================================
섹션의 뜻 (req 6.2):
  upstream   — 이 엔티티를 움직이는 것 (소속 그룹·상위계층 lead·앞서는 종목 / 그룹이면 소속 시장 / 시장이면 거시 가설)
  peers      — 같은 층위 (종목: 이 종목을 뒤따르는 종목 · 그룹: 함께 움직이는 그룹)
  downstream — 이 엔티티가 움직이는 것 (그룹: 멤버·바스켓이 앞서는 종목 · 시장: 그룹)
  news       — 연결된 뉴스

섹션 하나의 원천이 실패해도 응답 전체를 깨지 않는다 — error 로그(스택 포함) + 그 섹션 gap 으로 정직하게 표기.
원천·필터 근거 = diag_mcp_entity_context_phase0_2026_10_15.md, 설계 = proposal_mcp_entity_context_phase1 §2.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from felpra_trading_mcp.compliance import INTERPRETATION, to_bias
from felpra_trading_mcp.entity import lead_observation as LO
from felpra_trading_mcp.entity import links as L
from felpra_trading_mcp.entity import sources as S
from felpra_trading_mcp.entity.assembler import SECTIONS, assemble, gap, headline_item, unresolved
from felpra_trading_mcp.entity.resolver import resolve_group, resolve_macro, resolve_market, resolve_news, resolve_symbol
from felpra_trading_mcp.entity.session import (
    data_basis, epoch_from_any, iso_from_any, iso_utc, kst_label, session_state, structure_as_of, structure_basis,
)

logger = logging.getLogger("MarketMCP")

LIMIT_DEFAULT = 8
LIMIT_MAX = 50
MEMBERS_DEFAULT = 10
MEMBERS_MAX = 100
NEWS_DEFAULT = 5
NEWS_DAYS = 7
MARKET_NEWS_HOURS = 24
MARKET_WIDE_FALLBACK = 3   # 직접 연결 0 일 때만 붙이는 시장 뉴스 수 (req 6.4)
STRUCTURE_MIN_N = 30       # 첫접촉 제안 §3-6 구조 예측 MIN_N

SIGNAL_HORIZON = "signal judged at 30m and 24h"


def _limits(limit: Any) -> Tuple[int, int, int]:
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = LIMIT_DEFAULT
    lim = max(1, min(lim, LIMIT_MAX))
    members = max(MEMBERS_DEFAULT, min(lim, MEMBERS_MAX)) if lim > LIMIT_DEFAULT else MEMBERS_DEFAULT
    news = NEWS_DEFAULT if lim == LIMIT_DEFAULT else max(1, min(lim, 30))
    return lim, members, news


_MISSING_MODULE_WARNED: set = set()


def _safe(section: str, gaps: List[Dict[str, str]], what: str, fn: Callable[[], Any], default: Any) -> Any:
    """원천 1개 호출 — 실패는 error 로그 + gap(data_unavailable, 원인 명시). 조용히 0 으로 만들지 않는다.

    ImportError 는 일시 장애가 아니다 — 그 원천의 모듈이 이 배포에 없다(공개 패키지는 모노레포 전용 모듈을
    싣지 않는다). '잠시 뒤 재시도' 로 읽히지 않게 문구를 가르고, 매 호출 트레이스백 대신 원천별 1회 경고한다.
    """
    try:
        return fn()
    except ImportError as e:
        if what not in _MISSING_MODULE_WARNED:
            _MISSING_MODULE_WARNED.add(what)
            logger.warning("entity_context: %s unavailable in this deployment (module missing): %s", what, e)
        gaps.append(gap(section, "data_unavailable",
                        f"{what} is not available in this deployment (a required module is not installed), "
                        "so this part cannot be filled here; it is not a temporary failure."))
        return default
    except Exception as e:
        logger.error("entity_context: %s source failed for section %s: %s", what, section, e, exc_info=True)
        gaps.append(gap(section, "data_unavailable",
                        f"{what} could not be read right now ({type(e).__name__}); this is a temporary "
                        "source failure, not an absence of links."))
        return default


def _structure_calibration_text(market: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    try:
        sk = S.structure_skill(market, "1d", 30)
    except Exception as e:
        logger.error("entity_context: structure skill failed (%s): %s", market, e, exc_info=True)
        return "unavailable", None
    if not sk or (sk.get("n") or 0) < STRUCTURE_MIN_N:
        return "insufficient_sample", sk
    return (f"structure 1d calls, last 30d: hit {sk['hit_rate']:.0%} vs majority baseline "
            f"{sk['baseline']:.0%} (skill {sk['skill']:+.0%}, n={sk['n']})"), sk


def _signal_calibration_text(market: str, interval: str) -> str:
    try:
        c = S.signal_calibration_cell(market, interval)
    except Exception as e:
        logger.error("entity_context: signal calibration failed (%s/%s): %s", market, interval, e, exc_info=True)
        return "unavailable"
    if not c or c.get("ece") is None:
        if c and c.get("status") == "withheld":
            return "rank-only score; confidence calibration withheld for this cell (artifact)"
        return "rank-only score; confidence calibration insufficient_sample"
    return f"rank-only score; confidence ECE {c['ece']:.2f} (n={int(c.get('n') or 0):,}, {c.get('snapshot_day')})"


def _attach_names(market: str, links: List[Dict[str, Any]]) -> None:
    """symbol 표적에 이름을 붙인다(한 번의 배치 조회)."""
    syms = [lk["target"]["id"] for lk in links if lk["target"].get("type") == "symbol"
            and lk["target"].get("market") == market and not lk["target"].get("name")]
    if not syms:
        return
    names = S.names_for([S.MASTER_SIGNAL[market]], syms)
    for lk in links:
        t = lk["target"]
        if t.get("type") == "symbol" and not t.get("name"):
            nm = L._pick_name(market, names.get((S.MASTER_SIGNAL[market], str(t["id"]).upper())))
            if nm:
                t["name"] = nm


def _attach_symbol_observations(market: str, links: List[Dict[str, Any]]) -> None:
    syms = [lk["target"]["id"] for lk in links if lk["target"].get("type") == "symbol"
            and "target_observation" not in lk]
    if not syms:
        return
    obs = S.latest_combined_many(market, syms)
    for lk in links:
        t = lk["target"]
        if t.get("type") == "symbol" and "target_observation" not in lk:
            o = L.signal_observation(obs.get(t["id"]))
            if o:
                lk["target_observation"] = o


def _nav(intent: str, tool: str, args: Dict[str, Any], rationale: str) -> Dict[str, Any]:
    return {"intent": intent, "tool": tool, "args": args, "rationale": rationale}


# [2026-11-19 카나리 11-18 KD4] 종목 뉴스의 엔티티 연결(us 시가총액 상위 N) — 원천·판·범위는 sources.symbol_news 주석
ENTITY_LINK_METRIC = "news_entity_link"
ENTITY_LINK_INTERPRETATION = (
    "news_entity_link items are matched to the symbol by a rule-based entity linker (company name, alias or ticker in "
    "context, found in the title or summary; evidence.link_basis gives the rule and method version), not by the "
    "collection pipeline's symbol tag and not by reading the article. A match means the item names the company; it "
    "does not say the item is about the company's price. Mentions of the company only as the research source of an "
    "item are excluded."
)


def _entity_link_news_links(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """엔티티 연결 행 → news 연결. 연결 근거(link_basis)는 evidence 에 싣는다(target 은 레거시 행과 같은 모양)."""
    links = L.news_links(rows, metric=ENTITY_LINK_METRIC, scope="direct")
    for lk, r in zip(links, rows):
        basis = {k: v for k, v in (r.get("link_basis") or {}).items() if v is not None}
        if basis:
            lk["evidence"]["link_basis"] = basis
    return links


def _untagged_market_text(market: str, sym: str, el: Dict[str, Any]) -> str:
    """종목 태그가 0 인 시장의 gap 문장. entity_link 상태(us)면 연결 범위·사유를 덧붙인다(kr·crypto = 종전 문장 그대로)."""
    base = f"The news pipeline does not tag {market} symbols individually (0 tagged symbols in the last 30 days)"
    n = el.get("top_n")
    status = el.get("status")
    if status == "outside_scope":
        base += (f"; article-to-symbol entity links are served only for the top {n} {market} symbols by market cap, "
                 f"and {sym} is not one of them")
    elif status == "ranking_unavailable":
        base += (f"; article-to-symbol entity links are served for the top {n} {market} symbols by market cap, but "
                 "that ranking is unavailable right now")
    elif status == "permission_denied":
        base += f"; article-to-symbol entity links for {sym} are temporarily unavailable on this server"
    return base + "; market-wide items are included with scope=market_wide."


# ─── symbol ─────────────────────────────────────────────────────────────

def symbol_context(symbol: Any, market_id: Optional[str] = None, limit: Any = LIMIT_DEFAULT) -> Tuple[Dict, List]:
    """(payload, next_actions)."""
    tool = "get_symbol_context"
    res = resolve_symbol(symbol, market_id)
    if res["status"] != "resolved":
        return unresolved(tool, res, "symbol"), []
    ent = dict(res["entity"])
    m, sym = ent["market"], ent["id"]
    lim, _members_lim, news_lim = _limits(limit)
    gaps: List[Dict[str, str]] = []
    sections: Dict[str, List[Dict[str, Any]]] = {s: [] for s in SECTIONS}
    session = session_state(m)
    basket_only = res.get("coverage") == "basket_only"

    structure = _safe("upstream", gaps, "FELPRA structure groups", lambda: S.structure_index(m), None)
    gids = sorted(set(((structure or {}).get("member_groups") or {}).get(sym, [])))

    # 이름
    if not ent.get("name"):
        try:
            nm = L._pick_name(m, S.names_for([S.MASTER_SIGNAL[m], S.MASTER_STRUCT[m]], [sym]).get(
                (S.MASTER_SIGNAL[m], sym.upper())))
            if nm:
                ent["name"] = nm
        except Exception as e:
            logger.warning("entity_context: name lookup failed (%s/%s): %s", m, sym, e)

    # self
    self_block: Dict[str, Any]
    data_ts: Optional[float] = None
    if basket_only:
        self_block = {
            "coverage": "basket_only", "signal": None,
            "note": (f"{sym} has no per-symbol signal in FELPRA; it is tracked only as a member of "
                     f"structure group(s) {', '.join(gids) or '(none)'} in {m}. The group state is in upstream."),
        }
        gaps.append(gap("self", "data_unavailable", f"{sym} is outside the per-symbol signal universe of {m}."))
        data_ts = (structure or {}).get("updated_ts")
    else:
        timing = S.timing_interval(m)
        rows = {}
        for iv in ("combined", timing):
            r = _safe("self", gaps, f"latest {iv} signal", lambda iv=iv: S.latest_signal(m, sym, iv), None)
            if r:
                rows[iv] = r
        sig: Dict[str, Any] = {}
        for iv, r in rows.items():
            score = S.num(r.get("signal_score"))
            try:
                from felpra_trading_mcp.confidence_calibration import calibrated_confidence
                cal = calibrated_confidence(m, iv, r.get("confidence"))
            except Exception as e:
                logger.warning("entity_context: calibrated_confidence failed (%s/%s): %s", m, iv, e)
                cal = None
            sig[iv] = {
                "signal_score": round(score, 3) if score is not None else None,
                "bias": to_bias(score),
                "confidence_calibrated": cal,
                "regime_label": r.get("regime_label"),
                "as_of": iso_from_any(r.get("timestamp")),
                "role": "combined" if iv == "combined" else "timing",
                # [2026-11-19 카나리 11-18 D5 · KD10] 형성 중 봉의 끝 라벨이면 봉 끝까지 다시 계산될 수 있다 — 같은 라벨의
                #   점수가 응답마다 다를 수 있다는 표지 + 이 값을 읽은 시각(엔티티 캐시 60초)
                "bar_state": ("forming" if (S.num(r.get("timestamp")) or 0) > datetime.now(timezone.utc).timestamp() else "closed"),
                "read_at": iso_utc(r.get("_read_at")),
            }
        comb = rows.get("combined")
        data_ts = S.num(comb.get("timestamp")) if comb else None
        self_block = {"coverage": "signal", "signal": sig or None}
        if not sig:
            gaps.append(gap("self", "data_unavailable", f"No signal row found for {sym} in {m}."))

    basis = structure_basis(m, data_ts, session) if basket_only else data_basis(m, data_ts, session)

    # [2026-11-19 카나리 11-18 D11 · KD17] 종목 가격 — 신호·레짐 라벨 옆의 실제 가격(현재 · 전일 종가 · 변화율 · 종가 기준)
    if not basket_only:
        _px = _safe("self", gaps, "price", lambda: S.price_block(m, sym), None)
        if _px:
            self_block["price"] = _px
            self_block["price_basis_note"] = S.CLOSE_BASIS_NOTE
    # [2026-11-19 카나리 11-18 D1 · KD1] 실적·배당락 근접 — 창 안 일정이 있을 때만(실적 전에 계산된 시그널인지 함께)
    from felpra_trading_mcp import event_proximity as EP
    _ep = _safe("self", gaps, "event proximity",
                lambda: EP.for_symbol(m, sym, None if basket_only else data_ts), None)
    if _ep:
        self_block["event_proximity"] = _ep
        self_block["event_proximity_note"] = EP.NOTE

    # [2026-11-13 카나리 #9] 시장·거시 레짐 — 종전엔 get_market_context 를 한 번 더 불러야 보였다(8회째).
    #   market_context self 와 같은 원천·같은 모양(구조 overall · 글로벌 레짐 요약 json)을 그대로 싣는다 — 새 숫자 0.
    if structure is not None:
        _ov = structure.get("overall") or {}
        _sb0 = structure_basis(m, structure.get("updated_ts"), session)
        self_block["market_regime"] = {
            "regime": _ov.get("regime"), "score": S.num(_ov.get("score")),
            "as_of": structure_as_of(m, structure.get("updated_ts"), _sb0)[0],
            "computed_at": iso_from_any(structure.get("updated_at")),
            "same_as": "get_market_context self.structure_regime",
        }
    _glob = _safe("self", gaps, "global regime summary", S.global_regime_overall, None)
    if _glob:
        _go = _glob.get("overall") or {}
        self_block["global_macro_regime"] = {
            "regime": _go.get("regime"), "score": S.num(_go.get("score")),
            "as_of": iso_from_any(_glob.get("updated_at")),
            "same_as": "get_market_context self.global_macro_regime",
        }

    # upstream ① 소속 그룹 (definitional)
    for gid in gids:
        g = structure["groups"].get(gid) or {}
        raw_id = next((raw for raw, key, _ in structure["members"].get(gid, []) if key == sym), sym)
        sections["upstream"].append(L.membership_link(m, gid, g, structure.get("updated_at"), raw_id))
    if structure is not None and not gids:
        gaps.append(gap("upstream", "not_linked", f"{sym} is not a member of any FELPRA structure group in {m}."))

    # upstream ② 상위계층(거시·ETF·바스켓) lead-lag
    n_lead_obs = 0
    cl_rows = _safe("upstream", gaps, "cross-layer lead-lag links", lambda: S.cross_layer_for_follow(m, sym), None)
    if cl_rows is not None:
        skill = _safe("upstream", gaps, "cross-layer forward test", lambda: S.cross_layer_skill(m), None)
        mm = _safe("upstream", gaps, "macro category members", S.macro_category_members, {}) or {}
        cl_links, cl_excl = L.cross_layer_links(m, cl_rows, L.cross_layer_validation(m, skill),
                                                direction="follow", macro_members=mm, structure=structure)
        # [2026-10-18 카나리 후속 CF9] 선행 대상(거시·ETF·바스켓)의 직전 확정 세션 실현값 — 없으면 null + gap
        n_lead_obs = _safe("upstream", gaps, "lead target observations",
                           lambda: LO.attach_lead_observations(m, cl_links, gaps, "upstream", structure), 0) or 0
        sections["upstream"] += cl_links
        if not cl_links:
            cov = _safe("upstream", gaps, "cross-layer coverage", lambda: S.cross_layer_coverage(m), {}) or {}
            gaps.append(gap(
                "upstream", "data_unavailable",
                f"No stable macro/ETF/basket lead-lag link is stored for {sym}. Cross-layer links are computed "
                f"only for top-volume symbols ({int(cov.get('follows') or 0)} {m} symbols currently have one) "
                "and kept only after multiple-testing correction, so this is not evidence of no relationship."))

    # upstream ③ 앞서는 종목 / peers: 뒤따르는 종목 (symbol_peer_links 최신 배치)
    pl = _safe("peers", gaps, "symbol lead-lag links", lambda: S.peer_links(m, sym), None)
    if pl is not None:
        up, peers, excl = L.peer_links(m, sym, pl["rows"])
        sections["upstream"] += up
        sections["peers"] += peers
        n_stale = len(pl["stale_rows"])
        from felpra_trading_mcp.peer_link_meta import candidate_pairs as _cand, stale_gap as _peer_stale   # [2026-10-23 ZD7(a)]
        _sg = _peer_stale(pl["batch_at"], run=pl.get("run"))
        if _sg:   # 계약 enum 안의 'stale' — 탈락 행(stale_rows)과 다른 '배치 자체가 오래됨'
            gaps.append(gap("peers", "stale", _sg["detail"]))
        _c = _cand()
        _cand_txt = (f" Each run tests {_c['tests_per_run']} lead-lag pairs ({_c['universe']}; lags "
                     f"{_c['lags_minutes']} min; kept when {_c['kept_when']}).")
        if n_stale:
            gaps.append(gap("peers", "stale",
                            f"{n_stale} older symbol lead-lag link(s) for {sym} were not reconfirmed in the latest "
                            f"run ({iso_from_any(pl['batch_at'])}) and are not served."))
        if not pl["rows"] and not n_stale:
            gaps.append(gap("peers", "data_unavailable",
                            f"Symbol lead-lag links are computed only for the top 30 {m} symbols by 15m volume "
                            f"(14-day window); {sym} has none." + _cand_txt))
        elif pl["rows"] and not peers:
            gaps.append(gap("peers", "not_linked",
                            f"In the latest run no symbol followed {sym} with |ρ| ≥ 0.30." + _cand_txt))

    # downstream — 단일 종목엔 해당 없음
    gaps.append(gap("downstream", "not_applicable",
                    "A single symbol has no members; symbols that follow it are listed in peers."))

    # news — [2026-11-19 KD4] us 시가총액 상위 N 은 규칙 기반 엔티티 연결(sources.symbol_news entity_links=True)
    totals: Dict[str, int] = {}
    sn = _safe("news", gaps, "symbol-tagged news",
               lambda: S.symbol_news(m, sym, NEWS_DAYS, news_lim, entity_links=True), None)
    entity_linked = False
    if sn is not None:
        el = sn.get("entity_link") or {}
        entity_linked = el.get("status") == "served"
        if sn["total"]:
            totals["news"] = sn["total"]
            if entity_linked:
                sections["news"] += _entity_link_news_links(sn["rows"])
            else:
                sections["news"] += L.news_links(sn["rows"], metric="news_symbol_tag", scope="direct")
        else:
            if entity_linked:
                gaps.append(gap("news", "not_linked",
                                f"No news item in the last {NEWS_DAYS} days is linked to {sym} by the rule-based "
                                "entity linker; market-wide items are included with scope=market_wide."))
            else:
                cov = _safe("news", gaps, "news tagging coverage", lambda: S.news_tagging_coverage(m), None)
                if cov == 0:
                    gaps.append(gap("news", "data_unavailable", _untagged_market_text(m, sym, el)))
                elif cov is not None:
                    gaps.append(gap("news", "not_linked",
                                    f"No news tagged with {sym} in the last {NEWS_DAYS} days; market-wide items are "
                                    "included with scope=market_wide."))
            mw = _safe("news", gaps, "market news", lambda: S.market_news(m, MARKET_NEWS_HOURS, MARKET_WIDE_FALLBACK), None)
            if mw:
                sections["news"] += L.news_links(mw["rows"], metric="news_market_tag", scope="market_wide", via=m)

    _attach_names(m, sections["upstream"] + sections["peers"])
    _safe("peers", gaps, "target observations",
          lambda: _attach_symbol_observations(m, sections["upstream"] + sections["peers"]), None)

    # headline
    head: List[Dict[str, Any]] = []
    label = f"{sym} ({ent['name']}, {m})" if ent.get("name") else f"{sym} ({m})"
    if basket_only:
        head.append(headline_item(
            f"{label} has no per-symbol signal; FELPRA tracks it as a member of structure group "
            f"{', '.join(gids)}", as_of=iso_utc(data_ts), basis=basis, horizon="not_applicable",
            calibration="not_applicable"))
    elif self_block.get("signal") and (self_block["signal"].get("combined") or {}).get("signal_score") is not None:
        c = self_block["signal"]["combined"]
        head.append(headline_item(
            f"{label}: combined signal score {c['signal_score']:+.2f} ({c['bias']} bias), regime label "
            f"{c['regime_label'] or 'n/a'}, computed {kst_label(data_ts)} ({basis.replace('_', ' ')} data)",
            as_of=c["as_of"], basis=basis, horizon=SIGNAL_HORIZON,
            calibration=_signal_calibration_text(m, "combined")))
    if gids:
        g = structure["groups"][gids[0]]
        ob = L.group_observation(g, structure.get("updated_at"))
        cal, _ = _structure_calibration_text(m)
        _sb = structure_basis(m, structure.get("updated_ts"), session)
        _s_asof, _s_phrase = structure_as_of(m, structure.get("updated_ts"), _sb)  # [10-21 S13] 데이터 기준 시각
        head.append(headline_item(
            f"{sym} belongs to FELPRA structure group {gids[0]} "
            f"({len(structure['members'].get(gids[0], [])) or g.get('symbols', '?')} members); group 1d regime-stage "
            f"direction {ob['direction_1d'] or 'n/a'} (stage average, not a price return), regime_avg "
            f"{ob['regime_avg']} as of {_s_phrase}",
            as_of=_s_asof, basis=_sb, horizon="1d group direction",
            calibration=cal))
    # [2026-11-13 카나리 #9] 시장·거시 레짐 한 줄 — self.market_regime / self.global_macro_regime 과 같은 값
    _mr, _gm = self_block.get("market_regime"), self_block.get("global_macro_regime")
    if _mr or _gm:
        _parts = []
        if _mr:
            _parts.append(f"{m} structure regime {_mr['regime'] or 'n/a'} (score {_mr['score']})")
        if _gm:
            # 계산 시각은 문장에 넣지 않는다(U-02 — 데이터 시각은 self.global_macro_regime.as_of)
            _parts.append(f"global macro regime {_gm['regime'] or 'n/a'} (score {_gm['score']})")
        head.append(headline_item(
            "Market context for " + sym + ": " + "; ".join(_parts),
            as_of=(_mr or {}).get("as_of") or (_gm or {}).get("as_of"),
            basis=structure_basis(m, (structure or {}).get("updated_ts"), session) if _mr else "latest_macro_cycle",
            horizon="1d group direction" if _mr else "macro category lag hours",
            calibration=_structure_calibration_text(m)[0] if _mr else "tracked separately by get_prediction_accuracy"))
    stat = [lk for lk in sections["upstream"] if lk["evidence"]["kind"] == "statistical"]
    if stat:
        top = max(stat, key=lambda lk: abs(lk["evidence"]["value"]))
        ev, t = top["evidence"], top["target"]
        lag = f"{ev['lag_days']}d" if "lag_days" in ev else f"{ev.get('lag_minutes')}m"
        val = ev.get("validation") or {}
        verdict = val.get("verdict") if val.get("status") == "forward_tested" else "not run"
        head.append(headline_item(
            f"Highest-|ρ| tracked lead-lag link: {sym} lags {t['id']} by {lag}, ρ={ev['value']:+.2f}, "
            f"n={ev['n']}; forward test of such links: {verdict}",
            as_of=ev["as_of"], basis="historical_returns", horizon=f"{lag} lag",
            calibration=(f"market-level forward test {verdict}" if verdict != "not run" else "not_forward_tested")))

    nav = []
    if gids:
        nav.append(_nav("see_group", "get_group_context", {"group": gids[0], "market_id": m},
                        f"State, members and co-moving groups of {gids[0]}."))
    nav.append(_nav("see_market", "get_market_context", {"market": m}, f"Market-level structure of {m}."))
    if not basket_only:
        nav.append(_nav("signal_detail", "get_signal_detail", {"market_id": m, "symbol": sym},
                        "Indicator-level detail of the signal."))

    payload = assemble(
        tool=tool, entity=ent, resolution=res, self_block=self_block, sections=sections, totals=totals,
        limits={"upstream": lim, "peers": lim, "downstream": lim, "news": news_lim + MARKET_WIDE_FALLBACK},
        gaps=gaps, headline=head, data_as_of=iso_utc(data_ts), session_state=session, basis=basis,
        extra_interpretation=(([INTERPRETATION["impact_level"]] if sections["news"] else [])
                              + ([ENTITY_LINK_INTERPRETATION] if any(
                                  lk["evidence"].get("metric") == ENTITY_LINK_METRIC for lk in sections["news"]) else [])
                              + ([LO.INTERPRETATION] if n_lead_obs else [])) or None,
    )
    return payload, nav


# ─── group ──────────────────────────────────────────────────────────────

def group_context(group: Any, market_id: Optional[str] = None, limit: Any = LIMIT_DEFAULT) -> Tuple[Dict, List]:
    tool = "get_group_context"
    res = resolve_group(group, market_id)
    if res["status"] != "resolved":
        return unresolved(tool, res, "group"), []
    ent = dict(res["entity"])
    m, gid = ent["market"], ent["id"]
    lim, members_lim, _ = _limits(limit)
    gaps: List[Dict[str, str]] = []
    sections: Dict[str, List[Dict[str, Any]]] = {s: [] for s in SECTIONS}
    totals: Dict[str, int] = {}
    session = session_state(m)

    structure = S.structure_index(m)  # resolver 가 방금 읽었다 — 실패면 resolver 단계에서 이미 드러난다
    g = structure["groups"][gid]
    upd, upd_ts = structure.get("updated_at"), structure.get("updated_ts")
    basis = structure_basis(m, upd_ts, session)
    per = {}
    _empty_ivs = []
    for iv, blk in (g.get("per_interval") or {}).items():
        ra = S.num(blk.get("regime_avg"))
        per[iv] = {"role": blk.get("role"), "direction": blk.get("direction"),
                   "regime_avg": round(ra, 2) if ra is not None else None,
                   "symbol_count": blk.get("symbol_count")}
        # [2026-11-13 카나리 #4] 멤버가 0 인 주기는 분석기가 중립 4.0 을 채운다 — 측정값처럼 내지 않는다
        if blk.get("symbol_count") == 0:
            per[iv].update({"direction": None, "regime_avg": None,
                            "note": "no member has this interval; the analyzer fills a neutral 4.0 into regime_avg"})
            _empty_ivs.append(iv)
    ra = S.num(g.get("regime_avg"))
    self_block = {
        "group_id": gid, "market": m,
        # [2026-11-13 카나리 #26] 대소문자 중복을 합친 멤버 수(종전 g.symbols 는 AAPL·aapl 을 두 번 셌다)
        "members": len(structure["members"].get(gid, [])) or g.get("symbols"),
        # [2026-11-13 카나리 #4] '1d direction' 은 당일 수익률이 아니다 — 멤버 regime_stage(200봉 상대위치 7단계)의
        #   거래량 가중 평균을 반올림해 ≤3 bearish / ≥5 bullish 로 매긴 값이라 하루 등락에 거의 반응하지 않는다
        "direction_basis": ("per_interval[].direction = volume-weighted average of members' 7-stage regime_stage "
                            "(relative position over the last 200 bars), rounded: <=3 bearish, >=5 bullish. It is not "
                            "the period's price return and changes slowly."),
        "regime_dominant": g.get("regime_dominant"),
        "regime_avg": round(ra, 2) if ra is not None else None,
        "per_interval": per, "interval_conflict": bool(g.get("conflicts")),
        # [2026-10-26 카나리 session 위험 1 · WD2] as_of = 데이터 기준 시각(S13), 분석기 산출 시각은 computed_at
        "as_of": structure_as_of(m, upd_ts, basis)[0], "computed_at": iso_from_any(upd),
    }
    # [2026-11-19 카나리 11-18 D6 · KD11] 단계 평균 라벨 옆에 멤버 가중 가격 변화 — 라벨이 bearish 인데 대장주가 오르는 날을
    #   외부 AI 가 라벨만 보고 옮기지 않게(11-10 +5.80% · 11-18 +3.70% 에도 bearish)
    _pc = _safe("self", gaps, "group price change",
                lambda: S.group_price_change(m, structure["members"].get(gid, []), g.get("volume_weights") or {}), None)
    if _pc:
        self_block["price_change"] = _pc
    _pc_phrase = (f"; members' weighted daily price change {_pc['price_change_pct']:+.2f}% "
                  f"({_pc['bar_date']}, {_pc['price_basis']})" if _pc else "")

    # upstream — 소속 시장(정의) · 거시→그룹은 매핑 원천 없음
    sections["upstream"].append(L.make_link(
        target={"id": m, "type": "market"}, relation="member_of", kind="definitional",
        metric="structure_group", value=None, n=None, as_of=upd,
        source_table="market_structure_summary.json:groups"))
    gaps.append(gap("upstream", "data_unavailable",
                    "FELPRA does not map macro factors to structure groups; macro links exist only at "
                    "market level (get_market_context) and for some individual symbols (get_symbol_context)."))

    # peers — 그룹 상관 최신 스냅샷
    sp = _safe("peers", gaps, "group correlation snapshot", lambda: S.sector_pairs(m, gid), None)
    if sp is not None:
        links, nan, low = L.sector_links(m, gid, sp["rows"], structure)
        sections["peers"] += links
        if not sp["in_snapshot"]:
            gaps.append(gap("peers", "data_unavailable",
                            f"{gid} is not part of the latest group-correlation snapshot for {m}."))
        if nan:
            gaps.append(gap("peers", "data_quality",
                            f"{nan} correlation value(s) for {gid} in the latest snapshot are NaN and are not served."))
        if low:
            gaps.append(gap("peers", "insufficient_sample",
                            f"{low} pair(s) for {gid} have fewer than {L.SECTOR_MIN_N} daily samples."))

    # downstream — 바스켓이 앞서는 종목(통계) + 멤버(정의)
    cl = _safe("downstream", gaps, "basket lead-lag links", lambda: S.cross_layer_for_basket(m, gid), None)
    if cl:
        skill = _safe("downstream", gaps, "cross-layer forward test", lambda: S.cross_layer_skill(m), None)
        b_links, _ = L.cross_layer_links(m, cl, L.cross_layer_validation(m, skill), direction="basket",
                                         macro_members={}, structure=structure)
        # [2026-10-18 카나리 후속 CF9] 이 바스켓이 앞서는 종목의 최소 관측값(엔티티 req §6.4) — 종전엔 첨부 호출이 없었다
        _safe("downstream", gaps, "target observations", lambda: _attach_symbol_observations(m, b_links), None)
        sections["downstream"] += b_links
    weights = g.get("volume_weights") or {}
    mems = sorted(structure["members"].get(gid, []),
                  key=lambda t: (-(S.num(weights.get(t[0])) or 0.0), t[1]))
    totals["downstream"] = len(sections["downstream"]) + len(mems)
    keep = mems[:max(0, members_lim - len(sections["downstream"]))]
    names = _safe("downstream", gaps, "member names",
                  lambda: S.names_for([S.MASTER_SIGNAL[m], S.MASTER_STRUCT[m]], [k for _, k, _ in keep]), {}) or {}
    obs = _safe("downstream", gaps, "member signals",
                lambda: S.latest_combined_many(m, [k for _, k, _ in keep]), {}) or {}
    sections["downstream"] += L.member_links(m, gid, g, keep, upd, names, obs)
    if not mems:
        gaps.append(gap("downstream", "data_unavailable", f"No member list is recorded for {gid}."))
    _attach_names(m, sections["downstream"])

    # news — 그룹 단위 태깅 없음
    gaps.append(gap("news", "data_unavailable",
                    "News items are not tagged with sectors or structure groups (news_events.sector is empty)."))

    cal, _sk = _structure_calibration_text(m)
    s_asof, s_phrase = structure_as_of(m, upd_ts, basis)  # [10-21 S13] 데이터 기준 시각(계산 시각은 meta.computed_at)
    head = [headline_item(
        f"{gid} ({m}, {self_block['members'] or '?'} members): 1d regime-stage direction "
        f"{per.get('1d', {}).get('direction') or 'n/a'} (stage average, not a price return), "
        f"regime_avg {self_block['regime_avg']} as of {s_phrase}{_pc_phrase}",
        as_of=s_asof, basis=basis, horizon="1d group direction", calibration=cal)]
    if keep:
        top = ", ".join(k for _, k, _ in keep[:3])
        head.append(headline_item(
            f"{gid} has {len(mems)} member symbols; first by volume weight: {top}",
            as_of=s_asof, basis=basis, horizon="not_applicable", calibration="not_applicable (definition)"))
    if sections["peers"]:
        top = max(sections["peers"], key=lambda lk: abs(lk["evidence"]["value"]))
        ev = top["evidence"]
        head.append(headline_item(
            f"Highest-|ρ| tracked group correlation: {gid} co_moves {top['target']['id']}, ρ={ev['value']:+.2f}, "
            f"n={ev['n']} days ({ev.get('window')})",
            as_of=ev["as_of"], basis="historical_returns", horizon="same-day co-movement",
            calibration="not_forward_tested"))

    nav = [_nav("see_market", "get_market_context", {"market": m}, f"Market-level structure of {m}.")]
    if keep:
        nav.insert(0, _nav("see_member", "get_symbol_context", {"symbol": keep[0][1], "market_id": m},
                           f"Context of member {keep[0][1]}."))
    payload = assemble(
        tool=tool, entity=ent, resolution=res, self_block=self_block, sections=sections, totals=totals,
        limits={"upstream": lim, "peers": lim, "downstream": members_lim, "news": lim},
        gaps=gaps, headline=head, data_as_of=upd, session_state=session, basis=basis,
        data_through=s_asof if m != "crypto" else None, computed_at=upd,
        extra_interpretation=[INTERPRETATION["regime_avg"], INTERPRETATION["structure_calibration"]],
    )
    return payload, nav


# ─── market ─────────────────────────────────────────────────────────────

def market_context(market: Any, limit: Any = LIMIT_DEFAULT) -> Tuple[Dict, List]:
    tool = "get_market_context"
    res = resolve_market(market)
    if res["status"] != "resolved":
        return unresolved(tool, res, "market"), []
    ent = dict(res["entity"])
    m = ent["id"]
    lim, members_lim, news_lim = _limits(limit)
    gaps: List[Dict[str, str]] = []
    sections: Dict[str, List[Dict[str, Any]]] = {s: [] for s in SECTIONS}
    session = session_state(m)

    structure = _safe("downstream", gaps, "FELPRA structure summary", lambda: S.structure_index(m), None)
    glob = _safe("self", gaps, "global regime summary", S.global_regime_overall, None)
    upd, upd_ts = (structure or {}).get("updated_at"), (structure or {}).get("updated_ts")
    basis = structure_basis(m, upd_ts, session)
    overall = (structure or {}).get("overall") or {}
    self_block: Dict[str, Any] = {
        # [2026-10-26 카나리 session 위험 1 · WD2] 종전 as_of = 분석기 산출 시각(updated_at) — 데이터 시각처럼 읽혔다.
        #   헤드라인과 같은 데이터 기준 시각(10-21 S13 structure_as_of)을 쓰고 산출 시각은 computed_at 으로 나눈다.
        "structure_regime": {"regime": overall.get("regime"), "score": S.num(overall.get("score")),
                             "as_of": structure_as_of(m, upd_ts, basis)[0], "computed_at": iso_from_any(upd)},
        "groups_tracked": len((structure or {}).get("groups") or {}),
    }
    if (structure or {}).get("extra", {}).get("index_spread"):
        self_block["index_spread"] = structure["extra"]["index_spread"]
    if glob:
        go = glob.get("overall") or {}
        self_block["global_macro_regime"] = {"regime": go.get("regime"), "score": S.num(go.get("score")),
                                             "as_of": iso_from_any(glob.get("updated_at"))}

    # upstream — 거시 카테고리 가설
    mh = _safe("upstream", gaps, "macro influence map", lambda: S.macro_hypotheses(m), None)
    if mh is not None:
        sections["upstream"] += L.macro_hypothesis_links(m, mh["cells"], mh["tuned_at"])
        if not mh["cells"]:
            gaps.append(gap("upstream", "data_unavailable", f"No macro influence prior is defined for {m}."))

    # peers — 시장 간 공출현 점수는 상관이 아니다
    gaps.append(gap("peers", "data_quality",
                    # [2026-11-13 카나리 #15] 도구 이름 제거 — get_cross_market_correlation 은 무료 목록에 없다
                    "Cross-market regime co-occurrence scores are count ramps, "
                    "not correlations, so they are not served as market-to-market links."))

    # downstream — 그룹 (중립 4 로부터의 거리 순)
    order_note = None
    if structure:
        groups = structure["groups"]
        order = sorted(groups, key=lambda k: (-abs((S.num(groups[k].get("regime_avg")) or 4.0) - 4.0), k))
        sections["downstream"] += L.market_group_links(m, structure, order)
        order_note = {"downstream": "abs(regime_avg - 4) descending (distance from the middle regime stage)"}

    # news — 시장 태깅 뉴스
    mn = _safe("news", gaps, "market news", lambda: S.market_news(m, MARKET_NEWS_HOURS, news_lim), None)
    totals = {}
    if mn is not None:
        sections["news"] += L.news_links(mn["rows"], metric="news_market_tag", scope="direct")
        totals["news"] = mn["total"]
        if not mn["total"]:
            gaps.append(gap("news", "not_linked", f"No news tagged with {m} in the last {MARKET_NEWS_HOURS}h."))

    cal, _ = _structure_calibration_text(m)
    s_asof, s_phrase = structure_as_of(m, upd_ts, basis)  # [10-21 S13] 데이터 기준 시각(계산 시각은 meta.computed_at)
    head = [headline_item(
        f"{m} structure regime {overall.get('regime') or 'n/a'} (score {S.num(overall.get('score'))}), "
        f"{self_block['groups_tracked']} groups tracked as of {s_phrase}; session {session}",
        as_of=s_asof, basis=basis, horizon="1d group direction", calibration=cal)]
    if self_block.get("global_macro_regime"):
        gm = self_block["global_macro_regime"]
        head.append(headline_item(
            f"Global macro regime {gm['regime']} (score {gm['score']}) as of {kst_label(epoch_from_any(gm['as_of']))}",
            as_of=gm["as_of"], basis="latest_macro_cycle", horizon="macro category lag hours",
            calibration="tracked separately by get_prediction_accuracy"))
    if structure and sections["downstream"]:
        far = [lk["target"]["id"] + f" ({lk['target_observation']['regime_avg']})" for lk in sections["downstream"][:3]]
        head.append(headline_item(
            f"Groups furthest from the middle regime stage: {', '.join(far)}",
            as_of=s_asof, basis=basis, horizon="1d group direction", calibration=cal))

    nav = []
    if sections["downstream"]:
        g0 = sections["downstream"][0]["target"]["id"]
        nav.append(_nav("see_group", "get_group_context", {"group": g0, "market_id": m}, f"Context of group {g0}."))
    payload = assemble(
        tool=tool, entity=ent, resolution=res, self_block=self_block, sections=sections, totals=totals,
        limits={"upstream": lim, "peers": lim, "downstream": max(lim, members_lim), "news": news_lim},
        gaps=gaps, headline=head, data_as_of=upd, session_state=session, basis=basis,
        data_through=s_asof if m != "crypto" else None, computed_at=upd,
        extra_interpretation=[INTERPRETATION["regime_avg"], INTERPRETATION["structure_calibration"]]
        + ([INTERPRETATION["impact_level"]] if sections["news"] else []),
        order_note=order_note,
    )
    return payload, nav


# ─── macro (2차 묶음, 2026-10-18) ─────────────────────────────────────────

MACRO_NEWS_HOURS = 24
MACRO_SESSION = "not_applicable"   # 거시 계기는 시장별 세션이 아니다(선물·외환·지수 혼합)


def _per_interval(blk: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for iv, b in (blk.get("per_interval") or {}).items():
        ra = S.num(b.get("regime_avg"))
        out[iv] = {"role": b.get("role"), "direction": b.get("direction"),
                   "regime_avg": round(ra, 2) if ra is not None else None,
                   "regime_dominant": b.get("regime_dominant"), "instruments": b.get("symbols")}
    return out


def macro_context(macro: Any, limit: Any = LIMIT_DEFAULT) -> Tuple[Dict, List]:
    tool = "get_macro_context"
    res = resolve_macro(macro)
    if res["status"] != "resolved":
        return unresolved(tool, res, "macro category"), []
    ent = dict(res["entity"])
    cat = ent["id"]
    lim, _members_lim, news_lim = _limits(limit)
    gaps: List[Dict[str, str]] = []
    sections: Dict[str, List[Dict[str, Any]]] = {s: [] for s in SECTIONS}
    totals: Dict[str, int] = {}

    # self — 글로벌 레짐 카테고리 상태 (resolver 가 방금 읽었다)
    gc = S.global_regime_categories() or {}
    blk = (gc.get("categories") or {}).get(cat) or {}
    upd = iso_from_any(gc.get("updated_at"))
    upd_ts = epoch_from_any(upd)
    ra = S.num(blk.get("regime_avg"))
    mm = _safe("self", gaps, "macro category members", S.macro_category_members, {}) or {}
    instruments = [({"id": sym, "name": v["name_ko"]} if v.get("name_ko") else {"id": sym})
                   for sym, v in sorted(mm.items()) if v.get("category") == cat]
    self_block: Dict[str, Any] = {
        "category": cat,
        "regime_avg": round(ra, 2) if ra is not None else None,
        "regime_dominant": blk.get("regime_dominant"),
        "instruments_tracked": blk.get("symbols"),
        "per_interval": _per_interval(blk),
        "instruments": instruments,
        "as_of": upd,
    }
    # [2026-10-23 카나리 Z-02 · ZD2·ZD3] 지표 자체 방향과 위험자산 함의 분리(엔티티 tool 은 내부 소비자 없음 — 원천에서)
    from felpra_trading_mcp.macro_labels import INTERPRETATION as _ML_INTERP, annotate as _ml_annotate, claim_phrase as _ml_claim
    _ml_annotate(cat, self_block)
    self_block["label_interpretation"] = _ML_INTERP

    # upstream / peers — 거시 ↔ 거시 lead-lag
    g_rows = _safe("upstream", gaps, "macro-to-macro lead-lag", lambda: S.macro_graph_edges(cat), None)
    if g_rows is not None:
        up, peers, cnt = L.macro_graph_links(cat, g_rows)
        sections["upstream"] += up
        sections["peers"] += peers
        batch = max((epoch_from_any(r.get("computed_at")) or 0 for r in g_rows), default=0) or None
        if not cnt["rows"]:
            for s in ("upstream", "peers"):
                gaps.append(gap(s, "data_unavailable",
                                f"Macro-to-macro lead-lag is not computed for {cat} (it is not among the categories "
                                "the macro causality job reads)."))
        else:
            if cnt["nan"]:
                gaps.append(gap("upstream", "data_quality",
                                f"{cnt['nan']} of {cnt['rows']} stored macro-to-macro correlations involving {cat} are "
                                f"NaN in the latest run ({kst_label(batch)}) and are not served."))
            if cnt["below_threshold"]:
                gaps.append(gap("peers", "insufficient_sample",
                                f"{cnt['below_threshold']} finite macro-to-macro correlation(s) involving {cat} did "
                                "not meet the writer threshold (|rho| >= 0.15, p < 0.05) and are not served."))
            if not up:
                gaps.append(gap("upstream", "not_linked",
                                f"No macro category passed the threshold as preceding {cat}."))
            if not peers:
                gaps.append(gap("peers", "not_linked",
                                f"No macro category passed the threshold as following {cat}."))

    # downstream ① 시장 (influence map 가설) ② 앞서는 종목 (cross_layer macro 층) ③ 그룹 = gap
    mi = _safe("downstream", gaps, "macro influence map", lambda: S.macro_influence_for_category(cat), None)
    n_markets = 0
    if mi is not None:
        mk = L.macro_market_links(mi["cells"], mi["tuned_at"])
        sections["downstream"] += mk
        n_markets = len(mk)
        if not mk:
            gaps.append(gap("downstream", "data_unavailable",
                            f"No macro-to-market influence prior is defined for {cat}."))
    cl = _safe("downstream", gaps, "macro-to-symbol lead-lag links", lambda: S.cross_layer_for_macro(cat), None)
    if cl is not None:
        by_m: Dict[str, List[Dict[str, Any]]] = {}
        for r in cl:
            m = S.AH_TO_MARKET.get(str(r.get("follow_market") or ""))
            if m:
                by_m.setdefault(m, []).append(r)
        n_sym = 0
        for m, rows in sorted(by_m.items()):
            skill = _safe("downstream", gaps, f"cross-layer forward test ({m})", lambda m=m: S.cross_layer_skill(m), None)
            links, _ = L.cross_layer_links(m, rows, L.cross_layer_validation(m, skill), direction="macro",
                                           macro_members={})
            _attach_names(m, links)
            # [2026-10-18 카나리 후속 CF9] 표적(뒤따르는 종목) 관측 + 앞선 계기(lead_symbol)의 직전 세션 실현값
            _safe("downstream", gaps, "target observations", lambda links=links, m=m: _attach_symbol_observations(m, links), None)
            _safe("downstream", gaps, "lead instrument observations",
                  lambda links=links: LO.attach_macro_lead_observations(links), None)
            sections["downstream"] += links
            n_sym += len(links)
        if not n_sym:
            gaps.append(gap("downstream", "not_linked",
                            f"No stable lead-lag link from a {cat} instrument to a tracked symbol is stored "
                            "(cross-layer links keep only pairs that survive multiple-testing correction)."))
    gaps.append(gap("downstream", "data_unavailable",
                    "FELPRA does not map macro categories to structure groups; links reach markets (hypothesis) "
                    "and individual symbols (lead-lag) only."))

    # news — 주제 태그 (뉴스 어휘 → 카테고리 사상, exact/related)
    pairs = S.MACRO_NEWS_TAGS.get(cat) or ()
    if not pairs:
        gaps.append(gap("news", "data_unavailable",
                        f"The news pipeline has no topic tag that corresponds to {cat}, so no news is linked to it."))
    else:
        how = dict(pairs)
        mn = _safe("news", gaps, "macro topic news", lambda: S.macro_news(list(how), MACRO_NEWS_HOURS, news_lim), None)
        if mn is not None:
            totals["news"] = mn["total"]
            for r in mn["rows"]:
                hit = [t for t in (r.get("macro_categories") or []) if t in how]
                match = "exact" if any(how[t] == "exact" for t in hit) else "related"
                sections["news"] += L.news_links([r], metric="news_topic_tag", scope="direct",
                                                 via=f"topic tag {', '.join(hit)} ({match})")
            if not mn["total"]:
                gaps.append(gap("news", "not_linked",
                                f"No news tagged with {', '.join(how)} in the last {MACRO_NEWS_HOURS}h."))
            if any(v == "related" for v in how.values()):
                rel = [t for t, v in how.items() if v == "related"]
                gaps.append(gap("news", "data_quality",
                                f"News topic tag(s) {', '.join(rel)} only overlap with {cat} (e.g. 'rates' covers FOMC, "
                                "policy-rate and CPI headlines); such items are marked 'related' in evidence.via."))

    # headline
    _d1 = (self_block["per_interval"].get("1d") or {}).get("indicator_direction")
    _d1m = (self_block["per_interval"].get("1M") or {}).get("indicator_direction")
    head = [headline_item(
        f"{cat} ({ent.get('name')}) macro category: indicator stage {self_block['regime_avg']} (7 stages, 4 = middle) - "
        f"{_ml_claim(cat, self_block)}; 1d indicator {_d1 or 'n/a'}, 1M indicator {_d1m or 'n/a'}, "
        f"{self_block['instruments_tracked'] or '?'} instruments, as of {kst_label(upd_ts)}",
        as_of=upd, basis="latest_macro_cycle", horizon="category regime stage",
        calibration="forward hit rates by category: get_prediction_accuracy")]
    mk_links = [lk for lk in sections["downstream"] if lk["evidence"]["kind"] == "hypothesis"]
    if mk_links:
        parts = [f"{lk['target']['id']} (sensitivity {lk['evidence']['value']}, lag {lk['evidence'].get('lag_hours')}h)"
                 for lk in mk_links]
        head.append(headline_item(
            f"FELPRA engine prior: {cat} affects {', '.join(parts)}; these are tuned priors, not measured effects",
            as_of=next((lk["evidence"]["as_of"] for lk in mk_links if lk["evidence"]["as_of"]), upd),
            basis="engine_prior", horizon="macro category lag hours",
            calibration="hypothesis; forward hit rates by get_prediction_accuracy"))
    stat = [lk for lk in sections["downstream"] if lk["evidence"]["kind"] == "statistical"]
    if stat:
        top = max(stat, key=lambda lk: abs(lk["evidence"]["value"]))
        ev, t = top["evidence"], top["target"]
        val = ev.get("validation") or {}
        verdict = val.get("verdict") if val.get("status") == "forward_tested" else "not run"
        head.append(headline_item(
            f"Highest-|ρ| tracked macro-to-symbol link: {cat} instrument {ev.get('lead_symbol')} leads {t['id']} "
            f"({t.get('market')}) by {ev['lag_days']}d, ρ={ev['value']:+.2f}, n={ev['n']}; forward test of such "
            f"links in {t.get('market')}: {verdict}",
            as_of=ev["as_of"], basis="historical_returns", horizon=f"{ev['lag_days']}d lag",
            calibration=(f"market-level forward test {verdict}" if verdict != "not run" else "not_forward_tested")))

    nav = []
    if mk_links:
        m0 = mk_links[0]["target"]["id"]
        nav.append(_nav("see_market", "get_market_context", {"market": m0}, f"Market-level context of {m0}."))
    if stat:
        t0 = max(stat, key=lambda lk: abs(lk["evidence"]["value"]))["target"]
        nav.append(_nav("see_symbol", "get_symbol_context", {"symbol": t0["id"], "market_id": t0.get("market")},
                        f"Context of {t0['id']}, the symbol with the highest-|ρ| link from {cat}."))
    nav.append(_nav("verify_outcomes", "get_prediction_accuracy", {}, "Forward hit rates of macro-category calls."))

    extra = [INTERPRETATION["macro_regime"]]
    if sections["upstream"] or sections["peers"]:
        extra.append(INTERPRETATION["macro_graph"])
    if sections["news"]:
        extra += [INTERPRETATION["news_tags"], INTERPRETATION["impact_level"]]
    payload = assemble(
        tool=tool, entity=ent, resolution=res, self_block=self_block, sections=sections, totals=totals,
        limits={"upstream": lim, "peers": lim, "downstream": lim + n_markets, "news": news_lim},
        gaps=gaps, headline=head, data_as_of=upd, session_state=MACRO_SESSION, basis="latest_macro_cycle",
        extra_interpretation=extra,
    )
    return payload, nav


# ─── news (2차 묶음, 2026-10-18) ──────────────────────────────────────────

NEWS_KEYWORD_DAYS = 7
NEWS_KEYWORD_DAYS_MAX = 14   # sources.news_keyword 비용 실측 기준(7일 67~171ms) — 창을 더 넓히지 않는다


def _news_days(days: Any) -> int:
    try:
        d = int(days)
    except (TypeError, ValueError):
        d = NEWS_KEYWORD_DAYS
    return max(1, min(d, NEWS_KEYWORD_DAYS_MAX))


def news_context(news: Any, days: Any = NEWS_KEYWORD_DAYS, limit: Any = LIMIT_DEFAULT) -> Tuple[Dict, List]:
    tool = "get_news_context"
    res = resolve_news(news)
    if res["status"] != "resolved":
        return unresolved(tool, res, "news item or keyword"), []
    if res["entity"]["type"] == "news":
        return _news_item_context(tool, res, limit)
    return _news_keyword_context(tool, res, _news_days(days), limit)


def _news_self(row: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": row.get("id"),
        "title": (row.get("title_en") or row.get("title") or "").strip()[:300] or None,
        "title_original": (row.get("title") or "").strip()[:300] or None,
        "published_at": iso_from_any(row.get("published_at")),
        "source": row.get("source"),
        "item_kind": L._ITEM_KIND.get(str(row.get("source") or "").lower(), "news"),
    }
    for k in ("sentiment_label", "impact_level", "event_type"):
        out[k] = row.get(k)
    return out


def _news_item_context(tool: str, res: Dict[str, Any], limit: Any) -> Tuple[Dict, List]:
    ent = dict(res["entity"])
    lim, _m, _n = _limits(limit)
    gaps: List[Dict[str, str]] = []
    sections: Dict[str, List[Dict[str, Any]]] = {s: [] for s in SECTIONS}
    row = S.news_by_id(ent["id"])  # resolver 가 방금 읽었다(캐시)
    self_block = _news_self(row)
    pub = self_block["published_at"]

    # upstream — 거시 이벤트 묶음은 LLM 단계가 정한다 → 연결로 내지 않는다(req §3 연결을 지어내지 않는다, ED4 와 같은 축)
    if row.get("macro_event_id"):
        gaps.append(gap("upstream", "data_quality",
                        "This item is grouped into a FELPRA macro event, but that grouping is decided by a language "
                        "model step, so it is not served as a link (only rule- or statistics-based links are served)."))
    else:
        gaps.append(gap("upstream", "not_linked", "This item is not grouped into any FELPRA macro event."))

    # peers — 같은 클러스터
    cid = row.get("cluster_id")
    if cid:
        cl = _safe("peers", gaps, "news cluster", lambda: S.news_cluster(cid), None)
        if cl:
            sections["peers"].append(L.news_cluster_link(cl))
        elif cl is None and not any(g["section"] == "peers" for g in gaps):
            gaps.append(gap("peers", "data_unavailable", f"The cluster record {cid} for this item was not found."))
    else:
        gaps.append(gap("peers", "not_linked", "This item is not part of any news cluster."))

    # downstream — 시장·종목·주제 태그
    tags, unmapped = L.news_item_tag_links(row)
    sections["downstream"] += tags
    if unmapped:
        gaps.append(gap("downstream", "data_quality",
                        f"{unmapped} market tag(s) on this item are not one of crypto, kr_stock, us_stock."))
    if not tags:
        gaps.append(gap("downstream", "not_linked", "This item carries no market, symbol or topic tag."))
    if not any(lk["target"]["type"] == "symbol" for lk in tags):
        gaps.append(gap("downstream", "not_linked",
                        "This item is not tagged with an individual symbol (symbol tags come only from issuer feeds "
                        "such as KR disclosures and investor flow)."))
    gaps.append(gap("news", "not_applicable", "The entity is itself a news item; see peers for its cluster."))

    def _ids(kind: str) -> str:
        v = [str(lk["target"]["id"]) for lk in tags if lk["target"]["type"] == kind]
        return ", ".join(v) if v else "none"

    head = [headline_item(
        f"News item {ent['id']} ({self_block['source']}, published {kst_label(epoch_from_any(pub))}) is tagged with "
        f"markets {_ids('market')}; symbol {_ids('symbol')}; topic tags {_ids('news_topic')}; impact_level "
        f"{self_block.get('impact_level') or 'n/a'} (rule label)",
        as_of=pub, basis="news_collection", horizon="not_applicable", calibration="not_applicable (tags)")]
    if sections["peers"]:
        c = sections["peers"][0]["target"]
        head.append(headline_item(
            f"It belongs to news cluster {c['id']} with {c['items']} item(s) "
            f"({kst_label(epoch_from_any(c.get('first_published_at')))} to "
            f"{kst_label(epoch_from_any(c.get('last_published_at')))})",
            as_of=sections["peers"][0]["evidence"]["as_of"] or pub, basis="news_collection",
            horizon="not_applicable", calibration="not_applicable (rule-based clustering)"))

    nav = []
    sym = next((lk["target"] for lk in tags if lk["target"]["type"] == "symbol" and lk["target"].get("market")), None)
    if sym:
        nav.append(_nav("see_symbol", "get_symbol_context", {"symbol": sym["id"], "market_id": sym["market"]},
                        f"Context of tagged symbol {sym['id']}."))
    mk = next((lk["target"]["id"] for lk in tags if lk["target"]["type"] == "market"), None)
    if mk:
        nav.append(_nav("see_market", "get_market_context", {"market": mk}, f"Market-level context of {mk}."))
    cats = sorted({c["category"] for lk in tags if lk["target"]["type"] == "news_topic"
                   for c in lk["target"].get("macro_categories") or []})
    if cats:
        nav.append(_nav("see_macro", "get_macro_context", {"macro": cats[0]}, f"Macro category {cats[0]}."))

    payload = assemble(
        tool=tool, entity=ent, resolution=res, self_block=self_block, sections=sections, totals={},
        limits={"upstream": lim, "peers": lim, "downstream": max(lim, len(tags)), "news": lim},
        gaps=gaps, headline=head, data_as_of=pub, session_state=MACRO_SESSION, basis="news_collection",
        extra_interpretation=[INTERPRETATION["news_tags"], INTERPRETATION["impact_level"]]
        + ([INTERPRETATION["news_cluster"]] if sections["peers"] else []),
    )
    return payload, nav


def _news_keyword_context(tool: str, res: Dict[str, Any], days: int, limit: Any) -> Tuple[Dict, List]:
    ent = dict(res["entity"])
    kw = ent["keyword"]
    lim, _m, news_lim = _limits(limit)
    gaps: List[Dict[str, str]] = []
    sections: Dict[str, List[Dict[str, Any]]] = {s: [] for s in SECTIONS}
    totals: Dict[str, int] = {}
    q = _safe("downstream", gaps, "news keyword search", lambda: S.news_keyword(kw, days, news_lim), None)
    total, last_at = 0, None
    if q is not None:
        tot = next((r for r in q["agg"] if r.get("k") == "total"), None) or {}
        total, last_at = int(tot.get("n") or 0), iso_from_any(tot.get("last_at"))
        by = L.keyword_tag_links(q["agg"])
        for kind in ("market", "topic", "symbol"):
            sections["downstream"] += by[kind]
        totals["downstream"] = sum(len(v) for v in by.values())
        totals["news"] = total
        sections["news"] += L.news_links(q["rows"], metric="news_title_keyword_match", scope="direct")
        if not total:
            for s in ("downstream", "news"):
                gaps.append(gap(s, "not_linked",
                                f"No news title (original or English) in the last {days} day(s) contains the keyword."))
        elif not by["symbol"]:
            gaps.append(gap("downstream", "not_linked",
                            "No matched item is tagged with an individual symbol (symbol tags come only from issuer "
                            "feeds such as KR disclosures and investor flow)."))
        # [2026-11-13 카나리 #19] 거시 계기 뉴스 피드(조회 키 CL=F 등)로 들어온 매치 기사 — 종목 태그로 세지 않았다
        _feed = sorted((r for r in q["agg"] if r.get("k") == "feed"), key=lambda r: -int(r.get("n") or 0))
        if _feed:
            gaps.append(gap("downstream", "data_quality",
                            f"{sum(int(r.get('n') or 0) for r in _feed)} matched item(s) came from macro-instrument news "
                            f"feeds ({', '.join(str(r.get('v')) for r in _feed[:3])}); the feed ticker is the lookup "
                            "key the collector used, not a symbol or topic tag, so they are not listed as symbol links."))
    self_block = {"keyword": kw, "match_fields": ["title", "title_en"], "window_days": days,
                  "matches": total if q is not None else None, "last_match_at": last_at}
    gaps.append(gap("upstream", "not_applicable",
                    "A keyword query has no upstream; open one item with get_news_context(news=<news id>)."))
    gaps.append(gap("peers", "not_applicable",
                    "A keyword query has no peers; open one item with get_news_context(news=<news id>) for its cluster."))

    def _top(kind: str) -> str:
        v = [lk for lk in sections["downstream"] if lk["evidence"]["metric"] == f"matched_news_count_by_{kind}_tag"]
        v.sort(key=lambda lk: -(lk["evidence"]["n"] or 0))
        return ", ".join(f"{lk['target']['id']} ({lk['evidence']['n']})" for lk in v[:3]) or "none"

    head = [headline_item(
        # 키워드 자체는 claim 에 넣지 않는다 — 사용자 입력이 금지 어휘 점검(E11)을 오염시키지 않게(entity.keyword 에 있다)
        f"Keyword query (entity.keyword): {total} news item(s) in the last {days} day(s) have it in the title; "
        f"by market tag {_top('market')}; by topic tag {_top('topic')}; by symbol tag {_top('symbol')}",
        as_of=last_at or iso_utc(datetime.now(timezone.utc).timestamp()), basis="news_collection",
        horizon=f"last {days} day(s)", calibration="not_applicable (tag counts)")]

    nav = []
    if sections["news"]:
        nav.append(_nav("open_item", "get_news_context", {"news": sections["news"][0]["target"]["id"]},
                        "Tags and cluster of the most recent matching item."))
    # [2026-11-13 카나리 #16, 5회째] 매치 건수 1위 시장 — 종전 next() 는 정렬 전(집계 순서) 첫 시장을 골랐다
    _mks = [lk for lk in sections["downstream"] if lk["target"]["type"] == "market"]
    mk = max(_mks, key=lambda lk: lk["evidence"].get("n") or 0)["target"]["id"] if _mks else None
    if mk:
        nav.append(_nav("see_market", "get_market_context", {"market": mk}, f"Market-level context of {mk}."))

    payload = assemble(
        tool=tool, entity=ent, resolution=res, self_block=self_block, sections=sections, totals=totals,
        limits={"upstream": lim, "peers": lim, "downstream": lim, "news": news_lim},
        gaps=gaps, headline=head, data_as_of=last_at, session_state=MACRO_SESSION, basis="news_collection",
        extra_interpretation=[INTERPRETATION["news_tags"]] + ([INTERPRETATION["impact_level"]] if sections["news"] else []),
        order_note={"downstream": "matched item count (evidence.n) descending, then most recent"}
        if sections["downstream"] else None,
    )
    return payload, nav
