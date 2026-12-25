"""
The local API behind Quoll's window.

It can replay requests and read captured traffic, so it only answers its own
window: every call needs a random token made at launch, and the Host header
must be this address (which stops DNS rebinding from a web page).
"""
from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .ai.agent import Talk
from .ai.providers import LLMClient, ProviderError
from .engine import Engine
from .guard import GuardError
from .interceptor import MatchReplaceRule

WEB = Path(__file__).parent / "web"


class Intercept(BaseModel):
    requests: bool | None = None
    responses: bool | None = None

class Decide(BaseModel):
    action: Literal["forward", "drop"]
    edits: dict | None = None

class Scope(BaseModel):
    globs: list[str]

class Repeat(BaseModel):
    method: str = "GET"
    url: str
    headers: list[tuple[str, str]] = []
    body: str = ""

class Provider(BaseModel):
    base_url: str
    model: str
    api_key: str | None = None
    temperature: float | None = 0.2
    max_tokens: int = 8192
    price: list[Annotated[float, Field(ge=0, le=10_000)]] | None = Field(None, min_length=3, max_length=3)

class Settings(BaseModel):
    redact: bool | None = None
    ask_writes: bool | None = None
    show_browser: bool | None = None
    remember_key: bool | None = None
    keep_session: bool | None = None
    think_less: bool | None = None
    budget: float | None = Field(None, ge=0, le=1_000_000)
    ai_delay: float | None = None

class Rule(BaseModel):
    name: str = ""
    part: Literal["request-header", "request-body", "response-header", "response-body"]
    pattern: str
    replacement: str = ""
    host_glob: str = "*"

class Run(BaseModel):
    mode: Literal["explore", "operate"]
    message: str
    goal: str = ""

class Say(BaseModel):
    mode: Literal["explore", "operate"]
    message: str

class Stop(BaseModel):
    mode: Literal["explore", "operate", ""] = ""

class Away(BaseModel):
    on: bool
    hosts: bool = False

class Control(BaseModel):
    take: bool

class Inputs(BaseModel):
    events: list[dict] = Field(max_length=200)

class Navigate(BaseModel):
    action: Literal["goto", "back", "forward", "reload", "close_tab"]
    url: str = ""

class Answer(BaseModel):
    ok: bool


def create_app(engine: Engine, ui_host: str, ui_port: int) -> FastAPI:
    app = FastAPI(title="Quoll", docs_url=None, redoc_url=None, openapi_url=None)
    token = app.state.token = secrets.token_urlsafe(32)
    hosts = {f"{h}:{ui_port}" for h in ("127.0.0.1", "localhost", ui_host)}
    csp = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; "
           f"img-src 'self' data:; connect-src 'self' {' '.join('ws://' + h for h in sorted(hosts))}; "
           "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

    @app.middleware("http")
    async def gate(request: Request, call_next):
        if request.headers.get("host") not in hosts:
            return JSONResponse({"error": "wrong host"}, 403)
        if request.url.path.startswith("/api/") and not secrets.compare_digest(
                request.headers.get("x-quoll-token", ""), token):
            return JSONResponse({"error": "missing token"}, 403)
        resp = await call_next(request)
        resp.headers.update({"Content-Security-Policy": csp, "X-Content-Type-Options": "nosniff",
                             "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
        return resp

    async def failed(_, exc):
        return JSONResponse({"error": str(exc)}, 400)
    for kind in (GuardError, ProviderError, ValueError):
        app.add_exception_handler(kind, failed)

    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return (WEB / "index.html").read_text("utf-8").replace("__TOKEN__", token)

    @app.get("/ca.crt")
    async def ca():
        return Response(engine.certs.ca_cert_path.read_bytes(), media_type="application/x-x509-ca-cert",
                        headers={"Content-Disposition": "attachment; filename=quoll-proxy-ca.crt"})

    @app.get("/api/status")
    async def status():
        return engine.status()

    # --- traffic ---
    @app.get("/api/flows")
    async def flows(limit: int = 1000):
        return {"flows": engine.history.list(limit=min(limit, 5000))}

    @app.get("/api/flows/{fid}")
    async def flow(fid: int):
        f = engine.history.get(fid)
        return f.to_dict() if f else JSONResponse({"error": "That request is no longer in the list."}, 404)

    @app.post("/api/flows/clear")
    async def clear():
        engine.history.clear()
        return {}

    @app.post("/api/repeat")
    async def repeat(b: Repeat):
        f = await engine.repeater.send(method=b.method, url=b.url, headers=b.headers, body=b.body)
        return f.to_dict()

    # --- holding ---
    @app.post("/api/intercept")
    async def intercept(b: Intercept):
        await engine.set_intercept(b.requests, b.responses)
        return engine.status()

    @app.get("/api/held")
    async def held():
        return {"held": engine.interceptor.pending()}

    @app.post("/api/held/{fid}")
    async def decide(fid: int, b: Decide):
        return {"done": engine.interceptor.decide(fid, b.action, b.edits)}

    # --- setup ---
    @app.post("/api/scope")
    async def scope(b: Scope):
        engine.set_scope(b.globs)
        return engine.status()

    @app.post("/api/rules")
    async def add_rule(b: Rule):
        import re
        try:
            re.compile(b.pattern)
        except re.error as exc:
            raise ValueError(f"That pattern isn't a valid regex: {exc}") from exc
        engine.interceptor.match_replace.append(MatchReplaceRule(**b.model_dump()))
        return engine.status()

    @app.delete("/api/rules/{rid}")
    async def drop_rule(rid: int):
        engine.interceptor.match_replace = [r for r in engine.interceptor.match_replace if r.id != rid]
        return engine.status()

    @app.post("/api/settings")
    async def settings(b: Settings):
        new = b.model_dump(exclude_none=True)
        if "ai_delay" in new:
            new["ai_delay"] = max(0.0, min(new["ai_delay"], 30.0))
        keep = new.get("keep_session", engine.settings["keep_session"])
        switched = keep != engine.settings["keep_session"]
        engine.settings.update(new)
        engine.save()
        if switched:
            await engine.keep_session(keep)
        return engine.status()

    @app.post("/api/provider")
    async def provider(b: Provider):
        if not b.base_url.startswith(("http://", "https://")):
            raise ValueError("The base URL must start with http:// or https://")
        p = engine.provider
        p.base_url, p.model = b.base_url.strip(), b.model.strip()
        p.temperature, p.max_tokens = b.temperature, b.max_tokens
        p.own_price = b.price
        if b.api_key:
            p.api_key = b.api_key.strip()
        engine.save()
        return engine.status()

    @app.get("/api/provider/models")
    async def models():
        return {"models": await LLMClient(engine.provider).models()}

    @app.post("/api/provider/test")
    async def test():
        return {"reply": await LLMClient(engine.provider).ping()}

    # --- AI ---
    @app.get("/api/ai/log")
    async def ai_log():
        return {k: list(v) for k, v in engine.logs.items()}

    @app.post("/api/ai/start")
    async def ai_start(b: Run):
        await engine.start_run(b.mode, b.message, goal=b.goal)
        return engine.status()

    @app.post("/api/ai/say")
    async def ai_say(b: Say):
        await engine.say(b.mode, b.message)
        return engine.status()

    @app.post("/api/ai/stop")
    async def ai_stop(b: Stop):
        await engine.stop_run(b.mode)
        return engine.status()

    @app.post("/api/away")
    async def away(b: Away):
        await engine.set_away(b.on, b.hosts)
        return engine.status()

    @app.post("/api/ai/reset")
    async def ai_reset():
        await engine.stop_run("operate")
        engine.chat = Talk()
        engine.logs["operate"].clear()
        engine._run_changed = True
        return {}

    @app.post("/api/approvals/{aid}")
    async def approve(aid: int, b: Answer):
        return {"done": engine.approvals.answer(aid, b.ok)}

    # --- browser ---
    @app.post("/api/browser/open")
    async def browser_open():
        await engine.browser.start(engine.settings["show_browser"])
        return engine.status()

    @app.post("/api/browser/close")
    async def browser_close():
        if engine.browser.ai_driving or engine.paused:
            await engine.stop_run(engine.run_mode)
        await engine.browser.stop()
        return engine.status()

    @app.post("/api/browser/control")
    async def browser_control(b: Control):
        await (engine.take_control() if b.take else engine.hand_back())
        return engine.status()

    def users_turn():
        if not engine.user_may_drive():
            raise GuardError("The AI is using the browser. Take over first.")

    @app.post("/api/browser/input")
    async def browser_input(b: Inputs):
        users_turn()
        return {"select": await engine.browser.user_input(b.events)}

    @app.post("/api/browser/selected")
    async def browser_selected():
        users_turn()
        return {"text": await engine.browser.selected()}

    @app.post("/api/browser/nav")
    async def browser_nav(b: Navigate):
        users_turn()
        if not engine.browser.running:
            await engine.browser.start(engine.settings["show_browser"])
        await engine.browser.user_nav(b.action, b.url)
        return engine.status()

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        if sock.headers.get("host") not in hosts or not secrets.compare_digest(
                sock.query_params.get("token", ""), token):
            await sock.close(4403)
            return
        await sock.accept()
        await sock.send_text(json.dumps({"event": "status", "data": engine.status()}))
        if engine.browser.last_shot and engine.browser.running:
            await sock.send_text(json.dumps({"event": "shot", "data": engine.browser.last_shot}))
        engine.hub.clients.add(sock)
        try:
            while True:
                await sock.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            engine.hub.clients.discard(sock)

    return app
