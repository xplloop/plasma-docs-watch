#!/usr/bin/env python3
"""Whale alerts for the Plasma Community Discord (unofficial).

Watches the native XPL balance of the top holders (scripts/watchlist.csv).
Each run compares balances with the previous run. A wallet whose balance moved
by at least the threshold of its category triggers an alert. For wallets with
few transactions we look up the actual transfer (block + tx), so the post can
name sender, receiver and link the transaction.

Neutral wording only. No interpretation.
"""
import csv
import json
import os
import time
import urllib.request

RPC = "https://rpc.plasma.to"
STATE = "data/whale-state.json"
SCAN = "https://plasmascan.to"
# minimum hourly balance change that counts as an alert, per category (XPL)
# Calibrated 2026-12-10 against 30 days of history (6h balance deltas, top 100 wallets):
# roughly 20-25 alerts per month in total. "trader" = unlabeled wallets that move almost
# daily (market makers / hot wallets), only very large moves count there.
# "infra" (WXPL contract, LayerZero bridge, Unit treasury) never alerts: wraps and bridging
# are not whale moves.
THRESHOLDS = {
    "plasma": float(os.environ.get("WHALE_T_PLASMA", 10e6)),
    "insider": float(os.environ.get("WHALE_T_INSIDER", 5e6)),
    "whale": float(os.environ.get("WHALE_T_WHALE", 10e6)),
    "trader": float(os.environ.get("WHALE_T_TRADER", 50e6)),
    "exchange": float(os.environ.get("WHALE_T_EXCHANGE", 25e6)),   # net per exchange
}
MAX_POSTS = 3
FOOTER = "Moved ≠ sold · Data, not advice · on-chain via rpc.plasma.to, labels plasmascan.to"
UA = {"User-Agent": "plasma-community-xpl-data"}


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


def balances(addrs, block):
    out = []
    for i in range(0, len(addrs), 25):
        chunk = addrs[i:i + 25]
        r = post([{"jsonrpc": "2.0", "id": j, "method": "eth_getBalance", "params": [a, hex(block)]}
                  for j, a in enumerate(chunk)])
        out += [int(x, 16) / 1e18 for x in r]
    return out


def bal(addr, block):
    return int(post({"jsonrpc": "2.0", "id": 1, "method": "eth_getBalance", "params": [addr, hex(block)]}), 16) / 1e18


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
                        found.append({"hash": tx["hash"], "from": tx["from"], "to": tx.get("to"), "v": v,
                                      "block": int(blk["number"], 16)})
            continue
        m = (a + b) // 2
        vm = bal(addr, m)
        calls += 1
        if abs(vm - va) >= min_value * 0.5:
            stack.append((a, m, va, vm))
        if abs(vb - vm) >= min_value * 0.5:
            stack.append((m, b, vm, vb))
    return found


def who(info, addr, block=None):
    w = info.get(addr)
    if not w:
        return "new wallet" if block and is_fresh(addr, block) else "wallet"
    if w["label"]:
        return w["label"]
    return "active top-100 wallet" if w["category"] == "trader" else "top-100 wallet"


def exchange_name(label):
    return (label or "Exchange").split(":")[0].split(" ")[0]


def xpl_price():
    """USD price of XPL (CoinGecko, fallback DefiLlama). None if both fail."""
    for url, pick in [("https://api.coingecko.com/api/v3/simple/price?ids=plasma&vs_currencies=usd",
                       lambda j: j["plasma"]["usd"]),
                      ("https://coins.llama.fi/prices/current/coingecko:plasma",
                       lambda j: j["coins"]["coingecko:plasma"]["price"])]:
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as r:
                return float(pick(json.loads(r.read())))
        except Exception:
            continue
    return None


def usd(x, price):
    if not price:
        return ""
    v = x * price
    if v >= 1e6:
        return f" (≈ ${v / 1e6:,.1f}M)"
    return f" (≈ ${v / 1e3:,.0f}k)"


def is_fresh(addr, block):
    """True if addr had no XPL and no sent transactions before this block (brand-new wallet)."""
    try:
        r = post([{"jsonrpc": "2.0", "id": 0, "method": "eth_getBalance", "params": [addr, hex(block - 1)]},
                  {"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionCount", "params": [addr, hex(block - 1)]}])
        return int(r[0], 16) == 0 and int(r[1], 16) == 0
    except Exception:
        return False


def m(x):
    return f"{x / 1e6:,.1f}M"


def webhook(payload):
    hook = os.environ.get("WHALE_WEBHOOK", "").strip()
    payload.update({"username": "XPL Whale Alert", "allowed_mentions": {"parse": []}})
    if not hook:
        print("[no webhook]", json.dumps(payload, ensure_ascii=False))
        return
    req = urllib.request.Request(hook, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", **UA}, method="POST")
    urllib.request.urlopen(req, timeout=30).read()


INTRO = {
    "title": "🐋 How to read #whale-alerts",
    "color": 0x3B82F6,
    "description": (
        "Every hour a bot checks the native XPL balance of the **100 largest wallets** on Plasma "
        "(top holders on plasmascan.to) and posts when one of them moves a large amount.\n\n"
        "**When does an alert fire?** Thresholds were checked against 30 days of history, "
        "so expect roughly **4–6 alerts per week**:\n"
        "• Plasma wallets (treasury, team, investor, vault, cashback): **≥ 10M XPL**\n"
        "• Team / investor allocation wallets: **≥ 5M XPL**\n"
        "• Other large holders: **≥ 10M XPL**\n"
        "• Very active unlabeled wallets (likely market makers): **≥ 50M XPL**\n"
        "• Exchanges: net in- or outflow **≥ 25M XPL** per exchange. "
        "Moves between wallets of the same exchange cancel out.\n\n"
        "**Not counted:** wrapping into WXPL, the LayerZero bridge, the Unit treasury and the "
        "Plasma One staking lock (that one is in #xpl-data).\n\n"
        "**Keep in mind:** inflow to an exchange is not a sale, outflow is not a purchase. "
        "On unlock days (the 25th) Plasma wallets move by design. Labels come from plasmascan.to; "
        "an unlabeled wallet can belong to anyone.\n\n"
        "Too noisy for you? Right-click the channel → Mute."
    ),
    "footer": {"text": "Unofficial community bot · Data, not advice"},
}


def main():
    wl = list(csv.DictReader(open("scripts/watchlist.csv"), delimiter=";"))
    info = {w["address"].lower(): w for w in wl}
    addrs = [w["address"] for w in wl]
    head = int(post({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}), 16) - 5
    price = xpl_price()
    now = balances(addrs, head)
    try:
        state = json.load(open(STATE))
    except FileNotFoundError:
        state = {}
    prev_block = state.get("block")
    prev = state.get("balances", {})
    if not state.get("intro"):
        webhook({"embeds": [INTRO]})
    events = []
    hours = max(1, round((head - prev_block) / 0.988 / 3600)) if prev_block else 1
    span = "last hour" if hours <= 1 else f"last {hours} hours"
    if prev_block and head - prev_block < 6 * 3600 * 2:   # ignore if the last run is too old
        groups = {}
        for w, v in zip(wl, now):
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
    handled = set()
    posts = []
    now_bal = {w["address"].lower(): v for w, v in zip(wl, now)}
    for w, d in sorted(events, key=lambda e: -abs(e[1])):
        a = w["address"].lower()
        if a in handled:
            continue
        name = w["label"] or ("Active unlabeled wallet" if w["category"] == "trader" else "Unlabeled wallet")
        cat = w["category"]
        lines = []
        if cat == "exchange":
            # net flow across all known wallets of this exchange; internal shuffles cancel out
            lines.append(f"Net {'inflow to' if d > 0 else 'outflow from'} **{name}**: **{m(abs(d))} XPL**{usd(abs(d), price)} "
                         f"({span}, {w['wallets']} known wallet{'s' if w['wallets'] > 1 else ''})")
        else:
            txs = find_transfers(w["address"], prev_block, head, min(abs(d), THRESHOLDS[cat]) * 0.5)
            if txs:
                for tx in sorted(txs, key=lambda t: -t["v"])[:3]:
                    f, t = (tx["from"] or "").lower(), (tx["to"] or "").lower()
                    fl, tl = who(info, f, tx["block"]), who(info, t, tx["block"])
                    lines.append(f"**{m(tx['v'])} XPL**{usd(tx['v'], price)} · {fl} `{f[:6]}…{f[-4:]}` → {tl} `{t[:6]}…{t[-4:]}`"
                                 f" · [tx]({SCAN}/tx/{tx['hash']})")
                    handled |= {f, t}
                lines.append(f"{name} `{a[:6]}…{a[-4:]}` now holds **{m(now_bal[a])} XPL**")
            else:
                lines.append(f"Balance of **{name}** {'+' if d > 0 else '−'}{m(abs(d))} XPL{usd(abs(d), price)} in the {span} "
                             f"(via a contract, no direct transfer) · [{a[:6]}…{a[-4:]}]({SCAN}/address/{w['address']})")
        handled.add(a)
        posts.append({"title": "🐋 Large XPL move", "description": "\n".join(lines), "color": 0x3B82F6,
                      "footer": {"text": FOOTER}})
    for p in posts[:MAX_POSTS]:
        webhook({"embeds": [p]})
    if len(posts) > MAX_POSTS:
        webhook({"content": f"+{len(posts) - MAX_POSTS} more large moves since the last check, see plasmascan.to"})
    state = {"block": head, "balances": {w["address"].lower(): v for w, v in zip(wl, now)},
             "last_events": len(posts), "intro": True}
    os.makedirs("data", exist_ok=True)
    json.dump(state, open(STATE, "w"))
    print(f"whale: {len(events)} raw events, {len(posts)} posts")


if __name__ == "__main__":
    main()
