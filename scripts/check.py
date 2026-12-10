#!/usr/bin/env python3
"""Plasma docs watcher (unofficial, Plasma Community Discord).

Reads https://docs.plasma.org/sitemap.xml (English pages under /docs/)
and llms-full.txt (full text). Compares with the state saved in data/.
On changes it posts to Discord via the webhook in DISCORD_WEBHOOK_URL,
then saves the new state (the workflow commits it).
"""
import json
import os
import sys
import urllib.request
import xml.etree.ElementTree as ET

BASE = "https://docs.plasma.org"
PREFIX = BASE + "/docs/"          # English pages only (no /de/, /cn/ ...)
STATE = "data/pages.json"
FULLTEXT = "data/docs-full.txt"
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
UA = {"User-Agent": "plasma-docs-watch (Plasma Community Discord)"}


def fetch(path: str) -> bytes:
    local = os.environ.get("DOCS_LOCAL_DIR")  # offline tests only
    if local:
        with open(os.path.join(local, path.strip("/")), "rb") as f:
            return f.read()
    req = urllib.request.Request(BASE + path, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def post(title: str, lines: list) -> None:
    hook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    desc = "\n".join(lines)
    if len(desc) > 3900:
        desc = desc[:3900].rsplit("\n", 1)[0] + "\n…"
    payload = {
        "username": "Plasma Docs",
        "embeds": [{"title": title, "url": BASE, "description": desc, "color": 0x2BD4A4}],
        "allowed_mentions": {"parse": []},
    }
    if not hook:
        print("[no webhook] " + title + "\n" + desc)
        return
    req = urllib.request.Request(
        hook, data=json.dumps(payload).encode(), method="POST",
        headers={**UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        if r.status >= 300:
            raise RuntimeError(f"Discord answered {r.status}")


def main() -> int:
    root = ET.fromstring(fetch("/sitemap.xml"))
    pages = {}
    for url in root.findall("s:url", NS):
        loc = (url.findtext("s:loc", default="", namespaces=NS) or "").strip()
        mod = (url.findtext("s:lastmod", default="", namespaces=NS) or "").strip()
        if loc.startswith(PREFIX):
            pages[loc[len(BASE):]] = mod
    if not pages:
        print("Sitemap empty or format changed.", file=sys.stderr)
        return 1
    full = fetch("/llms-full.txt").decode("utf-8", "replace")

    try:
        with open(STATE) as f:
            old = json.load(f)
        with open(FULLTEXT) as f:
            old_full = f.read()
    except FileNotFoundError:
        old, old_full = None, None

    if old is None:
        post("Docs watch is active",
             [f"Tracking {len(pages)} pages of docs.plasma.org. Changes will be posted here."])
    else:
        new = sorted(p for p in pages if p not in old)
        gone = sorted(p for p in old if p not in pages)
        changed = sorted(p for p in pages if p in old and pages[p] != old[p])
        if new or gone or changed:
            lines = ([f"📝 updated: {BASE}{p}" for p in changed]
                     + [f"🆕 new: {BASE}{p}" for p in new]
                     + [f"🗑️ removed: {p}" for p in gone])
            n = len(lines)
            post(f"Plasma docs changed ({n} page{'s' if n != 1 else ''})", lines)
        elif old_full != full:
            post("Plasma docs text changed", ["Some text changed without a page date update. " + BASE])
        else:
            print("No changes.")
            return 0

    os.makedirs("data", exist_ok=True)
    with open(STATE, "w") as f:
        json.dump(pages, f, indent=1, sort_keys=True)
    with open(FULLTEXT, "w") as f:
        f.write(full)
    print("State saved.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
