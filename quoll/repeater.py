"""Repeater — resend a (possibly modified) request and capture the response."""
from __future__ import annotations

import asyncio
import base64
import time

from .history import History
from .models import Flow, Request, Response
from .proxy import QuollProxy


class Repeater:
    def __init__(self, proxy: QuollProxy, history: History):
        self.proxy = proxy
        self.history = history

    def _coerce_body(self, spec) -> bytes:
        if spec is None:
            return b""
        if isinstance(spec, dict):
            if spec.get("encoding") == "base64":
                return base64.b64decode(spec.get("text", ""))
            return spec.get("text", "").encode("utf-8")
        if isinstance(spec, (bytes, bytearray)):
            return bytes(spec)
        return str(spec).encode("utf-8")

    async def send(
        self,
        method: str,
        url: str | None = None,
        scheme: str | None = None,
        host: str | None = None,
        port: int | None = None,
        path: str | None = None,
        headers: list | None = None,
        body=None,
        source: str = "repeater",
    ) -> Flow:
        """Build a request from either a full URL or discrete parts, send, record."""
        if url:
            from urllib.parse import urlsplit
            p = urlsplit(url)
            scheme = p.scheme or "http"
            host = p.hostname
            port = p.port or (443 if scheme == "https" else 80)
            path = (p.path or "/") + (f"?{p.query}" if p.query else "")

        if not host:
            raise ValueError("host or url required")

        req = Request(
            method=method.upper(),
            scheme=scheme or "https",
            host=host,
            port=int(port or (443 if (scheme or "https") == "https" else 80)),
            path=path or "/",
            headers=[tuple(h) for h in (headers or [])],
            body=self._coerce_body(body),
        )
        if req.header("host") is None:
            default = (req.scheme == "https" and req.port == 443) or (
                req.scheme == "http" and req.port == 80)
            req.headers.insert(0, ("Host", req.host if default else f"{req.host}:{req.port}"))

        return await self.send_built(req, source)

    async def send_built(self, req: Request, source: str = "repeater") -> Flow:
        flow = Flow(client=source, request=req, source=source)
        self.history.record(flow)
        t0 = time.time()
        try:
            flow.response = await self.proxy._relay_upstream(req)
            flow.state = "completed"
        except Exception as exc:
            flow.state = "error"
            flow.error = f"{type(exc).__name__}: {exc}"
        flow.duration_ms = (time.time() - t0) * 1000
        await self.history.notify(flow)
        return flow

    async def resend(self, flow_id: int, overrides: dict | None = None) -> Flow:
        """Clone an existing flow's request, apply overrides, and resend."""
        base = self.history.get(flow_id)
        if not base or not base.request:
            raise ValueError(f"flow {flow_id} not found")
        r = base.request
        overrides = overrides or {}
        return await self.send(
            method=overrides.get("method", r.method),
            scheme=overrides.get("scheme", r.scheme),
            host=overrides.get("host", r.host),
            port=overrides.get("port", r.port),
            path=overrides.get("path", r.path),
            headers=overrides.get("headers", r.headers),
            body=overrides.get("body", r.body),
        )
