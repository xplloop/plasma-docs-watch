#!/usr/bin/env python3
"""Calibrate the whale alert on history.

For every wallet in scripts/watchlist.csv (top 100 XPL holders, labeled),
reads the native XPL balance once per hour for the last DAYS days
(archive eth_getBalance) and counts how often a wallet's balance moved by at
least X XPL within one hour. Output: data/whale-calibration.json + summary.
"""
import csv
import json
import os
import time
import urllib.request
import concurrent.futures as cf

RPC = "https://rpc.plasma.to"
DAYS = int(os.environ.get("DAYS", "30"))
THRESH = [1e6, 2.5e6, 5e6, 10e6, 25e6, 50e6, 100e6]


def post(body, tries=8):
    data = json.dumps(body).encode()
    for k in range(tries):
        try:
            req = urllib.request.Request(RPC, data=data, headers={"Content-Type": "application/json",
                                                                  "User-Agent": "plasma-community-xpl-data"})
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
    return None


def main():
    wl = list(csv.DictReader(open("scripts/watchlist.csv"), delimiter=";"))
    head = int(post({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}), 16)
    ts_head = int(post({"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber", "params": [hex(head), False]})["timestamp"], 16)
    back = head - DAYS * 86400
    ts_back = int(post({"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber", "params": [hex(back), False]})["timestamp"], 16)
    rate = (head - back) / (ts_head - ts_back)  # blocks per second
    hours = DAYS * 24
    blocks = [int(head - h * 3600 * rate) for h in range(hours, -1, -1)]

    def balances(addr):
        out = []
        for i in range(0, len(blocks), 25):
            chunk = blocks[i:i + 25]
            r = post([{"jsonrpc": "2.0", "id": j, "method": "eth_getBalance", "params": [addr, hex(b)]}
                      for j, b in enumerate(chunk)])
            if r is None:
                out += [None] * len(chunk)
            else:
                out += [int(x, 16) / 1e18 for x in r]
        return out

    t0 = time.time()
    series = {}
    with cf.ThreadPoolExecutor(4) as ex:
        for w, bal in zip(wl, ex.map(lambda w: balances(w["address"]), wl)):
            series[w["address"]] = bal
    events = []
    for w in wl:
        bal = series[w["address"]]
        for i in range(1, len(bal)):
            if bal[i] is None or bal[i - 1] is None:
                continue
            d = bal[i] - bal[i - 1]
            if abs(d) >= THRESH[0]:
                events.append({"addr": w["address"], "label": w["label"] or "unlabeled", "cat": w["category"],
                               "delta": round(d), "hours_ago": hours - i, "block": blocks[i]})
    cats = sorted(set(w["category"] for w in wl))
    table = {}
    for t in THRESH:
        row = {c: sum(1 for e in events if e["cat"] == c and abs(e["delta"]) >= t) for c in cats}
        row["all_except_infra_exchange"] = sum(1 for e in events if e["cat"] not in ("infra", "exchange") and abs(e["delta"]) >= t)
        table[f"{int(t):,}"] = row
    res = {"days": DAYS, "wallets": len(wl), "runtime_min": round((time.time() - t0) / 60, 1),
           "events_per_threshold": table,
           "top_events": sorted(events, key=lambda e: -abs(e["delta"]))[:120]}
    os.makedirs("data", exist_ok=True)
    json.dump(res, open("data/whale-calibration.json", "w"), indent=1)
    lines = [f"## Whale calibration · {DAYS} days · {len(wl)} wallets · hourly balance changes",
             "", "| ≥ XPL in 1h | " + " | ".join(cats) + " | without infra+exchange |",
             "|---" * (len(cats) + 2) + "|"]
    for k, row in table.items():
        lines.append(f"| {k} | " + " | ".join(str(row[c]) for c in cats) + f" | {row['all_except_infra_exchange']} |")
    lines += ["", "Top 40:", ""]
    for e in res["top_events"][:40]:
        lines.append(f"- {e['delta']:+,} {e['label']} ({e['cat']}) {e['addr']} · {e['hours_ago']}h ago · block {e['block']}")
    text = "\n".join(lines)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        open(os.environ["GITHUB_STEP_SUMMARY"], "a").write(text + "\n")


if __name__ == "__main__":
    main()
