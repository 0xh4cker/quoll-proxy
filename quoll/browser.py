"""
Quoll's own browser. All its traffic runs through a dedicated proxy listener,
so whatever it does shows up in Traffic. A person can use it by hand, and the
AI can drive it one bounded action at a time.
"""
from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from urllib.parse import urlsplit

from .guard import GuardError, is_destructive, redact_text

# Tags visible controls with a number the model can refer to.
_OBSERVE_JS = r"""
() => {
  document.querySelectorAll('[data-quoll-ref]').forEach(e => e.removeAttribute('data-quoll-ref'));
  const sel = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=link],[role=tab],[role=menuitem],[role=checkbox],[onclick],[contenteditable=true]';
  const out = []; let n = 0, skipped = 0;
  for (const e of document.querySelectorAll(sel)) {
    const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    if (r.width < 2 || r.height < 2 || s.visibility === 'hidden' || s.display === 'none' || e.disabled) continue;
    if (n >= 120) { skipped++; continue; }
    e.setAttribute('data-quoll-ref', ++n);
    const type = (e.getAttribute('type') || '').toLowerCase();
    const label = (e.getAttribute('aria-label') || (e.labels && e.labels[0] && e.labels[0].innerText) ||
      e.innerText || e.placeholder || e.title || e.name ||
      (['submit','button'].includes(type) ? e.value : '') || '').trim().replace(/\s+/g, ' ').slice(0, 90);
    const item = {ref: n, tag: e.tagName.toLowerCase(), label};
    if (type) item.type = type;
    if (e.href) item.href = e.href;
    if (e.tagName === 'SELECT') item.options = [...e.options].slice(0, 20).map(o => o.text.trim());
    out.push(item);
  }
  return {elements: out, skipped, text: (document.body ? document.body.innerText : '').replace(/\n{3,}/g, '\n\n').slice(0, 2500)};
}
"""

# Read again at the moment of acting, so a page can't swap a control after it was judged.
_INFO_JS = r"""
e => {
  const f = e.form || e.closest('form');
  const type = (e.getAttribute('type') || '').toLowerCase();
  const t = e.tagName;
  const fields = f ? [...f.elements].filter(x => !['hidden','submit','button'].includes(x.type) && x.tagName !== 'BUTTON') : [];
  const search = f && (f.getAttribute('role') === 'search' || !!f.querySelector('input[type=search]') ||
    (fields.length === 1 && /^(q|s|query|search|keyword|term)$/i.test(fields[0].name || '')));
  return {
    label: (e.getAttribute('aria-label') || e.innerText || e.value || e.name || '').trim().replace(/\s+/g, ' ').slice(0, 120),
    type, href: e.href || '', name: e.name || '', auto: e.autocomplete || '',
    submits: !!f && ((t === 'BUTTON' && (type === '' || type === 'submit')) || (t === 'INPUT' && ['submit','image'].includes(type))),
    inForm: !!f, search: !!search, formAction: f ? (f.getAttribute('action') || '') : '',
  };
}
"""


class BrowserSession:
    def __init__(self, engine, profile_dir: Path):
        self.engine = engine
        self.profile_dir = profile_dir
        self._pw = self._ctx = self.page = None
        self._shots: asyncio.Task | None = None
        self.visible = False
        self.ai_driving = False   # scope is enforced on page navigations while True
        self._dialogs: list[str] = []
        self.labels: dict[int, str] = {}   # for a readable activity log
        self.last_shot: dict | None = None

    @property
    def running(self) -> bool:
        return self._ctx is not None

    def state(self) -> dict:
        return {"running": self.running, "visible": self.visible,
                "url": self.page.url if self.page else "", "ai_driving": self.ai_driving}

    # --- lifecycle ---------------------------------------------------------
    async def start(self, visible: bool = True):
        if self.running:
            if visible == self.visible:
                return
            await self.stop()
        from playwright.async_api import async_playwright
        self._pw = await async_playwright().start()
        opts = dict(
            headless=not visible,
            proxy={"server": f"http://127.0.0.1:{self.engine.browser_proxy.port}"},
            ignore_https_errors=True,   # certificates come from Quoll's own CA
            service_workers="block",    # they would hide requests from the proxy
            accept_downloads=False,
            viewport={"width": 1280, "height": 800},
        )
        errors = []
        for channel in (None, "chrome", "msedge"):  # bundled Chromium, else an installed browser
            extra = {"channel": channel} if channel else {}
            try:
                self._ctx = await self._pw.chromium.launch_persistent_context(
                    str(self.profile_dir), **opts, **extra)
                break
            except Exception as exc:
                errors.append(str(exc).splitlines()[0])
        if not self._ctx:
            await self._pw.stop()
            self._pw = None
            raise GuardError("Couldn't start a browser. Run: python -m playwright install chromium "
                             f"({errors[0]})")
        self.visible = visible
        self._ctx.on("page", self._adopt)
        self._ctx.on("close", lambda *_: self._closed())
        self._adopt(self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page())
        self._shots = asyncio.create_task(self._shoot())
        await self._changed()

    def _adopt(self, page):
        self.page = page
        page.on("dialog", self._on_dialog)
        page.on("close", lambda *_: self._page_gone(page))

    def _page_gone(self, page):
        if self._ctx and self.page is page:
            rest = [p for p in self._ctx.pages if p is not page]
            self.page = rest[-1] if rest else None

    async def _on_dialog(self, dialog):
        if self.visible and not self.ai_driving:
            return  # the person at the keyboard answers it
        self._dialogs.append(f"{dialog.type}: {dialog.message[:300]} (dismissed)")
        try:
            await dialog.dismiss()
        except Exception:
            pass

    def _closed(self):
        self._ctx = self.page = None
        if self._shots:
            self._shots.cancel()
        asyncio.ensure_future(self._changed())

    async def stop(self):
        ctx, pw = self._ctx, self._pw
        self._pw = None
        if ctx:
            try:
                await ctx.close()
            except Exception:
                pass
        self._ctx = self.page = None
        if self._shots:
            self._shots.cancel()
        if pw:
            await pw.stop()
        await self._changed()

    async def _changed(self):
        await self.engine.emit("browser", self.state())

    async def _shoot(self):
        previous = None
        while self.running:
            try:
                if self.page and self.engine.hub.clients:
                    img = await self.page.screenshot(type="jpeg", quality=55, timeout=4000)
                    if img != previous:
                        previous = img
                        self.last_shot = {"image": base64.b64encode(img).decode(), "url": self.page.url}
                        await self.engine.emit("shot", self.last_shot)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            await asyncio.sleep(0.8)

    # --- actions (each returns the new page state) -------------------------
    def _need_page(self):
        if not self.page:
            raise GuardError("the browser is closed")
        return self.page

    async def observe(self) -> dict:
        page = self._need_page()
        for attempt in range(3):  # a page can navigate while we read it
            try:
                data = await page.evaluate(_OBSERVE_JS)
                title = await page.title()
                break
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.6)
        elements = []
        for e in data["elements"]:
            e["label"] = redact_text(e["label"])
            if "href" in e:
                host = urlsplit(e["href"]).hostname
                if host and not self.engine.interceptor.ai_allowed(host):
                    e["out_of_scope"] = True
                e["href"] = redact_text(e["href"])[:200]
            elements.append(e)
        self.labels = {e["ref"]: e["label"] for e in elements}
        out = {"url": redact_text(page.url), "title": title, "text": redact_text(data["text"]),
               "elements": elements}
        if data["skipped"]:
            out["more_elements"] = data["skipped"]
        if any(e.get("type") == "password" for e in elements):
            out["note"] = "Login form on this page. If you need to be signed in, call ask_user_to_log_in."
        if self._dialogs:
            out["dialogs"], self._dialogs = self._dialogs, []
        return out

    async def _settle(self):
        page = self._need_page()
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15000)
            await page.wait_for_load_state("networkidle", timeout=2500)
        except Exception:
            pass
        await asyncio.sleep(self.engine.settings["ai_delay"])

    async def goto(self, url: str) -> dict:
        page = self._need_page()
        if "://" not in url:
            url = "https://" + url
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            raise GuardError("only http and https addresses can be opened")
        self.engine.require_scope(parts.hostname or "")
        if is_destructive(parts.path, parts.query):
            await self.engine.confirm("destructive", f"Open {url}", "The address looks like it changes or ends something.")
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await self._settle()
        return await self.observe()

    async def back(self) -> dict:
        await self._need_page().go_back(timeout=15000)
        await self._settle()
        return await self.observe()

    async def scroll(self, direction: str = "down") -> dict:
        await self._need_page().mouse.wheel(0, -700 if direction == "up" else 700)
        await self._settle()
        return await self.observe()

    async def _element(self, ref: int):
        loc = self._need_page().locator(f'[data-quoll-ref="{int(ref)}"]')
        if await loc.count() != 1:
            raise GuardError(f"element {ref} is gone. Read the page again.")
        return loc, await loc.evaluate(_INFO_JS, timeout=4000)

    async def _check_submit(self, info: dict, what: str):
        if is_destructive(info["label"], info["href"], info["formAction"], info["name"]):
            await self.engine.confirm("destructive", what, f"On {self.page.url}")
        elif info["inForm"] and not info["search"]:
            await self.engine.confirm("write", what, f"This sends a form on {self.page.url}")

    async def click(self, ref: int) -> dict:
        loc, info = await self._element(ref)
        if info["href"].startswith(("http:", "https:")):
            self.engine.require_scope(urlsplit(info["href"]).hostname or "")
        what = f"Click “{info['label'] or info['name'] or 'element'}”"
        if info["submits"]:
            await self._check_submit(info, what)
        elif is_destructive(info["label"], info["href"], info["name"]):
            await self.engine.confirm("destructive", what, f"On {self.page.url}")
        await loc.click(timeout=6000)
        await self._settle()
        return await self.observe()

    async def type(self, ref: int, text: str, submit: bool = False) -> dict:
        loc, info = await self._element(ref)
        if info["type"] in ("password", "file") or info["auto"].startswith(("cc-", "one-time", "current-p", "new-p")):
            raise GuardError("passwords, codes, card details and files are for the user to enter")
        if submit:
            await self._check_submit(info, f"Send “{text[:80]}” in {info['name'] or info['label'] or 'a form'}")
        await loc.fill(str(text), timeout=6000)
        if submit:
            await loc.press("Enter", timeout=6000)
        await self._settle()
        return await self.observe()

    async def select(self, ref: int, option: str) -> dict:
        loc, _ = await self._element(ref)
        await loc.select_option(label=str(option), timeout=6000)
        await self._settle()
        return await self.observe()

    async def wait_for_login(self) -> dict:
        if not self.visible:
            raise GuardError("the browser window is hidden, so nobody can log in. Continue without an account, "
                             "and tell the user to turn on “Show the browser window”.")
        self.ai_driving = False   # sign-in may pass through other hosts
        try:
            ok = await self.engine.approvals.ask(
                "login", "Log in using the browser window, then choose Continue",
                "The AI is paused and can't see what you type.", timeout=900)
        finally:
            self.ai_driving = True
        if not ok:
            raise GuardError("the user skipped logging in. Continue without an account.")
        host = urlsplit(self._need_page().url).hostname or ""
        self.engine.require_scope(host)
        return await self.observe()
