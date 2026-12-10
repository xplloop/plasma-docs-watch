# plasma-docs-watch

Automations for the unofficial **Plasma Community** Discord (not affiliated with Plasma). Runs on GitHub Actions, no server needed.

| Workflow | Schedule | What it does |
|---|---|---|
| `docs-watch.yml` | every 6 h | Checks docs.plasma.org (sitemap dates + full text), posts changes to #dev-updates |
| `xpl-data.yml` | hourly | Stats channels (price, XPL locked, next unlock), weekly lock report and unlock reminders in #xpl-data, whale alerts in #whale-alerts, watchdog DM to the server owner if something breaks |

Secrets (repository settings, never in code): `DISCORD_WEBHOOK_URL`, `DISCORD_BOT_TOKEN`, `XPL_DATA_WEBHOOK`, `WHALE_WEBHOOK`.

Public on purpose: scheduled workflows did not fire while the repo was private. The hourly state commits in `data/` keep the repo active, so GitHub does not pause the schedules.

Data, not advice. On-chain data via rpc.plasma.to, labels plasmascan.to, price CoinGecko.
