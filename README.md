# plasma-docs-watch (private)

Checks docs.plasma.org every 6 hours (sitemap dates + full text). Changes are posted to #dev-updates in the Plasma Community Discord via the webhook stored as repository secret `DISCORD_WEBHOOK_URL`.

Private repo on purpose: GitHub only pauses scheduled workflows in *public* repos after 60 days without activity.
