#!/usr/bin/env python3
"""Watchdog for the Plasma Community automations.

Runs at the end of every "XPL data" run. Sends Lukas (XPLephant) a Discord DM
only when something needs attention, at most once per problem per day:

- the X canary feed in #feed-check (@binance, posts several times a day, same Readybot
  X login as #plasma-x) has been silent for 24h -> X cookies of the throwaway account expired.
  (@Plasma itself often posts nothing for 5-8 days, so #plasma-x is not a usable signal.)
- a workflow keeps failing (3 runs in a row) or has not run for many hours
- GitHub skipped the hourly runs for a long time (gap noticed on the next run)
- team/investor wallets seem to split large moves into portions below the whale alert threshold
"""
import datetime as dt
import json
import os
import urllib.request

OWNER_ID = "1524676211903692851"          # XPLephant
CH_FEED_CHECK = "1580565270165201008"   # private, Readybot X canary
CANARY_HOURS = 24
REPO = os.environ.get("GITHUB_REPOSITORY", "xplloop/plasma-docs-watch")
STATE = "data/health-state.json"
UA = {"User-Agent": "plasma-community-xpl-data"}
WORKFLOWS = {  # file -> (label, max hours since last run)
    "xpl-data.yml": ("XPL-Daten / Wal-Alarm (stündlich)", 6),
    "docs-watch.yml": ("Docs- und Rechtsseiten-Wächter (alle 6 Std.)", 20),
}
REMIND_HOURS = 24
REMIND_OVERRIDE = {"split": 14 * 24}     # hours, for hints that are not outages
WHALE_STATE = "data/whale-state.json"
# Splitting check. Normal since the unlock in Sep 2026: each wallet passes on its monthly share once,
# 0.5-3M XPL, about 15M XPL in 30 days over all wallets (checked 2027-01-01).
SPLIT_MAX = 5e6                          # insider threshold in whale.py
SPLIT_WALLET = (3, 14, 5e6)              # one wallet: at least 3 small moves in 14 days, together 5M+
SPLIT_ALL = (30, 30e6)                   # all wallets: small moves of 30 days together 30M+


def http(url, data=None, headers=None, method=None):
    h = dict(UA)
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"null")


def discord(path, body=None, method="GET"):
    token = os.environ["DISCORD_BOT_TOKEN"].strip()
    data = json.dumps(body).encode() if body is not None else None
    return http(f"https://discord.com/api/v10{path}", data,
                {"Authorization": f"Bot {token}", "Content-Type": "application/json"}, method)


def github(path):
    token = os.environ.get("GH_TOKEN", "").strip()
    h = {"Accept": "application/vnd.github+json"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return http(f"https://api.github.com/repos/{REPO}{path}", headers=h)


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def split_hint(now, path=WHALE_STATE):
    """Text if team/investor wallets move unusually much in portions below the alert threshold, else ''."""
    log = [(ts(e["t"]), e["a"], e["v"]) for e in json.load(open(path)).get("insider_log", []) if e["v"] < SPLIT_MAX]
    labels = {}
    for line in open("scripts/watchlist.csv", encoding="utf-8").read().splitlines()[1:]:
        cells = line.split(";")
        labels[cells[0].lower()] = cells[1]
    count, days, total = SPLIT_WALLET
    found = []
    for a in sorted({a for _, a, _ in log}):
        v = [x for t, b, x in log if b == a and now - t <= dt.timedelta(days=days)]
        if len(v) >= count and sum(v) >= total:
            found.append(f"{labels.get(a, a)}: {len(v)} Bewegungen in {days} Tagen, zusammen {sum(v) / 1e6:.1f} Mio. XPL")
    days, total = SPLIT_ALL
    s = sum(x for t, _, x in log if now - t <= dt.timedelta(days=days))
    if s >= total:
        found.append(f"alle Team-/Investor-Wallets zusammen: {s / 1e6:.1f} Mio. XPL in kleinen Portionen in {days} Tagen "
                     "(üblich sind rund 15 Mio.)")
    if not found:
        return ""
    return ("Team-/Investor-Wallets bewegen auffällig viel XPL in Portionen unter der Alarmschwelle von 5 Mio.: "
            + "; ".join(found) + ". Sag Claude im Projekt PLASMA - XPL: „Wal-Schwelle prüfen“.")


def main():
    now = dt.datetime.now(dt.timezone.utc)
    try:
        state = json.load(open(STATE))
    except FileNotFoundError:
        state = {}
    problems = {}   # key -> text

    # 1. gap since our own last run (GitHub skipped scheduled runs)
    last = state.get("last_run")
    if last:
        gap = (now - ts(last)).total_seconds() / 3600
        if gap > 12:
            problems["gap"] = (f"GitHub hat die stündlichen Läufe **{gap:.0f} Stunden** lang nicht gestartet. "
                               "Jetzt läuft es wieder, verpasste Hinweise werden nachgeholt. Nichts zu tun.")
    # 2. this run's own steps
    fails = state.get("fails", 0)
    bad = [n for n in ("data", "whale") if os.environ.get(f"OUTCOME_{n.upper()}") == "failure"]
    fails = fails + 1 if bad else 0
    state["fails"] = fails
    if fails >= 3:
        problems["fails"] = (f"Die Schritte **{', '.join(bad)}** sind {fails}× hintereinander fehlgeschlagen. "
                             "Sag Claude im Projekt PLASMA - XPL: „Automationen prüfen“.")
    # 3. other workflows: last run age and repeated failures
    for wf, (label, max_h) in WORKFLOWS.items():
        try:
            runs = github(f"/actions/workflows/{wf}/runs?per_page=3&branch=main").get("workflow_runs", [])
        except Exception as e:
            print("github api:", e)
            continue
        if not runs:
            continue
        age = (now - ts(runs[0]["created_at"])).total_seconds() / 3600
        if wf != "xpl-data.yml" and age > max_h:
            problems[f"age-{wf}"] = (f"**{label}** ist seit {age:.0f} Std. nicht gelaufen. "
                                     "Sag Claude im Projekt PLASMA - XPL: „Automationen prüfen“.")
        done = [r for r in runs if r.get("status") == "completed"]
        if len(done) >= 3 and all(r.get("conclusion") == "failure" for r in done[:3]):
            problems[f"fail-{wf}"] = (f"**{label}** ist 3× hintereinander fehlgeschlagen. "
                                      "Sag Claude im Projekt PLASMA - XPL: „Automationen prüfen“.")
    # 4. Readybot X feed canary (same X login as #plasma-x)
    try:
        msgs = discord(f"/channels/{CH_FEED_CHECK}/messages?limit=1")
        last_seen = ts(msgs[0]["timestamp"]) if msgs else ts(state.setdefault("canary_since", now.isoformat()))
        silent = (now - last_seen).total_seconds() / 3600
        if silent > CANARY_HOURS:
            problems["x-feed"] = (f"Der X-Feed liefert seit {silent:.0f} Std. nichts mehr (Testfeed in #feed-check still). "
                                  "Wahrscheinlich ist der Wegwerf-X-Account bei Readybot abgemeldet "
                                  "(Cookies abgelaufen), dann fehlen auch neue @Plasma-Posts in #plasma-x. "
                                  "Sag Claude im Projekt PLASMA - XPL: „X-Feed erneuern“.")
    except Exception as e:
        print("x canary check:", e)

    # 5. large moves split into small portions?
    try:
        hint = split_hint(now)
        if hint:
            problems["split"] = hint
    except Exception as e:
        print("split check:", e)

    # send at most one DM per problem per REMIND_HOURS (or its REMIND_OVERRIDE)
    sent = state.setdefault("sent", {})
    due = [k for k in problems if not sent.get(k) or (now - ts(sent[k])).total_seconds() > REMIND_OVERRIDE.get(k, REMIND_HOURS) * 3600]
    if due:
        text = "⚠️ **Plasma Community – Automatik-Wächter**\n\n" + "\n\n".join(f"• {problems[k]}" for k in due)
        try:
            ch = discord("/users/@me/channels", {"recipient_id": OWNER_ID}, "POST")
            discord(f"/channels/{ch['id']}/messages", {"content": text[:1900]}, "POST")
            for k in due:
                sent[k] = now.isoformat()
            print("DM sent:", due)
        except Exception as e:
            print("DM failed:", e)
    for k in list(sent):
        if k not in problems and k not in REMIND_OVERRIDE:
            del sent[k]          # resolved -> alert again if it comes back
    state["last_run"] = now.isoformat()
    os.makedirs("data", exist_ok=True)
    json.dump(state, open(STATE, "w"), indent=1)
    print("health ok" if not problems else f"problems: {list(problems)}")


if __name__ == "__main__":
    main()
