# -*- coding: utf-8 -*-
"""공개 원점(호스트) 인식 — FELPRA 도메인 전환 병행 운영 (2026-11-27).

배경: 브랜드를 OneQAZ → FELPRA 로 옮기며 `api.felpra.ai` 를 새 정식 주소로 올리고 `api.oneqaz.com` 은
기존 MCP 클라이언트·커넥터를 위해 당분간 함께 살린다(같은 터널 · 같은 8010 프로세스).
OAuth 인가 서버 메타데이터(issuer)와 보호 리소스 메타데이터(resource)는 클라이언트가 **연결한 주소와
정확히 같아야** 한다(RFC 8414 §3.3 · RFC 9728 §3.3) — 값 하나로 고정하면 두 번째 주소의 OAuth 연결이 깨진다.

그래서 요청의 Host 가 허용 목록(`OAUTH_PUBLIC_HOSTS`)에 있을 때만 그 호스트를 이 요청의 공개 원점으로 쓴다.
목록 밖 Host(내부 호출 `localhost:8010`·`auto_trader_public:8010` 등)는 종전대로 환경변수 기본값
(`OAUTH_ISSUER`)을 쓴다 — Host 헤더를 그대로 믿지 않는다(호스트 헤더 주입으로 issuer 를 바꾸지 못하게).

토큰 검증은 resource 를 보지 않으므로(`auth_principal.resolve_oauth_token`) 어느 주소에서 받은 토큰이든
두 주소에서 모두 유효하다.
"""
from __future__ import annotations

import contextvars
import os
from typing import List, Optional

_DEFAULT_HOSTS = "api.felpra.ai,api.oneqaz.com"

_current_host: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("oauth_public_host", default=None)


def public_hosts() -> List[str]:
    raw = os.getenv("OAUTH_PUBLIC_HOSTS", _DEFAULT_HOSTS)
    return [h.strip().lower() for h in raw.split(",") if h.strip()]


def current_public_host() -> Optional[str]:
    """이 요청이 허용 목록의 공개 호스트로 들어왔으면 그 호스트, 아니면 None."""
    return _current_host.get()


def _host_of(scope) -> Optional[str]:
    for k, v in scope.get("headers") or ():
        if k == b"host":
            host = v.decode("latin-1").strip().lower()
            # 포트 제거(IPv6 리터럴은 허용 목록에 없으므로 고려 불요)
            return host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return None


class PublicOriginMiddleware:
    """요청 Host 가 허용 목록에 있으면 contextvar 에 기록한다. 순수 ASGI — 본문·응답을 건드리지 않는다."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        host = _host_of(scope)
        token = _current_host.set(host if host and host in public_hosts() else None)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_host.reset(token)
