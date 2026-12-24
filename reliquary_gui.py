#!/usr/bin/env python3
"""
Reliquary - GUI.  Keep reliquary_core.py in the same folder.

  Double-click Reliquary.pyw  (or build an .exe with build_exe.bat)

The window: a sidebar with every page (NAV), and the open page beside it. Every page works the same way: its name,
Mine / All where it has both, a row of filters, a list that shows saved prices at once, and Check prices for live ones.
A page is a tab of App.nb, or one of the lists of its Inventory tab (App.inv_nb); App.go opens one by name.
Trade Watch's page can also be a window of its own (TradeWatch.show_in).
"""
import base64
import csv
import logging
import os
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
import tkinter as tk
import traceback
import urllib.parse
import webbrowser
from functools import lru_cache
from tkinter import filedialog, messagebox, ttk

import reliquary_cards
import reliquary_core as core

# One typeface everywhere. Tk's own named fonts (menus, entries, tables, tooltips) are pointed at it in
# setup_fonts(); everything that sets a size or weight goes through ui_font().
UI_FONT = "Segoe UI"
MONO_FONT = "Consolas"
_TK_FONTS = ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont",
             "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont")


def ui_font(size=9, weight=None):
    """(family, size[, weight]) in the app's typeface: ui_font(10, "bold")."""
    return (UI_FONT, size, weight) if weight else (UI_FONT, size)


def setup_fonts(root):
    """Segoe UI if it's there (it is on Windows), else whatever Tk uses; Tk's named fonts follow it."""
    global UI_FONT
    try:
        from tkinter import font as tkfont
        families = set(tkfont.families(root))
        if UI_FONT not in families:
            UI_FONT = tkfont.nametofont("TkDefaultFont").actual("family")
        for name in _TK_FONTS:
            tkfont.nametofont(name).configure(family=UI_FONT, size=9)
        tkfont.nametofont("TkHeadingFont").configure(weight="bold")
    except Exception as e:  # noqa: BLE001 - fonts are cosmetic: never stop the app starting
        logger.info("fonts left as they were: %s", e)

logger = logging.getLogger("reliquary")

# ---------------------------------------------------------------- wording

STEADY_HELP = ("Prices are what it actually sold for on warframe.market: the average of the last 7 days (their Steady price,\nsame as AlecaFrame's "
               "prices). One weird listing or a short spike won't move it, but when a price really\nchanges it takes a day or two to catch up. * = "
               "less than 3 sales in the last week.")
PLATFORMS = [("PC", "pc"), ("PlayStation", "ps4"), ("Xbox", "xbox"), ("Switch", "switch"),
             ("Mobile", "mobile")]

DEFAULTS = dict(threshold=40, by="steady", platform="pc", include_sets=False,
                week_margin=10, month_margin=20, reuse_min=30, aleca_auto=False, theme="system",
                lookup_hours=2, steady_hours=6, stats_sync_min=15, seen_intro=False, chat_custom="", show_tips=True,
                autopost_keys={}, aleca_dat=False, chat_learn=False, log_trades=True)
LOG_CHECK_MS = 2000       # how often Warframe's log is looked at for new trades
DAT_CHECK_MS = 60_000     # how often AlecaFrame's lastData.dat is looked at (only its time; read when it changed)

# The notebook's tabs, in the order they're built. They have no handles to click: the sidebar opens them.
TAB_PARTS, TAB_MINE, TAB_LOOKUP, TAB_STATS, TAB_TRADES, TAB_CHAT, TAB_RUNS, TAB_INV, TAB_WATCH, TAB_INSIGHTS, TAB_PLANNER, TAB_LISTINGS = range(12)
# The pages, as the sidebar lists them. A page is a tab, or one of the Inventory tab's lists (INV_PAGES)
NAV = [("ITEMS", ["Relics", "Prime Parts", "Sets", "Mods", "Arcanes", "Rivens", "Misc"]),
       ("MARKET", ["Insights", "Planner", "Listings"]),
       ("IN GAME", ["Trade Chat", "Trade Watch", "Relic Runs"]),
       ("HISTORY", ["Trades", "Stats"])]
PAGE_OF = {TAB_PARTS: "Prime Parts", TAB_MINE: "Relics", TAB_LOOKUP: "Relics", TAB_STATS: "Stats",
           TAB_TRADES: "Trades", TAB_CHAT: "Trade Chat", TAB_RUNS: "Relic Runs",
           TAB_WATCH: "Trade Watch", TAB_INSIGHTS: "Insights", TAB_PLANNER: "Planner", TAB_LISTINGS: "Listings"}
INV_PAGES = ("Prime Parts", "Sets", "Mods", "Arcanes", "Rivens", "Misc")
SCOPED = ("Relics", "Prime Parts", "Sets", "Mods", "Arcanes", "Misc")   # pages with the Mine / All switch
# The big button is always top right and does one thing: get live prices for what the page lists
CHECK = "Check prices"
PAGES = [p for _group, pages in NAV for p in pages]
# One line under the title: what the page is for. (page, True) = its Mine side, (page, False) = All
PAGE_TIPS = {
    ("Relics", True): "Your relics. Right-click to copy them, send them to Trade Chat or host them in VRC.",
    ("Relics", False): "Every relic. Search for one (Axi C6), a few (C6, A1, V9), or a part or frame (chroma).",
    ("Prime Parts", True): "Your prime parts. Click one for its price history and relics. Right-click for WTS messages for your spares.",
    ("Prime Parts", False): "What every prime part sells for. Click one for its price history and which relics drop it.",
    "Sets": "Click a set for its parts and price history. Right-click for WTS messages for your spares.",
    "Mods": "Click a mod for its price history, or its picture to see what it does. Spare = extras you aren't using. Right-click for WTS messages.",
    "Arcanes": "Click an arcane for its price history, or its picture to see what it does. Spare = extras once you have a maxed one.",
    "Rivens": "Your unveiled rivens at R8, every stat graded S to F. Double-click to see that weapon's rivens on warframe.market.",
    "Misc": "Everything else you can trade. Right-click for WTS messages for your spares.",
    "Insights": "Are prices up or down, and why. Click a box for its graph.",      # (its other views: INSIGHT_TIPS)
    "Planner": "Sets you're close to finishing, and the relics that can finish them. Double-click one to open it on Sets.",      # (and PLAN_TIPS)
    "Listings": "What you're selling on warframe.market, next to the cheapest seller who's online right now.",
    "Trade Chat": "Click an item to leave it out. Then hit Copy next and paste it in game (Ctrl+V).",
    "Trade Watch": "Watches your screen while you play. Shows what the stuff in a trade is worth, and who in chat wants to buy what you have.",
    "Relic Runs": "Paste hosts' messages, or primes like  Vaub, Limbo, Nek & Boar,  to see which runs you have relics for.",
    "Trades": "Your trades from Warframe's log and AlecaFrame, rated Bad to Great by what the price was that day. Click one to see what was in it.",
    "Stats": "What you have, and what came in and went out. Click a box for its graph, hover over the graph for exact numbers.",
}
CHAT_HELP = """Makes messages for trade chat. Pick a list at the top. What goes in is on the left, the messages are on the right.

Relics: every relic with a part worth your min or more. "up to 5p" = the most you can pay for one and still get a good deal. Prime parts: parts or whole sets worth that much. If your min is 0, stuff without a price is in there too. It uses your saved prices, Check prices gets new ones.

Click an item to leave it out, click it again to put it back.

Sellers = how many people are selling it on warframe.market (updates once a day). 'Most sellers first' puts common stuff in the first messages and rare stuff at the end.

More filters: type (for relics, only parts of that type count), vaulted or not, and Popular (relics). Popular only shows the easiest relics to find for each part: the one with the most trades in 90 days and the one with the most sellers. Relics under the min sellers (8 to start with) are left out. If you leave one out, the next one takes its place.

My warframe.market listings: what you're selling there, e.g. 'WTS [Sobek Cronican] 500p [Lanka Satiata] 200p'. For your rivens, pick Rivens in its list. Only 5 fit in one message, that's trade chat's limit.

Custom messages: type your own, one per line. They go out exactly how you type them. Untick one on the right to save it for later. It won't get sent, and you click it to put it back. Lists you send here from other pages go in there too. Untick Add prices if you only want the names.

THE MESSAGES
They always fit in trade chat (180 characters, and the game counts every [link] as 6 extra). Click one to copy it, or press Copy next, then paste it in game with Ctrl+V.

Short names (relics): Lith C3,C4,C8 Meso C4,K4. Fits a lot more in one message, but they aren't links in game. If you want one price for all of them, put something like 6:15p (15p for any 6) in End.

Every list remembers its own Start and End text, order, Add prices and Short names."""
AUTOPOST_HELP = """Auto-post puts your messages in trade chat for you. It needs AutoHotkey v2 (free, autohotkey.com). You can change the keys in Settings.

Before you start: in Warframe, open chat, go to the Trade tab, then close chat.

{last}  -  show the last message sent
{next}  -  send the next message
{auto}  -  automatic posting on / off
{restart}  -  back to message 1
{quit}  -  quit auto-post

{next} sends right away. In trade chat, don't press it more than once every 2 minutes, the game drops messages sent sooner. In a DM, tap it once per message to send your whole list.

{auto} posts one message about every 2 minutes while you're not typing, and stops after 30 minutes. You don't have to be in Warframe. It switches to the game for each message, then back to what you were doing, so you still get AlecaFrame's Discord alerts. Borderless Fullscreen makes that instant.

It goes through your messages in order, then starts over. If you change the list, it starts from the top with the new one.

Heads up: Warframe's rules don't allow automation that plays for you. {auto} posts by itself, so use it at your own risk, and only while you're watching. Try {next} once first and check that the message shows up in Trade."""
WHISPER_HELP = """Every time you press {next} in game it sends one whisper: opens chat, pastes it and presses Enter. Nothing gets sent unless you press it.

It only whispers buyers on your list, in the order you added them, and stops when the list is empty. Press Add on a line to add someone, click their number to take them off. A ✓ means they already got theirs.

Change what it says under Options, with or without the price. {last} shows the last whisper. After each one you see who's next, and it tells you if their message is over 3 minutes old.

If a whisper switches chat to that player's tab, go back to Trade so Buyers can keep reading. While '{next} sends my list' is ticked, {next} and {auto} don't post your Trade Chat messages.

Needs AutoHotkey v2 (free, autohotkey.com), and you have to be in Warframe when you press it. Start it now?"""
WHISPER_NOW_HELP = """Send whispers that buyer right away. It switches to Warframe, opens chat, pastes the whisper and sends it. One click = one whisper, only to them. Click a few and they go out one after the other.

After the last one it goes back to the window you clicked in. If you had something typed in chat, it gets cleared.

If chat is open but the text box isn't selected, it clicks the box first.

If Warframe isn't running, chat is closed or you're in a loading screen, nothing gets sent. The buyer stays on your {next} list, and you can send it by pressing {next} in game.

If a whisper switches chat to that player's tab, go back to Trade so Buyers can keep reading.

If you'd rather pick your buyers first and send with {next}, untick 'Send right away' under Options. The button is Add then. While '{next} sends my list' is ticked, {next} and {auto} don't post your Trade Chat messages.

Needs AutoHotkey v2 (free, autohotkey.com). Send this one now?"""
# Trade Chat's big button and tip depend on what you're listing
CHAT_LOAD_RIVENS = "Load my rivens"
CHAT_LOAD_LISTINGS = "Load my listings"
CHAT_TIP_LISTINGS = ("What you're selling on warframe.market (put your name there in Settings). Press Load my listings, then Copy next or Auto-post.")
CHAT_TIP_RIVENS = ("The rivens you're selling on warframe.market (put your name there in Settings). Press Load my rivens, then Copy next or "
                   "Auto-post.")
CHAT_TIP_CUSTOM = "Type your own messages, one per line. They go out exactly how you type them, with Copy next or Auto-post."
# The buttons over Trade Chat: (name, its lists in core.CHAT_KINDS, tip)
CHAT_LISTS = [("Relics", [core.CHAT_KINDS[0]], "Relics with a part worth your min or more"),
              ("Prime parts", ["Prime parts", "Prime sets"], "Parts or whole sets worth your min or more"),
              ("Custom messages", [core.CUSTOM_KIND], "Your own messages, and anything you send here from other pages"),
              ("My warframe.market listings", [core.LISTINGS_KIND, core.RIVEN_KIND],
               "Everything you're selling on warframe.market, rivens too, ready to post in chat")]
CHAT_PARTS = ["Parts", "Whole sets"]
CHAT_MY_ITEMS = ["All items", *core.LISTING_SHOW[1:], "Rivens"]       # (core.LISTING_SHOW with rivens at the end)
QUICK_START = """Reliquary shows what your relics, prime parts and other Warframe stuff are worth, going by what they actually sell for on warframe.market.

EVERY PAGE WORKS THE SAME
•  Pick a page on the left. Mine = what you have, All = everything.
•  You see the saved prices. Check prices (top right) gets today's, for every page at once.
•  Right-click a list to copy it or send it to Trade Chat. Click a column title to sort.
•  ⓘ explains the page. Hover over it, or click it to keep the text open.

FIRST TIME
1.  Settings, AlecaFrame: tick "Read AlecaFrame's saved inventory", and paste your public token for your trades and stats. Then press Sync AlecaFrame (bottom left).
     No AlecaFrame? On Relics: More, then "Load a relic list from a file…" (one per line, like "Axi A1 x3").
2.  Press Check prices to get today's prices.

WHERE TO FIND STUFF
•  What are my relics worth?  Relics, Mine
•  Is this relic worth buying?  Relics, All: type it in (Axi A1). Pay up to = the most you can pay and still get a good deal
•  What can I sell?  Sets, Mods, Arcanes, Rivens, Misc: right-click for WTS messages
•  Are prices up or down? What should I sell before Varzia has it?  Insights
•  Which relics finish a set? What's worth ranking up? What goes to Baro or into Vosfor?  Planner
•  Is somebody cheaper than me on warframe.market?  Listings
•  Is this riven worth buying?  Rivens: Check a riven
•  I need WTB / WTS messages  Trade Chat
•  Is this trade good? Who wants to buy my stuff?  Trade Watch, it reads your screen
•  Which relic runs can I join?  Relic Runs: paste the hosts' messages
•  Were my trades good? Where did my plat go? What's all my stuff worth?  Trades, Stats

Help (bottom left) opens this again."""
REST_MAX_AGE = 7 * 86400  # Mods, Sets...: prices under your minimum that wait longer than this are asked about
LOOKUP_DELAY_MS = 700  # Relics > All checks live prices this long after you stop typing
LISTINGS_MIN_AGE = 60  # seconds before Check prices reads your warframe.market listings again
DATA_MAX_AGE = 3600  # keep the item list + drop tables in memory this long (seconds)

LATER_COL = ("later", "In 6 months", 100, "center", True)      # core.long_term: "38p (+41%)"; sorts by the change
PART_COLS = [  # (id, heading, width, anchor, numeric)
    ("name", "Part", 220, "w", False),
    ("steady", "Price", 50, "center", True),
    ("vs", "× min", 50, "center", True),           # price ÷ your minimum: 2× and up is bold
    ("trend", "Trend", 52, "center", True),        # 2 weeks
    ("outlook", "Outlook", 122, "w", False),       # core.outlook: Resurgence, new price level, high / falling
    LATER_COL,
    ("sold", "Sold/wk", 56, "center", True),
    ("have", "Have", 46, "center", True),          # copies of the part itself (AlecaFrame's lastData.dat)
    ("relics", "Relics", 50, "center", True),      # relics you have that drop it
    ("ducats", "Ducats", 52, "center", True),
    ("vaulted", "Vaulted", 68, "center", False),
    ("age", "Checked", 70, "center", True),
]
SELL_HELP = ("Good to sell now = your spares that are selling high right now: at least 15% over what they usually sold for in the last year, and "
             "close to the year's highest. Only stuff worth 10p or more that sells 10 or more a week. (+29p) = 29p more than usual. Down from 34p = "
             "it was 34p in the last 30 days, those come after the ones that are at their top now. New stuff from the last 2 months that's getting "
             "cheaper counts too. \"All-time high\" goes back as far as the saved prices do, Sep 2021 at most.\n\n"
             "Tested on 5 years of prices: 7 out of 10 were cheaper a month later (anything else: 5 out of 10). At their top it was 3 out of 4, "
             "already down from it 6 out of 10. Works best for mods, arcanes and relics, and worst for sets. No promises though, a high price can "
             "still go higher.\n\nVarzia sells it from Jan 7 = your spares of what she's selling next show up too, no matter the price. That "
             f"usually makes sets about {core.VARZIA_DROP[True]:.0%} cheaper and parts about {core.VARZIA_DROP[False]:.0%}.\n\n"
             "Hold = it's projected to go up (or its set is, see In 6 months), so it's left out even if the price is high. About 8 out of 10 of "
             "those were even higher 6 months later.")
SELL_TIP = "Only spares that are selling high right now, best first. The ⓘ says how it picks them"
SELL_HELP_RELICS = ("Good to sell now = your relics that are selling high right now, going by the Intact price: 30% or more over what they usually "
                    "sold for in the last year, and close to the year's highest. This is about the relic itself, not what's in it, so Worth at "
                    "least doesn't count here. Only relics that sell well and get you 10p or more, with up to 6 in a trade.\n\n"
                    "Tested on 5 years of prices: 7 out of 10 were cheaper a month later (others: 4 out of 10). No promises though.")
SELL_HELP_RIVENS = ("Good to sell now = trash rivens for that weapon sell for 30% or more over their usual price of the last year, going by "
                    "Warframe's own weekly numbers. It's about trash rivens, but if people want the weapon it helps a good roll too. In the past "
                    "year these were cheaper again a month later more than 8 out of 10 times.")
OUTLOOK_HELP = ("Outlook = where the price is probably going. Hover over it for more.\n   Resurgence → Jan 7 = Varzia has it until then. Usually "
                "low while she does, goes up after\n   ↓ Varzia from Jan 7 = she's selling it from then, so it'll probably get cheaper. Sell your "
                "spares before that\n   ↓ new: ~9p in 2 wk = came out in the last 2 months. New primes drop fast, the last release lost about half "
                "in 2 weeks. Hover for the 1 and 2 month guesses\n   ▼45% Dec 10 = dropped that day and stayed there. The price shown is since "
                "then, not the old avg\n   ↑ high = way over its 30 day avg. 69% of these came back down\n   ↓ falling = way under its 30 day avg. "
                "Only 44% of these came back up\n   Steady = close to its 30 day avg\nYou can't predict day to day moves. Tested on 3 months of "
                "warframe.market history, and nothing beat 'it stays about the same'. Needs the Steady price (Settings).")
LATER_HELP = ("In 6 months = what it'll probably sell for by then, and how much that is up or down. Click one to see 3 months too, and the range 8 "
              "out of 10 older primes ended up in. It only guesses when older primes almost all did the same thing:\n   In their first year = they "
              "get cheaper\n   Around when they get vaulted = they go up\n   Right after Varzia sold them for the first time = they come back up\n"
              "For everything else it says can't tell. Tested on 5 years of prices: about 9 out of 10 went the way it says. How far is harder to "
              "say, and an update can change everything.")
PART_HELP = ("Price = what it's been selling for lately (Steady price, 7 day average)\n× min = the price compared to your min (2.0× = twice your "
             "min). Parts worth 2× or more are bold.\nTrend = the price now vs two weeks ago (+12% = going up, -8% = going down)\nSold/wk = how "
             "many sold on warframe.market in the last 7 days\nHave = how many you have (from AlecaFrame's saved inventory)\nRelics = how many "
             "relics you have that can drop it\nVaulted = Yes if you can't farm any relic with this part anymore, No if you can, Resurgence if "
             f"Varzia is selling one right now\nChecked = how old the price is\n{core.THIN_NOTE}.\n\n"
             f"{OUTLOOK_HELP}\n\n{LATER_HELP}\n\nClick a relic next to the list to see what's in it, and a part in there to open that one.\n\n"
             "Click a column title to sort. Double-click a part to open it on warframe.market. If the window is narrow, some columns are hidden.")
RELIC_COLS = [
    ("relic", "Relic", 80, "center", False),
    ("rarity", "Rarity", 72, "center", False),
    ("intact", "Int", 54, "center", True),      # drop chance
    ("radiant", "Rad", 54, "center", True),
    ("status", "Vaulted", 74, "center", False),
]
SELL = "Good to sell now"
SELL_COL = ("sell", SELL, 200, "w", True)               # why: "highest in 2 years (+29p)"; sorts best first, like a number
MINE_COLS = [  # the inventory: every relic you own
    ("relic", "Relic", 85, "center", False),
    ("match", "Matches", 190, "w", False),      # parts matching a part / frame search; hidden otherwise
    ("qty", "Have", 50, "center", True),
    ("int", "Int", 45, "center", True),
    ("exc", "Exc", 45, "center", True),
    ("fla", "Flaw", 45, "center", True),
    ("rad", "Rad", 45, "center", True),
    ("best", "Best part", 230, "w", False),
    ("price", "Price", 54, "center", True),
    ("outlook", "Outlook", 124, "w", False),       # the most valuable part's
    ("rarity", "Rarity", 72, "center", False),
    ("ev", "Avg/crack", 70, "center", True),
    ("ev_rad", "Avg Rad", 64, "center", True),
    ("status", "Vaulted", 74, "center", False),
    SELL_COL,
]
TRADE_COLS = [
    ("when", "When", 130, "w", False),          # Dec 1  19:02
    ("with", "With", 120, "w", False),
    ("gave", "You gave", 190, "w", False),      # (these two share their width by what's in them: App._share_width)
    ("got", "You got", 190, "w", False),
    ("plat", "Plat", 55, "center", True),
    ("each", "Paid/relic", 72, "center", True),
    ("best", "Best part", 72, "center", True),
    ("ev", "Avg/crack", 72, "center", True),
    ("ev_rad", "Avg Rad", 64, "center", True),
    ("market", "Market", 64, "center", True),
    ("vs", "vs market", 76, "center", True),
    ("deal", "Rank", 62, "center", False),
]
TRADE_SHOW = ["All trades", "Sales", "Buys", "Relic trades"]
TRADE_RELICS = TRADE_SHOW[-1]
TRADE_SORTS = ["Newest first", "Most plat", "Best deals", "Worst deals"]      # the cards' order (the table: its titles)
TRADE_NOT_IN = {"Sales": ("each", "best", "ev", "ev_rad"), TRADE_RELICS: ("market", "vs")}   # columns with nothing to say there
CHAT_ITEM_COLS = [
    ("name", "Item", 230, "w", False),
    ("type", "Type", 130, "center", False),
    ("best", "Best part", 260, "w", False),
    ("price", "Price", 60, "center", True),
    ("pay", "Pay up to", 70, "center", True),
    ("sellers", "Sellers", 65, "center", True),
    ("trades", "Trades 90d", 82, "center", True),
    ("status", "Vaulted", 70, "center", False),
]
DEAL_ORDER = {d: i for i, d in enumerate(core.DEAL_LEVELS)}
LOOKUP_COLS = [
    ("relic", "Relic", 85, "center", False),
    ("match", "Matches", 190, "w", False),
    ("own", "Have", 50, "center", True),
    ("best", "Best part", 240, "w", False),
    ("price", "Price", 60, "center", True),
    ("outlook", "Outlook", 124, "w", False),       # the most valuable part's
    ("rarity", "Rarity", 75, "center", False),
    ("ev", "Avg/crack", 70, "center", True),
    ("ev_rad", "Avg Rad", 64, "center", True),
    ("pay", "Pay up to", 105, "center", True),
    ("status", "Vaulted", 75, "center", False),
]
RUN_COLS = [  # Relic Runs: host messages pasted from recruiting chat
    ("host", "Host", 110, "w", False),
    ("relic", "Relic", 80, "center", False),
    ("ref", "Ref", 58, "center", False),
    ("method", "Method", 60, "center", False),
    ("cycles", "Cycles", 55, "center", True),
    ("missions", "Missions", 66, "center", True),
    ("slots", "Slots", 50, "center", False),
    ("have", "You have", 110, "center", False),
    ("what", "What to do", 200, "w", False),
    ("best", "Best part", 200, "w", False),
    ("price", "Price", 54, "center", True),
    ("ev", "Avg/crack", 68, "center", True),
    ("alts", "Also in", 120, "center", False),     # other relics with the best part
    ("status", "Vaulted", 74, "center", False),
]
PRIME_LIST_COLS = [  # Relic Runs, when the paste is a list of Primes ("Vaub, Limbo, Nek ... Boar & Vectis")
    ("relic", "Relic", 90, "center", False),
    ("own", "Have", 50, "center", True),
    ("have", "By refinement", 140, "center", False),
    ("name", "Parts from the list  (ducats · Intact chance)", 420, "w", False),
    ("ducats", "Ducats", 60, "center", True),
    ("status", "Vaulted", 65, "center", False),
]
DUCAT_CHOICES = {"65+ ducats": 65, "100 ducats": 100, "Any part": 0}
COMPARE_COLS = [  # Relics > Compare with a friend: relics you could run together
    ("relic", "Relic", 85, "center", False),
    ("me", "You", 130, "center", False),
    ("them", "Them", 130, "center", False),
    ("best", "Best part", 230, "w", False),
    ("price", "Price", 60, "center", True),
    ("rarity", "Rarity", 75, "center", False),
    ("ev", "Avg/crack", 70, "center", True),
    ("ev_rad", "Avg Rad", 64, "center", True),
    ("status", "Vaulted", 70, "center", False),
]
TOOL_COLS = [  # My tools > Organize…
    ("name", "Name", 170, "w", False),
    ("button", "Pinned", 70, "center", False),
    ("path", "File or address", 380, "w", False),
]
RUN_ALT_COLS = [  # other relics with a run's most valuable part
    ("relic", "Relic", 90, "center", False),
    ("own", "Have", 50, "center", True),
    ("have", "By refinement", 140, "center", False),
    ("intact", "Int", 54, "center", True),
    ("radiant", "Rad", 54, "center", True),
    ("status", "Vaulted", 74, "center", False),
]
RUN_RANK = {"ready": 0, "refine": 1, "short": 2, "higher": 3, "none": 4}  # default order: best first
REF_SHORT = {"Intact": "Int", "Exceptional": "Exc", "Flawless": "Flaw", "Radiant": "Rad"}


def short_refs(text):
    """'2 Radiant + refine 18 to Radiant' -> '2 Rad + refine 18 to Rad' (narrow columns)."""
    return re.sub(r"\b(Intact|Exceptional|Flawless|Radiant)\b", lambda m: REF_SHORT[m.group(1)], text)


LOOKUP_PART_COLS = [
    ("name", "Part", 240, "w", False),
    ("rarity", "Rarity", 72, "center", False),
    ("intact", "Int", 54, "center", True),      # drop chance
    ("radiant", "Rad", 54, "center", True),
    ("price", "Price", 54, "center", True),
    ("outlook", "Outlook", 124, "w", False),
    ("ducats", "Ducats", 54, "center", True),
    ("age", "Checked", 72, "center", True),
]
HISTORY_COLS = [  # one row per relic per update; rows from the same update share a shade
    ("when", "When", 140, "center", True),
    ("source", "From", 95, "center", False),
    ("relic", "Relic", 90, "center", False),
    ("change", "Change", 65, "center", True),
    ("what", "What happened", 170, "w", False),
    ("refs", "Refinements", 200, "w", False),
    ("best_price", "Best part", 75, "center", True),
]
# In a window too narrow for all of a table's columns, these are left out, first one first (App._fit)
GIVE_WAY = [
    (PART_COLS, ("vs", "age", "ducats", "relics", "vaulted", "later", "trend")),
    (MINE_COLS, ("ev_rad", "outlook", "rarity", "ev", "status", "fla", "exc")),
    (LOOKUP_COLS, ("ev_rad", "outlook", "rarity")),
    (LOOKUP_PART_COLS, ("outlook", "age")),
    (TRADE_COLS, ("ev_rad", "ev", "best", "each", "market", "plat")),
    (RUN_COLS, ("status", "missions", "alts", "cycles")),
]


def ago(minutes):
    if minutes is None:
        return ""
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 1440:
        return f"{minutes // 60} h ago"
    return f"{minutes // 1440} d ago"


def how_long(seconds):
    """'about 45 s' / 'about 3 min'."""
    return f"about {seconds:.0f} s" if seconds < 60 else f"about {int(seconds / 60 + 0.5)} min"


def worth_range(least, under):
    """Worth at least / under, as they count together: a maximum that isn't over the minimum turns the minimum off
    (under 10 with at least 25 = everything under 10, not nothing)."""
    return (None if least is not None and under is not None and under <= least else least), under


HIGH_RATIO = 2   # Prime Parts: a part worth this many times your minimum is shown bold


REFINEMENTS = ["Intact", "Exceptional", "Flawless", "Radiant"]
REFINE_FILTERS = ["Any refinement"] + REFINEMENTS

VAULTED_ANY = ["Vaulted or not", "Vaulted", "Not vaulted"]   # the same drop-down on every list that has it


def vaulted_pick(choice, vaulted):
    """Does a relic / part pass the vaulted drop-down? Resurgence counts as vaulted; unknown is never hidden."""
    return choice == VAULTED_ANY[0] or vaulted is None or (choice == VAULTED_ANY[1]) == bool(vaulted)


def vaulted_text(v):
    """Yes / No / ? / Resurgence, for the Vaulted column. (Until when is in Outlook: 'Resurgence → Jan 7'.)"""
    return core.VAULTED_TEXT[v].split(" to ")[0]


NO_PRIMES = "Didn't find any primes in that"
SEARCH_TIP = ("A relic (C6, Axi C6), a few (C6, A1, V9), an era (Axi) or a part / frame (chroma, axi chroma)")

STAT_RANGES = {"Last 24 hours": 1, "Last 7 days": 7, "Last 30 days": 30, "Last 90 days": 90, "All time": None}
STAT_SHORT = {"Last 24 hours": "24 h", "Last 7 days": "7 days", "Last 30 days": "30 days", "Last 90 days": "90 days",
              "All time": "All"}
STAT_FROM = "Where from"
TRADE_BEST = "Best sellers"
TRADE_TIP_BEST = "What sells best for you. You only get so many trades a day, so it goes by plat per trade."
STAT_VIEWS = {"Amount": "What you had over time", "Gained / used": "What came in and went out per day",
              STAT_FROM: "What you sold, and what you spent your plat on"}
STAT_PAGES = {"Graphs": "Every stat over time", "Week": "One week at a glance: plat, trades, relics and your biggest sales",
              "Worth": "What all your stuff is worth, and when you'll hit your plat goal"}


def fmt_num(v):
    """Compact axis numbers: 352.6M, 1.7M, 928k, 4,738, 58."""
    a = abs(v)
    if a >= 1e9:
        return f"{v / 1e9:.1f}B"
    if a >= 1e6:
        return f"{v / 1e6:.1f}M"
    if a >= 1e4:
        return f"{v / 1e3:.0f}k"
    return f"{v:,.0f}" if a >= 1000 or v == int(v) else f"{v:g}"


def nice_ticks(lo, hi, n=5):
    """Round gridline values covering lo..hi, e.g. 2400..5000 -> 2000, 3000, 4000, 5000."""
    import math
    if hi == lo:
        lo, hi = lo - (abs(lo) * 0.1 or 1), hi + (abs(hi) * 0.1 or 1)
    raw = (hi - lo) / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    start, end = math.floor(lo / step) * step, math.ceil(hi / step) * step
    ticks, t = [], start
    while t <= end + step / 1000:
        ticks.append(round(t, 10))
        t += step
    return ticks


def chat_key(r):
    """What 'Leave out' remembers for a Trade Chat row: the item itself (and a mod's rank), never the
    text shown for it - 'Gyre Prime Set  x5' is still Gyre Prime Set."""
    return f"{r.get('slug') or r['name']}|{r.get('rank') or ''}"


def trend_text(pct):
    """+12% / −8% / 0% - the Unicode minus sorts like '-' (num_key)."""
    if pct is None:
        return ""
    return "0%" if pct == 0 else f"{pct:+d}%".replace("-", "−")


def plat_text(plat):
    """A price in whole plat, to the half under 10: '62', '2.5'."""
    return f"{plat:,.0f}" if plat >= 10 else f"{round(plat * 2) / 2:g}"


def star(value, thin):
    """Show a price, with * when it came from too few orders / sales."""
    if value is None:
        return ""
    mark = "*" if thin else ""
    return f"{value:g}{mark}" if isinstance(value, float) else f"{value}{mark}"


RARITY_ORDER = {"Common": 0, "Uncommon": 1, "Rare": 2}


def num_key(s):
    s = str(s).strip().rstrip("*%↓×").replace(",", "").replace("−", "-")
    if s == "just now":
        return 0.0
    for unit, mult in ((" min ago", 1), (" h ago", 60), (" d ago", 1440)):
        if s.endswith(unit):
            return float(s[: -len(unit)]) * mult
    try:
        return float(s.split("/")[0].strip())
    except ValueError:
        m = re.match(r"-?\d+(?:\.\d+)?", s)            # '45p', '1 (rank up)', '2 of 9'
        return float(m[0]) if m else float("-inf")


# ---------------------------------------------------------------- themes

PALETTES = {
    "light": dict(bg="#f3f3f3", panel="#e6e6e6", field="#ffffff", fg="#1b1b1b", muted="#5c5c5c",
                  border="#c4c4c4", hover="#dadada", select="#cde4f7", select_fg="#000000",
                  accent="#2f6fd6", link="#1a5fb4", green="#1a7f37", orange="#b05a00",
                  grey="#8a8a8a", red="#c62828", tip_bg="#ffffe0", band="#eef1f6",
                  accent_hi="#2559b0", side="#e7eaef", side_hi="#d9dee6",
                  tier50="#b26a00", tier40="#7b3fbf", tier30="#1f6fbf", tier20="#2e7d32"),
    "dark": dict(bg="#1e1f22", panel="#2b2d31", field="#26272b", fg="#e3e5e8", muted="#9a9ea6",
                 border="#3b3e44", hover="#35373c", select="#34507a", select_fg="#ffffff",
                 accent="#5b8def", link="#7aa7ff", green="#57c97f", orange="#f0a050",
                 grey="#7d828b", red="#ff6b6b", tip_bg="#3a3c42", band="#303238",
                 accent_hi="#4a7bdb", side="#17181b", side_hi="#26282d",
                 tier50="#f2b84b", tier40="#c39bff", tier30="#7ab8ff", tier20="#6fcf7f"),
}
THEME_CHOICES = [("Match Windows", "system"), ("Light", "light"), ("Dark", "dark")]
_mode = "light"


def current_mode():
    return _mode


def system_prefers_dark():
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def resolve_mode(setting):
    return ("dark" if system_prefers_dark() else "light") if setting == "system" else setting


def dark_titlebar(win, dark):
    """Windows 10/11: make the window's title bar match the theme."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (newer / older builds)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0:
                break
        # Windows 10 only repaints the title bar when the window changes between in front and not (hiding it and showing it again
        # does it too, but that's a flash; d, Dec 23)
        front = ctypes.windll.user32.GetForegroundWindow() == hwnd
        for on in (not front, front):
            ctypes.windll.user32.SendMessageW(ctypes.c_void_p(hwnd), 0x0086, int(on), 0)         # WM_NCACTIVATE
    except Exception:  # noqa: BLE001 - purely cosmetic
        pass


TREE_ROW = 26             # the height of a table's row
NUM_GAP = 12              # tables: empty space between a number and the text beside it ('6 Atlas Prime' read like six of them)
TEXT_MOST, NUM_MOST = 1.5, 1.3      # tables in a wide window: a text and a number column get at most this many times their
#                                     width, so a price stays near its name. The rest of the window stays empty
LONG_COLS = {"msg": 99, "path": 99, "gave": 2.5, "got": 2.5}         # ...but these can use more


def style_ttk(root, mode):
    """Style every ttk widget for 'light' or 'dark'. Plain tk widgets are handled by the App."""
    global _mode
    _mode = mode
    p = PALETTES[mode]
    st = ttk.Style(root)
    st.theme_use("clam")  # the only built-in theme that takes custom colours everywhere
    st.configure(".", background=p["bg"], foreground=p["fg"], fieldbackground=p["field"],
                 bordercolor=p["border"], lightcolor=p["bg"], darkcolor=p["bg"], troughcolor=p["panel"],
                 focuscolor=p["accent"], selectbackground=p["select"], selectforeground=p["select_fg"],
                 insertcolor=p["fg"], arrowcolor=p["fg"])
    st.map(".", foreground=[("disabled", p["grey"])], background=[("disabled", p["bg"])])
    st.configure("TButton", background=p["panel"], lightcolor=p["panel"], darkcolor=p["panel"], padding=(10, 4))
    st.map("TButton", background=[("disabled", p["bg"]), ("pressed", p["border"]), ("active", p["hover"])],
           lightcolor=[("active", p["hover"])], darkcolor=[("active", p["hover"])])
    made = root.__dict__.setdefault("_ticks", {})         # each theme's pictures, once (Tk doesn't keep them)
    if mode not in made:
        off, on = made[mode] = tick_images(root, p)
        st.element_create(f"{mode}tick.indicator", "image", off, ("selected", on), width=21, sticky="w")
    st.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        (f"{mode}tick.indicator", {"side": "left", "sticky": ""}),
        ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
            ("Checkbutton.label", {"sticky": "nswe"})]})]})])
    st.configure("TCheckbutton", indicatorbackground=p["field"], indicatorforeground=p["fg"])
    st.map("TCheckbutton", background=[("active", p["bg"])],
           indicatorbackground=[("selected", p["accent"]), ("active", p["hover"])],
           indicatorforeground=[("selected", "#ffffff")])
    for w in ("TEntry", "TSpinbox", "TCombobox"):
        st.configure(w, fieldbackground=p["field"], foreground=p["fg"], background=p["panel"],
                     lightcolor=p["field"], darkcolor=p["field"])
        st.map(w, fieldbackground=[("readonly", p["field"]), ("disabled", p["bg"])],
               foreground=[("readonly", p["fg"])], bordercolor=[("focus", p["accent"])],
               selectbackground=[("readonly", p["field"])], selectforeground=[("readonly", p["fg"])])
    st.configure("Treeview", background=p["field"], fieldbackground=p["field"], foreground=p["fg"],
                 rowheight=TREE_ROW, bordercolor=p["field"], lightcolor=p["field"], darkcolor=p["field"], borderwidth=0)
    st.map("Treeview", background=[("selected", p["select"])], foreground=[("selected", p["select_fg"])])
    st.configure("Treeview.Heading", background=p["field"], foreground=p["muted"], relief="flat", padding=(4, 6),
                 lightcolor=p["field"], darkcolor=p["border"], bordercolor=p["field"], font=ui_font(9, "bold"))
    st.map("Treeview.Heading", background=[("active", p["hover"])])
    # a row's first column (arrow, picture) without Tk's dotted focus box: there's no text in it, so the box
    # was a tiny one beside the picture of the selected row
    text = ("Treeitem.text", {"side": "left", "sticky": ""})
    image = ("Treeitem.image", {"side": "left", "sticky": ""})
    st.layout("Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [
        ("Treeitem.indicator", {"side": "left", "sticky": ""}), image, text]})])
    # tables with a picture in front of each row (part type / relic era): a little taller, and no space
    # kept for the open / close arrow, which they don't have
    st.configure("Icon.Treeview", rowheight=ICON_ROW)
    st.configure("Buy.Treeview", rowheight=BUY_ROW)
    st.configure("BuyTall.Treeview", rowheight=BUY_ROW_TALL)
    st.layout("Icon.Treeview.Item", [("Treeitem.padding", {"sticky": "nswe", "children": [image, text]})])
    # the pages: a notebook without its row of tabs (the sidebar opens them)
    st.layout("Pages.TNotebook", [("Notebook.client", {"sticky": "nswe"})])
    st.layout("Pages.TNotebook.Tab", [])
    st.configure("Pages.TNotebook", background=p["bg"], bordercolor=p["bg"], lightcolor=p["bg"], darkcolor=p["bg"],
                 borderwidth=0, tabmargins=0, padding=0)
    # the sidebar: a shade off the page; the open page bold on the selection colour, Trade Watch green while it's on
    st.configure("Side.TFrame", background=p["side"])
    st.configure("SideHead.TLabel", background=p["side"], foreground=p["muted"], font=ui_font(8, "bold"),
                 padding=(10, HEAD_GAP, 0, 3))
    st.configure("SideNote.TLabel", background=p["side"], foreground=p["muted"], font=ui_font(8), padding=(10, 0))
    for name, back, fore, over, weight in (
            ("Nav", p["side"], p["fg"], p["side_hi"], None),
            ("Tool", p["side"], p["fg"], p["side_hi"], None),
            ("NavOpen", p["select"], p["select_fg"], p["select"], "bold"),
            ("NavLive", p["side"], p["green"], p["side_hi"], "bold")):
        st.configure(f"{name}.TButton", background=back, foreground=fore, lightcolor=back, darkcolor=back,
                     bordercolor=back, anchor="w", padding=(10, NAV_PAD), font=ui_font(10, weight))
        st.map(f"{name}.TButton", background=[("pressed", over), ("active", over)],
               foreground=[("disabled", p["grey"])], lightcolor=[("active", over)], darkcolor=[("active", over)],
               bordercolor=[("active", over)])
    # your own tools there look like the pages, with their icon; no dotted box after a click, since none is "open"
    st.layout("Tool.TButton", [("Button.border", {"sticky": "nswe", "border": "1", "children": [
        ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})]})])
    st.map("Tool.TButton", bordercolor=[("active", p["side_hi"]), ("focus", p["border"])])
    st.configure("Tool.TButton", padding=(6, NAV_PAD - 2))
    # the page's title, and its Mine / All switch: two buttons side by side, the chosen one filled
    st.configure("Page.TLabel", font=ui_font(15, "bold"))
    for name, back, fore, over in (("Scope", p["bg"], p["muted"], p["hover"]),
                                   ("ScopeOn", p["select"], p["select_fg"], p["select"])):
        st.configure(f"{name}.TButton", background=back, foreground=fore, lightcolor=back, darkcolor=back,
                     bordercolor=p["border"], padding=(12, 3), font=ui_font(9, "bold" if name == "ScopeOn" else None))
        st.map(f"{name}.TButton", background=[("active", over)], lightcolor=[("active", over)],
               darkcolor=[("active", over)])
    st.configure("TLabelframe", background=p["bg"], bordercolor=p["border"])
    st.configure("TLabelframe.Label", background=p["bg"], foreground=p["fg"])
    st.configure("TProgressbar", background=p["accent"], troughcolor=p["panel"],
                 lightcolor=p["accent"], darkcolor=p["accent"], bordercolor=p["border"])
    for w in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
        st.configure(w, background=p["panel"], troughcolor=p["bg"], bordercolor=p["bg"],
                     lightcolor=p["panel"], darkcolor=p["panel"], arrowcolor=p["muted"])
        st.map(w, background=[("active", p["hover"])])
    st.configure("TPanedwindow", background=p["bg"])
    st.configure("Sash", sashthickness=6, gripcount=0, background=p["bg"])
    st.configure("Muted.TLabel", foreground=p["muted"])
    st.configure("Rule.TFrame", background=p["border"])
    st.configure("Group.TLabel", foreground=p["muted"], font=ui_font(8, "bold"))      # a small title over a group
    st.configure("Help.TLabel", foreground=p["link"])
    # the main action button: filled with the accent colour so it reads as "the" button
    st.configure("Accent.TButton", background=p["accent"], foreground="#ffffff", lightcolor=p["accent"],
                 darkcolor=p["accent"], bordercolor=p["accent_hi"], font=ui_font(10, "bold"), padding=(16, 6))
    st.map("Accent.TButton", background=[("disabled", p["panel"]), ("pressed", p["accent_hi"]),
                                         ("active", p["accent_hi"])],
           foreground=[("disabled", p["grey"])], lightcolor=[("active", p["accent_hi"])],
           darkcolor=[("active", p["accent_hi"])])
    # quiet buttons (Settings, ?): no frame until you hover
    st.configure("Ghost.TButton", background=p["bg"], foreground=p["muted"], lightcolor=p["bg"], darkcolor=p["bg"],
                 bordercolor=p["bg"], padding=(8, 4))
    st.map("Ghost.TButton", background=[("pressed", p["border"]), ("active", p["hover"])],
           foreground=[("active", p["fg"])], lightcolor=[("active", p["hover"])],
           darkcolor=[("active", p["hover"])], bordercolor=[("active", p["hover"])])
    # filters that are on or off, as small buttons: lit = you see those
    st.layout("Chip.TCheckbutton", st.layout("TButton"))
    st.configure("Chip.TCheckbutton", background=p["bg"], foreground=p["muted"], bordercolor=p["border"], relief="raised",
                 lightcolor=p["bg"], darkcolor=p["bg"], padding=(9, 2), font=ui_font(9))
    lit = mix(p["bg"], p["accent"], 0.22)
    st.map("Chip.TCheckbutton", background=[("selected", lit), ("active", p["hover"])],
           foreground=[("selected", p["fg"]), ("active", p["fg"])], indicatorcolor=[],
           bordercolor=[("selected", mix(p["bg"], p["accent"], 0.6))],
           lightcolor=[("selected", lit), ("active", p["hover"])], darkcolor=[("selected", lit), ("active", p["hover"])])
    # small buttons on a table's row (Trade Watch's Copy and +); RowOn: the buyer is on your list
    st.configure("Row.TButton", padding=(2, 0), font=ui_font(9), background=p["panel"], bordercolor=p["border"])
    st.configure("RowOn.TButton", padding=(2, 0), font=ui_font(9, "bold"), background=p["accent"], foreground="#ffffff",
                 lightcolor=p["accent"], darkcolor=p["accent"], bordercolor=p["accent_hi"])
    st.map("RowOn.TButton", background=[("active", p["accent_hi"])], lightcolor=[("active", p["accent_hi"])],
           darkcolor=[("active", p["accent_hi"])])
    # help: a quiet ⓘ next to what it explains
    st.configure("HelpChip.TLabel", background=p["bg"], foreground=p["link"], font=ui_font(11),
                 padding=(7, 1))
    st.configure("Empty.TLabel", background=p["field"], foreground=p["muted"], font=ui_font(10), padding=12)
    st.configure("Tip.TLabel", background=p["bg"], foreground=p["muted"], padding=(2, 2))
    # drop-down lists of comboboxes (created later) use the option database
    for k, v in (("background", p["field"]), ("foreground", p["fg"]),
                 ("selectBackground", p["select"]), ("selectForeground", p["select_fg"])):
        root.option_add(f"*TCombobox*Listbox.{k}", v)
    return p


# ---------------------------------------------------------------- pictures

NAV_PAD = 4          # space above and below a page's name in the sidebar (App._fit_side)
HEAD_GAP = 12        # space above a group's name there
ICON_ROW = 30        # row height of tables with icons
LIST_SHRINK = 5      # 128px art -> 26px in lists
BADGE_SHRINK = 3     # part icon on the card: ~43px
# a main blueprint ('Octavia Prime Blueprint'): warframe.market's icon for it is the word on a dark tile, unreadable
# small, so lists show the item itself, or these letters when there's no picture of it
BP_LETTERS = ("####  ####", "#   # #   #", "#   # #   #", "####  ####", "#   # #", "#   # #", "####  #")


def tick_images(root, p, size=15):
    """(unticked, ticked) box pictures in the theme's colours; the edges are smoothed by hand (4x4 samples)."""
    def seg(x, y, x0, y0, x1, y1):                        # distance from a point to a line
        t = max(0, min(1, ((x - x0) * (x1 - x0) + (y - y0) * (y1 - y0)) / ((x1 - x0) ** 2 + (y1 - y0) ** 2)))
        return ((x - x0 - t * (x1 - x0)) ** 2 + (y - y0 - t * (y1 - y0)) ** 2) ** 0.5

    def inside(x, y, inset, r):                           # in the box with rounded corners?
        a, b = inset + r, size - inset - r
        dx, dy = max(a - x, x - b, 0), max(a - y, y - b, 0)
        return (dx * dx + dy * dy) ** 0.5 <= r
    out = []
    for on in (False, True):
        img = tk.PhotoImage(master=root, width=size, height=size)
        edge, fill = (p["accent"], p["accent"]) if on else (p["grey"], p["field"])
        for row in range(size):
            for col in range(size):
                pts = [(col + (i + .5) / 4, row + (j + .5) / 4) for i in range(4) for j in range(4)]
                share = lambda f: sum(1 for x, y in pts if f(x, y)) / 16
                colour = mix(p["bg"], edge, share(lambda x, y: inside(x, y, 0, 3)))
                colour = mix(colour, fill, share(lambda x, y: inside(x, y, 1, 2)))
                if on:
                    colour = mix(colour, "#ffffff", share(lambda x, y: min(
                        seg(x, y, 3.6, 7.8, 6.4, 10.6), seg(x, y, 6.4, 10.6, 11.4, 4.8)) <= 0.95))
                img.put(colour, to=(col, row))
        out.append(img)
    return out


def tool_marks(root, p, size):
    """(start, open) pictures for tools without an icon: a triangle for a program, an arrow going out for a website."""
    def cross(x, y, x0, y0, x1, y1):                      # which side of a line is it on?
        return (x1 - x0) * (y - y0) - (y1 - y0) * (x - x0)

    def start(x, y):
        return cross(x, y, 8, 6.5, 18, 12) >= 0 and cross(x, y, 18, 12, 8, 17.5) >= 0 and x >= 8

    def out(x, y):
        return abs(x + y - 24) <= 1.3 and 7.5 <= x <= 16 or 8.5 <= x <= 17 and 7 <= y <= 9 or 15 <= x <= 17 and 7 <= y <= 15.5
    made, dot, grey = [], 24 / size, bytes.fromhex(p["muted"][1:])       # (the shapes are for 24 x 24)
    for shape in (start, out):
        rgba = bytearray()
        for row in range(size):
            for col in range(size):
                n = sum(1 for i in range(4) for j in range(4) if shape((col + (i + .5) / 4) * dot, (row + (j + .5) / 4) * dot))
                rgba += grey + bytes((n * 255 // 16,))
        made.append(tk.PhotoImage(master=root, data=base64.b64encode(core.png(size, size, rgba))))
    return made


def bp_letters(master, size):
    """'BP' in a grey that shows on light and dark rows."""
    img = tk.PhotoImage(master=master, width=size, height=size)
    dot = size // 13                                      # the two letters are 11 dots wide, 7 high
    left, top = (size - 11 * dot) // 2, (size - 7 * dot) // 2
    for y, line in enumerate(BP_LETTERS):
        for x, on in enumerate(line):
            if on == "#":
                img.put("#8a8f98", to=(left + x * dot, top + y * dot, left + (x + 1) * dot, top + (y + 1) * dot))
    return img


def is_blueprint(sub):
    """Is this part icon (core.part_art) the one of a main blueprint?"""
    return sub.endswith("/blueprint_128x128.png")


class Art:
    """warframe.market's pictures, shrunk for lists and the part card. A file not on disk yet is
    downloaded in the background (one at a time) and the app redraws when it lands ('art_ready')."""

    def __init__(self, app):
        self.app, self.photos, self.failed = app, {}, set()
        self.wanted, self.busy, self.lock = [], False, threading.Lock()

    def get(self, rel, shrink=1):
        """PhotoImage of asset `rel`, shrunk by a whole factor, or None (none, or still downloading)."""
        if not rel or rel in self.failed:
            return None
        key = (rel, shrink)
        if key in self.photos:
            return self.photos[key]
        path = core.image_file(rel)
        if not os.path.exists(path):
            self._want(rel, first=shrink == 1)
            return None
        try:
            img = tk.PhotoImage(master=self.app, file=path)
            if shrink > 1:
                img = img.subsample(shrink)
        except tk.TclError as e:
            logger.info("bad picture %s: %s", path, e)
            self.failed.add(rel)
            return None
        self.photos[key] = img
        return img

    def settled(self, rel):
        """Is this picture here, or known not to be had? Asks for it if not."""
        return self.get(rel) is not None or not rel or rel in self.failed

    def bigger(self, rel):
        """The picture at twice its size, or None."""
        key = (rel, -2)
        if key not in self.photos:
            img = self.get(rel)
            if img is None:
                return None
            self.photos[key] = img.zoom(2)
        return self.photos[key]

    def blueprint(self, thumb):
        """The list picture of a main blueprint: the item itself. None while it's still downloading."""
        item = self.get(thumb, LIST_SHRINK)
        if item is not None or thumb and thumb not in self.failed:
            return item
        if "BP" not in self.photos:
            self.photos["BP"] = bp_letters(self.app, -(-128 // LIST_SHRINK))
        return self.photos["BP"]

    def list_icon(self, kind, value):
        """The small picture in front of a table row: the part's type, or the relic's era."""
        if kind == "relic":
            rel = core.relic_art(value)
        else:
            thumb, rel = core.part_art(value)
            if is_blueprint(rel):
                return rel, self.blueprint(thumb)
        return rel, self.get(rel, LIST_SHRINK)

    def _want(self, rel, first=False):
        """first: the part you just clicked, so it goes before the lists' pictures."""
        with self.lock:
            if rel in self.wanted[:1] or rel in self.wanted and not first:
                return
            if rel in self.wanted:
                self.wanted.remove(rel)
            self.wanted.insert(1 if first else len(self.wanted), rel)      # 0 is being downloaded
            if self.busy:
                return
            self.busy = True
        threading.Thread(target=self._download, daemon=True).start()

    def _download(self):
        while True:
            with self.lock:
                if not self.wanted:
                    self.busy = False
                    return
                rel = self.wanted[0]
            ok = core.fetch_image(rel)
            with self.lock:
                self.wanted.remove(rel)
                if not ok:
                    self.failed.add(rel)
            self.app.q.put(("art_ready",))                # failed too: a blueprint then says 'BP'


class DrawnCards:
    """Mods and rivens as cards like the game's (reliquary_cards), without their words: LookView puts those on. Each one is drawn in the
    background when it's first asked for ('card_ready' when it's done)."""
    KEEP = 24

    def __init__(self, app):
        self.app, self.plans, self.done, self.photos, self.busy = app, {}, {}, {}, set()

    def facts(self, row):
        """What's on this row's card, or None for one that isn't drawn: arcanes and mods with a special frame."""
        return core.riven_card(row) if "pos" in row else core.mod_card(row["item"]) if row.get("tab") == "Mods" else None

    def get(self, row, high):
        """(its reliquary_cards.layout, the picture) at most `high` pixels high; (layout, None) while it's being drawn; None: there's none."""
        card = self.facts(row)
        if card is None:
            return None
        back = PALETTES[current_mode()]["panel"]
        key = repr((card, high, back))
        plan = self.plans.get(key)
        if plan is None:
            measure = lambda text, size, bold: text_width(self.app, text, card_font(size, bold))
            plan = reliquary_cards.layout(card, measure)
            if plan["size"][1] > high:
                plan = reliquary_cards.layout(card, measure, reliquary_cards.SCALE * high / (plan["size"][1] + 2))
            self.plans[key] = plan
        if key in self.done:
            made = self.done[key]
            if made is None:                             # no artwork to be had, or it couldn't be drawn
                return None
            if key not in self.photos:
                self.photos[key] = tk.PhotoImage(master=self.app, data=base64.b64encode(made))
            return plan, self.photos[key]
        if key not in self.busy:
            self.busy.add(key)
            threading.Thread(target=self._draw, args=(key, plan, card["art"], back), daemon=True).start()
        return plan, None

    def _draw(self, key, plan, rel, back):
        made = None
        try:
            art = core.card_art(rel, reliquary_cards.art_size(plan))
            if art is not None or plan["tier"] == "Riven":                       # (a mod without its artwork: warframe.market's picture)
                made = core.png(*reliquary_cards.paint(plan, art, back))
        except Exception as e:  # noqa: BLE001 - the picture from before shows instead
            logger.warning("couldn't draw the card %s: %s", key[:120], e)
        self.done[key] = made
        self.busy.discard(key)
        self.app.q.put(("card_ready", key))

    def forget(self, newest):
        """Only the last KEEP stay. One without a picture is tried again after a while."""
        for key in [k for k in self.done if k != newest][:max(0, len(self.done) - self.KEEP)]:
            del self.done[key], self.plans[key]
            self.photos.pop(key, None)


class SmallCards:
    """Rivens' cards as thumbnails (reliquary_cards.thumb), for the cards on the Rivens page. Drawn one after the other in the
    background, the last ones asked for first ('art_ready' when there are new ones)."""
    WIDE, HIGH = 68, 88
    AT_ONCE = 12                                         # so many new ones, then they show

    def __init__(self, app):
        self.app, self.want, self.done, self.photos, self.kept, self.busy = app, {}, {}, {}, {}, False
        sys.setswitchinterval(0.001)                     # (the window waits less for the drawing: Python's own is 0.005)

    def get(self, riven, back):
        """The picture, or None while it's being drawn. back: the color it's on."""
        card = core.riven_card(riven, scene=False)          # (each artwork takes 0.2 s: too long for 200)
        key = repr((card, back))
        if key not in self.photos:
            if key not in self.done:
                self.want[key] = card, back
                if not self.busy:
                    self.busy = True
                    threading.Thread(target=self._draw, daemon=True).start()
                return None
            made = self.done[key]
            self.photos[key] = made and tk.PhotoImage(master=self.app, data=base64.b64encode(made))
        return self.photos[key]

    def _draw(self):
        n = 0
        while self.want:
            key, (card, back) = self.want.popitem()
            try:
                art = lru_cache(maxsize=None)(lambda size: core.card_art(card["art"], size))
                sheet = reliquary_cards.thumb(card, self.HIGH, art, back, self.kept)
                self.done[key] = core.png(sheet.w, sheet.h, sheet.rgba(clear=back))
            except Exception as e:  # noqa: BLE001 - its card shows without a picture
                logger.warning("couldn't draw a small card: %s", e)
                self.done[key] = None
            n += 1
            if n % self.AT_ONCE == 0:
                self.app.q.put(("art_ready",))
        self.busy = False
        self.app.q.put(("art_ready",))


def card_font(size, bold):
    """The letters on a card: `size` pixels high, whatever Windows' scaling."""
    return (UI_FONT, -size, "bold") if bold else (UI_FONT, -size)


def mix(a, b, t):
    """Colour t of the way from a to b ('#rrggbb')."""
    ca, cb = (tuple(int(c[i:i + 2], 16) for i in (1, 3, 5)) for c in (a, b))
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(ca, cb))


def price_colour(p, price):
    """50p+ gold, 40p+ purple, 30p+ blue, 20p+ green, less plain."""
    for limit, key in ((50, "tier50"), (40, "tier40"), (30, "tier30"), (20, "tier20")):
        if (price or 0) >= limit:
            return p[key]
    return p["fg"]


def day_text(ts, fmt):
    """'Dec 9', 'Dec 2024', 'Dec 9 2024' (a day's UTC date: price history days are UTC)."""
    return time.strftime(fmt, time.gmtime(ts)).replace(" 0", " ")


GRAPH_RANGES = [("30d", 30), ("90d", 90), ("1y", 365), ("2y", 730), ("All", None)]
GRAPH_POINTS = 100    # more days than this in the range: drawn as one point per few days (a week, a month)


NOT_PROJECTED = "No projected price"       # over the graph, where others have the switch


def axis_steps(lo, hi):
    """Round prices for a graph's side, 2 to 5 of them, from at or under lo to at or over hi: 73 to 177 gives 50, 100, 150, 200."""
    size = 1
    while True:
        for step in (size, 2 * size, 2.5 * size, 5 * size):
            first, last = int(lo // step), int(-(-hi // step))
            if step == int(step) and last - first <= 4:
                if last == first:                        # one price all along: in the middle
                    first, last = max(0, first - 1), last + 1
                return [int(step * k) for k in range(first, last + 1)]
        size *= 10


class PartCard:
    """Prime Parts: the clicked part's picture, price and numbers, and its price history."""
    ART = 150     # height of the picture + numbers block (more when a long name wraps)
    GRAPH = 150   # height of the price graph

    def __init__(self, parent, app, above):
        """above: the widget it goes on top of, once a part is clicked."""
        self.app, self.row, self.range, self.above = app, None, 90, above
        self.cv = tk.Canvas(parent, highlightthickness=0, borderwidth=0, height=self.ART + self.GRAPH)
        self.cv.bind("<Configure>", lambda e: self.draw())
        self.cv.bind("<Motion>", self._hover)
        self.cv.bind("<Leave>", lambda e: self._hover(None))
        self._plot, self._spans, self._guess, self._ahead = None, {}, {}, []      # (_guess: core.long_term's, _ahead: what's drawn of it)
        self.art, self.graph = self.ART, True            # how high the first block is now; show the price graph?

    def show(self, row):
        self.row = row
        if row is None:
            self.cv.pack_forget()
        elif not self.cv.winfo_manager():
            self.cv.pack(fill="x", pady=(2, 8), before=self.above)
        self.draw()

    def draw(self):
        c, r = self.cv, self.row
        c.delete("all")
        self._plot = None
        if r is None:
            return
        p = PALETTES[current_mode()]
        c.configure(background=p["bg"])
        w = max(c.winfo_width() or 0, 300)
        # the picture, the part's type on it
        thumb, sub = core.part_art(r["name"])
        img = self.app.art.get(thumb)
        if img is not None:
            c.create_image(78, 76, image=img)
        bp = is_blueprint(sub)
        badge = None if bp else self.app.art.get(sub, BADGE_SHRINK)
        if bp or badge is not None:
            c.create_oval(104, 98, 152, 146, fill=p["field"], outline=p["border"])
        if bp:
            c.create_text(128, 122, text="BP", font=ui_font(11, "bold"), fill=p["muted"])
        elif badge is not None:
            c.create_image(128, 122, image=badge)
        # the numbers
        x, tw = 168, w - 168 - 14
        y = self._text(c, x, 14, r["name"], ui_font(12, "bold"), p["fg"], tw)
        price = r.get("steady")
        y = self._text(c, x, y + 2, "?" if price is None else f"{star(price, r.get('thin_steady'))}p",
                       ui_font(22, "bold"), price_colour(p, price), tw)
        minimum = self.app.cfg["threshold"]
        bits = [f"{price / minimum:.1f}× your min" if price and minimum else "",
                f"{trend_text(r.get('trend'))} in 2 wk" if r.get("trend") is not None else ""]
        y = self._text(c, x, y + 2, "   ".join(b for b in bits if b), ui_font(9), p["muted"], tw)
        bits = [f"{r['n_steady']} sold/wk" if r.get("n_steady") is not None else "",
                f"{r['ducats']} ducats" if r.get("ducats") else ""]
        y = self._text(c, x, y + 2, "   ".join(b for b in bits if b), ui_font(9), p["muted"], tw)
        status = {True: "Vaulted", False: "Farmable", core.RESURGENCE: "Resurgence"}.get(r.get("vaulted"), "")
        colour = {False: p["green"], core.RESURGENCE: p["orange"]}.get(r.get("vaulted"), p["muted"])
        outlook = (r.get("outlook") or ("",))[0]
        soon = core.varzia_soon(r["slug"], r.get("vaulted"))
        if soon:
            outlook = f"Varzia sells it from {core.short_day(soon['from'])}. Sell your spares before then"
        if outlook.startswith("Resurgence"):
            status = ""                                  # 'Resurgence → Jan 7' says it already
        if status:
            y = self._text(c, x, y + 2, status, ui_font(9, "bold"), colour, tw)
        if outlook:
            moving = soon or outlook[:1] in "↑↓▲▼" or outlook.startswith("Resurgence")
            y = self._text(c, x, y + (0 if status else 2), outlook, ui_font(9, "bold" if moving else None),
                           p["orange"] if moving else p["muted"], tw)
        later = self.app.long_term(r["slug"], price, r.get("vaulted"))
        sig = self.app._sell_got.get(r["slug"])
        if sig and sig["kind"] == "hold":
            y = self._text(c, x, y + 3, sig["why"][:1].upper() + sig["why"][1:], ui_font(9, "bold"), p["accent"], tw)
        if later and not soon:
            sure = any(later["ahead"].values())
            for k, line in enumerate(core.long_lines(later)):
                y = self._text(c, x, y + (0 if k else 3), line, ui_font(9), p["fg" if sure else "muted"], tw)
            if later["why"]:
                y = self._text(c, x, y, later["why"][:1].upper() + later["why"][1:], ui_font(9), p["muted"], tw)
        art = self.art = max(self.ART, y + 14)
        h = art + (self.GRAPH if self.graph else 0)
        if self.cv.cget("height") not in (h, str(h)):
            self.cv.configure(height=h)
        c.tag_lower(self._round_rect(c, 0, 0, w - 1, h - 1, 10, p["panel"]))
        if self.graph:
            self._graph(c, p, 14, art, w - 14, h - 10)

    @staticmethod
    def _round_rect(c, x0, y0, x1, y1, rad, fill):
        pts = [x0 + rad, y0, x1 - rad, y0, x1, y0, x1, y0 + rad, x1, y1 - rad, x1, y1, x1 - rad, y1,
               x0 + rad, y1, x0, y1, x0, y1 - rad, x0, y0 + rad, x0, y0]
        return c.create_polygon(pts, smooth=True, fill=fill, outline="")

    @staticmethod
    def _text(c, x, y, text, font, colour, width):
        """Draw text from its top-left corner; returns where the next line starts."""
        if not text:
            return y
        i = c.create_text(x, y, text=text, font=font, fill=colour, anchor="nw", width=width)
        box = c.bbox(i)
        return box[3] if box else y + 16

    # ---------- price graph ----------

    def _history(self):
        return core.price_history(self.app.cfg["platform"], self.row["slug"])

    def _get_history(self):
        """There's none saved: get it, or say why there's none."""
        slug = self.row["slug"]
        self.app._fetch_history(slug)
        return "Getting price history…" if slug in self.app._history_busy else \
            "No price history yet. It saves every time you check prices."

    def _second(self):
        """[(day, plat)] of a set's parts, for the text under the mouse."""
        return []

    def _title(self):
        """Over a graph without a projected price. Where others have one it says so (d, Dec 24: "confusing that there's the option on some and
        not others")."""
        return NOT_PROJECTED if self.app.cfg["platform"] == "pc" and len(self._history()) > 1 else "Price"

    def _legend(self, p):
        """Left over the graph: the switch for the projected price, or what the graph shows when there's none."""
        c = self.cv
        c.delete("legend")
        c.itemconfigure("range", state="normal")
        title = "" if self._guess else self._title()
        none = title == NOT_PROJECTED
        c.itemconfigure(self._head, text=title, fill=p["muted" if none else "fg"], font=ui_font(9, None if none else "bold"))
        if not self._guess:
            return
        x, y = c.coords(self._head) or (16, 70)
        on, tags = self.app.cfg.get("graph_ahead", True), ("legend", "ahead")
        c.create_rectangle(x, y + 2, x + 12, y + 14, fill=p["accent"] if on else p["field"], outline=p["accent"] if on else p["muted"], tags=tags)
        if on:
            c.create_line(x + 3, y + 8, x + 5, y + 11, x + 10, y + 5, fill="#ffffff", width=2, tags=tags)
        c.create_text(x + 18, y, text="Projected price", anchor="nw", font=ui_font(9), fill=p["fg"], tags=tags)
        c.tag_bind("ahead", "<Button-1>", lambda e: self.app.show_projected(not on))
        c.tag_bind("ahead", "<Enter>", lambda e: c.config(cursor="hand2"))
        c.tag_bind("ahead", "<Leave>", lambda e: c.config(cursor=""))

    def _later(self):
        """core.long_term for what's shown."""
        return self.app.long_term(self.row["slug"], self.row.get("steady"), self.row.get("vaulted"))

    def _points(self):
        """The range's days; a long range is thinned to one point per few days (avg, middle median, sales
        added up). self._spans: first day -> last day of each such point, for the hover text."""
        pts = self._history()
        if pts and self.range:
            cut = pts[-1][0] - self.range * core.DAY
            pts = [q for q in pts if q[0] > cut]
        self._spans = {}
        if len(pts) <= GRAPH_POINTS:
            return pts
        width = -(-(pts[-1][0] - pts[0][0]) // (GRAPH_POINTS * core.DAY)) * core.DAY
        groups = {}
        for q in pts:
            groups.setdefault((q[0] - pts[0][0]) // width, []).append(q)
        out = []
        for g in groups.values():
            meds = sorted(q[2] for q in g if q[2] is not None)
            out.append((g[0][0], round(sum(q[1] for q in g) / len(g), 1), meds[len(meds) // 2] if meds else None,
                        sum(q[3] or 0 for q in g)))
            self._spans[g[0][0]] = g[-1][0]
        return out

    def _graph(self, c, p, x0, y0, x1, y1):
        all_pts = self._history()
        self._head = c.create_text(x0 + 4, y0, text="", font=ui_font(9, "bold"), fill=p["fg"], anchor="nw")
        later = self._later()
        self._guess = {h: g for h, g in later["ahead"].items() if g} if later and len(all_pts) > 1 else {}
        # range picks: only the ones the saved history reaches
        span = (all_pts[-1][0] - all_pts[0][0]) / core.DAY if all_pts else 0
        picks = [(label, days) for label, days in GRAPH_RANGES
                 if days in (30, 90) or (days and span > days / 3) or (days is None and span > 760)]
        rx = x1 - 4
        for label, days in reversed(picks):
            on = days == self.range
            i = c.create_text(rx, y0, text=label, anchor="ne", font=ui_font(9, "bold" if on else None),
                              fill=p["accent"] if on else p["muted"], tags=("range",))
            c.tag_bind(i, "<Button-1>", lambda e, d=days: self._set_range(d))
            box = c.bbox(i)
            rx = (box[0] if box else rx - 30) - 12
        pts = self._points()
        px0, px1, py0, py1 = x0 + 40, x1 - 6, y0 + 28, y1 - 20
        self._legend(p)
        if len(pts) < 2:
            msg = "Only one day of sales so far" if all_pts else self._get_history()
            c.create_text((x0 + x1) / 2, (py0 + y1) / 2, text=msg, fill=p["muted"], font=ui_font(9))
            return
        t0, t1 = pts[0][0], pts[-1][0]
        guess = self._guess if self.app.cfg.get("graph_ahead", True) else {}
        ahead = self._ahead = [(t1 + h * core.DAY, g) for h, g in sorted(guess.items())]
        vals = [q[1] for q in pts] + [v for _t, g in ahead for v in (g["low"], g["high"])]
        steps = axis_steps(min(vals), max(vals))
        lo, hi = steps[0], steps[-1]
        # what's still to come gets a quarter to under half of the width, whatever the range: 6 months next to 30 days would leave those no room
        t2 = ahead[-1][0] if ahead else t1
        now = px1 - (px1 - px0) * min(0.45, max(0.25, (t2 - t1) / (t2 - t0))) if ahead else px1
        X = lambda t: px0 + (t - t0) / (t1 - t0) * (now - px0) if t <= t1 else now + (t - t1) / (t2 - t1) * (px1 - now)
        Y = lambda v: py1 - (v - lo) / (hi - lo) * (py1 - py0)
        grid = mix(p["panel"], p["muted"], 0.2)
        for v in steps:
            c.create_line(px0, Y(v), px1, Y(v), fill=grid)
            c.create_text(px0 - 8, Y(v), text=f"{v:,}p", anchor="e", fill=p["muted"], font=ui_font(8))
        line = [(X(t), Y(a)) for t, a, _, _ in pts]
        end = line[-1]
        if ahead:
            band = [end, *[(X(t), Y(g["high"])) for t, g in ahead], *[(X(t), Y(g["low"])) for t, g in reversed(ahead)]]
            c.create_polygon(*[v for xy in band for v in xy], fill=mix(p["panel"], p["muted"], 0.2), outline="", tags=("projected",))
            c.create_line(now, py0, now, py1, fill=p["muted"], dash=(2, 3))
        c.create_polygon(px0, py1, *[v for xy in line for v in xy], end[0], py1, fill=mix(p["panel"], p["accent"], 0.16), outline="")
        c.create_line(*[v for xy in line for v in xy], fill=p["accent"], width=2)
        if ahead:
            c.create_line(*end, *[v for t, g in ahead for v in (X(t), Y(g["price"]))], fill=p["fg"], width=2, dash=(5, 4), tags=("projected",))
        c.create_oval(end[0] - 3, end[1] - 3, end[0] + 3, end[1] + 3, fill=p["accent"], outline="")
        was = pts[-1][1]
        for t, g in ahead:
            x, y = X(t), Y(g["price"])
            c.create_oval(x - 3, y - 3, x + 3, y + 3, fill=p["fg"], outline="", tags=("projected",))
            under = g["price"] < was and y + 22 < py1            # (on the side the line doesn't come from)
            c.create_text(min(x, px1 - 12), y + 6 if under else y - 6, text=f"{g['price']}p", anchor="n" if under else "s",
                          font=ui_font(9, "bold"), fill=p["fg"], tags=("projected",))
            was = g["price"]
        fmt = "%b %Y" if t1 - t0 > 300 * core.DAY else "%b %d"
        marks = [(t0, day_text(t0, fmt), "w")]
        if ahead:
            marks += [(t1, "Now", "center"), *[(t, day_text(t, "%b"), "e" if t == t2 else "center") for t, _g in ahead]]
        else:
            marks += [((t0 + t1) / 2, day_text((t0 + t1) / 2, fmt), "center")] * (t1 - t0 > 20 * core.DAY) + [(t1, day_text(t1, fmt), "e")]
        for t, text, anchor in marks:
            c.create_text(X(t), y1 - 6, text=text, anchor=anchor, fill=p["muted"], font=ui_font(8))
        self._plot = (pts, X, Y, px0, px1, py0, py1)

    def _set_range(self, days):
        self.range = days
        self.draw()

    def _hover(self, e):
        c = self.cv
        c.delete("hover")
        if not self._plot:
            return
        pts, X, Y, px0, px1, py0, py1 = self._plot
        p = PALETTES[current_mode()]
        if e is None or not (px0 - 6 <= e.x <= px1 + 6 and py0 - 6 <= e.y <= py1 + 6):
            self._legend(p)
            return
        t, avg, _med, vol = min(pts, key=lambda q: abs(X(q[0]) - e.x))
        later = min(self._ahead, key=lambda a: abs(X(a[0]) - e.x), default=None)
        if later and abs(X(later[0]) - e.x) < abs(X(t) - e.x):
            t, g = later
            avg = g["price"]
        else:
            g = None
        x, y = X(t), Y(avg)
        c.create_line(x, py0, x, py1, fill=p["border"], tags=("hover",))
        c.create_oval(x - 4, y - 4, x + 4, y + 4, fill=p["accent"], outline=p["fg"], tags=("hover",))
        if g:
            self._say(p, f"{g['when'][:1].upper()}{g['when'][1:]}", f"about {g['price']}p", f"({g['low']} to {g['high']}p)")
            return
        day = day_text(t, "%b %d %Y")
        if self._spans.get(t, t) != t:                     # a thinned point: the days it covers
            day += " – " + day_text(self._spans[t], "%b %d %Y")
        near = min(self._second(), key=lambda q: abs(q[0] - t), default=None)
        self._say(p, day, f"{plat_text(avg)}p", f"parts {plat_text(near[1])}p" if near else "", f"{vol or 0:,} sold")

    def _say(self, p, *bits):
        """What the point under the mouse says, over the graph in place of the switch (and of the ranges, when there's no room for both)."""
        c = self.cv
        c.delete("legend")
        c.itemconfigure(self._head, text="   ".join(b for b in bits if b), fill=p["fg"], font=ui_font(9, "bold"))
        text, picks = c.bbox(self._head), c.bbox("range")
        if text and picks and text[2] > picks[0] - 6:
            c.itemconfigure("range", state="hidden")


def style_plain(widget, p):
    """Colour a plain (non-ttk) tk widget: windows, Text boxes, combobox drop-downs."""
    try:
        if isinstance(widget, (tk.Tk, tk.Toplevel, TradeWatch)):
            widget.configure(background=p["bg"])
        elif isinstance(widget, tk.Text):
            widget.configure(background=p["field"], foreground=p["fg"], insertbackground=p["fg"],
                             selectbackground=p["select"], selectforeground=p["select_fg"],
                             highlightthickness=1, highlightbackground=p["border"],
                             highlightcolor=p["accent"], relief="flat")
        elif isinstance(widget, ttk.Combobox):  # already-opened drop-down keeps old colours otherwise
            pop = widget.tk.eval(f"ttk::combobox::PopdownWindow {widget}")
            widget.tk.call(f"{pop}.f.l", "configure", "-background", p["field"], "-foreground", p["fg"],
                           "-selectbackground", p["select"], "-selectforeground", p["select_fg"])
    except tk.TclError:
        pass
    for child in widget.winfo_children():
        style_plain(child, p)


RIVEN_RANK_COLORS = {"God": "tier50", "Top": "green", "Good": "green", "Decent": "fg", "Unclear": "muted", "Trash?": "red"}      # palette names


class SidePane(tk.Frame):
    """On the Items pages, beside the list (under it in a tall, narrow window): what you clicked, in a text that scrolls, with a graph
    under it. The × puts it away."""
    WIDE, NARROW = 400, 330

    def __init__(self, page, app, below, graph, what):
        """page: what holds the list; below: the list's frame. The pane gets its room first. what: 'a riven', to click."""
        super().__init__(page, borderwidth=0, highlightthickness=0)
        self.app, self.page, self.below, self.closed, self.stacked = app, page, below, False, None
        self.graph = graph(self, app)
        self.main = self._build_main()
        self.x = tk.Label(self, text="×", font=ui_font(13), cursor="hand2", borderwidth=0)
        self.x.bind("<Button-1>", lambda e: self.close())
        Tooltip(self.x, f"Close this for more room. Click {what} to bring it back")
        self.bar = ttk.Scrollbar(self, command=self.text.yview)
        self.text.config(yscrollcommand=self._scrolled)
        self.pack_propagate(False)
        page.bind("<Configure>", lambda e: self.place_it(e.width, e.height))

    def _build_main(self):
        """What goes over (or, under the list, left of) the graph. Makes self.text."""
        self.text = self._text_box(self)
        return self.text

    @staticmethod
    def _text_box(parent):
        return tk.Text(parent, width=10, height=5, wrap="word", relief="flat", borderwidth=0, padx=16, pady=12, cursor="arrow",
                       font=ui_font(10))

    def graph_height(self, h):
        """How much of a pane this high the graph gets."""
        return 250 if h >= 600 else 178

    def has_any(self):
        """Is there something to show?"""
        raise NotImplementedError

    def place_it(self, w=None, h=None):
        """Beside the list, or under it when the window is narrow and tall. Not at all once it's closed."""
        w, h = w or self.page.winfo_width() or 0, h or self.page.winfo_height() or 0
        if not self.has_any() or self.closed:
            self.pack_forget()
            return
        if w < 200:                                      # not on screen yet
            w, h = 1300, 700
        stacked = w < 1000 and h >= 850
        if stacked:
            self.config(height=min(560, round(h * 0.42)))
        else:
            self.config(width=max(self.NARROW, min(self.WIDE, round(w * 0.3))))
        if stacked != self.stacked:
            self.stacked = stacked
            self.graph.cv.pack_forget()
            self.main.pack_forget()
            self.graph.cv.pack(side="right" if stacked else "bottom", fill="both" if stacked else "x", expand=stacked)
            self.main.pack(side="left" if stacked else "top", fill="both", expand=True)
        if not stacked:
            self.graph.cv.config(height=self.graph_height(h))
        self.pack(before=self.below, **(dict(side="bottom", fill="x", padx=0, pady=(10, 0)) if stacked else
                                        dict(side="right", fill="y", padx=(12, 0), pady=0)))
        self.x.place(relx=1.0, x=-8, y=6, anchor="ne")
        self.x.lift()

    def _scrolled(self, first, last):
        """The scroll bar shows only when there's more than fits. It sits in the text's margin, so nothing moves."""
        self.bar.set(first, last)
        if float(first) <= 0 and float(last) >= 1:
            self.bar.place_forget()
        else:
            self.bar.place(in_=self.text, relx=1.0, y=32, relheight=1.0, height=-32, anchor="ne", bordermode="outside")


class RivenPane(SidePane):
    """Rivens: the clicked riven's card and stats, how it compares with your own good rolls and the public sheet's (core.rate_riven),
    those rolls for its weapon, and the weapon's past prices (RivenGraph)."""

    def __init__(self, page, app, below):
        self.riven, self.sheet, self.busy, self.why, self.tip = None, {}, False, "", None
        super().__init__(page, app, below, RivenGraph, "a riven")
        self.text.bind("<Configure>", lambda e: self.text.config(tabs=(max(100, e.width - 34), "right")))
        for tag, opts in {"head": dict(font=ui_font(10, "bold"), spacing1=12, spacing3=4),
                          "roll": dict(lmargin1=14, lmargin2=28, spacing1=2), "first": dict(lmargin1=0, lmargin2=28, spacing1=4),
                          "note": dict(font=ui_font(9), lmargin1=14, lmargin2=14, spacing1=1), "have": dict(font=ui_font(10, "bold")),
                          "small": dict(font=ui_font(9), spacing1=10), "paid": dict(font=ui_font(10, "bold")),
                          "deal": dict(lmargin1=0, lmargin2=54, spacing1=2, tabs=(54,)),
                          "since": dict(font=ui_font(9), spacing1=5, spacing3=2)}.items():
            self.text.tag_configure(tag, **opts)
        for tag, go in (("open", lambda e: webbrowser.open(core.RIVEN_SHEET_PAGE)),
                        ("open2", lambda e: webbrowser.open(core.RIVEN_SHEET2_PAGE)), ("get", lambda e: self.update_sheet()),
                        ("own", lambda e: self.app.open_my_rolls(self.riven)),
                        ("rolls_tab", lambda e: self._turn(False)), ("sells_tab", lambda e: self._turn(True))):
            self.text.tag_bind(tag, "<Button-1>", go)
            self.text.tag_bind(tag, "<Enter>", lambda e: self.text.config(cursor="hand2"))
            self.text.tag_bind(tag, "<Leave>", lambda e: self.text.config(cursor="arrow"))

    NARROW = 370                                         # room for the card and the longest stat beside it

    def graph_height(self, h):
        """In a very low window the best rolls get the graph's room."""
        return super().graph_height(h) if h >= 470 else 1

    def _build_main(self):
        box = tk.Frame(self, borderwidth=0, highlightthickness=0)
        self.top = tk.Canvas(box, highlightthickness=0, borderwidth=0, height=200, width=100)
        self.top.pack(fill="x")
        self.top.bind("<Configure>", lambda e: self.draw_top())
        for tag, go in (("look", lambda e: self.app.look_at(self.riven)), ("sell", lambda e: self.app.open_listing_of(self.riven))):
            self.top.tag_bind(tag, "<Button-1>", go)
            self.top.tag_bind(tag, "<Enter>", lambda e, tag=tag: self._over(e, tag))
            self.top.tag_bind(tag, "<Leave>", lambda e: self._over(None))
        self.top.tag_bind("why", "<Enter>", lambda e: self._over(e, "why"))
        self.top.tag_bind("why", "<Leave>", lambda e: self._over(None))
        self.text = self._text_box(box)
        self.text.config(pady=0)
        self.text.pack(fill="both", expand=True)
        return box

    def _over(self, e, tag=""):
        """The mouse is on the card's picture, the rating (why it has that) or the Sell button."""
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None
        self.top.delete("magnifier")
        self.top.config(cursor="hand2" if tag in ("look", "sell") else "")
        if tag == "look" and self.spot:
            magnifier(self.top, PALETTES[current_mode()], *self.spot, tags=("magnifier", "look"))
            self.app.get_big(self.riven)
        elif tag == "why" and self.why:
            self.tip = small_tip(self.top, self.why, e.x_root, e.y_root)

    def has_any(self):
        return self.riven is not None

    def close(self):
        self.closed = True
        tree = self.app.inv_trees["Rivens"]
        tree.selection_set(())
        self.place_it()
        self.app._riven_columns()

    def show(self, r, sheet=None):
        """r: a riven, a row of rivens_you_have; None = there's none to show. sheet: riven_rolls'."""
        self.riven = r
        self.sheet = self.sheet if sheet is None else sheet
        self.place_it()
        self.graph.show(r)
        self.draw()

    def _rating(self):
        return core.riven_rating(self.riven, self.sheet) if self.sheet else {"rank": "", "why": "", "rolls": [], "roll": None}

    def draw_top(self):
        """Its card, small, and beside it the stats and what you ask."""
        p, r, c = PALETTES[current_mode()], self.riven, self.top
        self._over(None)
        c.delete("all")
        c.config(background=p["panel"])
        self.spot = None
        if r is None:
            return
        rate, w = self._rating(), max(c.winfo_width() or 0, 300)
        self.why, right, low = rate["why"], w - 16, (self.winfo_height() or 600) < (400 if self.stacked else 620)
        i = c.create_text(16, 12, text=r["name"], anchor="nw", font=ui_font(13, "bold"), fill=p["fg"], width=right - 32)
        y = (c.bbox(i) or (0, 0, 0, 36))[3] + 8
        left, end = 16, y
        slim = low or w < 420
        got = self.app.drawn_cards.get(r, 136 if slim else 184)
        if got:
            plan, picture = got
            if picture is not None:
                c.create_image(left - 4, y, image=picture, anchor="nw", tags=("look",))
                for tx, ty, anchor, size, bold, color, text in plan["words"]:
                    c.create_text(left - 4 + tx, y + ty, text=text, anchor=anchor, font=card_font(size, bold), fill=color, tags=("look",))
            self.spot = left + plan["size"][0] - 22, y + plan["size"][1] - 18
            end = y + plan["size"][1]
            left += plan["size"][0] + 10
        top = y + 12
        if rate["rank"]:
            rank_pill(c, p, left, top, rate["rank"], p["panel"], tags=("why",), color=p[RIVEN_RANK_COLORS.get(rate["rank"], "fg")])
            top += 16
        else:
            top -= 10
        top = stat_rows(c, p, r, left, top, w - 6, 22 if slim else 24, 9 if slim else 10, p["panel"]) + 8
        facts = "  \u00b7  ".join(f for f in (rolls_text(r["rolls"]), "in a build" if r["equipped"] else "") if f)
        i = c.create_text(left, top, text=facts, anchor="nw", font=ui_font(9), fill=p["muted"])
        top = (c.bbox(i) or (0, 0, 0, top + 15))[3] + 14
        if r.get("price") or self.app._can_list(r):
            at = left
            if r.get("price"):
                i = c.create_text(left, top, text="you ask", anchor="w", font=ui_font(9), fill=p["muted"])
                i = c.create_text((c.bbox(i) or (0, 0, left + 42))[2] + 5, top, text=f"{r['price']:,}p", anchor="w", font=ui_font(11, "bold"), fill=p["fg"])
                at = (c.bbox(i) or (0, 0, left + 90))[2] + 12
            if self.app._can_list(r):
                rank_pill(c, p, at, top, "Listed\u2026" if r.get("price") or r.get("listed") else "Sell\u2026", p["panel"], tags=("sell",), color=p["accent"])
            top += 12
        c.config(height=max(end, top) + 4)

    def draw(self):
        p, r, t = PALETTES[current_mode()], self.riven, self.text
        back = p["panel"]
        self.config(background=back)
        self.main.config(background=back)
        self.x.config(background=back, foreground=p["muted"])
        self.draw_top()
        t.config(state="normal", background=back, foreground=p["fg"], highlightthickness=0)
        t.delete("1.0", "end")
        if r is None:
            t.config(state="disabled")
            return
        ready, rate = bool(self.sheet.get("weapons")), self._rating()
        for tag, c in (("note", "muted"), ("more", "muted"), ("have", "green"), ("open", "link"), ("open2", "link"),
                       ("get", "link"), ("own", "link"), ("bad", "red")):
            t.tag_configure(tag, foreground=p[c])
        t.tag_configure("mine", foreground=p["accent"])
        has, lost = {x["stat"] for x in r["pos"]}, {x["stat"] for x in r["neg"]}
        yours, paid = any(x.get("mine") for x in rate["rolls"]), core.riven_paid(r["weapon"], r["type"])
        sells = bool(paid) and bool(self.app.cfg.get("riven_sells"))
        for tag, c in (("rolls_tab", "link" if sells else "fg"), ("sells_tab", "fg" if sells else "link")):
            t.tag_configure(tag, foreground=p[c])
        t.insert("end", "Best rolls", ("head", "rolls_tab"))
        if paid:
            t.insert("end", "      ", "head")
            t.insert("end", "What sells", ("head", "sells_tab"))
        t.insert("end", "\t", "head")
        t.tag_configure("small_link", font=ui_font(9))
        if sells:
            t.insert("end", f"usually {paid['usual']:,}p\n", ("head", "small_link", "more"))
            self._paid(paid, has, lost)
            t.config(state="disabled")
            return
        t.insert("end", "Your rolls" if yours else "Add your own", ("head", "small_link", "own"))
        t.insert("end", "\n", "head")
        if rate.get("builds"):
            self._builds(rate["builds"], has)
            t.insert("end", "For any build\n", "head")
        if not ready:
            if yours:
                self._rolls(rate, has, lost)
                t.insert("end", "\n")
            t.insert("end", "Getting the sheet…" if self.busy else "Get the sheet of best rolls", "more" if self.busy else "get")
            t.insert("end", "\nShows the best rolls for each weapon and rates your rivens. It comes from two public Google Sheets made by players. "
                            "It only downloads when you click here, and it's saved on this PC.", "note")
        else:
            if rate["rolls"]:
                self._rolls(rate, has, lost)
                t.insert("end", ">  better    /  as good    ", ("small", "more"))
            t.insert("end", "Community sheet", ("small", "open"))        # (both sheets are always linked where their rolls show: d)
            t.insert("end", "  \u00b7  ", ("small", "more"))
            t.insert("end", "getting it…" if self.busy else "Update", ("small", "more" if self.busy else "get"))
            t.insert("end", "\n")
            second = core.second_rolls(r["weapon"], self.sheet)
            if second:                                       # (d: "Show both")
                t.insert("end", f"From {self.sheet['second'].get('by') or 'another sheet'}\t", "head")
                t.insert("end", "Their sheet", ("head", "small_link", "open2"))
                t.insert("end", "\n", "head")
                self._rolls({"rolls": second, "roll": None}, has, lost)
        t.config(state="disabled")

    def _turn(self, sells):
        """A click on "Best rolls" or "What sells": that one shows, for the next rivens too."""
        if sells != bool(self.app.cfg.get("riven_sells")):
            self.app.cfg["riven_sells"] = sells
            self.app.save_cfg()
            self.draw()

    def _paid(self, got, has, lost):
        """What sells on this weapon: the closest ones to this riven (core.riven_close), then what sells for the most (core.riven_paid): its
        stats and the most expensive ones."""
        t, whole = self.text, lambda s: s.replace(" ", "\u00a0")        # (a stat stays on one line)

        def deal(x):
            t.insert("end", f"{x['price']:,}p", ("paid", "deal"))
            t.insert("end", "\t", "deal")
            for k, stat in enumerate(x["pos"]):
                t.insert("end", " + " if k else "", ("more", "deal"))
                t.insert("end", whole(stat), ("have", "deal") if stat in has else "deal")
            for stat in x["neg"]:
                t.insert("end", "  \u2212\u00a0", ("bad", "deal"))
                t.insert("end", whole(stat), ("have", "deal") if stat in lost else "deal")
            t.insert("end", "\n", "deal")
        r = self.riven
        close = core.riven_close(r["weapon"], r["type"], [x["stat"] for x in r["pos"]], [x["stat"] for x in r["neg"]])
        if close:
            t.insert("end", "Closest to this one\n", ("since", "more"))
            for x in close:
                deal(x)
            t.insert("end", "\n", "since")
        if got["stats"]:
            t.insert("end", f"Top {got['of']} by price:  ", ("more", "first"))
            for k, (stat, n) in enumerate(got["stats"]):
                t.insert("end", "  \u00b7  " if k else "", ("more", "first"))
                t.insert("end", whole(stat), ("have", "first") if stat in has else "first")
                t.insert("end", f" {n}", ("more", "first"))
            t.insert("end", "\n")
        t.insert("end", f"Most expensive since {day_text((got['since'] + 0.5) * core.DAY, '%b %d')}. About 1 in 3 might not have sold.\n",
                 ("since", "more"))
        for x in got["tops"]:
            deal(x)

    BUILD_ROLLS = 3

    def _builds(self, builds, has):
        """The weapon's builds (core.riven_builds) with their best rolls. The first ones are what this riven does best in."""
        t = self.text
        for i, b in enumerate(builds):
            t.insert("end", "•  ", ("have" if i == 0 and b["share"] else "more", "first"))
            t.insert("end", b["name"][:1].upper() + b["name"][1:], ("mine", "first"))
            t.insert("end", f"\tthis one: {b['share']:.0%}\n" if b["share"] else "\n", ("have", "first"))
            for x in b["rolls"][:self.BUILD_ROLLS if i == 0 or b["share"] else 1]:
                for k, stat in enumerate(x["pos"]):
                    t.insert("end", " + " if k else "", ("more", "roll"))
                    t.insert("end", stat, ("have", "roll") if stat in has else "roll")
                t.insert("end", f"\t+{x['gain']:.0f}%\n", ("more", "roll"))
        t.insert("end", "+% = how much damage it adds to that build\n", "note")

    def _rolls(self, rate, has, lost):
        """Every roll: a line per slot, the first two on one line when each is a single stat ('Multishot + Crit Damage')."""
        t = self.text
        for i, roll in sorted(enumerate(rate["rolls"]), key=lambda x: x[0] != rate["roll"]):      # the one it's closest to first
            slots, mine = roll["pos"][:1] if roll["any"] else roll["pos"], roll.get("mine")
            one = lambda slot: sum(map(len, slot)) == 1
            t.insert("end", "•  ", ("have" if i == rate["roll"] else "more", "first"))
            if mine:
                t.insert("end", f"yours, {mine}:  ", ("mine", "first"))
            if roll["any"]:
                t.insert("end", "any of  ", ("more", "first"))
            for k, slot in enumerate(slots):
                line = "first" if k == 0 or mine or k == 1 and one(slots[0]) and one(slot) else "roll"
                if k:
                    t.insert("end", "  +  " if line == "first" else "\n+  ", ("more", line))
                if k == roll.get("two"):
                    t.insert("end", "two of  ", ("more", line))
                self._steps(slot, has, line)
            if roll["neg"]:
                t.insert("end", "\n−  ", ("bad", "roll"))
                self._steps(roll["neg"], lost, "roll")
            t.insert("end", "\n")
            if roll["note"]:
                t.insert("end", roll["note"] + "\n", "note")

    def _steps(self, steps, has, line):
        for i, step in enumerate(steps):
            for k, (stat, extra) in enumerate(step):
                self.text.insert("end", " / " if k else "  >  " if i else "", ("more", line))
                self.text.insert("end", stat.lower() if stat in ("Nothing", "Anything") else stat, ("have", line) if stat in has else line)
                if extra:
                    self.text.insert("end", {"infl": " (Melee Influence)", "inc": " (Incarnon)"}[extra], ("more", line))

    def update_sheet(self):
        if self.busy:
            return
        self.busy = True
        self.draw()

        def work():
            try:
                note = f"Got the best rolls for {core.update_riven_sheet():,} weapons."
                saved = core.load_riven_sheet()
                if (saved.get("second") or {}).get("ts") != saved.get("ts"):
                    note += " Couldn't get the second sheet."
            except Exception as e:  # noqa: BLE001 - no internet, or the sheet changed: what was saved stays
                logger.warning("riven sheet: %s", e)
                note = f"Couldn't get the best rolls: {e}" + (
                    ". Still using the saved one" if core.load_riven_sheet() else "")
            self.app.q.put(("riven_sheet", note))
        threading.Thread(target=work, daemon=True).start()


class RelicInside:
    """Prime Parts, under the relics that drop the part: everything in the one you clicked, rare ones first. Click a part to open it."""
    HEAD, ROW = 38, 36
    RARITY = {"Common": "#b07a4b", "Uncommon": "#9aa4ae", "Rare": "#d9a92e"}     # bronze, silver and gold, as in the game

    def __init__(self, parent, pane):
        self.pane, self.app, self.row, self.over = pane, pane.app, None, None
        self.cv = tk.Canvas(parent, highlightthickness=0, borderwidth=0, height=self.HEAD, width=100)
        self.cv.bind("<Configure>", lambda e: self.draw())
        self.cv.bind("<Motion>", lambda e: self._hover(e.x, e.y))
        self.cv.bind("<Leave>", lambda e: self._hover(-1, -1))
        self.cv.bind("<Button-1>", lambda e: self._click(e.x, e.y))

    def height(self):
        return self.HEAD + self.ROW * len(self.row["parts"]) + 6 if self.row else 0

    def show(self, row, part=None):
        """row: the relic, from core.relic_report. part: the slug of the part the card is about."""
        self.row, self.part, self.over = row, part, None
        self.had = core.my_parts(self.app._data["catalogue"]) if row else {}
        self.cv.configure(height=self.height())
        self.draw()

    def _at(self, x, y):
        """What's at x, y: "close", the number of a part you can open, or None."""
        if not self.row or x < 0:
            return None
        if y < self.HEAD:
            return "close" if y >= 0 and x > max(self.cv.winfo_width() or 0, 300) - 36 else None
        n = (y - self.HEAD) // self.ROW
        parts = self.row["parts"]
        return n if n < len(parts) and parts[n]["slug"] not in (None, self.part) else None

    def _hover(self, x, y):
        over = self._at(x, y)
        if over != self.over:
            self.over = over
            self.cv.configure(cursor="" if over is None else "hand2")
            self.draw()

    def _click(self, x, y):
        at = self._at(x, y)
        if at == "close":
            self.pane.close_relic()
        elif at is not None:
            self.pane.open_part(self.row["parts"][at]["slug"])

    def draw(self):
        c, r = self.cv, self.row
        c.delete("all")
        if r is None:
            return
        p, w = PALETTES[current_mode()], max(c.winfo_width() or 0, 300)
        c.configure(background=p["bg"])
        PartCard._round_rect(c, 0, 0, w - 1, self.height() - 1, 10, p["panel"])
        i = c.create_text(14, 19, text=f"Inside {r['relic']}", anchor="w", font=ui_font(10, "bold"), fill=p["fg"])
        have = f"you have {r['qty']:,}" if r["qty"] else "you have none"
        c.create_text((c.bbox(i) or (0, 0, 110))[2] + 10, 19, text=have, anchor="w", font=ui_font(9), fill=p["muted"])
        c.create_text(w - 20, 19, text="×", font=ui_font(12), fill=p["fg" if self.over == "close" else "muted"])
        for n, part in enumerate(r["parts"]):
            y = self.HEAD + n * self.ROW
            mid, here = y + self.ROW / 2, part["slug"] is not None and part["slug"] == self.part
            if here or n == self.over:
                c.create_rectangle(4, y, w - 5, y + self.ROW, outline="", fill=mix(p["panel"], p["accent"], 0.28 if here else 0.12))
            if here:
                c.create_rectangle(4, y, 7, y + self.ROW, outline="", fill=p["accent"])
            icon = self.app.art.list_icon("part", part["name"])[1]
            if icon is not None:
                c.create_image(28, mid, image=icon)
            c.create_text(50, mid - 8, text=core.short_name(part["name"]), anchor="w", font=ui_font(9, "bold" if here else None),
                          fill=p["fg" if part["tradable"] else "muted"])
            c.create_oval(51, mid + 5, 58, mid + 12, outline="", fill=self.RARITY.get(part["rarity"], p["muted"]))
            chance = f"{part['rarity']}  ·  {part['intact']:g}% intact"
            if part["radiant"] is not None:
                chance += f", {part['radiant']:g}% radiant"
            c.create_text(63, mid + 9, text=chance, anchor="w", font=ui_font(8), fill=p["muted"])
            if not part["tradable"]:
                c.create_text(w - 14, mid, text="can't trade", anchor="e", font=ui_font(8), fill=p["muted"])
                continue
            price = part["price"]
            c.create_text(w - 14, mid - 8, text="?" if price is None else f"{star(price, part['thin'])}p", anchor="e",
                          font=ui_font(9, "bold"), fill=price_colour(p, price))
            n_had = self.had.get(core.name_of(self.app._item_of(part["slug"])))
            if n_had:
                c.create_text(w - 14, mid + 9, text=f"have {n_had:,}", anchor="e", font=ui_font(8), fill=p["muted"])


class PartPane:
    """Prime Parts, right of the list on Mine and on All: the clicked part's card, the relics that drop it, and what else is in
    the relic you click there."""

    def __init__(self, paned, app, find, refill):
        """find: the page's search box; refill: shows the part that's picked."""
        self.app, self.find, self.refill = app, find, refill
        self.relic = None                                # the relic you clicked
        self._aside = None                               # a part opened from a relic that isn't in the list: (slug, the search then)
        right = self.right = ttk.Frame(paned)
        top = ttk.Frame(right)
        top.pack(fill="x", pady=(6, 8))
        self.title = ttk.Label(top, text="Relics that drop it", font=ui_font(10, "bold"))
        self.title.pack(side="left")
        self.back = ttk.Button(top, text="‹ All relics that drop it", style="Ghost.TButton", command=self.close_relic)
        self.tick = ttk.Checkbutton(top, text="Hide vaulted", variable=app.v_hide_vaulted,
                                    command=app._hide_vaulted_changed)
        self.tick.pack(side="right")
        self.card = PartCard(right, app, top)
        self.relics = app._tree(right, RELIC_COLS, sortable=False)
        self.relics.bind("<<TreeviewSelect>>", lambda e: self._relic_clicked())
        self.inside = RelicInside(right, self)
        right.bind("<Configure>", lambda e: self._fit())
        paned.add(right, weight=0)

        def place(e):                                    # its width, once the window's is known; then it's yours to drag
            if e.width > 400:
                paned.unbind("<Configure>")
                app.after_idle(lambda: paned.sashpos(0, e.width - min(440, max(370, round(e.width * 0.34)))))
        paned.bind("<Configure>", place)

    def aside(self):
        """The part opened from a relic that the list hasn't got; None once you search for something else."""
        if self._aside and self._aside[1] != self.find.get():
            self._aside = None
        return self._aside and self._aside[0]

    def picked(self):
        """You picked a part in the list."""
        self._aside = None
        self.refill()

    def open_part(self, slug):
        """A part inside the relic: picked in the list if it's there, else only shown here."""
        tree = self.tree
        self._aside = None if tree.exists(slug) else (slug, self.find.get())
        tree.selection_set((slug,) if tree.exists(slug) else ())
        if tree.exists(slug):
            tree.focus(slug)
            tree.see(slug)
        self.refill()

    def close_relic(self):
        self.relic = None
        self.relics.selection_set(())
        self._show_relic()

    def _relic_clicked(self):
        sel = self.relics.selection()
        relic = self.relics.set(sel[0], "relic") if sel else None
        if relic and relic != self.relic:                # (none: the list is being filled again)
            self.relic = relic
            self._show_relic()

    def _show_relic(self):
        rows = self.app._relic_rows([self.relic]) if self.relic and self.app._data else []
        row = self.card.row
        self.inside.show(rows[0] if rows and rows[0]["parts"] else None, row and row["slug"])
        self._fit()

    def _fit(self):
        """Room for the relic's parts: right under the list of relics, which only gets as high as it is. In a low window they take its
        place, and if that's not enough the price graph's too."""
        card, t, need = self.card, self.relics, self.inside.height()
        room = (self.right.winfo_height() or 0) - card.art - 10 - 36         # (what's above and below the card, the title)
        line, n = ICON_ROW, len(t.get_children(""))
        both = fits = 0
        if need:
            head = max(0, (t.winfo_reqheight() or 0) - int(t.cget("height") or 0) * line)
            fits = int((room - card.GRAPH - head - 8 - need) // line)
            both = fits >= min(n, 3)
        graph = not need or room >= card.GRAPH + need
        if graph != card.graph:
            card.graph = graph
            card.draw()
        low = need and not both
        for w, on, side in ((self.title, not low, "left"), (self.back, low, "left"), (self.tick, not low, "right")):
            w.pack(side=side) if on else w.pack_forget()
        t.configure(height=min(n, fits) if both else 10)
        self.inside.cv.pack_forget()
        t.box.pack_forget()
        if not low:
            t.box.pack(fill="x" if need else "both", expand=not need)
        if need:
            self.inside.cv.pack(fill="x", pady=(8 if both else 0, 0))
        if both and t.selection():
            t.see(t.selection()[0])

    def draw(self):
        self.card.draw()
        self.inside.draw()

    def show(self, row):
        """row: a part as core.part_row gives it; None when none is picked."""
        self.card.show(row)
        t = self.relics
        t.delete(*t.get_children())
        self.app._set_empty(t, "" if row else "Click a part to see\nits price history and\nwhich relics drop it")
        again = None
        for e in row["relics"] if row else []:
            if self.app.v_hide_vaulted.get() and e["vaulted"] is not False:
                continue
            tag = "vaulted" if e["vaulted"] else ("farmable" if e["vaulted"] is False else "")
            rad = "" if e["radiant"] is None else f"{e['radiant']:g}%"
            iid = t.insert("", "end", tags=(tag,),
                           values=(e["relic"], e["rarity"], f"{e['intact']:g}%", rad, vaulted_text(e["vaulted"])))
            if e["relic"] == self.relic:
                again = iid
        if again is None:                                # another part, that isn't in the relic you had open
            self.relic = None
        else:
            t.selection_set(again)
        self._show_relic()


class RivenGraph:
    """Rivens, in the pane: what the clicked riven's weapon goes for, its trash price each day and what unrolled ones sold for each week."""

    def __init__(self, parent, app):
        self.app, self.riven, self.range = app, None, 90
        self.cv = tk.Canvas(parent, highlightthickness=0, borderwidth=0, width=100, height=250)
        self.cv.bind("<Configure>", lambda e: self.draw())
        self.cv.bind("<Motion>", self._hover)
        self.cv.bind("<Leave>", lambda e: self._hover(None))
        self._plot = None

    def show(self, riven):
        """riven: a row as core.rivens_you_have gives it, or None."""
        self.riven = riven
        self.draw()

    def draw(self):
        c, r = self.cv, self.riven
        c.delete("all")
        self._plot = None
        p = PALETTES[current_mode()]
        c.configure(background=p["panel"])
        if r is None or c.cget("height") == "1":         # (graph_height: no room for it)
            return
        w, h = max(c.winfo_width() or 0, 300), max(c.winfo_height() or 0, 170)
        c.create_line(16, 0, w - 16, 0, fill=p["border"])
        low, trash = r.get("low") or {}, (r.get("low") or {}).get("low")
        # the title says what these are for: not the clicked riven, any unrolled one
        title = clip(c, f"Unrolled {r['weapon']} rivens", ui_font(10, "bold"), w - 48)
        i = c.create_text(16, 9, text=title, anchor="nw", font=ui_font(10, "bold"), fill=p["fg"])
        self._title, top = (i, title), (c.bbox(i) or (0, 0, 0, 26))[3] + 3
        y, wide = top, 104
        for k, (price, what, color) in enumerate(((star(trash, low.get("offline")) if trash else None,
                                                   "trash, offline" if low.get("offline") else "trash price", p["accent"]),
                                                  (low.get("sold"), "sold last week", p["orange"]))):
            if price or k == 0:                          # each in its line's color: that's all the graph needs for a legend
                x = 16 + k * wide
                under = PartCard._text(c, x, top, f"{price}p" if price else "?", ui_font(12, "bold"), color, wide)
                y = max(y, PartCard._text(c, x, under, what, ui_font(9), p["muted"], wide - 4))
        self._graph(c, p, 16, y - 14, w - 16, h - 8, low.get("slug") or core.riven_slug(r["weapon"]))

    def _graph(self, c, p, x0, y0, x1, y1, slug):
        got = core.riven_history(slug)
        rx = x1
        days = [d for d, _ in got["trash"] + got["sold"]]
        span = max(days) - min(days) if days else 0
        for label, n in reversed([(label, n) for label, n in GRAPH_RANGES if n in (30, 90) or n and span > n or n is None and span > 90]):
            on = n == self.range
            i = c.create_text(rx, y0, text=label, anchor="ne", font=ui_font(9, "bold" if on else None),
                              fill=p["accent"] if on else p["muted"], tags=("range",))
            c.tag_bind(i, "<Button-1>", lambda e, n=n: self._set_range(n))
            box = c.bbox(i)
            rx = (box[0] if box else rx - 30) - 10
        since = max(days) - self.range if days and self.range else 0
        trash, sold = ([(d, v) for d, v in got[k] if d >= since] for k in ("trash", "sold"))
        points = trash + sold
        if len(points) < 2:
            c.create_text((x0 + x1) / 2, (y0 + y1) / 2, fill=p["muted"], font=ui_font(9),
                          text="No old prices for this weapon yet." if core.riven_saved_day()[0] is not None else
                          "No old prices yet. Press Check prices to get them (PC only).")
            return
        px0, px1, py0, py1 = x0 + 28, x1 - 6, y0 + 28, y1 - 18
        d0, d1 = min(d for d, _ in points), max(d for d, _ in points)
        steps = axis_steps(min(v for _, v in points), max(v for _, v in points))
        lo, hi = steps[0], steps[-1]
        X = lambda d: px0 + (d - d0) / max(d1 - d0, 1) * (px1 - px0)
        Y = lambda v: py1 - (v - lo) / (hi - lo) * (py1 - py0)
        grid = mix(p["panel"], p["muted"], 0.25)
        for v in steps:
            c.create_line(px0, Y(v), px1, Y(v), fill=grid)
            c.create_text(px0 - 6, Y(v), text=f"{v}", anchor="e", fill=p["muted"], font=ui_font(8))
        for pts, color, wide in ((sold, p["orange"], 1), (trash, p["accent"], 2)):
            if len(pts) > 1:
                c.create_line(*[v for d, plat in pts for v in (X(d), Y(plat))], fill=color, width=wide)
        for d, v in sold:
            c.create_oval(X(d) - 2, Y(v) - 2, X(d) + 2, Y(v) + 2, fill=p["orange"], outline="")
        noon = lambda d: (d + 0.5) * core.DAY                      # (its own day in any time zone)
        fmt = "%b %Y" if d1 - d0 > 300 else "%b %d"
        for d, anchor in ((d0, "w"), ((d0 + d1) / 2, "center"), (d1, "e")):
            c.create_text(X(d), y1 - 4, text=day_text(noon(d), fmt), anchor=anchor, fill=p["muted"], font=ui_font(8))
        self._plot = (dict(trash), dict(sold), X, Y, px0, px1, py0, py1, noon)

    def _set_range(self, days):
        self.range = days
        self.draw()

    def _hover(self, e):
        c = self.cv
        c.delete("hover")
        if not self._plot:
            return
        trash, sold, X, Y, px0, px1, py0, py1, noon = self._plot
        p = PALETTES[current_mode()]
        if e is None or not (px0 - 6 <= e.x <= px1 + 6 and py0 - 6 <= e.y <= py1 + 6):
            c.itemconfigure(self._title[0], text=self._title[1])
            return
        d = min(trash.keys() | sold.keys(), key=lambda d: abs(X(d) - e.x))
        c.create_line(X(d), py0, X(d), py1, fill=p["border"], tags=("hover",))
        for got, color in ((sold, p["orange"]), (trash, p["accent"])):
            if d in got:
                c.create_oval(X(d) - 4, Y(got[d]) - 4, X(d) + 4, Y(got[d]) + 4, fill=color, outline=p["fg"], tags=("hover",))
        week = next((w for w in sorted(sold) if d <= w < d + 7), None)     # the week this day was in: its figures come after it
        bits = [day_text(noon(d), "%b %d" if self.range and self.range <= 90 else "%b %d %Y")] + ([f"{trash[d]}p trash"] if d in trash else []) + \
            ([f"sold for {sold[week]}p"] if week is not None else [])
        c.itemconfigure(self._title[0], text="   ".join(bits))              # (in the title's place)


class ItemGraph(PartCard):
    """Sets, Mods and Arcanes, in the pane: what the clicked item goes for and its price each day. A mod or arcane has one graph unranked
    and one at max rank."""

    def __init__(self, parent, app):
        super().__init__(parent, app, None)
        self.cv.configure(width=100, height=250)
        self.maxed = None                                # which rank you picked; None: the one to sell now, or the best you have
        self._read = {}                                  # what the graph has read for this item

    def show(self, row, values=None, parts=()):
        """row, values: as on the list (App._inv_rows), or None. parts: [(item, how many)] of a set."""
        self.row, self.values, self.parts, self._read = row, values, parts, {}
        self.draw()

    def again(self):
        """Its history was saved just now."""
        self._read = {}
        self.draw()

    def _top(self):
        """Show the max rank?"""
        r = self.row
        if not r.get("max_rank"):
            return False
        if self.maxed is not None:
            return self.maxed
        sig = self.app._sell_got.get(r["slug"])
        if sig and sig["good"]:                          # the one the pane says is good to sell
            return sig["rank"] == r["max_rank"]
        return any(rank >= r["max_rank"] for rank in r["ranks"]) or not r["have"]

    def _entry(self):
        e = self.app._inv_prices.get(self.row["slug"]) or {}
        return (e.get("max") or {}) if self._top() else e

    def _history(self):
        rank = self.row["max_rank"] if self._top() else 0
        if rank not in self._read:
            self._read[rank] = core.item_history(self.app.cfg["platform"], self.row["item"], rank)
        return self._read[rank]

    def _second(self):
        if self.parts and "parts" not in self._read:
            self._read["parts"] = core.parts_history(self.app.cfg["platform"], self.parts)
        return self._read.get("parts") or []

    def _get_history(self):
        slug = self.row["slug"]
        self.app._fetch_history(slug, self.row["item"])
        return "Getting price history…" if slug in self.app._history_busy else "No sales in the last 90 days."

    def draw(self):
        c, r = self.cv, self.row
        c.delete("all")
        self._plot = None
        if r is None:
            return
        p, e, v = PALETTES[current_mode()], self._entry(), self.values
        c.configure(background=p["panel"])
        w, h = max(c.winfo_width() or 0, 300), max(c.winfo_height() or 0, 170)
        c.create_line(16, 0, w - 16, 0, fill=p["border"])
        price = e.get("steady")
        what = "set price" if r["tab"] == "Sets" else "price" if not r.get("max_rank") else \
            f"R{r['max_rank']} price" if self._top() else "unranked price"
        at = self._rank_buttons(p, r["max_rank"]) if r.get("max_rank") else 10
        y = self._text(c, 16, at, "?" if price is None else f"{plat_text(price)}p", ui_font(18, "bold"), price_colour(p, price), 120)
        low_y = self._text(c, 16, y, what, ui_font(9), p["muted"], 120)
        y, apart = at + 3, v.get("parts_total")
        for text in (f"{plat_text(apart)}p as parts" if apart else "",
                     f"{e['n_steady']:,} sold in a week" if e.get("n_steady") else "",
                     f"{trend_text(core.price_trend(e))} in 2 weeks" if core.price_trend(e) is not None else ""):
            y = self._text(c, 146, y, text, ui_font(9), p["muted"], w - 160)
        self._graph(c, p, 12, max(y, low_y) + 10, w - 12, h - 2)

    def _rank_buttons(self, p, top_rank):
        """Unranked / R10: the graph and the numbers over it are for one of them, never both. Returns where the rest starts."""
        c, x = self.cv, 16
        c.delete("rank")
        for text, top in (("Unranked", False), (f"R{top_rank} (max)", True)):
            on, tag = top == self._top(), f"rank{int(top)}"
            i = c.create_text(x + 14, 24, text=text, anchor="w", font=ui_font(9, "bold"), fill="#ffffff" if on else p["fg"], tags=("rank", tag))
            end = (c.bbox(i) or (0, 0, x + 80))[2] + 14
            box = round_rect(c, x, 11, end, 37, 7, fill=p["accent"] if on else p["field"], outline=p["accent"] if on else p["border"],
                             tags=("rank", tag))
            c.tag_lower(box, i)
            c.tag_bind(tag, "<Button-1>", lambda e, t=top: self.pick_rank(t))
            c.tag_bind(tag, "<Enter>", lambda e: c.config(cursor="hand2"))
            c.tag_bind(tag, "<Leave>", lambda e: c.config(cursor=""))
            x = end + 6
        return 46

    def _title(self):
        r = self.row
        if r["tab"] == "Sets":
            return super()._title()
        return "Price" if not r.get("max_rank") else f"R{r['max_rank']} price" if self._top() else "Unranked price"

    def _later(self):
        return self.app.long_term(self.row["slug"], self.values["price"], self.row["vaulted"]) if self.row["tab"] == "Sets" else None

    def pick_rank(self, top):
        self.maxed = top
        self.draw()


class ItemPane(SidePane):
    """Sets, Mods and Arcanes: the clicked item with its picture, what you have of it, a set's parts or a mod's ranks with what each
    goes for, and its past prices (ItemGraph)."""
    HEAD = 92

    def __init__(self, page, app, below, name):
        self.name, self.row, self.values, self.parts = name, None, None, []
        super().__init__(page, app, below, ItemGraph, {"Sets": "a set", "Mods": "a mod", "Arcanes": "an arcane"}[name])
        for tag, opts in {"fact": dict(spacing1=1, spacing3=2), "head": dict(font=ui_font(10, "bold"), spacing1=12, spacing3=4),
                          "row": dict(spacing1=2, spacing3=2), "sum": dict(font=ui_font(10, "bold"), spacing1=6, spacing3=2),
                          "note": dict(font=ui_font(9), spacing1=3), "link": dict(font=ui_font(9), spacing1=10)}.items():
            self.text.tag_configure(tag, **opts)
        self.text.bind("<Configure>", lambda e: self.text.config(tabs=(max(120, e.width - 96), "right", max(180, e.width - 34), "right")))
        self.text.tag_bind("link", "<Button-1>", lambda e: webbrowser.open(f"https://warframe.market/items/{self.row['slug']}"))
        self.text.tag_bind("link", "<Enter>", lambda e: self.text.config(cursor="hand2"))
        self.text.tag_bind("link", "<Leave>", lambda e: self.text.config(cursor="arrow"))
        self.text.tag_configure("sell", font=ui_font(9), spacing1=10)
        self.text.tag_configure("look", font=ui_font(9), spacing1=4)
        self.text.tag_bind("look", "<Button-1>", lambda e: self.app.look_at(self.row))
        self.text.tag_bind("look", "<Enter>", lambda e: self.text.config(cursor="hand2"))
        self.text.tag_bind("look", "<Leave>", lambda e: self.text.config(cursor="arrow"))
        self.text.tag_configure("verdict", font=ui_font(10, "bold"), spacing1=2, spacing3=4)
        self.text.tag_bind("sell", "<Button-1>", lambda e: self.app.open_listing_of(self.row))
        self.text.tag_bind("sell", "<Enter>", lambda e: self.text.config(cursor="hand2"))
        self.text.tag_bind("sell", "<Leave>", lambda e: self.text.config(cursor="arrow"))

    def _build_main(self):
        box = tk.Frame(self, borderwidth=0, highlightthickness=0)
        self.top = tk.Canvas(box, highlightthickness=0, borderwidth=0, height=self.HEAD, width=100)
        self.top.pack(fill="x")
        self.top.bind("<Configure>", lambda e: self.draw_top())
        self.top.tag_bind("look", "<Button-1>", lambda e: self.app.look_at(self.row))
        self.top.tag_bind("look", "<Enter>", lambda e: (self.top.config(cursor="hand2"), self.app.get_big(self.row)))
        self.top.tag_bind("look", "<Leave>", lambda e: self.top.config(cursor=""))
        self.text = self._text_box(box)
        self.text.config(pady=0)
        self.text.pack(fill="both", expand=True)
        return box

    def has_any(self):
        return self.row is not None

    def graph_height(self, h):
        rows = len(self.parts) + 8 if self.parts else len(set(self.row["ranks"]) | {0, self.row.get("max_rank") or 0}) + 1
        if self.row["tab"] != "Sets":                    # what it does: its lines, about, and the ones around it
            rows += sum(3 + sum(1 + len(line) // 50 for line in t.split("\n")) for t in core.item_effect(self.row["item"])[-1:])
        return max(super().graph_height(h), min(420, h - 220 - 21 * rows))       # (the text's height, about: the graph has the rest)

    def close(self):
        self.closed = True
        self.app.inv_trees[self.name].selection_set(())
        self.place_it()
        self.app._item_columns(self.name)

    def show(self, row, values=None):
        """row, values: as on the list (App._inv_rows); None = there's nothing to show."""
        self.row, self.values = row, values
        self.parts = self.app._set_parts(row) if row and row["tab"] == "Sets" else []
        self.place_it()
        self.graph.show(row, values, [(it, p["need"]) for p, it in self.parts])
        self.draw()

    def draw_top(self):
        """The picture, the name, and what kind of thing it is."""
        c, r = self.top, self.row
        c.delete("all")
        if r is None:
            return
        p, w = PALETTES[current_mode()], max(c.winfo_width() or 0, 300)
        c.configure(background=p["panel"])
        look = () if r["tab"] == "Sets" else ("look",)
        item_picture(c, self.app, p, self.app._item_face(it=r["item"]), 48, 48, 64, look)
        if look:
            magnifier(c, p, 70, 72, look)
        y = PartCard._text(c, 92, 14, r["name"], ui_font(13, "bold"), p["fg"], w - 92 - 34)
        tags = set(r["item"].get("tags") or ())
        if r["tab"] == "Sets":
            state = {True: "Vaulted", False: "Farmable", core.RESURGENCE: "Resurgence"}.get(r["vaulted"], "") if r["prime"] else ""
            color = {False: "green", core.RESURGENCE: "orange"}.get(r["vaulted"], "muted")
            facts = [f"{r['ducats']} ducats" if r.get("ducats") else ""]
        else:
            state = next((t.capitalize() for t in ("legendary", "rare", "uncommon", "common", "peculiar") if t in tags), "")
            color, facts = "muted", [f"up to R{r['max_rank']}" if r.get("max_rank") else ""]
        i = c.create_text(92, y + 3, text=state, anchor="nw", font=ui_font(9), fill=p[color])
        x = (c.bbox(i) or (0, 0, 92))[2] if state else 92
        facts = "  ·  ".join(f for f in facts if f)
        c.create_text(x, y + 3, text=("  ·  " if state and facts else "") + facts, anchor="nw", font=ui_font(9), fill=p["muted"])

    def draw(self):
        p, r, v, t = PALETTES[current_mode()], self.row, self.values, self.text
        back = p["panel"]
        self.config(background=back)
        self.main.config(background=back)
        self.x.config(background=back, foreground=p["muted"])
        self.draw_top()
        t.config(state="normal", background=back, foreground=p["fg"], highlightthickness=0)
        t.delete("1.0", "end")
        if r is not None:
            for tag, color in (("fact", "muted"), ("note", "muted"), ("more", "muted"), ("bad", "red"), ("good", "green"), ("link", "link"), ("sell", "link"),
                               ("look", "link"), ("moving", "accent")):
                t.tag_configure(tag, foreground=p[color])
            sig = self.app._sell_got.get(r["slug"])
            if sig and sig["kind"] == "hold":
                t.insert("end", "Hold: ", ("verdict", "moving"))
                t.insert("end", f"projected to go up, {sig['why'].removeprefix('hold, ')}\n", "verdict")
                if sig["was"]:
                    t.insert("end", f"{sig['was'][:1].upper()}{sig['was'][1:]} right now, but primes at this point usually keep going up.\n", "note")
            elif sig and sig["kind"]:
                rank = f"R{sig['rank']}: " if r.get("max_rank") else ""
                usual = f" {plat_text(sig['usual'])}p" if sig["usual"] else ""
                t.insert("end", f"{SELL}: " if sig["good"] else "Low now: ", ("verdict", "good") if sig["good"] else ("verdict", "more"))
                why = sig["why"].replace(" usual", f" its usual{usual}")
                t.insert("end", rank + why + (f", {plat_text(sig['over'])}p over its usual{usual}" if sig["kind"] == "high" and why == sig["why"]
                                              else "") + "\n", "verdict")
            (self._set if r["tab"] == "Sets" else self._ranks)(r, v)
            if self.app._can_list(r):
                t.insert("end", ("Edit your listing…" if v["listed"] else "List on warframe.market…") + "\n", "sell")
            t.insert("end", "Open on warframe.market", "link")
        t.config(state="disabled")

    def _facts(self, *facts):
        self.text.insert("end", "  ·  ".join(f for f in facts if f) + "\n", "fact")

    def _set(self, r, v):
        t, n = self.text, r.get("complete") or 0
        spare = f"{core.spare_text(v)} spare" + (f", {plat_text(v['spare_worth'])}p" if v["spare_worth"] else "") if v["spare"] else ""
        self._facts(f"{n} full set" + ("" if n == 1 else "s") if n else "No full set", "built" if r["built"] else "",
                    "mastered" if r["mastered"] else "", spare, "listed" if v["listed"] else "")
        later = self.app.long_term(r["slug"], v["price"], r["vaulted"])
        if later:
            t.insert("end", "Later\n", "head")
            for line in core.long_lines(later) if not core.varzia_soon(r["slug"], r["vaulted"]) else ():
                t.insert("end", line + "\n", "row" if any(later["ahead"].values()) else ("row", "more"))
            t.insert("end", (later["why"][:1].upper() + later["why"][1:] + ". " if later["why"] else "") + later["more"] + "\n", "note")
        if not self.parts:
            return
        base = r["name"].removesuffix(" Set") + " "
        t.insert("end", "Parts", "head")
        t.insert("end", "\thave\teach\n", ("note", "more"))
        any_, lack, cost = any(p["have"] for p, _it in self.parts), 0, 0
        for p, _it in self.parts:
            plat = core.item_price(self.app._inv_prices.get(p["slug"]))
            short = max(0, p["need"] - p["have"])
            lack, cost = lack + short, None if cost is None or short and plat is None else cost + short * (plat or 0)
            t.insert("end", core.short_name(p["name"]).removeprefix(base), "row")
            t.insert("end", f"\t{p['have']}/{p['need']}", ("row", "bad" if any_ else "more") if short else ("row", "good"))
            t.insert("end", f"\t{'?' if plat is None else plat_text(plat) + 'p'}\n", "row")
        price, apart = v["price"], v["parts_total"]
        if price is not None and apart:
            better = round(price - apart)
            t.insert("end", f"All parts\t\t{plat_text(apart)}p\n", "sum")
            t.insert("end", (f"The set sells for {better}p more than its parts." if better > 0 else
                             f"The parts sell for {-better}p more than the set." if better < 0 else "The set and its parts sell for the same.") + "\n",
                     ("note", "good") if better and any_ else "note")
        if any_ and lack:
            t.insert("end", f"You need {lack} more part" + ("" if lack == 1 else "s") +
                     (f", about {plat_text(cost)}p." if cost else ".") + "\n", "note")

    def _ranks(self, r, v):
        t, e = self.text, self.app._inv_prices.get(r["slug"]) or {}
        spare = f"{core.spare_text(v)} spare" + (f", {plat_text(v['spare_worth'])}p" if v["spare_worth"] else "") if v["spare"] else \
            core.to_max_text(r, v)
        self._facts(f"You have {r['have']:,}" if r["have"] else "You have none", f"{r['equipped']} in a build" if r["equipped"] else "",
                    spare, "listed" if v["listed"] else "")
        if r["have"] > 1 and v["total"]:
            self._facts(f"All {r['have']:,} together: {plat_text(v['total'])}p")
        top = r.get("max_rank") or 0
        t.insert("end", "Rank", "head")
        t.insert("end", "\thave\teach\n", ("note", "more"))
        for rank in sorted({0, top} | set(r["ranks"])):
            plat = v["price"] if rank == 0 else v["max"] if rank == top else None
            t.insert("end", "Unranked" if rank == 0 else f"R{rank}" + (" (max)" if rank == top else ""), "row")
            t.insert("end", f"\t{format(r['ranks'].get(rank) or '–', ',' if r['ranks'].get(rank) else '')}", "row" if r["ranks"].get(rank) else ("row", "more"))
            t.insert("end", f"\t{'–' if rank not in (0, top) else '?' if plat is None else plat_text(plat) + 'p'}\n",
                     ("row", "more") if plat is None else "row")
        if e.get("variants"):
            t.insert("end", "That's the price of the cheapest kind.\n", "note")
        texts = core.item_effect(r["item"])
        if texts:
            table, last = core.effect_table(texts), len(texts) - 1
            t.insert("end", "What it does" + (f" at R{last}" if last else "") + "\n", "head")
            put_effect(t, texts[-1], table, "row")
            if table and table["rows"][0]:
                t.insert("end", "Unranked: " + "  ·  ".join(table["rows"][0]) + "\n", "note")
            t.insert("end", "Big picture" + (" and every rank" if last else "") + "\n", "look")


# ---------------------------------------------------------------- the Trades page's cards

_widths = {}
_fonts = {}


def clip(widget, text, font, room):
    """text as it fits in `room` pixels (or as wide as `room`, a text), cut off with … when it's too long."""
    try:
        from tkinter import font as tkfont
        f = _fonts.get(font) or _fonts.setdefault(font, tkfont.Font(root=widget, font=font))
        room = f.measure(room) if isinstance(room, str) else room
        if text_width(widget, text, font) <= room:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if f.measure(text[:mid].rstrip() + "…") <= room else (lo, mid - 1)
        return text[:lo].rstrip() + "…"
    except (ImportError, tk.TclError):
        return text


def text_width(widget, text, font):
    """How many pixels wide a text is. Remembered: a page of cards asks for hundreds, mostly the same ones."""
    wide = _widths.get((text, font))
    if wide is None:
        try:
            from tkinter import font as tkfont
            wide = (_fonts.get(font) or _fonts.setdefault(font, tkfont.Font(root=widget, font=font))).measure(text)
        except (ImportError, tk.TclError):
            return 7 * len(text)
        if len(_widths) > 5000:
            _widths.clear()
        _widths[text, font] = wide
    return wide


def signed(net):
    """'+65p' / '−36p' / '' for the plat a trade brought in or cost."""
    return f"{'+' if net > 0 else '−'}{abs(net):,}p" if net else ""


def rank_pill(cv, p, x, y, rank, back, tags=(), color=None):
    """A trade's rank as a small label at (x, y), its left middle: in its color, Great filled with a ★ (as in Trade
    Watch). color: for other ranks than a trade's. Returns where it ends."""
    color, great = color or p[core.DEAL_COLORS[rank]], rank == "Great"
    i = cv.create_text(x + 8, y, text="★ Great" if great else rank, anchor="w", font=ui_font(9, "bold"),
                       fill=p["fg"] if great else color, tags=tags)
    box = cv.bbox(i)
    end = (box[2] if box else x + 40) + 8
    pill = round_rect(cv, x, y - 10, end, y + 10, 7, fill=mix(back, color, 0.42 if great else 0.16), outline="", tags=tags)
    cv.tag_lower(pill, i)
    return end


# Warframe's polarity symbols, on a 100 x 100 square: the outline, then what's cut out of it
POLARITY_SHAPES = {
    "Madurai": ([(8, 24), (41, 8), (41, 45), (69, 21), (77, 18), (86, 20), (96, 31), (74, 41), (52, 56), (35, 74), (22, 94), (18, 94), (21, 33), (16, 27)],),
    "Vazarin": ([(7, 13), (71, 11), (78, 5), (86, 32), (88, 50), (83, 71), (71, 94), (63, 74), (49, 52), (30, 31)],
                [(55, 36), (77, 35), (76, 47), (71, 59)]),
    "Naramon": ([(4, 38), (78, 38), (80, 24), (84, 29), (97, 60), (26, 60), (20, 76), (16, 68)],)}
_polarity_pictures = {}


def polarity_picture(root, name, color, size=18):
    """A polarity's symbol with smooth edges and nothing behind it, or None for one without a symbol."""
    if name not in POLARITY_SHAPES:
        return None
    if (name, color, size) not in _polarity_pictures:
        def inside(x, y, shape):
            odd = False
            for (ax, ay), (bx, by) in zip(shape, shape[1:] + shape[:1]):
                if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
                    odd = not odd
            return odd
        rgb, fine = bytes(int(color[i:i + 2], 16) for i in (1, 3, 5)), 5
        rgba = bytearray()
        for y in range(size):
            for x in range(size):
                hits = sum(sum(inside((x + (i + 0.5) / fine) * 100 / size, (y + (j + 0.5) / fine) * 100 / size, shape)
                               for shape in POLARITY_SHAPES[name]) % 2 for i in range(fine) for j in range(fine))
                rgba += rgb + bytes([round(hits * 255 / fine ** 2)])
        _polarity_pictures[name, color, size] = tk.PhotoImage(master=root, data=base64.b64encode(core.png(size, size, bytes(rgba))))
    return _polarity_pictures[name, color, size]


def item_picture(cv, app, p, face, x, y, size, tags=()):
    """An item's picture in a square of `size` (64 or 128) with its middle at (x, y), a part's type in the corner. No
    picture (yet): what kind of thing it is, in grey."""
    img = app.art.get(face["thumb"], 128 // size)
    if img is None:
        cv.create_text(x, y, text=face["kind"], font=ui_font(9, "bold"), fill=p["grey"], tags=tags)
        return
    cv.create_image(x, y, image=img, tags=tags)
    shrink, r = (BADGE_SHRINK, 24) if size == 128 else (LIST_SHRINK, 14)
    badge = None if not face["part"] or is_blueprint(face["part"]) else app.art.get(face["part"], shrink)
    if badge is not None:
        bx = x + size / 2 - r + 2
        by = y + size / 2 - r + 2
        cv.create_oval(bx - r, by - r, bx + r, by + r, fill=p["field"], outline=p["border"], tags=tags)
        cv.create_image(bx, by, image=badge, tags=tags)


def rolls_text(n):
    return f"{n:,} reroll" + ("" if n == 1 else "s") if n else "unrolled"


def fitted(cv, text, size, room, *bold):
    """(text, font) for a line in that much room: a bit smaller if that's enough, else cut off."""
    for n in (size, size - 1):
        if text_width(cv, text, ui_font(n, *bold)) <= room:
            return text, ui_font(n, *bold)
    return clip(cv, text, ui_font(size - 1, *bold), room), ui_font(size - 1, *bold)


def stat_rows(cv, p, r, x, y, right, high, size, back, tags=()):
    """A riven's stats, one under the other from (x, y), `high` pixels each: how well it rolled on the left, the number, what it is, each
    in a column of its own. d, Dec 24: "the stat tier rating should be on the left, not right. and the alignment should look nice"."""
    stats = r["pos"] + r["neg"]
    parts = [x["text"].partition(" ") if x["text"] != x["stat"] else ("", "", x["stat"]) for x in stats]
    font, chip = ui_font(size), 16 + size
    number = x + chip + 7 + max([text_width(cv, value, font) for value, _s, _n in parts], default=0)
    for k, (stat, (value, _space, name)) in enumerate(zip(stats, parts)):
        mid, good, color = y + high * (k + 0.5), stat["grade"][0] in "SA", p["red" if stat in r["neg"] else "fg"]
        tone = p["green" if good else "muted"]
        round_rect(cv, x, mid - high / 2 + 2, x + chip, mid + high / 2 - 2, 5, fill=mix(back, tone, 0.18), outline="", tags=tags)
        cv.create_text(x + chip / 2, mid, text=stat["grade"].replace("-", "\u2212"), font=ui_font(size - 1, "bold"), fill=tone, tags=tags)
        cv.create_text(number, mid, text=value, anchor="e", font=font, fill=color, tags=tags)
        name, small = fitted(cv, name, size, right - number - 5)
        cv.create_text(number + 5, mid, text=name, anchor="w", font=small, fill=color, tags=tags)
    return y + high * len(stats)


def small_tip(widget, text, x, y):
    """A line that explains what's under the mouse, at (x, y) of the screen. It stays until it's destroyed."""
    tip, p = tk.Toplevel(widget), PALETTES[current_mode()]
    tip.wm_overrideredirect(True)
    tip.attributes("-topmost", True)
    tip.wm_geometry(f"+{x + 14}+{y + 18}")
    tk.Label(tip, text=text, background=p["tip_bg"], foreground=p["fg"], relief="solid", borderwidth=1, padx=6, pady=4, justify="left",
             wraplength=360).pack()
    return tip


def magnifier(cv, p, x, y, tags=("magnifier",)):
    """A small magnifying glass in a circle with its middle at (x, y): this picture opens."""
    cv.create_oval(x - 10, y - 10, x + 10, y + 10, fill=p["field"], outline=p["accent"], tags=tags)
    cv.create_oval(x - 5, y - 5, x + 2, y + 2, outline=p["accent"], width=2, tags=tags)
    cv.create_line(x + 1, y + 1, x + 5, y + 5, fill=p["accent"], width=2, tags=tags)


def put_effect(t, text, table, tag):
    """An effect into a Text, the numbers that change with the rank in the tag "moving" (core.effect_table)."""
    at, spans = 0, core.number_spans(text)
    for k in (table or {}).get("moving") or ():
        if k < len(spans):
            a, b = spans[k]
            t.insert("end", text[at:a], tag)
            t.insert("end", text[a:b], (tag, "moving"))
            at = b
    t.insert("end", text[at:] + "\n", tag)


class LookView(tk.Frame):
    """A mod's or arcane's picture, big, and what it does at every rank, or a riven's card and its stats with their grades, over the middle
    of the window. A click outside it, × or Esc closes it, and presses nothing else: it has the mouse to itself. d, Dec 23: "I should be
    able to click on the picture of a mod/arcane to see what it does". Mods and rivens are drawn like in the game (DrawnCards)."""
    ART, PAD, TEXT = 356, 24, 440                        # the picture's column, the space around, the text's width at most
    WAIT, LOOK = 0.4, 15                                 # it opens once its picture is here, or after so many seconds; ms between looks

    def __init__(self, app):
        super().__init__(app, borderwidth=0, highlightthickness=1)
        self.app, self.row, self.before, self.size = app, None, None, None      # size: None = not on show
        self.coming = None                               # the row whose picture is on its way
        self.cv = tk.Canvas(self, highlightthickness=0, borderwidth=0, width=self.ART, height=100)
        self.cv.pack(side="left", fill="y", padx=(self.PAD, 0), pady=self.PAD)
        self.text = tk.Text(self, width=10, height=5, wrap="word", relief="flat", borderwidth=0, highlightthickness=0, padx=0, pady=0,
                            cursor="arrow", font=ui_font(11))
        self.bar = ttk.Scrollbar(self, command=self.text.yview)
        self.text.config(yscrollcommand=self._scrolled)
        self.text.pack(side="left", fill="both", expand=True, padx=(self.PAD, 34), pady=self.PAD)
        for tag, opts in {"name": dict(font=ui_font(16, "bold"), spacing3=2), "fact": dict(font=ui_font(10), spacing3=4),
                          "head": dict(font=ui_font(10, "bold"), spacing1=14, spacing3=4), "does": dict(font=ui_font(12), spacing3=3),
                          "row": dict(font=ui_font(10), spacing1=3, spacing3=3, tabs=(40, 130), lmargin2=130),
                          "stat": dict(font=ui_font(12), spacing1=3, spacing3=3), "rank": dict(font=ui_font(10, "bold")),
                          "mine": dict(font=ui_font(10, "bold")), "moving": {}, "muted": {}, "bad": {}, "good": {}}.items():
            self.text.tag_configure(tag, **opts)
        self.x = tk.Label(self, text="×", font=ui_font(15), cursor="hand2", borderwidth=0)
        self.x.bind("<Button-1>", lambda e: self.close())
        self.x.place(relx=1.0, x=-10, y=6, anchor="ne")
        for w in (self, self.cv, self.text):
            w.bind("<Escape>", lambda e: self.close())
        self.bind("<Button-1>", self._outside)
        app.bind("<Configure>", lambda e: self.place_it() if e.widget is app else None, add="+")

    def open(self, row):
        """Show it with its picture, which takes about 0.1 s the first time. d, Dec 23: "the mod picture itself now appears small when the
        window first comes up, then gets bigger"."""
        if self.coming is not row:                       # (a second click: it's coming)
            self.coming = row
            self._open_when_here(row, time.time() + self.WAIT)

    def _open_when_here(self, row, until):
        if self.coming is not row:                       # another one was clicked
            return
        if self.settled(row) or time.time() > until:
            self.coming = None
            self.show(row)
        else:
            self.app.after(self.LOOK, lambda: self._open_when_here(row, until))

    def card_high(self):
        """How high a card can be in this window."""
        return max(self.app.winfo_height() or 0, 400) - 40 - 2 * self.PAD - 2

    def settled(self, row):
        """Is its picture here, or known not to be had? Asks for it if not."""
        card = self.app.drawn_cards.get(row, self.card_high())
        return card[1] is not None if card else "pos" in row or self.app.art.settled(core.big_picture(row["item"]))

    def show(self, row):
        if self.row is None:
            try:
                self.before = self.app.focus_get()
            except KeyError:                             # (a drop-down list has it: tkinter doesn't know those)
                self.before = None
        self.row = row
        self.draw()
        self.lift()
        self.place_it()
        self.focus_set()
        try:
            self.grab_set()                              # a click outside comes here, and to nothing else
        except tk.TclError as e:                         # (another window has the mouse: × and Esc still close it)
            logger.info("the big picture couldn't take the mouse: %s", e)

    def close(self):
        if self.row is None:
            return
        self.row = self.size = None
        self.grab_release()
        self.place_forget()
        if self.before is not None:
            self.before.focus_set()

    def _outside(self, e):
        w, h = self.size or (0, 0)
        if not (0 <= e.x < w and 0 <= e.y < h):
            self.close()

    def _scrolled(self, first, last):
        self.bar.set(first, last)
        if float(first) <= 0 and float(last) >= 1:
            self.bar.place_forget()
        else:
            self.bar.place(relx=1.0, x=-6, y=40, relheight=1.0, height=-52, anchor="ne")

    def place_it(self):
        """In the middle, as high as the picture and the text need, if the window has that. It's measured and drawn out of sight, so it's
        first seen as it stays. d, Dec 23: "it looks like the window flashes in full screen, then minimizes"."""
        if self.row is None:
            return
        full_w, full_h = max(self.app.winfo_width() or 0, 700), max(self.app.winfo_height() or 0, 400)
        w, shown = min(full_w - 40, self.ART + self.TEXT + self.PAD + 60), self.size
        if shown is None:
            self._put(w, full_h - 40)
        elif shown[0] != w:                              # (the main window got narrower or wider)
            self._put(w, shown[1], seen=True)
        self.draw_art()
        try:
            tall = self.text.count("1.0", "end", "ypixels")
        except tk.TclError:
            tall = None
        tall = (tall[0] if isinstance(tall, tuple) else tall) or 300
        least = shown[1] if shown else 0                 # (it doesn't shrink while you look at it)
        self.size = w, min(full_h - 40, max(tall + 8 + 2 * self.PAD + 2, self.art_h + 2 * self.PAD + 2, least))
        if shown is None:
            self._put(*self.size)
        if self.size != shown:
            self._put(*self.size, seen=True)

    def _put(self, w, h, seen=False):
        self.place(**(dict(relx=0.5, rely=0.5, x=0, y=0, anchor="center") if seen else
                      dict(relx=0, rely=0, x=-w - 100, y=0, anchor="nw")), width=w, height=h)
        self.update_idletasks()                          # the text wraps at its new width

    def draw_art(self):
        """The card as in the game, or the big picture. Until it's here, only room for it: a card is 250 x 365, other pictures are lower.
        None at all: the small one."""
        cv, p = self.cv, PALETTES[current_mode()]
        cv.delete("all")
        card = self.app.drawn_cards.get(self.row, self.card_high())
        if card:
            plan, img = card
            self.art_h = plan["size"][1]
            if img is not None:
                left = (self.ART - plan["size"][0]) // 2
                cv.create_image(left, 0, image=img, anchor="nw")
                for x, y, anchor, size, bold, color, text in plan["words"]:
                    for off, tone in ((1, "#000000"), (0, color)):
                        cv.create_text(left + x + off, y + off, text=text, anchor=anchor, font=card_font(size, bold), fill=tone)
            return
        if "pos" in self.row:                            # (it couldn't be drawn: its stats are beside it)
            self.art_h = 200
            return
        item, rel = self.row["item"], core.big_picture(self.row["item"])
        img = self.app.art.get(rel)
        if img is not None and (img.width() or 0) > self.ART:                    # the newer arcanes' are wide
            img = self.app.art.get(rel, 2)
        elif img is not None and (img.width() or self.ART) * 2 <= 200:           # the older arcanes' are tiny
            img = self.app.art.bigger(rel)
        if img is None:
            face = self.app._item_face(it=item)
            small = self.app.art.get(face["thumb"])
            card, none = small is not None and (small.height() or 0) > (small.width() or 0), self.app.art.settled(rel)
            self.art_h = 374 if card and not none else 266
            if none:
                item_picture(cv, self.app, p, face, self.ART / 2, self.art_h / 2, 128)
        else:
            self.art_h = max(200, img.height() or 0)
            cv.create_image(self.ART / 2, 0, image=img, anchor="n")

    def draw(self):
        p, r, t = PALETTES[current_mode()], self.row, self.text
        back = p["panel"]
        self.config(background=back, highlightbackground=p["accent"], highlightcolor=p["accent"])
        self.cv.config(background=back)
        self.x.config(background=back, foreground=p["muted"])
        t.config(state="normal", background=back, foreground=p["fg"])
        for tag, color in (("fact", "muted"), ("muted", "muted"), ("moving", "accent"), ("bad", "red"), ("good", "green")):
            t.tag_configure(tag, foreground=p[color])
        t.delete("1.0", "end")
        if "pos" in r:
            self._draw_riven(p, r, t)
            t.config(state="disabled")
            return
        top, tags = r.get("max_rank") or 0, set(r["item"].get("tags") or ())
        t.insert("end", r["name"] + "\n", "name")
        t.insert("end", "  ·  ".join(f for f in (
            next((k.capitalize() for k in ("legendary", "rare", "uncommon", "common", "peculiar") if k in tags), ""),
            f"up to R{top}" if top else "", f"you have {core.rank_text(r['ranks'], top) if top else r['have']}" if r["have"] else "you have none")
            if f) + "\n", "fact")
        texts = core.item_effect(r["item"])
        if not texts:
            t.insert("end", ("\nLooking up what it does…" if self.app._effects_busy else
                             "\nCouldn't find what this one does.") + "\n", "muted")
        else:
            table, last = core.effect_table(texts), len(texts) - 1
            t.insert("end", (f"At max rank, R{last}" if last else "At every rank" if top else "What it does") + "\n", "head")
            put_effect(t, texts[-1], table, "does")
            if last:
                t.insert("end", "Every rank\n", "head")
            for rank in range(last + 1) if last else ():
                n = r["ranks"].get(rank)
                t.insert("end", f"R{rank}\t", ("row", "mine") if n else ("row", "muted"))
                t.insert("end", (f"you have {n:,}" if n else "") + "\t", ("row", "muted"))
                t.insert("end", ("  ·  ".join(table["rows"][rank]) if table else texts[rank].replace("\n", " ")) + "\n", ("row", "mine") if n else "row")
        t.config(state="disabled")

    def _draw_riven(self, p, r, t):
        """Beside a riven's card: its stats with their grades, and what isn't on the card."""
        rate = core.riven_rating(r, core.riven_rolls()) if core.riven_rolls() else {}
        t.insert("end", r["name"] + "\n", "name")
        facts = [f"{r['type']} riven" if r.get("type") else "Riven", f"rank {r['rank']} now" if r.get("rank") is not None else "",
                 "in a build" if r.get("equipped") else ""]
        t.insert("end", "  ·  ".join(f for f in facts if f) + "\n", "fact")
        if rate.get("rank"):
            color = p[RIVEN_RANK_COLORS.get(rate["rank"], "fg")]
            t.tag_configure("rank", foreground=color, background=mix(p["panel"], color, 0.2))
            t.insert("end", f"  {rate['rank']}  ", "rank")
            t.insert("end", f"  {rate.get('why') or ''}\n", "fact")
        t.insert("end", f"Stats at R{core.RIVEN_MAX_RANK} and how good the rolls are\n", "head")
        t.tag_configure("stat", tabs=(16, "center", 120, "right", 130, "left"))
        for x in r["pos"] + r["neg"]:                    # the grade, the number, what it is
            value, _space, name = x["text"].partition(" ") if x["text"] != x["stat"] else ("", "", x["stat"])
            t.insert("end", "\t" + x["grade"].replace("-", "\u2212"), ("stat", "good" if x["grade"][0] in "SA" else "muted"))
            t.insert("end", f"\t{value}\t{name}\n", ("stat", "bad") if x in r["neg"] else "stat")
        if r.get("price"):
            t.insert("end", "\nYou ask  ", "muted")
            t.insert("end", f"{r['price']:,}p\n", "name")


class TradeSummary:
    """Trades, Cards: the plat and the ranks of the trades below, in one band."""
    TALL = 66

    def __init__(self, parent, app):
        self.app, self.numbers, self.ranks, self.rest = app, [], {}, 0
        self.cv = tk.Canvas(parent, highlightthickness=0, borderwidth=0, height=self.TALL)
        self.cv.bind("<Configure>", lambda e: self.draw())

    def show(self, numbers, ranks, rest):
        """numbers: [(what, number as text)]. ranks: {rank: how many trades}. rest: how many have no rank."""
        self.numbers, self.ranks, self.rest = numbers, ranks, rest
        self.draw()

    def draw(self):
        c, p = self.cv, PALETTES[current_mode()]
        c.delete("all")
        c.configure(background=p["bg"])
        w = c.winfo_width() or 0
        if w < 100 or not self.numbers:
            return
        round_rect(c, 0, 0, w - 1, self.TALL - 1, 10, fill=p["panel"], outline="")
        total = sum(self.ranks.values())
        step = min(124, (w - 28 - (300 if total else 0)) // len(self.numbers))
        x = 16
        for what, number in self.numbers:
            c.create_text(x, 12, text=clip(c, what, ui_font(9), step - 8), anchor="nw", font=ui_font(9), fill=p["muted"])
            c.create_text(x, 29, text=number, anchor="nw", font=ui_font(14, "bold"), fill=p["fg"])
            x += step
        if not total:
            return
        # the ranks: one bar, best first, and what each color is under it
        x0, x1 = x + 6, w - 16
        x, colors = x0, {r: mix(p["panel"], p[core.DEAL_COLORS[r]], {"Good": 0.55, "OK": 0.4}.get(r, 1)) for r in core.DEAL_LEVELS}
        shown = [(r, self.ranks[r]) for r in reversed(core.DEAL_LEVELS) if self.ranks.get(r)]
        for r, n in shown:
            end = x + (x1 - x0) * n / total
            c.create_rectangle(x, 17, max(x + 2, end - 2), 27, fill=colors[r], outline="")
            x = end
        x = x0
        for r, n in shown:
            c.create_rectangle(x, 41, x + 8, 49, fill=colors[r], outline="")
            i = c.create_text(x + 13, 45, text=f"{n} {r}", anchor="w", font=ui_font(9), fill=p["fg"])
            box = c.bbox(i)
            x = (box[2] if box else x + 50) + 12
        if self.rest and x1 - x > 90:
            c.create_text(x, 45, text=f"{self.rest} with no rating", anchor="w", font=ui_font(9), fill=p["muted"])


class StatTiles:
    """Stats: every stat in a box of its own, what you have of it and what changed. The one you click is on the graph."""
    GAP, LOW, TALL, LEAST = 8, 64, 88, 112       # TALL: with the small graph; LEAST: how narrow one gets

    def __init__(self, parent, on_pick, plain=False):
        """plain: never with small graphs."""
        self.plain, self.on_pick, self.tiles, self.picked, self.page, self.places = plain, on_pick, [], None, 999, []
        cv = self.cv = tk.Canvas(parent, highlightthickness=0, borderwidth=0, height=self.TALL, takefocus=1)
        cv.bind("<Configure>", lambda e: self.draw())
        cv.bind("<Button-1>", self._click)
        cv.bind("<Motion>", lambda e: self._over(self._at(e.x, e.y)))
        cv.bind("<Leave>", lambda e: self._over(None))
        cv.bind("<Left>", lambda e: self._step(-1))
        cv.bind("<Right>", lambda e: self._step(1))

    def show(self, tiles, picked):
        """tiles: [{"id", "name", "number", "note", "color" (of the note), "bars" or "line": the small graph's values}]."""
        self.tiles, self.picked = tiles, picked
        self.draw()

    def fit(self, tall):
        """tall: how high the page is. In a low window the graph gets the small graphs' room."""
        self.page = tall
        self.draw()

    def draw(self):
        c, p = self.cv, PALETTES[current_mode()]
        c.delete("all")
        c.configure(background=p["bg"])
        self.places = []
        w, n = c.winfo_width() or 0, len(self.tiles)
        if w < 100 or not n:
            return
        across = n if (w + self.GAP) // n - self.GAP >= self.LEAST else (n + 1) // 2
        rows, wide = -(-n // across), (w + self.GAP) / across - self.GAP
        small = self.plain or self.page < (480 if rows == 1 else 580)
        tall = self.LOW if small else self.TALL
        height = rows * (tall + self.GAP) - self.GAP
        if c.cget("height") not in (height, str(height)):
            c.configure(height=height)
        for i, t in enumerate(self.tiles):
            x, y = round(i % across * (wide + self.GAP)), i // across * (tall + self.GAP)
            on, x1 = t["id"] == self.picked, round(i % across * (wide + self.GAP) + wide)
            back = mix(p["panel"], p["accent"], 0.2) if on else p["panel"]
            self.places.append((x, y, x1, y + tall, t["id"]))
            round_rect(c, x + 1, y + 1, x1 - 2, y + tall - 2, 9, fill=back, outline=p["accent"] if on else p["panel"],
                       tags=("box", f"t{i}"))
            room = x1 - x - 20
            c.create_text(x + 10, y + 7, text=clip(c, t["name"], ui_font(9), room), anchor="nw", font=ui_font(9),
                          fill=p["fg"] if on else p["muted"])
            c.create_text(x + 10, y + 22, text=t["number"], anchor="nw", font=ui_font(13, "bold"), fill=p["fg"])
            c.create_text(x + 10, y + 44, text=clip(c, t["note"], ui_font(9), room), anchor="nw", font=ui_font(9),
                          fill=p[t["color"]])
            if not small:
                self._small_graph(c, t, x + 10, y + 64, x1 - 10, y + tall - 8, mix(back, p["accent"], 0.75))

    @staticmethod
    def _small_graph(c, t, x0, y0, x1, y1, color):
        vals = t.get("line") or t.get("bars") or []
        if len(vals) < 2:
            return
        lo, hi = 0 if t.get("bars") else min(vals), max(vals)
        Y = lambda v: y1 - (v - lo) / ((hi - lo) or 1) * (y1 - y0)
        if t.get("line"):
            c.create_line(*[z for i, v in enumerate(vals) for z in (x0 + (x1 - x0) * i / (len(vals) - 1), Y(v))], fill=color)
            return
        step = (x1 - x0) / len(vals)
        for i, v in enumerate(vals):
            if v:
                c.create_rectangle(x0 + i * step, min(Y(v), y1 - 1), x0 + max(i * step + 1, (i + 1) * step - 1), y1, fill=color,
                                   outline="")

    def _at(self, x, y):
        return next((who for x0, y0, x1, y1, who in self.places if x0 <= x <= x1 and y0 <= y <= y1), None)

    def _click(self, e):
        self.cv.focus_set()
        who = self._at(e.x, e.y)
        if who is not None:
            self.on_pick(who)

    def _step(self, n):
        ids = [t["id"] for t in self.tiles]
        if self.picked in ids:
            self.on_pick(ids[(ids.index(self.picked) + n) % len(ids)])

    def _over(self, who):
        p = PALETTES[current_mode()]
        self.cv.configure(cursor="hand2" if who is not None else "")
        for i, t in enumerate(self.tiles):
            if t["id"] != self.picked:
                self.cv.itemconfigure(f"t{i}", outline=p["muted"] if t["id"] == who else p["panel"])


def kind_bars(c, p, x0, y0, x1, y1, title, kinds, color, empty, rows=0):
    """What the plat of core.plat_by_kind came from: a bar per kind, as many as fit. rows: leave room for at least this many,
    so that two of these beside each other line up. Returns [(top, bottom, x0, x1, kind)]."""
    total = sum(k["plat"] for k in kinds)
    c.create_text(x0, y0, text=title, anchor="nw", font=ui_font(10, "bold"), fill=p["fg"])
    c.create_text(x1, y0 + 1, text=f"{total:,}p" if total else "", anchor="ne", font=ui_font(10, "bold"), fill=p["fg"])
    y = y0 + 28
    if not total:
        c.create_text(x0, y, text=empty, anchor="nw", font=ui_font(9), fill=p["muted"], width=x1 - x0)
        return []
    fits = max(1, int((y1 - y) // 24))
    row, out = min(34, max(24, (y1 - y) / max(len(kinds), rows, 1))), []
    left, right = x0 + 78, x1 - 96
    for k in kinds[:fits]:
        mid = y + row / 2
        c.create_text(x0, mid, text=k["kind"], anchor="w", font=ui_font(9), fill=p["fg"])
        c.create_rectangle(left, mid - 7, max(left + 2, left + (right - left) * k["plat"] / kinds[0]["plat"]), mid + 7, fill=color,
                           outline="")
        c.create_text(x1 - 38, mid, text=f"{k['plat']:,}p", anchor="e", font=ui_font(9, "bold"), fill=p["fg"])
        share = 100 * k["plat"] / total
        c.create_text(x1, mid, text="<1%" if share < 1 else f"{share:.0f}%", anchor="e", font=ui_font(9), fill=p["muted"])
        out.append((y, y + row, x0, x1, k))
        y += row
    return out


class StatWeek:
    """Stats, Week: the plat of each day, what it came from and the biggest sales, under the week's boxes (StatTiles)."""
    TOP, NONE = "Biggest sales", "You didn't sell anything this week"

    def __init__(self, parent, app):
        self.app, self.data = app, None
        self.cv = tk.Canvas(parent, highlightthickness=0, borderwidth=0, height=160)
        self.cv.bind("<Configure>", lambda e: self.draw())

    def show(self, data):
        """data: {"days": core.stat_week's, "kinds": core.plat_by_kind's or None (the item list isn't loaded yet), "sales":
        [{"face", "title", "note", "price", "rank"}], "now"}."""
        self.data = data
        self.draw()

    def draw(self):
        c, p = self.cv, PALETTES[current_mode()]
        c.delete("all")
        c.configure(background=p["bg"])
        w, h = c.winfo_width() or 0, c.winfo_height() or 0
        if w < 100 or not self.data:
            return
        gap = 8
        if w >= 960:                                     # three beside each other, or two on the left when it's narrow
            a, b = round(w * 0.36), round(w * 0.66)
            boxes = (0, 0, a - gap, h), (a, 0, b - gap, h), (b, 0, w, h)
        else:
            a, b = round(w * 0.54), h // 2
            boxes = (0, 0, a - gap, b - gap), (0, b, a - gap, h), (a, 0, w, h)
        for (x0, y0, x1, y1), part in zip(boxes, (self._days, self._kinds, self._sales)):
            round_rect(c, x0, y0, x1 - 1, y1 - 1, 10, fill=p["panel"], outline="")
            part(c, p, x0 + 14, y0 + 10, x1 - 14, y1 - 10)

    def _days(self, c, p, x0, y0, x1, y1):
        days = self.data["days"]
        c.create_text(x0, y0, text="Plat from trades per day", anchor="nw", font=ui_font(10, "bold"), fill=p["fg"])
        x = x1
        for text, color in (("Spent", p["red"]), ("Earned", p["green"])):
            i = c.create_text(x, y0 + 8, text=text, anchor="e", font=ui_font(9), fill=p["muted"])
            x = (c.bbox(i) or (x - 40,))[0] - 12
            c.create_rectangle(x, y0 + 4, x + 8, y0 + 12, fill=color, outline="")
            x -= 10
        top, low = max(d[1] for d in days), max(d[2] for d in days)
        a, b = y0 + 40, y1 - 18                          # room for a number over and under the bars, the days below
        b -= 14 if low else 0
        zero = a + (b - a) * (top / (top + low) if top + low else 1)
        each, scale = (x1 - x0) / 7, (b - a) / ((top + low) or 1)
        for i, (day, sold, bought) in enumerate(days):
            mid, half = x0 + each * (i + 0.5), min(18, each / 2 - 3)
            later = day > self.data["now"]
            for n, way, color in ((sold, -1, p["green"]), (bought, 1, p["red"])):
                if n:
                    end = zero + way * max(1, n * scale)
                    c.create_rectangle(mid - half, zero, mid + half, end, fill=color, outline="")
                    c.create_text(mid, end + way * 8, text=fmt_num(n), font=ui_font(8), fill=p["fg"])
            c.create_text(mid, y1 - 6, text=time.strftime("%a", time.gmtime(day)), font=ui_font(9),
                          fill=p["grey"] if later else p["fg"])
        c.create_line(x0, zero, x1, zero, fill=p["muted"])

    def _kinds(self, c, p, x0, y0, x1, y1):
        kinds = self.data["kinds"]
        kind_bars(c, p, x0, y0, x1, y1, "Where it came from", kinds or [], p["green"],
                  "Loading the item list…" if kinds is None else "You didn't sell anything this week")

    def _sales(self, c, p, x0, y0, x1, y1):
        sales = self.data["sales"]
        c.create_text(x0, y0, text=self.TOP, anchor="nw", font=ui_font(10, "bold"), fill=p["fg"])
        y = y0 + 26
        if not sales:
            c.create_text(x0, y + 2, text=self.NONE, anchor="nw", font=ui_font(9), fill=p["muted"])
        for s in sales[:max(1, int((y1 - y) // 44))]:
            img = self.app.art.get(s["face"]["thumb"], 4)
            if img is not None:
                c.create_image(x0 + 18, y + 20, image=img)
            else:                                        # no picture (yet): what kind of thing it is
                c.create_text(x0 + 18, y + 20, text=s["face"].get("kind", ""), font=ui_font(8), fill=p["grey"])
            i = c.create_text(x1, y + 12, text=s["price"], anchor="e", font=ui_font(10, "bold"), fill=p["fg"])
            room = (c.bbox(i) or (x1 - 50,))[0] - x0 - 52
            c.create_text(x0 + 44, y + 12, text=clip(c, s["title"], ui_font(9, "bold"), room), anchor="w",
                          font=ui_font(9, "bold"), fill=p["fg"])
            c.create_text(x0 + 44, y + 29, text=clip(c, s["note"], ui_font(9), x1 - x0 - 110), anchor="w", font=ui_font(9),
                          fill=p["muted"])
            if s["rank"]:
                c.create_text(x1, y + 29, text=s["rank"], anchor="e", font=ui_font(9, "bold"), fill=p[core.DEAL_COLORS[s["rank"]]])
            y += 44


class StatWorth(StatWeek):
    """Stats, Worth: what your stuff was worth each day, what it's made of and the things worth the most, under their boxes (StatTiles)."""
    TOP, NONE = "Worth the most", ""

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.spots, self.area = [], None
        self.cv.bind("<Motion>", self._hover)
        self.cv.bind("<Leave>", lambda e: self.cv.delete("hover"))

    def show(self, data):
        """data: {"points": [(ts, plat)], "kinds": core.worth_now's, "sales": its "top" as StatWeek shows them, "empty": what to say when
        there's nothing to count}."""
        self.spots = []
        super().show(data)

    def _days(self, c, p, x0, y0, x1, y1):
        """The graph, where a week has its days."""
        c.create_text(x0, y0, text="Worth over time", anchor="nw", font=ui_font(10, "bold"), fill=p["fg"])
        pts = self.data["points"]
        if len(pts) < 2:
            c.create_text(x0, y0 + 28, anchor="nw", width=x1 - x0, font=ui_font(9), fill=p["muted"], text=(
                "Reliquary saves this once a day from now on, so there's a graph from tomorrow." if pts else self.data["empty"] or
                "Your prices are a few days old. Press Check prices on an items page, and the graph starts."))
            return
        ticks = nice_ticks(min(v for _t, v in pts), max(v for _t, v in pts) + 1, max(2, min(5, int((y1 - y0 - 60) // 34))))
        lo, hi, t0, t1 = ticks[0], ticks[-1], pts[0][0], pts[-1][0]
        left, top, low = x0 + 44, y0 + 34, y1 - 20
        X, Y = lambda t: left + (t - t0) / ((t1 - t0) or 1) * (x1 - left - 4), lambda v: low - (v - lo) / ((hi - lo) or 1) * (low - top)
        for v in ticks:
            c.create_line(left, Y(v), x1, Y(v), fill=mix(p["panel"], p["muted"], 0.25))
            c.create_text(left - 6, Y(v), text=fmt_num(v), anchor="e", fill=p["muted"], font=ui_font(8))
        flat = [z for t, v in pts for z in (X(t), Y(v))]
        c.create_polygon(left, low, *flat, X(t1), low, fill=mix(p["panel"], p["accent"], 0.18), outline="")
        c.create_line(*flat, fill=p["accent"], width=2)
        for t, v in pts if len(pts) <= 14 else pts[-1:]:
            c.create_oval(X(t) - 3, Y(v) - 3, X(t) + 3, Y(v) + 3, fill=p["accent"], outline="")
        for t, anchor in ((t0, "w"), (t1, "e")):
            c.create_text(X(t), y1 - 6, text=day_text(t, "%b %d"), anchor=anchor, font=ui_font(8), fill=p["muted"])
        self.spots = [(X(t), Y(v), t, v) for t, v in pts]
        self.area = left, top, x1, low

    def _hover(self, e):
        """The mouse is on the graph: that day, and what it was worth."""
        c, p = self.cv, PALETTES[current_mode()]
        c.delete("hover")
        if not self.spots or not (self.area[0] - 10 <= e.x <= self.area[2] + 10 and self.area[1] - 10 <= e.y <= self.area[3] + 10):
            return
        x, y, t, v = min(self.spots, key=lambda s: abs(s[0] - e.x))
        c.create_line(x, self.area[1], x, self.area[3], fill=p["muted"], dash=(2, 3), tags="hover")
        c.create_oval(x - 4, y - 4, x + 4, y + 4, fill=p["accent"], outline=p["fg"], tags="hover")
        right = x < (self.area[0] + self.area[2]) / 2
        i = c.create_text(x + (12 if right else -12), self.area[1] + 14, text=f"{day_text(t, '%b %d')}   {v:,}p", anchor="w" if right else "e",
                          font=ui_font(9, "bold"), fill=p["fg"], tags="hover")
        a, b, d, f = c.bbox(i)
        c.tag_lower(round_rect(c, a - 6, b - 4, d + 6, f + 4, 6, fill=p["bg"], outline=p["muted"], tags="hover"), i)

    def _kinds(self, c, p, x0, y0, x1, y1):
        kind_bars(c, p, x0, y0, x1, y1, "What it's made of", self.data["kinds"], p["accent"], "")


class GoalDialog(tk.Toplevel):
    """Stats, Worth: how much plat you want to have."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("Plat goal")
        self.resizable(False, False)
        self.transient(app)
        self.bind("<Escape>", lambda e: self.close())
        self.bind("<Return>", lambda e: self.save())
        self.protocol("WM_DELETE_WINDOW", self.close)
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="How much plat do you want?", font=ui_font(12, "bold")).pack(anchor="w")
        ttk.Label(body, text="You'll see when you get there if you keep going like the last 30 days.", style="Muted.TLabel").pack(anchor="w", pady=(4, 8))
        self.v_goal = tk.StringVar(value=str(app.cfg.get("plat_goal") or ""))
        e = ttk.Entry(body, textvariable=self.v_goal, width=12)
        e.pack(anchor="w")
        bar = ttk.Frame(self, padding=(14, 0, 14, 14))
        bar.pack(fill="x")
        ttk.Button(bar, text="Save", style="Accent.TButton", command=self.save).pack(side="right")
        ttk.Button(bar, text="Cancel", command=self.close).pack(side="right", padx=6)
        ttk.Button(bar, text="No goal", command=lambda: self.save("")).pack(side="left")
        style_plain(self, PALETTES[current_mode()])
        show_window(self)
        e.focus_set()

    def save(self, text=None):
        self.app.cfg["plat_goal"] = min(int(re.sub(r"\D", "", self.v_goal.get() if text is None else text) or 0), 10_000_000)
        self.app.save_cfg()
        self.app._draw_stats()
        self.close()

    def close(self):
        self.app.goal_dlg = None
        self.destroy()


class TradeCards:
    """Trades, Cards: every trade as a card with a picture, what it went for and its rank, a few beside each other, under
    the day they were on. Only what's in view is drawn, so years of trades scroll as easily as a week."""
    WIDE, TALL, GAP, HEAD = 280, 88, 10, 34         # a card is at least WIDE; HEAD: the line with the day

    def __init__(self, parent, app, on_pick):
        self.app, self.on_pick = app, on_pick
        self.groups, self.cards, self.places, self.heads, self.empty = [], {}, {}, [], ""
        self.drawn, self.picked, self.over, self.wide, self.sel = set(), None, None, 0, set()
        self.frame = ttk.Frame(parent)
        cv = self.cv = tk.Canvas(self.frame, highlightthickness=0, borderwidth=0, takefocus=1, yscrollincrement=1)
        self.sb = ttk.Scrollbar(self.frame, orient="vertical", command=self._bar)
        self.sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        cv.configure(yscrollcommand=self._scrolled)
        cv.bind("<Configure>", lambda e: self.lay_out())
        cv.bind("<Button-1>", self._click)
        cv.bind("<Motion>", lambda e: self._hover(self.at(e.x, e.y)))
        cv.bind("<Leave>", lambda e: self._hover(None))
        cv.bind("<MouseWheel>", lambda e: self._wheel(-e.delta * 0.75))
        cv.bind("<Button-4>", lambda e: self._wheel(-90))                  # (the wheel on Linux)
        cv.bind("<Button-5>", lambda e: self._wheel(90))
        for key, step in (("Left", (-1, 0)), ("Right", (1, 0)), ("Up", (0, -1)), ("Down", (0, 1))):
            cv.bind(f"<{key}>", lambda e, s=step: self._step(*s))
        for key, way in (("Prior", -1), ("Next", 1)):
            cv.bind(f"<{key}>", lambda e, n=way: cv.yview_scroll(n, "pages"))
        for key, end in (("Home", 0), ("End", 1)):
            cv.bind(f"<{key}>", lambda e, n=end: cv.yview_moveto(n))

    def show(self, groups, picked, top=False, empty=""):
        """groups: [(day or "", a note beside it, [card])], a card as App._trade_card gives it. top: start at the top
        again (other trades than before)."""
        self.groups, self.picked, self.empty = groups, picked, empty
        self.cards = {card["id"]: card for _day, _note, cards in groups for card in cards}
        if top:
            self.cv.yview_moveto(0)
        self.lay_out()

    def lay_out(self):
        """Where every card goes at this width."""
        w = self.cv.winfo_width() or 0
        if w < 100:                                  # not on screen yet
            return
        self.places, self.heads = {}, []
        n = max(1, (w + self.GAP) // (self.WIDE + self.GAP))
        self.wide = (w - 4 - self.GAP * (n - 1)) // n
        y = 0
        for day, note, cards in self.groups:
            if day:
                self.heads.append((y, day, note))
                y += self.HEAD
            for k, card in enumerate(cards):
                x, row = k % n * (self.wide + self.GAP), k // n * (self.TALL + self.GAP)
                self.places[card["id"]] = x, y + row
            y += -(-len(cards) // n) * (self.TALL + self.GAP) + 6
        self.cv.configure(scrollregion=(0, 0, w, max(y, self.cv.winfo_height() or 0)))
        self.draw()

    def draw(self):
        """Everything again: other trades, colors, size, or pictures that came in."""
        self.cv.delete("all")
        self.drawn, self.over = set(), None
        p = PALETTES[current_mode()]
        self.cv.configure(background=p["bg"])
        if not self.groups and self.empty:
            self.cv.create_text((self.cv.winfo_width() or 0) / 2, 90, text=self.empty, fill=p["muted"], font=ui_font(10),
                                justify="center")
        self._draw_view()

    def _scrolled(self, first, last):
        self.sb.set(first, last)
        self._draw_view()

    def _draw_view(self):
        """Draw the cards in view, and a bit further, that aren't there yet."""
        cv = self.cv
        y0 = cv.canvasy(0) or 0
        y0, y1 = y0 - 200, y0 + (cv.winfo_height() or 0) + 200
        p = PALETTES[current_mode()]
        for y, day, note in self.heads:
            if y0 <= y <= y1 and ("day", y) not in self.drawn:
                self.drawn.add(("day", y))
                i = cv.create_text(2, y + 18, text=day, anchor="w", font=ui_font(10, "bold"), fill=p["fg"])
                box = cv.bbox(i)
                cv.create_text((box[2] if box else 80) + 10, y + 18, text=note, anchor="w", font=ui_font(9), fill=p["muted"])
        for iid, (x, y) in self.places.items():
            if y0 <= y + self.tall(iid) and y <= y1 and iid not in self.drawn:
                self.drawn.add(iid)
                self._card(p, self.cards[iid], x, y)

    def tall(self, iid):
        """How high this card is."""
        return self.TALL

    def _back(self, p, iid):
        """(background, outline) of a card: plain, under the mouse, or the clicked one."""
        if iid == self.picked:
            return mix(p["field"], p["accent"], 0.2), p["accent"]
        return (p["hover"] if iid == self.over else p["field"]), ""

    def _card(self, p, card, x, y):
        cv, w, h, iid = self.cv, self.wide, self.TALL, card["id"]
        back, edge = self._back(p, iid)
        round_rect(cv, x + 1, y + 1, x + w - 1, y + h - 1, 10, fill=back, outline=edge, tags=("back:" + iid,))
        item_picture(cv, self.app, p, card["face"], x + 42, y + h / 2, 64)
        left, right, bold = x + 84, x + w - 12, ui_font(12, "bold")
        i = cv.create_text(right, y + 12, text=card["price"], anchor="ne", font=bold, fill=p["fg"])
        box = cv.bbox(i) if card["price"] else None
        room = (box[0] if box else right) - 8 - left
        cv.create_text(left, y + 13, text=clip(cv, card["title"], ui_font(10, "bold"), room), anchor="nw",
                       font=ui_font(10, "bold"), fill=p["fg"])
        cv.create_text(left, y + 34, text=clip(cv, card["who"], ui_font(9), right - left), anchor="nw", font=ui_font(9),
                       fill=p["muted"])
        end = left
        if card["rank"]:
            end = rank_pill(cv, p, left, y + h - 20, card["rank"], p["field"]) + 8
        notes = [clip(cv, n, ui_font(9), right - end) for n in card["notes"]]      # the longest that fits
        cv.create_text(end, y + h - 20, text=next((n for n in notes if not n.endswith("…")), notes[-1]), anchor="w",
                       font=ui_font(9), fill=p["muted"])

    def at(self, x, y):
        """The card at this spot of the window, or None."""
        y += self.cv.canvasy(0) or 0
        return next((i for i, (cx, cy) in self.places.items()
                     if cx <= x < cx + self.wide and cy <= y < cy + self.tall(i)), None)

    def _paint(self, iid):
        if iid in self.drawn:
            back, edge = self._back(PALETTES[current_mode()], iid)
            self.cv.itemconfigure("back:" + iid, fill=back, outline=edge)

    def _hover(self, iid):
        if iid != self.over:
            was, self.over = self.over, iid
            self._paint(was)
            self._paint(iid)
            self.cv.configure(cursor="hand2" if iid else "")

    def pick(self, iid):
        """Mark this card as the clicked one."""
        was, self.picked = self.picked, iid
        self._paint(was)
        self._paint(iid)

    def _click(self, e):
        self.cv.focus_set()
        iid = self.at(e.x, e.y)
        if iid:
            self.on_pick(iid)

    def _bar(self, *how):
        """The scrollbar was used (its arrows: a bit at a time)."""
        self.cv.yview(*((how[0], int(how[1]) * 40, how[2]) if how[-1] == "units" else how))

    def _wheel(self, pixels):
        self.cv.yview_scroll(round(pixels), "units")
        return "break"

    def _step(self, dx, dy):
        """An arrow key: the card beside, above or below the clicked one."""
        ids = list(self.places)
        if not ids:
            return "break"
        if self.picked not in self.places:
            to = ids[0]
        elif dx:
            to = ids[min(max(ids.index(self.picked) + dx, 0), len(ids) - 1)]
        else:
            x, y = self.places[self.picked]
            rows = [(abs(cy - y), abs(cx - x), i) for i, (cx, cy) in self.places.items() if (cy - y) * dy > 0]
            to = min(rows)[2] if rows else self.picked
        self.on_pick(to)
        y, tall = self.places[to][1], self.cv.winfo_height() or 0
        top = self.cv.canvasy(0) or 0
        if y - self.HEAD < top:
            self.cv.yview_scroll(int(y - self.HEAD - top), "units")
        elif y + self.TALL + self.GAP > top + tall:
            self.cv.yview_scroll(int(y + self.TALL + self.GAP - top - tall), "units")
        return "break"


class ListCards(TradeCards):
    """An Items list as cards, laid over its table. The table stays filled underneath, so its rows, order, selection and
    right-click menu are the cards' too. draw(cards, p, iid, x, y, w, h, back) puts one card's text and pictures on cards.cv."""

    def __init__(self, app, tree, draw, wide=270, tall=100):
        super().__init__(tree.master, app, self.choose)
        self.tree, self.draw_card, self.WIDE, self.TALL, self.on, self.anchor = tree, draw, wide, tall, False, None
        tree._cards = self
        cv = self.cv
        cv.bind("<Control-Button-1>", lambda e: self._click(e, "add"))
        cv.bind("<Shift-Button-1>", lambda e: self._click(e, "range"))
        cv.bind("<Double-Button-1>", lambda e: app._inv_open(tree) if self.at(e.x, e.y) and not self.art_at(e) else None)
        cv.bind("<Return>", lambda e: app._inv_open(tree))
        cv.bind("<Button-3>", self._menu)
        cv.bind("<Control-a>", lambda e: (tree.selection_set(tree.get_children("")), "break")[1])
        tree.bind("<<TreeviewSelect>>", lambda e: self.mark(), add="+")
        self.tip = self.tip_text = self.tip_art = None
        self.view = None
        cv.bind("<Motion>", self._say, add="+")
        cv.bind("<Leave>", self._say, add="+")

    def art_spot(self, iid):
        """Where a card has its picture: (left, top, right, bottom)."""
        x, y = self.places[iid]
        if "pos" in self.app._inv_rows[iid][0]:
            return x + 12, y + 34, x + 12 + SmallCards.WIDE, y + 34 + SmallCards.HIGH
        return x + 10, y + self.TALL / 2 - 36, x + 78, y + self.TALL / 2 + 36

    def art_at(self, e):
        """The mod, arcane or riven whose picture is under the mouse."""
        iid = self.at(e.x, e.y)
        row = (self.app._inv_rows.get(iid) or (None,))[0] if iid else None
        if not row or "pos" not in row and row.get("tab") not in ("Mods", "Arcanes"):
            return None
        x0, y0, x1, y1 = self.art_spot(iid)
        return iid if x0 <= e.x <= x1 and y0 <= e.y + (self.cv.canvasy(0) or 0) <= y1 else None

    def _say(self, e=None):
        """What the symbol under the mouse means: draw_card gives it a tag "say:...". A mod's or arcane's picture can be clicked."""
        if self.app._look is not None and self.app._look.row:            # (the big picture is over it)
            e = None
        on = (self.cv.gettags("current") or ()) if e is not None and self.at(e.x, e.y) else ()
        art = self.art_at(e) if e is not None else None
        text = ("See the card" if "pos" in self.app._inv_rows[art][0] else "See what it does") if art else next((t[4:] for t in on if t.startswith("say:")), None)
        if (text, art) == (self.tip_text, self.tip_art):
            return
        if self.tip is not None:
            self.tip.destroy()
        if art != self.tip_art:
            self.cv.delete("magnifier")
            self.cv.configure(cursor="hand2" if art else "")
            if art:
                _x, _y, x, y = self.art_spot(art)
                magnifier(self.cv, PALETTES[current_mode()], x - 12, y - 14)
                self.cv.after(120, lambda: self._get_big(art))
        self.tip, self.tip_text, self.tip_art = None, text, art
        if text:
            self.tip = small_tip(self.cv, text, e.x_root, e.y_root)

    def _get_big(self, art):
        """The mouse rests on that picture: have the big one ready for a click."""
        if art == self.tip_art and art in self.app._inv_rows:
            self.app.get_big(self.app._inv_rows[art][0])

    def turn(self, on):
        self.on = on
        self.fill(top=True)

    def fill(self, top=False):
        """The table's rows as they are now. None: the table shows, with its note on why it's empty."""
        ids = self.tree.get_children("") if self.on else ()
        if not ids:
            self.frame.place_forget()
            return
        self.sel = set(self.tree.selection())
        self.show([("", "", [{"id": i} for i in ids])], next(iter(self.tree.selection()), None), top)
        self.frame.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        self.frame.lift()

    def draw(self):
        if self.on:
            super().draw()

    def _scrolled(self, first, last):
        if (first, last) != self.view:                   # (it also comes when something is drawn, such as the magnifier)
            self.view = first, last
            super()._scrolled(first, last)

    def _draw_view(self):
        self._say()                                      # (scrolled or drawn again: the symbol is somewhere else)
        # (another list's rows are loaded, or none: then it isn't on screen, and these cards are the ones from before)
        if self.app.inv_trees.get(self.app._rows_on) is self.tree and self.tree.get_children(""):
            super()._draw_view()

    def _back(self, p, iid):
        if iid in self.sel:
            return mix(p["field"], p["accent"], 0.2), p["accent"]
        return (p["hover"] if iid == self.over else p["field"]), ""

    def _card(self, p, card, x, y):
        iid = card["id"]
        back, edge = self._back(p, iid)
        round_rect(self.cv, x + 1, y + 1, x + self.wide - 1, y + self.TALL - 1, 10, fill=back, outline=edge, tags=("back:" + iid,))
        self.draw_card(self, p, iid, x, y, self.wide, self.TALL, back)

    def mark(self):
        """Other rows are selected in the table."""
        was, self.sel = self.sel, set(self.tree.selection())
        if self.picked not in self.sel:
            self.picked = next(iter(self.tree.selection()), None)
        for iid in was ^ self.sel:
            self._paint(iid)

    def choose(self, iid, how=""):
        """A click or an arrow key. how: 'add' (Ctrl) or 'range' (Shift, from the last one)."""
        self.app._riven_auto = None                      # you picked it, even if it was already on show
        if how != "add":
            self.tree._auto = None
        ids, now = list(self.places), list(self.tree.selection())
        if how == "range" and self.anchor in self.places:
            a, b = sorted((ids.index(self.anchor), ids.index(iid)))
            now = ids[a:b + 1]
        else:
            self.anchor = iid
            if how == "add":
                self.app._drop_auto(self.tree)
                now = list(self.tree.selection())
            now = [iid] if how != "add" else [i for i in now if i != iid] if iid in now else now + [iid]
        self.picked = iid
        self.tree.focus(iid)
        self.tree.selection_set(now)
        self.mark()

    def _click(self, e, how=""):
        self.cv.focus_set()
        iid = self.at(e.x, e.y)
        if iid:
            self.choose(iid, how)
            if not how and any(t == "sell:" + iid for t in self.cv.gettags("current") or ()):
                self.app.open_listing(iid)
            elif not how and self.art_at(e):
                self.app.look_at(self.app._inv_rows[iid][0])
                self._say()
        return "break"

    def _menu(self, e):
        self.app._row_menu(self.tree, e, self.at(e.x, e.y) or "")


def wrap_chat(text, room, width):
    """A chat message as lines that fit in `room` pixels: [[(x, text, is it a [link])]]. A [link] stays in one piece when it
    fits on a line. width: how wide a text is."""
    lines, x = [[]], 0
    for piece in re.findall(r"\[[^\[\]]*\]|[^\s\[]+|\s+|\[", text):
        link = piece[0] == "[" and piece[-1] == "]" and len(piece) > 1
        while piece:
            w = width(piece)
            if x and x + w > room:                       # the next line (it doesn't start with a space)
                lines.append([])
                x = 0
            if not x and piece.isspace() and len(lines) > 1:
                break
            n = len(piece)
            while w > room and n > 1:                    # one word, longer than a line
                n = max(1, min(n - 1, int(n * room / w)))
                w = width(piece[:n])
            last = lines[-1][-1] if lines[-1] else None
            if last and last[2] == link:
                lines[-1][-1] = last[0], last[1] + piece[:n], link
            else:
                lines[-1].append((x, piece[:n], link))
            x, piece = x + w, piece[n:]
    return lines


class ChatList(TradeCards):
    """What Trade Chat's two lists share: a click does something, so the arrow keys only scroll, and there's no scroll bar while
    everything fits."""

    def _step(self, dx, dy):
        self.cv.yview_scroll(dy * 60, "units")
        return "break"

    def _scrolled(self, first, last):
        if float(first) <= 0 and float(last) >= 1:
            self.sb.pack_forget()
        elif not self.sb.winfo_manager():
            self.sb.pack(side="right", fill="y", before=self.cv)
        super()._scrolled(first, last)


class ChatCards(ChatList):
    """Trade Chat, what goes in the messages: a card with a tick for each item. A click takes it out of the messages or puts it
    back, and it stays where it is. A card: {"id", "out", "face" (makes an _item_face), "title", "price", "what", "note"}."""
    WIDE, TALL, GAP = 245, 66, 8

    def __init__(self, parent, app):
        super().__init__(parent, app, app._chat_toggle)
        self.cv.bind("<Button-3>", lambda e: app._chat_item_menu(e, self.at(e.x, e.y)))

    def _back(self, p, iid):
        out = self.cards[iid]["out"]
        return p["hover"] if iid == self.over else mix(p["bg"], p["field"], 0.35) if out else p["field"], ""

    def _card(self, p, card, x, y):
        cv, w, h, iid, out = self.cv, self.wide, self.TALL, card["id"], card["out"]
        back, edge = self._back(p, iid)
        round_rect(cv, x + 1, y + 1, x + w - 1, y + h - 1, 10, fill=back, outline=edge, tags=("back:" + iid,))
        tick_mark(cv, p, x + 12, y + h / 2 - 8, not out)
        item_picture(cv, self.app, p, card["face"](), x + 58, y + h / 2, 42)
        main, side = (p["grey"], p["grey"]) if out else (p["fg"], p["muted"])
        left, right, bold = x + 88, x + w - 12, ui_font(10, "bold")
        i = cv.create_text(right, y + 9, text=card["price"], anchor="ne", font=bold, fill=main)
        box = cv.bbox(i) if card["price"] else None
        room = (box[0] if box else right) - 8 - left
        cv.create_text(left, y + 9, text=clip(cv, card["title"], bold, room), anchor="nw", font=bold, fill=main)
        for dy, text in ((28, card["what"]), (44, card["note"])):
            cv.create_text(left, y + dy, text=clip(cv, text, ui_font(9), right - left), anchor="nw", font=ui_font(9), fill=side)


class ChatMessages(ChatList):
    """Trade Chat, the messages, as they look in game: [links] in color. A click copies one. Its right side says what's next, or
    what happened to it (App._chat_state). A card: {"id", "n", "text", "length" ("" = don't say), "on"}. on: a custom message has a
    tick, False = saved for later; None = no tick."""
    WIDE, GAP, SIDE, LINE = 200, 8, 104, 19              # SIDE: room for Copy and the rest; LINE: a line of text

    def __init__(self, parent, app):
        self.lines = {}                                  # card id: its text in lines (wrap_chat)
        self.widths = {}                                 # how wide each [link] and word is: measuring them is slow
        super().__init__(parent, app, lambda iid: app._chat_copy(int(iid[1:])))

    def left(self, iid):
        """Where a card's text starts."""
        return 38 if self.cards[iid]["on"] is None else 64

    def _click(self, e):
        self.cv.focus_set()
        iid = self.at(e.x, e.y)
        on, n = (self.cards[iid]["on"], int(iid[1:])) if iid else (None, 0)
        if iid and on is False:
            if e.x > self.wide - 40:
                self.app._saved_delete(n)
            else:
                self.app._saved_use(n)
        elif iid and on and e.x < 38:
            self.app._save_custom(n)
        elif iid:
            self.on_pick(iid)

    def tall(self, iid):
        return max(64 if self.cards[iid]["length"] else 48, 22 + self.LINE * len(self.lines[iid]))

    def lay_out(self):
        w = self.cv.winfo_width() or 0
        if w < 100:
            return
        self.wide, self.places, self.lines, y = w - 4, {}, {}, 0

        def width(text):
            if text not in self.widths:
                self.widths[text] = text_width(self.cv, text, ui_font(10))
            return self.widths[text]
        self.heads = []
        for title, note, cards in self.groups:
            if title:
                self.heads.append((y, title, note))
                y += self.HEAD
            for iid, text in ((c["id"], c["text"]) for c in cards):
                self.lines[iid] = wrap_chat(text, max(80, self.wide - self.left(iid) - 2 - self.SIDE), width)
                self.places[iid] = 0, y
                y += self.tall(iid) + self.GAP
        self.cv.configure(scrollregion=(0, 0, w, max(y, self.cv.winfo_height() or 0)))
        self.draw()

    def _back(self, p, iid):
        return p["hover"] if iid == self.over else p["field"], p["accent"] if iid == self.picked else ""

    def _card(self, p, card, x, y):
        cv, w, h, iid = self.cv, self.wide, self.tall(card["id"]), card["id"]
        back, edge = self._back(p, iid)
        round_rect(cv, x + 1, y + 1, x + w - 1, y + h - 1, 10, fill=back, outline=edge, tags=("back:" + iid,))
        left, off = x + self.left(iid), card["on"] is False
        if card["on"] is not None:
            tick_mark(cv, p, x + 12, y + 12, not off)
        cv.create_text(left - 12, y + 11, text=card["n"], anchor="ne", font=ui_font(10, "bold"), fill=p["muted"])
        for n, line in enumerate(self.lines[iid]):
            for dx, text, link in line:
                cv.create_text(left + dx, y + 11 + n * self.LINE, text=text, anchor="nw", font=ui_font(10),
                               fill=p["grey"] if off else p["link"] if link else p["fg"])
        if off:
            cv.create_text(x + w - 20, y + 20, text="×", font=ui_font(13), fill=p["muted"])
            return
        text, color = self.app._chat_state(int(iid[1:]))
        right, mid = x + w - 12, y + (24 if card["length"] or h > 60 else h / 2)
        if text == "Copy":                               # the one that's next has a filled button
            on = iid == self.picked
            round_rect(cv, right - 58, mid - 12, right, mid + 12, 7, fill=p["accent"] if on else mix(p["field"], p["muted"], 0.18),
                       outline="")
            cv.create_text(right - 29, mid, text=text, font=ui_font(9, "bold"), fill="#ffffff" if on else p["fg"])
        else:
            cv.create_text(right, mid, text=text, anchor="e", font=ui_font(9, "bold"), fill=p[color])
        if card["length"] and h > 60:
            cv.create_text(right, y + 46, text=card["length"], anchor="e", font=ui_font(8), fill=p["muted"])

    def see(self, iid):
        """Scroll this message into view."""
        if iid not in self.places:
            return
        y, h, top = self.places[iid][1], self.tall(iid), self.cv.canvasy(0) or 0
        if y < top:
            self.cv.yview_scroll(int(y - top), "units")
        elif y + h > top + (self.cv.winfo_height() or 0):
            self.cv.yview_scroll(int(y + h + self.GAP - top - (self.cv.winfo_height() or 0)), "units")


def tick_mark(cv, p, x, y, on):
    """A tick box of 16 px, drawn on a canvas."""
    round_rect(cv, x, y, x + 16, y + 16, 4, fill=p["accent"] if on else "", outline=p["accent"] if on else p["grey"])
    if on:
        cv.create_line(x + 4, y + 8, x + 7, y + 11, x + 12, y + 5, fill="#ffffff", width=2)


def often_text(days):
    """How often something sells, from the days between two sales: 'every 3 days'. '' for a single sale."""
    if not days:
        return ""
    if days < 0.75:
        return f"{round(1 / days)} a day"
    for most, size, what in ((1.5, 1, "day"), (6.5, 1, "days"), (10.5, 7, "week"), (25, 7, "weeks"), (45, 30, "month")):
        if days < most:
            return f"every {round(days / size)} {what}" if what.endswith("s") else f"every {what}"
    return f"every {round(days / 30)} months"


class BestSellers:
    """Trades, Best sellers: what a trade brings you for each kind of thing, and under it every item you sold, the most plat per
    trade first. Only the rows in view are drawn."""
    HEAD, TALL, KIND = 108, 42, 150                  # the boxes and the column titles; a row; the least a box needs

    def __init__(self, parent, app, on_add):
        self.app, self.on_add = app, on_add
        self.rows, self.kinds, self.added, self.empty, self.drawn, self.over = [], [], set(), "", set(), None
        self.frame = ttk.Frame(parent)
        top = self.top = tk.Canvas(self.frame, highlightthickness=0, borderwidth=0, height=self.HEAD)
        top.pack(fill="x")
        self.note = ttk.Label(self.frame, text="", style="Muted.TLabel")
        self.note.pack(side="bottom", anchor="w", pady=(4, 0))
        cv = self.cv = tk.Canvas(self.frame, highlightthickness=0, borderwidth=0, takefocus=1, yscrollincrement=1)
        self.sb = ttk.Scrollbar(self.frame, orient="vertical", command=self._bar)
        self.sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        cv.configure(yscrollcommand=self._scrolled)
        cv.bind("<Configure>", lambda e: self.draw())
        cv.bind("<Button-1>", self._click)
        cv.bind("<Motion>", lambda e: self._hover(self._plus_at(e.x, e.y)))
        cv.bind("<Leave>", lambda e: self._hover(None))
        cv.bind("<MouseWheel>", lambda e: self._wheel(-e.delta * 0.75))
        cv.bind("<Button-4>", lambda e: self._wheel(-90))                  # (the wheel on Linux)
        cv.bind("<Button-5>", lambda e: self._wheel(90))
        for key, way, what in (("Up", -self.TALL, "units"), ("Down", self.TALL, "units"), ("Prior", -1, "pages"),
                               ("Next", 1, "pages")):
            cv.bind(f"<{key}>", lambda e, n=way, w=what: cv.yview_scroll(n, w))
        for key, end in (("Home", 0), ("End", 1)):
            cv.bind(f"<{key}>", lambda e, n=end: cv.yview_moveto(n))

    def show(self, rows, kinds, added=(), empty="", note="", top=False):
        """rows: core.best_sellers_you_have's, with "face", "title" and "ago". kinds: [(kind, plat per trade, sales)]. added: keys
        of the rows that are in your Trade Chat message. top: other rows than before, start at the top."""
        self.rows, self.kinds, self.added, self.empty = rows, kinds, set(added), empty
        self.note.config(text=note)
        if top:
            self.cv.yview_moveto(0)
        self.draw()

    def _columns(self, w):
        """[(what, title, x, anchor)] that fit in this width, after the item's name."""
        x, out = w - 60, []
        for what, title, wide, least in (("say", "Worth listing", 164, 0), ("have", "You have", 70, 0),
                                         ("every", "Usually sells", 112, 900), ("vs", "vs market", 80, 740),
                                         ("price", "Usually for", 96, 0), ("sold", "Sold", 60, 0)):
            if w >= least:
                x -= wide
                out.append((what, title, x if what == "say" else x + wide - 18, "w" if what == "say" else "e"))
        return out

    def draw(self):
        """Everything again: other sales, colors, size, or pictures that came in."""
        p, w, tall = PALETTES[current_mode()], self.cv.winfo_width() or 0, self.cv.winfo_height() or 0
        self.cv.delete("all")
        self.top.delete("all")
        self.drawn, self.over = set(), None
        self.top.configure(background=p["bg"])
        self.cv.configure(background=p["field"])
        if w < 100:                                  # not on screen yet
            return
        self.cv.configure(scrollregion=(0, 0, w, max(len(self.rows) * self.TALL, tall)))
        self._draw_head(p, w)
        if not self.rows:
            self.cv.create_text(w / 2, 60, text=self.empty, fill=p["muted"], font=ui_font(10), justify="center")
        self._draw_view()

    def _draw_head(self, p, w):
        c, whole = self.top, self.top.winfo_width() or w
        kinds = self.kinds[:max(1, int((whole + 8) // (self.KIND + 8)))]
        wide = min(260, (whole + 8) / max(1, len(kinds)) - 8)
        for i, (kind, plat, sales) in enumerate(kinds):
            x = i * (wide + 8)
            round_rect(c, x, 0, x + wide - 1, 66, 10, fill=p["panel"], outline="")
            c.create_text(x + 12, 9, text=kind, anchor="nw", font=ui_font(9), fill=p["muted"])
            c.create_text(x + wide - 12, 9, text=f"{sales} sale{'s' if sales != 1 else ''}", anchor="ne", font=ui_font(9),
                          fill=p["muted"])
            box = c.bbox(c.create_text(x + 12, 28, text=f"{plat:,}p", anchor="nw", font=ui_font(14, "bold"), fill=p["fg"]))
            c.create_text((box[2] if box else x + 60) + 6, 33, text="per trade", anchor="nw", font=ui_font(9), fill=p["muted"])
        c.create_rectangle(0, 76, whole, self.HEAD, fill=p["field"], outline="")
        if self.rows:
            for title, x, anchor in [("Item", 52, "w")] + [col[1:] for col in self._columns(w)]:
                c.create_text(x, 93, text=title, anchor=anchor, font=ui_font(9, "bold"), fill=p["muted"])

    def _scrolled(self, first, last):
        self.sb.set(first, last)
        self._draw_view()

    def _draw_view(self):
        """Draw the rows in view, and a few further, that aren't there yet."""
        y, tall, p = self.cv.canvasy(0) or 0, self.cv.winfo_height() or 0, PALETTES[current_mode()]
        for i in range(max(0, int(y // self.TALL) - 4), min(len(self.rows), int((y + tall) // self.TALL) + 5)):
            if i not in self.drawn:
                self.drawn.add(i)
                self._row(p, i, self.rows[i])

    def _row(self, p, i, r):
        c, w, y = self.cv, self.cv.winfo_width(), i * self.TALL
        mid = y + self.TALL / 2
        if i % 2 == 0:
            c.create_rectangle(0, y, w, y + self.TALL, fill=p["band"], outline="")
        img = self.app.art.get(r["face"]["thumb"], 4)
        if img is not None:
            c.create_image(26, mid, image=img)
        else:                                        # no picture (yet): what kind of thing it is
            c.create_text(26, mid, text=r["face"]["kind"], font=ui_font(8), fill=p["grey"])
        columns = self._columns(w)
        room = min(x for what, _t, x, _a in columns if what == "sold") - 40 - 52
        c.create_text(52, mid - 8, text=clip(c, r["title"], ui_font(10, "bold"), room), anchor="w", font=ui_font(10, "bold"),
                      fill=p["fg"])
        c.create_text(52, mid + 10, text=clip(c, f"last sold {r['ago']}", ui_font(8), room), anchor="w", font=ui_font(8),
                      fill=p["muted"])
        vs, have = r["vs"], r["have"]
        text = {"sold": (f"{r['sold']:,}×", "fg"), "price": (f"{r['price']:,}p", "fg"),
                "every": (often_text(r["every"]) or "once", "muted"),
                "vs": (trend_text(vs), "green" if (vs or 0) > 0 else "red" if (vs or 0) < 0 else "muted"),
                "have": ("?" if have is None else str(have), "fg" if have else "grey"),
                "say": (r["say"], "green" if r["say"] == core.SELL_FIRST else "muted")}
        for what, _title, x, anchor in columns:
            say, color = text[what]
            lot = what == "price" and r["price"] != round(r["each"])     # several at once: what one of them brings
            font = ui_font(9 if what == "say" else 10)
            c.create_text(x, mid - 8 if lot else mid, text=clip(c, say, font, w - 58 - x) if what == "say" else say,
                          anchor=anchor, font=font, fill=p[color])
            if lot:
                c.create_text(x, mid + 10, text=f"{r['each']:g}p each", anchor="e", font=ui_font(8), fill=p["muted"])
        if self._can_add(r):
            there = r["key"] in self.added
            c.create_rectangle(w - 48, mid - 12, w - 14, mid + 12, fill=p["field"] if there else p["panel"], outline=p["border"],
                               tags=(f"plus{i}",))
            c.create_text(w - 31, mid, text="✓" if there else "+", font=ui_font(11, "bold"), fill=p["green" if there else "fg"])

    @staticmethod
    def _can_add(r):
        return r["have"] != 0 and bool(core.sell_line(r))

    def _plus_at(self, x, y):
        """The row whose + is at this spot of the window, or None."""
        i, down = divmod(y + (self.cv.canvasy(0) or 0), self.TALL)
        w = self.cv.winfo_width() or 0
        there = w - 48 <= x <= w - 14 and 9 <= down <= 33 and i < len(self.rows)
        return int(i) if there and self._can_add(self.rows[int(i)]) else None

    def _hover(self, i):
        if i != self.over:
            p = PALETTES[current_mode()]
            self.cv.itemconfigure(f"plus{self.over}", outline=p["border"])
            self.cv.itemconfigure(f"plus{i}", outline=p["accent"])
            self.over = i
            self.cv.configure(cursor="" if i is None else "hand2")

    def _click(self, e):
        self.cv.focus_set()
        i = self._plus_at(e.x, e.y)
        if i is not None:
            self.on_add(self.rows[i])

    def _bar(self, *how):
        """The scrollbar was used (its arrows: a row at a time)."""
        self.cv.yview(*((how[0], int(how[1]) * self.TALL, how[2]) if how[-1] == "units" else how))

    def _wheel(self, pixels):
        self.cv.yview_scroll(round(pixels), "units")
        return "break"


class TradeDetail:
    """Trades, Cards: the clicked trade beside the cards: picture, price and rank, what it's compared with, the things in
    it, and the single trades of a row of them with one person. Click a relic: what's inside it shows underneath."""
    MOST = 8         # lines per side; the rest is "and 3 more" (relics are all there, or you couldn't click them)
    PARTS = 250      # what a relic's parts need underneath

    def __init__(self, parent, app, on_pick, on_relic):
        """on_pick(row id): one of the single trades, or all of them. on_relic(name): a relic in the trade."""
        self.app, self.on_pick, self.on_relic, self.row, self.relic = app, on_pick, on_relic, None, ""
        self.parent, self.frame = parent, ttk.Frame(parent)
        self.cv = tk.Canvas(self.frame, highlightthickness=0, borderwidth=0, height=300, width=320)
        self.sb = ttk.Scrollbar(self.frame, orient="vertical", command=self.cv.yview)
        self.cv.configure(yscrollcommand=self.sb.set)
        self.cv.pack(side="left", fill="both", expand=True)
        self.cv.bind("<Configure>", lambda e: self.draw() if abs(e.width - self.width) > 1 else None)
        self.cv.bind("<MouseWheel>", lambda e: self._wheel(-1 if e.delta > 0 else 1))
        parent.bind("<Configure>", lambda e: self._fit(), add="+")
        self.width = self.tall = 0
        self.low = False                             # not much room above the parts: a smaller head

    def _wheel(self, way):
        if self.tall > (self.cv.winfo_height() or 0):    # a long one in a low window
            self.cv.yview_scroll(way, "units")

    def show(self, row):
        """row: App._trade_details'; None when no trade is clicked."""
        same = self.row and row and self.row["id"] == row["id"]
        self.row = row
        if not same:                                 # (new prices for the same one: stay where it was scrolled to)
            self.cv.yview_moveto(0)
        self.draw()

    def mark(self, relic):
        """The relic whose parts are underneath."""
        if relic != self.relic:
            self.relic = relic
            self.draw()

    def _room(self):
        return (self.parent.winfo_height() or 0) - (self.PARTS if self.row["relics"] else 0)

    def _is_low(self):
        return len(self.row["relics"]) > 1 and 100 <= self._room() < 330

    def _fit(self):
        """As high as what's in it, but leave room for a relic's parts: then it scrolls."""
        if not self.row:
            return
        room = self._room()
        if self.low != self._is_low():
            return self.draw()                       # (comes back here)
        high = self.tall if room < 100 else min(self.tall, max(room, 180))
        if str(self.cv.cget("height")) != str(high):
            self.cv.configure(height=high)
        if high < self.tall:
            if not self.sb.winfo_manager():
                self.sb.pack(side="right", fill="y", before=self.cv)
        else:
            self.sb.pack_forget()

    def draw(self):
        c, r, p = self.cv, self.row, PALETTES[current_mode()]
        c.delete("all")
        c.configure(background=p["bg"])
        w = self.width = max(c.winfo_width() or 0, 240)
        if r is None:
            c.create_text(w / 2, 90, text="Click a trade to see\nwhat was in it and\nwhat it was worth", justify="center",
                          fill=p["muted"], font=ui_font(10))
            return
        text, small, bold = PartCard._text, ui_font(9), ui_font(9, "bold")
        y = 14
        if r["back"]:                                # one trade out of a few: back to all of them
            y = self._link(c, p, 16, y, r["back"][1], r["back"][0]) + 6
        self.low = low = self._is_low()
        size, x = (64, 92) if low else (128, 156)
        room = w - x - 12
        item_picture(c, self.app, p, r["face"], 14 + size / 2, y + size / 2 - 2, size)
        end = text(c, x, y, r["title"], ui_font(11, "bold"), p["fg"], room)
        end = text(c, x, end + 2, r["price"], ui_font(14 if low else 20, "bold"), p["fg"], room)
        if r["rank"] and low:
            rank_pill(c, p, x + 80, end - 12, r["rank"], p["panel"])
        elif r["rank"]:
            rank_pill(c, p, x, end + 15, r["rank"], p["panel"])
            end += 30
        who = r["who"].replace("\n", "  ·  ") if low else r["who"]
        y = max(y + size + 2, text(c, x, end + 2, who, small, p["muted"], room)) + 10
        if r["numbers"]:                             # what it was compared with, side by side
            step = (w - 32) / len(r["numbers"])
            for k, (what, number) in enumerate(r["numbers"]):
                c.create_text(16 + k * step, y, text=what, anchor="nw", font=small, fill=p["muted"])
                c.create_text(16 + k * step, y + 17, text=number, anchor="nw", font=ui_font(12, "bold"), fill=p["fg"])
            y += 46
        if r["note"]:
            y = text(c, 16, y, r["note"], small, p["muted"], w - 32) + 8
        for side, things in (("You gave", r["gave"]), ("You got", r["got"])):
            if not things:
                continue
            c.create_line(16, y, w - 16, y, fill=p["border"])
            c.create_text(16, y + 8, text=side, anchor="nw", font=bold, fill=p["muted"])
            y += 30
            if len(self.row["relics"]) > 1 and all(relic for *_line, relic in things):
                y = self._relics(c, p, y, w, things, side) + 6
                continue
            if any(relic for *_line, relic in things):
                things = sorted(things, key=lambda t: not t[3])      # those you can click aren't in "and 3 more"
            most = max(self.MOST, sum(bool(t[3]) for t in things))
            for k, (face, label, worth, relic) in enumerate(things[:most]):
                left = 48 if face else 16
                if relic and len(r["relics"]) > 1:
                    self._relic_back(c, p, f"{side[4:]}{k}", relic, 10, y - 1, w - 10, y + 25)
                i = c.create_text(w - 16, y + 12, text=worth, anchor="e", font=small, fill=p["muted"])
                box = c.bbox(i) if worth else None
                self._thing(c, p, face, label, left, y + 12, (box[0] if box else w - 16) - 8 - left)
                y += 28
            if len(things) > most:
                c.create_text(48, y + 8, text=f"and {len(things) - most} more", anchor="w", font=small, fill=p["muted"])
                y += 24
            y += 6
        if r["kids"]:
            c.create_line(16, y, w - 16, y, fill=p["border"])
            c.create_text(16, y + 8, text=f"{len(r['kids'])} trades, rated as one deal" if r["rank"] else
                          f"{len(r['kids'])} trades", anchor="nw", font=bold, fill=p["muted"])
            y += 30
            for iid, when, what, price, rank in r["kids"]:
                tag = "kid:" + iid
                c.create_rectangle(8, y - 2, w - 8, y + 22, fill=p["panel"], outline="", tags=(tag, "back:" + iid))
                c.create_text(16, y + 10, text=when, anchor="w", font=small, fill=p["muted"], tags=(tag,))
                i = c.create_text(w - 16, y + 10, text=f"{price}  {rank or ''}".strip(), anchor="e", font=bold, tags=(tag,),
                                  fill=p[core.DEAL_COLORS[rank]] if rank else p["fg"])
                box = c.bbox(i)
                c.create_text(56, y + 10, text=clip(c, what, small, (box[0] if box else w - 60) - 64), anchor="w",
                              font=small, fill=p["fg"], tags=(tag,))
                self._clickable(c, tag, iid, "back:" + iid, p)
                y += 26
            y += 4
        tall = self.tall = int(y + 8)
        self._fit()
        c.configure(scrollregion=(0, 0, w, tall))
        c.tag_lower(round_rect(c, 0, 0, w - 1, tall - 1, 10, fill=p["panel"], outline=""))

    def _thing(self, c, p, face, label, x, y, room):
        """A line's picture (left of x) and name, y its middle. A part by its type, as in the other lists."""
        img = None if not face else self.app.art.get(
            face["part"] if face["part"] and not is_blueprint(face["part"]) else face["thumb"], LIST_SHRINK)
        if img is not None:
            c.create_image(x - 19, y, image=img, state="disabled")       # (disabled: a click goes to what's under it)
        c.create_text(x, y, text=clip(c, label, ui_font(9), room), anchor="w", font=ui_font(9), fill=p["fg"], state="disabled",
                      disabledfill=p["fg"])

    def _relics(self, c, p, y, w, things, side):
        """Relics beside each other, so their parts still fit underneath. Returns where they end."""
        n = max(1, (w - 20) // 130)
        wide = (w - 20) // n
        for k, (face, label, _worth, relic) in enumerate(things):
            x, top = 10 + k % n * wide, y + k // n * 30
            self._relic_back(c, p, f"{side[4:]}{k}", relic, x, top - 1, x + wide - 4, top + 25)
            self._thing(c, p, face, label, x + 36, top + 12, wide - 46)
        return y + -(-len(things) // n) * 30

    def _relic_back(self, c, p, name, relic, x0, y0, x1, y1):
        """What you click for a relic: lit when its parts are the ones underneath."""
        on, tag = relic == self.relic, "relic:" + name
        fill = mix(p["panel"], p["accent"], 0.28) if on else p["panel"]
        round_rect(c, x0, y0, x1, y1, 6, fill=fill, outline=p["accent"] if on else p["border"], tags=(tag,))
        self._clickable(c, tag, relic, tag, p, self.on_relic, fill)

    def _link(self, c, p, x, y, text, iid):
        i = c.create_text(x, y, text=text, anchor="nw", font=ui_font(9), fill=p["link"], tags=("up",))
        self._clickable(c, "up", iid)
        box = c.bbox(i)
        return box[3] if box else y + 16

    def _clickable(self, c, tag, iid, back=None, p=None, do=None, fill=None):
        """do(iid) on a click (else on_pick). back: what lights up under the mouse, from `fill`."""
        c.tag_bind(tag, "<Button-1>", lambda e: self.app.after_idle(lambda: (do or self.on_pick)(iid)))

        def over(on):
            c.configure(cursor="hand2" if on else "")
            if back:
                c.itemconfigure(back, fill=p["hover"] if on else fill or p["panel"])
        c.tag_bind(tag, "<Enter>", lambda e: over(True))
        c.tag_bind(tag, "<Leave>", lambda e: over(False))


# ---------------------------------------------------------------- the Insights page

INSIGHT_VIEWS = {"Market": "Are prices up or down, and why",
                 "Set flips": "Sets that sell for more than the parts cost",
                 "Varzia": "Which of her relics are worth it, and what she's selling next",
                 "Rivens": "Which weapons' rivens go for the most",
                 "Projections": "How close the projected prices were"}
INSIGHT_TIPS = {"Market": PAGE_TIPS["Insights"],
                "Set flips": "Buy the parts, sell the set. Click a set to see what each part costs, double-click to open it on Sets.",
                "Varzia": "What her relics are worth, and what you should sell before she has it too.",
                "Rivens": "What each weapon's rivens go for. Click one for the stats that sell, double-click for its rivens on warframe.market.",
                "Projections": "Every projected price, and what it really ended up at."}
FLIP_HELP = ("Set flips = sets that sell for more than it costs to buy the parts. The most plat is on top.\n\n"
             "Prices are what things actually sold for in the last 7 days. Sellers might be asking more right now, so look before you buy.\nIt only "
             f"shows sets that make {core.FLIP_LEAST}p or more and actually sell: {core.FLIP_SALES} a week, and {core.FLIP_PART_SALES} of each "
             "part.\nYou have = how many of the parts you already have, so you don't need to buy those.\nEvery part is a trade, and you only get so "
             "many a day.")
STOCK_HELP = ("Every relic Varzia sells costs 1 Aya. Plat per Aya = what cracking one gets you on average.\nIntact is how she sells them. Radiant = "
              "the same relic after you refine it with 100 void traces.\n\n"
              "Sell these first: your spare parts of what she's selling next. In the 45 rounds since November 2022, parts were usually about "
              f"{core.VARZIA_DROP[False]:.0%} cheaper two weeks after she got them than two weeks before, and sets about "
              f"{core.VARZIA_DROP[True]:.0%}. More than 8 in 10 got cheaper.")
MARKET_HELP = ("Every box compares the same items then and now and shows the typical one: half of them changed more, half less. Mods and arcanes "
               f"are unranked. Anything under {core.MARKET_LEAST}p doesn't count, those jump around for no reason.\n\n"
               "Prices are what things sold for (7 day average), up to yesterday.\n\n"
               "The graph goes back a year. +10% = prices were 10% higher than now.")
PROJECTED_HELP = ("Projected price = what a prime set or part will probably sell for in 3 and 6 months. Reliquary saves them when you check prices "
                  "(PC), once a month for each, and looks up the real price when the day comes.\n\n"
                  "Projected: the likely range is in brackets.\nReal price: the 7 day average of that day. Until then it's today's price.\nResult: "
                  "how far off it was. In range = it ended up in the likely range. Wrong way = it went up instead of down, or down instead of up.")
RANK_HELP = ("Mods: You make = how much more a maxed one goes for than an R0 one. Per 10k Endo = the same for every 10,000 Endo it takes, so you can see "
             "where your Endo does the most.\nSpares = the ones you have that aren't maxed, minus the one you keep.\n\n"
             "Arcanes: ranking up takes copies, 21 for an R5. You make = a maxed one minus what those copies sell for at R0. Red = you'd lose plat. "
             "But 21 copies is 4 trades and a maxed one is just 1, so about even can still be worth it.\nYou have = copies you can put in, a ranked "
             "one counts as the copies it's made of. Ones in a build don't count.\n\n"
             f"Prices are what things sold for in the last 7 days. It only shows what sells {core.RANK_SALES} or more a week maxed, and mods that make "
             f"{core.RANK_LEAST}p or more.")
WEAPON_HELP = ("Trash price = what the cheapest unrolled rivens for that weapon go for.\n30 days = how much that changed.\nSold for = what unrolled ones "
               "really sold for last week, from Warframe's own numbers.\nRolled = what rolled ones usually went for, good and bad rolls together.\nBest "
               "= the most expensive one that likely sold.\nLikely sold/wk = how many went a week, rolled or not.\n\nWarframe.market doesn't say if a "
               "riven sold. Rolled, Best and Likely sold are listings that disappeared, and about 1 in 3 of those might not have sold. PC only.")
INSIGHT_HELP = {"Market": MARKET_HELP, "Set flips": FLIP_HELP, "Varzia": STOCK_HELP, "Rivens": WEAPON_HELP, "Projections": PROJECTED_HELP}
PLAN_VIEWS = {"Finish sets": "Which relics to crack to finish a set",
              "Rank up": "Mods and arcanes that sell for more once they're maxed",
              "Baro": "When he comes, what's worth buying from him, and which parts to turn into ducats",
              "Vosfor": "Which arcanes to dissolve, and what Loid's collections get you"}
PLAN_TIPS = {"Finish sets": PAGE_TIPS["Planner"],
             "Rank up": "What you make if you max it before you sell it. Click one for what it takes, double-click to open it on its page.",
             "Baro": "Which parts to turn into ducats, and what's worth buying from Baro once he's here.",
             "Vosfor": "Which arcanes to dissolve. Green = worth more dissolved than sold. Double-click one to open it on Arcanes."}
SETS_HELP = ("Every prime set you have a part of but not all.\n\nMissing = the parts you still need. Chance = how likely you get all of them if you crack every "
             "relic you have for them, the way they're refined now.\nBuy it for = what the missing parts go for. Set sells for = the whole set.\nMy relics = "
             "how many relics you have that can drop one of them.\n\nClick a set to see its relics. Intact and Radiant = the chance to get the part from one. "
             "Squad of 4 = everyone cracks that relic, refined the better way, and you pick from 4 drops.\nRefining helps for rare and uncommon parts. For a "
             "common one it makes the chance smaller, so leave those Intact.\n\nGrey relics are ones you don't have.")
BARO_HELP = ("Baro comes every 2 weeks and stays for 2 days. What he has shows up here once he's there.\n\nPlat per 100 ducats = for your parts, the plat you "
             "give up for 100 ducats. For his stuff, the plat you get back for them. So parts with a low number are the ones to turn into ducats, and what "
             "he has with a high number is what to buy.\nSells for = an unranked one, as it comes from him. Prices drop while he's here since everyone's "
             "buying the same stuff.\n\nExtra = parts you have left after keeping enough for all your full sets, and one set's worth of everything else.\n"
             "Prices are what things sold for in the last 7 days.")
VOSFOR_HELP = ("Loid (Necralisk) dissolves arcanes into Vosfor, and sells 3 random arcanes from a collection for 200 Vosfor and 50,000 credits.\n\nPlat per 100 "
               "Vosfor = the plat you give up for 100 Vosfor. The ones on top are the best to dissolve. Green = worth more dissolved: the best collection "
               "gets you more plat for that Vosfor than selling the arcane does. That's on average, so you need to buy a bunch of them.\nSells for = "
               "one copy, or its share of a maxed one if that goes for more.\nSpares = the ones that aren't maxed, once you have a maxed one. A ranked one "
               "counts as the copies in it, an R5 has 21.\n\nThe collections: 3 arcanes = what the 3 you get go for on average, at R0 prices. Stuff that "
               "barely sells counts as 0.")
PLAN_HELP = {"Finish sets": SETS_HELP, "Rank up": RANK_HELP, "Baro": BARO_HELP, "Vosfor": VOSFOR_HELP}
# The pages with views to pick at the top right: (the setting that remembers which, the views, their tips, their help)
VIEW_PAGES = {"Insights": ("insight", INSIGHT_VIEWS, INSIGHT_TIPS, INSIGHT_HELP), "Planner": ("plan", PLAN_VIEWS, PLAN_TIPS, PLAN_HELP)}
LISTINGS_HELP = ("Everything you're selling on warframe.market, next to the cheapest one from someone else who's online right now. Check prices looks them up.\n\n"
                 "New price = the cheapest seller plus the amount you picked. Type your own if you want, like +10, -1, 5% or same.\nOver = how much more you "
                 "ask than the cheapest seller.\nUsual = what it sold for in the last 7 days.\n\nA seller under half of the usual price doesn't count if "
                 "there are others, that's a joke or a mistake.\nOrange = the new price is far off the usual one, so look before you use it. Pick all leaves "
                 "those out.\n\nRivens aren't in here since no two are the same.")
SET_PLAN_COLS = [
    ("name", "Set", 190, "w", False),
    ("have", "You have", 72, "center", True),
    ("missing", "Missing", 220, "w", False),
    ("chance", "Chance", 66, "center", True),
    ("cost", "Buy it for", 74, "center", True),
    ("price", "Set sells for", 88, "center", True),
    ("relics", "My relics", 74, "center", True),
]
PLAN_RELIC_COLS = [
    ("part", "Part", 190, "w", False),
    ("relic", "Relic", 90, "center", False),
    ("own", "You have", 130, "center", True),
    ("intact", "Intact", 64, "center", True),
    ("rad", "Radiant", 68, "center", True),
    ("four", "Squad of 4", 80, "center", True),
    ("status", "Vaulted", 74, "center", False),
]
BARO_COLS = [
    ("name", "He has", 230, "w", False),
    ("per", "Plat per 100 ducats", 128, "center", True),
    ("price", "Sells for", 72, "center", True),
    ("ducats", "Ducats", 62, "center", True),
    ("credits", "Credits", 78, "center", True),
    ("sold", "Sold/wk", 64, "center", True),
    ("have", "You have", 72, "center", True),
]
DUCAT_COLS = [
    ("name", "Part", 230, "w", False),
    ("spare", "Extra", 56, "center", True),
    ("price", "Each", 56, "center", True),
    ("ducats", "Ducats", 62, "center", True),
    ("per", "Plat per 100 ducats", 128, "center", True),
    ("all", "All ducats", 78, "center", True),
    ("worth", "Total", 64, "center", True),
]
VOSFOR_COLS = [
    ("name", "Arcane", 200, "w", False),
    ("spare", "Spares", 110, "center", True),
    ("each", "Sells for", 72, "center", True),
    ("vosfor", "Vosfor", 60, "center", True),
    ("per", "Plat per 100 Vosfor", 130, "center", True),
    ("gets", "All Vosfor", 78, "center", True),
    ("worth", "Total", 64, "center", True),
]
COLLECTION_COLS = [
    ("name", "Collection", 120, "w", False),
    ("plat", "3 arcanes", 74, "center", True),
    ("per", "Plat per 100 Vosfor", 130, "center", True),
    ("best", "Best ones in it, and the chance to get one", 420, "w", False),
]
LISTINGS_COLS = [
    ("name", "Item", 220, "w", False),
    ("of", "Rank", 70, "center", True),
    ("qty", "Listed", 56, "center", True),
    ("ask", "You ask", 66, "center", True),
    ("low", "Cheapest", 74, "center", True),
    ("over", "Over", 56, "center", True),
    ("usual", "Usual", 60, "center", True),
    ("new", "New price", 78, "center", True),
    ("sold", "Sold/wk", 64, "center", True),
]
RANK_COLS = [
    ("name", "Mod", 230, "w", False),
    ("gain", "You make", 74, "center", True),
    ("per", "Per 10k Endo", 92, "center", True),
    ("endo", "Endo", 66, "center", True),
    ("low", "R0", 56, "center", True),
    ("top", "Maxed", 62, "center", True),
    ("sold", "Sold/wk", 64, "center", True),
    ("have", "Spares", 90, "center", True),
]
RANK_ARCANE_COLS = [
    ("name", "Arcane", 230, "w", False),
    ("gain", "You make", 74, "center", True),
    ("low", "R0", 56, "center", True),
    ("copies", "All copies", 78, "center", True),
    ("top", "Maxed", 62, "center", True),
    ("sold", "Sold/wk", 64, "center", True),
    ("have", "You have", 90, "center", True),
]
WEAPON_COLS = [
    ("name", "Weapon", 200, "w", False),
    ("low", "Trash price", 84, "center", True),
    ("change", "30 days", 64, "center", True),
    ("sold", "Sold for", 70, "center", True),
    ("rolled", "Rolled", 66, "center", True),
    ("top", "Best", 66, "center", True),
    ("week", "Likely sold/wk", 104, "center", True),
    ("have", "You have", 72, "center", True),
]
PROJECTED_COLS = [
    ("name", "Item", 200, "w", False),
    ("was", "Price then", 76, "center", True),
    ("guess", "Projected", 116, "center", True),
    ("due", "For", 84, "center", True),
    ("real", "Real price", 80, "center", True),
    ("went", "Result", 150, "center", True),
]
FLIP_COLS = [
    ("name", "Set", 230, "w", False),
    ("gain", "You make", 74, "center", True),
    ("pct", "%", 54, "center", True),
    ("cost", "Parts cost", 78, "center", True),
    ("price", "Set sells for", 92, "center", True),
    ("sold", "Sold/wk", 64, "center", True),
    ("have", "You have", 72, "center", False),
]
STOCK_COLS = [
    ("relic", "Relic", 90, "center", False),
    ("aya", "Plat per Aya", 92, "center", True),
    ("rad", "Radiant", 68, "center", True),
    ("best", "Best part", 230, "w", False),
    ("price", "Goes for", 68, "center", True),
    ("own", "You have", 78, "center", True),
]
SOON_COLS = [
    ("name", "Part", 250, "w", False),
    ("spare", "Spare", 56, "center", True),
    ("price", "Each", 56, "center", True),
    ("worth", "Total", 74, "center", True),
]


class ViewPage:
    """A page with views to pick at the top right (VIEW_PAGES)."""
    PAGE = ""

    def __init__(self, app, tab):
        self.app = app
        self.views = {name: ttk.Frame(tab) for name in VIEW_PAGES[self.PAGE][1]}

    @staticmethod
    def _words(page, style="", bottom=False):
        """A text over the page's whole width."""
        w = ttk.Label(page, text="", justify="left", font=ui_font(10, "bold") if not style and not bottom else ui_font(11, "bold") if style == "Page"
                      else ui_font(9 if style else 10), **({"style": "Muted.TLabel"} if style == "Muted" else {}))
        w.pack(side="bottom" if bottom else "top", fill="x", pady=(4, 0))
        w.bind("<Configure>", lambda e: w.configure(wraplength=max(200, e.width - 10)) if abs(int(str(w.cget("wraplength") or 0)) - e.width + 10) > 4 else None)
        return w

    def view(self):
        """The one you had last."""
        key, views = VIEW_PAGES[self.PAGE][:2]
        got = self.app.cfg.get(key)
        return got if got in views else next(iter(views))

    def bring(self):
        """That one on screen, the others away -> its name."""
        view = self.view()
        for name, frame in self.views.items():
            if name != view:
                frame.pack_forget()
        if not self.views[view].winfo_manager():
            self.views[view].pack(fill="both", expand=True, pady=(4, 6))
        return view

    def fill(self, tree, rows, empty):
        """The rows of a table, sorted as you had it: [(row id, {column: text}, a tag of colors or "")]. empty: what it says without any. Keeps
        what you picked -> those."""
        was = tree.selection()
        tree.delete(*tree.get_children(""))
        for iid, values, *tag in rows:
            tree.insert("", "end", iid=iid, values=[values.get(c, "") for c in tree._col_ids], tags=tuple(t for t in tag if t))
        self.app._reapply_sort(tree)
        self.app._set_empty(tree, "" if rows else empty)
        there = [i for i in was if tree.exists(i)]
        if there:
            tree.selection_set(there)
        return there

    def colors(self, tree):
        p = PALETTES[current_mode()]
        for tag, color in (("good", "green"), ("loss", "red"), ("odd", "orange"), ("none", "grey")):
            tree.tag_configure(tag, foreground=p[color])


class Insights(ViewPage):
    """The Insights page: how the market is doing, sets worth putting together, and Varzia. All from saved prices."""
    PAGE = "Insights"

    def __init__(self, app, tab):
        super().__init__(app, tab)
        self.market, self.kind, self.busy, self.stamp = None, next(iter(core.MARKET_KINDS)), False, None
        self.flips, self._places = {}, []
        page = self.views["Market"]
        self.lead = self._words(page, "Page")
        self.tiles = StatTiles(page, self._pick, plain=True)
        self.tiles.cv.pack(fill="x", pady=(8, 8))
        self.why = self._words(page, bottom=True)
        self.why_head = ttk.Label(page, text="What's behind it", font=ui_font(10, "bold"))
        self.why_head.pack(side="bottom", anchor="w", pady=(8, 0))
        cv = self.graph = tk.Canvas(page, highlightthickness=0, height=160)
        cv.pack(fill="both", expand=True)
        cv.bind("<Configure>", lambda e: self.draw())
        cv.bind("<Motion>", self._hover)
        cv.bind("<Leave>", lambda e: cv.delete("hover"))

        page = self.views["Set flips"]
        self.flip_parts = self._words(page, bottom=True)
        self.flip_tree = app._tree(page, FLIP_COLS, give_way=("pct", "sold"))
        self.flip_tree.bind("<<TreeviewSelect>>", lambda e: self._flip_picked())
        self.flip_tree.bind("<Double-1>", lambda e: self._open_flip(e))

        page = self.views["Varzia"]
        self.now = self._words(page)
        box = ttk.Frame(page)
        box.pack(fill="x", pady=(4, 0))
        self.stock_tree = app._tree(box, STOCK_COLS, rows=6, give_way=("rad",))
        self.next = self._words(page)
        self.next.pack_configure(pady=(14, 0))
        self.next_note = self._words(page, "Muted")
        self.soon_tree = app._tree(page, SOON_COLS)
        self.soon_tree.frame.pack_configure(pady=(4, 0))

        page = self.views["Rivens"]
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(4, 6))
        ttk.Label(bar, text="Search").pack(side="left")
        self.v_weapon = tk.StringVar()
        ttk.Entry(bar, textvariable=self.v_weapon, width=20).pack(side="left", padx=(6, 14))
        self.v_weapon_mine = tk.BooleanVar(value=False)
        b = ttk.Checkbutton(bar, text="Only weapons I have rivens for", variable=self.v_weapon_mine, command=self._fill_weapons)
        b.pack(side="left")
        self.v_weapon.trace_add("write", lambda *_: self._fill_weapons())
        self.weapon_say = self._words(page, bottom=True)
        self.weapon_tree = app._tree(page, WEAPON_COLS, give_way=("week", "sold"))
        self.weapon_tree.bind("<<TreeviewSelect>>", lambda e: self._weapon_picked())
        self.weapon_tree.bind("<Double-1>", lambda e: self._open_weapon(e))
        self.weapons = []

        page = self.views["Projections"]
        self.record = self._words(page, "Page")
        self.record_tree = app._tree(page, PROJECTED_COLS, give_way=("was",))
        self.record_tree.frame.pack_configure(pady=(8, 0))

    def show(self):
        """The view you picked, from what's saved now."""
        view, d = self.bring(), self.app._data
        if view == "Market":
            self._show_market(d)
        elif view == "Projections":
            self._show_projections(d)
        else:
            self.app._inv_all_rows()                     # (reads what you have, if that's not done yet)
            {"Set flips": self._show_flips, "Rivens": self._show_weapons}.get(view, self._show_varzia)(d)

    # ----- market
    def _show_market(self, d):
        files = [os.path.getmtime(f) if os.path.exists(f) else 0 for f in (core.DAILY_DB, core.PRICE_WEEKS_DB)]
        platform = self.app.cfg["platform"]
        if d and platform == "pc" and not self.busy and self.stamp != files:
            self.busy, self.stamp = True, files

            def work():
                got = None
                try:
                    got = core.market(d["catalogue"])
                except Exception:  # noqa: BLE001 - the page says there's nothing to show
                    logger.exception("market")
                self.app.q.put(("market_moves", got))
            threading.Thread(target=work, daemon=True, name="market").start()
        got = self.market
        lead, why = core.market_says(got) if got else \
            ("PC only, that's where the saved prices are from." if platform != "pc" else "Looking at old prices…" if self.busy or not d else
             "No recent prices saved yet. Press Check prices.", [])
        soon = core.varzia_next()
        if got and soon:
            why = why + [f"Varzia sells {core.frames_text(soon['frames'])} from {core.short_day(soon['from'])} to {core.short_day(soon['until'])}. "
                         "They'll get cheaper, so sell your spares first (see Varzia, top right)."]
        self.lead.config(text=lead)
        self.why.config(text="\n".join(f"•  {w}" for w in why))
        self.why_head.config(text="What's behind it" if why else "")
        say = lambda pct: "?" if pct is None else f"{round(pct):+d}%".replace("-", "−") if round(pct) else "±0%"
        self.tiles.show([{"id": kind, "name": kind, "number": f"{say(k['change'][30])} in 30 days", "note": f"{say(k['change'][90])} in 90 days",
                          "color": "muted"} for kind, k in got["kinds"].items()] if got else [], self.kind)
        self.draw()

    def got_market(self, got):
        self.market, self.busy = got, False
        if self.app._page() == "Insights" and self.view() == "Market":
            self._show_market(self.app._data)

    def _pick(self, kind):
        self.kind = kind
        self._show_market(self.app._data)

    def draw(self):
        """The graph: a year of the kind you clicked, compared with now."""
        c, p = self.graph, PALETTES[current_mode()]
        c.delete("all")
        c.configure(background=p["field"])
        self._places = []
        line = self.market["kinds"][self.kind]["line"] if self.market else []
        w, h = c.winfo_width() or 0, c.winfo_height() or 0
        if len(line) < 2 or w < 200 or h < 80:
            return
        c.create_text(16, 10, text=f"{self.kind}: higher or lower than now", anchor="nw", font=ui_font(9, "bold"), fill=p["fg"], tags=("title",))
        x0, x1, y0, y1 = 58, w - 18, 40, h - 26
        ticks = nice_ticks(min(v for _t, v in line) - 100, max(v for _t, v in line) - 100, max(2, min(5, int((y1 - y0) // 34))))
        lo, hi, t0, t1 = ticks[0], ticks[-1], line[0][0], line[-1][0]
        X, Y = lambda t: x0 + (t - t0) / (t1 - t0) * (x1 - x0), lambda v: y1 - (v - lo) / ((hi - lo) or 1) * (y1 - y0)
        for v in ticks:
            c.create_line(x0, Y(v), x1, Y(v), fill=p["muted"] if v == 0 else mix(p["field"], p["border"], 0.6), dash=(2, 3) if v == 0 else ())
            c.create_text(x0 - 8, Y(v), text="now" if v == 0 else f"{v:+g}%".replace("-", "−"), anchor="e", fill=p["muted"], font=ui_font(8))
        pts = [(X(t), Y(v - 100), t, v - 100) for t, v in line]
        flat = [z for x, y, *_ in pts for z in (x, y)]
        c.create_polygon(x0, y1, *flat, x1, y1, fill=mix(p["field"], p["accent"], 0.13), outline="")
        c.create_line(*flat, fill=p["accent"], width=2)
        c.create_oval(x1 - 3, pts[-1][1] - 3, x1 + 3, pts[-1][1] + 3, fill=p["accent"], outline="")
        for k in range(5):
            t = t0 + (t1 - t0) * k / 4
            c.create_text(X(t), y1 + 8, text=day_text(t, "%b %Y" if t1 - t0 > 200 * core.DAY else "%b %d"), anchor="nw" if k == 0 else "ne" if k == 4 else "n",
                          fill=p["muted"], font=ui_font(8))
        self._places = pts

    def _hover(self, e):
        c, p = self.graph, PALETTES[current_mode()]
        c.delete("hover")
        if not self._places:
            return
        x, y, t, v = min(self._places, key=lambda q: abs(q[0] - e.x))
        c.create_oval(x - 4, y - 4, x + 4, y + 4, fill=p["accent"], outline=p["fg"], tags=("hover",))
        text = f"{day_text(t, '%b %d %Y')}   " + (f"{abs(round(v))}% {'higher' if v > 0 else 'lower'} than now" if round(v) else "about the same as now")
        c.create_text(c.winfo_width() - 18, 10, text=text, anchor="ne", font=ui_font(9, "bold"), fill=p["fg"], tags=("hover",))

    # ----- how projected prices turned out
    def _show_projections(self, d):
        tree, p = self.record_tree, PALETTES[current_mode()]
        rows = core.load_projections() or []
        names = {it["slug"]: core.name_of(it) for it in d["catalogue"]} if d else {}
        cache, today = core.load_cache("pc"), time.time() // core.DAY
        self.record.config(text=core.projections_say(rows))
        tree.delete(*tree.get_children(""))
        tree.tag_configure("good", foreground=p["green"])
        tree.tag_configure("bad", foreground=p["red"])
        # what came due first, the newest on top; then what comes next, the dearest on top
        due = lambda r: r["day"] + r["days"]
        for r in sorted(rows, key=lambda r: (r["real"] is None, due(r) if r["real"] is None else -due(r), -r["price"])):
            went, now = core.projection_went(r), core.item_price(cache.get(r["slug"]))
            if went is None and today > due(r) + 30:     # (no price was saved around that day)
                continue
            off, right, inside = went or (0, True, False)
            tree.insert("", "end", iid=f"{r['slug']} {r['day']} {r['days']}", tags=("good",) if inside else () if right else ("bad",), values=(
                names.get(r["slug"], r["slug"].replace("_", " ").title()), f"{plat_text(r['price'])}p", f"{r['guess']}p ({r['low']} to {r['high']})",
                day_text(due(r) * core.DAY, "%b %d %Y"), f"{plat_text(r['real'])}p" if went else f"{plat_text(now)}p now" if now is not None else "",
                "" if went is None else f"{off}% off" + (", in range" if inside else "" if right else ", wrong way")))
        self.app._reapply_sort(tree)

    # ----- set flips
    def _show_flips(self, d):
        tree, was = self.flip_tree, self.flip_tree.selection()
        rows = core.set_flips(d["catalogue"], core.load_cache(self.app.cfg["platform"]), self.app._inv_items) if d else []
        self.flips = {f["slug"]: f for f in rows}
        tree.delete(*tree.get_children(""))
        for f in rows:
            values = {"name": f["name"].removesuffix(" Set"), "gain": f"{plat_text(f['gain'])}p", "pct": f"{f['pct']}%", "cost": f"{plat_text(f['cost'])}p",
                      "price": f"{plat_text(f['price'])}p", "sold": f["sold"], "have": f"{f['have']} of {f['kinds']}" if f["have"] else ""}
            tree.insert("", "end", iid=f["slug"], values=[values[c] for c in tree._col_ids])
        self.app._reapply_sort(tree)
        self.app._set_empty(tree, "" if rows else "Loading the item list…" if not d else "No sets worth flipping right now, or there's no saved "
                                                                                           "prices yet. Press Check prices.")
        first = tree.get_children("")[:1]
        if first:
            tree.selection_set(was if was and tree.exists(was[0]) else first)
        self._flip_picked()

    def _flip_picked(self):
        f = self.flips.get((self.flip_tree.selection() or ("",))[0])
        if f is None:
            self.flip_parts.config(text="")
            return
        base = f["name"].removesuffix(" Set") + " "
        parts = [f"{'%d× ' % q['need'] if q['need'] > 1 else ''}{core.short_name(q['name']).removeprefix(base)} {plat_text(q['price'])}p"
                 + (" (have it)" if q["have"] >= q["need"] else "") for q in f["parts"]]
        self.flip_parts.config(text=f"{base.strip()}: " + "  ·  ".join(parts))

    def _open_flip(self, e):
        slug = self.flip_tree.identify_row(e.y)
        if slug in self.flips:
            self.app.open_set(self.flips[slug]["name"], slug)

    # ----- which weapons' rivens go for the most
    def _show_weapons(self, d):
        app = self.app
        self.weapons = core.riven_weapon_rows(core.riven_weapons(), [r for r in core.rivens_you_have() if "pos" in r]) if app.cfg["platform"] == "pc" else []
        self._fill_weapons()

    def _fill_weapons(self):
        tree, find = self.weapon_tree, self.v_weapon.get().strip().lower()
        was = tree.selection()
        shown = [r for r in self.weapons if find in r["weapon"].lower() and (r["have"] or not self.v_weapon_mine.get())]
        money = lambda n: "" if n is None else f"{n:,}p"
        tree.delete(*tree.get_children(""))
        for r in shown:
            values = {"name": r["weapon"], "low": "" if r["low"] is None else star(r["low"], r["offline"]) + "p", "sold": money(r["sold"]),
                      "change": "" if r["change"] is None else f"{r['change']:+d}%".replace("-", "−") if r["change"] else "0%", "rolled": money(r["rolled"]),
                      "top": money(r["top"]), "week": "" if r["week"] is None else "<1" if 0 < r["week"] < 1 else f"{r['week']:.0f}", "have": r["have"] or ""}
            tree.insert("", "end", iid=r["slug"], values=[values[c] for c in tree._col_ids])
        self.app._reapply_sort(tree)
        self.app._set_empty(tree, "" if shown else "PC only, that's where the prices are from." if self.app.cfg["platform"] != "pc" else
                            "No riven prices yet. Press Check prices." if not self.weapons else "No weapon like that")
        first = tree.get_children("")[:1]
        if first:
            tree.selection_set(was if was and tree.exists(was[0]) else first)
        self._weapon_picked()

    def _weapon_picked(self):
        r = next((r for r in self.weapons if r["slug"] == (self.weapon_tree.selection() or ("",))[0]), None)
        paid = r and core.riven_paid(r["weapon"], self.app.riven_kind(r["weapon"]))
        if not r:
            text = ""
        elif paid and paid["stats"]:
            text = f"{r['weapon']}: the {paid['of']} most expensive ones had " + ",  ".join(f"{stat} ({n})" for stat, n in paid["stats"])
        else:
            text = f"{r['weapon']}: no stats sell for a lot more than unrolled ones." if paid else f"{r['weapon']}: nothing likely sold lately."
        self.weapon_say.config(text=text)

    def _open_weapon(self, e):
        r = next((r for r in self.weapons if r["slug"] == self.weapon_tree.identify_row(e.y)), None)
        if r:
            webbrowser.open(core.riven_market_url(r["weapon"]))

    def export(self):
        """The table on screen: (tree, its columns, a name for the file), or None on Market."""
        return {"Set flips": (self.flip_tree, FLIP_COLS, "set_flips.csv"), "Varzia": (self.stock_tree, STOCK_COLS, "varzia.csv"),
                "Rivens": (self.weapon_tree, WEAPON_COLS, "riven_weapons.csv"),
                "Projections": (self.record_tree, PROJECTED_COLS, "projections.csv")}.get(self.view())

    # ----- Varzia
    def _show_varzia(self, d):
        app, stock, soon = self.app, self.stock_tree, self.soon_tree
        cache = core.load_cache(app.cfg["platform"])
        owned = {r["relic"]: r["qty"] for r in app.mine_rows}
        rows = core.varzia_stock(d["contents"], d["catalogue"], app.cfg["platform"], cache, owned) if d else []
        for tree in (stock, soon):
            tree.delete(*tree.get_children(""))
        for r in rows:
            stock.insert("", "end", iid=r["relic"], values=(r["relic"], f"{r['ev_intact']:g}p" if r["ev_intact"] is not None else "?",
                                                            f"{r['ev_radiant']:g}p" if r["ev_radiant"] is not None else "?", r["best"] or "",
                                                            f"{plat_text(r['price'])}p" if r["price"] is not None else "?", r["qty"] or ""))
        app._reapply_sort(stock)
        frames, until = core.varzia_frames(app._inv_vaulted), core.resurgence_until_text()
        self.now.config(text=f"Varzia sells {core.frames_text(frames)} until {until}" if frames and until else "What Varzia has now")
        app._set_empty(stock, "" if rows else "Loading the item list…" if not d else "Can't tell what Varzia is selling right now")
        coming = core.varzia_next()
        spares = core.varzia_spares(app._inv_items, cache) if coming else []
        self.next.config(text=f"Next, {core.short_day(coming['from'])} to {core.short_day(coming['until'])}: {core.frames_text(coming['frames'])}" if coming else
                         "Don't know what she's selling next yet")
        worth = sum(v["spare_worth"] or 0 for _r, v in spares)
        self.next_note.config(text=f"Sell these first: your spare parts of those, worth {round(worth):,}p total. They usually get about "
                                   f"{core.VARZIA_DROP[False]:.0%} cheaper once she has them." if spares else "")
        for r, v in spares:
            soon.insert("", "end", iid=r["slug"], values=(r["name"], v["spare"], f"{plat_text(v['price'])}p" if v["price"] is not None else "?",
                                                          f"{plat_text(v['spare_worth'])}p" if v["spare_worth"] is not None else "?"))
        app._reapply_sort(soon)
        app._set_empty(soon, "" if spares or not coming else "You don't have any spares of those")


class Planner(ViewPage):
    """The Planner page: what to do with what you have. Sets to finish, what to rank up, Baro and Vosfor. All from saved prices."""
    PAGE = "Planner"
    PER_PART = 12                                        # relics shown for a part that's missing
    BARO_AGAIN = 600                                     # seconds until it asks again when he comes (core.load_baro has its own copy)

    def __init__(self, app, tab):
        super().__init__(app, tab)
        self.plans, self.ranks, self.baro, self.baro_at, self.baro_busy = {}, {}, {}, 0, False

        page = self.views["Finish sets"]
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(4, 6))
        self.v_can = self._keep(bar, "plan_can", True, "Only what my relics can finish", "Hides sets where a part isn't in any relic you have")
        self.v_new = self._keep(bar, "plan_new", False, "Only ones I haven't mastered")
        box = ttk.Frame(page)
        box.pack(side="bottom", fill="x")
        self.set_say = self._words(box)
        self.relic_tree = app._tree(box, PLAN_RELIC_COLS, rows=8, give_way=("status", "four"))
        self.relic_tree.frame.pack_configure(pady=(6, 0))
        self.relic_tree.bind("<Double-1>", lambda e: self._open_relic(e))
        self.set_tree = app._tree(page, SET_PLAN_COLS, rows=6, give_way=("relics", "have"))
        self.set_tree.bind("<<TreeviewSelect>>", lambda e: self._set_picked())
        self.set_tree.bind("<Double-1>", lambda e: self._open_set(e))

        page = self.views["Rank up"]
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(4, 6))
        self.v_rank_mine = self._keep(bar, "rank_mine", True, "Only what I have", "Mods you have a spare of that isn't maxed, and arcanes you have a copy of")
        self.rank_say = self._words(page, bottom=True)
        self.arcane_tree = app._tree(page, RANK_ARCANE_COLS, rows=5, give_way=("sold", "copies"))
        self.arcane_tree.frame.pack_configure(side="bottom", fill="x", expand=False, pady=(10, 0))
        self.rank_tree = app._tree(page, RANK_COLS, rows=6, give_way=("sold", "endo"))
        for tree in (self.rank_tree, self.arcane_tree):
            tree.bind("<<TreeviewSelect>>", lambda e, t=tree: self._rank_picked(t))
            tree.bind("<Double-1>", lambda e, t=tree: self._open_rank(t, e))

        page = self.views["Baro"]
        self.baro_say = self._words(page, "Page")
        self.baro_box = ttk.Frame(page)
        self.baro_tree = app._tree(self.baro_box, BARO_COLS, rows=8, give_way=("credits", "sold"))
        self.baro_tree.bind("<Double-1>", lambda e: self._open_baro(e))
        self.ducat_head = self._words(page)
        self.ducat_head.config(text="Your extra parts, the best ones to turn into ducats first")
        self.ducat_head.pack_configure(pady=(12, 0))
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(4, 6))
        ttk.Label(bar, text="Only parts under").pack(side="left")
        self.v_under = tk.StringVar(value=str(app.cfg.get("baro_under", 5)))
        ttk.Spinbox(bar, from_=1, to=100, textvariable=self.v_under, width=5).pack(side="left", padx=6)
        ttk.Label(bar, text="plat each").pack(side="left")
        self.ducat_say = ttk.Label(bar, text="", style="Muted.TLabel")
        self.ducat_say.pack(side="left", padx=(16, 0))
        self.v_under.trace_add("write", lambda *_: self._under_typed())
        self.ducat_tree = app._tree(page, DUCAT_COLS, rows=6, give_way=("worth", "all"))
        self.ducat_tree.bind("<Double-1>", lambda e: self._open_part(e))

        page = self.views["Vosfor"]
        bar = ttk.Frame(page)
        bar.pack(fill="x", pady=(4, 6))
        self.v_every = self._keep(bar, "vosfor_every", False, "Also arcanes I don't have maxed", "Without this it only counts copies you don't need, because "
                                                                                               "you have a maxed one. With it, all but one of each")
        box = ttk.Frame(page)
        box.pack(side="bottom", fill="x")
        self.vosfor_say = self._words(box, bottom=True)
        self.pool_tree = app._tree(box, COLLECTION_COLS, rows=6)
        self.pool_tree.frame.pack_configure(pady=(10, 0))
        self.vosfor_tree = app._tree(page, VOSFOR_COLS, rows=6, give_way=("worth", "vosfor"))
        self.vosfor_tree.bind("<Double-1>", lambda e: self._open_arcane(e))

    def _keep(self, bar, key, usual, text, tip=None):
        """A tick that's remembered as the setting `key`."""
        v = tk.BooleanVar(value=self.app.cfg.get(key, usual))

        def changed():
            self.app.cfg[key] = v.get()
            self.app.save_cfg()
            self.show()
        self.app._tick(bar, v, text, changed, tip).pack_configure(padx=(0, 14))
        return v

    def show(self):
        """The view you picked, from what's saved now."""
        view, d = self.bring(), self.app._data
        self.app._inv_all_rows()                         # (reads what you have, if that's not done yet)
        {"Rank up": self._show_ranks, "Baro": self._show_baro, "Vosfor": self._show_vosfor}.get(view, self._show_sets)(d)

    def _nothing(self, d, text):
        """What an empty table says."""
        return "Loading the item list…" if not d else "Press Sync AlecaFrame first, so it knows what you have." if not self.app._inv_items else text

    def _cache(self):
        return core.load_cache(self.app.cfg["platform"])

    # ----- sets to finish
    @staticmethod
    def _part(plan, part):
        """'Chassis Blueprint' of Oberon Prime Chassis Blueprint."""
        return core.short_name(part["name"]).removeprefix(core.short_name(plan["name"]).removesuffix(" Set") + " ")

    @staticmethod
    def _chance(p):
        """0.034 -> '3%', a sure thing only when it is one."""
        return "100%" if p >= 1 else f"{min(99, round(p * 100))}%" if p >= 0.01 or not p else "0.5%" if p >= 0.005 else "0.1%"

    def _show_sets(self, d):
        app = self.app
        owned = {r["relic"]: r["qty"] for r in app.mine_rows}
        plans = core.set_plans(d["catalogue"], d["contents"], self._cache(), app._inv_items or {}, owned, app._inv_detail) if d else []
        self.plans = {s["slug"]: s for s in plans}
        money = lambda n: "?" if n is None else f"{plat_text(n)}p"
        shown = [s for s in plans if (s["chance"] > 0 or not self.v_can.get()) and not (self.v_new.get() and s["mastered"])]
        rows = [(s["slug"], {"name": s["name"].removesuffix(" Set"), "have": f"{s['have']} of {s['kinds']}", "chance": self._chance(s["chance"]),
                             "missing": ", ".join(self._part(s, m) + (f" ×{m['lack']}" if m["lack"] > 1 else "") for m in s["missing"]),
                             "cost": money(s["cost"]), "price": money(s["price"]), "relics": f"{s['relics']:,}" if s["relics"] else ""}) for s in shown]
        there = self.fill(self.set_tree, rows, self._nothing(d, "No sets like that. Untick one of the boxes to see more." if plans else
                                                             "You don't have parts of any set you haven't finished."))
        first = self.set_tree.get_children("")[:1]
        if first and not there:
            self.set_tree.selection_set(first)
        self._set_picked()

    def _set_picked(self):
        """You clicked a set: how to get what's missing."""
        s = self.plans.get((self.set_tree.selection() or ("",))[0])
        rows = []
        for m in s["missing"] if s else ():
            for x in m["relics"][:self.PER_PART]:
                radiant = x["chances"].get("Radiant")
                best = max(radiant or 0, x["intact"]) / 100
                better = sum(n for ref, n in x["refs"].items() if ref != "Intact") if x["own"] else 0
                rows.append((f"{m['slug']} {x['relic']}", {
                    "part": self._part(s, m), "relic": x["relic"], "intact": f"{x['intact']:.0f}%", "rad": f"{radiant:.0f}%" if radiant else "",
                    "four": f"{(1 - (1 - best) ** 4) * 100:.0f}%", "status": vaulted_text(x["vaulted"]),
                    "own": f"{x['own']:,}" + (f" ({better:,} refined)" if better else "") if x["own"] else ""}, "" if x["own"] else "none"))
        self.colors(self.relic_tree)
        self.fill(self.relic_tree, rows, "")
        if not s:
            self.set_say.config(text="")
            return
        say = [f"{s['name'].removesuffix(' Set')}: " + ("" if s["cost"] is None else f"buy the rest for about {plat_text(s['cost'])}p" + (
            f", the set sells for {plat_text(s['price'])}p. " if s["price"] else ". ")) + ("You mastered it already." if s["mastered"] else "")]
        for m in s["missing"]:
            mine = next((x for x in m["relics"] if x["own"]), None)
            part, radiant = self._part(s, m), mine and mine["chances"].get("Radiant")
            if not mine:
                say.append(f"{part}: none of your relics have it.")
            elif radiant and radiant < mine["intact"]:
                say.append(f"{part}: leave them Intact, that's {mine['intact']:.0f}% and Radiant is only {radiant:.0f}%.")
            elif radiant:
                say.append(f"{part}: refine to Radiant, that's {radiant:.0f}% instead of {mine['intact']:.0f}%.")
        self.set_say.config(text="  ".join(t.strip() for t in say))

    def _open_set(self, e):
        s = self.plans.get(self.set_tree.identify_row(e.y))
        if s:
            self.app.open_set(s["name"], s["slug"])

    def _open_relic(self, e):
        row = self.relic_tree.identify_row(e.y)
        if row:
            self.app.open_relic(row.partition(" ")[2])

    # ----- what's worth ranking up
    def _show_ranks(self, d):
        app, only, p = self.app, self.v_rank_mine.get(), PALETTES[current_mode()]
        mods, arcanes = core.rank_ups(d["catalogue"], core.load_cache(app.cfg["platform"]), app._inv_items) if d else ([], [])
        self.ranks = {r["slug"]: r for r in mods + arcanes}
        money = lambda n: f"{plat_text(n)}p".replace("-", "−")
        for tree, rows in ((self.rank_tree, mods), (self.arcane_tree, arcanes)):
            was, shown = tree.selection(), [r for r in rows if not only or r.get("ranks") or r.get("have")]
            tree.delete(*tree.get_children(""))
            tree.tag_configure("loss", foreground=p["red"])
            for r in shown:
                values = {"name": r["name"], "gain": money(r["gain"]), "low": money(r["low"]), "top": money(r["top"]), "sold": f"{r['sold']:,}"}
                if "endo" in r:
                    values |= {"per": f"{r['per']:.0f}p" if r["per"] >= 10 else f"{r['per']:.1f}p", "endo": f"{r['endo']:,}",
                               "have": self._spares_text(r["ranks"])}
                else:
                    values |= {"copies": money(r["copies"] * r["low"]), "have": f"{r['have']:,} of {r['copies']}" if r["have"] else ""}
                tree.insert("", "end", iid=r["slug"], values=[values[c] for c in tree._col_ids], tags=("loss",) if r["gain"] < 0 else ())
            app._reapply_sort(tree)
            app._set_empty(tree, "" if shown else "Loading the item list…" if not d else "Nothing you have. Untick Only what I have to see the rest." if rows
                           else "No saved prices yet. Press Check prices.")
            if was and tree.exists(was[0]):
                tree.selection_set(was)
        endo = next((v for _t, v in reversed(core.stat_series(core.merged_points(app._stats), "endo"))), None)
        self.rank_say.config(text=f"You have {endo:,} Endo." if endo else "")

    @staticmethod
    def _spares_text(ranks):
        """{0: 14, 2: 1} -> '14 R0 + 1 R2', and with more ranks than fit '6 (R2 to R8)'."""
        if len(ranks) > 2:
            return f"{sum(ranks.values()):,} (R{min(ranks)} to R{max(ranks)})"
        return " + ".join(f"{n:,} R{rk}" for rk, n in sorted(ranks.items()))

    def _rank_picked(self, tree):
        """You clicked one: what it takes."""
        r = self.ranks.get((tree.selection() or ("",))[0])
        if r is None:
            return
        other = self.arcane_tree if tree is self.rank_tree else self.rank_tree
        if other.selection():
            other.selection_set(())
        if "endo" in r:
            best = max(r["ranks"], default=0)
            endo = core.rank_endo(r["item"], best)
            text = f"{r['name']}: R{best} to R{r['max_rank']} takes {endo:,} Endo and {fmt_num(endo * core.RANK_CREDITS)} credits, and gets you about " \
                   f"{plat_text(r['gain'])}p more than selling it at R0."
        else:
            left = r["copies"] - r["have"]
            text = f"{r['name']}: an R{r['max_rank']} takes {r['copies']} copies. " + (
                "You have enough." if left <= 0 else f"You need {left} more, about {plat_text(left * r['low'])}p at R0 price.")
        self.rank_say.config(text=text)

    def _open_rank(self, tree, e):
        r = self.ranks.get(tree.identify_row(e.y))
        if r:
            self.app.open_item("Arcanes" if "copies" in r else "Mods", r["name"])

    # ----- Baro
    @staticmethod
    def _when(ts):
        """'Fri Dec 25, 9:00 AM', by this PC's clock."""
        return re.sub(r" 0(?=\d)", " ", time.strftime("%a %b %d, %I:%M %p", time.localtime(ts))).strip()

    def _baro_says(self, now):
        b = self.baro
        if not b:
            return "Looking up when Baro comes…" if self.baro_busy else "Couldn't find out when Baro comes. Check your internet and open this again."
        where = f" {b['where']}." if b.get("where") else ""
        if b["from"] <= now < b["until"]:
            return f"Baro is here until {self._when(b['until'])}.{where}"
        hours = (b["from"] - now) / 3600
        left = f"in {round(hours / 24)} days" if hours >= 36 else f"in {round(hours)} hours" if hours >= 1.5 else "in about an hour" if hours > 0.75 else "soon"
        return f"Baro comes {self._when(b['from'])}, {left}.{where}"

    def _show_baro(self, d):
        app, now, cache = self.app, time.time(), self._cache()
        if not self.baro_busy and now - self.baro_at > self.BARO_AGAIN:
            self.baro_busy, self.baro_at = True, now
            threading.Thread(target=lambda: app.q.put(("baro", core.load_baro())), daemon=True, name="Baro").start()
        ducats = next((v for _t, v in reversed(core.stat_series(core.merged_points(app._stats), "ducats"))), None)
        self.baro_say.config(text=self._baro_says(now) + (f" You have {ducats:,} ducats." if ducats else ""))
        here = bool(self.baro) and self.baro["from"] <= now < self.baro["until"]
        money = lambda n: "" if n is None else f"{plat_text(n)}p"
        if here:
            self.baro_box.pack(fill="x", pady=(8, 0), after=self.baro_say)
            rows = core.baro_rows(self.baro, d["catalogue"], cache, app._inv_items) if d else []
            self.colors(self.baro_tree)
            self.fill(self.baro_tree, [(r["slug"] or f"-{n}", {
                "name": r["name"], "per": money(r["per"]), "price": money(r["price"]) if r["slug"] else "can't trade", "ducats": f"{r['ducats']:,}",
                "credits": fmt_num(r["credits"]), "sold": f"{r['sold']:,}" if r["sold"] else "", "have": f"{r['have']:,}" if r["have"] else ""},
                "" if r["slug"] else "none") for n, r in enumerate(rows)], "His list isn't up yet, that can take a bit. Open this again in 10 minutes.")
        else:
            self.baro_box.pack_forget()
        rows = core.ducat_rows(app._inv_items, cache) if d else []
        under = self._under()
        shown = [r for r in rows if under is None or r["price"] is not None and r["price"] < under]
        self.fill(self.ducat_tree, [(r["slug"], {"name": r["name"], "spare": f"{r['spare']:,}", "price": money(r["price"]), "ducats": r["ducats"],
                                                 "per": money(r["per"]), "all": f"{r['all']:,}", "worth": money(r["worth"])}) for r in shown],
                  self._nothing(d, "No extra parts under that" if rows else "You don't have any extra prime parts."))
        self.ducat_say.config(text=f"{sum(r['spare'] for r in shown):,} parts = {sum(r['all'] for r in shown):,} ducats. They'd sell for about "
                                   f"{round(sum(r['worth'] or 0 for r in shown)):,}p." if shown else "")

    def got_baro(self, got):
        self.baro, self.baro_busy = got, False
        if self.app._page() == "Planner" and self.view() == "Baro":
            self._show_baro(self.app._data)

    def _under(self):
        text = self.v_under.get().strip()
        return int(text) if re.fullmatch(r"\d{1,5}", text, re.A) else None

    def _under_typed(self):
        self.app.cfg["baro_under"] = "" if self._under() is None else self._under()
        self.app.save_cfg()
        self._show_baro(self.app._data)

    def _open_baro(self, e):
        slug = self.baro_tree.identify_row(e.y)
        if slug and not slug.startswith("-"):
            webbrowser.open(f"https://warframe.market/items/{slug}")

    def _open_part(self, e):
        name = (self.app._inv_items or {}).get(self.ducat_tree.identify_row(e.y), {}).get("name")
        if name:
            self.app.open_item("Prime Parts", name)

    # ----- Vosfor
    def _show_vosfor(self, d):
        app, cache = self.app, self._cache()
        pools = core.vosfor_collections(d["catalogue"], cache) if d else []
        rows = core.vosfor_rows(d["catalogue"], cache, app._inv_items, self.v_every.get()) if d else []
        money, best = lambda n: "?" if n is None else f"{plat_text(n)}p", pools[0] if pools else None
        good = [r for r in rows if best and r["per"] is not None and r["per"] < best["per"]]
        self.colors(self.vosfor_tree)
        self.fill(self.vosfor_tree, [(r["slug"], {
            "name": r["name"], "spare": self._spares_text(r["ranks"]), "each": money(r["each"]), "vosfor": r["vosfor"], "per": money(r["per"]),
            "gets": f"{r['gets']:,}", "worth": money(r["worth"])}, "good" if r in good else "") for r in rows],
            self._nothing(d, "No spare arcanes. Tick the box to see the ones you don't have maxed." if not self.v_every.get() else "No arcanes to dissolve"))
        self.fill(self.pool_tree, [(c["name"], {"name": c["name"], "plat": money(c["plat"]), "per": money(c["per"]), "best": ",  ".join(
            f"{name.removeprefix('Arcane ')} {plat_text(p)}p ({chance:.0%})" for name, p, chance in c["best"][:4])}) for c in pools],
            "Loading the item list…" if not d else "No saved prices yet. Press Check prices.")
        gets = sum(r["gets"] for r in good)
        times = gets // core.VOSFOR_COST
        text = f"The green ones make {gets:,} Vosfor. That buys {times:,} {best['name']} collection{'' if times == 1 else 's'} (and costs " \
               f"{fmt_num(times * core.VOSFOR_CREDITS)} credits), worth about {round(times * best['plat']):,}p. Selling them instead gets you about " \
               f"{round(sum(r['worth'] or 0 for r in good)):,}p." if times else \
            "Nothing here is worth more dissolved than sold right now." if rows and best else ""
        self.vosfor_say.config(text=text)

    def _open_arcane(self, e):
        name = (self.app._inv_items or {}).get(self.vosfor_tree.identify_row(e.y), {}).get("name")
        if name:
            self.app.open_item("Arcanes", name)

    def export(self):
        """The table on screen: (tree, its columns, a name for the file)."""
        return {"Rank up": (self.rank_tree, RANK_COLS, "rank_up.csv"), "Baro": (self.ducat_tree, DUCAT_COLS, "ducats.csv"),
                "Vosfor": (self.vosfor_tree, VOSFOR_COLS, "vosfor.csv")}.get(self.view(), (self.set_tree, SET_PLAN_COLS, "finish_sets.csv"))


class Listings(ViewPage):
    """The Listings page: what you're selling on warframe.market, next to the cheapest other seller who's online."""
    AMOUNTS = ["+10", "+5", "+1", "same", "-1", "+5%", "+10%"]
    OLD_MINS = 30                                        # the sellers may be others by now

    def __init__(self, app, tab):
        self.app, self.rows, self.when = app, {}, None
        page = self.page = ttk.Frame(tab)
        page.pack(fill="both", expand=True, pady=(4, 6))
        bar = app._list_bar(page, LISTINGS_HELP)
        f = bar.box()
        ttk.Label(f, text="Search").pack(side="left", padx=(0, 6))
        self.v_find = tk.StringVar()
        ttk.Entry(f, textvariable=self.v_find, width=20).pack(side="left")
        f = bar.box()
        ttk.Label(f, text="New price: cheapest seller").pack(side="left", padx=(0, 6))
        self.v_amount = tk.StringVar(value=app.cfg.get("list_amount") or core.LISTING_AMOUNT)
        cb = ttk.Combobox(f, textvariable=self.v_amount, values=self.AMOUNTS, width=7)
        cb.pack(side="left")
        Tooltip(cb, "What goes on top of the cheapest seller's price. Pick one or type your own: +10, -1, 5% or same")
        self.lbl_when = ttk.Label(bar.box(), text="", style="Muted.TLabel")
        self.lbl_when.pack(side="left")
        self.say = self._words(page, bottom=True)
        self.tree = app._tree(page, LISTINGS_COLS, multi=True, give_way=("sold", "qty", "usual"))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.picked())
        self.tree.bind("<Double-1>", lambda e: self._open(e))
        self.v_find.trace_add("write", lambda *_: self.show())
        self.v_amount.trace_add("write", lambda *_: self._amount_typed())

    def _amount_typed(self):
        if core.listing_amount(self.v_amount.get()) is not None:
            self.app.cfg["list_amount"] = self.v_amount.get().strip()
            self.app.save_cfg()
        self.show()

    @staticmethod
    def of_text(of):
        """'R5', 'Radiant', '2 amber 2 cyan'"""
        return f"R{of['rank']}" if "rank" in of else str(of["subtype"]).capitalize() if "subtype" in of else \
            f"{of.get('amberStars', 0)} amber {of.get('cyanStars', 0)} cyan" if of else ""

    def show(self):
        """Your listings, from what's saved now."""
        app, tree, platform = self.app, self.tree, self.app.cfg["platform"]
        user, saved = core.load_settings().get("wfm_user", "").strip(), core.load_my_listings()
        mine = saved.get("items") or [] if user and (saved.get("user"), saved.get("platform")) == (user, platform) else []
        amount, find = core.listing_amount(self.v_amount.get()), self.v_find.get().strip().lower()
        rows = core.compare_listings(mine, core.load_listing_sellers(platform), core.load_cache(platform), amount)
        self.rows = {f"{core.listing_key(r['slug'], r['of'])} #{n}": r for n, r in enumerate(rows)}
        money = lambda n: "" if n is None else f"{plat_text(n)}p".replace("-", "−")
        shown = [(iid, {"name": r["name"], "of": self.of_text(r["of"]), "qty": r["qty"], "ask": money(r["price"]), "over": money(r["over"]),
                        "low": money(r["low"]) if r["low"] is not None else "nobody" if r["ts"] else "", "usual": money(r["usual"]),
                        "new": "" if r["new"] is None or r["why"] == "pack" else "same" if r["why"] == "same" else money(r["new"]), "sold": f"{r['sold']:,}" if r["sold"] else ""},
                  "odd" if r["why"] in ("low", "high") else "none" if r["why"] == "same" else "") for iid, r in self.rows.items() if find in r["name"].lower()]
        self.colors(tree)
        self.fill(tree, shown, "" if rows and not find else "Nothing like that in your listings" if rows else
                  "Put your warframe.market name in Settings to see your listings here." if not user else "Press Check prices to load your listings.")
        app._offer_settings(tree, not user, 0.4)
        self.when = min((r["ts"] for r in rows if r["ts"]), default=None)
        self.lbl_when.config(text=f"Checked {ago(self.mins())}" if self.when else "")
        self.picked()

    def mins(self):
        """How many minutes ago the sellers were looked up."""
        return None if self.when is None else max(0, int((time.time() - self.when) / 60))

    def pick_all(self):
        """Everything with a new price that makes sense."""
        self.tree.selection_set([i for i in self.tree.get_children("") if self.rows[i]["new"] is not None and not self.rows[i]["why"]])
        self.picked()

    def to_change(self):
        """The ones you picked that can get another price."""
        return [r for r in (self.rows[i] for i in self.tree.selection() if i in self.rows) if r["new"] is not None and r["why"] not in ("same", "pack")]

    def picked(self):
        """You picked some: what there is to know, and how many the button changes."""
        rows, n = [self.rows[i] for i in self.tree.selection() if i in self.rows], len(self.to_change())
        self.app.b_change_prices.config(text=f"Change {n} price{'' if n == 1 else 's'}…" if n else "Change prices…", state="normal" if n else "disabled")
        if core.listing_amount(self.v_amount.get()) is None:
            text = "That amount doesn't work. Try something like +10, -1, 5% or same."
        elif len(rows) != 1:
            text = f"{len(rows)} picked." if rows else ""
        else:
            r = rows[0]
            name, asks = " ".join(x for x in (r["name"], self.of_text(r["of"])) if x), {}
            for plat, qty in r["asks"]:
                asks[plat] = asks.get(plat, 0) + qty
            text = f"{name}: " + ("nobody else who's online sells it right now." if r["ts"] and r["low"] is None else "not checked yet, press Check prices." if
                                  not r["ts"] else "the cheapest ones online are " + ", ".join(f"{f'{q}× ' if q > 1 else ''}{plat_text(a)}p" for a, q in asks.items()) + ".")
            if r["jokes"]:
                text += f" The cheapest {'one doesn' if r['jokes'] == 1 else str(r['jokes']) + ' don'}'t count, way under the usual {plat_text(r['usual'])}p."
            if r["why"] == "pack":
                text += f" You sell {r['per']} at a time, so change that one on warframe.market."
            elif r["why"] in ("low", "high"):
                text += f" {r['new']}p is far off the usual {plat_text(r['usual'])}p, so look before you use it."
        self.say.config(text=text)

    def _open(self, e):
        r = self.rows.get(self.tree.identify_row(e.y))
        if r and self.app.open_listing_for(r["slug"], r["of"]) is False:
            webbrowser.open(f"https://warframe.market/items/{r['slug']}")

    def change(self):
        rows = self.to_change()
        return PriceChangeDialog(self.app, rows, self.mins()) if rows and core.listing_on() else None

    def export(self):
        return self.tree, LISTINGS_COLS, "my_listings.csv"


def help_wrap(text, usual):
    """How wide help text gets before it wraps: a really long one is wider, so it isn't taller than a 1080 screen."""
    return 860 if len(text) > 3000 else usual


class Tooltip:
    """Hover help for any widget. text: or a function that gives it. delay: only after holding still this long (ms)."""

    def __init__(self, widget, text, wrap=420, delay=0):
        self.widget, self.text, self.wrap, self.tip = widget, text, wrap, None
        self.delay, self.due, self.win = delay, None, widget.winfo_toplevel()
        widget.bind("<Enter>", self.show, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")

    def show(self, e=None):
        if self.delay and e is not None:
            self.hide()
            self.due = self.win.after(self.delay, self.show)
            return
        self.due = None
        if self.tip or not self.text or self.delay and not self.widget.winfo_exists():
            return
        text = self.text() if callable(self.text) else self.text
        if not text:
            return
        x = self.widget.winfo_rootx() + 12
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.attributes("-topmost", True)   # or it opens behind Trade Watch, which can be always on top
        self.tip.wm_geometry(f"+{x}+{y}")
        pal = PALETTES[current_mode()]
        tk.Label(self.tip, text=text, justify="left", background=pal["tip_bg"], foreground=pal["fg"],
                 relief="solid",
                 borderwidth=1, wraplength=help_wrap(text, self.wrap), padx=6, pady=4).pack()
        if help_wrap(text, self.wrap) != self.wrap:
            self.fit(x, y)

    def fit(self, x, y):
        """Moves a big tip so all of it is on the screen. Next to the mouse if it has to go up: under the mouse it would close."""
        try:
            self.tip.update_idletasks()
            w, h, left = self.tip.winfo_reqwidth(), self.tip.winfo_reqheight(), self.widget.winfo_rootx()
            sx, sy, sw, sh = work_area(x, y, self.widget)
            if y + h > sy + sh:
                y = max(sy, sy + sh - h)
                x = left - w - 4 if left - w - 4 >= sx else left + self.widget.winfo_width() + 4
            else:
                x = max(sx, min(x, sx + sw - w))
            self.tip.wm_geometry(f"+{x}+{y}")
        except (TypeError, ValueError, tk.TclError):
            pass

    def hide(self, _e=None):
        if self.due:
            self.win.after_cancel(self.due)
            self.due = None
        if self.tip:
            self.tip.destroy()
            self.tip = None


_help_win = None


def show_help(anchor, text, title="Help", middle=False):
    """Help text in a small window that stays open (one at a time), under what it's about or (middle) in the
    middle of its window. Esc or Close shuts it."""
    global _help_win
    try:
        if _help_win is not None:
            _help_win.destroy()
    except tk.TclError:
        pass
    win = _help_win = tk.Toplevel(anchor)
    win.title(title)
    if anchor.winfo_toplevel().attributes("-topmost"):   # opened from Trade Watch: don't end up behind it
        win.attributes("-topmost", True)
    win.resizable(False, False)
    body = ttk.Frame(win, padding=14)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text=text, justify="left", wraplength=help_wrap(text, 520)).pack(anchor="w")
    ttk.Button(body, text="Close", command=win.destroy).pack(anchor="e", pady=(12, 0))
    win.bind("<Escape>", lambda e: win.destroy())
    style_plain(win, PALETTES[current_mode()])
    if middle:
        show_window(win)
    else:
        show_window(win, anchor.winfo_rootx() + 10, anchor.winfo_rooty() + anchor.winfo_height() + 6)
    return win


def read_patch_notes():
    """CHANGELOG.md - packed into the exe (PyInstaller), or next to the script."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(base, "CHANGELOG.md"), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def show_patch_notes(anchor):
    """The changelog in a scrollable window: '## 2.22 (date)' as headings, '**bold:**' kept bold."""
    p = PALETTES[current_mode()]
    win = tk.Toplevel(anchor)
    win.title(f"Reliquary {core.__version__} - what's new")
    win.geometry("640x520")
    body = ttk.Frame(win, padding=10)
    body.pack(fill="both", expand=True)
    text = tk.Text(body, wrap="word", relief="flat", padx=10, pady=8, cursor="arrow", font=ui_font(10))
    sb = ttk.Scrollbar(body, orient="vertical", command=text.yview)
    text.configure(yscrollcommand=sb.set)
    ttk.Button(body, text="Close", command=win.destroy).pack(side="bottom", anchor="e", pady=(8, 0))
    sb.pack(side="right", fill="y")
    text.pack(side="left", fill="both", expand=True)
    text.tag_configure("h", font=ui_font(12, "bold"), spacing1=10, spacing3=4)
    text.tag_configure("b", font=ui_font(10, "bold"))
    text.tag_configure("item", lmargin1=8, lmargin2=22, spacing1=2)
    notes = read_patch_notes()
    if not notes:
        text.insert("end", "Can't find the patch notes. CHANGELOG.md should be next to Reliquary.")
    # '## version' headings and '- ' items; an item's wrapped lines (indented) are joined back on
    blocks, started = [], False
    for line in notes.splitlines():
        if line.startswith("## "):
            started = True
            blocks.append(("h", line[3:].strip()))
        elif started and line.startswith("- "):
            blocks.append(("item", line[2:].strip()))
        elif started and line.startswith("  ") and blocks and blocks[-1][0] == "item":
            blocks[-1] = ("item", blocks[-1][1] + " " + line.strip())
        elif started and line.strip():
            blocks.append(("", line.strip()))
    for kind, line in blocks:
        if kind == "h":
            text.insert("end", line + "\n", "h")
            continue
        if kind == "item":
            line = "•  " + line
        for k, piece in enumerate(line.split("**")):     # odd pieces were **bold**
            text.insert("end", piece, tuple(t for t in ("b" if k % 2 else "", kind) if t))
        text.insert("end", "\n", kind or ())
    text.configure(state="disabled")
    win.text = text
    win.bind("<Escape>", lambda e: win.destroy())
    style_plain(win, p)
    show_window(win)
    return win


class HelpChip(ttk.Label):
    """A small 'ⓘ': hover for the help text, click to keep it open."""

    def __init__(self, parent, text, label="Help"):
        super().__init__(parent, text="ⓘ", style="HelpChip.TLabel", cursor="hand2")
        self._hover = Tooltip(self, "")
        self.set(text)
        self.bind("<Button-1>", lambda e: show_help(self, self.help_text))

    def set(self, text):
        self.help_text = text
        self._hover.text = text + "\n\n(Click to keep this open.)"

    def pack(self, *a, **k):
        super().pack(*a, **{"padx": 6, **k})  # a little room next to the controls it explains


help_icon = HelpChip


class FilterBar(ttk.Frame):
    """The row above a list: its filters side by side, going on to a second line when the window is too narrow
    for one, and the page's ⓘ at the right end. Each filter is a box() with whatever it needs inside."""
    GAP = 12

    def __init__(self, parent, help_text=""):
        super().__init__(parent, height=30)
        self.items = []                              # the boxes on show, in order
        self.help = help_icon(self, help_text) if help_text else ttk.Frame(self, width=1, height=1)
        self.help.place(relx=1.0, x=0, y=2, anchor="ne")
        self.bind("<Configure>", lambda e: self.flow())

    def box(self, show=True):
        f = ttk.Frame(self)
        f.bind("<Configure>", lambda e: self.flow())     # its real size is known (or changed)
        if show:
            self.items.append(f)
        return f

    def rule(self):
        """A thin line between two groups of filters."""
        ttk.Frame(self.box(), width=1, height=16, style="Rule.TFrame").pack()

    def show(self, boxes):
        """Exactly these boxes, in this order."""
        for b in self.items:
            if b not in boxes:
                b.place_forget()
        self.items = list(boxes)
        self.flow()

    def flow(self):
        room = (self.winfo_width() or 0) - (self.help.winfo_reqwidth() or 0) - 4
        lines, x = [[]], 0
        for b in self.items:
            w = b.winfo_reqwidth() or 0
            if x and room > 0 and x + w > room:
                lines.append([])
                x = 0
            lines[-1].append((b, x))
            x += w + self.GAP
        y = 0
        for line in lines:
            tall = max([28] + [b.winfo_reqheight() or 0 for b, _x in line])
            for b, x in line:
                b.place(x=x, y=y + (tall - (b.winfo_reqheight() or 0)) // 2)
            y += tall + 4
        if self.cget("height") != y - 4:
            self.configure(height=y - 4)


# ---------------------------------------------------------------- hosting in VRC (Vaulted Relic Community)

class VrcHostDialog(tk.Toplevel):
    """Right-click a relic > Host in VRC…: build RelicBot host lines, copy them for VRC's #recruitment."""

    KINDS = ["Selected relics", "Traces farm"]

    def __init__(self, app, relics):
        super().__init__(app)
        self.app, self.relics = app, list(relics)
        self.title("Host in VRC")
        self.resizable(False, False)
        self.transient(app)
        last = {**dict(method=core.VRC_METHODS[0], refinement=core.VRC_REFINEMENTS[0], squad=1, sp=False, rj=False),
                **(app.cfg.get("vrc") or {})}
        self.v_method = tk.StringVar(value=last["method"])
        self.v_ref = tk.StringVar(value=last["refinement"])
        self.v_squad = tk.StringVar(value=f"{last['squad']}/4")
        self.v_sp, self.v_rj = tk.BooleanVar(value=last["sp"]), tk.BooleanVar(value=last["rj"])
        self.v_kind = tk.StringVar(value=self.KINDS[0] if self.relics else self.KINDS[1])
        first = self.relics[0].split()[0] if self.relics else ""
        self.v_era = tk.StringVar(value=first if first in core.VRC_ERAS else last.get("era", "Lith"))
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both")
        names = ", ".join(self.relics) if len(self.relics) <= 4 else f"{len(self.relics)} relics"
        ttk.Label(body, text="Host in Vaulted Relic Community", font=ui_font(10, "bold")) \
            .grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(body, text="Host").grid(row=1, column=0, sticky="w", pady=(8, 0))
        kinds = self.KINDS if self.relics else self.KINDS[1:]
        ttk.Combobox(body, textvariable=self.v_kind, values=kinds, state="readonly", width=14) \
            .grid(row=1, column=1, sticky="w", padx=6, pady=(8, 0))
        if not self.relics:                          # opened from the button with nothing selected
            names = "To host relics, pick them in the list first\n(Ctrl+click for more than one), or right-click one"
        self.lbl_relics = ttk.Label(body, text=names, style="Muted.TLabel", justify="left")
        self.lbl_relics.grid(row=1, column=2, columnspan=2, sticky="w", padx=(12, 0), pady=(8, 0))
        self.boxes = {}
        for r, (key, label, var, values) in enumerate([
                ("era", "Era", self.v_era, core.VRC_ERAS),
                ("method", "Method", self.v_method, core.VRC_METHODS),
                ("ref", "Refinement", self.v_ref, core.VRC_REFINEMENTS),
                ("squad", "Squad", self.v_squad, ["1/4", "2/4", "3/4"])], start=2):
            ttk.Label(body, text=label).grid(row=r, column=0, sticky="w", pady=(8, 0))
            self.boxes[key] = ttk.Combobox(body, textvariable=var, values=values, state="readonly", width=14)
            self.boxes[key].grid(row=r, column=1, sticky="w", padx=6, pady=(8, 0))
        ttk.Checkbutton(body, text="Steel Path", variable=self.v_sp).grid(row=2, column=2, sticky="w", padx=(12, 0))
        ttk.Checkbutton(body, text="Railjack", variable=self.v_rj).grid(row=3, column=2, sticky="w", padx=(12, 0))
        ttk.Label(body, style="Muted.TLabel", text="Bot's default = how RelicBot usually runs that relic (or your own RELIC DEFAULTS). 1/4 = just "
                                                   "you. For a traces farm you only need the era.",
                  wraplength=380, justify="left").grid(row=6, column=0, columnspan=4, sticky="w", pady=(8, 0))
        self.lbl_preview = ttk.Label(body, text="", font=(MONO_FONT, 10), justify="left")
        self.lbl_preview.grid(row=7, column=0, columnspan=4, sticky="w", pady=(10, 0))
        b = ttk.Frame(self, padding=(12, 0, 12, 12))
        b.pack(fill="x")
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(b, text="Copy", style="Accent.TButton", command=self.copy).pack(side="right", padx=6)
        for v in (self.v_method, self.v_ref, self.v_squad, self.v_sp, self.v_rj, self.v_kind, self.v_era):
            v.trace_add("write", lambda *_: self._preview())
        self._preview()
        self.bind("<Return>", lambda e: self.copy())
        self.bind("<Escape>", lambda e: self.destroy())
        style_plain(self, PALETTES[current_mode()])
        show_window(self)

    def traces(self):
        return self.v_kind.get() == self.KINDS[1]

    def lines(self):
        squad = int(self.v_squad.get()[0])
        if self.traces():
            return [core.vrc_traces_line(self.v_era.get(), squad, self.v_sp.get(), self.v_rj.get())]
        return core.vrc_host_lines(self.relics, self.v_method.get(), self.v_ref.get(), squad,
                                   self.v_sp.get(), self.v_rj.get())

    def _preview(self):
        traces = self.traces()                      # a traces farm: just the era - relic choices greyed out
        self.boxes["era"].config(state="readonly" if traces else "disabled")
        for key in ("method", "ref"):
            self.boxes[key].config(state="disabled" if traces else "readonly")
        lines = self.lines()
        self.lbl_preview.config(text=core.vrc_host_message(lines[:6]) +
                                (f"\n… {len(lines) - 6} more" if len(lines) > 6 else ""))

    def copy(self):
        self.app.cfg["vrc"] = dict(method=self.v_method.get(), refinement=self.v_ref.get(), era=self.v_era.get(),
                                   squad=int(self.v_squad.get()[0]), sp=self.v_sp.get(), rj=self.v_rj.get())
        self.app.save_cfg()
        lines = self.lines()
        self.app._copy(core.vrc_host_message(lines), "the VRC host" + ("s" if len(lines) > 1 else ""))
        self.app.v_status.set(f"Copied {len(lines)} VRC host{'s' if len(lines) > 1 else ''}. Paste it in VRC's #recruitment, one message hosts them "
                              "all.")
        self.destroy()


# ---------------------------------------------------------------- update popup

class RivenPictureDialog(tk.Toplevel):
    """Rivens > Picture…: your rivens' cards as one picture, with grades and prices, to post where you sell them. d, Dec 24: "I wanted
    this to show the actual riven cards you made"."""

    def __init__(self, app, rivens, note):
        super().__init__(app)
        self.app, self.rivens = app, rivens[:core.RIVEN_PICTURE_MAX]
        self.closed, self.turn, self.drawn, self.img, self._later = False, 0, False, None, None
        self.kept = {}                                   # drawn frames, for when the title or Prices change
        self.dir = tempfile.mkdtemp(prefix="reliquary_")
        self.title("Rivens as a picture")
        self.resizable(False, False)
        self.transient(app)
        who = core.load_settings().get("wfm_user", "").strip()
        self.v_title = tk.StringVar(value="WTS rivens" + (f" - {core.whisper_to(who)}" if who else ""))
        self.v_prices = tk.BooleanVar(value=True)
        top = ttk.Frame(self, padding=(12, 12, 12, 8))
        top.pack(fill="x")
        ttk.Label(top, text="Title").pack(side="left")
        ttk.Entry(top, textvariable=self.v_title, width=44).pack(side="left", padx=6)
        c = ttk.Checkbutton(top, text="Prices", variable=self.v_prices)
        c.pack(side="left", padx=(6, 0))
        Tooltip(c, "What you're asking on warframe.market. Rivens you haven't listed don't show a price")
        ttk.Label(self, text=note, style="Muted.TLabel", padding=(12, 0)).pack(anchor="w")
        mid = ttk.Frame(self, padding=(12, 8))
        mid.pack()
        self.wide, high = min(max(self.winfo_screenwidth() - 160, 770), 1140), min(max(self.winfo_screenheight() - 340, 480), 740)
        self.cv = tk.Canvas(mid, width=self.wide, height=high, highlightthickness=0, borderwidth=0,
                            bg=PALETTES[current_mode()]["bg"])
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.cv.yview)
        self.cv.configure(yscrollcommand=sb.set)
        self.cv.pack(side="left")
        sb.pack(side="left", fill="y")
        b = ttk.Frame(self, padding=(12, 0, 12, 12))
        b.pack(fill="x")
        self.lbl = ttk.Label(b, text="", style="Muted.TLabel")
        self.lbl.pack(side="left")
        self.b_copy = ttk.Button(b, text="Copy picture", style="Accent.TButton", command=self.copy)
        self.b_copy.pack(side="right")
        self.b_save = ttk.Button(b, text="Save…", command=self.save)
        self.b_save.pack(side="right", padx=6)
        t = ttk.Button(b, text="Copy as text", command=self.copy_text)
        t.pack(side="right")
        Tooltip(t, "The same rivens as text, for places you can't post pictures")
        self.v_title.trace_add("write", lambda *_: self.changed())
        self.v_prices.trace_add("write", lambda *_: self.changed())
        self.bind("<Escape>", lambda e: self.destroy())
        self.bind("<MouseWheel>", lambda e: self.cv.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        style_plain(self, PALETTES[current_mode()])
        show_window(self)
        self.draw()

    def _file(self, name="rivens.png"):
        return os.path.join(self.dir, name)

    def _busy(self, text):
        self.lbl.config(text=text)
        for b in (self.b_copy, self.b_save):
            b.config(state="normal" if self.drawn else "disabled")

    def _work(self, what, job):
        """Run job() off the window's thread; done() gets what came of it."""
        turn = self.turn

        def run():
            try:
                job()
                error = None
            except Exception as e:  # noqa: BLE001 - shown in the dialog
                logger.warning("riven picture (%s): %s", what, e)
                error = str(e)
            self.app.q.put(("riven_picture", self, what, turn, error))
        threading.Thread(target=run, daemon=True).start()

    def changed(self):
        """Title or prices changed: draw again once you stop typing."""
        self.turn += 1
        self.drawn = False
        self._busy("Drawing…")
        if self._later:
            self.after_cancel(self._later)
        self._later = self.after(500, self.draw)

    def draw(self):
        self._later = None
        self.turn += 1
        self.drawn = False
        self._busy("Drawing…")
        title, prices, n = self.v_title.get(), self.v_prices.get(), self.turn
        big, small = self._file(f"{n}.png"), self._file(f"{n}s.png")      # its own files: an older drawing may still run
        letter = lru_cache(maxsize=None)(lambda c, size, bold: text_width(self.app, c, card_font(size, bold)))
        cards = core.riven_picture_cards(self.rivens, prices)
        plan, words = reliquary_cards.picture(cards, lambda text, size, bold: sum(letter(c, size, bold) for c in text), title,
                                              "Stats at rank 8. The letter is how good that stat rolled, S is best and F is worst.")

        def job():
            mark = next((c["art"] for c in cards if not c["scene"]), "")
            pixels = lru_cache(maxsize=None)(lambda scene, size: core.card_art(scene or mark, size))
            core.save_picture(reliquary_cards.picture_sheet(plan, pixels, self.kept).bmp(), words, big, small, self.wide)
        self._work("draw", job)

    def done(self, what, turn, error):
        if self.closed or turn != self.turn:         # shut, or changed since
            return
        if what == "copy":
            self._busy(f"Couldn't copy it: {error}" if error else "Copied. Paste it with Ctrl+V.")
            return
        if error:
            self._busy(f"Couldn't draw it: {error}")
            return
        self.drawn = True
        self._busy("")
        self.img = tk.PhotoImage(master=self, file=self._file(f"{turn}s.png"))
        self.cv.delete("all")
        self.cv.create_image(self.wide // 2, 0, image=self.img, anchor="n")
        self.cv.configure(scrollregion=(0, 0, self.wide, self.img.height() or 0))
        self.cv.yview_moveto(0)

    def copy(self):
        if self.drawn:
            path = self._file(f"{self.turn}.png")
            self.lbl.config(text="Copying…")
            self._work("copy", lambda: core.copy_picture(path))

    def save(self):
        if not self.drawn:
            return
        drawn = self._file(f"{self.turn}.png")
        path = filedialog.asksaveasfilename(parent=self, defaultextension=".png", filetypes=[("Picture", "*.png")],
                                            initialfile="rivens.png")
        if not path:
            return
        try:
            shutil.copyfile(drawn, path)
        except OSError as e:
            self.lbl.config(text=f"Couldn't save it: {e}")
            return
        self.lbl.config(text=f"Saved {os.path.basename(path)}")

    def copy_text(self):
        self.app._copy(core.rivens_as_text(self.rivens, self.v_prices.get()), "the rivens as text")
        self.lbl.config(text="Copied as text. Paste it with Ctrl+V.")

    def destroy(self):
        self.closed = True
        shutil.rmtree(self.dir, ignore_errors=True)
        super().destroy()


class UpdateDialog(tk.Toplevel):
    """'Version X is available': what's new, then Update now (downloads and restarts), Later, or Skip."""

    def __init__(self, app, info):
        if app.update_dlg is not None:
            try:
                app.update_dlg.lift()
                return
            except tk.TclError:
                pass
        super().__init__(app)
        app.update_dlg = self
        self.app, self.info = app, info
        self.title("Reliquary update")
        self.resizable(False, False)
        self.transient(app)
        self.protocol("WM_DELETE_WINDOW", self.later)
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"Reliquary {info['version']} is out", font=ui_font(12, "bold")).pack(anchor="w")
        ttk.Label(body, text=f"You have {core.__version__}.", style="Muted.TLabel").pack(anchor="w", pady=(2, 8))
        notes = re.sub(r"\*\*(.+?)\*\*", r"\1", info.get("notes") or "").strip()
        if notes:
            ttk.Label(body, text="What's new", font=ui_font(10, "bold")).pack(anchor="w")
            self.text = tk.Text(body, width=64, height=min(12, max(4, notes.count("\n") + 2)), wrap="word",
                                relief="flat", padx=8, pady=6, font=ui_font(10))
            self.text.insert("1.0", notes.replace("\n  ", " "))
            self.text.configure(state="disabled")
            self.text.pack(fill="both", expand=True, pady=(4, 0))
        self.lbl_status = ttk.Label(body, text="", style="Muted.TLabel")
        self.lbl_status.pack(anchor="w", pady=(8, 0))
        self.bar = ttk.Frame(self, padding=(14, 0, 14, 14))
        self.bar.pack(fill="x")
        self.self_update = core.can_self_update() and bool(info.get("exe_url"))
        self.b_update = ttk.Button(self.bar, text="Update now" if self.self_update else "Open download page",
                                   style="Accent.TButton", command=self.update_now)
        self.b_update.pack(side="right")
        ttk.Button(self.bar, text="Later", command=self.later).pack(side="right", padx=6)
        ttk.Button(self.bar, text="Skip this version", command=self.skip).pack(side="left")
        style_plain(self, PALETTES[current_mode()])
        show_window(self)

    def close(self):
        self.app.update_dlg = None
        self.destroy()

    def later(self):
        self.close()

    def skip(self):
        self.app.cfg["skip_version"] = self.info["version"]
        self.app.save_cfg()
        self.app.v_status.set(f"Skipping {self.info['version']}. It'll ask again for the next one.")
        self.close()

    def update_now(self):
        if not self.self_update:                     # running from source: get it from the release page
            webbrowser.open(self.info["url"])
            return self.close()
        self.b_update.config(state="disabled")
        self.lbl_status.config(text="Downloading…")
        self.app._download_update(self.info)

    def progress(self, done, total):
        pct = f" ({done * 100 // total}%)" if total else ""
        self.lbl_status.config(text=f"Downloading… {done / 1e6:.1f} MB{pct}")

    def failed(self, why):
        self.lbl_status.config(text=f"Update failed: {why}")
        self.b_update.config(state="normal", text="Open download page")
        self.self_update = False


class MyRollsDialog(tk.Toplevel):
    """Rivens: the good rolls you added for a weapon, and a form to add or change one. Each counts as the rating you give it."""
    NONE, ANY_NEG, ANY_POS = "None", "Any negative", "Anything"

    def __init__(self, app, r):
        """r: the riven you came from, a row of rivens_you_have. Its roll is filled in, unless it's one of yours already."""
        super().__init__(app)
        self.app, self.weapon, self.at = app, r["weapon"], None
        self.title("Your good rolls")
        self.resizable(False, False)
        self.transient(app)
        self.bind("<Escape>", lambda e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=f"Your good rolls for {self.weapon}", font=ui_font(12, "bold")).pack(anchor="w")
        ttk.Label(body, text="Rivens with one of these get the rating you pick, no matter what the sheet says. They're saved on this PC, and "
                             "updating the sheet doesn't touch them.", style="Muted.TLabel", justify="left", wraplength=640).pack(anchor="w", pady=(4, 8))
        self.box = ttk.Frame(body)
        self.box.pack(fill="x")
        self.lbl_form = ttk.Label(body, font=ui_font(10, "bold"))
        self.lbl_form.pack(anchor="w", pady=(10, 4))
        stats = sorted({*core.riven_stat_names(r["type"]), *(x["stat"] for x in r["pos"] + r["neg"])})
        form = ttk.Frame(body)
        form.pack(anchor="w")
        self.v_pos, self.v_neg = [tk.StringVar() for _ in range(3)], [tk.StringVar() for _ in range(4)]
        self.v_rank, self.v_note = tk.StringVar(), tk.StringVar()
        for row, (text, group, first) in enumerate((("Positives", self.v_pos, []), ("Harmless negatives", self.v_neg, [self.NONE, self.ANY_NEG]))):
            ttk.Label(form, text=text).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)
            for k, v in enumerate(group):
                values = (first if row else [self.NONE, self.ANY_POS] if k == 2 else []) + stats
                ttk.Combobox(form, textvariable=v, values=values, state="readonly", width=17).grid(row=row, column=k + 1, padx=(0, 6), pady=3)
        ttk.Label(form, text="Counts as").grid(row=2, column=0, sticky="w", pady=3)
        ttk.Combobox(form, textvariable=self.v_rank, values=core.RIVEN_MY_RANKS, state="readonly", width=17).grid(row=2, column=1, padx=(0, 6), pady=3)
        ttk.Label(form, text="Note").grid(row=3, column=0, sticky="w", pady=3)
        ttk.Entry(form, textvariable=self.v_note).grid(row=3, column=1, columnspan=4, sticky="ew", padx=(0, 6), pady=3)
        self.lbl_say = ttk.Label(body, style="Muted.TLabel", justify="left", wraplength=640)
        self.lbl_say.pack(anchor="w", pady=(6, 0))
        bar = ttk.Frame(self, padding=(14, 0, 14, 14))
        bar.pack(fill="x")
        self.b_save = ttk.Button(bar, style="Accent.TButton", command=self.save)
        self.b_save.pack(side="left")
        self.b_new = ttk.Button(bar, text="Add another instead", command=lambda: self.fill(None))
        ttk.Button(bar, text="Close", command=self.close).pack(side="right")
        self.list()
        here = {"pos": [x["stat"] for x in r["pos"]][:3], "neg": [x["stat"] for x in r["neg"]], "rank": "Top", "note": ""}
        mine = next((i for i, x in enumerate(self.rolls) if set(x["pos"]) == set(here["pos"])), None)
        self.fill(mine, here if mine is None else None)
        if mine is None:
            self.lbl_say.config(text=f"Filled in from your {r['name']}. Change whatever you want.")
        show_window(self)

    def list(self):
        """The rolls you have for this weapon."""
        self.rolls = core.my_rolls(self.weapon, {"mine": core.load_my_rolls()})
        for w in self.box.winfo_children():
            w.destroy()
        for i, x in enumerate(self.rolls):
            f = ttk.Frame(self.box)
            f.pack(fill="x", pady=1)
            ttk.Button(f, text="Remove", command=lambda i=i: self.remove(i)).pack(side="right")
            ttk.Button(f, text="Change", command=lambda i=i: self.fill(i)).pack(side="right", padx=6)
            ttk.Label(f, text=x["rank"], font=ui_font(10, "bold"), width=8).pack(side="left")
            neg = "any negative" if "Anything" in x["neg"] else " / ".join(f"-{n}" for n in x["neg"])
            ttk.Label(f, text=" + ".join(x["pos"]) + (f"   ({neg})" if neg else ""), wraplength=420, justify="left").pack(side="left")
        style_plain(self, PALETTES[current_mode()])

    def fill(self, i, roll=None):
        """The form: roll i to change, or a new one (as `roll`, or empty)."""
        self.at = i
        x = self.rolls[i] if i is not None else roll or {"pos": [], "neg": [], "rank": "Top", "note": ""}
        for k, v in enumerate(self.v_pos):
            v.set(x["pos"][k] if k < len(x["pos"]) else self.NONE if k == 2 else "")
        for k, v in enumerate(self.v_neg):
            n = x["neg"][k] if k < len(x["neg"]) else self.NONE
            v.set(self.ANY_NEG if n == "Anything" else n)
        self.v_rank.set(x["rank"])
        self.v_note.set(x["note"])
        self.lbl_form.config(text="Add a roll" if i is None else "Change this roll")
        self.b_save.config(text="Add this roll" if i is None else "Save the change")
        self.lbl_say.config(text="")
        if i is None:
            self.b_new.pack_forget()
        else:
            self.b_new.pack(side="left", padx=(6, 0))

    def save(self):
        pos = [v.get() for v in self.v_pos if v.get() not in ("", self.NONE)]
        neg = list(dict.fromkeys(v.get() for v in self.v_neg if v.get() not in ("", self.NONE)))
        if not all(v.get() for v in self.v_pos[:2]) or len(set(pos)) < len(pos):
            self.lbl_say.config(text="Pick 2 or 3 different positives.")
            return
        if self.ANY_NEG in neg:
            neg = ["Anything"]
        if set(pos) & set(neg) - {"Anything"}:
            self.lbl_say.config(text=f"{(set(pos) & set(neg)).pop()} can't be a positive and a harmless negative at the same time.")
            return
        new = {"pos": pos, "neg": neg, "rank": self.v_rank.get(), "note": self.v_note.get().strip()}
        same = next((i for i, x in enumerate(self.rolls) if set(x["pos"]) == set(pos) and i != self.at), None)
        if same is not None:
            self.lbl_say.config(text="You already have a roll with these positives. Press Change next to it.")
            return
        at = len(self.rolls) if self.at is None else self.at
        if self.keep(self.rolls[:at] + [new] + self.rolls[at + 1:]):
            self.fill(None)
            self.lbl_say.config(text="Saved. Your rivens use it now.")

    def remove(self, i):
        """It goes into the form too, so a wrong click is easy to undo."""
        x = self.rolls[i]
        if self.keep(self.rolls[:i] + self.rolls[i + 1:]):
            self.fill(None, x)
            self.lbl_say.config(text="Removed. Press Add this roll to put it back.")

    def keep(self, rolls):
        try:
            core.save_my_rolls(self.weapon, rolls)
        except OSError as e:
            logger.warning("your riven rolls: %s", e)
            self.lbl_say.config(text=f"Not saved: {e}")
            return False
        self.list()
        self.app.my_rolls_changed()
        return True

    def close(self):
        self.app.rolls_dlg = None
        self.destroy()


class CheckedPane(RivenPane):
    """RivenPane in CheckRivenDialog: always there, beside the form."""

    def place_it(self, w=None, h=None):
        self.closed = False
        super().place_it(w, h)
        self.x.place_forget()


class PriceChangeDialog(tk.Toplevel):
    """Listings > Change prices: every old and new price, and the one button that sends them to warframe.market."""
    COLS = [("name", "Item", 250, "w", False), ("was", "Now", 60, "center", True), ("price", "New", 60, "center", True),
            ("low", "Cheapest", 74, "center", True), ("usual", "Usual", 64, "center", True)]

    def __init__(self, app, rows, mins):
        """rows: core.compare_listings'. mins: how old the other sellers' prices are."""
        super().__init__(app)
        self.app, self.busy, self.closed, self.note = app, False, False, None
        self.rows = {core.listing_key(r["slug"], r["of"]): r for r in rows}
        self.left = [{"slug": r["slug"], "of": r["of"], "was": r["price"], "price": r["new"]} for r in rows]       # what's still to send
        self.title("Change prices")
        self.transient(app)
        self.bind("<Escape>", lambda e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Change your prices on warframe.market", font=ui_font(12, "bold")).pack(anchor="w")
        self.lbl_say = ttk.Label(body, justify="left", wraplength=540)
        self.lbl_say.pack(anchor="w", pady=(6, 8))
        self.tree = app._tree(body, self.COLS, rows=min(14, max(4, len(rows))), sortable=False, copyable=False)
        money = lambda n: "" if n is None else f"{plat_text(n)}p"
        for key, r in self.rows.items():
            self.tree.insert("", "end", iid=key, tags=("odd",) if r["why"] else (), values=(
                " ".join(x for x in (r["name"], Listings.of_text(r["of"])) if x), money(r["price"]), money(r["new"]), money(r["low"]), money(r["usual"])))
        app.listings.colors(self.tree)
        self.old = mins is not None and mins >= Listings.OLD_MINS and f"The other sellers' prices are from {ago(mins)}. Press Check prices first if you want new ones."
        bar = ttk.Frame(self, padding=(14, 0, 14, 12))
        bar.pack(fill="x")
        self.b_go = ttk.Button(bar, style="Accent.TButton", command=self.go)
        self.b_go.pack(side="left")
        self.lbl_who = ttk.Label(bar, style="Muted.TLabel")
        self.lbl_who.pack(side="left", padx=(12, 0))
        ttk.Button(bar, text="Close", command=self.close).pack(side="right")
        self.show()
        style_plain(self, PALETTES[current_mode()])
        show_window(self, app.winfo_rootx() + max(0, (app.winfo_width() - 580) // 2), app.winfo_rooty() + max(0, (app.winfo_height() - 420) // 3))

    def show(self):
        """What the button does now, and what to know before you press it."""
        p, n, account = PALETTES[current_mode()], len(self.left), self.app.market
        odd = sum(1 for r in self.rows.values() if r["why"])
        text, color = self.note or (self.old, "orange") if self.note or self.old else \
            (f"{'One of these is' if odd == 1 else f'{odd} of these are'} far off what it usually goes for (orange).", "orange") if odd else \
            ("Nothing changes there until you press the button.", "fg")
        self.lbl_say.config(text=text, foreground=p[color])
        self.lbl_who.config(text=f"Signed in as {account.name}" if account else "Not signed in")
        self.b_go.config(text="Sign in…" if account is None else f"Change {n} price{'' if n == 1 else 's'}" if n else "Done",
                         state="disabled" if self.busy or not n else "normal")

    def go(self):
        """The button: send what's left, once per press."""
        account, app = self.app.market, self.app
        if self.busy or not self.left:
            return
        if account is None:
            SignInDialog(self, app, lambda: self.closed or self.show(), "To change your prices.")
            return
        if not app._data:                                # (the item list is still loading)
            return
        self.busy, self.note = True, ("Sending them to warframe.market…", "muted")
        self.show()
        platform, changes, catalogue = app.cfg["platform"], list(self.left), app._data["catalogue"]
        items = {it["slug"]: it for it in catalogue}

        def do():
            with app.listing_lock:
                got = core.market_change_prices(account, changes, items, platform, lambda d, n: app.q.put(("price_changes", self, d, n)))
                try:                                     # what's really up there now, for Listings and the marks on your items
                    if got["done"] and app.is_me(account):
                        core.market_note_orders(core.market_orders(account, platform), core.load_settings().get("wfm_user", "").strip(), platform, catalogue)
                except core.MarketError as e:
                    logger.info("listings after the price change: %s", e.kind)
                return got
        app.market_work(do, self.done)

    def sent(self, done, total):
        if self.busy and not self.closed:
            self.note = f"Sending them to warframe.market… {done} of {total}", "muted"
            self.show()

    def done(self, got, problem):
        """got: core.market_change_prices'."""
        got = got or {"done": [], "left": [], "problem": problem}
        self.busy, problem = False, got["problem"]
        name = lambda c: " ".join(x for x in (self.rows[core.listing_key(c["slug"], c["of"])]["name"], Listings.of_text(c["of"])) if x)
        settled = [*got["done"], *(c for c, _why in got["left"])]
        self.left = [c for c in self.left if c not in settled]
        n = len(got["done"])
        text = f"Changed {n} price{'' if n == 1 else 's'}." if n or not problem else ""
        text += "".join(f"\nLeft {name(c)} alone: {why.rstrip('.')}." for c, why in got["left"])
        if problem:
            text = f"{text}\n{problem}".strip()
            if problem.kind == "login":                  # it needs your password again
                self.app.set_market(None)
                self.app.market_work(core.market_forget, lambda *_: None)
        self.note = text, "red" if problem else "orange" if got["left"] else "green"
        self.app.listings_changed()
        if self.closed:
            self.app.v_status.set(text.replace("\n", " "))
            return
        for c in got["done"]:
            self.tree.item(core.listing_key(c["slug"], c["of"]), tags=("good",))
        self.show()

    def close(self):
        self.closed = True                               # (what's being sent goes on, and the status line says how it went)
        self.destroy()


class CheckRivenDialog(tk.Toplevel):
    """Rivens: type in a riven you don't have, for its grades, its rating and what ones like it went for (core.check_riven)."""
    NONE = "None"

    def __init__(self, app):
        super().__init__(app)
        self.app, self.job, self.kind, self.filling = app, None, "", False
        self.reader, self.reading, self.after_read = None, False, None          # reads a picture of a riven, started for the first one
        self.title("Check a riven")
        self.transient(app)
        self.bind("<Escape>", lambda e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.minsize(840, 600)
        page = ttk.Frame(self, width=880, height=680, padding=14)
        page.pack(fill="both", expand=True)
        page.pack_propagate(False)
        form = self.form = ttk.Frame(page)
        form.pack(side="left", fill="both", expand=True)
        ttk.Label(form, text="Check a riven", font=ui_font(12, "bold")).pack(anchor="w")
        self._line(form, "Someone's selling a riven? Type it in or use a picture of it to see its grades, if it's a good roll, and what ones like "
                         "it went for.").pack(fill="x", pady=(4, 8))
        bar = ttk.Frame(form)
        bar.pack(anchor="w")
        self.b_pics = []
        for text, do, tip in (("Paste a screenshot", self.paste, "Copy a screenshot of the riven first (Win+Shift+S, or a picture from Discord), then press this or "
                                                                 "Ctrl+V. The whole card has to be in it"),
                              ("Drag a box on screen", self.grab, "Hides Reliquary so you can drag a box around the riven, in game or anywhere else"),
                              ("Open a picture…", self.open_picture, "A screenshot you saved")):
            b = ttk.Button(bar, text=text, command=do)
            b.pack(side="left", padx=(0, 6))
            Tooltip(b, tip)
            self.b_pics.append(b)
        self.lbl_read = self._line(form, "")
        self.lbl_read.pack(fill="x", pady=(4, 6))
        grid = ttk.Frame(form)
        grid.pack(anchor="w")
        text = lambda row, what: ttk.Label(grid, text=what).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)
        self.v_weapon, self.v_said = tk.StringVar(), tk.StringVar()
        text(0, "Weapon")
        self.cb_weapon = ttk.Combobox(grid, textvariable=self.v_weapon, width=26)
        self.cb_weapon.grid(row=0, column=1, columnspan=2, sticky="w", pady=3)
        text(1, "All stats at once")
        self.e_said = ttk.Entry(grid, textvariable=self.v_said, width=34)
        self.e_said.grid(row=1, column=1, columnspan=2, sticky="w", pady=3)
        ttk.Label(grid, text="like  cd 100.1 ms 140 fr 87.7 -zoom 68", style="Muted.TLabel").grid(row=2, column=1, columnspan=2, sticky="w", pady=(0, 8))
        self.stats, self.cbs = [], []
        for k in range(4):
            text(3 + k, "Negative" if k == 3 else f"Positive {k + 1}")
            stat, number = tk.StringVar(value=self.NONE if k > 1 else ""), tk.StringVar()
            cb = ttk.Combobox(grid, textvariable=stat, state="readonly", width=24)
            cb.grid(row=3 + k, column=1, sticky="w", padx=(0, 6), pady=3)
            ttk.Entry(grid, textvariable=number, width=8).grid(row=3 + k, column=2, sticky="w", pady=3)
            self.stats.append((stat, number))
            self.cbs.append(cb)
        self.v_rank, self.v_rolls, self.v_asked = tk.StringVar(value="8"), tk.StringVar(), tk.StringVar()
        text(7, "Rank")
        ttk.Combobox(grid, textvariable=self.v_rank, values=[str(n) for n in range(core.RIVEN_MAX_RANK, -1, -1)], state="readonly", width=4).grid(
            row=7, column=1, sticky="w", pady=(10, 3))
        text(8, "Rerolls")
        ttk.Entry(grid, textvariable=self.v_rolls, width=7).grid(row=8, column=1, sticky="w", pady=3)
        text(9, "They want")
        box = ttk.Frame(grid)
        box.grid(row=9, column=1, sticky="w", pady=3)
        ttk.Entry(box, textvariable=self.v_asked, width=7).pack(side="left")
        ttk.Label(box, text="plat (if you know)", style="Muted.TLabel").pack(side="left", padx=(6, 0))
        self.lbl_say = self._line(form, "", font=ui_font(10), style="TLabel")
        self.lbl_say.pack(fill="x", pady=(14, 0))
        self.lbl_note = self._line(form, "")
        self.lbl_note.pack(fill="x", pady=(8, 0))
        bar = ttk.Frame(form)
        bar.pack(side="bottom", fill="x")
        ttk.Button(bar, text="Clear", command=self.clear).pack(side="left")
        self.pane = CheckedPane(page, app, form)
        self.pane.sheet = core.riven_rolls()
        self.v_weapon.trace_add("write", lambda *_: self._weapon_typed())
        self.v_said.trace_add("write", lambda *_: self._said_typed())
        for v in (*(v for pair in self.stats for v in pair), self.v_rank, self.v_rolls, self.v_asked):
            v.trace_add("write", lambda *_: self._later())
        self.bind("<Control-v>", self._pasted)
        self.set_kinds(app._riven_kinds)
        style_plain(self, PALETTES[current_mode()])
        self.pane.draw()
        show_window(self)
        self.cb_weapon.focus_set()

    @staticmethod
    def _line(parent, text, style="Muted.TLabel", **kw):
        """A text as wide as the form is beside the riven, so nothing moves when that shows up."""
        return ttk.Label(parent, text=text, style=style, justify="left", wraplength=420, **kw)

    def set_kinds(self, kinds):
        """kinds: core.load_riven_kinds' (it comes from warframe.market the first time)."""
        self.kinds = kinds
        self.cb_weapon.config(values=sorted(kinds))
        if not kinds:
            self.lbl_note.config(text="Getting the list of weapons…" if self.app._kinds_busy else "Couldn't get the list of weapons. Check your internet and open "
                                      "this again.")
        elif self.v_weapon.get():
            self._weapon_typed()
        else:
            self.check()

    def _weapon(self):
        """The weapon that's typed, by its whole name or a start only one has. None: not one yet."""
        said = " ".join(self.v_weapon.get().lower().split())
        names = {n.lower(): n for n in self.kinds}
        fits = [n for k, n in names.items() if k.startswith(said)] if len(said) > 2 else []
        return names.get(said) or (fits[0] if len(fits) == 1 else None)

    def _weapon_typed(self):
        said = self.v_weapon.get().strip().lower()
        weapon = self._weapon()
        exact = weapon and weapon.lower() == said
        self.cb_weapon.config(values=sorted(n for n in self.kinds if exact or said in n.lower()))
        kind = self.kinds.get(weapon, "")
        if kind != self.kind:
            self.kind = kind
            names = core.riven_stat_names(kind) if kind else []
            for k, ((stat, _n), cb) in enumerate(zip(self.stats, self.cbs)):
                cb.config(values=([self.NONE] if k > 1 else []) + names)
                if stat.get() not in (*names, self.NONE, ""):
                    stat.set(self.NONE if k > 1 else "")
            if self.v_said.get().strip():
                self._said_typed()
        self._later()

    def _said_typed(self):
        """All stats at once: into the boxes under it."""
        got = core.riven_said(self.v_said.get(), self.kind or "Rifle")
        if not got:
            return
        lost = [x for x in got if self._is_neg(*x)]
        good = [x for x in got if x not in lost][:3]
        for k, (stat, number) in enumerate(self.stats):
            x = (lost[:1] or [None])[0] if k == 3 else good[k] if k < len(good) else None
            stat.set(x[0] if x else self.NONE if k > 1 else "")
            number.set(f"{abs(x[1]):g}" if x else "")

    @staticmethod
    def _is_neg(stat, number):
        return number < 0 or stat in core.RIVEN_FACTIONS and number < 1

    def _later(self):
        if self.job:
            self.after_cancel(self.job)
        self.job = self.after(150, self.check)

    def check(self):
        """What's typed, as far as it's all there."""
        self.job = None
        weapon, whole = self._weapon(), lambda v: int(re.sub(r"\D", "", v.get()) or 0)
        pos, neg, open_ = [], [], []
        for k, (stat, number) in enumerate(self.stats):
            if stat.get() in ("", self.NONE):
                continue
            try:
                (neg if k == 3 else pos).append((stat.get(), abs(float(number.get().strip().lstrip("+-−x").rstrip("%").replace(",", ".")))))
            except ValueError:
                open_.append(stat.get())
        say, note, r = [], "", None
        if not self.kinds:
            return
        if not weapon:
            note = "Pick a weapon." if not self.v_weapon.get().strip() else "Which weapon? Pick one from the list."
        elif open_ or len(pos) < 2:
            note = f"Still need the number for {open_[0]}." if open_ else "Now the stats. Use the numbers the riven shows, and set the rank it's at."
        else:
            try:
                r = core.check_riven(weapon, self.kind, pos, neg, int(self.v_rank.get()), whole(self.v_rolls))
            except ValueError as e:
                note = str(e)
        if r:
            close = core.riven_close(weapon, self.kind, [s for s, _n in pos], [s for s, _n in neg])
            say = core.riven_says(r, close, whole(self.v_asked))
            note = "Close ones share 2 or more of its positives. See What sells for each of them. About 1 in 3 might not have sold." if close else ""
        self.lbl_say.config(text="\n".join(say))
        self.lbl_note.config(text=note)
        self.pane.show(r, core.riven_rolls())

    # ----- from a picture
    def _pasted(self, _e):
        """Ctrl+V: a picture, unless it's text (that goes in the box you're in)."""
        try:
            self.clipboard_get()
        except tk.TclError:
            self.paste()

    def paste(self):
        """The picture on the clipboard."""
        def lines(reader):
            fd, path = tempfile.mkstemp(".bmp", "riven")
            os.close(fd)
            try:
                core.paste_picture(path)
                return reader.read_picture(path, core.RIVEN_PASSES)
            finally:
                os.remove(path)
        self.read(lines)

    def open_picture(self):
        path = filedialog.askopenfilename(parent=self, title="A screenshot of a riven", filetypes=[("Pictures", "*.png *.jpg *.jpeg *.bmp *.gif")])
        if path:
            self.read(lambda reader: reader.read_picture(path, core.RIVEN_PASSES))

    def grab(self):
        """A part of the screen: everything of Reliquary's goes out of the way, you drag a box, and it comes back once that's read."""
        if self.reading:
            return
        reader = self.reader = self.reader or core.ScreenReader()

        def ready():                                     # (starting takes a second or two: that's while you drag)
            try:
                reader.read(0, 0, 10, 10, "2p")
            except Exception as e:  # noqa: BLE001 - the real look says what's wrong
                logger.info("riven picture: the reader isn't ready: %s", e)
        threading.Thread(target=ready, daemon=True, name="riven reader").start()
        back = self.app.out_of_the_way()
        self.withdraw()

        def show():
            back()
            self.deiconify()
            self.lift()

        def done(area):
            if area:                                     # (once the see-through layer is gone too)
                self.after(120, lambda: self.read(lambda r: r.read(*area, core.RIVEN_PASSES), show))
            else:
                show()
        self.after(300, lambda: AreaPicker(self.app, done, text="Drag a box around the riven, the whole card.      Esc = cancel"))

    def read(self, lines, then=None):
        """lines(reader) -> what's in the picture, on its own thread; then into the boxes (read_done)."""
        if self.reading:
            return
        self.reading, self.after_read = True, then
        reader, kinds = self.reader or core.ScreenReader(), self.kinds
        self.reader = reader
        for b in self.b_pics:
            b.config(state="disabled")
        self.lbl_read.config(text="Reading it…")

        def work():
            got, why = None, ""
            try:
                got = core.riven_in_picture(lines(reader), kinds)
            except (core.OcrError, RuntimeError) as e:
                why = str(e)
            except Exception:  # noqa: BLE001
                logger.exception("riven picture")
                why = "Something went wrong while reading that."
            self.app.q.put(("riven_read", self, got, why))
        threading.Thread(target=work, daemon=True, name="riven picture").start()

    def read_done(self, got, why):
        """What was in the picture (core.riven_in_picture's), or why there's nothing."""
        self.reading, then = False, self.after_read
        for b in self.b_pics:
            b.config(state="normal")
        if then:
            then()
        if not got:
            self.lbl_read.config(text=why or "Couldn't find a riven in that. Get the whole card in there, with all its stats.")
            return
        self.v_said.set("")
        self.v_weapon.set(got["weapon"])
        for k, (stat, number) in enumerate(self.stats):
            x = (got["neg"] or [None])[0] if k == 3 else got["pos"][k] if k < len(got["pos"]) else None
            stat.set(x[0] if x else self.NONE if k > 1 else "")
            number.set(f"{x[1]:g}" if x else "")
        self.v_rank.set(str(got["rank"]))
        self.v_rolls.set("" if got["rolls"] is None else str(got["rolls"]))
        self.lbl_read.config(text="Got it. Check the numbers against the picture, it can misread one." if got["fits"] else
                             "Got the stats, but not the weapon. Pick that yourself." if not got["weapon"] else
                             "Got most of it, but a riven can't have these numbers. Fix the ones that are off.")

    def clear(self):
        self.lbl_read.config(text="")
        for v in (self.v_said, self.v_rolls, self.v_asked, *(n for _s, n in self.stats)):
            v.set("")
        for k, (stat, _n) in enumerate(self.stats):
            stat.set(self.NONE if k > 1 else "")
        self.v_rank.set("8")
        self.v_weapon.set("")
        self.cb_weapon.focus_set()

    def close(self):
        if self.job:
            self.after_cancel(self.job)
        self.app.check_dlg = None
        if self.reader:
            self.reader.close()
        self.destroy()


class SignInDialog(tk.Toplevel):
    """Sign in to warframe.market. What you type goes to core.market_sign_in and nowhere else: the password isn't in a variable of the
    window, and its box is emptied as soon as it's sent."""

    def __init__(self, parent, app, then, note=""):
        """then(): called once you're signed in. note: why you're asked."""
        super().__init__(parent)
        self.app, self.then, self.closed, self.busy = app, then, False, False
        self.title("Sign in to warframe.market")
        self.resizable(False, False)
        self.transient(parent)
        self.bind("<Escape>", lambda e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="Sign in to warframe.market", font=ui_font(12, "bold")).pack(anchor="w")
        if note:
            ttk.Label(body, text=note, justify="left", wraplength=400).pack(anchor="w", pady=(6, 0))
        form = ttk.Frame(body)
        form.pack(fill="x", pady=(10, 0))
        form.columnconfigure(1, weight=1)
        self.e_email, self.e_password = ttk.Entry(form, width=36), ttk.Entry(form, width=36, show="•")
        for row, (text, e) in enumerate((("Email", self.e_email), ("Password", self.e_password))):
            ttk.Label(form, text=text).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=3)
            e.grid(row=row, column=1, sticky="ew", pady=3)
        self.e_email.bind("<Return>", lambda e: self.e_password.focus_set())
        self.e_password.bind("<Return>", lambda e: self.sign_in())
        self.v_keep = tk.BooleanVar(value=False)
        ttk.Checkbutton(body, text="Stay signed in on this PC", variable=self.v_keep).pack(anchor="w", pady=(8, 0))
        ttk.Label(body, text="Your password goes straight to warframe.market once, over a secure connection, and never gets saved. If you stay "
                             "signed in, Windows keeps the sign-in (not your password) encrypted in its Credential Manager. If not, you're signed "
                             "out when you close Reliquary.", style="Muted.TLabel", justify="left", wraplength=400).pack(anchor="w", pady=(4, 0))
        self.lbl_say = ttk.Label(body, justify="left", wraplength=400)
        self.lbl_say.pack(anchor="w", pady=(8, 0))
        bar = ttk.Frame(self, padding=(14, 0, 14, 14))
        bar.pack(fill="x")
        self.b_go = ttk.Button(bar, text="Sign in", style="Accent.TButton", command=self.sign_in)
        self.b_go.pack(side="left")
        ttk.Button(bar, text="Cancel", command=self.close).pack(side="right")
        p = PALETTES[current_mode()]
        style_plain(self, p)
        self.lbl_say.config(foreground=p["red"])
        show_window(self, parent.winfo_rootx() + 60, parent.winfo_rooty() + 60)
        self.grab_set()
        self.update_idletasks()
        exclude_from_capture(self)                       # your email isn't for a stream or a screenshot
        self.e_email.focus_set()

    def sign_in(self):
        if self.busy:
            return
        email, password, keep, platform = self.e_email.get(), self.e_password.get(), bool(self.v_keep.get()), self.app.cfg["platform"]
        self.e_password.delete(0, "end")
        self.busy = True
        self.b_go.config(state="disabled", text="Signing in…")
        self.lbl_say.config(text="")
        self.app.market_work(lambda: core.market_sign_in(email, password, platform, keep), self.done)

    def done(self, account, problem):
        self.busy = False
        if self.closed:                                  # cancelled while it was on its way: don't stay signed in
            if account:
                platform = self.app.cfg["platform"]
                self.app.market_work(lambda: core.market_sign_out(account, platform), lambda *_: None)
            return
        if problem:
            self.b_go.config(state="normal", text="Sign in")
            self.lbl_say.config(text=str(problem))
            self.e_password.focus_set()
            return
        self.app.set_market(account)
        self.app.v_status.set(f"Signed in to warframe.market as {account.name}" + (
            ". Windows couldn't save the sign-in, so you'll be signed out when you close Reliquary." if self.v_keep.get() and not account.saved else ""))
        then, self.then = self.then, None
        self.close()
        then()

    def close(self):
        self.closed = True
        self.destroy()


class ListingDialog(tk.Toplevel):
    """One item or riven of yours, to list on warframe.market, or to change or take down if it's up already. Nothing is sent before you
    press the button, which says exactly what it does."""
    LOW = 0.5                                            # under this much of what it goes for, it asks once more
    SURE_SECS = 0.7                                      # that second press has to come this long after the first

    def __init__(self, app, row, values, of=None):
        """row, values: as on the list (App._inv_rows). of: which kind, when it's about a listing you have ({"rank": 5})."""
        super().__init__(app)
        self.app, self.row, self.values, self.riven = app, row, values, "pos" in row
        self.closed, self.busy, self.sure, self.sure_at, self.typed = False, "", None, 0, False
        self.mine, self.there = None, None               # your listings there (None: not known yet), and this one's
        self.of, self.asked = of or {}, None             # (asked: the kind the other sellers were looked up for)
        self.body, self.weapons = None, None             # a riven as it's sent, warframe.market's weapons
        self.note, self.dead, self.quiet = None, False, False        # (text, color) of what just happened, can't be listed, boxes filled by the app
        self.title("List on warframe.market")
        self.resizable(False, False)
        self.transient(app)
        self.bind("<Escape>", lambda e: self.close())
        self.protocol("WM_DELETE_WINDOW", self.close)
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=row["name"], font=ui_font(12, "bold"), wraplength=440, justify="left").pack(anchor="w")
        self.lbl_what = ttk.Label(body, style="Muted.TLabel", justify="left", wraplength=440)
        if self.riven:
            self.lbl_what.pack(anchor="w", pady=(2, 0))
        form = self.form = ttk.Frame(body)
        form.pack(anchor="w", pady=(10, 0))
        self.n_rows = 0
        self.v_kind, self.choices = {}, {}
        for key, options in ({} if self.riven else core.market_kinds(row["item"])).items():
            self._kind(key, options)
        self.v_price, self.v_count, self.v_show = tk.StringVar(), tk.StringVar(value="1"), tk.BooleanVar(value=True)
        f = self._line("Price")
        self.e_price = ttk.Entry(f, textvariable=self.v_price, width=8)
        self.e_price.pack(side="left")
        ttk.Label(f, text="platinum" if self.riven else "platinum each").pack(side="left", padx=(6, 0))
        self.lbl_price = ttk.Label(form, style="Muted.TLabel", justify="left", wraplength=340)
        self.lbl_price.grid(row=self.n_rows, column=1, sticky="w")
        self.n_rows += 1
        if not self.riven:
            f = self._line("")
            self.lbl_low = ttk.Label(f, text="", style="Muted.TLabel")
            self.lbl_low.pack(side="left")
            self.b_low = ttk.Button(f, command=self.take_low)
            f = self._line("How many")
            ttk.Spinbox(f, from_=1, to=core.WFM_QTY_MOST, textvariable=self.v_count, width=6).pack(side="left")
            self.lbl_have = ttk.Label(f, style="Muted.TLabel")
            self.lbl_have.pack(side="left", padx=(8, 0))
            f = self._line("")
            ttk.Checkbutton(f, text="Buyers can see it right away", variable=self.v_show).pack(side="left")
        self.lbl_say = ttk.Label(body, justify="left", wraplength=440)
        self.lbl_say.pack(anchor="w", pady=(10, 0))
        bar = ttk.Frame(self, padding=(14, 0, 14, 10))
        bar.pack(fill="x")
        self.b_go = ttk.Button(bar, style="Accent.TButton", command=self.go)
        self.b_go.pack(side="left")
        self.b_down = ttk.Button(bar, text="Take it down", command=self.take_down)
        ttk.Button(bar, text="Close", command=self.close).pack(side="right")
        foot = ttk.Frame(self, padding=(14, 0, 14, 12))
        foot.pack(fill="x")
        self.lbl_who = ttk.Label(foot, style="Muted.TLabel")
        self.lbl_who.pack(side="left")
        link = self.lbl_open = ttk.Label(foot, text="Your warframe.market profile", cursor="hand2", font=ui_font(9))
        link.pack(side="right")
        link.bind("<Button-1>", lambda e: self.open_profile())
        for v in self.v_kind.values():
            v.trace_add("write", lambda *_: self.kind_changed())
        for v in (self.v_price, self.v_count, self.v_show):
            v.trace_add("write", lambda *_: self.edited())
        self.e_price.bind("<Key>", lambda e: setattr(self, "typed", True), add="+")
        self.e_price.bind("<Return>", lambda e: self.go())
        if self.riven and row.get("price"):
            self.v_price.set(str(row["price"]))
        self.kind_changed()
        style_plain(self, PALETTES[current_mode()])
        link.config(foreground=PALETTES[current_mode()]["link"])
        show_window(self, app.winfo_rootx() + max(0, (app.winfo_width() - 480) // 2), app.winfo_rooty() + max(0, (app.winfo_height() - 360) // 3))
        self.e_price.focus_set()
        self.look()

    def _line(self, text):
        ttk.Label(self.form, text=text).grid(row=self.n_rows, column=0, sticky="w", padx=(0, 12), pady=3)
        f = ttk.Frame(self.form)
        f.grid(row=self.n_rows, column=1, sticky="w", pady=3)
        self.n_rows += 1
        return f

    def _kind(self, key, options):
        """A box for a rank, a kind or a number of stars, filled in only where the app knows which one you have."""
        text, first = {"rank": "Rank", "subtype": "Kind", "amberStars": "Amber stars in it", "cyanStars": "Cyan stars in it"}[key], None
        names = {o: str(o).capitalize() for o in options}
        if key == "rank":
            have, free, top = self.row.get("ranks") or {}, core.free_copies(self.row), options[-1]
            options = [o for o in options if o in (0, top, self.of.get("rank")) or have.get(o)]
            names = {o: ("Unranked" if not o else f"R{o}" + (" (max)" if o == top else "")) + (f", you have {have[o]:,}" if have.get(o) else "")
                     for o in options}
            first = max(free or have or {0: 1})
            first = first if first in options else 0
        first = self.of[key] if self.of.get(key) in options else first
        self.choices[key] = {names[o]: o for o in options}
        v = self.v_kind[key] = tk.StringVar(value="" if first is None else names[first])
        ttk.Combobox(self._line(text), textvariable=v, values=list(self.choices[key]), state="readonly", width=26).pack(side="left")

    def kind(self):
        """{"rank": 5}, a value None where nothing's picked yet."""
        return {key: self.choices[key].get(v.get()) for key, v in self.v_kind.items()}

    def usual(self):
        """(what this goes for or None, a line about that)"""
        if self.riven:
            low = (self.row.get("low") or {}).get("low")
            return low, f"Trash {self.row['weapon']} rivens go for about {low}p." if low else ""
        rank, v = self.kind().get("rank"), self.values or {}
        plat = v.get("max") if rank and rank == self.row.get("max_rank") else None if rank else v.get("price")
        if plat is None:
            return None, "No price saved for this one."
        return plat, f"Goes for about {plat_text(plat)}p" + (" for the cheapest kind." if v.get("variants") else ".")

    def edited(self):
        """You changed something."""
        if not self.quiet:
            self.note = None
            self.show()

    def _put(self, price, count=None, shown=None):
        """Fill in the boxes."""
        self.quiet = True
        self.v_price.set("" if price is None else str(price))
        if count is not None:
            self.v_count.set(str(count))
            self.v_show.set(bool(shown))
        self.quiet = False

    def kind_changed(self):
        """Another rank or kind: its price (unless you typed one), and whether you have that one listed."""
        plat, about = self.usual()
        self.lbl_price.config(text=about)
        self.note = None
        self.find()
        if not self.typed and self.there is None and not self.riven:
            self._put(max(1, int(plat + 0.5)) if plat else None)
        self.show()
        self.ask_sellers()

    def ask_sellers(self):
        """The cheapest one from someone else who's online now, for the kind that's picked."""
        kind = self.kind()
        if self.riven or None in kind.values():
            return
        slug, key, platform = self.row["slug"], core.listing_key(self.row["slug"], kind), self.app.cfg["platform"]
        if key == self.asked:
            return
        self.asked = key
        self.b_low.pack_forget()
        self.lbl_low.config(text="Looking at the other sellers…")
        names = self.app.market_names()
        self.app.market_work(lambda: core.fetch_listing_sellers([(slug, kind)], platform, names).get(key), lambda got, _why: self.sellers_in(key, got))

    def sellers_in(self, key, got):
        if self.closed or key != self.asked:
            return
        low = core.cheapest_seller((got or {}).get("asks"), self.usual()[0])[0]
        amount = self.app.cfg.get("list_amount") or core.LISTING_AMOUNT
        self.low_price = core.listing_price(low, core.listing_amount(amount))
        self.lbl_low.config(text="Couldn't look at the other sellers" if got is None else "Nobody else who's online sells it right now" if low is None else
                            f"Cheapest seller right now: {plat_text(low)}p")
        if self.low_price:
            self.b_low.config(text=f"Use {self.low_price}p" + ("" if amount == "same" else f" ({amount})"))
            self.b_low.pack(side="left", padx=(8, 0))

    def take_low(self):
        """The cheapest seller's price with your amount on top, into the box."""
        self.typed = True
        self.v_price.set(str(self.low_price))

    def find(self):
        """Your listing of exactly this, if there is one: the boxes take what it says."""
        was = self.there
        if self.mine is None:
            self.there = None
        elif self.riven:
            self.there = core.market_riven_of(self.mine, self.body)
        else:
            self.there = core.market_order_of(self.mine, self.row["item"], self.kind())
        now = self.there
        if now is not None and (was is None or was.get("id") != now.get("id")):
            if self.riven:
                self._put(now.get("buyout_price") or now.get("starting_price"))
            else:
                self._put(now.get("platinum"), now.get("quantity") or 1, now.get("visible", True))

    @staticmethod
    def _number(v):
        text = v.get().strip()
        return int(text) if re.fullmatch(r"\d{1,9}", text, re.A) else None

    def _filled(self):
        """(price, how many, visible, the kind): what's in the boxes, None for what isn't a number."""
        return self._number(self.v_price), 1 if self.riven else self._number(self.v_count), bool(self.v_show.get()), tuple(self.kind().values())

    def low(self, price):
        """Does the price look like a slip? A riven for less than the weapon's trash price, anything else for under half of what it goes for."""
        usual = self.usual()[0]
        return bool(usual and price) and price < usual * (1 if self.riven else self.LOW)

    def _have(self):
        """How many you have of this, at the rank picked."""
        rank = self.kind().get("rank")
        return self.row["have"] if rank is None else self.row["ranks"].get(rank, 0)

    def _tell(self, price, count):
        """[(text, palette color)]: what to know before you press the button."""
        there, out = self.there, []
        if there is not None and not self.riven:
            out.append((f"You have this listed: {there.get('quantity')} for {there.get('platinum')}p each" + (
                "." if there.get("visible", True) else ", hidden from buyers."), "fg"))
        if self.riven and self.row.get("equipped"):
            out.append(("This riven is in one of your builds.", "orange"))
        if not self.riven and count and count > self._have():
            out.append((f"You only have {self._have():,}.", "orange"))
        if self.low(price):
            usual = plat_text(self.usual()[0])
            out.append((f"{price}p is less than a trash one goes for." if self.riven else f"{price}p is way under the {usual}p it goes for.", "orange"))
        return out

    def show(self):
        """What the button does now, and anything to know before you press it."""
        p, there, account = PALETTES[current_mode()], self.there, self.app.market
        filled = price, count, shown, kind = self._filled()
        if self.sure != filled:
            self.sure = None
        self.lbl_who.config(text=f"Signed in as {account.name}" if account else "Not signed in")
        if self.riven:
            r = self.row
            self.lbl_what.config(text=", ".join(core.riven_at(x, r["rank"]) for x in r["pos"] + r["neg"]) + f"\nThat's at rank {r['rank']}, like yours is now. "
                                                                                                            f"{r['rolls']} reroll" + ("" if r["rolls"] == 1 else "s") + ". Sells for this price, no bidding.")
        else:
            built = self.row.get("built") if self.row["tab"] == "Sets" else 0
            self.lbl_have.config(text=f"you have {self._have():,}" + (f", {built} of them built" if built else ""))
        listed_riven = self.riven and there is not None
        if self.busy:
            tell = [(self.busy, "muted")]
        elif self.note:
            tell = [self.note]
        elif listed_riven:
            tell = [("This riven is already on warframe.market. To change or remove it, open your profile there. Reliquary can't do that for rivens "
                     "yet.", "fg")]
        elif None in kind:
            tell = [("Pick the " + " and ".join(k for k, v in (("kind", self.kind().get("subtype", 1)), ("stars", None if None in (
                self.kind().get("amberStars", 1), self.kind().get("cyanStars", 1)) else 1)) if v is None) + " first.", "fg")]
        else:
            tell = self._tell(price, count)
        self.lbl_say.config(text=" ".join(t for t, _ in tell), foreground=p[tell[-1][1] if tell else "fg"])
        change = there is not None and not self.riven
        if change:
            self.b_down.config(state="disabled" if self.busy else "normal")
            self.b_down.pack(side="left", padx=(8, 0))
        else:
            self.b_down.pack_forget()
        if not self.busy and not self.dead and (account is None or self.mine is None):
            self.b_go.config(text="Sign in…" if account is None else "Look again", state="normal")
            return
        what = "" if price is None or count is None else f" {count:,} for {price:,}p each" if count > 1 else f" it for {price:,}p"
        text = "Save the change" if change else "List" + (what or " it")
        same = change and filled[:3] == (there.get("platinum"), there.get("quantity"), bool(there.get("visible", True)))
        can = not self.busy and not self.dead and not listed_riven and not same and price and count and None not in kind
        self.b_go.config(text=f"Yes, {text[:1].lower()}{text[1:]}" if self.sure else text, state="normal" if can else "disabled")

    def _work(self, busy, do, then):
        self.busy, self.note = busy, None
        self.show()

        def in_turn():                                   # closed and opened again: the look waits for what's still being sent
            with self.app.listing_lock:
                return do()
        self.app.market_work(in_turn, then)

    def _now(self, account, platform):
        """Your listings as they are now, from warframe.market. Also what the rest of the app shows as listed. Runs on a thread."""
        user, same = core.load_settings().get("wfm_user", "").strip(), lambda: self.app.is_me(account)
        if self.riven:
            weapons = self.weapons = self.weapons or core.market_riven_weapons(platform)
            self.body = self.body or core.market_riven(self.row, weapons)
            mine = core.market_rivens(account, platform)
            if same():
                core.market_note_rivens(mine, user, platform, weapons)
        else:
            mine = core.market_orders(account, platform)
            if same() and self.app._data:
                core.market_note_orders(mine, user, platform, self.app._data["catalogue"])
        return mine

    def look(self):
        """What do you have up there now?"""
        account, platform = self.app.market, self.app.cfg["platform"]
        if account is None:
            self.sign_in()
        else:
            self._work("Checking what you have on warframe.market…", lambda: self._now(account, platform), self.looked)

    def looked(self, mine, problem):
        if self.closed:
            return
        self.busy = ""
        if problem:
            self.failed(problem)
            return
        self.mine = mine
        self.find()
        self.show()

    def failed(self, problem):
        """It didn't work: say why. The button is a way to go on from there."""
        if problem.kind == "login":
            self.sign_in("warframe.market signed you out, so it needs your password again. Nothing was changed there.")
            return
        if problem.kind == "unsure":                     # look first, so nothing goes up twice
            self.mine = None
        self.dead = self.riven and self.body is None and problem.kind == "local"
        self.note = str(problem), "red"
        self.show()

    def sign_in(self, why=""):
        self.mine, self.busy, self.note = None, "", None
        if self.app.market is not None:
            self.app.set_market(None)
            self.app.market_work(core.market_forget, lambda *_: None)
        self.show()
        SignInDialog(self, self.app, self.look, why)

    def go(self):
        """The button: list it, or change the listing. Once per press. A price that looks like a slip takes a second one."""
        if self.busy or self.b_go.cget("state") == "disabled":
            return
        if self.app.market is None or self.mine is None:
            self.look()
            return
        filled = price, count, shown, _ = self._filled()
        now = time.monotonic()
        if self.low(price) and (self.sure != filled or now - self.sure_at < self.SURE_SECS):       # (a double click or a held Enter is one press)
            self.sure, self.sure_at = filled, now
            self.show()
            return
        self.sure = None
        account, platform, there, body, item, kind = self.app.market, self.app.cfg["platform"], self.there, self.body, self.row.get("item"), self.kind()
        what = (f"{count:,} for {price:,}p each" if count > 1 else f"for {price:,}p") + ("." if shown else ", hidden from buyers.")

        def do():
            if self.riven:
                _listing, direct = core.market_list_riven(account, body, price, platform)
                return f"Listed {what}" if direct else \
                    "It's up, but warframe.market made it an auction instead of a normal sale. Check it on your profile there."
            if there is not None:
                core.market_change_order(account, there, price, count, shown, platform)
                return f"Changed: {what}"
            core.market_list_item(account, item, price, count, kind, shown, platform)
            return f"Listed {what}"
        self._send("Sending it to warframe.market…", do, account, platform)

    def take_down(self):
        account, platform, there = self.app.market, self.app.cfg["platform"], self.there
        if self.busy or there is None or account is None:
            return

        def do():
            core.market_remove_order(account, there, platform)
            return "Taken down. It's not on warframe.market anymore."
        self._send("Taking it down…", do, account, platform)

    def _send(self, busy, do, account, platform):
        """do(), then what's really up there now. An answer that got lost is settled by that look, never by sending it again."""
        def work():
            try:
                note = do(), "green"
            except core.MarketError as e:
                if e.kind != "unsure":
                    raise
                note = f"{e} It might have worked, check what it says here now.", "orange"
            try:
                return note, self._now(account, platform)
            except core.MarketError:                     # (the button is Look again then)
                return note, None
        self._work(busy, work, self.sent)

    def sent(self, got, problem):
        note, mine = got or ((str(problem), "red"), None)
        self.app.v_status.set(f"{self.row['name']}, warframe.market: {note[0]}")
        self.app.listings_changed()
        if self.closed:
            return
        self.busy = ""
        if problem:
            self.failed(problem)
            return
        self.mine, self.there = mine, None
        self.find()
        self.note = note
        self.show()

    def open_profile(self):
        account = self.app.market
        if account is not None:                          # its address isn't always your name (core.market_slug)
            self.app.market_work(lambda: core.market_slug(account, self.app.cfg["platform"]), lambda slug, problem: webbrowser.open(
                "https://warframe.market/profile/" + urllib.parse.quote(slug or account.name, safe="")))

    def close(self):
        self.closed = True
        if self.app.list_dlg is self:
            self.app.list_dlg = None
        self.destroy()


class LongCheckDialog(tk.Toplevel):
    """Before a price check of more than core.LONG_CHECK seconds: how long it takes, and whether to start.
    Doesn't hold up the rest of the app: the check waits on its own thread (App._ask_first)."""

    def __init__(self, app, ask):
        super().__init__(app)
        self.app, self.ask = app, ask
        self.title("Check prices")
        self.resizable(False, False)
        self.transient(app)
        self.protocol("WM_DELETE_WINDOW", lambda: self.pick(None))
        self.bind("<Escape>", lambda e: self.pick(None))
        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text=ask["title"], font=ui_font(12, "bold")).pack(anchor="w")
        if ask["text"]:
            ttk.Label(body, text=ask["text"], justify="left", wraplength=520).pack(anchor="w", pady=(6, 0))
        ttk.Label(body, text="You can keep using Reliquary while it runs. If you stop it, you keep the prices it got so far.",
                  style="Muted.TLabel", justify="left", wraplength=520).pack(anchor="w", pady=(6, 0))
        bar = ttk.Frame(self, padding=(14, 0, 14, 14))
        bar.pack(fill="x")
        self.buttons = []
        for i, text in enumerate(ask["choices"]):
            b = ttk.Button(bar, text=text, command=lambda i=i: self.pick(i),
                           style="TButton" if i else "Accent.TButton")
            b.pack(side="left", padx=(0, 6))
            b.bind("<Return>", lambda e, i=i: self.pick(i))
            self.buttons.append(b)
        ttk.Button(bar, text="Not now", command=lambda: self.pick(None)).pack(side="right")
        style_plain(self, PALETTES[current_mode()])
        show_window(self, app.winfo_rootx() + max(0, (app.winfo_width() - 500) // 2), app.winfo_rooty() + max(0, (app.winfo_height() - 180) // 3))
        self.buttons[0].focus_set()

    def pick(self, i):
        self.ask["picked"] = i
        self.close()
        self.ask["done"].set()

    def close(self):
        self.app.long_dlg = None
        self.destroy()


# ---------------------------------------------------------------- settings window

def work_area(x, y, widget=None):
    """(x, y, width, height) of the monitor at that point, minus the taskbar. Without Windows' monitor info:
    every screen together (virtual_screen)."""
    try:
        import ctypes
        import ctypes.wintypes as wt

        class MonitorInfo(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]
        u = ctypes.windll.user32
        u.MonitorFromPoint.argtypes, u.MonitorFromPoint.restype = [wt.POINT, wt.DWORD], ctypes.c_void_p
        u.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MonitorInfo)]
        mon = u.MonitorFromPoint(wt.POINT(int(x), int(y)), 2)            # 2: the nearest monitor
        info = MonitorInfo(cbSize=ctypes.sizeof(MonitorInfo))
        if mon and u.GetMonitorInfoW(mon, ctypes.byref(info)):
            r = info.rcWork
            return r.left, r.top, r.right - r.left, r.bottom - r.top
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    return virtual_screen(widget)


def show_window(win, x=None, y=None):
    """A new window, its contents already in it, at that spot (None: the middle of the window it belongs to). It's drawn out of sight
    first, so it's never seen in another place, empty or with a light title bar."""
    if sys.platform == "win32":
        win.geometry("+-20000+-20000")
    dark_titlebar(win, current_mode() == "dark")
    if x is None:
        win.update_idletasks()
        over = win.master.winfo_toplevel()
        size = lambda way: max(getattr(win, "winfo_req" + way)() or 0, getattr(win, "winfo_" + way)() or 0)
        x = (over.winfo_rootx() or 0) + ((over.winfo_width() or 0) - size("width")) // 2
        y = (over.winfo_rooty() or 0) + max(0, (over.winfo_height() or 0) - size("height")) // 2
    win.geometry(on_screen(win, x, y))


def on_screen(win, x, y, margin=10):
    """'+x+y' moved up / left as needed so the whole window fits on its monitor, above the taskbar."""
    try:
        win.update_idletasks()
        w, h = max(int(win.winfo_reqwidth()), int(win.winfo_width())), max(int(win.winfo_reqheight()), int(win.winfo_height()))
        sx, sy, sw, sh = work_area(x, y, win)
        x = max(sx, min(int(x), sx + sw - w - margin))
        y = max(sy, min(int(y), sy + sh - h - 40))           # 40: the title bar isn't in reqheight
    except (TypeError, ValueError, tk.TclError):
        pass
    return f"+{x}+{y}"


class SettingsDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("Settings")
        self.resizable(False, False)
        self.transient(app)
        s = app.cfg
        self.v_platform = tk.StringVar(value=next(l for l, k in PLATFORMS if k == s["platform"]))
        self.v_sets = tk.BooleanVar(value=s["include_sets"])
        self.v_week = tk.StringVar(value=str(s["week_margin"]))
        self.v_month = tk.StringVar(value=str(s["month_margin"]))
        self.v_sync = tk.StringVar(value=f"{s['stats_sync_min']:g}")
        self.v_auto = tk.BooleanVar(value=s["aleca_auto"])
        self.v_token = tk.StringVar(value=core.load_settings().get("aleca_token", ""))
        self.v_wfm_user = tk.StringVar(value=core.load_settings().get("wfm_user", ""))

        self.v_theme = tk.StringVar(value=next(l for l, k in THEME_CHOICES if k == s["theme"]))
        self.v_tips = tk.BooleanVar(value=s.get("show_tips", True))
        self.v_dat = tk.BooleanVar(value=s.get("aleca_dat", False))
        self.v_log = tk.BooleanVar(value=s.get("log_trades", True))
        self.v_learn = tk.BooleanVar(value=s.get("chat_learn", False))

        body = ttk.Frame(self, padding=(10, 10, 10, 4))
        body.pack(fill="both")
        # two columns, so the window isn't taller than a 1080p screen; what an option does in detail is behind its ⓘ
        left, right = ttk.Frame(body), ttk.Frame(body)
        left.pack(side="left", fill="both", anchor="n")
        right.pack(side="left", fill="both", anchor="n")

        def group(col, title):
            f = ttk.LabelFrame(col, text=title, padding=(10, 6, 10, 10))
            f.pack(fill="x", padx=8, pady=(0, 10))
            return f

        def line(f, *bits, help=None):
            """One row: texts and widgets side by side, its ⓘ last."""
            r = ttk.Frame(f)
            r.pack(fill="x", pady=(6, 0))
            for n, bit in enumerate(bits):
                w = ttk.Label(r, text=bit) if isinstance(bit, str) else bit(r)
                w.pack(side="left", padx=(6 if n else 0, 0))
            if help:
                help_icon(r, help).pack(side="left")
            return r

        def note(f, text):
            ttk.Label(f, text=text, style="Muted.TLabel", wraplength=400, justify="left").pack(anchor="w", pady=(4, 0))

        tick = lambda text, var: lambda r: ttk.Checkbutton(r, text=text, variable=var)
        entry = lambda var, width: lambda r: ttk.Entry(r, textvariable=var, width=width)
        number = lambda var: lambda r: ttk.Spinbox(r, from_=0, to=10000, textvariable=var, width=5)
        choice = lambda var, values: lambda r: ttk.Combobox(r, textvariable=var, values=values, state="readonly", width=14)

        # --- where what you own comes from
        f = group(left, "AlecaFrame")
        line(f, tick("Read AlecaFrame's saved inventory on this PC", self.v_dat),
             help="Gets your relics, parts, mods, arcanes and rivens from AlecaFrame's lastData.dat every time it changes (at loading screens). You "
                  "don't need a token for this. It's only as up to date as AlecaFrame's last sync.\n\n"
                  "Sets, Mods, Arcanes, Rivens and Misc need this.")
        r = line(f, "Public token")
        e = ttk.Entry(r, textvariable=self.v_token, width=30, show="•")
        e.pack(side="left", padx=(6, 0))
        ttk.Checkbutton(r, text="Show", command=lambda: e.config(show="" if e.cget("show") else "•")) \
            .pack(side="left", padx=(8, 0))
        note(f, "For your trades and stats. In AlecaFrame: Stats tab → Create Public Link → tick 'relics' → "
                "Generate token. Use the public token, never your userHash.")
        line(f, tick("Sync before every price check on Relics", self.v_auto),
             help="Gets your relics from AlecaFrame every time you press Check prices on Relics, Mine.")
        line(f, "Sync stats every", number(self.v_sync), "minutes while open  (0 = off)",
             help="Gets your trades and stats. While Trade Watch looks for buyers it's every 30 seconds, so it doesn't offer something you just "
                  "sold.")

        f = group(left, "Warframe")
        line(f, tick("Read your trades from the game's log", self.v_log),
             help="Warframe writes your trades to a file on this PC, EE.log. Reliquary only reads it, and only the trades: what was traded, the "
                  "plat, and the start of the other player's name. It works without AlecaFrame and knows what rank an arcane was. If you use "
                  "AlecaFrame too, each trade only counts once.\n\n"
                  "Warframe can take a few minutes to write a trade there. Only works with the game in English.")

        f = group(left, "warframe.market")
        line(f, "Your name there", entry(self.v_wfm_user, 24),
             help="Shows what you have listed, and lets Trade Chat use your listings. They're public, so you don't need a password.")
        if core.listing_on():
            r = line(f)
            self.lbl_market = ttk.Label(r)
            self.lbl_market.pack(side="left")
            self.b_market = ttk.Button(r)
            self.b_market.pack(side="left", padx=(10, 0))
            help_icon(r, "You only need this to list your items and rivens from Reliquary. Your password goes to warframe.market once and never "
                         "gets saved. Signing out signs you out on this PC and on warframe.market.").pack(side="left")
            self.show_market()
        line(f, "Platform", choice(self.v_platform, [l for l, _ in PLATFORMS]),
             help="Every platform has its own prices. Pick the one you trade on.")

        f = group(left, "Reading trade chat")
        r = line(f, tick("Learn from what it sees", self.v_learn),
                 help="For Trade Watch, Buyers, with the game at 1920x1080.\n\n"
                      "Learns how letters look from item names and times it's sure about. Lines it isn't sure about get saved so you can tell it "
                      "what they say (Check lines). Those have players' names in them. It all stays on this PC.")
        self.b_lines = ttk.Button(r, command=lambda: ChatLinesDialog(self))
        self.b_lines.pack(side="left", padx=(10, 0))
        self.count_lines()

        # --- how it looks
        f = group(right, "Look")
        line(f, "Theme", choice(self.v_theme, [l for l, _ in THEME_CHOICES]))
        line(f, tick("Show what each page is for under its name", self.v_tips))

        # --- prices
        f = group(right, "Prices")
        refresh = time.strftime("%H:%M", time.localtime(core.steady_rollover() + core.DAY))
        line(f, tick("Include full sets in Prime Parts, All", self.v_sets))
        line(f, "Skip parts more than", number(self.v_week), "plat under your min this week,",
             help="Only matters when it has to check prices one by one, which takes a few minutes. It skips parts that were way too cheap lately: "
                  "more than this under your min, or under half of it (a third for this month). If one suddenly jumps, it gets picked up once its "
                  f"saved price gets old.\n\nwarframe.market updates its prices once a day (around {refresh} your time), so each one is only checked "
                  "once a day. You can leave this alone.")
        line(f, "or more than", number(self.v_month), "under it this month")
        line(f, lambda r: ttk.Button(r, text="Forget saved prices", command=self.clear_cache),
             help="The next check gets every price again.")

        # --- auto-post keys
        f = group(right, "Auto-post keys")
        keys = core.autopost_keys(s.get("autopost_keys"))
        self.v_keys = {}
        grid = ttk.Frame(f)
        grid.pack(anchor="w", pady=(2, 0))
        for n, (action, label) in enumerate([("next", "Send next"), ("auto", "Automatic"), ("last", "Last sent"),
                                             ("restart", "Restart list"), ("quit", "Quit")]):
            self.v_keys[action] = tk.StringVar(value=keys[action])
            r, c = n // 2, (n % 2) * 2
            ttk.Label(grid, text=label).grid(row=r, column=c, sticky="w", pady=(6, 0), padx=(0 if c == 0 else 16, 0))
            ttk.Entry(grid, textvariable=self.v_keys[action], width=9).grid(row=r, column=c + 1, sticky="w",
                                                                            padx=(6, 0), pady=(6, 0))
        help_icon(grid, "The keys for Auto-post in game, the way AutoHotkey writes them: F9, ^F9 = Ctrl+F9, !F9 = Alt+F9, +F9 = Shift+F9, ^q = "
                        "Ctrl+Q, Numpad1. Change them if they mess with your other scripts, then start auto-post again.").grid(row=2, column=2, sticky="w", padx=(10, 0))

        # --- buttons
        b = ttk.Frame(self, padding=(18, 0, 18, 14))
        b.pack(fill="x")
        ttk.Button(b, text="Reset to defaults", command=self.reset).pack(side="left")
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(b, text="Save", style="Accent.TButton", command=self.save).pack(side="right", padx=8)

        style_plain(self, PALETTES[current_mode()])
        show_window(self, app.winfo_rootx() + 80, app.winfo_rooty() + 60)
        self.grab_set()

    def show_market(self):
        """Who's signed in to warframe.market."""
        account = self.app.market
        self.lbl_market.config(text=f"Signed in as {account.name}" + ("" if account.saved else ", until you close Reliquary")
                               if account else "Not signed in")
        self.b_market.config(text="Sign out" if account else "Sign in…", command=self.sign_out if account else
                             lambda: SignInDialog(self, self.app, self.signed_in))

    def signed_in(self):
        self.v_wfm_user.set(self.v_wfm_user.get() or core.load_settings().get("wfm_user", ""))
        self.show_market()

    def sign_out(self):
        self.app.market_sign_out(lambda: self.show_market() if self.winfo_exists() else None)
        self.show_market()

    def count_lines(self):
        n = len(core.chat_lines_to_check())
        self.b_lines.config(text=f"Check lines ({n})…" if n else "Check lines…")

    def reset(self):
        d = DEFAULTS
        self.v_platform.set(next(l for l, k in PLATFORMS if k == d["platform"]))
        self.v_sets.set(d["include_sets"])
        self.v_week.set(str(d["week_margin"]))
        self.v_month.set(str(d["month_margin"]))
        self.v_sync.set(f"{d['stats_sync_min']:g}")
        self.v_auto.set(d["aleca_auto"])
        self.v_dat.set(d["aleca_dat"])
        self.v_log.set(d["log_trades"])
        self.v_learn.set(d["chat_learn"])
        self.v_theme.set(next(l for l, k in THEME_CHOICES if k == d["theme"]))
        self.v_tips.set(True)
        for action, key in core.AUTOPOST_KEYS.items():
            self.v_keys[action].set(key)

    def clear_cache(self):
        if messagebox.askyesno("Forget saved prices",
                               "Delete all saved prices? The next check gets every price again.", parent=self):
            core.clear_price_cache()
            self.app.v_status.set("Saved prices cleared. The next check gets everything.")

    def save(self):
        try:
            week, month = float(self.v_week.get()), float(self.v_month.get())
            sync = float(self.v_sync.get())
        except ValueError:
            messagebox.showerror("Settings", "The plat and minutes boxes need to be numbers.", parent=self)
            return
        keys = {a: v.get().strip() for a, v in self.v_keys.items()}
        problem = core.check_autopost_keys(core.autopost_keys(keys))
        if problem:
            messagebox.showerror("Auto-post keys", problem, parent=self)
            return
        market = self.app.cfg["platform"]
        self.app.cfg.update(platform=dict(PLATFORMS)[self.v_platform.get()], include_sets=self.v_sets.get(),
                            week_margin=week, month_margin=month, aleca_auto=self.v_auto.get(),
                            aleca_dat=bool(self.v_dat.get()), chat_learn=bool(self.v_learn.get()),
                            log_trades=bool(self.v_log.get()),
                            stats_sync_min=sync,
                            theme=dict(THEME_CHOICES)[self.v_theme.get()],
                            autopost_keys={a: k for a, k in keys.items() if k != core.AUTOPOST_KEYS[a]})
        self.app.save_cfg()
        self.app.show_tips(self.v_tips.get())
        core.save_settings(aleca_token=self.v_token.get().strip(), wfm_user=self.v_wfm_user.get().strip())
        self.app.refresh_platform_label()
        self.destroy()
        self.app.apply_theme()
        self.app._schedule_stats_sync()
        if self.app.cfg["aleca_dat"]:
            self.app.check_aleca_dat(force=True)      # just turned on (or saved): read it now
        if self.app.cfg["platform"] != market:
            self.app.preload_in_background()          # another market: its item list, then every list from its prices
        self.app._tab_changed()                       # the page behind this window follows what you changed


class ChatLinesDialog(tk.Toplevel):
    """Settings > Check lines…: the rows of trade chat the reader wasn't sure about, one at a time, to say what they are."""

    def __init__(self, settings):
        super().__init__(settings)
        self.settings, self.app = settings, settings.app
        self.title("Check chat lines")
        self.resizable(False, False)
        self.transient(settings)
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both")
        self.lbl = ttk.Label(body, text="", wraplength=640, justify="left")
        self.lbl.pack(anchor="w")
        self.pic = ttk.Label(body)
        self.pic.pack(anchor="w", pady=8)
        self.v_text = tk.StringVar()
        self.entry = ttk.Entry(body, textvariable=self.v_text, width=100)
        self.entry.pack(fill="x")
        self.entry.bind("<Return>", lambda e: self.right())
        b = ttk.Frame(body)
        b.pack(fill="x", pady=(10, 0))
        self.b_right = ttk.Button(b, text="That's right", style="Accent.TButton", command=self.right)
        self.b_right.pack(side="left")
        Tooltip(self.b_right, "If the text is wrong, fix it first. Enter works too")
        self.b_skip = ttk.Button(b, text="Can't tell", command=self.skip)
        self.b_skip.pack(side="left", padx=6)
        Tooltip(self.b_skip, "Skips this line and deletes it")
        ttk.Button(b, text="Close", command=self.destroy).pack(side="right")
        t = ttk.Button(b, text="Forget everything", command=self.forget)
        t.pack(side="right", padx=6)
        Tooltip(t, "Deletes the saved lines and everything it learned. It goes back to how it was at the start")
        self.bind("<Escape>", lambda e: self.destroy())
        self.show()
        style_plain(self, PALETTES[current_mode()])
        show_window(self, settings.winfo_rootx() + 40, settings.winfo_rooty() + 40)
        self.grab_set()

    def show(self):
        """The oldest line that's left."""
        lines = core.chat_lines_to_check()
        self.line = lines[0] if lines else None
        self.img = tk.PhotoImage(master=self, data=core.chat_line_picture(self.line), format="PPM") if lines else ""
        self.pic.config(image=self.img)
        self.v_text.set(core.chat_line_text(self.line) if lines else "")
        self.lbl.config(text=f"{len(lines)} to check. Not sure about: {'  '.join(core.chat_line_doubts(self.line))}\nIs this what it says? "
                             f"{core.CHAT_PICTURE} is a picture, like the one after a name. Capitals and symbols matter." if lines else
                        "Nothing to check. Lines show up here when Trade Watch reads one it isn't sure about.")
        for w in (self.entry, self.b_right, self.b_skip):
            w.config(state="normal" if lines else "disabled")
        self.settings.count_lines()
        self.entry.focus_set()

    def right(self):
        if self.line and self.v_text.get().strip():
            core.check_chat_line(self.line["id"], self.v_text.get())
            self.show()

    def skip(self):
        if self.line:
            core.check_chat_line(self.line["id"], None)
            self.show()

    def forget(self):
        if messagebox.askyesno("Forget everything", "Delete the saved lines and everything it learned from chat?", parent=self):
            if self.app.trade_watch is not None:
                self.app.trade_watch.reader.learner = None      # it starts afresh at the next look
            core.forget_chat_lines()
            self.show()


# ---------------------------------------------------------------- main window

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        setup_fonts(self)
        self.title("Reliquary")
        self._set_icon()
        self.minsize(980, 600)

        self.cfg = {**DEFAULTS, **core.load_settings().get("gui", {})}
        self._open_size()
        self._striped = []              # tables with every other row shaded (_tree)
        self._icon_trees = []           # tables with a picture in front of each row (_tree)
        self.art, self.drawn_cards, self.small_cards = Art(self), DrawnCards(self), SmallCards(self)
        self._trade_placed = None       # the PanedWindow the Trades page's lower / side pane is in
        self._art_job = None
        self._history_busy, self._history_tried = set(), set()   # price histories being / already fetched
        self.cfg["by"] = "steady"                       # 2.22: the Steady price is the only price
        self.rows, self.mine_rows = [], []
        self.rows_below = []          # parts under "Worth at least": only shown when the search box finds them
        self._showing_saved = False   # a search is showing saved prices while it checks live ones
        self._checked = ""            # the page the running check is for
        self.q = queue.Queue()
        self.stop_evt = threading.Event()
        self.worker = None
        self.riven_worker, self.riven_stop = None, threading.Event()    # trash prices: can take minutes, beside other checks
        core.daily_say["to"] = lambda text: self.q.put(("status", text))
        self.trade_watch = None   # Trade Watch, while it's on
        self._market = None       # who's signed in to warframe.market: [core.MarketAccount or None] once it was looked up
        self.list_dlg = None      # the window to list something there, while it's open
        self.check_dlg = None     # Rivens > Check a riven, while it's open
        self._riven_kinds, self._kinds_busy = {}, False  # core.load_riven_kinds, once it was needed
        self._worth_at = None                            # what _note_worth last counted
        self.listing_lock = threading.Lock()             # one listing request after the other (ListingDialog._work)
        self.sort_state = {}
        self._last_sort = {}  # tree -> (column, numeric, descending): re-applied when a table is refilled
        self._sort_before = {}                               # tree -> how it was sorted before "Good to sell now" was ticked
        self._sell_raw, self._sell_got, self._sell_known, self._sell_for = {}, {}, False, None       # _sells
        self.last_params = None
        self._data = None  # in-memory item list + drop tables (see _game_data)
        self._parts_for, self._parts_of = None, {}   # the same for _set_parts
        self._index_for, self._index = None, {}      # the data _relic_index was built from, and the index
        self._items_for, self._items_by = None, {}   # the same for _item_of
        self._synced = None        # your relic list: (when, where from, kinds, relics)
        self._lookup_matches = {}  # relic -> matching part names, when Relics > All searched by name
        self._mine_matches = {}    # the same for Relics > Mine
        self._stats = core.load_stats()  # AlecaFrame stats history, saved from the last sync
        self._trades_left = None                         # core.trades_left, for the Stats page
        self._sync_job, self._stats_syncing, self._sync_thread = None, False, None
        self._data_lock = threading.Lock()
        self._preload_lock = threading.Lock()
        self._pending_note = ""

        self.v_status = tk.StringVar(value="")
        self.v_threshold = tk.IntVar(value=self.cfg["threshold"])   # Worth at least, on Relics and Prime Parts
        self._build_side()
        self._build_head()
        self.nb = ttk.Notebook(self.main, style="Pages.TNotebook")
        self.nb.pack(fill="both", expand=True, padx=(12, 10))
        self._build_parts_tab()
        self._build_mine_tab()
        self._build_lookup_tab()
        self.history = None             # the History window's table, while it's open (Relics > History…)
        self.history_rows = []
        self._hist_part_row = None     # relic_report row currently shown in the parts pane
        self._hist_live_relic = None   # relic whose prices were last refreshed live (avoids repeat fetches)
        self._build_stats_tab()
        self._build_trades_tab()
        self._build_chat_tab()
        self._build_runs_tab()
        self._build_inv_tab()
        self._build_watch_tab()
        page = ttk.Frame(self.nb)
        self.nb.add(page, text="Insights")
        self.insights = Insights(self, page)
        page = ttk.Frame(self.nb)
        self.nb.add(page, text="Planner")
        self.planner = Planner(self, page)
        page = ttk.Frame(self.nb)
        self.nb.add(page, text="Listings")
        self.listings = Listings(self, page)
        self._build_status()
        self._shown = None              # the page on screen (_where), once _tab_changed has filled it
        self.nb.bind("<<NotebookTabChanged>>", lambda e: self._where() != self._shown and self._tab_changed())
        for keys, step in (("<Control-Tab>", 1), ("<Control-Shift-Tab>", -1)):
            self.bind(keys, lambda e, n=step: self._next_page(n))
        self.mine_rows, self._inv_detail = [], {}
        self.go(self.cfg.get("page") if self.cfg.get("page") in PAGES else PAGES[0])
        self._refresh_inventory()
        self._fill_parts()              # empty tables say what's going on (_set_empty)
        self._fill_lookup()
        self.apply_theme()
        self.after(100, self._poll)
        self.update_dlg = None          # the "new version" popup, while it's open
        self.after(1500, self._check_updates)
        self.after(300, lambda: threading.Thread(target=self._preload, daemon=True).start())
        self._schedule_stats_sync()
        self._dat_mtime, self._dat_busy, self._dat_error = None, False, None
        self._sync_failed = False                        # the last automatic stats sync didn't work
        self.after(2000, self._watch_aleca_dat)
        self._game_log, self._log_busy, self._log_missed = core.GameLog(), False, False
        self.after(LOG_CHECK_MS, self._watch_game_log)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._thr_job = None
        self.long_dlg, self._long_ok, self._all_note = None, False, ""
        self.v_threshold.trace_add("write", lambda *_: self._threshold_typed())
        self._ready = True
        if not self.cfg.get("seen_intro"):
            self.after(700, self.show_quick_start)

    # ---------- icon ----------

    def _set_icon(self):
        """Window + taskbar icon. Inside the exe the files live in PyInstaller's unpack folder."""
        base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        ico, png = os.path.join(base, "reliquary.ico"), os.path.join(base, "reliquary.png")
        try:
            if sys.platform == "win32" and os.path.exists(ico):
                self.iconbitmap(default=ico)  # default= also covers Settings and other pop-ups
            elif os.path.exists(png):
                self._icon_img = tk.PhotoImage(file=png)  # keep a reference or Tk drops it
                self.iconphoto(True, self._icon_img)
        except tk.TclError as e:
            logger.info("Couldn't set window icon: %s", e)

    # ---------- theme ----------

    def apply_theme(self):
        mode = resolve_mode(self.cfg["theme"])
        p = style_ttk(self, mode)
        style_plain(self, p)
        self.parts.tag_configure("high", font=ui_font(9, "bold"))   # 2× your minimum or more
        for t in self._striped:
            t.tag_configure("stripe", background=p["band"])
        self.parts.tag_configure("below", foreground=p["grey"])
        for pane in (self.all_pane, self.mine_pane):
            pane.relics.tag_configure("vaulted", foreground=p["grey"])
            pane.relics.tag_configure("farmable", foreground=p["green"])
            pane.draw()
        self.mine.tag_configure("hit", foreground=p["green"])
        self.mine.tag_configure("unknown", foreground=p["red"])
        self._theme_history(p)
        self._draw_trades()
        self._ranks_soon()
        self.runs.tag_configure("ready", foreground=p["green"])
        self.chat_cards.draw()
        self.chat_msgs.draw()
        self.runs.tag_configure("refine", foreground=p["orange"])
        self.runs.tag_configure("none", foreground=p["grey"])
        self.run_alts.tag_configure("ready", foreground=p["green"])
        if self.trade_watch is not None:
            self.trade_watch._colour()
            self.trade_watch._draw()
        self.roll_pane.draw()
        for cards in self._item_cards.values():
            cards.draw()
        self.riven_graph.draw()
        for pane in self.item_panes.values():
            pane.draw()
            pane.graph.draw()
        self.prime_rows.tag_configure("ready", foreground=p["green"])
        self.prime_rows.tag_configure("none", foreground=p["grey"])
        if hasattr(self, "stats_canvas"):
            self._draw_stats()
        self.insights.tiles.draw()
        self.insights.draw()
        self._show_view_page()                           # (their rows have the theme's colours)
        if self.check_dlg is not None:
            self.check_dlg.pane.draw()
        self._refresh_tool_buttons()                     # their marks have the theme's colours
        self._nav_pad, self._head_gap = NAV_PAD, HEAD_GAP     # (the styles were just set again)
        self.after_idle(self._fit_side)
        dark_titlebar(self, mode == "dark")

    def _busy(self):
        """A background job (search, price check, AlecaFrame) is running."""
        return bool(self.worker and self.worker.is_alive())

    def _rivens_busy(self):
        """Riven trash prices are being checked (warframe.market allows 10 a minute). Doesn't hold up other checks."""
        return bool(self.riven_worker and self.riven_worker.is_alive())

    # ---------- config ----------

    def save_cfg(self):
        try:
            self.cfg["threshold"] = int(self.v_threshold.get())
        except (tk.TclError, ValueError):
            pass
        if getattr(self, "_chat_kind", None):
            self._remember_chat_list()
            self.cfg["chat_fill"] = bool(self.v_chat_fill.get())
        core.save_settings(gui=self.cfg)

    def refresh_platform_label(self):
        name = next(l for l, k in PLATFORMS if k == self.cfg["platform"])
        self.lbl_platform.config(text="" if self.cfg["platform"] == "pc" else f"Market: {name}")

    # ---------- layout ----------

    def _open_size(self):
        """The window as big as you left it, if that fits this screen; else a size that suits it."""
        sw, sh = self.winfo_screenwidth() or 0, self.winfo_screenheight() or 0
        w, h = (1440, 860) if sw >= 1800 and sh >= 1000 else (1280, 760) if sw >= 1440 else (1150, 700)
        last = self.cfg.get("window") or {}
        if last.get("w", 0) and last["w"] <= sw and last["h"] <= sh:
            w, h = last["w"], last["h"]
        self.geometry(f"{w}x{h}")
        if last.get("max") and sys.platform == "win32":
            self.state("zoomed")

    def _remember_size(self):
        """For _open_size. Maximized: that, and the size it goes back to stays the last one."""
        w, h, big = self.winfo_width(), self.winfo_height(), self.state() == "zoomed"
        if big:
            self.cfg["window"] = {**(self.cfg.get("window") or {}), "max": True}
        elif (w or 0) > 300 and (h or 0) > 300 and self.state() == "normal":
            self.cfg["window"] = {"w": w, "h": h, "max": False}

    def _build_side(self):
        """The sidebar: every page, in groups, then your own tools; at the bottom Settings, Help and sync."""
        s = self.side = ttk.Frame(self, style="Side.TFrame", padding=(6, 2, 6, 10))
        s.pack(side="left", fill="y")
        self.nav = {}
        low = ttk.Frame(s, style="Side.TFrame")
        low.pack(side="bottom", fill="x")            # packed first: these keep their place in a short window...
        for group, pages in NAV:
            ttk.Label(s, text=group, style="SideHead.TLabel").pack(fill="x")
            for page in pages:
                b = self.nav[page] = ttk.Button(s, text=page, style="Nav.TButton", width=16,
                                                command=lambda p=page: self.go(p))
                b.pack(fill="x")
        self.b_watch = self.nav["Trade Watch"]
        self.b_watch.config(command=lambda: (self.go("Trade Watch"), self._watch_front()))
        ttk.Label(s, text="MY TOOLS", style="SideHead.TLabel").pack(fill="x")
        box = ttk.Frame(s, style="Side.TFrame")
        box.pack(fill="x")
        self._tool_btns = []
        self.tools_tree = None                       # the Organize window's list, while it's open
        self.tool_bar = ttk.Frame(box, style="Side.TFrame")    # a button for each tool you pinned (Organize…)
        self.b_launch = ttk.Button(box, style="Nav.TButton", width=16, command=self.show_launch_menu)
        self.b_launch.pack(side="bottom", fill="x")  # (also packed first: its menu has the tools that don't fit)
        self.tool_bar.pack(fill="x")
        Tooltip(self.b_launch, "Start your own programs, scripts and websites from here")
        ttk.Button(low, text="Settings", style="Nav.TButton", command=lambda: SettingsDialog(self)).pack(fill="x")
        self.b_help = ttk.Button(low, text="Help", style="Nav.TButton", command=self.show_quick_start)
        self.b_help.pack(fill="x")
        self.b_sync = ttk.Button(low, text="Sync AlecaFrame", command=self._aleca_now)
        self.b_sync.pack(fill="x", padx=4, pady=(8, 3))
        Tooltip(self.b_sync, "Gets your stuff, trades and stats from AlecaFrame. AlecaFrame only updates at loading screens, so go to your orbiter "
                             "first.")
        self.lbl_inv = ttk.Label(low, text="", style="SideNote.TLabel")
        self.lbl_inv.pack(fill="x")
        self._nav_pad, self._head_gap = NAV_PAD, HEAD_GAP
        low.lift()                                   # ...but Tab reaches them last
        s.bind("<Configure>", lambda e: self._fit_side())

    def _fit_side(self):
        """Rows closer together when the window is too short for the whole sidebar (small screens, many tools)."""
        s, have, need = self.side, self.side.winfo_height() or 0, self.side.winfo_reqheight() or 0
        rows, tools = len(self.nav) + 3, len(self._tool_btns)
        space = lambda p: 2 * (rows * p + tools * max(0, p - 2))     # (a tool's icon is higher than text, so less around it)
        saved = lambda gap: (len(NAV) + 1) * (HEAD_GAP - gap + (0 if gap else 3))            # by a smaller space around the groups' names
        need += saved(self._head_gap) - space(self._nav_pad)     # without any of it
        pad = next((p for p in range(NAV_PAD, 0, -1) if need + space(p) <= have), 0)
        gap = next((g for g in (HEAD_GAP, 5) if need + space(pad) - saved(g) <= have), 0)    # still too short: the groups closer too
        if have > 100 and (pad, gap) != (self._nav_pad, self._head_gap):
            self._nav_pad, self._head_gap = pad, gap
            ttk.Style(s).configure("SideHead.TLabel", padding=(10, gap, 0, 3 if gap else 0))
            for name in ("Nav", "NavOpen", "NavLive"):
                ttk.Style(s).configure(f"{name}.TButton", padding=(10, pad))
            ttk.Style(s).configure("Tool.TButton", padding=(6, max(0, pad - 2)))

    def _build_head(self):
        """The top of every page, always the same: its name, Mine / All, what the page is for, and on the right
        the big button."""
        self.main = ttk.Frame(self)
        self.main.pack(side="left", fill="both", expand=True)
        h = self.head = ttk.Frame(self.main, padding=(12, 10, 12, 2))
        h.pack(fill="x")
        # the buttons are packed first, so they keep their space in a narrow window
        run = self.run_box = ttk.Frame(h)
        run.pack(side="right")
        self.b_search = ttk.Button(run, text=CHECK, command=self.start, style="Accent.TButton", width=15)
        self.b_search.pack(side="right")
        self.b_stop = ttk.Button(run, text="Stop", command=self.stop, state="disabled")   # only while it runs
        self.head_more = ttk.Frame(h)                # the page's own buttons (_build_head_more), if it has any
        self.lbl_page = ttk.Label(h, text="", style="Page.TLabel")
        self.lbl_page.pack(side="left")
        self.scope_bar = ttk.Frame(h)
        self.b_mine = ttk.Button(self.scope_bar, text="Mine", width=5, command=lambda: self.set_scope(True))
        self.b_all = ttk.Button(self.scope_bar, text="All", width=5, command=lambda: self.set_scope(False))
        self.b_mine.pack(side="left")
        self.b_all.pack(side="left")
        Tooltip(self.b_mine, "Only what you have")
        Tooltip(self.b_all, "Everything, even if you don't have it")
        self._build_head_more()
        # how much the page shows: '60 kinds, 1,073 relics' (one label per tab that has one; _tab_changed swaps them)
        note = lambda: ttk.Label(h, text="", style="Muted.TLabel")
        self.lbl_mine, self.lbl_lookup, self.lbl_count, self.lbl_inv_total = note(), note(), note(), note()
        self.lbl_stats_updated = note()
        self._notes = {TAB_MINE: self.lbl_mine, TAB_LOOKUP: self.lbl_lookup, TAB_PARTS: self.lbl_count,
                       TAB_INV: self.lbl_inv_total, TAB_STATS: self.lbl_stats_updated}
        # "what is this page for" line
        self.tip_bar = ttk.Frame(self.main)
        self.lbl_tip = ttk.Label(self.tip_bar, text="", style="Tip.TLabel", anchor="w")
        x = ttk.Label(self.tip_bar, text="×", style="Tip.TLabel", cursor="hand2")
        x.pack(side="right")
        self.lbl_tip.pack(side="left", fill="x", expand=True)
        x.bind("<Button-1>", lambda e: self.show_tips(False))
        Tooltip(x, "Hide these lines (Settings brings them back)")
        if self.cfg.get("show_tips", True):
            self.tip_bar.pack(fill="x", padx=12, pady=(0, 2))

    def _build_head_more(self):
        """Buttons only some pages have, left of the big one."""
        self._head_boxes = {}
        box = self._head_boxes["Relics"] = ttk.Frame(self.head_more)
        b = ttk.Button(box, text="History…", command=self.open_history)
        b.pack(side="left")
        Tooltip(b, "What changed in your relics: bought, cracked, refined, traded")
        b = self.b_mine_more = ttk.Button(box, text="More ▾", command=self._mine_more_menu)
        b.pack(side="left", padx=(6, 0))
        Tooltip(b, "Share your relics with a friend, compare with theirs, or load a list from a file if you don't have AlecaFrame")
        box = self._head_boxes["Relic Runs"] = ttk.Frame(self.head_more)
        b = ttk.Button(box, text="Host a run…", command=lambda: VrcHostDialog(self, []))
        b.pack(side="left")
        Tooltip(b, "Makes your host message for Vaulted Relic Community (VRC). To host relics, right-click them on Relics")

        box = self._head_boxes["Rivens"] = ttk.Frame(self.head_more)
        self._item_views(box, "Rivens")
        b = ttk.Button(box, text="Check a riven…", command=self.open_check_riven)
        b.pack(side="left", padx=(10, 0))
        Tooltip(b, "Someone's selling a riven? Type it in or use a screenshot to see its grades, if it's a good roll, and what ones like it went for")
        b = ttk.Button(box, text="Picture…", width=8, command=self.open_riven_picture)
        b.pack(side="left", padx=(6, 0))
        Tooltip(b, "Your rivens in one picture with stats, grades and prices, to post where you sell them. Pick the ones you want first (Ctrl+click "
                   "for more than one), or it uses everything in the list")
        for page in ("Sets", "Mods", "Arcanes"):
            box = self._head_boxes[page] = ttk.Frame(self.head_more)
            self._item_views(box, page)

        box = self._head_boxes["Trades"] = ttk.Frame(self.head_more)
        self.b_trade_views = {}
        for view, tip in (("Cards", "Your trades as cards with pictures, day by day"),
                          ("Table", "Your trades as a list with every number. Click a column title to sort"),
                          (TRADE_BEST, "What gets you the most plat per trade, and which of those you have to sell now")):
            b = self.b_trade_views[view] = ttk.Button(box, text=view, command=lambda v=view: self.set_trade_view(v))
            b.pack(side="left")
            Tooltip(b, tip)

        self.view_buttons, self.view_help = {}, {}
        for page, (_key, views, _tips, _help) in VIEW_PAGES.items():
            box, self.view_buttons[page] = self._head_boxes.setdefault(page, ttk.Frame(self.head_more)), {}
            for name, tip in views.items():
                b = self.view_buttons[page][name] = ttk.Button(box, text=name, width=len(name), command=lambda p=page, n=name: self.set_view(p, n))
                b.pack(side="left")
                Tooltip(b, tip)
            self.view_help[page] = help_icon(box, "")
            self.view_help[page].pack(side="left")
        box = self._head_boxes["Listings"] = ttk.Frame(self.head_more)       # (only with listing turned on: _update_head)
        b = ttk.Button(box, text="Pick all", command=lambda: self.listings.pick_all())
        b.pack(side="left")
        Tooltip(b, "Picks everything that would get another price, except the ones where that's far off what it goes for")
        b = self.b_change_prices = ttk.Button(box, text="Change prices…", width=17, command=lambda: self.listings.change())
        b.pack(side="left", padx=(6, 0))
        Tooltip(b, "Puts the new price on the ones you picked. You see the old and new prices first, nothing changes before you say so")

        box = self._head_boxes["Stats"] = ttk.Frame(self.head_more)
        self.b_stat_pages = {}
        for name, tip in STAT_PAGES.items():
            b = self.b_stat_pages[name] = ttk.Button(box, text=name, command=lambda n=name: self._set_stat("stat_page", n))
            b.pack(side="left")
            Tooltip(b, tip)

        box = self._head_boxes["Trade Watch"] = ttk.Frame(self.head_more)
        self.v_watch_own = tk.BooleanVar(value=self.cfg.get("watch_own", False))
        self._tick(box, self.v_watch_own, "In its own window", self._watch_own,
                   "Opens it in its own window, like for a second screen. It keeps running, and next time it opens the same way").pack_configure(padx=(0, 10))
        self.b_watch_run = ttk.Button(box, text="Start", command=self.toggle_trade_watch, style="Accent.TButton", width=15)
        self.b_watch_run.pack(side="left")

    def show_tips(self, on):
        self.cfg["show_tips"] = on
        self.save_cfg()
        if on and not self.tip_bar.winfo_manager():
            self.tip_bar.pack(fill="x", padx=12, pady=(0, 2), after=self.head)
        elif not on:
            self.tip_bar.pack_forget()

    # ---------- pages ----------

    def _is_mine(self, page):
        """Which side of its Mine / All switch a page is on (remembered per page)."""
        return page not in SCOPED or self.cfg.get("scope", {}).get(page, page != "Prime Parts")

    def set_scope(self, mine):
        """The Mine / All switch of the page you're on."""
        page = self._page()
        self.cfg["scope"] = {**self.cfg.get("scope", {}), page: mine}
        if page == "Relics":                         # what you searched for stays in the box
            here, there = (self.v_lookup, self.v_mine_filter) if mine else (self.v_mine_filter, self.v_lookup)
            there.set(here.get())
        elif page == "Prime Parts":
            here, there = (self.v_filter, self.v_inv_find) if mine else (self.v_inv_find, self.v_filter)
            self._inv_filters.setdefault(page, {})["find"] = here.get()
            there.set(here.get())
            here, there = (self.v_parts_under, self.v_inv_under) if mine else (self.v_inv_under, self.v_parts_under)
            self._inv_filters[page]["under"] = here.get()
            there.set(here.get())
        self.go(page)

    def go(self, page):
        """Open a page (the sidebar, or a link from another page), on the side you last had it."""
        mine = self._is_mine(page)
        if page in INV_PAGES and (page != "Prime Parts" or mine):
            tab = TAB_INV
            self._inv_open_page(page, mine)
        else:
            tab = {"Relics": TAB_MINE if mine else TAB_LOOKUP}.get(page) \
                or next(t for t, p in PAGE_OF.items() if p == page)
        self.cfg["page"] = page
        self.nb.select(tab)
        self._tab_changed()

    def set_view(self, page, name):
        """Insights or Planner: one of its views."""
        self.cfg[VIEW_PAGES[page][0]] = name
        self.save_cfg()
        self._tab_changed()

    def open_relic(self, relic):
        """A relic on Relics: Mine when you have it, else All."""
        self.go("Relics")
        have = any(r["relic"] == relic for r in self.mine_rows)
        if self._is_mine("Relics") != have:
            self.set_scope(have)
        (self.v_mine_filter if have else self.v_lookup).set(relic)
        if have and not any(r["relic"] == relic for r in self._mine_visible()):
            good = self.v_mine_good.get()
            for v, empty in ((self.v_mine_good, False), (self.v_only_worth, False), (self.v_mine_under, ""), (self.v_mine_more, ""),
                             (self.v_refine, REFINE_FILTERS[0]), (self.v_mine_vaulted, VAULTED_ANY[0])):       # a filter was hiding it
                v.set(empty)
            self._good_ticked() if good else self._fill_mine()

    def open_item(self, page, name):
        """A part, mod or arcane on its own page: Mine when you have it, else All."""
        self.go(page)
        have = any(r["name"] == name and r["have"] for r in (self._inv_items or {}).values())
        if self._is_mine(page) != have:
            self.set_scope(have)
        self._find_item(name)

    def _find_item(self, name):
        """This in Search, without the filters that would hide it."""
        self.v_inv_find.set(name)
        self._fill_inv()
        if self._inv_items and not self._inv_rows:
            self._inv_hold, good = True, self.v_inv_good.get()       # one refill at the end, not one per filter
            for k, v in self._inv_vars.items():
                if k != "find":
                    v.set(self.INV_ANY[k][0] if k in self.INV_ANY else type(v.get())())
            self._inv_hold = False
            self._good_ticked() if good else self._fill_inv()

    def riven_kind(self, weapon):
        """The riven type of a weapon ('Rifle', 'Melee'...), as far as this PC knows; '' if it doesn't."""
        return self._riven_kinds.get(weapon) or next((r["type"] for r in core.rivens_you_have() if r["weapon"] == weapon and r.get("type")), "")

    def open_set(self, name, slug):
        """A set's own page: Sets, All, with this one picked."""
        self.go("Sets")
        if self._is_mine("Sets"):
            self.set_scope(False)
        self._find_item(name.removesuffix(" Set"))
        tree = self.inv_trees["Sets"]
        if tree.exists(slug):
            tree.selection_set(slug)
            tree.see(slug)

    def _next_page(self, step):
        """Ctrl+Tab / Ctrl+Shift+Tab: the next / previous page."""
        self.go(PAGES[(PAGES.index(self._page()) + step) % len(PAGES)])
        return "break"

    def _where(self):
        """The notebook tab on screen, and on the Inventory tab which of its lists."""
        return self._tab(), self._inv_sub() if self._inv_tab_active() else None

    def _page(self):
        """The name of the page on screen, as in the sidebar."""
        return self._inv_sub() if self._inv_tab_active() else PAGE_OF[self._tab()]

    def _update_head(self):
        """The title, the Mine / All switch, the line under it and the buttons, for the page on screen."""
        page = self._page()
        mine = self._is_mine(page)
        for name, b in self.nav.items():
            live = name == "Trade Watch" and self.trade_watch is not None
            b.config(style="NavOpen.TButton" if name == page else "NavLive.TButton" if live else "Nav.TButton")
        self.lbl_page.config(text=page)
        if page in SCOPED:
            self.b_mine.config(style="ScopeOn.TButton" if mine else "Scope.TButton")
            self.b_all.config(style="Scope.TButton" if mine else "ScopeOn.TButton")
            self.scope_bar.pack(side="left", padx=(14, 0), after=self.lbl_page)
        else:
            self.scope_bar.pack_forget()
        more = page in self._head_boxes and (page != "Listings" or core.listing_on())
        for name, box in self._head_boxes.items():
            if name == page and more:
                box.pack(side="left")
            else:
                box.pack_forget()
        if more:
            self.head_more.pack(side="right", padx=(0, 8), after=self.run_box)
        else:
            self.head_more.pack_forget()             # (an emptied frame would keep its width)
        text, tip = CHECK, PAGE_TIPS.get((page, mine)) or PAGE_TIPS[page]
        if page in ("Stats", "Trade Watch"):
            text = ""                                # nothing to price: Sync AlecaFrame is in the sidebar, Start has its own button
        elif page == "Trade Chat":
            kind = self.v_chat_kind.get()
            if kind == core.RIVEN_KIND:
                text, tip = CHAT_LOAD_RIVENS, CHAT_TIP_RIVENS   # loads from warframe.market, not a price check
            elif kind == core.LISTINGS_KIND:
                text, tip = CHAT_LOAD_LISTINGS, CHAT_TIP_LISTINGS
            elif kind == core.CUSTOM_KIND:
                text, tip = "", CHAT_TIP_CUSTOM                 # nothing to check
        elif page == "Trades" and self._trade_view() == TRADE_BEST:
            tip = TRADE_TIP_BEST
        elif page in VIEW_PAGES:
            view = (self.insights if page == "Insights" else self.planner).view()
            tip = VIEW_PAGES[page][2][view]
            self.view_help[page].set(VIEW_PAGES[page][3][view])
            for name, b in self.view_buttons[page].items():
                b.config(style="ScopeOn.TButton" if name == view else "Scope.TButton")
        self.lbl_tip.config(text=tip)
        if text:
            self.b_search.config(text=text)
            if not self.b_search.winfo_manager():
                self.b_search.pack(side="right")
        else:
            self.b_search.pack_forget()
            self.run_box.config(width=1)             # (the same here)

    # ---------- My tools: the user's own programs / scripts ----------

    def _mine_more_menu(self):
        """Relics > More: the things you do now and then."""
        m = self.mine_more_menu = tk.Menu(self, tearoff=0)
        m.add_command(label="Share my relics…", command=self._share_relics)
        m.add_command(label="Compare with a friend…", command=self._compare_relics)
        m.add_separator()
        m.add_command(label="Load a relic list from a file…", command=self._import_list)
        b = self.b_mine_more
        m.tk_popup(b.winfo_rootx(), b.winfo_rooty() + b.winfo_height())

    def show_launch_menu(self):
        """A menu beside My tools: your programs, Add..., Organize..., then Start all at the bottom."""
        items = self.cfg.setdefault("launchers", [])
        m = self.launch_menu = tk.Menu(self, tearoff=0)
        for it in items:
            m.add_command(label=it["name"], command=lambda it=it: self.launch(it))
        if items:
            m.add_separator()
        else:                                       # first look: say what it's for (greyed, not clickable)
            m.add_command(label="Nothing here yet. Add programs and sites you use a lot", state="disabled")
        m.add_command(label="Add a program or script…", command=self.add_launcher)
        m.add_command(label="Add a website…", command=self.add_website)
        if items:
            m.add_command(label="Organize…", command=self.organize_tools)
        if len(items) > 1:                          # last, away from the programs: hard to hit by mistake
            m.add_separator()
            m.add_command(label="Start all", command=lambda: [self.launch(it) for it in list(items)])
        m.tk_popup(self.b_launch.winfo_rootx() + (self.b_launch.winfo_width() or 0), self.b_launch.winfo_rooty())

    def add_launcher(self):
        path = filedialog.askopenfilename(
            title="Program or script to add to My tools",
            filetypes=[("Programs and scripts", "*.exe *.ahk *.bat *.cmd *.lnk *.py *.pyw"), ("All files", "*.*")])
        if not path:
            return
        path = os.path.normpath(path)
        items = self.cfg.setdefault("launchers", [])
        if not any(it["path"] == path for it in items):
            items.append({"name": os.path.splitext(os.path.basename(path))[0], "path": path, "button": True})
            self.save_cfg()
            self._refresh_tool_buttons()
            self._fill_tools(len(items) - 1)
        self.v_status.set(f"Added {os.path.basename(path)} to My tools.")

    def add_website(self):
        """A small box for a web address (and an optional name)."""
        win = tk.Toplevel(self)
        win.title("Add a website to My tools")
        style_plain(win, PALETTES[current_mode()])
        body = ttk.Frame(win, padding=12)
        body.pack(fill="both", expand=True)
        v_url, v_name = tk.StringVar(), tk.StringVar()
        for row, (label, var) in enumerate([("Address", v_url), ("Name (optional)", v_name)]):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=3)
            e = ttk.Entry(body, textvariable=var, width=46)
            e.grid(row=row, column=1, sticky="we", padx=(8, 0), pady=3)
            e.bind("<Return>", lambda _e: add())
            if row == 0:
                e.focus_set()
        err = ttk.Label(body, style="Muted.TLabel", text="e.g. warframe.market/profile/yourname")
        err.grid(row=2, column=1, sticky="w", padx=(8, 0))
        btns = ttk.Frame(body)
        btns.grid(row=3, column=0, columnspan=2, sticky="e", pady=(10, 0))

        def add():
            if self._save_website(v_url.get(), v_name.get()):
                win.destroy()
            else:
                err.config(text="That doesn't look like a web address.")
        ttk.Button(btns, text="Add", style="Accent.TButton", command=add).pack(side="left", padx=(0, 6))
        ttk.Button(btns, text="Cancel", command=win.destroy).pack(side="left")
        self.website_win = win
        self._website_add = add
        self._website_vars = (v_url, v_name)
        show_window(win)

    def _save_website(self, address, name=""):
        """Add a website to My tools; False if the address isn't one."""
        url = core.web_address(address)
        if not url:
            return False
        items = self.cfg.setdefault("launchers", [])
        name = name.strip() or core.site_name(url)
        if not any(it["path"] == url for it in items):
            items.append({"name": name, "path": url, "button": True})
            self.save_cfg()
            self._refresh_tool_buttons()
            self._fill_tools(len(items) - 1)
        self.v_status.set(f"Added {name} to My tools.")
        return True

    def remove_launcher(self, item):
        items = self.cfg.setdefault("launchers", [])
        if item in items:
            items.remove(item)
            self.save_cfg()
            self._refresh_tool_buttons()
            self._fill_tools()
        self.v_status.set(f"Removed {item['name']} from My tools.")

    def _refresh_tool_buttons(self):
        """A button in the sidebar for each tool you pinned there, in the list's order, and under them the menu."""
        for b in self._tool_btns:
            b.destroy()
        self._tool_btns = []
        items = self.cfg.get("launchers", [])
        for it in items:
            if it.get("button"):
                b = ttk.Button(self.tool_bar, text=clip(self, it["name"], ui_font(10), "0" * 12), style="Tool.TButton",
                               width=12, compound="left", image=self._tool_icon(it), command=lambda it=it: self.launch(it))
                b.pack(fill="x")
                b.bind("<Button-3>", lambda e, it=it: self._tool_icon_menu(it, e.x_root, e.y_root))
                Tooltip(b, f"{'Open' if core.is_web_address(it['path']) else 'Start'} {it['name']}  ({it['path']})")
                self._tool_btns.append(b)
        if not self._tool_btns:
            self.tool_bar.config(height=1)               # an emptied frame keeps its last height otherwise
        self.b_launch.config(text="Add a tool ▸" if not items else
                             "Add / organize ▸" if len(self._tool_btns) == len(items) else "More tools ▸")
        self.after_idle(self._fit_side)

    def _tool_icon(self, it):
        """The picture on a tool's button: the icon you chose, else its program's own, else a mark (tool_marks)."""
        made = self.__dict__.setdefault("_tool_pics", {})            # (Tk doesn't keep them)
        size = max(16, round((self.winfo_fpixels("1i") or 96) / 4))
        web = core.is_web_address(it["path"])
        for path in (it.get("icon"), None if web else it["path"]):
            if path and path not in made:
                data = core.tool_icon(path, size)
                made[path] = tk.PhotoImage(master=self, data=base64.b64encode(data)) if data else None
            if path and made[path]:
                return made[path]
        mode = current_mode()
        if mode not in made:
            made[mode] = tool_marks(self, PALETTES[mode], size)
        return made[mode][1 if web else 0]

    def _tool_icon_menu(self, it, x, y):
        """Right-click on a tool's button, or Organize… > Icon: another icon for it, or its own again."""
        m = self.tool_icon_menu = tk.Menu(self, tearoff=0)
        m.add_command(label="Choose an icon…", command=lambda: self.choose_tool_icon(it))
        m.add_command(label="Use its own icon", state="normal" if it.get("icon") else "disabled",
                      command=lambda: self._set_tool_icon(it, None))
        m.tk_popup(x, y)

    def choose_tool_icon(self, it):
        path = filedialog.askopenfilename(
            title=f"Icon for {it['name']}", initialdir="" if core.is_web_address(it["path"]) else os.path.dirname(it["path"]),
            filetypes=[("Icons and programs", "*.ico *.exe *.dll *.lnk"), ("All files", "*.*")])
        if not path:
            return
        path = os.path.normpath(path)
        if core.tool_icon(path, 24) is None:
            return messagebox.showinfo("Reliquary", f"{os.path.basename(path)} doesn't have an icon. Pick an .ico file, or a program that has the "
                                                    "icon you want.")
        self._set_tool_icon(it, path)

    def _set_tool_icon(self, it, path):
        it.pop("icon", None)
        if path:
            it["icon"] = path
        self._tools_changed(None)

    def organize_tools(self):
        """My tools > Organize…: order, names, which are pinned to the sidebar, remove."""
        if self.tools_tree is not None:
            try:
                if self.tools_win.winfo_exists():        # already open: bring it forward
                    self.tools_win.lift()
                    self.tools_win.focus_set()
                    return
            except tk.TclError:
                pass
        win = self.tools_win = tk.Toplevel(self)
        win.title("My tools")
        win.geometry("700x380")
        style_plain(win, PALETTES[current_mode()])
        body = ttk.Frame(win, padding=10)
        body.pack(fill="both", expand=True)
        ttk.Label(body, style="Muted.TLabel", text="The menu uses this order. Pinned tools get their own button in the sidebar.") \
            .pack(anchor="w", pady=(0, 6))
        bar = ttk.Frame(body)
        bar.pack(side="bottom", fill="x", pady=(8, 0))
        for text, cmd in [("▲ Up", lambda: self.tool_move(-1)), ("▼ Down", lambda: self.tool_move(1)),
                          ("Pin / unpin", self.tool_toggle_button), ("Remove", self.tool_remove),
                          ("Add…", self.add_launcher), ("Add website…", self.add_website)]:
            ttk.Button(bar, text=text, command=cmd).pack(side="left", padx=(0, 6))
        ttk.Button(bar, text="Close", command=win.destroy).pack(side="right")
        ren = ttk.Frame(body)
        ren.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Label(ren, text="Name").pack(side="left")
        self.v_tool_name = tk.StringVar()
        e = ttk.Entry(ren, textvariable=self.v_tool_name, width=30)
        e.pack(side="left", padx=6)
        e.bind("<Return>", lambda _e: self.tool_rename())
        ttk.Button(ren, text="Rename", command=self.tool_rename).pack(side="left")
        self.b_tool_icon = ttk.Button(ren, text="Icon ▾", command=self._organize_icon)
        self.b_tool_icon.pack(side="left", padx=6)
        Tooltip(self.b_tool_icon, "The icon on its button: its own, or one you pick")
        self.tools_tree = self._tree(body, TOOL_COLS, sortable=False, copyable=False)
        self.tools_tree.bind("<<TreeviewSelect>>", lambda _e: self.v_tool_name.set(
            (self._tool_item() or {}).get("name", "")))
        self._fill_tools(0)
        show_window(win)

    def _fill_tools(self, select=None):
        t = self.tools_tree
        if t is None:
            return
        try:
            keep = self._tool_index() if select is None else select
            t.delete(*t.get_children())
            items = self.cfg.get("launchers", [])
            for i, it in enumerate(items):
                t.insert("", "end", iid=f"t{i}", values=(it["name"], "✓" if it.get("button") else "", it["path"]))
            if items and keep is not None:
                keep = max(0, min(keep, len(items) - 1))
                t.selection_set(f"t{keep}")
                self.v_tool_name.set(items[keep]["name"])
        except tk.TclError:                          # the window was closed
            self.tools_tree = None

    def _tool_index(self):
        sel = self.tools_tree.selection() if self.tools_tree is not None else ()
        return int(sel[0][1:]) if sel else None

    def _tool_item(self):
        i = self._tool_index()
        items = self.cfg.get("launchers", [])
        return items[i] if i is not None and i < len(items) else None

    def _tools_changed(self, select):
        self.save_cfg()
        self._refresh_tool_buttons()
        self._fill_tools(select)

    def tool_move(self, step):
        items, i = self.cfg.get("launchers", []), self._tool_index()
        if i is not None and 0 <= i + step < len(items):
            items[i], items[i + step] = items[i + step], items[i]
            self._tools_changed(i + step)

    def tool_toggle_button(self):
        it, i = self._tool_item(), self._tool_index()
        if it:
            it["button"] = not it.get("button")
            self._tools_changed(i)

    def _organize_icon(self):
        it, b = self._tool_item(), self.b_tool_icon
        if it:
            self._tool_icon_menu(it, b.winfo_rootx(), b.winfo_rooty() + b.winfo_height())

    def tool_rename(self):
        it, name = self._tool_item(), self.v_tool_name.get().strip()
        if it and name:
            it["name"] = name
            self._tools_changed(self._tool_index())

    def tool_remove(self):
        it = self._tool_item()
        if it:
            self.remove_launcher(it)

    def launch(self, item):
        """Open it the way double-clicking would: .ahk with AutoHotkey, .exe, shortcuts, ..."""
        path = item["path"]
        if core.is_web_address(path):                # a website: the default browser
            webbrowser.open(path)
            self.v_status.set(f"Opened {item['name']}.")
            return
        if not os.path.exists(path):
            if messagebox.askyesno("Reliquary", f"{item['name']} isn't there anymore:\n{path}\n\nRemove it from My tools?"):
                self.remove_launcher(item)
            return
        try:
            os.startfile(path)  # Windows only
        except (AttributeError, OSError) as ex:
            return messagebox.showerror("Reliquary", f"Couldn't start {item['name']}:\n{path}\n\n{ex}")
        self.v_status.set(f"Started {item['name']}.")

    def show_quick_start(self):
        win = show_help(self, QUICK_START, title="Reliquary - Quick start", middle=True)
        if not self.cfg.get("seen_intro"):
            self.cfg["seen_intro"] = True
            self.save_cfg()
        return win

    def _tree(self, parent, cols, sortable=True, groups=False, multi=False, copyable=True, stripes=True, give_way=(),
              rows=10):
        """groups=True: rows can hold rows underneath, opened with the ▸ arrow in a narrow first column.
        multi=True: several rows can be selected (Ctrl / Shift + click, Ctrl+A).
        rows: how many it asks room for (what's inside a relic: six parts).
        copyable: a table of parts / relics gets a right-click menu to copy them or send them to Trade Chat."""
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        # parts get their type's icon in front, relics their era's (the first column, Tk's tree column)
        icons = None if groups else "part" if cols in (PART_COLS, LOOKUP_PART_COLS, SOON_COLS, self.INV_COLS["Prime Parts"]) else \
            "relic" if cols in (RELIC_COLS, MINE_COLS, LOOKUP_COLS, STOCK_COLS) else None
        blanks = [f"~{n}" for n in range(sum(c[3] == "w" and not c[4] for c in cols))] + ["~end"]       # (_spaced)
        t = ttk.Treeview(frame, columns=[c[0] for c in cols] + blanks,
                         show="tree headings" if groups or icons else "headings",
                         selectmode="extended" if multi else "browse", height=rows,
                         **({"style": "Icon.Treeview"} if icons else {}))
        if multi:
            t.bind("<Control-a>", lambda e: (t.selection_set(t.get_children("")), "break")[1])
        if groups:
            t.column("#0", width=26, minwidth=26, stretch=False)
        if icons:
            t.column("#0", width=ICON_ROW + 6, minwidth=ICON_ROW + 6, stretch=False, anchor="center")
            t.heading("#0", text="")
        t._heads = {c[0]: c[1] for c in cols}
        t._numeric = {c[0] for c in cols if c[4]}
        for cid, head, w, anchor, numeric in cols:
            anchor = "e" if numeric and anchor != "w" else anchor        # numbers line up on the right, easier to compare
            cmd = (lambda tr=t, c=cid, n=numeric: self._sort(tr, c, n)) if sortable else ""
            # heading uses the same alignment as its values, so titles sit right above their column:
            # short values are centred, long names ("w") are left-aligned with a left-aligned title
            t.heading(cid, text=head, command=cmd, anchor=anchor)
            t.column(cid, width=w, anchor=anchor, stretch=False)      # _fit shares out the width
        for cid in blanks:
            t.column(cid, width=NUM_GAP, minwidth=0, stretch=False)
        sb = ttk.Scrollbar(frame, orient="vertical", command=t.yview)

        def scrolled(first, last):                       # no scrollbar while every row is in view
            sb.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                sb.pack_forget()
            elif not sb.winfo_manager():
                sb.pack(side="right", fill="y", before=t)    # before the table, or a wide one leaves it no room
        t.configure(yscrollcommand=scrolled)
        t._scrolled = scrolled
        t.pack(side="left", fill="both", expand=True)
        t._col_ids = [c[0] for c in cols]
        t._want = {c[0]: c[2] for c in cols}             # the widths above, or what you dragged them to
        t._text = {c[0] for c in cols if c[3] == "w"}
        t._left = set(t._text)                           # (_text is without the ones you dragged)
        t._show = t._col_ids                             # the columns the page wants (_show_cols)
        t.configure(displaycolumns=t._show)
        t._fixed = set()                                 # the ones you dragged to a width
        t._fit_at = 0                                    # how wide it was at the last _fit
        t._most = {}                                     # {column: the widest it gets}; what's left goes to "fill"
        t._give_way = give_way or next((g for c, g in GIVE_WAY if c is cols), ())
        t._side = ICON_ROW + 6 if icons else 26 if groups else 0
        # (a few pixels: that's the table's own border. A window as big as what's in it would grow with every fit)
        t.bind("<Configure>", lambda e, tr=t: self._fit(tr) if abs(e.width - tr._fit_at) > 4 else None, add="+")
        t.bind("<ButtonRelease-1>", lambda e, tr=t: self._dragged(tr), add="+")
        if stripes or icons:
            plain_insert = t.insert
            key_col = t._col_ids.index("name" if icons == "part" else "relic") if icons else None

            def insert(parent, index, iid=None, **kw):
                if stripes and parent == "" and index == "end" and len(t.get_children("")) % 2:
                    kw["tags"] = tuple(kw.get("tags") or ()) + ("stripe",)   # every other row faintly shaded
                row = plain_insert(parent, index, iid=iid, **kw)
                if icons:
                    img = self.art.list_icon(icons, (kw.get("values") or ("",) * len(cols))[key_col])[1]
                    if img is not None:                  # not downloaded yet: _art_landed adds it later
                        t.item(row, image=img)
                return row
            t.insert = insert
            if stripes:
                self._striped.append(t)
        if icons:
            t._icons = icons
            self._icon_trees.append(t)
        # Trade Watch, History... closed: their tables are gone, and coloring one that's gone is an error
        t.bind("<Destroy>", lambda e, tr=t: self._forget_tree(tr), add="+")
        t._name_col = next((c[0] for c in cols if c[0] in ("name", "relic")), None) if copyable else None
        if t._name_col:
            t.bind("<Button-3>", lambda e, tr=t: self._row_menu(tr, e))
        if "outlook" in t._col_ids:                      # hover an Outlook cell: why (core.outlook's explanation)
            t._why, t._tip, t._tip_key = {}, None, None
            t.bind("<Motion>", lambda e, tr=t: self._outlook_tip(tr, e), add="+")
            t.bind("<Leave>", lambda e, tr=t: self._outlook_tip(tr, None), add="+")
        t._empty = ttk.Label(frame, text="", style="Empty.TLabel", justify="center")   # see _set_empty
        t.box = frame  # the frame holding table + scrollbar, to hide / show the whole thing
        t.frame = frame                                  # to hide / show the whole table
        return t

    def _forget_tree(self, tree):
        for trees in (self._striped, self._icon_trees):
            if tree in trees:
                trees.remove(tree)

    def _show_cols(self, tree, cols):
        """The columns a page wants on a table right now (_fit may leave some out in a narrow window)."""
        if list(cols) != list(tree._show):
            tree._show = list(cols)
            tree.configure(displaycolumns=tree._show)
            self._fit(tree)

    @staticmethod
    def _shown_cols(tree):
        cols = tree.cget("displaycolumns")
        return tree._col_ids if not cols or "#all" in cols else [c for c in cols if c[0] != "~"]

    @staticmethod
    def _col_at(tree, x):
        """The id of the column at x (as in a mouse event), or None: not on one, or on an empty one."""
        cols, n = list(tree.cget("displaycolumns") or tree._col_ids), tree.identify_column(x).lstrip("#")
        cid = cols[int(n) - 1] if n.isdigit() and 0 < int(n) <= len(cols) else "~"      # (#0: the picture or the arrow)
        return None if cid[0] == "~" else cid

    @staticmethod
    def _spaced(tree, cols):
        """These columns, with a thin empty one between a number and the text beside it."""
        out, n = [], 0
        for k, c in enumerate(cols):
            if k and c in tree._left and cols[k - 1] in tree._numeric:
                out.append(f"~{n}")
                n += 1
            out.append(c)
        return out

    def _fit(self, tree):
        """Share a table's width out over its columns: the text ones get what the numbers leave, and shrink a bit
        when the window is narrow. Not enough even then: the least needed columns are left out (GIVE_WAY), or
        the last ones would end up outside the window. In a wide window they stay close together (TEXT_MOST), with the
        rest of the table empty."""
        want, tree._fit_at = tree._want, tree.winfo_width() or 0
        whole = tree._fit_at - tree._side - 2
        if whole < 200:                              # not on screen yet
            return
        cols, spare = list(tree._show), [c for c in tree._give_way if c in tree._show]
        if "sell" in cols:                           # then why it's good to sell matters more than these
            spare += [c for c in reversed(cols[1:]) if c not in spare and c not in ("sell", "spare", "price", "best", "int", "low")]
        while True:
            room = whole - NUM_GAP * (len(self._spaced(tree, cols)) - len(cols))
            soft = [c for c in cols if c in tree._text] or cols       # a table of numbers only: all of them
            k = (room - sum(want[c] for c in cols if c not in soft)) / sum(want[c] for c in soft)
            if k >= 0.92 or not spare:
                break
            cols.remove(spare.pop(0))
        k = max(0.5, k)
        most = lambda c: tree._most.get(c) or int(want[c] * LONG_COLS.get(c, TEXT_MOST))
        width = {c: min(int(want[c] * k), most(c)) if c in soft else want[c] for c in cols}
        rest = room - sum(width.values())
        if "fill" in width:
            width["fill"] = max(1, rest + width["fill"])
        elif rest > 0:                               # the text columns are as wide as they get: the others a bit wider too
            more = [c for c in cols if c not in soft and c not in tree._fixed]
            part = min(NUM_MOST - 1, rest / (sum(want[c] for c in more) or 1))
            width.update({c: int(want[c] * (1 + part)) for c in more})
            width["~end"] = max(0, room - sum(width.values()))
        shown = self._spaced(tree, cols) + ["~end"] * bool(width.get("~end"))
        if shown != list(tree.cget("displaycolumns") or ()):
            tree.configure(displaycolumns=shown)
        for c in shown:
            tree.column(c, width=width.get(c, NUM_GAP))
        tree._fitted = {c: tree.column(c, "width") for c in shown}

    def _dragged(self, tree):
        """You dragged a column's edge: that's its width from now on, and the others share the rest."""
        fitted = vars(tree).get("_fitted") or {}
        moved = [c for c in fitted if tree.column(c, "width") != fitted[c]]
        for c in moved:
            if c[0] != "~":                          # (an empty one goes back to what it was)
                tree._want[c] = tree.column(c, "width")
                tree._text.discard(c)
                tree._fixed.add(c)
        if moved:
            self._fit(tree)

    def _outlook_tip(self, tree, e):
        """Show the explanation for the Outlook cell under the mouse (e None: the mouse left the table)."""
        key = text = None
        if e is not None:
            iid, cid = tree.identify_row(e.y), self._col_at(tree, e.x)
            text = tree._why.get(iid) if cid == "outlook" else None
            key = (iid, cid) if text else None
        if key == tree._tip_key:
            return
        if tree._tip is not None:
            tree._tip.destroy()
        tree._tip, tree._tip_key = None, key
        if text:
            tip = tree._tip = tk.Toplevel(tree)
            tip.wm_overrideredirect(True)
            tip.attributes("-topmost", True)
            tip.wm_geometry(f"+{e.x_root + 14}+{e.y_root + 18}")
            pal = PALETTES[current_mode()]
            tk.Label(tip, text=text, justify="left", background=pal["tip_bg"], foreground=pal["fg"],
                     relief="solid", borderwidth=1, wraplength=380, padx=6, pady=4).pack()

    def _list_bar(self, parent, help_text, var=None, tip=None):
        """The row above every list (FilterBar): Search first, then the page's own filters."""
        bar = FilterBar(parent, help_text)
        bar.pack(fill="x", pady=(6, 8))
        if var is not None:
            f = bar.box()
            ttk.Label(f, text="Search").pack(side="left")
            bar.entry = ttk.Entry(f, textvariable=var, width=20)
            bar.entry.pack(side="left", padx=(6, 0))
            if tip:
                Tooltip(bar.entry, tip)
        return bar

    @staticmethod
    def _pick(parent, var, values, on_change=None, tip=None, width=None, label=""):
        """A drop-down filter: in a box of its own on a list bar, or inside a box that's given."""
        f = parent.box() if isinstance(parent, FilterBar) else parent
        if label:
            ttk.Label(f, text=label).pack(side="left", padx=(0, 6))
        cb = ttk.Combobox(f, textvariable=var, values=values, state="readonly",
                          width=width or max(len(v) for v in values) + 1)
        cb.pack(side="left")
        if on_change:
            cb.bind("<<ComboboxSelected>>", lambda e: on_change())
        if tip:
            Tooltip(cb, tip)
        return cb

    @staticmethod
    def _tick(parent, var, text, on_change=None, tip=None):
        """A tick-box filter, placed like _pick's."""
        f = parent.box() if isinstance(parent, FilterBar) else parent
        cb = ttk.Checkbutton(f, text=text, variable=var, **({"command": on_change} if on_change else {}))
        cb.pack(side="left")
        if tip:
            Tooltip(cb, tip)
        return cb

    def _worth_box(self, bar, least, under, note="", show=True):
        """'Worth at least [30] under [  ] plat', the same on every page: an empty box doesn't count. least, under: what's
        in them. note: what else to say about the first."""
        f = bar.box(show)
        ttk.Label(f, text="Worth at least").pack(side="left")
        sp = f.least = ttk.Spinbox(f, from_=5, to=10000, increment=5, textvariable=least, width=5)
        sp.pack(side="left", padx=(6, 4))
        Tooltip(sp, f"Only shows what sells for this or more. Empty = everything.{note}\n{STEADY_HELP}")
        ttk.Label(f, text="under").pack(side="left", padx=(2, 0))
        e = ttk.Entry(f, textvariable=under, width=5)
        e.pack(side="left", padx=(6, 4))
        Tooltip(e, "Only shows what sells for less than this. Empty = no limit.\nIf it's lower than the first number, the first one doesn't count.")
        ttk.Label(f, text="plat").pack(side="left")
        return f

    def _copies_box(self, bar, more, tip="e.g. 5 = you have 6 or more", show=True):
        """'More than [  ] copies', the same on every page: an empty box doesn't count."""
        f = bar.box(show)
        ttk.Label(f, text="More than").pack(side="left")
        e = ttk.Entry(f, textvariable=more, width=4)
        e.pack(side="left", padx=(6, 4))
        Tooltip(e, tip)
        ttk.Label(f, text="copies").pack(side="left")
        return f

    def _minimum_box(self, bar, on, under, show=True):
        """_worth_box with your minimum in it: one number for Relics and Prime Parts, that Trade Watch goes by too. on: a
        variable, False while the page's box is empty. Your minimum is then still the last number that was in it."""
        least, was, busy = tk.StringVar(), [str(self.v_threshold.get())] * 2, []       # was: the text, your minimum

        def follow(*_):                                  # it's another number, or off, by something else than typing here
            if not busy:
                busy.append(1)
                was[:] = [str(self.v_threshold.get())] * 2
                least.set(was[0] if on.get() else "")
                busy.clear()

        def typed(*_):
            text = least.get().strip()
            if busy or not (text.isdigit() and int(text) or not text):       # (half-typed)
                return
            busy.append(1)
            if text and not was[0].startswith(text):     # (the 4 left of 40 while you empty the box isn't your minimum)
                was[1] = text
            was[0] = text
            self.v_threshold.set(int(text or was[1]))
            on.set(bool(text))
            busy.clear()
        least.trace_add("write", typed)
        f = self._worth_box(bar, least, under, " Relics and Prime Parts use the same number", show)
        f.least.bind("<Return>", lambda e: self.start())
        for v in (self.v_threshold, on):
            v.trace_add("write", follow)
        follow()
        return f

    def _inside_box(self, bar, key, default, refill):
        """'Show what's inside': the pane under a list with the clicked relic's parts, remembered per page.
        Returns its variable, and what to call with the PanedWindow and the pane once they're built."""
        var = tk.BooleanVar(value=self.cfg.get(key, default))
        box = self._tick(bar, var, "Show what's inside")

        def attach(paned, pane):
            box.config(command=lambda: self._toggle_pane(key, paned, pane, var.get(), refill))
            if var.get():
                paned.add(pane, weight=0)
        return var, attach

    def _build_parts_tab(self):
        """Prime Parts > All: what every part sells for, with the clicked part's card and relics beside it."""
        pw = ttk.PanedWindow(self.nb, orient="horizontal")
        self.nb.add(pw, text="Prime Parts")

        left = ttk.Frame(pw)
        self.v_filter = tk.StringVar()
        self.v_filter.trace_add("write", lambda *_: self._fill_parts())
        bar = self._list_bar(left, PART_HELP, self.v_filter, "Type part of a name. Finds parts under your min too (grey)")
        self.v_parts_vaulted = tk.StringVar(value=VAULTED_ANY[0])
        self._pick(bar, self.v_parts_vaulted, VAULTED_ANY, self._fill_parts,
                   "Not vaulted = you can still farm at least one relic that has it")
        self.v_parts_under = tk.StringVar(value="")
        self.v_parts_worth = tk.BooleanVar(value=True)     # False: the box is empty, so it's every part
        for v in (self.v_parts_under, self.v_parts_worth):
            v.trace_add("write", lambda *_: self._fill_parts())
        self._minimum_box(bar, self.v_parts_worth, self.v_parts_under)
        self.parts = self._tree(left, PART_COLS)
        self.parts.bind("<<TreeviewSelect>>", lambda e: self.all_pane.picked() if self.parts.selection() else self._fill_relics())
        self.parts.bind("<Double-1>", self._open_market)
        pw.add(left, weight=1)

        self.v_hide_vaulted = tk.BooleanVar(value=False)
        self.all_pane = PartPane(pw, self, self.v_filter, self._fill_relics)
        self.all_pane.tree = self.parts

    def _build_mine_tab(self):
        """Relics > Mine: every relic you own."""
        tab = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(tab, text="Relics, Mine")
        top = ttk.Frame(tab)
        self.v_mine_filter = tk.StringVar()
        self.v_mine_filter.trace_add("write", lambda *_: self._fill_mine())
        bar = self._list_bar(
            top, "Every relic you have, as of the last sync. You see the saved prices, Check prices gets live ones.\n\n"
                 "Int / Exc / Flaw / Rad = how many you have at each refinement.\n\n"
                 "Worth at least = only shows relics with a part worth that much. Empty it to see all of them, the ones worth it are green.\n\n"
                 "Avg/crack = what you get on average from cracking one. A Rare part only drops 2% of the time from an Intact relic (10% Radiant), "
                 "so a relic with a 50p Rare can get you less per crack than one with a 30p Common. Compare Avg/crack with Avg Rad to see if it's "
                 f"worth spending the void traces.\n\n{core.THIN_NOTE}. An * on Avg/crack means at least one of the parts has one.\n\n"
                 f"{SELL_HELP_RELICS}",
            self.v_mine_filter, SEARCH_TIP + "\n"
            "Add:  >30 = best part 30p+  ·  int / exc / flaw / rad  ·  vaulted / unvaulted / resurgence\n"
            "e.g.  lith >30 rad")
        self.v_refine = tk.StringVar(value=REFINE_FILTERS[0])
        self._pick(bar, self.v_refine, REFINE_FILTERS, self._fill_mine,
                   "Only relics you have at this refinement")
        self.v_mine_vaulted = tk.StringVar(value=VAULTED_ANY[0])
        self._pick(bar, self.v_mine_vaulted, VAULTED_ANY, self._fill_mine)
        self.v_only_worth = tk.BooleanVar(value=True)      # what you want most of the time (False: the box is empty)
        self.v_mine_under, self.v_mine_more = tk.StringVar(value=""), tk.StringVar(value="")
        for v in (self.v_mine_under, self.v_mine_more, self.v_only_worth):
            v.trace_add("write", lambda *_: self._fill_mine())
        self._minimum_box(bar, self.v_only_worth, self.v_mine_under)
        # d, Dec 24: "it'd be good to have an option for "more than x copies" in the my relics tab too"
        self._copies_box(bar, self.v_mine_more, "e.g. 5 = you have 6 or more. With a refinement picked it only counts those")
        self.v_mine_good = tk.BooleanVar(value=False)
        self._tick(bar, self.v_mine_good, SELL, on_change=self._good_ticked,
                   tip="Only relics that are selling high right now, best first. The ⓘ says how it picks them")
        self.v_show_inside, attach = self._inside_box(bar, "mine_inside", False, self._fill_contents)

        self.mine = self._tree(top, MINE_COLS, multi=True)
        self.mine.bind("<<TreeviewSelect>>", lambda e: self._fill_contents())
        self.mine.bind("<Double-1>", lambda e: None)
        tab.add(top, weight=3)

        bot = self.mine_bot = ttk.Frame(tab)
        self.mine_pw = tab
        self.lbl_contents = ttk.Label(bot, text="Click a relic to see what's in it", font=ui_font(10, "bold"))
        self.lbl_contents.pack(anchor="w", pady=4)
        self.contents = self._tree(bot, LOOKUP_PART_COLS, rows=6)
        self.contents.bind("<Double-1>", self._open_content_part)
        attach(tab, bot)

    def _build_lookup_tab(self):
        """Relics > All: every relic there is, or the ones you search for (their prices checked live)."""
        tab = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(tab, text="Relics, All")

        top = ttk.Frame(tab)
        self.v_lookup = tk.StringVar()
        bar = self._list_bar(
            top, "Thinking about buying a relic? Search for it. Type a code to see every relic with that code (Lith C6, Meso C6, ...), or the full "
                 "name for just one.\n\nYou can also search for a part, frame or weapon: 'chroma' shows every relic with a Chroma Prime part "
                 "('Matches' says which), 'chroma systems' only the ones with systems, 'axi chroma' only Axi relics.\n\n"
                 "It searches while you type. You see the saved prices first, and anything older than 2 hours gets checked live (watch the "
                 "'Checked' column). Check prices gets all of them live.\n\n"
                 "Avg/crack = what you get on average from cracking one. That's a good guide for what the relic is worth.\n\n"
                 "Pay up to = the most you can pay per relic (and for 6) and still get a Good deal, same rule as on Trades. It's mostly about the "
                 "best part: 24p of best part for every 3p you pay. A third of it is the average per crack compared to other relics with the same "
                 "best part. Two good parts or a good common = a bit more, one good part and junk = a bit less. It's never more than the average "
                 f"per crack.\n\n{core.THIN_NOTE}.", self.v_lookup, SEARCH_TIP)
        e = self.lookup_entry = bar.entry
        e.bind("<Return>", lambda ev: self._lookup_now())
        self._lookup_job, self._last_lookup_query, self._worker_kind = None, None, None
        self.v_lookup.trace_add("write", lambda *_: self._lookup_typed())
        self.v_lookup_vaulted = tk.StringVar(value=VAULTED_ANY[0])
        self._pick(bar, self.v_lookup_vaulted, VAULTED_ANY, self._fill_lookup)
        self.v_lookup_inside, attach = self._inside_box(bar, "lookup_inside", True, self._fill_lookup_parts)
        self.lookup = self._tree(top, LOOKUP_COLS, multi=True)
        self.lookup.bind("<<TreeviewSelect>>", lambda e: self._fill_lookup_parts())
        tab.add(top, weight=3)

        bot = ttk.Frame(tab)
        self.lbl_lookup_parts = ttk.Label(bot, text="Click a relic to see what's in it", font=ui_font(10, "bold"))
        self.lbl_lookup_parts.pack(anchor="w", pady=4)
        self.lookup_parts = self._tree(bot, LOOKUP_PART_COLS, rows=6)
        self.lookup_parts.bind("<Double-1>", self._open_lookup_part)
        attach(tab, bot)
        self.lookup_rows = []

    def _lookup_typed(self):
        """Relics > All: what matches shows at once from saved prices, and is checked live a moment after typing
        stops (each keystroke restarts the wait). Nothing typed: every relic there is, best first."""
        if self._lookup_job:
            self.after_cancel(self._lookup_job)
            self._lookup_job = None
        query, d = self.v_lookup.get().strip(), self._data
        if len(query) >= 2:
            if query != self._last_lookup_query:
                self._lookup_job = self.after(LOOKUP_DELAY_MS, self._lookup_auto)
                if d:
                    names = core.find_relics(query, d["contents"])
                    self._lookup_matches = core.relic_item_matches(query, {n: d["contents"][n] for n in names})
                    self.lookup_rows = self._relic_rows(names)
        elif not query:
            self._last_lookup_query, self._lookup_matches = None, {}
            self.lookup_rows = sorted(self._relic_rows(d["contents"]), key=lambda r: -(r["price"] or 0)) if d else []
        self._fill_lookup()

    def _relic_rows(self, names):
        """relic_report rows for `names` from saved prices (instant, no requests)."""
        d, owned = self._data, core.current_inventory()[0]
        return core.relic_report({n: owned.get(n, 0) for n in names}, d["contents"], d["catalogue"], d["platform"],
                                 self.cfg["by"], self.cfg["threshold"])

    def _lookup_auto(self):
        self._lookup_job = None
        query = self.v_lookup.get().strip()
        if not self._lookup_tab_active() or len(query) < 2 or query == self._last_lookup_query:
            return
        if self._busy():
            if self._worker_kind == "lookup":
                self.stop_evt.set()          # an earlier lookup is still updating: replace it
            self._lookup_job = self.after(250, self._lookup_auto)  # try again once it has stopped
            return
        self.start(typed=True)

    def _lookup_now(self):
        """Enter: check what's typed straight away."""
        if self._lookup_job:
            self.after_cancel(self._lookup_job)
            self._lookup_job = None
        if self.v_lookup.get().strip():
            self.start()

    def _theme_history(self, p):
        if self.history is not None:
            self.history.tag_configure("band0", background=p["field"])
            self.history.tag_configure("band1", background=p["band"])
            self.history.tag_configure("start", foreground=p["muted"])

    def open_history(self):
        """Relics > History…: what changed in your relics each update, in its own window."""
        if self.history is not None:
            try:
                self.history_win.lift()
                self.history_win.focus_set()
                return
            except tk.TclError:
                self.history = None
        win = self.history_win = tk.Toplevel(self)
        win.title("Reliquary - relic history")
        win.geometry("1000x640")

        def close():
            self.history = None
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda e: close())
        tab = ttk.PanedWindow(win, orient="vertical")
        tab.pack(fill="both", expand=True, padx=8, pady=8)
        top = ttk.Frame(tab)
        bar = ttk.Frame(top)
        bar.pack(fill="x", pady=6)
        ttk.Label(bar, text="Search").pack(side="left")
        self.v_hist_filter = tk.StringVar()
        self.v_hist_filter.trace_add("write", lambda *_: self._fill_history())
        ttk.Entry(bar, textvariable=self.v_hist_filter, width=20).pack(side="left", padx=4)
        ttk.Label(bar, text="e.g.  A1   ·   Axi   ·   cracked   ·   traded", style="Muted.TLabel").pack(side="left", padx=8)
        help_icon(bar, "Every time your relics update (Sync AlecaFrame or a relic list file), each relic that changed gets a row.\n\n"
                       "Bought 30 → +30. Used in a run → −1. Refined (AlecaFrame only) → 0 with something like 'refined: Radiant +1, Intact −1'.\n\n"
                       "What happened: 'Traded' if it matches one of your trades in AlecaFrame. Anything else you got is 'Reward' (missions, relic "
                       "packs, ...) and anything else you lost is 'Cracked'. It needs your AlecaFrame token in Settings to know your trades, "
                       "without it everything you buy looks like a reward. One update can have both, like 'Traded +6, Reward +2'.\n\n"
                       "Rows from the same update have the same background. Click a column title to sort, or search to see one relic's history.\n\n"
                       "Best part = Steady price of the best part in that relic. Click a row to see every part. Prices older than 2 hours get "
                       "checked again.\n\nAlecaFrame only updates at loading screens, so go to your orbiter before you sync.") \
            .pack(side="left")
        ttk.Button(bar, text="Close", command=close).pack(side="right")
        ttk.Button(bar, text="Export CSV", command=self._export_history).pack(side="right", padx=4)
        ttk.Button(bar, text="Clear history", command=self._clear_history).pack(side="right")
        self.lbl_hist_count = ttk.Label(bar, text="")
        self.lbl_hist_count.pack(side="right", padx=8)
        self.history = self._tree(top, HISTORY_COLS, stripes=False)
        self.history.bind("<<TreeviewSelect>>", lambda e: self._on_history_select())
        tab.add(top, weight=3)

        bot = ttk.Frame(tab)
        self.lbl_hist_parts = ttk.Label(bot, text="Click a row to see what's in that relic", font=ui_font(10, "bold"))
        self.lbl_hist_parts.pack(anchor="w", pady=4)
        self.hist_parts = self._tree(bot, LOOKUP_PART_COLS, rows=6)
        self.hist_parts.bind("<Double-1>", self._open_history_part)
        tab.add(bot, weight=0)
        self._hist_part_row = None
        self._theme_history(PALETTES[current_mode()])
        style_plain(win, PALETTES[current_mode()])
        self._fill_history()
        show_window(win)

    def _build_stats_tab(self):
        tab = self.stats_page = ttk.Frame(self.nb)
        self.nb.add(tab, text="Stats")
        reset = time.strftime("%H:%M", time.localtime(time.time() // core.STAT_DAY * core.STAT_DAY))
        bar = self._stat_bar = self._list_bar(
            tab, "What you have and how it changed, from what AlecaFrame records while you play.\n\n"
                 "Each box shows what you have now and how much it changed in the time you picked. Relics opened and Trades show how many you did "
                 "in that time. Click a box for its graph (or use the Left and Right keys).\n\n"
                 "Gained = everything that came in. Used = everything that went out. Net = the difference.\nGained / used shows that per day (per "
                 "hour for 24 h, per week or month if it's a long time).\n'Days before' = the same number of days right before this.\nWhere from "
                 "(Platinum) = what you sold and what you spent your plat on, from your trades. Not from trades = everything else: the in game "
                 "market, plat you bought, and stuff AlecaFrame hasn't seen yet (it looks at loading screens).\n\n"
                 "Kuva comes from AlecaFrame's saved inventory (tick it in Settings) and starts from the first time Reliquary read it. AlecaFrame "
                 "doesn't keep a history for it.\n\nTrades left: you get as many a day as your mastery rank, 2 more if you're a founder. If you "
                 "ever did more than your rank allows, it uses that number.\n\n"
                 f"Week (top right) = one week at a glance, starting at Monday's reset ({reset} your time) like in game. The small number in a box "
                 "is the week before, up to the same day and hour.\n\n"
                 "Worth (top right) = what everything you could sell goes for. If you have more of something than people buy in a month, only that many count, "
                 "nobody's buying 5,000 of the same mod. Stuff in a build doesn't count, a set counts as its parts, a relic as what cracking it gets you on "
                 "average, and a riven as its weapon's trash price, even if yours is a good roll. It's saved once a day from now on. Goal = when you'll have "
                 "that much plat if you keep going like the last 30 days.\n\n"
                 f"A day goes from daily reset to daily reset, {reset} your time. 7 days = today and the 6 days before it.\n\n"
                 "AlecaFrame only saves about one point a day, so Reliquary saves its own every time it syncs (Sync AlecaFrame, or by itself every "
                 "15 minutes while it's open, change it in Settings).")
        labels = [l for _k, l, _t in core.STAT_FIELDS]
        keep = lambda name, among, first: self.cfg.get(name) if self.cfg.get(name) in among else first
        self.v_stat = tk.StringVar(value=keep("stat", labels, labels[0]))
        self.v_stat_range = tk.StringVar(value=keep("stat_range", STAT_RANGES, "Last 30 days"))
        self.v_stat_view = tk.StringVar(value=keep("stat_view", STAT_VIEWS, "Amount"))
        self.b_stat_ranges, self.b_stat_views = {}, {}
        box = bar.box()
        for name, short in STAT_SHORT.items():
            b = self.b_stat_ranges[name] = ttk.Button(box, text=short, width=6,
                                                      command=lambda n=name: self._set_stat("stat_range", n))
            b.pack(side="left")
        box = bar.box()
        for name, tip in STAT_VIEWS.items():
            b = self.b_stat_views[name] = ttk.Button(box, text=name, width=11,
                                                     command=lambda n=name: self._set_stat("stat_view", n))
            b.pack(side="left")
            Tooltip(b, tip)
        self.v_stat_page = tk.StringVar(value=keep("stat_page", STAT_PAGES, "Graphs"))
        self._stat_boxes = list(bar.items)
        self.stat_week_back = 0                          # Week: how many weeks ago
        box = self._week_box = bar.box(False)
        self.b_week_back = ttk.Button(box, text="◀", width=3, command=lambda: self._week_step(1))
        self.lbl_week = ttk.Label(box, text="", font=ui_font(10, "bold"), width=30, anchor="center")
        self.b_week_next = ttk.Button(box, text="▶", width=3, command=lambda: self._week_step(-1))
        for w in (self.b_week_back, self.lbl_week, self.b_week_next):
            w.pack(side="left")
        Tooltip(self.b_week_back, "The week before")
        Tooltip(self.b_week_next, "The week after")
        self.week_tiles, self.stat_week = StatTiles(tab, self._week_picked, plain=True), StatWeek(tab, self)
        self.worth_tiles, self.stat_worth, self.goal_dlg = StatTiles(tab, self._worth_picked, plain=True), StatWorth(tab, self), None
        self.stat_tiles = StatTiles(tab, lambda name: self._set_stat("stat", name))
        self.stat_sum = TradeSummary(tab, self)
        self.stats_canvas = tk.Canvas(tab, highlightthickness=0, height=160)
        self.stats_canvas.pack(fill="both", expand=True, pady=(0, 6))
        self.stats_canvas.bind("<Configure>", lambda e: self._draw_stat_graph())
        self.stats_canvas.bind("<Motion>", self._stats_hover)
        self.stats_canvas.bind("<Leave>", lambda e: self.stats_canvas.delete("hover"))
        tab.bind("<Configure>", lambda e: self.stat_tiles.fit(e.height))
        self._stat_views, self._stats_pts, self._stats_geom, self._kind_rows = {}, [], None, []
        self._stats_day = None                           # the day that's drawn, for _stats_clock
        self.after(60_000, self._stats_clock)

    def _build_trades_tab(self):
        page = ttk.Frame(self.nb)
        self.nb.add(page, text="Trades")
        bar = self._list_bar(
            page, "Every trade AlecaFrame recorded, rated by what the price on warframe.market was that day.\n\n"
                  "Market = the Steady price (7 day average) of what you sold or bought, on the day of the trade. vs market = how far over or under "
                  f"that you were.\nSelling: under market = Bad, at market = OK, {core.RATE_GOOD[0]:.0%} over (and {core.RATE_GOOD[1]}p) = Good, "
                  f"{core.RATE_GREAT[0]:.0%} over (and {core.RATE_GREAT[1]}p) = Great. Buying is the other way around: paying over market is Bad, "
                  "and paying half is as good as selling for double.\n\n"
                  "•  If you trade all the parts of a set, it counts as the set.\n•  If there's more than one thing in a trade, they're added up. "
                  "Stuff you got or gave besides plat counts too, at its own market price.\n•  AlecaFrame doesn't say what rank an arcane was, so "
                  "it counts as unranked or maxed, whichever is closer to what was paid.\n•  An Ayatan you gave along with something else counts as "
                  "a gift, so it's ignored. By itself it counts.\n•  Rivens don't have a Steady price, so trades with one don't get a rating.\n•  "
                  "'?' = no price saved for that day. Press Check prices. warframe.market only goes back 90 days.\n•  * = less than 3 sales that "
                  "week.\n\nRelic trades (you only got relics) are rated by what's inside, at today's prices:\nPaid/relic = what you gave (plat, "
                  "plus parts at their price) ÷ how many relics you got.\nBest part = price of the best part in the relic.\nAvg/crack and Avg Rad = "
                  "average plat per crack at Intact and Radiant.\n(If there's more than one kind of relic in a trade, Best part shows the top one. "
                  "The rating uses the average, so 1 good relic in 6 doesn't count like 6 good ones.)\nThe rating is mostly the best part's price "
                  "vs what you paid per relic. A third of it is the average per crack compared to other relics like it, so two good parts or a good "
                  "common help too. At 3p a relic (6 for 18p): best part 14p or less = Bad, 24p+ = Good, 33p+ = Great, in between = OK. If you paid "
                  "more it scales up (at 6p each you'd need 48p+ for Good). It's one step lower if the average per crack (Radiant, or Intact if "
                  "that's higher) is less than what you paid.\n\n"
                  "If you trade with the same person a few times, each within 30 minutes of the last, it's one row and rated as one deal (Axi C11 "
                  "x12). The single trades are next to the cards, or under ▸ in the table. If relic trades are mixed with others, only the single "
                  "ones get a rating.\n\nCards / Table (top right) changes how the page looks. They show the same trades.\n\n"
                  "Best sellers (top right): what you sold, the most plat per trade first. You only get so many trades a day.\n•  Usually for = "
                  "what a trade with it typically got you. All the parts of a set count as the set. If there's more than one thing in a trade, the "
                  "plat is split by their price that day. An Ayatan next to something else is a gift and doesn't count, and neither does stuff you "
                  "gave away for no plat.\n•  You have = what you could sell right now, not in a build, at that rank.\n•  + puts it in a WTS "
                  "message on Trade Chat, under Custom messages. That doesn't post anything, unless auto-post is already running with those "
                  "messages.")
        self.v_trade_show = tk.StringVar(value=TRADE_SHOW[0])
        self._pick(bar, self.v_trade_show, TRADE_SHOW, self._fill_trades, label="Show")
        self.v_trade_range = tk.StringVar(value="Last 30 days")
        self._pick(bar, self.v_trade_range, list(STAT_RANGES), self._fill_trades, label="over")
        self.v_trade_sort = tk.StringVar(value=TRADE_SORTS[0])
        self._pick(bar, self.v_trade_sort, TRADE_SORTS, self._show_trade_cards)
        self._trade_sort_box, self._trade_bar = bar.items[-1], bar
        self.v_trade_inside = tk.BooleanVar(value=self.cfg.get("trade_inside", True))
        self._tick(bar, self.v_trade_inside, "Show what's inside", self._trade_inside_changed)
        self._trade_boxes = list(bar.items)
        f = bar.box(show=False)                          # Best sellers: its own two (_place_trades)
        self.b_best_days = {}
        for name, text in STAT_SHORT.items():
            if name != "Last 24 hours":
                b = self.b_best_days[name] = ttk.Button(f, text=text, command=lambda n=name: self._best_days(n))
                b.pack(side="left")
        self._best_boxes = [f, bar.box(show=False)]
        self.v_best_have = tk.BooleanVar(value=self.cfg.get("best_have", False))
        self._tick(self._best_boxes[1], self.v_best_have, "Only what I can sell now", self._best_have_changed)
        self._best_shown = None                          # what the list was made for: another period starts at the top
        self.trade_sum = TradeSummary(page, self)
        self.lbl_trades = ttk.Label(page, text="", font=ui_font(10, "bold"))

        # what's inside a trade goes beside the cards, or under the table: one pane, in one of two PanedWindows
        self._trade_rows_pane = tab = ttk.PanedWindow(page, orient="vertical")
        tab.pack(fill="both", expand=True)
        self._trade_side_pane = side = ttk.PanedWindow(tab, orient="horizontal")
        tab.add(side, weight=3)
        top = ttk.Frame(side)
        side.add(top, weight=1)
        self.trade_cards = TradeCards(top, self, self._pick_trade)
        self.best = BestSellers(top, self, self._best_to_chat)
        self.trades = self._tree(top, TRADE_COLS, groups=True)
        self.rank_labels, self.ranks_due = [], False     # (_draw_ranks)
        self.trades.configure(yscrollcommand=lambda *a: (self.trades._scrolled(*a), self._ranks_soon()))
        for event in ("<<TreeviewSelect>>", "<<TreeviewOpen>>", "<<TreeviewClose>>", "<Configure>", "<Map>", "<B1-Motion>",
                      "<ButtonRelease-1>"):              # (the last two: a column dragged wider)
            self.trades.bind(event, lambda e: self._ranks_soon(), add="+")
        self.trades.bind("<<TreeviewSelect>>", lambda e: self._trade_view() == "Table" and self._on_trade_select())

        bot = self._trade_pane = ttk.Frame(tab)
        self.trade_detail = TradeDetail(bot, self, self._pick_trade, self._pick_relic)
        pbar = self._trade_part_bar = ttk.Frame(bot)
        self.lbl_trade_parts = ttk.Label(pbar, text="Click a trade to see what it was worth",
                                         font=ui_font(10, "bold"))
        self.lbl_trade_parts.pack(side="left")
        self.v_trade_relic = tk.StringVar()
        self.cb_trade_relic = ttk.Combobox(pbar, textvariable=self.v_trade_relic, state="readonly", width=16)
        self.cb_trade_relic.bind("<<ComboboxSelected>>", lambda e: self._show_trade_relic())
        self.trade_parts = self._tree(bot, LOOKUP_PART_COLS, rows=6)
        self.trade_parts.bind("<Double-1>", self._open_trade_part)
        self._trade_rows = {}        # tree iid -> what _fill_trades worked out about that row (its line())
        self._trade_kind = None      # what the cards showed last: other trades start at the top again
        self._trade_auto = None      # the trade shown before you clicked one
        self._trade_part_row = None  # relic_report row shown in the parts pane
        self._rater = None           # (item list, core.TradeRater for it)
        self._trade_live = set()     # relics whose prices were refreshed live from this tab
        self._place_trades()

    def _trade_view(self):
        """How the Trades page looks: 'Cards', 'Table' or 'Best sellers' (remembered)."""
        view = self.cfg.get("trade_view")
        return view if view in ("Table", TRADE_BEST) else "Cards"

    def set_trade_view(self, view):
        """The Cards / Table / Best sellers switch."""
        if view != self._trade_view():
            self.cfg["trade_view"] = view
            self.save_cfg()
            self._place_trades()
            self._fill_trades()
            self._update_head()                          # the tip under the title

    def _trade_inside_changed(self):
        self.cfg["trade_inside"] = self.v_trade_inside.get()
        self.save_cfg()
        self._place_trades()
        self._fill_trades()

    def _trade_side_wide(self):
        """How wide the clicked trade is beside the cards."""
        return min(400, max(300, round((self._trade_side_pane.winfo_width() or 0) * 0.3)))

    def _place_trades(self):
        """Put the page together for its view: cards with the clicked trade beside them, or the table with what's inside
        it underneath. Best sellers takes the whole page."""
        best = self._trade_view() == TRADE_BEST
        cards, side, rows, pane = self._trade_view() == "Cards", self._trade_side_pane, self._trade_rows_pane, self._trade_pane
        for name, b in self.b_trade_views.items():
            b.config(style="ScopeOn.TButton" if name == self._trade_view() else "Scope.TButton")
        self._trade_bar.show(self._best_boxes if best else
                             [b for b in self._trade_boxes if cards or b is not self._trade_sort_box])
        for w in (self.best.frame, self.trade_sum.cv, self.lbl_trades, self.trade_cards.frame, self.trades.box,
                  self.trade_detail.frame, self._trade_part_bar, self.trade_parts.box):
            w.pack_forget()
        if self._trade_placed:
            self._trade_placed.forget(pane)
            self._trade_placed = None
        if best:
            self.best.frame.pack(fill="both", expand=True)
            return
        if cards:
            self.trade_sum.cv.pack(fill="x", pady=(0, 8), before=rows)
            self.trade_cards.frame.pack(fill="both", expand=True)
            self.trade_detail.frame.pack(fill="x", padx=(6, 0))
        else:
            self.lbl_trades.pack(anchor="w", pady=(0, 6), before=rows)
            self.trades.box.pack(fill="both", expand=True)
            self._trade_part_bar.pack(fill="x", pady=4)
            self.trade_parts.box.pack(fill="both", expand=True)
        self._show_cols(self.trade_parts, ("name", "price") if cards else [c[0] for c in LOOKUP_PART_COLS])
        if self.v_trade_inside.get():
            self._trade_placed = side if cards else rows
            pane.pack_propagate(False)                   # as big as it's told, not as the table in it would like
            pane.configure(width=self._trade_side_wide(), height=250)
            self._trade_placed.add(pane, weight=0)
            if cards:                                    # its width, once the page's is known; then it's yours to drag
                def place(e=None):
                    if (side.winfo_width() or 0) > 400:
                        side.unbind("<Configure>")
                        self.after_idle(settle)

                def settle(tries=10):                    # (Tk lays the panes out a moment later, and may undo it)
                    want = side.winfo_width() - self._trade_side_wide()
                    if self._trade_placed is side and tries and side.sashpos(0) != want:
                        side.sashpos(0, want)
                        self.after(20, lambda: settle(tries - 1))
                side.bind("<Configure>", place)
                place()

    # ---------- Prime Parts > Mine, Sets, Mods, Arcanes, Rivens, Misc: one tab, a list each ----------

    INV_COLS = {
        "Mods": [("name", "Mod", 230, "w", False), ("have", "Have", 50, "center", True),
                 ("ranks", "Ranks", 120, "w", False), ("equip", "In use", 52, "center", True),
                 ("spare", "Spare", 100, "center", True), ("one", "Best copy", 74, "center", True), ("price", "R0 p", 56, "center", True),
                 ("max", "Max p", 56, "center", True), ("sold", "Sold/wk", 62, "center", True),
                 ("total", "All copies", 78, "center", True), ("spare_worth", "Spare worth", 80, "center", True),
                 ("listed", "Listed", 52, "center", False)],
        "Sets": [("name", "Set", 220, "w", False), ("parts", "Parts", 56, "center", True),
                 ("complete", "Full sets", 62, "center", True), ("built", "Built", 46, "center", True),
                 ("mastered", "Mastered", 66, "center", False), ("spare", "Spare", 52, "center", True),
                 ("price", "Set p", 56, "center", True), ("parts_total", "Parts p", 60, "center", True),
                 ("sell_as", "Sell as", 58, "center", False), ("missing", "Missing p", 70, "center", True), ("total", "All full sets", 88, "center", True),
                 ("ducats", "Ducats", 56, "center", True), ("ppd", "p/ducat", 60, "center", True),
                 ("vaulted", "Vaulted", 62, "center", False), LATER_COL, ("sold", "Sold/wk", 62, "center", True),
                 ("spare_worth", "Spare worth", 80, "center", True), ("listed", "Listed", 52, "center", False)],
        "Prime Parts": [("name", "Part", 250, "w", False), ("have", "Have", 50, "center", True),
                        ("spare", "Spare", 52, "center", True), ("price", "Price", 56, "center", True),
                        ("sold", "Sold/wk", 62, "center", True), ("worth", "Worth", 62, "center", True),
                        ("spare_worth", "Spare worth", 80, "center", True), ("ducats", "Ducats", 56, "center", True),
                        ("ppd", "p/ducat", 60, "center", True), ("vaulted", "Vaulted", 78, "center", False),
                        LATER_COL, ("listed", "Listed", 52, "center", False)],
        "Misc": [("name", "Item", 250, "w", False), ("have", "Have", 50, "center", True),
                 ("spare", "Spare", 52, "center", True), ("price", "Price", 56, "center", True),
                 ("sold", "Sold/wk", 62, "center", True), ("worth", "Worth", 62, "center", True),
                 ("spare_worth", "Spare worth", 80, "center", True), ("listed", "Listed", 52, "center", False)],
    }
    INV_COLS["Rivens"] = [("name", "Riven", 165, "w", False), ("rate", "Rating", 60, "center", False),
                          ("shape", "+/-", 46, "center", False), ("pos", "Positives (at R8)", 335, "w", False), ("neg", "Negative", 145, "w", False),
                          ("rolls", "Rerolls", 62, "center", True), ("low", "Trash price", 88, "center", True), ("sold", "Sold price", 82, "center", True),
                          ("listed", "Listed price", 92, "center", True), ("type", "Type", 62, "center", False),
                          ("rank", "Rank", 44, "center", True), ("mr", "MR", 36, "center", True),
                          ("polarity", "Polarity", 66, "center", False), ("equip", "In use", 50, "center", False)]
    INV_COLS["Arcanes"] = [("name", "Arcane", 230, "w", False)] + INV_COLS["Mods"][1:]
    for _cols in INV_COLS.values():                      # only shown while you look for it (_sell_on)
        _cols.append(SELL_COL)
    INV_TABS = core.ITEM_TABS + ["Rivens", "Prime Parts"]     # in the order they're built
    # columns left out first when the window is too narrow (like GIVE_WAY)
    INV_GIVE_WAY = {"Sets": ("listed", "ppd", "total", "sell_as", "ducats", "built", "parts_total", "spare_worth", "later", "sold", "complete", "missing"),
                    "Prime Parts": ("ppd", "listed", "ducats", "worth", "vaulted", "later", "sold", "spare_worth"),
                    "Mods": ("listed", "sold", "equip", "ranks", "spare_worth"),
                    "Arcanes": ("listed", "sold", "equip", "ranks", "spare_worth"), "Misc": ("listed",),
                    "Rivens": ("type", "polarity", "mr", "rank", "equip", "shape", "rolls", "sold", "neg", "listed")}
    # how each list's empty page calls what's on it
    INV_NAMES = {"Prime Parts": "prime parts", "Sets": "sets", "Mods": "mods", "Arcanes": "arcanes", "Rivens": "rivens",
                 "Misc": "other items"}
    INV_ANY = {"vaulted": VAULTED_ANY, "prime": ["Prime or not", "Prime", "Not prime"],
               "mastered": ["Mastered or not", "Mastered", "Not mastered"],
               "listed": ["Listed or not", "Listed", "Not listed"]}
    # the filters each list has, in the order they're shown
    INV_FILTERS = {"Prime Parts": ("vaulted", "worth", "listed", "more", "spares", "good"),
                   "Sets": ("vaulted", "prime", "mastered", "listed", "min", "complete", "spares", "good"),
                   "Mods": ("listed", "min", "more", "spares", "good"), "Arcanes": ("listed", "min", "more", "spares", "good"),
                   "Misc": ("listed", "min", "more", "spares", "good"),
                   "Rivens": ("rate", "has", "neg", "shape", "clear", "listed", "min", "unequipped", "good")}
    # what each list's cards can be sorted by: {column: what Sort by calls it}, the first one to start with (the table: any column
    # title). d, Dec 23: "the sort by options are a bit vague", and the three ways to rank mods: one copy, all copies, how many
    # d, Dec 24: "there's too many options in here. try to simplify". So only these: the tick does what's good to sell, and the table
    # still sorts by every column. And on mods: "price of my best copy is likely max rank. just make one for max rank, one for unranked"
    CARD_SORTS = {"Rivens": {"name": "Name (A to Z)", "rate": "Rating", "low": "Trash price", "sold": "Sold price",
                             "listed": "Listed price", "rolls": "Rerolls"},
                  "Sets": {"price": "Price", "later": "Likely change in 6 months", "missing": "Cheapest to finish",
                           "spare_worth": "Your spares added up", "sold": "Sold per week", "name": "Name (A to Z)"},
                  "Mods": {"max": "Price at max rank", "price": "Price unranked (R0)", "total": "All your copies added up",
                           "have": "How many you have", "sold": "Sold per week", "name": "Name (A to Z)"}}
    CARD_SORTS["Arcanes"] = CARD_SORTS["Mods"]
    SORT_UP = ("missing",)                               # numbers where the lowest is the best
    INV_HELP = {
        "Prime Parts": "The prime parts you have. Click one for its price history and which relics drop it.\n\n"
                       "p/ducat = plat per ducat. If it's low, give it to Baro instead of selling it.\n\n" + LATER_HELP,
        "Sets": "Parts = how many of the set's parts you have. Full sets = how many sets you can make. Built = made in the foundry. Sell as = set "
                "or parts, whichever gets you more. Missing p = how much plat the parts you still need cost.\n\n"
                "Click a set for its parts and price history. Hover over a day to see its price, what the parts cost and how many sold. ▸ shows the "
                "parts in the list too. The × next to the list closes it so you can see more columns.\n\n"
                "Mastered = you maxed it.\n\n" + LATER_HELP,
        "Mods": "Mods have a price for R0 (unranked) and for max rank. In use = how many are in a build. Best copy = what one is worth at the best "
                "rank you have.\n\nClick a mod's picture for a big one and what it does at every rank.\n\n"
                "Click a mod for its price history. The two buttons over the graph switch between unranked and max rank. Hover over a day to see "
                "its price and how many sold. The × next to the list closes it so you can see more columns.",
        "Arcanes": "Arcanes have a price for R0 (unranked) and for max rank. In use = how many are in a build. Best copy = what one is worth at the "
                   "best rank you have.\n\nClick an arcane's picture for a big one and what it does at every rank.\n\n"
                   "Click an arcane for its price history. The two buttons over the graph switch between unranked and max rank. Hover over a day to "
                   "see its price and how many sold. The × next to the list closes it so you can see more columns.",
        "Misc": "Everything else you have that sells on warframe.market: weapon and companion parts, Ayatans, fish, gems and so on. For fish sizes "
                "and Ayatan stars it shows the price of the cheapest one.",
        "Rivens": "List / Cards (top right) changes how the page looks.\n\n"
                  "Your unveiled rivens, with stats at R8. The S to F after a stat = how good that roll is: S is within 0.5% of the best it can be, "
                  "B is the middle, F is the bottom. For a negative, S is the smallest it can be.\n\n"
                  "Rating = how good the riven is, going by a public sheet of good rolls. God = the 3 best positives and a harmless negative, Top = "
                  "everything on it fits, Good = the 2 main positives, Decent = 2 that go together, Unclear = the sheet can't say, Trash? = barely "
                  "anything on it helps, or the negative hurts what matters most. It's only a guide, plenty of good mixes aren't on the sheet. If "
                  "the panel shows builds for the weapon, it goes by how much damage the riven does in the build it fits best: God = 97% of the "
                  "best roll or more, with a negative, Top = 90%, Good = 80%, Decent = less, but on the list. If the negative isn't harmless it "
                  "drops a tier. Use Any rating above the list to only show one kind.\n\n"
                  "You can add your own good rolls with Add your own next to Best rolls, and pick what they count as. Yours go before the sheet. "
                  "Under them are the rolls from a second sheet, just to compare. Those don't change the rating.\n\n"
                  "What sells, next to Best rolls = the most expensive rivens for that weapon that probably sold on warframe.market, and the stats "
                  "most of them had. Some of those listings might have just been taken down, probably about 1 in 3. What sells isn't always what's "
                  "strongest. Closest to this one = the ones that share at least 2 positives with yours.\n\nCheck a riven (top right) = type in one that "
                  f"someone's selling to see the same things for it.\n\nTrash price = what an unrolled riven for that weapon goes for, going by the {core.RIVEN_ASKS} cheapest from "
                  "sellers who are online (* = only offline ones). Check prices gets yesterday's for all weapons at once. Right-click a riven to "
                  "look it up right now.\n\nSold price = what unrolled ones really sold for last week, from Warframe itself. Updates every Monday.\n"
                  "\nClick a riven for its weapon's price history.\n\n"
                  "Listed price = what you're asking on warframe.market (your name in Settings). Check prices updates it.\n\n"
                  "Double-click to see that weapon's rivens on warframe.market."}
    INV_HELP_ALL = ("\n\nWhat you have comes from AlecaFrame's saved inventory (Settings, AlecaFrame) and updates when AlecaFrame saves it. Prices "
                    "are the 7 day avg of sales.\n\nWhat your copies or spares are worth is just all of them times the price, so 300 Serrations at "
                    "3p are 900p, even if they'd take forever to sell (Sold/wk says how fast). 30 R0 spare = 30 unranked ones you can sell. Spare = "
                    "extras you don't need: it keeps 1, or as many as you have in builds. For arcanes nothing is spare until you have a maxed one. "
                    "For sets it keeps the one you'd build (or none if you already built or mastered it).\n\n" + SELL_HELP)

    def _build_inv_tab(self):
        tab = ttk.Frame(self.nb)
        self.nb.add(tab, text="Inventory")
        self.v_inv_find = tk.StringVar()
        bar = self._list_bar(tab, self.INV_HELP["Mods"], self.v_inv_find, "Type part of a name")
        self._inv_help = bar.help
        self.v_inv = {key: tk.StringVar(value=values[0]) for key, values in self.INV_ANY.items()}
        self.v_inv_more, self.v_inv_min, self.v_inv_under = (tk.StringVar(value="") for _ in range(3))
        self.v_inv_owned = tk.BooleanVar(value=True)               # the Mine / All switch
        self.v_inv_complete, self.v_inv_spares = tk.BooleanVar(value=False), tk.BooleanVar(value=False)
        self.inv_bar = bar
        boxes = self._inv_boxes = {"find": bar.items[0]}           # filter -> its box; each list shows its own
        for key, values in self.INV_ANY.items():
            boxes[key] = bar.box(show=False)
            self._pick(boxes[key], self.v_inv[key], values, tip={
                "mastered": "Maxed rank on the built item (affinity from AlecaFrame's file)",
                "listed": "Your warframe.market sell orders, loaded with Check prices (your name in Settings)"}.get(key))
        boxes["min"] = self._worth_box(bar, self.v_inv_min, self.v_inv_under,
                                       " For mods and arcanes the max rank price counts too", show=False)
        boxes["more"] = self._copies_box(bar, self.v_inv_more, show=False)
        for key, var, text, tip in (
                ("complete", self.v_inv_complete, "Full sets only", "You have the parts for at least one full set"),
                ("spares", self.v_inv_spares, "Spares only", "Extras you don't need. It keeps 1 (a maxed one for arcanes), or as many as you have "
                                                             "in builds. For sets it keeps the one you'd build, or none if you already built or "
                                                             "mastered it"),
                ("unequipped", self.v_inv_spares, "Not in a build", "Hides rivens you're using in a build")):
            boxes[key] = bar.box(show=False)
            self._tick(boxes[key], var, text, tip=tip)
        self.v_inv_good = tk.BooleanVar(value=False)
        boxes["good"] = bar.box(show=False)
        self._tick(boxes["good"], self.v_inv_good, SELL, on_change=self._good_ticked, tip=SELL_TIP)
        self.v_inv_worth = tk.BooleanVar(value=False)
        boxes["worth"] = self._minimum_box(bar, self.v_inv_worth, self.v_inv_under, show=False)
        self._build_riven_filters(bar)
        f = boxes["sort"] = bar.box(show=False)          # only with cards, which have no column titles to click
        self.v_card_sort = tk.StringVar()
        self.cb_card_sort = self._pick(f, self.v_card_sort, [""], lambda: self._sort_cards(), width=27, label="Sort by")
        self.b_card_sort = ttk.Button(f, text="▲", width=2, style="Ghost.TButton", command=lambda: self._sort_cards(turn=True))
        self.b_card_sort.pack(side="left", padx=(4, 0))
        Tooltip(self.b_card_sort, "The other way around")
        self._look, self._effects_busy = None, False     # the big picture (LookView), are the effects being downloaded?
        self._item_cards, self.item_panes = {}, {}       # list -> its ListCards, its ItemPane
        self.inv_nb = ttk.Notebook(tab, style="Pages.TNotebook")
        self.inv_nb.pack(fill="both", expand=True)
        self.inv_trees = {}
        for name in self.INV_TABS:
            f = page = ttk.Frame(self.inv_nb)
            if name == "Prime Parts":                    # with the card and relics beside it, like All
                page = ttk.PanedWindow(self.inv_nb, orient="horizontal")
                f = ttk.Frame(page)
                page.add(f, weight=1)
                self.mine_pane = PartPane(page, self, self.v_inv_find, self._fill_mine_relics)
            self.inv_nb.add(page, text=name)
            t = self._tree(f, self.INV_COLS[name], groups=(name == "Sets"), multi=True, give_way=self.INV_GIVE_WAY[name])
            t._inv = True
            t.bind("<Double-1>", lambda e, tr=t: self._inv_open(tr))
            self.inv_trees[name] = t
            if name == "Rivens":
                self.roll_pane = RivenPane(f, self, t.master)
                self.riven_graph = self.roll_pane.graph
                self._riven_auto = None                  # the row picked for you, not by you
                t.bind("<ButtonRelease-1>", lambda e: setattr(self, "_riven_auto", None), add="+")
                t.bind("<<TreeviewSelect>>", lambda e: self._show_riven_graph())
                self._item_cards[name] = ListCards(self, t, self._riven_card, 284, 156)
            if name in self.ITEM_IN_PANE:
                self.item_panes[name] = ItemPane(f, self, t.master, name)
                t.bind("<<TreeviewSelect>>", lambda e, n=name: self._item_picked(n))
                t.bind("<Button-1>", lambda e, tr=t: setattr(tr, "_auto", None), add="+")
                t.bind("<Control-Button-1>", lambda e, tr=t: self._drop_auto(tr, e), add="+")
                self._item_cards[name] = ListCards(self, t, self._set_card if name == "Sets" else self._ranked_card, 290, 104)
            if name in self.ITEM_IN_PANE:
                first = next(iter(self.CARD_SORTS[name]))
                self._last_sort[str(t)] = first, True, True
                self.sort_state[str(t), first] = False
        self.inv_trees["Rivens"]._text.discard("neg")    # one stat always fits: only the positives give way
        self.mine_pane.tree = mine = self.inv_trees["Prime Parts"]
        mine.bind("<<TreeviewSelect>>", lambda e: self.mine_pane.picked() if mine.selection() else self._fill_mine_relics())
        self._roll_sheet = {}                        # the saved sheet of good rolls (_fill_rivens)
        self._rows_on = None                         # the list _inv_rows is for
        self._inv_items, self._inv_rows, self._inv_vaulted, self._inv_ts = None, {}, {}, None
        self._inv_prices = {}                        # the saved prices the list shows
        self._dates_for, self._prime_dates = None, None      # (App._dates)
        self._inv_vars = {"find": self.v_inv_find, "more": self.v_inv_more, "min": self.v_inv_min,
                          "under": self.v_inv_under, **self.v_inv,
                          "complete": self.v_inv_complete, "spares": self.v_inv_spares, "worth": self.v_inv_worth,
                          "good": self.v_inv_good}
        self._inv_filters = {}                       # list -> what its filters were set to (kept while it's open)
        self._inv_page, self._inv_hold = None, False
        for v in [*self._inv_vars.values(), self.v_inv_owned]:
            v.trace_add("write", lambda *_: None if self._inv_hold else self._fill_inv())
        for page in self._item_cards:
            self._place_item_view(page)

    # ----- an Items list as a list or as cards (ListCards)
    def _item_view(self, page):
        """'Cards' or 'List' (remembered for each page). Cards to start with: d, Dec 23."""
        return "List" if page not in self._item_cards or (self.cfg.get("item_look") or {}).get(page) == "List" else "Cards"

    def _item_views(self, box, page):
        """The List / Cards switch, in the page's box at the top right."""
        self.b_item_views = self.__dict__.get("b_item_views") or {}
        for view, tip in (("List", "A list with every number. Click a column title to sort"),
                          ("Cards", "Cards with pictures")):
            b = self.b_item_views[page, view] = ttk.Button(box, text=view, command=lambda v=view: self.set_item_view(page, v))
            b.pack(side="left")
            Tooltip(b, tip)

    def set_item_view(self, page, view):
        if view != self._item_view(page):
            self.cfg["item_look"] = {**(self.cfg.get("item_look") or {}), page: view}
            self.save_cfg()
            self._place_item_view(page)

    def _place_item_view(self, page):
        view = self._item_view(page)
        for name in ("List", "Cards"):
            self.b_item_views[page, name].config(style="ScopeOn.TButton" if name == view else "Scope.TButton")
        self._item_cards[page].turn(view == "Cards")
        self._show_card_sort(self.inv_trees[page])
        if page == self._inv_page:
            self._show_inv_filters()

    def _show_card_sort(self, tree):
        """The Sort by box says how this list is sorted."""
        page = next((p for p in self._item_cards if self.inv_trees[p] is tree), None)
        if page is None or page != (self._inv_page or page):
            return
        names = self.CARD_SORTS[page]
        col, _numeric, rev = self._last_sort.get(str(tree)) or (next(iter(names)), False, False)
        self.cb_card_sort.config(values=list(names.values()))
        self.v_card_sort.set("Name (Z to A)" if col == "name" and rev else names.get(col) or tree._heads[col])
        self.b_card_sort.config(text="▼" if rev else "▲")

    def _sort_cards(self, turn=False):
        """You picked what to sort the cards by, or (turn) the other direction."""
        page = self._inv_page
        tree = self.inv_trees[page]
        was = self.v_card_sort.get().replace("(Z to A)", "(A to Z)")
        last = self._last_sort.get(str(tree)) or (next(iter(self.CARD_SORTS[page])), False, False)
        col = last[0] if turn else next((c for c, name in self.CARD_SORTS[page].items() if name == was), last[0])
        numeric = col in tree._numeric
        rev = not last[2] if turn else numeric and col not in self.SORT_UP
        self.sort_state[str(tree), col] = not rev
        self._last_sort[str(tree)] = col, numeric, rev
        self._item_columns(page) if page in self.item_panes else self._riven_columns()
        self._apply_sort(tree, col, numeric, rev)

    # on the pane while that's open, so the list has room
    ITEM_IN_PANE = {"Sets": ("built", "mastered", "parts_total", "ducats", "ppd", "vaulted", "listed"),
                    "Mods": ("ranks", "equip", "listed"), "Arcanes": ("ranks", "equip", "listed")}

    def _item_columns(self, page):
        tree, pane = self.inv_trees[page], self.item_panes[page]
        shown = pane.row is not None and not pane.closed
        self._show_cols(tree, [c for c in tree._col_ids if not (shown and c in self.ITEM_IN_PANE[page]) and (c != "sell" or self._sell_on(tree))])

    # ----- what's good to sell now (core.sell_signal)
    def _sell_on(self, tree):
        """Are you looking for what's good to sell in this list? By the tick or by how it's sorted."""
        ticked = self.v_mine_good if tree is self.mine else self.v_inv_good
        return bool(ticked.get()) or (self._last_sort.get(str(tree)) or ("",))[0] == "sell"

    def _good_ticked(self):
        """The tick: only those, the best first. Off again: the list's own order."""
        tree = self.mine if self._tab() == TAB_MINE else self.inv_trees[self._inv_sub()]
        now, was = self._last_sort.get(str(tree)), self._sort_before.pop(str(tree), None)
        if self._sell_on(tree) and (now or ("",))[0] != "sell":
            self._sort_before[str(tree)] = now
            self._last_sort[str(tree)] = "sell", True, True
            self.sort_state[str(tree), "sell"] = False
        elif now and now[0] == "sell":
            first = next(iter(self.CARD_SORTS.get(self._inv_page) or ("name",))) if tree is not self.mine else "relic"
            self._last_sort[str(tree)] = was or (first, first in tree._numeric, first in tree._numeric)
        self._fill_mine() if tree is self.mine else self._fill_inv()

    def _sells(self):
        """{slug, or (relic's name,): core.sell_signal} of what you can spare. When prices or your things changed it's worked out again on a
        thread, and the list refilled when that's done; until then this gives the last one."""
        d, items = self._data, self._inv_items
        relics = {r["relic"]: (self._inv_detail.get(r["relic"]) or {"Intact": r["qty"]}).get("Intact", 0) for r in self.mine_rows}
        if d is None:
            return self._sell_got
        stamp = [os.path.getmtime(f) if os.path.exists(f) else 0 for f in (core.CACHE_FILE, core.DAILY_DB)]
        seen = self._sell_for
        if seen and seen[0] is items and seen[1:] == (relics, stamp):
            return self._hold_back()
        self._sell_for = (items, relics, stamp)
        platform, catalogue = self.cfg["platform"], d["catalogue"]
        rows = [dict(r) for r in (items or {}).values()]

        def work():
            got = {}
            try:
                if platform == "pc":
                    core.keep_weeks(catalogue)
                by_name = {core.name_of(it).removesuffix(" Relic"): it for it in catalogue if "relic" in (it.get("tags") or [])}
                wanted = core.sell_wanted(rows, core.load_cache(platform))
                got = core.best_sells(core.sell_signals(platform, wanted))
                got.update(core.sell_signals(platform, [((name,), by_name[name], 0, None, n) for name, n in relics.items() if n and name in by_name]))
            except Exception:  # noqa: BLE001 - the lists work without it
                logger.exception("good to sell")
            self.q.put(("sells", got))
        threading.Thread(target=work, daemon=True, name="good to sell").start()
        return self._hold_back()

    def _hold_back(self):
        """self._sell_got, from what _sells worked out: what Varzia sells next is good to sell now (core.soon_signal), what's projected to go up
        never is (core.hold_signal)."""
        cache, items, sets = None, self._inv_items or {}, {}

        def set_rises(slug):
            nonlocal cache
            name = f"{core.prime_key(slug)}_prime_set"
            if name not in sets:
                cache = cache or core.load_cache(self.cfg["platform"])
                price = core.item_price(cache.get(name))
                sets[name] = core.rises_to(self.long_term(name, price, items.get(slug, {}).get("vaulted")), price) is not None
            return sets[name]
        self._sell_got = got = dict(self._sell_raw)
        for slug, sig in self._sell_raw.items():
            soon = slug in items and core.varzia_soon(slug, items[slug].get("vaulted"))
            if soon:
                got[slug] = core.soon_signal(sig, soon, slug.endswith("_set"))
            elif slug in items and core.prime_key(slug) and sig["usual"] is not None:
                guess = self.long_term(slug, sig["usual"] + sig["over"], items[slug].get("vaulted"))
                got[slug] = core.hold_signal(sig, guess, not slug.endswith("_set") and set_rises(slug))
        return got

    def _sells_ready(self, got):
        self._sell_raw, self._sell_known = got, True
        self._hold_back()
        tab = self._tab()
        if tab == TAB_MINE and self._sell_on(self.mine):
            self._fill_mine()
        elif tab == TAB_INV and self._inv_sub() != "Rivens":
            page = self._inv_sub()
            if self._sell_on(self.inv_trees[page]):
                self._fill_inv()
            elif page in self.item_panes:
                self.item_panes[page].draw()

    @staticmethod
    def _sell_order(sig, copies=1):
        """Where it goes in the list: the ones at their top first (those got cheaper most often), each by plat over the usual price (relics:
        with six in a trade), then the ones that have come down from it, then the rest, what's low now last."""
        return float("-inf") if not sig else sig["over"] * copies + 1e6 * sig["top"] if sig["good"] else -1 + min(0, sig["pct"] or 0) / 1000

    def _parts_of_set(self, slug):
        """The items a set is made of."""
        d = self._data
        if d is not self._parts_for:
            self._parts_for, self._parts_of = d, core.all_set_parts(d["catalogue"])
        return self._parts_of.get(slug, [])

    def _set_parts(self, r):
        """[(part as in a set's row, its item)]"""
        items = {it["slug"]: it for it in self._parts_of_set(r["slug"])}
        return [(p, items[p["slug"]]) for p in r.get("parts") or [] if p["slug"] in items]

    def _item_picked(self, page):
        """You clicked something on Sets, Mods or Arcanes: the pane shows it. A part in an opened set: that set."""
        tree, pane = self.inv_trees[page], self.item_panes[page]
        sel = tree.selection()
        iid = tree.focus() if tree.focus() in sel else sel[0] if sel else None         # several: the one clicked last
        if iid is not None and iid not in self._inv_rows:
            iid = tree.parent(iid)
        if self._rows_on != page or iid not in self._inv_rows:
            return
        pane.closed = False
        if self._inv_rows[iid][0] is not pane.row:
            pane.show(*self._inv_rows[iid])
        self._item_columns(page)

    @staticmethod
    def _drop_auto(tree, e=None):
        """Ctrl+click adds to what you picked, not to the row that was picked for you. The pane shows the one you clicked."""
        if e is not None:                                # (Tk moves its focus only on a plain click)
            tree.focus(tree.identify_row(e.y))
        if vars(tree).get("_auto") and tuple(tree.selection()) == (tree._auto,):
            tree.selection_set(())
        tree._auto = None

    def _fill_item_page(self, page):
        """The list, then the pane beside it: what you had there, else the list's first one."""
        tree, pane = self.inv_trees[page], self.item_panes[page]
        sel, was = [i for i in tree.selection() if i in self._inv_rows], pane.row
        self._fill_inv_list()
        ids = tree.get_children("")
        keep = [i for i in sel if i in self._inv_rows]
        pick = keep[0] if keep else was["slug"] if was and was["slug"] in ids else ids[0] if ids else None
        if pick and was and was["slug"] in keep:
            pick = was["slug"]
        if pick and not pane.closed:
            if not keep:
                tree._auto = pick
            tree.selection_set(keep or (pick,))
        pane.show(*(self._inv_rows[pick] if pick else (None,)))
        self._item_columns(page)

    def _card_sorted(self, page):
        """The column the list is sorted by."""
        return (self._last_sort.get(str(self.inv_trees[page])) or ("",))[0]

    def _card_top(self, cv, p, r, price, what, x, y, w, h, dim=False):
        """The top of a set's, mod's or arcane's card: its picture, name and price. what: what that price is for ('R10', 'all 30').
        dim: you don't have one like that. Returns where the text starts and ends."""
        left, right = x + 86, x + w - 14
        item_picture(cv, self, p, self._item_face(it=r["item"]), x + 44, y + h / 2, 64)
        end = right
        if price is not None:
            i = cv.create_text(right, y + 10, text=plat_text(price) + "p", anchor="ne", font=ui_font(12, "bold"),
                               fill=p["muted"] if dim else price_colour(p, price))
            end = (cv.bbox(i) or (right,))[0] - 8
            if what:
                i = cv.create_text(end + 3, y + 13, text=what, anchor="ne", font=ui_font(9), fill=p["muted"])
                end = (cv.bbox(i) or (end,))[0] - 8
        name = r["name"].removesuffix(" Set") if r["tab"] == "Sets" else r["name"]
        cv.create_text(left, y + 11, text=clip(cv, name, ui_font(10, "bold"), end - left), anchor="nw", font=ui_font(10, "bold"), fill=p["fg"])
        return left, right

    def _card_low(self, cv, p, r, v, left, right, y, e):
        """The bottom of the card: your spares on the left and what they're worth together, on the right how its price moves (e: the
        saved price), or what the cards are sorted by when nothing else on it says that."""
        end, col, trend = left, self._card_sorted(r["tab"]), core.price_trend(e)
        if v["spare"]:
            worth = f", {plat_text(v['spare_worth'])}p" if v["spare_worth"] else ""
            texts = [f"{core.spare_text(v)} spare{worth}", f"{core.spare_text(v)} spare", f"{v['spare']:,} spare"]
            text = next((t for t in texts if clip(cv, t, ui_font(9, "bold"), right - left - 16) == t), texts[-1])
            end = rank_pill(cv, p, left, y, text, p["field"], color=p["green"]) + 8
        elif core.to_max_text(r, v):
            end = rank_pill(cv, p, left, y, core.to_max_text(r, v), p["field"], color=p["muted"]) + 8
        notes = [f"{v['sold'] or 0:,} sold a week", f"{v['sold'] or 0:,} sold"] if col == "sold" else \
            [f"{r.get('ducats') or 0} ducats"] if col == "ducats" else [f"{trend_text(trend)} in 2 wk", trend_text(trend)] if trend else [""]
        notes = [clip(cv, n, ui_font(9), right - end) for n in notes]            # the longest that fits
        cv.create_text(right, y, text=next((n for n in notes if not n.endswith("…")), ""), anchor="e", font=ui_font(9), fill=p["muted"])

    def _card_second(self, cv, p, r, text, left, end, y):
        """The card's third line: text, or, sorted by what they may go for later, that; or, on a list that's about what to sell now, why this one is (or how it compares)."""
        sig = self._sell_got.get(r["slug"]) if self._sell_on(self.inv_trees[self._inv_list_of(r)]) else None
        lines = [core.sell_text(sig, always=True), sig["why"]] if sig else [text]
        if r["tab"] == "Sets" and self._card_sorted("Sets") == "later":
            cell = self._later_cell(r, core.item_price(self._inv_prices.get(r["slug"])))[0]
            lines = [f"{cell} in 6 months" if cell[:1].isdigit() else cell and f"In 6 months: {cell}", cell]
        lines = [clip(cv, line, ui_font(9), end - left) for line in lines]       # the longest that fits
        cv.create_text(left, y, text=next((n for n in lines if not n.endswith("…")), lines[-1]), anchor="nw", font=ui_font(9),
                       fill=p["green" if sig and sig["good"] else "muted"])

    def _set_card(self, cards, p, iid, x, y, w, h, back):
        """One set's card: its price, how far you are with its parts, and your spares."""
        cv, (r, v) = cards.cv, self._inv_rows[iid]
        whole = self._card_sorted("Sets") == "total" and v["total"] is not None
        left, right = self._card_top(cv, p, r, v["total" if whole else "price"], f"all {r['complete']:,}" if whole else "", x, y, w, h)
        parts, n = r.get("parts") or [], r.get("complete") or 0
        got, lack = sum(q["have"] >= q["need"] for q in parts), v.get("missing")
        first = f"{n} full set" + ("" if n == 1 else "s") if n else f"{got} of {len(parts)} parts" if got else "" if r["built"] else "You have none"
        cv.create_text(left, y + 34, text=clip(cv, "  ·  ".join(b for b in (first, "built" if r["built"] else "", "mastered" if r["mastered"] else "",
                                                                          "listed" if v["listed"] else "") if b), ui_font(9), right - left),
                       anchor="nw", font=ui_font(9), fill=p["fg" if n or got else "muted"])
        apart = v.get("parts_total")
        second = f"{plat_text(lack)}p to finish it" if any(q["have"] for q in parts) and lack else f"{plat_text(apart)}p as parts" if apart else ""
        end = self._sell_pill(cv, p, iid, right, y + 57, v["listed"]) if self._can_list(r) else right
        self._card_second(cv, p, r, second, left, end, y + 52)
        self._card_low(cv, p, r, v, left, right, y + h - 19, self._inv_prices.get(r["slug"]))

    def _ranked_card(self, cards, p, iid, x, y, w, h, back):
        """One mod's or arcane's card: a price that says whose it is (at the rank the cards are sorted by, or else your best copy's),
        the prices at both ranks, and your spares."""
        cv, (r, v) = cards.cv, self._inv_rows[iid]
        top = r.get("max_rank")
        col = self._card_sorted(r["tab"])
        col = col if col in ("price", "max", "total") and (v[col] is not None or col != "total") and (top or col != "max") else "one"
        rank = top if col == "max" else 0 if col == "price" else v["one_rank"]
        sig = self._sell_got.get(r["slug"]) if self._sell_on(self.inv_trees[r["tab"]]) else None
        if sig and top:                                  # the price of the one to sell
            col, rank = "max" if sig["rank"] else "price", sig["rank"]
        # d, Dec 23: "sorting my max rank price and it says I have 3 spare I thought that meant 3 max rank"
        lack = bool(top and r["have"] and col in ("price", "max") and not r["ranks"].get(rank))
        what = f"all {r['have']:,}" if col == "total" else f"no R{rank}" if lack else f"R{rank}" if top else ""
        left, right = self._card_top(cv, p, r, v[col], what, x, y, w, h, dim=lack)
        have = core.rank_text(r["ranks"], top) if r["have"] and top else f"You have {r['have']}" if r["have"] else "You have none"
        cv.create_text(left, y + 34, text=clip(cv, have + (f"  ·  {r['equipped']} in a build" if r["equipped"] else ""), ui_font(9), right - left),
                       anchor="nw", font=ui_font(9), fill=p["fg" if r["have"] else "muted"])
        price = lambda plat: "?" if plat is None else plat_text(plat) + "p"
        second = f"R0 {price(v['price'])}  ·  R{top} {price(v['max'])}" if top else ""
        end = self._sell_pill(cv, p, iid, right, y + 57, v["listed"]) if self._can_list(r) else right
        self._card_second(cv, p, r, second, left, end, y + 52)
        e = self._inv_prices.get(r["slug"]) or {}
        self._card_low(cv, p, r, v, left, right, y + h - 19, (e.get("max") or {}) if top and rank == top else e)

    def _riven_card(self, cards, p, iid, x, y, w, h, back):
        """One riven's card: its name and what you ask, its card as in the game (click it for the big one), a line per stat with its
        grade, then its rating. The weapon's trash price is at the bottom and says so: d, Dec 23: "this shows the trash price like it's the price of the riven"."""
        cv, r = cards.cv, self._inv_rows[iid][0]
        low, left, right = r["low"] or {}, x + 14, x + w - 14
        end, symbol = right, polarity_picture(self, r["polarity"], p["muted"])
        if symbol:                                       # d, Dec 23: "can we add a symbol for the polarity in the top right"
            cv.create_image(right - 9, y + 19, image=symbol, tags=("say:" + r["polarity"],))
            end = right - 26
        if r["price"]:
            i = cv.create_text(end, y + 10, text=f"{r['price']:,}p", anchor="ne", font=ui_font(12, "bold"), fill=p["fg"])
            end = (cv.bbox(i) or (end,))[0] - 5
        if r["price"] or r.get("listed"):
            say = "you ask" if r["price"] else "listed"
            if r["price"] and end - left - 8 - text_width(cv, say, ui_font(9)) < text_width(cv, r["name"], ui_font(10, "bold")):
                say = "ask"                              # (more room for a long name)
            i = cv.create_text(end, y + 13, text=say, anchor="ne", font=ui_font(9), fill=p["muted"])
            end = (cv.bbox(i) or (end,))[0] - 8
        name, font = fitted(cv, r["name"], 10, end - left, "bold")
        cv.create_text(left, y + 11, text=name, anchor="nw", font=font, fill=p["fg"])
        picture = self.small_cards.get(r, p["field"])
        if picture is not None:
            cv.create_image(x + 12, y + 34, image=picture, anchor="nw")
        many = len(r["pos"] + r["neg"])
        stat_rows(cv, p, r, x + 12 + SmallCards.WIDE + 8, y + 34 + (SmallCards.HIGH - 21 * many) / 2, x + w - 6, 21, 9, back)
        end, rate = left, r.get("rate")
        if rate:
            end = rank_pill(cv, p, left, y + h - 19, rate, p["field"], color=p[RIVEN_RANK_COLORS.get(rate, "fg")]) + 8
        trash = f" {star(low['low'], low.get('offline'))}p" if low.get("low") else ""
        sig = r.get("sell") if self._sell_on(self.inv_trees["Rivens"]) else None
        used = "in a build" if r["equipped"] else ""
        lines = [f"trash price{trash}, {sig['why']}", f"trash{trash}, {sig['why']}", sig["why"]] if sig and trash else [
            "  ·  ".join(f for f in facts if f) for facts in ((trash and "trash price" + trash, used, rolls_text(r["rolls"])),
                                                              (trash and "trash" + trash, used, rolls_text(r["rolls"])),
                                                              (trash and "trash" + trash, rolls_text(r["rolls"])), (rolls_text(r["rolls"]),))]
        if self._can_list(r):
            right = self._sell_pill(cv, p, iid, right, y + h - 19, r["price"] or r.get("listed"), riven=True)
        lines = [fitted(cv, line, 9, right - end) for line in lines]             # the longest that fits
        text, font = next((n for n in lines if not n[0].endswith("…")), lines[-1])
        cv.create_text(right, y + h - 19, text=text, anchor="e", font=font, fill=p["green" if sig and sig["good"] else "muted"])

    def _inv_open_page(self, page, mine):
        """Show one of this tab's lists, with the filters it has, set the way you left them."""
        if self._inv_page:
            self._inv_filters[self._inv_page] = {k: v.get() for k, v in self._inv_vars.items()}
        saved = self._inv_filters.get(page, {})
        self._inv_hold = True                        # one refill at the end (_tab_changed), not one per filter
        for k, v in self._inv_vars.items():
            v.set(saved.get(k, self.INV_ANY[k][0] if k in self.INV_ANY else type(v.get())()))
        self.v_inv_owned.set(mine)
        self._inv_hold = False
        self._inv_page = page
        self._show_inv_filters()
        self._inv_help.set(self.INV_HELP[page] + (self.INV_HELP_ALL if page != "Rivens" else
                                                  self.INV_HELP_ALL.replace(SELL_HELP, SELL_HELP_RIVENS)))
        self.inv_nb.select(self.INV_TABS.index(page))

    def _show_inv_filters(self):
        page = self._inv_page
        keys = ("find",) + self.INV_FILTERS.get(page, ())
        picked = {v.get() for v in [*self.v_riven_stats, self.v_riven_neg, self.v_riven_shape, self.v_riven_rate]} \
            - set(self.RIVEN_ANY.values())
        if not core.riven_rolls():                   # nothing has a rating without the sheet or a roll of your own
            keys = tuple(k for k in keys if k != "rate")
        on = [v.get() != self.RIVEN_ANY["stat"] for v in self.v_riven_stats]
        for n in (1, 2):
            if on[n - 1] or any(on[n:]):
                self._riven_stat_boxes[n].pack(side="left", padx=(6, 0))
            else:
                self._riven_stat_boxes[n].pack_forget()
        if self._item_view(page) == "Cards":
            keys += ("sort",)
            self._show_card_sort(self.inv_trees[page])   # (each list has its own ways to sort)
        self.inv_bar.show([self._inv_boxes[k] for k in keys if k != "clear" or picked])

    RIVEN_ANY = {"stat": "Any stat", "neg": "Any negative", "shape": "Any +/-", "rate": "Any rating"}

    def _build_riven_filters(self, bar):
        """'Has' up to three stats (a riven needs all of them), the negative, and 2p / 2p1n / 3p / 3p1n."""
        self.v_riven_stats = [tk.StringVar(value=self.RIVEN_ANY["stat"]) for _ in range(3)]
        self.v_riven_neg = tk.StringVar(value=self.RIVEN_ANY["neg"])
        self.v_riven_shape = tk.StringVar(value=self.RIVEN_ANY["shape"])
        self.v_riven_rate = tk.StringVar(value=self.RIVEN_ANY["rate"])
        rate = self._inv_boxes["rate"] = bar.box(show=False)
        self._pick(rate, self.v_riven_rate, [self.RIVEN_ANY["rate"]] + core.RIVEN_RANKS,
                   tip="How good the roll is, going by the sheet of best rolls. The ⓘ says what each one means")
        has = self._inv_boxes["has"] = bar.box(show=False)
        self.cb_riven_stats, self._riven_stat_boxes = [], []
        for n, v in enumerate(self.v_riven_stats):
            f = ttk.Frame(has)
            self._riven_stat_boxes.append(f)
            if n == 0:                                   # the next one comes once you've picked a stat (_show_inv_filters)
                f.pack(side="left")
            self.cb_riven_stats.append(self._pick(
                f, v, [self.RIVEN_ANY["stat"]], width=18, label="" if n else "Has",
                tip="Positive stats. If you pick more than one, it only shows rivens that have all of them"))
        neg = self._inv_boxes["neg"] = bar.box(show=False)
        self.cb_riven_neg = self._pick(neg, self.v_riven_neg, [self.RIVEN_ANY["neg"]], width=18)
        shape = self._inv_boxes["shape"] = bar.box(show=False)
        self._pick(shape, self.v_riven_shape, [self.RIVEN_ANY["shape"]] + core.RIVEN_SHAPES,
                   tip="3p1n = 3 positives, 1 negative")
        clear = self._inv_boxes["clear"] = bar.box(show=False)
        b = ttk.Button(clear, text="Clear", style="Ghost.TButton", width=5, command=self._clear_riven_filters)
        b.pack(side="left")
        Tooltip(b, "Clears all the riven filters")
        for v in [*self.v_riven_stats, self.v_riven_neg, self.v_riven_shape, self.v_riven_rate]:
            v.trace_add("write", lambda *_: (self._show_inv_filters(), self._fill_inv()))

    def _clear_riven_filters(self):
        for v in self.v_riven_stats:
            v.set(self.RIVEN_ANY["stat"])
        self.v_riven_neg.set(self.RIVEN_ANY["neg"])
        self.v_riven_shape.set(self.RIVEN_ANY["shape"])
        self.v_riven_rate.set(self.RIVEN_ANY["rate"])

    def _rivens_shown(self, rivens):
        """Your rivens that pass the filters."""
        find = self.v_inv_find.get().lower().split()
        want = {v.get() for v in self.v_riven_stats} - {self.RIVEN_ANY["stat"]}
        neg, shape, listed = self.v_riven_neg.get(), self.v_riven_shape.get(), self.v_inv["listed"].get()
        lo, hi = worth_range(self._inv_int(self.v_inv_min), self._inv_int(self.v_inv_under))
        worth = lambda r: r["price"] or (r["low"] or {}).get("low")
        rate = self.v_riven_rate.get()
        out = []
        for r in rivens:
            text = " ".join([r["name"], r["type"], r.get("rate") or ""] + [x["text"] for x in r["pos"] + r["neg"]]).lower()
            if (all(w in text for w in find) and want <= {x["stat"] for x in r["pos"]}
                    and (neg == self.RIVEN_ANY["neg"] or neg in [x["stat"] for x in r["neg"]])
                    and (shape == self.RIVEN_ANY["shape"] or shape == core.riven_shape(r))
                    and (rate == self.RIVEN_ANY["rate"] or rate == r.get("rate"))
                    and (listed == self.INV_ANY["listed"][0] or (listed == "Listed") == bool(r.get("listed")))
                    and (lo is None or (worth(r) or 0) >= lo) and (hi is None or (worth(r) or hi) < hi)
                    and not (self.v_inv_spares.get() and r["equipped"])
                    and (not self.v_inv_good.get() or (r.get("sell") or {}).get("good"))):
                out.append(r)
        return out

    def open_riven_picture(self):
        """The selected rivens, or without any the list as shown, minus those in a build."""
        tree = self.inv_trees["Rivens"]
        rivens = lambda ids: [self._inv_rows[i][0] for i in ids if i in self._inv_rows and "pos" in self._inv_rows[i][0]]
        sel = set(tree.selection())
        picked = rivens(i for i in tree.get_children("") if i in sel and i != self._riven_auto)
        shown = rivens(tree.get_children(""))
        if not shown:
            return messagebox.showinfo("Rivens as a picture", "No rivens in the list. Clear the filters, or press Sync AlecaFrame if you don't see "
                                                              "any.")
        out = picked or [r for r in shown if not r["equipped"]] or shown
        most, n = core.RIVEN_PICTURE_MAX, len(out)
        note = f"{n} selected" if picked else f"{n} in the list" + (
            f" (left out {len(shown) - n} in a build)" if n < len(shown) else "")
        if n > most:
            note += f": only the first {most} fit in a picture"
        if not picked and n > 1:
            note += ". To pick your own, select rivens in the list first (Ctrl+click for more than one)"
        return RivenPictureDialog(self, out, note + ".")

    def open_check_riven(self):
        """The window for a riven you don't have."""
        self._get_riven_kinds()
        if self.check_dlg is None:
            self.check_dlg = CheckRivenDialog(self)
        else:
            self.check_dlg.lift()
        return self.check_dlg

    def _get_riven_kinds(self):
        """Every riven weapon's type, in the background ('riven_kinds' when it's here)."""
        if self._riven_kinds or self._kinds_busy:
            return
        self._kinds_busy, platform = True, self.cfg["platform"]
        threading.Thread(target=lambda: self.q.put(("riven_kinds", core.load_riven_kinds(platform))), daemon=True).start()

    def open_my_rolls(self, r):
        """Your own good rolls for this riven's weapon."""
        if self.__dict__.get("rolls_dlg"):
            self.rolls_dlg.close()
        self.rolls_dlg = MyRollsDialog(self, r)
        return self.rolls_dlg

    def my_rolls_changed(self):
        """You added, changed or removed one: the ratings again."""
        if self.check_dlg is not None:
            self.check_dlg.check()
        if self._inv_tab_active() and self._inv_sub() == "Rivens":
            self._show_inv_filters()                     # (Any rating comes with the first one)
            self._fill_inv()

    # ----- listing on warframe.market (core.listing_on)
    @property
    def market(self):
        """The core.MarketAccount you're signed in with, or None."""
        if self._market is None:
            self._market = [core.market_saved_account()]
        return self._market[0]

    def set_market(self, account):
        self._market = [account]
        if account and not core.load_settings().get("wfm_user", "").strip():
            core.save_settings(wfm_user=account.name)            # so your listings are marked, as with the name typed in Settings

    def market_work(self, do, then):
        """do() on its own thread, then then(what it gave, None) or then(None, the core.MarketError) here."""
        def work():
            try:
                got = do(), None
            except core.MarketError as e:
                got = None, e
            except Exception as e:  # noqa: BLE001 - only the kind goes in the log: the text could have what you typed in it
                where = traceback.extract_tb(e.__traceback__)[-1]
                logger.error("warframe.market account: %s in %s, line %s", type(e).__name__, where.name, where.lineno)
                got = None, core.MarketError("unsure", f"Something went wrong ({type(e).__name__}). Check warframe.market before you try again.")
            self.q.put(("market", then, *got))
        threading.Thread(target=work, daemon=True, name="warframe.market account").start()

    def market_sign_out(self, then=None):
        """Forget the sign-in on this PC, and end it on warframe.market."""
        account, platform = self.market, self.cfg["platform"]
        if account is None:
            return
        self.set_market(None)

        def done(ended, problem):
            self.v_status.set("Signed out of warframe.market." if ended else
                              f"Signed out on this PC, but Windows still has the sign-in saved: {problem}" if problem else
                              "Signed out on this PC. warframe.market didn't confirm it, so you might still be signed in there until it runs out.")
            if then:
                then()
        self.market_work(lambda: core.market_sign_out(account, platform), done)

    def _can_list(self, row):
        """Is this something to list: yours, and is listing turned on?"""
        return core.listing_on() and row is not None and not row.get("theirs") and ("pos" in row or row.get("have", 0) > 0)

    def open_listing(self, iid):
        """The window to put a row of the list on screen up for sale on warframe.market. Signs in first if needed."""
        row, values = self._inv_rows.get(iid) or (None, None)
        return self._open_listing(row, values)

    def _open_listing(self, row, values, of=None):
        if not self._can_list(row):
            return None
        if self.list_dlg is not None:
            self.list_dlg.close()
        if self.market is None:
            return SignInDialog(self, self, lambda: self._listing_window(row, values, of))
        return self._listing_window(row, values, of)

    def open_listing_for(self, slug, of):
        """The same for one of your listings: {"rank": 5}... of an item. False when it isn't in what you have."""
        self._inv_all_rows()
        row = (self._inv_items or {}).get(slug)
        if not self._can_list(row):
            return False
        return self._open_listing(row, core.item_values(row, core.load_cache(self.cfg["platform"])), of)

    def open_listing_of(self, row):
        """The same, for the row a pane beside the list shows."""
        return self.open_listing(next((i for i, (r, _v) in self._inv_rows.items() if r is row), None))

    def _listing_window(self, row, values, of=None):
        self.list_dlg = ListingDialog(self, row, values, of)
        return self.list_dlg

    def listings_changed(self):
        """You listed, changed or removed something: what's marked as listed, again."""
        if self._inv_tab_active():
            self._fill_inv()
        elif self._tab() == TAB_LISTINGS:
            self.listings.show()

    def _sell_pill(self, cv, p, iid, right, y, listed, riven=False):
        """The Sell button on a card, its right end at `right` -> where it starts."""
        text = "Sell…" if not listed else "Listed…" if riven else "Edit listing…"
        w = text_width(cv, text, ui_font(9, "bold")) + 16
        rank_pill(cv, p, right - w, y, text, p["field"], tags=("sell:" + iid, "say:" + (
            "List it on warframe.market" if not listed else "It's on warframe.market already. Change or remove it there" if riven else
            "Change or remove your warframe.market listing")), color=p["accent"])
        return right - w - 8

    def _show_riven_graph(self):
        """You clicked a riven: the pane shows it."""
        tree = self.inv_trees["Rivens"]
        sel = [i for i in tree.selection() if i in self._inv_rows and "pos" in self._inv_rows[i][0]]
        if sel:
            if list(sel) != [self._riven_auto]:
                self._riven_auto = None
            self.roll_pane.closed = False
            if self._inv_rows[sel[0]][0] is not self.roll_pane.riven:
                self.roll_pane.show(self._inv_rows[sel[0]][0], self._roll_sheet)
            self._riven_columns()

    # on the pane while that's open, so the list has room
    RIVEN_IN_PANE = ("shape", "type", "rank", "mr", "polarity", "equip")

    def _riven_columns(self):
        tree, pane = self.inv_trees["Rivens"], self.roll_pane
        shown = pane.riven is not None and not pane.closed
        self._show_cols(tree, [c for c in tree._col_ids if not (shown and c in self.RIVEN_IN_PANE)
                               and (c != "rate" or self._roll_sheet) and (c != "sell" or self._sell_on(tree))])

    @staticmethod
    def _rivens_to_sell(rivens):
        """Put core.riven_sell in the rows that aren't in a build."""
        for r in rivens:
            low = r["low"] or {}
            r["sell"] = None if r["equipped"] else core.riven_sell(core.riven_history(low.get("slug") or core.riven_slug(r["weapon"])), low.get("low"))
        return rivens

    def _fill_rivens(self, tree):
        rivens = self._rivens_to_sell([r for r in core.rivens_you_have() if "pos" in r])
        sheet = self._roll_sheet = core.riven_rolls()
        if sheet:
            for r in rivens:
                r["rate"] = core.riven_rating(r, sheet)["rank"]
        stats = lambda key: sorted({x["stat"] for r in rivens for x in r[key]})
        for cb in self.cb_riven_stats:
            cb.config(values=[self.RIVEN_ANY["stat"]] + stats("pos"))
        self.cb_riven_neg.config(values=[self.RIVEN_ANY["neg"]] + stats("neg"))
        self._inv_rows, tree._sell = {}, {}
        shown = self._rivens_shown(rivens)
        short = lambda stats: re.sub(r"(\d)\.\d(?=%)", r"\1", core.riven_stats(stats))      # (to the decimal in the pane)
        for i, r in enumerate(shown):
            low = r["low"] or {}
            cells = {"name": r["name"], "type": r["type"], "rate": r.get("rate", ""), "shape": core.riven_shape(r),
                     "pos": short(r["pos"]), "neg": short(r["neg"]),
                     "rolls": r["rolls"], "rank": r["rank"], "mr": r["mr"] or "", "polarity": r["polarity"],
                     "equip": "✓" if r["equipped"] else "", "listed": r["price"] or ("✓" if r.get("listed") else ""),
                     "low": star(low["low"], low.get("offline")) if low.get("low") else "", "sold": low.get("sold") or "",
                     "sell": core.sell_text(r["sell"])}
            self._inv_rows[f"r{i}"], tree._sell[f"r{i}"] = (r, None), self._sell_order(r["sell"])
            tree.insert("", "end", iid=f"r{i}", values=[cells[c] for c in tree._col_ids])
        self._reapply_sort(tree)
        self._set_empty(tree, "" if shown else "No rivens match the filters" if rivens and not self.v_inv_good.get() else
                        "Nothing here is good to sell right now" if rivens else "No unveiled rivens")
        # the pane keeps the riven you had there (its prices may be new), else the list's first one
        pane, was, ids = self.roll_pane, self.roll_pane.riven, tree.get_children("")
        key = lambda r: r.get("id") or (r["weapon"], r["name"], r["mr"])
        same = next((i for i in ids if was and key(self._inv_rows[i][0]) == key(was)), None)
        pick = same or (ids[0] if ids else None)
        if pick and not pane.closed:
            if not same or self._riven_auto:
                self._riven_auto = pick
            tree.selection_set((pick,))
            if same:
                tree.see(pick)
        pane.show(self._inv_rows[pick][0] if pick else None, sheet)
        self._riven_columns()
        n = f"{len(shown)} of {len(rivens)}" if len(shown) != len(rivens) else f"{len(rivens)}"
        on_sale = [r["price"] for r in shown if r["price"]]
        self.lbl_inv_total.config(text=f"{n} rivens" + (f"  ·  {len(on_sale)} listed for {sum(on_sale):,}p" if on_sale else ""))

    def _run_riven_prices(self, shown, live=False, lead=""):
        """What you list yours at (always from your profile), and each weapon's trash price: from the daily file, or looked up
        now with `live`. On its own thread (riven_worker): lookups can take minutes. lead: goes before what it says at the end."""
        t0 = time.time()
        say = lambda text: self.q.put(("riven_status", text))

        def ask(n):
            secs = n * core.RIVEN_LOWS_DELAY
            if secs > core.LONG_CHECK:
                self._ask_first(f"This takes {how_long(secs)}", f"{n:,} weapons to look up. warframe.market only allows 10 riven searches a minute. "
                                                                "You can still check other prices while it runs.",
                                [f"Check {n:,} weapons"], self.riven_stop)
        try:
            user = core.load_settings().get("wfm_user", "").strip()
            if user:
                try:
                    self._get_my_rivens(user)
                except Exception as e:  # noqa: BLE001 - trash prices still worth checking
                    logger.warning("rivens not loaded: %s", e)

            def progress(done, total):
                left = how_long((total - done) * core.RIVEN_LOWS_DELAY)
                say(f"Rivens: checking {done:,} of {total:,}" + (f"  ({left} left)" if done < total else ""))
            n = core.fetch_riven_lows(shown, self.cfg["platform"], user, stop=self.riven_stop, progress=progress,
                                      status=say, ask=ask, live=live)
            lows = core.load_riven_lows()
            days = [lows[w]["day"] for w in {r["weapon"] for r in shown} if (lows.get(w) or {}).get("day") is not None]
            if live and n == 1:
                low = lows[shown[0]["weapon"]]
                note = f"{shown[0]['weapon']}: " + (f"trash price is {low['low']}p right now, the cheapest one is {low['cheap']}p"
                                                    + (" (only offline sellers)." if low["offline"] else ".")
                                                    if low["low"] else "nobody's selling a trash one right now.")
            elif days and not live:
                noon = (max(days) + 0.5) * core.DAY                # (its own day in any time zone)
                note = f"Rivens: trash prices from {self._day_name(noon)}, your own listings are up to date."
                note = note if user else note.replace(", your own listings are up to date", "")
            else:
                note = f"Rivens: checked trash prices for {n} weapons." if n else \
                    f"Rivens: trash prices are less than {core.RIVEN_LOWS_AGE // 3600} hours old."
        except core.Stopped as e:
            note = str(e) or "Rivens: stopped. The prices it got so far are saved."
        except Exception as e:  # noqa: BLE001
            logger.exception("riven prices failed")
            note = f"Riven prices stopped: {e}"
        self.q.put(("rivens_priced", f"{lead} {note}".strip()))

    def _inv_sub(self):
        return self.INV_TABS[self.inv_nb.index(self.inv_nb.select())] if self.inv_nb.select() else "Mods"

    def _dates(self):
        """core.track_primes: when primes came out, were vaulted and left Varzia. Once for each item list that's loaded."""
        d = self._data
        if d is not self._dates_for:
            vaulted = self._inv_vaulted or (core.inv_vaulted(d["catalogue"], d["relic_data"]) if d.get("relic_data") else {})
            self._dates_for, self._prime_dates = d, core.track_primes(vaulted, core.load_cache(self.cfg["platform"]))
        return self._prime_dates

    def long_term(self, slug, price, vaulted):
        """core.long_term for a prime part or set; None when there's nothing to say."""
        return core.long_term(slug, price, vaulted, self._dates()) if self._data and self.cfg["platform"] == "pc" else None

    def show_projected(self, on):
        """The switch over a price graph: draw the projected price? For every graph, and remembered."""
        self.cfg["graph_ahead"] = on
        self.save_cfg()
        for graph in (self.all_pane.card, self.mine_pane.card, self.item_panes["Sets"].graph):
            graph.draw()

    def _later_cell(self, r, price):
        return core.long_cell(self.long_term(r["slug"], price, r["vaulted"]), price)

    def _inv_int(self, var):
        try:
            return int(str(var.get()).strip())
        except ValueError:
            return None

    def _inv_all_rows(self):
        """{slug: row} - what you have, plus (on All) everything else warframe.market lists."""
        d = self._data
        if d is None:
            return None
        if self._inv_items is None:
            self._inv_items, self._inv_ts = core.load_my_items(d["catalogue"])
            vaulted = core.inv_vaulted(d["catalogue"], d["relic_data"]) if d.get("relic_data") else {}
            for r in self._inv_items.values():
                if r["slug"] in vaulted:
                    r["vaulted"] = vaulted[r["slug"]]
            self._inv_vaulted = vaulted
        rows = dict(self._inv_items)
        if not self.v_inv_owned.get():
            counts = core.saved_part_counts()
            for it in d["catalogue"]:
                tags = set(it.get("tags") or [])
                if it["slug"] in rows or "relic" in tags:
                    continue
                tab = core._tab_of(it)
                rows[it["slug"]] = {"slug": it["slug"], "name": core.name_of(it), "tab": tab,
                                    "have": 0, "ranks": {}, "equipped": 0, "built": 0,
                                    "mastered": False if tab == "Sets" else None, "prime": "prime" in tags,
                                    "vaulted": self._inv_vaulted.get(it["slug"], it.get("vaulted")),
                                    "ducats": it.get("ducats"), "max_rank": it.get("maxRank"), "item": it}
                if tab == "Sets":                        # (what its parts go for; you have none of them)
                    core._fill_set(rows[it["slug"]], self._parts_of_set(it["slug"]), self._inv_items, counts)
        return rows

    @staticmethod
    def _inv_list_of(r):
        """The list an item is on: prime parts have their own, Misc is what's left."""
        return "Prime Parts" if r["tab"] == "Misc" and r["prime"] else r["tab"]

    def _inv_shown(self, sub, rows, cache, listed):
        """Rows of list `sub` that pass the filters it has -> [(row, values)]."""
        has = self.INV_FILTERS[sub]
        find = self.v_inv_find.get().strip().lower()
        more = self._inv_int(self.v_inv_more) if "more" in has else None
        lo = self._inv_int(self.v_inv_min) if "min" in has else \
            self.cfg["threshold"] if self.v_inv_worth.get() else None
        lo, hi = worth_range(lo, self._inv_int(self.v_inv_under))
        pick = {k: v.get() for k, v in self.v_inv.items()}
        yes = lambda key, flag: (key not in has or pick[key] == self.INV_ANY[key][0] or flag is None
                                 or (pick[key] == self.INV_ANY[key][1]) == bool(flag))
        good = self._sells() if self.v_inv_good.get() else None
        out, self._inv_held = [], 0
        for r in rows.values():
            sig = good and good.get(r["slug"]) or {}
            if good is not None and not sig.get("good") and not sig.get("was"):
                continue
            if self._inv_list_of(r) != sub or (find and find not in r["name"].lower()):
                continue
            if self.v_inv_owned.get() and not r.get("owned", r["have"]):   # a set: any part of it, or built
                continue
            v = core.item_values(r, cache, listed)
            if not (yes("listed", v["listed"]) and yes("prime", r["prime"]) and yes("mastered", r["mastered"])
                    and yes("vaulted", bool(r["vaulted"]) if r["prime"] else None)):
                continue
            if more is not None and r["have"] <= more:
                continue
            if lo is not None and (v["best"] or 0) < lo:
                continue
            if hi is not None and (v["best"] is None or v["best"] >= hi):
                continue
            if self.v_inv_complete.get() and "complete" in has and not r.get("complete"):
                continue
            if self.v_inv_spares.get() and not v["spare"]:
                continue
            if sig.get("was"):                           # at a high, but projected to go up: not now
                self._inv_held += 1
                continue
            out.append((r, v))
        return out

    def _fill_inv(self):
        if "inv_nb" not in self.__dict__:
            return
        self._fill_inv_page()
        if self._inv_sub() in self._item_cards:
            self._item_cards[self._inv_sub()].fill()

    def _fill_inv_page(self):
        if self._inv_sub() in self.item_panes:
            self._fill_item_page(self._inv_sub())
            return
        if self._inv_sub() != "Prime Parts":
            self._fill_inv_list()
            return
        tree = self.inv_trees["Prime Parts"]             # the part you clicked stays picked, for the card beside it
        sel = tree.selection()
        self._fill_inv_list()
        aside = self.mine_pane.aside()                   # (a part you opened from a relic, that isn't in the list)
        keep = [i for i in sel or [aside] * bool(aside) if tree.exists(i)] or ([] if aside else tree.get_children("")[:1])     # like All: else the top one
        tree.selection_set(keep)
        self._fill_mine_relics()

    def _fill_inv_list(self):
        sub, tree = self._inv_sub(), self.inv_trees[self._inv_sub()]
        self._inv_rows, self._rows_on = {}, sub          # (one list's rows at a time)
        tree.delete(*tree.get_children())
        self.lbl_inv_total.config(text="")
        if not self.cfg.get("aleca_dat"):
            self._set_empty(tree, f"Your {self.INV_NAMES[sub]} come from AlecaFrame's saved inventory\n"
                                  "Turn it on in Settings, under AlecaFrame", settings=True)
            return
        rows = self._inv_all_rows()
        if rows is None:
            self._set_empty(tree, "Loading the item list…")
            self.preload_in_background()
            return
        if not self._inv_items:
            self._set_empty(tree, "Reading AlecaFrame's saved inventory…")
            if not getattr(self, "_inv_asked", False):     # saved before this tab existed: read it once
                self._inv_asked = True
                self.check_aleca_dat(force=True)
            return
        if sub == "Rivens":
            self._fill_rivens(tree)
            return
        cache = self._inv_prices = core.load_cache(self.cfg["platform"])
        listed = {x.get("slug") for x in (core.load_my_listings().get("items") or [])}
        self._inv_rows, tree._sell, sells = {}, {}, self._sells()
        later = tree._later = {}
        fmt = lambda x: "" if x is None else (f"{x:g}" if isinstance(x, float) else x)
        lot = lambda x: str(round(x)) if x and x >= 100 else fmt(x)       # what many copies are worth: whole plat
        spare_cell = lambda v: "" if not v["spare"] else core.spare_text(v) if len(v.get("spares") or ()) < 2 else \
            f"{v['spare']:,} ({core.spare_text(v)})"         # (the number first: it's sorted by that)
        tick = lambda x: "✓" if x else ""
        shown = sorted(self._inv_shown(sub, rows, cache, listed), key=lambda rv: -(rv[1]["best"] or 0))
        for r, v in shown:
            self._inv_rows[r["slug"]] = (r, v)
            cells = {"name": r["name"], "have": r["have"], "ranks": core.rank_text(r["ranks"], r["max_rank"]),
                     "equip": r["equipped"] or "", "spare": spare_cell(v), "price": fmt(v["price"]),
                     "max": fmt(v.get("max") if r["max_rank"] else v["price"]),       # (no ranks: its one price, or it'd sort last)
                     "sold": fmt(v["sold"]), "worth": lot(v["total"]), "one": fmt(v["one"]),
                     "total": lot(v["total"]), "spare_worth": lot(v["spare_worth"]) if v["spare"] else "", "listed": tick(v["listed"]),
                     "ducats": fmt(r.get("ducats")), "ppd": fmt(v["ppd"]),
                     "vaulted": vaulted_text(r["vaulted"] or False) if r["prime"] else "",
                     "parts": (f"{sum(1 for p in r.get('parts') or [] if p['have'] >= p['need'])}/"
                               f"{len(r.get('parts') or [])}") if r.get("parts") else "",
                     "complete": r.get("complete") or "", "built": r["built"] or "",
                     "mastered": {True: "✓", False: "", None: ""}[r["mastered"]],
                     "parts_total": fmt(v.get("parts_total")), "sell_as": v.get("sell_as", ""),
                     "missing": fmt(v.get("missing")) if v.get("missing") else "",
                     "sell": core.sell_text(sells.get(r["slug"]), r.get("max_rank"))}
            tree._sell[r["slug"]] = self._sell_order(sells.get(r["slug"]))
            if "later" in tree._col_ids and r["prime"]:
                cells["later"], later[r["slug"]] = self._later_cell(r, v["price"])
            if v.get("variants"):
                cells["price"] = f"{cells['price']}*" if cells["price"] != "" else ""
            iid = r["slug"]
            tree.insert("", "end", iid=iid, values=[cells.get(c, "") for c in tree._col_ids])
            for p in r.get("parts") or []:              # under the ▸: each part, have / need
                pp = core.item_price(cache.get(p["slug"]))
                short = pp is not None and p["have"] < p["need"]
                part = {"name": "   " + p["name"], "parts": f"{p['have']}/{p['need']}", "price": fmt(pp),
                        "parts_total": fmt(round(pp * p["need"], 1)) if pp is not None else "",
                        "missing": fmt(round(pp * (p["need"] - p["have"]), 1)) if short else ""}
                tree.insert(iid, "end", values=[part.get(c, "") for c in tree._col_ids])
        self._reapply_sort(tree)
        if sub not in self.item_panes:
            self._show_cols(tree, [c for c in tree._col_ids if c != "sell" or self._sell_on(tree)])
        self._set_empty(tree, "" if shown else "Nothing matches the filters" if not self.v_inv_good.get() else
                        "Nothing here is good to sell right now" if self._sell_known else "Looking at old prices…")
        spare = sum(v["spare_worth"] or 0 for r, v in shown)
        self.lbl_inv_total.config(text=f"{len(shown):,} shown" + (f"  ·  spares worth {round(spare):,}p" if spare else "") +
                                  (f"  ·  {self._inv_held} to hold, projected to go up" if self._inv_held else ""))

    def look_at(self, row):
        """A mod's or arcane's picture was clicked: the big one, and what it does. Or a riven's card."""
        if not row or "pos" not in row and row.get("tab") not in ("Mods", "Arcanes"):
            return
        if "pos" not in row and not core.item_effect(row["item"]):               # a new one, maybe
            self._get_effects(core.DAY)
        if self._look is None:
            self._look = LookView(self)
        self._look.open(row)

    def get_big(self, row):
        """The mouse rests on its picture: have the big one ready for a click."""
        if self._look is None:
            self._look = LookView(self)
        self._look.settled(row)

    def _get_effects(self, max_age=7 * core.DAY):
        """What mods and arcanes do, from Warframe's public files, in the background if the ones here are older than that."""
        if self._effects_busy:
            return
        self._effects_busy = True

        def work():
            core.load_item_effects(max_age)
            self._effects_busy = False
            self.q.put(("effects_ready",))
        threading.Thread(target=work, daemon=True).start()

    def _effects_landed(self):
        for name in ("Mods", "Arcanes"):
            if self.item_panes[name].row:
                self.item_panes[name].draw()
        if self._look is not None and self._look.row:
            self._look.draw()
            self._look.place_it()

    def _inv_open(self, tree):
        sel = tree.selection()
        row = self._inv_rows.get(sel[0]) if sel else None
        if row:
            webbrowser.open(core.riven_market_url(row[0]["weapon"]) if "pos" in row[0]
                            else f"https://warframe.market/items/{row[0]['slug']}")

    def _send_inv_to_chat(self, names, tree, prices=True):
        """WTS messages for the rows picked, into Trade Chat's Custom messages. prices: False leaves them out; Add
        prices there puts them back."""
        by_name = {r["name"]: (r, v) for r, v in self._inv_rows.values()}
        picked = [by_name[n] for n in names if n in by_name]
        rivens = bool(picked) and "pos" in picked[0][0]
        lines = [core.riven_link(r) for r, _ in picked if not r["equipped"]] if rivens else \
            [core.wts_line(r, v) for r, v in picked if v["spare"]]
        if not lines:
            self.v_status.set("No spares in what you picked, so nothing to sell.")
            return
        msgs = self._replace_custom(lines, "WTS", core.RIVEN_MAX_LINKS if rivens else 0, prices)
        if msgs is None:
            return
        left = len(picked) - len(lines)
        self.v_status.set(f"WTS: {len(lines)} items in {len(msgs)} message{'s' if len(msgs) != 1 else ''}"
                          + (f", left out {left} with no spares." if left else "."))

    def _inv_check_prices(self):
        if self._busy() or self._inv_sub() == "Rivens" and self._rivens_busy():
            return
        if not self.cfg.get("aleca_dat"):
            messagebox.showinfo(self._page(), "Turn on 'Read AlecaFrame's saved inventory' in Settings first.")
            return
        rows = self._inv_all_rows()
        if rows is None:
            self.v_status.set("Still loading the item list, try again in a sec.")
            self.preload_in_background()
            return
        if self._inv_sub() == "Rivens":
            shown = self._rivens_shown(self._rivens_to_sell([r for r in core.rivens_you_have() if "pos" in r]))
            self._begin()                                 # all prices first, then the lookups on their own thread
            self.worker = threading.Thread(target=self._check_all, args=(lambda: self.q.put(("rivens_next", shown)),), daemon=True)
            self.worker.start()
            return
        cache = core.load_cache(self.cfg["platform"])
        listed = {x.get("slug") for x in (core.load_my_listings().get("items") or [])}
        # (the parts of sets you have nothing of are left to Prime Parts: one by one they'd take minutes)
        shown = [r if r.get("owned", True) else {**r, "parts": []} for r, v in self._inv_shown(self._inv_sub(), rows, cache, listed)]
        self._begin()
        self.worker = threading.Thread(target=self._check_all, args=(self._run_inv_prices, shown), daemon=True)
        self.worker.start()

    def _start_riven_prices(self, rivens, live=False, lead=""):
        if self._rivens_busy():
            return
        self.riven_stop.clear()
        self.riven_worker = threading.Thread(target=self._run_riven_prices, args=(rivens, live, lead), daemon=True)
        self.riven_worker.start()
        self._show_stop()

    def _run_inv_prices(self, shown):
        log = lambda m: self.q.put(("status", m))
        try:
            platform = self.cfg["platform"]
            user = core.load_settings().get("wfm_user", "").strip()
            try:
                self._get_my_listings(user, self._data["catalogue"])
            except Exception as e:  # noqa: BLE001 - prices still worth checking
                logger.warning("listings not loaded: %s", e)
            cache = core.load_cache(platform)
            todo, left = self._pick_prices(core.items_to_price(shown, cache, self._data["catalogue"]), cache)
            if todo:
                log(f"{self._checked}: checking {len(todo)} prices...")
            t0 = time.time()
            core.fetch_prices(todo, platform, cache, progress=lambda d, n: self.q.put(("progress", d, n, t0)),
                              stop=self.stop_evt, by="steady", split=True)
            self.q.put(("inv_priced",))
            self.q.put(("status", f"{self._checked}: {len(todo)} prices checked.{left}" if todo else ""))
        except core.Stopped as e:
            self.q.put(("inv_priced",))
            self.q.put(("status", str(e) or "Stopped. The prices it got so far are saved."))
        except Exception as e:  # noqa: BLE001
            logger.exception("inventory prices failed")
            self.q.put(("status", f"Couldn't check prices: {e}"))
        self.q.put(("idle",))

    def _build_runs_tab(self):
        pw = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(pw, text="Relic Runs")
        tab = ttk.Frame(pw)
        pw.add(tab, weight=3)
        top = ttk.Frame(tab)
        top.pack(fill="x", pady=(6, 0))
        ttk.Label(top, text="Paste hosts' messages here, one per line").pack(side="left")
        ttk.Button(top, text="Clear", command=lambda: (self.runs_text.delete("1.0", "end"), self._runs_changed())) \
            .pack(side="right")
        self.runs_text = tk.Text(tab, height=5, wrap="none", undo=True)
        self.runs_text.pack(fill="x", pady=(4, 0))
        self.runs_text.bind("<<Modified>>", lambda e: self._runs_modified())
        bar = self._list_bar(
            tab, "Paste hosts' messages from Discord LFG channels, e.g.\n   Mira hosts: Axi N14 4b4 Flawless (20+ Cycles) 2/4\n   :Gem:-Mira hosts: "
                 "Axi B10 4b4 Radiant (20+ Cycles) 3/4\nor type what you see in recruiting chat in game:\n   Mira: H [Axi A10 Relic] rad 3/4      "
                 "(H = hosting)\n   LF [Axi C11 Relic] int                (looking for a squad)\nNo squad size = just them (1/4).\nMixed messages "
                 "work too: 'Neo H5, Hydroid 4b4r' = Neo H5 plus every relic with Hydroid parts, 4b4 Radiant (4b4r / 2b2f = method + refinement).\n"
                 "\nOr paste a list of primes (short names work):\n   Vaub, Limbo, Nek, Chroma, Oberon, Garuda, Khora, Boar & Vectis\nto see which "
                 "relics have their parts, how many ducats they're worth and how many of each relic you have. For ducat runs you can show only 65+ "
                 "or 100 ducat parts.\n\nYou have = how many of that relic you have, by refinement (from Relics).\nWhat to do: Ready = you have "
                 "enough at the run's refinement for every cycle (one relic per cycle). Refine = you need to refine some first, and how many void "
                 "traces that takes (Exceptional 25, Flawless 50, Radiant 100 from Intact). It uses your highest ones first because that's cheaper. "
                 "You can't refine down.\n\nBest part / Price / Avg/crack (at the run's refinement) are Steady prices.\n\n"
                 "Missions = how many missions the run takes. A cycle is over when everyone has used their relic, so 4b4 is 1 mission a cycle, 2b2 "
                 "is 2, 1b1 is 4. You use one relic a cycle either way.\n\n"
                 "Tick Show what's inside and click a run to see what the relic has (rarity, chances, price, ducats), and other relics that drop "
                 "the same best part and how many you have.\n\n"
                 "Green = ready, orange = refine first, grey = can't do it: you don't have enough for every cycle (even if you refine), only have "
                 "higher refinements, or don't have any.")
        self.v_runs_hide_full = tk.BooleanVar(value=True)
        self.v_runs_hide_none = tk.BooleanVar(value=False)
        for var, text in ((self.v_runs_hide_full, "Hide full runs (4/4)"),
                          (self.v_runs_hide_none, "Hide ones I can't do")):
            self._tick(bar, var, text)
            var.trace_add("write", lambda *_: self._fill_runs())
        self.v_runs_details, attach = self._inside_box(bar, "runs_details", False, self._fill_run_alts)
        self.v_runs_ducats = tk.StringVar(value=next(iter(DUCAT_CHOICES)))
        ducats = bar.box(show=False)                         # a pasted list of Primes has one filter of its own
        self._pick(ducats, self.v_runs_ducats, list(DUCAT_CHOICES), label="Parts worth",
                   tip="Which parts of the primes you pasted count (ducat runs want 65 / 100)")
        self.runs_bar, self._runs_boxes, self._primes_boxes = bar, bar.items[:], [bar.items[1], ducats]
        self.v_runs_ducats.trace_add("write", lambda *_: self._fill_primes())
        self.runs = self._tree(tab, RUN_COLS)
        self.runs.bind("<<TreeviewSelect>>", lambda e: self._fill_run_alts())
        self.prime_rows = self._tree(tab, PRIME_LIST_COLS)    # shown instead, for a list of Primes
        self.prime_rows.frame.pack_forget()
        self._primes, self._primes_unknown, self._prime_list = [], [], ""
        self.lbl_runs = ttk.Label(tab, text="", style="Muted.TLabel")
        self.lbl_runs.pack(anchor="w", pady=(4, 0))
        bot = ttk.PanedWindow(pw, orient="horizontal")       # the selected run: its relic | relics like it
        self.runs_pw, self.runs_bot = pw, bot
        attach(pw, bot)
        left, right = ttk.Frame(bot), ttk.Frame(bot)
        bot.add(left, weight=3)
        bot.add(right, weight=2)
        self.lbl_run_parts = ttk.Label(left, text="Click a run to see what's in its relic",
                                       font=ui_font(10, "bold"))
        self.lbl_run_parts.pack(anchor="w", pady=4)
        self.run_parts = self._tree(left, LOOKUP_PART_COLS, rows=6)
        self.run_parts.bind("<Double-1>", self._open_run_part)
        self.lbl_run_alts = ttk.Label(right, text="Click a run to see other relics with its best part",
                                      font=ui_font(10, "bold"))
        self.lbl_run_alts.pack(anchor="w", pady=4)
        self.run_alts = self._tree(right, RUN_ALT_COLS, rows=6)
        self._runs, self._run_info, self._run_alts, self._runs_job = [], {}, {}, None
        self._prime_data = self._game_contents = None
        self._runs_source, self._has_run_lines = "", False

    def _runs_modified(self):
        if self.runs_text.edit_modified():
            self.runs_text.edit_modified(False)
            self._runs_changed()

    def _runs_changed(self):
        """Pasted / typed: show the runs straight away, then check prices a moment after typing stops."""
        text = self._runs_source = self.runs_text.get("1.0", "end")
        self._runs = self._parse_runs(text, self._game_contents)
        # lines that aren't host messages: lists of Primes ("Vaub, Limbo, Nek ... Boar & Vectis")
        self._prime_list = "\n".join(l for l in text.splitlines() if l.strip() and not core.is_run_line(l))
        self._has_run_lines = any(core.is_run_line(l) for l in text.splitlines())
        self._fill_runs()
        if self._runs_job:
            self.after_cancel(self._runs_job)
        self._runs_job = self.after(LOOKUP_DELAY_MS, self._runs_auto) \
            if self._has_run_lines or self._prime_list else None

    @staticmethod
    def _parse_runs(text, contents):
        """Host messages -> runs; Primes named in them ('Neo H5, Hydroid 4b4r') become a run for each relic
        with their parts - that needs the drop tables (contents), loaded with the first price check."""
        if not contents:
            return core.parse_runs(text)
        return core.expand_prime_runs(core.parse_runs(text, core.prime_names(contents)), contents)

    def _runs_auto(self):
        self._runs_job = None
        if self._runs_tab_active() and not self._busy():
            self.start(typed=True)

    def _fill_runs(self):
        sel = self.runs.selection()                      # refilled as prices arrive: keep the selected run
        self.runs.delete(*self.runs.get_children())
        detail = self._inv_detail or {}
        shown, hidden = [], 0
        for i, run in enumerate(self._runs):
            if run.get("traces"):                    # a traces farm: any relic of that era counts
                have = {}
                for relic, refs in detail.items():
                    if relic.split(" ")[0] == run["traces"]:
                        for ref, n in refs.items():
                            have[ref] = have.get(ref, 0) + n
            else:
                have = detail.get(run["relic"], {})
            plan = core.plan_run(run, have)
            if (self.v_runs_hide_full.get() and run["full"]) or \
                    (self.v_runs_hide_none.get() and plan["status"] in ("none", "higher", "short")):
                hidden += 1
                continue
            shown.append((i, run, plan, have))
        rank = lambda x: (RUN_RANK[x[2]["status"]], -((self._run_info.get(x[1]["relic"]) or {}).get("price") or 0)
                          if x[1]["relic"] else 0)
        for i, run, plan, have in sorted(shown, key=rank):
            info = self._run_info.get(run["relic"]) or {}
            ref = run["refinement"]
            ev = (info.get("ev_by") or {}).get(ref or "Intact")
            have_text = self._have_text(have)
            alts = self._run_alts.get(run["relic"])
            owned_alts = sum(1 for a in alts or [] if a["own"])
            alts_text = "" if alts is None else ("none" if not alts else
                                                 f"{len(alts)} relic{'s' if len(alts) > 1 else ''}"
                                                 + (f" · you have {owned_alts}" if owned_alts else ""))
            tag = {"ready": "ready", "refine": "refine"}.get(plan["status"], "none")
            self.runs.insert("", "end", iid=f"r{i}", tags=(tag,), values=(
                run["host"], f"Traces {run['traces']}" if run.get("traces") else
                run["relic"] + (f"  ({run['prime']})" if run.get("prime") else ""),
                "/".join(REF_SHORT[r] for r in run.get("refinements") or []) or "any", run["method"] or "", run["cycles"] or "",
                core.run_missions(run), run["slots"] or "", have_text or ("-" if self._inv_detail else "?"),
                short_refs(plan["text"]) if self._inv_detail else "Sync your relics first",
                info.get("best") or "", star(info.get("price"), info.get("thin")),
                "" if ev is None else f"{ev:.1f}", alts_text,
                vaulted_text(info.get("vaulted")) if info else ""))
        self._reapply_sort(self.runs)
        if sel and self.runs.exists(sel[0]):
            self.runs.selection_set(sel[0])
        self._fill_run_alts()
        ready = sum(1 for _i, _r, p, _h in shown if p["status"] == "ready")
        self.lbl_runs.config(text=(f"{len(shown)} run(s): {ready} ready" + (f"   ·   {hidden} hidden" if hidden else ""))
                             if self._runs else "")
        self._set_empty(self.runs, "" if shown else "Nothing to show\nThe ticks above are hiding the rest" if self._runs else
                        "No runs yet\nPaste hosts' messages above, or a list of primes to find their relics")
        self._fill_primes()

    def _fill_primes(self):
        """A pasted list of Primes: the relics with their parts (65 / 100 ducats), shown instead of runs."""
        primes_view = bool(self._prime_list) and not self._runs
        self.runs_bar.show(self._primes_boxes if primes_view else self._runs_boxes)
        for tree, show in ((self.runs, not primes_view), (self.prime_rows, primes_view)):
            if show and not tree.frame.winfo_manager():
                tree.frame.pack(fill="both", expand=True, before=self.lbl_runs)
            elif not show:
                tree.frame.pack_forget()
        if not primes_view:
            return
        self.prime_rows.delete(*self.prime_rows.get_children())
        data = self._prime_data
        if not data:
            self.lbl_runs.config(text="")
            self._set_empty(self.prime_rows, f"Press {CHECK} to find the relics for these primes")
            return
        min_ducats = DUCAT_CHOICES[self.v_runs_ducats.get()]
        totals, detail = core.current_inventory()[:2]
        rows = core.relics_for_primes(self._primes, data["contents"], data["ducats"], totals, data["vaulted"],
                                      min_ducats)
        hide = self.v_runs_hide_none.get()
        shown = [r for r in rows if r["own"] or not hide]
        for r in shown:
            parts = "   ·   ".join(f"{p[:-len(' Blueprint')] if p.endswith(' Blueprint') else p}  "
                                   f"({d if d is not None else '?'} · {ch:g}%)" for p, d, ch in r["parts"])
            self.prime_rows.insert("", "end", iid=r["relic"], tags=("ready",) if r["own"] else ("none",), values=(
                r["relic"], r["own"] or "", self._have_text(detail.get(r["relic"], {})), parts,
                r["ducats"] if r["ducats"] is not None else "", vaulted_text(r["vaulted"])))
        self._reapply_sort(self.prime_rows)
        self._set_empty(self.prime_rows, "" if shown else "You don't have any of these relics" if rows else "No relics with their parts")
        owned = sum(1 for r in rows if r["own"])
        note = f"   ·   didn't get: {', '.join(self._primes_unknown)}" if self._primes_unknown else ""
        self.lbl_runs.config(text=f"{', '.join(self._primes) or NO_PRIMES}: {len(rows)} relic(s) with "
                                  f"{'parts' if not min_ducats else f'{min_ducats}+ ducat parts'}, you have {owned}"
                                  + (f" (showing those)" if hide else "") + note)

    @staticmethod
    def _have_text(have):
        """{'Radiant': 2, 'Intact': 30} -> '2 Rad · 30 Int' (highest refinement first)."""
        return " · ".join(f"{have[r]} {REF_SHORT[r]}" for r in reversed(core.RUN_REFINEMENTS) if have.get(r))

    def _selected_run_row(self):
        """The relic_report row (with every part) for the selected run, or None."""
        sel = self.runs.selection()
        if not sel or not sel[0].startswith("r") or int(sel[0][1:]) >= len(self._runs):
            return None
        return self._run_info.get(self._runs[int(sel[0][1:])]["relic"])

    def _open_run_part(self, _e):
        sel, r = self.run_parts.selection(), self._selected_run_row()
        if sel and r:
            part = r["parts"][int(sel[0][1:])]
            if part.get("slug"):
                webbrowser.open(f"https://warframe.market/items/{part['slug']}")

    def _fill_run_parts(self):
        """Below the runs, left: everything in the selected run's relic (rarity, chances, price, ducats)."""
        self.run_parts.delete(*self.run_parts.get_children())
        sel = self.runs.selection()
        if not sel or not sel[0].startswith("r"):
            self.lbl_run_parts.config(text="Click a run to see what's in its relic")
            return
        run, r = self._runs[int(sel[0][1:])], self._selected_run_row()
        if not r:
            self.lbl_run_parts.config(text=f"{run['relic']}: press  {CHECK}  to see what's inside")
            return
        self.lbl_run_parts.config(text=f"Inside {r['relic']}  (double-click a part to open it on warframe.market)")
        self._render_parts(self.run_parts, r)

    def _fill_run_alts(self):
        """Below the runs: the selected run's relic, and other relics that drop its most valuable part."""
        if not self.v_runs_details.get():           # the pane is hidden
            return
        self._fill_run_parts()
        self.run_alts.delete(*self.run_alts.get_children())
        sel = self.runs.selection()
        if not sel or not sel[0].startswith("r"):
            self.lbl_run_alts.config(text="Click a run to see other relics with its best part")
            return
        run = self._runs[int(sel[0][1:])]
        best = (self._run_info.get(run["relic"]) or {}).get("best")
        alts = self._run_alts.get(run["relic"])
        if not best or alts is None:
            self.lbl_run_alts.config(text=f"{run['relic']}: press  {CHECK}  first to get prices")
            return
        detail = self._inv_detail or {}
        self.lbl_run_alts.config(text=f"{best} is also in {len(alts)} other relic{'s' if len(alts) != 1 else ''}"
                                 if alts else f"{best} is only in {run['relic']}")
        pct = lambda x: "" if x is None else f"{x:g}%"
        for a in alts:
            self.run_alts.insert("", "end", iid=a["relic"], tags=("ready",) if a["own"] else (), values=(
                a["relic"], a["own"] or "", self._have_text(detail.get(a["relic"], {})), pct(a["intact"]),
                pct(a["radiant"]), vaulted_text(a["vaulted"])))
        self._reapply_sort(self.run_alts)

    def _run_runs(self, params, force_live=False, typed=False):
        log = lambda m: self.q.put(("status", m))
        try:
            catalogue, _, contents = self._game_data(params["platform"], log)
            runs = self._parse_runs(self._runs_source, contents)          # now Primes in messages count too
            self.q.put(("runs_parsed", runs, contents))
            names = list(dict.fromkeys(r["relic"] for r in runs if r["relic"] in contents))
            reuse = 0 if force_live else max(params["reuse_min"], self.cfg["lookup_hours"] * 60)
            t0 = time.time()

            def update(rows, done, total):
                self.q.put(("runs_update", rows, done, total))
                if total:
                    self.q.put(("progress", done, total, t0))

            vaulted = core.relic_vaulted_map(catalogue)
            if self._prime_list:
                found, unknown = core.match_primes(self._prime_list, core.prime_names(contents))
                self.q.put(("primes", found, unknown, {
                    "contents": contents, "vaulted": vaulted,
                    "ducats": {core.name_of(i): i.get("ducats") for i in catalogue}}))
            owned = core.current_inventory()[0]
            rows = core.lookup_relics(names, contents, catalogue, params["platform"], params["by"], reuse,
                                      owned=owned, on_update=update, stop=self.stop_evt,
                                      ask=self._skip_if_long if typed else self._ask_if_long) if names else []
            alts = {r["relic"]: core.relics_with_part(r["best"], contents, exclude=r["relic"], owned=owned,
                                                      vaulted=vaulted) for r in rows if r.get("best")}
            missing = len({r["relic"] for r in runs if r["relic"] and r["relic"] not in contents})
            self.q.put(("runs_done", rows, missing, alts))
        except core.Stopped as e:
            self.q.put(("status", str(e) or "Stopped. Some prices here are saved ones."))
            self.q.put(("idle",))
        except Exception as e:  # noqa: BLE001
            logger.exception("relic runs failed")
            self.q.put(("error", str(e)))

    def _build_chat_tab(self):
        """Pick a list at the top; under it what goes in (left) and the messages it makes (right)."""
        tab = ttk.Frame(self.nb)
        self.nb.add(tab, text="Trade Chat")
        kind = self.cfg.get("chat_kind")
        self.v_chat_kind = tk.StringVar(value=kind if kind in core.CHAT_KINDS else core.CHAT_KINDS[0])
        self.v_chat_min = tk.IntVar(value=self.cfg["threshold"])
        self.v_chat_type = tk.StringVar(value=core.CHAT_TYPES[0])
        self.v_chat_vaulted = tk.StringVar(value=core.CHAT_VAULTED[0])
        self.v_chat_popular = tk.BooleanVar(value=False)
        self.v_chat_popular_min = tk.IntVar(value=core.POPULAR_MIN_SELLERS)
        self.v_listing_show = tk.StringVar(value=core.LISTING_SHOW[0])      # the listings: which
        self.v_chat_order = tk.StringVar(value=core.CHAT_ORDERS[0])

        pick = ttk.Frame(tab)
        pick.pack(fill="x", pady=(6, 10))
        help_icon(pick, CHAT_HELP).pack(side="right")
        self.b_chat_lists = {}
        for name, kinds, tip in CHAT_LISTS:
            b = self.b_chat_lists[name] = ttk.Button(pick, text=name, command=lambda k=kinds: self._chat_list(k))
            b.pack(side="left", padx=(16, 0) if kinds[0] == core.LISTINGS_KIND else 0)
            Tooltip(b, tip)

        body = self.chat_body = ttk.Frame(tab)
        body.pack(fill="both", expand=True)
        left, right = self.chat_left, self.chat_right = ttk.Frame(body), ttk.Frame(body)
        self._chat_stacked = None
        body.bind("<Configure>", lambda e: self._chat_place(e.width, e.height))

        # ----- left: what goes in the messages
        head = self.chat_left_head = ttk.Frame(left, height=36)
        head.pack(fill="x")
        head.pack_propagate(False)
        b = self.b_chat_all = ttk.Button(head, text="", style="Ghost.TButton", command=self._chat_all)
        b.pack(side="right")
        Tooltip(b, "Untick everything so you can pick just a few, or tick it all again")
        self.lbl_chat = ttk.Label(head, text="", font=ui_font(11, "bold"))
        self.lbl_chat.pack(side="left")
        self.lbl_chat_note = ttk.Label(head, text="", style="Muted.TLabel")
        self.lbl_chat_note.pack(side="left", padx=(10, 0), pady=(2, 0))
        bar = self.chat_bar = self._list_bar(left, "")
        bar.pack(pady=(2, 8))
        boxes = self._chat_boxes = {k: bar.box(show=False) for k in ("sets", "show", "min", "order", "type", "vaulted",
                                                                     "popular", "more")}
        self.v_chat_sets = tk.StringVar(value=CHAT_PARTS[0])
        self._pick(boxes["sets"], self.v_chat_sets, CHAT_PARTS, width=9,
                   on_change=lambda: self.v_chat_kind.set("Prime sets" if self.v_chat_sets.get() == CHAT_PARTS[1] else "Prime parts"))
        self.v_chat_show = tk.StringVar(value=CHAT_MY_ITEMS[0])
        self._pick(boxes["show"], self.v_chat_show, CHAT_MY_ITEMS, self._chat_show_picked)
        self.lbl_chat_min = ttk.Label(boxes["min"], text="")
        self.lbl_chat_min.pack(side="left")
        ttk.Spinbox(boxes["min"], from_=0, to=10000, increment=5, textvariable=self.v_chat_min, width=5) \
            .pack(side="left", padx=(6, 4))
        ttk.Label(boxes["min"], text="plat").pack(side="left")
        self.cb_chat_order = self._pick(boxes["order"], self.v_chat_order, core.CHAT_ORDERS, width=16)
        self._pick(boxes["type"], self.v_chat_type, core.CHAT_TYPES)
        self._pick(boxes["vaulted"], self.v_chat_vaulted, core.CHAT_VAULTED)
        self._tick(boxes["popular"], self.v_chat_popular, "Popular", tip="Only shows the easiest relics to find for each part: the one with the "
                                                                         "most trades in 90 days and the one with the most sellers on "
                                                                         "warframe.market. Leaves out relics under the min sellers. You need to "
                                                                         "press Check prices first.")
        sp = ttk.Spinbox(boxes["popular"], from_=0, to=100, increment=1, textvariable=self.v_chat_popular_min, width=3)
        sp.pack(side="left", padx=(4, 4))
        Tooltip(sp, f"Min sellers. Under {core.POPULAR_MIN_SELLERS} it gets hard to find.")
        ttk.Label(boxes["popular"], text="sellers").pack(side="left")
        self.b_chat_filters = ttk.Button(boxes["more"], style="Ghost.TButton", command=self._chat_more_filters)
        self.b_chat_filters.pack(side="left")
        self._chat_mode = "items"
        self._chat_kind = None        # the list whose Start / Between / End / order / Add prices are shown

        # the rows as a table: never on screen, but the right-click menu and Export CSV go by it
        self.chat_items = self._tree(left, CHAT_ITEM_COLS, multi=True)
        self.chat_items.box.pack_forget()
        self.chat_cards = ChatCards(left, self)
        # Custom messages: your own text, one message per line (instead of the cards)
        self.chat_custom_box = ttk.Frame(left)
        note = ttk.Label(self.chat_custom_box, style="Muted.TLabel", text="One message per line. [Item names] turn into links in game. Untick a "
                                                                          "message on the right to save it for later.")
        note.pack(fill="x", pady=(4, 8))
        note.bind("<Configure>", lambda e: note.config(wraplength=max(200, e.width - 4)))
        self.chat_custom = tk.Text(self.chat_custom_box, width=20, height=8, wrap="word", undo=True, font=ui_font(10), padx=10,
                                   pady=8, spacing3=6)
        self.chat_custom.pack(fill="both", expand=True)
        self.chat_custom.insert("1.0", self.cfg.get("chat_custom", ""))
        self.chat_custom.edit_modified(False)
        self.chat_custom.bind("<<Modified>>", lambda e: self._chat_custom_changed())

        # ----- right: the messages
        head = ttk.Frame(right, height=36)
        head.pack(fill="x")
        head.pack_propagate(False)
        self.lbl_chat_msgs = ttk.Label(head, text="", font=ui_font(11, "bold"))
        b = ttk.Button(head, text="Copy next", command=self._chat_copy_next, style="Accent.TButton")
        b.pack(side="right")
        Tooltip(b, "Copies the first message, then the second, and so on. Or click any message to copy that one.")
        b = ttk.Button(head, text="Auto-post…", command=self._chat_autopost)
        b.pack(side="right", padx=(0, 6))
        Tooltip(b, "Posts these messages in trade chat for you with AutoHotkey. One key sends the next one, another posts by itself every ~2 "
                   "minutes while you watch (change the keys in Settings).")
        self.lbl_chat_msgs.pack(side="left")
        # how the messages are written; what you set once, if ever, is under More options
        opts = self.chat_opts = self._list_bar(right, "")
        opts.pack(pady=(2, 8))
        self.v_chat_start, self.v_chat_end = tk.StringVar(value="WTB"), tk.StringVar(value="")
        self.v_chat_sep = tk.StringVar(value="")
        self.v_chat_prices = tk.BooleanVar(value=False)
        self.v_chat_short = tk.BooleanVar(value=False)
        self.v_chat_fill = tk.BooleanVar(value=self.cfg.get("chat_fill", True))

        def entry(label, var, width, tip=None, show=True):
            f = opts.box(show)
            ttk.Label(f, text=label).pack(side="left", padx=(0, 6))
            e = ttk.Entry(f, textvariable=var, width=width)
            e.pack(side="left")
            if tip:
                Tooltip(e, tip)
            return f
        self._chat_opts = [entry("Start", self.v_chat_start, 7, "e.g. WTB or WTS"),
                           entry("End", self.v_chat_end, 10, "e.g. one price for all of them: 6:15p = 15p for any 6")]
        f = opts.box()
        self._tick(f, self.v_chat_prices, "Add prices", tip="Relics: your 'up to' price. Sets and parts: what they sell for. Your own listings: "
                                                            "what you're asking")
        self._chat_opts.append(f)
        f = self.chat_short_box = opts.box()                 # relics only
        self._tick(f, self.v_chat_short, "Short names", tip="Lith C3,C4,C8 Meso C4,K4 instead of [Lith C3 Relic] [Lith C4 Relic]... Fits a lot more "
                                                            "relics in one message, but they won't be links in game.")
        self._chat_opts.append(f)
        f = opts.box()
        self.b_chat_more = ttk.Button(f, style="Ghost.TButton",
                                      command=lambda: self._chat_more(not self.cfg.get("chat_more")))
        self.b_chat_more.pack(side="left")
        self._chat_opts.append(f)
        self._chat_opts_more = [
            entry("Between items", self.v_chat_sep, 5, "e.g. | for '[A] 500p | [B] 200p'. Empty = just a space.", False)]
        f = opts.box(show=False)
        self._tick(f, self.v_chat_fill, "Fill last message", tip="If the last message has room left, fill it with items from the start of the list. "
                                                                 "Like 6 rivens at 5 a message: 1-5, then 6 + 1-4.")
        self._chat_opts_more.append(f)
        f = self.chat_custom_opts = opts.box(show=False)     # Custom messages: the only option that applies
        self.v_custom_prices = tk.BooleanVar(value=False)
        self.cb_custom_prices = self._tick(f, self.v_custom_prices, "Add prices", self._custom_prices_ticked,
                                           tip="Untick to take out the prices after the [items]. Tick to put them back.")
        self.lbl_chat_last = ttk.Label(right, text="", style="Muted.TLabel", justify="left")     # auto-post: what it sent last
        right.bind("<Configure>", lambda e: self.lbl_chat_last.config(wraplength=max(200, e.width - 8)))
        self.chat_msgs = ChatMessages(right, self)
        self.chat_msgs.frame.pack(fill="both", expand=True)

        self._chat_excluded = set()   # chat_key()s of the rows left out of the messages
        self._chat_aside = set()      # those of them that were left out when a page sent its list: they come last
        self._chat_keys = {}          # card -> its chat_key
        self._autopost_live = False   # once the auto-post script is started, keep its message file current
        self._autopost_last = None    # the last message it sent (core.read_autopost_last)
        self._chat_messages = []
        self._chat_copied = set()     # the messages you copied since the first one
        self._chat_next = 0
        self._chat_loading = True     # several choices change at once: fill the page after the last one
        self._chat_kind_changed()
        self.v_chat_kind.trace_add("write", lambda *_: (self._chat_kind_changed(), self._update_head()))
        for v in (self.v_chat_min, self.v_chat_type, self.v_chat_vaulted, self.v_chat_order,
                  self.v_chat_popular, self.v_chat_popular_min, self.v_listing_show,
                  self.v_chat_start, self.v_chat_sep, self.v_chat_end, self.v_chat_prices,
                  self.v_chat_fill, self.v_chat_short):
            v.trace_add("write", lambda *_: self._fill_chat())
        self._chat_loading = False

    def _chat_place(self, w, h):
        """The two halves beside each other, or over each other in a tall, narrow window."""
        stacked = w < 1000 and h >= 850
        if w < 200 or stacked == self._chat_stacked:
            return
        self._chat_stacked = stacked
        body, gap = self.chat_body, 14
        for n in (0, 1):
            body.columnconfigure(n, weight=0 if stacked and n else 1, uniform="" if stacked else "half", minsize=0)
            body.rowconfigure(n, weight=0 if n and not stacked else 1, uniform="half" if stacked else "", minsize=0)
        self.chat_left.grid(row=0, column=0, sticky="nsew", padx=(0, 0 if stacked else gap), pady=(0, gap if stacked else 0))
        self.chat_right.grid(row=int(stacked), column=int(not stacked), sticky="nsew")

    # ---------- Stats ----------

    def _stat_choice(self):
        return next(f for f in core.STAT_FIELDS if f[1] == self.v_stat.get())

    @staticmethod
    def _stat_fields(points):
        """The stats that get a box. Kuva only once it's known: it takes AlecaFrame's saved inventory."""
        return [f for f in core.STAT_FIELDS if f[0] != "kuva" or core.stat_series(points, "kuva")]

    def _maybe_refresh_stats(self):
        """Opening Stats: fetch fresh data if it's been over 30 min and nothing else is running."""
        fetched = self._stats.get("fetched")
        if fetched and time.time() - fetched < 1800:
            return
        if core.load_settings().get("aleca_token", "").strip() and not self._busy():
            self._refresh_stats()

    def _refresh_stats(self):
        if self._busy():
            return
        tok = self._token()
        if not tok:
            return
        self._begin()
        self.v_status.set("Getting stats from AlecaFrame...")
        self.worker = threading.Thread(target=self._run_stats, args=(tok,), daemon=True)
        self.worker.start()

    def _run_stats(self, tok):
        try:
            stats = core.fetch_aleca_stats(tok)
            self.q.put(("stats", stats))
            self.q.put(("status", f"Got your stats from AlecaFrame ({len(stats['points'])} data points)."))
            self.q.put(("idle",))
        except Exception as e:  # noqa: BLE001
            logger.exception("AlecaFrame stats failed")
            self.q.put(("error", str(e)))

    def _sync_stats(self, tok):
        """After a relic sync (worker thread): grab the stats too. Failure only goes to the log."""
        try:
            time.sleep(1.1)  # AlecaFrame allows ~1 request/second
            self.q.put(("stats", core.fetch_aleca_stats(tok)))
        except Exception as e:  # noqa: BLE001
            logger.warning("stats sync skipped: %s", e)

    def _set_stat(self, what, value):
        """A box, a period, what the graph shows or Graphs / Week / Worth was clicked: 'stat', 'stat_range', 'stat_view' or
        'stat_page' (all remembered)."""
        getattr(self, f"v_{what}").set(value)
        if self.cfg.get(what) != value:
            self.cfg[what] = value
            self.save_cfg()
        self._draw_stats()

    def _stat_bars(self):
        """The graph shows bars: a count, or what was gained and used."""
        return self._stat_choice()[2] == "count" or self._stat_shows() != "Amount"

    def _stat_shows(self):
        """What the graph shows of the stat that's picked. Only plat has a Where from."""
        view = self.v_stat_view.get()
        return "Amount" if view == STAT_FROM and self._stat_choice()[0] != "plat" else view

    def _stats_clock(self):
        """Every minute: how long ago it was, and after the daily reset everything (today, trades left)."""
        self.after(60_000, self._stats_clock)
        if self._stats_tab_active():
            if time.time() // core.STAT_DAY != self._stats_day:
                self._draw_stats()
            else:
                self._stats_head()

    def _stats_head(self):
        """Beside the title: how old the numbers are, and the trades you have left today."""
        last = self._stats.get("last_update") or self._stats.get("fetched")
        text = f"from AlecaFrame, {ago(round((time.time() - last) / 60))}" if last else ""
        left = self._trades_left
        if text and left and left["limit"]:
            text += f"   ·   {left['left']} of {left['limit']} trades left until " + time.strftime(
                "%H:%M", time.localtime(left["resets"]))
        self.lbl_stats_updated.config(text=text)

    def _draw_week(self, now):
        """Stats, Week."""
        start = core.week_start(now) - 7 * self.stat_week_back * core.STAT_DAY
        w, first = core.stat_week(self._stats, start, now), min(
            [x[0]["ts"] for x in (self._stats.get("points"), self._stats.get("own_points"), self._stats.get("trades")) if x] or [now])
        day = lambda ts: day_text(ts, "%b %d")
        self.lbl_week.config(text=("This week, " if not self.stat_week_back else "") +
                             f"{day(start)} – {day(start + 6 * core.STAT_DAY)}")
        self.b_week_next.config(state="normal" if self.stat_week_back else "disabled")
        self.b_week_back.config(state="normal" if first < start else "disabled")

        def tile(who, name, pair, sign=False):
            n, before = pair
            text = lambda v: ("+" if v > 0 and sign else "") + fmt_num(v).replace("-", "−")
            return {"id": who, "name": name, "number": "?" if n is None else text(n),
                    "note": "" if n is None or before is None else "same" if n == before else
                    f"{'▲' if n > before else '▼'} from {text(before)}",
                    "color": "green" if n is not None and before is not None and n > before and who != "bought" else "muted"}
        s = w["stats"]
        self.week_tiles.show([tile("Platinum", "Platinum", s["plat"], True), tile("sold", "Sold for", w["sold"]),
                              tile("bought", "Bought for", w["bought"]), tile("Trades", "Trades", w["count"]),
                              tile("Relics opened", "Relics opened", s["relicOpened"]), tile("Endo", "Endo", s["endo"], True),
                              *([tile("Kuva", "Kuva", s["kuva"], True)] if s["kuva"][0] is not None else []),
                              tile("Credits", "Credits", s["credits"], True),
                              tile("Vitus Essence", "Vitus Essence", s["vitus"], True)], None)
        rater = self._trade_rater()
        self.stat_week.show({"days": w["days"], "now": now, "kinds": core.plat_by_kind(w["trades"], rater) if rater else None,
                             "sales": self._week_sales(w["trades"], rater)})

    def _week_sales(self, trades, rater, most=12):
        """The week's biggest sales, each with one person as one."""
        deals = [(sum(t["plat_in"] - t["plat_out"] for t in g), g) for g in core.group_trades(trades)]
        out = []
        for net, g in sorted((x for x in deals if x[0] > 0), key=lambda x: -x[0])[:most]:
            t, d = core.merge_trades(g), rater and rater.rate(g)
            main = self._trade_main({"rated": d, "t": t, "net": net})
            who = f"to {t['user']}" if t.get("user") else ""
            out.append({"face": main[0][0] if main else {"thumb": ""}, "title": self._trade_title(main), "price": f"{net:,}p",
                        "note": "  ·  ".join(x for x in (time.strftime("%a", time.gmtime(t["ts"])), who) if x),
                        "rank": d and d["level"]})
        return out

    def _week_step(self, n):
        self.stat_week_back = max(0, self.stat_week_back + n)
        self._draw_stats()

    def _worth(self):
        """core.worth_now of everything you have, None before the item list is here."""
        if self._inv_all_rows() is None:
            return None
        relics = [dict(r, detail=self._inv_detail.get(r["relic"])) for r in self.mine_rows]
        return core.worth_now(self._inv_items, relics, [r for r in core.rivens_you_have() if "pos" in r], core.load_cache(self.cfg["platform"]))

    def _note_worth(self):
        """Prices were checked or your stuff was read: remember what it's worth today, for Stats."""
        files = tuple(os.path.getmtime(f) if os.path.exists(f) else 0 for f in (core.CACHE_FILE, core.MY_ITEMS_FILE, core.INVENTORY_FILE, core.RIVEN_LOWS_FILE))
        if self._data is None or self._worth_at == files or not self.mine_rows and any(core.current_inventory()[0].values()):
            return                                       # (not without your relics)
        self._worth_at = files
        try:
            core.note_worth(self._worth(), self._plat_now())
        except Exception:  # noqa: BLE001 - only for Stats
            logger.exception("worth not saved")

    def _plat_now(self):
        """The plat you had at AlecaFrame's last look, None if it isn't known."""
        return next((v for _t, v in reversed(core.stat_series(core.merged_points(self._stats), "plat"))), None)

    def _draw_worth(self, points, now):
        """Stats, Worth."""
        got, plat = self._worth(), self._plat_now()
        self._note_worth()
        saved, total = core.load_worth(), got["total"] if got else 0
        text = lambda n: f"{n:,}p" if n < 1e6 else f"{fmt_num(n)}p"
        before = next((p for p in reversed(saved) if p["ts"] <= now - 30 * core.STAT_DAY), saved[0] if saved else None)
        note, color = "", "muted"
        if total and before and before["ts"] // core.STAT_DAY < now // core.STAT_DAY:
            change = total - before["total"]
            note = f"{'▲' if change > 0 else '▼'} {fmt_num(abs(change))} since {day_text(before['ts'], '%b %d')}" if change else "no change"
            color = "green" if change > 0 else "red" if change else "muted"
        tiles = [{"id": "stuff", "name": "Your stuff", "number": text(total) if total else "?", "note": note, "color": color}]
        if plat is not None:
            tiles += [{"id": "Platinum", "name": "Platinum", "number": text(plat), "note": "", "color": "muted"},
                      {"id": "both", "name": "Together", "number": text(total + plat), "note": "", "color": "muted"}]
            goal = self.cfg.get("plat_goal") or 0
            g = goal and core.plat_goal(points, goal, now)
            tiles.append({"id": "goal", "name": "Plat goal", "number": text(goal) if goal else "Set one", "color": "green" if g and g["done"] else "muted", "note":
                          "" if not g else "you're there!" if g["done"] else f"about {day_text(g['day'], '%b %d' if g['day'] - now < 300 * core.STAT_DAY else '%b %Y')}, "
                          f"+{g['per_day']:.0f} a day" if g["day"] else "not at this pace"})
        self.worth_tiles.show(tiles, None)
        by_slug = {r["slug"]: r["item"] for r in (self._inv_items or {}).values()}
        out = []
        for x in (got["top"] if got else [])[:14]:
            face = self._item_face(it=by_slug[x["slug"]]) if x["slug"] else {"thumb": core.relic_art(x["relic"]) if "relic" in x else "", "kind": x["kind"].rstrip("s")}
            out.append({"face": face, "title": x["name"], "price": f"{round(x['plat']):,}p", "rank": None,
                        "note": f"{x['n']:,} × {plat_text(x['each'])}p" if x["n"] > 1 else x["kind"].rstrip("s")})
        self.stat_worth.show({"points": [(p["ts"], p["total"]) for p in saved], "kinds": got["kinds"] if got else [], "sales": out, "empty":
                              "Loading the item list…" if got is None else "" if total else "Nothing to count yet. Sync AlecaFrame, then press Check prices on an items page."})

    def _worth_picked(self, who):
        """A box on Worth."""
        if who == "goal":
            if self.goal_dlg is None:
                self.goal_dlg = GoalDialog(self)
            self.goal_dlg.lift()
        elif who == "Platinum":
            self._set_stat("stat", who)
            self._set_stat("stat_page", "Graphs")

    def _week_picked(self, who):
        """A box on Week: its graph."""
        if who in ("sold", "bought"):
            who = "Platinum"
            self._set_stat("stat_view", STAT_FROM)
        self._set_stat("stat", who)
        self._set_stat("stat_page", "Graphs")

    def _draw_stats(self):
        """The whole Stats page, from the saved history."""
        key, label, kind = self._stat_choice()
        period = self.v_stat_range.get()
        days = STAT_RANGES.get(period)
        points, now = core.merged_points(self._stats), time.time()
        self._stats_day = now // core.STAT_DAY
        self._trades_left = core.trades_left(self._stats, now)
        self._stats_head()
        week, worth = self.v_stat_page.get() == "Week" and bool(points), self.v_stat_page.get() == "Worth"
        for buttons, on in ((self.b_stat_ranges, period), (self.b_stat_views, self._stat_shows()),
                            (self.b_stat_pages, self.v_stat_page.get())):
            for name, b in buttons.items():
                b.config(style="ScopeOn.TButton" if name == on else "Scope.TButton")
        if key == "plat":
            self.b_stat_views[STAT_FROM].pack(side="left")
        else:
            self.b_stat_views[STAT_FROM].pack_forget()
        self._stat_bar.show([] if worth else [self._week_box] if week else self._stat_boxes[:1] if kind == "count" else self._stat_boxes)
        for show, parts in ((week, (self.week_tiles, self.stat_week)), (worth, (self.worth_tiles, self.stat_worth)),
                            (not week and not worth and points, (self.stat_tiles, self.stat_sum))):
            for w in parts:                              # (the graph itself is there without any data too: it says so)
                if not show:
                    w.cv.pack_forget()
        if worth:
            self.stats_canvas.pack_forget()
            self._offer_settings(self.stats_canvas, False)
            if not self.worth_tiles.cv.winfo_manager():
                self.worth_tiles.cv.pack(fill="x", pady=(0, 8))
                self.stat_worth.cv.pack(fill="both", expand=True, pady=(0, 6))
            return self._draw_worth(points, now)
        if week:
            self.stats_canvas.pack_forget()
            if not self.week_tiles.cv.winfo_manager():
                self.week_tiles.cv.pack(fill="x", pady=(0, 8))
                self.stat_week.cv.pack(fill="both", expand=True, pady=(0, 6))
            return self._draw_week(now)
        if not self.stats_canvas.winfo_manager():
            self.stats_canvas.pack(fill="both", expand=True, pady=(0, 6))
        self._stat_views = {l: core.stat_view(points, k, t, days, now) for k, l, t in self._stat_fields(points)} if points else {}
        for w in (self.stat_tiles.cv, self.stat_sum.cv):
            if points and not w.winfo_manager():
                w.pack(fill="x", pady=(0, 8), before=self.stats_canvas)
        self.stat_tiles.show([self._stat_tile(l, t, points, k) for k, l, t in self._stat_fields(points)] if points else [], label)
        facts = self._stat_facts(self._stat_views.get(label), kind, days)
        if self._stat_shows() == STAT_FROM:
            facts = self._plat_facts(days, now)
        elif key == "trades" and facts and self._trades_left["limit"]:
            facts[1] = "Today", f"{self._trades_left['used']} of {self._trades_left['limit']}"
            facts.insert(2, ("Left today", str(self._trades_left["left"])))
        self.stat_sum.show(facts, {}, 0)
        self._draw_stat_graph()

    def _stat_tile(self, label, kind, points, key):
        """One stat's box (StatTiles)."""
        v = self._stat_views[label]
        tile = {"id": label, "name": label, "color": "muted"}
        if v is None:                                    # nothing in this period: still what you last had
            had = core.stat_series(points, key)
            return {**tile, "number": "0" if kind == "count" else fmt_num(had[-1][1]) if had else "?", "note": "no data"}
        if kind == "count":
            left = self._trades_left["left"] if key == "trades" else None
            return {**tile, "number": f"{v['gained']:,}", "bars": [b[2] for b in v["bars"]],
                    "color": "orange" if left == 0 else "muted",
                    "note": f"{v['today']:,} today" if left is None else f"{left} left today" if left else "none left today"}
        net = v["net"]
        return {**tile, "number": f"{v['now']:,}" if v["now"] < 1e6 else fmt_num(v["now"]),
                "note": "no change" if not net else f"{'▲' if net > 0 else '▼'} {fmt_num(abs(net))}",
                "color": "green" if net > 0 else "red" if net else "muted", "line": [x for _t, x in v["series"]]}

    def _stat_trades(self, days, now):
        """The trades of the period that's picked."""
        since = core.stat_since(days, now)
        return [t for t in self._stats.get("trades") or [] if since is None or t["ts"] >= since]

    def _plat_facts(self, days, now):
        """The band over Where from."""
        trades, v = self._stat_trades(days, now), self._stat_views.get("Platinum")
        s, sales = core.trade_summary(trades), sum(1 for t in trades if t["plat_in"])
        more = lambda n: f"{n:+,}".replace("-", "−") if n else "0"
        facts = [("Sold for", f"{s['earned']:,}"), ("Bought for", f"{s['spent']:,}"), ("Net", more(s["net"])),
                 ("Sales", f"{sales:,}"), ("Plat per sale", f"{s['earned'] / sales:,.0f}" if sales else "0")]
        if v and days != 1:                              # (AlecaFrame sees your plat at loading screens: too late for one day)
            facts.append(("Not from trades", more(v["net"] - s["net"])))
        return facts

    @staticmethod
    def _stat_facts(v, kind, days):
        """[(what, number)] for the band over the graph."""
        if v is None:
            return []
        more = lambda n: "0" if not n else ("+" if n > 0 else "−") + (f"{abs(n):,}" if abs(n) < 1e6 else fmt_num(abs(n)))
        plain = lambda n: f"{n:,}" if n < 1e7 else fmt_num(n)
        count, facts = kind == "count", []
        if count:
            facts += [("Total", plain(v["gained"])), ("Today", plain(v["today"]))]
        else:
            facts += [("Now", plain(v["now"])), ("Gained", more(v["gained"])), ("Used", more(-v["used"])),
                      ("Net", more(v["net"]))]
        if days != 1:
            each = v["per_day"]
            facts.append(("Per day", (f"{each:.1f}" if abs(each) < 10 else f"{each:,.0f}") if count else more(round(each))))
            if v["best"]:
                facts.append((f"Best day, {day_text(v['best'][0], '%b %d')}", plain(v["best"][1]) if count else more(v["best"][1])))
        if v["before"] is not None:
            facts.append(("24 h before" if days == 1 else f"{days} days before",
                          plain(v["before"]) if count else more(v["before"])))
        return facts

    def _draw_stat_graph(self):
        """The graph of the box you clicked: a line, or bars."""
        c = self.stats_canvas
        p = PALETTES[current_mode()]
        c.delete("all")
        c.configure(background=p["field"])
        self._stats_pts, self._stats_geom, self._kind_rows = [], None, []
        W, H = max(c.winfo_width(), 300), max(c.winfo_height(), 100)
        key, label, kind = self._stat_choice()
        token = key != "kuva" and not self._stats.get("points")          # nothing from AlecaFrame's stats yet (your Kuva doesn't need it)
        self._offer_settings(c, token)
        v = self._stat_views.get(label)
        if v is None:
            c.create_text(W / 2, H / 2, fill=p["muted"], width=W - 80, justify="center", font=ui_font(10),
                          text="No stats yet. Add your AlecaFrame public token in Settings, then press Sync AlecaFrame." if token else
                          f"No {label} data for this time.")
            return
        if self._stat_shows() == STAT_FROM:
            rater, trades = self._trade_rater(), self._stat_trades(STAT_RANGES.get(self.v_stat_range.get()), time.time())
            mid, wait = W / 2, "" if rater else "Loading the item list…"
            sold, bought = (core.plat_by_kind(trades, rater, buying) if rater else [] for buying in (False, True))
            for x0, x1, title, kinds, color, none in (
                    (20, mid - 20, "Came from", sold, p["green"], "You didn't sell anything in this time"),
                    (mid + 20, W - 20, "Went to", bought, p["red"], "You didn't buy anything in this time")):
                self._kind_rows += kind_bars(c, p, x0, 14, x1, H - 8, title, kinds, color, wait or none,
                                             max(len(sold), len(bought)))
            return
        bars, hours = self._stat_bars(), v["step"] < core.STAT_DAY
        left, right, top, bottom = 66, 20, 30 if bars and kind != "count" else 16, 28
        pw, ph = W - left - right, H - top - bottom
        if bars:
            vals = [0] + [b[2] for b in v["bars"]] + ([] if kind == "count" else [-b[3] for b in v["bars"]])
            t0, t1 = v["bars"][0][0], v["bars"][-1][1]
        else:
            vals = [x for _t, x in v["series"]]
            t0, t1 = v["series"][0][0], v["series"][-1][0]
            if t1 - t0 < 3600:
                t0, t1 = t0 - 43200, t1 + 43200
        lo, hi = min(vals), max(vals)
        ticks = nice_ticks(lo, hi if hi > lo or not bars else lo + 1, max(2, min(5, int(ph // 34))))
        if kind == "count":
            ticks = [x for x in ticks if x == int(x)]    # (no half relics)
        lo, hi = ticks[0], ticks[-1]
        X = lambda t: left + (t - t0) / (t1 - t0) * pw
        Y = lambda n: top + ph - (n - lo) / ((hi - lo) or 1) * ph

        grid = mix(p["field"], p["border"], 0.6)
        for tv in ticks:
            c.create_line(left, Y(tv), left + pw, Y(tv), fill=grid)
            c.create_text(left - 8, Y(tv), text=fmt_num(tv).replace("-", "−"), anchor="e", fill=p["muted"], font=ui_font(8))
        for t, text in self._stat_dates(v, t0, t1, bars, max(2, int(pw // 90))):
            c.create_text(X(t), top + ph + 8, text=text, anchor="n", fill=p["muted"], font=ui_font(8))
        if bars:
            c.create_line(left, Y(0), left + pw, Y(0), fill=p["muted"])
            up = p["accent"] if kind == "count" else p["green"]
            for a, b, more, less in v["bars"]:
                x0, x1 = X(a), X(b)
                gap = 1 if x1 - x0 > 4 else 0
                mid, half = (x0 + x1) / 2, min(14, max(1, (x1 - x0) / 2 - gap))
                for n, color in ((more, up), (-less, p["red"])):
                    if n:
                        c.create_rectangle(mid - half, Y(n), mid + half, Y(0), fill=color, outline="")
                self._stats_pts.append((mid, Y(more), a, more, less))
            if kind != "count":                          # what the colors are
                x = left
                for text, color in (("Gained", p["green"]), ("Used", p["red"])):
                    c.create_rectangle(x, 9, x + 8, 17, fill=color, outline="")
                    i = c.create_text(x + 13, 13, text=text, anchor="w", fill=p["muted"], font=ui_font(9))
                    x = (c.bbox(i) or (0, 0, x + 50))[2] + 14
        else:
            pts = self._stats_pts = [(X(t), Y(n), t, n, 0) for t, n in v["series"]]
            line = [z for x, y, *_ in pts for z in (x, y)]
            if len(pts) > 1:
                c.create_polygon(pts[0][0], top + ph, *line, pts[-1][0], top + ph, fill=mix(p["field"], p["accent"], 0.13),
                                 outline="")
                c.create_line(*line, fill=p["accent"], width=2)
            for x, y, *_ in pts if len(pts) <= 40 else pts[-1:]:
                c.create_oval(x - 3, y - 3, x + 3, y + 3, fill=p["accent"], outline=p["field"])
        self._stats_geom = (top, top + ph, left, left + pw, hours)

    @staticmethod
    def _stat_dates(v, t0, t1, bars, most):
        """[(ts, text)] under the graph: hours for 24 hours, else days, never the same one twice."""
        if v["step"] < core.STAT_DAY or t1 - t0 <= 1.5 * core.STAT_DAY:
            every = next((h for h in (3, 4, 6, 12) if (t1 - t0) / 3600 / h <= most), 24) * 3600
            off = time.localtime(t0).tm_hour * 3600 + time.localtime(t0).tm_min * 60 + time.localtime(t0).tm_sec
            first = t0 - off
            return [(t, time.strftime("%H:%M", time.localtime(t))) for t in
                    (first + i * every for i in range(int((t1 - first) // every) + 1)) if t >= t0]
        fmt = "%b %Y" if t1 - t0 > 400 * core.STAT_DAY else "%b %d"
        if bars:
            jump = -(-len(v["bars"]) // most)
            return [((b[0] + b[1]) / 2, day_text(b[0], fmt)) for b in v["bars"][::-1][::jump]]
        every = -(-(t1 - t0) // (most * core.STAT_DAY)) * core.STAT_DAY
        first = (t0 // core.STAT_DAY + 0.5) * core.STAT_DAY
        return [(t, day_text(t, fmt)) for t in (first + i * every for i in range(int((t1 - first) // every) + 1)) if t >= t0]

    def _item_names(self):
        """Game paths -> warframe.market names (its catalogue's gameRef), once the item list is loaded."""
        d = self._data
        if not d:
            return {}
        if getattr(self, "_names_for", None) is not d:
            self._names = {}
            for i in d["catalogue"]:
                if i.get("gameRef"):
                    self._names[i["gameRef"]] = self._names[core.split_refinement(i["gameRef"])[0]] = core.name_of(i)
            self._names_for = d
        return self._names

    def _trades_to_relics(self):
        """New relic trades count in your relics right away, before AlecaFrame's relic list catches up."""
        d = self._data
        if not d:
            return
        try:
            added = core.add_trades_to_inventory(self._stats.get("trades") or [],
                                                 lambda path: core.trade_relic(d["catalogue"], path))
        except OSError as e:
            logger.warning("couldn't add trades to relics: %s", e)
            return
        if added:
            self._refresh_inventory()

    def _stock_changed(self):
        """AlecaFrame's inventory was read, or there are new trades: count what you have again, everywhere."""
        if self.rows or self.rows_below:
            self._fill_parts()                            # the Have column
        self._inv_items = None                            # re-read the Inventory list
        if self._inv_tab_active():
            self._fill_inv()
        if self._trades_tab_active() and self._trade_view() == TRADE_BEST:
            self._fill_best()                             # You have
        if self.trade_watch is not None:
            self.trade_watch.restock = True               # Buyers: at its next look

    def _catalogue_by_ref(self, catalogue):
        """Game path (with or without a relic's refinement suffix) -> catalogue item."""
        by_ref = {}
        for i in catalogue:
            if i.get("gameRef"):
                by_ref[i["gameRef"]] = by_ref[core.split_refinement(i["gameRef"])[0]] = i
        return by_ref

    @staticmethod
    def _relic_item(path, by_ref):
        """Trade item path -> (relic name like 'Neo W1', refinement) if it's a relic, else None."""
        base, state = core.split_refinement(path)
        it = by_ref.get(path) or by_ref.get(base)
        if not it or "relic" not in (it.get("tags") or []):
            return None
        name = core.name_of(it)
        return (name[:-len(" Relic")] if name.endswith(" Relic") else name), state or "Intact"

    @staticmethod
    def _wants_deal(trade, relic_paths):
        """A relic trade: what you got was relics and nothing else (no parts, mods or plat coming to you).
        What you gave doesn't matter - plat plus a bonus Ayatan still counts."""
        return bool(trade["got"]) and all(p in relic_paths for p, _c in trade["got"])

    def _trade_valuer(self, trades):
        """
        For the trades shown: (value_of(path) for core.value_trade, {path: (relic report row, refinement)}).
        Prime parts are valued at their saved price, relics at saved average plat per crack for their refinement.
        """
        d = self._data
        if not d:
            return (lambda path: None), {}
        by_ref = self._catalogue_by_ref(d["catalogue"])
        relic_of = {}
        for t in trades:
            for path, _c in t["gave"] + t["got"]:
                r = self._relic_item(path, by_ref)
                if r:
                    relic_of[path] = r
        rows = {}
        if relic_of:
            report = core.relic_report(dict.fromkeys({n for n, _s in relic_of.values()}, 0), d["contents"],
                                       d["catalogue"], d["platform"], self.cfg["by"], 0)
            by_name = {r["relic"]: r for r in report if r["known"]}
            rows = {p: (by_name[n], st) for p, (n, st) in relic_of.items() if n in by_name}
        cache = core.load_cache(d["platform"])

        def relic_avg(row, state):
            """Average plat per crack at this refinement; None while any tradable part has no price."""
            if any(x["tradable"] and x["price"] is None for x in row["parts"]):
                return None
            prices = {x["name"]: x["price"] or 0 for x in row["parts"]}
            chances = d["contents"].get(row["relic"], {}).get(state)
            return row["ev_intact"] if not chances else core.expected_value(chances, prices.get)

        def value_of(path):
            if path in rows:
                return relic_avg(*rows[path])
            it = by_ref.get(path)
            if it and core.is_prime_part(it, True):
                e = cache.get(it["slug"])
                return e.get(self.cfg["by"]) if e else None
            return None
        value_of.relic_avg = relic_avg
        return value_of, rows

    def _trade_rater(self):
        """core.TradeRater for the item list that's loaded (None: not yet). Kept until prices are checked again."""
        d = self._data
        if not d:
            return None
        if self._rater is None or self._rater[0] is not d["catalogue"]:
            qty = core._read_json(core.DE_ITEMS_FILE, {}).get("qty")
            self._rater = d["catalogue"], core.TradeRater(d["catalogue"], core.PastPrices(d["platform"]), qty)
        return self._rater[1]

    def _trade_since(self):
        days = STAT_RANGES.get(self.v_trade_range.get())
        return time.time() - days * 86400 if days else None

    # ----- Best sellers

    def _best_days(self, name):
        self.v_trade_range.set(name)
        self._fill_best()

    def _best_have_changed(self):
        self.cfg["best_have"] = self.v_best_have.get()
        self.save_cfg()
        self._fill_best()

    def _fill_best(self):
        """Trades, Best sellers: the list and the boxes above it, from your trades and what you have now."""
        period, trades, rater = self.v_trade_range.get(), self._stats.get("trades") or [], self._trade_rater()
        for name, b in self.b_best_days.items():
            b.config(style="ScopeOn.TButton" if name == period else "Scope.TButton")
        if not trades or rater is None:
            if rater is None and trades:
                self.preload_in_background()
            self.best.show([], [], empty=self._no_trades() if not trades else "Loading the item list…")
            return
        since, now, items = self._trade_since(), time.time(), None
        if self.cfg.get("aleca_dat"):
            self._inv_all_rows()                         # (reads _inv_items)
            items = self._inv_items or None
        sales = [t for t in trades if t["plat_in"] and (since is None or t["ts"] >= since)]
        rows = core.best_sellers_you_have(
            core.best_sellers(trades, rater, since, now), items, core.current_inventory()[0], core.rivens_you_have(),
            {x.get("slug") for x in core.load_my_listings().get("items") or []},
            core.statistics.median(t["plat_in"] for t in sales) if sales else 0)
        mine = self.v_best_have.get()
        some = [r for r in rows if r["have"] or not mine]
        for r in some:
            r["face"] = self._item_face(r["path"] or None, r["item"])
            r["title"] = r["name"].removesuffix(" Relic") + (" riven" if r["path"].startswith(core.AF_RIVEN) else "") + (
                f" r{r['rank']}" if r["rank"] else "")
            r["ago"] = ago(max(0, round((now - r["last"]) / 60)))
        kinds = [(k["kind"], round(k["plat"] / k["trades"]), k["trades"]) for k in core.plat_by_kind(sales, rater)]
        what = period, mine
        self.best.show(some, sorted(kinds, key=lambda k: -k[1]), self._best_in_chat(some),
                       "You didn't sell anything in this time" if not rows else "You don't have any more of what you sold in this time",
                       "+ puts it in your Trade Chat message." + (
                           "" if items is not None else "   Turn on AlecaFrame's saved inventory in Settings to see what you have."),
                       top=what != self._best_shown)
        self._best_shown = what

    def _best_in_chat(self, rows):
        """Keys of the rows that are in a WTS message of your Custom messages."""
        text = self.chat_custom.get("1.0", "end")
        return {r["key"] for r in rows if (line := core.sell_line(r)) and core.add_to_wts(text, line) is None}

    def _best_to_chat(self, r):
        """The + of a best seller: into the WTS message of Trade Chat's Custom messages."""
        maxed = r["rank"] and r["item"] and r["rank"] == r["item"].get("maxRank")
        entry = core.load_cache(self._data["platform"]).get(r["item"]["slug"]) if r["item"] and r["kind"] != "Relics" else None
        price = core.item_price(entry, "max" if maxed else None) if maxed or not r["rank"] else None
        line, riven = core.sell_line(r, price), r["path"].startswith(core.AF_RIVEN)
        text, hidden = self.chat_custom.get("1.0", "end").rstrip("\n"), self.cfg.get("chat_custom_hidden") or {}
        links = core.RIVEN_MAX_LINKS if riven else self.cfg.get("chat_custom_links") if text.strip() else 0
        text = core.add_to_wts(text, line, links)
        if text is None:
            self.v_status.set(f"{r['title']} is already in your Trade Chat message.")
            return
        if hidden and not self.v_custom_prices.get():    # you left the prices out: this one's too
            text, hidden = core.hide_prices(text, hidden, links)
        if not self._autopost_live:                      # (else it would start posting something else)
            self.v_chat_kind.set(core.CUSTOM_KIND)
        self._set_custom(text, hidden, links)
        self.save_cfg()
        self.v_status.set(f"Added {line} to Trade Chat, Custom messages.")
        self._fill_best()

    def _export_best(self):
        rows = self.best.rows
        if not rows:
            messagebox.showinfo("Export", "Nothing to export yet.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")], initialfile="best sellers.csv")
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["Item", "Sold", "Trades", "Usually for", "Each", "vs market %", "Usually sells", "You have", "Worth listing"])
            w.writerows([r["title"], r["sold"], r["sales"], r["price"], r["each"], "" if r["vs"] is None else r["vs"],
                         often_text(r["every"]) or "once", "" if r["have"] is None else r["have"], r["say"]] for r in rows)
        self.v_status.set(f"Saved {os.path.basename(path)}")

    def _fill_trades(self):
        if self._trade_view() == TRADE_BEST:
            self._fill_best()
            return
        # rebuilt whenever prices or trades change: keep open groups open, the selection and the scroll spot
        was_open = {i for i in self.trades.get_children("") if self.trades.item(i, "open")}
        sel, top = self.trades.selection(), self.trades.yview()[0]
        self.trades.delete(*self.trades.get_children())
        self._trade_rows = {}
        trades = self._stats.get("trades") or []
        since = self._trade_since()
        shown = [t for t in trades if since is None or t["ts"] >= since]
        names = self._item_names()
        value_of, relic_rows = self._trade_valuer(shown)
        show = self.v_trade_show.get()
        relic_only = show == TRADE_RELICS
        if relic_only:
            shown = [t for t in shown if self._wants_deal(t, relic_rows)]
        elif show != TRADE_SHOW[0]:
            sign = 1 if show == "Sales" else -1
            shown = [t for t in shown if (t["plat_in"] - t["plat_out"]) * sign > 0]
        want = [c[0] for c in TRADE_COLS if c[0] not in TRADE_NOT_IN.get(show, ())]
        self._show_cols(self.trades, want)
        rater = self._trade_rater()
        period = self.v_trade_range.get().lower()

        def items(lst):
            return ", ".join(core.item_label(n, names) + (f" x{c}" if c > 1 else "")
                             for n, c in lst if n != core.PLAT_PATH) or ""

        cell = lambda v, thin=False: "?" if v is None else star(v, thin)

        def line(t, when, who, group=False, single=None):
            """Row values, deal and relics for one trade - or for a group merged into one (group=True:
            Best part shows the relics' best parts averaged by count, not the single top part; single: the trades
            in it)."""
            net = t["plat_in"] - t["plat_out"]
            gave, got = items(t["gave"]), items(t["got"])
            if t["plat_out"]:
                gave = ", ".join(x for x in (f"{t['plat_out']:,} plat", gave) if x)
            if t["plat_in"]:
                got = ", ".join(x for x in (f"{t['plat_in']:,} plat", got) if x)
            each = best = best_avg = ev = ev_rad = deal = None
            thin = ev_thin = False
            relics = [(relic_rows[p][0], c) for p, c in t["got"] if p in relic_rows]
            rated = self._wants_deal(t, relic_rows) and relics
            if rated:
                n = sum(c for _r, c in relics)
                gave_value = core.value_trade({"gave": t["gave"], "got": []}, value_of)
                each = None if gave_value["unknown"] else gave_value["gave"] / n
                if each is None and rater:               # plat plus a mod, an Ayatan...: its price on that day
                    paid = (rater.rate(single or [t]) or {}).get("price")
                    each = None if paid is None else paid / n
                priced = [r for r, _c in relics if r["price"] is not None]
                if len(priced) == len(relics):
                    top_r = max(priced, key=lambda r: r["price"])
                    best, thin = top_r["price"], top_r["thin"]       # shown: the trade's top part
                    # rated: each relic's best part, averaged by count - so 1 good relic in 6 isn't
                    # rated as if all 6 were that one
                    best_avg = core.weighted_best([(r["price"], c) for r, c in relics])
                    ev_thin = any(r["ev_thin"] for r, _c in relics)
                    if group:
                        best, thin = round(best_avg, 1), any(r["thin"] for r, _c in relics)
                    unpriced = any(x["tradable"] and x["price"] is None for r, _c in relics for x in r["parts"])
                    if not unpriced:
                        ev = round(sum(r["ev_intact"] * c for r, c in relics) / n, 1)
                        if all(r["ev_radiant"] is not None for r, _c in relics):
                            ev_rad = round(sum(r["ev_radiant"] * c for r, c in relics) / n, 1)
                deal = core.rate_relic_buy(each, best_avg if best is not None else None, ev, ev_rad)
            # relic buys go by what's inside, the rest by the market price: a group with both has no rank of its own
            mixed = any(self._wants_deal(x, relic_rows) for x in single or ())
            d = None if rated or mixed or not rater else rater.rate(single or [t])
            market, vs = "", self._vs_market(d).replace("−", "-")
            if d and not d["why"]:
                deal, market = d["level"], cell(d["steady"], d["thin"])
            unsure = rated or d and d["why"] == "price"
            values = (when, who, gave, got, f"{net:+,}" if net else "",
                      "" if not rated else cell(each and round(each, 1)), "" if not rated else cell(best, thin),
                      "" if not rated else cell(ev, ev_thin), "" if not rated else cell(ev_rad, ev_thin),
                      market, vs, deal or ("?" if unsure else ""))
            names_ = list(dict.fromkeys(relic_rows[p][0]["relic"] for p, _c in t["gave"] + t["got"]
                                        if p in relic_rows))
            return values, deal, {"relics": names_, "rated": d, "t": t, "net": net, "deal": deal, "buy": bool(rated),
                                  "unsure": bool(unsure) and not deal, "each": each, "best": best, "thin": thin, "ev": ev,
                                  "ev_rad": ev_rad, "n": len(single or [t]), "all": None, "kids": []}

        stamp = self._when
        index = {id(t): i for i, t in enumerate(trades)}
        ratings, unpriced = [], 0          # per single trade - a group of 3 counts as 3
        sold = [0, 0]                      # your ranked sales: what you got, what the market price was

        def count(values, deal, row):
            nonlocal unpriced
            if deal:
                ratings.append(deal)
                d = row["rated"]
                if d and values[4].startswith("+"):       # sold for plat, not swapped
                    sold[0], sold[1] = sold[0] + d["price"], sold[1] + d["steady"]
            elif values[-1] == "?":        # no price for it yet
                unpriced += 1
        for group in reversed(core.group_trades(shown)):  # newest first
            if len(group) == 1:
                t = group[0]
                values, deal, row = line(t, stamp(t["ts"]), t.get("user") or "")
                count(values, deal, row)
                iid = f"t{index[id(t)]}"
                self._trade_rows[iid] = row
                self.trades.insert("", "end", iid=iid, values=values)
            else:
                # several trades with one person: one row with everything added up, rated as one deal;
                # the single trades sit underneath (▸)
                m = core.merge_trades(group)
                end = time.strftime("%H:%M", time.localtime(m["ts"]))
                values, deal, row = line(m, f"{stamp(m['ts_first'])}–{end}", f"{m['user']} ({m['count']} trades)",
                                         group=True, single=group)
                gid = f"g{index[id(group[0])]}"
                self._trade_rows[gid], kids = row, row["kids"]
                self.trades.insert("", "end", iid=gid, open=gid in was_open, values=values)
                for t in reversed(group):
                    v, d, r = line(t, stamp(t["ts"]), "")
                    count(v, d, r)
                    iid = f"t{index[id(t)]}"
                    self._trade_rows[iid], r["all"] = r, gid
                    kids.append(iid)
                    self.trades.insert(gid, "end", iid=iid, values=v)
        if not trades:
            self.lbl_trades.config(text="Trades: none yet")
            self.trade_sum.show([], {}, 0)
        else:
            over = f"{round((sold[0] / sold[1] - 1) * 100):+d}%".replace("-", "−").replace("+0%", "0%") if sold[1] else ""
            numbers = [("Trades", f"{len(shown):,}")]
            if relic_only:
                spent, n = (sum(t["plat_out"] for t in shown), sum(c for t in shown for p, c in t["got"] if p in relic_rows))
                numbers += [("Relics", f"{n:,}"), ("Spent", f"{spent:,}p"), ("Per relic", f"{spent / n:.1f}p" if n else "")]
            else:
                sm = core.trade_summary(shown)
                numbers += [(what, number) for what, number, on in (
                    ("Earned", f"{sm['earned']:,}p", show != "Buys"), ("Spent", f"{sm['spent']:,}p", show != "Sales"),
                    ("Net", signed(sm["net"]) or "0p", show == TRADE_SHOW[0]), ("Sold vs market", over, over)) if on]
            self.trade_sum.show(numbers, {d: ratings.count(d) for d in core.DEAL_LEVELS}, len(shown) - len(ratings))
            counts = "   ·   " + ", ".join(f"{ratings.count(d)} {d.lower()}" for d in reversed(core.DEAL_LEVELS)) \
                if any(ratings) else ""
            if sold[1]:
                over = round((sold[0] / sold[1] - 1) * 100)
                counts += f"   ·   sold {f'{abs(over)}% ' + ('under' if over < 0 else 'over') if over else 'at'} market"
            if unpriced:
                counts += f"   ·   {unpriced} with no price yet"
            if relic_only:
                spent = sum(t["plat_out"] for t in shown)
                got_n = sum(c for t in shown for p, c in t["got"] if p in relic_rows)
                self.lbl_trades.config(text=f"Relic trades ({period}): {len(shown)}   ·   {got_n:,} relics for "
                                            f"{spent:,} plat{counts}")
            else:
                sm = core.trade_summary(shown)
                money = {"Sales": f"plat earned +{sm['earned']:,}", "Buys": f"plat spent −{sm['spent']:,}"}.get(
                    show, f"plat earned +{sm['earned']:,}   ·   spent −{sm['spent']:,}   ·   net {sm['net']:+,}")
                self.lbl_trades.config(text=f"{'Trades' if show == TRADE_SHOW[0] else show} ({period}): {sm['count']}   ·   "
                                            + money + counts.replace("   ·   ", "\n", 1))    # the ranks on their own line
        self._reapply_sort(self.trades)
        self._share_width(self.trades, "gave", "got")
        self._set_empty(self.trades, "" if shown else self._no_trades(), settings=not trades)
        first = self.trades.get_children("")
        if sel and self.trades.exists(sel[0]):
            self.trades.selection_set(sel[0])
        elif first and self.v_trade_inside.get():
            self._trade_auto = first[0]
            self.trades.selection_set(first[0])
        self.trades.yview_moveto(top)
        self._show_trade_cards()
        if self._trade_view() == "Cards":
            self._on_trade_select(live=False)            # (not a click: no live prices for it)

    def _share_width(self, tree, a, b):
        """Two text columns: the one with the longer texts in it gets more of the width they have together."""
        rows = tree.get_children("")
        if not rows or {a, b} & tree._fixed:             # (you dragged one)
            return
        typical = lambda c: sorted(len(str(tree.set(i, c))) for i in rows)[len(rows) * 4 // 5] or 1
        both, one, other = tree._want[a] + tree._want[b], typical(a), typical(b)
        wide = min(max(round(both * one / (one + other) / 10) * 10, 120), both - 120)
        if wide != tree._want[a]:
            tree._want.update({a: wide, b: both - wide})
            self._fit(tree)

    def _ranks_soon(self):
        """Something in the trades table moved: the ranks' colors go along once everything else is done."""
        if not self.ranks_due:
            self.ranks_due = True
            self.after_idle(self._draw_ranks)

    def _draw_ranks(self):
        """The Rank column in its colors. A table can only give a whole row one color, so these are labels on top of it."""
        self.ranks_due = False
        tree, p, used, seen = self.trades, PALETTES[current_mode()], 0, set()
        bottom = tree.winfo_height() or 0 if tree.winfo_ismapped() and "deal" in self._shown_cols(tree) else 0
        for y in range(0, bottom, TREE_ROW // 2):        # the rows in view
            i = tree.identify_row(y)
            rank = str(tree.set(i, "deal")) if i and i not in seen else ""
            seen.add(i)
            box = tree.bbox(i, "deal") if rank in core.DEAL_COLORS else None
            if not box or box[1] + box[3] > bottom:      # (a row that's half in view has no text either)
                continue
            if used == len(self.rank_labels):
                self.rank_labels.append(self._rank_label())
            lbl, back = self.rank_labels[used], p["select"] if i in tree.selection() else \
                p["band"] if "stripe" in (tree.item(i, "tags") or ()) else p["field"]
            x, y0, w, h = box
            great = rank == "Great"                      # filled, like on the cards
            lbl.config(text="★ Great" if great else rank, foreground=p["fg"] if great else p[core.DEAL_COLORS[rank]],
                       background=mix(back, p["green"], 0.4) if great else back)
            lbl.place(x=x + 1, y=y0 + (3 if great else 0), width=w - 2, height=h - (6 if great else 0))
            used += 1
        for lbl in self.rank_labels[used:]:
            lbl.place_forget()

    def _rank_label(self):
        tree = self.trades
        lbl = tk.Label(tree, font=ui_font(9, "bold"), borderwidth=0, padx=0, pady=0)

        def click(e):                                    # (as if it wasn't there)
            i = tree.identify_row(lbl.winfo_y() + e.y)
            tree.focus_set()
            tree.focus(i)
            tree.selection_set(i)
        lbl.bind("<Button-1>", click)
        lbl.bind("<MouseWheel>", lambda e: tree.event_generate("<MouseWheel>", x=lbl.winfo_x(), y=lbl.winfo_y(), delta=e.delta))
        return lbl

    # ----- the trades as cards

    def _item_face(self, path=None, it=None):
        """How a traded thing looks: {"name", "thumb" (its picture), "part" (its part type's picture), "kind"}. By its path
        in the trade, or an item of warframe.market's list."""
        d = self._data
        if it is None and d:
            it = core.trade_finder(d["catalogue"])(path)[0]
        name = core.name_of(it) if it else core.item_label(path, self._item_names())
        thumb, part = core.part_art(name)
        tags = set((it or {}).get("tags") or ())
        kind = next((k for t, k in (("mod", "Mod"), ("arcane_enhancement", "Arcane"), ("relic", "Relic")) if t in tags), "Item")
        if path and path.startswith(core.AF_RIVEN):
            weapon, _, roll = path[len(core.AF_RIVEN):].partition("/")
            name, kind = f"{weapon} {roll}".strip(), "Riven"
            veiled = next((i for i in d["catalogue"] if "veiled_riven" in (i.get("tags") or ())), None) if d else None
            thumb = core._art_paths(veiled)[0] if veiled else ""
        elif kind == "Relic":
            thumb, name = core.relic_art(name), name.replace(" Relic", "")
        elif it and not thumb:
            thumb = core._art_paths(it)[0]
        return {"name": re.sub(r"(Prime \w+) Blueprint$", r"\1", name), "thumb": thumb, "part": part, "kind": kind}

    def _trade_main(self, row):
        """What a trade was about, the things you sold or bought: [(face, how many, name with its rank)]."""
        d, t = row["rated"], row["t"]
        if d and d["things"] and d["why"] in ("", "price"):      # (all the parts of a set are the set here)
            return [(face, n, face["name"] + (f" R{rank}" if it.get("maxRank") and rank is not None else ""))
                    for it, n, rank, _price, _thin in d["things"] for face in (self._item_face(it=it),)]
        things = [x for x in t["got" if row["net"] < 0 or not t["gave"] else "gave"] if x[0] != core.PLAT_PATH]
        return [(face, n, face["name"]) for path, n in things for face in (self._item_face(path),)]

    @staticmethod
    def _trade_price(row):
        """'+65p' / '−36p', or what it was when no plat changed hands."""
        t = row["t"]
        return signed(row["net"]) or ("swap" if t["gave"] and t["got"] else "gift")

    @staticmethod
    def _vs_market(d):
        """'+25%' / '−8%' / '0%' for a trade that could be compared (core.TradeRater.rate), else ''. Prices are whole plat: 12p
        for something worth 12.9p is 0%, or it would say OK and under market at once."""
        if not d or d["why"] or not d["steady"]:
            return ""
        off = round((d["price"] / d["steady"] - 1) * 100)
        if d["level"] == "OK" and (off > 0 if d["buying"] else off < 0):
            off = 0
        return f"{off:+d}%".replace("-", "−") if off else "0%"

    def _trade_note(self, row):
        """How it compares, for its card: [as text, shorter]."""
        d = row["rated"]
        if row["buy"] and row["each"] is not None and row["best"] is not None:
            return [f"{row['each']:.3g}p a relic, best part {row['best']:g}p", f"{row['each']:.3g}p a relic"]
        vs = self._vs_market(d)
        if vs:
            text = ("Just off market" if row["deal"] == "Bad" else "At market") if vs == "0%" else f"{vs[1:]} {'over' if vs[0] == '+' else 'under'} market"
            return [f"{text} ({star(d['steady'], d['thin'])}p)", text, vs]
        if row["unsure"]:
            return ["No price yet"]
        return [{"riven": "Rivens don't get a rating", "other": "No market price"}.get((d or {}).get("why"), "")]

    def _trade_who(self, row, day):
        """'19:02 · to Somebody · 2 trades'. day: with the date."""
        t, clock = row["t"], lambda ts: time.strftime("%H:%M", time.localtime(ts))
        when = clock(t.get("ts_first", t["ts"]))
        if clock(t["ts"]) != when:
            when += "–" + clock(t["ts"])
        if day:
            when = self._day_name(t["ts"]) + ", " + when
        with_ = f"{'to' if row['net'] > 0 else 'from' if row['net'] < 0 else 'with'} {t['user']}" if t.get("user") else ""
        return "  ·  ".join(x for x in (when, with_, f"{row['n']} trades" if row["n"] > 1 else "") if x)

    @staticmethod
    def _day_name(ts):
        """'Dec 9', with the year when it isn't this one."""
        t = time.localtime(ts)
        return time.strftime("%b ", t) + str(t.tm_mday) + ("" if t.tm_year == time.localtime().tm_year else f" {t.tm_year}")

    @staticmethod
    def _when(ts):
        """'Dec 9  19:02'."""
        return App._day_name(ts) + time.strftime("  %H:%M", time.localtime(ts))

    @staticmethod
    def _trade_title(main):
        """'Axi C11 x12', 'Primed Flow R10 + 2 more'."""
        if not main:
            return "Nothing"
        _face, n, name = main[0]
        return name + (f" x{n}" if n > 1 else "") + (f" + {len(main) - 1} more" if len(main) > 1 else "")

    def _trade_card(self, iid, day):
        """A row of the table as a card (TradeCards)."""
        row = self._trade_rows[iid]
        main = self._trade_main(row)
        return {"id": iid, "face": main[0][0] if main else {"thumb": "", "part": "", "kind": "Item"},
                "title": self._trade_title(main), "who": self._trade_who(row, day), "price": self._trade_price(row),
                "rank": row["deal"], "notes": self._trade_note(row)}

    def _show_trade_cards(self):
        """The trades of the table as cards: under the day they were on, or in the order you picked."""
        if self._trade_view() != "Cards":
            return
        order, rows = self.v_trade_sort.get(), self._trade_rows
        ids = [i for i in rows if not rows[i]["all"]]             # newest first
        if order == TRADE_SORTS[0]:
            groups = self._trades_by_day(ids)
        else:
            def good(i):                                          # its rank, then how far from the market price
                d = rows[i]["rated"]
                off = 0 if not self._vs_market(d) else (d["price"] / d["steady"] - 1) * (-1 if d["buying"] else 1)
                return core.DEAL_LEVELS.index(rows[i]["deal"]), off
            if order == "Most plat":
                ids.sort(key=lambda i: -abs(rows[i]["net"]))
            else:                                                 # the ones without a rank go last either way
                ranked = sorted((i for i in ids if rows[i]["deal"]), key=good, reverse=order == "Best deals")
                ids = ranked + [i for i in ids if not rows[i]["deal"]]
            groups = [("", "", [self._trade_card(i, True) for i in ids])] if ids else []
        kind = order, self.v_trade_show.get(), self.v_trade_range.get()
        self.trade_cards.show(groups, self._picked_card(), top=kind != self._trade_kind, empty=self._no_trades())
        self._offer_settings(self.trade_cards.cv, not self._stats.get("trades"), 0, 130)
        self._trade_kind = kind

    def _no_trades(self):
        """What an empty Trades page says."""
        return "No trades like that in this time" if self._stats.get("trades") else \
            ("No trades yet. New ones show here a few minutes after you trade.\nFor older ones, AlecaFrame: " if self.cfg.get("log_trades")
             else "No trades yet. They come from AlecaFrame:\n") + "paste your public token in Settings, then press Sync AlecaFrame"

    def _trades_by_day(self, ids):
        """[(day, what it brought in, [card])], newest first. By month when most days have only one trade."""
        rows, days = self._trade_rows, {}
        for i in ids:
            days.setdefault(time.localtime(rows[i]["t"]["ts"])[:3], []).append(i)
        months = len(days) > 7 and len(ids) < 1.5 * len(days)
        if months:
            days = {}
            for i in ids:
                days.setdefault(time.localtime(rows[i]["t"]["ts"])[:2], []).append(i)
        today = time.localtime()[:3]
        yesterday = time.localtime(time.mktime((*today, 12, 0, 0, 0, 0, -1)) - 86400)[:3]
        out = []
        for day, some in days.items():
            t = time.localtime(rows[some[0]]["t"]["ts"])
            name = (time.strftime("%B %Y", t) if months else "Today" if day == today else "Yesterday" if day == yesterday else
                    time.strftime("%A, ", t) + self._day_name(rows[some[0]]["t"]["ts"]))
            n = sum(rows[i]["n"] for i in some)
            note = f"{n} trade{'s' if n > 1 else ''}" + "".join(
                f"  ·  {x}" for x in (signed(sum(rows[i]["net"] for i in some)),) if x)
            out.append((name, note, [self._trade_card(i, months) for i in some]))
        return out

    def _picked_card(self):
        """The card of the trade that's selected (a single trade's: the card of all of them)."""
        sel = self.trades.selection()
        row = self._trade_rows.get(sel[0]) if sel else None
        return row and (row["all"] or sel[0])

    def _pick_trade(self, iid):
        """A card was clicked, or one of the single trades beside them."""
        if self.trades.exists(iid):
            self.trades.selection_set(iid)
            self.trade_cards.pick(self._picked_card())
            self._on_trade_select()

    def _pick_relic(self, relic):
        """A relic beside the cards was clicked: what's inside it."""
        self.v_trade_relic.set(relic)
        self._show_trade_relic()

    def _trade_details(self, iid):
        """A trade for the pane beside the cards (TradeDetail)."""
        row = self._trade_rows[iid]
        d, t, main = row["rated"], row["t"], self._trade_main(row)
        numbers, note = [], ""
        p = lambda v, thin=False: "?" if v is None else f"{star(round(v, 1), thin)}p"
        if row["buy"]:
            numbers = [("Per relic", p(row["each"])), ("Best part", p(row["best"], row["thin"])),
                       ("Avg/crack", p(row["ev"])), ("Avg Rad", p(row["ev_rad"]))]
        elif self._vs_market(d):
            numbers = [("Paid" if d["buying"] else "Sold for", f"{d['price']:g}p"),
                       ("Market then", p(d["steady"], d["thin"])), ("Difference", self._vs_market(d))]
        elif d and d["why"] in ("riven", "other"):
            note = self._trade_says(d)
        elif row["n"] > 1 and not d:
            note = "Mixed with other trades, so each one has its own rating."
        if row["unsure"]:
            note = "No price yet. Press Check prices."
        whole = [it for it, *_ in (d or {}).get("things") or () if "set" in (it.get("tags") or ())
                 and it.get("gameRef") not in {path for path, _n in t["gave"] + t["got"]}]
        if whole and not note:
            note = f"That's all the parts, so it counts as {', '.join(core.name_of(it) for it in whole)}."
        priced = {it["slug"]: (price, thin) for it, _n, _rank, price, thin in ((d or {}).get("things") or [])
                  + ((d or {}).get("extra") or [])}
        find = core.trade_finder(self._data["catalogue"]) if self._data else lambda path: (None, None, None)

        def side(which):
            """Its lines (picture, name, worth, relic you can click); none when they'd say no more than the price and the title do."""
            plat_ = t["plat_out" if which == "gave" else "plat_in"]
            out = [(None, f"{plat_:,} plat", "", "")] if plat_ else []
            for path, n in t[which]:
                if path != core.PLAT_PATH:
                    face, it = self._item_face(path), find(path)[0]
                    price, thin = priced.get((it or {}).get("slug"), (None, False))
                    if which == "gave" and (d or {}).get("presents") and core.trade_kind(it, path) == "Ayatans":
                        out.append((face, face["name"] + (f" x{n}" if n > 1 else ""), "free", ""))
                        continue
                    out.append((face, face["name"] + (f" x{n}" if n > 1 else ""),
                                "" if price is None else p(price, thin) + (" each" if n > 1 else ""),
                                face["name"] if face["name"] in row["relics"] else ""))
            if len(row["relics"]) > 1 and any(relic for *_line, relic in out):
                return out                               # (to click the other relic again)
            return [] if len(out) == 1 and (plat_ or main and out[0][1] == self._trade_title(main)) else out
        kids = [(k, time.strftime("%H:%M", time.localtime(r["t"]["ts"])), self._trade_title(self._trade_main(r)),
                 self._trade_price(r), r["deal"]) for k in row["kids"] for r in (self._trade_rows[k],)]
        up = row["all"]
        return {"id": iid, "relics": row["relics"],
                "face": main[0][0] if main else {"thumb": "", "part": "", "kind": "Item"}, "title": self._trade_title(main),
                "price": self._trade_price(row), "rank": row["deal"], "who": self._trade_who(row, True).replace("  ·  ", "\n"),
                "numbers": numbers, "note": note, "gave": side("gave"), "got": side("got"), "kids": kids,
                "back": (up, f"‹ All {self._trade_rows[up]['n']} trades") if up else None}

    def _draw_trades(self):
        """Pictures came in, or the colors changed."""
        self.trade_sum.draw()
        self.trade_cards.draw()
        self.trade_detail.draw()
        self.best.draw()

    # ----- trade chat lists

    def _chat_int(self, var, default):
        try:
            return int(var.get())
        except (tk.TclError, ValueError):
            return default

    def _chat_candidates(self):
        """Candidates for the current choices (needs the item list), or None while it's loading."""
        d = self._data
        if not d:
            return None
        return core.chat_candidates(self.v_chat_kind.get(), d["catalogue"], self._relic_index(), d["contents"],
                                    self.v_chat_type.get(), self.v_chat_vaulted.get())

    # the filters each kind of list has, and the ones behind More filters (relics: the first of core.CHAT_KINDS, 'items' the
    # other prime ones)
    CHAT_FILTERS = {"relics": ("min", "order"), "items": ("sets", "min", "order"), "rivens": ("show", "order"),
                    "listings": ("show", "order"), "custom": ()}
    CHAT_MORE = {"relics": ("type", "vaulted", "popular"), "items": ("type", "vaulted")}

    def _chat_list(self, kinds):
        """One of the buttons at the top: its list, or the one of them you had last."""
        if self.v_chat_kind.get() not in kinds:
            self.v_chat_kind.set(next((k for k in kinds if k == self.cfg.get("chat_last", {}).get(kinds[0])), kinds[0]))

    def _chat_show_picked(self):
        """Which of your listings: rivens are a list of their own, with 5 to a message."""
        what = self.v_chat_show.get()
        if what == CHAT_MY_ITEMS[-1]:
            self.v_chat_kind.set(core.RIVEN_KIND)
            return
        self.v_listing_show.set(core.LISTING_SHOW[CHAT_MY_ITEMS.index(what)])
        if self.v_chat_kind.get() != core.LISTINGS_KIND:
            self.v_chat_kind.set(core.LISTINGS_KIND)

    def _chat_kind_changed(self):
        """
        Another list was picked: show only the filters and options that apply to it, with the texts,
        order and 'Add prices' you last used for it (WTB for what you buy, WTS for your own things).
        """
        kind = self.v_chat_kind.get()
        first = next(k[0] for _n, k, _t in CHAT_LISTS if kind in k)
        if self._chat_kind != kind:
            was, self.cfg["chat_kind"] = self._chat_kind, kind
            self.cfg["chat_last"] = {**self.cfg.get("chat_last", {}), first: kind}
            if was:
                self._remember_chat_list()               # the list you're leaving keeps its texts and choices
                self.save_cfg()
        self._chat_mode = mode = self._chat_mode_of(kind)
        for name, kinds, _tip in CHAT_LISTS:
            self.b_chat_lists[name].config(style="ScopeOn.TButton" if kind in kinds else "Scope.TButton")
        self.v_chat_sets.set(CHAT_PARTS[kind == "Prime sets"])
        self.v_chat_show.set(CHAT_MY_ITEMS[-1 if mode == "rivens" else core.LISTING_SHOW.index(self.v_listing_show.get())])
        self.cb_chat_order.config(values={"rivens": core.RIVEN_ORDERS, "listings": core.LISTING_ORDERS}
                                  .get(mode, core.CHAT_ORDERS))
        self._load_chat_list(kind)
        self._show_chat_filters()
        for w in (self.chat_cards.frame, self.chat_custom_box):
            w.pack_forget()
        if mode == "custom":
            self.chat_opts.show([self.chat_custom_opts])
            self.chat_custom_box.pack(fill="both", expand=True)
            self.chat_custom.focus_set()
        else:
            self._chat_more(self.cfg.get("chat_more", False))
            self.chat_cards.frame.pack(fill="both", expand=True)
        self._chat_copied = set()
        self._fill_chat(top=True)

    def _show_chat_filters(self):
        """The list's filters. One that's behind More filters shows anyway while it's in use."""
        relics = self.v_chat_kind.get() == core.CHAT_KINDS[0]
        mode, on = "relics" if relics else self._chat_mode, self.cfg.get("chat_more_filters", False)
        used = {"type": self.v_chat_type.get() != core.CHAT_TYPES[0], "vaulted": self.v_chat_vaulted.get() != core.CHAT_VAULTED[0],
                "popular": self.v_chat_popular.get()}
        more = self.CHAT_MORE.get(mode, ())
        shown = [k for k in more if on or used[k]]
        self.lbl_chat_min.config(text="Has a part worth" if relics else "Worth at least")
        self.b_chat_filters.config(text="Fewer filters" if on else "More filters")
        # (all of them in use: nothing more to show, and nothing it could hide)
        self.chat_bar.show([self._chat_boxes[k] for k in (*self.CHAT_FILTERS[mode], *shown)]
                           + ([self._chat_boxes["more"]] if more and not all(used[k] for k in more) else []))
        if mode == "custom":
            self.chat_bar.pack_forget()
        else:
            self.chat_bar.pack(fill="x", pady=(2, 8), after=self.chat_left_head)

    def _chat_more_filters(self):
        self.cfg["chat_more_filters"] = not self.cfg.get("chat_more_filters", False)
        self._show_chat_filters()
        self.save_cfg()

    def _chat_more(self, on):
        """More options / Fewer options: what you set once, if ever."""
        self.cfg["chat_more"] = on
        self.b_chat_more.config(text="Fewer options" if on else "More options")
        relics = self.v_chat_kind.get() == core.CHAT_KINDS[0]
        self.chat_opts.show([b for b in self._chat_opts if relics or b is not self.chat_short_box]
                            + (self._chat_opts_more if on else []))

    @staticmethod
    def _chat_mode_of(kind):
        return {core.RIVEN_KIND: "rivens", core.LISTINGS_KIND: "listings", core.CUSTOM_KIND: "custom"}.get(kind, "items")

    def _remember_chat_list(self):
        """Keep the shown list's Start / Between / End text, order and Add prices (saved in settings)."""
        if self._chat_kind and self._chat_mode_of(self._chat_kind) != "custom":
            self.cfg.setdefault("chat_lists", {})[self._chat_kind] = {
                "start": self.v_chat_start.get(), "sep": self.v_chat_sep.get(), "end": self.v_chat_end.get(),
                "order": self.v_chat_order.get(), "prices": self.v_chat_prices.get(),
                "short": self.v_chat_short.get(), "popular": self.v_chat_popular.get(),
                "popular_min": self._chat_int(self.v_chat_popular_min, core.POPULAR_MIN_SELLERS)}

    def _load_chat_list(self, kind):
        """Show a list's own texts and choices - or its defaults the first time: WTS for your rivens and
        items for sale (with prices), WTB for the rest."""
        self._chat_kind = kind
        mode = self._chat_mode_of(kind)
        if mode == "custom":
            return
        orders = {"rivens": core.RIVEN_ORDERS, "listings": core.LISTING_ORDERS}.get(mode, core.CHAT_ORDERS)
        selling = mode in ("rivens", "listings")
        saved = {"start": "WTS" if selling else "WTB", "sep": "", "end": "", "order": orders[0], "prices": selling, "short": False,
                 "popular": False, "popular_min": core.POPULAR_MIN_SELLERS, **self.cfg.get("chat_lists", {}).get(kind, {})}
        was, self._chat_loading = self._chat_loading, True       # (or the page is filled again for each of them)
        self.v_chat_start.set(saved["start"])
        self.v_chat_sep.set(saved["sep"])
        self.v_chat_end.set(saved["end"])
        self.v_chat_order.set(saved["order"] if saved["order"] in orders else orders[0])
        self.v_chat_prices.set(bool(saved["prices"]))
        self.v_chat_short.set(bool(saved["short"]))
        self.v_chat_popular.set(bool(saved["popular"]))
        self.v_chat_popular_min.set(saved["popular_min"])
        self._chat_loading = was

    def _show_chat_messages(self, links, cap=0):
        """Items joined with your 'Between' text. cap: the game's own limit on links per message (5 for rivens)."""
        sep = core.chat_separator(self.v_chat_sep.get())
        short = core.short_relics if self.v_chat_short.get() and self.v_chat_kind.get() == core.CHAT_KINDS[0] else None
        self._set_messages(core.chat_messages(links, self.v_chat_start.get(), self.v_chat_end.get(), core.CHAT_MAX_LEN, sep, cap,
                                              fill=self.v_chat_fill.get(), join=short),
                           "No messages yet.\n\nThey show up here once there's something in the list.")

    def _set_messages(self, msgs, empty, saved=()):
        """The messages on the right. empty: what it says there without any. saved: custom messages kept for later."""
        self._chat_messages, self._chat_next = msgs, 0
        if self._autopost_live:                          # the running script picks up the new list
            core.save_chat_messages([m for m in msgs if core.chat_length(m) <= core.CHAT_MAX_LEN])
        custom = self.v_chat_kind.get() == core.CUSTOM_KIND
        cards = [{"id": f"m{i}", "n": i + 1, "text": m,
                  "length": f"{core.chat_length(m)} of {core.CHAT_MAX_LEN}" if custom else "", "on": True if custom else None}
                 for i, m in enumerate(msgs)]
        groups = [("", "", cards)] if cards else []
        if saved:
            groups.append(("Saved for later", "not sent, click one to use it",
                           [{"id": f"s{i}", "n": "", "text": m["text"], "length": "", "on": False} for i, m in enumerate(saved)]))
        self.chat_msgs.show(groups, "m0" if cards else None, empty=empty)
        self.lbl_chat_msgs.config(text=f"{len(msgs)} message{'' if len(msgs) == 1 else 's'}")

    def _chat_state(self, i):
        """What a message's right side says: (text, its color). "Copy" is drawn as a button."""
        m, last = self._chat_messages[i], self._autopost_last
        over = core.chat_length(m) - core.CHAT_MAX_LEN
        if over > 0:
            return f"{over} too long", "red"
        if self._was_sent(m):
            return f"✓ Sent {time.strftime('%H:%M', time.localtime(last['when']))}", "green"
        return ("✓ Copied", "green") if m in self._chat_copied else ("Copy", "fg")

    def _was_sent(self, m):
        """Is this the last message auto-post sent? (It's matched by its text.)"""
        return self._autopost_live and bool(self._autopost_last) and m.replace("\n", " ") == self._autopost_last["msg"]

    def _chat_custom_changed(self, force=False):
        if not force and not self.chat_custom.edit_modified():
            return
        self.chat_custom.edit_modified(False)
        self.cfg["chat_custom"] = self.chat_custom.get("1.0", "end").rstrip("\n")  # saved with the settings
        if not self.cfg["chat_custom"].strip():
            self.cfg["chat_custom_hidden"], self.cfg["chat_custom_links"] = {}, None      # a new start
        if self.v_chat_kind.get() == core.CUSTOM_KIND:
            self._fill_chat_custom()

    def _set_custom(self, text, hidden, links):
        """Put text in Custom messages. hidden: prices left out of it (core.hide_prices); links: the most links a
        message of it may have (0 = no limit, None = not known)."""
        self.chat_custom.delete("1.0", "end")
        self.chat_custom.insert("1.0", text)
        self.cfg["chat_custom_hidden"], self.cfg["chat_custom_links"] = hidden, links
        self._chat_custom_changed(force=True)

    # ----- custom messages saved for later: cfg "chat_saved", [{"text", "hidden": the prices left out of it (hide_prices)}]

    def _custom_state(self):
        """(the text, the prices left out of it, the most links in a message), for _set_custom."""
        return (self.chat_custom.get("1.0", "end").rstrip("\n"), self.cfg.get("chat_custom_hidden") or {},
                self.cfg.get("chat_custom_links"))

    def _save_custom(self, n=None):
        """Keep a message for later instead of sending it: message n, or all of them. It leaves the text."""
        text, hidden, links = self._custom_state()
        lines, saved = text.split("\n"), list(self.cfg.get("chat_saved") or [])
        at = [i for i, line in enumerate(lines) if line.strip()]        # (each is a message: core.custom_messages)
        out = at if n is None else at[n:n + 1]
        for m in (lines[i].strip() for i in out):
            if all(s["text"] != m for s in saved):
                saved.append({"text": m, "hidden": {k: v for k, v in hidden.items() if k in m}})
        self.cfg["chat_saved"] = saved
        self._set_custom("\n".join(line for i, line in enumerate(lines) if i not in out), hidden, links)
        self.save_cfg()

    def _saved_use(self, n=None):
        """Send saved message n again, or all of them: back in the text, at the end."""
        saved = list(self.cfg.get("chat_saved") or [])
        back = saved if n is None else saved[n:n + 1]
        text, hidden, links = self._custom_state()
        for m in back:
            hidden = {**(m.get("hidden") or {}), **hidden}
        self.cfg["chat_saved"] = [m for m in saved if m not in back]
        self._set_custom("\n".join([*([text] if text.strip() else []), *(m["text"] for m in back)]), hidden, links)
        self.save_cfg()

    def _saved_delete(self, n):
        saved = list(self.cfg.get("chat_saved") or [])
        if n < len(saved) and messagebox.askyesno("Delete saved message", f"Delete this message?\n\n{saved[n]['text']}"):
            del saved[n]
            self.cfg["chat_saved"] = saved
            self._fill_chat()
            self.save_cfg()

    def _custom_prices_ticked(self):
        """Add prices, for Custom messages: takes the prices out of the text, or puts them back."""
        (text, hidden, links), on = self._custom_state(), self.v_custom_prices.get()
        if on:
            text = core.show_prices(text, hidden, links)
        else:
            text, hidden = core.hide_prices(text, hidden, links)
        self._set_custom(text, hidden, links)
        self.save_cfg()
        n = len(self._chat_messages)
        self.v_status.set(f"Prices {'are back in' if on else 'left out'}: {n} message{'s' if n != 1 else ''} now.")

    def _fill_chat_custom(self):
        text = self.chat_custom.get("1.0", "end")
        shown, can_show = core.custom_price_state(text, self.cfg.get("chat_custom_hidden"))
        self.v_custom_prices.set(shown)
        self.cb_custom_prices.config(state="normal" if shown or can_show else "disabled")    # no prices to add or hide
        msgs, saved = core.custom_messages(text), self.cfg.get("chat_saved") or []
        self.b_chat_all.config(text="Untick all" if msgs else "Tick all" if saved else "", state="normal" if msgs or saved else "disabled")
        self._set_messages(msgs, "Type a message on the left.\n\nOr right-click a list on another page, like Sets or Mods,\nand send it to Trade "
                                 "Chat.", saved)
        too_long = sum(core.chat_length(m) > core.CHAT_MAX_LEN for m in msgs)
        self.lbl_chat.config(text="Your text")
        self.lbl_chat_note.config(text=f"{too_long} too long for trade chat: auto-post skips {'it' if too_long == 1 else 'them'}"
                                  if too_long else "")

    def _show_chat_items(self, rows, shown, values, card):
        """
        The cards, and the same in the table behind them. rows: everything the list has, in order; shown: may this row be on
        screen? values: a row's cells; card: how it looks (ChatCards). Returns the rows that go in the messages.
        """
        used, here, aside = [], [], []
        for i, r in enumerate(r for r in rows if shown(r)):
            iid, key = f"c{i}", chat_key(r)
            self._chat_keys[iid] = key
            out = key in self._chat_excluded
            if not out:
                used.append(r)
                self.chat_items.insert("", "end", iid=iid, values=values(r))
            (aside if out and key in self._chat_aside else here).append({"id": iid, "out": out, **card(r)})
        groups = [("", "", here)] if here else []
        if aside:
            groups.append(("Not in your list", "click one to add it", aside))
        self.chat_cards.show(groups, None, top=self._chat_top, empty=self._chat_empty)
        self._offer_settings(self.chat_cards.cv, self._chat_no_name and not groups, rely=0, y=125)
        n = len(here) + len(aside)
        self.b_chat_all.config(text="" if not n else "Tick all" if len(used) < n else "Untick all", state="normal" if n else "disabled")
        return used

    def _chat_says(self, n, what, *notes):
        """The line over the cards: '21 relics', then what else there is to say."""
        self.lbl_chat.config(text=f"{n:,} {what if n != 1 else what[:-1]}")
        self.lbl_chat_note.config(text="  ·  ".join(x for x in notes if x))

    def _my_listings(self, saved, load):
        """What the page says about your listings: (from where and when, why there are none)."""
        user = core.load_settings().get("wfm_user", "").strip()
        self._chat_no_name = not user
        if not user:
            empty = f"Add your warframe.market name in Settings, then press {load}"
        elif not saved:
            empty = f"Press  {load}  to see what you're selling on warframe.market."
        else:
            empty = "You're not selling anything here."
        return f"warframe.market, {ago(round((time.time() - saved.get('ts', 0)) / 60))}" if saved else "", empty

    def _fill_chat_listings(self):
        saved = core.load_my_listings()
        rows = core.sort_listings(core.filter_listings(saved.get("items") or [], self.v_listing_show.get()), self.v_chat_order.get())
        source, self._chat_empty = self._my_listings(saved, CHAT_LOAD_LISTINGS)

        def card(r):
            title, part = self._chat_title(r["name"])
            item = lambda: self._item_of(r["slug"]) if r.get("slug") and self._data else None
            return {"face": lambda: self._chat_face(r["name"], item()), "title": title, "note": r["type"],
                    "price": "" if r["price"] is None else f"{r['price']:,}p",
                    "what": "  ·  ".join(x for x in ("Set" if r.get("kind") == "set" else f"R{r['rank']}" if r.get("rank") else part,
                                                     f"{r['qty']} for sale") if x)}
        name = lambda r: r["name"] + (f"  (R{r['rank']})" if r.get("rank") else "") + (f"  x{r['qty']}" if r["qty"] > 1 else "")
        used = self._show_chat_items(rows, lambda r: True, lambda r: (
            name(r), r["type"], "", "" if r["price"] is None else r["price"], "", "", "", ""), card)
        prices = self.v_chat_prices.get()   # '[Volt Prime] 75p [Mag Prime Blueprint] 34p' or names only
        self._show_chat_messages([core.listing_link(r, prices) for r in used])
        self._chat_says(len(used), "items", self._left_out(rows, used), source)

    def _fill_chat_rivens(self):
        saved = core.load_my_rivens()
        rows = core.sort_rivens(saved.get("rivens") or [], self.v_chat_order.get())
        source, self._chat_empty = self._my_listings(saved, CHAT_LOAD_RIVENS)

        def card(r):
            weapon = r.get("weapon") or ""
            roll = r["name"][len(weapon):].strip() if weapon and r["name"].startswith(weapon) else ""
            return {"face": lambda: self._item_face(f"{core.AF_RIVEN}{r['name']}/"), "title": weapon if roll else r["name"],
                    "price": "" if r["price"] is None else f"{r['price']:,}p", "what": roll, "note": r.get("type") or "Riven"}
        used = self._show_chat_items(rows, lambda r: True, lambda r: (
            r["name"], r.get("type") or "Riven", "", "" if r["price"] is None else r["price"], "", "", "", ""), card)
        # trade chat takes at most 5 riven links per message
        self._show_chat_messages([core.riven_link(r) if self.v_chat_prices.get() else r["link"] for r in used],
                                 cap=core.RIVEN_MAX_LINKS)
        self._chat_says(len(used), "rivens", self._left_out(rows, used), source)

    @staticmethod
    def _left_out(rows, used):
        n = len(rows) - len(used)
        return f"{n:,} left out" if n else ""

    @staticmethod
    def _chat_title(name):
        """An item's name in the two lines of its card, so all of it fits: ('Ash Prime', 'Systems Blueprint'). Second: "" for a set
        and for what isn't a part."""
        found = re.fullmatch(r"(.+? Prime) (.+)", name.removesuffix(" Set"))
        return found.groups() if found else (name.removesuffix(" Set"), "")

    def _chat_face(self, name, item=None):
        """What a card shows as the picture. Without a part's own symbol: at this size it hides the picture."""
        if item is not None and self._data:
            return {**self._item_face(it=item), "part": ""}
        return {"name": name, "thumb": core.part_art(name)[0], "part": "", "kind": ""}

    def _fill_chat(self, top=False):
        """The page again, for the choices as they are now. top: another list, so start at its top."""
        if self._chat_loading:
            return
        self._chat_top, self._chat_empty, self._chat_no_name, self._chat_keys = top, "", False, {}
        self.chat_items.delete(*self.chat_items.get_children())
        kind = self.v_chat_kind.get()
        if kind == core.RIVEN_KIND:
            return self._fill_chat_rivens()
        if kind == core.CUSTOM_KIND:
            return self._fill_chat_custom()
        if kind == core.LISTINGS_KIND:
            return self._fill_chat_listings()
        cands, relics = self._chat_candidates(), kind == core.CHAT_KINDS[0]
        what = "relics" if relics else "sets" if kind == "Prime sets" else "parts"
        if cands is None:
            self._chat_empty = "Loading the item list…"
            self._show_chat_items([], None, None, None)
            self._show_chat_messages([])
            self.lbl_chat.config(text="")
            self.lbl_chat_note.config(text="")
            return
        d, by, least = self._data, self.cfg["by"], self._chat_int(self.v_chat_min, 0)
        rows = core.chat_rows(cands, core.load_cache(d["platform"]), by, least,
                              core.load_popularity(d["platform"]), self.v_chat_order.get())
        shown = lambda r: True
        if relics and self.v_chat_popular.get():
            n = self._chat_int(self.v_chat_popular_min, core.POPULAR_MIN_SELLERS)
            # after what you left out: a part's next most sold relic steps in. The ones you left out stay on screen
            picked = core.popular_relics([r for r in rows if chat_key(r) not in self._chat_excluded], n)
            keep = {chat_key(r) for r in picked + core.popular_relics(rows, n)
                    if r in picked or chat_key(r) in self._chat_excluded}
            shown = lambda r: chat_key(r) in keep
        # averages per crack for 'Pay up to' (saved prices, no requests)
        bare = lambda r: r["name"][:-len(" Relic")]
        report = self._history_report({bare(r) for r in rows if shown(r)}) if relics else {}

        def pay(r):
            rep = report.get(bare(r), {})
            return core.max_pay(r["price"], rep.get("ev_intact"), rep.get("ev_radiant")) if relics else None

        def values(r):
            return (r["name"], r["type"], r["best"], "?" if r["price"] is None else star(r["price"], r["thin"]),
                    "" if not relics else core.pay_text(pay(r)).split(" (")[0],
                    "?" if r["sellers"] is None else r["sellers"],
                    "" if not relics else "?" if r["trades"] is None else r["trades"], vaulted_text(r["vaulted"]))

        def card(r):
            price = "no price" if r["price"] is None else plat(r["price"]) + ("*" if r["thin"] else "")
            state = {"Yes": "Vaulted", "Resurgence": "Resurgence"}.get(vaulted_text(r["vaulted"]), "")
            sold = "" if r["sellers"] is None else f"{r['sellers']:,} seller{'' if r['sellers'] == 1 else 's'}"
            note = "  ·  ".join(x for x in (sold, state) if x)
            if relics:
                p = pay(r)
                best = re.sub(r"(Prime \w+) Blueprint$", r"\1", r["best"])
                return {"face": lambda: {"name": bare(r), "thumb": core.relic_art(bare(r)), "part": "", "kind": "Relic"},
                        "title": bare(r), "price": "" if p is None or p < 1 else f"up to {int(p)}p",
                        "what": f"{price}  {best}" if best else price, "note": note}
            title, part = self._chat_title(r["name"])
            return {"face": lambda: self._chat_face(r["name"], r["item"]), "title": title, "price": price, "what": part or r["type"],
                    "note": note}
        self._chat_empty = f"No {what} worth {least}p or more.\n\nLower the min, or press Check prices." if least else \
            f"No {what} here. Try changing the filters."
        used = self._show_chat_items(rows, shown, values, card)
        links = []
        for r in used:
            link = r["link"]
            if self.v_chat_prices.get():
                p = pay(r) if relics else r["price"]
                p = p and int(p if relics else p + 0.5)          # (whole plat, as on its card)
                link += f" {p}p" if p else ""
            links.append(link)
        self._show_chat_messages(links)
        out = sum(chat_key(r) in self._chat_excluded for r in rows)
        # (that has no price yet, or no count of its sellers)
        new = sum(r["price"] is None or r["sellers"] is None for r in used)
        self._chat_says(len(used), what, f"{out:,} left out" if out else "", f"{new:,} not checked yet" if new else "")

    def _chat_toggle(self, iid):
        """A click on a card: out of the messages, or back in."""
        key = self._chat_keys.get(iid)
        if key in self._chat_excluded:
            self._chat_excluded.discard(key)
            self._chat_aside.discard(key)
        elif key is not None:
            self._chat_excluded.add(key)
        self._fill_chat()

    def _chat_all(self):
        """Tick all / Untick all."""
        if self.v_chat_kind.get() == core.CUSTOM_KIND:
            return self._save_custom() if self._chat_messages else self._saved_use()
        if self.b_chat_all.cget("text") == "Tick all":
            self._chat_excluded, self._chat_aside = set(), set()
        else:
            self._chat_excluded.update(self._chat_keys.values())
        self._fill_chat()

    def _chat_item_menu(self, e, iid):
        """Right-click on the cards: the menu every table of items has."""
        self.chat_items.selection_set(())
        self._row_menu(self.chat_items, e, iid if iid and self.chat_items.exists(iid) else "")

    # ----- right-click on any table of parts / relics: copy, or send to Trade Chat

    @staticmethod
    def _item_name(tree, iid):
        """The part / relic a row is about: 'Axi A1  (Hydroid)' -> 'Axi A1', 'Axi C11 x12' -> 'Axi C11'."""
        name = str(tree.set(iid, tree._name_col) or "").split("  ")[0].strip()
        return re.sub(r"\s+x\d+$", "", name)

    @staticmethod
    def _item_link(name):
        """What to write in game chat: [Axi A1 Relic], [Ash Prime] (a set), [Ash Prime Systems], [Octavia Prime] bp."""
        if core.RELIC_RE.fullmatch(name):
            return f"[{name} Relic]"
        return core.chat_link(name, "Prime sets") if name.endswith(" Set") else core.game_link(name)

    def _row_menu(self, tree, e, iid=None):
        """iid: the row, when the click was on its card (ListCards)."""
        iid = tree.identify_row(e.y) if iid is None else iid
        if iid and iid not in tree.selection():
            tree.selection_set(iid)
        names = lambda ids: list(dict.fromkeys(n for n in (self._item_name(tree, i) for i in ids) if n))
        sel, shown = names(tree.selection()), names(tree.get_children(""))
        if not shown:
            return
        links = lambda ns: " ".join(self._item_link(n) for n in ns)
        inv = bool(vars(tree).get("_inv"))               # what you have: sent as WTS, with prices or without
        rivens = inv and tree is self.inv_trees.get("Rivens")
        m = self.row_menu = tk.Menu(self, tearoff=0)
        if sel:
            what = sel[0] if len(sel) == 1 else f"{len(sel)} selected"
            m.add_command(label=f"Copy {what}", command=lambda: self._copy("\n".join(sel), what))
            m.add_command(label="Copy as chat link" + ("s" if len(sel) > 1 else ""),
                          command=lambda: self._copy(links(sel), what))
            m.add_separator()
        if tree._name_col == "relic" and sel:      # relic lists: a RelicBot host message for VRC
            m.add_command(label="Host in VRC…" if len(sel) == 1 else f"Host {len(sel)} in VRC…",
                          command=lambda: VrcHostDialog(self, sel))
            m.add_separator()
        if len(sel) > 1:
            m.add_command(label=f"Send {len(sel)} selected to Trade Chat…", command=lambda: self._send_to_chat(sel, tree))
            if inv:
                m.add_command(label=f"Send {len(sel)} selected to Trade Chat, no prices…",
                              command=lambda: self._send_inv_to_chat(sel, tree, prices=False))
            m.add_separator()
        if inv and len(tree.selection()) == 1 and self._can_list((self._inv_rows.get(tree.selection()[0]) or (None,))[0]):
            m.add_command(label="List on warframe.market…", command=lambda i=tree.selection()[0]: self.open_listing(i))
            m.add_separator()
        if rivens:
            picked = [r for r in (self._inv_rows.get(i, (None,))[0] for i in tree.selection()) if r and "pos" in r]
            if len(picked) == 1:
                m.add_command(label="See it as a card", command=lambda: self.look_at(picked[0]))
                m.add_command(label=f"Your good rolls for {picked[0]['weapon']}…", command=lambda: self.open_my_rolls(picked[0]))
            if picked:
                m.add_command(label="Look up trash price now", state="disabled" if self._rivens_busy() else "normal",
                              command=lambda: self._start_riven_prices(picked, live=True))
            m.add_command(label="Picture of these…" if len(tree.selection()) > 1 else "Picture…",
                          command=self.open_riven_picture)
            m.add_separator()
        m.add_command(label=f"Copy all {len(shown)} shown", command=lambda: self._copy("\n".join(shown), "the list"))
        m.add_command(label=f"Copy all {len(shown)} shown as chat links",
                      command=lambda: self._copy(links(shown), "the list"))
        m.add_command(label=f"Send all {len(shown)} shown to Trade Chat…",
                      command=lambda: self._send_to_chat(shown, tree))
        if inv:
            m.add_command(label=f"Send all {len(shown)} shown to Trade Chat, no prices…",
                          command=lambda: self._send_inv_to_chat(shown, tree, prices=False))
        m.tk_popup(e.x_root, e.y_root)

    def _copy(self, text, what):
        self.clipboard_clear()
        self.clipboard_append(text)
        self._last_copied = text
        self.v_status.set(f"Copied {what}. Paste it with Ctrl+V.")

    def _send_to_chat(self, names, tree=None):
        """
        To Trade Chat: a priced list of parts goes to its 'Prime parts' list and a priced list of relics to
        'Relics with a part worth', with the minimum set to the cheapest one shown - and anything else that
        list would hold left out, so it's exactly what you saw. Anything else goes to Custom messages.
        """
        if vars(tree).get("_inv"):
            self._send_inv_to_chat(names, tree)
            return
        kind = self._chat_kind_for(tree)
        if kind and self._send_to_chat_list(names, tree, kind):
            return
        self._send_to_custom(names)

    def _chat_kind_for(self, tree):
        cols = set(tree._col_ids) if tree is not None else set()
        price = next((c for c in ("steady", "price") if c in cols), None)
        if not price or self._data is None:
            return None
        return {"name": "Prime parts", "relic": core.CHAT_KINDS[0]}.get(tree._name_col)

    def _send_to_chat_list(self, names, tree, kind):
        price_col = "steady" if "steady" in tree._col_ids else "price"
        prices = [num_key(tree.set(i, price_col)) for i in tree.get_children("")]
        prices = [p for p in prices if p != float("-inf")]
        vaulted = self.v_parts_vaulted.get() if tree is self.parts else VAULTED_ANY[0]
        self._chat_excluded, self._chat_aside = set(), set()
        self.v_chat_kind.set(kind)
        self.v_chat_popular.set(False)                      # you picked these relics: list them all
        self.v_chat_type.set(core.CHAT_TYPES[0])
        self.v_chat_vaulted.set(vaulted if vaulted in core.CHAT_VAULTED else core.CHAT_VAULTED[0])
        self.v_chat_min.set(int(min(prices)) if prices else 0)
        cands = self._chat_candidates()
        if cands is None:
            return False
        d = self._data
        rows = core.chat_rows(cands, core.load_cache(d["platform"]), self.cfg["by"], self._chat_int(self.v_chat_min, 0))
        bare = lambda r: r["name"][:-len(" Relic")] if r["name"].endswith(" Relic") else r["name"]
        wanted = set(names)
        self._chat_excluded = {chat_key(r) for r in rows if bare(r) not in wanted}
        self._chat_aside = set(self._chat_excluded)
        self._show_chat_filters()                        # (it may have come with a filter that's behind More filters)
        self.go("Trade Chat")
        kept = len(rows) - len(self._chat_excluded)
        self.v_status.set(f"Trade Chat: {kind}, at least {self.v_chat_min.get()}p, the same {kept} items you were looking at "
                          f"({len(self._chat_excluded)} left out, at the end of the list).")
        return True

    def _replace_custom(self, items, start="", links=0, prices=True):
        """Open Trade Chat with these items as Custom messages, at most `links` in one (0 = as many as fit). Asks if what's
        there should be saved for later. Returns the messages, or None if you'd rather not."""
        text, hidden = "\n".join(core.chat_messages(items, start=start, max_links=links)), {}
        if not prices:
            text, hidden = core.hide_prices(text, links=links)
        msgs = core.custom_messages(text)
        if self.chat_custom.get("1.0", "end").strip():
            keep = messagebox.askyesnocancel(
                "Send to Trade Chat", f"These {len(items)} items ({len(msgs)} message{'s' if len(msgs) != 1 else ''}) replace your "
                "Custom messages.\n\nSave the ones you have now for later?")
            if keep is None:
                return None
            if keep:
                self._save_custom()
        self.v_chat_kind.set(core.CUSTOM_KIND)
        self._set_custom(text, hidden, links)
        self.save_cfg()
        self.go("Trade Chat")
        return msgs

    def _send_to_custom(self, names):
        """Into Trade Chat's Custom messages, split into chat-sized messages of links - for DMs or trade chat."""
        msgs = self._replace_custom([self._item_link(n) for n in names])
        if msgs is None:
            return
        self.v_status.set(f"{len(names)} items in {len(msgs)} message{'s' if len(msgs) != 1 else ''}. Add WTB / WTS at the start if you want, then "
                          "Copy next or Auto-post.")

    def _chat_copy(self, i):
        if not 0 <= i < len(self._chat_messages):
            return
        text = self._chat_messages[i]
        self.clipboard_clear()
        self.clipboard_append(text)
        self._last_copied = text
        self._chat_copied.add(text)
        self._chat_next = i + 1
        self.chat_msgs.picked = f"m{self._chat_next % len(self._chat_messages)}"
        self.chat_msgs.draw()
        self.v_status.set(f"Copied message {i + 1} of {len(self._chat_messages)}. Paste it in trade chat with Ctrl+V.")

    def _chat_copy_next(self):
        if not self._chat_messages:
            return
        if self._chat_next >= len(self._chat_messages):      # all done: from the top again
            self._chat_next, self._chat_copied = 0, set()
        i = self._chat_next
        self._chat_copy(i)
        self.chat_msgs.see(f"m{i}")

    def _poll_autopost(self):
        """While auto-post runs: show the last message it sent (it writes it to a file after each one)."""
        if not self._autopost_live:
            return
        self._show_autopost_last()
        self.after(2000, self._poll_autopost)

    def _show_autopost_last(self):
        last = core.read_autopost_last()
        if last and last != self._autopost_last:
            self._autopost_last = last
            self.chat_msgs.draw()
            for i, m in enumerate(self._chat_messages):
                if self._was_sent(m):
                    self.chat_msgs.see(f"m{i}")
                    break
        if last:
            if not self.lbl_chat_last.winfo_manager():
                self.lbl_chat_last.pack(side="bottom", anchor="w", pady=(4, 0), before=self.chat_msgs.frame)
            mins = int((time.time() - last["when"]) // 60)
            known = any(self._was_sent(m) for m in self._chat_messages)      # it's marked in the list
            self.lbl_chat_last.config(text=f"Auto-post sent message {last['n']} of {last['total']}, "
                                           f"{'just now' if mins < 1 else f'{mins} min ago'}. "
                                           f"{self._autopost_labels()['last']} shows it in game."
                                           + ("" if known else f"\n{last['msg']}"))

    def _autopost_labels(self):
        """The auto-post keys as shown to people: {'next': 'Ctrl+F9', ...} (Settings > Auto-post keys)."""
        return {a: core.key_label(k) for a, k in core.autopost_keys(self.cfg.get("autopost_keys")).items()}

    def _chat_autopost(self):
        """Save the messages and start the AutoHotkey script that types them into trade chat."""
        if not self._chat_messages:
            messagebox.showinfo("Auto-post", "No messages yet. Make a list first.")
            return
        ok = [m for m in self._chat_messages if core.chat_length(m) <= core.CHAT_MAX_LEN]
        if not ok:
            messagebox.showinfo("Auto-post", "All your messages are too long for trade chat. Make them shorter first.")
            return
        skipped = len(self._chat_messages) - len(ok)
        note = (f"\n\n(It'll skip {skipped} message{'s' if skipped > 1 else ''} that won't fit in trade chat.)"
                if skipped else "")
        keys = self._autopost_labels()
        if not messagebox.askokcancel("Auto-post to trade chat",
                                      AUTOPOST_HELP.format(**keys) + note + "\n\nStart auto-post now?"):
            return
        core.save_chat_messages(ok)
        self.v_status.set(f"Auto-post: {len(ok)} messages ready. {keys['next']} sends the next one, {keys['auto']} = automatic, {keys['quit']} = "
                          "quit.")
        self._start_autopost()

    def _start_autopost(self):
        """Write the AutoHotkey script and start it (again)."""
        if self.trade_watch is None or not self.trade_watch.v_whisper.get():
            core.save_whispers(None)                    # buyers left behind by a crash
        path = core.write_autopost_script(self.cfg.get("autopost_keys"))
        core.set_autopost_owner(os.getpid())  # the script closes itself when this Reliquary closes
        if not self._autopost_live:
            self.after(2000, self._poll_autopost)
        self._autopost_live = True
        if sys.platform != "win32":
            return
        try:
            os.startfile(path)  # noqa: S606 - opens with AutoHotkey if it's installed
        except OSError:
            if messagebox.askyesno("AutoHotkey needed", "Auto-post needs AutoHotkey v2 (free). Open the download page?\n\n"
                                                        f"Once it's installed, double-click this file to start it:\n{path}"):
                webbrowser.open("https://www.autohotkey.com/")

    def _chat_check_prices(self):
        """Fetch prices for everything the current list could contain (skipping ones clearly too cheap)."""
        if self._busy():
            return
        if self.v_chat_kind.get() == core.CUSTOM_KIND:
            self.v_status.set("Custom messages go out how you typed them, so there's nothing to check.")
            return
        if self.v_chat_kind.get() in (core.RIVEN_KIND, core.LISTINGS_KIND):
            user = core.load_settings().get("wfm_user", "").strip()
            label = CHAT_LOAD_RIVENS if self.v_chat_kind.get() == core.RIVEN_KIND else CHAT_LOAD_LISTINGS
            if not user:
                messagebox.showinfo("warframe.market", f"Put your warframe.market name in Settings (opens next) and press Save. Then press {label} "
                                                       "again.")
                SettingsDialog(self)
                return
            self._begin()
            target = self._run_chat_rivens if self.v_chat_kind.get() == core.RIVEN_KIND else self._run_chat_listings
            self.worker = threading.Thread(target=target, args=(user,), daemon=True)
            self.worker.start()
            return
        self._begin()
        args = (self.v_chat_kind.get(), self.v_chat_type.get(), self.v_chat_vaulted.get(),
                self._chat_int(self.v_chat_min, 0))
        self.worker = threading.Thread(target=self._check_all, args=(self._run_chat_prices, *args), daemon=True)
        self.worker.start()

    def _run_chat_listings(self, user):
        try:
            self.q.put(("status", f"Loading {user}'s listings from warframe.market..."))
            catalogue = self._game_data(self.cfg["platform"], lambda m: self.q.put(("status", m)))[0]
            rows = core.fetch_my_listings(user, self.cfg["platform"], catalogue)
            self.q.put(("chat_priced",))
            self.q.put(("status", f"{len(rows)} items for sale by {user}."))
        except Exception as e:  # noqa: BLE001
            logger.exception("loading listings failed")
            self.q.put(("status", f"Couldn't load listings: {e}"))
        self.q.put(("idle",))

    def _run_chat_rivens(self, user):
        try:
            self.q.put(("status", f"Loading {user}'s rivens from warframe.market..."))
            rivens = core.fetch_my_rivens(user, self.cfg["platform"])
            self.q.put(("chat_priced",))
            self.q.put(("status", f"{len(rivens)} rivens for sale by {user}."))
        except Exception as e:  # noqa: BLE001
            logger.exception("loading rivens failed")
            self.q.put(("status", f"Couldn't load rivens: {e}"))
        self.q.put(("idle",))

    def _run_chat_prices(self, kind, ptype, vaulted, min_price):
        log = lambda m: self.q.put(("status", m))
        try:
            catalogue, relic_data, contents = self._game_data(self.cfg["platform"], log)
            index = core.build_relic_index(relic_data, catalogue)
            cands = core.chat_candidates(kind, catalogue, index, contents, ptype, vaulted)
            items = {p["slug"]: p for c in cands for p in c["parts"]}
            c = self.cfg
            cache, now = core.load_cache(c["platform"]), time.time()
            todo = [it for it in items.values()
                    if core.decide(cache.get(it["slug"]), c["by"], min_price, c["week_margin"], c["month_margin"],
                                   c["reuse_min"] * 60, now) == "fetch"]
            relics, pop = kind == core.CHAT_KINDS[0], core.load_popularity(c["platform"])
            uncounted = lambda rows: [r["slug"] for r in rows if r.get("slug")
                                      and core.popularity_stale(pop.get(r["slug"]), time.time(), trades=relics)]
            by_slug = {it["slug"]: it for it in catalogue}
            live = lambda its: core.live_checks(its, c["platform"], self.stop_evt)
            # one request each for its sellers, and for a relic's trades when the day's file doesn't have it
            requests = lambda slugs: len(slugs) + (live([by_slug[s] for s in slugs if s in by_slug]) if relics else 0)
            self._ask_if_long(live(todo) + requests(uncounted(core.chat_rows(cands, cache, c["by"], min_price))))
            log(f"Trade Chat: checking {len(todo)} of {len(items)} prices for this list...")
            t0 = time.time()
            core.fetch_prices(todo, c["platform"], cache, progress=lambda d, n: self.q.put(("progress", d, n, t0)),
                              stop=self.stop_evt, by=c["by"])
            # then how many people sell each item that made the list (kept for a day)
            rows = core.chat_rows(cands, core.load_cache(c["platform"]), c["by"], min_price)
            # relics also get their 90 day trade count (Popular)
            slugs = uncounted(rows)
            if slugs:
                self._ask_if_long(requests(slugs))    # (more than the saved prices said)
                log(f"Trade Chat: counting sellers{' and trades' if relics else ''} for {len(slugs)} items "
                    f"(~{requests(slugs) * core.DELAY / 60:.1f} min)...")
                t0 = time.time()
                core.fetch_popularity(slugs, c["platform"], progress=lambda d, n: self.q.put(("progress", d, n, t0)),
                                      stop=self.stop_evt, trades=relics,
                                      items=[by_slug[s] for s in slugs if s in by_slug])
            self.q.put(("chat_priced",))
            self.q.put(("status", f"Checked prices and sellers for this list ({len(todo)} prices, {len(slugs)} seller counts)."))
        except core.Stopped as e:
            self.q.put(("chat_priced",))
            self.q.put(("status", str(e) or "Stopped."))
        except Exception as e:  # noqa: BLE001
            logger.exception("chat list prices failed")
            self.q.put(("status", f"Couldn't check prices: {e}"))
        self.q.put(("idle",))

    # ----- what's inside a trade's relics

    def _on_trade_select(self, live=True):
        """The selected trade's details. live: get today's prices for its relic (you clicked it)."""
        sel, cards = self.trades.selection(), self._trade_view() == "Cards"
        relics = self._trade_rows.get(sel[0], {}).get("relics", []) if sel else []
        self.trade_parts.delete(*self.trade_parts.get_children())
        self._trade_part_row = None
        if cards:
            self.trade_detail.show(self._trade_details(sel[0]) if sel and sel[0] in self._trade_rows else None)
            for w in (self._trade_part_bar, self.trade_parts.box):       # the relic's parts, under the trade
                w.pack_forget()
            if relics:
                self._trade_part_bar.pack(fill="x", padx=(6, 0), pady=(8, 4))
                self.trade_parts.box.pack(fill="both", expand=True, padx=(6, 0))
        if not relics:
            self.cb_trade_relic.pack_forget()
            row = self._trade_rows.get(sel[0], {}) if sel else {}
            self.lbl_trade_parts.config(text=self._trade_says(row.get("rated")) if sel else
                                        "Click a trade to see what it was worth")
            return
        self.cb_trade_relic.config(values=relics)
        if len(relics) > 1 and not cards:                # (beside the cards you click the relic itself)
            if not self.cb_trade_relic.winfo_manager():
                self.cb_trade_relic.pack(side="left", padx=8)
        else:
            self.cb_trade_relic.pack_forget()
        if self.v_trade_relic.get() not in relics or live:
            self.v_trade_relic.set(relics[0])
        self._show_trade_relic(live)

    @staticmethod
    def _trade_says(d):
        """What a trade was compared with: 'Sold for 65p. That day: Sevagoth Prime Set 58p'."""
        if not d:
            return "No relics in this trade"
        if d["why"] == "riven":
            return "No rating: rivens don't have a market price to compare to"
        if d["why"] == "other":
            return "No rating: something in it doesn't have a market price"

        def listed(things):
            out = []
            for it, n, rank, price, thin in things[:4]:
                name = core.name_of(it) + ("" if not it.get("maxRank") or rank is None else f" R{rank}")
                out.append(f"{name}{f' x{n}' if n > 1 else ''} "
                           + ("?" if price is None else f"{star(price, thin)}p{' each' if n > 1 else ''}"))
            return ", ".join(out) + (f" and {len(things) - 4} more" if len(things) > 4 else "")
        text = "" if d["price"] is None else f"{'Bought' if d['buying'] else 'Sold'} for {d['price']:g}p"
        if text and d["extra"]:
            text += f" (with {listed(d['extra'])})"
        return f"{text}{'.  ' if text else ''}Market that day: {listed(d['things'])}"

    def _show_trade_relic(self, live=True):
        relic = self.v_trade_relic.get()
        self.trade_detail.mark(relic)
        row = self._history_report([relic]).get(relic)
        if row:
            self._show_trade_parts(row)
        else:
            self.lbl_trade_parts.config(text=f"Inside {relic}  (loading...)")
        if not live:
            return
        if self._trade_view() == "Table" and self._trade_auto in self.trades.selection():
            self._trade_auto = None                      # opened by itself, not clicked
        elif relic not in self._trade_live and not self._busy():
            self._trade_live.add(relic)
            self._begin()
            self.worker = threading.Thread(target=self._run_history_parts, args=(relic, "trade_parts"), daemon=True)
            self.worker.start()

    def _show_trade_parts(self, row):
        self._trade_part_row = row
        self.trade_parts.delete(*self.trade_parts.get_children())
        self.lbl_trade_parts.config(text=f"Inside {row['relic']}" + (
            "" if self._trade_view() == "Cards" else "  (double-click a part to open it on warframe.market)"))
        self._render_parts(self.trade_parts, row)

    def _open_trade_part(self, _e):
        sel, r = self.trade_parts.selection(), self._trade_part_row
        if sel and r:
            part = r["parts"][int(sel[0][1:])]
            if part.get("slug"):
                webbrowser.open(f"https://warframe.market/items/{part['slug']}")

    def _export_table(self, tree, cols, name):
        """A table as it's shown (columns, order) -> CSV."""
        self._export_rows([c[1] for c in cols], [[tree.set(i, c[0]) for c in cols] for i in tree.get_children("")], name)

    def _export_rows(self, titles, rows, name):
        if not rows:
            messagebox.showinfo("Export", "Nothing to export yet.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")], initialfile=name)
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows([titles, *rows])
        self.v_status.set(f"Saved {os.path.basename(path)}")

    def _export_trades(self):
        def cells(i):                               # (dates a spreadsheet understands)
            t = self._trade_rows[i]["t"]
            day = time.strftime("%Y-%m-%d  %H:%M", time.localtime(t.get("ts_first", t["ts"])))
            return [day + "".join(self.trades.set(i, "when").partition("–")[1:])] + [self.trades.set(i, c[0]) for c in TRADE_COLS[1:]]
        rows = []
        for i in self.trades.get_children(""):
            rows.append(cells(i))
            for k in self.trades.get_children(i):   # a group's single trades, marked with "  └"
                rows.append(["  └ " + cells(k)[0]] + cells(k)[1:])
        if not rows:
            messagebox.showinfo("Export", "No trades to export.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile="trades.csv")
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([head for _c, head, *_ in TRADE_COLS])
            w.writerows(rows)
        self.v_status.set(f"Saved {len(rows)} trades to {path}")

    def _export_stats(self):
        """Every point of every stat (not just the one on the graph) -> CSV."""
        points = core.merged_points(self._stats)
        if not points:
            messagebox.showinfo("Export", "No stats yet.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile="stats.csv")
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["When"] + [label for _k, label, _t in core.STAT_FIELDS])
            for p in points:
                w.writerow([time.strftime("%Y-%m-%d %H:%M", time.localtime(p["ts"]))]
                           + ["" if p.get(k) is None else p[k] for k, _l, _t in core.STAT_FIELDS])
        self.v_status.set(f"Saved {len(points)} data points to {path}")

    def _price_trades(self):
        """Fetch prices for what's in the trades currently listed (background)."""
        if self._busy():
            return
        since = self._trade_since()
        trades = [t for t in self._stats.get("trades") or [] if since is None or t["ts"] >= since]
        if not trades:
            return
        self._begin()
        self.worker = threading.Thread(target=self._check_all, args=(self._run_price_trades, trades), daemon=True)
        self.worker.start()

    def _run_price_trades(self, trades):
        try:
            self._get_trade_prices(trades)
            self.q.put(("trades_priced",))
            self.q.put(("status", "Trade prices are up to date."))
        except core.Stopped as e:
            self.q.put(("status", str(e) or "Stopped."))
        except Exception as e:  # noqa: BLE001
            logger.exception("pricing trades failed")
            self.q.put(("status", f"Couldn't check trade prices: {e}"))
        self.q.put(("idle",))

    def _get_trade_prices(self, trades, ask=None):
        """For the working thread: what these trades' things were worth, and the relics' parts now. ask: _ask_if_long, or what
        goes in its place."""
        log = lambda m: self.q.put(("status", m))
        catalogue, _, contents = self._game_data(self.cfg["platform"], log)
        by_ref = self._catalogue_by_ref(catalogue)
        relics, parts = set(), {}
        platform = self.cfg["platform"]
        past, then = core.PastPrices(platform), {}         # everything but relic buys: the price on that day
        rater = core.TradeRater(catalogue, past, core._read_json(core.DE_ITEMS_FILE, {}).get("qty"))
        for t in trades:
            found = {p: self._relic_item(p, by_ref) for p, _c in t["gave"] + t["got"]}
            relic_buy = self._wants_deal(t, {p for p, r in found.items() if r})
            then.update({it["slug"]: it for it, rank in rater.items([t]) if past.missing(it, t["ts"], rank)
                         and not (relic_buy and ("relic" in it["tags"] or core.is_prime_part(it, True)))})
            if not relic_buy:
                continue
            for path, r in found.items():
                it = by_ref.get(path)
                if r:
                    relics.add(r[0])
                elif it and core.is_prime_part(it, True):
                    parts[it["slug"]] = it
        relics = [r for r in relics if r in contents]
        reuse = max(self.cfg["reuse_min"], self.cfg["lookup_hours"] * 60)
        t0 = time.time()
        prog = lambda d, n: self.q.put(("progress", d, n, t0))
        cache, now = core.load_cache(platform), time.time()
        stale = [it for it in parts.values()
                 if core.decide(cache.get(it["slug"]), self.cfg["by"], 0, float("inf"), float("inf"),
                                reuse * 60, now) == "fetch"]
        inside = core.stale_parts(relics, contents, catalogue, cache, self.cfg["by"], reuse)[1]
        (ask or self._ask_if_long)(core.live_checks({it["slug"]: it for it in inside + stale + list(then.values())}.values(),
                                                    platform, self.stop_evt))
        if relics:
            log(f"Trades: checking prices for {len(relics)} relics in them...")
            core.lookup_relics(relics, contents, catalogue, self.cfg["platform"], self.cfg["by"], reuse,
                               on_update=lambda rows, d, n: prog(d, n), stop=self.stop_evt)
        cache, now = core.load_cache(self.cfg["platform"]), time.time()
        stale = [it for it in parts.values()
                 if core.decide(cache.get(it["slug"]), self.cfg["by"], 0, float("inf"), float("inf"),
                                reuse * 60, now) == "fetch"]
        if stale:
            log(f"Trades: checking prices for {len(stale)} prime parts in them...")
            core.fetch_prices(stale, self.cfg["platform"], cache, progress=prog, stop=self.stop_evt,
                              by=self.cfg["by"])
        if then:
            log(f"Trades: checking what {len(then)} things were worth...")
            t0 = time.time()
            core.fetch_trade_prices(list(then.values()), platform, progress=prog, stop=self.stop_evt)

    def _check_all(self, own=None, *args):
        """Check prices, on the working thread: every page's prices, then `own`, the page's own check with `args`. That finds
        its prices saved by now, and does what's only for that page (live orders, seller counts, what the daily files lack)."""
        name = self._checked
        try:
            self._checked = "All prices"
            note, new = self._update_prices()
        except core.Stopped as e:
            self.q.put(("status", str(e) or "Stopped. The prices it got so far are saved."))
            self.q.put(("idle",))
            return
        except Exception as e:  # noqa: BLE001 - offline, say: the page's own check says what's wrong
            logger.warning("checking all prices: %s", e)
            note, new = "" if own else f"Couldn't check prices: {e}", False
        finally:
            self._checked = name
        self.q.put(("all_checked", note, new))
        if own:
            own(*args)
        else:
            self.q.put(("idle",))

    def _update_prices(self):
        """For _check_all: (what to say, anything new?). Prices that are still the newest there are aren't asked for again."""
        log = lambda m: self.q.put(("status", m))
        platform, missed, new = self.cfg["platform"], [], 0

        def step(name, work):                            # one that fails doesn't keep the others from their prices
            try:
                return work()
            except core.Stopped:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("check prices, %s: %s", name, e)
                missed.append(name)
        catalogue = self._game_data(platform, log)[0]
        user = core.load_settings().get("wfm_user", "").strip()
        step("your listings", lambda: self._get_my_listings(user, catalogue))
        if not self._rivens_busy():                      # (lookups are saving theirs)
            step("your riven listings", lambda: self._get_my_rivens(user))
            rivens = [r for r in core.rivens_you_have() if "pos" in r]
            if rivens and platform == "pc":
                new += step("rivens", lambda: core.fetch_riven_lows(rivens, platform, user, look=False)) or 0
                if core.riven_saved_day()[0] is None and "rivens" not in missed:
                    missed.append("rivens")
        day = core.daily_newest(platform, self.stop_evt)
        cache = core.load_cache(platform)
        todo = core.items_to_price([{"slug": it["slug"]} for it in catalogue if "relic" not in (it.get("tags") or [])],
                                   cache, catalogue)
        secs = core.live_checks(todo, platform, self.stop_evt) * core.DELAY
        if secs > core.LONG_CHECK:                       # no daily file: only what's on the page, which asks when that's long
            return f"Only checking this page for now, all {len(todo):,} prices would take {how_long(secs)}.", bool(new)
        if todo:
            log(f"Checking {len(todo):,} prices...")
            t0 = time.time()
            core.fetch_prices(todo, platform, cache, progress=lambda d, n: self.q.put(("progress", d, n, t0)),
                              stop=self.stop_evt, by="steady", split=True)
        trades = list(self._stats.get("trades") or [])
        if trades and self.cfg["by"] == "steady":
            def not_now(count):
                if count * core.DELAY > core.LONG_CHECK:
                    raise RuntimeError(f"{count} prices to check one by one")
            step("trades", lambda: self._get_trade_prices(trades, not_now))
        if platform == "pc":
            new += step("projected prices", lambda: core.save_projections(catalogue, self._game_data(platform, log)[1], cache)) or 0
        sales = f" (sales up to {self._day_name((day + 0.5) * core.DAY)})" if day else ""
        note = f"Updated {len(todo):,} prices{sales}" if todo else f"Prices are up to date{sales}"
        return note + (f". Not updated: {', '.join(missed)}." if missed else "."), bool(todo or new)

    @staticmethod
    def is_me(account):
        """Is that the warframe.market name in Settings?"""
        user = core.load_settings().get("wfm_user", "").strip()
        return bool(user) and user.rstrip("/").split("/profile/")[-1].lower() in (account.name.lower(), account.slug.lower())

    def market_names(self):
        """What you're called on warframe.market, so your own listings aren't the competition: the name in Settings (or its link), who's signed in."""
        user, account = core.load_settings().get("wfm_user", "").strip().rstrip("/").split("/")[-1], self.market
        return [n for n in (user, core.load_my_listings().get("slug"), account and account.name, account and account.slug) if n]

    def _run_listings(self):
        """Check prices on Listings: who else sells what you're selling, on the working thread."""
        platform, user, note = self.cfg["platform"], core.load_settings().get("wfm_user", "").strip(), ""
        try:
            wanted = [(r["slug"], core.listing_of(r)) for r in core.load_my_listings().get("items") or []] if user else []
            self._ask_if_long(len(wanted))
            t0 = time.time()
            if wanted:
                self.q.put(("status", f"Listings: looking at who else sells {len(wanted)} things..."))
            core.fetch_listing_sellers(wanted, platform, self.market_names(), lambda d, n: self.q.put(("progress", d, n, t0)), self.stop_evt)
            note = f"Listings: looked at {len(wanted)} of yours." if wanted else ""
        except core.Stopped as e:
            note = str(e) or "Stopped. The ones it got so far are saved."
        except Exception as e:  # noqa: BLE001
            logger.exception("listing sellers failed")
            note = f"Couldn't look at the other sellers: {e}"
        self.q.put(("listings_checked", note))
        self.q.put(("idle",))

    def _get_my_listings(self, user, catalogue):
        """Your warframe.market listings, unless they were read a moment ago."""
        if user and self._listings_old(core.load_my_listings(), user):
            self.q.put(("status", f"Loading {user}'s listings..."))
            core.fetch_my_listings(user, self.cfg["platform"], catalogue)

    def _get_my_rivens(self, user):
        if user and self._listings_old(core.load_my_rivens(), user):
            core.fetch_my_rivens(user, self.cfg["platform"])

    def _listings_old(self, saved, user):
        same = (saved.get("user"), saved.get("platform")) == (user, self.cfg["platform"])
        return not same or not 0 <= time.time() - (saved.get("ts") or 0) < LISTINGS_MIN_AGE

    def _schedule_stats_sync(self):
        mins = self.cfg.get("stats_sync_min") or 0
        if self._sync_job:
            self.after_cancel(self._sync_job)
            self._sync_job = None
        if mins > 0:
            secs = mins * 60
            if self.trade_watch is not None and self.trade_watch.area("chat") and not self._sync_failed:
                secs = min(secs, TRADE_SYNC_SECS)
            self._sync_job = self.after(int(secs * 1000), self._auto_sync)

    def _sync_for_buyers(self):
        """Buyers are watched from now on: get the trades now, and then every TRADE_SYNC_SECS."""
        if self.trade_watch is not None and self.trade_watch.area("chat") and self.cfg.get("stats_sync_min"):
            self._auto_sync()

    def _auto_sync(self):
        """Every N minutes while open: grab stats quietly (own thread, a different site from the price checks)."""
        self._sync_job = None
        tok = core.load_settings().get("aleca_token", "").strip()
        if tok and not self._stats_syncing:
            self._stats_syncing = True

            def work():
                try:
                    stats, old = core.fetch_aleca_stats(tok), self._stats
                    if any(stats.get(k) != old.get(k) for k in ("trades", "points", "last_update", "mr")):
                        self.q.put(("stats", stats))
                    self._sync_failed = False
                except Exception as e:  # noqa: BLE001
                    self._sync_failed = True               # (then not every 30 seconds)
                    logger.info("auto stats sync skipped: %s", e)
                finally:
                    self._stats_syncing = False
            self._sync_thread = threading.Thread(target=work, daemon=True)
            self._sync_thread.start()
        self._schedule_stats_sync()

    def _stats_hover(self, e):
        """What the graph says at the mouse: the nearest point, or the bar's day."""
        c = self.stats_canvas
        c.delete("hover")
        row = next((r for r in self._kind_rows if r[0] <= e.y < r[1] and r[2] <= e.x <= r[3]), None)
        if row:                                          # Where from: what's behind a bar
            k = row[4]
            return self._stats_note(e.x, e.y, f"{k['kind']}: {k['trades']} trade{'s' if k['trades'] != 1 else ''}, "
                                              f"{k['plat'] / k['trades']:,.0f}p each\nMost: {k['top'][0]}, {k['top'][1]:,}p",
                                    0, c.winfo_height(), c.winfo_width())
        if not self._stats_pts:
            return
        i = min(range(len(self._stats_pts)), key=lambda k: abs(self._stats_pts[k][0] - e.x))
        x, y, t, v, less = self._stats_pts[i]
        p = PALETTES[current_mode()]
        y0, y1, x0, x1, hours = self._stats_geom
        c.create_line(x, y0, x, y1, fill=p["muted"], dash=(3, 3), tags="hover")
        kind, bars = self._stat_choice()[2], self._stat_bars()
        if not bars:
            c.create_oval(x - 5, y - 5, x + 5, y + 5, outline=p["accent"], width=2, tags="hover")
            text = f"{self._when(t)}\n{v:,}"
            if i > 0 and v != self._stats_pts[i - 1][3]:
                text += f"  ({v - self._stats_pts[i - 1][3]:+,})".replace("-", "−")
        else:
            end = self._stat_views[self.v_stat.get()]["bars"][i][1]
            if hours:
                text = self._when(t) + time.strftime("–%H:%M", time.localtime(end))
            else:
                last = day_text(end - 1, "%b %d")
                text = day_text(t, "%b %d") + ("" if end - t <= core.STAT_DAY else f" – {last}")
            if kind == "count":
                text += f"\n{v:,} " + ("relics opened" if self._stat_choice()[0] == "relicOpened" else "trades")
            else:
                text += f"\nGained {v:,}\nUsed {less:,}\nNet {f'{v - less:+,}' if v != less else 0}".replace("-", "−")
        self._stats_note(x, y, text, y0, y1, x0 + x1)

    def _stats_note(self, x, y, text, y0, y1, wide):
        """A note beside (x, y) on the graph."""
        c, p = self.stats_canvas, PALETTES[current_mode()]
        anchor = "w" if x < wide / 2 else "e"
        tx = x + 12 if anchor == "w" else x - 12
        tall = 9 * (text.count("\n") + 1)
        item = c.create_text(tx, min(max(y0 + tall, y - 22), max(y0 + tall, y1 - tall)), text=text, anchor=anchor, fill=p["fg"],
                             font=ui_font(9), tags="hover")
        bbox = c.bbox(item)
        if bbox:
            c.create_rectangle(bbox[0] - 6, bbox[1] - 4, bbox[2] + 6, bbox[3] + 4, fill=p["tip_bg"],
                               outline=p["border"], tags="hover")
            c.tag_raise(item)

    def _build_status(self):
        f = self.status_bar = ttk.Frame(self.main, padding=(12, 6))
        # packed before the pages so it keeps its space: otherwise a short window squeezes it (and the
        # progress bar) out of sight and there's no sign a search is running
        f.pack(fill="x", side="bottom", before=self.nb)
        # the right-hand bits are packed before the message, so a long message is what gets cut off
        ver = ttk.Label(f, text=f"v{core.__version__}", style="Help.TLabel", cursor="hand2")
        ver.pack(side="right")
        ver.bind("<Button-1>", lambda e: show_patch_notes(ver))
        Tooltip(ver, "Patch notes")
        logl = ttk.Label(f, text="Open log", style="Help.TLabel", cursor="hand2")
        logl.pack(side="right", padx=8)
        logl.bind("<Button-1>", lambda e: self._open_log())
        Tooltip(logl, "Opens Reliquary.log. Send this file if something goes wrong.")
        exp = ttk.Label(f, text="Export CSV", style="Help.TLabel", cursor="hand2")
        exp.pack(side="right", padx=(8, 0))
        exp.bind("<Button-1>", lambda e: self.export())
        Tooltip(exp, "Saves this list as a CSV file (opens in Excel / Google Sheets).")
        self.lbl_platform = ttk.Label(f, style="Muted.TLabel")
        self.lbl_platform.pack(side="right", padx=8)
        self.refresh_platform_label()
        self.lbl_update = ttk.Label(f, text="", style="Help.TLabel", cursor="hand2")
        self.lbl_update.pack(side="right", padx=8)
        self.pb = ttk.Progressbar(f, mode="determinate", length=180)   # shown while something runs
        self.lbl_status = ttk.Label(f, textvariable=self.v_status)
        self.lbl_status.pack(side="left")

    def _open_log(self):
        path = core.LOG_FILE
        if not os.path.exists(path):
            messagebox.showinfo("Log", "No log yet. It shows up once the app does something.")
            return
        try:
            if sys.platform == "win32":
                os.startfile(path)  # noqa: S606 - opens in the user's text editor
            else:
                webbrowser.open("file://" + path)
        except OSError as e:
            messagebox.showinfo("Log", f"The log is here:\n{path}\n\n({e})")

    def _download_update(self, info):
        def work():
            try:
                path = core.download_update(info, progress=lambda d, t: self.q.put(("update_progress", d, t)))
                self.q.put(("update_ready", path))
            except Exception as e:  # noqa: BLE001
                logger.exception("update download failed")
                self.q.put(("update_failed", str(e)))
        threading.Thread(target=work, daemon=True).start()

    def _install_update(self, path):
        try:
            core.install_update(path)
        except OSError as e:
            logger.exception("update install failed")
            if self.update_dlg is not None:
                self.update_dlg.failed(f"couldn't replace Reliquary.exe ({e})")
            return
        self._on_close()                             # the new version is starting

    def _check_updates(self):
        def work():
            found = core.check_for_update()
            if found:
                self.q.put(("update", found))
            elif found is False:
                self.q.put(("no_update_check",))
        threading.Thread(target=work, daemon=True).start()

    def _tab(self):
        return self.nb.index(self.nb.select())

    def _parts_tab_active(self):
        return self._tab() == TAB_PARTS

    def _mine_tab_active(self):
        return self._tab() == TAB_MINE

    def _lookup_tab_active(self):
        return self._tab() == TAB_LOOKUP

    def _history_tab_active(self):
        """History is a window (Relics > History…): True while it's open."""
        return self.history is not None

    def _stats_tab_active(self):
        return self._tab() == TAB_STATS

    def _trades_tab_active(self):
        return self._tab() == TAB_TRADES

    def _chat_tab_active(self):
        return self._tab() == TAB_CHAT

    def _runs_tab_active(self):
        return self._tab() == TAB_RUNS

    def _inv_tab_active(self):
        return self._tab() == TAB_INV

    def _tab_changed(self):
        """A page was opened: its name and buttons at the top, its list from what's known now."""
        here = self._where()
        if here != self._shown and not self._busy():
            self.v_status.set("")                        # the last page's message says nothing about this one
        self._shown = here
        self._update_head()
        for tab, label in self._notes.items():
            if tab == here[0]:
                label.pack(side="left", padx=(14, 0), pady=(5, 0))
            else:
                label.pack_forget()
        if self._inv_tab_active():
            self._fill_inv()
        if self._history_tab_active():
            self._fill_history()
        if self._parts_tab_active():
            self._show_saved_parts()
        if self._stats_tab_active():
            self._draw_stats()
            self._maybe_refresh_stats()
        if self._trades_tab_active():
            self._fill_trades()
            self._maybe_refresh_stats()
        if self._chat_tab_active():
            self._fill_chat()
        self._show_view_page()
        if self._lookup_tab_active():
            self._lookup_typed()
            self.lookup_entry.focus_set()

    def _show_view_page(self):
        """Insights, Planner or Listings, when that's on screen: from what's saved now."""
        page = {TAB_INSIGHTS: self.insights, TAB_PLANNER: self.planner, TAB_LISTINGS: self.listings}.get(self._tab())
        if page:
            page.show()

    def _threshold_typed(self):
        if self._thr_job:
            self.after_cancel(self._thr_job)
        self._thr_job = self.after(300, self._threshold_changed)     # once you've stopped typing

    def _threshold_changed(self):
        """Worth at least: both lists follow it straight away, from saved prices."""
        try:
            n = int(self.v_threshold.get())
        except (tk.TclError, ValueError):                # half-typed
            return
        self.cfg["threshold"] = n
        if self.last_params:                             # (a copy: a check that's running has the old one)
            self.last_params = {**self.last_params, "threshold": n}
        self._refresh_inventory()
        if self._busy() and self._worker_kind == "parts":
            self._take_parts(self.rows, self.rows_below)
            self._fill_parts()
        else:
            self._show_saved_parts()
        if self._page() == "Prime Parts" and self._inv_tab_active():
            self._fill_inv()

    def _take_parts(self, rows, below):
        """Prime Parts' rows, split by the minimum as it is now: it can change while a check runs."""
        price = lambda r: r.get("steady") or 0
        every = sorted(rows + below, key=price, reverse=True)
        self.rows = [r for r in every if price(r) >= self.cfg["threshold"]]
        self.rows_below = [r for r in every if price(r) < self.cfg["threshold"]]

    def _take_relics(self, rows):
        """The same for relic rows."""
        for r in rows:
            r["qualifies"] = r["price"] is not None and r["price"] >= self.cfg["threshold"]
        return rows

    # ---------- inventory ----------

    def _inventory_rows(self, totals):
        """Relics > Mine rows for `totals` from saved prices (instant, no requests)."""
        d = self._data
        if d:
            return core.relic_report(totals, d["contents"], d["catalogue"], d["platform"], self.cfg["by"],
                                     self.cfg["threshold"])
        # item list not loaded yet: show what we own, prices fill in once it is
        return [dict(relic=r, qty=q, known=True, best=None, price=None, rarity="", thin=False, ev_intact=None,
                     ev_radiant=None, ev_thin=False, vaulted=None, qualifies=False, parts=[])
                for r, q in sorted(totals.items(), key=lambda kv: core.relic_sort_key(kv[0]))]

    def _show_sync_age(self):
        """Under Sync AlecaFrame: how old your relic list is."""
        if not self._synced:
            self.lbl_inv.config(text="Not synced yet")
            return
        ts, source, _kinds, _n = self._synced
        what = "Synced" if "AlecaFrame" in (source or "AlecaFrame") else source      # 'File import'
        self.lbl_inv.config(text=f"{what} {ago(round((time.time() - ts) / 60))}")

    def _refresh_inventory(self):
        """Redraw your relics from the current list and saved prices."""
        totals, self._inv_detail, ts, source = core.current_inventory()
        self.mine_rows = self._inventory_rows(totals) if totals else []
        self._synced = (ts, source, len(totals), sum(totals.values())) if ts else None
        self._show_sync_age()
        self._fill_mine()
        if "runs" in self.__dict__:                      # Relic Runs plans from the same relics
            self._fill_runs()

    def _import_list(self):
        path = filedialog.askopenfilename(filetypes=[("Text / CSV", "*.txt *.csv"), ("All files", "*.*")])
        if not path:
            return
        with open(path, encoding="utf-8", errors="replace") as f:
            owned = core.parse_relic_list(f.read())
        if not owned:
            messagebox.showwarning("Relic list", "Couldn't find any relics in that file. They should look like 'Axi A1' or 'Lith G1 x3'.")
            return
        if not messagebox.askyesno("Relic list", f"Found {len(owned)} different relics ({sum(owned.values())} total).\n\n"
                                                 "Replace your relic list with these?"):
            return
        core.save_inventory_text("\n".join(f"{k} x{v}" for k, v in sorted(owned.items())) + "\n")
        entry = self._record_history(owned, None, "File import", note_later=False)
        self._refresh_inventory()
        self.v_status.set(f"Loaded {len(owned)} different relics{self._history_note(entry)}.")

    # ----- sharing / comparing relic lists with friends

    def _share_relics(self):
        totals, detail = core.current_inventory()[:2]
        if not totals:
            return messagebox.showinfo("Share my relics", "No relics yet. Press Sync AlecaFrame first.")
        who = core.load_settings().get("wfm_user", "").strip()
        path = filedialog.asksaveasfilename(defaultextension=".txt", filetypes=[("Text", "*.txt")],
                                            initialfile=f"{who + ' ' if who else ''}relics.txt".capitalize())
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write(core.share_relics_text(totals, detail, who))
        self.v_status.set(f"Saved {len(totals)} different relics to {os.path.basename(path)}. Send it to your friend, they can open it with  Compare "
                          "with a friend…")

    def _compare_relics(self):
        if self._busy():
            return
        if not core.current_inventory()[0]:
            return messagebox.showinfo("Compare", "Get your own relics first, press Sync AlecaFrame.")
        path = filedialog.askopenfilename(title="Your friend's relic list",
                                          filetypes=[("Text / CSV", "*.txt *.csv"), ("All files", "*.*")])
        if not path:
            return
        with open(path, encoding="utf-8", errors="replace") as f:
            who, theirs, their_refs = core.parse_shared_relics(f.read())
        if not theirs:
            return messagebox.showwarning("Compare", "No relics found in that file.")
        who = who or os.path.splitext(os.path.basename(path))[0]
        self._begin()
        self.worker = threading.Thread(target=self._run_compare, args=(who, theirs, their_refs), daemon=True)
        self.worker.start()

    def _run_compare(self, who, theirs, their_refs):
        try:
            catalogue, _, contents = self._game_data(self.cfg["platform"], lambda m: self.q.put(("status", m)))
            mine, mine_refs = core.current_inventory()[:2]
            both = {r: max(mine.get(r, 0), theirs.get(r, 0)) for r in set(mine) | set(theirs)}
            report = core.relic_report(both, contents, catalogue, self.cfg["platform"], self.cfg["by"], 0)
            self.q.put(("compare_done", core.compare_relics(mine, mine_refs, theirs, their_refs, report), who))
        except Exception as e:  # noqa: BLE001
            logger.exception("compare failed")
            self.q.put(("error", str(e)))

    def _show_compare(self, rows, who):
        win = self.compare_win = tk.Toplevel(self)
        win.title(f"Relics: you and {who}")
        win.geometry("1060x620")
        style_plain(win, PALETTES[current_mode()])
        bar = ttk.Frame(win, padding=(10, 8, 10, 4))
        bar.pack(fill="x")
        self.cmp_rows = rows
        self.v_cmp_both = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar, text="Only relics we both have", variable=self.v_cmp_both,
                        command=self._fill_compare).pack(side="left")
        self.lbl_cmp = ttk.Label(bar, text="", style="Muted.TLabel")
        self.lbl_cmp.pack(side="left", padx=12)
        body = ttk.Frame(win, padding=(10, 0, 10, 10))
        body.pack(fill="both", expand=True)
        self.cmp_tree = self._tree(body, COMPARE_COLS)
        self.cmp_tree.heading("them", text=who)
        self._cmp_who = who
        self._fill_compare()
        show_window(win)

    def _fill_compare(self):
        t, rows = self.cmp_tree, self.cmp_rows
        t.delete(*t.get_children())
        shown = [r for r in rows if r["both"] or not self.v_cmp_both.get()]
        held = lambda qty, refs: (self._have_text(refs) if refs else str(qty)) if qty else ""
        for i, r in enumerate(shown):
            t.insert("", "end", iid=f"c{i}", values=(
                r["relic"], held(r["me"], r["me_refs"]), held(r["them"], r["them_refs"]), r["best"] or "",
                star(r["price"], False), r["rarity"], star(r["ev"], False), star(r["ev_rad"], False),
                vaulted_text(r["vaulted"])))
        n_both = sum(r["both"] for r in rows)
        self.lbl_cmp.config(text=f"You both have {n_both} of the same relics  ·  you {sum(r['me'] > 0 for r in rows)}, {self._cmp_who} "
                                 f"{sum(r['them'] > 0 for r in rows)}  ·  using saved prices")

    def _token(self):
        tok = core.load_settings().get("aleca_token", "").strip()
        if not tok:
            messagebox.showinfo("AlecaFrame", "Reliquary gets your relics and stats from AlecaFrame. You only set it up once:\n\n"
                                              "1. In AlecaFrame: Stats tab → Create Public Link\n2. Tick 'relics', then Generate token\n3. Paste "
                                              "the public token in Settings (opens next) and press Save.\n\n"
                                              "No AlecaFrame? On Relics, More > 'Load a relic list from a file…' loads a list instead (one relic "
                                              "per line, e.g. Axi A1 x3).")
            SettingsDialog(self)
        return tok

    def _aleca_now(self):
        """Sync AlecaFrame: what you own, and with a token your trades and stats. The token isn't needed when
        its saved inventory is read from this PC."""
        if self._busy():
            return
        tok = core.load_settings().get("aleca_token", "").strip()
        if not tok and not self.cfg.get("aleca_dat"):
            tok = self._token()                      # says how to set it up, and opens Settings
            if not tok:
                return
        self._begin()
        self.worker = threading.Thread(target=self._run_aleca_only, args=(tok,), daemon=True)
        self.worker.start()

    def _run_aleca_only(self, tok):
        try:
            totals, detail, source, when = self._aleca_relics(tok, log=lambda m: self.q.put(("status", m)))
            core.save_inventory_text(core.owned_to_text(totals, detail))  # also used by the command line
            entry = self._record_history(totals, detail, source, note_later=False, now=when)
            self.q.put(("inventory",))
            if tok:
                self._sync_stats(tok)
            self.q.put(("status", f"Got {sum(totals.values()):,} relics ({len(totals)} different) from AlecaFrame{self._history_note(entry)}."))
            self.q.put(("idle",))
        except Exception as e:  # noqa: BLE001
            logger.exception("AlecaFrame import failed")
            self.q.put(("error", str(e)))

    # ---------- AlecaFrame's saved inventory (lastData.dat) ----------

    def _watch_aleca_dat(self):
        """Every DAT_CHECK_MS while open, if turned on in Settings: read lastData.dat when AlecaFrame changed it."""
        self.check_aleca_dat()
        self._show_sync_age()
        self.after(DAT_CHECK_MS, self._watch_aleca_dat)

    def check_aleca_dat(self, force=False):
        if not self.cfg.get("aleca_dat") or self._dat_busy:
            return
        try:
            mtime = os.path.getmtime(core.ALECA_DAT_FILE)
        except OSError:
            mtime = None
        if not force and (mtime is None or mtime == self._dat_mtime):
            return                                    # (no file: said once, when turned on)
        self._dat_busy = True
        threading.Thread(target=self._read_aleca_dat, args=(None if force else self._dat_mtime,), daemon=True).start()

    def _read_aleca_dat(self, last_mtime):
        try:
            catalogue = self._game_data(self.cfg["platform"], log=lambda m: None)[0]
            got = core.import_aleca_dat(catalogue, last_mtime=last_mtime)
            if got:
                self._dat_mtime = got["mtime"]
                core.save_inventory_text(core.owned_to_text(got["totals"], got["detail"]))
                entry = self._record_history(got["totals"], got["detail"], "AlecaFrame file", note_later=False,
                                             now=got["synced"])
                self.q.put(("inventory",))
                self.q.put(("dat_read", got, entry, True))
            self._dat_error = None
        except Exception as e:  # noqa: BLE001 - say it once, keep the last list
            text = str(e) if not isinstance(e, FileNotFoundError) else "Can't find lastData.dat. Do you have AlecaFrame installed?"
            if text != self._dat_error:
                logger.warning("lastData.dat not read: %s", e)
                self.q.put(("status", f"Couldn't read AlecaFrame's saved inventory: {text}"))
            self._dat_error = text
        finally:
            self._dat_busy = False

    # ---------- trades from Warframe's own log (EE.log) ----------

    def _watch_game_log(self):
        """Every LOG_CHECK_MS while open: are there new trades in the game's log?"""
        self.check_game_log()
        self.after(LOG_CHECK_MS, self._watch_game_log)

    def check_game_log(self):
        if self.cfg.get("log_trades") and self._data and not self._log_busy:      # (it takes the item list to know the names)
            self._log_busy = True
            threading.Thread(target=self._read_game_log, daemon=True).start()

    def _read_game_log(self):
        log = self._game_log
        try:
            unread, catalogue = log.unread, self._data["catalogue"]
            new = core.save_log_trades([core.log_trade(t, catalogue) for t in log.read()])
            if log.unread > unread:
                self._log_trouble("Couldn't read a trade in Warframe's log.")
            if new:
                logger.info("Warframe's log: %d new trades", len(new))
                self.q.put(("stats", core.load_stats()))
                plat = sum(t["plat_in"] - t["plat_out"] for t in new)
                self.q.put(("status", f"Read {len(new)} trade{'s' * (len(new) > 1)} from Warframe's log ({plat:+,}p)."))
        except FileNotFoundError:                        # the game isn't on this PC, or is just starting
            pass
        except Exception as e:  # noqa: BLE001 - AlecaFrame still has them
            self._log_trouble("Couldn't read Warframe's log.", e)
        finally:
            self._log_busy = False

    def _log_trouble(self, text, why=""):
        """Trades can't be read from the game's log. Said once; the ones AlecaFrame has still count."""
        if not self._log_missed:
            self._log_missed = True
            logger.warning("%s %s", text, why)
            self.q.put(("status", text + " Trades still come from AlecaFrame if you use it."))

    def _check_log_missed(self):
        """New stats from AlecaFrame: does the game's log have the same trades?"""
        if self.cfg.get("log_trades") and not self._log_missed and not self._log_busy and core.log_missed(self._game_log):
            self._log_trouble("Warframe's log doesn't show a trade that AlecaFrame has.")

    def _aleca_relics(self, token, log):
        """Your relics for a refresh: from lastData.dat when that's turned on and readable (it has more, and
        the two never fight in History), else AlecaFrame's public API. -> (totals, detail, source, when or None)."""
        if self.cfg.get("aleca_dat"):
            try:
                got = core.import_aleca_dat(self._game_data(self.cfg["platform"], log)[0])
                self._dat_mtime = got["mtime"]
                self.q.put(("dat_read", got, None, False))      # (the refresh reports it)
                return got["totals"], got["detail"], "AlecaFrame file", got["synced"]
            except Exception as e:  # noqa: BLE001
                if not token:                        # nothing else to try
                    raise RuntimeError(f"Couldn't read AlecaFrame's saved inventory: {e}") from e
                logger.warning("lastData.dat not read, using AlecaFrame's API: %s", e)
        totals, detail = core.fetch_aleca_relics(token, log=log)
        return totals, detail, "AlecaFrame", None

    def _on_close(self):
        try:
            if self.trade_watch is not None:
                self.stop_trade_watch()
            self._remember_size()
            self.save_cfg()
            if self._autopost_live:
                core.clear_autopost_owner()  # the auto-post script notices and closes too
        finally:
            self.destroy()

    # ---------- Trade Watch ----------

    def _build_watch_tab(self):
        """Its page: Trade Watch itself while it's on (TradeWatch.show_in), or else what it's for or where it is."""
        page = self.watch_page = ttk.Frame(self.nb, padding=(0, 6, 0, 8))
        self.nb.add(page, text="Trade Watch")
        off = self.watch_off = ttk.Frame(page)
        self.lbl_watch_off = ttk.Label(off, text="", justify="left", wraplength=560)
        self.lbl_watch_off.pack(anchor="w")
        self.b_watch_front = ttk.Button(off, text="Bring it to the front", command=self._watch_front)
        # on the page, this window is the one that may cover what's read, and the one the mouse moves in
        tell = lambda e, what: self.trade_watch and not self.trade_watch.own and what(self.trade_watch)
        self.bind("<Configure>", lambda e: e.widget is self and tell(e, lambda tw: tw._show_in_shots()), add="+")
        self.bind("<Motion>", lambda e: tell(e, lambda tw: tw._mouse_moved(e)), add="+")
        self._show_watch()

    def _show_watch(self):
        """Trade Watch went on or off, or in or out of its page: the sidebar, the button at the top and the page say so."""
        tw = self.trade_watch
        self.b_watch.config(text="Trade Watch · on" if tw else "Trade Watch")
        if self.nb.select() and self._tab() == TAB_WATCH:
            self.b_watch.config(style="NavOpen.TButton")
        else:
            self.b_watch.config(style="NavLive.TButton" if tw else "Nav.TButton")
        self.b_watch_run.config(text="Stop" if tw else "Start", style="TButton" if tw else "Accent.TButton")
        self.b_watch_front.pack_forget()
        if tw and not tw.own:
            self.watch_off.pack_forget()
            return
        self.lbl_watch_off.config(text=WATCH_OWN if tw else WATCH_OFF)
        if tw:
            self.b_watch_front.pack(anchor="w", pady=(10, 0))
        self.watch_off.pack(fill="x", padx=4, pady=(12, 0))

    def _watch_own(self):
        """The tick 'In its own window': also remembered when Trade Watch is off."""
        self.cfg["watch_own"] = bool(self.v_watch_own.get())
        self.save_cfg()
        if self.trade_watch is not None:
            self.trade_watch.show_in(self.cfg["watch_own"])
            self._show_watch()

    def watch_to_page(self):
        """Trade Watch's window: back to the page."""
        self.v_watch_own.set(False)
        self._watch_own()
        self.go("Trade Watch")
        self.deiconify()
        self.lift()
        self.focus_force()

    def _watch_front(self):
        """Trade Watch in its own window may be behind something."""
        tw = self.trade_watch
        if tw is not None and tw.own:
            tw.deiconify()
            tw.lift()
            tw.focus_force()

    def toggle_trade_watch(self):
        """Start or Stop, on its page."""
        if sys.platform != "win32" and self.trade_watch is None:
            messagebox.showinfo("Trade Watch", "Trade Watch only works on Windows, it uses Windows' text recognition to read the screen.")
            return
        if self.trade_watch is not None:
            self.stop_trade_watch()
        else:
            self.start_trade_watch()                        # (the first time it asks where to look: TradeWatch.where)

    def start_trade_watch(self):
        if self.trade_watch is None:
            self.trade_watch = TradeWatch(self)
            self._show_watch()
            self._sync_for_buyers()

    def stop_trade_watch(self):
        tw, self.trade_watch = self.trade_watch, None
        if tw is not None:
            tw.close()
        self._show_watch()

    def out_of_the_way(self):
        """Hide Reliquary and Trade Watch, so you can drag a box over the game -> what brings them back."""
        self.iconify()
        if self.trade_watch is not None:
            if self.trade_watch.own:
                self.trade_watch.withdraw()
            self.trade_watch.hide_tags()

        def back():
            self.deiconify()
            if self.trade_watch is not None and self.trade_watch.own:
                self.trade_watch.deiconify()
        return back

    def pick_watch_area(self, what):
        """Hide Reliquary, let the user drag a box over the game, remember it. what: a key of WATCH_AREAS."""
        key, back = WATCH_AREAS[what], self.out_of_the_way()

        def done(area):
            back()
            tw = self.trade_watch
            if area:
                self.cfg[key] = list(area)
                self.save_cfg()
                name = {"chat": "chat", "trade": "the trade window"}[what]
                self.v_status.set(f"Trade Watch reads a {area[2]}×{area[3]} area at ({area[0]}, {area[1]}) for {name}.")
            if tw is not None:
                tw.area_picked(what)
        self.after(300, lambda: AreaPicker(self, done, **({"chat": True} if what == "chat" else {})))   # give the window time to get out of the way

    # ---------- worker ----------

    def start(self, force_live=False, typed=False):
        """Check prices, of every page. typed: by itself, after typing on Relics, All or pasting in Relic Runs: only those."""
        if self._busy():
            return
        try:
            threshold = int(self.v_threshold.get())
        except (tk.TclError, ValueError):
            messagebox.showerror("Min price", "The min price needs to be a whole number.")
            return
        self.save_cfg()
        work = lambda run, *args: threading.Thread(target=run if typed else self._check_all, args=args if typed else (run, *args), daemon=True)
        c = self.cfg
        params = dict(threshold=threshold, by=c["by"], platform=c["platform"], include_sets=c["include_sets"],
                      full=False, week_margin=c["week_margin"], month_margin=c["month_margin"],
                      reuse_min=c["reuse_min"])
        if self._page() == "Trade Watch":            # (prices what it finds by itself)
            return
        if self._stats_tab_active():
            self._refresh_stats()
            return
        if self._trades_tab_active():
            self._price_trades()
            return
        if self._chat_tab_active():
            self._chat_check_prices()
            return
        if self._inv_tab_active():
            self._inv_check_prices()
            return
        if self._page() in (*VIEW_PAGES, "Listings"):
            self._begin()
            self.worker = threading.Thread(target=self._check_all, args=(self._run_listings,) if self._page() == "Listings" else (), daemon=True)
            self.worker.start()
            return
        if self._runs_tab_active():
            if not self._has_run_lines and not self._prime_list:      # nothing pasted: only the prices
                self._begin()
                self.worker = threading.Thread(target=self._check_all, daemon=True)
                self.worker.start()
                return
            self._begin()
            self._worker_kind = "runs"
            self.last_params = params
            self.worker = work(self._run_runs, params, force_live, typed)
            self.worker.start()
            return
        query = self.v_lookup.get().strip() if self._lookup_tab_active() else ""
        if query:
            self._begin()
            self._worker_kind, self._last_lookup_query = "lookup", query
            self.last_params = params
            self.worker = work(self._run_lookup, params, query, force_live, typed)
            self.worker.start()
            return
        owned, token, every = None, None, self._lookup_tab_active()
        if self._mine_tab_active() or every:         # Relics: the parts in the relics you own, or in all of them
            params["include_sets"] = False
            owned = core.current_inventory()[0]
            if not every and c["aleca_auto"]:         # sync first (its token isn't needed with its saved inventory)
                token = core.load_settings().get("aleca_token", "").strip() if c["aleca_dat"] else self._token()
                if not token and not c["aleca_dat"]:
                    return
                owned = {}
            elif not every and not owned:
                messagebox.showinfo("Relics", "No relics yet. Press Sync AlecaFrame first (no AlecaFrame? More > Load a relic list from a file…).")
                return
        self._begin()
        self._worker_kind = "relics" if owned is not None else "parts"
        self.last_params = params
        self.worker = work(self._run, params, owned, token, every)
        self.worker.start()

    def _begin(self):
        self.stop_evt.clear()
        self._worker_kind, self._long_ok, self._all_note = None, False, ""
        self._checked = self._page()                 # what the check is for: you may go to another page meanwhile
        self.b_search.config(state="disabled")
        self.b_sync.config(state="disabled")
        self._show_stop()
        self.pb.config(value=0, maximum=1)
        self.pb.pack(side="left", padx=(0, 8), before=self.lbl_status)

    def _show_stop(self):
        self.b_stop.config(state="normal")
        self.b_stop.pack(side="right", padx=(0, 6))

    def stop(self):
        """Stop the running check. Rivens have their own: that one when you're on Rivens or nothing else is running."""
        rivens = self._rivens_busy() and (not self._busy() or self._page() == "Rivens")
        (self.riven_stop if rivens else self.stop_evt).set()
        if self.long_dlg is not None:                # it was still asking whether to start
            self.long_dlg.close()
        self.v_status.set("Stopping...")

    def _check_text(self, done, total, saved=False):
        """'Mods: checking 20 of 34', for the status line. saved: the page shows saved prices meanwhile."""
        return f"{self._checked}: {'showing saved prices, ' if saved or self._showing_saved else ''}checking {done:,} of {total:,}"

    def _ask_first(self, title, text, choices, stop=None):
        """For the working thread: asks in a window, waits, and returns which of `choices` was picked. Raises
        core.Stopped for Not now or Stop (`stop`: the check's own event, if it isn't stop_evt)."""
        stop = stop or self.stop_evt
        ask = {"title": title, "text": text, "choices": choices, "picked": None, "done": threading.Event(), "stop": stop}
        self.q.put(("ask_long", ask))
        while not ask["done"].wait(0.1):
            if stop.is_set():
                break
        if ask["picked"] is None:
            self.q.put(("all_checked", "", False))       # ("only this page is checked" isn't true any more)
            raise core.Stopped("Didn't check. The list still shows the saved prices.")
        self._long_ok = self._long_ok or stop is self.stop_evt
        return ask["picked"]

    def _ask_if_long(self, count, each=None):
        """For the working thread, before `count` prices of `each` seconds are checked: asks when that takes over
        core.LONG_CHECK seconds. Once per press of Check prices, however many steps it has."""
        secs = count * (core.DELAY if each is None else each)
        if secs > core.LONG_CHECK and not self._long_ok:
            self._ask_first(f"This takes {how_long(secs)}", f"{count:,} prices to check on warframe.market.",
                            [f"Check {count:,} prices"])

    @staticmethod
    def _skip_if_long(count):
        """_ask_if_long for a check that starts by itself, after typing or pasting: no window then, just say so."""
        if count * core.DELAY > core.LONG_CHECK:
            raise core.Stopped(f"Showing saved prices. Press {CHECK} for today's: {count:,} to check, "
                               f"{how_long(count * core.DELAY)}.")

    def _pick_prices(self, todo, cache):
        """For the working thread: which of `todo` to check on Mods, Sets and the like -> (those, a line about the
        ones left out). All of them when that's quick, else the ones worth your minimum. Asks when that's long too,
        or when nothing else is left or the rest got old."""
        if core.live_checks(todo, self.cfg["platform"], self.stop_evt) * core.DELAY <= core.LONG_CHECK:
            return todo, ""                              # (also when they come from the day's file)
        least = self.cfg["threshold"]
        first, rest, oldest = core.split_by_worth(todo, cache, least)
        old = ago(int(oldest / 60))
        if not first or not rest or len(first) * core.DELAY > core.LONG_CHECK or oldest > REST_MAX_AGE:
            took = lambda items: f"{len(items):,} ({how_long(len(items) * core.DELAY)})"
            both = bool(first and rest)
            text = (f"{len(first):,} of them are worth {least}p or more, or don't have a price yet. The other {len(rest):,} are worth less, their "
                    f"oldest price is from {old}." if both else
                    f"They're all worth less than {least}p. The oldest price is from {old}." if rest else "")
            picked = self._ask_first(f"Checking all {len(todo):,} prices takes {how_long(len(todo) * core.DELAY)}", text,
                                     ([f"Check {took(first)}"] if both else []) + [f"Check all {took(todo)}"])
            if not both or picked == 1:
                return todo, ""
        return first, f" {len(rest):,} under {least}p kept their saved price: press {CHECK} again for those."

    def _game_data(self, platform, log):
        """
        Item list + drop tables, kept in memory for DATA_MAX_AGE so back-to-back searches don't
        re-download and re-parse several MB each time. Called from background threads (a search, or the
        quiet preload at startup), so it's locked: the second caller just waits and reuses the result.
        """
        with self._data_lock:
            d = self._data
            if d and d["platform"] == platform and time.time() - d["ts"] < DATA_MAX_AGE:
                return d["catalogue"], d["relic_data"], d["contents"]
            log("Loading item list...")
            catalogue = core.fetch_catalogue(platform)
            relic_data = core.load_relic_data(log=log)
            contents = core.relic_contents(relic_data)
            self._data = dict(platform=platform, ts=time.time(), catalogue=catalogue,
                              relic_data=relic_data, contents=contents)
            return catalogue, relic_data, contents

    def _preload(self):
        """Load the item list + drop tables quietly at startup (no price checks), so the first search is
        quicker and History can show values straight away. Failures are fine - a search will retry.
        One at a time: a call while one is running returns straight away."""
        if not self._preload_lock.acquire(blocking=False):
            return
        try:
            self._game_data(self.cfg["platform"], log=lambda m: None)
            self.q.put(("data_ready",))
            self._get_effects()
        except Exception as e:  # noqa: BLE001
            logger.info("preload skipped: %s", e)
        finally:
            self._preload_lock.release()

    def preload_in_background(self):
        if not self._preload_lock.locked():
            threading.Thread(target=self._preload, daemon=True).start()

    def _run_lookup(self, params, query, force_live=False, typed=False):
        log = lambda m: self.q.put(("status", m))
        try:
            catalogue, _, contents = self._game_data(params["platform"], log)
            names = core.find_relics(query, contents)
            if not names:
                self.q.put(("lookup_done", [], query, False))
                return
            # searched by part / frame name ("chroma")? remember which part matched, for the Matches column
            # (a relic-code search like "c6" has no 3+ letter words, so this comes back empty)
            self._lookup_matches = core.relic_item_matches(query, {n: contents[n] for n in names})
            # saved prices show instantly; anything older than the lookup window (default 2 h) is then
            # refreshed live and the table updates as each price arrives
            reuse = 0 if force_live else max(params["reuse_min"], self.cfg["lookup_hours"] * 60)
            t0 = time.time()

            def update(rows, done, total):
                self.q.put(("lookup_update", rows, query, done, total))
                if total:
                    self.q.put(("progress", done, total, t0))

            rows = core.lookup_relics(names, contents, catalogue, params["platform"], params["by"], reuse,
                                      owned=core.current_inventory()[0],
                                      on_update=update, stop=self.stop_evt,
                                      ask=self._skip_if_long if typed else self._ask_if_long)
            self.q.put(("lookup_done", rows, query, force_live))
        except core.Stopped as e:
            self.q.put(("status", str(e) or "Stopped. Some prices here are saved ones (see 'Checked')."))
            self.q.put(("idle",))
        except Exception as e:  # noqa: BLE001
            logger.exception("relic lookup failed")
            self.q.put(("error", str(e)))

    def _run(self, params, owned, token=None, every=False):
        """Check prices on Prime Parts (owned None), on the relics you own, or (every) on all relics.
        token: sync AlecaFrame first ("" = without a token, from its saved inventory)."""
        log = lambda m: self.q.put(("status", m))
        try:
            if token is not None:
                totals, detail, source, when = self._aleca_relics(token, log)
                core.save_inventory_text(core.owned_to_text(totals, detail))
                self._record_history(totals, detail, source, now=when)
                self.q.put(("inventory",))
                if token:
                    self._sync_stats(token)
                owned = totals
            catalogue, relic_data, contents = self._game_data(params["platform"], log)
            t0 = time.time()
            prog = lambda d, t: self.q.put(("progress", d, t, t0))
            if owned is None:
                index = core.build_relic_index(relic_data, catalogue)
                below = []
                preview = lambda rows, low: self.q.put(("parts_preview", rows, low))   # saved prices first
                rows = core.scan(**params, catalogue=catalogue, relic_index=index, log=log,
                                 stop=self.stop_evt, progress=prog, below=below, preview=preview,
                                 ask=self._ask_if_long)
                self.q.put(("done", rows, below))
            else:
                if every:
                    owned = {r: owned.get(r, 0) for r in contents}
                report = lambda: core.relic_report(owned, contents, catalogue, params["platform"],
                                                   params["by"], params["threshold"])
                kind = "all" if every else "mine"
                core.scan(**params, catalogue=catalogue, log=log, stop=self.stop_evt, progress=prog, ask=self._ask_if_long,
                          only_names=core.owned_part_names(owned, contents),
                          preview=lambda *_: self.q.put((f"{kind}_preview", report())))   # saved prices first
                self.q.put((f"{kind}_done", report()))
        except core.Stopped as e:
            logger.info("search stopped by user")
            self.q.put(("stopped", str(e)))
        except Exception as e:  # noqa: BLE001
            logger.exception("search failed")
            self.q.put(("error", str(e)))

    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "status":
                    self.v_status.set(msg[1])
                elif kind.startswith("watch_"):
                    tw = self.trade_watch          # a stopped one's last messages are dropped
                    if tw is not None and msg[-1] is tw:
                        if kind == "watch_read":
                            tw.on_read(msg[1], msg[2])
                        elif kind == "watch_rows":
                            tw.show_rows(msg[2], msg[1])
                        elif kind == "watch_prices":
                            tw.show_prices(msg[1])
                        else:
                            tw.on_error(msg[1])
                elif kind == "update":
                    info = msg[1]
                    self.lbl_update.config(text=f"Version {info['version']} available")
                    self.lbl_update.bind("<Button-1>", lambda e, i=info: UpdateDialog(self, i))
                    if self.cfg.get("skip_version") != info["version"]:
                        UpdateDialog(self, info)
                elif kind == "no_update_check":          # offline, say: a line at the bottom, nothing that pops up
                    self.lbl_update.config(text="Couldn't check for updates")
                    self.lbl_update.bind("<Button-1>", lambda e: webbrowser.open(
                        f"https://github.com/{core.GITHUB_REPO}/releases/latest"))
                elif kind == "update_progress":
                    if self.update_dlg is not None:
                        self.update_dlg.progress(msg[1], msg[2])
                elif kind == "update_ready":
                    self._install_update(msg[1])
                elif kind == "update_failed":
                    if self.update_dlg is not None:
                        self.update_dlg.failed(msg[1])
                elif kind == "market":                   # then(result, problem) of market_work
                    msg[1](*msg[2:])
                elif kind == "riven_picture":
                    msg[1].done(*msg[2:])
                elif kind == "chat_priced":
                    if self._chat_tab_active():
                        self._fill_chat()
                elif kind == "all_checked":
                    self._all_note = msg[1]                  # goes before what the page's own check says (_finish)
                    if msg[2]:
                        self._rater = None                   # the page on screen, from the new prices
                        self._refresh_inventory()
                        self._tab_changed()
                    self.v_status.set(msg[1])
                elif kind == "rivens_next":
                    lead = self._all_note
                    self._finish()
                    self._start_riven_prices(msg[1], lead=lead)
                elif kind == "trades_priced":
                    self._rater = None                       # read the saved prices again
                    if self._trades_tab_active():
                        self._fill_trades()
                elif kind == "trade_parts":
                    relic, row, done, total = msg[1:]
                    if self.v_trade_relic.get() == relic and self.trades.selection():
                        self._show_trade_parts(row)
                    if total:
                        self.v_status.set(f"Prices for {relic}: {done} of {total} updated" if done < total
                                          else f"Prices for {relic} are up to date.")
                    if done == total and self._trades_tab_active():
                        self._fill_trades()          # its Best part / averages may have changed
                elif kind == "stats":
                    traded = msg[1].get("trades") != self._stats.get("trades")
                    self._stats = msg[1]
                    self._trades_to_relics()
                    if traded:
                        self._stock_changed()
                        self._check_log_missed()
                    if self._stats_tab_active():
                        self._draw_stats()
                    if self._trades_tab_active():
                        self._fill_trades()
                    if self._history_tab_active():
                        self._fill_history()          # new trades can change 'What happened'
                elif kind == "compare_done":
                    self._finish()
                    self._show_compare(msg[1], msg[2])
                    self.v_status.set(f"Compared your relics with {msg[2]}'s.")
                elif kind == "inventory":
                    self._refresh_inventory()
                elif kind == "dat_read":
                    got, entry, announce = msg[1:]
                    self._stock_changed()
                    self._stats = {**self._stats, "kuva": core.load_kuva()}
                    self._note_worth()
                    if self._stats_tab_active():
                        self._draw_stats()
                    if announce:
                        self.v_status.set(f"Synced with AlecaFrame: {sum(got['totals'].values()):,} relics, "
                                          f"{sum(got['parts'].values()):,} prime parts{self._history_note(entry)}.")
                elif kind == "hist_parts" and self.history is not None:   # (window closed: nothing to update)
                    relic, row, done, total = msg[1:]
                    if self._history_selected_relic() == relic:
                        self._show_history_parts(row)
                    for iid in self.history.get_children(""):      # update that relic's Best part cells
                        if iid.endswith(":" + relic):
                            self.history.set(iid, "best_price", star(row["price"], row["thin"]))
                    if total:
                        self.v_status.set(f"Prices for {relic}: {done} of {total} updated" if done < total
                                          else f"Prices for {relic} are up to date.")
                elif kind == "art_ready":           # pictures land in bursts: one redraw for the lot
                    if self._art_job is None:
                        self._art_job = self.after(150, self._art_landed)
                elif kind == "card_ready":
                    self.drawn_cards.forget(msg[1])
                    self.roll_pane.draw_top()
                    if self.check_dlg is not None:
                        self.check_dlg.pane.draw_top()
                    if self._look is not None and self._look.row:
                        self._look.place_it()
                elif kind == "history_ready":
                    self._history_busy.discard(msg[1])
                    for pane in self.item_panes.values():
                        if pane.row and pane.row["slug"] == msg[1]:
                            pane.graph.again()
                    self._draw_cards()
                elif kind == "effects_ready":
                    self._effects_landed()
                elif kind == "data_ready":
                    self._art_landed()                    # the picture index came with the item list
                    self._trades_to_relics()
                    self._inv_items = None                # vaulted from the drop tables, now loaded
                    if self._inv_tab_active():
                        self._fill_inv()
                    if self.v_mine_filter.get().strip():  # typed "octavia" before the drop tables loaded
                        self._fill_mine()
                    if self._history_tab_active():
                        self._fill_history()
                    if self._stats_tab_active():
                        self._draw_stats()
                    if self._trades_tab_active():
                        self._fill_trades()
                    if self._chat_tab_active():
                        self._fill_chat()
                    self._show_view_page()
                    if self._parts_tab_active():
                        self._show_saved_parts()
                    if self._lookup_tab_active():
                        self._lookup_typed()
                    self._refresh_inventory()
                elif kind == "history":
                    if msg[2]:
                        self._pending_note = self._history_note(msg[1])  # shown with the next result message
                    if self._history_tab_active():
                        self._fill_history()
                elif kind == "idle":
                    self._rater = None                       # prices may have been checked: read them again
                    self._finish()
                    self._note_worth()
                elif kind == "market_moves":
                    self.insights.got_market(msg[1])
                elif kind == "baro":
                    self.planner.got_baro(msg[1])
                elif kind == "listings_checked":
                    self.v_status.set(msg[1])
                    self._show_view_page()
                elif kind == "riven_read":               # (what was in a picture: CheckRivenDialog)
                    if msg[1] is self.check_dlg:
                        msg[1].read_done(*msg[2:])
                elif kind == "price_changes":            # (another one of them went out: PriceChangeDialog)
                    msg[1].sent(*msg[2:])
                elif kind == "sells":                    # what's good to sell now (_sells)
                    self._sells_ready(msg[1])
                elif kind == "inv_priced":
                    if self._inv_tab_active():
                        self._fill_inv()
                elif kind == "riven_status":             # (another check's progress goes before it)
                    if not self._busy():
                        self.v_status.set(msg[1])
                elif kind == "riven_kinds":
                    self._riven_kinds, self._kinds_busy = msg[1], False
                    if self.check_dlg is not None:
                        self.check_dlg.set_kinds(msg[1])
                elif kind == "riven_sheet":              # the best rolls are in, or not
                    self.roll_pane.busy = False
                    if self.check_dlg is not None:
                        self.check_dlg.pane.busy = False
                        self.check_dlg.check()
                    if self._inv_tab_active() and self._inv_sub() == "Rivens":
                        self._fill_inv()
                    else:
                        self.roll_pane.show(self.roll_pane.riven, core.riven_rolls())
                    if not self._busy():
                        self.v_status.set(msg[1])
                elif kind == "rivens_priced":
                    if self._inv_tab_active() and self._inv_sub() == "Rivens":
                        self._fill_inv()
                    if not self._busy():
                        self.v_status.set(msg[1])
                        self._hide_stop()
                elif kind == "progress":
                    d, t, t0 = msg[1:]
                    self.pb.config(maximum=t, value=d)
                    eta = (time.time() - t0) / d * (t - d) if d else 0
                    left = f"{eta / 60:.0f} min" if eta >= 90 else f"{eta:.0f} s"
                    self.v_status.set(f"{self._check_text(d, t)}  (about {left} left)")
                elif kind == "parts_preview":                    # saved prices while live ones load
                    self._take_parts(msg[1], msg[2])
                    self._showing_saved = True
                    self._fill_parts()
                elif kind == "mine_preview":
                    self.mine_rows = self._take_relics(msg[1])
                    self._showing_saved = True
                    self._fill_mine()
                elif kind in ("all_preview", "all_done"):        # Relics > All with nothing typed
                    if not self.v_lookup.get().strip():
                        self.lookup_rows = sorted(msg[1], key=lambda r: -(r["price"] or 0))
                        self._fill_lookup()
                    self._showing_saved = kind == "all_preview"
                    if kind == "all_done":
                        self.v_status.set("" if self._all_note else "Prices are up to date.")
                        self._finish()
                elif kind == "done":
                    self._take_parts(msg[1], msg[2])
                    p = self.last_params
                    self.v_status.set(f"Found {len(self.rows)} parts worth at least {p['threshold']} plat.")
                    self._fill_parts()
                    self._finish()
                elif kind == "runs_parsed":
                    self._runs, self._game_contents = msg[1], msg[2]
                    self._fill_runs()
                elif kind == "primes":
                    self._primes, self._primes_unknown, self._prime_data = msg[1], msg[2], msg[3]
                    self._fill_primes()
                elif kind in ("runs_update", "runs_done"):
                    self._run_info = {r["relic"]: r for r in msg[1]}
                    if kind == "runs_done":
                        self._run_alts = msg[3]
                    self._fill_runs()
                    if kind == "runs_done":
                        missing = msg[2]
                        self.v_status.set(f"Got prices for {len(self._run_info)} relic(s) in {len(self._runs)} run(s)"
                                          + (f". {missing} relic name(s) aren't in the drop tables" if missing
                                             else "") + "." if self._runs else
                                          f"Found the relics for {len(self._primes)} prime(s).")
                        self._finish()
                    elif msg[3] and msg[2] < msg[3]:
                        self.v_status.set(self._check_text(msg[2] + 1, msg[3], True))
                elif kind == "lookup_update":
                    self.lookup_rows, query, done, total = msg[1], msg[2], msg[3], msg[4]
                    self._fill_lookup()
                    if total and done < total:
                        self.v_status.set(self._check_text(done + 1, total, True))
                elif kind == "lookup_done":
                    self.lookup_rows, query = msg[1], msg[2]
                    live = len(msg) > 3 and msg[3]
                    self._fill_lookup()
                    if not self.lookup_rows:
                        self.v_status.set(f"No relic matches '{query}'.")
                    else:
                        oldest = max((p["age_min"] or 0 for r in self.lookup_rows for p in r["parts"]), default=0)
                        note = ("all prices live" if live or oldest < 1 else
                                f"some prices from {ago(oldest)}, press {CHECK} for live ones")
                        self.v_status.set(f"{len(self.lookup_rows)} relic(s) match '{query}' ({note}).")
                    self._finish()
                elif kind == "mine_done":
                    self.mine_rows = self._take_relics(msg[1])
                    self._inv_detail = core.current_inventory()[1]
                    hits = sum(r["qualifies"] for r in self.mine_rows)
                    self.v_status.set(f"{hits} of your {len(self.mine_rows)} different relics have a part worth at least "
                                      f"{self.last_params['threshold']} plat{self._pending_note}.")
                    self._pending_note = ""
                    self._fill_mine()
                    self._finish()
                elif kind == "ask_long":
                    if not msg[1]["stop"].is_set():
                        self.v_status.set("Waiting for your answer...")
                        self.long_dlg = LongCheckDialog(self, msg[1])
                elif kind == "stopped":
                    self.v_status.set(msg[1] or "Stopped. The prices it got so far are saved, so the next check picks up where it left off.")
                    self._finish()
                elif kind == "error":
                    self.v_status.set("Something went wrong, check the message.")
                    messagebox.showerror("Problem", msg[1])
                    self._finish()
        except queue.Empty:
            pass
        finally:                                         # also after an error, or nothing would be updated any more
            self.after(100, self._poll)

    def _finish(self):
        note, self._all_note = self._all_note, ""
        if note and self.v_status.get() != note:
            self.v_status.set(f"{note} {self.v_status.get()}".strip())
        self._showing_saved = False
        self.b_search.config(state="normal")
        self.b_sync.config(state="normal")
        if not self._rivens_busy():
            self._hide_stop()
        self.pb.config(value=0)
        self.pb.pack_forget()

    def _hide_stop(self):
        self.b_stop.config(state="disabled")
        self.b_stop.pack_forget()

    # ---------- Prime Parts ----------

    def _parts_least(self):
        """Prime Parts, All: your minimum, or None when its box is empty."""
        return self.cfg["threshold"] if self.v_parts_worth.get() else None

    def _visible_rows(self):
        f = self.v_filter.get().lower().strip()
        least, under = worth_range(self._parts_least(), self._inv_int(self.v_parts_under))
        out = [r for r in self.rows if f in r["name"].lower()]
        if f or least is None:                   # searching: parts under "Worth at least" too, greyed
            out += sorted((r for r in self.rows_below if f in r["name"].lower()),
                          key=lambda r: r.get(self.last_params.get("by", "steady") if self.last_params else "steady") or 0,
                          reverse=True)
        return [r for r in out if vaulted_pick(self.v_parts_vaulted.get(), r["vaulted"])
                and (under is None or (r.get("steady") or 0) < under)]

    def _relic_index(self):
        """{part: the relics that drop it}, built once per download of the item list."""
        d = self._data
        if self._index_for is not d:
            self._index_for, self._index = d, core.build_relic_index(d["relic_data"], d["catalogue"])
        return self._index

    def _show_saved_parts(self):
        """Prime Parts from the prices saved so far (instant, no requests); Check prices gets live ones."""
        d = self._data
        if not d or (self._busy() and self._worker_kind == "parts"):     # (being checked: it fills the list itself)
            return
        c = self.cfg
        self.last_params = dict(threshold=c["threshold"], by=c["by"], platform=d["platform"],
                                include_sets=c["include_sets"])
        self.rows_below = []
        self.rows = core.scan(**self.last_params, catalogue=d["catalogue"], relic_index=self._relic_index(),
                              below=self.rows_below, saved=True)
        self._fill_parts()

    def _fill_parts(self):
        sel = self.parts.selection()
        self.parts.delete(*self.parts.get_children())
        fmt = lambda v: "" if v is None else v
        rows = self._visible_rows()
        owned = core.current_inventory()[0] or {}
        parts_had = core.my_parts(self._data["catalogue"] if self._data else None)
        minimum = (self.last_params or {}).get("threshold") or 0
        # greyed: cheaper than your minimum, unless that's what you asked for (under)
        grey = {r["slug"] for r in self.rows_below} \
            if worth_range(self._parts_least(), self._inv_int(self.v_parts_under))[0] is not None else set()
        self.parts._why = {r["slug"]: (r.get("outlook") or ("", ""))[1] for r in rows}
        self.parts._later = {}
        for r in rows:
            later, self.parts._later[r["slug"]] = self._later_cell(r, r.get("steady"))
            ratio = (r.get("steady") or 0) / minimum if minimum else None
            tag = "below" if r["slug"] in grey else ("high" if ratio and ratio >= HIGH_RATIO else "")
            have = sum(owned.get(x["relic"], 0) for x in r["relics"])
            self.parts.insert("", "end", iid=r["slug"], tags=(tag,) if tag else (),
                              values=(r["name"], star(r.get("steady"), r.get("thin_steady")),
                                      f"{ratio:.1f}×" if ratio else "",
                                      trend_text(r.get("trend")), (r.get("outlook") or ("",))[0], later,
                                      fmt(r.get("n_steady")), parts_had.get(r["name"]) or "", have or "",
                                      fmt(r["ducats"]), vaulted_text(r["vaulted"]), ago(r["age_min"])))
        self._reapply_sort(self.parts)           # refilled as you type / prices arrive: keep the user's sort
        self._set_empty(self.parts, "" if rows else "Loading the item list…" if not self._data else
                        "Nothing matches" if self.rows or self.rows_below else
                        f"No prices yet. Press {CHECK}")
        under = sum(r["slug"] in grey for r in rows)
        self.lbl_count.config(text=f"{len(rows)} parts" + (f" ({under} under the min, grey)" if under else "")
                              if rows else "")
        aside = self.all_pane.aside()                    # (a part you opened from a relic, that isn't in the list)
        if aside or sel and self.parts.exists(sel[0]):
            self.parts.selection_set([i for i in (aside or sel[0],) if self.parts.exists(i)])
        elif rows:                                       # show the top one's card straight away
            self.parts.selection_set(self.parts.get_children("")[0])
        self._fill_relics()

    def _selected_row(self):
        sel = self.parts.selection()
        return next((r for r in self.rows + self.rows_below if r["slug"] == sel[0]), None) if sel else None

    def _selected_mine_part(self):
        """Prime Parts > Mine: the part you clicked, as All has it."""
        tree = self.inv_trees["Prime Parts"]
        sel = tree.selection()
        slug = tree.focus() if tree.focus() in sel else sel[0] if sel else None    # several: the one clicked last
        row = self._inv_rows.get(slug)
        if row is None or not self._data:
            return None
        item = row[0]["item"]
        return core.part_row(item, self._inv_prices.get(slug), self._relic_index().get(core.norm(core.name_of(item)), []))

    def _fill_relics(self):
        self.all_pane.show(self._selected_row() or self._part_aside(self.all_pane))

    def _fill_mine_relics(self):
        self.mine_pane.show(self._selected_mine_part() or self._part_aside(self.mine_pane))

    def _item_of(self, slug):
        """An item of warframe.market's list, or None."""
        d = self._data
        if self._items_for is not d:
            self._items_for, self._items_by = d, {i["slug"]: i for i in d["catalogue"]}
        return self._items_by.get(slug)

    def _part_aside(self, pane):
        """The part opened from a relic without being in the list, as core.part_row gives it; or None."""
        item = self._item_of(pane.aside()) if pane.aside() and self._data else None
        return item and core.part_row(item, core.load_cache(self._data["platform"]).get(item["slug"]),
                                      self._relic_index().get(core.norm(core.name_of(item)), []))

    def _hide_vaulted_changed(self):
        self._fill_relics()
        self._fill_mine_relics()

    def _art_landed(self):
        """Pictures downloaded (or the picture index loaded): put them on rows that have none yet, and the card."""
        self._art_job = None
        for t in self._icon_trees:
            col = "name" if t._icons == "part" else "relic"
            for iid in t.get_children(""):
                if not t.item(iid, "image"):
                    img = self.art.list_icon(t._icons, t.set(iid, col))[1]
                    if img is not None:
                        t.item(iid, image=img)
        if self._look is not None and self._look.row:
            self._look.place_it()
        self._draw_cards()

    def _draw_cards(self):
        self.chat_cards.draw()
        self.all_pane.draw()
        self.mine_pane.draw()
        for pane in self.item_panes.values():
            pane.draw_top()
        for cards in self._item_cards.values():
            cards.draw()
        self._draw_trades()

    def _fetch_history(self, slug, item=None):
        """No saved price history: get its 90 days in the background (one request). item: a set, mod or arcane."""
        if slug in self._history_busy or slug in self._history_tried:
            return
        self._history_busy.add(slug)
        self._history_tried.add(slug)
        platform = self.cfg["platform"]

        def run():
            try:
                if item:
                    core.fetch_trade_prices([item], platform)
                else:
                    core.fetch_price_history(slug, platform)
            except Exception as e:  # noqa: BLE001 - offline: the card just says there's none
                logger.info("price history for %s: %s", slug, e)
            self.q.put(("history_ready", slug))
        threading.Thread(target=run, daemon=True).start()

    def _open_market(self, _e):
        row = self._selected_row()
        if row:
            webbrowser.open(row["url"])

    # ---------- Relics, Mine ----------

    def _mine_visible(self, ignore_worth=False):
        """Inventory rows after the filter box (relic name, code, or part / frame name) and the tick box."""
        rows = self.mine_rows
        least, under = worth_range(self.cfg["threshold"], self._inv_int(self.v_mine_under))
        if under is not None:
            rows = [r for r in rows if r["price"] is not None and r["price"] < under]
        f, short = core.filter_shortcuts(self.v_mine_filter.get())   # '>30', 'rad', 'vaulted' ...
        f = f.strip()
        self._mine_matches = {}
        good = self._sells() if self.v_mine_good.get() else {}
        if good or self.v_mine_good.get():               # (what the relic goes for: nothing to do with its best part)
            ignore_worth = True
            rows = [r for r in rows if (good.get((r["relic"],)) or {}).get("good")]
        if ignore_worth:
            pass
        elif "min" in short:                     # '>50' in the filter: instead of the tick box
            rows = [r for r in rows if r["price"] is not None and r["price"] >= short["min"]]
        elif self.v_only_worth.get() and least is not None:
            # hide what's priced and falls short; relics not priced yet stay (before the first search
            # that's all of them - an empty list would look broken)
            rows = [r for r in rows if r["qualifies"] or r["price"] is None]
        detail, more = self._inv_detail or {}, self._inv_int(self.v_mine_more)
        refs = {self.v_refine.get(), short.get("ref")} & set(REFINEMENTS)
        for ref in refs:
            rows = [r for r in rows if detail.get(r["relic"], {}).get(ref, 0) > (more or 0)]
        if more is not None and not refs:
            rows = [r for r in rows if r["qty"] > more]
        if "vaulted" in short:
            rows = [r for r in rows if core.vaulted_matches(r["vaulted"], short["vaulted"])]
        rows = [r for r in rows if vaulted_pick(self.v_mine_vaulted.get(), r["vaulted"])]
        if not f:
            return rows
        fl = f.lower()
        named = set()
        if self._data:  # "chroma", "axi chroma", "a1" ... same search as Relics > All, within what you own
            owned = {r["relic"]: self._data["contents"][r["relic"]] for r in rows if r["relic"] in self._data["contents"]}
            named = set(core.find_relics(f, owned))
            # searched by part / frame name ("octavia")? which of its parts each relic has, for Matches
            self._mine_matches = {k: v for k, v in core.relic_item_matches(f, owned).items() if k in named}
        return [r for r in rows if fl in r["relic"].lower() or r["relic"] in named]

    def _fill_mine(self):
        sel = self.mine.selection()
        self.mine.delete(*self.mine.get_children())
        detail = getattr(self, "_inv_detail", {}) or {}
        rows = self._mine_visible()
        # green marks the relics worth your minimum - only when cheaper ones are shown too (else it's all of them)
        mixed = not self.v_only_worth.get() or "min" in core.filter_shortcuts(self.v_mine_filter.get())[1]
        self.mine._why = {r["relic"]: self._relic_why(r) for r in rows}
        cols = [c[0] for c in MINE_COLS]
        self._show_cols(self.mine, [c for c in cols if (c != "match" or self._mine_matches) and (c != "sell" or self._sell_on(self.mine))])
        sells, self.mine._sell = self._sells() if self._sell_on(self.mine) else {}, {}
        for r in rows:
            match = ", ".join(self._mine_matches.get(r["relic"], []))
            d = detail.get(r["relic"], {})
            refs = tuple(d.get(ref) or "" for ref in REFINEMENTS)  # blank instead of 0, easier to scan
            if not r["known"]:
                vals = (r["relic"], match, r["qty"], *refs, "not in the drop tables", "", "", "", "", "", "")
                tag = "unknown"
            else:
                vals = (r["relic"], match, r["qty"], *refs, r["best"] or ("…" if not self._data else "-"),
                        star(r["price"], r["thin"]), (r.get("outlook") or ("",))[0], r["rarity"], star(r["ev_intact"], r["ev_thin"]),
                        star(r["ev_radiant"], r["ev_thin"]), vaulted_text(r["vaulted"]))
                tag = "hit" if r["qualifies"] and mixed else ""
            sig = sells.get((r["relic"],))
            self.mine._sell[r["relic"]] = self._sell_order(sig, min(6, r["qty"]))
            self.mine.insert("", "end", iid=r["relic"], tags=(tag,) if tag else (), values=(*vals, core.sell_text(sig)))
        self._reapply_sort(self.mine)            # refilled on every keystroke in Filter: keep the user's sort
        self._set_empty(self.mine, "" if rows else
                        ("Nothing here is good to sell right now" if self._sell_known else "Looking at old prices…")
                        if self.mine_rows and self.v_mine_good.get() else
                        "Nothing matches\nEmpty 'Worth at least' to see cheaper ones, or press All for relics "
                        "you don't have" if self.mine_rows and self.v_only_worth.get() else
                        "Nothing matches\nPress All to search relics you don't have" if self.mine_rows else
                        "No relics yet. Press Sync AlecaFrame\nNo AlecaFrame? More, then 'Load a relic list from a file…'")
        ref = self.v_refine.get()
        ref = ref if ref in REFINEMENTS else None

        def count(rs, at=None):
            """'106 different, 346 relics' - relics counted at one refinement when filtering by it."""
            n = sum(detail.get(r["relic"], {}).get(at, 0) if at else r["qty"] for r in rs)
            return f"{len(rs):,} different, {n:,} {at + ' ' if at else ''}relic" + ("" if n == 1 else "s")

        # same filters as the table (refinement, search), whether or not there's a minimum
        hits = [r for r in self._mine_visible(ignore_worth=True) if r["qualifies"]]
        worth = "" if self.v_only_worth.get() else f"  ·  {len(hits):,} worth {self.cfg['threshold']}+"
        self.lbl_mine.config(text=f"{count(rows, ref)}{worth}" if self.mine_rows else "")
        if sel and self.mine.exists(sel[0]):
            self.mine.selection_set(sel[0])
        self._fill_contents()

    def _selected_mine_row(self):
        sel = self.mine.selection()
        return next((x for x in self.mine_rows if x["relic"] == sel[0]), None) if sel else None

    def _toggle_pane(self, key, paned, pane, on, refill):
        """Show / hide a page's bottom pane (what's inside); remembered."""
        self.cfg[key] = on
        self.save_cfg()
        if on:
            paned.add(pane, weight=0)
            refill()
        else:
            paned.forget(pane)

    def _fill_contents(self):
        if not self.v_show_inside.get():             # the pane is hidden: nothing to fill
            return
        self.contents.delete(*self.contents.get_children())
        r = self._selected_mine_row()
        if not r:
            self.lbl_contents.config(text="Click a relic to see what's in it")
            return
        if not r["parts"]:
            self.lbl_contents.config(text=f"Inside {r['relic']}  (loading...)")
            return
        self.lbl_contents.config(text=f"Inside {r['relic']}  (double-click a part to open it on warframe.market)")
        self._render_parts(self.contents, r)

    def _open_content_part(self, _e):
        sel, r = self.contents.selection(), self._selected_mine_row()
        if sel and r:
            part = r["parts"][int(sel[0][1:])]
            if part.get("slug"):
                webbrowser.open(f"https://warframe.market/items/{part['slug']}")

    # ---------- Relics, All ----------

    def _fill_lookup(self):
        """Redraw the lookup table, keeping the selected relic selected (it's redrawn as prices arrive)."""
        sel = self.lookup.selection()
        self.lookup.delete(*self.lookup.get_children())
        rows = self._lookup_shown()
        self.lookup._why = {r["relic"]: self._relic_why(r) for r in rows}
        cols = [c[0] for c in LOOKUP_COLS]           # Matches only says something for a part / frame search
        self._show_cols(self.lookup, cols if self._lookup_matches else [c for c in cols if c != "match"])
        for r in rows:
            status = vaulted_text(r["vaulted"])
            match = ", ".join(self._lookup_matches.get(r["relic"], []))
            self.lookup.insert("", "end", iid=r["relic"],
                               values=(r["relic"], match, r["qty"] or "", r["best"] or "-",
                                       star(r["price"], r["thin"]), (r.get("outlook") or ("",))[0], r["rarity"],
                                       star(r["ev_intact"], r["ev_thin"]), star(r["ev_radiant"], r["ev_thin"]),
                                       "" if not r["known"] else
                                       core.pay_text(core.max_pay(r["price"], r["ev_intact"], r["ev_radiant"])),
                                       status))
        self._reapply_sort(self.lookup)          # redrawn as prices arrive: keep the user's sort
        self._set_empty(self.lookup, "" if rows else "Loading the item list…" if not self._data else
                        "No relic matches")
        n = sum(1 for r in rows if r["qty"])
        self.lbl_lookup.config(text=f"{len(rows):,} relic{'' if len(rows) == 1 else 's'}  ·  you have {n:,}" if rows else "")
        if sel and self.lookup.exists(sel[0]):
            self.lookup.selection_set(sel[0])
        elif rows:  # show the top one's contents straight away
            self.lookup.selection_set(self.lookup.get_children("")[0])
        self._fill_lookup_parts()

    def _lookup_shown(self):
        """The relics on Relics > All, after its vaulted filter."""
        return [r for r in self.lookup_rows if vaulted_pick(self.v_lookup_vaulted.get(), r["vaulted"])]

    def _fill_lookup_parts(self):
        if not self.v_lookup_inside.get():           # the pane is hidden: nothing to fill
            return
        self.lookup_parts.delete(*self.lookup_parts.get_children())
        sel = self.lookup.selection()
        r = next((x for x in self.lookup_rows if x["relic"] == sel[0]), None) if sel else None
        if not r:
            self.lbl_lookup_parts.config(text="Click a relic to see what's in it")
            return
        self.lbl_lookup_parts.config(text=f"Inside {r['relic']}  (double-click a part to open it on warframe.market)")
        self._render_parts(self.lookup_parts, r)

    @staticmethod
    def _relic_why(r):
        """Outlook hover text for a relic row: its most valuable part's outlook."""
        why = (r.get("outlook") or ("", ""))[1]
        return f"{r['best']}: {why}" if why and r.get("best") else why

    def _render_parts(self, tree, r):
        """Fill a LOOKUP_PART_COLS table with every part in relic row `r` (from core.relic_report)."""
        pct = lambda x: "" if x is None else f"{x:g}%"
        tree._why = {f"p{i}": (p.get("outlook") or ("", ""))[1] for i, p in enumerate(r["parts"])}
        for i, p in enumerate(r["parts"]):
            if not p["tradable"]:
                price, age = "-", "can't trade"
            elif p["price"] is None:
                price, age = "?", ""
            else:
                price, age = star(p["price"], p["thin"]), ago(p["age_min"])
            tree.insert("", "end", iid=f"p{i}",
                        values=(p["name"], p["rarity"], pct(p.get("intact")), pct(p.get("radiant")), price,
                                (p.get("outlook") or ("",))[0],
                                "" if p.get("ducats") is None else p["ducats"], age))
        self._reapply_sort(tree)  # live price updates redraw this list - keep the user's sort

    def _open_lookup_part(self, _e):
        sel, rsel = self.lookup_parts.selection(), self.lookup.selection()
        r = next((x for x in self.lookup_rows if x["relic"] == rsel[0]), None) if rsel else None
        if sel and r:
            part = r["parts"][int(sel[0][1:])]
            if part.get("slug"):
                webbrowser.open(f"https://warframe.market/items/{part['slug']}")

    # ---------- History ----------

    def _record_history(self, totals, detail, source, note_later=True, now=None):
        """
        Safe from any thread: saves the change and tells the window (via the queue) to refresh.
        note_later: show the '+30 / −1' summary with the next search result (callers that report
        the change themselves pass False).
        """
        try:
            entry = core.record_relic_update(totals, detail, source, now=now)
        except OSError as e:
            logger.warning("couldn't save relic history: %s", e)
            return None
        if entry:
            self.q.put(("history", entry, note_later))
        return entry

    @staticmethod
    def _history_note(entry):
        """' · +30 / −1 since last time (see History)' for status messages, or '' if nothing changed."""
        if not entry or entry.get("start"):
            return ""
        gained, lost = core.entry_summary(entry)
        return f" · +{gained} / −{lost} since last time (see History)"

    def _clear_history(self):
        if messagebox.askyesno("Clear history", "Delete all your relic history? Your relic list stays, and the history starts over from there."):
            core.clear_history()
            self._fill_history()

    def _history_report(self, relics):
        """{relic: relic_report row} from saved prices (no requests), if the item list is loaded."""
        d = self._data
        if not d or not relics:
            return {}
        rows = core.relic_report(dict.fromkeys(relics, 0), d["contents"], d["catalogue"], d["platform"],
                                 self.cfg["by"], 0)
        return {r["relic"]: r for r in rows if r["known"]}

    def _history_notes(self, entries):
        """{(entry index, relic): 'Traded +6, Reward +6'} - entries oldest first. Empty until game data loads."""
        d = self._data
        if not d:
            return {}
        by_ref = self._catalogue_by_ref(d["catalogue"])

        def relic_of(path):
            r = self._relic_item(path, by_ref)
            return r[0] if r else None
        return core.explain_history(entries, self._stats.get("trades") or [], relic_of)

    def _fill_history(self):
        """One row per relic per update, newest first; rows of the same update share a background shade."""
        if self.history is None:                         # the History window isn't open
            return
        sel = self.history.selection()
        self.history.delete(*self.history.get_children())
        oldest_first = core.load_history().get("entries", [])
        notes = self._history_notes(oldest_first)
        entries = list(reversed(oldest_first))  # newest first
        report = self._history_report({r for e in entries for r in e["changes"]})
        f = self.v_hist_filter.get().strip().lower()
        shown = 0
        self.history_rows = []
        for n, e in enumerate(entries):
            band = f"band{n % 2}"
            when = self._when(e["ts"])
            if e.get("start"):
                if not f or f in e["source"].lower():
                    self.history.insert("", "end", iid=f"e{n}:start", tags=(band, "start"),
                                        values=(when, e["source"], "—", "", "Started tracking",
                                                f"{e['total_after']} relics", ""))
                    shown += 1
                continue
            order = sorted(e["changes"].items(), key=lambda kv: (-kv[1]["net"], core.relic_sort_key(kv[0])))
            for relic, c in order:
                what = notes.get((len(entries) - 1 - n, relic), "")
                if f and f not in relic.lower() and f not in e["source"].lower() and f not in what.lower():
                    continue
                net = c["net"]
                refs = ", ".join(f"{r} {d:+d}" for r, d in sorted(c["refs"].items(), key=lambda kv: -kv[1]))
                if net == 0 and c["refs"]:
                    refs = "refined: " + refs
                rr = report.get(relic)
                self.history.insert("", "end", iid=f"e{n}:{relic}", tags=(band,), values=(
                    when, e["source"], relic, f"{net:+d}" if net else "0", what, refs,
                    star(rr["price"], rr["thin"]) if rr else ""))
                self.history_rows.append((e["ts"], relic, net))
                shown += 1
        self.lbl_hist_count.config(text=f"{shown} rows · {len(entries)} updates" if entries else
                                   "No history yet. It starts the next time your relics update.")
        if sel and self.history.exists(sel[0]):
            self.history.selection_set(sel[0])

    def _history_selected_relic(self):
        sel = self.history.selection()
        if not sel or sel[0].endswith(":start"):
            return None
        return sel[0].split(":", 1)[1]

    def _on_history_select(self):
        """Show the clicked relic's parts from saved prices, then refresh stale prices live (once per relic)."""
        relic = self._history_selected_relic()
        self.hist_parts.delete(*self.hist_parts.get_children())
        self._hist_part_row = None
        if not relic:
            self.lbl_hist_parts.config(text="Click a row to see what's in that relic")
            return
        row = self._history_report([relic]).get(relic)
        if row:
            self._show_history_parts(row)
        else:
            self.lbl_hist_parts.config(text=f"Inside {relic}  (loading...)")
        if relic != self._hist_live_relic and not self._busy():
            self._hist_live_relic = relic
            self._begin()
            self.worker = threading.Thread(target=self._run_history_parts, args=(relic,), daemon=True)
            self.worker.start()

    def _show_history_parts(self, row):
        self._hist_part_row = row
        self.hist_parts.delete(*self.hist_parts.get_children())
        self.lbl_hist_parts.config(text=f"Inside {row['relic']}  (double-click a part to open it on warframe.market)")
        self._render_parts(self.hist_parts, row)

    def _run_history_parts(self, relic, kind="hist_parts"):
        """Background: refresh prices for one relic's parts, sending updates as they arrive."""
        try:
            catalogue, _, contents = self._game_data(self.cfg["platform"], lambda m: None)
            reuse = max(self.cfg["reuse_min"], self.cfg["lookup_hours"] * 60)
            t0 = time.time()

            def update(rows, done, total):
                if rows:
                    self.q.put((kind, relic, rows[0], done, total))
                if total:
                    self.q.put(("progress", done, total, t0))

            core.lookup_relics([relic], contents, catalogue, self.cfg["platform"], self.cfg["by"], reuse,
                               on_update=update, stop=self.stop_evt)
        except core.Stopped:
            pass
        except Exception as e:  # noqa: BLE001 - prices for the pane are a nice-to-have, never a pop-up
            logger.warning("history parts refresh failed: %s", e)
            self.q.put(("status", f"Couldn't refresh prices for {relic}: {e}"))
        self.q.put(("idle",))

    def _open_history_part(self, _e):
        sel, r = self.hist_parts.selection(), self._hist_part_row
        if sel and r:
            part = r["parts"][int(sel[0][1:])]
            if part.get("slug"):
                webbrowser.open(f"https://warframe.market/items/{part['slug']}")

    def _export_history(self):
        entries = core.load_history().get("entries", [])
        if not entries:
            messagebox.showinfo("Export", "No history yet.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile="relic_history.csv")
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["time", "from", "relic", "change", "what_happened", "refinements"])
            notes = self._history_notes(entries)
            for i, e in enumerate(entries):
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(e["ts"]))
                for relic, c in sorted(e["changes"].items()):
                    w.writerow([when, e["source"], relic, c["net"], notes.get((i, relic), ""),
                                "; ".join(f"{r} {d:+d}" for r, d in c["refs"].items())])
        self.v_status.set(f"Saved history to {path}")

    # ---------- shared ----------

    def _set_empty(self, tree, text, settings=False):
        """A short note in the middle of an empty table (what to do to fill it); gone once it has rows. settings: with a
        button that opens Settings."""
        show = bool(text) and not tree.get_children("")
        if show:
            tree._empty.config(text=text)
            tree._empty.place(in_=tree, relx=0.5, rely=0.4, anchor="center")
        else:
            tree._empty.place_forget()
        self._offer_settings(tree, show and settings, 0.4)

    def _offer_settings(self, over, show, rely=0.5, y=38):
        """The Open Settings button under the text on an empty table or page (over), or not."""
        b = vars(over).get("_settings_button")
        if show and b is None:
            b = over._settings_button = ttk.Button(over.master, text="Open Settings", command=lambda: SettingsDialog(self))
        if show:
            b.place(in_=over, relx=0.5, rely=rely, y=y, anchor="n")
            b.lift()
        elif b is not None:
            b.place_forget()

    def _sort(self, tree, col, numeric):
        """Header click: sort by this column, flipping direction on each click."""
        k = (str(tree), col)
        # first click: prices high->low; age, time and text low->high (History starts newest-first, so
        # the first click on When shows oldest-first)
        rev = self.sort_state.get(k, numeric and col not in ("age", "when"))
        self.sort_state[k] = not rev
        self._last_sort[str(tree)] = (col, numeric, rev)
        self._apply_sort(tree, col, numeric, rev)

    def _reapply_sort(self, tree):
        """After a table is refilled, put it back in the order the user chose (if any)."""
        last = self._last_sort.get(str(tree))
        if last:
            self._apply_sort(tree, *last)

    def _apply_sort(self, tree, col, numeric, rev):
        items = [(tree.set(i, col), i) for i in tree.get_children("")]
        if tree is self.history and col == "when":  # by actual time: row ids start "e<n>:", n=0 is newest
            key = lambda v: -int(v[1].split(":")[0][1:])
        elif tree is self.trades and col == "when":
            key = lambda v: self._trade_rows[v[1]]["t"]["ts"]
        elif col == "due":                               # (row ids: "slug day days")
            key = lambda v: sum(map(int, v[1].split()[1:]))
        elif col == "rarity":
            key = lambda v: RARITY_ORDER.get(v[0], 9)
        elif col == "rate":                              # the best ones first; weapons without a rating last
            key = lambda v: core.RIVEN_RANKS.index(v[0]) if v[0] in core.RIVEN_RANKS else len(core.RIVEN_RANKS)
        elif col == "sell":
            key = lambda v: tree._sell.get(v[1], float("-inf"))
        elif col == "later":
            key = lambda v: tree._later.get(v[1], float("-inf"))
        elif col == "deal":
            key = lambda v: DEAL_ORDER.get(v[0], -1)
        else:
            key = (lambda v: num_key(v[0])) if numeric else (lambda v: str(v[0]).lower())
        items.sort(key=key, reverse=rev)
        if col in self.SORT_UP:                          # nothing to finish: after the ones there is something for
            items.sort(key=lambda v: v[0] == "")
        for n, (_, i) in enumerate(items):
            tree.move(i, "", n)
        if tree in self._striped:
            self._restripe(tree)
        if tree is self.trades:
            self._ranks_soon()
        if "_cards" in vars(tree):
            tree._cards.fill(top=True)
            self._show_card_sort(tree)
        heads = getattr(tree, "_heads", {})  # ▲ / ▼ on the sorted column only
        for cid, text in heads.items():
            tree.heading(cid, text=text + ((" ▼" if rev else " ▲") if cid == col else ""))

    @staticmethod
    def _restripe(tree):
        """After sorting: shade every other row again, in the new order."""
        for n, iid in enumerate(tree.get_children("")):
            tags = tree.item(iid, "tags")
            tags = [t for t in (tags if isinstance(tags, (list, tuple)) else ()) if t != "stripe"]
            tree.item(iid, tags=tuple(tags + (["stripe"] if n % 2 else [])))

    def export(self):
        """What the page lists -> CSV."""
        if self._runs_tab_active():
            primes = bool(self._prime_list) and not self._runs
            return self._export_table(*((self.prime_rows, PRIME_LIST_COLS) if primes else (self.runs, RUN_COLS)),
                                      "relic_runs.csv")
        if self._trades_tab_active():
            return self._export_best() if self._trade_view() == TRADE_BEST else self._export_trades()
        if self._stats_tab_active():
            return self._export_stats()
        if self._chat_tab_active():
            if self.v_chat_kind.get() == core.CUSTOM_KIND:
                return self._export_rows(["#", "Message", "Length"], [(i + 1, m, core.chat_length(m)) for i, m in
                                                                      enumerate(self._chat_messages)], "trade_chat.csv")
            return self._export_table(self.chat_items, CHAT_ITEM_COLS, "trade_chat.csv")
        if self._tab() in (TAB_INSIGHTS, TAB_PLANNER, TAB_LISTINGS):
            got = {TAB_INSIGHTS: self.insights, TAB_PLANNER: self.planner}.get(self._tab(), self.listings).export()
            return self._export_table(*got) if got else messagebox.showinfo("Export", "There's no list on this page to export.")
        if self._inv_tab_active():
            page = self._page()
            return self._export_table(self.inv_trees[page], self.INV_COLS[page],
                                      f"my_{page.lower().replace(' ', '_')}.csv")
        mine = self._mine_tab_active() or self._lookup_tab_active()
        rows = (self._lookup_shown() if self._lookup_tab_active() else self._mine_visible()) if mine \
            else self._visible_rows()
        if not rows:
            messagebox.showinfo("Export", "Nothing to export yet.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile=("relics.csv" if self._lookup_tab_active() else "my_relics.csv")
                                            if mine else "prime_parts.csv")
        if not path:
            return
        if mine:
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                # Matches: the parts a part / frame search matched, as on screen (only when there was one)
                matches = self._lookup_matches if self._lookup_tab_active() else self._mine_matches
                w.writerow(["relic"] + (["matches"] if matches else []) +
                           ["owned", "intact", "exceptional", "flawless", "radiant", "most_valuable_part",
                            "price", "outlook", "rarity", "avg_per_crack", "avg_per_crack_radiant", "vaulted"])
                detail = self._inv_detail or {}
                for r in rows:
                    blank = lambda x: "" if x is None else x
                    d = detail.get(r["relic"], {})
                    w.writerow([r["relic"]] + ([", ".join(matches.get(r["relic"], []))] if matches else []) +
                               [r["qty"], *(d.get(x, 0) for x in REFINEMENTS),
                                r["best"] or "", blank(r["price"]), (r.get("outlook") or ("",))[0], r["rarity"],
                                blank(r.get("ev_intact")), blank(r.get("ev_radiant")),
                                core.VAULTED_CSV[r["vaulted"]]])
        else:
            core.write_csv(path, rows, farmable_only=self.v_hide_vaulted.get(), owned=core.current_inventory()[0])
        self.v_status.set(f"Saved {len(rows)} rows to {path}")


# ---------------------------------------------------------------- Trade Watch

WATCH_COLS = [  # everything it sees that has a price. Under the relic you clicked, each part in it, in the same columns
    ("relic", "Item", 120, "center", False),        # (a prime part: its ducats, a mod: its rank. Their name is under Part)
    ("seen", "Seen in", 118, "w", False),
    ("best", "Part (of a relic: the best)", 220, "w", False),
    ("price", "Price", 54, "center", True),
    ("ev", "Avg/crack", 80, "center", True),        # at the refinement shown on screen, if it was read
    ("outlook", "Outlook", 124, "w", False),
    ("pay", "Pay up to", 100, "center", True),
    ("own", "Have", 50, "center", True),
]
BUY_COLS = [  # Buyers: who wants something you have. A line reads: who, what they want, what it's about in plat, what to do
    ("time", "Time", 46, "center", False),
    ("who", "Buyer", 125, "w", False),
    ("want", "Wants", 230, "w", False),
    ("have", "You have", 92, "center", True),       # '1 R0', '6 R0 / 1 max', '1 (rank up)'; '4, 2': two things, in the order of their names
    ("offer", "They offer", 84, "center", True),    # '30p', '100p each', '6 for 12p' for relics
    ("worth", "Worth", 98, "center", True),         # warframe.market; for a riven, what you list it at
    # the buttons (_draw_buttons), two for each price: copy a whisper with it, or put the buyer on the send key's list
    ("copy", "Your price", 116, "center", True),    # ('Copy 2 of 3: 10-15p')
    ("list", "List", 58, "center", False),          # 'Send' or 'Add' (_put_says), or 1 = goes first
    ("scam", "Scam price", 126, "center", True),
    ("slist", "List", 58, "center", False),
    ("fill", "", 1, "center", False),               # empty: what's left in a wide window, so the others stay together
]
BUY_HAVE_MOST = 14                        # Buyers: You have about two things, longer than this is '2 things' ('1 R0, 1 max' fits)
BUY_ROW, BUY_ROW_TALL = 30, 34            # Buyers: how high a line is, and in a tall window
BUY_MOST = {"who": 170, "want": 380}      # Buyers: no wider than this
BUY_WIDE, BUY_SIDE = 1400, 520           # Buyers: from this width on, the options go beside the list, this wide
BUY_TALL, BUY_TALL_WIDE = 900, 820        # Buyers: in a window at least this high and wide they go under it; else in its place
BUY_CARD_LEFT = 26                        # Buyers: the message under a line starts this far in
BUY_SEE_MS = 450                          # Buyers: ...and is scrolled into view this long after the click
WATCH_AREAS = {"chat": "watch_area_chat", "trade": "watch_area"}          # what's read, and where its place on screen is saved
WATCH_VIEWS = {"buyers": ("Buyers", "People in trade chat who want to buy something you have"),          # the tabs: (their button, its tip)
               "prices": ("Price check", "What stuff is worth: everything in a trade, and relics on your Void Relics screen, in a private message or in "
                                         "trade chat. It opens by itself when it sees one (not for trade chat), and goes back after")}
TRADE_SLOTS = 6           # more relics on screen than this is no trade: no "pay up to" for all of them together
TRADE_SYNC_SECS = 30      # Buyers: how often AlecaFrame is asked for new trades, so what you sold isn't offered again
BOOK_SECS = 60            # Buyers: how often what you own is looked at again
RIVENS_MAX_AGE = 12 * 3600   # Buyers: your riven listings are reloaded when older than this
WATCH_SECS = 1.0          # how often chat is read, and the trade window
WATCH_IDLE_SECS = 3.0     # ...and how often the trade window once no relics have been in it for WATCH_IDLE_AFTER reads...
WATCH_IDLE_FAST = 1.5     # ...or this often once names were read by the game's letters: that's quick
WATCH_IDLE_AFTER = 10
TRADE_CHAT_SECS = 5       # during a trade, how often chat is read when that's slow (Windows' reader)
TRADE_OVER_SECS = 4       # no relics on screen (or in the private message you had open) this long: back to the tab from before
WATCH_CHAT_KEEP = 150     # chat: relics kept in the list after they scroll away (oldest dropped first)
# Buyers: how long something stays after it has left chat (seconds chat was being read): what you don't have, and what you
# have. The buyer you clicked or whispered stays, but nothing longer than BUY_MAX_AGE after it was posted, in chat or not.
# Who's on your list stays until they had their whisper
BUY_KEEP, BUY_KEEP_MINE, BUY_MAX_AGE = 20, 120, 300
BUY_FULL_SECS = 15        # Buyers: ...and when the list is full, a new buyer gets the place of one gone this long
BUY_CLOSE_SECS = 8        # Buyers: lines move up into the empty places this long after the first one (or it's full)
BUY_MOVED_SECS = 0.4      # Buyers: a click on a button this soon after the lines moved under the mouse doesn't count
BUY_MOUSE_SECS = 4        # ...but not while the mouse moved over the list this recently: you may be about to click one
BUY_TIP_MS = 600          # Buyers: hold the mouse on a line's button this long to see what it does
BUY_SIZE = "1000x760"      # Buyers: the window's size, until you change it
BUY_HIGH = 20             # Buyers: % on top for the Scam buttons, until you change it
BUY_LEAST, BUY_HIGH_LEAST = 5, 15         # Buyers: at least this much plat on top, regular and Scam: 20% of an 8p part is nothing
BUY_DEAR = 50             # Buyers: from this much plat something you have is expensive and stands out, until you change it
BUY_LOWBALL = 0.75        # Buyers: an offer of this much of Worth or less is a lowball, which "Lowballs" hides
BUY_PRICE_SECS = 3        # ...and with those hidden, a new line waits this long at most for its price, so it doesn't come and go
RANK_TAGS = {"Great": "great", "Good": "hit", "OK": "hit", "Bad": "low"}      # Buyers: a line's tag for how good the offer is
WHISPER_ROUND = {0: "No rounding", 5: "Nearest 5", 10: "Nearest 10"}
BUY_COPIED_MS = 1500      # Buyers: a button that copies says Copied this long
BUY_NEW_SECS = 4          # Buyers: a new line is tinted this long
BUY_AGAIN_SECS = 600      # Buyers: no second beep for someone who asked for the same thing less than this ago
BUY_CHAT_SECS = 8         # Buyers: chat on another tab counts as in view this long after it was last seen (Send right away)
BUY_OLD_NOTE_MS = 6000    # Buyers: the warning that a message is older than core.BUY_OLD_SECS is shown this long
WATCH_OFF = """Trade Watch is off. Press Start, top right. It never starts by itself.

While it's on, it watches trade chat for people who want to buy stuff you have, and shows prices for the relics, prime parts, mods and arcanes in a trade as soon as you're in one. The first time, you show it where those are on your screen."""
WHERE_CHAT = ("Trade chat: who wants to buy your stuff, and which relics people name.\n\n"
              "In Warframe, open chat on the Trade tab and search for \"wtb\". Then press the button and drag a box around the messages.")
WHERE_TRADE = ("Trades and relic screens: what each relic, prime part, mod and arcane is worth, right under its name.\n\n"
               "In Warframe, open a trade. Then press the button and drag a box around the other player's side, all six slots. "
               "Make it bigger if you want prices on your own relics too.")
WHERE_TRADE_SHORT = "It can't read relics in a trade or on your relic screens yet."
RELICS_EMPTY = ("Every relic it sees shows up here: in a trade, on the relic screens in game, in trade chat and in private messages.\nPrime parts "
                "too, in a trade or in a private message you have open. Mods and arcanes only in a trade.\nClick a relic to see what's in it, click again to close it.")
WATCH_OWN = "Trade Watch is in its own window. Untick In its own window, top right, to get it back here."
WATCH_HELP = ("Trade Watch reads trade chat and the trade window at the same time. You show it where they are the first time (or again "
              "under Options). It only reads your screen, it never clicks or types in the game by itself.\n\nPRICE CHECK\nEvery relic it "
              "sees, and where. What's on your screen right now is on top: a trade, or any screen that holds still, like where you "
              "refine relics. In a trade it does prime parts, mods and arcanes too, and the set's price if all its parts are on one side. Then the private "
              "message you have open, then relics from trade chat, best price first. Those stay until you press Clear.\n\nThis tab opens "
              "by itself when there are relics on your screen or in a private message, and goes back after. If you switch tabs yourself "
              "it stays there. In chat, people have to write the era every time ('Axi A1 Axi A2'). With 'Axi A1 A2' it only gets "
              "A1.\n\nIn a trade, all of those get a label under their name. Relics: best part and price, avg per crack, pay up to, "
              "and the outlook if there's something you should know. Mods and arcanes: the price at their rank, or for R0 and maxed. Green = worth your min. 'Neo ? · reading' or 'Neo I2/L2 "
              "?' = it's not sure yet and is taking another look. '2d' on a price = it's 2 days old. You can click right through the "
              "labels, or turn them off under Options.\n\nBUYERS\nPeople buying stuff you have. Search trade chat for 'wtb' in game and "
              "leave it open. Click a line to see what they wrote and the whisper you'd send, or ▸ for each item. The ⓘ next to the "
              "filters has more about the list.\nThey offer = the price in their message ('6 for 12p' = six relics for 12p).\nYou have = "
              "what you could sell and what rank ('1 R0', '1 max'). '3 things' = you have 3 of the things they want.\nWorth = "
              "warframe.market's price. For a riven it's what you listed it at, or the trash price if you didn't list it.\n\nColors:\n•  "
              "Green Worth = they didn't say a price and it's worth your min.\n•  Purple = they want something expensive you have. Pick "
              "how much that is under Options.\n•  Offers: Bad (red) = under Worth, OK (just bold) = at Worth, Good (green) = "
              f"{core.RATE_GOOD[0]:.0%} and {core.RATE_GOOD[1]}p or more over it, Great (★) = {core.RATE_GREAT[0]:.0%} and "
              f"{core.RATE_GREAT[1]}p or more. If they don't say a rank it counts as unranked, unless they offer way more than that "
              f"costs.\n•  Rivens you haven't listed: Bad = under {core.RIVEN_OK:.0%} of the trash price, OK = from there, Good = the "
              f"trash price or more, Great = {core.RATE_GREAT[0]:.0%} over it.\n•  No color = it can't tell what the price is for, like "
              "one price for a few different things.\n•  Orange time = posted over 3 minutes ago.\n\nBeep = a sound for every new buyer. "
              "What you just sold or bought gets counted within a minute (needs your AlecaFrame token and saved inventory, both in "
              "Settings).\n\nANSWERING A BUYER\nCopy: copies the whisper, then paste it in game (Ctrl+V). It offers everything they want "
              "that you have. 'Copy 5 of 7' = the rest doesn't fit, or you don't have a maxed one. Double-clicking the line does the "
              "same.\nSend: whispers them right away and goes back to the window you clicked in. One click = one whisper. If you had "
              "something typed in chat, it gets cleared. If it can't see chat, nothing gets sent.\nAdd: if you'd rather pick your buyers "
              "first, untick 'Send right away' under Options. Then every time you press F9 in game (your Auto-post send key) it whispers "
              "the next one. Click a number to take that buyer off.\nScam price: the same buttons with a higher price. The blue number "
              "is the price they get, press the button next to the other price to change it. If the buyer said a price, your whisper "
              "always uses that one.\n\nIF IT ISN'T READING\n•  It only reads chat on the Trade tab, except private messages, where it "
              "looks for relics. The tabs don't need to be in your box, as long as they're right above it.\n•  Chat reads best with the "
              "game at 1920x1080. Any other size is slower and can get a letter wrong. Relics in a trade work at any size.\n•  Relics "
              "not showing up? 'Read:' at the bottom is what it saw. Pick a slightly bigger box, and make sure the relic names are in "
              "it.\n•  Run Warframe in Borderless Fullscreen or Windowed. If another window covers it, it doesn't look for trades.\n•  "
              "It shows up in your screenshots, unless it's on top of something it's reading. There's a line on top that says so.")
WHISPER_PRICE_HELP = ("What your whisper asks for: the buyer's price if they said one, or what it's worth plus your %. A % of something cheap is "
                      "next to nothing, so you can set the least it adds too. With + 20 % and at least + 5 p, something worth 8p is 13p and "
                      "something worth 50p is 60p.\n\nScam price = the same thing for the Scam buttons.\n\n"
                      "It rounds at the end. If the buyer said a price, none of this changes it.")
BUY_FILTER_HELP = ("One line per buyer, with everything they want. Click it to see the message and each item. Gray with x0 = they want that too, "
                   "but you don't have it (+2 = two more).\n\n"
                   "Show: if a button is lit, you see those. Click Rivens and people buying rivens are gone, click it again and they're back "
                   "(people selling them never show up here). Things I don't have = everyone who's buying, even if you can't sell it, in gray. "
                   f"Lowballs = people offering {1 - BUY_LOWBALL:.0%} or more under Worth ({1 - BUY_LOWBALL * core.RIVEN_OK:.0%} under the trash "
                   "price for rivens you haven't listed). If they're hidden, the line on top says how many. If they didn't say a price, or it's "
                   "enough for one of the things they want, they stay. So does anyone you clicked, whispered or put on your list.\n\n"
                   "Only show / Never show: words from an item's name or a buyer's name, with a comma between them.\n\n"
                   "You have: what you could sell. Ones in a build don't count. Mods and arcanes show the rank: \"1 R0\" = one unranked, \"1 max\" "
                   "= one maxed, \"6 R0 / 1 max\" = both. \"1 (rank up)\" means you don't have the rank they want yet, but you can make one: 21 R0 "
                   "arcanes make an R5. Click the line to see what you need, and rank it up before you trade.\n\n"
                   "They offer: \"100p each\" = they want a few things and said it's for each. \"30p?\" = it can't tell if that's for each one or "
                   "for everything. Click the line and read the message.\n\n"
                   "New messages go at the bottom, and if a buyer posts again they move there. Other lines don't move. Once a message is gone from "
                   "chat, stuff you have stays 2 more minutes and stuff you don't have 20 seconds. Buyers you clicked or whispered stay longer, but "
                   "every line is gone 5 minutes after it was posted. Only buyers on your list stay until they get their whisper. When a line goes "
                   "away it leaves a gap for a few seconds, then the lines under it move up, but not while you're moving your mouse over the list.")
REF_SHORT = {"Intact": "Int", "Exceptional": "Exc", "Flawless": "Flaw", "Radiant": "Rad"}


def span(ns):
    """'20p', or '10-20p' from the least to the most of several prices ('' for none)."""
    return "" if not ns else plat(min(ns)) if min(ns) == max(ns) else f"{plat(min(ns))[:-1]}-{plat(max(ns))}"


def plat(p):
    """A price in the Buyers list, to the nearest whole plat."""
    return f"{int(p + 0.5)}p"


def unread_name(f):
    """A trade slot whose code isn't settled: 'Neo I2/L2 ?' (read '12': I or L), 'Axi O5/G5 ?' ('05'), else 'Neo ?'."""
    if f.get("maybe"):
        a, b = f["maybe"]
        return f"{a}/{b.split()[-1]} ?"
    return f"{f['tier']} ?"


def physical_cursor():
    """The mouse position in real screen pixels - what a screen grab uses, even with display scaling on."""
    try:
        import ctypes
        import ctypes.wintypes
        pt = ctypes.wintypes.POINT()
        if ctypes.windll.user32.GetPhysicalCursorPos(ctypes.byref(pt)):
            return pt.x, pt.y
    except (AttributeError, OSError):
        pass
    return None


def virtual_screen(widget=None):
    """(x, y, width, height) of all monitors together, in the same units as Tk's window positions. Monitors left
    of or above the main one make x / y negative. Without Windows' monitor info: the screen Tk knows."""
    try:
        import ctypes
        m = ctypes.windll.user32.GetSystemMetrics
        w, h = m(78), m(79)                     # SM_CXVIRTUALSCREEN / SM_CYVIRTUALSCREEN
        if w and h:
            return m(76), m(77), w, h           # SM_XVIRTUALSCREEN / SM_YVIRTUALSCREEN
    except (AttributeError, OSError):
        pass
    try:
        return 0, 0, int(widget.winfo_screenwidth()), int(widget.winfo_screenheight())
    except (AttributeError, TypeError, ValueError, tk.TclError):
        return 0, 0, 1920, 1080


def exclude_from_capture(win, hide=True):
    """Keep a window out of screen grabs (Windows 10 2004+), so Trade Watch can read what's behind it.
    hide=False lets it be captured again."""
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x11 if hide else 0)   # WDA_EXCLUDEFROMCAPTURE / NONE
    except (AttributeError, OSError, tk.TclError):
        pass


class AreaPicker(tk.Toplevel):
    """A see-through layer over every screen: drag a box, and on_done gets (x, y, w, h) in screen pixels
    (None if cancelled with Esc or a click without dragging)."""

    def __init__(self, master, on_done, chat=False, text=None):
        super().__init__(master)
        self.on_done, self.start, self.rect = on_done, None, None
        x, y, w, h = virtual_screen(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.attributes("-alpha", 0.35)
        self.geometry(f"{w}x{h}+{x}+{y}")   # "+-1080": Tk reads "-1080" as from the right edge
        c = self.canvas = tk.Canvas(self, bg="black", highlightthickness=0, cursor="crosshair")
        c.pack(fill="both", expand=True)
        main_w = self.winfo_screenwidth() or w                          # the main screen starts at (0, 0)
        cx, cy = -x + main_w // 2, -y + 90                              # middle of the main screen
        c.create_text(cx, cy, fill="white", font=ui_font(16, "bold"),
                      text=text or "Drag a box around the messages in chat.      Esc = cancel" if text or chat else
                           "Drag a box around the other player's side of the trade window\n(where the names of their relics show up).      Esc = "
                           "cancel")
        c.bind("<ButtonPress-1>", self._press)
        c.bind("<B1-Motion>", self._drag)
        c.bind("<ButtonRelease-1>", self._release)
        self.bind("<Escape>", lambda e: self._finish(None))
        self.focus_force()

    def _press(self, e):
        self.start = (e.x, e.y, physical_cursor() or (e.x_root, e.y_root))
        self.rect = self.canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="#4fc3f7", width=3, fill="white")

    def _drag(self, e):
        if self.rect:
            self.canvas.coords(self.rect, self.start[0], self.start[1], e.x, e.y)

    def _release(self, e):
        if not self.start:
            return
        (x0, y0), (x1, y1) = self.start[2], physical_cursor() or (e.x_root, e.y_root)
        area = (min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))
        self._finish(area if area[2] >= 20 and area[3] >= 10 else None)

    def _finish(self, area):
        self.destroy()
        self.on_done(area)


def to_tk_point(x, y, widget):
    """Screen pixels (what OCR measures) -> Tk's window coordinates, which Windows scales when display scaling is
    on. Unchanged at 100% or where Windows can't say."""
    try:
        import ctypes
        import ctypes.wintypes
        pt = ctypes.wintypes.POINT(int(x), int(y))
        hwnd = ctypes.windll.user32.GetParent(widget.winfo_id()) or widget.winfo_id()
        if ctypes.windll.user32.PhysicalToLogicalPointForPerMonitorDPI(hwnd, ctypes.byref(pt)):
            return pt.x, pt.y
    except (AttributeError, OSError, tk.TclError, TypeError):
        pass
    return int(x), int(y)


def game_at(area, see_through=False):
    """Is Warframe what's on screen in that area? True too if that can't be told. See_through: Trade Watch's own window doesn't count,
    a look goes through it (exclude_from_capture)."""
    try:
        import ctypes
        import ctypes.wintypes as w
        u = ctypes.WinDLL("user32")                      # (not windll: these settings are only for here)
        u.WindowFromPhysicalPoint.argtypes, u.WindowFromPhysicalPoint.restype = [w.POINT], w.HWND
        u.GetAncestor.argtypes, u.GetAncestor.restype = [w.HWND, w.UINT], w.HWND
        u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
        u.GetWindowTextW.argtypes, u.FindWindowW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int], [w.LPCWSTR, w.LPCWSTR]
        u.FindWindowW.restype = w.HWND
        if not u.FindWindowW(None, "Warframe"):
            return True                                  # it has another name (streamed), or it's a picture of it
        x, y, wide, high = area
        others = 0
        for fx, fy in ((0.5, 0.5), (0.2, 0.2), (0.8, 0.2), (0.2, 0.8), (0.8, 0.8)):
            win, pid, name = u.GetAncestor(u.WindowFromPhysicalPoint(w.POINT(int(x + wide * fx), int(y + high * fy))), 2), \
                w.DWORD(), ctypes.create_unicode_buffer(64)                  # (2: GA_ROOT, the whole window)
            u.GetWindowThreadProcessId(win, ctypes.byref(pid))
            if pid.value == ctypes.windll.kernel32.GetCurrentProcessId():     # (asking our own for its name could wait on Tk)
                others += not see_through
                continue
            u.GetWindowTextW(win, name, 64)
            others += name.value != "Warframe"
        return others < 3
    except (AttributeError, OSError):
        return True


def screen_box(win):
    """(x, y, w, h) of a window in screen pixels, title bar included: where a screen grab has it."""
    try:
        import ctypes
        import ctypes.wintypes
        box = ctypes.wintypes.RECT()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        if ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(box), ctypes.sizeof(box)) == 0:
            return box.left, box.top, box.right - box.left, box.bottom - box.top     # 9: DWMWA_EXTENDED_FRAME_BOUNDS
    except (AttributeError, OSError, tk.TclError, TypeError):
        pass
    return win.winfo_rootx(), win.winfo_rooty(), win.winfo_width(), win.winfo_height()


def chat_later(a, b):
    """Is chat time a ('00:01') after b ('23:59')? ('': it wasn't readable)"""
    if not (a and b):
        return bool(a)
    minutes = [int(t[:2]) * 60 + int(t[3:]) for t in (a, b)]
    return 0 < (minutes[0] - minutes[1]) % 1440 < 720


def posted_at(text, now):
    """When a chat message was posted (time.time()), as late as it can have been. Chat only says '14:30': that's the end
    of that minute, or now when it isn't over yet. The same for a time that wasn't readable."""
    t = time.localtime(now)
    ago = (t.tm_hour * 60 + t.tm_min - int(text[:2]) * 60 - int(text[3:])) % 1440 if text else 0
    return now if not 0 < ago < 720 else now - t.tm_sec - (ago - 1) * 60


def posted_ago(secs):
    """'posted 5 min ago', for a message that's old (over core.BUY_OLD_SECS), else ''."""
    if secs <= core.BUY_OLD_SECS:
        return ""
    return f"posted {int(secs // 60)} min ago" if secs < 3600 else "posted over an hour ago"


def beep():
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except (ImportError, AttributeError, RuntimeError):
        pass


def click_through(win):
    """Make a window ignore the mouse (clicks go to the game under it), stay off the taskbar and never take
    focus."""
    try:
        import ctypes
        u = ctypes.windll.user32
        hwnd = u.GetParent(win.winfo_id()) or win.winfo_id()
        GWL_EXSTYLE, LAYERED, TRANSPARENT, TOOLWINDOW, NOACTIVATE = -20, 0x80000, 0x20, 0x80, 0x08000000
        u.SetWindowLongW(hwnd, GWL_EXSTYLE, u.GetWindowLongW(hwnd, GWL_EXSTYLE) | LAYERED | TRANSPARENT
                         | TOOLWINDOW | NOACTIVATE)
    except (AttributeError, OSError, tk.TclError):
        pass


def short_part(name):
    """'Atlas Prime Neuroptics Blueprint' -> 'Atlas Prime Neuro BP': fits under a relic name."""
    return (name or "").replace(" Neuroptics", " Neuro").replace(" Blueprint", " BP")


def age_short(minutes):
    """A saved price's age, only once it's a day or more: Steady is a daily price, so younger is current."""
    return f"{int(minutes // 1440)}d" if minutes is not None and minutes >= 1440 else ""


def tag_parts(r, ref):
    """What goes under a relic in the trade window, in pieces for the card: {"price", "part", "details",
    "outlook" (text, kind) or None}. price is None while it's still being checked."""
    if not r or not r["known"]:
        return {"price": None, "part": "checking…", "details": [], "outlook": None}
    if not r["best"]:
        return {"price": None, "part": "no price yet", "details": [], "outlook": None}
    ev = (r.get("ev_by") or {}).get(ref) if ref else r["ev_intact"]
    details = []
    if ev is not None:
        details.append(f"avg {star(ev, r['ev_thin'])}" + (f" {REF_SHORT[ref].lower()}" if ref else ""))
    pay = core.max_pay(r["price"], r["ev_intact"], r["ev_radiant"])
    if pay is not None:
        details.append(f"pay up to {core.pay_text(pay).split(' (')[0]}")
    text, _, kind = r.get("outlook") or ("", "", "")
    age = age_short(r.get("age_min"))
    price = f"{star(r['price'], r['thin'])}p" + (f" · {age}" if age else "")
    return {"price": price, "part": short_part(r["best"]), "details": details,
            "outlook": (text, kind) if text and kind != "steady" else None}


def part_tag(r, its_set=None):
    """tag_parts for a prime part: all on one line (its name is right above). its_set: the row of its set when that's all in the
    trade; its price goes with it as "set"."""
    if not r:
        return {"price": None, "part": "checking…", "details": [], "outlook": None, "set": ""}
    text, _, kind = r.get("outlook") or ("", "", "")
    return {"price": None if r["price"] is None else f"{star(r['price'], r['thin'])}p",
            "part": "no price yet" if r["price"] is None else "" if r.get("ducats") is None else f"{r['ducats']} ducats", "details": [],
            "outlook": (text, kind) if text and kind != "steady" else None,
            "set": f"full set {star(its_set['price'], its_set['thin'])}p" if its_set and its_set["price"] is not None else ""}


def rank_says(f):
    """What rank a mod or arcane in the trade is: 'R0', 'maxed', 'R3', '' if it isn't clear."""
    rank = f.get("rank")
    return "" if rank is None or not f.get("top") else "maxed" if rank == f["top"] else f"R{rank}"


def rank_tag(r, f):
    """tag_parts for a mod or arcane: what it sells for at the rank it has. Both prices when that's not clear, or in between."""
    says, blank = rank_says(f), {"price": None, "part": "checking…", "details": [], "outlook": None, "set": ""}
    if not r:
        return blank
    price, thin = core.rank_price(r, f["rank"])
    if price is not None:
        return {**blank, "price": f"{star(price, thin)}p", "part": says}
    low, high = (f"{star(p, t)}p" if p is not None else "" for p, t in ((r["price"], r["thin"]), (r["max"], r["max_thin"])))
    if says in ("R0", "maxed") or not low + high:
        return {**blank, "part": f"{says}, no price yet" if says else "no price yet"}
    both = ", ".join(x for x in (low and f"R0 {low}", high and f"maxed {high}") if x)
    return {**blank, "price": says or "R?", "part": both}


def rank_cell(r, f):
    """Its Price in the list: '60', or '5-60' (R0 to maxed) when the rank isn't clear or in between."""
    if not r:
        return "…"
    price, thin = core.rank_price(r, f["rank"])
    if price is None and rank_says(f) not in ("R0", "maxed") and None not in (r["price"], r["max"]):
        return f"{r['price']:g}-{r['max']:g}"
    return "?" if price is None else star(price, thin)


def tag_text(r, ref):
    """The card as one line of text (logs, tests)."""
    return tag_text_from(tag_parts(r, ref))


CARD = {"key": "#010203",               # see-through: the rounded corners
        "bg": "#15181f", "edge": "#343a46", "part": "#f2f2f2", "detail": "#9aa3b2", "dim": "#7d8594",
        "hit": "#46c46a", "miss": "#5b6270",
        "set": ("#4a2a6b", "#e6ccff"),           # the price of the full set a part belongs to
        "pill_hit": ("#1f6b35", "#ffffff"), "pill_miss": ("#2c313c", "#e6e6e6"),
        "chips": {"resurgence": ("#5c4512", "#ffd27a"), "new": ("#5c4512", "#ffd27a"),
                  "drop": ("#5a1f22", "#ff9a9a"), "falling": ("#5a1f22", "#ff9a9a"),
                  "jump": ("#1d3f63", "#94ccff"), "high": ("#1d3f63", "#94ccff")}}


def round_rect(cv, x1, y1, x2, y2, r, **kw):
    """A rounded rectangle on a canvas (a smoothed polygon)."""
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2, x1, y2,
           x1, y2 - r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, **kw)


class RelicTag(tk.Toplevel):
    """
    One card floating just under a relic's name in the trade window, centred on it:
        [42.5p] Octavia Prime BP
        avg 5.1 · pay up to 5p  [Resurgence → Jan 7]
    Green stripe + price pill = worth your minimum. Kept narrower than the gap to the next slot.
    Click-through, never takes focus.
    """

    PAD, LINE = 8, 19
    F_PRICE, F_PART, F_DETAIL, F_CHIP = ui_font(9, "bold"), ui_font(9, "bold"), ui_font(8), ui_font(8, "bold")

    def __init__(self, master):
        super().__init__(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg=CARD["key"])
        try:
            self.attributes("-transparentcolor", CARD["key"])
        except tk.TclError:
            pass                                      # not on Windows: square corners
        self.attributes("-alpha", 0.95)
        self.cv = tk.Canvas(self, bg=CARD["key"], highlightthickness=0, borderwidth=0)
        self.cv.pack()
        self.withdraw()
        self.update_idletasks()
        click_through(self)
        self.shown, self.text, self.hit, self.drawn, self.size = False, "", False, None, (0, 0)

    def _text(self, x, y, s, color, font, max_w=None):
        """Draw s at x (left), y (middle); cut to max_w with … if needed. -> width."""
        cv = self.cv
        i = cv.create_text(x, y, text=s, fill=color, font=font, anchor="w")
        width = lambda: (lambda b: b[2] - b[0] if b else 0)(cv.bbox(i))
        while max_w and width() > max_w and len(s) > 4:
            s = s[:-2].rstrip() + "…"
            cv.itemconfigure(i, text=s)
        return width()

    def _chip(self, x, y, s, colors, font):
        i = self.cv.create_text(x + 6, y, text=s, fill=colors[1], font=font, anchor="w")
        b = self.cv.bbox(i)
        w = (b[2] - b[0]) if b else 0
        bg = round_rect(self.cv, x, y - 8, x + w + 12, y + 8, 6, fill=colors[0], outline="")
        self.cv.tag_lower(bg, i)
        return w + 12

    def _draw(self, parts, hit, max_w):
        cv, P, L = self.cv, self.PAD + 4, self.LINE
        cv.delete("all")
        inner = max_w - P - self.PAD
        y, widths = 4 + L // 2, []
        # line 1: price pill + part name
        x = P
        if parts["price"]:
            x += self._chip(x, y, parts["price"], CARD["pill_hit" if hit else "pill_miss"], self.F_PRICE) + 6
        x += self._text(x, y, parts["part"], CARD["part"] if parts["price"] else CARD["dim"], self.F_PART,
                        max_w=inner - (x - P))
        widths.append(x)
        # line 2: details, then the chips: the full set's price, the outlook (on a line of their own if they don't fit)
        chips = [(parts["set"], CARD["set"])] if parts.get("set") else []
        if parts["outlook"]:
            chips.append((parts["outlook"][0], CARD["chips"].get(parts["outlook"][1], CARD["pill_miss"])))
        if parts["details"] or chips:
            if "set" not in parts:                   # (a prime part: they go on with the first line)
                y += L
                x = P
            if parts["details"]:
                x += self._text(x, y, "  ·  ".join(parts["details"]), CARD["detail"], self.F_DETAIL, max_w=inner)
            for t, colors in chips:
                probe = self.cv.create_text(0, -50, text=t, font=self.F_CHIP, anchor="w")
                b = self.cv.bbox(probe)
                self.cv.delete(probe)
                chip_w = ((b[2] - b[0]) if b else 0) + 12
                if x > P and x + 8 + chip_w > P + inner:
                    widths.append(x)
                    y += L
                    x = P
                elif x > P:
                    x += 8
                x += self._chip(x, y, t, colors, self.F_CHIP)
            widths.append(x)
        width = int(min(max(widths) + self.PAD, max_w))
        height = y + L // 2 + 4
        card = round_rect(cv, 1, 1, width - 1, height - 1, 8, fill=CARD["bg"], outline=CARD["edge"])
        stripe = cv.create_rectangle(3, 7, 6, height - 7, fill=CARD["hit" if hit else "miss"], outline="")
        cv.tag_lower(stripe)
        cv.tag_lower(card)
        cv.config(width=width, height=height)
        return width, height

    def show(self, x, y, parts, hit, max_w=320):
        """x: the centre of the name; y: just under it."""
        key = (repr(parts), hit, max_w)
        if key != self.drawn:
            self.size = self._draw(parts, hit, max_w)
            self.drawn = key
        self.text, self.hit = tag_text_from(parts), hit
        w, h = self.size
        self.geometry(f"{w}x{h}+{int(x - w / 2)}+{int(y)}")
        if not self.shown:
            self.deiconify()
            self.attributes("-topmost", True)
            self.shown = True

    def hide(self):
        if self.shown:
            self.withdraw()
            self.shown = False


def tag_text_from(parts):
    bits = [f"{parts['part']} {parts['price']}" if parts["price"] else parts["part"]] + parts["details"] + ([parts["set"]] if parts.get("set") else [])
    if parts["outlook"]:
        bits.append(parts["outlook"][0])
    return "  ·  ".join(bits)


class TradeWatch(tk.Frame, tk.Wm):
    """
    On its page, or in its own window (show_in): the same frame, so everything goes on when it moves.
    While on it reads two places on the screen, on its own thread (_loop): trade chat (core.look_at_chat) and the other player's
    side of a trade, or whatever screen with relics is there (core.read_trade). Two tabs (WATCH_VIEWS): who wants something you
    own, and every relic seen, the ones on screen now first, priced like Relics > All. Those get a label under their name (RelicTag),
    and their tab opens by itself. Both places are read whichever tab is open.
    Messages come back through the app's queue ('watch_read', 'watch_error', 'watch_rows', 'watch_prices').
    """

    def __init__(self, app):
        super().__init__(app.watch_page)
        self.app, self.own = app, False                  # own: in its own window (show_in)
        self.v_top = tk.BooleanVar(value=app.cfg.get("watch_top", True))
        body = self.body = ttk.Frame(self)
        body.pack(fill="both", expand=True)
        bar = ttk.Frame(body)
        bar.pack(fill="x")
        self.own_btns = ttk.Frame(bar)                   # (on the page these are at the top)
        ttk.Button(self.own_btns, text="Back to Reliquary", command=app.watch_to_page).pack(side="left", padx=(0, 6))
        ttk.Button(self.own_btns, text="Stop", command=app.stop_trade_watch).pack(side="left")
        self.b_clear = ttk.Button(bar, text="Clear", command=self._clear_chat)       # (_show_view)
        self.b_clear.pack(side="right", padx=(0, 6))
        Tooltip(self.b_clear, "Empty this list")
        self.b_opts = ttk.Button(bar, text="Options", command=self._toggle_options)
        self.b_opts.pack(side="right", padx=(0, 6), before=self.b_clear)
        Tooltip(self.b_opts, "What shows in the list, what your whisper says, how it sends, and where it looks on your screen")
        self.lbl = ttk.Label(bar, text="Starting…", font=ui_font(11, "bold"))
        self.lbl.pack(side="left")
        opts = self.opts = FilterBar(body, WATCH_HELP)   # (_show_bar)
        opts.configure(width=640)
        opts.pack(fill="x", pady=(6, 0))
        views, self.b_views = opts.box(), {}
        for view, (name, tip) in WATCH_VIEWS.items():
            b = self.b_views[view] = ttk.Button(views, text=name, width=len(name) + 5, style="Scope.TButton",
                                                command=lambda v=view: self.show_view(v))
            b.pack(side="left")
            Tooltip(b, tip)
        self.v_tags = tk.BooleanVar(value=app.cfg.get("watch_tags", True))
        shot = opts.box(show=False)                     # only there while it says something (_show_in_shots)
        self.lbl_shot = ttk.Label(shot, text="", style="Muted.TLabel")
        self.lbl_shot.pack(side="left")
        Tooltip(self.lbl_shot, "Reliquary has to see through this window to read what's behind it. Move it off there and it'll show up in your "
                               "screenshots again")
        self.v_beep = tk.BooleanVar(value=app.cfg.get("watch_beep", True))
        self.views_box, self.shot_box = views, shot
        self.bind("<Configure>", lambda e: self._show_in_shots() if e.widget is self else None, add="+")     # moved
        self.hidden = False                             # out of screen grabs (exclude_from_capture)
        self.blind = 0                                  # looks in a row without any text
        self.sel_relic, self._row_relic = None, {}       # the one you clicked: what's in it is right under it
        self.buy_table = ttk.Frame(body)                # the lists, and the options
        self.buy_table.pack(fill="both", expand=True, pady=(6, 0))
        self._build_buyers(app)
        self.table = ttk.Frame(self.list_box)
        tree = self.tree = app._tree(self.table, WATCH_COLS, groups=True, copyable=False)
        tree.configure(style="Buy.Treeview")
        tree.bind("<<TreeviewSelect>>", lambda e: self._pick_row())
        tree.bind("<<TreeviewOpen>>", lambda e: self._arrow(True))
        tree.bind("<<TreeviewClose>>", lambda e: self._arrow(False))
        tree.bind("<Button-1>", self._click_relic, add="+")
        tree.bind("<Double-1>", self._open_part)
        self.where_parts = {}                            # nobody showed it where to look yet
        for what, text, button in (("chat", WHERE_CHAT, "Pick chat…"), ("trade", WHERE_TRADE, "Pick trade window…")):
            f = self.where_parts[what] = ttk.Frame(self.list_box)
            ttk.Label(f, text=text, justify="left", wraplength=560).pack(anchor="w")
            ttk.Button(f, text=button, command=lambda w=what: app.pick_watch_area(w)).pack(anchor="w", pady=(8, 0))
        f = self.where_trade = ttk.Frame(self.list_box)  # (chat is read already: one line under the relics)
        ttk.Button(f, text="Pick trade window…", command=lambda: app.pick_watch_area("trade")).pack(side="right")
        ttk.Label(f, text=WHERE_TRADE_SHORT, style="Muted.TLabel").pack(side="left")
        self.list_box.columnconfigure(0, weight=1)
        self.list_box.rowconfigure(0, weight=1)
        self.lbl_seen = ttk.Label(body, text="", style="Muted.TLabel", wraplength=640, justify="left")
        self.lbl_seen.pack(fill="x", pady=(6, 0), side="bottom", before=self.buy_table)
        Tooltip(self.lbl_seen, lambda: "\n\n".join(f"{name}: {self.read_says[what]}" for what, name in (
            ("chat", "Chat"), ("trade", "Trade window")) if self.area(what) and self.read_says.get(what)), wrap=560)
        self._colour()
        style_plain(self, PALETTES[current_mode()])

        cfg = app.cfg
        self.picked_view = cfg.get("watch_view") if cfg.get("watch_view") in WATCH_VIEWS else "buyers"      # the tab you opened last
        self.view = "prices" if self.area("trade") and not self.area("chat") else self.picked_view
        self.turn_to, self.turned = False, False     # the relics are due to open; they did, by themselves
        self.in_trade, self.trade_at = False, 0      # are there relics on screen, and when there last were
        self.on_screen = []                          # those, a few seconds longer than they're there (_follow_trade)
        self.asks = False                            # where to look, instead of showing the list (_show_view)
        self.asked_me, self.asked_at = set(), 0      # relics in the private messages you have open, and when they last were in view
        self.buyers_say, self.read_says = "", {}     # the line at the top for the buyers; {what's read: the one at the bottom}
        self.found, self.relics, self.lines = [], [], None               # the trade: its relics and prime parts, and what was read
        self.full_sets = {}                          # the full prime sets in it: {set slug: its parts' slugs}
        self.parts_known, self.sets_known, self.parts_for = {}, {}, None      # (_parts_known)
        self.ranked_known, self.ranked_for = {}, None                         # (_ranked_known)
        self.by_name = {}                            # {relic: its row with prices}
        self.price_key = None                        # the trade's relic names being priced (sorted: order doesn't matter)
        self.memory = {"chat": [], "trade": []}      # names read so far (core.look_at_chat, core.read_trade)
        self.seen = {}                               # chat: (relic, refinement) -> what was read, oldest first
        self.asked = set()                           # chat: relic names already sent off to be priced
        self.chat_stop = threading.Event()           # chat: its fetches add up instead of replacing each other
        # what's in chat is priced by one thread, one batch at a time (_price_later)
        self.chat_lock, self.chat_pending, self.chat_worker = threading.Lock(), {"items": [], "relics": [], "parts": []}, None
        self.buys, self.buy_prices = [], {}          # Buyers: who wants what (last post last), {slug: (price, max)}
        self.buy_asked, self.sel_buy, self.sel_want = set(), None, None      # the line you clicked: buyer, one thing
        self.buy_again = []                          # row ids of buyers who posted again: they go to the bottom
        self.buy_n, self.buy_slots = 0, []           # the lines from top to bottom: row ids, '-3' = an empty place
        self.buy_gap_at = time.monotonic()           # when the first empty place came
        self.mouse_at = 0                            # when the mouse last moved over the list
        self.buy_cells, self.buy_kids, self.buy_rows = {}, {}, {}       # what each row shows, {row: (buyer, thing)}
        self.buy_sent, self.buy_heard = set(), {}    # {(who, thing)} whispered, and when it was last asked for
        self.clock, self.clock_at = 0, time.monotonic()                 # seconds chat was being read
        self.buy_list = []                           # who the send key whispers, next first: {"n", "b": buyer, "keys"}
        self.whispers, self.whisper_n = {}, 0        # {number: that}, kept until it's sent: also if just taken off
        self.click_n = 0                             # Send right away: clicks so far
        self.book, self.book_for, self.book_at = None, None, 0   # what you own (core.BuyerBook), when it was read
        self.restock = False                         # you traded, or your inventory was read again: look at it now (_book)
        self.recount = False                         # what you own changed: count the lines again (_count_again)
        self.rivens_asked = False
        self.old_note = None                         # the note that a copied message is old (_warn_old)
        self.tags = []                               # RelicTag windows, reused
        self.reader = core.ScreenReader()
        self.reader.skip = []                        # where our own labels are (_note_labels)
        if app.cfg.get("watch_exact"):               # chat could be read exactly here before: while it's closed, no slow tries
            self.reader.exact = True
        self.learning = False                        # learning from chat (_set_learner)
        self.stop_evt = threading.Event()
        self.fetch_stop = threading.Event()
        self.sized = False
        self.show_in(bool(app.cfg.get("watch_own")))
        self._show_view()
        self._draw()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _colour(self):
        """The colours that don't come from a style: again when the theme changes."""
        p = PALETTES[current_mode()]
        self.tree.tag_configure("hit", foreground=p["green"])
        self.tree.tag_configure("now", background=mix(p["field"], p["accent"], 0.15))
        self.tree.tag_configure("part", background=self._card_back())
        self.tree.tag_configure("stripe", background=p["band"])
        self.buy_tree.tag_configure("none", foreground=p["grey"])       # (a good or bad price has its own colour: _draw_colours)
        self.buy_tree.tag_configure("new", background=mix(p["field"], p["accent"], 0.15))
        self.buy_tree.tag_configure("stripe", background=p["band"])
        self.buy_tree.tag_configure("great", background=mix(p["field"], p["green"], 0.15))
        self.buy_tree.tag_configure("dear", background=mix(p["field"], p["tier40"], 0.25))
        self.buy_tree.tag_configure("card", background=self._card_back())
        for lbl, color in self.tinted:
            lbl.config(foreground=p[color])
        for card in self.cards:
            self._colour_card(card)

    def show_in(self, own):
        """On its page, or in its own window, at the place and size that had the last time."""
        if self.hidden:                                  # (the window it's in now)
            exclude_from_capture(self._window(), False)
            self.hidden = False
        if own and not self.own:
            self.pack_forget()
            self.wm_manage(self)
            self.withdraw()                              # (not seen before it's in its place)
            self.own = True
            self.title("Reliquary - Trade Watch")
            self.attributes("-topmost", bool(self.v_top.get()))
            self.protocol("WM_DELETE_WINDOW", self.app.stop_trade_watch)
            self.geometry(self.app.cfg.get("watch_pos") or "")
            self._fit_window()
            self.own_btns.pack(side="right", padx=(0, 6))
            self.deiconify()
            dark_titlebar(self, current_mode() == "dark")
        elif not own:
            if self.own:
                self._keep_place()
                self.wm_forget(self)
            self.own = self.sized = False
            self.own_btns.pack_forget()
            self.pack(fill="both", expand=True)
        self.body.configure(padding=8 if own else 0)
        self._show_bar()
        self.after(300, self._show_in_shots)

    def _window(self):
        """The window it's in."""
        return self if self.own else self.app

    def _fit_window(self):
        """Its own window: the size you gave it."""
        if self.own and not self.sized:
            self.geometry(self.app.cfg.get("watch_buyers_size") or BUY_SIZE)
        self.sized = self.own

    def _keep_place(self):
        """Remember where its own window is, and how big."""
        try:
            self.app.cfg["watch_pos"] = f"+{self.winfo_x()}+{self.winfo_y()}"
            self._keep_size()
            self.app.save_cfg()
        except tk.TclError:
            pass

    def _build_buyers(self, app):
        """The list of buyers, what its colours mean, and who the send key whispers. What you set
        once is under Options (_lay_out)."""
        cfg, tree_box = app.cfg, self.buy_table
        p, key = PALETTES[current_mode()], app._autopost_labels()["next"]
        kinds = self.kinds_box = self.opts.box(show=False)       # lit = you see those (_show_bar)
        main = self.buy_main = ttk.Frame(tree_box)
        side, self.side_groups = ttk.Frame(main), []
        self.side = side

        def section(title):
            """A part of the options, with a small title and a line."""
            f = ttk.Frame(side)
            head, box = ttk.Frame(f), ttk.Frame(f)
            ttk.Label(head, text=title, style="Group.TLabel").pack(side="left")
            ttk.Frame(head, height=1, style="Rule.TFrame").pack(side="left", fill="x", expand=True, padx=(10, 0))
            head.pack(fill="x", pady=(0, 8))
            box.pack(fill="x")
            self.side_groups.append(f)
            return box
        bar = FilterBar(section("IN THE LIST"), BUY_FILTER_HELP)
        bar.pack(fill="x")
        extra = bar.box()

        def chip(box, var, text, tip, hides=False):
            """hides: the setting is to leave them out, so it's lit when that's off."""
            c = ttk.Checkbutton(box, text=text, variable=var, command=self._filter_buyers, style="Chip.TCheckbutton",
                                takefocus=False, onvalue=not hides, offvalue=hides)
            c.pack(side="left", padx=(0, 4))
            Tooltip(c, tip + ". Lit = you see them, click to hide them", delay=BUY_TIP_MS)
        ttk.Label(kinds, text="Show").pack(side="left", padx=(0, 8))
        self.v_kinds = {}
        off = cfg.get("watch_kinds_off") or []
        for group, label in core.WANT_GROUPS.items():
            v = self.v_kinds[group] = tk.BooleanVar(value=group not in off)
            chip(kinds, v, label, f"People who want {label.lower() if group != 'other' else 'anything else'}")
        ttk.Label(extra, text="Also").pack(side="left", padx=(0, 8))
        self.v_mine_only = tk.BooleanVar(value=cfg.get("watch_mine_only", True))
        chip(extra, self.v_mine_only, "Things I don't have", "People who want stuff you don't have, in grey", True)
        self.v_hide_single = tk.BooleanVar(value=cfg.get("watch_hide_single", False))
        chip(bar.box(), self.v_hide_single, "Mods/arcanes I have 1 of",
             "Shows mods and arcanes even if you'd be selling your only one. Ones in a build count, so if you have a second one it always shows. "
             "Same for your only maxed arcane, unless your R0 ones can make another", True)
        self.v_hide_low = tk.BooleanVar(value=cfg.get("watch_hide_low", False))
        chip(bar.box(), self.v_hide_low, "Lowballs",
             f"People offering {1 - BUY_LOWBALL:.0%} or more under Worth. If they don't say a price it doesn't count as one", True)
        self.v_only, self.v_hide = (tk.StringVar(value=cfg.get(k) or "") for k in ("watch_only", "watch_hide"))
        for label, v, tip in (("Only show", self.v_only, "Only shows lines with one of these words, e.g.  saryn, arcane"),
                              ("Never show", self.v_hide, "Hides these. Items, types or buyers, with a comma between them, e.g.  magistar riven, "
                                                          "some_buyer. You can also right-click a line to add it here")):
            words = bar.box()
            ttk.Label(words, text=label).pack(side="left")
            e = ttk.Entry(words, textvariable=v, width=16)
            e.pack(side="left", padx=(6, 0))
            Tooltip(e, tip)
            v.trace_add("write", lambda *_: self._filter_buyers())
        row = bar.box()                                  # expensive things (_dear)
        self.v_dear = tk.StringVar(value=str(cfg.get("watch_dear", BUY_DEAR)))
        lbl = ttk.Label(row, text="Purple from")
        lbl.pack(side="left", padx=(0, 6))
        sp = ttk.Spinbox(row, from_=0, to=1000, increment=5, textvariable=self.v_dear, width=4)
        sp.pack(side="left")
        ttk.Label(row, text="p").pack(side="left", padx=(2, 0))
        for w in (lbl, sp):
            Tooltip(w, "They want something you have that's worth this much or more. If they didn't say a price the whole line is purple, if they "
                       "did it's only the name and Worth. 0 = off")
        self.v_dear.trace_add("write", lambda *_: self._dear_changed())

        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(0, weight=1)
        self.list_box = ttk.Frame(main)
        self.list_box.grid(row=0, column=0, sticky="nsew")
        legend = self.legend = FilterBar(self.list_box)  # what the colours mean, under the buyers (_show_view)
        row, self.tinted = legend.box(), []              # (tinted: _colour)
        ttk.Label(row, text="Their offer:", style="Muted.TLabel").pack(side="left")
        for rank, text, tip in (("Great", "★ Great", f"{core.RATE_GREAT[0]:.0%} or more over Worth"),
                                ("Good", "Good", f"{core.RATE_GOOD[0]:.0%} or more over Worth"),
                                ("OK", "OK", "About Worth"), ("Bad", "Bad", "Under Worth")):
            lbl = ttk.Label(row, text=text, foreground=p[core.DEAL_COLORS[rank]], font=ui_font(9, "bold"))
            lbl.pack(side="left", padx=(8, 0))
            Tooltip(lbl, tip)
            self.tinted.append((lbl, core.DEAL_COLORS[rank]))
        self.lbl_green, self.lbl_dear, lbl = (ttk.Label(legend.box(), text=text, foreground=p[color]) for text, color in (
            ("", "green"), ("", "tier40"), ("Orange: over 3 min old", "orange")))
        for w in (self.lbl_green, self.lbl_dear, lbl):
            w.pack(side="left", padx=(8, 0))
        self.tinted += [(self.lbl_green, "green"), (self.lbl_dear, "tier40"), (lbl, "orange")]
        Tooltip(self.lbl_green, "They didn't say a price, and it's worth your min or more ('Worth at least' on the Relics and Prime Parts pages)")
        Tooltip(self.lbl_dear, "Expensive stuff you have. Pick how much counts as expensive under Options")
        self.lbl_list = ttk.Label(self.list_box, text="", justify="left")     # (_show_list)

        tree_box = self.buy_box = ttk.Frame(self.list_box)
        box = section("YOUR WHISPER")
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Label(row, text="Message").pack(side="left")
        self.v_say = tk.StringVar(value=cfg.get("whisper_text") or core.WHISPER_TEXT)
        e = ttk.Entry(row, textvariable=self.v_say, width=34)
        e.pack(side="left", padx=(6, 0), fill="x", expand=True)
        Tooltip(e, "What you say. {items} gets swapped for the stuff they want, e.g.  Hey, I have {items}, still buying?")
        prices = FilterBar(box, WHISPER_PRICE_HELP)
        prices.pack(fill="x", pady=(6, 0))
        self.v_say_price = tk.BooleanVar(value=cfg.get("whisper_prices", True))
        self.v_boost, self.v_least, self.v_high_pct, self.v_high_least = (
            tk.StringVar(value=str(n)) for n in (cfg.get("whisper_boost") or 0, cfg.get("whisper_least", BUY_LEAST),
                                                 cfg.get("whisper_high", BUY_HIGH), cfg.get("whisper_high_least", BUY_HIGH_LEAST)))
        for name, pct, least, tip in (("Your price", self.v_boost, self.v_least, "20 turns 50p into 60p"),
                                      ("Scam price", self.v_high_pct, self.v_high_least, "The same, for the Scam buttons")):
            f = prices.box()
            for v, most, step, before, after, more in (
                    (pct, 300, 5, f"{name} = Worth +", "%", f"{tip}. Only if the buyer doesn't say a price"),
                    (least, 100, 1, ", at least +", "p", "For cheap stuff, 20% of 8p is next to nothing. Doesn't do anything if the % is 0")):
                ttk.Label(f, text=before, width=-18 if v is pct else 0).pack(side="left", padx=(0, 4))      # (in line)
                sp = ttk.Spinbox(f, from_=0, to=most, increment=step, textvariable=v, width=4)
                sp.pack(side="left")
                Tooltip(sp, more)
                ttk.Label(f, text=after).pack(side="left", padx=(2, 0))
        self.v_round = tk.StringVar(value=WHISPER_ROUND.get(cfg.get("whisper_round") or 0, WHISPER_ROUND[0]))
        last = prices.box()
        app._pick(last, self.v_round, list(WHISPER_ROUND.values()), self._whisper_options,
                  "Rounds your price after adding the rest. If the buyer said a price it stays the same")
        app._tick(last, self.v_say_price, "Say the price", self._whisper_options,
                  "If you untick it, your whisper only says what you have").pack_configure(padx=(14, 0))
        for v in (self.v_say, self.v_boost, self.v_least, self.v_high_pct, self.v_high_least):
            v.trace_add("write", lambda *_: self._whisper_options())

        box = section("SENDING")
        self.v_whisper = tk.BooleanVar(value=False)      # off each time: the key then sends the Trade Chat messages
        self.c_whisper = ttk.Checkbutton(box, text=f"{key} sends my list", variable=self.v_whisper, command=self._whisper_mode)
        self.c_whisper.pack(anchor="w", side="bottom", pady=(6, 0))
        Tooltip(self.c_whisper, f"Every time you press {key} in game it whispers the next buyer on your list (press Add on a line to add them). "
                                f"Turns on by itself when you add the first one. Untick it and {key} sends your Trade Chat messages again")
        self.v_now = tk.BooleanVar(value=cfg.get("whisper_now", True))
        self.c_now = ttk.Checkbutton(box, text="Send right away", variable=self.v_now, command=self._now_mode)
        self.c_now.pack(anchor="w")
        Tooltip(self.c_now, "Send whispers that buyer right away in Warframe, then comes back here. If you untick it, the button is Add: it puts "
                            f"them on your list and {key} in game sends it")
        box = section("READING THE SCREEN")
        row = ttk.Frame(box)
        row.pack(fill="x")
        for what, text, tip in (("chat", "Pick chat…", "Show it again where the messages in chat are"),
                                ("trade", "Pick trade window…", "Show it again where the other player's relics are in a trade")):
            b = ttk.Button(row, text=text, command=lambda w=what: app.pick_watch_area(w))
            b.pack(side="left", padx=(0, 6))
            Tooltip(b, tip)
        ticks = FilterBar(box)
        ticks.pack(fill="x", pady=(6, 0))
        app._tick(ticks, self.v_beep, "Beep", self._apply_options, "A sound when someone new wants something you have")
        app._tick(ticks, self.v_tags, "Labels in the trade", self._apply_options,
                  "Shows the price and more right under each relic in the trade window")
        self.c_top = app._tick(row, self.v_top, "Always on top", self._pin, "Keeps this window in front of the game")      # (_show_bar)
        self.shape, self.opts_open = None, False
        self._lay_out(0)
        main.bind("<Configure>", lambda e: self._lay_out(e.width, e.height))
        tree = self.buy_tree = app._tree(tree_box, BUY_COLS, groups=True, copyable=False)
        tree.configure(height=10, style="Buy.Treeview")
        tree._most, tree._give_way = BUY_MOST, ("time",)
        for cid in ("copy", "scam"):
            tree.column(cid, anchor="center")            # (so the button covers the price under it)
            tree.heading(cid, anchor="center")
        self._list_heads()
        tree.bind("<<TreeviewSelect>>", lambda e: self._pick_buyer())
        tree.bind("<<TreeviewClose>>", lambda e: self._arrow_closed())
        self.card_opened = set()                         # the lines that a click opened: closed again with their message
        self.pick_n, self.moved_at = 0, 0                # counts your clicks; when the lines last moved because one closed (_only_one)
        self.shut = ("", 0)                              # (the line you closed with its arrow, when)
        self.cards = [self._new_card()]                  # the message under the line you clicked, and before it earlier ones (_put_card)
        self.lbl_buyer, self.lbl_whisper = self.cards[-1]["text"], self.cards[-1]["whisper"]
        tree.bind("<Button-1>", self._click_list, add="+")
        tree.bind("<Double-1>", self._double_click)
        tree.bind("<Button-3>", self._buyer_menu)
        self.buy_missing, self.grey, self.grey_due = {}, [], False      # {row id: names you don't have}, their labels
        self.buy_names = {}                              # {row id: (what Wants says, its names)}
        self.buy_worths = {}                             # {row id: Worth of a line about several things, all of it}
        self.buy_dear = {}                               # {row id: (how much it stands out (_dear), the expensive names, all of them?)}
        self.buy_good, self.colours = {}, []             # {row id: {column: the offer's rank, 'hit' for Worth, 'old' for Time}}, their labels
        self.row_btns, self.row_down, self.copied = {}, None, None      # {(row id, column): button}, what's pressed / copied
        tree.configure(yscrollcommand=lambda *a: (tree._scrolled(*a), self._grey_soon()))
        self.bind("<Motion>", self._mouse_moved, add="+")
        for event in ("<<TreeviewSelect>>", "<<TreeviewOpen>>", "<<TreeviewClose>>", "<Configure>", "<B1-Motion>",
                      "<ButtonRelease-1>"):              # (the last two: a column dragged wider, a click on a title)
            tree.bind(event, lambda e: self._grey_soon(), add="+")

    def _lay_out(self, width, height=0):
        """The options, while they're open. Wide window: beside the list. Tall one: under it. Small one: in its place."""
        shape = "wide" if width >= BUY_WIDE else "tall" if height >= BUY_TALL and width >= BUY_TALL_WIDE else "small"
        if shape == self.shape:
            return
        if (shape == "tall") != (self.shape == "tall") and self.shape:
            for tree in (self.buy_tree, self.tree):
                tree.configure(style="BuyTall.Treeview" if shape == "tall" else "Buy.Treeview")
        self.shape = shape
        self._show_options()

    def _toggle_options(self):
        self.opts_open = not self.opts_open
        self._show_options()

    def _show_options(self):
        wide, side = self.shape == "wide", self.side
        self.b_opts.config(text="Close options" if self.opts_open else "Options")
        side.grid_forget()
        self.list_box.grid(row=0, column=0, sticky="nsew")
        self.buy_main.columnconfigure(1, minsize=BUY_SIDE if wide and self.opts_open else 0)
        if not self.opts_open:
            return
        for n, f in enumerate(self.side_groups):         # (beside the list there's room for one column)
            f.grid(row=n if wide else n // 2, column=0 if wide else n % 2, sticky="new", pady=(0, 22),
                   padx=(0, 28) if not wide and n % 2 == 0 else 0)
        side.columnconfigure(0, weight=1, uniform="" if wide else "half")
        side.columnconfigure(1, weight=0 if wide else 1, uniform="" if wide else "half")
        if self.shape == "small":
            self.list_box.grid_forget()
        side.grid(row=int(self.shape == "tall"), column=int(wide), sticky="nsew", padx=(18 * wide, 0), pady=(8 if wide else 16, 0))

    def _grey_soon(self):
        """Something in the Buyers list moved: put the grey names and the buttons back in place, once everything else is
        done."""
        if not self.grey_due:
            self.grey_due = True
            self.app.after_idle(self._draw_grey)

    def _draw_grey(self):
        """The things a buyer wants that you don't have, in grey behind the ones you have. A table can only give a whole
        row one colour, so these are labels on top of it."""
        self.grey_due = False
        tree = self.buy_tree
        if not tree.winfo_exists():
            return
        p, used = PALETTES[current_mode()], 0
        if not self.grey:                                # (makes the fonts too)
            self.grey.append(self._grey_label())
        room = tree.column("want", "width") - 8          # (4: a cell's own margin)
        for i, (text, names) in self.buy_names.items():  # names that don't fit are counted, not cut off halfway
            if tree.exists(i):
                left = room - (self.grey_font.measure(f" +{len(self.buy_missing[i])}") if i in self.buy_missing else 0)
                fits = lambda t: self.grey_font.measure(t) <= left
                text = text if fits(text) else core.names_that_fit(names, fits) or text
                if tree.set(i, "want") != text:
                    tree.set(i, "want", text)
        room = tree.column("worth", "width") - 8
        for i, text in self.buy_worths.items():          # the same for their prices: '15p, 8p +2'
            if text and tree.exists(i):
                font = self.bold_font if "worth" in self.buy_good.get(i, ()) else self.grey_font
                fits = lambda t: font.measure(t) <= room
                text = text if fits(text) else core.names_that_fit(text.split(", "), fits) or text
                if tree.set(i, "worth") != text:
                    tree.set(i, "worth", text)
        for i in tree.get_children(""):
            names = self.buy_missing.get(i)
            box = tree.bbox(i, "want") if names else None
            if not box:                                  # nothing missing, or scrolled out of view
                continue
            if used == len(self.grey):
                self.grey.append(self._grey_label())
            lbl, font = self.grey[used], self.grey_font
            x, y, w, h = box
            start = 4 + font.measure(tree.set(i, "want"))
            text = core.missing_text(names, lambda t: start + font.measure(t) <= w - 4)
            start = max(4, min(start, w - 4 - font.measure(text)))
            back, great = self._row_back(i), {"great", "dear"} & set(tree.item(i, "tags") or ())
            lbl.config(text=text, background=back,
                       foreground=mix(p["select"], p["select_fg"], 0.6) if back == p["select"] else
                       mix(back, p["fg"], 0.6) if great else p["grey"])
            lbl.place(x=x + start, y=y, height=h)
            used += 1
        for lbl in self.grey[used:]:
            lbl.place_forget()
        self._draw_colours()
        self._draw_buttons()
        for card in self.cards:                          # on the empty rows that are there for it
            box = tree.bbox(card["rows"][0]) if card["rows"] and tree.exists(card["rows"][0]) else None
            if box:
                card["box"].place(x=0, y=box[1], relwidth=1, height=box[3] * len(card["rows"]))
            else:
                card["box"].place_forget()

    # ---- what a buyer wrote, right under their line

    @staticmethod
    def _card_back():
        p = PALETTES[current_mode()]
        return mix(p["field"], p["select"], 0.4)

    def _new_card(self):
        """The message of one buyer: a small panel on top of the table, over empty rows under their line."""
        box = tk.Frame(self.buy_tree)
        edge = tk.Frame(box, width=3)
        edge.pack(side="left", fill="y")
        text, whisper = (tk.Label(box, text="", justify="left", anchor="w", font=ui_font(10), padx=0, pady=0) for _ in range(2))
        text.pack(fill="x", padx=(BUY_CARD_LEFT, 12), pady=(6, 0))
        whisper.pack(fill="x", padx=(BUY_CARD_LEFT, 12), pady=(3, 0))
        box.bind("<MouseWheel>", lambda e: self.buy_tree.event_generate("<MouseWheel>", x=5, y=5, delta=e.delta))
        for lbl in (text, whisper):
            lbl.bind("<MouseWheel>", lambda e: self.buy_tree.event_generate("<MouseWheel>", x=5, y=5, delta=e.delta))
        card = {"box": box, "edge": edge, "text": text, "whisper": whisper, "line": "", "rows": []}
        self._colour_card(card)
        return card

    def _colour_card(self, card):
        p, back = PALETTES[current_mode()], self._card_back()
        for part, color in (("box", back), ("edge", p["accent"]), ("text", back), ("whisper", back)):
            card[part].config(background=color)
        card["text"].config(foreground=p["fg"])
        card["whisper"].config(foreground=mix(back, p["fg"], 0.6))

    def _picked_row(self):
        """The row of the line you clicked, or ''."""
        rows = [i for i, (b, key) in self.buy_rows.items() if b is self.sel_buy and key in (None, self.sel_want)] if self.sel_buy else []
        return next((i for i in rows if self.buy_tree.exists(i) and self.buy_rows[i][1] == self.sel_want), rows[0] if rows else "")

    def _put_card(self, picked=False):
        """Make room under the line you clicked and show the message there. picked: you clicked it just now.
        The one before closes a moment later (_only_one): at once, a double click could land on the next buyer."""
        tree, line, card = self.buy_tree, self._picked_row(), self.cards[-1]
        if card["line"] and card["line"] != line:
            if line and tree.exists(card["line"]):
                self.cards.append(self._new_card())
                new = self.cards[-1]
                for k in ("text", "whisper"):            # (the last one is the one that changes: _show_buyer)
                    new[k].config(text=card[k].cget("text"))
                    card[k].config(text=card["said"][k])
                card, self.lbl_buyer, self.lbl_whisper = new, new["text"], new["whisper"]
            else:
                self._close_card(card)
        for old in self.cards[:-1]:                      # (gone, or its rows went when the things in the line changed)
            old["rows"] = [i for i in old["rows"] if tree.exists(i)]
        if not line:
            self._only_one(self.pick_n)
            return self._grey_soon()
        room, tall = max((tree.winfo_width() or 0) - BUY_CARD_LEFT - 30, 300), 14
        for k in ("text", "whisper"):
            card[k].config(wraplength=room)
            tall += (card[k].winfo_reqheight() or 0) + 1
        high = BUY_ROW_TALL if self.shape == "tall" else BUY_ROW
        rows = [f"{line}/m{n}" for n in range(max(1, -(-tall // high)))]
        root = line.partition("/")[0]
        for i in set(card["rows"]) - set(rows):
            if tree.exists(i):
                tree.delete(i)
        at = 0 if line == root else [i for i in tree.get_children(root) if i not in rows].index(line) + 1
        for n, i in enumerate(rows):
            if not tree.exists(i):
                tree.insert(root, at + n, iid=i, tags=("card",), values=("",) * len(BUY_COLS))
            elif tree.index(i) != at + n:
                tree.move(i, root, at + n)
        card.update(line=line, rows=rows, said={k: card[k].cget("text") for k in ("text", "whisper")})
        if picked:
            if not tree.item(root, "open") and not (self.shut[0] == root and time.monotonic() - self.shut[1] < 0.2):
                self.card_opened.add(root)
                tree.item(root, open=True)
        if picked or len(self.cards) > 1:
            self.pick_n += picked
            see = rows[-1] if picked and tree.item(root, "open") else ""
            self.app.after(BUY_SEE_MS, lambda n=self.pick_n: self._only_one(n, see))
        self._grey_soon()

    def _only_one(self, n, see=""):
        """Close every line but the one you clicked, message and things in it, also one you opened with its arrow. The list
        scrolls along, so the line you clicked stays under the mouse if it can. n: the click it's for, nothing if you clicked
        again since. see: a row to scroll into view."""
        tree = self.buy_tree
        if n != self.pick_n or tree.winfo_exists() == 0:
            return
        line = self._picked_row()
        box = tree.bbox(line) if line else None
        for old in self.cards[:-1]:
            self._close_card(old)
            old["box"].destroy()
        self.cards = self.cards[-1:]
        for i in tree.get_children("") if line else ():
            if i != line.partition("/")[0] and tree.item(i, "open"):
                self.card_opened.discard(i)
                tree.item(i, open=False)
        if box:
            tree.update_idletasks()
            now = tree.bbox(line)
            if now and now[1] != box[1]:
                tree.yview_scroll(round((now[1] - box[1]) / box[3]), "units")
                tree.update_idletasks()
                now = tree.bbox(line)
                if not now or now[1] != box[1]:          # (it was too near the top)
                    self.moved_at = time.monotonic()
        if see:
            self._see_card(see)
        self._grey_soon()

    def _arrow_closed(self):
        """You closed a line with its arrow. Tk says next that you clicked it, which would open it again (_put_card)."""
        self.shut = self.buy_tree.focus(), time.monotonic()
        self.card_opened.discard(self.shut[0])

    def _close_card(self, card):
        tree, root = self.buy_tree, card["line"].partition("/")[0]
        rows = [i for i in card["rows"] if tree.exists(i)]
        if rows:
            tree.delete(*rows)
        card.update(line="", rows=[])
        if root in self.card_opened and root not in {i.partition("/")[0] for i in [self._picked_row()] + [c["line"] for c in self.cards]}:
            self.card_opened.discard(root)
            if tree.exists(root):
                tree.item(root, open=False)              # as it was before you clicked it
        card["box"].place_forget()

    def _see_card(self, row):
        """The line you clicked was at the bottom of the list: scroll its message into view (not at once: it may be a double
        click)."""
        if self.buy_tree.winfo_exists() and self.buy_tree.exists(row):
            self.buy_tree.see(row)

    def _row_back(self, i):
        """The background colour a row has."""
        p, tags = PALETTES[current_mode()], self.buy_tree.item(i, "tags") or ()
        return p["select"] if i in self.buy_tree.selection() else mix(p["field"], p["tier40"], 0.25) if "dear" in tags else \
            mix(p["field"], p["green"], 0.15) if "great" in tags else \
            mix(p["field"], p["accent"], 0.15) if "new" in tags else p["band"] if "stripe" in tags else p["field"]

    def _draw_colours(self):
        """The price that makes a line good or bad, in green or red: what they offer, or Worth if they name no price. Time
        (or who, when there's no room for it) is orange when the message is old. The rest stays plain, so it reads easily.
        Labels on top of the table, like the grey names."""
        tree, p, used = self.buy_tree, PALETTES[current_mode()], 0
        shown = self.app._shown_cols(tree)
        for i, cells in self.buy_good.items():
            for cid, look in cells.items():
                if look == "old" and cid not in shown:   # no room for Time: the buyer's name instead
                    cid = "who"
                box = tree.bbox(i, cid) if cid in shown and tree.exists(i) else None
                if not box or box[1] + box[3] > (tree.winfo_height() or 1e9):       # (half in view: no text on it either)
                    continue
                if used == len(self.colours):
                    self.colours.append(self._grey_label())
                x, y, w, h = box
                back = self._row_back(i)
                lbl, text = self.colours[used], str(tree.set(i, cid))
                lbl.config(text=text, anchor="e" if look != "old" else "center" if cid == "time" else "w",
                           font=self.grey_font if cid == "who" else self.bold_font)
                if look == "Great":                      # filled
                    wide = min(self.bold_font.measure(text) + 12, w)
                    lbl.config(foreground=p["fg"], background=mix(back, p["green"], 0.4), padx=5)
                    lbl.place(x=x + w - wide, y=y + 4, width=wide, height=h - 8)
                else:
                    color = "orange" if look == "old" else core.DEAL_COLORS.get(look, "green")
                    lbl.config(foreground=p[color], background=back, padx=0 if cid == "time" else 3)
                    lbl.place(x=x, y=y, width=w, height=h)
                used += 1
        used = self._draw_dear(used, shown)
        for lbl in self.colours[used:]:
            lbl.place_forget()

    def _draw_dear(self, used, shown):
        """The expensive things (_dear) in purple: their names and Worth. Worth is filled, solid if no price is named and
        lighter if one is, and only purple text behind a bad offer: there the red says enough. used: labels taken so far."""
        tree, p = self.buy_tree, PALETTES[current_mode()]
        for i, (level, names, every) in self.buy_dear.items():
            for cid in ("want", "worth"):
                box = tree.bbox(i, cid) if cid in shown and tree.exists(i) else None
                if not box or box[1] + box[3] > (tree.winfo_height() or 1e9):
                    continue
                x, y, w, h = box
                back, text, spots = self._row_back(i), str(tree.set(i, cid)), []       # [(text, its x, its width, font)]
                if cid == "want":
                    font = self.grey_font
                    for at in filter(None, (core.name_spot(text, name) for name in names)):
                        spots.append((text[at[0]:at[1]], x + 4 + font.measure(text[:at[0]]), font.measure(text[at[0]:at[1]]), font))
                else:                                    # the first ones, like the names: '60p' of '60p, 8p +2'
                    font = self.bold_font if every else self.grey_font
                    head = text if every else ", ".join(re.sub(r" \+\d+$", "", text).split(", ")[:len(names)])
                    wide = font.measure(head) + 10
                    end = x + w if every else x + w + 1 - font.measure(text) + font.measure(head)
                    spots.append((head, max(x, end - wide), min(wide, w), font))
                for text, left, wide, font in spots:
                    if used == len(self.colours):
                        self.colours.append(self._grey_label())
                    lbl, fill = self.colours[used], cid == "worth" and level > 1
                    lbl.config(text=text, font=font, anchor="center" if cid == "worth" else "w", padx=0,
                               foreground=p["field"] if fill and level > 2 else p["fg"] if fill else mix(p["tier40"], p["fg"], 0.3),
                               background=p["tier40"] if fill and level > 2 else mix(back, p["tier40"], 0.35) if fill else back)
                    lbl.place(x=left, y=y + 4 * fill, width=min(wide, x + w - left), height=h - 8 * fill)
                    used += 1
        return used

    def _draw_buttons(self):
        """The buttons on each line: Copy and Send (or Add) for your price, the same for the Scam price. A table can't hold buttons,
        so they're on top of it, over their columns."""
        tree, seen = self.buy_tree, set()
        shown = self.app._shown_cols(tree)
        for i, target in self.buy_rows.items():
            for cid in ("copy", "list", "scam", "slist"):
                text = str(tree.set(i, cid)) if cid in shown and tree.exists(i) else ""
                box = tree.bbox(i, cid) if text else None
                if not box or box[1] + box[3] > (tree.winfo_height() or 1e9):       # nothing you have, no higher price to ask, not in view
                    continue
                b = self.row_btns.get((i, cid))
                if b is None:
                    b = self.row_btns[i, cid] = self._row_button(i, cid)
                x, y, w, h = box
                gap = 12 if cid == "scam" else 3         # (a bit away from the first two)
                if self.copied == (target[0]["id"], target[1], cid):
                    text = "Copied ✓"
                b.config(text=text, style="RowOn.TButton" if text.isdigit() else "Row.TButton")
                b.place(x=x + gap, y=y + 3, width=w - gap - (0 if cid in ("copy", "scam") else 3), height=h - 6)
                seen.add((i, cid))
        for k in set(self.row_btns) - seen:
            self.row_btns.pop(k).destroy()

    def _row_button(self, iid, cid):
        """One of _draw_buttons' buttons. It's for the buyer that was on the line when the mouse went down."""
        tree = self.buy_tree
        b = ttk.Button(tree, takefocus=False, command=lambda: self._row_clicked(cid))
        b.bind("<ButtonPress-1>", lambda e: self._row_pressed(iid), add="+")
        b.bind("<Double-1>", lambda e: "break")          # (a second click does nothing: not off the list again)
        Tooltip(b, lambda: self._button_tip(iid, cid), delay=BUY_TIP_MS)

        def menu(e):
            e.x, e.y = e.x + b.winfo_x(), e.y + b.winfo_y()
            self._buyer_menu(e)
        b.bind("<Button-3>", menu)
        b.bind("<MouseWheel>", lambda e: tree.event_generate("<MouseWheel>", x=e.x + b.winfo_x(), y=e.y + b.winfo_y(),
                                                             delta=e.delta))
        return b

    def _mouse_moved(self, e):
        """Over one of the lists, or something on top of it (buttons, prices)?"""
        if str(e.widget).startswith((str(self.buy_tree), str(self.tree))):
            self.mouse_at = time.monotonic()

    def _button_tip(self, iid, cid):
        """What one of a line's buttons does: the whisper it copies, or that the send key will send."""
        b, key = self.buy_rows.get(iid) or (None, None)
        wants = self._wants_on(b, key) if b else []
        if not wants:
            return ""
        line = self._whisper_for(b, wants, {w["key"] for w in wants} if cid in ("scam", "slist") else ())
        if cid in ("copy", "scam"):
            left = "" if key else self._left_out(b)
            return f"Copy this whisper, then paste it in the game's chat with Ctrl+V:\n{line}" + (f"\n{left}" if left else "")
        send = self.app._autopost_labels()["next"]
        there = str(self.buy_tree.set(iid, cid)).isdigit()
        if not there and self.v_now.get():
            return f"Send this whisper right away, in Warframe, and come back here:\n{line}"
        if (self._listed(b) or {}).get("click"):
            return "Sending. Click to stop it if it hasn't gone out yet"
        if not there:
            return f"Put them on your {send} list. When it's their turn, {send} in game sends:\n{line}"
        return f"On your {send} list with this number. Click to take them off"

    def _row_pressed(self, iid):
        # (the lines moved just now: that button was another buyer's when you went for it)
        self.row_down = self.buy_rows.get(iid) if time.monotonic() - self.moved_at >= BUY_MOVED_SECS else None

    def _row_clicked(self, cid):
        target = self.row_down
        if target and cid in ("copy", "scam"):
            self._copy_line(*target, scam=cid == "scam")
        elif target:
            self._put_on_list(*target, scam=cid == "slist")

    def _say_copied(self, b, key, cid):
        """The button says Copied for a moment."""
        self.copied = done = (b["id"], key, cid)

        def over():
            if self.copied is done:
                self.copied = None
                self._grey_soon()
        self.app.after(BUY_COPIED_MS, over)

    def _grey_label(self):
        """One of _draw_grey's labels. The mouse goes through to the row under it."""
        from tkinter import font as tkfont
        tree = self.buy_tree
        self.grey_font = tkfont.Font(root=self, font=ttk.Style(self).lookup("Treeview", "font") or "TkDefaultFont")
        self.bold_font = self.grey_font.copy()
        self.bold_font.configure(weight="bold")
        lbl = tk.Label(tree, font=self.grey_font, borderwidth=0, padx=0, pady=0, highlightthickness=0)

        def at(handler):
            def run(e):
                e.x, e.y = e.x + lbl.winfo_x(), e.y + lbl.winfo_y()                  # where that is in the table
                return handler(e)
            return run

        def click(e):
            iid = tree.identify_row(e.y)
            tree.focus_set()
            tree.focus(iid)
            tree.selection_set(iid)
        lbl.bind("<Button-1>", at(click))                # (passed on as an event, Tk no longer sees a double click)
        lbl.bind("<Double-1>", at(self._double_click))
        lbl.bind("<Button-3>", at(self._buyer_menu))
        lbl.bind("<MouseWheel>", at(lambda e: tree.event_generate("<MouseWheel>", x=e.x, y=e.y, delta=e.delta)))
        return lbl

    def area(self, what):
        """Where it reads chat or the trade window: (x, y, w, h) on screen, or None if you haven't shown it yet."""
        return self.app.cfg.get(WATCH_AREAS[what])

    @property
    def paused(self):
        """Chat is on another tab than Trade, so buyers aren't read (core._other_tab)."""
        return getattr(self.reader, "tab", "") in ("private", "other")

    def show_view(self, view, by_itself=False):
        """Open one of the tabs. by_itself: relics came on screen or in a private message, or went; you didn't click it."""
        self.turned = by_itself and view != self.picked_view
        self.turn_to = False
        if not by_itself:
            self.picked_view = self.app.cfg["watch_view"] = view
            self.app.save_cfg()
            if self.opts_open and self.shape == "small":
                self._toggle_options()                   # (they lie over the list you want to see)
        if view != self.view:
            self.view = view
            self._show_view()
            self._draw()

    def _follow_trade(self):
        """Relics on screen, or new ones in a private message you have open: their tab opens, and after it the one from before is
        back. Not under your mouse, and not while the options are open; and if you open the other one meanwhile, it stays.
        True if the relics to show changed: draw them again."""
        t, was = time.monotonic(), (self.on_screen, self.asked_me)
        if self.found:
            if not self.in_trade:
                self.turn_to = True
            self.trade_at, self.in_trade, self.on_screen = t, True, self.found
        elif self.in_trade and t - self.trade_at >= TRADE_OVER_SECS:         # (they may just have swapped one)
            self.in_trade, self.on_screen = False, []
        if self.asked_me and t - self.asked_at >= TRADE_OVER_SECS:
            self.asked_me = set()
        there = self.in_trade or bool(self.asked_me)
        self.turn_to = self.turn_to and there
        if t - self.mouse_at >= BUY_MOUSE_SECS and not self.opts_open:
            if self.turn_to:
                self.show_view("prices", by_itself=True)
            elif self.turned and not there:
                self.show_view(self.picked_view, by_itself=True)
        return was != (self.on_screen, self.asked_me)

    def _show_view(self):
        """The open tab, with only what goes with it. In place of what it can't read yet: where to look."""
        for view, b in self.b_views.items():
            b.config(style="ScopeOn.TButton" if view == self.view else "Scope.TButton")
        missing, buyers = [what for what in WATCH_AREAS if not self.area(what)], self.view == "buyers"
        self.asks = len(missing) == 2 or buyers and "chat" in missing
        self._show_bar()
        for f in (self.buy_box, self.legend, self.lbl_list, self.table, self.where_trade, *self.where_parts.values()):
            f.grid_forget()
        self.list_box.rowconfigure(0, weight=int(not self.asks))
        if self.asks:
            for n, what in enumerate(missing if len(missing) == 2 else ["chat"]):
                self.where_parts[what].grid(row=n, column=0, sticky="nw", padx=4, pady=12)
        elif buyers:
            self.buy_box.grid(row=0, column=0, sticky="nsew")
            self.legend.grid(row=1, column=0, sticky="ew", pady=(6, 0))
            self._grey_soon()
        else:
            self.table.grid(row=0, column=0, sticky="nsew")
            if missing == ["trade"]:
                self.where_trade.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self._fit_window()

    def area_picked(self, what):
        """You showed it where to look (or changed your mind)."""
        self.lines, self.found, self.relics, self.memory[what] = None, [], [], []       # (read it afresh)
        self.on_screen, self.in_trade = [], False
        self._show_in_shots()                            # it may cover the new area
        if what == "chat" and self.area("chat"):
            self.app._sync_for_buyers()
            if not self.in_trade:
                self.show_view(self.picked_view, by_itself=True)
        self._show_view()
        self._draw()

    def _show_bar(self):
        """The row above the list: the tabs, and for the buyers which kinds you see."""
        self.opts.show([self.views_box] + [self.kinds_box] * (self.view == "buyers" and not self.asks) + [self.shot_box] * self.hidden)
        self.c_top.pack_forget()
        if self.own:
            self.c_top.pack(side="left", padx=(8, 0))

    def _keep_size(self):
        """Remember how big you made the window."""
        size = str(self.geometry() or "").partition("+")[0]
        if self.sized and re.fullmatch(r"\d{3,}x\d{3,}", size):
            self.app.cfg["watch_buyers_size"] = size

    def _clear_chat(self):
        """Empty the open list. What's still on screen stays in it."""
        if self.view == "prices":
            self.seen, self.asked_me, self.sel_relic = {}, set(), None
        else:
            self.buys, self.buy_list, self.sel_buy, self.sel_want = [], [], None, None
        self._draw()

    def _pin(self):
        """Always on top, or not."""
        self.app.cfg["watch_top"] = bool(self.v_top.get())
        self.app.save_cfg()
        if self.own:
            self.attributes("-topmost", self.app.cfg["watch_top"])

    def _note_labels(self):
        """Where our labels are: they're in screen grabs too, so the reader skips those spots, or it would read its own
        text."""
        boxes = []
        if any(t.shown for t in self.tags):
            self.update_idletasks()                              # they're where they were just put
            boxes = [screen_box(t) for t in self.tags if t.shown]
        self.reader.skip = boxes

    def _show_in_shots(self):
        """The window it's in is in screenshots, except on top of what's read: a grab has to see through it then."""
        box = screen_box(self._window())
        over = [f"the {what}" for what in WATCH_AREAS if self.area(what) and core.overlap(box, self.area(what))]
        self.lbl_shot.config(text=f"Won't be in screenshots while it's over {' and '.join(over)}" if over else "")
        if bool(over) != self.hidden:
            self.hidden = bool(over)
            exclude_from_capture(self._window(), self.hidden)
            self._show_bar()

    def _apply_options(self):
        self.app.cfg["watch_tags"], self.app.cfg["watch_beep"] = bool(self.v_tags.get()), bool(self.v_beep.get())
        self.app.save_cfg()
        self._draw()

    def _loop(self):
        """Look at chat and at the trade window, each when it's due (the reading thread)."""
        wait, idle, chat_due, trade_due = 0, 0, 0, 0
        while not self.stop_evt.wait(wait):
            wait = WATCH_SECS
            d, chat, trade = self.app._data, self.area("chat"), self.area("trade")
            if not d or not (chat or trade):
                if chat or trade:
                    self.app.q.put(("watch_read", None, None, self))         # (it loads the relic list then)
                continue
            t0, looked = time.monotonic(), False
            try:
                if chat and t0 >= chat_due:
                    looked = True
                    self._set_learner(d)
                    self._look("chat", lambda: core.look_at_chat(self.reader, chat, self._book(d), self.memory["chat"]))
                    if self.in_trade and not getattr(self.reader, "exact", False):       # (slow: the trade's prices come first)
                        chat_due = t0 + TRADE_CHAT_SECS
                if trade and t0 >= trade_due and not self.stop_evt.is_set():
                    got = self._look("trade", lambda: core.read_trade(
                        self.reader, trade, d["contents"], self.memory["trade"], limit=None,
                        chat_at=getattr(self.reader, "chat_at", None) if chat else None,
                        parts=self._parts_known(d), ranked=self._ranked_known(d)) if game_at(trade, self.hidden) else (None, []))
                    if got and got[0] is not None:
                        idle = 0 if got[1] else idle + 1
                    rest = WATCH_IDLE_FAST if getattr(self.reader, "by_shape", False) else WATCH_IDLE_SECS
                    trade_due = t0 + 0.9 * (rest if idle >= WATCH_IDLE_AFTER else WATCH_SECS)      # (0.9: not one round late)
            except core.OcrError as e:
                if not self.stop_evt.is_set():
                    self.app.q.put(("watch_error", str(e), self))
                wait = 5
                continue
            except Exception as e:  # noqa: BLE001 - keep watching; say what went wrong
                if self.stop_evt.is_set():
                    break
                logger.exception("trade watch read failed")
                self.app.q.put(("watch_error", str(e), self))
                wait = 5
                continue
            if self.stop_evt.is_set():
                break
            took = time.monotonic() - t0
            wait = max(WATCH_SECS - took, took, 0.1)     # a look a second; when looks are slow, rest as long: the game needs the CPU too
            learner = getattr(self.reader, "learner", None)
            if learner and looked:
                try:
                    learner.work(self.reader)
                except Exception:  # noqa: BLE001 - reading goes on with the letters it has
                    if not self.stop_evt.is_set():
                        logger.exception("chat letters: not learned")

    def _look(self, what, read):
        """One look, sent to the window. None if a label or this window moved meanwhile: it may have read that."""
        t0, skip, hidden = time.monotonic(), self.reader.skip, self.hidden
        got = read()
        if self.stop_evt.is_set() or self.hidden != hidden or what == "trade" and self.reader.skip != skip:
            return None
        self.app.q.put(("watch_read", (what, *got), time.monotonic() - t0, self))
        return got

    def _set_learner(self, d):
        """Learning from chat on or off, as ticked in Settings (runs on the reading thread)."""
        on, has = bool(self.app.cfg.get("chat_learn")), getattr(self.reader, "learner", None)
        if on == bool(has) and on == self.learning or not hasattr(self.reader, "use_font"):
            return
        if on:
            learner = core.ChatLearner(core.chat_link_names(d["catalogue"]))
            self.reader.use_font(learner.font or core.CHAT_FONT)
            self.reader.learner = learner
        else:
            self.reader.learner = None
            if has:
                has.save()
            self.reader.use_font(core.CHAT_FONT)
        self.learning = on

    def _book(self, d):
        """What buyers are matched against, looked at again every BOOK_SECS (runs on the reading thread)."""
        if self.book is None or self.book_for is not d["catalogue"]:
            self.book, self.book_for, self.book_at = core.BuyerBook(d["catalogue"], d["contents"]), d["catalogue"], 0
            self.book.add_weapons(core.riven_weapons())
        if not self.rivens_asked:
            self.rivens_asked = True
            threading.Thread(target=self._refresh_rivens, daemon=True).start()
        if self.restock or not self.book_at or time.monotonic() - self.book_at > BOOK_SECS:
            self.restock, book = False, self.book
            had = book.have, book.relics, book.rivens, book.in_build
            book.own(core.load_my_items(d["catalogue"])[0], core.current_inventory()[0], core.rivens_you_have())
            if had != (book.have, book.relics, book.rivens, book.in_build):
                self.recount = True
            self.book_at = time.monotonic()
        return self.book

    def _refresh_rivens(self):
        """Your riven listings, when the saved ones are old (the saved ones are used until they're in), and the trash prices of
        what you have from the daily file: offers are ranked against them."""
        user = core.load_settings().get("wfm_user", "").strip()
        try:
            if core.fetch_riven_lows([r for r in core.rivens_you_have() if "pos" in r], self.app.cfg["platform"], user, look=False):
                self.book_at = 0
        except Exception as e:  # noqa: BLE001 - the saved ones still work
            logger.warning("trade watch: trash prices not updated: %s", e)
        if not user or time.time() - (core.load_my_rivens().get("ts") or 0) < RIVENS_MAX_AGE:
            return
        try:
            core.fetch_my_rivens(user, self.app.cfg["platform"])
            self.book_at = 0
        except Exception as e:  # noqa: BLE001 - the saved list still works
            logger.warning("trade watch: rivens not reloaded: %s", e)

    def on_error(self, text):
        self.lbl.config(text=f"Can't read the screen: {text}")
        self.lines = None                          # the next good read puts the trade line back, even if unchanged

    def on_read(self, got, secs=None):
        """got: ("chat", *core.look_at_chat's), ("trade", *core.read_trade's), or None while the relic list isn't loaded.
        secs: how long the look took."""
        if got is None or not self.app._data:
            self.lbl.config(text="Loading the relic list…")
            self.app.preload_in_background()             # one at a time, however many looks come in meanwhile
            return
        took = f" in {secs:.1f}s" if secs is not None else ""
        (self.on_chat if got[0] == "chat" else self.on_trade)(*got[1:], took=took)

    def on_chat(self, lines, buyers, relics, took=""):
        texts = [x if isinstance(x, str) else x.get("text", "") for x in lines
                 if isinstance(x, str) or not x.get("pass")]                # the first pass; the rest repeat it
        self.blind = 0 if texts else self.blind + 1
        exact = getattr(self.reader, "exact", False)
        if texts and exact != bool(self.app.cfg.get("watch_exact")):
            self.app.cfg["watch_exact"] = exact
            self.app.save_cfg()
        # (one line, so the window doesn't change size every second)
        private = buyers is None                         # a player's tab: only the relics in it are read
        self.read_says["chat"] = f"Read{took}: a private message, checking it for relics. Buyers start again when you're back on the Trade tab." if private else \
            "Paused: chat is on another tab. It starts again when you're back on the Trade tab." if self.paused else \
            f"Read{took}: {len(texts)} lines, the last one: {texts[-1][:55]}{'…' if len(texts[-1]) > 55 else ''}" if texts else \
            "Can't see chat. It's closed, on another tab, or something is in front of it, like Reliquary's main window."
        self._add_chat(relics, () if private else texts, private)         # (what they write to you stays out of the log)
        if private and relics:
            keys = {(f["relic"], f["ref"]) for f in relics}
            new, self.asked_me, self.asked_at = keys - self.asked_me, keys, time.monotonic()
            if new:
                self.sel_relic = next(f["relic"] for f in relics if (f["relic"], f["ref"]) in new)     # what's in it, right away
                self.turn_to = True
        self._follow_trade()
        self._add_buyers(buyers or [], bool(texts) and not private)

    def _parts_known(self, d):
        """The prime parts to look for in a trade, and which make a set: once for each list of items."""
        if self.parts_for is not d["catalogue"]:
            self.parts_known, self.sets_known, self.parts_for = core.part_names(d["catalogue"]), core.set_parts(d["catalogue"]), d["catalogue"]
        return self.parts_known

    def _ranked_known(self, d):
        """The same for mods and arcanes; again when their names and numbers came in."""
        if self.ranked_for is None or self.ranked_for[0] is not d["catalogue"] or self.ranked_for[1] != core.effects_at():
            self.ranked_known, self.ranked_for = core.ranked_names(d["catalogue"]), (d["catalogue"], core.effects_at())
        return self.ranked_known

    def on_trade(self, lines, found, took=""):
        """lines None: Warframe isn't what's on screen there."""
        texts = [x if isinstance(x, str) else x.get("text", "") for x in lines or () if isinstance(x, str) or not x.get("pass")]
        seen = "  ·  ".join(t for t in texts if t.strip())
        self.read_says["trade"] = "Something is in front of the trade window, so it can't read it." if lines is None else \
            f"Read{took}: {seen[:300]}" if seen else f"Read{took}: (nothing, is the trade window inside the box?)"
        self._show_read()
        if (lines, found) == self.lines:
            if self._follow_trade():
                self._draw()
            return
        self.lines, self.found = (lines, found), found
        relics = [(f["relic"], f["ref"]) for f in found]
        if relics != self.relics:
            self.relics = relics
            # what was read and what it became, so a wrong match can be traced (Open log)
            logger.info("trade watch read %r -> %s", texts,
                        ", ".join(f"{r or unread_name(f)} {ref or rank_says(f)}".strip() for f, (r, ref) in zip(found, relics))
                        or "no relics")
            if any(f.get("maybe") for f in found):     # I or L, O or G: what every pass saw, not just the first
                logger.info("trade watch, letter unsettled (I or L, O or G) - all passes: %r",
                            [x.get("text", "") for x in lines if not isinstance(x, str)])
            self.full_sets = core.full_sets(found, self.sets_known)
            slugs = {f["slug"] for f in found if f.get("slug")} | set(self.full_sets)
            key = (tuple(sorted({f["relic"] for f in found if f["relic"] and not f.get("slug")})), tuple(sorted(slugs)))
            if key != self.price_key:              # the same relics read in another order: keep pricing them
                self.price_key = key
                self._price()
        self._follow_trade()
        self._draw()                               # labels follow the names if the window moved

    def _add_chat(self, found, texts=(), private=False):
        """Chat: add the relics named to the list (each relic + refinement once) and price only the new names. private: they're
        in a private message."""
        added = []
        for f in found:
            if f["relic"]:
                key = (f["relic"], f["ref"])
                if f.get("box"):                    # 'D1' then 'D11' at the same spot: it was D11, a digit lost
                    for k, e in list(self.seen.items()):
                        if e.get("box") and core._extends(f["relic"], e["relic"]) and core._same_slot(e["box"], f["box"]):
                            del self.seen[k]
                if key not in self.seen:
                    added.append(key)
                self.seen.pop(key, None)                            # seen again: counts as new, kept longest
                self.seen[key] = {"relic": f["relic"], "ref": f["ref"], "tier": f["tier"], "box": f.get("box"), "private": private,
                                  "slug": f.get("slug")}
        while len(self.seen) > WATCH_CHAT_KEEP:
            self.seen.pop(next(iter(self.seen)))
        if not added:
            return
        # what was read and what it became, so a wrong match can be traced (Open log)
        logger.info("trade watch (chat) read %r -> new: %s", list(texts),
                    ", ".join(f"{r} {ref or ''}".strip() for r, ref in added))
        new = sorted({r for r, _ in added} - self.asked)
        if new:
            self.asked |= set(new)
            slugs = {f["relic"]: f.get("slug") for f in found}
            for kind, names in (("relics", [n for n in new if not slugs[n]]), ("parts", [slugs[n] for n in new if slugs[n]])):
                if names:
                    self._price_later(kind, names)

    def _add_buyers(self, found, chat=True):
        """Buyers: one line per buyer with everything they ask for, kept while it's in chat and a bit after.
        chat: was chat on screen at all? While you're in another tab things only go once they're too old (BUY_MAX_AGE)."""
        t, today = time.monotonic(), time.time()
        self.clock += min(t - self.clock_at, 5) if chat else 0
        self.clock_at, now = t, self.clock
        exact, new, posts = getattr(self.reader, "exact", False), [], []
        if self.recount:
            self.recount = False
            self._count_again()
        for f in found:
            if today - posted_at(f["time"], today) > BUY_MAX_AGE:
                continue                                   # still in a slow chat, but too old
            b = next((b for b in self.buys if b["who"] == f["who"] or not exact and core.same_buyer(b["who"], f["who"])),
                     None) or self._cut_name(f)
            if b is None:
                self.buy_n += 1
                b = {"id": f"b{self.buy_n}", "who": f["who"], "wants": {}, "since": now if self.buy_slots else -99, "time": f["time"]}
                self.buys.append(b)
            elif chat_later(f["time"], b["time"]):         # posted again: the newest goes last
                self.buys.remove(b)
                self.buys.append(b)
                b["time"], b["since"] = f["time"], now
                self.buy_again.append(b["id"])
            old, w = b["wants"].get(f["key"]), {**f, "at": now}
            w["first"] = old["first"] if old else now
            w["posted"] = posted_at(f["time"], today) if not old or chat_later(f["time"], old["time"]) else old["posted"]
            if old and old["time"] == f["time"]:           # the same post: a look may have made out more than this one
                w["unsure"] = w.get("unsure") or old["offer"] == w["offer"] and old.get("unsure")
                if w["offer"] == core.deal_total(old["deal"]):      # (this one missed the 6 of '6x40p')
                    w["offer"] = None
                w["offer"] = old["offer"] if w["offer"] is None and not (w["deal"] or old["deal"]) else w["offer"]
                w["deal"] = w["deal"] or old["deal"]
                if w["kind"] == "any" and old["have"] > w["have"]:
                    w.update({k: old[k] for k in ("name", "detail", "text", "have")})
            b["wants"][f["key"]] = w
            posts.append((b, w))
        self._count_ranks()
        for b, w in posts:                                 # (once all of a message is in: _low_offer looks at the whole line)
            if self._low_offer(b) == "wait" or self._price_tells(w):
                continue                                   # the next look knows if it's worth a beep
            asked = self.buy_heard.get((b["who"], w["key"]))
            self.buy_heard[(b["who"], w["key"])] = now
            if w["have"] and (asked is None or now - asked > BUY_AGAIN_SECS) and w in self._shown_wants(b):
                new.append((b, w))
        for b in list(self.buys):
            on_list = (self._listed(b) or {"keys": ()})["keys"]
            for key, w in list(b["wants"].items()):
                if key in on_list:
                    continue                           # there until the whisper went out, or you take them off
                picked = b is self.sel_buy or (b["who"], key) in self.buy_sent
                if today - w["posted"] > BUY_MAX_AGE or \
                        not picked and now - w["at"] > (BUY_KEEP_MINE if w["have"] else BUY_KEEP):
                    del b["wants"][key]
            if not b["wants"]:
                self.buys.remove(b)
                if b is self.sel_buy:
                    self.sel_buy = self.sel_want = None
        if new:
            logger.info("trade watch (buyers): %s", "; ".join(
                f"{b['who']} wants {w['name']} ({w['offer'] or 'no price'}) - {w['text'][:200]!r}" for b, w in new))
            if self.v_beep.get():
                beep()
        slugs = {w["slug"] for b in self.buys for w in b["wants"].values() if w["slug"] and (w["have"] or self._price_tells(w))} - self.buy_asked
        if slugs:
            self.buy_asked |= slugs
            self._price_later("items", slugs)
        self._draw()

    def _price_tells(self, w):
        """An offer that names no rank, for something you have none of at R0: is it for a maxed one? Its price isn't known yet."""
        return w["kind"] == "item" and w.get("rank") is None and bool(w["offer"]) and w["slug"] not in self.buy_prices and \
            self.clock - w["first"] < BUY_PRICE_SECS and bool(self.book) and self.book.unranked(w["slug"]) == 0

    def _count_again(self):
        """You sold or got something: how many you have now of what's in the list, also for messages that left chat."""
        read = {}
        for w in [w for b in self.buys for w in b["wants"].values()]:
            if w["text"] not in read:
                read[w["text"]] = {x["key"]: x for x in core.buyer_wants(w["text"], self.book, missing=True)}
            x = read[w["text"]].get(w["key"]) or {"have": 0, "detail": ""}
            w["have"], w["detail"] = x["have"], x["detail"]

    def _cut_name(self, f):
        """The buyer whose post this is, with letters of the name missing now or before: something lay over its end
        ('Some_On' for 'Some_One'). The longer name is the right one."""
        a = f["who"]
        for b in self.buys:
            z = b["who"]
            if b["time"] == f["time"] and any(w["text"] == f["text"] for w in b["wants"].values()) and \
                    (a.startswith(z) or z.startswith(a) or core.same_buyer(a, z)):
                b["who"] = max(z, a, key=len)
                return b
        return None

    def _price_later(self, kind, names):
        """Prices for what's new in chat, saved ones first. kind: "items" (slugs, for Buyers), "relics" or "parts" (slugs). They wait their turn in
        one thread, so two lookups never save prices at once."""
        with self.chat_lock:
            waiting = self.chat_pending[kind]
            waiting += [n for n in sorted(names) if n not in waiting]
            if self.chat_worker and self.chat_worker.is_alive():
                return
            stop = self.chat_stop
        d, price = self.app._data, {"items": self._price_items, "relics": self._price_relics, "parts": self._price_parts}

        def work():
            while not stop.is_set():
                with self.chat_lock:
                    kind = next((k for k, waiting in self.chat_pending.items() if waiting), None)
                    if kind is None:
                        self.chat_worker = None
                        return
                    batch, self.chat_pending[kind] = self.chat_pending[kind], []
                try:
                    price[kind](batch, d, stop)
                except core.Stopped:
                    return
                except Exception:  # noqa: BLE001
                    logger.exception("trade watch pricing failed")
        with self.chat_lock:
            self.chat_worker = threading.Thread(target=work, daemon=True)
            self.chat_worker.start()

    def _price_items(self, slugs, d, stop):
        cache = core.load_cache(d["platform"])
        send = lambda: self.app.q.put(("watch_prices", {s: (core.item_price(cache.get(s)), core.item_price(cache.get(s), "max"))
                                                        for s in slugs}, self))
        send()
        todo = core.items_to_price([{"slug": s} for s in slugs], cache, d["catalogue"])
        if todo:
            try:
                core.fetch_prices(todo, d["platform"], cache, stop=stop, by="steady", split=True)
            finally:
                send()                                   # (offline: whatever was saved, not '…' for good)

    def _price_relics(self, names, d, stop, key=None):
        """key: price_key when it's for the trade."""
        c = self.app.cfg
        core.lookup_relics(names, d["contents"], d["catalogue"], d["platform"], c["by"],
                           max(c["reuse_min"], c["lookup_hours"] * 60), owned=core.current_inventory()[0],
                           on_update=lambda rows, done, total: self.app.q.put(("watch_rows", key, rows, self)), stop=stop)

    def _price_parts(self, slugs, d, stop, key=None):
        """Prime parts, sets, mods and arcanes, as rows like the relics'. key: as in _price_relics."""
        by, cache, index = self.app.cfg["by"], core.load_cache(d["platform"]), core.build_relic_index(d["relic_data"], d["catalogue"])
        have = {slug: n for slug, (n, _row) in dict(self.book.have).items()} if self.book else {}
        send = lambda *_: self.app.q.put(("watch_rows", key, core.part_report(slugs, d["catalogue"], index, cache, by, have), self))
        send()
        todo = core.items_to_price([{"slug": s} for s in slugs], cache, d["catalogue"])
        ranked = [it for it in todo if it.get("maxRank")]
        for some, kind, split in (([it for it in todo if not it.get("maxRank")], by, False), (ranked, "steady", True)):
            if some:
                try:
                    core.fetch_prices(some, d["platform"], cache, stop=stop, by=kind, split=split)
                finally:
                    send()

    def show_prices(self, prices):
        self.buy_prices.update(prices)
        self._draw()

    def _buy_worth(self, b):
        """(plat to compare an offer with or None, what the Worth column shows)."""
        if b["kind"] == "riven":
            mine = (self.book.rivens.get(b["key"][len("riven "):]) or []) if self.book else []
            asks = [r["price"] for r in mine if r.get("price")]
            low = next((r["low"]["low"] for r in mine if (r.get("low") or {}).get("low")), None)
            if not asks:                                 # none listed: the weapon's trash price, if it was checked
                return low, "" if low is None else f"{low}p trash"
            lo, hi = min(asks), max(asks)
            return lo, f"{lo}p" if lo == hi else f"{lo}-{hi}p"
        if not b["slug"]:
            return None, ""
        if b["slug"] not in self.buy_prices:
            return None, "…"
        price, top = self.buy_prices[b["slug"]]
        if b.get("rank") is None and self._rank_meant(b) == "max":
            return top, f"{plat(top)} max"
        if b.get("rank") is not None:                    # 'R5 175p': that rank's price (between 0 and max: unknown)
            most = (self.book.items.get(b["slug"]) or {}).get("maxRank") if self.book else None
            at = top if b["rank"] == "max" or b["rank"] == most else price if b["rank"] == 0 else None
            return at, "" if at is None else plat(at)
        return price, "" if price is None else plat(price)

    def _worth_range(self, w):
        """(the least, the most) one of these can be worth, None for what isn't known: what an offer has to be well under
        or over to be marked. They differ when the message leaves open what's meant, or it's about several rivens."""
        if w["kind"] == "riven":
            mine = (self.book.rivens.get(w["key"][len("riven "):]) or []) if self.book else []
            asks = [r["price"] for r in mine if r.get("price")]
            trash = next((r["low"]["low"] for r in mine if (r.get("low") or {}).get("low")), None)
            fits = not re.search(r"(?<![a-z])unroll", w["text"], re.I) or any(r.get("rolls") == 0 for r in mine)
            if len(asks) == len(mine):                   # what you ask for them
                return (min(asks), max(asks) if fits else None) if asks else (None, None)
            if not trash:
                return None, None
            # one you don't list: the trash price, or somewhat less (RIVEN_OK). More than that says nothing if they're after
            # good stats, or want an unrolled one and yours are all rolled
            return core.RIVEN_OK * trash, trash if fits and core.riven_any(w["text"], w["name"].removesuffix(" riven")) else None
        if w["slug"] not in self.buy_prices:
            return None, None
        price, top = self.buy_prices[w["slug"]]
        if w.get("rank") is not None:
            at = self._buy_worth(w)[0]
            return at, at
        r0 = self.book.unranked(w["slug"]) if self.book else None
        if r0 is not None:                               # a high offer: for a maxed one, or a great one for R0
            return (price, price) if self._rank_meant(w) == 0 else (price if r0 else top, top)
        ranks = top is not None or self.book and (self.book.items.get(w["slug"]) or {}).get("maxRank")
        return price, top if ranks else price            # (no rank named: it may be a maxed one they mean)

    def _by_trash(self, w):
        """The weapon's trash price if that's what an offer for a riven is ranked against (you don't list all of yours), or None."""
        if w["kind"] != "riven" or not self.book:
            return None
        mine = self.book.rivens.get(w["key"][len("riven "):]) or []
        return next((r["low"]["low"] for r in mine if (r.get("low") or {}).get("low")), None) if \
            any(not r.get("price") for r in mine) else None

    def _offer_ranks(self, b, mine):
        """{key: (rank, (offer, the least and the most it's worth), 2 if that's for 2 of them together)}: how
        good each offer is, on the scale of the Trades page (core.offer_rank). Only for what you can sell, when it's clear
        what the price is for."""
        out, all_wants = {}, list(b["wants"].values())
        for w in mine:
            each, _shown = self._buy_offer(w)
            if each is None or not self._have(w)[0] or w["key"] in out:
                continue
            (low, high), n, group, together = self._worth_range(w), 1, [w], 0
            total = re.match(r"(\d+)p for (\d+)$", w["deal"] or "") if w["offer"] is None else None
            several = re.match(r"(\d+) for", w["deal"] or "") if w["offer"] is None else None
            if total:                                    # '55p for 2': different things, against all of them together
                group = [x for x in all_wants if (x["text"], x["deal"], x["offer"]) == (w["text"], w["deal"], None)]
                ranges = [self._worth_range(x) for x in group]
                if len(group) != int(total[2]) or any(None in r for r in ranges) or not all(self._have(x)[0] for x in group):
                    continue
                each, low, high = int(total[1]), sum(r[0] for r in ranges), sum(r[1] for r in ranges)
            elif several:                                # '6 for 30p'
                n = int(several[1])
                high = high if self._can_sell(w) >= n else None
            else:
                same = [x for x in all_wants if (x["text"], x["offer"]) == (w["text"], each)]
                if core.price_unclear(w["text"], each, len(same)) and not (      # it's good if it is for all of them together
                        w["kind"] == "riven" and not re.search(r"(?<![a-z])(?:both|total|together)(?![a-z])", w["text"], re.I)):
                    highs = [self._worth_range(x)[1] if self._have(x)[0] else None for x in same]
                    high = None if None in highs or core.price_unclear(w["text"], each, 1) else sum(highs)
                    if high is not None and core.offer_rank(each, high, high) not in ("", "Bad"):
                        low, group, together = high, same, len(same)
            rank = core.riven_rank(each * n, low * n, high and high * n) if all(map(self._by_trash, group)) else \
                core.offer_rank(each, low, high, n)
            if rank:
                rated = rank, (each * n, *(None if x is None else x * n for x in (low, high))), together
                out.update((x["key"], rated) for x in group)
        return out

    @staticmethod
    def _line_rank(ranks):
        """The rank of a line about several things (_offer_ranks): of all of them together, without the bad ones if there are
        others. Those come along in the whisper, but the trade is worth it for the others."""
        ranks = [r for r in ranks.values() if r[0] != "Bad"] or list(ranks.values())
        if len({r[0] for r in ranks}) < 2:
            return ranks[0][0] if ranks else ""
        each = list({id(r): r[1] for r in ranks}.values())
        low, high = (None if any(x[n] is None for x in each) else sum(x[n] for x in each) for n in (1, 2))
        return core.offer_rank(sum(x[0] for x in each), low, high) or min((r[0] for r in ranks), key=core.DEAL_LEVELS.index)

    def _rank_meant(self, w):
        """The rank they ask for. If they don't say it's R0 (d: "assume rank 0 unless they specify"), or 'max' when they offer
        far more than one at R0 costs. None for what has no ranks, or if yours aren't known."""
        price, top = self.buy_prices.get(w["slug"]) or (None, None)
        if w.get("rank") is None and price and top and (w["offer"] or 0) > max(2 * price, 0.3 * top):
            return "max"
        if w.get("rank") is None and w["kind"] == "item" and self.book and self.book.unranked(w["slug"]) is not None:
            return 0
        return w.get("rank")

    def _count_ranks(self):
        """They name no rank: what you have for them is what you have at R0. With only a maxed one it's no match, unless they
        offer what a maxed one costs."""
        for w in [w for b in self.buys for w in b["wants"].values()] if self.book else []:
            r0 = self.book.unranked(w["slug"]) if w["kind"] == "item" and w.get("rank") is None else None
            if r0 is not None:
                w["have"] = r0 if self._rank_meant(w) == 0 else self.book.have[w["slug"]][0]

    def _to_say(self, wants, high=()):
        """[(a want, your price)] for a whisper. If they named no rank but mean a maxed one, it says so ("maxed"). high: the keys
        of the ones at the Scam price."""
        for w in wants:
            w["maxed"] = w.get("rank") is None and self._rank_meant(w) == "max" and self._have(w)[0]
            w["can"] = self._can_sell(w)
        return [(w, self._my_price(w, w["key"] in high)) for w in wants]

    def _have(self, w):
        """(can you sell them one, what the Have column shows)."""
        if not self.book or w["slug"] not in self.book.have or w["group"] not in ("mods", "arcanes"):
            return bool(w["have"]), w["have"]
        rank = self._rank_meant(w)
        ready, made, _of = self.book.copies(w["slug"], rank)
        if not ready and not made:                       # (only a guess that they mean a maxed one: still in the list)
            return False, "none at R0" if rank == 0 else "none maxed"
        return True, self.book.copies_text(w["slug"], rank) if ready else f"{made} (rank up)"

    def _can_sell(self, w):
        """How many of it you have for them, at the rank they want."""
        if not self.book or w["slug"] not in self.book.have or w["group"] not in ("mods", "arcanes"):
            return w["have"]
        return sum(self.book.copies(w["slug"], self._rank_meant(w))[:2])

    def _only_copy(self, w):
        """A mod or arcane, and you have just the one?"""
        return w["group"] in ("mods", "arcanes") and bool(self.book) and w["slug"] in self.book.have and \
            self.book.only_copy(w["slug"], self._rank_meant(w))

    def _dear(self, w, rank):
        """How much something they want stands out for being expensive (Worth is `watch_dear` plat or more, 0 = off): 3 if they
        name no price, 2 if they do, 1 if that's a bad offer, 0 if it isn't expensive. Only what you have to sell right now,
        at the rank they want: not one you'd have to rank up first."""
        least, worth = self._number(self.v_dear), self._buy_worth(w)[0]
        if not least or worth is None or int(worth + 0.5) < least or not self._have(w)[0]:        # (as Worth shows it)
            return 0
        if w["group"] in ("mods", "arcanes") and self.book and w["slug"] in self.book.have and \
                not self.book.copies(w["slug"], self._rank_meant(w))[0]:
            return 0
        return 3 if not self._named(w) else 1 if rank == "Bad" else 2

    def _dear_changed(self):
        """From how much something is expensive was changed."""
        self.app.cfg["watch_dear"] = self._number(self.v_dear)
        self._save_soon()
        self._draw()

    def _shown_wants(self, b):
        """What a buyer asks for that the filters let through ([]: no line for them)."""
        return [] if self._low_offer(b) else self._passing(b)

    def _low_offer(self, b):
        """'low' if a buyer's line is hidden because they offer far less than Worth (BUY_LOWBALL) for everything they want that
        you have, 'wait' if that isn't known yet, else ''. Never without a price, if it isn't clear what the price is for, or
        for someone you clicked, whispered or put on your list."""
        if not self.v_hide_low.get() or b is self.sel_buy or self._listed(b) or any((b["who"], k) in self.buy_sent for k in b["wants"]):
            return ""
        mine = [w for w in self._passing(b) if w["have"]]
        if not mine or not all(map(self._named, mine)):
            return ""
        if any(w["slug"] and w["slug"] not in self.buy_prices and self.clock - w["first"] < BUY_PRICE_SECS for w in mine):
            return "wait"
        ranks = self._offer_ranks(b, mine)
        return "low" if all(w["key"] in ranks and ranks[w["key"]][0] == "Bad" and
                            ranks[w["key"]][1][0] <= BUY_LOWBALL * ranks[w["key"]][1][1] for w in mine) else ""

    def _passing(self, b):
        """What a buyer asks for that the other filters let through."""
        off = [g for g, v in self.v_kinds.items() if not v.get()]
        only, hide = core.filter_words(self.v_only.get()), core.filter_words(self.v_hide.get())
        single = self.v_hide_single.get()
        wants = [w for w in b["wants"].values() if core.want_passes(w, b["who"], off, only, hide)
                 and not (single and self._only_copy(w))]
        return wants if not self.v_mine_only.get() or any(w["have"] for w in wants) else []

    def _filter_buyers(self):
        """A filter was changed: show it at once, and remember it."""
        self.app.cfg.update(watch_mine_only=bool(self.v_mine_only.get()), watch_only=self.v_only.get().strip(),
                            watch_hide_single=bool(self.v_hide_single.get()), watch_hide_low=bool(self.v_hide_low.get()),
                            watch_hide=self.v_hide.get().strip(),
                            watch_kinds_off=[g for g, v in self.v_kinds.items() if not v.get()])
        self._save_soon()
        shown = {b["id"] for b in self.buys if self._shown_wants(b)}
        sorted_by_you = str(self.buy_tree) in self.app._last_sort
        self.buy_slots = [i for i in self.buy_slots if i in shown] if sorted_by_you else []      # no gaps, all in order
        self._draw()

    def _save_soon(self):
        """Typing in a box changes the settings with every letter: write them once you stop."""
        if getattr(self, "_saving", None):
            self.after_cancel(self._saving)
        self._saving = self.after(600, self.app.save_cfg)

    def _buy_offer(self, w):
        """(plat offered for one or None, what They offer shows)."""
        if w["offer"] is None:
            return core.deal_each(w["deal"]), w["deal"]
        return w["offer"], f"{w['offer']}p"

    def _offer_says(self, b, w):
        """Behind an offer when they ask for several things: ' each' if that's what they say, '?' if it isn't clear."""
        if w["offer"] is None:
            return ""
        names = sum((x["text"], x["offer"]) == (w["text"], w["offer"]) for x in b["wants"].values())
        return " each" if names > 1 and core.price_each(w["text"], w["offer"]) else \
            "?" if w["kind"] != "riven" and core.price_unclear(w["text"], w["offer"], names) else ""

    def _put_says(self):
        """What the button beside Copy does: 'Send' the whisper right away, or 'Add' the buyer to your list."""
        return "Send" if self.v_now.get() else "Add"

    def _list_cells(self, b, key, scam):
        """What a line's two Send / Add buttons say: the buyer's place on your list, on the one for the price they get, else that.
        scam: its Scam price ('': no such button)."""
        on = self._listed(b)
        there = on["keys"] if on and key is None else {key} & on["keys"] if on else set()
        says = self._put_says()
        place = self.buy_list.index(on) + 1 if there else says
        high = bool(there and there & on["high"] and scam)
        return says if high else place, "" if not scam else place if high else says

    def _button_cells(self, b, key):
        """What's on a line's four buttons ('': no such button)."""
        copy, scam = self._copy_says(b, key), self._copy_says(b, key, high=True)
        mine, high = self._list_cells(b, key, scam)
        return {"copy": copy, "list": mine, "scam": scam, "slist": high}

    def _draw_buyers(self):
        """One line per buyer, the newest post at the bottom. The other lines don't move: one that goes leaves an empty
        place, and those are closed all at once a few seconds later (BUY_CLOSE_SECS)."""
        threshold = self.app.cfg.get("threshold") or 0
        cells = lambda **c: tuple(c.get(col[0], "") for col in BUY_COLS)
        self._count_ranks()
        lines, self.buy_rows, self.buy_missing, self.buy_good, self.buy_names, self.buy_worths = {}, {}, {}, {}, {}, {}
        self.buy_dear = {}
        for b in self.buys:
            wants = self._shown_wants(b)
            if not wants:
                continue
            mine, rows = [w for w in wants if w["have"]], []
            ranks = self._offer_ranks(b, mine)
            dear = {w["key"]: self._dear(w, ranks.get(w["key"], ("",))[0]) for w in mine}
            for some in (wants, mine):                     # the expensive ones first, so there's always room for them
                some.sort(key=lambda w: -(dear.get(w["key"], 0) if dear.get(w["key"], 0) > 1 else 0))
            for w in mine:
                worth, shown = self._buy_worth(w)
                offer, offered = self._buy_offer(w)
                can, have = self._have(w)
                rank = ranks.get(w["key"], ("",))[0]
                w["hit"] = rank != "Bad" if rank else can and (       # (not clear how good: at least worth reading)
                    offer >= (worth if worth is not None else threshold) if offer is not None else
                    worth is not None and worth >= threshold)
                level = dear[w["key"]]
                w["hit"] = w["hit"] or level > 2
                w["worth"], w["offers"] = worth, offer
                tick = "  ✓" if (b["who"], w["key"]) in self.buy_sent else ""
                rows.append((w["key"], ((RANK_TAGS[rank],) if rank else ("hit",) if w["hit"] else ()) + ("dear",) * (level > 2),
                             cells(want=core.short_name(w["name"]) + tick, have=have, worth=shown,
                                   offer=offered + self._offer_says(b, w) + " ★" * (rank == "Great"), **self._button_cells(b, w["key"])),
                             {"offer": rank} if rank else {"worth": "hit"} if w["hit"] and offer is None and not level else {}))
                if level:
                    self.buy_dear[f"{b['id']}/{len(rows) - 1}"] = level, [core.short_name(w["name"])], True
            hit = any(w["hit"] for w in mine)
            rank = self._line_rank(ranks)                  # the line: bad only if there's nothing else in it
            if rank == "Bad" and (hit or any(w["key"] not in ranks for w in mine if w["offers"] is not None)):
                rank = ""
            tags = (RANK_TAGS[rank],) if rank else ("hit",) if hit else () if mine else ("none",)
            sent = any((b["who"], w["key"]) in self.buy_sent for w in mine)
            line = dict(time=b["time"], who=b["who"] + ("  ✓" if sent else ""), want=core.wants_text(wants))
            if len(mine) == 1:
                says = dict(zip((c[0] for c in BUY_COLS), rows[0][2]))
                line = {**says, **line, "want": line["want"]}
            elif mine:
                line.update(self._together(b, mine, rank), **self._button_cells(b, None))
                self.buy_worths[b["id"]] = line["worth"]
            else:
                line.update(have="-", offer=span([w["offer"] for w in wants if w["offer"] is not None]))
            self.buy_good[b["id"]] = {"offer": rank} if rank else \
                {"worth": "hit"} if any(w["hit"] and w["offers"] is None for w in mine) and max(dear.values()) < 2 else {}
            level = max(dear.values(), default=0)
            if level > 1 or level and len(mine) == 1:      # (a bad offer among others: only on its own line)
                names = [core.short_name(w["name"]) for w in mine if dear[w["key"]] >= min(level, 2)]
                self.buy_dear[b["id"]] = level, names, len(names) == len(mine)
            if level > 2:                                  # its own background, instead of a great offer's or a new line's
                tags = tuple(t for t in tags if t != "great") + ("dear",)
            if posted_ago(time.time() - max(w["posted"] for w in wants)):
                self.buy_good[b["id"]]["time"] = "old"
            self.buy_names[b["id"]] = line["want"], core.wants_names(wants)
            if self.clock - b["since"] < BUY_NEW_SECS and rank != "Great" and level < 3:       # (those have their own background)
                tags += ("new",)
            if len(mine) == 1:
                rows = []                                  # nothing the line itself doesn't say
            if mine and len(wants) > len(mine):
                names = self.buy_missing[b["id"]] = [core.short_name(w["name"]) for w in wants if not w["have"]]     # (_draw_grey)
                rows.append((None, ("none",), cells(want=", ".join(names), have="-"), {}))
                self.buy_names[f"{b['id']}/{len(rows) - 1}"] = ", ".join(names), names
            for k, row in enumerate(rows):
                self.buy_good[f"{b['id']}/{k}"] = row[3]
            lines[b["id"]] = (tags, cells(**line), [r[:3] for r in rows])
            self.buy_rows[b["id"]] = (b, None)
        self._place_buyers(lines)
        self._grey_soon()
        self.lbl_green.config(text=f"Green Worth: {threshold:g}p+, they didn't say a price")
        dear = self._number(self.v_dear)
        self.lbl_dear.config(text=f"Purple: {dear}p+" if dear else "")
        self.app._set_empty(self.buy_tree, "" if lines else self._how_it_works())
        self._show_buyer()
        self._show_list()
        self._save_whispers()
        mine = [[w for w in self._shown_wants(b) if w["have"]] for b in self.buys]
        n, good = sum(map(bool, mine)), sum(any(w["hit"] for w in wants) for wants in mine)
        great = sum(self.buy_good[i].get("offer") == "Great" for i in lines)
        dear = sum(self.buy_dear.get(i, (0,))[0] > 1 for i in lines)
        text = f"{n} buyer{'s' if n != 1 else ''} for things you have  ·  {good} worth a look" + \
            (f", {great} great" if great else "") + (f", {dear} expensive" if dear else "") if n \
            else "Watching chat, nobody wants anything you have right now"
        low = sum(self._low_offer(b) == "low" for b in self.buys)
        text += f"  ·  {low} lowball{'s' if low != 1 else ''} hidden" if low else ""
        if not self.app.cfg.get("aleca_dat"):            # without it only relics and rivens can match
            text += "  ·  relics and rivens only, tick Read AlecaFrame's saved inventory in Settings for the rest"
        self.buyers_say = self._cant_see(text if n else "") or text

    def _cant_see(self, text):
        """In front of what the line at the top says about chat, when it can't be read now ('' if it can)."""
        cant = "Paused: chat is on another tab" if self.paused else "Can't see trade chat" if self.blind >= 3 else ""
        return f"{cant}  ·  {text}" if cant and text else cant

    def _together(self, b, mine, rank):
        """You have, They offer and Worth of a line about several things. Worth is each one's, in the order of their names
        (_draw_grey: as many as fit), and so are the others of two ('4, 2'); of more it's how many, and the least to the
        most."""
        offered = [self._buy_offer(w)[1] + self._offer_says(b, w) for w in mine]
        worth = [plat(w["worth"]) if w["worth"] is not None else "" for w in mine]
        two = len(mine) == 2
        offer = offered[0] if len(set(offered)) == 1 else ", ".join(x or "–" for x in offered) if two else \
            span([w["offers"] for w in mine if w["offers"] is not None])
        have = ", ".join(str(self._have(w)[1]) for w in mine)
        return {"have": have if two and len(have) <= BUY_HAVE_MOST else f"{len(mine)} things",
                "offer": offer + " ★" * (rank == "Great"),
                "worth": ", ".join(x or "–" for x in worth) if any(worth) else ""}

    def _how_it_works(self):
        """In the list while it's empty."""
        key = self.app._autopost_labels()["next"]
        return ("People in trade chat who want your stuff show up here.\n\nClick a line to see what they wrote.\n" +
                ("Send whispers them for you. It switches to Warframe, then back to this window.\n" if self.v_now.get() else
                 f"Add puts them on your {key} list. Every time you press {key} in game it whispers the next one.\n") +
                "Copy copies the whisper so you can paste it in chat yourself.")

    def _place_buyers(self, lines):
        """Put the lines ({row id: (tags, values, rows under it)}) in the table, touching only what changed."""
        tree = self.buy_tree
        there = list(tree.get_children(""))
        if there != self.buy_slots and sorted(there) == sorted(self.buy_slots):      # you sorted: that's the order now
            self.buy_slots = [i for i in there if i[0] != "-"]
        slots = [i if i in lines or i[0] == "-" else None for i in self.buy_slots]
        slots = [i for i in slots if i is None or i[0] != "-" or tree.exists(i)]
        for i in self.buy_again:
            if i in slots:
                slots[slots.index(i)] = None                                         # (last already: the gap goes again)
        self.buy_again = []
        while slots and (slots[-1] is None or slots[-1][0] == "-"):
            slots.pop()
        slots += [i for i in lines if i not in slots]                                # the newest at the bottom, like chat
        t = time.monotonic()
        if all(i in lines for i in slots):
            self.buy_gap_at = t                                                      # no empty places
        elif t - self.buy_gap_at >= BUY_CLOSE_SECS and t - self.mouse_at >= BUY_MOUSE_SECS or len(slots) > self._room():
            # time's up, or it's full: close them
            slots = [i for i in slots if i in lines]
            self.buy_gap_at = t
        while len(slots) > self._room():
            n = self._longest_gone(slots, lines)
            if n is None:
                break
            del slots[n]
        end = tree.yview()[1] >= 0.999                                               # at the bottom: stay there
        for n, i in enumerate(slots):
            if i is None:
                self.buy_n += 1
                slots[n] = f"-{self.buy_n}"
        if slots != there and self.app._last_sort.pop(str(tree), None):    # no longer sorted: no arrow
            for cid, text in tree._heads.items():
                tree.heading(cid, text=text)
        for i in there:
            if i not in slots:
                tree.delete(i)
                self.buy_cells.pop(i, None)
                self.buy_kids.pop(i, None)
        there = [i for i in there if i in slots]
        for n, i in enumerate(slots):
            tags, values, kids = lines.get(i) or ((), ("",) * len(BUY_COLS), [])
            if n % 2 and not {"new", "great", "dear"} & set(tags):
                tags += ("stripe",)
            if i not in there:
                tree.insert("", n, iid=i, tags=tags, values=values)
                there.insert(n, i)
            elif there[n] != i:
                tree.move(i, "", n)
                there.remove(i)
                there.insert(n, i)
            if self.buy_cells.get(i) != (tags, values):
                tree.item(i, tags=tags, values=values)
                self.buy_cells[i] = (tags, values)
            old = self.buy_kids.get(i, [])
            for k, (key, _t, _v) in enumerate(kids):
                self.buy_rows[f"{i}/{k}"] = (self.buy_rows[i][0], key)
            if [k[0] for k in old] == [k[0] for k in kids]:
                for k, (_key, ktags, kvalues) in enumerate(kids):
                    if old[k] != kids[k]:
                        tree.item(f"{i}/{k}", tags=ktags, values=kvalues)
            else:
                tree.delete(*tree.get_children(i))
                for k, (key, ktags, kvalues) in enumerate(kids):
                    tree.insert(i, "end", iid=f"{i}/{k}", tags=ktags, values=kvalues)
                    if key and self.sel_want == key and self.sel_buy is self.buy_rows[i][0]:
                        tree.selection_set(f"{i}/{k}")   # still the one you clicked
            self.buy_kids[i] = kids
        if end and slots != self.buy_slots:
            tree.yview_moveto(1)
        self.buy_slots = slots

    def _room(self):
        """How many lines the list shows without scrolling."""
        tall = (self.buy_tree.winfo_height() or 0) // (BUY_ROW_TALL if self.shape == "tall" else BUY_ROW)
        return tall - 1 if tall > 4 else 14              # (less the titles; not on screen yet: a guess)

    def _longest_gone(self, slots, lines):
        """The list is full: the line of the buyer who left chat longest ago (None: they're all still in it, or
        whispered, clicked or on your list). They're dropped, a bit before their time."""
        gone = []
        for n, i in enumerate(slots):
            b = self.buy_rows[i][0] if i in lines else None
            if b and b is not self.sel_buy and not self._listed(b) and not any((b["who"], k) in self.buy_sent for k in b["wants"]):
                gone.append((self.clock - max(w["at"] for w in b["wants"].values()), n, i, b))
        if not gone or max(gone, key=lambda g: g[0])[0] < BUY_FULL_SECS:
            return None
        _secs, n, i, b = max(gone, key=lambda g: g[0])
        self.buys.remove(b)
        del lines[i], self.buy_rows[i]
        return n

    def _picked_wants(self):
        """What a whisper for the line you clicked is about."""
        return self._wants_on(self.sel_buy, self.sel_want) if self.sel_buy else []

    def _wants_on(self, b, key):
        """What a whisper for a line is about: its one thing (key), or everything the buyer asks for that you can sell, cheap
        things too: once you trade, they may as well come along. If it doesn't all fit in a message, what's worth it goes first."""
        mine = [w for w in self._shown_wants(b) if w["have"]]
        if key is not None:
            return [w for w in mine if w["key"] == key]
        mine = [w for w in mine if self._have(w)[0]] or mine
        fits = lambda: core.whisper_fits(b["who"], self._to_say(mine, {w["key"] for w in mine}), self.v_say.get(),
                                         bool(self.v_say_price.get())) if mine else []
        if sum(w["kind"] != "any" for w in mine) > len(fits()):
            mine.sort(key=lambda w: not w.get("hit"))
        return fits()

    def _left_out(self, b):
        """What the whisper for a buyer's whole line doesn't offer, though you have it, and why ('': nothing)."""
        said, out = {w["key"] for w in self._wants_on(b, None)}, {}
        for w in self._shown_wants(b):
            if w["have"] and w["key"] not in said:
                can, have = self._have(w)
                why = have if not can else "ask about those separately" if w["kind"] == "any" else "it doesn't fit"
                out.setdefault(why, []).append(core.short_name(w["name"]))
        return "\n".join(f"Leaves out {', '.join(names)}: {why}" for why, names in out.items())

    def _pick_buyer(self):
        tree, sel = self.buy_tree, self.buy_tree.selection()
        if sel and "/m" in sel[0]:                       # an arrow key went on to the message: past it
            line, down = sel[0].partition("/m")[0], self._picked_row() == sel[0].partition("/m")[0]
            root, i = line.partition("/")[0], sel[0]
            while down and i and "/m" in i:
                i = tree.next(i)
            tree.selection_set((i or tree.next(root) or line) if down else line)
            tree.focus(tree.selection()[0])
            return
        b, key = self.buy_rows.get(sel[0], (None, None)) if sel else (None, None)
        self.sel_buy, self.sel_want = b, key
        self._show_buyer(picked=True)

    def _show_buyer(self, picked=False):
        """What the buyer you clicked wrote, and what the whisper to them says."""
        b = self.sel_buy
        if not b:
            self._put_card()
            return
        wants = [w for w in b["wants"].values() if self.sel_want in (None, w["key"])]
        text = "\n".join(dict.fromkeys(w["text"][:300] for w in wants))
        mine = self._picked_wants()
        have = [w for w in self._shown_wants(b) if w["have"] and self.sel_want in (None, w["key"])]
        if len(have) == 1 and have[0]["detail"]:
            text += f"\nYou have: {have[0]['detail']}"
        elif any(w["kind"] == "riven" for w in have):
            text += "\nOpen the line (▸) and click a riven to see its stats."
        used = self.book.have[have[0]["slug"]][1].get("equipped") if len(have) == 1 and self.book and \
            have[0]["slug"] in self.book.have else 0
        if used:
            text += f"\n{have[0]['name']}: you have {'another one' if used == 1 else f'{used} more'} in a build. That doesn't count here"
        ranks = self._offer_ranks(b, have)
        for w in have[:3]:
            together = w["key"] in ranks and ranks[w["key"]][2]
            if together:                                     # (one line for all of them)
                rank, (offer, _low, high), _n = ranks[w["key"]]
                line = f"\n{rank} offer even if the {offer}p is for all {together}: {plat(offer - high)} over Worth"
                text += line if line not in text else ""
            elif w["key"] in ranks and self._by_trash(w):
                rank, (offer, _low, _high), _n = ranks[w["key"]]
                trash = self._by_trash(w) * (offer // w["offer"] if w["offer"] else 1)
                text += f"\n{core.short_name(w['name'])}: {rank if rank == 'OK' else rank.lower()} offer, {offer / trash:.0%} of the " \
                        f"trash price ({plat(trash)})"
            elif w["key"] in ranks:
                rank, (offer, low, high), _n = ranks[w["key"]]
                over = offer - int((low if rank == "Bad" else high) + 0.5)       # (from Worth as the list shows it)
                text += f"\n{core.short_name(w['name'])}: {rank if rank == 'OK' else rank.lower()} offer, " + (
                    "right at Worth" if abs(over) < 0.5 else f"{plat(abs(over))} {'over' if over > 0 else 'under'} Worth") + (
                    f" for {w['deal'].partition(' for ')[0 if 'p for' not in w['deal'] else 2]}" if w["deal"] and not w["offer"] else "")
            if self._offer_says(b, w) == "?" and not together:
                text += f"\n{w['name']}: can't tell if the {w['offer']}p is for each one or for everything"
            note = self.book.rank_note(w["slug"], self._rank_meant(w)) if self.book and w["slug"] in self.book.have else ""
            if not note and w.get("rank") is None and self._rank_meant(w) == "max":
                note = "they didn't say a rank but offer what a maxed one costs, so that's what your whisper says"
            if note:
                text += f"\n{w['name']}: {note}"
        self.lbl_buyer.config(text=text)
        left = "" if self.sel_want else self._left_out(b)
        self.lbl_whisper.config(text=("Your whisper:  " + self._whisper_for(b, mine) + (f"\n{left}" if left else "")) if mine else
                                "You don't have any of this")
        self._put_card(picked)

    def _boosted(self, price, high=False):
        """Your price as you ask it in whispers: with the % on top, or the least if that's more (a % of something cheap is
        next to nothing), rounded. high: the Scam price, which is never less than the regular one."""
        if price is None:
            return None
        more = max(max(price * pct / 100, self._number(least)) if (pct := self._boost(high=h)) else 0
                   for h, least in ((False, self.v_least), (True, self.v_high_least)) if high or not h)
        return core.round_price(price + more, self._rounding())

    def _rounding(self):
        return next((n for n, text in WHISPER_ROUND.items() if text == self.v_round.get()), 0)

    @staticmethod
    def _number(var):
        text = var.get().strip().rstrip("%p")
        return min(int(text), 1000) if text.isdigit() else 0

    def _boost(self, high=False):
        return self._number(self.v_high_pct if high else self.v_boost)

    def _my_price(self, w, high=False):
        """Your price as a whisper says it. high: the Scam price."""
        return self._boosted(self._buy_worth(w)[0], high) if w["kind"] != "riven" else None    # several rivens: you say which and how much

    def _whisper(self, who, wants):
        return core.whisper_line(who, wants, text=self.v_say.get(), prices=bool(self.v_say_price.get()))

    def _whisper_for(self, b, wants, high=()):
        """The whisper to a buyer about these things. Copying, the preview and the send key all say this. What the buyer
        offers is what it asks. high: the keys of the ones at the Scam price, if no price was named for them."""
        return self._whisper(b["who"], self._to_say(wants, high))

    @staticmethod
    def _named(w):
        """Did the buyer name a price for it? Then that's the price: no % on top, and no Scam price."""
        return bool(w["offer"] or w["deal"])

    def _copy_says(self, b, key=None, high=False):
        """What's on a line's Copy button: 'Copy 48p', with the price the whisper asks ('Copy 10-15p' for several things,
        'Copy 5 of 7: 10-48p' if they don't all fit, or just 'Copy' if it says none). high: the same at the Scam price, '' (no
        button) if that's no other price."""
        wants = self._wants_on(b, key)
        if not wants or high and self._whisper_for(b, wants, {w["key"] for w in wants}) == self._whisper_for(b, wants):
            return ""
        mine = sum(bool(w["have"]) for w in self._shown_wants(b)) if key is None else 0
        copy = f"Copy {len(wants)} of {mine}" if mine > len(wants) else "Copy"
        colon = ":" if copy != "Copy" else ""
        if not self.v_say_price.get():
            return copy
        deals = {"" if w["offer"] or "p for " in w["deal"] else core.deal_share(w["deal"], self._can_sell(w)) for w in wants}
        if len(deals) == 1 and "" not in deals and wants[0]["kind"] != "any":
            return f"{copy}{colon} {deals.pop()}"        # '6 for 30p'; '2 for 10p' if that's all you have
        asks = [w["offer"] or core.deal_each(w["deal"]) or self._my_price(w, high) for w in wants
                if w["kind"] != "any" and not (w.get("unsure") and w["offer"])]
        asks = [int(round(p)) for p in asks if p]
        return copy if not asks else f"{copy}{colon} {span(asks)}" + (" each" if len(asks) > 1 and min(asks) == max(asks) else "")

    def _whisper_options(self):
        """Your message, Price, a % or the rounding was changed."""
        self.app.cfg.update(whisper_text=self.v_say.get().strip(), whisper_prices=bool(self.v_say_price.get()),
                            whisper_boost=self._boost(), whisper_round=self._rounding(),
                            whisper_high=self._boost(high=True), whisper_least=self._number(self.v_least),
                            whisper_high_least=self._number(self.v_high_least))
        self._save_soon()
        self._show_buyer()
        self._save_whispers()
        self._draw()                                     # (the Scam buttons show their price)

    def _double_click(self, e):
        if self.buy_tree.identify_column(e.x) != "#0":   # (the ▸ in front opens the line)
            if self._column(e) not in ("list", "scam", "slist"):           # (on Send / Add, or just beside a Scam button)
                self._copy_whisper()
            return "break"                               # don't open or close it as well

    def _copy_whisper(self):
        """Copy the whisper for the line you clicked, at the regular price."""
        if self.sel_buy:
            self._copy_line(self.sel_buy, self.sel_want)

    def _copy_line(self, b, key, scam=False):
        """Copy the whisper for a line, at the regular price or the higher one."""
        wants = self._wants_on(b, key)
        if not wants:
            return
        self.app._copy(self._whisper_for(b, wants, {w["key"] for w in wants} if scam else ()),
                       f"whisper to {b['who']}" + (" (Scam price)" if scam else ""))
        self._say_copied(b, key, "scam" if scam else "copy")
        self._warn_old(time.time() - max(w["posted"] for w in wants))
        self.buy_sent |= {(b["who"], w["key"]) for w in wants}     # ticked off...
        self._take_off(b, {key} if key else None)      # ...and the send key doesn't whisper them again
        self._draw()

    # ---- your list: who the send key whispers

    def _listed(self, b):
        """This buyer's place on your list: {"n", "b", "keys", "high" (keys at the Scam price)}, or None."""
        return next((e for e in self.buy_list if e["b"] is b), None)

    def _column(self, e):
        """The id of the column the mouse is over, or ''."""
        return self.app._col_at(self.buy_tree, e.x) or ""

    def _on_list_cell(self, e):
        """(the row id, 'list' or 'slist') if the mouse is on one of its Send / Add buttons or its number, else ('', '')."""
        tree, cid = self.buy_tree, self._column(e)
        iid = tree.identify_row(e.y) if cid in ("list", "slist") else ""
        return (iid, cid) if iid in self.buy_rows and str(tree.set(iid, cid)) else ("", "")

    def _click_list(self, e):
        iid, cid = self._on_list_cell(e)
        if iid:
            self._put_on_list(*self.buy_rows[iid], scam=cid == "slist")

    def _put_on_list(self, b, key, scam=False, send=True):
        """Send or Add clicked: the buyer goes on your list, at the end, with what that line is about. Their number clicked: off
        it again. scam: the one beside the Scam price. The other one changes the price of one who's on it.
        send: with 'Send right away' ticked, it goes out now."""
        on = self._listed(b)
        there = on["keys"] if on and key is None else {key} & on["keys"] if on else set()
        high = there & on["high"] if there and self._copy_says(b, key, high=True) else set()       # (their number is beside that price then)
        if there and (there == high if scam else not high):
            self._take_off(b, {key} if key else None)
            self._draw()
            return
        wants = self._wants_on(b, key)
        if not wants:
            return
        if not on:
            self.whisper_n += 1
            on = self.whispers[self.whisper_n] = {"n": self.whisper_n, "b": b, "keys": set(), "high": set(), "anyway": set(),
                                                      "click": None, "unsent": False}     # (click: (number, when), while it's being sent)
            self.buy_list.append(on)
        keys = {w["key"] for w in wants} | there
        on["keys"] = on["keys"] | keys
        on["high"] = on["high"] | keys if scam else on["high"] - keys
        on["anyway"] |= {w["key"] for w in wants if not self._have(w)[0]}      # 'none maxed', and you added them all the same
        self._warn_old(time.time() - self._listed_at(on))
        self._draw()
        if send and self.v_now.get():
            self.after(10, lambda: self._send_now(on))   # (once this click is over: it may ask something)
        elif len(self.buy_list) == 1 and not self.v_whisper.get():
            self.after(10, self._list_on)

    def _send_now(self, on):
        """'Send right away': the auto-post script whispers this buyer now (SendClicked there). It's the same list, so
        whatever doesn't go out is still on it, for the send key."""
        if on not in self.buy_list:
            return                                       # taken off again already
        seen, cfg = self._chat_in_view(), self.app.cfg
        if not cfg.get("whisper_now_ok"):                # explained once
            if not messagebox.askokcancel("Whisper buyers", WHISPER_NOW_HELP.format(**self.app._autopost_labels()), parent=self):
                self.v_now.set(False)
                self._now_mode()
                self._take_off(on["b"])
                self._draw()
                return
            cfg.update(whisper_now_ok=True, whisper_list_ok=True)
            self.app.save_cfg()
        on["click"], on["unsent"] = None, not seen
        if seen:
            self.click_n += 1
            on["click"] = self.click_n, time.time()
        else:                                            # (typed into a loading screen it would be lost, and ticked off)
            self._note("Didn't send, can't see chat. It's on your list")
        if self.v_whisper.get():
            self._save_whispers()
            self._show_list()
        else:
            self._list_on()

    def _chat_in_view(self):
        """Was chat on screen in the last looks, on any tab? If not it's closed, covered, or the game is loading."""
        return self.blind < 3 or self.paused and time.monotonic() - getattr(self.reader, "tab_at", 0) < BUY_CHAT_SECS

    def _now_mode(self):
        """The box 'Send right away': the buttons are Send with it, Add without."""
        self.app.cfg["whisper_now"] = bool(self.v_now.get())
        self._save_soon()
        self._list_heads()
        self._show_buyer()
        self._draw()
        self._show_list()

    def _list_heads(self):
        """What it says above the Send / Add buttons."""
        key, tree = self.app._autopost_labels()["next"], self.buy_tree
        for cid in ("list", "slist"):
            tree._heads[cid] = "Reply" if self.v_now.get() else f"{key} list" if len(key) < 4 else "List"
            tree.heading(cid, text=tree._heads[cid])

    def _list_on(self):
        self.v_whisper.set(True)
        self._whisper_mode()

    def _take_off(self, b, keys=None):
        """Off your list (keys: only these things)."""
        on = self._listed(b)
        if on:
            left = on["keys"] - keys if keys else None
            if left:
                on["keys"], on["high"] = left, on["high"] & left
            else:                                        # (keeps its keys: it may just be going out)
                self.buy_list.remove(on)

    def _empty_list(self):
        self.buy_list = []
        self._draw()

    @staticmethod
    def _listed_wants(on):
        return [w for key, w in on["b"]["wants"].items() if key in on["keys"]]

    def _listed_at(self, on):
        """When the message of someone on your list was posted (time.time())."""
        return max(w["posted"] for w in self._listed_wants(on))

    def _still_have(self, w, anyway=()):
        """You may have sold it since you put it on your list, or the last one at the rank they want."""
        book, kind = self.book, w["kind"]
        if not book or kind == "any":
            return True
        return w["key"] in book.relics if kind == "relic" else w["key"].removeprefix("riven ") in book.rivens \
            if kind == "riven" else w["slug"] in book.have and (self._have(w)[0] or w["key"] in anyway)

    def _show_list(self):
        """The line under the table: who's on your list, whose message is old by now, and who you have nothing left for."""
        key, now, names, old = self.app._autopost_labels()["next"], time.time(), [], False
        for n, on in enumerate(self.buy_list, 1):
            ago = posted_ago(now - self._listed_at(on))
            ago = f"old: {ago}" if ago else ""
            wants = self._listed_wants(on)
            if not any(self._still_have(w, on["anyway"]) for w in wants):
                ago = "skipped, none left" + (" at that rank" if any(w["slug"] in self.book.have for w in wants) else "")
            old = old or bool(ago)
            if on["click"]:
                ago = "sending"
            elif on["unsent"] and not ago.startswith("skipped"):
                ago, old = f"not sent, {key} sends it" + (f", {ago}" if ago else ""), True
            high = any(w["key"] in on["high"] and not self._named(w) for w in wants)
            names.append(f"{n} {on['b']['who']}" + (" at Scam price" if high else "") + (f" ({ago})" if ago else ""))
        p = PALETTES[current_mode()]
        self.lbl_list.config(text=f"{key} list:  " + ("  ·  ".join(names) or "empty. Press Add on a line to add that buyer"),
                             foreground=p["orange"] if old else p["fg"] if names else p["muted"],
                             wraplength=max(self.buy_table.winfo_width() or 0, 400) - 8)
        if self.view == "buyers" and not self.asks and (names or not self.v_now.get()):          # (sending right away nobody needs it)
            self.lbl_list.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        else:
            self.lbl_list.grid_forget()

    def _warn_old(self, secs):
        """A note at the mouse for a few seconds when the message you copied a whisper for, or put on your list, is an old
        one."""
        if self.old_note:
            self.old_note.destroy()
            self.old_note = None
        ago = posted_ago(secs)
        if ago:
            self._note(f"Old message: {ago}")

    def _note(self, text):
        """A note at the mouse for a few seconds."""
        if self.old_note:
            self.old_note.destroy()
        p, tip = PALETTES[current_mode()], tk.Toplevel(self)
        tip.wm_overrideredirect(True)
        tip.attributes("-topmost", True)
        tk.Label(tip, text=text,
                 background=p["tip_bg"], foreground=p["orange"], font=ui_font(10, "bold"), relief="solid", borderwidth=1,
                 padx=8, pady=5).pack()
        tip.wm_geometry(on_screen(tip, (self.winfo_pointerx() or 0) + 14, (self.winfo_pointery() or 0) + 18))
        click_through(tip)
        exclude_from_capture(tip)                        # (it may be over the chat: not in what's read)
        self.old_note = tip
        self.app.after(BUY_OLD_NOTE_MS, tip.destroy)     # (the app's: this window may be closed by then)

    def _buyer_menu(self, e):
        """Right-click a line: whisper, put them on your list, or hide what's in it."""
        iid = self.buy_tree.identify_row(e.y)
        if iid not in self.buy_rows:
            return
        if iid not in self.buy_tree.selection():
            self.buy_tree.selection_set(iid)
        b, key = self.buy_rows[iid]
        wants = [w for w in self._shown_wants(b) if key in (None, w["key"])]
        wants = [w for w in wants if w["have"]] or wants
        m = self.row_menu = tk.Menu(self, tearoff=0)
        m.add_command(label="Copy whisper", command=self._copy_whisper)
        m.add_command(label="Copy name", command=lambda: self.app._copy(b["who"], b["who"]))
        send, places = self.app._autopost_labels()["next"], [str(self.buy_tree.set(iid, c)) for c in ("list", "slist")]
        if places[0]:
            scam = places[1].isdigit()                   # on it, at the Scam price
            m.add_command(label=f"Take off {send} list" if scam or places[0].isdigit() else f"Add to {send} list",
                          command=lambda: self._put_on_list(b, key, scam, send=False))
        if self.buy_list:
            m.add_command(label=f"Empty {send} list", command=self._empty_list)
        m.add_separator()
        for w in [w for w in wants if w["kind"] != "any"][:8]:
            name = w["name"] if w["rank"] is None else w["name"].rpartition(" R")[0]
            m.add_command(label=f"Hide {name}", command=lambda name=name: self._hide(name))
        for g in dict.fromkeys(w["group"] for w in wants):
            m.add_command(label=f"Hide all {core.WANT_GROUPS[g][0].lower() + core.WANT_GROUPS[g][1:]}",
                          command=lambda g=g: (self.v_kinds[g].set(False), self._filter_buyers()))
        m.add_command(label=f"Hide everything from {b['who']}", command=lambda: self._hide(b["who"]))
        m.tk_popup(e.x_root, e.y_root)

    def _hide(self, word):
        """Add an item or a buyer to the Hide box."""
        now = self.v_hide.get().strip().rstrip(",")
        self.v_hide.set(f"{now}, {word}" if now else word)
        self._filter_buyers()

    def _whisper_mode(self):
        """The box 'F9 sends my list': starts auto-post, whose send key then goes through your list."""
        if not self.v_whisper.get():
            self._sent_ones()
            core.save_whispers(None)
            for on in self.buy_list:
                on["click"] = None
            return
        if not self.app.cfg.get("whisper_list_ok"):      # explained once
            if not messagebox.askokcancel("Whisper buyers", WHISPER_HELP.format(**self.app._autopost_labels()), parent=self):
                self.v_whisper.set(False)
                return
            self.app.cfg["whisper_list_ok"] = True
            self.app.save_cfg()
        core.save_whispers(None)                         # nothing left from last time
        self._save_whispers()
        self.app._start_autopost()
        self._poll_whispers()

    def _save_whispers(self):
        """Your list for the send key: one whisper per buyer, with what they want now (they may have posted again)."""
        if not self.v_whisper.get():
            return
        lines = [(on["n"], self._whisper_for(on["b"], wants, on["high"]), self._listed_at(on), *([on["click"]] if on["click"] else [])) for on in self.buy_list
                 if (wants := [w for w in self._listed_wants(on) if self._still_have(w, on["anyway"])])]       # (sold since: skipped)
        if lines != getattr(self, "_whisper_lines", None) or not os.path.exists(core.WHISPER_FILE):
            self._whisper_lines = lines
            core.save_whispers(lines)

    def _sent_ones(self):
        """Tick off the buyers the send key whispered, and take them off your list."""
        sent = [self.whispers.pop(n) for n in core.read_whispers_sent() if n in self.whispers]
        for on in sent:
            self.buy_sent |= {(on["b"]["who"], k) for k in on["keys"]}
            if on in self.buy_list:
                self.buy_list.remove(on)
        failed, late = core.read_whispers_sent(failed=True), time.time() - core.WHISPER_NOW_SECS - 5
        unsent = [on for on in self.buy_list if on["click"] and (on["click"][0] in failed or on["click"][1] < late)]
        for on in unsent:                                # couldn't be sent right away: it waits for the send key
            on["click"], on["unsent"] = None, True
        if sent or unsent:
            self._draw()

    def _poll_whispers(self):
        """While the send key goes through your list: who had theirs, and whose message got old."""
        if not self.v_whisper.get() or self.app.trade_watch is not self:
            return
        self._sent_ones()
        self._show_list()
        self.after(300 if any(on["click"] for on in self.buy_list) else 1000, self._poll_whispers)

    def _price(self):
        """Price the relics and prime parts in the trade: saved prices at once, stale ones refreshed live (like Relics > All)."""
        self.fetch_stop.set()
        self.fetch_stop = stop = threading.Event()
        d, key = self.app._data, self.price_key
        names, slugs = map(list, key)

        def work():
            try:
                if slugs:                            # (first: they're quick)
                    self._price_parts(slugs, d, stop, key)
                if names:
                    self._price_relics(names, d, stop, key)
            except core.Stopped:
                pass
            except Exception:  # noqa: BLE001
                logger.exception("trade watch pricing failed")
        if names or slugs:
            threading.Thread(target=work, daemon=True).start()

    def show_rows(self, rows, key=None):
        """key: the price_key of the relics on screen these are for (None: for relics in chat)."""
        if key is not None and key != self.price_key:
            return                                  # prices for relics no longer in the trade
        self.by_name.update({r["relic"]: r for r in rows})
        self._draw()

    def _set_row(self, slug):
        """The prices of a set in the trade, None while they're still being looked up."""
        return next((r for r in self.by_name.values() if r.get("slug") == slug), None)

    def _worth(self, f):
        """What a part of it is worth, or a prime part, or a mod at the rank it has (the least it can be, if that isn't clear). None: not known."""
        r = self.by_name.get(f["relic"]) if f["relic"] else None
        if not r or not r["known"]:
            return None
        price = core.rank_price(r, f["rank"])[0] if "rank" in f else r["price"]
        return r["price"] if price is None and rank_says(f) not in ("R0", "maxed") else price

    def _hit(self, f):
        """Is that worth your minimum?"""
        worth = self._worth(f)
        return worth is not None and worth >= (self.app.cfg.get("threshold") or 0)

    def _draw(self):
        """Both lists, also the one that isn't open (the send key goes by the buyers), the lines around them, and the labels in the
        game's trade window."""
        self._draw_buyers()
        self._draw_tags()
        self._draw_relics()
        self.lbl.config(text="Not reading this yet, show it where to look" if self.asks else
                        self.buyers_say if self.view == "buyers" else self._relics_say())
        for view, n in (("buyers", sum("/" not in i for i in self.buy_rows)), ("prices", len(self._listed_relics()))):
            text = WATCH_VIEWS[view][0] + (f" · {n}" if n else "")
            if self.b_views[view].cget("text") != text:
                self.b_views[view].config(text=text)
        self._show_read()

    def _show_read(self):
        """The line at the bottom: what the last look saw (hold the mouse on it for both places)."""
        self.lbl_seen.config(text=self.read_says.get(
            "trade" if self.view == "prices" and self.in_trade or not self.area("chat") else "chat", ""))

    def _listed_relics(self):
        """[(relic, where it was seen)]: on screen now, as they are there; then a private message you have open; then the ones
        from chat, best price first, not priced yet at the end."""
        def best(f):
            r = self.by_name.get(f["relic"])
            return (key(f) not in self.asked_me, -(r["price"] if r and r["known"] and r["price"] is not None else -1), f["relic"], f["ref"] or "")
        key = lambda f: (f["relic"], f["ref"])
        now = {key(f) for f in self.on_screen}
        return [(f, "On screen now") for f in self.on_screen] + \
            [(f, "Private message" if f.get("private") else "Trade chat") for f in sorted(self.seen.values(), key=best) if key(f) not in now]

    def _draw_relics(self):
        """Every relic and prime part seen, and under the relic you clicked what's in it."""
        rows = []                                   # (relic, tags, values, outlook hover)
        for slug in self.full_sets if self.on_screen else ():      # a full set in the trade: its price above everything
            if r := self._set_row(slug):
                rows.append((r["relic"], (("hit",) if self._hit(r) else ()) + ("now",), (
                    "Full set", "On screen now", r["best"], "?" if r["price"] is None else star(r["price"], r["thin"]), "",
                    (r.get("outlook") or ("",))[0], "", r.get("qty") or ""), (r.get("outlook") or ("", ""))[1], ()))
        for f, seen in self._listed_relics():
            relic, ref = f["relic"], f["ref"]
            r = self.by_name.get(relic)
            name = relic or unread_name(f)
            name = f"{name} {REF_SHORT[ref]}" if ref else name
            now = ("now",) if seen == "On screen now" or (relic, ref) in self.asked_me else ()
            if "rank" in f:                         # a mod or arcane
                r = r or {}
                rows.append((relic, (("hit",) if self._hit(f) else ()) + now, (
                    f"{f['kind']} {rank_says(f)}".strip(), seen, relic, rank_cell(r, f), "", "", "", r.get("qty") or ""), "", ()))
                continue
            if f.get("slug"):                       # a prime part or a set
                r = r or {"best": relic, "price": None, "thin": False, "slug": None}
                rows.append((relic, (("hit",) if self._hit(f) else ()) + now, (
                    self._part_kind(r), seen, r["best"], "…" if r["slug"] is None else "?" if r["price"] is None else star(r["price"], r["thin"]), "",
                    (r.get("outlook") or ("",))[0], "", r.get("qty") or ""), (r.get("outlook") or ("", ""))[1], ()))
                continue
            if not r or not r["known"]:
                rows.append((relic, now, (name, seen, "…", "", "", "", "", ""), "", ()))
                continue
            ev = (r.get("ev_by") or {}).get(ref) if ref else r["ev_intact"]
            rows.append((relic, (("hit",) if self._hit(f) else ()) + now, (
                name, seen, r["best"] or "-",
                star(r["price"], r["thin"]) + (f" ({age_short(r.get('age_min'))})" if age_short(r.get("age_min")) else ""),
                star(ev, r["ev_thin"]),
                (r.get("outlook") or ("",))[0],
                core.pay_text(core.max_pay(r["price"], r["ev_intact"], r["ev_radiant"])), r["qty"] or ""),
                self.app._relic_why(r), self._part_rows(r, ref)))
        if rows != getattr(self, "_list_rows", None):   # unchanged: leave it be (sort, scroll, selection)
            self._list_rows = rows
            top = (self.tree.yview() or (0,))[0]    # where the list was scrolled to, kept across the redraw
            self.tree.delete(*self.tree.get_children())
            self.tree._why, self._row_relic = {}, {}
            for i, (relic, tags, values, why, parts) in enumerate(rows):
                self.tree.insert("", "end", iid=f"w{i}", tags=tags, values=values)
                self.tree._why[f"w{i}"], self._row_relic[f"w{i}"] = why, relic
                for n, (cells, why) in enumerate(parts):
                    self.tree.insert(f"w{i}", "end", iid=f"w{i}/{n}", tags=("part",), values=cells)
                    self.tree._why[f"w{i}/{n}"] = why
            self.app._reapply_sort(self.tree)       # the column the user sorted by, if any
            again = next((i for i in self.tree.get_children() if self._row_relic[i] and self._row_relic[i] == self.sel_relic), None)
            if again:
                self.tree.selection_set(again)
                self.tree.item(again, open=True)
            if top:
                self.tree.yview_moveto(top)
        self.app._set_empty(self.tree, "" if rows else RELICS_EMPTY)

    @staticmethod
    def _part_kind(r):
        """What a prime part has in the first column: its ducats, as the parts in a relic do."""
        return "Set" if r.get("set") else "Part" if r.get("ducats") is None else f"{r['ducats']} ducats"

    @staticmethod
    def _part_rows(r, ref):
        """[(cells, outlook hover)] for each part in a relic, best first: its name and price in their own columns, how likely it is
        (at the refinement on screen, else intact) and its ducats in front."""
        rows, col = [], "radiant" if ref == "Radiant" else "intact"
        for p in r["parts"]:
            chance = p.get(col) if ref in (None, "Intact", "Radiant") else None
            rows.append((("" if p.get("ducats") is None else f"{p['ducats']} ducats",
                          p["rarity"] + ("" if chance is None else f" {chance:.0f}%"), p["name"],
                          "-" if not p["tradable"] else "?" if p["price"] is None else star(p["price"], p["thin"]), "",
                          (p.get("outlook") or ("",))[0], "", ""), (p.get("outlook") or ("", ""))[1]))
        return rows

    def _draw_tags(self):
        """A label under each name in the trade window (if on)."""
        placed = [f for f in self.found if f.get("box")] if self.v_tags.get() else []
        while len(self.tags) < len(placed):
            self.tags.append(RelicTag(self.app))
        for tag, f in zip(self.tags, placed):
            nx, ny, nw, nh = f.get("name_box") or f["box"]
            cx = nx + nw / 2
            # as wide as the gap to the next name on the same row allows (slots side by side), else roomy
            gaps = [abs((o.get("name_box") or o["box"])[0] + (o.get("name_box") or o["box"])[2] / 2 - cx)
                    for o in placed if o is not f and core._same_side(f, o)]
            x, y = to_tk_point(cx, ny + nh + 2, self)           # centred just under the name
            # the gap is in screen pixels, the card's width in Tk's (smaller with display scaling on)
            scale = (to_tk_point(cx + 100, ny + nh + 2, self)[0] - x) / 100 or 1
            max_w = int(min(gaps) * scale - 8) if gaps else 320
            r = self.by_name.get(f["relic"]) if f["relic"] else None
            its_set = next((st for st, its in self.full_sets.items() if f.get("slug") in its), None)
            parts = rank_tag(r, f) if "rank" in f else part_tag(r, its_set and self._set_row(its_set)) if f.get("slug") else tag_parts(r, f["ref"]) if f["relic"] else \
                {"price": None, "part": f"{unread_name(f)} · reading", "details": [], "outlook": None}
            tag.show(x, y, parts, self._hit(f), max(120, max_w))
        for tag in self.tags[len(placed):]:
            tag.hide()
        self._note_labels()

    def _pick_row(self):
        """You clicked a relic: what's in it opens right under it, and the one before closes. The list scrolls along, so the one
        you clicked stays under the mouse if it can."""
        tree, sel = self.tree, self.tree.selection()
        i = sel[0] if sel else ""
        if i not in self._row_relic:                     # (a part, or nothing)
            return
        self.sel_relic, was = self._row_relic[i], tree.bbox(i)
        for other in tree.get_children(""):
            if other != i and tree.item(other, "open"):
                tree.item(other, open=False)
        tree.item(i, open=True)
        parts, now = tree.get_children(i), tree.bbox(i)
        if was and now and was[1] != now[1]:
            tree.yview_scroll((now[1] - was[1]) // now[3], "units")
        if parts:
            tree.see(parts[-1])
            tree.see(i)

    def _click_relic(self, e):
        """A click on the relic that's open closes it again."""
        i = self.tree.identify_row(e.y)
        if i in self._row_relic and self.tree.item(i, "open") and self._row_relic[i] == self.sel_relic and self.tree.identify_column(e.x) != "#0":
            self.tree.item(i, open=False)
            self._shut_relic()
            return "break"
        return None

    def _shut_relic(self):
        self.sel_relic = None
        self.tree.selection_set(())                      # (so a click opens it again)

    def _arrow(self, opened):
        """The ▸ in front of a relic: the same as clicking it, or closing it again."""
        i = self.tree.focus()
        if i in self._row_relic:
            if opened:
                self.tree.selection_set(i)
            elif self._row_relic[i] == self.sel_relic:
                self._shut_relic()

    def _open_part(self, e):
        """Double-click: a part's page on warframe.market. On a relic nothing, the first click opened it."""
        i, n = self.tree.identify_row(e.y).partition("/")[::2]
        r = self.by_name.get(self._row_relic.get(i)) or {}
        slug = r["parts"][int(n)].get("slug") if n and r else r.get("slug")
        if slug:
            webbrowser.open(f"https://warframe.market/items/{slug}")
        return "break" if self.tree.identify_column(e.x) != "#0" else None

    def _relics_say(self):
        """'5 relics on screen  ·  pay up to 28p total  ·  2 over your min  ·  3 more seen', or '12 relics seen  ·  2 over your min'."""
        shown = [f for f, _seen in self._listed_relics()]
        if not shown:
            return "Watching for relics, prime parts, mods and arcanes, none seen yet"
        some = self.on_screen or shown
        n, pay, worth, over, priced, unread = len(some), 0, 0, 0, 0, 0
        kinds = ["relic" if not f.get("slug") else "prime part" if "rank" not in f else f["kind"].lower() for f in some]
        kinds = [(k, kinds.count(k)) for k in ("relic", "prime part", "mod", "arcane") if k in kinds]
        for f in some:
            r = self.by_name.get(f["relic"]) if f["relic"] else None
            if not f["relic"]:
                unread += 1
            elif r and r["known"]:
                priced += 1
                over += self._hit(f)
                if f.get("slug"):
                    worth += self._worth(f) or 0
                elif r["price"] is not None:
                    pay += core.max_pay(r["price"], r["ev_intact"], r["ev_radiant"]) or 0
        what = ", ".join(f"{k} {name}{'s' if k != 1 else ''}" for name, k in kinds)
        rest = [name.split()[-1] + "s" for name, _k in kinds if name != "relic"]
        rest = " and ".join(x for x in (", ".join(rest[:-1]), rest[-1] if rest else "") if x)
        bits = [f"{what} {'on screen' if self.on_screen else 'seen'}"]
        if self.on_screen and priced and n <= TRADE_SLOTS:       # whole plat, like pay_text
            bits += [f"pay up to {int(pay)}p total"] * (kinds[0][0] == "relic") + [f"{rest} worth {round(worth)}p"] * bool(rest)
            bits += [f"{r['relic']} {plat(r['price'])}" for slug in self.full_sets if (r := self._set_row(slug)) and r["price"] is not None]
        if priced:
            bits.append(f"{over} over your min")
        if unread:
            bits.append(f"{unread} not read")
        if n - priced - unread:
            bits.append(f"{n - priced - unread} checking")
        if len(shown) > n:
            bits.append(f"{len(shown) - n} more seen")
        return "  ·  ".join(bits)

    def hide_tags(self):
        for tag in self.tags:
            tag.hide()
        self._note_labels()

    def close(self):
        self.stop_evt.set()
        self.fetch_stop.set()
        self.chat_stop.set()
        if self.v_whisper.get():
            core.save_whispers(None)                     # the send key goes back to the Trade Chat messages
        learner = getattr(self.reader, "learner", None)
        if learner:
            try:
                learner.save()
            except OSError as e:
                logger.warning("chat letters: not saved: %s", e)
        threading.Thread(target=self.reader.close, daemon=True).start()   # may wait up to a moment
        for tag in self.tags:
            tag.destroy()
        self.tags = []
        if self.own:
            self._keep_place()
        elif self.hidden:
            exclude_from_capture(self.app, False)
        self.destroy()


KEEP_OLD_EXE_MS = 60_000


def report_callback_exception(self, exc, val, tb):
    """Tk swallows errors inside button handlers etc. - log them and tell the user."""
    logger.error("Unexpected error", exc_info=(exc, val, tb))
    messagebox.showerror("Unexpected error",
                         f"{val}\n\nThe details are in Reliquary.log ('Open log', bottom right).")


def main():
    moved = core.migrate_old_files()  # settings/relics/prices from when the app was "Prime Prices"
    core.setup_logging()
    if moved:
        logger.info("Renamed old files: %s", ", ".join(moved))
    sys.excepthook = lambda *a: logger.critical("Crash", exc_info=a)
    if sys.platform == "win32":
        # Without this, running from Reliquary.pyw shows Python's icon in the taskbar instead of ours.
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Reliquary.App")
        except (AttributeError, OSError):
            pass
    App.report_callback_exception = report_callback_exception
    app = App()
    if core.can_self_update():
        # the exe the last update replaced: kept until this version has been up a minute, so if it won't start,
        # Reliquary.old.exe is still there to rename back
        app.after(KEEP_OLD_EXE_MS, core.cleanup_old_update)
    app.mainloop()


if __name__ == "__main__":
    main()
