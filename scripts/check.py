#!/usr/bin/env python3
"""Plasma docs watcher (unofficial, Plasma Community Discord).

Reads https://docs.plasma.org/sitemap.xml (English pages under /docs/)
and llms-full.txt (full text). Compares with the state saved in data/.
On changes it posts to Discord via the webhook in DISCORD_WEBHOOK_URL,
with a short summary per page of what changed in the text,
then saves the new state (the workflow commits it).

Summaries: the old and new text of each changed page are compared line by line.
The diff goes to GitHub Models (free inference with the workflow's GITHUB_TOKEN,
permission `models: read`) for one or two neutral sentences. If that fails,
a plain excerpt of the diff is shown instead.
"""
import difflib
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

BASE = "https://docs.plasma.org"
PREFIX = BASE + "/docs/"          # English pages only (no /de/, /cn/ ...)
STATE = "data/pages.json"
FULLTEXT = "data/docs-full.txt"
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
UA = {"User-Agent": "plasma-docs-watch (Plasma Community Discord)"}
MODELS_URL = "https://models.github.ai/inference/chat/completions"
MODELS = ["openai/gpt-4.1-mini", "openai/gpt-4o-mini", "openai/gpt-4.1", "openai/gpt-4o"]
MAX_SUMMARIES = 12
FOOTER = "Summaries are auto-generated from the text diff and can be imprecise. Check the page for details."


def fetch(path: str) -> bytes:
    local = os.environ.get("DOCS_LOCAL_DIR")  # offline tests only
    if local:
        with open(os.path.join(local, path.strip("/")), "rb") as f:
            return f.read()
    req = urllib.request.Request(BASE + path, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


# ---------- page texts ----------
def sections(full: str) -> dict:
    """Split llms-full.txt into pages: {path: {"title", "text"}}. Pages start with '# Title' + 'Source: URL'."""
    out, cur, buf = {}, None, []
    lines = (full or "").split("\n")
    for i, line in enumerate(lines):
        if line.startswith("Source: " + BASE + "/") and i > 0 and lines[i - 1].startswith("# "):
            if cur:
                out[cur]["text"] = "\n".join(buf[:-1]).strip()      # drop the next page's '# Title'
            cur = line[len("Source: " + BASE):].strip()
            out[cur] = {"title": lines[i - 1][2:].strip(), "text": ""}
            buf = []
            continue
        if cur:
            buf.append(line)
    if cur:
        out[cur]["text"] = "\n".join(buf).strip()
    return out


def diff_lines(old: str, new: str) -> list:
    """Changed lines only, prefixed with + or -."""
    out = []
    for line in difflib.unified_diff(old.split("\n"), new.split("\n"), lineterm="", n=0):
        if line.startswith(("+++", "---", "@@")):
            continue
        body = line[1:].strip(" >*-#")
        if body and not re.fullmatch(r"\[!\w+\]", body):   # skip empty lines and markdown callout markers
            out.append(line)
    return out


def ask_model(prompt: str) -> str:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        return ""
    for model in MODELS:
        body = {"model": model, "temperature": 0, "max_tokens": 120, "messages": [
            {"role": "system", "content":
                "You summarize changes to a technical documentation page for a crypto community Discord. "
                "Write one or two short, plain English sentences that say what was added, removed or changed. "
                "Use only the diff you are given. Be factual and neutral: no speculation, no opinions, "
                "no advice, no hype. Mention concrete items (numbers, features, names) when they changed. "
                "Do not start with 'The page' or 'This update'."},
            {"role": "user", "content": prompt}]}
        raw = b""
        try:
            req = urllib.request.Request(MODELS_URL, data=json.dumps(body).encode(), method="POST", headers={
                **UA, "Content-Type": "application/json", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28", "Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
            text = json.loads(raw)["choices"][0]["message"]["content"].strip()
            if text:
                return " ".join(text.split())[:400]
        except urllib.error.HTTPError as e:
            print(f"model {model} failed: HTTP {e.code} {e.read()[:300]!r}", file=sys.stderr)
            if e.code in (401, 403):
                break
        except Exception as e:
            print(f"model {model} failed: {e} body={raw[:300]!r}", file=sys.stderr)
    return ""


def clip(s: str, n: int = 140) -> str:
    s = " ".join(s.split()).lstrip("> ").strip()
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + "…"


def fallback_summary(d: list) -> str:
    removed = [line[1:] for line in d if line.startswith("-")]
    added = [line[1:] for line in d if line.startswith("+")]
    if removed and added:
        return f"Changed: “{clip(removed[0])}” → “{clip(added[0])}”" + (" (and more)" if len(d) > 2 else "")
    if removed:
        return f"Removed: “{clip(removed[0])}”" + (" (and more)" if len(removed) > 1 else "")
    if added:
        return f"Added: “{clip(added[0])}”" + (" (and more)" if len(added) > 1 else "")
    return "Only formatting changed."


def summarize(path: str, old_sec: dict, new_sec: dict, budget: list) -> str:
    old_t, new_t = (old_sec or {}).get("text", ""), (new_sec or {}).get("text", "")
    if new_sec and not old_sec:
        prompt = f"New page '{new_sec['title']}'. Beginning of its text:\n{new_t[:2500]}"
        if budget[0] > 0:
            budget[0] -= 1
            s = ask_model(prompt + "\n\nSay in one or two sentences what this new page covers.")
            if s:
                return s
        return f"New page: “{clip(new_t.split(chr(10))[0] if new_t else new_sec['title'])}”"
    if old_t == new_t:
        return "Only the page date changed, no visible text change."
    d = diff_lines(old_t, new_t)
    if not d:
        return "Only formatting changed."
    if budget[0] > 0:
        budget[0] -= 1
        s = ask_model(f"Page: {(new_sec or old_sec)['title']} ({path})\nDiff (- removed, + added):\n"
                      + "\n".join(d)[:3500])
        if s:
            return s
    return fallback_summary(d)


# ---------- Discord ----------
def post(title: str, lines: list, footer: str = "") -> None:
    hook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    chunks, cur = [], ""
    for line in lines:                    # split into several embeds if needed (Discord limit ~4096)
        if len(cur) + len(line) + 2 > 3800:
            chunks.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + line
    chunks.append(cur)
    for i, desc in enumerate(chunks[:5]):
        emb = {"title": title + (f" ({i + 1}/{len(chunks)})" if len(chunks) > 1 else ""), "url": BASE,
               "description": desc, "color": 0x2BD4A4}
        if footer and i == len(chunks) - 1:
            emb["footer"] = {"text": footer}
        payload = {"username": "Plasma Docs", "embeds": [emb], "allowed_mentions": {"parse": []}}
        if not hook:
            print("[no webhook] " + emb["title"] + "\n" + desc + ("\n-- " + footer if footer else ""))
            continue
        req = urllib.request.Request(
            hook, data=json.dumps(payload).encode(), method="POST",
            headers={**UA, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            if r.status >= 300:
                raise RuntimeError(f"Discord answered {r.status}")


def page_line(icon: str, path: str, sec: dict, summary: str) -> str:
    title = (sec or {}).get("title") or path.rsplit("/", 1)[-1].replace("-", " ").capitalize()
    head = f"{icon} **[{title}]({BASE}{path})**"
    return head + (f"\n{summary}" if summary else "")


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
        o_sec, n_sec = sections(old_full), sections(full)
        if not (new or gone or changed) and old_full != full:
            # text changed without a sitemap date: find the pages ourselves
            changed = sorted(p for p in n_sec if p in o_sec and n_sec[p]["text"] != o_sec[p]["text"])
            new = sorted(p for p in n_sec if p not in o_sec and p.startswith("/docs/"))
        if new or gone or changed:
            budget = [MAX_SUMMARIES]
            lines = ([page_line("📝", p, n_sec.get(p), summarize(p, o_sec.get(p), n_sec.get(p), budget))
                      for p in changed]
                     + [page_line("🆕", p, n_sec.get(p), summarize(p, None, n_sec.get(p), budget)) for p in new]
                     + [page_line("🗑️", p, o_sec.get(p), "Page removed.") for p in gone])
            n = len(lines)
            post(f"Plasma docs changed ({n} page{'s' if n != 1 else ''})", lines, FOOTER)
        elif old_full != full:
            post("Plasma docs text changed", ["Some text changed outside the page contents. " + BASE])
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
