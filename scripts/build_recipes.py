"""
Builds data/recipes.json from data/recipes_raw.json.

recipes_raw.json was collected from Wowhead's WoW Forever database (Dec 2, 2026): every crafting
recipe with its required skill, skill-up colors, crafted item, and materials, plus vendor prices
for materials that vendors sell.

This script adds item names and vendor sell prices from Blizzard's API, then writes a compact
file the website loads for the Crafting tab.

Run it from GitHub Actions ("Build recipes" workflow) whenever recipes_raw.json changes.
"""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests

REGION = "us"
HOST = f"https://{REGION}.api.blizzard.com"
NAMESPACE = f"static-forever-{REGION}"
ROOT = os.path.join(os.path.dirname(__file__), "..")
RAW_FILE = os.path.join(ROOT, "data", "recipes_raw.json")
OUT_FILE = os.path.join(ROOT, "data", "recipes.json")


def get_token():
    cid, secret = os.environ.get("BLIZZARD_CLIENT_ID"), os.environ.get("BLIZZARD_CLIENT_SECRET")
    if not cid or not secret:
        sys.exit("Missing BLIZZARD_CLIENT_ID or BLIZZARD_CLIENT_SECRET.")
    r = requests.post("https://oauth.battle.net/token", data={"grant_type": "client_credentials"},
                      auth=(cid, secret), timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


def fetch_item(session, token, item_id):
    for attempt in range(3):
        try:
            r = session.get(f"{HOST}/data/wow/item/{item_id}",
                            params={"namespace": NAMESPACE, "locale": "en_US"},
                            headers={"Authorization": f"Bearer {token}"}, timeout=30)
            if r.status_code == 200:
                j = r.json()
                return item_id, {"name": j.get("name"), "sell": j.get("sell_price") or 0,
                                 "quality": (j.get("quality") or {}).get("type")}
            if r.status_code == 404:
                return item_id, None
            if r.status_code == 429:
                time.sleep(2 + attempt * 2)
                continue
        except requests.RequestException:
            time.sleep(1)
    return item_id, None


def main():
    with open(RAW_FILE) as f:
        raw = json.load(f)
    fields = raw["fields"]
    rows = [dict(zip(fields, r)) for r in raw["recipes"]]
    vendor = {int(k): v for k, v in raw.get("vendor_prices", {}).items()}

    item_ids = set()
    for r in rows:
        item_ids.add(r["creates_item"])
        for rid, _ in r["reagents"]:
            item_ids.add(rid)
    print(f"{len(rows)} recipes, {len(item_ids)} unique items")

    token = get_token()
    session = requests.Session()
    items = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for item_id, info in pool.map(lambda i: fetch_item(session, token, i), sorted(item_ids)):
            if info:
                items[item_id] = info
    print(f"Got names for {len(items)} of {len(item_ids)} items from Blizzard")

    recipes = []
    for r in rows:
        out_id = r["creates_item"]
        recipes.append({
            "prof": r["profession"],
            "spell": r["spell_id"],
            "name": r["name"],
            "skill": r["learned_at"] or 0,
            "colors": r["skill_colors"],
            "out": out_id,
            "qty": round(((r["creates_min"] or 1) + (r["creates_max"] or r["creates_min"] or 1)) / 2, 2),
            "mats": r["reagents"],
            "source": r.get("source") or [],
        })

    out_items = {}
    for item_id in item_ids:
        info = items.get(item_id, {})
        out_items[str(item_id)] = {
            "name": info.get("name") or f"Item {item_id}",
            "vendor_buy": vendor.get(item_id),
            "vendor_sell": info.get("sell", 0),
            "quality": info.get("quality"),
        }

    with open(OUT_FILE, "w") as f:
        json.dump({"source": raw.get("source"), "recipes": recipes, "items": out_items}, f,
                  separators=(",", ":"), ensure_ascii=False)
    print(f"Wrote {OUT_FILE}: {len(recipes)} recipes, {len(out_items)} items")


if __name__ == "__main__":
    main()
