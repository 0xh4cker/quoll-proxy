"""
Everything the AI can do, and the checks each action goes through.

There is no shell, no file access and no tool for changing scope. Hosts outside
the scope can't be reached or read from here until the user says they are in scope.
"""
from __future__ import annotations

import asyncio
import copy
import time
from urllib.parse import urlsplit

from ..guard import JOB, GuardError, MASK, apply_overrides, clean_glob, flow_for_ai, is_destructive, redact_text
from ..interceptor import MatchReplaceRule
from ..models import Request
from . import plain

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _tool(name, desc, props=None, required=()):
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props or {}, "required": list(required)}}}


INT, STR, BOOL = {"type": "integer"}, {"type": "string"}, {"type": "boolean"}
PAIRS = {"type": "array", "items": {"type": "object", "properties": {"find": STR, "replace": STR},
                                     "required": ["find", "replace"]}}
CHANGES = {
    "method": STR, "path": {"type": "string", "description": "new path and query, starting with /"},
    "path_replace": PAIRS,
    "set_headers": {"type": "object", "description": "header name to value"},
    "remove_headers": {"type": "array", "items": STR},
    "body": STR, "body_replace": PAIRS,
}

BROWSER_TOOLS = [
    _tool("open_page", "Open an in-scope address in the browser. Returns the page.", {"url": STR}, ["url"]),
    _tool("read_page", "Read the current page again: text and numbered elements."),
    _tool("click", "Click an element by its ref number.", {"ref": INT}, ["ref"]),
    _tool("type_text", "Fill a field by ref. Set submit to press Enter afterwards.",
          {"ref": INT, "text": STR, "submit": BOOL}, ["ref", "text"]),
    _tool("select_option", "Choose an option of a dropdown by its text.", {"ref": INT, "option": STR}, ["ref", "option"]),
    _tool("scroll", "Scroll the page.", {"direction": {"type": "string", "enum": ["down", "up"]}}),
    _tool("go_back", "Go back one page."),
    _tool("ask_user_to_log_in", "Pause so the user can sign in by hand in the browser. "
          "Only call this on a login page when an account is needed."),
]
READ_TOOLS = [
    _tool("list_flows", "List captured in-scope requests, newest first.", {
        "limit": INT, "host": STR, "method": STR, "status": INT,
        "contains": {"type": "string", "description": "text in the address or bodies"}}),
    _tool("get_flow", "Request and response of one flow. Long bodies are cut: search them with find, "
          "or read on with start.", {"id": INT, "find": {"type": "string", "description": "show only the places with this text"},
                                     "start": {"type": "integer", "description": "character to start the bodies at"}}, ["id"]),
    _tool("annotate_flow", "Save a note or tags on a flow, e.g. a finding with its evidence.",
          {"id": INT, "note": STR, "tags": {"type": "array", "items": STR}}, ["id"]),
]
CONTROL_TOOLS = [
    _tool("send_request", "Send a new request to an in-scope address.", {
        "method": STR, "url": STR, "headers": {"type": "object"}, "body": STR}, ["method", "url"]),
    _tool("resend_flow", f"Send a captured request again with changes, and compare it with the original. "
          f"Real values behind {MASK} are kept automatically unless you replace them.",
          {"id": INT, "changes": {"type": "object", "properties": CHANGES}}, ["id"]),
    _tool("set_intercept", "Turn holding of requests or responses on or off.", {"requests": BOOL, "responses": BOOL}),
    _tool("list_held", "List held in-scope requests and responses."),
    _tool("decide_held", "Forward a held item, optionally changed, or drop it.", {
        "id": INT, "action": {"type": "string", "enum": ["forward", "drop"]},
        "changes": {"type": "object", "properties": {**CHANGES, "status_code": INT}}}, ["id", "action"]),
    _tool("add_rule", "Add a match and replace rule for in-scope traffic. pattern is a regex.", {
        "part": {"type": "string", "enum": ["request-header", "request-body", "response-header", "response-body"]},
        "pattern": STR, "replacement": STR, "host": {"type": "string", "description": "in-scope host or *.host"},
        "name": STR}, ["part", "pattern", "replacement", "host"]),
]

OPERATE_TOOLS = [
    _tool("auto_browse_status", "What Auto-browse is doing or did last: its goal, plan and latest activity. "
          "It is a separate AI that can work at the same time as you. While it does, only it can use the browser."),
]

GOAL_TOOLS = [
    _tool("update_plan", "Show the user your plan. Send every step each time.", {
        "steps": {"type": "array", "items": {"type": "object", "properties": {
            "text": STR, "status": {"type": "string", "enum": ["todo", "doing", "done", "blocked"]}},
            "required": ["text", "status"]}}}, ["steps"]),
    _tool("finish_goal", "Say that the whole goal is reached. The proof is checked before the run ends. "
          "The page that is open now counts as proof too.", {
        "summary": {"type": "string", "description": "what you found or did, for the user"},
        "checks": {"type": "array", "description": "every requirement in the goal, one by one", "items": {
            "type": "object", "properties": {"requirement": STR, "proof": STR}, "required": ["requirement", "proof"]}},
        "evidence": {"type": "array", "items": INT, "description": "ids of the flows that prove it"}},
        ["summary", "checks"]),
    _tool("report_blocker", "Say that you can't go on without the user. Only after you tried several other ways.", {
        "blocker": {"type": "string", "description": "what stands in the way and what you tried"},
        "needed": {"type": "string", "description": "what the user should do"}}, ["blocker", "needed"]),
]

TOOLSETS = {
    "explore": BROWSER_TOOLS + READ_TOOLS,
    "operate": READ_TOOLS + CONTROL_TOOLS + BROWSER_TOOLS + OPERATE_TOOLS,
    "goal": GOAL_TOOLS + BROWSER_TOOLS + READ_TOOLS + CONTROL_TOOLS,
}


ON_PAGE = {t["function"]["name"] for t in BROWSER_TOOLS}
BY_NUMBER = {"click", "type_text", "select_option"}


class Dispatcher:
    def __init__(self, engine):
        self.e = engine
        self.page_lock = asyncio.Lock()      # one action in the browser at a time
        self.page_job = ""                   # who used the browser last
        self._last_send = 0.0

    async def call(self, mode: str, name: str, args: dict) -> dict:
        if name not in {t["function"]["name"] for t in TOOLSETS[mode]}:
            return {"error": f"there is no tool called {name}"}
        if not self.e.interceptor.scope:
            return {"error": "no scope is set. Ask the user to add their target in Quoll first."}
        try:
            if name not in ON_PAGE:
                return await getattr(self, f"_t_{name}")(args)
            async with self.page_lock:
                me = JOB.get()
                if me == "operate" and "explore" in self.e.jobs:
                    raise GuardError("Auto-browse is using the browser now. Use the captured traffic, send_request or "
                                     "resend_flow instead, or tell the user it has to wait")
                if name in BY_NUMBER and self.page_job not in (me, ""):
                    raise GuardError("someone else used the browser since you read the page. Read it again first")
                self.page_job = me
                return await getattr(self, f"_t_{name}")(args)
        except GuardError as exc:
            return {"error": str(exc)}
        except KeyError as exc:
            return {"error": f"missing argument {exc}"}
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {str(exc).splitlines()[0][:300] if str(exc) else ''}"}

    # --- helpers -----------------------------------------------------------
    def _flow(self, a):
        flow = self.e.history.get(int(a["id"]))
        if not flow or not self.e.interceptor.ai_allowed(flow.request.host):
            raise GuardError(f"flow {a['id']} doesn't exist or is out of scope")
        return flow

    def _view(self, flow, **kw):
        return flow_for_ai(flow, self.e.settings["redact"], **kw)

    async def _send(self, req: Request):
        await self.e.require_scope(req.host, f"The AI wants to send {req.method} {req.url}")
        what = f"{req.method} {req.url}"
        body = req.body[:1200].decode("utf-8", "replace")
        if req.method == "DELETE" or is_destructive(urlsplit(req.url).path):
            await self.e.confirm("destructive", f"Send {what}", body)
        elif req.method not in SAFE_METHODS:
            await self.e.confirm("write", f"Send {what}", body)
        wait = self.e.settings["ai_delay"] - (time.monotonic() - self._last_send)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_send = time.monotonic()
        return await self.e.repeater.send_built(req, source="ai")

    async def _t_auto_browse_status(self, a):
        b = self.e.browse
        if not b:
            return {"working": False, "note": "Auto-browse hasn't been used yet"}
        lines = []
        for x in list(self.e.logs["explore"])[-40:]:
            text = f"{x['name']} {x['args']}" if x["type"] == "call" else x.get("text", "")
            lines.append(f"{x['type']}: {text[:300]}")
        out = {"working": "explore" in self.e.jobs, "ended": b["ended"], "goal": b["goal"], "steps": b["steps"],
               "plan": self.e.plan, "latest_activity": lines}
        return {k: v for k, v in out.items() if v not in ("", [])}

    # --- goal --------------------------------------------------------------
    async def _t_update_plan(self, a):
        steps = []
        for s in a["steps"][:12]:
            status = s.get("status")
            steps.append({"text": str(s["text"])[:200],
                          "status": status if status in ("doing", "done", "blocked") else "todo"})
        self.e.plan = steps
        await self.e.emit("plan", {"plan": steps})
        return {"saved": True}

    async def _t_finish_goal(self, a):
        if not str(a["summary"]).strip():
            raise GuardError("write a summary for the user")
        if not a["checks"]:
            raise GuardError("list every requirement of the goal with its proof")
        evidence = [self._flow({"id": i}).id for i in a.get("evidence") or []]   # no made-up ids
        return {"finished": True, "evidence": list(dict.fromkeys(evidence))[:20]}

    async def _t_report_blocker(self, a):
        return {"blocker": f"{str(a['blocker'])[:3000]}\n\n**What it needs from you:** {str(a['needed'])[:1000]}"}

    async def proof(self, ids: list[int]) -> str:
        """What the goal check gets to see. The same limits apply as for the AI itself."""
        out = [plain.flow(self._view(self._flow({"id": i}))) for i in ids]
        page = self.e.browser.page
        if page and self.e.interceptor.ai_allowed(urlsplit(page.url).hostname or ""):
            try:
                out.append(f"OPEN PAGE {redact_text(page.url)}\n" + redact_text(await page.inner_text("body", timeout=4000))[:5000])
            except Exception:
                pass      # it is loading or gone
        rows = self.e.history.list(limit=200, allow=self.e.interceptor.ai_allowed)
        out.append("ALL REQUESTS, NEWEST FIRST\n" + "\n".join(
            f"#{r['id']} {r['method']} {redact_text(r['url'])[:160]} {r['status'] or r['state']}" for r in rows))
        return "\n\n".join(out)

    # --- browser -----------------------------------------------------------
    async def _browser(self):
        if not self.e.browser.running:
            await self.e.browser.start(self.e.settings["show_browser"])
        self.e.browser.ai_driving = True
        return self.e.browser

    async def _t_open_page(self, a):
        return await (await self._browser()).goto(a["url"])

    async def _t_read_page(self, a):
        b = await self._browser()
        host = urlsplit(b.page.url).hostname if b.page else ""
        if not host:
            raise GuardError("no page is open yet. Use open_page.")
        await self.e.require_scope(host, f"The AI wants to read the page that is open: {b.page.url}")
        return await b.observe()

    async def _on_page(self):
        """Actions need an in-scope page, not one the user left open elsewhere."""
        b = await self._browser()
        await self.e.require_scope((urlsplit(b.page.url).hostname if b.page else "") or "", "The AI wants to use the page that is open.")
        return b

    async def _t_click(self, a):
        return await (await self._on_page()).click(a["ref"])

    async def _t_type_text(self, a):
        return await (await self._on_page()).type(a["ref"], a["text"], bool(a.get("submit")))

    async def _t_select_option(self, a):
        return await (await self._on_page()).select(a["ref"], a["option"])

    async def _t_scroll(self, a):
        return await (await self._on_page()).scroll(a.get("direction", "down"))

    async def _t_go_back(self, a):
        return await (await self._browser()).back()

    async def _t_ask_user_to_log_in(self, a):
        return await (await self._browser()).wait_for_login()

    # --- traffic -----------------------------------------------------------
    async def _t_list_flows(self, a):
        rows = self.e.history.list(
            limit=min(int(a.get("limit") or 40), 150), host=a.get("host"), method=a.get("method"),
            status=a.get("status"), contains=a.get("contains"), allow=self.e.interceptor.ai_allowed)
        keep = ("id", "method", "status", "length", "mime", "state", "source", "tags", "notes")
        out = []
        for r in rows:
            view = self._view(self.e.history.get(r["id"]), body_limit=0)
            out.append({**{k: r[k] for k in keep if r[k]}, "url": view["url"][:300]})
        return {"flows": out, "other_hosts": self._other_hosts()}

    def _other_hosts(self) -> list[str]:
        """Hosts outside the scope that in-scope pages talk to, such as the app's API. Names only."""
        found: dict[str, int] = {}
        for r in self.e.history.list(limit=400, source="browser", allow=lambda h: not self.e.interceptor.ai_allowed(h)):
            req = self.e.history.get(r["id"]).request
            by = urlsplit(req.header("origin") or req.header("referer") or "").hostname or ""
            if self.e.interceptor.ai_allowed(by) and req.host not in self.e._not_in_scope:
                found[req.host] = found.get(req.host, 0) + 1
        return [f"{h} ({n})" for h, n in sorted(found.items(), key=lambda x: -x[1])[:8]]

    async def _t_get_flow(self, a):
        return {"flow": self._view(self._flow(a), start=max(0, int(a.get("start") or 0)), find=str(a.get("find") or "")[:200])}

    async def _t_annotate_flow(self, a):
        flow = self._flow(a)
        if a.get("note"):
            flow.notes = str(a["note"])[:4000]
        for t in a.get("tags") or []:
            if str(t) not in flow.tags:
                flow.tags.append(str(t)[:40])
        await self.e.history.notify(flow)
        return {"saved": True}

    async def _t_send_request(self, a):
        p = urlsplit(a["url"])
        if p.scheme not in ("http", "https") or not p.hostname:
            raise GuardError("url must be a full http or https address")
        headers = [(k, str(v)) for k, v in (a.get("headers") or {}).items() if k.lower() != "host"]
        if any(MASK in v for _, v in headers) or MASK in (a.get("body") or "") + a["url"]:
            raise GuardError(f"{MASK} is a placeholder. Use resend_flow to keep the real value.")
        port = p.port or (443 if p.scheme == "https" else 80)
        req = Request(method=str(a["method"]).upper(), scheme=p.scheme, host=p.hostname, port=port,
                      path=(p.path or "/") + (f"?{p.query}" if p.query else ""),
                      headers=headers, body=(a.get("body") or "").encode())
        return {"flow": self._view(await self._send(req))}

    async def _t_resend_flow(self, a):
        base = self._flow(a)
        req = copy.deepcopy(base.request)
        apply_overrides(req, a.get("changes") or {})
        flow = await self._send(req)
        out = {"flow": self._view(flow)}
        if base.response and flow.response:
            out["compared_with_original"] = {
                "status": [base.response.status_code, flow.response.status_code],
                "length": [len(base.response.body), len(flow.response.body)],
                "same_body": base.response.body == flow.response.body}
        return out

    # --- interception ------------------------------------------------------
    async def _t_set_intercept(self, a):
        await self.e.set_intercept(a.get("requests"), a.get("responses"))
        return self.e.intercept_state()

    async def _t_list_held(self, a):
        return {"held": [{"phase": phase, **self._view(f, body_limit=4000)}
                         for f, _, phase in self.e.interceptor._waiting.values()
                         if self.e.interceptor.ai_allowed(f.request.host)]}

    async def _t_decide_held(self, a):
        flow = self._flow(a)
        entry = self.e.interceptor.get_pending(flow.id)
        if not entry:
            raise GuardError(f"flow {flow.id} isn't being held")
        if a["action"] == "forward" and a.get("changes"):
            msg = flow.request if entry[2] == "request" else flow.response
            trial = copy.deepcopy(msg)
            apply_overrides(trial, a["changes"])   # fail before touching the real one
            if entry[2] == "request" and (trial.method == "DELETE" or is_destructive(trial.path)):
                await self.e.confirm("destructive", f"Forward {trial.method} {trial.url}")
            msg.__dict__.update(trial.__dict__)
        return {"done": self.e.interceptor.decide(flow.id, "drop" if a["action"] == "drop" else "forward")}

    async def _t_add_rule(self, a):
        try:
            glob = clean_glob(a["host"])
        except ValueError as exc:
            raise GuardError(str(exc)) from exc
        await self.e.require_scope(glob, "The AI wants to add a match and replace rule for it.")
        await self.e.confirm("write", f"Add a rule to {glob}",
                             f"{a['part']}: replace /{a['pattern']}/ with “{a['replacement']}”")
        rule = MatchReplaceRule(name=str(a.get("name") or "Added by the AI"), part=a["part"], pattern=a["pattern"],
                                replacement=a["replacement"], host_glob=glob, by_ai=True)
        self.e.interceptor.match_replace.append(rule)
        await self.e.emit("status", self.e.status())
        return {"rule": rule.to_dict()}
