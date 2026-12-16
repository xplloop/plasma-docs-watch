#!/usr/bin/env python3
"""XPL data for the Plasma Community Discord (unofficial).

Runs hourly (GitHub Actions). Does three things, each guarded so one
failing part never blocks the others:
  1. Renames the three stat channels (price, locked XPL, next unlock).
  2. Posts unlock reminders (3 days before, on the day) to #xpl-data.
  3. Posts the weekly lock report with chart on Mondays to #xpl-data.

Facts only. No forecasts. Sources: rpc.plasma.to, CoinGecko (fallback DefiLlama),
unlock schedule from docs.plasma.org tokenomics.
"""
import datetime as dt
import io
import json
import os
import sys
import time
import urllib.request

import feedlog

RPC = "https://rpc.plasma.to"
WXPL = "0x6100E367285b01F48D07953803A2d8dCA5D19873"
LOCK_VAULT = "0xe035A6A5ABa726bD162E273a22fF85AE5f6E04C3"      # "Plasma One: XPL Staking"
CASHBACK_DIST = "0x6322196fb6EE14852Ff4901b1885D5a9db7fa302"   # "Plasma One: Cashback Distributor"
USDT0 = "0xB8CE59FC3717ada4C02eaDF9682A9e934F625ebb"
# Safe that receives the USD membership fees (USDT0). Identified on-chain (same signers as the
# cashback funding Safe), not officially labeled. Plasma announced on 2026-12-10 that 100% of
# USD membership fees buy back XPL; outflows from this Safe = buyback has started.
FEE_SAFE = "0x31e94bea08f40ad610e9727361c2fd070b5d950b"
BUYBACK_ANNOUNCED = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)
OWNER_ID = "1524676211903692851"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

CH_PRICE = "1580540861903667383"
CH_LOCK = "1580540909626462259"
CH_UNLOCK = "1580540930371494030"

# Monthly unlock on the 25th, ~227.78M XPL (88.9M ecosystem, 69.4M team, 69.4M investors), until Sep 2028.
UNLOCK_AMOUNT = 227.78e6
UNLOCK_SPLIT = "88.9M ecosystem · 69.4M team · 69.4M investors"
UNLOCK_LAST = dt.date(2028, 9, 25)
MEASURE_START = dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)   # end of Aug 2026 (74.15M in our monthly data)

FOOTER = "Unlock ≠ sell · Lock ≠ buy · Data, not advice"
SOURCES = "on-chain via rpc.plasma.to · price CoinGecko · unlock schedule docs.plasma.org"
STATE = "data/xpl-state.json"
UA = {"User-Agent": "plasma-community-xpl-data"}
GREEN = 0x2BD4A4


# ---------- helpers ----------
def http(url, data=None, headers=None, method=None, timeout=30):
    h = dict(UA)
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        return r.status, body


def rpc(method, params, tries=4):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for i in range(tries):
        try:
            _, body = http(RPC, payload, {"Content-Type": "application/json"})
            j = json.loads(body)
            if "result" in j:
                return j["result"]
            err = j.get("error")
        except Exception as e:  # network hiccup
            err = str(e)
        time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"RPC {method} failed: {err}")


def latest_block():
    return int(rpc("eth_blockNumber", []), 16)


def block_ts(n):
    return int(rpc("eth_getBlockByNumber", [hex(n), False])["timestamp"], 16)


def block_at(ts, hi=None):
    """Last block with timestamp <= ts (binary search)."""
    hi = hi or latest_block()
    if block_ts(hi) <= ts:
        return hi
    lo = 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if block_ts(mid) <= ts:
            lo = mid
        else:
            hi = mid - 1
    return lo


def locked_at(block="latest"):
    data = "0x70a08231" + LOCK_VAULT[2:].lower().rjust(64, "0")
    tag = block if block == "latest" else hex(block)
    return int(rpc("eth_call", [{"to": WXPL, "data": data}, tag]), 16) / 1e18


def cashback_paid(from_block, to_block):
    """WXPL sent out by the cashback distributor in [from_block, to_block]."""
    topic_from = "0x" + CASHBACK_DIST[2:].lower().rjust(64, "0")
    total, n, s = 0.0, 0, from_block
    while s <= to_block:
        e = min(s + 9999, to_block)
        logs = rpc("eth_getLogs", [{"address": WXPL, "fromBlock": hex(s), "toBlock": hex(e),
                                    "topics": [TRANSFER, topic_from]}])
        total += sum(int(l["data"], 16) for l in logs) / 1e18
        n += len(logs)
        s = e + 1
    return total, n


def _topic(addr):
    return "0x" + addr[2:].lower().rjust(64, "0")


def usdt0_flow(from_block, to_block, to=None, frm=None):
    """USDT0 transferred to / from an address in [from_block, to_block]. Returns (usd, count)."""
    topics = [TRANSFER, _topic(frm) if frm else None, _topic(to) if to else None]
    total, n, s = 0.0, 0, from_block
    while s <= to_block:
        e = min(s + 9999, to_block)
        logs = rpc("eth_getLogs", [{"address": USDT0, "fromBlock": hex(s), "toBlock": hex(e), "topics": topics}])
        total += sum(int(l["data"], 16) for l in logs) / 1e6
        n += len(logs)
        s = e + 1
    return total, n


def usdt0_balance(addr):
    data = "0x70a08231" + addr[2:].lower().rjust(64, "0")
    return int(rpc("eth_call", [{"to": USDT0, "data": data}, "latest"]), 16) / 1e6


def usd(v):
    if v >= 1e6:
        return f"${v / 1e6:,.1f}M"
    if v >= 1e4:
        return f"${v / 1e3:,.0f}k"
    if v >= 1e3:
        return f"${v / 1e3:,.1f}k"
    return f"${v:,.0f}"


def price():
    try:
        _, b = http("https://api.coingecko.com/api/v3/simple/price?ids=plasma&vs_currencies=usd"
                    "&include_24hr_change=true&include_market_cap=true")
        j = json.loads(b)["plasma"]
        return j["usd"], j.get("usd_24h_change"), j.get("usd_market_cap")
    except Exception:
        _, b = http("https://coins.llama.fi/prices/current/coingecko:plasma")
        return json.loads(b)["coins"]["coingecko:plasma"]["price"], None, None


def unlock_dates(today):
    d = []
    y, m = today.year, today.month
    for _ in range(40):
        u = dt.date(y, m, 25)
        if u > UNLOCK_LAST:
            break
        d.append(u)
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return d


def next_unlock(today):
    for u in unlock_dates(today):
        if u >= today:
            return u
    return None


def prev_unlock(today):
    y, m = today.year, today.month
    u = dt.date(y, m, 25)
    if u > today:
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        u = dt.date(y, m, 25)
    return u


def m(x):
    return f"{x / 1e6:.1f}M"


def signed_m(x):
    return ("+" if x >= 0 else "−") + f"{abs(x) / 1e6:.1f}M"


def pct(x):
    return ("+" if x >= 0 else "−") + f"{abs(x):.1f}%"


def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(s):
    os.makedirs("data", exist_ok=True)
    with open(STATE, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)


def dm_owner(payload, files=None):
    """Send a message as DM to the server owner (preview of a post, nothing public)."""
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        print("[no bot token] preview:", json.dumps(payload, ensure_ascii=False)[:3000])
        return
    auth = {"Authorization": f"Bot {token}"}
    _, b = http("https://discord.com/api/v10/users/@me/channels", json.dumps({"recipient_id": OWNER_ID}).encode(),
                {**auth, "Content-Type": "application/json"}, "POST")
    url = f"https://discord.com/api/v10/channels/{json.loads(b)['id']}/messages"
    body, ctype = _multipart(payload, files)
    http(url, body, {**auth, "Content-Type": ctype}, "POST")


def webhook_post(payload, files=None):
    hook = os.environ.get("XPL_DATA_WEBHOOK", "").strip()
    payload["allowed_mentions"] = {"parse": []}
    payload.setdefault("username", "XPL Data")
    if not hook:
        print("[no webhook]", json.dumps(payload, ensure_ascii=False)[:3000])
        return
    body, ctype = _multipart(payload, files)
    http(hook, body, {"Content-Type": ctype}, "POST")
    for e in payload.get("embeds", []):
        if e.get("title"):
            feedlog.log("xpl-data", e["title"], e.get("description", "")
                        + ("\n\n" + e["footer"]["text"] if e.get("footer") else ""))


def _multipart(payload, files=None):
    if not files:
        return json.dumps(payload).encode(), "application/json"
    boundary = "----xpldata" + str(int(time.time()))
    parts = [f"--{boundary}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\n"
             f"Content-Type: application/json\r\n\r\n{json.dumps(payload)}\r\n".encode()]
    for i, (name, blob) in enumerate(files):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"files[{i}]\"; filename=\"{name}\"\r\n"
                     f"Content-Type: image/png\r\n\r\n".encode() + blob + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def rename(channel_id, name):
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        print(f"[no bot token] would rename {channel_id} -> {name}")
        return
    http(f"https://discord.com/api/v10/channels/{channel_id}", json.dumps({"name": name}).encode(),
         {"Authorization": f"Bot {token}", "Content-Type": "application/json"}, "PATCH")


def fmt_price(p):
    return f"${p:.4f}" if p < 0.1 else f"${p:.3f}"


INTRO = """**How to read this channel**

🔒 **Locked** = XPL sitting in Plasma One's lock contract. Premium and Platinum members lock XPL for 12 months to get their card perks. Locked XPL can't be sold until the lock ends.
💳 **Cashback** = XPL paid out to card users as rewards. It can be sold, so it adds to supply.
📅 **Unlock** = tokens from the vesting schedule that become transferable, on the 25th of every month until Sep 2028. Unlocked doesn't mean sold.

The three names at the very top of the server update on their own (price hourly, locks and countdown when they change).
Here you get: a weekly lock report every Monday, plus a heads-up 3 days before each unlock and on the day.

What this data can't tell you: whether unlocked or cashback XPL actually gets sold, OTC deals, or where the price goes.
Sources: on-chain via rpc.plasma.to (contract "Plasma One: XPL Staking" 0xe035…04C3), CoinGecko, docs.plasma.org. Unofficial, community-run."""


def job_intro(state, now):
    if state.get("posted", {}).get("intro"):
        return
    webhook_post({"embeds": [{"description": INTRO, "color": GREEN}]})
    state.setdefault("posted", {})["intro"] = now.isoformat()


# ---------- jobs ----------
def job_stats(state, now, lock_now, px):
    today = now.date()
    names = {}
    p, chg, _ = px
    if p:
        names[CH_PRICE] = f"💵 XPL {fmt_price(p)}" + (f" · 24h {chg:+.1f}%" if chg is not None else "")
    if lock_now:
        names[CH_LOCK] = f"🔒 Locked {m(lock_now)} XPL"
    nu = next_unlock(today)
    if nu:
        days = (nu - today).days
        when = "today" if days == 0 else ("tomorrow" if days == 1 else f"in {days}d")
        names[CH_UNLOCK] = f"📅 Unlock {when} · {UNLOCK_AMOUNT / 1e6:.0f}M"
    else:
        names[CH_UNLOCK] = "📅 Unlocks done (Sep 2028)"
    last = state.setdefault("names", {})
    for cid, name in names.items():
        if last.get(cid) != name:
            rename(cid, name)
            last[cid] = name
            print("renamed", cid, name)


def job_unlock_reminders(state, now, px):
    today = now.date()
    nu = next_unlock(today)
    if not nu or now.hour < 7:
        return
    days = (nu - today).days
    key = None
    # catch-up: if the run on the exact day was skipped by GitHub, post on the next run instead
    if 1 <= days <= 3:
        key, title = f"pre-{nu}", f"📅 Unlock in {days} day{'s' if days > 1 else ''} · {nu:%b %d}"
    elif days == 0:
        key, title = f"day-{nu}", f"📅 Unlock day · {nu:%b %d}"
    if not key or state.get("posted", {}).get(key):
        return
    p, _, mcap = px
    lines = [f"**~{UNLOCK_AMOUNT / 1e6:.0f}M XPL** scheduled", UNLOCK_SPLIT]
    if p and mcap:
        circ = mcap / p
        lines.append(f"= {UNLOCK_AMOUNT / circ * 100:.1f}% of circulating ({circ / 1e9:.2f}B)")
    left = len([u for u in unlock_dates(today) if u >= nu])
    lines.append(f"Monthly on the 25th · {left} left incl. this one (last: Sep 2028)")
    webhook_post({"embeds": [{"title": title, "description": "\n".join(lines), "color": GREEN,
                              "footer": {"text": f"{FOOTER} · {SOURCES}"}}]})
    state.setdefault("posted", {})[key] = now.isoformat()


def chart_png(series, unlocks):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    xs = [d for d, _ in series]
    ys = [v / 1e6 for _, v in series]
    fig, ax = plt.subplots(figsize=(8, 3.6), dpi=150)
    bg = "#1e1f22"
    fig.patch.set_facecolor(bg)
    ax.set_facecolor(bg)
    for u in unlocks:
        if xs[0] <= u <= xs[-1]:
            ax.axvline(u, color="#5c5f66", lw=0.8, ls=(0, (3, 3)), zorder=1)
    ax.plot(xs, ys, color="#2BD4A4", lw=2.4, zorder=3)
    ax.fill_between(xs, ys, min(ys) * 0.9, color="#2BD4A4", alpha=0.12, zorder=2)
    ax.scatter([xs[-1]], [ys[-1]], color="#2BD4A4", s=30, zorder=4)
    ax.annotate(f"{ys[-1]:.1f}M", (xs[-1], ys[-1]), xytext=(-8, 10), textcoords="offset points",
                ha="right", color="white", fontsize=11, fontweight="bold")
    ax.set_title("XPL locked in Plasma One (millions)", color="white", fontsize=12, loc="left", pad=10)
    ax.text(0.01, 0.93, "dashed lines = monthly unlock days", transform=ax.transAxes, ha="left", color="#9aa0a6", fontsize=8)
    ax.tick_params(colors="#b5bac1", labelsize=9)
    for s in ax.spines.values():
        s.set_visible(False)
    ax.grid(axis="y", color="#2b2d31", lw=0.8)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b"))
    ax.set_ylim(min(ys) * 0.9, max(ys) * 1.1)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=bg)
    plt.close(fig)
    return buf.getvalue()


def insider_block(now, in_usd):
    """Team & investor allocation wallets (from the whale tracker state)."""
    import csv
    st = json.load(open("data/whale-state.json"))
    flows, bals = st.get("flows") or {}, st.get("balances") or {}
    ins = [r["address"].lower() for r in csv.DictReader(open("scripts/watchlist.csv"), delimiter=";")
           if r["category"] == "insider"]
    if not flows or not ins:
        return []
    week_ago = (now - dt.timedelta(days=7)).isoformat()
    log = [e for e in st.get("insider_log", []) if e["t"] >= week_ago and e["a"] in ins]
    out_w = sum(e["v"] for e in log)
    to_ex = sum(e["v"] for e in log if e.get("dest") == "exchange")
    movers = len({e["a"] for e in log})
    recv = sum(flows.get(a, {}).get("in", 0) for a in ins)
    held = sum(bals.get(a, 0) for a in ins)
    lines = ["", f"🐳 **Team & investor wallets** ({len(ins)} in the top 100)"]
    if out_w > 0:
        lines.append(f"This week **{m(out_w)} XPL** moved out{in_usd(out_w)} from {movers} wallet{'s' if movers != 1 else ''}"
                     + (f" · {m(to_ex)} XPL of it traced to (likely) exchanges" if to_ex > 0 else ""))
    else:
        lines.append("This week no XPL moved out")
    if recv > 0:
        held_s = f"{held / 1e9:.2f}B" if held >= 1e9 else m(held)
        lines.append(f"Still held: {held_s} XPL ≈ {held / recv * 100:.0f}% of what they received since Sep")
    return lines


def job_weekly(state, now, lock_now, px, force=False, preview=False):
    week = now.strftime("%G-W%V")
    force = force or preview
    # due from Monday 07 UTC; catches up later in the week if GitHub skipped the Monday runs
    if not force and ((now.weekday() == 0 and now.hour < 7) or now.weekday() > 2
                      or state.get("posted", {}).get(f"weekly-{week}")):
        return
    head = latest_block()
    ts_now = block_ts(head)

    def at(days):
        return block_at(ts_now - days * 86400, head)

    b7, b14, b28 = at(7), at(14), at(28)
    lock7, lock28 = locked_at(b7), locked_at(b28)
    cb_week, n_week = cashback_paid(b7 + 1, head)
    cb_prev, _ = cashback_paid(b14 + 1, b7)
    cb_4w = cb_week + cb_prev + cashback_paid(b28 + 1, b14)[0]
    new_4w = lock_now - lock28

    today = now.date()
    pu, nu = prev_unlock(today), next_unlock(today)
    pu_block = block_at(int(dt.datetime(pu.year, pu.month, pu.day, tzinfo=dt.timezone.utc).timestamp()), head)
    since_unlock = lock_now - locked_at(pu_block)

    p, _, mcap = px
    circ = (mcap / p) if (p and mcap) else None

    def in_usd(x):
        return f" (≈ {usd(x * p)})" if p else ""

    lines = [
        "🔒 **Locked in Plasma One**",
        f"**{m(lock_now)} XPL**{in_usd(lock_now)}" + (f" · {lock_now / circ * 100:.1f}% of circulating" if circ else ""),
        f"{signed_m(lock_now - lock7)} XPL vs last week · {signed_m(lock_now - lock28)} XPL vs 4 weeks ago",
        "",
        "💳 **Cashback paid out**",
        f"This week **{m(cb_week)} XPL**{in_usd(cb_week)} · last week {m(cb_prev)} XPL",
        f"Last 4 weeks: {m(cb_4w)} XPL paid out · {m(new_4w)} XPL newly locked",
    ]
    # membership fees (USD, paid in USDT0) and buyback status
    try:
        fee_week, fee_n = usdt0_flow(b7 + 1, head, to=FEE_SAFE)
        fee_4w = fee_week + usdt0_flow(b28 + 1, b7, to=FEE_SAFE)[0]
        pot = usdt0_balance(FEE_SAFE)
        bb = state.setdefault("buyback", {})
        if "block" not in bb:
            bb["block"], bb["out"] = block_at(int(BUYBACK_ANNOUNCED.timestamp()), head), 0.0
        out, _ = usdt0_flow(bb["block"] + 1, head, frm=FEE_SAFE)
        if not preview:
            bb["block"], bb["out"] = head, bb["out"] + out
        spent = bb["out"] + (out if preview else 0)
        lines += ["",
                  "💵 **Membership fees** (USD, announced to buy back XPL)",
                  f"This week **{usd(fee_week)}** ({fee_n} payment{'s' if fee_n != 1 else ''}) · last 4 weeks {usd(fee_4w)}",
                  f"Buyback pot: **{usd(pot)}**" + (f" (≈ {m(pot / p)} XPL at today's price)" if p else ""),
                  ("Buyback status: not started yet (no outflows from the fee wallet)" if spent < 1 else
                   f"Buyback status: started · {usd(spent)} left the fee wallet since Dec 10")]
    except Exception as e:
        print("membership fees failed:", e)
    try:
        lines += insider_block(now, in_usd)
    except Exception as e:
        print("insider block failed:", e)
    if nu:
        share = since_unlock / UNLOCK_AMOUNT * 100
        lines += ["", f"🔓 **Next unlock {nu:%b %d}**",
                  f"~{UNLOCK_AMOUNT / 1e6:.0f}M XPL{in_usd(UNLOCK_AMOUNT)} · new locks since {pu:%b %d}: "
                  f"{signed_m(since_unlock)} XPL = {share:.1f}% of one unlock"]
    # chart: weekly points for 26 weeks
    series = []
    for w in range(26, -1, -1):
        b = head if w == 0 else at(w * 7)
        series.append((dt.datetime.fromtimestamp(ts_now - w * 7 * 86400, dt.timezone.utc), locked_at(b)))
    png = None
    try:
        unl = [dt.datetime(u.year, u.month, u.day, tzinfo=dt.timezone.utc)
               for u in unlock_dates(dt.date(2026, 1, 1)) if u <= today]
        png = chart_png(series, unl)
    except Exception as e:
        print("chart failed:", e)
    def d(x):
        return f"{x:%b} {x.day}"
    w_start, m_start = now - dt.timedelta(days=7), now - dt.timedelta(days=28)
    period = (f"*Covers {d(w_start)} – {d(now)}, {now.year} (last 7 days, as of {now:%H:%M} UTC) · "
              f"4-week figures: {d(m_start)} – {d(now)}*")
    lines = [period, ""] + lines
    embed = {"title": f"📊 Plasma One weekly · {d(w_start)} – {d(now)}", "description": "\n".join(lines), "color": GREEN,
             "footer": {"text": f"{FOOTER} · {SOURCES} · fee wallet identified on-chain, not officially confirmed"}}
    if png:
        embed["image"] = {"url": "attachment://locks.png"}
    files = [("locks.png", png)] if png else None
    if preview:
        dm_owner({"content": "Preview of the new weekly report (not posted publicly):", "embeds": [embed]}, files)
        print("weekly preview sent as DM")
        return
    webhook_post({"embeds": [embed]}, files)
    state.setdefault("posted", {})[f"weekly-{week}"] = now.isoformat()
    print(f"weekly posted ({n_week} cashback payouts this week)")


def main():
    now = dt.datetime.now(dt.timezone.utc)
    state = load_state()
    errors = []
    try:
        px = price()
    except Exception as e:
        px = (None, None, None)
        errors.append(f"price: {e}")
    try:
        lock_now = locked_at()
    except Exception as e:
        lock_now = None
        errors.append(f"lock: {e}")

    for name, fn in [("intro", lambda: job_intro(state, now)),
                     ("stats", lambda: job_stats(state, now, lock_now, px)),
                     ("unlock", lambda: job_unlock_reminders(state, now, px)),
                     ("weekly", lambda: lock_now and job_weekly(state, now, lock_now, px,
                                                                force=os.environ.get("FORCE_WEEKLY") == "1",
                                                                preview=os.environ.get("FORCE_WEEKLY") == "preview"))]:
        try:
            fn()
        except Exception as e:
            errors.append(f"{name}: {e}")
    save_state(state)
    if errors:
        print("ERRORS:\n" + "\n".join(errors), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
