#!/usr/bin/env python3
"""One-off analysis: how big are XPL transfers really? (for choosing a whale threshold)

Scans native XPL transfers (tx.value) block by block, newest first, plus WXPL
Transfer logs, for DAYS days or until TIME_BUDGET_MIN is used up.
Writes data/whale-analysis.json and a summary to $GITHUB_STEP_SUMMARY.
"""
import concurrent.futures as cf
import json
import os
import time
import urllib.request

RPC = "https://rpc.plasma.to"
WXPL = "0x6100e367285b01f48d07953803a2d8dca5d19873"
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
DAYS = float(os.environ.get("DAYS", "14"))
BUDGET = float(os.environ.get("TIME_BUDGET_MIN", "200")) * 60
MIN_KEEP = 100_000  # keep transfers >= 100k XPL
BATCH = 25
THREADS = int(os.environ.get("THREADS", "4"))
THRESHOLDS = [100e3, 250e3, 500e3, 1e6, 2.5e6, 5e6, 10e6, 25e6, 50e6, 100e6]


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
                    return sorted(j, key=lambda x: x["id"])
            elif "result" in j:
                return j["result"]
        except Exception:
            pass
        time.sleep(min(1.0 * (k + 1), 6))
    return None


def scan_range(start, end):
    """Blocks start..end-1 -> list of transfers, (first_ts, last_ts), failed?"""
    batch = [{"jsonrpc": "2.0", "id": i, "method": "eth_getBlockByNumber", "params": [hex(n), True]}
             for i, n in enumerate(range(start, end))]
    r = post(batch)
    if r is None:
        return None
    out, tss = [], []
    for b in r:
        blk = b["result"]
        ts = int(blk["timestamp"], 16)
        tss.append(ts)
        for tx in blk["transactions"]:
            v = int(tx["value"], 16) / 1e18
            if v >= MIN_KEEP:
                out.append({"v": round(v), "from": tx["from"], "to": tx.get("to"), "hash": tx["hash"],
                            "block": int(blk["number"], 16), "ts": ts, "kind": "native"})
    return out, (min(tss), max(tss))


def main():
    t0 = time.time()
    head = int(post({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}), 16)
    target_blocks = int(DAYS * 86400 * 1.05)  # ~1 block/s, a bit extra
    transfers, failed, scanned = [], 0, 0
    oldest_ts, newest_ts = None, None
    ranges = [(max(head - i - BATCH, head - target_blocks), head - i) for i in range(0, target_blocks, BATCH)]
    with cf.ThreadPoolExecutor(THREADS) as ex:
        it = iter(ranges)
        pending = {}
        for _ in range(THREADS * 2):
            rg = next(it, None)
            if rg:
                pending[ex.submit(scan_range, *rg)] = rg
        while pending:
            done, _ = cf.wait(pending, return_when=cf.FIRST_COMPLETED)
            for f in done:
                rg = pending.pop(f)
                res = f.result()
                if res is None:
                    failed += rg[1] - rg[0]
                else:
                    tr, (a, b) = res
                    transfers += tr
                    scanned += rg[1] - rg[0]
                    oldest_ts = a if oldest_ts is None else min(oldest_ts, a)
                    newest_ts = b if newest_ts is None else max(newest_ts, b)
                if time.time() - t0 < BUDGET:
                    nxt = next(it, None)
                    if nxt:
                        pending[ex.submit(scan_range, *nxt)] = nxt
    # WXPL transfer logs over the same span
    low = head - target_blocks
    s = low
    while s <= head and time.time() - t0 < BUDGET + 600:
        e = min(s + 9999, head)
        logs = post({"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs",
                     "params": [{"address": WXPL, "fromBlock": hex(s), "toBlock": hex(e), "topics": [TRANSFER]}]})
        for l in logs or []:
            v = int(l["data"], 16) / 1e18
            if v >= MIN_KEEP:
                transfers.append({"v": round(v), "from": "0x" + l["topics"][1][-40:], "to": "0x" + l["topics"][2][-40:],
                                  "hash": l["transactionHash"], "block": int(l["blockNumber"], 16), "ts": None,
                                  "kind": "wxpl"})
        s = e + 1
    days_cov = (newest_ts - oldest_ts) / 86400 if oldest_ts else 0
    counts = {}
    for kind in ("native", "wxpl"):
        counts[kind] = {f"{int(t):,}": sum(1 for x in transfers if x["kind"] == kind and x["v"] >= t) for t in THRESHOLDS}
    # biggest counterparties
    agg = {}
    for x in transfers:
        if x["v"] < 1e6:
            continue
        for side in ("from", "to"):
            a = (x[side] or "").lower()
            agg.setdefault(a, [0, 0])
            agg[a][0] += 1
            agg[a][1] += x["v"]
    top_addr = sorted(agg.items(), key=lambda kv: -kv[1][1])[:40]
    result = {"head": head, "scanned_blocks": scanned, "failed_blocks": failed, "days_covered": round(days_cov, 2),
              "runtime_min": round((time.time() - t0) / 60, 1), "counts_ge": counts,
              "top_transfers": sorted(transfers, key=lambda x: -x["v"])[:150],
              "top_addresses_ge_1M": [{"addr": a, "n": n, "sum": round(v)} for a, (n, v) in top_addr]}
    os.makedirs("data", exist_ok=True)
    with open("data/whale-analysis.json", "w") as f:
        json.dump(result, f, indent=1)
    lines = [f"## Whale analysis", f"Days covered: {result['days_covered']} · blocks {scanned:,} (failed {failed:,}) · "
             f"{result['runtime_min']} min", "", "| ≥ XPL | native transfers | WXPL transfers |", "|---|---|---|"]
    for t in THRESHOLDS:
        k = f"{int(t):,}"
        lines.append(f"| {k} | {counts['native'][k]} | {counts['wxpl'][k]} |")
    lines += ["", "Top 25:", ""]
    for x in result["top_transfers"][:25]:
        lines.append(f"- {x['v']:,} {x['kind']} {x['from']} → {x['to']} {x['hash']}")
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    text = "\n".join(lines)
    print(text)
    if summ:
        with open(summ, "a") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
