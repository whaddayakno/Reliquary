# Reliquary

Finds Warframe prime parts worth at least X platinum on warframe.market, shows which relics drop them,
and checks which of **your** relics (typed in, or pulled from AlecaFrame) contain them, including the
average plat per crack.

It also tracks your relic history, plat and trades over time, rates relic trades, builds trade chat
messages (with an optional auto-poster), plans relic runs from recruiting chat, and compares relic lists
with friends.

![Prime Parts: parts worth your minimum and the relics that drop them](docs/screenshot.png)

![Relic Lookup: every part in a relic, with chances and prices](docs/lookup.png)

Fan-made; not affiliated with Digital Extremes, warframe.market or AlecaFrame. Reliquary only talks to
warframe.market, the official drop tables, AlecaFrame (if you add a token) and GitHub (update check);
your token and data stay on your PC.

## Getting started

1. Download `Reliquary.exe` from the [latest release](../../releases/latest), put it in its own folder
   and double-click it. If Windows says "Windows protected your PC": **More info → Run anyway**
   (the exe isn't signed).
2. **Prime Parts**: type a minimum price (e.g. 40) and press **Find parts**. The first search takes a
   few minutes; later ones are quick.
3. **My Relics** (AlecaFrame users): in AlecaFrame, Stats tab → Create Public Link → tick *relics* →
   Generate token. Paste it in Reliquary's ⚙ Settings, then press **Get from AlecaFrame**.
4. **Relic Lookup**: type a relic code (e.g. A1) to see its parts and what a crack is worth.

## The tabs

| Tab | What it's for |
|---|---|
| Prime Parts | Every prime part worth at least your minimum, and which relics drop it |
| My Relics | Every relic you own: best part, average plat per crack. History… shows what changed each update. Share your list and compare with a friend's |
| Relic Lookup | What's in any relic and what it's worth - search by relic, part or frame |
| Stats | Plat, ducats, endo, credits, aya and vitus essence over time |
| Trades | Every trade AlecaFrame recorded, relic buys rated Bad / OK / Good / Great |
| Trade Chat | Builds trade chat messages to copy into the game, with an optional auto-poster |
| Relic Runs | Paste hosts' messages from recruiting chat to see which runs you can join |
| Trade watch (top bar) | Prices the relics someone puts in a trade with you, read off the screen with Windows' own OCR |

Prime Parts, My Relics and Relic Lookup also show an **Outlook** (Prime Resurgence end date, a new price
level, or high / falling vs the 30-day average) and mark relics Varzia sells as **Resurgence**.

Stats, Trades and My Relics' History need AlecaFrame (step 3).

**Quick start** (top right of the app) explains every tab. `README.txt` is the full guide for people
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
| `tools/make_icon.py` | Draws the icon (needs Pillow + numpy; only to change it) |
| `CHANGELOG.md` | Version history |
| `tests/` | pytest suite, including a headless GUI test using a fake tkinter |
| `.github/workflows/build.yml` | Runs the tests on every push; builds and publishes the exe for version tags |

Only the Python standard library is needed to run it. `requirements-dev.txt` is for testing and building.

## Data sources

- **Prices:** warframe.market v2 API (`/items`, `/orders/item/{slug}/top`), top 5 orders from online users.
  Up to 3 requests in flight, but request starts are spaced by `DELAY` (0.35 s) so it never exceeds ~3/second.
- **Relic contents:** DE's official drop tables via WFCD (`drops.warframestat.us/data/relics.json`), cached for 24 h.
- **Vaulted status:** warframe.market's item catalogue (`vaulted` flag on relic items).
- **Prime Resurgence:** Varzia's stock from the worldstate (`api.warframestat.us/pc/vaultTrader`), matched to
  relics by game path (the catalogue's `gameRef`). Saved for 6 h in `reliquary_resurgence.json`.
- **Trade watch:** Windows.Media.Ocr through a PowerShell helper (`-EncodedCommand`, no script file), reading
  only the screen area the user picked, while it's on.
- **Stats history:** AlecaFrame `/api/stats/public?token=` (same public token): `generalDataPoints` with
  plat, credits, endo, ducats, aya, vitus (balances) and relicOpened, trades (per-point counts), about one a day.
- **Owned relics:** AlecaFrame relic inventory API (`/api/stats/public/getRelicInventory?publicToken=`), a JSON string of base64-encoded binary, decoded in `decode_aleca_relics`.

## Files the app creates (next to the script / exe, git-ignored)

`reliquary_settings.json` (preferences + AlecaFrame token), `reliquary_my_relics.txt`,
`reliquary_price_cache.json`, `reliquary_drop_tables.json`, `reliquary_resurgence.json`, `reliquary_relic_history.json` (History tab), `reliquary_stats.json` (Stats and Trades tabs), `Reliquary.log` (errors and tracebacks;
"Open log" in the app).

The app used to be called "Prime Prices" and used `wfm_*` file names. On first launch,
`migrate_old_files()` renames those to the new names, so nothing is lost.

## Development

```
python -m pip install -r requirements-dev.txt
python -m pytest            # ~180 tests, a few seconds, no network needed
python reliquary_core.py 40 --mine --all   # command-line version
```
