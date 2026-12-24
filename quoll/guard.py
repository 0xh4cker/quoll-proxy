"""
Limits on what the AI may do, enforced in code rather than in the prompt.

* Scope: the AI sees and touches in-scope hosts only. Only the user sets scope.
* Risk: some actions wait for the user's yes (see `Approvals`).
* Redaction: secrets are masked before captured traffic reaches a model.
"""
from __future__ import annotations

import asyncio
import contextvars
import fnmatch
import ipaddress
import itertools
import re
from urllib.parse import urlsplit

MASK = "[redacted]"
JOB = contextvars.ContextVar("job", default="")      # which AI job is running this code: "explore" or "operate"
AWAY = "away"      # the answer to every question while the user is away


class GuardError(Exception):
    """An action was refused. The message is safe to show the model and user."""


# --- scope -----------------------------------------------------------------
def clean_glob(raw: str) -> str:
    """Turn what a person types (host, glob or full URL) into a host glob."""
    g = raw.strip().lower()
    if "://" in g:
        g = urlsplit(g.replace("*", "wildcard-label")).hostname or ""
        g = g.replace("wildcard-label", "*")
    g = g.split("/")[0]
    if g.count(":") == 1:
        g = g.split(":")[0]
    g = g.strip("[]").rstrip(".")
    if not g:
        raise ValueError(f"'{raw}' is not a host name")
    try:
        ipaddress.ip_address(g)
        return g
    except ValueError:
        pass
    if g == "localhost":
        return g
    bare = g[2:] if g.startswith("*.") else g
    if "*" in bare or "?" in bare or "[" in bare or "." not in bare:
        raise ValueError(f"'{raw}' is too broad. Use a host like app.example.com or *.example.com")
    return g


def match_scope(host: str, scope: list[str]) -> bool:
    host = (host or "").lower().rstrip(".").strip("[]")
    return any(fnmatch.fnmatchcase(host, g) for g in scope)


async def is_local(host: str) -> bool:
    """Whether a host is this computer or something in its own network, such as the router."""
    host = host.removeprefix("*.").strip("[]")
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    if "." not in host or host.endswith((".local", ".internal", ".lan", ".home", ".localhost")):
        return True
    try:
        found = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, None), 5)
        return any(not ipaddress.ip_address(f[4][0].split("%")[0]).is_global for f in found)
    except (OSError, ValueError, asyncio.TimeoutError):
        return False      # it can't be reached anyway


# --- risk ------------------------------------------------------------------
_DESTRUCTIVE = re.compile(
    r"\b(delete|remove|destroy|erase|wipe|deactivate|disable|terminate|revoke|reset|"
    r"cancel|unsubscribe|close[\s_-]*account|pay|payment|purchase|buy|checkout|"
    r"place[\s_-]*order|subscribe|upgrade|transfer|withdraw|donate|refund|"
    r"log[\s_-]*out|sign[\s_-]*out|logoff)\b", re.I)


def is_destructive(*texts: str) -> bool:
    return any(_DESTRUCTIVE.search(re.sub(r"[_/\-.=&?]+", " ", t or "")) for t in texts)


class Approvals:
    """Questions waiting for the user's answer in the UI."""

    def __init__(self, emit):
        self._emit = emit
        self._ids = itertools.count(1)
        self.waiting: dict[int, tuple[dict, asyncio.Future]] = {}
        self.away = False      # nobody is there to answer: every question gets AWAY

    def pending(self) -> list[dict]:
        return [d for d, _ in self.waiting.values()]

    async def ask(self, kind: str, title: str, detail: str = "", timeout: float = 300) -> bool | str | None:
        """None: nobody answered in time. AWAY: the user said not to ask."""
        if self.away:
            return AWAY
        aid = next(self._ids)
        item = {"id": aid, "kind": kind, "title": title, "detail": detail[:1500], "mode": JOB.get()}
        fut = asyncio.get_running_loop().create_future()
        self.waiting[aid] = (item, fut)
        await self._emit("approvals", {"pending": self.pending()})
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            self.waiting.pop(aid, None)
            await self._emit("approvals", {"pending": self.pending()})

    def set_away(self, on: bool):
        self.away = on
        for _, fut in list(self.waiting.values()):
            if on and not fut.done():
                fut.set_result(AWAY)

    def withdraw(self, reason: str, mode: str):
        """The user did something else instead of answering this job."""
        for item, fut in list(self.waiting.values()):
            if item["mode"] == mode and not fut.done():
                fut.set_exception(GuardError(reason))

    def answer(self, aid: int, ok: bool) -> bool:
        entry = self.waiting.get(aid)
        if not entry or entry[1].done():
            return False
        entry[1].set_result(bool(ok))
        return True


# --- redaction -------------------------------------------------------------
_SECRET_HEADERS = {
    "authorization", "proxy-authorization", "x-api-key", "api-key", "x-auth-token",
    "x-access-token", "x-csrf-token", "x-xsrf-token", "x-session-token", "x-amz-security-token",
}
_KEY = (r"[\w\-.\[\]]*(?:passw(?:or)?d|passwd|pwd|secret|token|api[_-]?key|session(?:_?id)?|"
        r"otp|cvv|cvc|card[_-]?number|authorization|csrf|jwt)[\w\-.\[\]]*")
_JSON_KV = re.compile(r'("' + _KEY + r'"\s*:\s*)("(?:[^"\\]|\\.)*"|-?\d[\d.]*)', re.I)
_FORM_KV = re.compile(r"((?:^|[?&;\s])" + _KEY + r"=)([^&\s;\"'<>]+)", re.I)
_HTML_KV = re.compile(r'(<input\b[^>]*\bname=["\']?' + _KEY + r'["\']?[^>]*\bvalue=["\'])([^"\']+)', re.I)
_JWT = re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*")
_BEARER = re.compile(r"\b(Bearer|Basic)\s+[\w\-.~+/]{8,}=*", re.I)


def redact_text(text: str) -> str:
    if not text:
        return text
    text = _JSON_KV.sub(lambda m: f'{m.group(1)}"{MASK}"', text)
    text = _FORM_KV.sub(lambda m: m.group(1) + MASK, text)
    text = _HTML_KV.sub(lambda m: m.group(1) + MASK, text)
    text = _JWT.sub(MASK, text)
    return _BEARER.sub(lambda m: f"{m.group(1)} {MASK}", text)


def redact_header(name: str, value: str) -> str:
    low = name.lower()
    if low == "cookie":
        return "; ".join(f"{p.split('=', 1)[0].strip()}={MASK}" for p in value.split(";") if p.strip())
    if low == "set-cookie":  # keep name and flags: they matter for a review
        first, *attrs = value.split(";")
        return ";".join([f"{first.split('=', 1)[0]}={MASK}", *attrs])
    if low in _SECRET_HEADERS:
        return MASK
    return redact_text(value)


def _excerpts(text: str, find: str) -> str:
    """The places in a long body where some text appears."""
    low, want, at, end, out, count = text.lower(), find.lower(), 0, -1, [], 0
    while (at := low.find(want, at)) >= 0:
        count += 1
        if len(out) < 12 and at >= end:
            end = at + len(want) + 250
            out.append(f"[at {at}] …{text[max(0, at - 150):end]}…")
        at += len(want)
    return f"({count} matches for “{find}” in {len(text)} characters)\n" + "\n".join(out)


def flow_for_ai(flow, redact: bool = True, body_limit: int = 6_000, start: int = 0, find: str = "") -> dict:
    """A flow as the model sees it: masked, and cut to a sensible size."""
    fix = redact_text if redact else (lambda t: t)

    def part(msg) -> dict:
        d = msg.to_dict()
        body = d["body"]
        if body["encoding"] != "utf-8":
            text = f"(binary, {body['size']} bytes)"
        else:
            text = fix(body["text"])
            if find:
                text = _excerpts(text, find)
            elif len(text) > body_limit:
                full, text = len(text), text[start:start + body_limit]
                text += f"\n(characters {start} to {start + len(text)} of {full}. get_flow can read on with start, or search with find)"
        d["body"] = text
        d["headers"] = [[k, redact_header(k, v) if redact else v] for k, v in d["headers"]]
        for k in ("path", "url"):
            if k in d:
                d[k] = fix(d[k])
        return d

    out = flow.summary()
    out["url"] = fix(out["url"] or "")
    out["request"] = part(flow.request) if flow.request else None
    out["response"] = part(flow.response) if flow.response else None
    return out


def restore_header(name: str, value: str, original: str | None) -> str:
    """Put real secrets back where the model echoed a mask."""
    if MASK not in value:
        return value
    if original is None:
        raise GuardError(f"header {name} holds a {MASK} placeholder with nothing to restore")
    if name.lower() == "cookie":
        real = dict(p.strip().split("=", 1) for p in original.split(";") if "=" in p)
        out = []
        for p in value.split(";"):
            k, _, v = p.strip().partition("=")
            out.append(f"{k}={real.get(k, '')}" if v == MASK else p.strip())
        return "; ".join(out)
    return original


def apply_overrides(msg, ov: dict):
    """Apply the model's changes to a Request or Response in place."""
    if "method" in ov and hasattr(msg, "method"):
        msg.method = str(ov["method"]).upper()
    if "path" in ov and hasattr(msg, "path"):
        path = str(ov["path"])
        if MASK in path:
            raise GuardError(f"path holds a {MASK} placeholder. Use path_replace instead.")
        if not path.startswith("/"):
            raise GuardError("path must start with /")
        msg.path = path
    for rep in ov.get("path_replace") or []:
        if hasattr(msg, "path"):
            msg.path = msg.path.replace(str(rep["find"]), str(rep["replace"]))
    if "status_code" in ov and hasattr(msg, "status_code"):
        msg.status_code = int(ov["status_code"])
    for name, value in (ov.get("set_headers") or {}).items():
        if name.lower() == "host":
            raise GuardError("the Host header can't be changed by the AI")
        old = msg.header(name)
        value = restore_header(name, str(value), old)
        msg.headers = [(k, v) for k, v in msg.headers if k.lower() != name.lower()] + [(name, value)]
    drop = {str(h).lower() for h in ov.get("remove_headers") or []} - {"host"}
    msg.headers = [(k, v) for k, v in msg.headers if k.lower() not in drop]
    if "body" in ov:
        body = str(ov["body"])
        if MASK in body:
            raise GuardError(f"body holds a {MASK} placeholder. Use body_replace instead.")
        msg.body = body.encode()
    for rep in ov.get("body_replace") or []:
        msg.body = msg.body.replace(str(rep["find"]).encode(), str(rep["replace"]).encode())
