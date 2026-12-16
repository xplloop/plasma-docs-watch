#!/usr/bin/env python3
"""Plasma docs watcher (unofficial, Plasma Community Discord).

Reads https://docs.plasma.org/sitemap.xml (English pages under /docs/)
and llms-full.txt (full text). Compares with the state saved in data/.
On changes it posts to Discord via the webhook in DISCORD_WEBHOOK_URL,
with a short summary per page of what changed in the text,
then saves the new state (the workflow commits it).

Summaries: the old and new text of each changed page are compared line by line.
Up to two changes per page are shown as short excerpts (Removed / Added / Changed).
No AI: GitHub Models was retired in July 2026, and paid APIs are not wanted.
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
MAX_SUMMARIES = 12
FOOTER = "Red = removed, green = added. Generated automatically from the page text."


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


def clip(s: str, n: int = 140) -> str:
    s = " ".join(s.split()).replace("\\$", "$").lstrip(">*- ").strip()
    return s if len(s) <= n else s[:n].rsplit(" ", 1)[0] + "…"


def changes(old: str, new: str) -> list:
    """Changed blocks as (removed_lines, added_lines), empty lines and callout markers ignored."""
    def keep(line):
        body = line.strip(" >*-#")
        return body and not re.fullmatch(r"\[!\w+\]", body)
    a = [l for l in old.split("\n") if keep(l)]
    b = [l for l in new.split("\n") if keep(l)]
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            out.append((a[i1:i2], b[j1:j2]))
    return out


def focus(old: str, new: str, ctx: int = 4) -> tuple:
    """Cut two versions of a line down to the part that differs, with a few words of context."""
    a, b = " ".join(old.split()).lstrip(">*- ").split(" "), " ".join(new.split()).lstrip(">*- ").split(" ")
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    j = 0
    while j < min(len(a), len(b)) - i and a[-1 - j] == b[-1 - j]:
        j += 1
    s0 = max(0, i - ctx)
    def cut(w):
        e = len(w) - max(0, j - ctx)
        mid = " ".join(w[s0:e]) or "(nothing)"
        return ("…" if s0 > 0 else "") + clip(mid, 160) + ("…" if e < len(w) else "")
    return cut(a), cut(b)


def describe(rem: list, add: list) -> str:
    if rem and add:
        o, n = focus(rem[0], add[0])
        return f"Changed: “{o}” → “{n}”"
    if rem:
        return f"Removed: “{clip(rem[0])}”" + (f" (+{len(rem) - 1} more lines)" if len(rem) > 1 else "")
    return f"Added: “{clip(add[0])}”" + (f" (+{len(add) - 1} more lines)" if len(add) > 1 else "")


def fallback_summary(ch: list) -> str:
    text = "\n".join(describe(r, a) for r, a in ch[:2])
    if len(ch) > 2:
        text += f"\n…and {len(ch) - 2} more change{'s' if len(ch) > 3 else ''} on this page."
    return text


def summarize(path: str, old_sec: dict, new_sec: dict, budget: list) -> str:
    old_t, new_t = (old_sec or {}).get("text", ""), (new_sec or {}).get("text", "")
    if new_sec and not old_sec:
        first = next((l for l in new_t.split("\n") if l.strip(" >*-#") and not l.startswith(("#", "```", "import "))), "")
        return f"New page. Starts with: “{clip(first or new_sec['title'], 200)}”"
    if old_sec and not new_sec:
        return "Page removed from the docs."
    if old_t == new_t:
        return "Only the page date changed, no visible text change."
    ch = changes(old_t, new_t)
    if not ch:
        return "Only formatting changed."
    return fallback_summary(ch)


# ---------- full diff for Discord ----------
def diff_block(old_sec: dict, new_sec: dict, limit: int = 1500) -> str:
    """Complete change as a ```diff block (red = removed, green = added), cut at `limit` chars."""
    old_t, new_t = (old_sec or {}).get("text", ""), (new_sec or {}).get("text", "")
    if new_sec and not old_sec:
        body = "\n".join("+ " + l for l in new_t.split("\n") if l.strip())
    else:
        def norm(l):
            l = " ".join(l.split()).replace("\\$", "$")
            return l[2:] if l.startswith("> ") else l
        body = "\n\n".join("\n".join(["- " + norm(l) for l in r] + ["+ " + norm(l) for l in ad])
                           for r, ad in changes(old_t, new_t))
    if not body:
        return ""
    body = body.replace("```", "ʼʼʼ")
    if len(body) > limit:
        body = body[:limit].rsplit("\n", 1)[0] + "\n… (more on the page)"
    return "```diff\n" + body + "\n```"


# ---------- AI assessment (optional) ----------
LLM = {   # OpenAI-compatible endpoints with a free tier; key in secret LLM_API_KEY
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
               ["gemini-flash-latest", "gemini-flash-lite-latest", "gemini-3.5-flash-lite"]),
    "groq": ("https://api.groq.com/openai/v1/chat/completions",
             ["openai/gpt-oss-120b", "llama-3.3-70b-versatile", "openai/gpt-oss-20b"]),
}
SYSTEM = (
    "You write a short assessment of changes to the official documentation of Plasma, a stablecoin-focused "
    "blockchain (token XPL), for an unofficial community Discord. You get the exact text diff of each changed page. "
    "Write 2 to 4 plain English sentences: what changed in substance, and what it could mean for users, builders "
    "or node operators. Separate fact from interpretation: anything about reasons or consequences must be phrased "
    "as possible, not certain (e.g. 'could indicate', 'not confirmed'). Say plainly when a change looks cosmetic. "
    "Never predict prices, never give investment advice, no hype, no emojis. Do not repeat the diff word for word. "
    "Use only the diff you are given.")


def assess(diff_text: str) -> str:
    key = os.environ.get("LLM_API_KEY", "").strip()
    prov = os.environ.get("LLM_PROVIDER", "gemini").strip().lower()
    if not key or prov not in LLM or not diff_text.strip():
        return ""
    url, models = LLM[prov]
    for model in models:
        body = {"model": model, "temperature": 0.2, "max_tokens": 1500, "messages": [
            {"role": "system", "content": SYSTEM}, {"role": "user", "content": diff_text[:12000]}]}
        if prov == "gemini":
            body["reasoning_effort"] = "low"          # faster, the task needs little reasoning
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
                **UA, "Content-Type": "application/json", "Authorization": f"Bearer {key}"})
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
            text = json.loads(raw)["choices"][0]["message"]["content"] or ""
            text = " ".join(text.replace("**", "").split())
            if text:
                print(f"assessment by {prov}/{model}", file=sys.stderr)
                return text[:900]
        except urllib.error.HTTPError as e:
            print(f"{prov}/{model} failed: HTTP {e.code} {e.read()[:200]!r}", file=sys.stderr)
        except Exception as e:
            print(f"{prov}/{model} failed: {e}", file=sys.stderr)
    return ""


# ---------- Discord ----------
def send(embeds: list) -> None:
    hook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    payload = {"username": "Plasma Docs", "embeds": embeds, "allowed_mentions": {"parse": []}}
    if not hook:
        for e in embeds:
            print("[no webhook] " + e.get("title", "") + "\n" + e.get("description", "")
                  + ("\n-- " + e["footer"]["text"] if e.get("footer") else "") + "\n")
        return
    req = urllib.request.Request(hook, data=json.dumps(payload).encode(), method="POST",
                                 headers={**UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        if r.status >= 300:
            raise RuntimeError(f"Discord answered {r.status}")


def post_embeds(embeds: list) -> None:
    """Send embeds in as few messages as Discord allows (max 10 embeds, ~6000 chars per message)."""
    batch, size = [], 0
    for e in embeds:
        n = len(e.get("title", "")) + len(e.get("description", "")) + len(e.get("footer", {}).get("text", ""))
        if batch and (len(batch) == 10 or size + n > 5800):
            send(batch)
            batch, size = [], 0
        batch.append(e)
        size += n
    if batch:
        send(batch)


def post(title: str, lines: list, footer: str = "") -> None:
    emb = {"title": title, "url": BASE, "description": "\n\n".join(lines)[:4000], "color": 0x2BD4A4}
    if footer:
        emb["footer"] = {"text": footer}
    post_embeds([emb])


def page_title(path: str, sec: dict) -> str:
    return (sec or {}).get("title") or path.rsplit("/", 1)[-1].replace("-", " ").capitalize()


def page_line(icon: str, path: str, sec: dict, summary: str) -> str:
    head = f"{icon} **[{page_title(path, sec)}]({BASE}{path})**"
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
            items = ([("📝", p, o_sec.get(p), n_sec.get(p)) for p in changed]
                     + [("🆕", p, None, n_sec.get(p)) for p in new]
                     + [("🗑️", p, o_sec.get(p), None) for p in gone])
            n = len(items)
            embeds, for_ai = [], []
            for icon, p, o, nw in items[:MAX_SUMMARIES]:
                summary = "Page removed from the docs." if icon == "🗑️" else summarize(p, o, nw, [0])
                block = diff_block(o, nw) if icon != "🗑️" else ""
                embeds.append({"title": f"{icon} {page_title(p, nw or o)}"[:250], "url": BASE + p,
                               "description": (summary + ("\n" + block if block else ""))[:4000],
                               "color": 0x2BD4A4})
                if block:
                    for_ai.append(f"## {page_title(p, nw or o)} ({p})\n{block}")
            if n > MAX_SUMMARIES:
                embeds.append({"description": f"…and {n - MAX_SUMMARIES} more pages. {BASE}", "color": 0x2BD4A4})
            note = assess("\n\n".join(for_ai))
            if note:
                embeds.append({"title": "🧭 Assessment", "description": note, "color": 0xF5A524,
                               "footer": {"text": "AI-generated from the diff above, may be wrong. Not confirmed by "
                                                  "Plasma. Data, not advice."}})
            embeds[0]["author"] = {"name": f"Plasma docs changed ({n} page{'s' if n != 1 else ''})"}
            embeds[-1].setdefault("footer", {"text": FOOTER})
            post_embeds(embeds)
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
