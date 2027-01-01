#!/usr/bin/env python3
"""Plasma legal pages watcher (unofficial, Plasma Community Discord).

Reads the legal overview www.plasma.org/legal and every document linked there, compares only the
visible text with the last saved state, posts changes to the same Discord channel as the docs
watcher (red = removed, green = new) and writes them to data/log/legal.md (same format as docs.md).

Documents that Plasma adds to the overview are picked up automatically. A document that disappears
from the overview stays watched as long as its page exists.

What counts as visible text: everything in <main> except navigation, scripts and form controls.
Table rows become "Row: Column: value · Column: value", check mark icons are read from their
label ("Available"). For /legal the legal notes in the page footer are included, and the list
of documents is compared entry by entry, so new and removed entries are named explicitly.

Ignored on purpose: "Last verified <date>" (it is simply the time of the request).

State: data/legal/<page>.txt (text) and data/legal/state.json (titles, overview entries).
The first time a page is seen only the baseline is saved, nothing is posted.
A change must look the same in a second request 20 s later, otherwise it is left for the next run.
A page that cannot be read keeps its old state and the run ends with an error (the watchdog in
health.py sends a DM after 3 failed runs in a row).

Test without posting or saving:  python3 scripts/legal.py --selftest
"""
import difflib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser

import check
import feedlog

SITE = "https://www.plasma.org"
OVERVIEW = "/legal"
DIR = "data/legal"
STATE = f"{DIR}/state.json"
LOG_URL = "https://github.com/xplloop/plasma-docs-watch/blob/main/data/log/legal.md"
IGNORE = re.compile(r"^Last verified\b.{0,40}$")
FOOTER_HEAD = "Legal notes in the page footer"
CONFIRM_SECONDS = 20
COLOR = 0x8B7CF6
SYSTEM = (
    "You assess changes to the public legal pages (terms, fees, card agreements, country availability) of Plasma, "
    "a stablecoin company with the app and card Plasma One, for an unofficial community Discord. "
    "You get the exact text diff of each changed page. Answer in exactly two lines of plain English.\n"
    "CHANGED: one or two short sentences stating what changed in substance. Facts only, name the numbers.\n"
    "MEANING: one or two short sentences on what it could mean for users. "
    "Phrase reasons and consequences as possible, not certain ('could indicate', 'not confirmed'). "
    "Say plainly when a change looks cosmetic.\n"
    "Never give legal or investment advice, never predict prices, no hype, no emojis, no markdown. "
    "Do not repeat the diff word for word. Use only the diff you are given.")


class PageError(Exception):
    pass


# ---------- visible text ----------
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
SKIP = {"script", "style", "noscript", "template", "nav", "button", "select", "fieldset", "label", "dialog"}
BLOCK = {"p", "div", "section", "article", "header", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
         "table", "thead", "tbody", "tfoot", "tr", "blockquote", "dl", "dt", "dd", "details", "summary",
         "main", "footer", "aside", "br", "hr"}


class Visible(HTMLParser):
    """Collects .title, .lines (main), .notes (footer) and .entries (documents linked in main)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.skip = [], 0
        self.area = None                       # "main" | "footer"
        self.buf, self.prefix = "", ""
        self.lines, self.notes, self.entries = [], [], []
        self.title, self.heading = "", ""
        self.header, self.group, self.row, self.cell = None, "", None, None
        self.link = None

    # text
    def flush(self):
        text = " ".join(self.buf.split())
        self.buf = ""
        if self.link is not None or self.row is not None:
            return
        prefix, self.prefix = self.prefix, ""
        if not text or IGNORE.match(text):
            return
        if self.area == "footer":
            self.notes.append(text)
        elif self.area == "main":
            if prefix.startswith("#"):
                self.heading = text
                if prefix == "# " and not self.title:
                    self.title = text
                    return
            self.lines.append(prefix + text)

    def handle_data(self, data):
        if self.skip or not self.area:
            return
        if self.cell is not None:
            self.cell["text"] += data
        elif self.link is not None:
            if data.strip():
                self.link["parts"].append(" ".join(data.split()))
        else:
            self.buf += data

    # tags
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.skip:
            if tag not in VOID:
                self.stack.append((tag, True))
                self.skip += 1
            return
        if tag == "svg" or tag in SKIP or a.get("aria-hidden") == "true" or "hidden" in a:
            if tag == "svg" and a.get("aria-label") and a.get("aria-hidden") != "true":
                self.handle_data(" " + a["aria-label"] + " ")
            if tag not in VOID:
                self.stack.append((tag, True))
                self.skip += 1
            return
        if tag not in VOID:
            self.stack.append((tag, False))
        if tag == "main":
            self.area = "main"
        elif tag == "footer" and self.area is None:
            self.area = "footer"
        if not self.area:
            return
        if tag in ("td", "th"):
            self.cell = {"text": "", "th": tag == "th", "span": int(a.get("colspan") or 1)}
            return
        if self.cell is not None:
            if tag in BLOCK:
                self.cell["text"] += " "
            return
        if tag in BLOCK:
            self.flush()
        if tag == "table":
            self.header, self.group = None, ""
        elif tag == "tr":
            self.row = []
        elif re.fullmatch(r"h[1-6]", tag):
            self.prefix = "#" * int(tag[1]) + " "
        elif tag == "li":
            self.prefix = "* "
        elif tag == "a" and self.area == "main" and self.collect_links:
            href = (a.get("href") or "").replace(SITE, "")
            if href.startswith("/"):
                self.flush()
                self.link = {"href": href, "parts": [], "section": self.heading}

    collect_links = False

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag in VOID or not any(t == tag for t, _ in self.stack):
            return
        while self.stack:
            t, skipped = self.stack.pop()
            if skipped:
                self.skip -= 1
            else:
                self.close(t)
            if t == tag:
                break

    def close(self, tag):
        if not self.area:
            return
        if tag in ("td", "th") and self.cell is not None:
            self.cell["text"] = " ".join(self.cell["text"].split())
            if self.row is not None:
                self.row.append(self.cell)
            self.cell = None
        elif tag == "tr" and self.row is not None:
            row, self.row = self.row, None
            self.table_row(row)
        elif tag == "a" and self.link is not None:
            link, self.link = self.link, None
            if link["parts"]:
                self.entries.append({"href": link["href"], "title": link["parts"][0],
                                     "text": " ".join(link["parts"][1:]), "section": link["section"]})
        elif tag in BLOCK:
            self.flush()
        if tag in ("main", "footer"):
            self.flush()
            self.area = None

    def table_row(self, row):
        if not row or self.area != "main":
            return
        if self.header and len(row) == 1:                 # sub-heading inside a table, e.g. "Bank transfer"
            self.group = row[0]["text"]
            return
        if all(c["th"] for c in row):
            names = []
            for c in row:
                names += [c["text"]] * c["span"]
            if names != self.header:
                self.lines.append("Columns: " + " · ".join(c["text"] for c in row))
            self.header = names
            return
        if row[0]["th"]:
            first, rest = ", ".join(x for x in (self.group, row[0]["text"]) if x), row[1:]
        else:
            first, rest = "", row
        pos, cells = (1 if first else 0), []
        total = len(self.header or []) - pos
        for c in rest:
            label = " / ".join((self.header or [])[pos:pos + c["span"]])
            if c["span"] > 1 and c["span"] >= total:
                label = "All plans" if "Standard" in label else ""
            cells.append(f"{label}: {c['text']}" if label else c["text"])
            pos += c["span"]
        self.lines.append((first + " | " if first else "") + " · ".join(cells))


def parse(path: str, html: str) -> dict:
    p = Visible()
    p.collect_links = path == OVERVIEW
    p.feed(html)
    if not p.title or len(" ".join(p.lines)) + sum(len(e["title"]) for e in p.entries) < 200:
        raise PageError("no readable text found (page layout changed?)")
    lines = list(p.lines)
    out = {"title": p.title, "entries": []}
    if path == OVERVIEW:
        seen = {}
        for e in p.entries:
            seen.setdefault(e["href"], e)
        out["entries"] = list(seen.values())
        if len(out["entries"]) < 5:
            raise PageError(f"only {len(out['entries'])} documents found in the overview (page layout changed?)")
        notes = [n for i, n in enumerate(p.notes) if len(n) > 60 and n not in p.notes[:i]]
        lines += ["## " + FOOTER_HEAD] + notes
    out["text"] = "\n".join(lines)
    return out


# ---------- fetching ----------
def fetch(path: str) -> dict:
    """{"title","text","entries"} or {"gone": 404} or {"redirect": "/new-path"}"""
    local = os.environ.get("LEGAL_LOCAL_DIR")            # offline tests only
    if local:
        with open(os.path.join(local, path.strip("/").replace("/", "_") + ".html"), encoding="utf-8") as f:
            return parse(path, f.read())
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(SITE + path, headers={**check.UA, "Accept-Language": "en"})
            with urllib.request.urlopen(req, timeout=60) as r:
                final = r.geturl().split("?")[0].split("#")[0].rstrip("/")
                html = r.read().decode("utf-8", "replace")
            if final not in (SITE + path, SITE.replace("www.", "") + path):
                return {"redirect": final.replace(SITE, "")}
            return parse(path, html)
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return {"gone": e.code}
            last = f"HTTP {e.code}"
        except PageError as e:
            last = str(e)
        except Exception as e:
            last = str(e)
        time.sleep(5 * (attempt + 1))
    raise PageError(last)


# ---------- comparing ----------
def pair(rem: list, add: list) -> list:
    """Match removed and added lines of one block by similarity, keeping their order: [(old|None, new|None)]."""
    if not rem or not add:
        return [(r, None) for r in rem] + [(None, a) for a in add]
    if len(rem) * len(add) > 3000:
        if len(rem) == len(add):
            return list(zip(rem, add))
        return [(r, None) for r in rem] + [(None, a) for a in add]
    R, A = [check.tok(x) for x in rem], [check.tok(x) for x in add]

    def score(i, j):
        q = difflib.SequenceMatcher(None, R[i], A[j], autojunk=False).ratio()
        row_i, row_j = rem[i].split(" | ")[0], add[j].split(" | ")[0]
        if " | " in rem[i] and " | " in add[j]:           # table rows: only the same row belongs together
            return 1 + q if row_i == row_j else 0
        return q if q >= 0.5 else 0
    n, k = len(rem), len(add)
    S = [[score(i, j) for j in range(k)] for i in range(n)]
    best = [[0.0] * (k + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(k - 1, -1, -1):
            best[i][j] = max(best[i + 1][j], best[i][j + 1], (S[i][j] + best[i + 1][j + 1]) if S[i][j] else 0)
    out, i, j = [], 0, 0
    while i < n and j < k:
        if S[i][j] and best[i][j] == S[i][j] + best[i + 1][j + 1]:
            out.append((rem[i], add[j]))
            i, j = i + 1, j + 1
        elif best[i][j] == best[i + 1][j]:
            out.append((rem[i], None))
            i += 1
        else:
            out.append((None, add[j]))
            j += 1
    return out + [(r, None) for r in rem[i:]] + [(None, a) for a in add[j:]]


def trim(segs: list, ctx: int) -> list:
    """Shorten long unchanged stretches around a change to about `ctx` words on each side."""
    out = []
    for n, (kind, a, b) in enumerate(segs):
        if kind == "=":
            first, last = n == 0, n == len(segs) - 1
            if first and last:
                pass
            elif first and len(a) > ctx + 8:
                a = ["…"] + a[-ctx:]
            elif last and len(a) > ctx + 8:
                a = a[:ctx] + ["…"]
            elif not first and not last and len(a) > 2 * ctx + 8:
                a = a[:ctx] + ["…"] + a[-ctx:]
            b = a
        out.append([kind, a, b])
    return out


def cut(s: str, n: int) -> str:
    return s if n <= 0 or len(s) <= n else s[:n].rsplit(" ", 1)[0] + " …"


def render(old_t: str, new_t: str, short: bool, style: str) -> tuple:
    """(text, complete). short=True: for Discord, long paragraphs trimmed. short=False: full wording for the log."""
    parts, last_head, complete = [], "", True
    for rem, add, head in check.changes_ctx(old_t, new_t):
        for r, a in pair(rem, add):
            lead = ""
            if head and head != last_head and check.clean(r or a) != head:
                lead = f"**§ {check.esc(head)}**\n"
                last_head = head
            segs = check.segments(r, a) if r and a else None
            if segs:
                if short:
                    t = trim(segs, 40)
                    complete = complete and t == [list(x) for x in segs]
                    segs = t
                new = [check.show_changed(segs, style)]
            else:
                new = []
                for line, added in ((r, False), (a, True)):
                    if line:
                        c = cut(check.clean(line), 700 if short else 0)
                        complete = complete and c == check.clean(line)
                        new.append(check.show_line(c, added, style))
            new[0] = lead + new[0]
            parts += new
    text, all_shown = check.stack(parts, 2600 if short else 10 ** 9)
    return text, complete and all_shown


def entry_line(e: dict) -> str:
    where = f" (section: {check.esc(e['section'])})" if e.get("section") else ""
    desc = f" — {check.esc(e['text'])}" if e.get("text") else ""
    return f"**[{check.esc(e['title'])}]({SITE}{e['href']})**{desc}{where}"


def swap(old: str, new: str, style: str) -> str:
    if style == "ansi":
        return "\n" + check.block(check.inline([["~", [old] if old else [], [new] if new else []]], "ansi"))
    return " " + " ".join(x for x in (f"~~{check.esc(old)}~~" if old else "",
                                      f"**{check.esc(new)}**" if new else "") if x)


def entry_changes(old: list, new: list, style: str) -> list:
    """Explicit messages for the list of documents on /legal."""
    o, n = {e["href"]: e for e in old}, {e["href"]: e for e in new}
    gone, fresh = [e for h, e in o.items() if h not in n], [e for h, e in n.items() if h not in o]
    out = []
    for g in list(gone):                                   # same title, new address = moved, not new
        m = next((f for f in fresh if f["title"] == g["title"]), None)
        if m:
            gone.remove(g)
            fresh.remove(m)
            out.append(f"🔗 **New address:** {entry_line(m)}\nbefore: {SITE}{g['href']}")
    out = [f"🆕 **New entry in the overview:** {entry_line(e)}" for e in fresh] \
        + [f"🗑️ **Entry removed from the overview:** {entry_line(e)}" for e in gone] + out
    for h, e in n.items():
        if h in o:
            for key, name in (("title", "Entry renamed"), ("text", "Entry description changed")):
                if o[h][key] != e[key]:
                    out.append(f"✏️ **{name}** ({SITE}{h}):" + swap(o[h][key], e[key], style))
            if o[h].get("section") != e.get("section"):
                out.append(f"✏️ **Entry moved:** {check.esc(e['title'])}, from section "
                           f"“{check.esc(o[h].get('section', ''))}” to “{check.esc(e.get('section', ''))}”")
    return out


def compare(path: str, old: dict, new: dict) -> dict:
    """{} if nothing changed, else {"title","short","full","ai","complete"}"""
    title = new.get("title") or old.get("title") or path
    if "gone" in new or "redirect" in new:
        if (old.get("gone"), old.get("redirect")) == (new.get("gone"), new.get("redirect")):
            return {}
        msg = (f"🗑️ **Page no longer available** (HTTP {new['gone']}). The last saved wording stays in the "
               f"repository." if "gone" in new else f"➡️ **Page now redirects to** {new['redirect']}")
        return {"title": title, "short": msg, "full": msg, "ai": msg, "complete": True}
    def head(style):
        parts = []
        if old.get("gone") or old.get("redirect"):
            parts.append("♻️ **Page is available again.**")
        if old.get("title") and old["title"] != new["title"]:
            parts.append("✏️ **Page title:**" + swap(old["title"], new["title"], style))
        if path == OVERVIEW:
            parts += entry_changes(old.get("entries", []), new["entries"], style)
        return parts

    full, _ = render(old.get("text", ""), new["text"], False, "md")
    full_head = "\n\n".join(head("md"))
    if not full_head and not full:
        return {}
    short, complete = render(old.get("text", ""), new["text"], True, check.STYLE)
    short_head, all_shown = check.stack(head(check.STYLE), 1200)
    return {"title": title, "short": "\n\n".join(x for x in (short_head, short) if x),
            "full": "\n\n".join(x for x in (full_head, full) if x), "complete": complete and all_shown,
            "ai": "\n\n".join(x for x in (full_head, check.diff_block(old, new, 5000)) if x)}


# ---------- state ----------
def txt_file(path: str) -> str:
    return f"{DIR}/{path.strip('/').replace('/', '_')}.txt"


def load() -> dict:
    try:
        with open(STATE, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return {}
    for path, s in state.items():
        with open(txt_file(path), encoding="utf-8") as f:
            s["text"] = f.read().rstrip("\n")
    return state


def save(state: dict) -> None:
    os.makedirs(DIR, exist_ok=True)
    for path, s in state.items():
        with open(txt_file(path), "w", encoding="utf-8") as f:
            f.write(s.get("text", "") + "\n")
    meta = {p: {k: v for k, v in s.items() if k != "text"} for p, s in state.items()}
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=1, sort_keys=True, ensure_ascii=False)


# ---------- Discord and log ----------
def publish(changes: list, to_log: bool = True) -> None:
    n = len(changes)
    embeds = []
    for path, c in changes:
        more = "" if c["complete"] else f"\n\n[Full old and new wording]({LOG_URL})"
        embeds.append({"title": f"⚖️ {c['title']}"[:250], "url": SITE + path,
                       "description": c["short"][:3900] + more, "color": COLOR})
    embeds[-1]["footer"] = {"text": check.FOOTER_ANSI if check.STYLE == "ansi" else check.FOOTER}
    note = check.assess("\n\n".join(f"## {c['title']} ({p})\n{c['ai']}" for p, c in changes), SYSTEM)
    if note:
        embeds.insert(0, {"title": "🧭 In short", "description": note, "color": 0xF5A524,
                          "footer": {"text": "AI-generated from the changes below, may be wrong. Not confirmed by "
                                             "Plasma. Not legal advice."}})
    label = f"Plasma legal pages changed ({n} page{'s' if n != 1 else ''})"
    embeds[0]["author"] = {"name": label}
    check.post_embeds(embeds)
    if not to_log:
        return
    body = ["~~crossed out~~ = removed, **bold** = new, § = section of the page."]
    if note:
        body.append("### AI assessment (language model, from the diff only; NOT a statement by Plasma, "
                    "may be wrong)\n\n" + note)
    body += [f"### ⚖️ {c['title']}\n{SITE}{p}\n\n{c['full']}" for p, c in changes]
    feedlog.log("legal", label.replace("Plasma legal", "Legal"), "\n\n".join(body))


def linked(overview: dict) -> list:
    """Paths of the documents linked in the overview, without #sections, each once."""
    out = []
    for e in overview.get("entries", []):
        path = e["href"].split("#")[0].split("?")[0].rstrip("/")
        if path and path != OVERVIEW and path not in out:
            out.append(path)
    return out


def pages(state: dict) -> list:
    return [OVERVIEW] + [p for p in state if p != OVERVIEW]


def main() -> int:
    state, changes, errors, first = load(), [], [], []
    todo = pages(state)
    for path in todo:                          # the overview comes first and may add documents to the list
        try:
            new = fetch(path)
            if path == OVERVIEW:
                todo += [p for p in linked(new) if p not in todo]
            old = state.get(path)
            if old is None:
                if "text" not in new:                  # dead or redirected link, try again next time
                    print(f"{path}: no page to save yet {new}")
                    continue
                state[path] = new
                first.append(path)
                continue
            c = compare(path, old, new)
            if not c:
                state[path] = {**old, **new} if "text" in new else old
                continue
            time.sleep(0 if os.environ.get("LEGAL_LOCAL_DIR") else CONFIRM_SECONDS)
            again = fetch(path)
            if again != new:
                raise PageError("two requests gave different text, checking again in the next run")
            changes.append((path, c))
            keep = {k: v for k, v in old.items() if k not in ("gone", "redirect")}
            state[path] = new if "text" in new else {**keep, **new}
        except PageError as e:
            errors.append(f"{path}: {e}")
    if changes:
        publish(changes)                                   # raises on failure -> state stays, retried next run
    save(state)
    if first:
        print("Baseline saved, nothing posted: " + ", ".join(first))
    print(f"{len(changes)} changed, {len(todo) - len(errors)} of {len(todo)} pages read.")
    for e in errors:
        print("ERROR " + e, file=sys.stderr)
    return 1 if errors else 0


def selftest() -> int:
    """Reads the live pages, invents an older version of them and prints the resulting post. Saves nothing."""
    os.environ.pop("DISCORD_WEBHOOK_URL", None)
    changes, saved = [], load()
    todo = pages(saved)
    for path in todo:
        new = fetch(path)
        if "text" not in new:
            print(f"{path}: {new}")
            continue
        if path == OVERVIEW:
            todo += [p for p in linked(new) if p not in todo]
        print(f"{path}: {new['title']}, {len(new['text'])} characters, {len(new['entries'])} entries, "
              f"unchanged vs. saved state: {not compare(path, saved.get(path, new), new)}")
        old = json.loads(json.dumps(new))
        if path == OVERVIEW:
            del old["entries"][3]
            old["entries"].append({"href": "/old-terms", "title": "Old Terms", "text": "Invented for this test.",
                                   "section": "Plasma One"})
        elif path == "/legal/fees":
            old["text"] = old["text"].replace("$55 a month", "$45 a month").replace("200,000 XPL", "100,000 XPL")
        elif path == "/legal/availability":
            old["text"] = re.sub(r"(?m)^(Germany \| .*?)Available", r"\1Not available", old["text"], count=1)
        c = compare(path, old, new)
        if c:
            changes.append((path, c))
    publish(changes, to_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(selftest() if "--selftest" in sys.argv else main())
