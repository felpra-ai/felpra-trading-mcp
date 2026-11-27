# -*- coding: utf-8 -*-
"""[2026-10-18] MCP 경계 변환 미들웨어 — 첫접촉 Phase 2 Stage 1-a (D1(b) · CF2 · CF3).

## 무엇을 하나

tool 호출(`on_call_tool`)과 resource 읽기(`on_read_resource`) 결과를 **캐시 뒤, 요청마다** 한 번 거친다.
- **외부 주체**: `mcps.compliance.convert_for_caller(internal=False)` — 결론성 키(action·목표가·Strong 방향·
  처방 키) 제거, `bias` 추가, `strong_signals` 개명, `_external` 오버라이드 적용, `_llm_summary` 를 결정론
  ai_summary 로, LLM 경로 치환, 산문 검출(로그·카운터만).
- **내부 주체**(대시보드 api · YouTube llm_factory · 맥미니 LAN): 원 데이터 그대로(`_external` 표식만 제거).
- 공통: 최상위 `request_id`·`timestamp` 를 응답마다 새로 찍는다 — envelope 를 통째로 캐시하는 tool·resource 가
  캐시 hit 때 과거 값을 재사용하던 결함(첫접촉 진단 §2-3) 수리.

## 왜 미들웨어인가 (캐시 뒤)

daily_brief·positions·trade_history·global/summary 등은 wrap 된 envelope 를 통째로 캐시하고, 그 캐시는 내부·외부
주체가 공유한다. wrap 단계에서 바꾸면 캐시가 한쪽 모양으로 굳는다 → 반드시 반환 직전에 주체별로 바꾼다.

## 내부 주체 판별 (D1(b) — 토큰 대신 기존 판정 재사용, compose 무변경)

`server.py` RateLimitMiddleware 와 같은 규칙: `cf-connecting-ip` → `x-forwarded-for` 첫 값 → 소켓 peer 순으로 IP 를
정하고, 루프백 또는 `MCP_TRUSTED_IP_PREFIXES`(compose "172.20.") 면 내부. 인터넷 진입점은 cloudflared 터널 하나뿐이고
터널은 `cf-connecting-ip` 를 항상 덮어쓰므로 외부에서 내부로 위장할 수 없다(CLAUDE.md 규칙 8).
HTTP 요청이 없는 경우(stdio·메모리 클라이언트·테스트)는 **외부**로 본다 — fail-closed.

## 실패 처리

변환 자체가 예외를 내면: 내부 주체는 원본을 돌려주고(동작 불변), **외부 주체는 원본을 내보내지 않는다** —
tool 은 `ToolError`(envelope), resource 는 에러 envelope 본문. 결론성 필드가 새는 것보다 실패가 낫다(fail-closed).
"""
from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger("MarketMCP")

try:
    from fastmcp.server.middleware import Middleware
    from fastmcp.exceptions import ToolError
    from fastmcp.tools.base import ToolResult
    from fastmcp.resources.base import ResourceContent, ResourceResult
    from mcp.types import TextContent
    _AVAILABLE = True
except ImportError:  # pragma: no cover — fastmcp 2.x 롤백 경로(mcp_in_public)에서는 미들웨어 없이 기동
    Middleware = object  # type: ignore[assignment,misc]
    _AVAILABLE = False

from felpra_trading_mcp.compliance import convert_for_caller
from felpra_trading_mcp.resources.resource_response import (
    MCPErrorCode,
    _new_request_id,
    _utc_now_iso,
    mcp_error,
    record_response_request_id,
)

from felpra_trading_mcp.caller import is_internal_caller as caller_is_internal  # 판별 규칙 단일 소스


def _stamp(payload: Any) -> Any:
    """최상위 request_id·응답 시각을 응답마다 새로(캐시 hit 재사용 수리).

    평면 envelope(`wrap_flat`)처럼 `served_at` 이 있으면 `timestamp` 는 데이터 시각이므로 건드리지 않고
    `served_at` 만 갱신한다.
    """
    if isinstance(payload, dict) and "request_id" in payload:
        now = _utc_now_iso()
        if "served_at" in payload:
            payload["request_id"] = _new_request_id()
            payload["served_at"] = now
        elif "timestamp" in payload:
            payload["request_id"] = _new_request_id()
            payload["timestamp"] = now
        # [2026-10-28 첫접촉 1-b] 공통 meta 의 served_at 을 같은 값으로(외부 응답 — mcps/response_meta.py)
        meta = payload.get("meta")
        if isinstance(meta, dict) and "served_at" in meta and "data_type" in meta:
            meta["served_at"] = now
        # [2026-11-03 재현 로깅 1단계] 나가는 값 그대로 원장에 — 사용자가 보내준 id 로 호출을 찾는다
        record_response_request_id(payload)
    return payload


def unstamp_for_hash(payload: Any) -> Any:
    """[2026-11-04 재현 로깅 2단계] `_stamp` 가 응답마다 새로 찍는 칸을 뺀 사본 — 응답 본문 내용 주소(sha256)용.

    🔑 `_stamp` 와 짝이다 — 그쪽에서 새로 찍는 칸을 늘리면 여기서도 빼야 한다. 어긋나면 같은 응답이 매번 다른
    해시로 쪼개져 본문 원장이 호출 수만큼 불어난다(tests/validation/test_mcp_response_capture.py 가 묶는다).
    뺀 값은 요청 행(request_id·ts)에 있다. 원본은 건드리지 않는다.
    """
    if not (isinstance(payload, dict) and "request_id" in payload):
        return payload
    out = dict(payload)
    out.pop("request_id", None)
    if "served_at" in out:
        out.pop("served_at")
    elif "timestamp" in out:
        out.pop("timestamp")
    meta = out.get("meta")
    if isinstance(meta, dict) and "served_at" in meta and "data_type" in meta:
        meta = dict(meta)
        meta.pop("served_at")
        out["meta"] = meta
    return out


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def with_output_nature(tool: Any) -> Any:
    """[2026-10-28 첫접촉 1-b 항목 8] description 3단(Purpose / When to call / Output nature)의 세 번째 줄.

    문장은 분류표(`compliance.SOURCE_DATA_TYPES`)의 data_type 으로 `compliance.OUTPUT_NATURE` 에서 가져온다 — 응답
    `meta.interpretation` 과 같은 문장이다. docstring 에 이미 'Output nature:' 가 있으면 그대로 둔다.
    """
    from felpra_trading_mcp.compliance import OUTPUT_NATURE, data_type_of
    desc = getattr(tool, "description", None) or ""
    if "Output nature:" in desc:
        return tool
    line = OUTPUT_NATURE.get(data_type_of(getattr(tool, "name", "")) or "")
    if not line:
        return tool
    try:
        return tool.model_copy(update={"description": desc.rstrip() + "\nOutput nature: " + line})
    except Exception:
        logger.error("[compliance] Output nature 추가 실패 — %s", getattr(tool, "name", "?"), exc_info=True)
        return tool


class ComplianceMiddleware(Middleware):  # type: ignore[misc]
    """외부 주체 응답의 결론성 출력 변환 + 응답별 식별자 갱신."""

    async def on_list_tools(self, context, call_next):  # type: ignore[no-untyped-def]
        tools = await call_next(context)
        return [with_output_nature(t) for t in tools]

    async def on_call_tool(self, context, call_next):  # type: ignore[no-untyped-def]
        result = await call_next(context)
        if getattr(result, "is_error", False):
            return result
        name = getattr(getattr(context, "message", None), "name", None) or "unknown"
        internal = caller_is_internal()
        # [2026-11-02 노출 표면 P2] 통합 도구의 보기 인자·숨김 별칭 → 응답 모양이 같은 종전 도구 이름으로 규칙을 고른다
        from felpra_trading_mcp.tier_registry import compliance_source
        name = compliance_source(name, getattr(getattr(context, "message", None), "arguments", None), internal)
        sc = getattr(result, "structured_content", None)
        if sc is None:
            # 출력 스키마 없는 tool — content 의 JSON 텍스트를 변환한다(텍스트가 JSON 이 아니면 그대로).
            blocks = list(getattr(result, "content", None) or [])
            if len(blocks) != 1 or getattr(blocks[0], "type", None) != "text":
                return result
            try:
                sc = json.loads(blocks[0].text)
            except (TypeError, ValueError):
                return result
            had_structured = False
        else:
            had_structured = True
        try:
            new = _stamp(convert_for_caller(sc, internal=internal, source=name))
        except Exception:
            logger.error("[compliance] tool 응답 변환 실패 — %s (internal=%s)", name, internal, exc_info=True)
            if internal:
                return result
            raise ToolError(_dumps(mcp_error(MCPErrorCode.INTERNAL_ERROR,
                                             f"response conversion failed for {name}", tool=name))) from None
        return ToolResult(
            content=[TextContent(type="text", text=_dumps(new))],
            structured_content=new if had_structured else None,
            meta=getattr(result, "meta", None),
        )

    async def on_read_resource(self, context, call_next):  # type: ignore[no-untyped-def]
        result = await call_next(context)
        uri = str(getattr(getattr(context, "message", None), "uri", "") or "")
        internal = caller_is_internal()
        contents = list(getattr(result, "contents", None) or [])
        new_contents = []
        changed = False
        for c in contents:
            text = getattr(c, "content", None)
            if not isinstance(text, str):
                new_contents.append(c)
                continue
            try:
                data = json.loads(text)
            except ValueError:
                new_contents.append(c)
                continue
            try:
                data = _stamp(convert_for_caller(data, internal=internal, source=uri))
            except Exception:
                logger.error("[compliance] resource 응답 변환 실패 — %s (internal=%s)", uri, internal, exc_info=True)
                if internal:
                    new_contents.append(c)
                    continue
                data = mcp_error(MCPErrorCode.INTERNAL_ERROR, f"response conversion failed for {uri}")
            new_contents.append(ResourceContent(_dumps(data), mime_type=getattr(c, "mime_type", None),
                                                meta=getattr(c, "meta", None)))
            changed = True
        if not changed:
            return result
        return ResourceResult(contents=new_contents, meta=getattr(result, "meta", None))


def install(server) -> bool:
    """서버에 변환 미들웨어를 건다. fastmcp 미지원(롤백 2.x)이면 경고만 — 기동은 막지 않는다."""
    if not _AVAILABLE:
        logger.warning("[compliance] fastmcp middleware 미지원 — 경계 변환 미설치(외부 응답에 결론성 필드가 남는다)")
        return False
    try:
        server.add_middleware(ComplianceMiddleware())
        logger.info("  [OK] compliance 경계 변환 미들웨어 등록 (D1(b) 외부 주체 변환)")
        return True
    except Exception:
        logger.error("[compliance] 미들웨어 등록 실패", exc_info=True)
        return False
