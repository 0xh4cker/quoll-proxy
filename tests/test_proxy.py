"""End-to-end smoke test for Quoll Proxy (no external network, no real LLM)."""
import asyncio
import http.server
import os
import sys
import tempfile
import socketserver
import ssl
import threading
import time
from pathlib import Path

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from quoll.engine import Engine


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):  # silence
        pass

    def _reply(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b""
        payload = f"ORIGIN saw {self.command} {self.path} body={body.decode('latin-1')}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Origin", "quoll-test")
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _reply
    do_POST = _reply


def start_origin(tls_ctx=None):
    httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    if tls_ctx:
        httpd.socket = tls_ctx.wrap_socket(httpd.socket, server_side=True)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port


results = []
def check(name, cond, extra=""):
    results.append((name, cond))
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {extra}")


async def main():
    engine = Engine(listen_host="127.0.0.1", proxy_port=0, data_dir=tempfile.mkdtemp())
    # port 0 -> pick a free port via the server object after start
    await engine.proxy.start()
    proxy_port = engine.proxy._server.sockets[0].getsockname()[1]
    engine.proxy.port = proxy_port
    ca_path = str(engine.certs.ca_cert_path)
    proxy_url = f"http://127.0.0.1:{proxy_port}"
    loop = asyncio.get_running_loop()

    # Origins: one plain HTTP, one HTTPS (reuse a Quoll-signed cert for 127.0.0.1).
    http_httpd, http_port = start_origin()
    tls_ctx = engine.certs.server_context("127.0.0.1")
    https_httpd, https_port = start_origin(tls_ctx)

    # 1) Plain HTTP through the proxy ------------------------------------
    def do_http():
        with httpx.Client(proxy=proxy_url, timeout=10) as c:
            return c.get(f"http://127.0.0.1:{http_port}/hello?x=1")
    r = await loop.run_in_executor(None, do_http)
    check("HTTP GET relayed", r.status_code == 200 and "ORIGIN saw GET /hello" in r.text,
          f"-> {r.text!r}")
    check("HTTP response headers preserved", r.headers.get("x-origin") == "quoll-test")

    # 2) HTTPS MITM through the proxy (client trusts the Quoll CA) --------
    def do_https():
        with httpx.Client(proxy=proxy_url, verify=ca_path, timeout=10) as c:
            return c.post(f"https://127.0.0.1:{https_port}/secure", content=b"payload=42")
    r = await loop.run_in_executor(None, do_https)
    check("HTTPS MITM POST relayed", r.status_code == 200 and "body=payload=42" in r.text,
          f"-> {r.text!r}")

    # 3) A flow was recorded for each -----------------------------------
    flows = engine.history.list(limit=50)
    check("flows recorded in history", len(flows) >= 2, f"count={len(flows)}")

    # 4) Match/replace rewrites a request body --------------------------
    from quoll.interceptor import MatchReplaceRule
    engine.interceptor.match_replace.append(
        MatchReplaceRule(part="request-body", pattern="secret", replacement="REDACTED"))
    def do_mr():
        with httpx.Client(proxy=proxy_url, timeout=10) as c:
            return c.post(f"http://127.0.0.1:{http_port}/x", content=b"this is a secret value")
    r = await loop.run_in_executor(None, do_mr)
    check("match/replace applied to request body", "REDACTED" in r.text and "secret" not in r.text,
          f"-> {r.text!r}")
    engine.interceptor.match_replace.clear()

    # 5) Interception: hold a request, then forward with an edit --------
    engine.interceptor.intercept_requests = True
    def do_intercepted():
        with httpx.Client(proxy=proxy_url, timeout=10) as c:
            return c.get(f"http://127.0.0.1:{http_port}/orig")
    fut = loop.run_in_executor(None, do_intercepted)
    # wait for it to be held
    held_id = None
    for _ in range(100):
        pend = engine.interceptor.pending()
        if pend:
            held_id = pend[0]["id"]
            break
        await asyncio.sleep(0.02)
    check("request was held for interception", held_id is not None, f"id={held_id}")
    if held_id:
        engine.interceptor.decide(held_id, "forward",
                                  {"path": "/edited-by-quoll"})
    r = await fut
    check("edited intercepted request reached origin",
          "ORIGIN saw GET /edited-by-quoll" in r.text, f"-> {r.text!r}")
    engine.interceptor.intercept_requests = False

    # 6) Repeater resend -------------------------------------------------
    first_id = engine.history.list(limit=100, source="proxy")[-1]["id"]
    flow = await engine.repeater.resend(first_id)
    check("repeater resend produced a response", flow.response is not None and
          flow.response.status_code == 200)

    await engine.proxy.stop()
    http_httpd.shutdown()
    https_httpd.shutdown()

    passed = sum(1 for _, c in results if c)
    print(f"\n{passed}/{len(results)} checks passed")
    return passed == len(results)


if __name__ == "__main__":
    ok = asyncio.run(main())
    raise SystemExit(0 if ok else 1)
