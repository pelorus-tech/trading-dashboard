# Card desk — analyst pass

The daily scan (`agent.py`) finds and tracks listings on its own. It cannot source
completed-sale prices: no free, authorised API provides them. This pass supplies
them. It is done by a person or by Claude with a browser, and it only ever edits
`profiles.json` and `manual_listings.json`.

The desk is research only. Never buy, bid, make an offer or contact a seller.
Never work around a marketplace's sign-in, anti-bot or access controls.

## 1. Pick what to price

Open the Cards tab and take the "Needs comps" queue from the top. For each card
worth pricing, identify it exactly before looking for sales:

- manufacturer, year, product set, card number, parallel, serial numbering
- rookie status (for Ronaldo and Beckham: a genuine rookie-year issue, not a seller's "RC")
- grading company and grade, or raw
- on-card or sticker autograph, and the manufacturer's autograph certification
- memorabilia provenance: game-used or player-worn
- redemption or physically available

## 2. Find completed sales

Three to five sales of the same card in the same grade within 90 days; extend to
180 days only if needed. Sources, where accessible: eBay sold listings, 130point,
Card Ladder, SportsCardsPro, PSA Auction Prices Realized, Goldin, Fanatics Collect
sold items, HobbyCardIndex.

A comp is a completed sale with a date, a price and a direct URL. These are not
comps: asking prices, estimated values, "best offer accepted" with the price
hidden, and anything without a link.

If the card is too rare for exact comps, use carefully chosen proxies (same card
in an adjacent grade or parallel) and set `"proxy": true`. Proxy-valued cards are
capped at Good Buy and marked low confidence.

## 3. Write the profile

```json
{
  "id": "short-unique-id",
  "target": "watchlist id, e.g. hamilton",
  "label": "exact card name and grade",
  "grade": "PSA 10 | BGS 9.5 | RAW | ANY",
  "must_include": ["words every matching title contains"],
  "must_exclude": ["words that mean a different parallel or card"],
  "proxy": false,
  "comps": [
    { "date": "YYYY-MM-DD", "price": 0, "currency": "USD", "source": "site name", "url": "https://..." }
  ],
  "appreciation": {
    "level": "low | medium | high",
    "basis": "evidence | speculative",
    "catalysts": ["specific, dated or checkable reasons"]
  },
  "thesis": "one or two sentences shown as the investment rationale",
  "risks": ["card-specific risks"],
  "user_target_price_usd": null
}
```

Keep `must_include` and `must_exclude` tight. A profile that matches the wrong
parallel produces a wrong valuation. Mark appreciation as "evidence" only when it
rests on scarcity, population, demand or results that can be checked; hype is
"speculative", and speculative cards are never classed Fair Buy.

## 4. Marketplaces with no API

For Fanatics Collect, add listings you have opened and confirmed live to
`manual_listings.json` with `verified_at` set to the time you checked. They expire
after 24 hours.

## 5. Before finishing

Re-open every comp link you added. Commit. The next scan prices, classifies and
re-verifies listings against these profiles.
