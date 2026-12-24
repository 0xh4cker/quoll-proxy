"""
Start Quoll:  python -m quoll

The engine runs on a background thread. The window (pywebview) needs the main
thread. --no-window serves the interface for a normal browser instead.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import socket
import sys
import threading

import uvicorn

from . import __version__
from .engine import Engine
from .server import create_app


def parse_args():
    p = argparse.ArgumentParser(prog="quoll", description="Quoll Proxy")
    p.add_argument("--host", default="127.0.0.1", help="address the proxy listens on")
    p.add_argument("--proxy-port", type=int, default=8081)
    p.add_argument("--ui-port", type=int, default=8001, help="port for the interface (0: any free one)")
    p.add_argument("--data-dir", default="~/.quoll-proxy", help="certificates, settings, saved traffic and runs, browser profile")
    p.add_argument("--no-window", action="store_true", help="print the address instead of opening a window")
    p.add_argument("--version", action="version", version=__version__)
    return p.parse_args()


class Backend(threading.Thread):
    """Proxy, browser control and API, all on one event loop."""

    def __init__(self, args):
        super().__init__(daemon=True)
        self.args = args
        self.ready = threading.Event()
        self.error: Exception | None = None
        self.server: uvicorn.Server | None = None
        self.url = ""

    def run(self):
        try:
            asyncio.run(self._main())
        except Exception as exc:
            self.error = exc
        finally:
            self.ready.set()

    async def _main(self):
        a = self.args
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0 if os.name == "nt" else 1)
        sock.bind(("127.0.0.1", a.ui_port))
        port = sock.getsockname()[1]
        engine = Engine(a.host, a.proxy_port, a.data_dir)
        # The key can come from the environment instead of being typed in.
        if os.environ.get("QUOLL_BASE_URL"):
            engine.provider.base_url = os.environ["QUOLL_BASE_URL"]
        if os.environ.get("QUOLL_MODEL"):
            engine.provider.model = os.environ["QUOLL_MODEL"]
        if os.environ.get("QUOLL_API_KEY"):
            engine.provider.api_key = os.environ["QUOLL_API_KEY"]
        try:
            await engine.start(port)
        except OSError as exc:
            raise RuntimeError(f"Port {a.proxy_port} is in use (is Burp or another Quoll running?). "
                               "Start with --proxy-port 8082.") from exc
        app = create_app(engine, "127.0.0.1", port)
        self.server = uvicorn.Server(uvicorn.Config(
            app, log_level="warning", timeout_graceful_shutdown=2, ws_max_size=1_000_000))
        self.server.install_signal_handlers = lambda: None
        self.url = f"http://127.0.0.1:{port}/"
        asyncio.get_running_loop().call_later(0.4, self.ready.set)
        try:
            await self.server.serve(sockets=[sock])
        finally:
            await engine.stop()

    def close(self):
        if self.server:
            self.server.should_exit = True
        self.join(timeout=12)


def fix_qt_downloads():
    """pywebview saves downloads with setPath(), which Qt 6 removed. Without this
    the whole app aborts when the certificate is downloaded."""
    from pathlib import Path
    from qtpy.QtWidgets import QFileDialog
    from webview.platforms import qt

    def on_download_requested(self, download):
        # An exception that leaves a Qt callback kills the process, so catch them here.
        try:
            folder = Path.home() / "Downloads"
            start = (folder if folder.is_dir() else Path.home()) / download.suggestedFileName()
            path, _ = QFileDialog.getSaveFileName(self, "Save file", str(start))
            if not path:
                download.cancel()
                return
            download.setDownloadDirectory(os.path.dirname(path))
            download.setDownloadFileName(os.path.basename(path))
            download.accept()
        except Exception as exc:
            print(f"Couldn't save the download ({exc}).")

    qt.BrowserView.on_download_requested = on_download_requested


def main():
    args = parse_args()
    backend = Backend(args)
    backend.start()
    backend.ready.wait(30)
    if backend.error or not backend.url:
        sys.exit(f"Quoll couldn't start. {backend.error or ''}")
    print(f"Proxy on {args.host}:{args.proxy_port}   Interface at {backend.url}")

    window = not args.no_window
    if window:
        try:
            import webview
            webview.settings["ALLOW_DOWNLOADS"] = True   # for the certificate
            if sys.platform.startswith("linux"):
                fix_qt_downloads()
            webview.create_window("Quoll", backend.url, width=1440, height=900,
                                  min_size=(1040, 680), background_color="#231A1C")
            webview.start(gui="qt" if sys.platform.startswith("linux") else None)
        except Exception as exc:
            print(f"Couldn't open the window ({exc}). Open the address above in a browser instead.")
            window = False
    if not window:
        try:
            while backend.is_alive():
                backend.join(0.5)
        except KeyboardInterrupt:
            pass
    backend.close()


if __name__ == "__main__":
    main()
