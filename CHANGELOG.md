# Changelog

The important changes to Reliquary, newest first. Small fixes and polish aren't listed.

## 2.41 (2026-12-14)
- **Trade watch:** prices the relics the other player puts in a trade, read off your screen with Windows'
  own text recognition, up to 6 at a time, before you accept. A label shows right under each relic's name:
  best part and price, avg per crack, pay up to, outlook. Pick the area once (remembered); it only runs
  while you have it on. The top line adds up the trade: "6 relics · pay up to 28p total · 2 over your min".
  A saved price a day or more old shows its age on the card ("49p · 3d"). Reads every 3 s once the area
  has had no relics for a while, and a slot it can't make out gets a close look less often.
- **AlecaFrame's saved inventory:** turn it on in Settings and Reliquary reads AlecaFrame's lastData.dat on
  this PC whenever it changes (AlecaFrame updates it at loading screens). Relics with refinements go into My
  Relics and History, Vanguard ones too, and Prime Parts gets a Have column. No token needed. New relics the
  market doesn't list yet (Meso V21) get their names from DE's own export.
- **Prime Resurgence:** relics Varzia sells right now show "Resurgence to Jan 7" instead of just vaulted.
- **Outlook column** in Prime Parts, My Relics, Relic Lookup and what's inside a relic: Resurgence, a
  price drop that stuck, or high / falling vs the 30 day avg. Hover for details. Only shows what held up
  when tested on 3 months of price history.
- **New primes** (Kullervo, Rauta, Vitrica): Outlook guesses where the price is going, like "↓ new: ~9p in
  2 wk", with 1 and 2 month guesses on hover. Based on how the last release (Citrine, Steflos, Corufell)
  dropped. Price for these is the last 2 days of sales, since the 7 day avg lags behind.
- **Price drops that stick are priced right:** when a price drops and stays there (lots of primes after
  the Dec 10 update), the price is the one since then, not a 7 day avg still mixing in the old one. Saved
  prices get checked again once to pick this up.
- My Relics: searching a part or frame (octavia) lists every relic you own with it, whatever it's worth,
  and a Matches column shows which part. Export CSV includes it.
- Fixes: Resurgence no longer drops off when the Varzia list can't be fetched. One bad reply from
  warframe.market no longer stops a whole price check. After an update, the old exe is kept for a minute
  in case the new one won't start.

## 2.40 (2026-12-08)
- **My tools opens websites too:** "Add a website…" (a market profile, a wiki page...) - it opens in your
  browser, and can have its own top-bar button like any tool.

## 2.39 (2026-12-08)
- **Traded relics show up right away** in My Relics and Relic Runs, without waiting for AlecaFrame's
  relic list to update at a loading screen. They're never counted twice once it does.
- **Relic Runs reads traces farms:** "MaBriO hosts: @Traces Lith 4b4 Intact 1/4" - any relic of that era counts
  for what you can bring.
- **Less crowded:** what's inside a relic (My Relics) and a run's details (Relic Runs) open with a tick box
  instead of always taking half the screen, and follow whatever you click while open. Narrower columns with
  shorter headings and refinements written Int / Exc / Flaw / Rad, so names have room.

## 2.38 (2026-12-08)
- **A cleaner look:** flat tabs, tables with taller rows and every other row shaded, quieter column headings,
  small ⓘ icons instead of blue Help buttons, a lighter tip line you can hide (×), and Stop / the progress bar
  only while something is running.

## 2.37 (2026-12-07)
- **Prices are checked once a day** - after warframe.market's daily update - instead of every 6 hours: they're
  daily figures, so most re-checks got the same number back. Fewer waits during the day.
- **Prime Parts: "× min" instead of colours** - each price compared with your minimum (2.0× = twice it), and
  parts worth 2× your minimum or more are bold.
- Fixed: after "Update now", the new version could fail to start ("Failed to load Python DLL").

## 2.36 (2026-12-07)
- **Updates in the app:** when a new version is out, a window shows what's new - Update now downloads it and
  restarts Reliquary on the new version (no browser). Later, or Skip this version.

## 2.35 (2026-12-07)
- **VRC traces farms:** Host in VRC… can host a traces farm for an era ("@relicbot Traces Axi"). There's also a
  Host in VRC… button on My Relics - with no relic selected it opens on Traces farm.

## 2.34 (2026-12-07)
- **Host in VRC:** right-click relics in My Relics, Relic Lookup or Compare > Host in VRC… to copy a
  RelicBot host message for Vaulted Relic Community's #recruitment - method, refinement, squad size,
  Steel Path / Railjack. Select several relics to host them all in one message.

## 2.33 (2026-12-07)
- **History moved into My Relics:** the History… button opens it in its own window, so there's one tab fewer.

## 2.32 (2026-12-07)
- **Send to Trade Chat uses the matching list:** parts go to "Prime parts" and relics to "Relics with a part
  worth", with the minimum set to match and anything you weren't looking at left out.

## 2.31 (2026-12-07)
- **Auto-post keys can be changed** in ⚙ Settings - e.g. Ctrl+F9 instead of F9 if it clashes with your other
  AutoHotkey scripts.

## 2.30 (2026-12-07)
- **Right-click any list of parts or relics** to copy one, copy everything shown (names or chat links), or send
  it all to Trade Chat as ready-to-post messages - e.g. every part worth 30p+, for a DM.

## 2.29 (2026-12-07)
- **My tools > Organize…:** put your tools in order, rename them, and give any of them its own button in the
  top bar.
- **Auto-post: F9 sends straight away** (no 2-minute wait); F8 is gone. F10 still waits between messages.
- **Trades: "Relic trades" only counts trades where you got just relics** - one where you also got parts or
  mods is under "All trades". What you gave (plat, plus extras like an Ayatan) doesn't matter.

## 2.28 (2026-12-07)
- **First public release.** Prime part and relic prices from warframe.market, your relics and what they're
  worth, relic lookup, history, stats, trades, trade chat lists and relic runs - see the README for what
  each tab does.
