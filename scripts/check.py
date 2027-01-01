#!/usr/bin/env python3
"""Plasma docs watcher (unofficial, Plasma Community Discord).

Reads https://docs.plasma.org/sitemap.xml (English pages under /docs/)
and llms-full.txt (full text). Compares with the state saved in data/.
On changes it posts to Discord via the webhook in DISCORD_WEBHOOK_URL, writes the same
to data/log/docs.md, then saves the new state (the workflow commits it).

Each changed page shows the section heading and the changed paragraph once: removed words
red [-…-], new words green [+…+] (DIFF_STYLE=md: crossed out / bold instead).
On top comes a short AI assessment (Gemini free tier, secret LLM_API_KEY), clearly labelled.
Without a key, or if the model does not answer, the post goes out without it.
Helpers of this file are also used by legal.py.
"""
import difflib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

import feedlog

BASE = "https://docs.plasma.org"
PREFIX = BASE + "/docs/"          # English pages only (no /de/, /cn/ ...)
STATE = "data/pages.json"
FULLTEXT = "data/docs-full.txt"
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
UA = {"User-Agent": "plasma-docs-watch (Plasma Community Discord)"}
MAX_SUMMARIES = 12
FOOTER = "Crossed out = removed · bold = new. Generated automatically from the page text."
FOOTER_ANSI = "Red [-…-] = removed · green [+…+] = new. Generated automatically from the page text."
STYLE = "md" if os.environ.get("DIFF_STYLE", "").strip().lower() == "md" else "ansi"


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


def keep(line: str) -> bool:
    body = line.strip(" >*-#")
    return bool(body) and not re.fullmatch(r"\[!\w+\]", body)


def prep(text: str) -> list:
    """Meaningful lines of a page as (line, heading of the section the line is in)."""
    out, head, fence = [], "", False
    for l in text.split("\n"):
        if l.strip().startswith("```"):
            fence = not fence
        if not fence and re.match(r"#{1,6} \S", l):
            head = l.lstrip("#").strip()
        if keep(l):
            out.append((l, head))
    return out


def changes_ctx(old: str, new: str) -> list:
    """Changed blocks as (removed_lines, added_lines, section heading)."""
    a, b = prep(old), prep(new)
    out = []
    sm = difflib.SequenceMatcher(None, [x[0] for x in a], [x[0] for x in b], autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag != "equal":
            head = b[j1][1] if j2 > j1 else (a[i1][1] if i2 > i1 else "")
            out.append(([x[0] for x in a[i1:i2]], [x[0] for x in b[j1:j2]], head))
    return out


def changes(old: str, new: str) -> list:
    return [(r, ad) for r, ad, _ in changes_ctx(old, new)]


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


# ---------- inline changes for Discord ----------
PUNCT = re.compile(r"^[,.;:!?]+$")
RED, GREEN, OFF = "\u001b[0;31m", "\u001b[0;32m", "\u001b[0m"


def esc(t: str) -> str:
    for ch in ("\\", "*", "_", "~", "`", "|"):
        t = t.replace(ch, "\\" + ch)
    return t


def clean(l: str) -> str:
    l = " ".join(l.split()).replace("\\$", "$")
    l = re.sub(r"^#{1,6} ", "", l)
    return l[2:] if l.startswith(("> ", "* ", "- ")) else l


def tok(line: str) -> list:
    """Words, with trailing punctuation as its own token (so 'support,' vs 'support' is no change)."""
    out = []
    for w in clean(line).split(" "):
        m = re.match(r"^(.*?)([,.;:!?]*)$", w)
        out += [x for x in (m.group(1), m.group(2)) if x]
    return out


def join(tokens: list) -> str:
    s_ = ""
    for t in tokens:
        s_ += t if (not s_ or PUNCT.match(t)) else " " + t
    return s_


def segments(old: str, new: str):
    """[(kind, old_tokens, new_tokens)], kind '=' or '~'. None if the lines are too different."""
    a, b = tok(old), tok(new)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if sm.ratio() < 0.5:
        return None
    segs = [["=" if t == "equal" else "~", a[i1:i2], b[j1:j2]] for t, i1, i2, j1, j2 in sm.get_opcodes()]
    out = []
    for k, seg in enumerate(segs):
        gap = (seg[0] == "=" and len(seg[1]) <= 2 and out and out[-1][0] == "~"
               and k + 1 < len(segs) and segs[k + 1][0] == "~")
        if out and out[-1][0] == "~" and (seg[0] == "~" or gap):   # join changes 1-2 words apart
            out[-1][1] += seg[1]
            out[-1][2] += seg[2]
        else:
            out.append([seg[0], list(seg[1]), list(seg[2])])
    return out


def inline(segs: list, style: str) -> str:
    pieces = []                                   # (text, glue to the previous piece without a space)
    for kind, a, b in segs:
        if kind == "=":
            pieces.append((join(a) if style == "ansi" else esc(join(a)), bool(PUNCT.match(a[0]))))
            continue
        if a:
            pieces.append((f"{RED}[-{join(a)}-]{OFF}" if style == "ansi" else "~~" + esc(join(a)) + "~~",
                           style != "ansi" and bool(PUNCT.match(a[0]))))
        if b:
            pieces.append((f"{GREEN}[+{join(b)}+]{OFF}" if style == "ansi" else "**" + esc(join(b)) + "**", False))
    text = ""
    for t, glue in pieces:
        text += t if (not text or glue) else " " + t
    return text


def block(text: str) -> str:
    return "```ansi\n" + text.replace("```", "ʼʼʼ") + "\n```"


def show_changed(segs: list, style: str) -> str:
    line = inline(segs, style)
    return "✏️ **Changed**\n" + block(line) if style == "ansi" else "✏️ " + line


def show_line(line: str, added: bool, style: str) -> str:
    """A line that was removed or added as a whole."""
    name = "Added" if added else "Removed"
    if style == "ansi":
        return f"{'🟢' if added else '🔴'} **{name}**\n" + block((GREEN if added else RED) + line + OFF)
    return f"➕ **{name}:** {esc(line)}" if added else f"➖ **{name}:** ~~{esc(line)}~~"


def fit(part: str, n: int) -> str:
    """Cut one change to n characters without leaving a colour block open."""
    if len(part) <= n:
        return part
    if part.endswith("\n```"):
        return part[:n - 12].rsplit(" ", 1)[0] + " …" + OFF + "\n```"
    return part[:n - 2].rsplit(" ", 1)[0] + " …"


def stack(parts: list, limit: int) -> tuple:
    """(text, complete): changes below each other, a section heading sticks to what follows."""
    text = ""
    for part in parts:
        room = limit - len(text)
        if text and len(part) > room:
            return text + "\n\n…and more changes on this page.", False
        if len(part) > limit:
            return text + fit(part, limit), False
        sep = "" if not text else "\n" if text.endswith("\n```") else "\n\n"
        text += sep + part
    return text, True


def render_changes(old_t: str, new_t: str, title: str = "", style: str = "md", limit: int = 2500) -> str:
    """All changes of a page: section heading, then every paragraph once with the change marked inside."""
    parts, last_head = [], None
    for rem, add, head in changes_ctx(old_t, new_t):
        own = {clean(x) for x in rem + add}
        show = head if head and head != title and head not in own else ""
        lead = f"**§ {esc(show)}**\n" if show and show != last_head else ""
        last_head = show
        for k in range(max(len(rem), len(add))):
            r = rem[k] if k < len(rem) else None
            a_ = add[k] if k < len(add) else None
            segs = segments(r, a_) if r is not None and a_ is not None else None
            if segs:
                new = [show_changed(segs, style)]
            else:
                new = [show_line(clean(x), plus, style) for x, plus in ((r, False), (a_, True)) if x is not None]
            new[0], lead = lead + new[0], ""
            parts += new
    return stack(parts, limit)[0]


# ---------- full diff for Discord ----------
def diff_block(old_sec: dict, new_sec: dict, limit: int = 1500) -> str:
    """Complete change as a ```diff block (red = removed, green = added), cut at `limit` chars."""
    old_t, new_t = (old_sec or {}).get("text", ""), (new_sec or {}).get("text", "")
    if new_sec and not old_sec:
        body = "\n".join("+ " + l for l in new_t.split("\n") if l.strip())
    else:
        def norm(l):
            l = " ".join(l.split()).replace("\\$", "$")
            return l[2:] if l.startswith(("> ", "* ")) else l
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
               ["gemini-flash-lite-latest", "gemini-3.5-flash-lite"]),
    "groq": ("https://api.groq.com/openai/v1/chat/completions",
             ["openai/gpt-oss-120b", "llama-3.3-70b-versatile", "openai/gpt-oss-20b"]),
}
SYSTEM = (
    "You assess changes to the official documentation of Plasma, a stablecoin-focused blockchain (token XPL), "
    "for an unofficial community Discord. You get the exact text diff of each changed page. "
    "Answer in exactly two lines of plain English.\n"
    "CHANGED: one or two short sentences stating what changed in substance. Facts only.\n"
    "MEANING: one or two short sentences on what it could mean for users, builders or node operators. "
    "Phrase reasons and consequences as possible, not certain ('could indicate', 'not confirmed'). "
    "Say plainly when a change looks cosmetic.\n"
    "Never predict prices, never give investment advice, no hype, no emojis, no markdown. "
    "Do not repeat the diff word for word. Use only the diff you are given.")


def assess(diff_text: str, system: str = SYSTEM) -> str:
    key = os.environ.get("LLM_API_KEY", "").strip()
    prov = os.environ.get("LLM_PROVIDER", "gemini").strip().lower()
    if not key or prov not in LLM or not diff_text.strip():
        return ""
    url, models = LLM[prov]
    for n, model in enumerate(models * 3):         # up to 3 rounds, the free tier is sometimes overloaded
        if n and n % len(models) == 0:
            time.sleep(30)
        body = {"model": model, "temperature": 0.2, "max_tokens": 1500, "messages": [
            {"role": "system", "content": system}, {"role": "user", "content": diff_text[:12000]}]}
        if prov == "gemini":
            body["reasoning_effort"] = "low"          # faster, the task needs little reasoning
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
                **UA, "Content-Type": "application/json", "Authorization": f"Bearer {key}"})
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
            text = json.loads(raw)["choices"][0]["message"]["content"] or ""
            text = text.replace("**", "").strip()
            if text:
                print(f"assessment by {prov}/{model}", file=sys.stderr)
                m = re.search(r"CHANGED:\s*(.+?)\s*MEANING:\s*(.+)", text, re.S)
                if m:
                    return ("**What changed:** " + " ".join(m.group(1).split())[:450]
                            + "\n\n**What it could mean (not confirmed):** " + " ".join(m.group(2).split())[:450])
                return " ".join(text.split())[:900]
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
                block = diff_block(o, nw) if icon != "🗑️" else ""
                if icon == "🗑️":
                    desc = "Page removed from the docs."
                elif icon == "🆕":
                    desc = summarize(p, o, nw, [0])
                else:
                    desc = render_changes((o or {}).get("text", ""), (nw or {}).get("text", ""),
                                          page_title(p, nw or o), STYLE) or summarize(p, o, nw, [0])
                embeds.append({"title": f"{icon} {page_title(p, nw or o)}"[:250], "url": BASE + p,
                               "description": desc[:4000], "color": 0x2BD4A4})
                if block:
                    for_ai.append(f"## {page_title(p, nw or o)} ({p})\n{block}")
            if n > MAX_SUMMARIES:
                embeds.append({"description": f"…and {n - MAX_SUMMARIES} more pages. {BASE}", "color": 0x2BD4A4})
            embeds[-1]["footer"] = {"text": FOOTER_ANSI if STYLE == "ansi" else FOOTER}
            note = assess("\n\n".join(for_ai))
            if note:                  # short version first, details below
                embeds.insert(0, {"title": "🧭 In short", "description": note, "color": 0xF5A524,
                                  "footer": {"text": "AI-generated from the changes below, may be wrong. "
                                                     "Not confirmed by Plasma. Data, not advice."}})
            label = os.environ.get("POST_LABEL", "").strip()
            embeds[0]["author"] = {"name": f"Plasma docs changed ({n} page{'s' if n != 1 else ''})"
                                           + (f" · {label}" if label else "")}
            post_embeds(embeds)
            if os.environ.get("DISCORD_WEBHOOK_URL", "").strip() and not os.environ.get("POST_LABEL"):
                body = []
                if note:
                    body.append("### AI assessment (language model, from the diff only; NOT a statement by "
                                "Plasma, may be wrong)\n\n" + note)
                for icon, p, o, nw in items:
                    if icon == "🗑️":
                        txt = "Page removed from the docs."
                    elif icon == "🆕":
                        txt = "New page.\n\n" + (nw or {}).get("text", "")[:3000]
                    else:
                        txt = render_changes((o or {}).get("text", ""), (nw or {}).get("text", ""),
                                             page_title(p, nw or o), "md", 20000) or summarize(p, o, nw, [0])
                    body.append(f"### {icon} {page_title(p, nw or o)}\n{BASE}{p}\n\n{txt}")
                feedlog.log("docs", f"Docs changed ({n} page{'s' if n != 1 else ''})",
                            "~~crossed out~~ = removed, **bold** = new, § = section of the page.\n\n"
                            + "\n\n".join(body))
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
