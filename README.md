# plasma-docs-watch

Automations for the unofficial **Plasma Community** Discord (not affiliated with Plasma). Runs on GitHub Actions, no server needed.

| Workflow | Schedule | What it does |
|---|---|---|
| `docs-watch.yml` | every 6 h | Checks docs.plasma.org (sitemap dates + full text, `scripts/check.py`) and the legal pages on www.plasma.org (`scripts/legal.py`), posts changes to #dev-updates |
| `xpl-data.yml` | hourly | Stats channels (price, XPL locked, next unlock), weekly report and unlock reminders in #xpl-data, whale alerts in #whale-alerts, watchdog DM to the server owner if something breaks or if team/investor wallets seem to split large moves into portions below the alert threshold |
| `whale-replay.yml` | manual | Prints whale alerts for given transactions, posts nothing |
| `whale-analysis.yml`, `whale-calibrate.yml` | manual | One-off analyses used to set the whale alert thresholds |

## Logs

Everything the scripts post is also written as plain text, newest entry at the bottom, times in UTC:

| File | Content |
|---|---|
| `data/log/docs.md` | Changes to docs.plasma.org with old and new wording |
| `data/log/legal.md` | Changes to the legal pages with old and new wording (created with the first change) |
| `data/log/whale.md` | Whale alerts including later updates |
| `data/log/xpl-data.md` | Weekly reports and unlock reminders |

Diffs and on-chain numbers are facts. "AI assessment" sections are written by a language model from the diff only: not a statement by Plasma, may be wrong. "Likely" wallet labels are heuristics. Moved does not mean sold.

## Legal pages

Watched: the overview `/legal` and every document linked there (21 on 2027-01-01). Documents that Plasma adds to the overview are picked up automatically, their first wording is saved without a post. A document that disappears from the overview stays watched as long as its page exists.

- Only the visible text is compared, not the HTML. Table rows are read with their column names, check mark icons as "Available" / "Not available".
- `/legal`: new, removed, renamed and moved entries are reported one by one. The legal notes in the page footer are included.
- `/cookie-list`: the table itself is loaded by a script and cannot be read, only the text around it is compared.
- "Last verified <date>" is ignored, it is only the time of the request.
- A change must look the same in a second request 20 seconds later. A page that cannot be read keeps its old state. A 404 or a redirect is reported once.
- Saved wording: `data/legal/*.txt`, the history is in the git log.

## Tests (Actions → Run workflow)

- `docs-watch.yml` with `legal_selftest`: reads the live legal pages, invents changes, prints the result. Nothing is posted or saved.
- `docs-watch.yml` with `replay_sha`: compares the docs with an older commit and prints the result; with `replay_post` it is also posted. Nothing is saved.
- `xpl-data.yml` with `force_weekly` = `preview`: sends the weekly report only as a DM to the owner. The other steps run as usual.

## Settings

Secrets (repository settings, never in code): `DISCORD_WEBHOOK_URL`, `DISCORD_BOT_TOKEN`, `XPL_DATA_WEBHOOK`, `WHALE_WEBHOOK`, `LLM_API_KEY` (optional, for the AI assessment).
Variables (optional): `LLM_PROVIDER` (`gemini` or `groq`), `DIFF_STYLE` (`ansi` = red/green, default; `md` = crossed out/bold). The logs always use crossed out/bold.

Public on purpose: scheduled workflows did not fire while the repo was private. The hourly state commits in `data/` keep the repo active, so GitHub does not pause the schedules.

Data, not advice. On-chain data via rpc.plasma.to, labels plasmascan.to, price CoinGecko.
