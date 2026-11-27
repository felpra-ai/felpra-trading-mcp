# -*- coding: utf-8 -*-
"""
MCP 응답 본문 수집 — 재현 로깅 2단계 (2026-11-04, 결정 D1~D4 사용자 확정)
==========================================================================
외부 호출자가 받은 응답을 나중에 그대로 다시 보기 위해 본문을 `mcp_analytics.mcp_response_bodies` 에
내용 주소(sha256)로 남긴다. 소비자 = 사람(운영자 디버깅·카나리 후속). **엔진·학습·RAG 로 읽어 들이지 않는다**
(금지항목 7 — tests/validation/test_mcp_response_capture.py 가 이 표를 읽는 코드를 기준선으로 고정한다).

흐름 (요청 경로는 바이트를 넘기기만 한다 — 파싱·정규화·해시·쓰기는 mcps/analytics.py 기록 스레드):
  1. tools/call 은 가장 바깥 EnvelopeErrorMiddleware 가 `stash_call_mask()` 로 가릴 인자 값을 scope 에 맡긴다
     (메모리에만 — 어디에도 쓰지 않는다). 계산에 실패하면 그 호출의 본문은 남기지 않는다(가리지 못한 본문 저장 금지).
  2. HTTP 층(mcps/server.py RateLimitMiddleware)이 클라이언트가 실제로 받은 바이트를 log_request 에 넘긴다.
  3. 기록 스레드가 `normalize_body()` → upsert → 요청 행 `response_sha`.

정규화: JSON-RPC `id`·`jsonrpc` 제외, 응답마다 바뀌는 칸은 compliance `unstamp_for_hash` 가 뺀다(`_stamp` 와 짝).
  content[].text / contents[].text 의 JSON 은 풀어서 같은 규칙을 적용하고, structuredContent 와 같으면
  `{"text_ref": "structuredContent"}` 로 줄인다(같은 내용 두 벌 저장 방지). 해시 = 정렬 키·공백 없는 UTF-8 JSON.
가림(D3): 허용 목록(mcps/server.py `_ARGS_WHITELIST`) 밖 문자열 인자 중 inputSchema 가 enum 이 아닌 것(자유 입력)과
  허용 목록 안이라도 60자(원장 요약 상한)를 넘는 값을, 본문 어디에 되돌아와도 `[arg:<name> len=N]` 으로 바꾼다.
  스키마에 없는 인자 이름은 `[arg:? len=N]`. enum 값은 가리지 않는다 — 가리면 본문의 정상 문자열이 깨진다.

스위치 `MCP_RESPONSE_CAPTURE` 기본 off — 처리방침 고지 게시 뒤 on(D4). 저장 대상 external + self(D1).
보존 external 90일 · self 30일(D2) — body 를 NULL 로, 행·해시는 남긴다(기록 스레드 6시간마다).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("MarketMCP")

ENV = "MCP_RESPONSE_CAPTURE"
CAPTURE_CLASSES = ("external", "self")                 # D1 — crawler·내부 주체는 저장하지 않는다
RETENTION_DAYS = {"external": 90, "self": 30}          # D2 — last_seen 기준, 둘 다 지나야 body NULL
PURGE_EVERY_SEC = 6 * 3600
MAX_BODY_BYTES = int(os.getenv("MCP_RESPONSE_CAPTURE_MAX_BYTES", str(2 * 1024 * 1024)))
# 기록 대기 중인 본문 바이트 상한 — tools/list 143KB × 큐 10,000 = 최악 1.4GB 를 막는다. 넘치면 본문만 버리고 센다.
QUEUE_BYTES_MAX = int(os.getenv("MCP_RESPONSE_CAPTURE_QUEUE_BYTES", str(64 * 1024 * 1024)))
MASK_SUBSTR_MIN = 4        # 이보다 짧은 값은 문자열 전체가 같을 때만 가린다(부분 치환이 본문을 망가뜨린다)
WHITELIST_VALUE_MAX = 60   # 원장 args_summary 값 상한(mcps/server.py `_summarize_args`) — 넘는 부분은 고지 밖이다
MASK_KEY = "capture_mask"
_ON = ("1", "on", "true", "yes")


def capture_enabled() -> bool:
    return os.getenv(ENV, "off").strip().lower() in _ON


def should_capture(traffic_class: Optional[str]) -> bool:
    return traffic_class in CAPTURE_CLASSES and capture_enabled()


# ─── 가림 대상 (FastMCP 층 — tool 의 inputSchema 로 enum 을 가른다) ─────────────────

_ENUM_CACHE: Dict[str, Tuple[frozenset, frozenset]] = {}   # tool → (스키마 인자 이름, enum 인자 이름)


def _is_enum(schema: Any, defs: Dict[str, Any], depth: int = 0) -> bool:
    if not isinstance(schema, dict) or depth > 4:
        return False
    if "enum" in schema or "const" in schema:
        return True
    ref = schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        return _is_enum(defs.get(ref.rsplit("/", 1)[-1]), defs, depth + 1)
    if schema.get("type") == "array":
        return _is_enum(schema.get("items"), defs, depth + 1)
    alts = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(alts, list):
        rest = [a for a in alts if not (isinstance(a, dict) and a.get("type") == "null")]
        return bool(rest) and all(_is_enum(a, defs, depth + 1) for a in rest)
    return False


def schema_param_sets(parameters: Any) -> Tuple[frozenset, frozenset]:
    """inputSchema → (인자 이름 전체, enum 인자 이름)."""
    if not isinstance(parameters, dict):
        return frozenset(), frozenset()
    props = parameters.get("properties") or {}
    defs = parameters.get("$defs") or {}
    return frozenset(props), frozenset(k for k, s in props.items() if _is_enum(s, defs))


def mask_items(arguments: Any, whitelist: Any, known: Optional[frozenset],
               enums: frozenset) -> List[Tuple[str, str]]:
    """가릴 (표시 이름, 원문 값) 목록. known=None = 스키마를 못 찾음(문자열 값 전부 가린다)."""
    if not isinstance(arguments, dict):
        return []
    out: List[Tuple[str, str]] = []
    for k, v in arguments.items():
        key = str(k)
        values = [v] if isinstance(v, str) else [x for x in v if isinstance(x, str)] if isinstance(v, list) else []
        values = [x for x in values if x.strip()]
        if not values:
            continue
        if key in whitelist:
            out.extend((key, x) for x in values if len(x) > WHITELIST_VALUE_MAX)
            continue
        if known is not None and key in enums:
            continue
        label = key if (known is not None and key in known) else "?"
        out.extend((label, x) for x in values)
        if known is not None and key not in known and key.strip():
            out.append(("?", key))         # 스키마에 없는 인자 이름 자체도 호출자가 보낸 문자열이다
    return out


def _scope_obs() -> Optional[dict]:
    try:
        from fastmcp.server.dependencies import get_http_request
        req = get_http_request()
    except Exception:  # HTTP 컨텍스트 없음(테스트·내부 직접 호출) — 수집 대상이 아니다 (명시적 사유)
        return None
    if req is None:
        return None
    return req.scope.setdefault("state", {}).setdefault("mcp_envelope_obs", {})


async def stash_call_mask(context: Any) -> None:
    """tools/call 의 가릴 인자 값을 HTTP scope 에 맡긴다. 스위치 off 면 아무것도 하지 않는다.

    실패하면 MASK_KEY 를 남기지 않는다 — HTTP 층은 MASK_KEY 가 없는 tool 응답의 본문을 저장하지 않는다.
    """
    if not capture_enabled():
        return
    obs = _scope_obs()
    if obs is None:
        return
    try:
        from felpra_trading_mcp.server import _ARGS_WHITELIST
        msg = getattr(context, "message", None)
        name = str(getattr(msg, "name", None) or "")
        args = getattr(msg, "arguments", None) or {}
        sets = _ENUM_CACHE.get(name)
        if sets is None:
            server = getattr(getattr(context, "fastmcp_context", None), "fastmcp", None)
            tool = await server.get_tool(name) if server is not None and name else None
            params = getattr(tool, "parameters", None)
            if isinstance(params, dict):
                sets = schema_param_sets(params)
                _ENUM_CACHE[name] = sets
        known, enums = sets if sets is not None else (None, frozenset())
        obs[MASK_KEY] = mask_items(args, _ARGS_WHITELIST, known, enums)
    except Exception:
        obs.pop(MASK_KEY, None)
        logger.error("[replay] 본문 가림 대상 계산 실패 — 이 호출의 본문은 남기지 않는다", exc_info=True)


# ─── 정규화·해시 (기록 스레드) ─────────────────────────────────────────────

def _norm_block(block: Any, structured: Any) -> Any:
    from felpra_trading_mcp.compliance_middleware import unstamp_for_hash
    if not isinstance(block, dict) or not isinstance(block.get("text"), str):
        return block
    try:
        obj = json.loads(block["text"])
    except ValueError:
        return block
    if not isinstance(obj, (dict, list)):
        return block
    obj = unstamp_for_hash(obj)
    out = {k: v for k, v in block.items() if k != "text"}
    if structured is not None and obj == structured:
        out["text_ref"] = "structuredContent"
    else:
        out["text_json"] = obj
    return out


def _norm_result(res: Any) -> Any:
    from felpra_trading_mcp.compliance_middleware import unstamp_for_hash
    if not isinstance(res, dict):
        return res
    out = dict(res)
    structured = None
    if isinstance(out.get("structuredContent"), dict):
        structured = out["structuredContent"] = unstamp_for_hash(out["structuredContent"])
    for key in ("content", "contents"):
        if isinstance(out.get(key), list):
            out[key] = [_norm_block(b, structured) for b in out[key]]
    return out


def _clean(s: str) -> str:
    """jsonb 가 거부하는 NUL·짝 없는 서로게이트를 바꾼다(한 본문이 묶음 tx 를 깨지 않게)."""
    if "\x00" in s:
        s = s.replace("\x00", "�")
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        s = s.encode("utf-8", "replace").decode("utf-8")
    return s


def _mask_str(s: str, plan: List[Tuple[str, str, str]]) -> str:
    s = _clean(s)
    for _label, value, token in plan:
        if s == value:
            return token
    for _label, value, token in plan:
        if len(value) >= MASK_SUBSTR_MIN and value in s:
            s = s.replace(value, token)
    return s


def _mask(obj: Any, plan: List[Tuple[str, str, str]]) -> Any:
    if isinstance(obj, str):
        return _mask_str(obj, plan)
    if isinstance(obj, dict):
        return {_mask_str(str(k), plan): _mask(v, plan) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask(v, plan) for v in obj]
    return obj


def _last_message(body: bytes) -> Any:
    text = body.decode("utf-8", "replace").strip() if body else ""
    if text.startswith(("event:", "data:")):
        frames = [ln[5:].strip() for ln in text.splitlines() if ln.startswith("data:")]
        text = frames[-1] if frames else ""
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def restore_view(norm: Any) -> Any:
    """[3단계 재생 화면] 정규화본 → 읽기용 펼침. `text_ref`·`text_json` 블록을 다시 `text`(JSON 문자열)로 되돌린다.

    정규화가 뺀 칸(request_id·served_at/timestamp·meta.served_at·JSON-RPC id)과 가린 값은 되살리지 않는다 —
    request_id 는 요청 행에 있고, 가린 값은 원래 저장하지 않았다. 원본을 건드리지 않는다.
    """
    if not isinstance(norm, dict) or not isinstance(norm.get("result"), dict):
        return norm
    res = dict(norm["result"])
    structured = res.get("structuredContent")
    for key in ("content", "contents"):
        blocks = res.get(key)
        if not isinstance(blocks, list):
            continue
        out = []
        for b in blocks:
            if isinstance(b, dict) and b.get("text_ref") == "structuredContent":
                b = {**{k: v for k, v in b.items() if k != "text_ref"},
                     "text": json.dumps(structured, ensure_ascii=False)}
            elif isinstance(b, dict) and "text_json" in b:
                b = {**{k: v for k, v in b.items() if k != "text_json"},
                     "text": json.dumps(b["text_json"], ensure_ascii=False)}
            out.append(b)
        res[key] = out
    return {**norm, "result": res}


def normalize_body(body: bytes, mask: Optional[List[Tuple[str, str]]]) -> Optional[Tuple[str, str]]:
    """응답 바이트 → (sha256 hex, 정규화 JSON 텍스트). JSON-RPC 응답(result/error)이 아니면 None."""
    msg = _last_message(body)
    if not isinstance(msg, dict):
        return None
    if "result" in msg:
        norm: Dict[str, Any] = {"result": _norm_result(msg["result"])}
    elif "error" in msg:
        norm = {"error": msg["error"]}
    else:
        return None
    plan = sorted(((str(lbl), str(val), f"[arg:{lbl} len={len(val)}]") for lbl, val in (mask or []) if val),
                  key=lambda t: -len(t[1]))
    norm = _mask(norm, plan)
    text = json.dumps(norm, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest(), text
