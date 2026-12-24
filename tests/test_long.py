"""
Runs that go on for a long time: no step limit, long conversations, outages, loops and memory.
Uses a scripted model and no browser.   python tests/test_long.py
"""
import asyncio, calendar, json, os, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from quoll.ai import agent as agent_module
from quoll.engine import Engine
from quoll.history import History
from quoll.models import Flow, Request, Response

results, seen, bad, judged = [], [], [], []
def check(name, ok, detail=""):
    results.append(bool(ok)); print("PASS" if ok else "FAIL", name, "" if ok else str(detail)[:600], flush=True)

class Model(BaseHTTPRequestHandler):
    play = None          # (number of the request, messages) -> text, (tool, arguments) or an int for an HTTP error
    window = 10**9       # characters this model can read
    judge_window = 10**9
    usage = {"total_tokens": 10}
    def log_message(self, *a): pass
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"])).decode(); msgs = json.loads(raw)["messages"]
        if msgs[0]["content"].startswith("You check whether"):
            judged.append(raw); too_big = len(raw) > Model.judge_window; code = 400 if too_big else 200
            b = json.dumps({"error": "prompt is too long"} if too_big else {"choices": [{"message": {"role": "assistant", "content": "YES"}}], "usage": {"total_tokens": 10}}).encode()
            self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b); return
        seen.append(msgs); waiting = []
        for m in msgs:
            if m["role"] == "tool":
                if not waiting or waiting.pop(0) != m["tool_call_id"]: bad.append("stray tool result")
            elif waiting: bad.append("unanswered tool call"); waiting = []
            if m["role"] == "assistant": waiting = [c["id"] for c in m.get("tool_calls", [])]
        size = len(json.dumps(msgs, ensure_ascii=False))
        step = 400 if size > Model.window else Model.play(len(seen), msgs)
        if isinstance(step, int):
            out = {"error": {"message": "This model's maximum context length is 9 tokens. Please reduce the length." if step == 400 else "busy"}}; code = step
        else:
            code, msg = 200, {"role": "assistant", "content": step if isinstance(step, str) else None}
            if not isinstance(step, str): msg["tool_calls"] = [{"id": f"c{len(seen)}", "type": "function", "function": {"name": step[0], "arguments": json.dumps(step[1])}}]
            out = {"choices": [{"message": msg}], "usage": Model.usage}
        b = json.dumps(out).encode(); self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

FINISH = ("finish_goal", {"checks": [{"requirement": "r", "proof": "p"}], "summary": "All done"})
look = lambda n: ("list_flows", {"contains": f"area-{n}"})
def flow(i, size=0, notes=""):
    f = Flow(request=Request(method="GET", scheme="http", host="127.0.0.1", port=80, path=f"/{i}", headers=[], body=b""))
    f.response = Response(status_code=200, reason="OK", headers=[], body=b"x" * size); f.state, f.notes = "completed", notes; return f

async def main():
    s = ThreadingHTTPServer(("127.0.0.1", 0), Model); threading.Thread(target=s.serve_forever, daemon=True).start()
    e = Engine(proxy_port=0, data_dir=tempfile.mkdtemp()); e.set_scope(["127.0.0.1"])
    e.provider.base_url, e.provider.model = f"http://127.0.0.1:{s.server_address[1]}", "demo-model"
    log = lambda: list(e.logs["explore"])
    async def run(goal, play, timeout=25):
        seen.clear(); Model.play = staticmethod(play); await e.start_run("explore", f"Goal: {goal}", goal=goal)
        if timeout: await asyncio.wait_for(asyncio.shield(e.task), timeout)

    await run("Go on", lambda n, m: look(n) if n <= 600 else FINISH)
    r = e.status()["run"]
    check("a run goes far past the old 200 steps", len(seen) == 601 and log()[-1].get("outcome") == "reached", (len(seen), log()[-1]))
    check("steps, time and tokens are counted", r["steps"] == 601 and r["tokens"] == 6020 and r["seconds"] >= 0, r)

    agent_module.ROOM = 40_000
    notes = lambda m: "conversation is getting too long" in m[-1]["content"]
    await run("FIND-THE-GOAL", lambda n, m: f"NOTES-{n} covered so far" if notes(m) else ("update_plan", {"steps": [{"text": "PLANNED-STEP", "status": "doing"}]}) if n == 1 else look("y" * 900 + str(n)) if n <= 250 else FINISH)
    sizes = [len(json.dumps(m)) for m in seen]; folded = sum(notes(m) for m in seen); final = json.dumps(seen[-1])
    check("a long conversation is replaced by notes, again and again", folded >= 3 and max(sizes) < 60_000, (folded, max(sizes)))
    check("the goal, plan and newest notes survive", all(x in final for x in ("FIND-THE-GOAL", "PLANNED-STEP", "NOTES-")) and log()[-1]["type"] == "final", final[:900])
    task = asyncio.create_task(run("Keep going", lambda n, m: f"NOTES-{n}" if notes(m) else (time.sleep(.004), look("z" * 900 + str(n)))[1] if n <= 220 else FINISH))
    await asyncio.sleep(.25); await e.say("explore", "SKIP-BILLING please"); await task
    check("instructions given on the way survive too", "SKIP-BILLING" in json.dumps(seen[-1][1]) and sum(notes(m) for m in seen) >= 2, seen[-1][1])
    agent_module.ROOM = 240_000

    Model.window = 60_000
    await run("Small model", lambda n, m: look("w" * 900 + str(n)) if n <= 150 else FINISH); Model.window = 10**9
    check("a model with less room than expected is handled", log()[-1].get("outcome") == "reached" and "Small model" in json.dumps(seen[-1]), log()[-1])

    for i in range(150): e.history.record(flow("long-address-" * 9 + str(i)))
    Model.judge_window = 9_000; judged.clear(); await run("Small check", lambda n, m: FINISH); Model.judge_window = 10**9
    check("the goal check makes do with less proof on a small model", len(judged) == 3 and log()[-1].get("outcome") == "reached", (len(judged), [len(j) for j in judged], log()[-1]))
    await run("Only talk", lambda n, m: "I will do it soon."); check("an AI that only talks doesn't run up a bill forever", len(seen) == 8 and log()[-1]["outcome"] == "blocked", len(seen))

    waits = []
    async def quick(self, seconds): waits.append(seconds); await asyncio.sleep(0)
    real, agent_module.Agent._wait = agent_module.Agent._wait, quick
    await run("Survive", lambda n, m: look(n) if n <= 3 else 503 if n <= 15 else FINISH)
    check("an outage is waited out", log()[-1].get("outcome") == "reached" and waits[:3] == [5, 10, 20] and waits[-1] == 300 and len(waits) == 12, (waits, log()[-1]))
    await run("Bad key", lambda n, m: look(n) if n <= 3 else 401); check("a rejected key still stops the run", log()[-1]["type"] == "error" and len(seen) == 4, log()[-1])
    await run("Wrong from the start", lambda n, m: 503); check("a provider that never worked is reported at once", log()[-1]["type"] == "error" and len(seen) == 1)
    agent_module.Agent._wait = real
    await run("Interrupt the wait", lambda n, m: look(n) if n == 1 else 503 if n == 2 else FINISH, timeout=0)
    while len(seen) < 2: await asyncio.sleep(.01)
    await asyncio.sleep(.1); t = time.monotonic(); await e.say("explore", "try now"); await e.task
    check("an instruction ends the wait early", time.monotonic() - t < 2 and log()[-1].get("outcome") == "reached")
    await run("Stop the wait", lambda n, m: look(n) if n == 1 else 503, timeout=0)
    while len(seen) < 2: await asyncio.sleep(.01)
    await asyncio.sleep(.1); t = time.monotonic(); await e.stop_run(); check("Stop works during the wait", not e.running and time.monotonic() - t < 1)

    await run("Loop", lambda n, m: look("same")); final = log()[-1]
    check("an AI stuck on one action is warned, then stopped", len(seen) == 25 and "kept repeating" in final["text"] and "Try something else" in json.dumps(seen[-1]), (len(seen), final))
    check("every conversation stayed valid for the provider", not bad, bad[:3])

    # --- what it costs
    from quoll.ai.providers import LLMClient, ProviderConfig
    ds = ProviderConfig(); at = lambda day, hour: calendar.timegm((2026, 12, day, hour, 0, 0)); peak, night, weekend = at(24, 8), at(24, 12), at(27, 8)      # a Thursday and a Sunday
    check("DeepSeek's peak and off-peak prices are known", ds.price(peak) == (.30, .006, 1.20) and ds.price(night) == ds.price(weekend) == (.15, .003, .60), (ds.price(peak), ds.price(night), ds.price(weekend)))
    c = LLMClient(ds); ds.own_price = [.30, .006, 1.20]
    c._count({"prompt_tokens": 16_873_602, "prompt_cache_hit_tokens": 12_362_112, "completion_tokens": 250_568, "total_tokens": 17_124_170})
    check("a real DeepSeek bill comes out right", abs(c.cost - 1.728301) < 1e-5 and c.tokens == 17_124_170 and not c.unpriced, c.cost)
    o = LLMClient(ProviderConfig("https://api.openai.com/v1", "x")); used = {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100, "prompt_tokens_details": {"cached_tokens": 400}}
    o._count(used); unknown = (o.cost, o.unpriced); o.config.own_price = [1, .5, 2]; o._count(used)
    check("other providers need a price, and then count too", unknown == (0, 1100) and abs(o.cost - (600 + 200 + 200) / 1e6) < 1e-12, (unknown, o.cost))

    sent = []
    async def reads(self, messages, tools=None):      # a provider that remembers the previous request
        now = json.dumps(messages, ensure_ascii=False)[:-1]; before = sent[-1][0] if sent else ""
        sent.append((now, len(os.path.commonprefix([now, before])))); n = len(sent)
        return {"content": "done"} if n > 120 else {"content": "", "tool_calls": [{"id": f"c{n}", "type": "function", "function": {"name": "list_flows", "arguments": json.dumps({"contains": str(n)})}}]}
    async def big(mode, name, a): return {"text": a["contains"] * (3000 + int(a["contains"]) * 37 % 9000 // len(a["contains"]))}
    keep, LLMClient.chat = LLMClient.chat, reads; e.dispatcher.call = big
    async for _ in agent_module.Agent(e.dispatcher, e.provider, "operate").run("Go"): pass
    LLMClient.chat = keep; del e.dispatcher.call; share = sum(x[1] for x in sent) / sum(len(x[0]) for x in sent)
    check("most of each request repeats the last one, so providers charge less", share > .85 and max(len(x[0]) for x in sent) < 260_000, (share, max(len(x[0]) for x in sent)))

    e.provider.own_price = [0, 0, 100]; e.settings["budget"] = .005; before = dict(e.spent); Model.usage = {"prompt_tokens": 5, "completion_tokens": 10, "total_tokens": 15}      # a tenth of a cent each
    await run("Spend", lambda n, m: look(n)); r = e.status()["run"]
    check("a run pauses at the spending limit", len(seen) == 5 and r["ended"] == "budget" and abs(r["cost"] - .005) < 1e-9 and "$0.01" in log()[-1]["text"], (len(seen), r, log()[-1]))
    seen.clear(); await e.say("explore", "Carry on"); await e.task; r = e.status()["run"]
    check("keeping going allows that much again", len(seen) == 5 and abs(r["cost"] - .01) < 1e-9 and r["ended"] == "budget", (len(seen), r))
    seen.clear(); await e.start_run("operate", "Ask"); await e.task; check("Ask AI has the same limit and counts in the total", len(seen) == 5 and abs(e.spent["cost"] - before["cost"] - .015) < 1e-9, (len(seen), e.spent))
    Model.usage = {"total_tokens": 10}; await run("No numbers", lambda n, m: look(n)); check("a limit that can't be checked stops the run", len(seen) == 1 and "didn't say" in log()[-1]["text"], log()[-1])
    e.provider.base_url = "https://api.example.com/v1"
    try: await run("x", lambda n, m: FINISH); told = ""
    except Exception as x: told = str(x)
    check("a limit with an unknown price is refused at the start", "doesn't know what this model costs" in told, told)
    e.settings["budget"] = 0; e.save(); await e.stop(); again = Engine(proxy_port=0, data_dir=e.dir)
    check("the total and the prices survive a restart", again.spent == e.spent and again.provider.prices == e.provider.prices and again.spent["cost"] > 0, (again.spent, e.spent)); again.store.close()

    h = History(max_flows=100, max_bytes=10_000)
    first = flow(0, 500, notes="finding"); h.record(first); await h.notify(first)
    for i in range(1, 200):
        f = flow(i, 500); h.record(f); await h.notify(f)
    kept = h.list(limit=999)
    check("old traffic makes way, the newest and noted requests stay", h.get(first.id) and h.get(f.id) and h._bytes <= 10_000 and len(kept) == len(h._by_id) == len(h._flows) and h._bytes == sum(x["length"] for x in kept), (h._bytes, len(kept)))
    print(f"\n{sum(results)}/{len(results)} passed"); return all(results)

sys.exit(0 if asyncio.run(main()) else 1)
