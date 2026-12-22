# Reliquary

Shows what your Warframe relics, prime parts, sets, mods, arcanes and rivens are worth, from what they actually
sell for on warframe.market: which of **your** relics to crack or sell (with the average plat per crack), what a
relic is worth before you buy it, and which prime parts are worth farming.

It also reads a trade off your screen and prices the relics in it, finds people in trade chat who want something
you have, builds trade chat messages (with an optional auto-poster), plans relic runs from recruiting chat, rates
your relic trades, and tracks your relics, plat and trades over time.

![Relics: the ones you have, what each is worth and what's inside](docs/relics.png)

![Prime Parts: what every part sells for, its price history and the relics that drop it](docs/prime-parts.png)

![Rivens: every stat graded, with rerolls and each weapon's trash price](docs/rivens.png)

Fan-made; not affiliated with Digital Extremes, warframe.market or AlecaFrame. Reliquary only talks to
warframe.market, the official drop tables, AlecaFrame (if you add a token) and GitHub (update check);
your token and data stay on your PC.

## Getting started

1. Download `Reliquary.exe` from the [latest release](../../releases/latest), put it in its own folder
   and double-click it. If Windows says "Windows protected your PC": **More info → Run anyway**
   (the exe isn't signed).
2. **AlecaFrame users**: in **Settings**, tick *Read AlecaFrame's saved inventory* (relics, parts, mods, arcanes,
   rivens), and for your trades and stats paste your public token (AlecaFrame, Stats tab → Create Public Link → tick
   *relics* → Generate token). Then press **Sync AlecaFrame**.
3. **Relics**, *Mine*: press **Check prices** to see what yours are worth. *All*: type a relic code (e.g. A1) to see
   its parts and what a crack is worth before you buy it.
4. **Prime Parts**: set *Worth at least* (e.g. 40) and press **Check prices**. The first time takes a few minutes;
   later ones are quick.

## The pages

Pick one on the left. They all work the same way: *Mine* is what you have and *All* is everything there is, lists show
the prices saved so far, and **Check prices** gets today's.

| Page | What it's for |
|---|---|
| Relics | *Mine*: every relic you have, best part, average plat per crack. History… shows what changed each update. Share your list and compare with a friend's. *All*: what's in any relic and what it's worth, by relic, part or frame |
| Prime Parts | *All*: every prime part worth at least your minimum, and which relics drop it. Click one for its price graph. *Mine*: the ones you have |
| Sets, Mods, Arcanes, Misc | Everything else tradable you have, with prices, spares and WTS messages |
| Rivens | Your unveiled rivens: every stat graded F to S, filters by stat and by 2p / 2p1n / 3p / 3p1n, rerolls, and each weapon's trash price. Picture… makes one image of the ones you're selling |
| Trade Chat | Builds trade chat messages to copy into the game, with an optional auto-poster |
| Trade Watch | Prices the relics someone puts in a trade with you, read off the screen with Windows' own OCR, or finds people in trade chat buying something you have |
| Relic Runs | Paste hosts' messages from recruiting chat to see which runs you can join |
| Trades | Every trade AlecaFrame recorded, relic buys rated Bad / OK / Good / Great |
| Stats | Plat, ducats, endo, credits, aya and vitus essence over time |

Relics and Prime Parts also show an **Outlook** (Prime Resurgence end date, a new price
level, or high / falling vs the 30-day average) and mark relics Varzia sells as **Resurgence**.

Trades, Stats, Relics' History and the lists of what you have need AlecaFrame (step 2).

**Help** (bottom left of the app) opens the Quick start. `README.txt` is the full guide for people
who just run the exe.

Running from source instead: a recent Python 3 (standard library only), then double-click `Reliquary.pyw`.

---

## Files

| File | What it is |
|---|---|
| `reliquary_core.py` | Everything that isn't UI: API clients, caching, matching, reports, command-line version |
| `reliquary_gui.py` | The tkinter window |
| `Reliquary.pyw` | Double-click launcher (no console window) |
| `build_exe.bat` | Build `Reliquary.exe` locally |
| `reliquary.ico`, `reliquary.png` | App icon: glowing orb (exe, window, taskbar), bundled into the exe |
| `tools/backfill_history.py` | Loads years of price history from relics.run (run it once; it resumes) |
| `tools/make_icon.py` | Draws the icon (needs Pillow + numpy; only to change it) |
| `CHANGELOG.md` | Version history |
| `tests/` | pytest suite, including a headless GUI test using a fake tkinter |
| `.github/workflows/build.yml` | Runs the tests on every push; builds and publishes the exe for version tags |

Only the Python standard library is needed to run it. `requirements-dev.txt` is for testing and building.

## Data sources

- **Prices:** warframe.market v2 API (`/items`, `/orders/item/{slug}/top`), top 5 orders from online users.
  Up to 3 requests in flight, but request starts are spaced by `DELAY` (0.35 s) so it never exceeds ~3/second.
- **Pictures:** the catalogue's `thumb` (the item) and `subIcon` (the part type) under
  `warframe.market/static/assets/`, downloaded once into `reliquary_images/`.
- **Price history:** the v1 `/items/{slug}/statistics` 90 days (the same request as the Steady price), saved in
  `reliquary_price_history.db` (SQLite) so it keeps days past 90. Older days: [relics.run](https://relics.run)'s
  daily archive of warframe.market statistics (`/history/price_history_YYYY-MM-DD.json`, PC, from 2021-09-12),
  loaded by `tools/backfill_history.py` (resumes, 2 s between downloads, ~6 GB for all of it). Each file is
  kept gzipped in `reliquary_history_archive/`.
- **Relic contents:** DE's official drop tables via WFCD (`drops.warframestat.us/data/relics.json`), cached for 24 h.
- **Vaulted status:** warframe.market's item catalogue (`vaulted` flag on relic items).
- **Prime Resurgence:** Varzia's stock from the worldstate (`api.warframestat.us/pc/vaultTrader`), matched to
  relics by game path (the catalogue's `gameRef`). Saved for 6 h in `reliquary_resurgence.json`.
- **Trade Watch:** Windows.Media.Ocr through a PowerShell helper (`-EncodedCommand`, no script file), reading
  only the screen area the user picked, while it's on.
- **Stats history:** AlecaFrame `/api/stats/public?token=` (same public token): `generalDataPoints` with
  plat, credits, endo, ducats, aya, vitus (balances) and relicOpened, trades (per-point counts), about one a day.
- **Owned relics:** AlecaFrame relic inventory API (`/api/stats/public/getRelicInventory?publicToken=`), a JSON string of base64-encoded binary, decoded in `decode_aleca_relics`.

## Files the app creates (next to the script / exe, git-ignored)

`reliquary_settings.json` (preferences + AlecaFrame token), `reliquary_my_relics.txt`,
`reliquary_price_cache.json`, `reliquary_drop_tables.json`, `reliquary_resurgence.json`, `reliquary_relic_history.json` (Relics' History),
`reliquary_price_history.db` (price graphs), `reliquary_history_archive/` (relics.run days, if you ran the
backfill), `reliquary_images/` (part and relic pictures), `reliquary_stats.json` (Stats and Trades), `Reliquary.log` (errors and tracebacks;
"Open log" in the app).

The app used to be called "Prime Prices" and used `wfm_*` file names. On first launch,
`migrate_old_files()` renames those to the new names, so nothing is lost.

## Development

```
python -m pip install -r requirements-dev.txt
python -m pytest            # ~180 tests, a few seconds, no network needed
python reliquary_core.py 40 --mine --all   # command-line version
```
