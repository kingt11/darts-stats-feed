# darts-stats-feed

Per-match stats for the PDC World Darts Championship 2026/27, refreshed twice nightly (7:30 PM and 10:00 PM ET) from the Sportradar Darts v2 API.

- `stats.json`: every completed match with sets score, three-dart averages, 180s, 140+, 100+, highest checkout and checkout %, plus a `leaders` block with tournament nuggets.
- `collector/`: the script that builds it. The API key lives outside this repo.

Values missing from the feed are `null`, never estimated.
