# Changelog

The important changes to Reliquary, newest first. Small fixes and polish aren't listed.
The version shown bottom-right in the app is `__version__` in `reliquary_core.py`.

## 2.28 (2026-12-07)
- **Relic Runs reads in-game recruiting chat:** "H [Axi A10 Relic] rad 3/4" (hosting) and "LF [Axi C11 Relic] int"
  (looking for a squad); no squad size = 1/4.
- **Update notices:** when a new version is out, "⬆ Version X available" shows bottom right - click it
  to download.
- **Compare relics with a friend** (My Relics): "Share my relics…" saves your list to send them; "Compare with
  a friend…" opens theirs and shows the relics you both have - how many each of you has at each refinement,
  the best part and the average per crack - so you know what you can run together.

## 2.27 (2026-12-07)
- **No more waiting on the first search of the day:** Prime Parts and My Relics show your saved prices
  straight away and update as the live ones come in (Relic Lookup and Relic Runs already did).
- Prime Parts: the search box also finds parts under "Worth at least" (greyed, at their last price) - type
  "hildryn" to see all its parts.
- **My tools** (top bar, optional): start your own programs and scripts - AutoHotkey scripts, tools - from
  Reliquary.

## 2.26 (2026-12-05)
- **Auto-post shows the last message it sent** - under the Messages list in Trade Chat (bold in the list),
  and in game with F7 - so you know what someone is answering.

## 2.25 (2026-12-04)
- **Relic Runs takes lists of Primes:** paste "Vaub, Limbo, Nek, Chroma, Oberon, Garuda, Khora, Boar & Vectis" (short
  names work) to see every relic with their parts - 65+ or 100 ducat parts for ducat runs - with the ducats,
  drop chance, and how many of each relic you own.
- **Mixed host messages:** "Neo H5, Hydroid 4b4r" - several relics per message, Primes (a run for each relic with
  their parts), and 4b4r / 2b2f shorthand for the refinement.
- ' / ' splits a host message into parts with their own method ("Lith S17 4b4r / Neo S19 2b2f"), and a Prime
  written next to a relic ("Nidus/Saryn Lith S17") is read as a label instead of a run.
- "2b2f/r" = Flawless or Radiant: relics at either count, and "|" splits a message like " / " does.
- Click a run to see everything in its relic: rarity, chances, price and ducats (beside the relics
  that share its best part).
- A run you don't have enough relics for (every cycle, even after refining) shows grey as "Not enough",
  with the runs you can't do - and "Hide runs I can't do" hides it.

## 2.24 (2026-12-04)
- **Relic Runs tab:** paste hosts' messages from recruiting chat ("Mira hosts: Axi N14 4b4 Flawless (20+ Cycles)
  2/4") to see which runs you have relics for - ready, or refine first (with the void traces it takes) - with
  each relic's most valuable part, its price and the average per crack at the run's refinement.
- Relic Runs: **Missions** column (4b4 = 1 a cycle, 2b2 = 2, 1b1 = 4) and **Best part also in** - click a run to
  see every other relic with its most valuable part, how many you own and the drop chances.

## 2.23 (2026-12-04)
- **Trade Chat lists remember their own texts:** Start / Between / End, order and Add prices are kept per list
  (Relics, Prime parts, My rivens...), also after a restart.
- **Fill last message:** when a list needs several messages, the last one is topped up from the start of the
  list - 6 rivens: 1-5, then 6 + 1-4 - so every post is full. On by default.
- Trade Chat links for blueprints match the game: [Vauban Prime Systems] for components, [Octavia Prime] BP
  for main blueprints (they can't be linked).
- My Relics shows only relics with a part worth your minimum by default (untick to see all).

## 2.22 (2026-12-03)
- **Steady price only:** the price-type choice is gone - every tab uses the Steady price.
- **Prime Parts columns:** Trend (price now vs two weeks ago), Sold / week (popularity), Relics owned
  (your relics that drop the part). Typical / Lowest sell / Top buy and Farmable relics removed.
- Settings: one "reuse saved prices" setting instead of three.
- Trade Chat: "Leave out" works for items shown with a count or rank (Gyre Prime Set x5), and several rows
  can be left out at once (Ctrl / Shift + click, Ctrl+A, Delete).
- **Patch notes in the app:** click the version number (bottom right).
- **Auto-post in the background:** Warframe no longer has to stay in front for F10 - it's brought forward
  for each message and your window comes back, so AlecaFrame's Discord alerts still reach you.

## 2.21 (2026-12-03)
- **Trades grouped by person:** several trades with the same player within 30 minutes are one row - relics
  added up (Axi C11 x12), paid per relic and Best part averaged over all of them, one Deal grade. New
  "With" column; ▸ opens the single trades. Names fill in at the next AlecaFrame sync.

## 2.20 (2026-12-03)
- **Faster searches:** Steady prices are reused for 6 hours (Settings) - they're a 7-day average, so
  re-checking them every half hour mostly got the same numbers back.
- **Set price check removed:** parts are no longer capped at their set's price (↓). With Steady prices
  it wasn't needed, and it cost about a quarter of every search.

## 2.19 (2026-12-02)
- **Deal ratings retuned for Steady prices:** best part 14p or less = Bad, 24p+ = Good, 33p+ = Great
  (per 3p paid). Pay up to follows.
- **Deal and Pay up to count the rest of the relic:** mostly the best part, a third how its average per
  crack compares with a typical relic - two good parts or a good common rate higher, one good part and
  junk a bit lower. Calibrated so Pay up to doesn't go up overall.
- **Mixed relic trades rated fairly:** the Deal uses each relic's best part averaged by count, so one
  good relic among five weak ones no longer rates like six good ones.
- **Top bar fits smaller windows:** Export CSV moved to the bottom bar, the theme switch to ⚙ Settings.

## 2.18 (2026-12-02)
- **Trade Chat: My items for sale** - everything else you sell on warframe.market (sets, parts, mods, arcanes),
  as `WTS [Volt Prime] 75p [Galvanized Hell] R10 65p`. Show only sets, parts or mods & arcanes, and only
  Warframes, Weapons or Companions.
- **Auto-post: F8** turns the 2-minute wait between messages off, so F9 can send your whole list in a DM.
- **Between** box in Trade Chat: choose what goes between items (e.g. `|`), for every list.

## 2.17 (2026-12-02)
- **Steady price is now the main price:** what an item has actually been selling for (warframe.market's
  7-day average of completed sales), like AlecaFrame. One odd listing or a short spike no longer moves it.
  The live prices are still in the price dropdown.

## 2.16 (2026-12-02)
- **Parts can't be worth more than their set:** a part listed near its whole set's price is capped at the set's
  price minus its cheaper parts (shown with ↓).
- **Typical sell price ignores sellers asking far more than the cheapest**, so one high listing can't make a
  part look valuable.

## 2.15 (2026-12-02)
- **Trade Chat: Custom messages** - your own messages, one per line.
- Riven lists put at most **5 rivens per message** (trade chat's limit).
- Closing Reliquary closes the auto-post script too.

## 2.14 (2026-12-02)
- **Trade Chat: ⚡ Auto-post** with AutoHotkey v2. F9 sends the next message, F10 posts automatically about
  every 2 minutes (at your own risk under Warframe's rules).
- Message length is counted like the game does: every `[link]` costs 6 extra characters.

## 2.12 - 2.13 (2026-12-02)
- **Trade Chat: My rivens for sale** - your warframe.market rivens as `WTS [Sobek Cronican] 500p | ...`,
  ordered by price, name or weapon type.

## 2.11 (2026-12-02)
- Trade Chat lists put **common items first** (most sellers on warframe.market) and rare ones last.

## 2.10 (2026-12-02)
- **Relic Lookup searches as you type.**

## 2.9 (2026-12-02)
- **Easier for new players:** a blue main button that flashes when a new search is needed, a how-to line on
  every tab, ⓘ Help chips and a Quick start window.

## 2.8 (2026-12-02)
- **Trade Chat tab:** ready-to-paste WTB lists of relics, sets or parts worth X+ (e.g. every vaulted
  Warframe set), split into messages that fit chat.

## 2.7 (2026-12-02)
- **History says what happened:** each change is labelled Traded, Reward, Cracked or Refined.

## 2.4 - 2.6 (2026-12-02)
- **Trades tab:** every trade AlecaFrame recorded, with a Bad / OK / Good / Great rating for relic buys and
  what's inside each relic.
- **Relic Lookup: Pay up to** - the most to pay per relic and still get a good deal.

## 2.3 (2026-12-01)
- My Relics shows **refinements** (Int / Exc / Fla / Rad) with a refinement filter.
- **Ducats** in every list of a relic's parts.

## 2.1 - 2.2 (2026-12-01)
- **Stats tab:** your Platinum, Ducats and more over time from AlecaFrame, with your trade list and automatic
  sync.

## 2.0 (2026-12-01)
- **My Relics lists every relic you own** with its best part and average plat per crack.
- **Search by part or frame name** (e.g. `chroma`).
- Prime Parts rows are coloured by price.

## 1.9 (2026-12-01)
- **History tab:** what changed in your relics each time they're loaded.

## 1.6 - 1.8 (2026-12-01)
- Renamed from Prime Prices to **Reliquary**, with its own icon.
- Relic Lookup shows results instantly; price checks are about twice as fast.

## 1.5 (2026-12-01)
- Prices from fewer than 3 sellers are marked **\*** and re-checked on every search.

## 1.4 (2026-12-01)
- **Relic Lookup tab.**

## 1.3 (2026-12-01)
- **Average plat per crack** (Intact and Radiant), and a log file for troubleshooting.

## 1.2 (2026-12-01)
- **The app window**, My Relics with AlecaFrame import, Settings, dark mode and `Reliquary.exe`.

## 1.1 (2026-12-01)
- Saved prices, so later searches are much faster.

## 1.0 (2026-12-01)
- First version: a command-line list of prime parts worth at least X plat.
