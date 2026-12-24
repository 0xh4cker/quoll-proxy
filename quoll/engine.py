"""Ties the parts together and holds the state the UI shows."""
from __future__ import annotations

import asyncio
import json
import os
import traceback
from collections import deque
from pathlib import Path

from .ai.agent import Agent
from .ai.providers import ProviderConfig
from .ai.tools import Dispatcher
from .browser import BrowserSession
from .certs import CertStore
from .guard import Approvals, GuardError, clean_glob
from .history import History
from .interceptor import Interceptor
from .proxy import QuollProxy
from .repeater import Repeater

DEFAULTS = {
    "redact": True,          # mask secrets before the model sees traffic
    "ask_writes": True,      # ask before forms and non-GET requests
    "show_browser": True,    # visible browser window, needed for logging in
    "ai_delay": 0.6,         # seconds between AI actions
    "remember_key": False,
}


class Hub:
    """Sends engine events to connected UI windows."""
    def __init__(self):
        self.clients: set = set()

    async def broadcast(self, event: str, payload: dict):
        msg = json.dumps({"event": event, "data": payload})
        for ws in list(self.clients):
            try:
                await asyncio.wait_for(ws.send_text(msg), 5)
            except Exception:
                self.clients.discard(ws)


class Engine:
    def __init__(self, listen_host="127.0.0.1", proxy_port=8081, data_dir="~/.quoll-proxy"):
        self.dir = Path(data_dir).expanduser()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.hub = Hub()
        self.history = History()
        self.interceptor = Interceptor()
        self.certs = CertStore(self.dir / "certs")
        self.proxy = QuollProxy(self.history, self.interceptor, self.certs, listen_host, proxy_port)
        self.browser = BrowserSession(self, self.dir / "browser")
        self.browser_proxy = QuollProxy(
            self.history, self.interceptor, self.certs, "127.0.0.1", 0, source="browser",
            nav_guard=lambda host: not self.browser.ai_driving or self.interceptor.ai_allowed(host))
        self.repeater = Repeater(self.proxy, self.history)
        self.approvals = Approvals(self.emit)
        self.provider = ProviderConfig()
        self.settings = dict(DEFAULTS)
        self.dispatcher = Dispatcher(self)

        self.task: asyncio.Task | None = None
        self.run_mode = ""
        self.logs = {"explore": deque(maxlen=500), "operate": deque(maxlen=500)}
        self.chat: list[dict] = []     # the "Ask AI" conversation as the model sees it

        self.history.add_listener(self.emit)
        self.interceptor.add_listener(self.emit)
        self._load()

    async def emit(self, event: str, payload: dict):
        await self.hub.broadcast(event, payload)

    async def start(self, ui_port: int = 0):
        await self.proxy.start()
        await self.browser_proxy.start()
        reserved = {self.proxy.port, self.browser_proxy.port, ui_port} - {0}
        self.proxy.reserved_ports = self.browser_proxy.reserved_ports = reserved

    async def stop(self):
        await self.stop_run()
        await self.browser.stop()
        await self.proxy.stop()
        await self.browser_proxy.stop()

    # --- saved settings ----------------------------------------------------
    @property
    def _file(self) -> Path:
        return self.dir / "config.json"

    def _load(self):
        try:
            data = json.loads(self._file.read_text())
        except (OSError, ValueError):
            return
        self.settings.update({k: v for k, v in data.get("settings", {}).items() if k in DEFAULTS})
        for k in ("base_url", "model", "temperature", "max_tokens"):
            if k in data.get("provider", {}):
                setattr(self.provider, k, data["provider"][k])
        self.provider.keys.update(data.get("keys", {}))
        self.interceptor.scope = data.get("scope", [])

    def save(self):
        p = self.provider
        data = {"settings": self.settings, "scope": self.interceptor.scope,
                "provider": {"base_url": p.base_url, "model": p.model,
                             "temperature": p.temperature, "max_tokens": p.max_tokens},
                "keys": p.keys if self.settings["remember_key"] else {}}
        tmp = self._file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self._file)

    # --- state for the UI --------------------------------------------------
    def intercept_state(self) -> dict:
        return {"requests": self.interceptor.intercept_requests,
                "responses": self.interceptor.intercept_responses}

    def status(self) -> dict:
        return {
            "proxy": {"host": self.proxy.host, "port": self.proxy.port, "running": self.proxy.running},
            "intercept": self.intercept_state(), "held": len(self.interceptor._waiting),
            "scope": self.interceptor.scope, "provider": self.provider.to_public_dict(),
            "rules": [r.to_dict() for r in self.interceptor.match_replace],
            "settings": self.settings, "browser": self.browser.state(),
            "run": {"active": self.running, "mode": self.run_mode},
            "approvals": self.approvals.pending(),
        }

    # --- rules the AI layer relies on --------------------------------------
    def require_scope(self, host: str):
        if not self.interceptor.ai_allowed(host):
            raise GuardError(f"{host or 'this page'} is outside the scope the user set")

    async def confirm(self, kind: str, title: str, detail: str = ""):
        if kind == "write" and not self.settings["ask_writes"]:
            return
        if not await self.approvals.ask(kind, title, detail):
            raise GuardError("the user declined this action")

    async def set_intercept(self, requests=None, responses=None):
        i = self.interceptor
        if requests is not None:
            i.intercept_requests = bool(requests)
        if responses is not None:
            i.intercept_responses = bool(responses)
        if not i.intercept_requests:
            i.release_all("request")
        if not i.intercept_responses:
            i.release_all("response")
        await self.emit("status", self.status())

    def set_scope(self, globs: list[str]):
        self.interceptor.scope = list(dict.fromkeys(clean_glob(g) for g in globs if g.strip()))
        self.save()

    # --- AI runs: one at a time, always stoppable --------------------------
    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def start_run(self, mode: str, message: str, max_steps: int):
        if self.running:
            raise GuardError("The AI is already working. Stop it first.")
        if not self.interceptor.scope:
            raise GuardError("Add your target to the scope first.")
        messages = None
        if mode == "operate":
            messages = self.chat
        else:
            self.logs["explore"].clear()
        agent = Agent(self.dispatcher, self.provider, mode, max(1, min(max_steps, 200)), messages)
        self.run_mode = mode
        self.task = asyncio.create_task(self._run(agent, mode, message))
        await self.emit("status", self.status())

    async def _log(self, mode: str, event: dict):
        event["mode"] = mode
        if event["type"] == "call" and "ref" in event["args"]:
            event["label"] = self.browser.labels.get(event["args"]["ref"], "")
        if event["type"] != "step":
            self.logs[mode].append(event)
        await self.emit("ai", event)

    async def _run(self, agent: Agent, mode: str, message: str):
        try:
            await self._log(mode, {"type": "user", "text": message})
            async for event in agent.run(message):
                await self._log(mode, event)
        except asyncio.CancelledError:
            await self._log(mode, {"type": "stopped", "text": "Stopped."})
        except Exception as exc:
            traceback.print_exc()
            await self._log(mode, {"type": "error", "text": f"{type(exc).__name__}: {exc}"})
        finally:
            self.browser.ai_driving = False
            self.task = None
            await self.emit("status", self.status())

    async def stop_run(self):
        if self.running:
            task = self.task
            task.cancel()
            await asyncio.wait([task], timeout=5)
