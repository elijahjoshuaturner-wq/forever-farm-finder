"""
Pulls the current auction house snapshot for one WoW Forever auction house and saves:

  data/prices.json  - price summary for every item, a sales estimate (sold_hr) for
                      tracked items, and a "usual" price (median of the last 7 days)

It also posts deals to Discord when the DISCORD_WEBHOOK secret is set (settings in data/alerts.json).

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
import statistics
import sys
from datetime import datetime, timedelta, timezone

import requests

REGION = "us"
RULESET_ID = 2       # Normal
HOUSE_ID = 111       # Alliance auction house that matches in-game prices (checked Dec 2, 2026)
HISTORY_HOURS = 72   # how many hourly sales readings to keep per item
PRICE_DAYS = 30      # how many days of daily prices to keep per item
USUAL_DAYS = 7       # "usual price" = median of the last 7 daily prices
USUAL_MIN_READINGS = 12   # hourly readings needed before an item gets a usual price

ROOT = os.path.join(os.path.dirname(__file__), "..")
OUT_FILE = os.path.join(ROOT, "data", "prices.json")
FARMS_FILE = os.path.join(ROOT, "data", "farms.json")
RECIPES_FILE = os.path.join(ROOT, "data", "recipes.json")
VENDOR_FILE = os.path.join(ROOT, "data", "vendor_items.json")
ALERTS_FILE = os.path.join(ROOT, "data", "alerts.json")
STATE_FILE = os.path.join(ROOT, "state", "sales_state.json")
AH_CUT = 0.05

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
        with open(VENDOR_FILE) as f:
            ids |= {str(row[0]) for row in json.load(f)["items"]}
    except (OSError, ValueError, KeyError):
        pass
    try:   # items priced on the More ways tab, like Waylaid Crates
        with open(os.path.join(ROOT, "data", "methods.json")) as f:
            ids |= {str(i[0]) for m in json.load(f)["methods"] for i in m.get("items", [])}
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
    if same_snapshot:
        print("Blizzard hasn't published a new snapshot since last run; nothing to update.")
        return
    state.update({"modified": modified, "updated": now_iso, "snapshot": snapshot, "history": history})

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

    update_price_history(state, items, now_iso[:10])
    try:
        send_alerts(state, items, now_iso)
    except Exception as e:   # alerts must never stop prices from saving
        print(f"Alerts skipped: {e}")
    save_state(state)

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


def update_price_history(state, items, today):
    """Keep each item's hourly prices for today and one median price per earlier day,
    then add a 'usual' price (median of the last USUAL_DAYS days) to every item that has enough readings."""
    prices = state.setdefault("prices", {})
    cutoff = (datetime.fromisoformat(today) - timedelta(days=PRICE_DAYS)).date().isoformat()
    for item_id, entry in items.items():
        rec = prices.setdefault(item_id, {"days": [], "today": [today, []]})
        if rec["today"][0] != today:          # a new day started: close out yesterday
            if rec["today"][1]:
                vals = rec["today"][1]
                rec["days"].append([rec["today"][0], int(statistics.median(vals)), len(vals)])
            rec["days"] = [d for d in rec["days"] if d[0] >= cutoff]
            rec["today"] = [today, []]
        if entry.get("p10"):
            rec["today"][1].append(entry["p10"])
    for item_id, rec in prices.items():
        recent = rec["days"][-(USUAL_DAYS - 1):]
        today_vals = rec["today"][1]
        readings = sum(d[2] for d in recent) + len(today_vals)
        if readings < USUAL_MIN_READINGS:
            continue
        medians = [d[1] for d in recent] + ([int(statistics.median(today_vals))] if today_vals else [])
        entry = items.setdefault(item_id, {"min": None, "p10": None, "qty": 0})
        entry["usual"] = int(statistics.median(medians))
        entry["usual_days"] = len(medians)
    # Drop items that haven't been listed for a month
    for item_id in [k for k, r in prices.items() if not r["days"] and not r["today"][1] and k not in items]:
        del prices[item_id]


def item_names():
    names = {}
    for path, read in (
        (RECIPES_FILE, lambda d: {k: v.get("name") for k, v in d["items"].items()}),
        (FARMS_FILE, lambda d: {str(it["id"]): it.get("name") for f in d["farms"] for it in f.get("items", []) if it.get("id")}),
        (VENDOR_FILE, lambda d: {str(r[0]): r[1] for r in d["items"]}),
    ):
        try:
            with open(path) as f:
                names.update({k: v for k, v in read(json.load(f)).items() if v})
        except (OSError, ValueError, KeyError):
            pass
    return names


def gold(copper):
    g, s = divmod(int(round(copper)) // 100, 100)
    return f"{g}g {s}s" if g else f"{s}s"


def send_alerts(state, items, now_iso):
    """Post new deals to Discord. Needs the DISCORD_WEBHOOK secret; does nothing without it."""
    webhook = os.environ.get("DISCORD_WEBHOOK")
    if not webhook:
        return
    try:
        with open(ALERTS_FILE) as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    names = item_names()
    sent = state.setdefault("alerted", {})
    now = datetime.fromisoformat(now_iso)
    cooldown = timedelta(hours=cfg.get("cooldown_hours", 12))
    for k in [k for k, t in sent.items() if now - datetime.fromisoformat(t) > timedelta(days=3)]:
        del sent[k]

    def fresh(key):
        t = sent.get(key)
        return t is None or now - datetime.fromisoformat(t) > cooldown

    lines = []

    # 1. Watch list: you set the price
    for w in cfg.get("watch", []):
        e = items.get(str(w["id"]))
        if e and e.get("min") and e["min"] <= w["below_gold"] * 10000 and fresh(f"watch:{w['id']}"):
            lines.append((0, f"watch:{w['id']}", f"**{w.get('name') or names.get(str(w['id']), w['id'])}** is listed at {gold(e['min'])} "
                                                 f"(your alert: under {w['below_gold']}g, {e['qty']} listed)"))

    # 2. Vendor flips that are actually selling
    try:
        with open(VENDOR_FILE) as f:
            vendor = json.load(f)["items"]
    except (OSError, ValueError, KeyError):
        vendor = []
    try:
        with open(os.path.join(ROOT, "data", "vendor_stock.json")) as f:
            stock = json.load(f)["items"]
    except (OSError, ValueError, KeyError):
        stock = {}
    min_profit = cfg.get("flip_min_profit_gold", 5) * 10000
    for item_id, name, _q, buy, _v in vendor:
        st = stock.get(str(item_id))
        if st and not st.get("alliance", True):
            continue   # only Horde vendors sell it
        e = items.get(str(item_id))
        if not e or not e.get("p10") or e.get("qty", 0) < cfg.get("flip_min_listed", 3):
            continue
        if (e.get("hours") or 0) < 6 or (e.get("sold_hr") or 0) < cfg.get("flip_min_sold_hr", 0.3):
            continue
        profit = e["p10"] * (1 - AH_CUT) - buy
        if profit >= min_profit and fresh(f"flip:{item_id}"):
            limit = f", vendor stocks {st['stock']} at a time" if st and st.get("stock", -1) > 0 else ""
            dmf = ", Darkmoon Faire only" if st and st.get("dmf") else ""
            lines.append((1, f"flip:{item_id}", f"Vendor flip: **{name}** costs {gold(buy)} from a vendor and sells for about "
                                                f"{gold(e['p10'])} (about {gold(profit)} profit each, ~{e['sold_hr']} sold/hr{limit}{dmf})"))

    # 3. Items selling well under their usual price
    ratio = cfg.get("deal_max_ratio", 0.6)
    min_usual = cfg.get("deal_min_usual_gold", 2) * 10000
    for item_id, e in items.items():
        if item_id not in names or not e.get("usual") or not e.get("p10") or (e.get("usual_days") or 0) < 2 or e.get("qty", 0) < 3:
            continue
        if e["usual"] >= min_usual and e["p10"] <= e["usual"] * ratio and fresh(f"deal:{item_id}"):
            pct = round(100 * (1 - e["p10"] / e["usual"]))
            lines.append((2, f"deal:{item_id}", f"Cheap: **{names[item_id]}** at {gold(e['p10'])}, usually {gold(e['usual'])} "
                                                f"({pct}% under, {e['qty']} listed)"))

    if not lines:
        return
    lines.sort(key=lambda x: x[0])
    lines = lines[: cfg.get("max_per_message", 10)]
    text = "**Forever Farm Finder** (US Normal, Alliance AH)\n" + "\n".join(f"• {t}" for _, _, t in lines)
    text += "\nhttps://elijahjoshuaturner-wq.github.io/forever-farm-finder/"
    resp = requests.post(webhook, json={"content": text[:1990]}, timeout=30)
    if resp.status_code < 300:
        for _, key, _ in lines:
            sent[key] = now_iso
        print(f"Sent {len(lines)} alerts to Discord.")
    else:
        print(f"Discord returned {resp.status_code}: {resp.text[:200]}")


if __name__ == "__main__":
    main()
