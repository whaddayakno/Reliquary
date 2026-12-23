# Changelog

The important changes to Reliquary, newest first. Small fixes and polish aren't listed.

## 2.46 (2026-12-23)
- **Rivens, trash prices in a second** (PC): every weapon's comes in one small file, made once a day, instead of one weapon every
  6 seconds. It's yesterday's usual lowest price. Right-click > Look up trash price now asks warframe.market for the ones you
  select. What you list your own at still comes straight from your profile. The listings are collected by LLukas22/wf-riven-data
  (CC BY-NC-SA 4.0). Joke prices, like 1p for a Torid, don't count.
- **Trade Watch ranks riven buyers:** an offer for a riven you don't list is Bad under 75% of the weapon's trash price, OK from
  there, Good from the trash price and Great from 25% over it. Lowballs hides the far too low ones.
- **Trade Watch is a page now,** like the others. Tick In its own window to take it out, e.g. for a second screen; that's
  remembered. Simpler too: what you set once is under Options, so the list gets the room.
- **Trade Watch, Buyers:** click a line and what they wrote opens right under it, with the whisper you'd send.
- **Trade Watch clears old buyers:** every line goes 5 minutes after it was posted, also for buyers you already answered. Only
  buyers on your F9 list stay until they had their whisper.
- **Fixed: names with I and l** (capital i, small L) in Trade Watch: they look almost the same in chat, and one could be read as the
  other, so the whisper went to the wrong name. They're told apart by their height now.
- **Fixed: "6 40p" in Trade Watch** was read as 640p. It's 40p for all six now, like "6x40p".
- **Fixed: messages that never got into chat** when chat was open without its text box selected. The box is clicked first now, and
  a message that didn't get in no longer counts as sent.
- **Trade Chat, prices off in Custom messages:** what you send there from Sets, Mods, Arcanes, Rivens or Misc has an Add prices
  tick now. Untick it for the names only, which needs fewer messages; tick it to put the prices back. Right-click on those pages
  also has "Send ... no prices".
- **Trade Chat, short relic names:** tick Short names to write relics as Lith C3,C4,C8 Meso C4,K4. Many more fit in one message,
  but they aren't links in game.
- **Stats has a new look:** every stat has its own box with what you have, the change and a small graph. Click one to see it
  big. Amount shows what you had over time, Gained / used what came in and went out per day. The period, best day, average
  per day and the same number of days before are above the graph, and the page opens the way you left it.
- **Stats, where your plat came from:** Platinum has Where from: sets, prime parts, mods, arcanes, rivens, relics and Ayatans,
  and the same for what you spent. An Ayatan you throw in with something else counts as a present, not as sold. The ranks
  of your sales on Trades don't count it either.
- **Trades, Best sellers** (top right): what brings you the most plat per trade, how often it sells, how many you have now and what's
  worth listing first. + adds it to your Trade Chat message.
- **Stats, trades left today:** how many of your daily trades are left and when you get new ones.
- **Stats, Week:** one week at a glance, from Monday's reset: plat earned and spent per day, what it came from, your biggest
  sales, and everything next to the week before. ◀ goes back to older weeks.
- **Fixed: Stats counted relics opened and trades many times over.** AlecaFrame's number is the day's total so far, and every
  sync of that day was added up.
- **My tools stand out:** they have their own group in the list on the left, each with its program's own
  icon. Right-click one to choose another icon. What you add shows there straight away; Add / organize, under them, has the rest.

## 2.45 (2026-12-23)
- **Checking prices takes seconds instead of minutes** (PC): all of today's prices come in one file, made once a day from
  relics.run's daily figures. Rivens are still looked up one by one, 10 weapons a minute as warframe.market asks, in the
  background. Their prices are kept for 12 hours instead of 2.
- **Trades has a new look:** every trade is a card with what it went for and its rank, under the day it was on. Click one
  to see what it's compared with, everything in it, and what's inside its relics. At the top: plat earned and spent, and
  how many trades were Great, Good, OK or Bad. Sort by plat, best or worst deals. The old table is still there: Table,
  top right.
- **Asks before a long price check:** when Check prices would take over 2 minutes, a window says how long and lets you
  decide. On Mods, Arcanes, Sets, Misc and your Prime Parts it then checks what's worth your minimum or has no price yet
  first. Lists stay usable while prices are checked.
- **Worth ... under:** next to Worth at least you can set a maximum, e.g. everything under 15p.
- **Worth at least works the same on every page:** a number, or empty for everything. The tick box is gone.
- **Easier to read tables:** some space between a number and the name beside it, and in a wide window the columns stay
  close together. Dates look the same everywhere (Dec 21). In the Trades table only the rank has a color.
- **Mods and Arcanes start sorted by Worth,** what yours sell for, instead of the price of a maxed one.
- **Sets:** Sell as stays empty for a set you have no parts of. **Rivens:** the negative always fits.
- **OK trades have no color anymore,** so only good and bad ones stand out. A trade that's only off by rounding says
  "At market".
- **The status line says what's being checked:** "Mods: checking 20 of 34", also when you're on another page.
- **Empty pages have a button to Settings** when something needs to be turned on there.
- **Trade Chat:** Copy next is blue, Leave out is now Leave out selected, and messages say bp and r10 in lowercase.
- **Fixed: a mod in one of your builds could count as a spare one.** Reliquary took your best copy for the one you use, and
  missed unranked mods and the ones on exalted weapons.
- **Fixed: Worth at least did nothing while prices were being checked.**
- **Fixed: an error when saving Settings** after Trade Watch or the relic history had been closed.
- **Fixed: on some PCs the check for updates failed without saying so,** now and then or most of the time. If it can't check
  now, it says so at the bottom.
- **Trade Watch:** Send answers a buyer with one click and brings you back; without "Send right away" it's Add, for the F9
  list as before. Things worth 50p or more are purple, and Lowballs hides offers 25% or more under market price. Whispers
  offer everything they want that you have.
- **Trade Watch reads better:** "6x40p" is 40p for all six, "15p each" counts for everything before it, and parts written
  another way ("blue print", "neur", "helmet") aren't taken for the set. Fewer mix-ups
  with relics that have an I or G in the name.
  You have says the rank ("1 R0", "1 max"), and a maxed mod or arcane gets the maxed price. It's always in screenshots now.

## 2.44 (2026-12-22)
- **Trades ranks every trade:** what you sold or bought is compared with warframe.market's price on the day of the trade.
  Under it is Bad, at it is OK, 10% over is Good and 25% over is Great; for buying it's the other way round. Set parts sold
  together count as the set. New: Market and vs market columns, and Show has Sales and Buys. Check prices gets the days
  that are missing. Rivens have no market price, so they get no rank.
- **Fixed: Galvanized Elementalist and Reflex were missing** from Mods, and from the names in Trades.
- **Trade Watch:** buyers' offers get the same ranks, compared with Worth. Click a line to see how far over or under it is.
  A tall window has more room for the message, your whisper and the F9 list.

## 2.43 (2026-12-22)
- **Your inventory follows your trades:** what you sold goes and what you bought comes in with the next sync, instead
  of at AlecaFrame's next update at a loading screen. Sets, prime parts, mods, arcanes and sold rivens, on every page.
  Needs your AlecaFrame token and its saved inventory (Settings).
- **Prime Parts, Mine shows the price graph too:** click a part you have for its picture, price history and the relics
  that drop it, like on All. Check prices there saves the price history as well.
- **Fixed: a relic trade could count twice** until your relics changed again.
- **Trade Watch, Buyers, new look:** a line reads from left to right: who, what they want, how many you have, what they
  offer, what it's worth, then the buttons. What you don't have is in gray with x0. Only the price that makes a line good
  or bad is colored: green with ★ for 30% and 10p or more over Worth, red with "low" for that much under.
- **Copy and + on each line:** Copy copies the whisper and says what price it asks, + puts the buyer on your list for F9.
  There's a second pair for a higher price, when the buyer didn't name one. Double-click still copies. F9 now only goes
  through the buyers you put on that list.
- **Prices in whispers:** the % on top is at least 5p, so cheap things go up too. You can change that, 0 turns it off.
- **Reads messages better:** "100p for each", "(10/10)", "(max)", "(r5)", and "NO Sobeks" no longer counts as wanting
  one. A message the mouse or a menu covers later stays as it was read before.
- **Buyers list:** Show buttons for each kind, lit for what you see. Empty lines close after a few seconds. A note says so
  when the message you're answering is over 3 minutes old.
- **Chat is only read on the Trade tab,** and pauses on any other.
- **Learn from what it sees** (Settings, off at first): gets to know the game's letters from item names and times it's
  certain of. Lines it isn't sure about are saved for you to check. All of it stays on your PC.
- **Fixed: Trade Watch could keep getting wider by itself** in Relics in chat.

## 2.42 (2026-12-22)
- **New layout:** every page is in a list on the left instead of a row of tabs. Items: Relics, Prime Parts, Sets,
  Mods, Arcanes, Rivens, Misc. In game: Trade Chat, Trade Watch, Relic Runs. History: Trades, Stats. All pages
  work the same way now: the name, what it's for, a row of filters, the list, and Check prices at the top right.
  My tools, Settings and Help are at the bottom left.
- **Relics** is My Relics and Relic Lookup in one: Mine is what you have, All is every relic there is. What you
  searched for stays when you switch. Prime Parts, Sets, Mods, Arcanes and Misc have the same Mine / All switch.
- **Lists show saved prices straight away.** Prime Parts and Relics (All) used to be empty until you searched.
  Check prices gets today's, on every page: it replaces Find parts, Check my relics, Look up and the rest.
  Worth at least is one number for the whole app, and lists follow it as you change it.
- **Sync AlecaFrame** (bottom left) gets your relics, items, trades and stats in one go, and works without a token
  if the saved inventory is on.
- **Fits small windows:** filters go on to a second line, the least needed columns drop out, scrollbars only show
  when there's something to scroll. Reliquary opens at the size and on the page you left it. Ctrl+Tab goes to
  the next page.
- **Export CSV works on every page.** Settings is shorter and grouped by what it's about, with the details behind ⓘ.
  Trade Watch and Trade Chat only show the options that apply to what you picked.
- **Prime Parts card:** click a part to see its picture, price, sold/wk, ducats and vaulted at the top of the
  right pane, with a price graph under it (7-day avg, median and sales per day). Hover the graph for a day's
  numbers. 30d / 90d, and 1y / All once Reliquary has saved that much.
- **Price history:** warframe.market only keeps 90 days. Every price check now saves those days to
  `reliquary_price_history.db` and keeps them. A part with nothing saved gets its 90 days when you click it.
  `tools/backfill_history.py` fills in everything before that from relics.run's archive of warframe.market
  (PC, every day back to Sep 2021): one day a week first, then every day, newest years first. Each day's file
  is kept gzipped in `reliquary_history_archive/` (~350 KB a day). Graph ranges: 30d, 90d, 1y, 2y, All;
  long ranges show one point per few days.
- **Pictures:** part lists show the part's type (chassis, neuroptics, systems, barrel...) in front of the name,
  main blueprints the item itself, relic lists the relic's era. Pictures come from warframe.market once and are
  kept in `reliquary_images`.
- **Relics, Worth at least** now applies while you search too ('lith' with 30p+ shows only Lith relics with a
  30p+ part). Untick it to see every match.
- **Sorting sticks:** lists keep the column you sorted by when they redraw (typing in Search, prices coming in).
- **Relics search shortcuts:** `>30` (best part 30p+), `int` / `exc` / `flaw` / `rad`, `vaulted` /
  `unvaulted` / `resurgence`. Mix with a search: `lith >30 rad`.
- **Cleaner look:** one typeface (Segoe UI) everywhere, plain-word buttons instead of emoji. Numbers line up on
  the right. Empty tables say what to do. Shorter tips.
- **Relics:** Share, Compare and loading a list from a file are under More. Host in VRC is on the right-click
  menu, and on Relic Runs for a traces farm. Green only shows when cheaper relics are listed too - with the tick
  box on, they'd all be green.
- **Updates** check the download against the release's SHA-256, and still work if last update's old exe
  is locked. A locked or garbled settings file no longer stops the app.
- **Vaulted** now comes from DE's drop tables: a relic is vaulted if nothing drops it. warframe.market
  missed new relics it doesn't list yet (Meso V21, so Vitrica Prime Handle showed vaulted) and still had
  Axi A2, Axi A5, Axi V8 and Neo O1 as unvaulted. Requiem and Vanguard relics keep the market's flag.
- **Trade Chat, Popular:** relic lists keep, for each part, the relic with the most trades in 90 days
  and the one with the most sellers. Relics under 8 sellers are left out (you can change it). New Trades
  90d column. 30p+ vaulted: 107 relics, 14 messages -> 33 relics, 5 messages.
- **Sets, Mods, Arcanes, Misc:** everything tradable you have, from AlecaFrame's saved inventory (prime parts are
  under Prime Parts, Mine). Filter by listed on warframe.market, prime, mastered, more than x copies, vaulted, min
  plat, complete sets, spares. Mods and arcanes show R0 and max rank prices apart. Sets show full sets your
  parts make, set vs parts, plat for the missing parts and p/ducat. Spare worth counts at most a wk of
  sales. Right-click sends WTS messages with prices to Trade Chat, for the whole list or what you selected.
- **Rivens:** your unveiled rivens with their stats (at R8) and an F to S grade for each roll, 2p / 2p1n / 3p /
  3p1n, rerolls, rank, MR, polarity, what you list them at and the weapon's trash price (the least anyone online
  asks on warframe.market). Filter by up to three stats at once, by negative and by 3p1n etc. Unveiled rivens were
  counted as veiled ones before; veiled counts are right now.
- **Rivens, no prices:** right-click can send rivens to Trade Chat with your prices or with the names only.
- **Rivens, Picture:** turns the rivens you select (or the filtered list) into one picture with stats, grades,
  rerolls and your prices, to paste in Discord or save. Copy as text does the same in words.
- **Trade Watch, Buyers (WTB):** watches trade chat for people buying something you have (items, sets
  your parts make, relics by name or by prime, veiled rivens, your unveiled rivens that aren't in a build). One
  line per buyer with their offer, what it's worth and how many you have, updated about once a second, with a
  beep for each new one. The newest is at the bottom, the other lines keep their place and clear by themselves after they leave chat. Filter by kind, by words,
  or right-click to hide an item or buyer. Double-click to copy a whisper, or tick
  'F9 whispers buyers': each press of auto-post's send key in game whispers the next buyer. Your own message, with or
  without the price, some % on top, rounded to 5 or 10 if you like. '[Hydroid Prime] mods' finds the augment mods you have
  for that frame. Someone who wants an R5 arcane is matched with 21 of yours at R0 ('1 (rank up)'), and mods and arcanes
  you have one of can be hidden. Names with a space get the quotes the game needs (/w 'Some Player'). Uses the same area as Chat.
- **Reads chat by the game's own letters** in Buyers mode, with the game at 1920x1080: names come out exactly, in a
  fraction of a second. Other sizes still go through Windows' text recognition.
- **Trade Watch, chat:** point it at the chat box instead of a trade. No 6 cap; keeps every relic seen
  since you started (or hit Clear), best price first, after it scrolls away. Own area, remembered apart
  from the trade window's. List only, no labels.
- **Trade Watch reads better:** looks at the brightest colour, not gray (blue names on navy faded out).
  On a 22-relic inventory grid: 15 right and 7 wrong before, 22 right now. 'Relics in a trade' has no 6
  cap, so it prices the grid you pick from too. A code cut short (N2 for N26) loses to the whole one.
  Chat skips prose ('the expensive one f...' isn't Neo F2).
  Enlarges to the size of the names on your screen (4x3 overshot at 1920 wide, and a big area failed
  outright). Names split by the reader ('Axi' ... 'B13 Relic') are put back together, a short code with a
  longer twin (D1 / D11) gets a closer look, and Chat takes close looks too, so it reads grids as well.
- **Trade Watch, Always on top:** untick it to let other windows cover the Trade Watch window.
- **Trade Watch, Show in screenshots:** the labels are kept out of screen grabs so it doesn't read its
  own text. Tick this to let them (and the window) show up in screenshots. Reading goes on: it skips the spots
  where its labels are.
- **Trade Watch list:** sortable (click a heading; kept as prices come in), and click a relic to see
  everything in it with prices, like on Relics. Double-click a part to open it on warframe.market.
- **Trade Watch:** 'Neo 12' isn't taken as Neo I2 any more - Windows reads both I and L as 1. One clean read
  of the L settles it; until then it shows 'Neo I2/L2 ?' and takes a closer look; no clean L in 3 looks = I2.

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
- **Auto-post keys can be changed** in Settings - e.g. Ctrl+F9 instead of F9 if it clashes with your other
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
