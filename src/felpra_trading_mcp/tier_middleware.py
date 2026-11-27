# -*- coding: utf-8 -*-
"""[2026-11-02] MCP 티어 미들웨어 — 노출 표면 재설계 P1 (req `ai_brain/main_pc_tasks/req_mcp_surface_tiering.md`).

## 무엇을 하나 (호출자 티어 = `tier_registry.current_caller_tier()`)

- 목록: `tools/list`·`resources/list`·`resources/templates/list` 를 호출자 티어로 거른다. 숨김 별칭·숨김 resource 는
  어느 티어에도 나오지 않는다. 서버 안에서 `mcp.list_tools()` 를 부르는 카탈로그(meta/discovery · fetch)도 같은
  미들웨어를 거치므로 같은 요청의 티어로 걸러진다.
- 호출: `tools/call`·`resources/read` 를 티어 표로 막는다(HTTP 단계 RateLimitMiddleware 가 분류된 이름을 먼저 막고,
  여기는 메모리 클라이언트·서버 내부 호출·등록됐는데 표에 없는 이름(fail-closed)을 막는다). 표에 없는 이름은
  free·pro 에게 '없는 도구/리소스' 로 답한다 — 운영자 전용 존재를 알리지 않는다.
- 응답(외부 티어 = free·pro 만): `_tier_view` 표식 적용(호출자 티어 미만이면 덮어쓰기·제거) · 추천 정리 —
  `tool` 키를 가진 추천 항목에서 별칭을 새 이름으로 바꾸고 볼 수 없는 도구를 뺀다, `fallback_tool` 도 같은 규칙.
  internal 은 `_tier_view` 표식만 떼고 원 모양 그대로(대시보드·LLM 내부 소비자 불변).
- [2026-11-10] 업셀 금지 호출자(ChatGPT·dots — `TR.current_caller_no_upsell`)는 Pro 안내를 받지 않는다:
  `_tier_view` 의 plans 를 더하지 않고 `TR.UPSELL_STRIP`(`_value_signals` 의 Pro·요금·키 링크 등)을 뺀다.

## 순서

경계 변환(ComplianceMiddleware)보다 **안쪽**에 둔다(나중에 add). 티어 보기가 먼저 적용되고, 결론성 변환·공통 meta·
32KB 예산이 최종 모양 위에서 돈다.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger("MarketMCP")

try:
    from fastmcp.server.middleware import Middleware
    from fastmcp.exceptions import PromptError, ResourceError, ToolError
    from fastmcp.tools.base import ToolResult
    from fastmcp.resources.base import ResourceContent, ResourceResult
    from mcp.types import TextContent
    _AVAILABLE = True
except ImportError:  # pragma: no cover — fastmcp 2.x 롤백 경로
    Middleware = object  # type: ignore[assignment,misc]
    _AVAILABLE = False

from felpra_trading_mcp import tier_registry as TR

TIER_VIEW_KEY = "_tier_view"


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# 응답 후처리 (순수 함수 — 시험 가능)
# ---------------------------------------------------------------------------
def apply_tier_view(obj: Any, tier: str, depth: int = 0, no_upsell: bool = False) -> Any:
    """`_tier_view: {"<min_tier>": {key: value|None}}` — 호출자 티어가 min_tier 미만이면 덮어쓴다(None = 제거).

    표식은 모든 티어에서 떼어 낸다. applied_limits 는 덮어쓰기 값으로 함께 싣는다(생산자가 정한다).
    no_upsell=True 면 Pro 안내 덮어쓰기(`TR.UPSELL_VIEW_KEYS`)는 더하지 않는다(제거 지시는 그대로 따른다).
    """
    if depth > 40:
        return obj
    if isinstance(obj, list):
        return [apply_tier_view(x, tier, depth + 1, no_upsell) for x in obj]
    if not isinstance(obj, dict):
        return obj
    view = obj.get(TIER_VIEW_KEY)
    out = {k: apply_tier_view(v, tier, depth + 1, no_upsell) for k, v in obj.items() if k != TIER_VIEW_KEY}
    if isinstance(view, dict):
        for min_tier, overrides in view.items():
            if TR.tier_satisfies(tier, str(min_tier)) or not isinstance(overrides, dict):
                continue
            for k, v in overrides.items():
                if v is None:
                    out.pop(k, None)
                elif no_upsell and k in TR.UPSELL_VIEW_KEYS:
                    continue
                else:
                    out[k] = apply_tier_view(v, tier, depth + 1, no_upsell)
    return out


def strip_upsell(obj: Any, depth: int = 0) -> Any:
    """업셀 금지 호출자용 — `TR.UPSELL_STRIP` 의 부모 키 아래 Pro 안내 키를 뺀다(입력은 바꾸지 않는다)."""
    if depth > 40:
        return obj
    if isinstance(obj, list):
        return [strip_upsell(x, depth + 1) for x in obj]
    if not isinstance(obj, dict):
        return obj
    out: Dict[str, Any] = {}
    for k, v in obj.items():
        v = strip_upsell(v, depth + 1)
        drop = TR.UPSELL_STRIP.get(k)
        if drop and isinstance(v, dict):
            v = {kk: vv for kk, vv in v.items() if kk not in drop}
        out[k] = v
    return out


def _tool_ref_visible(ref: str, tier: str) -> bool:
    if ref.startswith("market://"):
        return TR.resource_visible(ref, tier)
    if TR.is_classified_tool(ref):
        return TR.tool_visible(TR.resolve_tool(ref), tier)
    return True  # 도구 이름이 아닌 값(의도 라벨 등)은 건드리지 않는다


def _rewrite_alias(item: Dict[str, Any], key: str) -> None:
    ref = item.get(key)
    if isinstance(ref, str) and TR.is_alias(ref):
        if key == "tool":
            # [2026-11-13 카나리 #15] 이름과 인자를 함께 — 종전엔 인자를 합치기만 해 coin→symbol 개명·기본값을 건너뛰었다
            args = item.get("args") if isinstance(item.get("args"), dict) else {}
            item[key], item["args"] = TR.alias_call(ref, args)
        else:
            item[key] = TR.TOOL_ALIASES[ref]["use"]


def _canon_value(v: Any, allowed: tuple) -> Any:
    """값을 enum 정본으로 — 대소문자 무시 · 시장 enum 이면 내부 어휘(coin_market·kr·us_market 등)를 접는다.
    배열은 원소마다. 맞출 수 없으면 None(= 계약 밖)."""
    if isinstance(v, list):
        out = [_canon_value(x, allowed) for x in v]
        return None if any(x is None for x in out) else out
    if not isinstance(v, str):
        return v if v in allowed else None
    s = v.strip()
    if s in allowed:
        return s
    low = s.lower()
    for a in allowed:
        if a.lower() == low:
            return a
    if set(allowed) & {"crypto", "kr_stock", "us_stock"}:
        from felpra_trading_mcp.resources.resource_response import _MARKET_ALIASES
        m = _MARKET_ALIASES.get(low)
        if m in allowed:
            return m
    return None


def _fix_recommendation_args(item: Dict[str, Any]) -> bool:
    """[2026-11-13 카나리 #15] 추천 인자를 도구 계약에 맞춘다 — 개명 후 필수 인자가 빠졌으면 False(뺀다).
    [2026-11-19 카나리 11-18 D7 · KD13] 인자 **값** 도 tools/list enum 으로 정본화하고, 맞출 수 없으면 추천 전체를 뺀다
    (인자만 빼면 범위가 넓어져 rationale 과 어긋난다). 뺀 건수는 원장 mitigations 에 남긴다(조용한 사망 방지)."""
    tool = item.get("tool")
    if not isinstance(tool, str) or tool.startswith("market://"):
        return True
    args = item.get("args") if isinstance(item.get("args"), dict) else {}
    ren = TR.TOOL_ARG_RENAMES.get(tool)
    if ren and any(k in args for k in ren):
        args = dict(args)
        for old, new in ren.items():
            if old in args:
                v = args.pop(old)
                args.setdefault(new, v)
        item["args"] = args
    enums = TR.TOOL_ARG_ENUMS.get(tool)
    if enums and any(k in args for k in enums):
        fixed = dict(args)
        for k, allowed in enums.items():
            if k not in fixed or fixed[k] is None:
                continue
            c = _canon_value(fixed[k], allowed)
            if c is None:
                from felpra_trading_mcp.mitigation_log import note
                note("RC9", "recommendation_arg_outside_enum_removed")
                return False
            fixed[k] = c
        item["args"] = args = fixed
    return all(args.get(r) not in (None, "") for r in TR.TOOL_REQUIRED_ARGS.get(tool, ()))


def prune_recommendations(obj: Any, tier: str, depth: int = 0) -> Any:
    """추천 항목(`tool` 키가 있는 dict)·`fallback_tool` 에서 별칭을 새 이름으로, 볼 수 없는 도구는 뺀다."""
    if depth > 40:
        return obj
    if isinstance(obj, list):
        out_l: List[Any] = []
        for x in obj:
            if isinstance(x, dict) and isinstance(x.get("tool"), str):
                x = dict(x)
                _rewrite_alias(x, "tool")
                if not _tool_ref_visible(x["tool"], tier):
                    continue
                if "args" in x and not _fix_recommendation_args(x):
                    continue
            out_l.append(prune_recommendations(x, tier, depth + 1))
        return out_l
    if not isinstance(obj, dict):
        return obj
    out: Dict[str, Any] = {}
    for k, v in obj.items():
        out[k] = prune_recommendations(v, tier, depth + 1)
    if isinstance(out.get("fallback_tool"), str):
        _rewrite_alias(out, "fallback_tool")
        if not _tool_ref_visible(out["fallback_tool"], tier):
            out.pop("fallback_tool", None)
            out.pop("fallback_note", None)
    if isinstance(out.get("tool"), str) and depth == 0:
        _rewrite_alias(out, "tool")
    return out


def shape_for_tier(payload: Any, tier: str, no_upsell: bool = False) -> Any:
    """티어 보기 + (외부 티어만) 추천 정리 + (업셀 금지 호출자만) Pro 안내 제거."""
    out = apply_tier_view(payload, tier, no_upsell=no_upsell)
    if tier != "internal":
        out = prune_recommendations(out, tier)
        if no_upsell:
            out = strip_upsell(out)
    return out


def _has_marker(obj: Any, depth: int = 0) -> bool:
    if depth > 40:
        return False
    if isinstance(obj, dict):
        return TIER_VIEW_KEY in obj or any(_has_marker(v, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_marker(v, depth + 1) for v in obj)
    return False


def merge_protocol_meta(base: Optional[Dict[str, Any]], payload: Any) -> Optional[Dict[str, Any]]:
    """본문 최상위 `_meta`(applied_limits·deprecated)를 결과의 프로토콜 `_meta` 에도 싣는다 — 둘 다 같은 값."""
    pm = payload.get("_meta") if isinstance(payload, dict) else None
    if not isinstance(pm, dict) or not pm:
        return base
    return {**(base or {}), **pm}


def with_annotation_title(tool: Any) -> Any:
    """[2026-11-10] annotations.title 이 비어 있으면 도구 단 title 과 같은 값으로 채운 사본을 돌려준다.

    Anthropic 디렉터리 포털은 목록 이름을 annotations.title 에서 읽는다 — 11-10 MCP 커넥터 제출 2단계가 21개 전부에
    "Missing title annotation. Add annotations.title, a human-readable name for the directory listing." 을 띄웠다
    (데코레이터는 title= 을 도구 단에만 준다). MCP 2025-06-18 은 두 자리 모두 허용하므로 다른 클라이언트에는 같은 이름이
    한 번 더 실릴 뿐이다. 등록된 원본 객체는 건드리지 않는다(model_copy). 이미 annotations.title 이 있으면 그대로.
    """
    title = getattr(tool, "title", None)
    ann = getattr(tool, "annotations", None)
    if not title or ann is None:
        return tool
    if isinstance(ann, dict):
        if ann.get("title"):
            return tool
        new_ann: Any = {**ann, "title": title}
    else:
        if getattr(ann, "title", None):
            return tool
        new_ann = ann.model_copy(update={"title": title})
    return tool.model_copy(update={"annotations": new_ann})


def blocked_tool_error(name: str, required: str, tier: str) -> str:
    from felpra_trading_mcp.resources.resource_response import MCPErrorCode, mcp_error
    body = mcp_error(MCPErrorCode.TIER_BLOCKED, TR.tier_blocked_message("tool", required, tier), tool=name)
    body.update(TR.tier_blocked_data("tool", name, required, tier))
    return _dumps(body)


def unknown_tool_error(name: str) -> str:
    from felpra_trading_mcp.resources.resource_response import MCPErrorCode, MCPErrorAction, mcp_error
    return _dumps(mcp_error(MCPErrorCode.INVALID_PARAMETER, f"Unknown tool: {name}",
                            action=MCPErrorAction.CHECK, action_value="tools/list", tool=name))


# ---------------------------------------------------------------------------
# 미들웨어
# ---------------------------------------------------------------------------
class TierMiddleware(Middleware):  # type: ignore[misc]
    """호출자 티어 기준 목록 필터 · 호출 게이트 · 응답 모양."""

    async def on_list_tools(self, context, call_next):  # type: ignore[no-untyped-def]
        tools = await call_next(context)
        tier = TR.current_caller_tier()
        order = {n: i for i, n in enumerate(TR.visible_tools("internal"))}
        visible = [t for t in tools if TR.tool_visible(getattr(t, "name", ""), tier)]
        # 묶음 순서(core → verify → pro → internal) — 에이전트가 앞에서부터 읽는다. 표에 없는 이름은 뒤로.
        ordered = sorted(visible, key=lambda t: order.get(getattr(t, "name", ""), len(order)))
        return [with_annotation_title(t) for t in ordered]   # 디렉터리 목록 이름(annotations.title) — 함수 docstring

    async def on_list_resources(self, context, call_next):  # type: ignore[no-untyped-def]
        resources = await call_next(context)
        tier = TR.current_caller_tier()
        return [r for r in resources if TR.resource_visible(str(getattr(r, "uri", "")), tier)]

    async def on_list_resource_templates(self, context, call_next):  # type: ignore[no-untyped-def]
        templates = await call_next(context)
        tier = TR.current_caller_tier()
        return [t for t in templates if TR.resource_visible(str(getattr(t, "uri_template", "")), tier)]

    async def on_list_prompts(self, context, call_next):  # type: ignore[no-untyped-def]
        prompts = await call_next(context)
        tier = TR.current_caller_tier()
        return [p for p in prompts if TR.prompt_visible(getattr(p, "name", ""), tier)]

    async def on_get_prompt(self, context, call_next):  # type: ignore[no-untyped-def]
        name = getattr(getattr(context, "message", None), "name", None) or ""
        tier = TR.current_caller_tier()
        if not TR.prompt_visible(name, tier):
            raise PromptError(TR.tier_blocked_message("prompt", TR.PROMPT_TIERS.get(name, "free"), tier))
        return await call_next(context)

    async def on_call_tool(self, context, call_next):  # type: ignore[no-untyped-def]
        name = getattr(getattr(context, "message", None), "name", None) or ""
        tier = TR.current_caller_tier()
        if tier != "internal":
            if not TR.is_classified_tool(name):
                raise ToolError(unknown_tool_error(name))
            ok, need = TR.check_access("tool", name, tier)
            if not ok:
                logger.info("[tier] tool blocked: %s (caller=%s, required=%s)", name, tier, need)
                raise ToolError(blocked_tool_error(name, need, tier))
        result = await call_next(context)
        if getattr(result, "is_error", False):
            return result
        deprecated = None
        if TR.is_alias(name):
            use, args = TR.alias_call(name, getattr(getattr(context, "message", None), "arguments", None))
            deprecated = {"use": use, "args": args}
        sc = getattr(result, "structured_content", None)
        had_structured = sc is not None
        if sc is None:
            blocks = list(getattr(result, "content", None) or [])
            if len(blocks) != 1 or getattr(blocks[0], "type", None) != "text":
                return result
            try:
                sc = json.loads(blocks[0].text)
            except (TypeError, ValueError):
                return result
        if tier == "internal" and not _has_marker(sc) and deprecated is None:
            return result
        try:
            new = shape_for_tier(sc, tier, no_upsell=TR.current_caller_no_upsell())
            if deprecated is not None and isinstance(new, dict):
                # 숨김 별칭 — 어느 이름으로 옮길지(요청서 §3-2). 본문·프로토콜 _meta 둘 다
                new["_meta"] = {**(new.get("_meta") if isinstance(new.get("_meta"), dict) else {}),
                                "deprecated": deprecated}
        except Exception:
            logger.error("[tier] tool 응답 티어 모양 실패 — %s (tier=%s)", name, tier, exc_info=True)
            if tier == "internal":
                return result
            from felpra_trading_mcp.resources.resource_response import MCPErrorCode, mcp_error
            raise ToolError(_dumps(mcp_error(MCPErrorCode.INTERNAL_ERROR,
                                             f"response shaping failed for {name}", tool=name))) from None
        return ToolResult(
            content=[TextContent(type="text", text=_dumps(new))],
            structured_content=new if had_structured else None,
            meta=merge_protocol_meta(getattr(result, "meta", None), new),
        )

    async def on_read_resource(self, context, call_next):  # type: ignore[no-untyped-def]
        uri = str(getattr(getattr(context, "message", None), "uri", "") or "")
        tier = TR.current_caller_tier()
        if tier != "internal":
            if not TR.is_classified_resource(uri):
                raise ResourceError(f"Unknown resource: {uri}")
            ok, need = TR.check_access("resource", uri, tier)
            if not ok:
                logger.info("[tier] resource blocked: %s (caller=%s, required=%s)", uri, tier, need)
                raise ResourceError(_dumps({**TR.tier_blocked_data("resource", uri, need, tier),
                                            "error": True,
                                            "reason": TR.tier_blocked_message("resource", need, tier)}))
        result = await call_next(context)
        contents = list(getattr(result, "contents", None) or [])
        new_contents = []
        changed = False
        no_upsell = TR.current_caller_no_upsell()
        for c in contents:
            text = getattr(c, "content", None)
            if not isinstance(text, str) or (tier == "internal" and TIER_VIEW_KEY not in text):
                new_contents.append(c)
                continue
            try:
                data = json.loads(text)
            except ValueError:
                new_contents.append(c)
                continue
            try:
                data = shape_for_tier(data, tier, no_upsell=no_upsell)
            except Exception:
                logger.error("[tier] resource 응답 티어 모양 실패 — %s (tier=%s)", uri, tier, exc_info=True)
                if tier == "internal":
                    new_contents.append(c)
                    continue
                raise ResourceError(f"response shaping failed for {uri}") from None
            new_contents.append(ResourceContent(_dumps(data), mime_type=getattr(c, "mime_type", None),
                                                meta=getattr(c, "meta", None)))
            changed = True
        if not changed:
            return result
        meta = getattr(result, "meta", None)
        for c in new_contents:
            try:
                meta = merge_protocol_meta(meta, json.loads(getattr(c, "content", "") or "null"))
            except (TypeError, ValueError):
                pass
        return ResourceResult(contents=new_contents, meta=meta)


def install(server) -> bool:
    """서버에 티어 미들웨어를 건다 — 경계 변환 미들웨어보다 뒤에(안쪽) 부를 것."""
    if not _AVAILABLE:
        logger.warning("[tier] fastmcp middleware 미지원 — 목록 필터·티어 보기 미설치(HTTP 게이트만 동작)")
        return False
    try:
        server.add_middleware(TierMiddleware())
        logger.info("  [OK] tier 미들웨어 등록 (목록 필터 · 호출 게이트 · 티어 보기)")
        return True
    except Exception:
        logger.error("[tier] 미들웨어 등록 실패", exc_info=True)
        return False
