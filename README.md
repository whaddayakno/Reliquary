# Reliquary

Shows what your Warframe relics, prime parts, sets, mods, arcanes and rivens are worth, from what they actually
sell for on warframe.market: which of **your** relics to crack or sell (with the average plat per crack), what a
relic is worth before you buy it, and which prime parts are worth farming.

It also builds trade chat messages, plans relic runs from recruiting chat, rates your relic trades, and tracks your
relics, plat and trades over time.

![Relics: the ones you have, what each is worth and what's inside](docs/relics.png)

![Prime Parts: what every part sells for, its price history and the relics that drop it](docs/prime-parts.png)

![Rivens: every stat graded, with rerolls and each weapon's trash price](docs/rivens.png)

Fan-made; not affiliated with Digital Extremes, warframe.market or AlecaFrame. Reliquary only talks to
warframe.market, Warframe's own site and warframestat.us (drop tables, Varzia, Baro, artwork, open fissures, what's going on in the game), AlecaFrame (if you add a token), GitHub (updates and
the daily price files) and Google Sheets (only when you get the sheet of best riven rolls);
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
4. **Prime Parts**: set *Worth at least* (e.g. 40) and press **Check prices**.

## The pages

Pick one on the left. **Items**, **Market** and **History** have their pages as tabs on top. They all work the same way: *Mine* is what you have and *All* is everything there is, lists show
the prices saved so far. Today's come in by themselves when you open Reliquary (PC), and **Check prices** gets them right now, for every page; it's blue when yours are old. The funnel has the rest of a page's filters. It asks first when that would take over 2 minutes. **Ctrl+F** finds
any item, page or tab, and things like *varzia*, *baro* or *vaulted sets*. The strip at the bottom shows what's going on in Warframe: arbitrations, the fastest open fissures, Tenet and Coda weapons, the weekly vendors, the Circuit, Baro and more.
Click a box for more, the arrow makes it bigger or smaller, × hides it.

| Page | What it's for |
|---|---|
| Today | What's worth doing right now: trades left, listings to fix, which hours the most sells, Baro, Varzia, and what's good to sell |
| Relics | *Mine*: every relic you have, best part, average plat per crack. History (the clock) shows what changed each update. Share your list and compare with a friend's. *All*: what's in any relic and what it's worth, by relic, part or frame |
| Prime Parts | *All*: every prime part worth at least your minimum, and which relics drop it. *Mine*: the ones you have. *Ducanator*: which of your extra parts to turn into ducats, the least plat per ducat first. Click a part for its price graph |
| Sets, Mods, Arcanes, Everything else | Everything else tradable you have, with prices, spares and WTS messages. Sets, mods and arcanes come as a list or as cards; click one for its price graph, or a mod's or arcane's picture for what it does. "Good to sell now" shows the spares whose price is high for them |
| Rivens | Your unveiled rivens: every stat graded F to S, filters by stat and by 2p / 2p1n / 3p / 3p1n, rerolls, and each weapon's trash price, now and before. Any riven opens as a card like the game's. Best rolls rates them and shows what to look for on each weapon. Check a riven… does the same for one someone else is selling, from a screenshot or the stats you type in. It also shows what rolls like it go for, which ones to reroll and how many slots you have left. *Grade my rolls* reads both rolls off your screen while you reroll and says which one is better, with the best rolls for that weapon and similar ones for sale beside them. It says which stat to lock and keeps to a Kuva budget. *Odds & Kuva cost* says how likely a good one is, or the exact roll you want, and what to lock, also step by step for a splice. *Buy one to reroll* finds ones for sale that already have a stat you need. *Roll to sell* shows which weapon's rivens are worth rolling to sell: what good and god rolls go for, and how many rolls they take. Picture… makes one image of the ones you're selling |
| My listings | Your warframe.market listings next to the cheapest seller who's online, how many you own and can still rank up, what sells fast or slow, and what hasn't sold for weeks. As a list or as cards. *Rivens*: your rivens that are up there, next to what rolls like them go for (PC), and which ones you don't have anymore |
| Deals | What people just listed on warframe.market for a lot less than it goes for, with the whisper to copy. Looks once a minute while it's open. *My wanted list*: things you want with the most you'd pay, and you get a notification when someone lists one for that (PC). *Set flips*: sets that sell for more than their parts cost |
| Price trends | *Prices*: are prices up or down, and why (PC). *Varzia*: her relics by plat per Aya, and what to sell before she sells it too. *Past projections*: every projected price, and what it really came to |
| Planner | *Finish sets*: the sets you're closest to, and which of your relics have the missing parts. *What to crack*: your best relics, per era too, and what's in them. *Rank up to sell*: mods and arcanes that sell for more once they're maxed. *Baro*: which spare prime parts to turn into ducats, and what's worth buying from him. *Vosfor*: which spare arcanes to dissolve |
| Post in chat | Builds trade chat messages to copy or post |
| Buyers & prices | Prices what's in a trade, and shows who in trade chat wants what you have |
| Find relic runs | Reads recruiting chat on your screen (or paste hosts' messages) to see which runs you can join, and what people have been running |
| Past trades | Your trades, from Warframe's own log and AlecaFrame, as cards or a table, ranked Bad / OK / Good / Great by the market price on that day. Best sellers shows what brings you the most plat per trade, and Riven sales every riven you sold |
| Stats | Plat, ducats, endo, kuva, credits, aya, vitus essence, relics opened and trades: what you have, and what came in and went out per day. *Profit*: what you sold for minus what you paid, per week and month. *Net worth*: what everything you have is worth over time, and a plat goal |

Relics and Prime Parts also show an **Outlook** (Prime Resurgence end date, a new price
level, or high / falling vs the 30-day average) and mark relics Varzia sells as **Resurgence**.
Sets and Prime Parts also say what a prime may go for in 3 and 6 months, where 5 years of prices say that can be told.

Stats, Relics' History and the lists of what you have need AlecaFrame (step 2). New trades also come without it.

**Help** (bottom left of the app) opens the Quick start. `README.txt` is the full guide for people
who just run the exe.

Running from source instead: a recent Python 3 (standard library only), then double-click `Reliquary.pyw`.

---

## Files

| File | What it is |
|---|---|
| `reliquary_core.py` | Everything that isn't UI: API clients, caching, matching, reports, command-line version |
| `reliquary_gui.py` | The tkinter window |
| `reliquary_cards.py` | Draws mods and rivens as cards that look like the game's |
| `reliquary_rolls.py` | Riven rolls: reads the reroll screen, says which roll is better, works out the odds |
| `reliquary_rewards.py` | The relic reward screen: when it opens, where the names are, which reward to take |
| `reliquary_world.py` | What's going on in Warframe: arbitrations, the Circuit, Baro, day and night... (the strip at the bottom), and where its pictures are |
| `Reliquary.pyw` | Double-click launcher (no console window) |
| `build_exe.bat` | Build `Reliquary.exe` locally |
| `reliquary.ico`, `reliquary.png` | App icon: a shrine with a gem in it (exe, window, taskbar), bundled into the exe |
| `tools/backfill_history.py` | Loads years of price history from relics.run (run it once; it resumes) |
| `tools/daily_prices.py`, `tools/riven_prices.py`, `tools/riven_trades.py` | Make the daily price files, run by `.github/workflows/daily-prices.yml` |
| `tools/make_world.py` | Gets the arbitration schedule, its tiers and the names of places again, into `reliquary_world.py` |
| `tools/make_icon.py`, `tools/icon.svg`, `tools/icon_small.svg` | The icon's drawings, and what makes the .ico and .png from them (needs Pillow and Edge or Chrome; only to change it) |
| `CHANGELOG.md` | Version history |
| `tests/` | pytest suite, including a headless GUI test using a fake tkinter |
| `.github/workflows/build.yml` | Runs the tests on every push; builds and publishes the exe for version tags |

Only the Python standard library is needed to run it. `requirements-dev.txt` is for testing and building.

## Data sources

- **Prices:** warframe.market v2 API (`/items`, `/orders/item/{slug}/top`), top 5 orders from online users.
  Up to 3 requests in flight, but request starts are spaced by `DELAY` (0.35 s) so it never exceeds ~3/second.
- **Deals (PC):** while that page is open, once a minute: one request for everyone's newest orders (`/v2/orders/recent`), and one for each possible deal,
  to compare it with the other sellers and see if it's still up. The wanted list uses the same request, also once a minute, as long as there's something on it.
- **Sells fast or slow (PC):** sales per week next to how many are selling it now, which a job here (`tools/seller_counts.py`) counts once a day.
- **What's going on in Warframe:** the game's own world state (`api.warframe.com`, about 30 KB), every 15 minutes while the strip at the bottom shows, more
  often while something in it just changed, and once a minute while you have fissure notifications on. Its pictures are the game's own too (`content.warframe.com`), each one downloaded once. Day and night, the resets and arbitrations are worked out without it. The arbitration
  schedule and the names of places come with the app, from [browse.wf](https://browse.wf) (MIT), and the tiers are based on the
  [Arbitration Goons](https://arbi.guide)' list, thanks! Which places are faster for a fissure goes by the Vaulted Relic Community's list of the best ones, thanks! and after that by the records on [speedrun.com](https://www.speedrun.com/wf).
- **Tenet and Coda weapons, weekly vendors:** which ones are in is worked out from the clock. Their bonuses, and what Acrithis and Natahgasa sell, are random and not in the world state:
  a job here (`tools/vendor_stock.py`) reads what players report on three pages of the [Warframe Wiki](https://wiki.warframe.com) ([CC BY-NC-SA](https://creativecommons.org/licenses/by-nc-sa/4.0/)), thanks!
  The app downloads the small file that makes, while the box for it shows or you have weapon notifications on.
- **Today's prices in one go (PC):** the last 90 days of every item in `reliquary_daily_prices.db`, filled from a
  small file that a job here makes once a day out of [relics.run](https://relics.run)'s daily figures (or the copy of them
  [WarStonks](https://github.com/Py-xxx/WSHistory) keeps, when relics.run can't be reached). Without it each item is asked for on warframe.market.
- **When the most sells (PC):** a small file that a job here (`tools/hourly_sales.py`) makes once a day from the hourly warframe.market sales that
  [WarStonks](https://github.com/Py-xxx/WSHistory) saves every night, thanks!
- **Riven trash prices (PC):** one small file a day that a job here (`tools/riven_prices.py`) makes from the warframe.market riven
  listings in [LLukas22/wf-riven-data](https://huggingface.co/datasets/LLukas22/wf-riven-data), thanks! That dataset and the
  files made from it, `riven-history.json.gz`, `riven-sales.json.gz` (likely sales, `tools/riven_sales.py`), `riven-hands.json.gz` (which rolls change hands, `tools/riven_hands.py`) and `riven-prices.json` (for versions before 2.47), are
  [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/). What rivens sold for is Digital Extremes' weekly riven file, with the older
  weeks from [CloudeaSoft/warframe-weekly-rivens-archive](https://github.com/CloudeaSoft/warframe-weekly-rivens-archive) (MIT), thanks! `tools/riven_trades.py` keeps all of it, a file per platform
  (`riven-trades-pc.json.gz`...), and Roll to sell uses a small one with the rolled ones (`riven-rolled.json.gz`). What's not in it, and
  "Look up trash price now", uses warframe.market's auction search, 10 a minute as its terms ask. Your own listings come from your profile there.
- **Riven ratings and best rolls:** two sheets made by players, the [community sheet](https://docs.google.com/spreadsheets/d/1OQGKpWXeoPaN0Cy7mTvVZMRcwvZXgIC3EO1AIRAkwDg)
  and [rolls for selling](https://docs.google.com/spreadsheets/d/1zbaeJBuBn44cbVKzJins_E3hTDpnmvOk8heYN-G8yy8). Read when you click
  "Get the sheet of best rolls" or Update, and kept on your PC; nothing of them is in this repository.
- **Riven builds:** the roll files of the [Best in Slots](https://discord.gg/bestinslots) Discord, thanks! You add them yourself, none are in this repository.
- **Pictures:** the catalogue's `thumb` (the item) and `subIcon` (the part type) under
  `warframe.market/static/assets/`, downloaded once into `reliquary_images/`.
- **Price history:** the v1 `/items/{slug}/statistics` 90 days (the same request as the Steady price), saved in
  `reliquary_price_history.db` (SQLite) so it keeps days past 90. Older days: [relics.run](https://relics.run)'s
  daily archive of warframe.market statistics (`/history/price_history_YYYY-MM-DD.json`, PC, from 2021-09-12),
  loaded by `tools/backfill_history.py` (resumes, 2 s between downloads, ~6 GB for all of it). Each file is
  kept gzipped in `reliquary_history_archive/`.
- **Relic contents:** DE's official drop tables via WFCD (`drops.warframestat.us/data/relics.json`), cached for 24 h.
- **Vaulted status:** a relic is vaulted if nothing on DE's drop tables page (`warframe.com/droptables`) drops it. Requiem and Vanguard relics go by warframe.market's flag.
- **Prime Resurgence:** Varzia's stock from the worldstate (`api.warframestat.us/pc/vaultTrader`), matched to
  relics by game path (the catalogue's `gameRef`). Saved for 6 h in `reliquary_resurgence.json`.
- **Learning chat letters** (off by default, Settings): letters are refined only from item links and clock times that
  can't be anything else; unsure lines wait in `reliquary_chat_lines.json` to be checked. Nothing leaves the PC.
- **Buyers & prices:** reads only the screen area you pick, while it's on (Windows.Media.Ocr).
  In chat also a strip right above and under it, for the tabs and the box you type in.
- **Stats history:** AlecaFrame `/api/stats/public?token=` (same public token): `generalDataPoints` with
  plat, credits, endo, ducats, aya, vitus (balances) and relicOpened, trades (per-point counts), about one a day.
  Kuva isn't in there: it comes from AlecaFrame's saved inventory, noted at every sync in `reliquary_my_kuva.json`.
- **Trades:** also from Warframe's log, `%LOCALAPPDATA%\Warframe\EE.log`, read-only (English game; can be turned off in Settings).
  A trade in both counts once. Of the other player only the first 3 letters are kept.
- **Relic rewards:** with "Show prices on the relic reward screen" ticked in Settings (off at first), the same log says when you're in a fissure. There a small spot on
  the screen tells when the rewards are up. Then their names are read, and cards show what they sell for, how many you have of each part of the set, and if you crafted and mastered it. It never clicks or types.
- **Owned relics:** AlecaFrame relic inventory API (`/api/stats/public/getRelicInventory?publicToken=`), a JSON string of base64-encoded binary, decoded in `decode_aleca_relics`.

## Files the app creates (next to the script / exe, git-ignored)

`reliquary_settings.json` (preferences + AlecaFrame token), `reliquary_my_relics.txt`,
`reliquary_price_cache.json`, `reliquary_drop_tables.json`, `reliquary_resurgence.json`, `reliquary_relic_history.json` (Relics' History),
`reliquary_price_history.db` (price graphs), `reliquary_price_weeks.db` (one day a week of every item's price, for Good to sell now and older graphs), `reliquary_daily_prices.db` (today's prices of every item), `reliquary_riven_history.json.gz` (trash prices of every weapon, also past ones), `reliquary_history_archive/` (relics.run days, if you ran the
backfill), `reliquary_images/` (part and relic pictures), `reliquary_stats.json` (Stats and Trades), `reliquary_log_trades.json` (trades from Warframe's log), `reliquary_my_worth.json` (Stats, Worth: a point a day), `reliquary_wanted.json` (your wanted list), `reliquary_my_gone_rivens.json` (stats of rivens you don't have anymore, for Riven sales), `reliquary_my_riven_negs.json` (negatives you called harmless), `reliquary_backups/` (a zip a week of what can't be made again, never the AlecaFrame token), `reliquary_riven_weapons.json` (every weapon's kind of riven, from warframe.market), `Reliquary.log` (errors and tracebacks;
"Open log" in the app), `reliquary_freeze.log` (only while the app is open: where it was when the window stopped responding, goes in `Reliquary.log` from there), `reliquary_chat_lines.json` and `reliquary_chat_font.json` (learning chat letters, if ticked).

The app used to be called "Prime Prices" and used `wfm_*` file names. On first launch,
`migrate_old_files()` renames those to the new names, so nothing is lost.

## Development

```
python -m pip install -r requirements-dev.txt
python -m pytest            # about 1,100 tests, 2 to 3 minutes, no network needed
python reliquary_core.py 40 --mine --all   # command-line version
```
