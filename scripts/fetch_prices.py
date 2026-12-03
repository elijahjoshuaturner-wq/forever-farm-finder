"""
Pulls the current auction house snapshot for one WoW Forever auction house and saves:

  data/prices.json  - price summary for every item, plus a sales estimate
                      (sold_hr) for the items used by farms in data/farms.json

Sales are estimated by comparing each hourly snapshot with the previous one:
  - a listing that shrank lost that many units to buyers
  - a listing that disappeared was bought (or cancelled), unless it was about
    to expire (time_left SHORT) last hour, in which case it is counted as expired
The previous snapshot and the rolling sales history are kept in
state/sales_state.json, which GitHub Actions stores in its cache between runs
(it is not committed to the repository).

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
HISTORY_HOURS = 72   # how many hourly sales readings to keep per item

ROOT = os.path.join(os.path.dirname(__file__), "..")
OUT_FILE = os.path.join(ROOT, "data", "prices.json")
FARMS_FILE = os.path.join(ROOT, "data", "farms.json")
RECIPES_FILE = os.path.join(ROOT, "data", "recipes.json")
STATE_FILE = os.path.join(ROOT, "state", "sales_state.json")

API_HOST = f"https://{REGION}.api.blizzard.com"
NAMESPACE = f"dynamic-forever-{REGION}"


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
        return None, None
    return resp.json(), resp.headers.get("Last-Modified")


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


def tracked_item_ids():
    """Items whose sell speed we track: farm loot, crafted items and materials, and vendor-sold items."""
    ids = set()
    try:
        with open(FARMS_FILE) as f:
            farms = json.load(f)["farms"]
        ids |= {str(it["id"]) for farm in farms for it in farm.get("items", []) if it.get("id")}
    except (OSError, ValueError, KeyError):
        pass
    try:
        with open(RECIPES_FILE) as f:
            ids |= set(json.load(f)["items"].keys())
    except (OSError, ValueError, KeyError):
        pass
    try:
        with open(os.path.join(ROOT, "data", "vendor_items.json")) as f:
            ids |= {str(row[0]) for row in json.load(f)["items"]}
    except (OSError, ValueError, KeyError):
        pass
    return ids


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, separators=(",", ":"))


def compare_snapshots(prev, cur):
    """prev/cur: {auction_id: [quantity, time_left]}. Returns (sold, expired) units."""
    sold = expired = 0
    for aid, (qty, time_left) in prev.items():
        now = cur.get(aid)
        if now is None:
            if time_left == "SHORT":
                expired += qty
            else:
                sold += qty
        elif now[0] < qty:
            sold += qty - now[0]
    return sold, expired


def main():
    token = get_token()
    base = f"/data/wow/ruleset/{RULESET_ID}/auctions/{HOUSE_ID}"
    tracked = tracked_item_ids()

    listings_by_item = {}   # item_id -> [(unit_price, quantity)]
    snapshot = {}           # tracked item_id -> {auction_id: [quantity, time_left]}

    def add(a, unit_price, quantity):
        item_id = str(a.get("item", {}).get("id") or "")
        if not item_id or not unit_price or not quantity:
            return
        listings_by_item.setdefault(item_id, []).append((unit_price, quantity))
        if item_id in tracked and a.get("id") is not None:
            snapshot.setdefault(item_id, {})[str(a["id"])] = [quantity, a.get("time_left")]

    # Stackable items (herbs, ore, cloth, potions...)
    commodities, modified = api_get(base + "/commodities", token)
    for a in (commodities or {}).get("auctions", []):
        add(a, a.get("unit_price"), a.get("quantity", 0))

    # Non-stackable items (recipes, patterns, gear, bags)
    house, _ = api_get(base, token)
    other = (house or {}).get("auctions")
    if isinstance(other, list):
        for a in other:
            qty = a.get("quantity", 1) or 1
            buyout = a.get("buyout") or a.get("unit_price")
            if buyout:
                add(a, buyout // qty, qty)

    if not listings_by_item:
        sys.exit("No auction data came back. Leaving the old prices file in place.")

    now_iso = datetime.now(timezone.utc).isoformat(timespec="minutes")

    # ---- Sales tracking ----
    state = load_state()
    history = state.get("history", {})
    same_snapshot = modified is not None and modified == state.get("modified")
    if state.get("snapshot") and not same_snapshot:
        for item_id in tracked:
            prev = state["snapshot"].get(item_id, {})
            cur = snapshot.get(item_id, {})
            sold, expired = compare_snapshots(prev, cur)
            history.setdefault(item_id, []).append([now_iso, sold, expired])
            history[item_id] = history[item_id][-HISTORY_HOURS:]
    if not same_snapshot:
        state = {"modified": modified, "updated": now_iso, "snapshot": snapshot, "history": history}
        save_state(state)
    else:
        print("Blizzard hasn't published a new snapshot since last run; nothing to update.")
        return

    # ---- Output ----
    items = {item_id: summarize(lst) for item_id, lst in listings_by_item.items()}
    for item_id in tracked:
        readings = history.get(item_id, [])
        if not readings:
            continue
        hours = len(readings)
        entry = items.setdefault(item_id, {"min": None, "p10": None, "qty": 0})
        entry["sold_hr"] = round(sum(r[1] for r in readings) / hours, 1)
        entry["hours"] = hours

    out = {
        "updated": now_iso,
        "snapshot_time": modified,
        "region": REGION,
        "ruleset_id": RULESET_ID,
        "house_id": HOUSE_ID,
        "items": items,
    }
    with open(OUT_FILE, "w") as f:
        json.dump(out, f, separators=(",", ":"))
    print(f"Saved prices for {len(items)} items; sales history for {len(history)} tracked items.")


if __name__ == "__main__":
    main()
