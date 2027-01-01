# Changelog

The important changes to Reliquary, newest first. Small fixes and polish aren't listed.

## 2.58 (2027-01-01)
- **Tabs say what you do there.** A lot of pages have a clearer name: Roll grades is Grade my rolls, Roll odds is Odds & Kuva cost, Find a riven is Buy one to reroll, What to roll is Roll to sell,
  Listings is My listings, Insights is Price trends, Misc is Everything else, Trades is Past trades, Trade Chat is Post in chat, Trade Watch is Buyers & prices and
  Relic Runs is Find relic runs. Under the tabs is a line that says what the open one is for, and holding the mouse on a tab says it too. Ctrl+F still finds them by their old names.
- **Your week:** the list has the weekly vendors on it now, with what they have this week. The Circuit says which warframes you didn't subsume yet and the Steel Path one which incarnons
  you don't have, and when there are none it's off the list for that week. Click the Circuit box to see when the next ones you need come. Needs your inventory from AlecaFrame's file (Settings).
- **Symbols instead of words** on a lot of buttons: a funnel for more filters, a gear for Settings, and a pencil and a garbage can for your wanted list. Hover over one to see what it does.
- **Fewer columns that say the same thing twice:** no more Worth on Prime Parts and Misc, Best copy and All copies on Mods and Arcanes, All full sets on Sets,
  All plat on Ducanator, Baro, Vosfor and Varzia, Sells on My listings (Sold/wk stays), or Market on Past trades (vs market and Rating stay).
- **Stats:** no more row of numbers between the boxes and the graph. Where from still has it.
- **Contracts is part of My listings now:** click Rivens at the top right of that page.
- **No more Rivens under Insights.** Trash prices and what they did in the last 30 days are on Rivens > Roll to sell, next to what good rolls go for.
- **Buyers & prices, Buyers:** Worth is called Goes for now, it's the price of one.
- **Clearer column names,** like Part price, Max price, To finish and Over cheapest.
- **Typing a roll:** -h is short for -harmless, and more short forms work, like cdmg, sdur and rof.
- **Buy one to reroll** says so when the ones for sale have a stat you want but barely save you any Kuva.
- **Fixed:** "crit dmg" in a roll counted as Crit Chance and Damage.
- **Fixed:** a tooltip could get stuck on the screen, on top of every window, until you closed Reliquary.

## 2.57 (2026-12-31)
- **Tenet and Coda weapons, and the weekly vendors:** a new Vendors box on the strip at the bottom of Today. Click it for the weapons that are in right now with their element and
  bonus, which Coda ones come next, and what Teshin, Bird 3, Acrithis, Natahgasa, Palladino, Yonta and Catulast have this week, with a tick for the ones you visited.
  Notifications… tells you when a weapon you want is in: pick the weapon, the element and how high the bonus has to be.
  The bonuses and what Acrithis and Natahgasa have come from what players report on the [Warframe Wiki](https://wiki.warframe.com), thanks!
- **Your profit:** what you sold for minus what you paid, on the strip at the bottom of Today. Click its name to pick today, this week, this month or this year.
  Click the box for Stats > Profit: per week and month, what it came from, and what you got for things you bought and then sold.
- **Best time to sell:** a box on Today shows if it's usually busy or quiet on warframe.market at this hour, and which hours the most sells (PC). Thanks to WarStonks for saving those sales!
- **More room for the best rolls:** the panel next to a riven is all best rolls now. They're in columns like on Roll grades:
  what's required, what goes with it and which negatives don't hurt, with what your riven has in green. What a roll is for, like Cyte, is its title. Builds from Best in Slots have their own part under them,
  with Show build right next to the roll.
- **What to roll** (on Rivens) shows which weapon's rivens are worth rolling to sell: what good rolls and god rolls go for, how many rolls they take, and how much plat that makes you per roll.
  God roll prices are the average of the top 1 in 20 sold in Warframe (PC).
- **What a riven goes for:** click one and its card opens with what rolls like it sell for, going by what rivens for that weapon really sold for in Warframe (PC). Under that is
  its weapon's trash price over time. Click it again to close it, or Ctrl+click to open up to 3. Nothing is open until you pick one.
  In the list it's the column Goes for, which took the place of Sold price.
- **What sells is gone** from Rivens: nobody can see which listings really sold, so the price range took its place.
- **Kuva budget** on Roll grades: type the most Kuva you want to spend, and it reads your Kuva off the reroll screen and says how much is left and how likely that's enough, over the game too.
- **Roll odds** only shows the cheapest way to the roll you want: how much Kuva and how many rolls that takes, and which stats to lock on the way.
- **Picking a roll to go for is easier:** the weapon's best rolls are right there on Roll odds and Roll grades, click one. Type part of a weapon's name to find it. It fills in the weapon you're rerolling.
- **The boxes over the game** say which roll you're going for and check off every stat you want, whatever its grade.
- **Lock from is only for splices now** and is called Splice from: how good one of the two halves has to be (starts at A). Any other stat you want is worth locking from C up.
- **Contracts:** a new tab on Market with the rivens you have listed on warframe.market: what you ask, what rolls like them go for, and which ones you don't have anymore.
- **Listings** opens as cards now, unless you picked List.
- **Wanted list:** click something for its price history, with a line at what you'd pay.
- **Fixed:** Reliquary could freeze for good while it was getting new prices, like right after opening it.

## 2.56 (2026-12-29)
- **Rivens, no more fake price jumps:** when only one person sells a weapon's riven and suddenly wants 1500p, its trash price stays at what it usually is.
- **Prices update by themselves** when Reliquary opens and there are new ones, and once a day while it's open (PC). Rivens, your listings and your trades too.
- **Tells you when prices are out of date:** if it couldn't get new ones, a line at the bottom says which day yours are from.
- **Opens without the light flash:** in dark mode the window was light for a moment. Now you only see it once everything is there, and it opens a bit faster.

## 2.55 (2026-12-28)
- **Reads the screen by itself:** tick "Read the screen by itself while Warframe is open" in Settings, and Trade Watch, Relic Runs and Roll grades start and stop with
  the game. Open chat, trade or roll a riven and it's already on. Click an eye in the sidebar to leave that one off.
  The first time you start one yourself, a line at the bottom offers to turn this on.
- **Much less CPU while you play:** they only really read when there's chat, a trade or a riven on screen, also when you start them yourself, and nothing while the game is
  minimized or behind something, or while you're in a mission that isn't a fissure. All of them together use one program in the background instead of four.
- **Works with display scaling:** with Windows scaling at 125% or more, Roll grades only showed the old roll, and prices on the relic reward screen could be missing.
- **Relic reward prices are there sooner:** the game's log could say up to 8 seconds late that the rewards are up, so in a fissure it looks for them itself now.
- **Riven builds from Best in Slots:** their Discord works out the best rolls for a weapon's build. Save their .csv files, click "Add builds…" next to a riven and pick
  them all at once. The best rolls of each build show next to the riven, and while you reroll. They only hold for that exact build, so they don't count for the rating unless you say so.
  You can add the roll they highlight, their notes and the build's mods yourself, and "Show build" opens it in a window, like in the game. Thanks to Best in Slots!
- **Hide the best rolls while you reroll:** click "Best rolls" on a box over the game to fold them away, and again to bring them back. It stays the way you left it.
- **Pick the stats you want on Roll grades,** right under the two rolls. It's the same roll as on Roll odds, and both start on that now instead of "Good or better". The list of rolls you got is folded away there, click it to open it.
- **Pick the shape too,** like 3p1n. If your riven has it already, it says what to lock to keep it.
- **Shorter help:** the ⓘ texts and tips only say how Reliquary works now, not how Warframe does.

## 2.54 (2026-12-27)
- **Rivens is its own page:** it's in the list on the left now, under Items, with three new tabs.
- **Roll grades** (on Rivens) reads the old and the new roll off your screen while you reroll, grades both and says which one is better before you pick, also
  over the game, in a box beside each riven that you can drag anywhere. A bar under every stat shows if an A+ is closer to S or to A. It also has the best
  rolls for that weapon, with what's on yours highlighted, and rivens with the same positives that are for sale on warframe.market right now. Every roll you
  got stays in a list. It also says which stat to lock next, if any, and "Lock from" is how good that stat has to be. Press Start there, or click the eye next to Rivens.
  The roll you pick on Roll odds is your target: a roll that matches it gets a thick green border and is always the better one, whatever its rating.
  Sounds… plays one when a roll matches your target, when it's good, when it has a stat you're after, or when it can't read the new one.
- **Roll odds** (on Rivens) says how likely a good roll is on a weapon, how much Kuva that takes, and which stat to lock. For the exact
  roll you want, type it like "ms, fr, sc/sd/cd" or add the stats one by one. It takes any harmless negative if you don't say one.
  With a splice in it, like "gas, cd", it shows how to get there step by step: what to lock, when to splice, and the rolls and Kuva for each step.
- **Find a riven** (on Rivens) searches warframe.market for rivens that already have a stat you need, the cheapest first, and says how much Kuva each one saves you.
- **Past sales of the same roll and similar ones:** rivens show what ones with the same positives sold for, and a harmless negative if yours has one. Similar =
  another harmless negative than yours. It's next to the riven and in Check a riven, and its card has a $. Past sales above the list only shows those. It replaces "Closest to this one" (PC).
- **Sold price** on Rivens is now what the same roll or a similar one sold for, or the trash price if that's higher. What unrolled ones sold for last week is still next to the graph.
- **Which rivens to reroll:** ones that aren't worth keeping as they are have a ↻ on their card, and To reroll above the list only shows those. Not ones you
  have listed or in a build.
- **Your own harmless negatives:** click "Harmless negatives" next to a riven and tick the ones that don't hurt, for that weapon only. The rating, past sales and
  what to reroll go by it.
- **Riven slots:** the Rivens page says how many you have left.
- **Riven sales:** on Trades, every riven you sold and what you got for it, by date or by weapon.
- **Ducanator** (on Prime Parts, next to Mine and All): which of your extra parts to turn into ducats, the least plat per ducat first, and what you get for them. Ctrl+F finds it too.
- **Planner, Baro** goes by plat per 100 ducats now instead of plat each, same as Ducanator: parts for 15 ducats drop out sooner, parts for 65 and 100 later.
- **Best rolls** next to a riven are written short, like MS>CD FR CC/SD. Point at a stat for its name.
- **The ducat symbol** instead of the word, over columns and next to numbers.
- **Insights, Rivens:** 30 days says the change in plat too and sorts by it, so a riven that went from 5p to 10p isn't on top anymore.

## 2.53 (2026-12-26)
- **Ctrl+F finds pages and tabs too,** like rank up, set flips or fissures, and opens them. Words like varzia, baro, ducats, vosfor or vaulted sets show
  what that is right now.
- **Fixed:** some things you found with Ctrl+F opened a different part or an empty list.

## 2.52 (2026-12-26)
- **Pages open faster,** the first time too, and also while prices are being checked. Rivens, Prime Parts and Trades most of all.
- **Trade Chat: what Varzia sells right now counts as vaulted,** and its card says Varzia too. Before, her relics and parts were missing from both Vaulted
  and Not vaulted.
- **Fixed:** Trade Watch mixed up the prices when someone wants two relics with the same number, like Lith B1 for 5p and Axi B1 for 20p. "Send to Trade Chat"
  came up empty for sets, mods and arcanes from Today, Deals, Finish sets and Baro. Pictures stopped loading until a restart when one couldn't be saved.

## 2.51 (2026-12-25)
- **More room for the lists:** the world state strip is one line on every page except Today (the arrow still makes it big), and the line that says what a page
  is for goes away once you've opened it 3 times. It's in the page's ⓘ after that.
- **More filters:** on Relics, Prime Parts, Sets, Mods, Arcanes, Rivens and Misc, the filters you don't need that often are behind a button. One you're
  using always shows.
- **Check prices is only blue when there are new prices,** and gray when you have the newest ones.
- **Set flips moved** from Insights to Deals.

## 2.50 (2026-12-25)
- **Planner has its own place in the sidebar,** with Finish sets, What to crack, Rank up, Baro and Vosfor as tabs on top.
- **Market is clearer:** Listings comes first, then Deals and Insights, and each tab says what it's for.
- **Fixed:** settings like your AlecaFrame token, or your relic history, could get lost when Windows had the file in use for a moment. My tools finds
  a script's icon when there are more icons in its folder.

## 2.49 (2026-12-25)
- **A shorter sidebar:** Items, Market and History are one row each now, with their pages as tabs on top. Each one opens the page you had last. My tools is a
  row of icons.
- **Wanted list:** on Deals, top right. Add what you want and the most you'd pay, and you get a notification when someone lists it for that, with
  the whisper to copy. Planner's Finish sets adds the parts you're missing in one click (PC, while Reliquary is open).
- **Sells fast or slow:** Today and Listings say how quickly something goes, by its sales per week and how many people are selling it. "Not selling" on
  Listings shows yours that have been up for 2 weeks without a sale.
- **Weekly backup:** what can't be made again, like your worth over time and relic history, goes in a zip on your PC once a week. Settings has the folder,
  and puts one back.
- **Prices on the relic reward screen:** every prime part gets a card with what it and its set sell for, its ducats and where the price is headed, and it
  tells you which one to take. It also shows how many you have of each part of the set, and if you crafted and mastered it.
  Forma shows how many you own. Turn it on in Settings, which also has an example where you can drag the cards to another place.
- **New icon:** a shrine with a gem in it, and sharp on the taskbar now.
- **Boxes to tick:** every list and card where you can pick more than one has a box now, so you don't need to know about Ctrl+click. The one above a list ticks
  everything. On Today a click anywhere on a card ticks it.
- **Good to sell now explains itself:** "Still 7p over usual, already down from 34p" instead of "Down from 34p", and "Highest in 2 years, usually 12p". The
  graphs on Today have a dashed line for what it usually goes for.
- **What to crack shows what's in a relic:** click one and its parts are below the list, with the chance, what they sell for and how many you have. "Refining
  adds" is gone.

## 2.48 (2026-12-25)
- **Today, a new page:** trades you have left, what's wrong with your listings, when Baro and Varzia are next, what you sold for today and
  this week, and your spares that are selling high right now, each with its picture and what it went for in the last year.
- **Search everything:** press Ctrl+F on any page and type anything, like "wisp neuro" or "axi c6". You see what it sells for and how many you
  have, and Enter opens it. Search a prime and the relics that have it are listed too.
- **Deals, a new page:** what people just listed on warframe.market for a lot less than it goes for, with the whisper to copy. It looks once
  a minute while the page is open, and can beep (PC).
- **What's going on in Warframe, at the bottom of every page:** arbitrations with their tier, the fastest open fissures with Omnia and Tau, the
  Circuit, the Archon Hunt, a to-do list for the week, Baro, Varzia and alerts, with pictures. The arrow makes it one line: the next good arbitration and
  the fissures. Click something for more, right-click to add day and night, the sortie, invasions and more, or take something out. The × hides it.
- **Arbitration schedule:** click the arbitration at the bottom. Click a row to copy it for Discord, where everyone sees it in their own time. It can notify
  you before a good one starts, and hide the hours you're asleep.
- **Fissures:** click them at the bottom for everything that's open, the fastest first. That goes by the mission and its tileset, with the Vaulted Relic
  Community's best ones before the rest. A running man marks the fast ones, and you can mark any other one too. Pick which ones you want, and you get a
  notification over the game when one opens. Click it to close it.
- **Planner, What to crack:** your best relics, all of them or only Lith, Meso, Neo or Axi, what one gets you on average, and what refining adds. My best
  relics in the Fissures window takes you there.
- **WTB relics know what Varzia sells next:** those parts count 10% less in "Pay up to", since they'll get cheaper. In Trade Chat you can also
  skip relics you already have plenty of, and see how many you have.
- **Relic Runs reads recruiting chat:** press Start and open the Recruiting tab in game. You see who's hosting, which of those relics
  you have, and what the best part goes for. Send whispers them "inv", or whatever you change it to, and Copy copies it. Icebind, bounties and the rest: tick
  "Show other groups". It can beep for relics with a part over a price, or for words you pick. Newest at the bottom, with how many
  of each relic you own. Click a line to see their message. You can hide relics under a price, and Clear empties the list.
- **Relic Runs, Lately:** which relics people have been running and at which refinement, how fast the spots fill, and a host message to copy.
- **Check lines has recruiting chat too:** with "Learn from what it sees" on, Relic Runs also saves the lines it isn't sure about.
- **Popular relics stay right by themselves:** how many people sell each relic is counted once a day for everyone, so Trade Chat no longer has to
  look them up one by one (PC).
- **Automatic posting (F10) only posts while the Trade tab is open,** never in a DM. F9 still works on any tab. Start auto-post again after updating.
- **An eye beside Trade Watch and Relic Runs in the sidebar:** click it to turn them on or off from any page. Green = on.
- **They turn themselves off when you forget them:** without chat on screen they look less and less often, and stop after 3 minutes. One click
  turns them back on, and your list stays.
- **Trade Watch and Relic Runs use much less CPU,** so your game gets more of it. They read the same as before.
- **Listings, You own and Can rank up:** how many you have of everything you listed, and how many more you could still rank up. "More than I
  own" shows what has too many up. The box with +10 plat is gone.
- **Listings as cards:** List / Cards, top right, like on the other pages.
- **The icon looks cleaner:** a smoother R, with a purple gem on top of the shrine.

## 2.47 (2026-12-24)
- **New icon:** a gold R in a shrine.
- **Insights, a new page:** are prices up or down and why, sets that sell for more than their parts cost, Varzia's relics by plat per
  Aya, and how close projected prices came.
- **Planner, a new page:**
  - **Finish sets:** the sets you're closest to, which of your relics have the missing parts, and what buying the rest costs.
  - **Rank up:** which mods and arcanes sell for more once they're maxed, and the Endo or copies it takes.
  - **Baro:** which of your spare prime parts bring the most ducats for the least plat, and what's worth buying while he's here.
  - **Vosfor:** which spare arcanes are worth more dissolved than sold, and what Loid's collections bring back.
- **Listings, a new page:** your warframe.market listings next to the cheapest seller who's online, and the price for yours: +10 plat, or
  any amount you type.
- **Rivens, Check a riven:** someone's selling one? Paste a screenshot of it, drag a box around it on your screen, or type its stats.
  You get its grades, what an unrolled one goes for, and what the closest ones likely sold for (PC).
- **Insights, Rivens:** what every weapon's rivens go for, unrolled and rolled, and which stats sell (PC).
- **Stats, Worth:** what all your stuff is worth, saved once a day so you can see it go up, and a plat goal with the day you'll get there.
- **What Varzia sells next is marked,** wherever you see the item, and counts as good to sell now: in 4 years of her rounds that made parts
  about 27% cheaper and sets 17%.
- **Good to sell now:** tick it on any items page for your spares whose price is high compared with their own past, best first,
  and why. Tried on 5 years of prices, 7 in 10 were cheaper a month later. It helps least for sets.
  What's projected to go up is left out, and says Hold when you click it.
- **Prices in 3 and 6 months** (Sets and Prime Parts, PC): click a prime for what it may go for by then, and why. Only for primes
  that are new, about to be vaulted, just vaulted, or just sold by Varzia for the first time. Tested on 5 years of prices, about
  9 in 10 went the way it says.
- **Sets, Mods, Arcanes and Rivens open as cards.** The list is still there, top right. Click one for its price graph and details.
- **What a mod or arcane does:** click its picture for a big one, with its effect at every rank.
- **Mods and rivens look like the game's cards** when you open one, and in Rivens > Picture..., up to 6 beside each other. Every riven
  on the page has a small one: click it. Some mods and arcanes keep warframe.market's picture for now.
- **Rivens, past prices:** click a riven for its weapon's trash price over time and what unrolled ones were really traded for each
  week (PC). Older weeks come from CloudeaSoft/warframe-weekly-rivens-archive (MIT), thanks!
- **Rivens, ratings and best rolls:** click a riven, then Get the sheet of best rolls, for the best rolls of its weapon and a rating for
  each of yours. They come from two sheets made by players, both linked there. You can add rolls of your own too.
- **Rivens, what sells** (PC): click a riven, then What sells, for the most expensive ones of its weapon that likely sold
  lately and the stats they had. About 1 in 3 may not have sold.
- **Rivens, better trash prices** (PC): the middle one of the 3 cheapest unrolled rivens, not the single cheapest.
- **Prime Parts, what else is in a relic:** click a relic beside the list for everything in it, rare parts at the top.
- **Trade Chat has a new look:** what goes in is on the left, the messages are on the right as they look in game. Click an item to
  leave it out, click a message to copy it. Messages always fit trade chat now, so there's no length to set.
- **Trade Chat, save messages for later:** untick a custom message to keep it without sending it.
- **Check prices updates every page** (PC), whichever one you're on.
- **Relics, more than x copies:** only shows the relics you have a lot of, like on Mods.
- **Simpler price graphs:** one line. Point at a day for how many sold.
- **Clearer worth and spares:** what you have is worth all your copies times their price. Spares say their rank, and arcanes only
  have spares once you own one at max rank.
- **Stats, Kuva:** how much you have, and what came in and went out from now on. Needs AlecaFrame's saved inventory (Settings).
- **Trades:** click a relic in a trade to see what's inside it, instead of picking it from a dropdown.
- **Trades from Warframe's own log:** new trades show without AlecaFrame too. The log is only read, never changed; Settings turns
  it off. English game only.
- **Trade Watch** reads chat and trades at the same time, so there's nothing to pick first. Relics in a trade show in about a second,
  on the game's own relic screens too, and now prime parts, mods and arcanes in a trade as well: the set's price when all its parts are there, and the price of a mod's
  rank. Relics and prime parts in a private message you open are priced too. They have a tab of their own, Price check, that says
  where each one was seen.
- **Simpler wording** in the whole app: help, tips, Settings and messages.
- **Fixed:** missing pictures of mods, arcanes and newer items. Joke prices of things that hardly sell. An error when opening Prime
  Parts, Mine for the first time. Sets > All said 0p for sets you have nothing of. Trade Watch offered what a buyer says no to.

## 2.46 (2026-12-23)
- **Rivens, trash prices in a second** (PC): they come in one small file, made once a day, instead of one weapon every 6 seconds.
  The listings are collected by LLukas22/wf-riven-data (CC BY-NC-SA 4.0), thanks!
- **Stats has a new look:** every stat has its own box with a small graph. Click one to see it big.
- **Stats, Week:** one week at a glance, next to the week before. Also new: where your plat came from, and how many trades you have
  left today.
- **Trades, Best sellers** (top right): what brings you the most plat per trade, and what's worth listing first.
- **Trade Chat, names only:** untick Add prices to leave the prices out of custom messages. Short names writes relics as
  Lith C3,C4,C8, so many more fit, but they aren't links in game.
- **Trade Watch is a page now,** or its own window if you tick that. It ranks offers for your rivens too, and old buyers clear after
  5 minutes.
- **My tools stand out:** they have their own group in the list on the left, with each program's own icon.
- **Fixed:** Stats counted relics opened and trades many times over. Messages didn't get into chat when its text box wasn't selected. Trade
  Watch mixed up I and l in names, and read "6 40p" as 640p.

## 2.45 (2026-12-23)
- **Checking prices takes seconds instead of minutes** (PC): all of today's prices come in one file, made once a day from
  relics.run's daily figures.
- **Trades has a new look:** every trade is a card with what it went for and its rank. Click one to see what it's compared with. The
  old table is still there, top right.
- **Asks before a long price check:** when it would take over 2 minutes, a window says how long and lets you decide.
- **Worth at least and under:** set a minimum, a maximum or both. It works the same on every page.
- **Easier to read tables:** columns stay close together, and only good and bad trades have a color.
- **Trade Watch:** Send answers a buyer with one click. It also reads prices like "6x40p" and "15p each" right.
- **Fixed:** a mod in one of your builds could count as a spare. Worth at least did nothing while prices were being checked. An
  error when saving Settings. On some PCs the check for updates failed without saying so.

## 2.44 (2026-12-22)
- **Trades ranks every trade:** Bad, OK, Good or Great, compared with warframe.market's price on the day of the trade. Rivens have no
  market price, so they get no rank.
- **Trade Watch** gives buyers' offers the same ranks.
- **Fixed:** Galvanized Elementalist and Reflex were missing.

## 2.43 (2026-12-22)
- **Your inventory follows your trades:** what you sold goes and what you bought comes in with the next sync, instead of at the next
  loading screen. Needs your AlecaFrame token and its saved inventory (Settings).
- **Prime Parts, Mine shows the price graph too,** with the relics that drop the part.
- **Trade Watch** has a new look, reads messages better, and only reads chat on the Trade tab. It can learn the game's letters from
  what it sees (Settings, off at first); all of that stays on your PC.
- **Fixed:** a relic trade could count twice until your relics changed again.

## 2.42 (2026-12-22)
- **New layout:** every page is in a list on the left instead of a row of tabs, and all pages work the same way.
- **New pages: Sets, Mods, Arcanes and Misc,** with everything tradable you have, from AlecaFrame's saved inventory. Right-click to
  send items to Trade Chat with prices.
- **New page: Rivens,** with stats, an F to S grade for each roll, rerolls and the weapon's trash price. Filter by stats, by negative
  or by 2p1n, 3p1n etc. Picture turns the ones you select into one picture for Discord.
- **Relics** is My Relics and Relic Lookup in one: Mine is what you have, All is every relic there is. Search takes shortcuts like
  `lith >30 rad`.
- **Lists show saved prices straight away,** and Check prices gets today's on every page.
- **Sync AlecaFrame** (bottom left) gets your relics, items, trades and stats in one go.
- **Price graphs and history:** click a prime part for its picture and price graph. warframe.market only keeps 90 days, so Reliquary
  saves them from now on. `tools/backfill_history.py` gets the years before that from relics.run's archive (PC, back to 2021).
- **Pictures** in front of parts and relics.
- **Vaulted is more accurate:** it comes from Warframe's own drop tables now.
- **Trade Chat, Popular:** keeps only the relics that trade most, so a list needs fewer messages.
- **Export CSV works on every page.**
- **Trade Watch** can also read trade chat: people buying something you have, or relics named in chat.
- **Safer updates:** a download is checked before it's installed.

## 2.41 (2026-12-14)
- **Trade Watch:** reads the relics the other player puts in a trade off your screen, and shows what they're worth before you accept.
- **AlecaFrame's saved inventory:** turn it on in Settings and your relics and prime parts come in without a token.
- **Prime Resurgence:** relics Varzia sells right now say until when, instead of just vaulted.
- **Outlook column:** shows when a price is high, falling, or dropped and stayed there. For new primes it guesses where the price is
  going.
- **Price drops that stick are priced right:** the price is the one since the drop, not a 7 day average with the old one in it.
- **My Relics:** search a part or frame (octavia) for every relic you own with it.
- **Fixed:** one bad reply from warframe.market no longer stops a whole price check.

## 2.40 (2026-12-08)
- **My tools opens websites too,** like a market profile or a wiki page.

## 2.39 (2026-12-08)
- **Traded relics show up right away** in My Relics and Relic Runs, without waiting for a loading screen.
- **Relic Runs reads traces farms:** any relic of that era counts for what you can bring.
- **Less crowded:** what's inside a relic and a run's details only open when you tick them.

## 2.38 (2026-12-08)
- **A cleaner look:** flat tabs, taller table rows, and small ⓘ icons instead of Help buttons.

## 2.37 (2026-12-07)
- **Prices are checked once a day,** after warframe.market's daily update, instead of every 6 hours.
- **Prime Parts, "× min":** each price compared with your minimum (2.0× is twice it), instead of colors.
- **Fixed:** after "Update now", the new version could fail to start ("Failed to load Python DLL").

## 2.36 (2026-12-07)
- **Updates in the app:** when a new version is out, a window shows what's new, and Update now installs it.

## 2.35 (2026-12-07)
- **Host in VRC** can host a traces farm for an era, and has its own button on My Relics.

## 2.34 (2026-12-07)
- **Host in VRC:** right-click relics to copy a RelicBot host message for Vaulted Relic Community's #recruitment. Select several to
  host them all in one message.

## 2.33 (2026-12-07)
- **History moved into My Relics:** the History… button opens it in its own window.

## 2.32 (2026-12-07)
- **Send to Trade Chat uses the matching list,** with the minimum set to match and anything you weren't looking at left out.

## 2.31 (2026-12-07)
- **Auto-post keys can be changed** in Settings, if they clash with your other scripts.

## 2.30 (2026-12-07)
- **Right-click any list of parts or relics** to copy it, or send it to Trade Chat as ready-to-post messages.

## 2.29 (2026-12-07)
- **My tools > Organize…:** put your tools in order, rename them, and give any of them its own button in the top bar.
- **Auto-post:** F9 sends straight away. F10 still waits between messages.
- **Trades:** "Relic trades" only counts trades where you got just relics. The rest is under "All trades".

## 2.28 (2026-12-07)
- **First public release.** Prime part and relic prices from warframe.market, your relics and what they're worth, relic lookup,
  history, stats, trades, trade chat lists and relic runs. The README says what each tab does.
