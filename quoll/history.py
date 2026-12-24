"""Traffic history with search. It lives in memory; store.py keeps a copy on disk."""
from __future__ import annotations

import threading
from collections import deque
from typing import Optional

from .models import Flow


class History:
    """Keeps the newest traffic. On a long run the oldest requests make way once
    their bodies take up max_bytes, except those with a note or tag."""

    def __init__(self, max_flows: int = 50_000, max_bytes: int = 1_500_000_000):
        self._flows: "deque[Flow]" = deque()
        self._max_flows, self._max_bytes = max_flows, max_bytes
        self._sizes: dict[int, int] = {}
        self._bytes = 0
        self._by_id: dict[int, Flow] = {}
        self._lock = threading.Lock()
        self._listeners: list = []
        # what the copy on disk doesn't know yet
        self._wiped, self._gone, self._changed = False, set(), set()

    def add_listener(self, cb):
        self._listeners.append(cb)

    def record(self, flow: Flow):
        with self._lock:
            if flow.id not in self._by_id:
                self._flows.append(flow)
                self._by_id[flow.id] = flow
            self._changed.add(flow.id)

    def restore(self, flows: list[Flow]):
        for f in flows:
            self.record(f)
            self._weigh(f)
        self._changed.clear()

    def take_changes(self) -> tuple[bool, set, list[Flow]]:
        with self._lock:
            out = self._wiped, self._gone, [self._by_id[i] for i in sorted(self._changed) if i in self._by_id]
            self._wiped, self._gone, self._changed = False, set(), set()
            return out

    def put_back(self, wiped: bool, gone: set, flows: list[Flow]):
        """Saving failed: try these again next time."""
        with self._lock:
            self._wiped |= wiped
            self._gone |= gone
            self._changed |= {f.id for f in flows}

    def all_changed(self):
        with self._lock:
            self._changed = set(self._by_id)

    def _weigh(self, flow: Flow):
        with self._lock:
            if flow.id not in self._by_id:
                return
            self._changed.add(flow.id)
            size = sum(len(m.body or b"") for m in (flow.request, flow.response) if m)
            self._bytes += size - self._sizes.get(flow.id, 0)
            self._sizes[flow.id] = size
            if self._bytes <= self._max_bytes and len(self._flows) <= self._max_flows:
                return
            kept = deque()      # drop a tenth at once, so this stays rare
            for f in self._flows:
                over = self._bytes > self._max_bytes * .9 or len(self._by_id) > self._max_flows * .9
                if over and f is not flow and not f.notes and not f.tags and f.state in ("completed", "error", "blocked", "dropped"):
                    self._bytes -= self._sizes.pop(f.id, 0)
                    del self._by_id[f.id]
                    self._gone.add(f.id)
                else:
                    kept.append(f)
            self._flows = kept

    async def notify(self, flow: Flow, event: str = "flow"):
        self._weigh(flow)
        payload = {"flow": flow.summary()}
        for cb in list(self._listeners):
            try:
                await cb(event, payload)
            except Exception:
                pass

    def get(self, flow_id: int) -> Optional[Flow]:
        return self._by_id.get(flow_id)

    def list(
        self,
        limit: int = 100,
        host: str | None = None,
        method: str | None = None,
        status: int | None = None,
        contains: str | None = None,
        source: str | None = None,
        allow=None,
    ) -> list[dict]:
        out: list[dict] = []
        with self._lock:
            flows = list(self._flows)
        for flow in reversed(flows):
            req, res = flow.request, flow.response
            if allow and not (req and allow(req.host)):
                continue
            if host and (not req or host.lower() not in req.host.lower()):
                continue
            if method and (not req or req.method.upper() != method.upper()):
                continue
            if status and (not res or res.status_code != status):
                continue
            if source and flow.source != source:
                continue
            if contains:
                hay = []
                if req:
                    hay.append(req.url)
                    hay.append(req.body[:4000].decode("utf-8", "replace"))
                if res:
                    hay.append(res.body[:4000].decode("utf-8", "replace"))
                if contains.lower() not in " ".join(hay).lower():
                    continue
            out.append(flow.summary())
            if len(out) >= limit:
                break
        return out

    def clear(self):
        with self._lock:
            self._flows.clear()
            self._by_id.clear()
            self._sizes.clear()
            self._bytes = 0
            self._wiped, self._gone, self._changed = True, set(), set()
