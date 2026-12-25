"""
Copying out of the window: selections, the Copy buttons, and text on the live page.   python tests/test_copy.py [folder for screenshots]
"""
import asyncio, socket, subprocess, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from quoll.engine import Engine
from quoll.server import create_app

SHOTS = sys.argv[1] if len(sys.argv) > 1 else ""
results, hits = [], []
def check(name, ok, got=""):
    results.append(bool(ok)); print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got: {str(got)[:700]}"), flush=True)

class App(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)); hits.append((self.command, self.path, self.headers.get("X-Odd"), body))
        b = b"""<title>Copy</title><body style="font:20px sans-serif;margin:20px"><p id=w>Marmalade</p><input id=i value="tamarind"><br><input id=p type=password value="hunter2"></body>"""
        if self.path.startswith("/api"): b = b'{"orders":[{"id":1042}]}'
        self.send_response(200); self.send_header("Content-Type", "application/json" if self.path.startswith("/api") else "text/html"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    do_POST = do_GET

async def main():
    s = ThreadingHTTPServer(("127.0.0.1", 0), App); s.daemon_threads = True; threading.Thread(target=s.serve_forever, daemon=True).start(); base = f"http://127.0.0.1:{s.server_address[1]}"
    e = Engine(proxy_port=0, data_dir=tempfile.mkdtemp()); e.settings.update(show_browser=False); e.set_scope(["127.0.0.1"])
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); ui = sock.getsockname()[1]; await e.start(ui)
    import uvicorn
    asyncio.create_task(uvicorn.Server(uvicorn.Config(create_app(e, "127.0.0.1", ui), log_level="error")).serve(sockets=[sock]))
    body = "a='quoted' & $HOME\nsecond `line`"
    from quoll.models import Request
    async def flow(path, method="GET", body=""): return await e.repeater.send_built(Request(method=method, scheme="http", host="127.0.0.1", port=int(base.rsplit(":", 1)[1]), path=path, headers=[("X-Odd", "it's $(id)")], body=body.encode()))
    f = await flow("/api/orders?a[]=1", "POST", body)
    e.logs["operate"].append({"type": "final", "text": "The list is at **/api/orders**.", "mode": "operate"})
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        b = await pw.chromium.launch(); ctx = await b.new_context(viewport={"width": 1440, "height": 900}); await ctx.grant_permissions(["clipboard-read", "clipboard-write"])
        pg = await ctx.new_page(); errs = []; pg.on("pageerror", lambda x: errs.append(str(x)))
        clip = lambda: pg.evaluate("navigator.clipboard.readText()")
        await pg.goto(f"http://127.0.0.1:{ui}/"); await pg.click("[data-view=traffic]"); await pg.click("#rows tr"); await pg.wait_for_selector("#detail pre")
        await pg.click("#detail >> text='Copy address'"); check("the address", await clip() == base + "/api/orders?a[]=1", await clip())
        await pg.click("#detail [title='Copy the request']"); t = await clip(); check("the request, as it was sent", t.startswith("POST /api/orders?a[]=1 HTTP/1.1\n") and "X-Odd: it's $(id)" in t and t.endswith("\n\n" + body), t)
        await pg.click("#detail [title='Copy the response']"); t = await clip(); check("the response, not reformatted", t.startswith("HTTP/1.1 200 OK\n") and t.endswith('\n\n{"orders":[{"id":1042}]}'), t)
        if SHOTS: await pg.screenshot(path=f"{SHOTS}/copy-1.png")
        await pg.click("#detail >> text='Copy as curl'"); t = await clip(); before = hits[-1]; subprocess.run(["sh", "-c", t], capture_output=True, timeout=10)
        check("the curl command sends the same thing, with nothing run by the shell", len(hits) == 2 and hits[-1] == before, (t, hits))
        await pg.evaluate("navigator.clipboard.writeText('x')"); await pg.evaluate("void (navigator.clipboard.writeText = () => Promise.reject(1))")
        await pg.click("#detail >> text='Copy address'"); await asyncio.sleep(.1); check("the fallback works too", (await clip()).endswith("a[]=1"), await clip()); await pg.reload()

        # --- a selection stays while traffic comes in
        await pg.click("[data-view=traffic]"); await pg.wait_for_selector("#rows tr"); r = await pg.locator("#rows tr td:nth-child(4)").bounding_box()
        await pg.mouse.move(r["x"] + 6, r["y"] + 12); await pg.mouse.down(); await pg.mouse.move(r["x"] + 90, r["y"] + 12, steps=4); await pg.mouse.up(); n = await pg.locator("#rows tr").count()
        await flow("/api/new"); await asyncio.sleep(.4); await pg.keyboard.press("Control+c"); t = await clip()
        check("text in the list can be selected while requests come in", len(t) > 3 and t in "/api/orders?a[]=1" and await pg.locator("#rows tr").count() == n and not await pg.locator("#detail pre").count(), (t, n))
        await pg.mouse.click(700, 700); await asyncio.sleep(.3); check("the new ones show up after that", await pg.locator("#rows tr").count() == n + 1)
        await pg.click("#rows tr"); check("a click still opens a request", await pg.wait_for_selector("#detail pre"))
        await pg.click("[data-view=ask]"); await pg.click("#logOperate [title='Copy this text']"); check("the AI's answer", await clip() == "The list is at **/api/orders**.", await clip())

        # --- the live page
        await e.browser.start(False); await e.browser.user_nav("goto", base + "/page"); live = e.browser.page; await live.wait_for_selector("#p"); await pg.click("[data-view=browse]"); await pg.wait_for_selector("#shot"); await asyncio.sleep(.8)
        async def pick(sel, press, double=True):
            q, r = await live.locator(sel).bounding_box(), await pg.locator("#shot").bounding_box(); x, y = r["x"] + r["width"] * (q["x"] + 30) / 1280, r["y"] + r["height"] * (q["y"] + q["height"] / 2) / 800
            await (pg.mouse.dblclick if double else pg.mouse.click)(x, y); await pg.keyboard.press(press); await asyncio.sleep(.6); return await clip()
        t = await pick("#w", "Control+c"); check("selected text on the live page", t.strip() == "Marmalade", t)
        t = await pick("#i", "Control+c"); check("and in its fields", t == "tamarind", t)
        t = await pick("#p", "Control+c"); check("but not a password", t == "tamarind", t)
        await pg.evaluate("navigator.clipboard.writeText('x')"); t = await pick("#i", "Control+x"); check("cutting copies and removes it", t == "tamarind" and await live.input_value("#i") == "", (t, await live.input_value("#i")))
        await pg.keyboard.press("Control+v"); await asyncio.sleep(.5); check("and it can be pasted back", await live.input_value("#i") == "tamarind", await live.input_value("#i"))
        check("no errors in the window", not errs, errs); await b.close()
    await e.stop(); print(f"\n{sum(results)}/{len(results)} passed"); sys.exit(not all(results))
asyncio.run(main())
