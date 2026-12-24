"""
Interception engine: scope rules, match/replace rules, and the hold queue.

When interception is on and a flow is in scope, the proxy pauses the request
(and optionally the response) and waits for a decision: forward (optionally
edited), or drop. Decisions come from the UI, the REST API, or the AI agent.
"""
from __future__ import annotations

import asyncio
import fnmatch
import itertools
import re
from dataclasses import dataclass, field

from .guard import match_scope
from .models import Flow

_rule_ids = itertools.count(1)


@dataclass
class MatchReplaceRule:
    """Automatic substitution applied to requests and/or responses."""
    id: int = field(default_factory=lambda: next(_rule_ids))
    name: str = ""
    part: str = "request-body"  # request-header|request-body|response-header|response-body
    pattern: str = ""           # regex
    replacement: str = ""
    enabled: bool = True
    host_glob: str = "*"
    by_ai: bool = False  # rules the AI adds only ever touch in-scope hosts

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "part": self.part,
            "pattern": self.pattern,
            "replacement": self.replacement,
            "enabled": self.enabled,
            "host_glob": self.host_glob,
            "by_ai": self.by_ai,
        }


class Interceptor:
    def __init__(self):
        self.intercept_requests = False
        self.intercept_responses = False
        # scope: list of host globs that are in scope. Empty => everything.
        self.scope: list[str] = []
        self.guests: list[str] = []      # hosts the AI may use until the user is back
        self.match_replace: list[MatchReplaceRule] = []

        # id -> (Flow, asyncio.Future resolving to "forward"/"drop", "request"/"response")
        self._waiting: dict[int, tuple[Flow, asyncio.Future, str]] = {}
        self._listeners: list = []  # async callbacks (event, payload)

    # --- events ------------------------------------------------------------
    def add_listener(self, cb):
        self._listeners.append(cb)

    async def _emit(self, event: str, payload: dict):
        for cb in list(self._listeners):
            try:
                await cb(event, payload)
            except Exception:
                pass

    # --- scope -------------------------------------------------------------
    def in_scope(self, host: str) -> bool:
        if not self.scope:
            return True
        return match_scope(host, self.scope)

    def ai_allowed(self, host: str) -> bool:
        """The AI needs an explicit scope: an empty one allows it nothing."""
        return bool(self.scope) and match_scope(host, self.scope + self.guests)

    # --- match/replace -----------------------------------------------------
    def apply_match_replace(self, flow: Flow, phase: str):
        """phase: 'request' or 'response'."""
        host = flow.request.host if flow.request else ""
        for rule in self.match_replace:
            if not rule.enabled or not rule.part.startswith(phase):
                continue
            if not fnmatch.fnmatch(host.lower(), rule.host_glob.lower()):
                continue
            if rule.by_ai and not self.ai_allowed(host):
                continue
            try:
                rx = re.compile(rule.pattern.encode() if "body" in rule.part else rule.pattern)
            except re.error:
                continue
            if rule.part == "request-body" and flow.request:
                flow.request.body = rx.sub(rule.replacement.encode(), flow.request.body)
            elif rule.part == "response-body" and flow.response:
                flow.response.body = rx.sub(rule.replacement.encode(), flow.response.body)
            elif rule.part == "request-header" and flow.request:
                flow.request.headers = [
                    (k, rx.sub(rule.replacement, v)) for k, v in flow.request.headers
                ]
            elif rule.part == "response-header" and flow.response:
                flow.response.headers = [
                    (k, rx.sub(rule.replacement, v)) for k, v in flow.response.headers
                ]

    # --- hold queue --------------------------------------------------------
    async def hold_request(self, flow: Flow) -> str:
        """Pause a request. Returns 'forward' or 'drop' once a decision is made."""
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        flow.state = "intercepted"
        self._waiting[flow.id] = (flow, fut, "request")
        return await self._wait(flow, fut)

    async def hold_response(self, flow: Flow) -> str:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        flow.state = "intercepted"
        self._waiting[flow.id] = (flow, fut, "response")
        return await self._wait(flow, fut)

    async def _wait(self, flow: Flow, fut: asyncio.Future) -> str:
        await self._emit("intercept", {"count": len(self._waiting)})
        try:
            return await fut
        finally:
            self._waiting.pop(flow.id, None)
            await self._emit("intercept", {"count": len(self._waiting)})

    def release_all(self, phase: str):
        """Forward everything held, e.g. when interception is switched off."""
        for fid in [i for i, (_, _, p) in self._waiting.items() if p == phase]:
            self.decide(fid, "forward")

    def pending(self) -> list[dict]:
        out = []
        for fid, (flow, _fut, phase) in self._waiting.items():
            d = flow.to_dict()
            d["intercept_phase"] = phase
            out.append(d)
        return out

    def get_pending(self, flow_id: int):
        return self._waiting.get(flow_id)

    def decide(self, flow_id: int, action: str, edits: dict | None = None) -> bool:
        """Resolve a held flow. action: 'forward' | 'drop'. edits mutate the held object."""
        entry = self._waiting.pop(flow_id, None)
        if not entry:
            return False
        flow, fut, phase = entry
        if edits:
            _apply_edits(flow, phase, edits)
        if not fut.done():
            fut.set_result(action)
        return True


def _apply_edits(flow: Flow, phase: str, edits: dict):
    """Apply UI/AI edits to a held request or response before releasing it."""
    import base64

    def _coerce_body(spec) -> bytes:
        if isinstance(spec, dict):
            if spec.get("encoding") == "base64":
                return base64.b64decode(spec.get("text", ""))
            return spec.get("text", "").encode("utf-8")
        if isinstance(spec, str):
            return spec.encode("utf-8")
        return b""

    target = flow.request if phase == "request" else flow.response
    if target is None:
        return
    if phase == "request" and flow.request:
        r = flow.request
        if "method" in edits:
            r.method = edits["method"]
        if "path" in edits:
            r.path = edits["path"]
        if "host" in edits:
            r.host = edits["host"]
        if "port" in edits:
            r.port = int(edits["port"])
        if "headers" in edits:
            r.headers = [tuple(h) for h in edits["headers"]]
        if "body" in edits:
            r.body = _coerce_body(edits["body"])
    elif phase == "response" and flow.response:
        r = flow.response
        if "status_code" in edits:
            r.status_code = int(edits["status_code"])
        if "headers" in edits:
            r.headers = [tuple(h) for h in edits["headers"]]
        if "body" in edits:
            r.body = _coerce_body(edits["body"])
