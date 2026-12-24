"""Data model for intercepted traffic (flows)."""
from __future__ import annotations

import base64
import itertools
import time
from dataclasses import dataclass, field, asdict
from typing import Optional

_counter = itertools.count(1)
_MAX_INLINE_BODY = 2_000_000  # bytes shown inline in the API/UI


def number_after(last: int):
    """Give new flows numbers above the saved ones, so old references stay right."""
    global _counter
    _counter = itertools.count(max(last + 1, next(_counter)))


def _decode_preview(body: bytes) -> dict:
    """Return a JSON-safe representation of a body (text if decodable, else b64)."""
    truncated = len(body) > _MAX_INLINE_BODY
    chunk = body[:_MAX_INLINE_BODY]
    try:
        text = chunk.decode("utf-8")
        return {"encoding": "utf-8", "text": text, "size": len(body), "truncated": truncated}
    except UnicodeDecodeError:
        return {
            "encoding": "base64",
            "text": base64.b64encode(chunk).decode("ascii"),
            "size": len(body),
            "truncated": truncated,
        }


@dataclass
class Request:
    method: str
    scheme: str
    host: str
    port: int
    path: str
    http_version: str = "HTTP/1.1"
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    @property
    def url(self) -> str:
        default = (self.scheme == "https" and self.port == 443) or (
            self.scheme == "http" and self.port == 80
        )
        hostpart = self.host if default else f"{self.host}:{self.port}"
        return f"{self.scheme}://{hostpart}{self.path}"

    def header(self, name: str) -> Optional[str]:
        name = name.lower()
        for k, v in self.headers:
            if k.lower() == name:
                return v
        return None

    def to_dict(self) -> dict:
        return {
            "method": self.method,
            "scheme": self.scheme,
            "host": self.host,
            "port": self.port,
            "path": self.path,
            "url": self.url,
            "http_version": self.http_version,
            "headers": [list(h) for h in self.headers],
            "body": _decode_preview(self.body),
        }


@dataclass
class Response:
    status_code: int
    http_version: str = "HTTP/1.1"
    reason: str = ""
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    def header(self, name: str) -> Optional[str]:
        name = name.lower()
        for k, v in self.headers:
            if k.lower() == name:
                return v
        return None

    def to_dict(self) -> dict:
        return {
            "status_code": self.status_code,
            "reason": self.reason,
            "http_version": self.http_version,
            "headers": [list(h) for h in self.headers],
            "body": _decode_preview(self.body),
        }


@dataclass
class Flow:
    id: int = field(default_factory=lambda: next(_counter))
    created: float = field(default_factory=time.time)
    client: str = ""
    request: Optional[Request] = None
    response: Optional[Response] = None
    state: str = "pending"  # pending | intercepted | forwarded | completed | dropped | blocked | error
    error: str = ""
    tags: list[str] = field(default_factory=list)
    notes: str = ""
    duration_ms: Optional[float] = None
    source: str = "proxy"  # proxy | browser | repeater | ai

    def summary(self) -> dict:
        req = self.request
        res = self.response
        return {
            "id": self.id,
            "created": self.created,
            "state": self.state,
            "source": self.source,
            "method": req.method if req else None,
            "url": req.url if req else None,
            "host": req.host if req else None,
            "status": res.status_code if res else None,
            "length": len(res.body) if res else None,
            "mime": (res.header("content-type") if res else None),
            "tags": self.tags,
            "notes": self.notes,
            "duration_ms": self.duration_ms,
            "error": self.error,
        }

    def to_dict(self) -> dict:
        d = self.summary()
        d["request"] = self.request.to_dict() if self.request else None
        d["response"] = self.response.to_dict() if self.response else None
        return d
