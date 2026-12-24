# Card desk

Research-only trading card monitor behind the dashboard's Cards tab.

| File | Purpose |
|---|---|
| `watchlist.json` | Targets and requirements. Edit to add, remove, pause or re-prioritise. |
| `config.json` | Cost and valuation assumptions (GST, FX cost, premiums, resale fees, thresholds). |
| `profiles.json` | Exact cards with verified completed sales. Listings are only priced against these. |
| `manual_listings.json` | Listings confirmed by hand on marketplaces with no API (Fanatics Collect). |
| `db.json` | Persistent record: listings seen, price history, ended auctions, past recommendations. |
| `agent.py` | Daily scan. Writes `../cards.json`, which the Cards tab reads. |
| `ANALYST.md` | How to source comps and write profiles. |

Setup: create an eBay developer application (production keyset) and add
`EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET` as repository secrets. Optional:
`TELEGRAM_TOKEN` and `TELEGRAM_CHAT_ID` for alerts. The scan runs daily at
06:17 Singapore time and on demand from the Actions tab.

The desk never buys, bids, makes offers or contacts sellers.
