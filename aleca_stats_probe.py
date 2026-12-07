#!/usr/bin/env python3
"""
Read-only check of what AlecaFrame's public stats API returns, so the Stats tab can be built on facts.
Prints endpoint paths and the *shape* of each response (field names, types, a few sample values).
Never prints your token. Run from the reliquary folder:   python tools/aleca_stats_probe.py
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reliquary_core as core  # noqa: E402

HOST = "https://stats.alecaframe.com"


def shape(v, depth=0, max_depth=4):
    """Short description of a JSON value: keys and types, sample numbers, first list item."""
    pad = "  " * depth
    if isinstance(v, dict):
        if depth >= max_depth:
            return f"{{...{len(v)} keys}}"
        lines = ["{"]
        for k, x in list(v.items())[:40]:
            if any(s in k.lower() for s in ("token", "hash", "user", "name", "id")) and isinstance(x, str):
                x = "<hidden>"
            lines.append(f"{pad}  {k}: {shape(x, depth + 1, max_depth)}")
        if len(v) > 40:
            lines.append(f"{pad}  ... {len(v) - 40} more keys")
        return "\n".join(lines + [pad + "}"])
    if isinstance(v, list):
        if not v:
            return "[] (empty list)"
        return f"list of {len(v)}, first item: " + shape(v[0], depth + 1, max_depth) + \
            (f"\n{pad}  last item: " + shape(v[-1], depth + 1, max_depth) if len(v) > 1 else "")
    if isinstance(v, str):
        return repr(v[:60]) + ("..." if len(v) > 60 else "")
    return repr(v)


def main():
    token = core.load_settings().get("aleca_token", "").strip()
    if not token:
        sys.exit("No AlecaFrame token saved - add it in Reliquary's Settings first.")

    spec = None
    for url in core.ALECA_SWAGGER_URLS:
        try:
            spec = json.loads(core.http_bytes(url))
            print("API description:", url)
            break
        except Exception:  # noqa: BLE001
            continue
    if not spec:
        sys.exit("Couldn't read AlecaFrame's API description.")

    candidates = []
    print("\n== All GET endpoints ==")
    for path, ops in (spec.get("paths") or {}).items():
        if "get" not in ops:
            continue
        params = [(p.get("name"), p.get("in")) for p in ops["get"].get("parameters") or []]
        print(f"  {path}   params: {params}")
        tok = next((n for n, _ in params if n and "token" in n.lower()), None)
        if tok and "relic" not in path.lower():
            candidates.append((path, tok, dict(params)[tok]))

    print("\n== Calling public endpoints with your token (shape only) ==")
    q = urllib.parse.quote(token, safe="")
    for path, tok, where in candidates:
        rel = path.replace("{" + tok + "}", q) if where == "path" else f"{path}?{tok}={q}"
        url = (HOST if path.startswith("/api") else HOST + "/api") + rel
        print(f"\n--- GET {path}")
        try:
            raw = core.http_bytes(url)
            try:
                print(shape(json.loads(raw)))
            except ValueError:
                print(f"(not JSON, {len(raw)} bytes) {raw[:80]!r}")
        except urllib.error.HTTPError as e:
            print(f"HTTP {e.code}")
        except Exception as e:  # noqa: BLE001
            print(f"failed: {e}")
        time.sleep(1.1)  # AlecaFrame allows ~1 request/second


if __name__ == "__main__":
    main()
