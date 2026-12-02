"""
Pulls the current auction house snapshot for one WoW Forever auction house
and saves a price summary for every item to data/prices.json.

Runs every hour on GitHub Actions (see .github/workflows/update-prices.yml).
Keys come from the repository's Secrets: BLIZZARD_CLIENT_ID, BLIZZARD_CLIENT_SECRET.
"""

import json
import os
import sys
from datetime import datetime, timezone

import requests

REGION = "us"
RULESET_ID = 2       # Normal
HOUSE_ID = 111       # Alliance auction house that matches in-game prices (checked Dec 2, 2026)

API_HOST = f"https://{REGION}.api.blizzard.com"
NAMESPACE = f"dynamic-forever-{REGION}"
OUT_FILE = os.path.join(os.path.dirname(__file__), "..", "data", "prices.json")


def get_token():
    client_id = os.environ.get("BLIZZARD_CLIENT_ID")
    client_secret = os.environ.get("BLIZZARD_CLIENT_SECRET")
    if not client_id or not client_secret:
        sys.exit("Missing BLIZZARD_CLIENT_ID or BLIZZARD_CLIENT_SECRET.")
    resp = requests.post(
        "https://oauth.battle.net/token",
        data={"grant_type": "client_credentials"},
        auth=(client_id, client_secret),
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def api_get(path, token):
    resp = requests.get(
        API_HOST + path,
        params={"namespace": NAMESPACE, "locale": "en_US"},
        headers={"Authorization": f"Bearer {token}"},
        timeout=120,
    )
    if resp.status_code != 200:
        print(f"{path} returned {resp.status_code}: {resp.text[:200]}")
        return None
    return resp.json()


def add_listing(listings_by_item, item_id, unit_price, quantity):
    if not item_id or not unit_price or not quantity:
        return
    listings_by_item.setdefault(item_id, []).append((unit_price, quantity))


def summarize(listings):
    """Lowest price, a 'typical low' price (10th percentile of quantity), and total listed."""
    listings.sort()
    total = sum(q for _, q in listings)
    target = max(1, total * 0.10)
    running = 0
    p10 = listings[0][0]
    for price, qty in listings:
        running += qty
        if running >= target:
            p10 = price
            break
    return {"min": listings[0][0], "p10": p10, "qty": total}


def main():
    token = get_token()
    base = f"/data/wow/ruleset/{RULESET_ID}/auctions/{HOUSE_ID}"
    listings_by_item = {}

    # Stackable items (herbs, ore, cloth, potions...)
    commodities = api_get(base + "/commodities", token) or {}
    for a in commodities.get("auctions", []):
        add_listing(listings_by_item, a.get("item", {}).get("id"), a.get("unit_price"), a.get("quantity", 0))

    # Non-stackable items (recipes, patterns, gear, bags)
    house = api_get(base, token) or {}
    other = house.get("auctions")
    if isinstance(other, list):
        for a in other:
            qty = a.get("quantity", 1) or 1
            buyout = a.get("buyout") or a.get("unit_price")
            if buyout:
                add_listing(listings_by_item, a.get("item", {}).get("id"), buyout // qty, qty)

    if not listings_by_item:
        sys.exit("No auction data came back. Leaving the old prices file in place.")

    items = {str(item_id): summarize(lst) for item_id, lst in listings_by_item.items()}
    out = {
        "updated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "region": REGION,
        "ruleset_id": RULESET_ID,
        "house_id": HOUSE_ID,
        "items": items,
    }
    with open(OUT_FILE, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"Saved prices for {len(items)} items.")


if __name__ == "__main__":
    main()
