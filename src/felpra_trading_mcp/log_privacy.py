# -*- coding: utf-8 -*-
"""로그용 IP 가림 (2026-11-10 — 진단 diag_mcp_log_retention_vs_directory_terms_2026_11_10 §6 Q6, 사용자 결정).

서버 로그(`mcp_server.log` · 컨테이너 표준 출력)는 원장과 달리 보존기한 처리가 없다 — 그래서 로그에는 원 IP 를
남기지 않는다. 남용 조사에 원 IP 가 필요하면 원장(`mcp_analytics.mcp_requests`, 90일)을 본다.

- IPv4 → 끝 마디만 가린다(`203.0.113.x` = /24) — 같은 대역의 반복은 로그에서 여전히 보인다.
- IPv6 → 앞 세 묶음만(`2001:db8:abcd::x` = /48).
- IP 가 아닌 값(`local`·`unknown` 같은 내부 표지)은 그대로, 형식 밖 문자열은 `?` — 원문을 흘리지 않는다.
"""

from __future__ import annotations

import ipaddress
from typing import Optional

_TOKENS = ("local", "unknown", "-")


def mask_ip(ip: Optional[str]) -> str:
    """로그에 찍을 IP. 원 IP 는 반환하지 않는다."""
    if ip is None or ip == "":
        return "-"
    s = str(ip).strip()
    if s in _TOKENS:
        return s
    addr = _parse_ip_or_net(s)
    if addr is None:
        return "?"
    if addr.version == 4:
        a, b, c, _ = str(addr).split(".")
        return f"{a}.{b}.{c}.x"
    head = addr.exploded.split(":")[:3]
    return ":".join(h.lstrip("0") or "0" for h in head) + "::x"


def is_ip(value: Optional[str]) -> bool:
    """레이트리밋 식별자(IP · IPv6 /64 네트워크 · `acct:…` · `key:…`) 중 IP 계열인지."""
    if not value:
        return False
    return _parse_ip_or_net(str(value).strip()) is not None


def _parse_ip_or_net(s: str):
    """주소 또는 [2026-11-15] 한도 키의 IPv6 /64 네트워크 표기(`2001:db8::/64`) → 주소 객체. 아니면 None.
    네트워크 표기도 가려야 한다 — 그대로 두면 한도 로그에 /64 접두사가 원문으로 남는다."""
    try:
        return ipaddress.ip_address(s)
    except ValueError:
        pass
    if "/" in s:
        try:
            return ipaddress.ip_network(s, strict=False).network_address
        except ValueError:
            return None
    return None
