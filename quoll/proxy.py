"""
Quoll Proxy core — an asyncio HTTP/1.1 intercepting proxy with TLS MITM.

Design
------
* The proxy is a normal forward proxy. Clients point their HTTP(S) proxy
  setting at it (default 127.0.0.1:8081).
* Plain HTTP: requests arrive in absolute form (GET http://host/path). We
  parse, (optionally) intercept, then relay to the upstream origin.
* HTTPS: the client sends CONNECT host:443. We answer 200, then terminate TLS
  using a leaf cert minted by the Quoll CA (so the client must trust that CA),
  read the plaintext request, (optionally) intercept, and relay over a fresh
  TLS connection to the real origin.

Parsing uses h11 (a battle-tested sans-IO HTTP/1.1 state machine) so framing,
chunking and keep-alive are handled correctly. Only HTTP/1.1 is offered via
ALPN; h2 is intentionally not negotiated to keep interception tractable.
"""
from __future__ import annotations

import asyncio
import html
import ssl
import time
import zlib
from urllib.parse import urlsplit

import h11

from .certs import CertStore
from .history import History
from .interceptor import Interceptor
from .models import Flow, Request, Response

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "proxy-connection",
}
_NO_BODY_STATUS = {204, 304}
BUF = 65536
MAX_HEAD = 1_048_576        # browsers send large cookie headers; h11 defaults to 16 KB
MAX_UNPACKED = 64_000_000   # stop decompression bombs
CONNECT_TIMEOUT = 20
_LOOPBACK = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


class QuollProxy:
    def __init__(
        self,
        history: History,
        interceptor: Interceptor,
        cert_store: CertStore,
        host: str = "127.0.0.1",
        port: int = 8081,
        source: str = "proxy",
        nav_guard=None,
    ):
        self.history = history
        self.interceptor = interceptor
        self.certs = cert_store
        self.host = host
        self.port = port
        self.source = source
        # nav_guard(request) -> bool. When it returns False, page navigations to that
        # host are refused. This also catches redirects the browser follows itself.
        self.nav_guard = nav_guard
        # Loopback ports that must never be reached through the proxy (Quoll's own UI).
        self.reserved_ports: set[int] = set()
        self._server: asyncio.AbstractServer | None = None
        self.running = False

    async def start(self):
        self._server = await asyncio.start_server(self._on_client, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        self.running = True

    async def stop(self):
        if self._server:
            self._server.close()
            try:
                # Don't block shutdown on lingering keep-alive tunnels.
                await asyncio.wait_for(self._server.wait_closed(), timeout=2)
            except (asyncio.TimeoutError, Exception):
                pass
        self.running = False

    # -- connection entrypoint ---------------------------------------------
    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        peer = writer.get_extra_info("peername")
        client = f"{peer[0]}:{peer[1]}" if peer else "?"
        conn = h11.Connection(h11.SERVER, max_incomplete_event_size=MAX_HEAD)
        try:
            req, body = await self._recv_request(conn, reader)
            if req is None:
                return
            if req.method == b"CONNECT":
                await self._handle_connect(req, reader, writer, client)
            else:
                await self._handle_plain(conn, req, body, reader, writer, client)
        except (ConnectionResetError, asyncio.IncompleteReadError, ssl.SSLError,
                BrokenPipeError, h11.ProtocolError):
            pass
        except Exception:
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    # -- plain HTTP (keep-alive loop) --------------------------------------
    async def _handle_plain(self, conn, req, body, reader, writer, client):
        while req is not None:
            target = req.target.decode("latin-1")
            parts = urlsplit(target)
            scheme = parts.scheme or "http"
            host = parts.hostname or self._host_from_headers(req.headers)
            port = parts.port or (443 if scheme == "https" else 80)
            if parts.scheme:
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            else:
                path = target
            flow = self._build_flow(client, scheme, host, port, path, req, body, self.source)

            if _is_websocket(flow.request):
                await self._tunnel_websocket(flow, conn, reader, writer)
                return
            keep_alive = await self._process_and_relay(flow, conn, writer)
            if not keep_alive:
                break
            try:
                conn.start_next_cycle()
            except h11.ProtocolError:
                break
            req, body = await self._recv_request(conn, reader)

    # -- CONNECT / HTTPS MITM ----------------------------------------------
    async def _handle_connect(self, req, reader, writer, client):
        target = req.target.decode("latin-1")
        host, _, port_s = target.rpartition(":")
        host, port = host.strip("[]"), int(port_s or 443)
        if not host or "/" in host or "\\" in host:
            return

        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()

        ctx = self.certs.server_context(host)
        try:
            tls_reader, tls_writer = await _tls_upgrade_server(reader, writer, ctx)
        except (ssl.SSLError, OSError):
            return

        conn = h11.Connection(h11.SERVER, max_incomplete_event_size=MAX_HEAD)
        while True:
            creq, body = await self._recv_request(conn, tls_reader)
            if creq is None:
                break
            path = creq.target.decode("latin-1")
            if path.startswith("http"):
                p = urlsplit(path)
                path = (p.path or "/") + (f"?{p.query}" if p.query else "")
            flow = self._build_flow(client, "https", host, port, path, creq, body, self.source)

            if _is_websocket(flow.request):
                await self._tunnel_websocket(flow, conn, tls_reader, tls_writer)
                return
            keep_alive = await self._process_and_relay(flow, conn, tls_writer)
            if not keep_alive:
                break
            try:
                conn.start_next_cycle()
            except h11.ProtocolError:
                break

    # -- shared pipeline: intercept -> relay -> respond --------------------
    async def _process_and_relay(self, flow: Flow, conn: h11.Connection, writer) -> bool:
        """Returns True if the client connection may be kept alive."""
        t0 = time.time()
        self.history.record(flow)

        refusal = self._refusal(flow.request)
        if refusal:
            flow.state, flow.error = "blocked", refusal
            await self.history.notify(flow)
            self._send_response(conn, writer, Response(
                status_code=403, reason="Blocked by Quoll",
                body=f"<h1>Blocked by Quoll</h1><p>{html.escape(refusal)}</p>".encode(),
                headers=[("Content-Type", "text/html; charset=utf-8")]))
            await _drain(writer)
            return False

        self.interceptor.apply_match_replace(flow, "request")
        if self.interceptor.intercept_requests and self.interceptor.in_scope(flow.request.host):
            action = await self.interceptor.hold_request(flow)
            if action == "drop":
                flow.state = "dropped"
                await self.history.notify(flow)
                self._send_response(conn, writer, Response(
                    status_code=502, reason="Dropped by Quoll",
                    body=b"Dropped by Quoll.\n",
                    headers=[("Content-Type", "text/plain")]))
                await _drain(writer)
                return False

        flow.state = "forwarded"
        await self.history.notify(flow)

        try:
            flow.response = await self._relay_upstream(flow.request)
        except Exception as exc:
            flow.state = "error"
            flow.error = f"{type(exc).__name__}: {exc}"
            flow.duration_ms = (time.time() - t0) * 1000
            await self.history.notify(flow)
            self._send_response(conn, writer, Response(
                status_code=502, reason="Bad Gateway",
                body=f"Quoll upstream error: {flow.error}\n".encode(),
                headers=[("Content-Type", "text/plain")]))
            await _drain(writer)
            return False

        self.interceptor.apply_match_replace(flow, "response")
        if self.interceptor.intercept_responses and self.interceptor.in_scope(flow.request.host):
            action = await self.interceptor.hold_response(flow)
            if action == "drop":
                flow.state = "dropped"
                flow.duration_ms = (time.time() - t0) * 1000
                await self.history.notify(flow)
                return False

        self._send_response(conn, writer, flow.response)
        await _drain(writer)
        flow.state = "completed"
        flow.duration_ms = (time.time() - t0) * 1000
        await self.history.notify(flow)
        return conn.our_state is h11.DONE and conn.their_state is h11.DONE

    def _refusal(self, req: Request) -> str:
        if req.host.lower() in _LOOPBACK and req.port in self.reserved_ports:
            return "Quoll's own control panel can't be opened through the proxy."
        # Chrome asks for a site's icon by itself, even when the page was refused.
        if self.nav_guard and (_is_navigation(req) or req.path.split("?")[0] == "/favicon.ico") \
                and not self.nav_guard(req):
            return f"{req.host} isn't in your scope, so the AI can't open it unless you allow it."
        return ""

    # -- websockets: passed through so apps keep working, messages not recorded
    async def _tunnel_websocket(self, flow: Flow, conn, reader, writer):
        self.history.record(flow)
        req = flow.request
        flow.error = self._refusal(req)
        if flow.error:
            flow.state = "blocked"
            await self.history.notify(flow)
            return
        try:
            ur, uw = await self._open(req)
        except Exception as exc:
            flow.state, flow.error = "error", f"{type(exc).__name__}: {exc}"
            await self.history.notify(flow)
            return
        flow.state, flow.notes = "forwarded", "WebSocket: messages pass through and are not recorded."
        await self.history.notify(flow)
        head = f"{req.method} {req.path} HTTP/1.1\r\n" + "".join(
            f"{k}: {v}\r\n" for k, v in req.headers if k.lower() != "proxy-connection")
        uw.write(head.encode("latin-1") + b"\r\n" + conn.trailing_data[0])

        async def pipe(src, dst):
            try:
                while data := await src.read(BUF):
                    dst.write(data)
                    await dst.drain()
            except (OSError, ssl.SSLError):
                pass

        tasks = [asyncio.create_task(pipe(reader, uw)), asyncio.create_task(pipe(ur, writer))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            uw.close()
            flow.state = "completed"
            await self.history.notify(flow)

    # -- upstream relay -----------------------------------------------------
    async def _relay_upstream(self, req: Request) -> Response:
        ur, uw = await self._open(req)
        try:
            return _unpack(await self._pump_upstream(ur, uw, req))
        finally:
            try:
                uw.close()
            except Exception:
                pass

    async def _open(self, req: Request):
        if req.scheme == "https":
            ssl_ctx = ssl.create_default_context()
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE
            try:
                ssl_ctx.set_alpn_protocols(["http/1.1"])
            except NotImplementedError:
                pass
            coro = asyncio.open_connection(
                req.host, req.port, ssl=ssl_ctx, server_hostname=req.host)
        else:
            coro = asyncio.open_connection(req.host, req.port)
        return await asyncio.wait_for(coro, CONNECT_TIMEOUT)

    async def _pump_upstream(self, ur, uw, req: Request) -> Response:
        hconn = h11.Connection(h11.CLIENT, max_incomplete_event_size=MAX_HEAD)
        headers = _normalize_out_headers(req.headers, req.body, req.host, req.port, req.scheme)
        uw.write(hconn.send(h11.Request(
            method=req.method.encode("latin-1"),
            target=req.path.encode("latin-1"),
            headers=headers)))
        if req.body:
            uw.write(hconn.send(h11.Data(data=req.body)))
        uw.write(hconn.send(h11.EndOfMessage()))
        await uw.drain()

        status, reason, version = None, "", "HTTP/1.1"
        resp_headers: list[tuple[str, str]] = []
        body = bytearray()
        while True:
            event = hconn.next_event()
            if event is h11.NEED_DATA:
                data = await ur.read(BUF)
                hconn.receive_data(data)
                continue
            if isinstance(event, h11.Response):
                status = event.status_code
                reason = event.reason.decode("latin-1") if event.reason else ""
                version = f"HTTP/{event.http_version.decode('latin-1')}"
                resp_headers = [(k.decode("latin-1"), v.decode("latin-1"))
                                for k, v in event.headers]
            elif isinstance(event, h11.Data):
                body += event.data
            elif isinstance(event, h11.EndOfMessage):
                break
            elif event is h11.PAUSED or isinstance(event, h11.ConnectionClosed):
                break
        return Response(status_code=status or 502, reason=reason, http_version=version,
                        headers=resp_headers, body=bytes(body))

    # -- send a response to the client over the live h11 server conn --------
    def _send_response(self, conn: h11.Connection, writer, resp: Response):
        if conn.our_state is not h11.SEND_RESPONSE:
            return
        out_headers = _normalize_resp_headers(resp)
        writer.write(conn.send(h11.Response(
            status_code=resp.status_code,
            headers=out_headers,
            reason=(resp.reason or "").encode("latin-1"))))
        if resp.status_code not in _NO_BODY_STATUS and resp.body:
            writer.write(conn.send(h11.Data(data=resp.body)))
        writer.write(conn.send(h11.EndOfMessage()))

    # -- helpers ------------------------------------------------------------
    async def _recv_request(self, conn: h11.Connection, reader):
        req = None
        body = bytearray()
        while True:
            event = conn.next_event()
            if event is h11.NEED_DATA:
                data = await reader.read(BUF)
                conn.receive_data(data)
                if not data:
                    return (None, None) if req is None else (req, bytes(body))
                continue
            if isinstance(event, h11.Request):
                req = event
            elif isinstance(event, h11.Data):
                body += event.data
            elif isinstance(event, h11.EndOfMessage):
                return req, bytes(body)
            elif isinstance(event, h11.ConnectionClosed) or event is h11.PAUSED:
                return (None, None) if req is None else (req, bytes(body))

    def _host_from_headers(self, headers) -> str:
        for k, v in headers:
            if k.lower() == b"host":
                return v.decode("latin-1").split(":")[0]
        return ""

    def _build_flow(self, client, scheme, host, port, path, req, body, source) -> Flow:
        hdrs = [(k.decode("latin-1"), v.decode("latin-1")) for k, v in req.headers]
        request = Request(
            method=req.method.decode("latin-1"),
            scheme=scheme, host=host, port=port, path=path,
            http_version=f"HTTP/{req.http_version.decode('latin-1')}",
            headers=hdrs, body=body)
        return Flow(client=client, request=request, source=source)


# --- module helpers -------------------------------------------------------
def _is_websocket(req: Request) -> bool:
    return (req.header("upgrade") or "").lower() == "websocket"


def _is_navigation(req: Request) -> bool:
    dest = req.header("sec-fetch-dest")
    if dest is not None:
        return dest == "document"
    return req.header("upgrade-insecure-requests") == "1"  # plain-http pages


def _unpack(resp: Response) -> Response:
    """Decompress a body so history, rules and the AI see readable text."""
    enc = (resp.header("content-encoding") or "").strip().lower()
    if enc not in ("gzip", "x-gzip", "deflate") or not resp.body:
        return resp
    for wbits in ((31,) if "gzip" in enc else (15, -15)):
        try:
            d = zlib.decompressobj(wbits)
            out = d.decompress(resp.body, MAX_UNPACKED)
        except zlib.error:
            continue
        if d.unconsumed_tail:
            return resp
        resp.body = out
        resp.headers = [(k, v) for k, v in resp.headers if k.lower() != "content-encoding"]
        break
    return resp


def _normalize_out_headers(headers, body, host, port, scheme):
    out = []
    have_host = False
    for k, v in headers:
        lk = k.lower()
        if lk in HOP_BY_HOP or lk == "content-length":
            continue
        if lk == "host":
            have_host = True
        if lk == "accept-encoding":
            v = "gzip, deflate"  # only what _unpack can read
        out.append((k, v))
    if not have_host:
        default = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
        out.insert(0, ("Host", host if default else f"{host}:{port}"))
    out.append(("Content-Length", str(len(body))))
    out.append(("Connection", "close"))
    return [(k.encode("latin-1"), str(v).encode("latin-1")) for k, v in out]


def _normalize_resp_headers(resp: Response):
    out = []
    for k, v in resp.headers:
        lk = k.lower()
        if lk in HOP_BY_HOP or lk == "content-length":
            continue
        out.append((k, v))
    if resp.status_code not in _NO_BODY_STATUS:
        out.append(("Content-Length", str(len(resp.body))))
    return [(k.encode("latin-1"), str(v).encode("latin-1")) for k, v in out]


async def _drain(writer):
    try:
        await writer.drain()
    except Exception:
        pass


async def _tls_upgrade_server(reader, writer, ctx):
    """Upgrade an accepted plaintext asyncio connection to TLS (server side)."""
    loop = asyncio.get_running_loop()
    transport = writer.transport
    protocol = transport.get_protocol()  # existing StreamReaderProtocol feeds `reader`
    new_transport = await loop.start_tls(transport, protocol, ctx, server_side=True)
    new_writer = asyncio.StreamWriter(new_transport, protocol, reader, loop)
    return reader, new_writer
