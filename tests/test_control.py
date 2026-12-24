"""
Goals, new instructions while the AI works, and using the live page by hand.
Runs against a small local app and a scripted model.   python tests/test_control.py [folder for screenshots]
"""
import asyncio, json, os, socket, sys, tempfile, threading, time, re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from quoll.engine import Engine
from quoll.guard import GuardError
from quoll.server import create_app

SHOTS = sys.argv[1] if len(sys.argv) > 1 else None
results, hits, seen, SCRIPT, bad, judged, VERDICTS = [], [], [], [], [], [], []
def check(name, ok, detail=""):
    results.append(bool(ok)); print("PASS" if ok else "FAIL", name, "" if ok else detail, flush=True)

NAV = "<title>Harbour</title><body style='font:16px sans-serif;margin:0'><nav style='background:#1c4a4d;padding:12px'><a style='color:#fff;margin-right:14px' href=/>Home</a><a style='color:#fff' href=/orders>Orders</a></nav><main style='padding:20px'>"
class App(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def out(self, body, ctype="text/html"):
        b = body.encode(); self.send_response(200)
        for k, v in (("Content-Type", ctype), ("Content-Length", str(len(b)))): self.send_header(k, v)
        self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        hits.append(("GET", self.headers["Host"].split(":")[0], self.path))
        if self.path.startswith("/api/orders"): self.out('[{"id":1042}]', "application/json")
        elif self.path == "/orders": self.out(NAV + "<h1>Orders</h1><form method=post action=/orders><input name=item placeholder='Item name'><button>Add order</button></form><script>fetch('/api/orders?page=1')</script>")
        elif self.path.startswith("/moving"): self.out(NAV + "<h1 id=n>0</h1><script>let i=0;(function f(){n.textContent=++i;requestAnimationFrame(f)})()</script>")
        elif self.path == "/leave": self.send_response(302); self.send_header("Location", f"http://localhost:{self.server.server_address[1]}/other"); self.send_header("Content-Length", "0"); self.end_headers()
        elif self.path == "/other": self.out("<title>Other</title><h1>PARTNER-PAGE</h1>")
        elif self.path == "/form": self.out(NAV + f"<form method=post action='http://localhost:{self.server.server_address[1]}/join'><input name=q placeholder=Mail><button>Join us</button></form><script>fetch('http://localhost:{self.server.server_address[1]}/api/used').catch(()=>0)</script>")
        elif self.path == "/secret": self.out(NAV + "<h1>OFFSCOPE-PAGE</h1>")
        elif self.path == "/pad": self.out(NAV + """<div style='height:1800px'><h1>Pad</h1>
            <input id=t style='position:absolute;left:100px;top:200px;width:300px;height:30px'>
            <select id=s style='position:absolute;left:100px;top:260px;width:300px;height:30px'><option>Red<option>Green<option>Blue</select>
            <div id=d ondblclick='this.textContent=1' style='position:absolute;left:100px;top:320px;width:300px;height:40px;background:#cde'>0</div>
            <input id=r type=range min=0 max=100 value=0 style='position:absolute;left:100px;top:390px;width:300px'></div>""")
        else: self.out(NAV + "<h1>Home</h1>")
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        hits.append(("POST", "", body)); self.out(NAV + "<h1>Added</h1>")

class Model(BaseHTTPRequestHandler):
    """Plays SCRIPT. A step is text, a call, a list of calls, or a function of the last message."""
    def log_message(self, *a): pass
    def do_POST(self):
        msgs = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["messages"]
        if msgs[0]["content"].startswith("You check whether"):       # the goal check, a conversation of its own
            judged.append(msgs[1]["content"]); step = VERDICTS.pop(0) if VERDICTS else "YES"
            b = json.dumps({"choices": [{"message": {"role": "assistant", "content": step}}]}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        seen.append(msgs)
        waiting = []      # every tool call must be answered, in order, before anything else
        for a, m in zip([{}] + msgs, msgs):
            if m["role"] == "tool":
                if not waiting or waiting.pop(0) != m["tool_call_id"]: bad.append("stray tool result")
            elif waiting: bad.append("unanswered tool call"); waiting = []
            if m["role"] == "assistant": waiting = [c["id"] for c in m.get("tool_calls", [])]
        if waiting: bad.append("unanswered tool call")
        step = SCRIPT.pop(0) if SCRIPT else "Nothing left to do."
        if callable(step): step = step(msgs[-1]["content"])
        if step == "SLOW": time.sleep(4); step = ("open_page", {"url": "http://127.0.0.1:1/never"})
        msg = {"role": "assistant", "content": step if isinstance(step, str) else None}
        if not isinstance(step, str):
            msg["tool_calls"] = [{"id": f"c{len(seen)}-{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                                 for i, (n, a) in enumerate(step if isinstance(step, list) else [step])]
        b = json.dumps({"choices": [{"message": msg}]}).encode()
        try: self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        except OSError: pass

def serve(cls):
    s = ThreadingHTTPServer(("0.0.0.0", 0), cls); s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start(); return s.server_address[1]
def ref(label, tool="click", **kw): return lambda page: (tool, {"ref": int(re.search(rf'^\[(\d+)\] [^"]*"{re.escape(label)}"', page, re.M)[1]), **kw})
async def until(cond, timeout=10):
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end: return False
        await asyncio.sleep(0.03)
    return True
async def refused(coro):
    try: await coro; return ""
    except GuardError as x: return str(x)

async def main():
    app, llm = serve(App), serve(Model); base = f"http://127.0.0.1:{app}"
    e = Engine(proxy_port=0, data_dir=tempfile.mkdtemp())
    e.settings.update(show_browser=False, ai_delay=0.05); e.set_scope(["127.0.0.1"])
    e.provider.base_url, e.provider.model = f"http://127.0.0.1:{llm}", "demo-model"
    sock = socket.socket(); sock.bind(("127.0.0.1", 0)); ui = sock.getsockname()[1]
    await e.start(ui)
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(create_app(e, "127.0.0.1", ui), log_level="error")); asyncio.create_task(server.serve(sockets=[sock]))
    log = lambda: list(e.logs["explore"])
    said = lambda i=-1: json.dumps(seen[i])
    async def begin(goal, *script, steps=30):
        SCRIPT[:] = script; await e.start_run("explore", f"Goal: {goal}\nStart address: {base}/", steps, goal)
    async def done(): return await until(lambda: not e.running, 20)

    # --- goals
    flow_id = lambda _: ("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "The list is at `/api/orders`.", "evidence": [next(f["id"] for f in e.history.list(limit=99) if "/api/orders" in f["url"])]})
    await begin("Find the orders API", ("update_plan", {"steps": [{"text": "Open orders", "status": "doing"}, {"text": "Read the traffic", "status": "todo"}]}),
                ("open_page", {"url": base + "/orders"}), ("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "x", "evidence": [99999]}), "I think I am done", flow_id)
    await done(); last = log()[-1]
    check("a goal run ends with an outcome and evidence", last["type"] == "final" and last.get("outcome") == "reached" and last["evidence"], last)
    check("made-up evidence is refused", any(x["type"] == "result" and x["name"] == "finish_goal" and not x["ok"] for x in log()))
    check("the AI can't end a goal by just stopping", "The goal isn't reached yet, so the run goes on" in said())
    check("the goal check sees the goal, the claim, the proof and the page", all(x in judged[-1] for x in ("Find the orders API", "The list is at", "1042", "Add order")), judged[-1][:1500])
    check("the plan is shown", e.status()["run"]["plan"][0] == {"text": "Open orders", "status": "doing"})
    check("the goal is in the first message", "Find the orders API" in seen[0][1]["content"])
    SCRIPT[:] = [("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "Second answer"})]; n = len(seen)
    await e.say("explore", "Now look at the home page"); await done()
    check("an instruction after the end carries on the same conversation", "Second answer" in log()[-1]["text"] and "Now look at the home page" in said() and "Find the orders API" in said() and len(seen) == n + 1)
    VERDICTS[:] = ["**No.** Only the first page was checked.", "YES, all shown."]; n = len(judged)
    await begin("Check every page", ("open_page", {"url": base + "/orders"}), flow_id, flow_id, ("open_page", {"url": base + "/orders?page=2"}), flow_id); await done()
    told = [x["text"] for x in log() if x["type"] == "result" and x["name"] == "finish_goal"]
    check("a claim that isn't proven is sent back, and the run goes on", len(judged) == n + 2 and "Only the first page was checked" in told[0] and "before you claim it again" in told[1] and told[2] == "Confirmed" and log()[-1]["outcome"] == "reached", told)
    wall = ("report_blocker", {"blocker": "No account", "needed": "Log in once"}); tries = [("list_flows", {"limit": i + 1}) for i in range(8)]
    await begin("Read my profile", wall, *tries[:2], wall, wall, *tries[2:4], wall, *tries[4:6], wall); await done()
    told = [x["ok"] for x in log() if x["type"] == "result" and x["name"] == "report_blocker"]
    check("it may ask for help only after hitting the wall three times", told == [False] * 4 + [True] and log()[-1]["outcome"] == "blocked" and "Log in once" in log()[-1]["text"] and e.status()["run"]["ended"] == "blocked", (told, log()[-1]))
    SCRIPT[:] = [("list_flows", {}), flow_id]; await e.say("explore", "I logged in, carry on"); await done()
    check("and carries on once the user helped", log()[-1]["outcome"] == "reached" and "I logged in" in judged[-1])
    await begin("Never ends", *[("list_flows", {})] * 9, steps=3); await done()
    check("the step limit still ends a goal", log()[-1].get("outcome") == "limit", log()[-1])
    await e.start_run("explore", "Browse", 5); n = len(seen); await done()
    check("without a goal it still just explores", "outcome" not in log()[-1] and "like a thorough new user" in seen[n][0]["content"])

    # --- new instructions while it works
    await begin("Look around", "SLOW", ("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "Changed course"}))
    n = len(seen); await until(lambda: len(seen) > n); t0 = time.monotonic()
    await e.say("explore", "Skip that, only look at orders"); await until(lambda: len(seen) > n + 1); took = time.monotonic() - t0
    check("an instruction cuts in while the model is thinking", took < 1.5 and "only look at orders" in said(), took)
    await done(); check("and the abandoned answer is never acted on", "never" not in json.dumps(log()) and "Changed course" in log()[-1]["text"], log())
    n = len(hits)
    await begin("Add an order", ("open_page", {"url": base + "/orders"}), ref("Add order"), ("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "ok"}))
    asked = await until(lambda: e.approvals.waiting); await e.say("explore", "Don't add anything"); await done()
    check("an instruction replaces a waiting question, and the form isn't sent", asked and not e.approvals.waiting and not any(h[0] == "POST" for h in hits[n:]) and "gave a new instruction" in said())
    n = len(hits)
    await begin("Two at once", [("open_page", {"url": base + "/orders"}), ("open_page", {"url": base + "/second"})], ("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "ok"}))
    await until(lambda: any(h[2] == "/orders" for h in hits[n:])); await e.say("explore", "Stop there"); await done()
    check("actions already queued are skipped", not any(h[2] == "/second" for h in hits[n:]) and "user stepped in" in said(), hits[n:])

    # --- taking over the browser
    inp = e.browser.user_input
    await begin("Read", ("open_page", {"url": base + "/orders"}), "SLOW", ("read_page", {}), ("go_back", {}), ("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "ok"}))
    n = len(seen); await until(lambda: len(seen) >= n + 2)
    check("the page is the AI's while it works", not e.user_may_drive())
    await e.take_control(); n = len(seen); await asyncio.sleep(0.7)
    check("taking over pauses the AI", e.paused and e.user_may_drive() and len(seen) == n)
    await e.browser.user_nav("goto", f"http://localhost:{app}/secret"); await e.browser.page.wait_for_selector("h1")
    check("the user may leave the scope by hand", "OFFSCOPE" in await e.browser.page.inner_text("h1"))
    await e.hand_back(); await until(lambda: e.approvals.waiting); asked = e.approvals.pending()[0]; e.approvals.answer(asked["id"], False); await done()
    check("reading it needs the user's word that it is in scope", asked["kind"] == "scope" and asked["title"] == "Is localhost in your scope?" and e.interceptor.scope == ["127.0.0.1"], asked)
    check("the AI is told, and can't read the page that was left open", "handed it back" in json.dumps(seen[n]) and "a page outside the scope" in json.dumps(seen[n]) and not any("OFFSCOPE" in json.dumps(m) or "/secret" in json.dumps(m) for m in seen))
    await begin("Pause", ("open_page", {"url": base + "/orders"}), "SLOW"); n = len(seen); await until(lambda: len(seen) >= n + 2)
    await e.take_control(); await e.stop_run(); check("Stop works while paused", not e.running and not e.paused)
    await begin("Log in", ("open_page", {"url": base + "/orders"}), ("ask_user_to_log_in", {}), ("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "ok"}))
    await until(lambda: e.approvals.waiting); box = await e.browser.page.locator("input[name=item]").bounding_box()
    p = {"x": (box["x"] + 9) / 1279, "y": (box["y"] + 9) / 799}
    free = e.user_may_drive(); await inp([{"type": "down", **p}, {"type": "up", **p}, {"type": "text", "text": "HANDTYPED"}])
    typed = await e.browser.page.input_value("input[name=item]"); e.approvals.answer(next(iter(e.approvals.waiting)), True); await done()
    check("login works by hand with the window hidden, unseen by the model", free and typed == "HANDTYPED" and "HANDTYPED" not in said(), typed)
    check("bad keys, input and addresses are refused", all([await refused(inp([{"type": "key", "key": "Enter+x"}])), await refused(inp([{"type": "eval"}])), await refused(e.browser.user_nav("goto", "file:///etc/passwd")), await refused(e.browser.user_nav("goto", "javascript:1"))]))

    # --- leaving the scope: the user decides
    far = f"http://localhost:{app}"; finish = ("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "ok"})
    hosts = lambda: [f["url"] for f in e.history.list(limit=99) if f["host"] == "localhost" and f["state"] == "completed"]
    async def scoped(goal, answer, *steps):
        """Run, and answer the first question about the scope. Returns it, and what had been sent there before the answer."""
        e.set_scope(["127.0.0.1"]); e.history.clear(); await begin(goal, *steps); await until(lambda: e.approvals.waiting); q = e.approvals.pending()[0]; before = hosts()
        if answer is not None: e.approvals.answer(q["id"], answer); await done()
        return q, before
    q, before = await scoped("Address", True, ("open_page", {"url": far + "/other"}), finish)
    check("a new host is asked about, not blocked", q["kind"] == "scope" and far + "/other" in q["detail"] and not before, (q, before))
    check("yes adds it to the scope and the page opens", e.interceptor.scope == ["127.0.0.1", "localhost"] and "PARTNER-PAGE" in said() and any("added localhost" in x.get("text", "") for x in log()), (e.interceptor.scope, list(log())[-4:]))
    q, before = await scoped("Redirect", True, ("open_page", {"url": base + "/leave"}), finish)
    check("a redirect to a new host waits for the answer, then goes on", "/other" in q["detail"] and not before and "PARTNER-PAGE" in said(), (q, before, list(log())[-4:]))
    q, before = await scoped("Request", True, ("send_request", {"method": "GET", "url": far + "/other"}), finish)
    check("so does a direct request", not before and "PARTNER-PAGE" in said() and "GET " + far in q["detail"], q)
    q, before = await scoped("No", False, ("open_page", {"url": far + "/other"}), ("send_request", {"method": "GET", "url": far + "/other"}), ("open_page", {"url": base + "/leave"}), finish)
    check("no is remembered: it isn't asked again and nothing is sent", not hosts() and e.interceptor.scope == ["127.0.0.1"] and "PARTNER-PAGE" not in said() and said().count("the user said localhost is not in scope") >= 3, (hosts(), said()[-900:]))
    q, _ = await scoped("Course", None, ("open_page", {"url": far + "/other"}), finish); await e.say("explore", "leave that one"); await done()
    check("a new instruction replaces the question", not e.approvals.waiting and e.interceptor.scope == ["127.0.0.1"] and not hosts())
    e.settings["ask_writes"] = False; e.set_scope(["127.0.0.1"]); e.history.clear(); hits.clear()
    await begin("Form", ("open_page", {"url": base + "/form"}), ("list_flows", {}), ("read_page", {}), ref("Join us"), finish)
    await until(lambda: e.approvals.waiting); early = [h for h in hits if h[0] == "POST"]; e.approvals.answer(e.approvals.pending()[0]["id"], True); await done(); e.settings["ask_writes"] = True
    check("a form sent to a new host is stopped, and the AI is told to repeat it", not early and not [h for h in hits if h[0] == "POST"] and "do it again" in said(), (early, said()[-600:]))
    check("the AI learns which other hosts the app uses, by name only", "aren't in scope: localhost" in said() and "/api/used" not in said(), said()[-1500:])
    real = e.approvals.ask
    async def nobody(kind, title, detail="", timeout=300): return await real(kind, title, detail, .1)
    e.approvals.ask = nobody; e.set_scope(["127.0.0.1"]); e.history.clear(); await begin("Away", ("open_page", {"url": far + "/other"}), ("open_page", {"url": far + "/other"}), finish); await done(); del e.approvals.ask
    check("without an answer it goes on without the host", said().count("didn't answer") == 2 and not hosts() and log()[-1].get("outcome") == "reached", said()[-600:]); e.set_scope(["127.0.0.1"])

    # --- the live picture
    shots, points = [], []
    class Viewer:
        async def send_text(self, m):
            m = json.loads(m)
            if m["event"] == "shot": shots.append((time.monotonic(), m["data"]["url"]))
            if m["event"] == "point": points.append(m["data"])
    viewer = Viewer(); e.hub.clients.add(viewer)
    await e.browser.user_nav("goto", base + "/moving"); await asyncio.sleep(.7); shots.clear(); await asyncio.sleep(2)
    check("a moving page is live video", 14 <= len(shots) <= 50, len(shots))
    await e.browser.user_nav("goto", f"http://localhost:{app}/moving2"); await asyncio.sleep(.7); shots.clear(); await asyncio.sleep(1)
    check("the video goes on after changing site", len(shots) >= 7 and "localhost" in shots[-1][1], len(shots))
    await e.browser.page.evaluate("void window.open('/moving3')"); await asyncio.sleep(1); shots.clear(); await asyncio.sleep(1)
    check("and follows a new tab", len(shots) >= 7 and all("moving3" in u for _, u in shots), (len(shots), shots[-1:]))
    await e.browser.user_nav("close_tab"); await asyncio.sleep(.7); shots.clear(); await asyncio.sleep(3); check("and returns when it is closed", shots and "moving2" in shots[-1][1], len(shots))
    await begin("Click it", ("open_page", {"url": base + "/orders"}), ref("Item name", "type_text", text="anchor"), flow_id); await done()
    check("the window is told where the AI acts", points and points[-1]["what"] == "Type" and 0 < points[-1]["x"] < .2 and 0 < points[-1]["y"] < .3, points)
    e.hub.clients.discard(viewer)

    # --- the same, through the window
    from playwright.async_api import async_playwright
    async with async_playwright() as pw:
        b = await pw.chromium.launch(); pg = await b.new_page(viewport={"width": 1440, "height": 900}); errs = []
        pg.on("pageerror", lambda x: errs.append(str(x))); pg.on("console", lambda m: errs.append(m.text) if m.type == "error" and "favicon" not in str(m.location) else None)
        async def shot(name):
            if SHOTS: await pg.screenshot(path=f"{SHOTS}/{name}.png")
        await pg.add_init_script("var h, S, api, page, keys, view, nav, queue, send")   # the desktop window adds globals like these
        live = e.browser.page
        async def spot(x, y):
            r = await pg.locator("#shot").bounding_box(); return r["x"] + r["width"] * x / 1280, r["y"] + r["height"] * y / 800
        await pg.goto(f"http://127.0.0.1:{ui}/"); await pg.wait_for_selector("#shot")
        await pg.fill("#liveUrl", base + "/pad"); await pg.press("#liveUrl", "Enter"); await live.wait_for_selector("#t"); await asyncio.sleep(0.6)
        await pg.mouse.click(*await spot(200, 215)); await pg.keyboard.type("Héllo wörld"); await pg.keyboard.press("Shift+Home"); await pg.keyboard.press("Backspace"); await pg.keyboard.type("second try")
        await asyncio.sleep(0.8); v = await live.input_value("#t"); check("typing in the live view reaches the page, with editing keys", v == "second try", v)
        await pg.mouse.click(*await spot(200, 275)); await pg.wait_for_selector("#pick:not([hidden])"); await shot("control-1-dropdown")
        await pg.keyboard.press("ArrowDown"); await pg.keyboard.press("Enter"); await asyncio.sleep(0.5)
        v = await live.input_value("#s"); check("dropdowns open in the live view", v == "Green", v)
        await pg.mouse.dblclick(*await spot(200, 340)); await asyncio.sleep(0.5); check("double click works", await live.inner_text("#d") == "1")
        await pg.mouse.move(*await spot(108, 400)); await pg.mouse.down(); await pg.mouse.move(*await spot(250, 400), steps=4); await pg.mouse.up(); await asyncio.sleep(0.6)
        v = int(await live.input_value("#r")); check("dragging works", 35 < v < 65, v)
        await pg.mouse.wheel(0, 500); await asyncio.sleep(0.7); check("scrolling works", await live.evaluate("scrollY") > 300)

        await pg.click("#bNew"); await pg.fill("#bUrl", base + "/orders"); await pg.fill("#bGoal", "Create an order and find the API behind the list")
        plan = lambda *st: ("update_plan", {"steps": [{"text": t, "status": s} for t, s in zip(("Open the orders page", "Add a test order", "Find the request that loads the list"), st)]})
        SCRIPT[:] = [plan("doing", "todo", "todo"), ("open_page", {"url": base + "/orders"}), plan("done", "doing", "todo"), ("read_page", {}), "SLOW", ("read_page", {}), "SLOW", ("open_page", {"url": base + "/orders"}), flow_id]
        n = len(seen); await pg.click("#bGo"); await pg.wait_for_selector("#plan .done"); await until(lambda: len(seen) >= n + 5)
        check("the window shows the goal and the plan", "Create an order" in await pg.inner_text("#runGoal") and await pg.locator("#plan li").count() == 3); await shot("control-2-goal")
        await pg.mouse.click(*await spot(200, 215)); await pg.wait_for_selector(".who.mine")
        check("clicking the live page takes over", e.paused and await pg.inner_text("#runTitle") == "Paused"); await shot("control-3-paused")
        box = await live.locator("input[name=item]").bounding_box(); await pg.mouse.click(*await spot(box["x"] + 20, box["y"] + 10)); await pg.keyboard.type("anchor"); m = len(hits); await pg.keyboard.press("Enter")
        check("the user can send a form by hand while the AI waits", await until(lambda: ("POST", "", "item=anchor") in hits[m:]) and e.paused)
        check("the window counts the steps", "step" in await pg.inner_text("#runMeta"), await pg.inner_text("#runMeta"))
        await pg.click("#whoBtn"); await until(lambda: len(seen) >= n + 7); check("handing back resumes the AI", not e.paused and e.running)
        await pg.fill("#sayText", "I added the order myself. Just find the API."); await pg.press("#sayText", "Enter")
        await pg.wait_for_selector("#logExplore .outcome.reached"); await shot("control-4-done")
        check("an instruction from the window steers the run to its end", "added the order myself" in said() and await pg.inner_text("#runTitle") == "Goal reached")
        await pg.click("#logExplore .final button"); await pg.wait_for_selector(".detail pre"); check("evidence opens the request", "/api/orders" in await pg.inner_text(".detail h3"))
        await pg.click("[data-view=browse]"); SCRIPT[:] = ["SLOW"]; await pg.fill("#sayText", "One more thing"); await pg.click("#sayGo"); await pg.click("#bStop"); await pg.wait_for_selector("#bMore:not([hidden])"); await shot("control-6-stopped")
        SCRIPT[:] = [("read_page", {}), flow_id]; await pg.click("#bMore"); await pg.wait_for_selector("#runTitle:text-is('Goal reached')"); check("a stopped goal can be resumed with one click", "Carry on with the goal" in said())
        await pg.click("[data-view=browse]")
        SCRIPT[:] = [("open_page", {"url": base + "/orders"}), ("send_request", {"method": "GET", "url": base + "/api/orders?page=7"}), "SLOW", ("read_page", {}), ref("Item name", "type_text", text="buoy"), flow_id]
        await pg.fill("#sayText", "Try page 7"); await pg.click("#sayGo"); await pg.wait_for_selector("#direct pre")
        check("a direct request is shown on the left with its answer", "page=7" in await pg.inner_text("#direct b") and "1042" in await pg.inner_text("#direct pre")); await shot("control-7-direct")
        await e.say("explore", "go on"); await pg.wait_for_selector("#point:not([hidden])"); await asyncio.sleep(.3); await shot("control-8-point")
        check("the marker shows, and the panel makes way for the page", await pg.is_hidden("#direct") and await pg.get_attribute("#point", "data-what") == "Type"); await done()
        SCRIPT[:] = [("open_page", {"url": f"http://localhost:{app}/other"}), flow_id]
        await pg.fill("#sayText", "Look at the partner"); await pg.click("#sayGo"); await pg.wait_for_selector("#dock:not([hidden])"); await asyncio.sleep(.3); await shot("control-9-scope"); asked = await pg.inner_text("#dock")
        await pg.click("#dock .main"); await done(); check("the window asks whether a new host is in scope", "Is localhost in your scope?" in asked and "The AI wants to:" not in asked and "localhost" in e.interceptor.scope and "PARTNER-PAGE" in said(), asked)
        await pg.click("#bNew"); check("a new run can be started", await pg.is_visible("#bGo"))
        await pg.set_viewport_size({"width": 1040, "height": 680}); await shot("control-5-small")
        check("no errors in the window", not errs, errs); await b.close()
    check("every conversation stayed valid for the provider", not bad, bad)
    server.should_exit = True; await e.stop()
    print(f"\n{sum(results)}/{len(results)} passed"); return all(results)

sys.exit(0 if asyncio.run(main()) else 1)
