"""Plain-text log of everything the bots post to Discord (unofficial Plasma Community Discord).

One markdown file per source under data/log/, newest entry at the bottom. The workflows commit it
with the rest of data/. Meant to be read by people and by research tools, e.g.
https://raw.githubusercontent.com/xplloop/plasma-docs-watch/main/data/log/docs.md
"""
import datetime as dt
import os

HEAD = {
    "docs": "# Log: changes to docs.plasma.org\n\nSource: automatic comparison of the public docs text "
            "(llms-full.txt), every 6 hours. Diffs are facts. Sections marked \"AI assessment\" are written "
            "by a language model from the diff only; they are NOT statements by Plasma and can be wrong.\n",
    "legal": "# Log: changes to the legal pages on www.plasma.org\n\nSource: automatic comparison of the visible "
             "text of the public legal pages (overview, fees, availability, membership terms, card agreements), "
             "every 6 hours, since 2026-12-28. The date is the time the change was noticed, not when Plasma "
             "made it. Diffs are facts. Sections marked \"AI assessment\" are written by a language model from "
             "the diff only; they are NOT statements by Plasma and can be wrong.\n",
    "whale": "# Log: whale alerts (large XPL moves)\n\nSource: on-chain balances via rpc.plasma.to, hourly; "
             "wallet labels from plasmascan.to and own heuristics. \"Likely\" labels are heuristics, not "
             "confirmed. Moved does not mean sold.\n",
    "xpl-data": "# Log: weekly reports and unlock reminders\n\nSource: on-chain data via rpc.plasma.to, price "
                "from CoinGecko. The membership-fee wallet was identified on-chain, not officially confirmed.\n",
}


def log(source: str, title: str, body: str, when: dt.datetime = None) -> None:
    try:
        os.makedirs("data/log", exist_ok=True)
        path = f"data/log/{source}.md"
        new = not os.path.exists(path)
        when = when or dt.datetime.now(dt.timezone.utc)
        with open(path, "a", encoding="utf-8") as f:
            if new:
                f.write(HEAD.get(source, f"# Log: {source}\n") + "\n")
            f.write(f"## {when:%Y-%m-%d %H:%M} UTC · {' '.join(title.split())}\n\n{body.strip()}\n\n")
    except Exception as e:                      # the log must never break a post
        print("feedlog failed:", e)
