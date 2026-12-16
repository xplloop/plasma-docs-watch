#!/usr/bin/env python3
"""Whale alerts for the Plasma Community Discord (unofficial).

Watches the native XPL balance of the top holders (scripts/watchlist.csv).
Each run compares balances with the previous run. When a wallet moves at least
the threshold of its category, the bot
  * finds the actual transfer (block + tx),
  * follows the money one or two hops (exchange deposit pattern, busy hubs),
  * adds context (USD value, share of 24h volume, how much of what it received a
    team/investor wallet has already sent out),
  * and later edits the alert if XPL that was still sitting in the receiving
    wallet moves on (follow-up, up to 48 hours).

It also keeps per-wallet in/out totals and a log of insider outflows that the
weekly report in #xpl-data uses.

Neutral wording only. "Likely" labels are heuristics, never confirmed facts.

Test without posting:  python3 scripts/whale.py --replay <txhash> [<txhash> ...]
"""
import csv
import datetime as dt
import json
import os
import sys
import time
import urllib.request

import feedlog

RPC = "https://rpc.plasma.to"
STATE = "data/whale-state.json"
SCAN = "https://plasmascan.to"
WXPL = "0x6100e367285b01f48d07953803a2d8dca5d19873"
RATE = 0.98769                      # blocks per second (measured Dec 2026)
FLOWS_START = dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)
PING_ROLE = os.environ.get("WHALE_PING_ROLE", "").strip()   # Discord role id for very large moves
PING_MIN = 50e6
BUSY_NONCE = 3000                   # wallets that sent this many txs are treated as likely exchange/OTC
FOLLOW_HOURS = 48
FLOWS_VERSION = 2                   # bump to rebuild the in/out history from scratch

# Calibrated 2026-12-10 against 30 days of history (top 100 wallets).
# "trader" = unlabeled wallets that move almost daily (market makers / hot wallets).
# "infra" (WXPL, LayerZero, Unit) and "routine" (cashback funding) never alert.
THRESHOLDS = {
    "plasma": float(os.environ.get("WHALE_T_PLASMA", 10e6)),
    "insider": float(os.environ.get("WHALE_T_INSIDER", 5e6)),
    "whale": float(os.environ.get("WHALE_T_WHALE", 10e6)),
    "trader": float(os.environ.get("WHALE_T_TRADER", 50e6)),
    "exchange": float(os.environ.get("WHALE_T_EXCHANGE", 25e6)),   # net per exchange
}
FLOW_CATS = ("insider", "plasma")    # wallets whose lifetime in/out we track
MAX_POSTS = 3
FOOTER = "Likely ≠ confirmed · Moved ≠ sold · Data, not advice · rpc.plasma.to, labels plasmascan.to"
RED, GREEN, ORANGE, BLUE, GREY = 0xE5484D, 0x2BD4A4, 0xF5A524, 0x3B82F6, 0x80848E
EXCHANGE_KINDS = ("exchange", "likely_exchange", "deposit_like")
UA = {"User-Agent": "plasma-community-xpl-data"}


# ---------- RPC ----------
def post(body, tries=8):
    data = json.dumps(body).encode()
    for k in range(tries):
        try:
            req = urllib.request.Request(RPC, data=data, headers={"Content-Type": "application/json", **UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                j = json.loads(r.read())
            if isinstance(body, list):
                if isinstance(j, list) and all("result" in x for x in j):
                    return [x["result"] for x in sorted(j, key=lambda x: x["id"])]
            elif "result" in j:
                return j["result"]
        except Exception:
            pass
        time.sleep(min(1.0 * (k + 1), 6))
    raise RuntimeError(f"RPC failed: {str(body)[:120]}")


def call(method, *params):
    return post({"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)})


def balances(addrs, block):
    out = []
    for i in range(0, len(addrs), 25):
        chunk = addrs[i:i + 25]
        r = post([{"jsonrpc": "2.0", "id": j, "method": "eth_getBalance", "params": [a, hex(block)]}
                  for j, a in enumerate(chunk)])
        out += [int(x, 16) / 1e18 for x in r]
    return out


def bal(addr, block):
    return int(call("eth_getBalance", addr, hex(block)), 16) / 1e18


def nonce(addr, block="latest"):
    return int(call("eth_getTransactionCount", addr, block if block == "latest" else hex(block)), 16)


def is_contract(addr):
    return call("eth_getCode", addr, "latest") not in ("0x", "0x0", None)


def find_transfers(addr, lo, hi, min_value):
    """Native transfers >= min_value touching addr in blocks (lo, hi]. Bisection on balance."""
    found = []
    b_lo, b_hi = bal(addr, lo), bal(addr, hi)
    stack = [(lo, hi, b_lo, b_hi)]
    calls = 0
    while stack and calls < 400:
        a, b, va, vb = stack.pop()
        if abs(vb - va) < min_value * 0.5 and len(found) > 0:
            continue
        if b - a <= 25:
            blocks = post([{"jsonrpc": "2.0", "id": j, "method": "eth_getBlockByNumber", "params": [hex(n), True]}
                           for j, n in enumerate(range(a + 1, b + 1))])
            calls += 1
            for blk in blocks:
                for tx in blk["transactions"]:
                    v = int(tx["value"], 16) / 1e18
                    if v >= min_value and addr.lower() in ((tx["from"] or "").lower(), (tx.get("to") or "").lower()):
                        found.append({"hash": tx["hash"], "from": (tx["from"] or "").lower(),
                                      "to": (tx.get("to") or "").lower(), "v": v, "block": int(blk["number"], 16)})
            continue
        mid = (a + b) // 2
        vm = bal(addr, mid)
        calls += 1
        if abs(vm - va) >= min_value * 0.5:
            stack.append((a, mid, va, vm))
        if abs(vb - vm) >= min_value * 0.5:
            stack.append((mid, b, vm, vb))
    return found


# ---------- formatting ----------
def m(x):
    return f"{x / 1e6:,.1f}M"


def short(a):
    return f"{a[:6]}…{a[-4:]}"


def link(a):
    return f"[`{short(a)}`]({SCAN}/address/{a})"


def usd_s(v):
    if v >= 1e6:
        return f"${v / 1e6:,.1f}M"
    return f"${v / 1e3:,.0f}k"


def value_line(x, mkt):
    price, vol = mkt
    parts = []
    if price:
        parts.append(f"≈ {usd_s(x * price)}")
        if vol:
            share = x * price / vol * 100
            parts.append(f"{share:.0f}% of 24h trading volume" if share >= 1 else "<1% of 24h trading volume")
    return f"**{m(x)} XPL**" + (f" ({' · '.join(parts)})" if parts else "")


def ago(blocks):
    mins = max(0, blocks / RATE / 60)
    if mins < 2:
        return "within a minute"
    if mins < 90:
        return f"{mins:.0f} min later"
    return f"{mins / 60:.0f} h later"


def market():
    """(price USD, 24h volume USD) from CoinGecko; price-only fallback DefiLlama."""
    try:
        req = urllib.request.Request("https://api.coingecko.com/api/v3/simple/price?ids=plasma&vs_currencies=usd"
                                     "&include_24hr_vol=true", headers=UA)
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read())["plasma"]
        return float(j["usd"]), (float(j.get("usd_24h_vol") or 0) or None)
    except Exception:
        pass
    try:
        req = urllib.request.Request("https://coins.llama.fi/prices/current/coingecko:plasma", headers=UA)
        with urllib.request.urlopen(req, timeout=20) as r:
            return float(json.loads(r.read())["coins"]["coingecko:plasma"]["price"]), None
    except Exception:
        return None, None


def cap(s):
    return s[:1].upper() + s[1:] if s else s


def exchange_name(label):
    return (label or "Exchange").split(":")[0].split(" ")[0]


# ---------- who is this ----------
def who(info, addr):
    w = info.get(addr)
    if not w:
        return None
    if w["label"]:
        return w["label"]
    return "very active top-100 wallet" if w["category"] == "trader" else "top-100 wallet"


def kind_of_known(w):
    if w["category"] == "exchange":
        return "exchange"
    if (w["label"] or "").lower().startswith(("likely exchange", "very active wallet (likely")):
        return "likely_exchange"
    return w["category"]


def classify(addr, recv_block, value, info, head, depth=0):
    """Where did XPL sent to addr end up? Returns dict(kind, text, held, final)."""
    addr = addr.lower()
    w = info.get(addr)
    if w:
        k = kind_of_known(w)
        name = exchange_name(w["label"]) if k == "exchange" else who(info, addr)
        return {"kind": k, "text": f"{name} {link(addr)}", "held": False, "final": addr}
    if addr == WXPL:
        return {"kind": "contract", "text": "wrapped into WXPL", "held": False, "final": addr}
    if is_contract(addr):
        return {"kind": "contract", "text": f"a contract {link(addr)}", "held": False, "final": addr}
    sent = nonce(addr)
    if sent >= BUSY_NONCE:
        return {"kind": "likely_exchange",
                "text": f"a very active wallet {link(addr)} ({sent:,} txs sent, typical for an exchange or OTC desk)",
                "held": False, "final": addr}
    fresh = nonce(addr, recv_block - 1) <= 3       # at most a few test sends before
    label = "new wallet" if fresh else "wallet"
    now_bal = bal(addr, head)
    if now_bal >= value * 0.5 or depth >= 2:
        return {"kind": "held", "text": f"{label} {link(addr)}", "held": now_bal >= value * 0.5, "final": addr}
    # search from the receiving block on: the balance is high right after the receipt, so bisection works
    # even for wallets that pass everything on within seconds
    outs = [t for t in find_transfers(addr, recv_block, head, value * 0.5) if t["from"] == addr]
    if not outs:
        return {"kind": "moved", "text": f"{label} {link(addr)}, moved on (route not traced)", "held": False,
                "final": addr}
    nxt = max(outs, key=lambda t: t["v"])
    sub = classify(nxt["to"], nxt["block"], nxt["v"], info, head, depth + 1)
    deposit = fresh and (nxt["block"] - recv_block) / RATE <= 3600 and nxt["v"] >= value * 0.9
    text = f"{label} {link(addr)}, forwarded {ago(nxt['block'] - recv_block)} to {sub['text']}"
    if deposit and sub["kind"] in ("exchange", "likely_exchange"):
        text += " · typical exchange deposit pattern"
    kind = sub["kind"]
    if deposit and kind in ("held", "moved"):
        kind = "deposit_like"
    return {"kind": kind, "text": text, "held": sub["held"], "final": sub["final"]}


# ---------- wallet history (in/out totals) ----------
def backfill_flows(wl, head):
    """Daily balance samples since FLOWS_START for insider/plasma wallets -> lifetime in/out estimates."""
    ws = [w for w in wl if w["category"] in FLOW_CATS]
    addrs = [w["address"] for w in ws]
    now = time.time()
    days = int((now - FLOWS_START.timestamp()) // 86400)
    pts = [(FLOWS_START + dt.timedelta(days=i)).date() for i in range(days + 1)]
    blocks = [int(head - (now - dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp()) * RATE)
              for d in pts] + [head]
    series = [balances(addrs, b) for b in blocks]
    flows, log = {}, []
    recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=35)).date()
    for j, w in enumerate(ws):
        f = {"in": 0.0, "out": 0.0, "first_in": None, "last_out": None}
        if series[0][j] > 1000:        # already held XPL on Sep 1
            f["in"] += series[0][j]
            f["first_in"] = str(pts[0])
        for i in range(1, len(series)):
            d = series[i][j] - series[i - 1][j]
            day = str(pts[min(i, len(pts) - 1)])
            if d > 1000:
                f["in"] += d
                f["first_in"] = f["first_in"] or day
            elif d < -1000:
                f["out"] -= d
                f["last_out"] = day
                if w["category"] == "insider" and pts[min(i, len(pts) - 1)] >= recent:
                    log.append({"t": day + "T23:59:00+00:00", "a": w["address"].lower(), "v": -d, "dest": None})
        flows[w["address"].lower()] = f
    print(f"backfilled flows for {len(ws)} wallets over {days} days")
    return flows, log


def context_line(f, now_bal):
    """Context for a team/investor/plasma wallet that just sent XPL out."""
    parts = []
    if f and f.get("in", 0) > 0:
        if f.get("prev_out", 0) < 1000:
            since = f"since it was funded ({dt.date.fromisoformat(f['first_in']):%b %d})" if f.get("first_in") else ""
            parts.append(f"First outgoing move {since}".strip())
        pct = min(100, f["out"] / f["in"] * 100)
        parts.append(f"has now sent out {pct:.0f}% of the XPL it received")
    parts.append("wallet is now empty" if now_bal < 50_000 else f"still holds **{m(now_bal)} XPL**")
    s = " · ".join(parts)
    return s[0].upper() + s[1:]


# ---------- Discord ----------
def webhook(payload, edit_id=None):
    """Post (returns message id) or edit a webhook message."""
    hook = os.environ.get("WHALE_WEBHOOK", "").strip()
    payload.setdefault("allowed_mentions", {"parse": []})
    if not edit_id:
        payload["username"] = "XPL Whale Alert"
    if not hook:
        print("[no webhook]", "EDIT" if edit_id else "POST", json.dumps(payload, ensure_ascii=False))
        return None
    url, method = (f"{hook}/messages/{edit_id}", "PATCH") if edit_id else (f"{hook}?wait=true", "POST")
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", **UA}, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
    for e in payload.get("embeds", []):
        if e.get("title") and "How to read" not in e["title"]:
            feedlog.log("whale", ("UPDATED · " if edit_id else "") + e["title"], e.get("description", ""))
    try:
        return json.loads(body)["id"]
    except Exception:
        return None


INTRO_VERSION = 2
INTRO = {
    "title": "🐋 How to read #whale-alerts",
    "color": BLUE,
    "description": (
        "Every hour a bot checks the XPL balance of the **100 largest wallets** on Plasma and posts when one of "
        "them moves a large amount. It then **follows the money** one or two steps to show where it went.\n\n"
        "**Colors**\n"
        "🔴 XPL went to an exchange or a likely exchange/OTC wallet · net inflow to an exchange\n"
        "🟢 Net outflow from an exchange · withdrawal from an exchange\n"
        "🟠 Team, investor or Plasma wallet moved XPL somewhere else\n"
        "🔵 Other large moves\n\n"
        "**What the lines mean**\n"
        "• *Team / Investor wallet #N*: wallets funded by Plasma: Team or Plasma: Investor (allocations after "
        "the unlock). The number stays the same, so you can spot repeat movers.\n"
        "• *forwarded … typical exchange deposit pattern*: a fresh wallet passed everything on within minutes. "
        "That is how exchange deposit addresses behave.\n"
        "• *likely exchange/OTC*: very active unlabeled wallets. Our read of on-chain behaviour, not confirmed.\n"
        "• *has sent out X%*: how much of the XPL this wallet ever received has left it so far.\n"
        "• If XPL is still sitting in the receiving wallet, the alert gets an **Update** line when it moves on "
        "(up to 48 h).\n\n"
        "**Thresholds** (checked against 30 days of history): team/investor wallets ≥ 5M · Plasma wallets and other "
        "holders ≥ 10M · very active wallets ≥ 50M · exchanges net ≥ 25M per exchange. "
        "Routine moves (WXPL, bridge, cashback funding) are skipped. Weekly totals are in #xpl-data.\n\n"
        "**Moves of 50M+ XPL** ping the role **Whale Ping**. Pick it under Channels & Roles if you want that.\n\n"
        "Sending XPL to an exchange is not a sale, and we can't see trades. Moved ≠ sold."
    ),
    "footer": {"text": "Unofficial community bot · Data, not advice"},
}


# ---------- building an alert ----------
def build_wallet_alert(w, d, txs, info, flows, now_bal, mkt, head):
    """Embed for a non-exchange wallet whose balance changed by d. Returns (embed, follow, log_dest, biggest)."""
    a = w["address"].lower()
    cat = w["category"]
    name = cap(who(info, a) or "Wallet")
    lines, follow, dests = [], [], []
    outgoing = [t for t in txs if t["from"] == a]
    incoming = [t for t in txs if t["to"] == a]
    title, color = "🔵 Large XPL move", BLUE
    biggest = max([t["v"] for t in txs], default=abs(d))
    if outgoing:
        by_to = {}                    # merge test transfers + main transfer to the same receiver
        for t in outgoing:
            g = by_to.setdefault(t["to"], {"v": 0.0, "block": t["block"], "hash": t["hash"], "max": 0.0})
            g["v"] += t["v"]
            if t["v"] > g["max"]:          # timing and link follow the main transfer, not the test sends
                g["max"], g["hash"], g["block"] = t["v"], t["hash"], t["block"]
        for to, g in sorted(by_to.items(), key=lambda kv: -kv[1]["v"])[:2]:
            c = classify(to, g["block"], g["v"], info, head)
            dests.append(c["kind"])
            lines.append(value_line(g["v"], mkt))
            lines.append(f"{name} {link(a)} → {c['text']} · [tx]({SCAN}/tx/{g['hash']})")
            if c["held"]:
                follow.append({"addr": c["final"], "v": g["v"], "block": g["block"]})
        base = name.split(" #")[0]
        if any(k in EXCHANGE_KINDS for k in dests):
            title, color = f"🔴 {base} → {'exchange' if 'exchange' in dests else 'likely exchange'}", RED
        elif cat in ("insider", "plasma"):
            title, color = f"🟠 {base} moved XPL", ORANGE
        if cat in FLOW_CATS:
            lines.append(context_line(flows.get(a), now_bal))
        else:
            lines.append("Wallet is now empty" if now_bal < 50_000 else f"Still holds **{m(now_bal)} XPL**")
    elif incoming:
        t = max(incoming, key=lambda t: t["v"])
        src = info.get(t["from"])
        is_ex = bool(src and src["category"] == "exchange")
        src_txt = exchange_name(src["label"]) if is_ex else cap(who(info, t["from"]) or "wallet")
        lines.append(value_line(t["v"], mkt))
        lines.append(f"{src_txt} {link(t['from'])} → {name} {link(a)} · [tx]({SCAN}/tx/{t['hash']})")
        lines.append(f"Now holds **{m(now_bal)} XPL**")
        if is_ex:
            title, color = f"🟢 Withdrawal from {exchange_name(src['label'])}", GREEN
    else:
        title, color = "⚪ Balance change via a contract", GREY
        lines.append(f"{name} {link(a)}: {'+' if d > 0 else '−'}{value_line(abs(d), mkt)}")
        lines.append("No direct transfer (a contract or bridge was used)")
    embed = {"title": title, "description": "\n".join(lines), "color": color, "footer": {"text": FOOTER}}
    log_dest = "exchange" if any(k in EXCHANGE_KINDS for k in dests) else (dests[0] if dests else None)
    return embed, follow, log_dest, biggest


def build_exchange_alert(name, net, n_wallets, span, mkt):
    inflow = net > 0
    title = f"🔴 Net inflow to {name}" if inflow else f"🟢 Net outflow from {name}"
    lines = [value_line(abs(net), mkt),
             f"Net {'into' if inflow else 'out of'} {n_wallets} known {name} wallet{'s' if n_wallets > 1 else ''} "
             f"({span}). Moves between {name}'s own wallets cancel out."]
    return {"title": title, "description": "\n".join(lines), "color": RED if inflow else GREEN,
            "footer": {"text": FOOTER}}


def send(embed, big):
    payload = {"embeds": [embed]}
    if big and PING_ROLE:
        payload["content"] = f"<@&{PING_ROLE}>"
        payload["allowed_mentions"] = {"parse": [], "roles": [PING_ROLE]}
    return webhook(payload)


# ---------- follow-ups ----------
def run_followups(state, info, head):
    keep = []
    for p in state.get("pending", []):
        try:
            if time.time() - p["t"] > FOLLOW_HOURS * 3600:
                continue
            if bal(p["addr"], head) >= p["v"] * 0.5:
                keep.append(p)
                continue
            outs = [t for t in find_transfers(p["addr"], p["block"], head, p["v"] * 0.5) if t["from"] == p["addr"]]
            if outs:
                nxt = max(outs, key=lambda t: t["v"])
                c = classify(nxt["to"], nxt["block"], nxt["v"], info, head, depth=1)
                upd = f"\n**Update:** moved on {ago(nxt['block'] - p['block'])} to {c['text']} · " \
                      f"[tx]({SCAN}/tx/{nxt['hash']})"
                to_ex = c["kind"] in EXCHANGE_KINDS
            else:
                upd, to_ex = "\n**Update:** moved on (route not traced)", False
            emb = p["embed"]
            emb["description"] += upd
            if to_ex:
                emb["color"] = RED
                emb["title"] = emb["title"].replace("🟠", "🔴").replace("🔵", "🔴").replace(" moved XPL", " → likely exchange")
            if p.get("msg"):
                webhook({"embeds": [emb]}, edit_id=p["msg"])
            else:
                print("[follow-up]", upd)
        except Exception as e:
            print("follow-up failed:", e)
            keep.append(p)
    state["pending"] = keep


# ---------- main ----------
def load_watchlist():
    wl = list(csv.DictReader(open("scripts/watchlist.csv"), delimiter=";"))
    return wl, {w["address"].lower(): w for w in wl}


def update_flows(state, wl, now_vals, prev, now_iso):
    flows = state["flows"]
    log = state.setdefault("insider_log", [])
    for w, v in zip(wl, now_vals):
        a = w["address"].lower()
        if w["category"] not in FLOW_CATS:
            continue
        f = flows.setdefault(a, {"in": 0.0, "out": 0.0, "first_in": None, "last_out": None})
        f["prev_out"] = f["out"]
        if a not in prev:
            continue
        d = v - prev[a]
        if d > 1000:
            f["in"] += d
            f["first_in"] = f["first_in"] or now_iso[:10]
        elif d < -1000:
            f["out"] -= d
            f["last_out"] = now_iso[:10]
            if w["category"] == "insider":
                log.append({"t": now_iso, "a": a, "v": -d, "dest": None})
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=35)).isoformat()
    state["insider_log"] = [e for e in log if e["t"] >= cutoff]


def main():
    wl, info = load_watchlist()
    addrs = [w["address"] for w in wl]
    head = int(call("eth_blockNumber"), 16) - 5
    mkt = market()
    now_vals = balances(addrs, head)
    now_bal = {w["address"].lower(): v for w, v in zip(wl, now_vals)}
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    try:
        state = json.load(open(STATE))
    except FileNotFoundError:
        state = {}
    prev_block = state.get("block")
    prev = state.get("balances", {})
    if state.get("intro") != INTRO_VERSION:
        webhook({"embeds": [INTRO]})
        state["intro"] = INTRO_VERSION
    if state.get("flows_v") != FLOWS_VERSION:
        state["flows"], state["insider_log"] = backfill_flows(wl, head)
        state["flows_v"] = FLOWS_VERSION
        update_flows(state, wl, now_vals, {}, now_iso)     # backfill already covers everything up to now
    else:
        update_flows(state, wl, now_vals, prev, now_iso)
    run_followups(state, info, head)

    events = []
    hours = max(1, round((head - prev_block) / RATE / 3600)) if prev_block else 1
    span = "last hour" if hours <= 1 else f"last {hours} hours"
    if prev_block and head - prev_block < 6 * 3600 * 2:   # ignore if the last run is too old
        groups = {}
        for w, v in zip(wl, now_vals):
            a = w["address"].lower()
            if a not in prev or w["category"] not in THRESHOLDS:
                continue
            d = v - prev[a]
            if w["category"] == "exchange":
                g = exchange_name(w["label"])
                groups.setdefault(g, [0.0, []])
                groups[g][0] += d
                groups[g][1].append(w)
            elif abs(d) >= THRESHOLDS[w["category"]]:
                events.append((w, d))
        for g, (net, ws) in groups.items():
            if abs(net) >= THRESHOLDS["exchange"]:
                events.append(({"address": ws[0]["address"], "label": g, "category": "exchange",
                                "wallets": len(ws)}, net))

    handled, out = set(), []
    for w, d in sorted(events, key=lambda e: -abs(e[1])):
        a = w["address"].lower()
        if a in handled:
            continue
        handled.add(a)
        if w["category"] == "exchange":
            out.append((build_exchange_alert(w["label"], d, w["wallets"], span, mkt), [], abs(d)))
            continue
        txs = find_transfers(w["address"], prev_block, head, min(abs(d), THRESHOLDS[w["category"]]) * 0.5)
        embed, follow, dest, biggest = build_wallet_alert(w, d, txs, info, state["flows"], now_bal[a], mkt, head)
        for t in txs:
            handled |= {t["from"], t["to"]}
        if dest:
            for e in state["insider_log"]:
                if e["a"] == a and e["t"] == now_iso:
                    e["dest"] = dest
        out.append((embed, follow, biggest))

    pending = state.setdefault("pending", [])
    for embed, follow, big in out[:MAX_POSTS]:
        msg = send(embed, big >= PING_MIN)
        for f in follow:
            pending.append({**f, "msg": msg, "embed": embed, "t": time.time()})
    if len(out) > MAX_POSTS:
        webhook({"content": f"+{len(out) - MAX_POSTS} more large moves since the last check, see plasmascan.to"})
    state.update({"block": head, "balances": now_bal, "last_events": len(out)})
    for f in state["flows"].values():
        f.pop("prev_out", None)
    os.makedirs("data", exist_ok=True)
    json.dump(state, open(STATE, "w"))
    print(f"whale: {len(events)} raw events, {len(out)} posts, {len(state['pending'])} follow-ups open")


def replay(hashes):
    """Print the alert that a past outgoing transfer would produce (nothing is posted)."""
    os.environ.pop("WHALE_WEBHOOK", None)
    wl, info = load_watchlist()
    head = int(call("eth_blockNumber"), 16) - 5
    mkt = market()
    try:
        flows = json.load(open(STATE)).get("flows")
    except FileNotFoundError:
        flows = None
    flows = flows or backfill_flows(wl, head)[0]
    for h in hashes:
        tx = call("eth_getTransactionByHash", h)
        frm, to = tx["from"].lower(), (tx["to"] or "").lower()
        blk, v = int(tx["blockNumber"], 16), int(tx["value"], 16) / 1e18
        w = info.get(frm) or {"address": frm, "label": "", "category": "whale"}
        f = dict(flows.get(frm) or {})
        if f:
            f["prev_out"] = max(0.0, f["out"] - v)
        t = {"hash": h, "from": frm, "to": to, "v": v, "block": blk}
        embed, follow, dest, big = build_wallet_alert(w, -v, [t], info, {frm: f} if f else {},
                                                      bal(frm, head), mkt, head)
        print(json.dumps({"tx": h, "dest": dest, "follow": follow, "ping": big >= PING_MIN, "embed": embed},
                         ensure_ascii=False, indent=1))


if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--replay":
        replay(sys.argv[2:])
    else:
        main()
