# Forever Farm Finder

A small site for me and my friends that ranks World of Warcraft: Forever gold farms for a specific character (class, level and professions), using live auction house prices.

## How it works

- **`scripts/fetch_prices.py`** pulls the auction house snapshot for US / Normal / Alliance from Blizzard's Game Data API and saves a price summary for every item to `data/prices.json`.
- **`.github/workflows/update-prices.yml`** runs that script every hour on GitHub Actions. The Blizzard keys are stored as repository secrets, never in the code.
- **`data/farms.json`** is the curated farm list. Only farms marked `"approved": true` are shown by default.
- **`index.html`** is the site, hosted on GitHub Pages. It loads both files and ranks farms by estimated gold per hour:
  items per hour (kills per hour × drop chance) × typical low price × 0.95 (auction house cut).

## Adding or approving farms

Edit `data/farms.json`. Set `"approved": true` on farms you trust, or add a new farm with its items, drop chances and kills per hour.
