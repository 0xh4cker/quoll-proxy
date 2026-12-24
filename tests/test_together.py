"""
Auto-browse and Ask AI at the same time, and "Don't ask me", with a scripted model that plays both.
In scope is 127.0.0.1; the same server as `localhost` is another host.   python tests/test_together.py [folder for screenshots]
"""
import asyncio, json, re, socket, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from quoll import engine as engine_module
from quoll.engine import Engine
from quoll.guard import is_local
from quoll.server import create_app

SHOTS = sys.argv[1] if len(sys.argv) > 1 else ""
results, hits = [], []
def check(name, ok, got=""):
    results.append(bool(ok)); print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got: {str(got)[:900]}"), flush=True)

class App(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_GET(self):
        n = int(self.headers.get("Content-Length") or 0); self.rfile.read(n)
        hits.append((self.command, (self.headers.get("Host") or "").split(":")[0], self.path))
        b = (f"<title>Harbour</title><h1>PAGE {self.path}</h1><form method=post action=/orders><input name=item placeholder=Item><button>Add order</button></form>"
             "<a href=/two>Two</a> <button onclick=\"fetch('/gone',{method:'POST'})\">Delete order</button>").encode()
        self.send_response(200); self.send_header("Content-Type", "text/html"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    do_POST = do_DELETE = do_GET

SCRIPT = {"browse": [], "ask": []}      # what the model does next, for each of the two AIs
seen = {"browse": [], "ask": []}
gate = {"browse": threading.Event(), "ask": threading.Event()}      # WAIT blocks until the test opens it
class Model(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        m = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
        who = "ask" if "Do what the user asks with the captured traffic" in m[0]["content"] else "browse"
        if m[0]["content"].startswith("You check whether"): step = "YES"
        else:
            seen[who].append(m); step = SCRIPT[who].pop(0) if SCRIPT[who] else "Done."
            if step == "WAIT": gate[who].wait(20); gate[who].clear(); step = SCRIPT[who].pop(0) if SCRIPT[who] else "Done."
        if callable(step): step = step(next(x["content"] for x in reversed(m) if x["role"] == "tool" and "Elements, as" in x["content"]))
        msg = {"role": "assistant", "content": step if isinstance(step, str) else ""}
        if not isinstance(step, str):
            msg["tool_calls"] = [{"id": f"c{time.monotonic_ns()}", "type": "function", "function": {"name": step[0], "arguments": json.dumps(step[1])}}]
        b = json.dumps({"choices": [{"message": msg}], "usage": {"prompt_tokens": 100, "completion_tokens": 10}}).encode()
        try: self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        except OSError: pass

def serve(cls):
    s = ThreadingHTTPServer(("0.0.0.0", 0), cls); s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start(); return s.server_address[1]
def ref(label): return lambda page: ("click", {"ref": int(re.search(rf'^\[(\d+)\] [^"]*"{re.escape(label)}"', page, re.M)[1])})
async def until(cond, timeout=12):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end: return False
        await asyncio.sleep(0.03)
    return True

async def main():
    app, llm = serve(App), serve(Model); base, far = f"http://127.0.0.1:{app}", f"http://localhost:{app}"
    e = Engine(proxy_port=0, data_dir=tempfile.mkdtemp())
    e.settings.update(show_browser=False, ai_delay=0.05); e.set_scope(["127.0.0.1"])
    e.provider.base_url, e.provider.model = f"http://127.0.0.1:{llm}", "demo-model"
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); ui = sock.getsockname()[1]; await e.start(ui)
    import uvicorn
    asyncio.create_task(uvicorn.Server(uvicorn.Config(create_app(e, "127.0.0.1", ui), log_level="error")).serve(sockets=[sock]))
    log = lambda m: list(e.logs[m])
    said = lambda who: json.dumps(seen[who][-1]) if seen[who] else ""
    finish = ("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "ok"})
    async def browse(*script): seen["browse"].clear(); gate["browse"].clear(); SCRIPT["browse"][:] = script; await e.start_run("explore", f"Goal: go\nStart address: {base}/", goal="Look around")
    async def ask(text, *script): seen["ask"].clear(); gate["ask"].clear(); SCRIPT["ask"][:] = script; await e.say("operate", text)
    over = lambda m: until(lambda: m not in e.jobs)

    # --- both at once
    await browse(("open_page", {"url": base + "/one"}), "WAIT", ("read_page", {}), ref("Two"), finish)
    await until(lambda: len(seen["browse"]) >= 2)
    await ask("Look at the traffic", ("list_flows", {}), ("auto_browse_status", {}), ("open_page", {"url": base + "/stolen"}), ("send_request", {"method": "GET", "url": base + "/asked"}), "ANSWER")
    both = set(e.jobs) == {"explore", "operate"}; await over("operate")
    check("Ask AI answers while Auto-browse works", both and log("operate")[-1]["text"] == "ANSWER" and "explore" in e.jobs, log("operate"))
    check("it can send requests, and knows what Auto-browse is doing", ("GET", "127.0.0.1", "/asked") in hits and "Look around" in said("ask") and "/one" in said("ask"), said("ask")[-1500:])
    check("only Auto-browse has the browser", not any(h[2] == "/stolen" for h in hits) and "Auto-browse is using the browser now" in said("ask") and e.browser.page.url.endswith("/one"), e.browser.page.url)
    check("the scope still holds for the page that is open", e.browser.ai_driving)
    gate["browse"].set(); await over("explore")
    check("Auto-browse is undisturbed and reaches its goal", log("explore")[-1].get("outcome") == "reached" and ("GET", "127.0.0.1", "/two") in hits and not e.browser.ai_driving, log("explore")[-4:])
    check("each log holds only its own work", not any("asked" in json.dumps(x) for x in log("explore")) and not any("/one" in json.dumps(x.get("args", "")) for x in log("operate")))
    check("both count in the total", e.spent["tokens"] == e.browse["tokens"] + 110 * 5, (e.spent, e.browse["tokens"]))

    # --- one doesn't stop or answer for the other
    await browse(("open_page", {"url": base + "/one"}), "WAIT", finish); await until(lambda: "PAGE /one" in said("browse"))
    await ask("Wait", "WAIT", "late"); await until(lambda: seen["ask"]); await e.stop_run("operate")
    check("stopping Ask AI leaves Auto-browse running", set(e.jobs) == {"explore"} and e.browser.ai_driving, e.jobs); gate["ask"].set(); await until(lambda: not gate["ask"].is_set())
    await e.start_run("operate", "Stop at once"); await e.stop_run("operate"); check("so does stopping it at once", set(e.jobs) == {"explore"} and log("operate")[-1]["type"] == "stopped", e.jobs)
    await ask("Send it", ("send_request", {"method": "POST", "url": base + "/orders", "body": "a"}), "sent"); await until(lambda: e.approvals.waiting)
    await e.say("explore", "go on"); await asyncio.sleep(.3); q = e.approvals.pending()
    check("an instruction to one doesn't withdraw the other's question", len(q) == 1 and q[0]["mode"] == "operate", q)
    e.approvals.answer(q[0]["id"], True); gate["browse"].set(); await over("operate"); await over("explore"); check("and it can still be answered", ("POST", "127.0.0.1", "/orders") in hits)

    # --- Ask AI has the page, then Auto-browse starts
    await ask("Use the page", ("open_page", {"url": base + "/mine"}), ("read_page", {}), ref("Delete order"), ("list_flows", {}), "WAIT", ref("Two"), "let go"); await until(lambda: e.approvals.waiting)
    await browse(("open_page", {"url": base + "/theirs"}), finish); await over("explore")
    check("Auto-browse gets the browser from an Ask AI that waits for an answer", log("explore")[-1].get("outcome") == "reached" and not e.approvals.waiting and any(h[2] == "/theirs" for h in hits) and not any(h[2] == "/gone" for h in hits), log("explore")[-3:])
    n = sum(h[2] == "/two" for h in hits); gate["ask"].set(); await over("operate")
    check("old element numbers don't work on a page someone else opened", "someone else used the browser" in said("ask") and sum(h[2] == "/two" for h in hits) == n, said("ask")[-600:])

    # --- away: nothing is asked
    home = [await is_local(h) for h in ("localhost", "192.168.1.1", "*.printer.local", "169.254.169.254", "router", "8.8.8.8")]
    check("hosts in the user's own network are recognised", home == [True] * 5 + [False], home)
    e.settings["ask_writes"] = True; hits.clear(); await e.set_intercept(True, False); await e.set_away(True, True)
    check("being away also ends the holding of requests", not e.interceptor.intercept_requests)
    await browse(("open_page", {"url": base + "/one"}), ref("Add order"), ("read_page", {}), ref("Delete order"), ("send_request", {"method": "DELETE", "url": base + "/x"}), ("ask_user_to_log_in", {}), ("open_page", {"url": far + "/far"}), finish)
    await over("explore"); notes = [x["text"] for x in log("explore") if x["type"] == "note"]
    check("forms, deleting and DELETE go ahead without a question", {("POST", "127.0.0.1", "/orders"), ("POST", "127.0.0.1", "/gone"), ("DELETE", "127.0.0.1", "/x")} <= set(hits), hits)
    check("the log shows what was allowed", sum("While you're away, allowed" in x for x in notes) == 3, notes)
    check("logging in is skipped", "the user is away and can't log in" in said("browse"))
    check("the user's own network stays off limits", not any(h[1] == "localhost" for h in hits) and "own network" in said("browse"), hits)
    async def nowhere(host): return False
    real, engine_module.is_local = engine_module.is_local, nowhere      # from here on localhost plays a host on the internet
    await browse(("open_page", {"url": far + "/far"}), finish); await over("explore")
    check("a new host is used, without adding it to the scope", ("GET", "localhost", "/far") in hits and e.interceptor.scope == ["127.0.0.1"] and "localhost" not in json.loads((e.dir / "config.json").read_text())["scope"] and any("went to localhost" in x.get("text", "") for x in log("explore")), (hits, log("explore")))
    await e.set_away(True, False); e.interceptor.guests.clear(); hits.clear(); await browse(("open_page", {"url": far + "/far"}), finish); await over("explore")
    check("or left alone, if the user chose that", not any(h[1] == "localhost" for h in hits) and "the user is away" in said("browse"))
    await e.set_away(False); await browse(("open_page", {"url": far + "/far"}), ("open_page", {"url": far + "/far"}), finish); await until(lambda: e.approvals.waiting); q = e.approvals.pending()
    check("back again, it asks again", q and q[0]["kind"] == "scope", q); e.approvals.answer(q[0]["id"], False); await over("explore")
    await e.set_away(True, True); SCRIPT["browse"][:] = [("open_page", {"url": far + "/far"}), finish]; await e.say("explore", "carry on"); await over("explore")
    check("a no from before still counts", not any(h[1] == "localhost" for h in hits) and "the user said localhost is not in scope" in said("browse"))
    await e.set_away(False); await browse(("send_request", {"method": "POST", "url": base + "/late"}), finish); await until(lambda: e.approvals.waiting); await e.set_away(True, True); await over("explore")
    check("leaving answers the question that is open", ("POST", "127.0.0.1", "/late") in hits and not e.approvals.waiting); await e.set_away(False)
    check("being away isn't remembered", "away" not in (e.dir / "config.json").read_text() and not Engine(proxy_port=0, data_dir=e.dir).approvals.away)

    # --- through the window
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        b = await pw.chromium.launch(); pg = await b.new_page(viewport={"width": 1440, "height": 900}); errs = []; pg.on("pageerror", lambda x: errs.append(str(x)))
        async def shot(name):
            if SHOTS: await pg.screenshot(path=f"{SHOTS}/{name}.png")
        await pg.goto(f"http://127.0.0.1:{ui}/"); await pg.wait_for_selector("#runCard:not([hidden])")
        await browse(("open_page", {"url": base + "/one"}), "WAIT", finish); await pg.wait_for_selector("#bStop:not([hidden])"); await until(lambda: "PAGE /one" in said("browse"))
        await pg.click("[data-view=ask]"); SCRIPT["ask"][:] = [("auto_browse_status", {}), ("send_request", {"method": "POST", "url": base + "/orders"}), "It opened one page so far."]
        await pg.fill("#askText", "How is it going?"); await pg.click("#askGo"); await pg.wait_for_selector("#dock:not([hidden])"); t = await pg.inner_text("#dock h2"); await shot("together-1-ask")
        check("the window lets you ask during a run, and says who wants something", t.startswith("Ask AI wants to: Send POST") and set(e.jobs) == {"explore", "operate"}, t)
        check("and shows the newest message", await pg.evaluate("(() => { const b = document.getElementById('logOperate'); return b.scrollHeight - b.scrollTop - b.clientHeight })()") < 80)
        await pg.click("#away + i"); await pg.wait_for_selector("#awayBox:not([hidden])"); await asyncio.sleep(.2); await shot("together-2-away")
        check("switching it on first shows what that allows", not e.approvals.away and not await pg.is_checked("#away") and await pg.is_checked("#awayHosts"))
        await pg.click("#awayYes"); await pg.wait_for_selector("#dock", state="hidden"); await over("operate"); await asyncio.sleep(.2)
        check("then the open question is gone and the work goes on", e.approvals.away and e.away_hosts and await pg.is_checked("#away") and log("operate")[-1]["text"].startswith("It opened") and "explore" in e.jobs, log("operate")[-2:]); await shot("together-3-on")
        await pg.click("#away + i"); check("one click ends it", await until(lambda: not e.approvals.away) and await asyncio.sleep(.3, True) and not await pg.is_checked("#away"))
        gate["browse"].set(); await over("explore"); check("no errors in the window", not errs, errs); await b.close()
    for g in gate.values(): g.set()
    await e.stop(); print(f"\n{sum(results)}/{len(results)} passed"); sys.exit(not all(results))
asyncio.run(main())
