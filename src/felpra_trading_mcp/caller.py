# -*- coding: utf-8 -*-
"""[2026-10-18] MCP 호출 주체 판별의 단일 소스 — 내부(대시보드·YouTube·맥미니) vs 외부(인터넷).

첫접촉 Phase 2 D1(b): 결론성 필드 변환은 **외부 주체에게만** 적용한다(내부 소비자 = `api/mcp_client.py`·
`llm_factory/utils/mcp_client.py` 가 같은 8010 서버를 쓰며 raw 필드를 읽는다 — 첫접촉 진단 §1-5).
토큰을 새로 두지 않고 `server.py` RateLimitMiddleware 와 **같은 규칙**을 쓴다:
  IP = `cf-connecting-ip` → `x-forwarded-for` 첫 값 → 소켓 peer. 루프백 또는 `MCP_TRUSTED_IP_PREFIXES`(compose "172.20.")
  이면 내부. 인터넷 진입점은 cloudflared 터널 하나뿐이고 터널은 `cf-connecting-ip` 를 덮어쓰므로 외부가 내부로
  위장할 수 없다(CLAUDE.md 규칙 8). HTTP 요청이 없으면(stdio·메모리 클라이언트·테스트) **외부**(fail-closed).

⚠️ resource·tool 결과는 내부·외부가 캐시를 공유한다 — 이 판별은 **캐시 뒤, 요청마다** 불러야 한다.
   외부 전용 제거는 가능하면 응답 dict 에 `"_external": {"키": None}` 표식을 다는 쪽을 권한다
   (`mcps.compliance.convert_for_caller` 가 외부에만 적용하고 내부에는 표식만 떼어낸다).
"""
from __future__ import annotations

import os

_LOOPBACK = ("127.0.0.1", "::1", "local")


def rate_key_for_ip(ip: str) -> str:
    """[2026-11-15 표면 강화 1단계] 한도 키용 IP 정규화 — IPv4 는 주소 그대로, IPv6 는 /64 네트워크 하나로 묶는다.

    종전 키는 헤더 문자열 그대로라 IPv6 는 /128 단위였다 — /64 하나를 가진 사용자가 주소만 바꿔 무료 한도를
    매번 새로 받았고, 같은 주소의 표기 차이(`2001:DB8::1`·`2001:db8:0:0::1`)도 서로 다른 버킷이었다(Phase 0 D6).
    IPv4-mapped IPv6(`::ffff:a.b.c.d`)는 IPv4 로 본다. 해석 불가(`local` 등)는 원문 그대로 — 판별 규칙은 바꾸지 않는다.
    원장 `ip` 칸에는 쓰지 않는다(한도 키 전용).
    """
    import ipaddress
    s = (ip or "").strip()
    try:
        addr = ipaddress.ip_address(s.split("%", 1)[0])
    except ValueError:
        return s
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.IPv6Network((addr, 64), strict=False))
    return str(addr)


def is_internal_caller() -> bool:
    """현재 MCP 요청의 주체가 내부(루프백·신뢰 대역)인가. 판별 불가 = False(외부)."""
    try:
        from fastmcp.server.dependencies import get_http_request
        req = get_http_request()
    except Exception:
        return False
    if req is None:
        return False
    try:
        h = req.headers
        ip = (h.get("cf-connecting-ip")
              or (h.get("x-forwarded-for") or "").split(",")[0].strip()
              or (req.client.host if req.client else "local"))
    except Exception:
        return False
    if ip in _LOOPBACK:
        return True
    prefixes = os.getenv("MCP_TRUSTED_IP_PREFIXES", "")
    return any(p and ip.startswith(p) for p in (x.strip() for x in prefixes.split(",")))
