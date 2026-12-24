"""Writes tool results as short plain text. The model reads all of it again on every turn, so it is kept lean."""
from __future__ import annotations

import json
from urllib.parse import urlsplit

# Headers every browser and server sends, which say nothing about the app.
ROUTINE = {"accept", "accept-encoding", "accept-language", "accept-ranges", "age", "alt-svc", "connection", "date", "dnt",
           "expires", "host", "keep-alive", "last-modified", "nel", "pragma", "priority", "report-to", "te",
           "transfer-encoding", "upgrade-insecure-requests", "user-agent"}


def plain(result: dict) -> str:
    if "elements" in result:
        return page(result)
    if "flows" in result:
        other = result.get("other_hosts")
        return ("\n".join(map(row, result["flows"])) or "No requests match.") + (
            f"\nNot shown, because these hosts aren't in scope: {', '.join(other)}" if other else "")
    if "held" in result:
        return "\n\n".join(f"Held {f['phase']}:\n{flow(f)}" for f in result["held"]) or "Nothing is held."
    if result.get("flow"):
        rest = {k: v for k, v in result.items() if k != "flow"}
        return (_json(rest) + "\n" if rest else "") + flow(result["flow"])
    return _json(result)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def page(p: dict) -> str:
    here, out = urlsplit(p["url"]), [f"Page: {p['title']}", f"Address: {p['url']}"]
    out += [f"Note: {p['note']}"] if p.get("note") else []
    out += [f"Dialog: {d}" for d in p.get("dialogs", [])]
    out.append('Elements, as [ref] kind "label":' if p["elements"] else "No elements to use.")
    for e in p["elements"]:
        line = f"[{e['ref']}] {'link' if e['tag'] == 'a' else e['tag']}{' ' + e['type'] if e.get('type') else ''} \"{e['label']}\""
        if e.get("href"):
            to = urlsplit(e["href"])
            same = (to.scheme, to.netloc) == (here.scheme, here.netloc)
            line += " " + (e["href"][len(f"{to.scheme}://{to.netloc}"):] or "/" if same else e["href"])
        if e.get("out_of_scope"):
            line += " (out of scope)"
        if e.get("options"):
            line += " options: " + " | ".join(e["options"])
        out.append(line)
    if p.get("more_elements"):
        out.append(f"({p['more_elements']} more elements not listed)")
    return "\n".join(out) + "\nText:\n" + p["text"]


def row(f: dict) -> str:
    size = f"{f['length']}B" if f.get("length") else ""
    kind = (f.get("mime") or "").split(";")[0]
    more = [f"tags: {', '.join(f['tags'])}" if f.get("tags") else "", f"note: {f['notes'][:300]}" if f.get("notes") else ""]
    return " ".join(x for x in (f"#{f['id']}", f["method"], f["url"], str(f.get("status") or f["state"]), kind, size,
                                f"by {f['source']}" if f.get("source") in ("ai", "repeater") else "", *more) if x)


def flow(f: dict) -> str:
    q, r = f["request"], f["response"]
    head = [f"Flow #{f['id']}, {f['state']}" + (f", {f['duration_ms']:.0f} ms" if f.get("duration_ms") else "")]
    head += [f"Tags: {', '.join(f['tags'])}"] if f.get("tags") else []
    head += [f"Note: {f['notes']}"] if f.get("notes") else []
    out = "\n".join(head)
    if q:
        out += f"\n\nREQUEST\n{q['method']} {f['url']}\n{_message(q)}"
    if r:
        return out + f"\n\nRESPONSE\n{r['status_code']} {r['reason']}\n{_message(r)}"
    return out + f"\n\nNo response. {f.get('error') or ''}"


def _message(m: dict) -> str:
    seen = [(k, v) for k, v in m["headers"] if k.lower() not in ROUTINE and not k.lower().startswith(("sec-fetch-", "sec-ch-"))]
    lines = [f"{k}: {v[:600]}" for k, v in seen]
    if len(seen) < len(m["headers"]):
        lines.append(f"({len(m['headers']) - len(seen)} routine headers left out)")
    return "\n".join(lines) + (f"\n\n{m['body']}" if m["body"] else "\n(no body)")
