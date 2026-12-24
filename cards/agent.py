#!/usr/bin/env python3
"""
Card desk — research-only trading card monitor.

What it does, once a day:
  1. Searches eBay (official Browse API) for every enabled watchlist target.
  2. Keeps a persistent record of listings seen, price changes and ended auctions.
  3. Prices a listing ONLY when it matches a valuation profile in profiles.json
     that carries verified completed sales (date + price + URL).
  4. Classifies priced listings (Strong Buy / Good Buy / Fair Buy / Auction Watch),
     re-checks each one against the live listing, and writes ../cards.json.

What it never does: buy, bid, make offers, contact sellers, scrape around access
controls, or invent sales data. No profile with real comps -> no recommendation.

Standard library only. Needs EBAY_CLIENT_ID and EBAY_CLIENT_SECRET in the environment.
"""
import base64
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPORT = ROOT.parent / "cards.json"

CLASS_LABELS = {
    "A": "Strong Buy — Undervalued",
    "B": "Good Buy — Below Market",
    "C": "Fair Buy — Appreciation Potential",
    "D": "Auction Watch",
}

# ── small helpers ────────────────────────────────────────────────────────────

def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        try:
            return datetime.strptime(str(s)[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return None


def load(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default if default is not None else {}


def save(path, obj, compact=False):
    with open(path, "w", encoding="utf-8") as f:
        if compact:
            json.dump(obj, f, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        else:
            json.dump(obj, f, indent=1, ensure_ascii=False, allow_nan=False)
        f.write("\n")


def r2(x):
    return None if x is None else round(float(x), 2)


def http_json(url, method="GET", headers=None, data=None, timeout=25, retries=2):
    """Returns (status, json). status 0 = network failure."""
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, json.loads(r.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            return e.code, {"error": body}
        except Exception as e:  # network, timeout, bad JSON
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            return 0, {"error": type(e).__name__}
    return 0, {"error": "unreachable"}


def fetch_fx():
    """USD-based rates from a keyless public source. None if unavailable."""
    sources = [
        ("frankfurter.dev (ECB reference rates)", "https://api.frankfurter.dev/v1/latest?base=USD",
         lambda j: (j.get("rates"), j.get("date"))),
        ("open.er-api.com", "https://open.er-api.com/v6/latest/USD",
         lambda j: (j.get("rates"), j.get("time_last_update_utc"))),
    ]
    for name, url, pick in sources:
        code, j = http_json(url, retries=1)
        rates, date = pick(j) if code == 200 else (None, None)
        if rates and rates.get("SGD"):
            rates = dict(rates)
            rates["USD"] = 1.0
            return {"rates": rates, "USD_SGD": round(rates["SGD"], 4), "source": name, "date": date}
    return None


def to_usd(amount, currency, fx):
    if amount is None:
        return None
    if (currency or "USD") == "USD":
        return float(amount)
    rate = (fx or {}).get("rates", {}).get(currency)
    return float(amount) / rate if rate else None


def to_sgd(usd, fx):
    return None if (usd is None or not fx) else usd * fx["USD_SGD"]


# ── eBay Browse API (official, application token) ────────────────────────────

class Ebay:
    API = "https://api.ebay.com"

    def __init__(self, client_id, client_secret, marketplace="EBAY_US"):
        self.cid, self.secret, self.marketplace = client_id, client_secret, marketplace
        self._token = None
        self.calls = 0
        self.last_error = None

    def token(self):
        if self._token:
            return self._token
        basic = base64.b64encode(f"{self.cid}:{self.secret}".encode()).decode()
        body = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "scope": "https://api.ebay.com/oauth/api_scope",
        }).encode()
        code, j = http_json(self.API + "/identity/v1/oauth2/token", "POST", {
            "Authorization": "Basic " + basic,
            "Content-Type": "application/x-www-form-urlencoded",
        }, body)
        if code != 200 or "access_token" not in j:
            self.last_error = f"token request failed (HTTP {code})"
            return None
        self._token = j["access_token"]
        return self._token

    def _get(self, path, params=None):
        tok = self.token()
        if not tok:
            return 0, {}
        url = self.API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        self.calls += 1
        code, j = http_json(url, headers={
            "Authorization": "Bearer " + tok,
            "X-EBAY-C-MARKETPLACE-ID": self.marketplace,
            "Accept": "application/json",
        })
        if code not in (200, 404):
            self.last_error = f"{path.split('/')[-1]} failed (HTTP {code})"
        return code, j

    def search(self, q, buying, sort, limit, category_ids=None, min_price=None):
        filters = ["buyingOptions:{" + "|".join(buying) + "}"]
        if min_price:
            filters.append(f"price:[{min_price}..],priceCurrency:USD")
        params = {"q": q, "limit": str(limit), "filter": ",".join(filters)}
        if sort:
            params["sort"] = sort
        if category_ids:
            params["category_ids"] = category_ids
        code, j = self._get("/buy/browse/v1/item_summary/search", params)
        return (j.get("itemSummaries") or []) if code == 200 else []

    def get_item(self, item_id):
        """(status, item). 404 = ended / removed."""
        return self._get("/buy/browse/v1/item/" + urllib.parse.quote(item_id, safe=""))


# ── reading a listing title ──────────────────────────────────────────────────

AUTO_RE = re.compile(r"\b(auto|autos|autograph|autographs|autographed|signed|signature|signatures|rpa)\b")
PATCH_RE = re.compile(r"\b(patch|rpa|relic|jersey|memorabilia|logoman|booklet|swatch|shirt|"
                      r"(?:game|match|race|player|event) (?:worn|used))\b")
ROOKIE_RE = re.compile(r"\b(rookie|rc)\b")
UNCERT_RE = re.compile(r"\b(in person|ip auto|ttm|through the mail|obtained|private signing)\b")
EXCLUDE_RE = re.compile(
    r"\b(reprint|reprints|rp|facsimile|fac sig|pre ?printed|printed auto|custom|customs|novelty|fan made|"
    r"aceo|art card|digital|nft|proxy|lot of|card lot|lots|break|breaks|pick your|you pick|u pick|"
    r"choose your|complete your set|unsigned|poster|8x10|16x20|funko|figure|magazine)\b")
GRADE_RE = re.compile(
    r"\b(psa|bgs|sgc|cgc|tag|hga|csg|beckett)\b[ /]*(?:dna )?(?:gem )?(?:mint |mt |nm mt |pristine |black label )?"
    r"(\d{1,2}(?:\.5)?)\b")
AUTH_RE = re.compile(r"\b(psa|bgs|sgc|cgc|beckett)\b[ /]*(?:dna )?(auth|authentic|a)\b")
YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-4]\d)(?:[ /-](\d{2}))?\b")
SERIAL_RE = re.compile(r"(?<![\d.])(\d{1,4})?/\s*(\d{1,5})(?![\d.])")


def norm(s):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9/#.]+", " ", (s or "").lower())).strip()


def identify(title):
    """Best-effort card attributes from the seller's title. Seller claims, not verified facts."""
    t = norm(title)
    out = {"year": None, "serial": None, "print_run": None, "grader": None, "grade": None,
           "auto": bool(AUTO_RE.search(t)), "patch": bool(PATCH_RE.search(t)),
           "rookie": bool(ROOKIE_RE.search(t)), "redemption": "redemption" in t,
           "auto_type": None, "provenance": None}
    y = YEAR_RE.search(t)
    if y:
        season = y.group(2) and int(y.group(2)) == (int(y.group(1)) + 1) % 100
        out["year"] = y.group(1) + ("-" + y.group(2) if season else "")
    g = GRADE_RE.search(t)
    if g and float(g.group(2)) <= 10:
        out["grader"] = "BGS" if g.group(1) == "beckett" else g.group(1).upper()
        out["grade"] = g.group(2)
    elif AUTH_RE.search(t):
        out["grader"] = AUTH_RE.search(t).group(1).upper().replace("BECKETT", "BGS")
        out["grade"] = "AUTH"
    if re.search(r"\b(1 of 1|one of one|1/1)\b", t):
        out["serial"], out["print_run"] = "1/1", 1
    else:
        for m in SERIAL_RE.finditer(t):
            num, den = m.group(1), int(m.group(2))
            if num and len(num) == 4 and num[:2] in ("19", "20") and den < 100:
                continue  # a season such as 2020/21
            if den == 0 or den > 9999 or (num and int(num) > den):
                continue
            out["serial"] = (num or "") + "/" + str(den)
            out["print_run"] = den
            break
    if re.search(r"\b(on card|hard signed)\b", t.replace("-", " ")):
        out["auto_type"] = "on-card"
    elif "sticker" in t:
        out["auto_type"] = "sticker"
    if re.search(r"\b(game used|match worn|race worn|race used|game worn|match used)\b", t):
        out["provenance"] = "game/match-used (seller's claim)"
    elif re.search(r"\b(player worn|event worn)\b", t):
        out["provenance"] = "player-worn (seller's claim)"
    return out


def grade_bucket(ident):
    return f"{ident['grader']} {ident['grade']}" if ident.get("grader") else "RAW"


def match_target(title, target):
    """Returns the list of requirement kinds this title satisfies for the target ([] = no match)."""
    t = norm(title)
    if EXCLUDE_RE.search(t):
        return []
    if not any(re.search(r"\b" + re.escape(norm(a)) + r"\b", t) for a in target.get("aliases", [target["name"]])):
        return []
    ctx = target.get("context_any")
    if ctx and not any(norm(c) in t for c in ctx):
        return []
    ident = identify(title)
    kinds = []
    if ident["auto"]:
        if "auto" in target["requirements"]:
            kinds.append("auto")
        if "patch_auto" in target["requirements"] and ident["patch"]:
            kinds.append("patch_auto")
        if "certified_auto" in target["requirements"] and not UNCERT_RE.search(t):
            kinds.append("certified_auto")
    team = target.get("team_any")
    if team and not any(norm(x) in t for x in team):
        kinds = [k for k in kinds if k not in target.get("team_applies_to", [])]
    if "rookie" in target["requirements"] and ident["rookie"]:
        kinds.append("rookie")
    return kinds


def build_queries(target, categories):
    if target.get("queries"):
        return target["queries"]
    ctx = categories.get(target["category"], {}).get("context", "")
    qs = []
    reqs = set(target["requirements"])
    if reqs & {"auto", "patch_auto", "certified_auto"}:
        qs.append(f"{target['name']} {ctx} (auto,autograph,autographed,signed)".replace("  ", " "))
    if "rookie" in reqs:
        qs.append(f"{target['name']} (rookie,rc)")
    return qs


def norm_ebay(s, target, kinds, now):
    opts = s.get("buyingOptions") or []
    is_auction = "AUCTION" in opts
    price = s.get("currentBidPrice") if is_auction and s.get("currentBidPrice") else s.get("price")
    if not price or price.get("value") is None:
        return None
    ship = None
    for o in s.get("shippingOptions") or []:
        c = o.get("shippingCost")
        if c and c.get("value") is not None:
            ship = float(c["value"])
            break
    legacy = s.get("legacyItemId") or (s.get("itemId", "").split("|") + [""])[1]
    seller = s.get("seller") or {}
    return {
        "key": "ebay:" + str(legacy or s.get("itemId")),
        "marketplace": "eBay", "premium_key": "ebay", "api_id": s.get("itemId"), "item_id": str(legacy),
        "url": f"https://www.ebay.com/itm/{legacy}" if legacy else s.get("itemWebUrl"),
        "title": s.get("title", ""), "image": (s.get("image") or {}).get("imageUrl"),
        "format": "auction" if is_auction else ("fixed+offer" if "BEST_OFFER" in opts else "fixed"),
        "price": float(price["value"]), "currency": price.get("currency", "USD"),
        "bin_price": float(s["price"]["value"]) if is_auction and "FIXED_PRICE" in opts and s.get("price") else None,
        "shipping": ship, "bids": s.get("bidCount"),
        "end_time": s.get("itemEndDate"), "listed_at": s.get("itemCreationDate"),
        "seller": {"name": seller.get("username"), "feedback_pct": seller.get("feedbackPercentage"),
                   "feedback_score": seller.get("feedbackScore")},
        "condition": s.get("condition"),
        "target": target["id"], "kinds": kinds, "ident": identify(s.get("title", "")),
        "seen_at": iso(now), "verified_by": None,
    }


# ── valuation ────────────────────────────────────────────────────────────────

def find_profile(listing, profiles):
    t = norm(listing["title"])
    bucket = grade_bucket(listing["ident"])
    for p in profiles:
        if p.get("target") != listing["target"]:
            continue
        if p.get("grade", "ANY") not in ("ANY", bucket):
            continue
        if not all(norm(x) in t for x in p.get("must_include", [])):
            continue
        if any(norm(x) in t for x in p.get("must_exclude", [])):
            continue
        return p
    return None


def value_profile(profile, now, fx, cfg):
    """Conservative fair market value from verified completed sales only."""
    comps = []
    for c in profile.get("comps", []):
        d, usd = parse_dt(c.get("date")), to_usd(c.get("price"), c.get("currency", "USD"), fx)
        if d and usd and usd > 0 and str(c.get("url", "")).startswith("https://"):
            comps.append({"date": d, "usd": usd, "raw": c})
    comps.sort(key=lambda c: c["date"], reverse=True)
    cc = cfg["comps"]
    window = cc["primary_window_days"]
    use = [c for c in comps if (now - c["date"]).days <= window]
    if len(use) < cc["min_exact"]:
        window = cc["extended_window_days"]
        use = [c for c in comps if (now - c["date"]).days <= window]
    if not use:
        return None
    prices = [c["usd"] for c in use]
    median = statistics.median(prices)
    recent = statistics.median(prices[:3])
    fmv = min(median, recent)
    trend = "insufficient data"
    if len(prices) >= 4:
        half = len(prices) // 2
        newer, older = statistics.median(prices[:half]), statistics.median(prices[-half:])
        chg = newer / older - 1
        trend = "rising" if chg > 0.10 else "falling" if chg < -0.10 else "flat"
    proxy = bool(profile.get("proxy"))
    spread = (max(prices) - min(prices)) / median if median else 9
    if len(prices) >= 5 and window == cc["primary_window_days"] and not proxy and spread <= 0.5:
        confidence = "high"
    elif len(prices) >= cc["min_exact"] and not proxy:
        confidence = "medium"
    else:
        confidence = "low"
    return {"fmv": fmv, "median": median, "recent3": recent, "low": min(prices), "high": max(prices),
            "n": len(prices), "window_days": window, "trend": trend, "proxy": proxy,
            "confidence": confidence, "spread": spread,
            "comps": [{"date": c["date"].strftime("%Y-%m-%d"), "price": r2(c["raw"]["price"]),
                       "currency": c["raw"].get("currency", "USD"), "source": c["raw"].get("source", ""),
                       "url": c["raw"]["url"], "note": c["raw"].get("note", "")} for c in use]}


def buyer_premium(listing, cfg):
    return cfg["buyer_premium"].get(listing.get("premium_key", "ebay"), 0.0)


def all_in_cost(price_usd, ship_usd, premium, cfg):
    return (price_usd * (1 + premium) + (ship_usd or 0)) * (1 + cfg["fx_cost_pct"]) * (1 + cfg["gst_pct"])


def price_for_cost(target_cost, ship_usd, premium, cfg):
    p = (target_cost / ((1 + cfg["fx_cost_pct"]) * (1 + cfg["gst_pct"])) - (ship_usd or 0)) / (1 + premium)
    return max(p, 0)


def resale_net(fmv, cfg):
    r = cfg["resale"]
    low, high = min(fmv, 7500), max(fmv - 7500, 0)
    fee = low * r["final_value_fee_pct"] + high * r["final_value_fee_pct_above_7500"]
    return fmv - fee - fmv * r["international_fee_pct"] - r["per_order_fee_usd"]


def classify(listing, profile, val, now, fx, cfg):
    """Returns an opportunity dict, or None when the listing does not qualify."""
    cl = cfg["classes"]
    price = to_usd(listing["price"], listing["currency"], fx)
    ship = to_usd(listing.get("shipping"), listing["currency"], fx)
    if price is None:
        return None
    prem = buyer_premium(listing, cfg)
    cost = all_in_cost(price, ship, prem, cfg)
    fmv = val["fmv"]
    discount = 1 - cost / fmv
    profit = resale_net(fmv, cfg) - cost
    max_price = price_for_cost(fmv * (1 - cl["good_buy_discount"]), ship, prem, cfg)
    strong_price = price_for_cost(fmv * (1 - cl["strong_buy_discount"]), ship, prem, cfg)
    user_cap = profile.get("user_target_price_usd")
    if user_cap:
        max_price = min(max_price, float(user_cap))
    appr = profile.get("appreciation") or {}
    level = appr.get("level", "not assessed")
    enough = val["n"] >= cfg["comps"]["min_exact"]
    is_auction = listing["format"] == "auction"
    end = parse_dt(listing.get("end_time"))
    klass = None
    if is_auction:
        hours = (end - now).total_seconds() / 3600 if end else None
        if enough and hours is not None and 0 < hours <= cl["auction_window_hours"] and price < max_price:
            klass = "D"
    elif enough:
        if discount >= cl["strong_buy_discount"] and profit > 0:
            klass = "B" if val["proxy"] else "A"
        elif discount >= cl["good_buy_discount"]:
            klass = "B"
        elif discount >= cl["fair_band_low"] and level in ("medium", "high") and appr.get("basis") == "evidence":
            klass = "C"
    if not klass:
        return None

    ident = listing["ident"]
    risks = list(profile.get("risks", []))
    if val["proxy"]:
        risks.append("Valued from proxy comparisons, not sales of this exact card — valuation uncertainty is high.")
    if val["spread"] > 0.5:
        risks.append("Comparable sales are widely spread; fair value is imprecise.")
    if val["trend"] == "falling":
        risks.append("Recent comparable sales are trending down.")
    if val["window_days"] > cfg["comps"]["primary_window_days"]:
        risks.append(f"Fewer than {cfg['comps']['min_exact']} sales in 90 days; comps extended to {val['window_days']} days.")
    if ident["redemption"]:
        risks.append("Listed as a redemption — the physical card may not be in hand.")
    if ident["auto_type"] == "sticker":
        risks.append("Sticker autograph, generally less desirable than on-card.")
    if not ident["grader"]:
        risks.append("Raw card: condition cannot be verified from the listing.")
    s = listing.get("seller") or {}
    try:
        if s.get("feedback_pct") is not None and float(s["feedback_pct"]) < 98:
            risks.append(f"Seller feedback {s['feedback_pct']}%.")
        if s.get("feedback_score") is not None and int(s["feedback_score"]) < 50:
            risks.append("Seller has little feedback history.")
    except (TypeError, ValueError):
        pass
    if is_auction:
        risks.append("Current bid is not the final price; do not exceed the maximum bid.")
    if "certified_auto" in listing["kinds"]:
        risks.append("Confirm the manufacturer's autograph certification on the card itself.")

    if is_auction:
        rationale = (f"Auction ends within {cl['auction_window_hours']} hours with the bid at US${price:,.0f}, below the "
                     f"US${max_price:,.0f} maximum bid implied by a conservative fair value of US${fmv:,.0f}.")
    else:
        rationale = (f"All-in cost of US${cost:,.0f} is {discount*100:.0f}% below a conservative fair value of "
                     f"US${fmv:,.0f}" if discount >= 0 else
                     f"All-in cost of US${cost:,.0f} is {-discount*100:.0f}% above a conservative fair value of US${fmv:,.0f}")
        rationale += f" (median of {val['n']} verified sales in {val['window_days']} days: US${val['median']:,.0f})."
    if profile.get("thesis"):
        rationale += " " + profile["thesis"]

    def money(usd):
        return {"usd": r2(usd), "sgd": r2(to_sgd(usd, fx))}

    return {
        "class": klass, "class_label": CLASS_LABELS[klass], "key": listing["key"],
        "target": listing["target"], "title": listing["title"], "profile": profile.get("label"),
        "card": {**ident, "grade_bucket": grade_bucket(ident), "requirement_matched": listing["kinds"]},
        "marketplace": listing["marketplace"], "item_id": listing["item_id"], "url": listing["url"],
        "image": listing.get("image"), "format": listing["format"], "end_time": listing.get("end_time"),
        "bids": listing.get("bids"), "seller": listing.get("seller"),
        "price": {"amount": r2(listing["price"]), "currency": listing["currency"], **money(price)},
        "shipping_usd": r2(ship), "buyer_premium_pct": prem * 100,
        "all_in_cost": money(cost),
        "fmv": {**money(fmv), "median_usd": r2(val["median"]), "low_usd": r2(val["low"]), "high_usd": r2(val["high"]),
                "n": val["n"], "window_days": val["window_days"], "trend": val["trend"], "proxy": val["proxy"]},
        "discount_pct": round(discount * 100, 1), "est_profit": money(profit),
        "max_price": {**money(max_price), "label": "Max bid" if is_auction else "Max offer"},
        "strong_buy_price": money(strong_price),
        "appreciation": {"level": level, "basis": appr.get("basis", "not assessed"),
                         "catalysts": appr.get("catalysts", [])},
        "confidence": val["confidence"], "rationale": rationale, "risks": risks, "comps": val["comps"],
        "verified_at": None, "verified_by": listing.get("verified_by"),
    }


def reverify(opp, listing, ebay, now, fx, cfg, profile, val):
    """Re-check the live listing immediately before publishing. Returns a fresh opportunity or None."""
    if listing["marketplace"] != "eBay":
        opp["verified_at"] = listing.get("verified_at")
        return opp
    code, item = ebay.get_item(listing["api_id"])
    if code != 200:
        return None
    end = parse_dt(item.get("itemEndDate"))
    if end and end <= now:
        return None
    avail = (item.get("estimatedAvailabilities") or [{}])[0].get("estimatedAvailabilityStatus")
    if avail == "OUT_OF_STOCK":
        return None
    opts = item.get("buyingOptions") or []
    if not ({"FIXED_PRICE", "AUCTION", "BEST_OFFER"} & set(opts)):
        return None
    if norm(item.get("title", "")) != norm(listing["title"]):
        return None  # listing was revised; re-evaluate on the next run
    live = item.get("currentBidPrice") if "AUCTION" in opts and item.get("currentBidPrice") else item.get("price")
    if not live or live.get("value") is None:
        return None
    fresh = dict(listing, price=float(live["value"]), currency=live.get("currency", listing["currency"]),
                 end_time=item.get("itemEndDate") or listing.get("end_time"))
    out = classify(fresh, profile, val, now, fx, cfg)
    if out:
        out["verified_at"] = iso(now)
        out["verified_by"] = "eBay Browse API getItem"
        aspects = {a.get("name"): a.get("value") for a in item.get("localizedAspects") or []}
        keep = ["Manufacturer", "Set", "Season", "Year Manufactured", "Card Number", "Parallel/Variety",
                "Autographed", "Autograph Format", "Autograph Authentication", "Professional Grader", "Grade",
                "Features", "Print Run", "Card Name"]
        out["card"]["aspects"] = {k: aspects[k] for k in keep if aspects.get(k)}
    return out


# ── persistent record ────────────────────────────────────────────────────────

def update_db(db, listings, now, cfg):
    """Records new listings, price changes and ended auctions. Returns the day's events."""
    events = []
    rec = db.setdefault("listings", {})
    stamp = iso(now)
    drop_pct = cfg["scan"]["price_drop_alert_pct"]
    for key, l in listings.items():
        r = rec.get(key)
        if r is None:
            rec[key] = {"title": l["title"], "url": l["url"], "target": l["target"], "marketplace": l["marketplace"],
                        "format": l["format"], "currency": l["currency"], "first_seen": stamp, "last_seen": stamp,
                        "end_time": l.get("end_time"), "status": "active",
                        "prices": [{"ts": stamp, "price": l["price"]}]}
            l["new"] = True
            if l["ident"]["print_run"] and l["ident"]["print_run"] <= 10:
                events.append({"type": "rare_entry", "key": key,
                               "text": f"Low-numbered card listed ({l['ident']['serial']}): {l['title']}", "url": l["url"]})
            continue
        l["new"] = False
        last = r["prices"][-1]["price"] if r.get("prices") else None
        if last is not None and l["price"] != last:
            r.setdefault("prices", []).append({"ts": stamp, "price": l["price"]})
            r["prices"] = r["prices"][-30:]
            if l["format"] != "auction" and l["price"] <= last * (1 - drop_pct):
                l["price_drop"] = {"from": last, "to": l["price"]}
                events.append({"type": "price_drop", "key": key, "url": l["url"],
                               "text": f"Price cut {l['currency']} {last:,.0f} → {l['price']:,.0f} "
                                       f"({(l['price']/last-1)*100:.0f}%): {l['title']}"})
        r.update(last_seen=stamp, status="active", end_time=l.get("end_time"), title=l["title"])
    for key, r in rec.items():
        if key in listings or r.get("status") != "active":
            continue
        end = parse_dt(r.get("end_time"))
        if r.get("format") == "auction" and end and end <= now:
            r["status"] = "ended"
            db.setdefault("auction_results", []).append({
                "key": key, "title": r["title"], "url": r["url"], "ended": r["end_time"],
                "last_observed_bid": r["prices"][-1]["price"] if r.get("prices") else None,
                "currency": r.get("currency"),
                "note": "Last bid seen before close — not the confirmed hammer price."})
        else:
            r["status"] = "not_seen"  # sold, ended, or simply outside today's search pages
    cutoff = now - timedelta(days=120)
    for key in [k for k, r in rec.items() if (parse_dt(r.get("last_seen")) or now) < cutoff]:
        del rec[key]
    db["auction_results"] = db.get("auction_results", [])[-300:]
    return events


def notability(l):
    i, s = l["ident"], 0
    pr = i["print_run"]
    s += 3 if pr and pr <= 10 else 2 if pr and pr <= 25 else 1 if pr and pr <= 99 else 0
    s += 1 if i["grader"] else 0
    s += 1 if "patch_auto" in l["kinds"] else 0
    s += 1 if i["auto_type"] == "on-card" else 0
    return s


def send_telegram(env, lines):
    tok, chat = env.get("TELEGRAM_TOKEN"), env.get("TELEGRAM_CHAT_ID")
    if not (tok and chat and lines):
        return
    body = urllib.parse.urlencode({"chat_id": chat, "disable_web_page_preview": "true",
                                   "text": "CARD DESK\n" + "\n".join(lines)[:3500]}).encode()
    http_json(f"https://api.telegram.org/bot{tok}/sendMessage", "POST",
              {"Content-Type": "application/x-www-form-urlencoded"}, body, retries=0)


# ── main run ─────────────────────────────────────────────────────────────────

def run(env=None, now=None, ebay=None, fx="fetch", root=ROOT, report_path=REPORT):
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    root = Path(root)
    cfg = load(root / "config.json")
    wl = load(root / "watchlist.json")
    profiles = load(root / "profiles.json", {"profiles": []}).get("profiles", [])
    manual_doc = load(root / "manual_listings.json", {"listings": []})
    manual = manual_doc.get("listings", [])
    analyst = manual_doc.get("analyst") or {}
    last_pass = parse_dt(analyst.get("last_pass"))
    analyst_fresh = bool(last_pass and (now - last_pass) <= timedelta(hours=36))
    db = load(root / "db.json", {"listings": {}, "recommendations": [], "auction_results": [], "runs": []})
    fx = fetch_fx() if fx == "fetch" else fx
    targets = sorted([t for t in wl["targets"] if t.get("enabled", True)], key=lambda t: t.get("priority", 9))
    by_id = {t["id"]: t for t in wl["targets"]}

    if ebay is None and env.get("EBAY_CLIENT_ID") and env.get("EBAY_CLIENT_SECRET"):
        ebay = Ebay(env["EBAY_CLIENT_ID"], env["EBAY_CLIENT_SECRET"])

    listings, scanned, rejected = {}, set(), 0
    status, note = "ok", ""
    ebay_src = {"name": "eBay", "mode": "Browse API (official)", "status": "ok", "detail": "", "listings": 0}
    if not ebay:
        if analyst_fresh:
            note = "eBay is not connected, so this report covers Fanatics Collect only."
        else:
            status = "awaiting_credentials"
            note = ("No marketplace has been searched yet, so nothing has been scanned. "
                    "No recommendations exist until the first search.")
        ebay_src.update(status="no_credentials", detail="Optional: add EBAY_CLIENT_ID and EBAY_CLIENT_SECRET as repository secrets.")
    elif not ebay.token():
        status, note = "error", "eBay rejected the API keys; nothing was scanned."
        ebay_src.update(status="error", detail=ebay.last_error or "token request failed")
        ebay = None
    else:
        sc = cfg["scan"]
        for t in targets:
            cat = wl["categories"].get(t["category"], {}).get("ebay_category_ids")
            for q in build_queries(t, wl["categories"]):
                rows = []
                for use_cat in ([cat, None] if cat else [None]):
                    rows = ebay.search(q, ["FIXED_PRICE", "BEST_OFFER", "AUCTION"], "newlyListed",
                                       sc["newest_limit"], use_cat, sc["min_price_usd"])
                    if rows:
                        rows += ebay.search(q, ["AUCTION"], "endingSoonest", sc["ending_soon_limit"],
                                            use_cat, sc["min_price_usd"])
                        break
                for s in rows:
                    sid = s.get("itemId")
                    if not sid or sid in scanned:
                        continue
                    scanned.add(sid)
                    kinds = match_target(s.get("title", ""), t)
                    l = norm_ebay(s, t, kinds, now) if kinds else None
                    if l:
                        listings[l["key"]] = l
                    else:
                        rejected += 1
        ebay_src.update(listings=len(listings), detail=f"{ebay.calls} API calls" +
                        (f"; last error: {ebay.last_error}" if ebay.last_error else ""))
        if ebay.last_error and not scanned:
            status, note = "error", "eBay searches failed; nothing was scanned."
            ebay_src["status"] = "error"

    stale_manual = 0
    for m in manual:
        v, end = parse_dt(m.get("verified_at")), parse_dt(m.get("end_time"))
        t = by_id.get(m.get("target"))
        if not (v and t and (now - v) <= timedelta(hours=30) and (not end or end > now)
                and str(m.get("url", "")).startswith("https://") and m.get("price")):
            stale_manual += 1
            continue
        mk = "fanatics" if "fanatics" in m.get("marketplace", "").lower() else "other"
        fmt = m.get("format", "fixed")
        key = f"{mk}:{m.get('item_id')}"
        listings[key] = {
            "key": key, "marketplace": m["marketplace"], "api_id": None, "item_id": str(m.get("item_id")),
            "premium_key": f"{mk}_auction" if fmt == "auction" else f"{mk}_buy_now",
            "url": m["url"], "title": m.get("title", ""), "image": m.get("image"), "format": fmt,
            "price": float(m["price"]), "currency": m.get("currency", "USD"), "bin_price": None,
            "shipping": m.get("shipping"), "bids": m.get("bids"), "end_time": m.get("end_time"),
            "listed_at": None, "seller": {}, "condition": None, "target": t["id"],
            "kinds": match_target(m.get("title", ""), t) or ["analyst-confirmed"],
            "ident": identify(m.get("title", "")), "seen_at": iso(now),
            "verified_by": "analyst pass (browser)", "verified_at": m["verified_at"]}
    fan_src = {"name": "Fanatics Collect", "mode": "daily browser search",
               "status": "ok" if analyst_fresh else "not_automated",
               "detail": (f"Last search {analyst.get('last_pass')}; {analyst.get('searches', 0)} searches. "
                          + str(analyst.get("note", ""))).strip() if analyst_fresh else
                         "Listings come from the daily browser search and expire after 30 hours.",
               "listings": sum(1 for k in listings if k.startswith("fanatics:"))}

    events = update_db(db, listings, now, cfg)

    # value, classify, then re-verify every shortlisted listing against the live item
    vals = {p.get("id", i): value_profile(p, now, fx, cfg) for i, p in enumerate(profiles)}
    opps, priced, unpriced, dropped = [], 0, [], 0
    for l in listings.values():
        p = find_profile(l, profiles)
        v = vals.get(p.get("id", profiles.index(p))) if p else None
        if not v:
            unpriced.append(l)
            continue
        priced += 1
        o = classify(l, p, v, now, fx, cfg)
        if not o:
            continue
        o = reverify(o, l, ebay, now, fx, cfg, p, v)
        if not o:
            dropped += 1
            continue
        t = by_id[l["target"]]
        o.update(target_name=t["name"], category=t["category"], new=bool(l.get("new")),
                 first_seen=db["listings"][l["key"]]["first_seen"], price_drop=l.get("price_drop"))
        opps.append(o)

    order = {"A": 0, "B": 1, "C": 2, "D": 3}
    opps.sort(key=lambda o: (order[o["class"]], o["end_time"] or "") if o["class"] == "D"
              else (order[o["class"]], -o["discount_pct"]))
    for i, o in enumerate(opps, 1):
        o["rank"] = i

    # alerts
    alerts = []
    shortlisted = {o["key"]: o for o in opps}
    for o in opps:
        if o["class"] == "A" and o["new"]:
            alerts.append({"type": "undervalued", "url": o["url"],
                           "text": f"New Strong Buy, {o['discount_pct']:.0f}% below fair value: {o['title']}"})
        if o["class"] == "D":
            hrs = (parse_dt(o["end_time"]) - now).total_seconds() / 3600
            alerts.append({"type": "auction_closing", "url": o["url"],
                           "text": f"Auction closes in {hrs:.0f}h, max bid US${o['max_price']['usd']:,.0f}: {o['title']}"})
    for l in listings.values():
        cap = by_id[l["target"]].get("target_price_usd")
        usd = to_usd(l["price"], l["currency"], fx)
        if cap and usd is not None and l["format"] != "auction" and (l.get("new") or l.get("price_drop")) and \
                all_in_cost(usd, to_usd(l.get("shipping"), l["currency"], fx), buyer_premium(l, cfg), cfg) <= cap:
            alerts.append({"type": "target_price", "url": l["url"],
                           "text": f"At or below your US${cap:,.0f} target (all-in): {l['title']}"})
    for e in events:
        if e["type"] == "price_drop" and e["key"] not in shortlisted and len(alerts) > 40:
            continue
        alerts.append({"type": e["type"], "url": e["url"], "text": e["text"]})
    for p in profiles:
        v = vals.get(p.get("id"))
        if v and v["trend"] == "rising":
            alerts.append({"type": "comps_rising", "url": None,
                           "text": f"Comparable sales rising for {p.get('label', p.get('id'))}."})
    alerts = alerts[:60]

    # matched listings with no verified comps yet — shown as a work queue, never as recommendations
    unpriced.sort(key=lambda l: (-notability(l), -(to_usd(l["price"], l["currency"], fx) or 0)))
    queue, per_target = [], {}
    for l in unpriced:
        if per_target.get(l["target"], 0) >= 3:
            continue
        per_target[l["target"]] = per_target.get(l["target"], 0) + 1
        usd = to_usd(l["price"], l["currency"], fx)
        queue.append({"title": l["title"], "url": l["url"], "marketplace": l["marketplace"], "format": l["format"],
                      "target_name": by_id[l["target"]]["name"], "end_time": l.get("end_time"),
                      "price": {"amount": r2(l["price"]), "currency": l["currency"], "usd": r2(usd),
                                "sgd": r2(to_sgd(usd, fx))},
                      "serial": l["ident"]["serial"], "grade": grade_bucket(l["ident"]), "new": bool(l.get("new"))})
        if len(queue) >= cfg["scan"]["needs_comps_shown"]:
            break

    counts = {"scanned": len(scanned) + int(analyst.get("results_seen", 0) if analyst_fresh else 0), "matched": len(listings), "rejected": rejected, "priced": priced,
              "unpriced": len(unpriced), "failed_recheck": dropped, "profiles": len(profiles),
              "new_today": sum(1 for l in listings.values() if l.get("new")),
              **{k: sum(1 for o in opps if o["class"] == k) for k in "ABCD"}}
    live = {}
    for l in listings.values():
        live[l["target"]] = live.get(l["target"], 0) + 1
    report = {
        "schema": 1, "last_run": iso(now), "status": status, "status_note": note,
        "sources": [ebay_src, fan_src],
        "fx": ({"USD_SGD": fx["USD_SGD"], "source": fx["source"], "date": fx["date"]} if fx else None),
        "assumptions": {"gst_pct": cfg["gst_pct"], "fx_cost_pct": cfg["fx_cost_pct"],
                        "buyer_premium": cfg["buyer_premium"], "resale": cfg["resale"], "classes": cfg["classes"],
                        "comps": cfg["comps"], "notes": cfg["notes"]},
        "counts": counts, "opportunities": opps, "needs_comps": queue, "alerts": alerts,
        "watchlist": [{"id": t["id"], "category": t["category"], "name": t["name"],
                       "requirements": t["requirements"], "priority": t.get("priority", 9),
                       "enabled": t.get("enabled", True), "target_price_usd": t.get("target_price_usd"),
                       "note": t.get("note"), "live": live.get(t["id"], 0),
                       "profiles": sum(1 for p in profiles if p.get("target") == t["id"])} for t in wl["targets"]],
        "disclaimer": "Research and monitoring only. This desk never buys, bids, makes offers or contacts sellers. "
                      "Fair values are estimates from past sales; nothing here guarantees appreciation.",
    }

    db.setdefault("recommendations", []).extend(
        {"ts": iso(now), "key": o["key"], "class": o["class"], "title": o["title"], "url": o["url"],
         "price_usd": o["price"]["usd"], "fmv_usd": o["fmv"]["usd"], "discount_pct": o["discount_pct"]}
        for o in opps if o["new"] or o.get("price_drop"))
    db["recommendations"] = db["recommendations"][-500:]
    db.setdefault("runs", []).append({"ts": iso(now), "status": status, **counts})
    db["runs"] = db["runs"][-120:]

    save(report_path, report)
    save(root / "db.json", db, compact=True)
    send_telegram(env, [a["text"] for a in alerts if a["type"] in ("undervalued", "auction_closing", "target_price")])
    return report


if __name__ == "__main__":
    rep = run()
    c = rep["counts"]
    print(f"card desk: {rep['status']} · scanned {c['scanned']} · matched {c['matched']} · priced {c['priced']} · "
          f"A {c['A']} B {c['B']} C {c['C']} D {c['D']}")
    if rep["status_note"]:
        print(rep["status_note"])
    sys.exit(0)
