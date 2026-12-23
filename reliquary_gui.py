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
import webbrowser
from tkinter import filedialog, messagebox, ttk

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

STEADY_HELP = ("Prices are warframe.market's Steady price: the 7-day moving average of completed sales\n"
               "(like AlecaFrame's prices). Changes slowly - one odd listing or a short spike won't move it,\n"
               "but it also lags a real price change by a day or two. * = fewer than 3 sales in the last week.")
PLATFORMS = [("PC", "pc"), ("PlayStation", "ps4"), ("Xbox", "xbox"), ("Switch", "switch"),
             ("Mobile", "mobile")]

DEFAULTS = dict(threshold=40, by="steady", platform="pc", include_sets=False,
                week_margin=10, month_margin=20, reuse_min=30, aleca_auto=False, theme="system",
                lookup_hours=2, steady_hours=6, stats_sync_min=15, seen_intro=False, chat_custom="", show_tips=True,
                autopost_keys={}, aleca_dat=False, chat_learn=False)
DAT_CHECK_MS = 60_000     # how often AlecaFrame's lastData.dat is looked at (only its time; read when it changed)

# The notebook's tabs, in the order they're built. They have no handles to click: the sidebar opens them.
TAB_PARTS, TAB_MINE, TAB_LOOKUP, TAB_STATS, TAB_TRADES, TAB_CHAT, TAB_RUNS, TAB_INV, TAB_WATCH = range(9)
# The pages, as the sidebar lists them. A page is a tab, or one of the Inventory tab's lists (INV_PAGES)
NAV = [("ITEMS", ["Relics", "Prime Parts", "Sets", "Mods", "Arcanes", "Rivens", "Misc"]),
       ("IN GAME", ["Trade Chat", "Trade Watch", "Relic Runs"]),
       ("HISTORY", ["Trades", "Stats"])]
PAGE_OF = {TAB_PARTS: "Prime Parts", TAB_MINE: "Relics", TAB_LOOKUP: "Relics", TAB_STATS: "Stats",
           TAB_TRADES: "Trades", TAB_CHAT: "Trade Chat", TAB_RUNS: "Relic Runs",
           TAB_WATCH: "Trade Watch"}
INV_PAGES = ("Prime Parts", "Sets", "Mods", "Arcanes", "Rivens", "Misc")
SCOPED = ("Relics", "Prime Parts", "Sets", "Mods", "Arcanes", "Misc")   # pages with the Mine / All switch
# The big button is always top right and does one thing: get live prices for what the page lists
CHECK = "Check prices"
PAGES = [p for _group, pages in NAV for p in pages]
# One line under the title: what the page is for. (page, True) = its Mine side, (page, False) = All
PAGE_TIPS = {
    ("Relics", True): "The relics you have. Right-click to copy them, list them in Trade Chat or host them in VRC.",
    ("Relics", False): "Every relic. Search for one (Axi C6), several (C6, A1, V9), or a part or frame (chroma).",
    ("Prime Parts", True): "Prime parts you have. Click one for its price history and relics. Right-click makes WTS "
                           "messages for your spares.",
    ("Prime Parts", False): "What every prime part sells for. Click one for its price history and the relics "
                            "that drop it.",
    "Sets": "Click ▸ to see a set's parts. Right-click makes WTS messages for your spares.",
    "Mods": "Spare = copies past the ones you use. Right-click makes WTS messages for them.",
    "Arcanes": "Spare = copies past the ones you use. Right-click makes WTS messages for them.",
    "Rivens": "Your unveiled rivens at R8, every stat graded S to F. Double-click opens that weapon's rivens on "
              "warframe.market.",
    "Misc": "Everything else you can trade. Right-click makes WTS messages for your spares.",
    "Trade Chat": "Pick what to list and a minimum, then press Copy next and paste it in game (Ctrl+V).",
    "Trade Watch": "Reads your screen while you play: prices the relics someone puts in a trade, or finds people in chat "
                   "buying what you have.",
    "Relic Runs": "Paste hosts' messages, or Primes like  Vaub, Limbo, Nek & Boar,  to see which runs you have "
                  "relics for.",
    "Trades": "Every trade AlecaFrame recorded, ranked Bad to Great by warframe.market's price on that day. Click one to "
              "see what was in it.",
    "Stats": "What you have, and what came in and went out. Click a box to see its graph, and hover the graph for exact "
             "values.",
}
CHAT_HELP = """Make lists to paste into trade chat, e.g.
•  every relic with a part worth 35p+ (WTB relics)
•  every Prime set worth 100p+
•  every vaulted Warframe set: Prime sets, at least 0, Warframes, Vaulted

Type = what the part / set is for (relics: only parts of that type count). Prices are your saved ones; Check prices updates them for this list. With a minimum of 0, items without a price are included.

Sellers = how many people sell the item on warframe.market (checked with the prices, kept for a day). 'Most sellers first' puts common items at the top of the list and the first messages, and rare ones at the end.

Popular (relics): for each part worth the minimum, the relic with the most trades in 90 days and the one with the most sellers (often the same). Relics under the min sellers (8 by default) are left out. Leave one out and the next one takes its place.

My rivens / My items for sale: what you're selling on warframe.market, e.g. 'WTS [Sobek Cronican] 500p [Lanka Satiata] 200p'. Price = buyout, or the starting price for auctions. At most 5 rivens go in one message (trade chat's limit).

Custom messages: type your own, one per line - sent exactly as written. What you send here from Sets, Mods, Arcanes, Rivens or Misc lands there too: untick Add prices for the names only."""
CHAT_MSG_HELP = """The list is split into messages that fit trade chat: 180 characters, where the game counts every [link] as 6 extra (Length shows that count). Double-click a message (or Copy next) and paste it in game with Ctrl+V.

Add prices: relics get your 'Pay up to' price (a Good deal - see Relics, All), sets and parts their market price.

Short names (relics): Lith C3,C4,C8 Meso C4,K4. Many more fit in one message, but they aren't links in game. For one price for all of them, put e.g. 6:15p (15p for any 6) in End with.

Each list keeps its own texts, order, Add prices and Short names."""
AUTOPOST_HELP = """Auto-post types your messages into Warframe's chat with AutoHotkey v2 (free, autohotkey.com). Change the keys in Settings.

Before you start: in Warframe, open chat, pick the Trade tab, then close chat.

{last}  -  show the last message sent
{next}  -  send the next message
{auto}  -  automatic posting on / off
{restart}  -  back to message 1
{quit}  -  quit auto-post

{next} sends straight away. In trade chat, press it at most once every 2 minutes - the game drops messages sent sooner. In a DM, tap it once per message to send your whole list.

{auto} posts one message about every 2 minutes while you're not typing, and stops after 30 minutes. Warframe doesn't have to be in front: it's brought forward for each message, then your window comes back, so AlecaFrame's Discord alerts still reach you. Borderless Fullscreen makes the switch instant.

It goes through your messages in order, then starts over. Change the list and it starts again with the new one.

Heads-up: Warframe's rules forbid automation that plays for you. {auto} posts on its own - use it at your own risk, and only while you're watching. Try {next} once first and check the message arrived in Trade."""
WHISPER_HELP = """Each press of {next} in game sends one whisper: opens chat, pastes it and presses Enter. You set the pace - nothing is sent without a press.

It only goes to buyers on your list, in the order you added them, and stops when the list is empty. Click Add on a line to add someone, their number to take them off. A ✓ marks who had theirs.

What it says is under Options: your own words, with or without the price. {last} shows the last whisper sent. After each one you see who's next, and if their message is over 3 minutes old.

If a whisper moves chat to that player's tab, go back to Trade so Buyers can keep reading. While '{next} sends my list' is ticked, {next} and {auto} don't post your Trade Chat messages.

Needs AutoHotkey v2 (free, autohotkey.com). Warframe has to be the window in front. Start it now?"""
WHISPER_NOW_HELP = """Send whispers that buyer straight away: Warframe comes to the front, chat opens, the whisper is pasted and sent. One click = one whisper, only to them. Click a few and they go out one after the other.

After the last one you're back in the window you clicked. Anything you had typed in chat and not sent is cleared.

If chat is open but its text box isn't selected, the box is clicked first.

If Warframe isn't running, or chat is closed or you're in a loading screen, nothing is sent. The buyer stays on your {next} list, and {next} in game sends it.

If a whisper moves chat to that player's tab, go back to Trade so Buyers can keep reading.

To collect buyers first and send with {next}, untick 'Send right away' under Options: the button is Add then. While '{next} sends my list' is ticked, {next} and {auto} don't post your Trade Chat messages.

Needs AutoHotkey v2 (free, autohotkey.com). Send this one now?"""
# Trade Chat's big button and tip depend on what you're listing
CHAT_LOAD_RIVENS = "Load my rivens"
CHAT_LOAD_LISTINGS = "Load my listings"
CHAT_TIP_LISTINGS = ("What you're selling on warframe.market (your name there goes in Settings). Press Load my listings, "
                     "then Copy next or Auto-post.")
CHAT_TIP_RIVENS = ("The rivens you're selling on warframe.market (your name there goes in Settings). Press Load my "
                   "rivens, then Copy next or Auto-post.")
CHAT_TIP_CUSTOM = "Type your own messages, one per line. They're sent exactly as written, with Copy next or Auto-post."
QUICK_START = """Reliquary shows what your Warframe relics, prime parts and other items are worth, using what they've actually been selling for on warframe.market.

EVERY PAGE WORKS THE SAME
•  Pick a page on the left. Mine = what you have, All = everything there is.
•  Lists show the prices saved so far. Check prices (top right) gets today's.
•  Right-click a list to copy it or send it to Trade Chat. Click a column title to sort.
•  ⓘ explains a page in detail: hover over it, or click to keep the text open.

FIRST TIME
1.  Settings, AlecaFrame: tick "Read AlecaFrame's saved inventory", and paste your public token for your trades and stats. Then press Sync AlecaFrame (bottom left).
     No AlecaFrame? On Relics: More, then "Load a relic list from a file…" (one per line, like "Axi A1 x3").
2.  Prime Parts, All: press Check prices to get today's price of every prime part.

WHERE TO FIND WHAT
•  What are my relics worth?  Relics, Mine
•  Is this relic worth buying?  Relics, All: type it (Axi A1). Pay up to = still a good deal
•  What can I sell?  Sets, Mods, Arcanes, Rivens, Misc: right-click for WTS messages
•  Make WTB / WTS messages  Trade Chat
•  What's in this trade? Who's buying what I have?  Trade Watch reads it off your screen, on its page or in its own window
•  Which relic runs can I join?  Relic Runs: paste the hosts' messages
•  How good were my trades? Where did my plat go?  Trades, Stats

Help (bottom left) opens this again."""
REST_MAX_AGE = 7 * 86400  # Mods, Sets...: prices under your minimum that wait longer than this are asked about
LOOKUP_DELAY_MS = 700  # Relics > All checks live prices this long after you stop typing
DATA_MAX_AGE = 3600  # keep the item list + drop tables in memory this long (seconds)

PART_COLS = [  # (id, heading, width, anchor, numeric)
    ("name", "Part", 220, "w", False),
    ("steady", "Price", 50, "center", True),
    ("vs", "× min", 50, "center", True),           # price ÷ your minimum: 2× and up is bold
    ("trend", "Trend", 52, "center", True),        # 2 weeks
    ("outlook", "Outlook", 122, "w", False),       # core.outlook: Resurgence, new price level, high / falling
    ("sold", "Sold/wk", 56, "center", True),
    ("have", "Have", 46, "center", True),          # copies of the part itself (AlecaFrame's lastData.dat)
    ("relics", "Relics", 50, "center", True),      # relics you have that drop it
    ("ducats", "Ducats", 52, "center", True),
    ("vaulted", "Vaulted", 68, "center", False),
    ("age", "Checked", 70, "center", True),
]
OUTLOOK_HELP = ("Outlook = where the price is probably going. Hover over it for details.\n"
                "   Resurgence → Jan 7 = in Prime Resurgence until then. Usually low while Varzia has it, "
                "goes up after\n"
                "   ↓ new: ~9p in 2 wk = released in the last 2 months. New primes drop fast, last release lost "
                "about half in 2 weeks. Hover for the 1 and 2 month guesses\n"
                "   ▼45% Dec 10 = dropped that day and stayed there. Price shown is since then, not the old avg\n"
                "   ↑ high = well over its 30 day avg. These came back down 69% of the time\n"
                "   ↓ falling = well under its 30 day avg. These were back up only 44% of the time\n"
                "   Steady = close to its 30 day avg\n"
                "Day to day moves can't be predicted. Tested on 3 months of warframe.market history and nothing "
                "beat 'it stays about where it is'. Needs the Steady price (Settings).")
PART_HELP = ("Price = Steady price: what it has been selling for lately (7-day average of completed sales)\n"
             "× min = the price compared with your minimum (2.0× = twice it). Parts worth 2× or more are bold.\n"
             "Trend = that average now vs two weeks ago (+12% = rising, -8% = falling)\n"
             "Sold/wk = completed sales on warframe.market in the last 7 days - how popular it is\n"
             "Have = how many of the part you have (AlecaFrame's saved inventory)\n"
             "Relics = how many relics you have that can drop it\n"
             "Vaulted = Yes if none of the relics with this part still drop, No if at least one does, "
             "Resurgence if Varzia sells one of them right now\n"
             "Checked = how long ago its price was fetched\n"
             f"{core.THIN_NOTE}.\n\n"
             f"{OUTLOOK_HELP}\n\n"
             "Click a column title to sort. Double-click a part to open it on warframe.market. A narrow window "
             "leaves out some columns.")
RELIC_COLS = [
    ("relic", "Relic", 80, "center", False),
    ("rarity", "Rarity", 72, "center", False),
    ("intact", "Int", 54, "center", True),      # drop chance
    ("radiant", "Rad", 54, "center", True),
    ("status", "Vaulted", 74, "center", False),
]
MINE_COLS = [  # the inventory: every relic you own
    ("relic", "Relic", 85, "center", False),
    ("match", "Matches", 190, "w", False),      # parts matching a part / frame search; hidden otherwise
    ("qty", "Have", 50, "center", True),
    ("int", "Int", 45, "center", True),
    ("exc", "Exc", 45, "center", True),
    ("fla", "Flaw", 45, "center", True),
    ("rad", "Rad", 45, "center", True),
    ("best", "Most valuable part", 230, "w", False),
    ("price", "Price", 54, "center", True),
    ("outlook", "Outlook", 124, "w", False),       # the most valuable part's
    ("rarity", "Rarity", 72, "center", False),
    ("ev", "Avg/crack", 70, "center", True),
    ("ev_rad", "Avg Rad", 64, "center", True),
    ("status", "Vaulted", 74, "center", False),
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
CHAT_MSG_COLS = [
    ("n", "#", 40, "center", True),
    ("msg", "Message (double-click to copy)", 700, "w", False),
    ("len", "Length", 60, "center", True),   # as the game counts it: each [link] adds 6
]
DEAL_ORDER = {d: i for i, d in enumerate(core.DEAL_LEVELS)}
LOOKUP_COLS = [
    ("relic", "Relic", 85, "center", False),
    ("match", "Matches", 190, "w", False),
    ("own", "Have", 50, "center", True),
    ("best", "Most valuable part", 240, "w", False),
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
    ("best", "Most valuable part", 200, "w", False),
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
    ("best", "Most valuable part", 230, "w", False),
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
    (PART_COLS, ("vs", "age", "ducats", "relics", "vaulted", "trend")),
    (MINE_COLS, ("ev_rad", "outlook", "rarity")),
    (LOOKUP_COLS, ("ev_rad", "outlook", "rarity")),
    (LOOKUP_PART_COLS, ("outlook", "age")),
    (TRADE_COLS, ("ev_rad", "ev", "best", "each", "market", "plat")),
    (RUN_COLS, ("status", "missions", "alts", "cycles")),
    (CHAT_ITEM_COLS, ("trades", "status")),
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


SEARCH_TIP = ("A relic (C6, Axi C6), several (C6, A1, V9), an era (Axi) or a part / frame (chroma, axi chroma)")

STAT_RANGES = {"Last 24 hours": 1, "Last 7 days": 7, "Last 30 days": 30, "Last 90 days": 90, "All time": None}
STAT_SHORT = {"Last 24 hours": "24 h", "Last 7 days": "7 days", "Last 30 days": "30 days", "Last 90 days": "90 days",
              "All time": "All"}
STAT_FROM = "Where from"
TRADE_BEST = "Best sellers"
TRADE_TIP_BEST = "What sells best for you. You only get so many trades a day, so plat per trade comes first."
STAT_VIEWS = {"Amount": "What you had over time", "Gained / used": "What came in and what went out, per day",
              STAT_FROM: "What you sold for plat, and what you spent it on"}
STAT_PAGES = {"Graphs": "Every stat over time", "Week": "One week at a glance: plat, trades, relics and your biggest sales"}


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
        win.withdraw()  # nudge Windows into repainting the title bar
        win.deiconify()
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
GRAPH_POINTS = 200    # more days than this in the range: drawn as one point per few days (a week, a month)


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
        self._plot, self._spans = None, {}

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
        if outlook.startswith("Resurgence"):
            status = ""                                  # 'Resurgence → Jan 7' says it already
        if status:
            y = self._text(c, x, y + 2, status, ui_font(9, "bold"), colour, tw)
        if outlook:
            moving = outlook[:1] in "↑↓▲▼" or outlook.startswith("Resurgence")
            y = self._text(c, x, y + (0 if status else 2), outlook, ui_font(9, "bold" if moving else None),
                           p["orange"] if moving else p["muted"], tw)
        art = max(self.ART, y + 14)
        if self.cv.cget("height") not in (art + self.GRAPH, str(art + self.GRAPH)):
            self.cv.configure(height=art + self.GRAPH)
        c.tag_lower(self._round_rect(c, 0, 0, w - 1, art + self.GRAPH - 1, 10, p["panel"]))
        self._graph(c, p, 14, art, w - 14, art + self.GRAPH - 10)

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

    def _points(self):
        """The range's days; a long range is thinned to one point per few days (avg, middle median, sales
        added up). self._spans: first day -> last day of each such point, for the hover text."""
        pts = core.price_history(self.app.cfg["platform"], self.row["slug"])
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
        slug = self.row["slug"]
        all_pts = core.price_history(self.app.cfg["platform"], slug)
        self._head = c.create_text(x0 + 4, y0, text="Price", font=ui_font(9, "bold"), fill=p["fg"], anchor="nw")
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
        px0, px1, py0, py1 = x0 + 36, x1 - 4, y0 + 24, y1 - 40
        vb0, vb1 = py1 + 6, y1 - 16       # sales bars under the prices
        if len(pts) < 2:
            if not all_pts:
                self.app._fetch_history(slug)
            msg = ("Getting price history…" if slug in self.app._history_busy else
                   "No price history yet. It saves with each price check.")
            c.create_text((x0 + x1) / 2, (py0 + y1) / 2, text=msg, fill=p["muted"], font=ui_font(9))
            return
        t0, t1 = pts[0][0], pts[-1][0]
        vals = [q[1] for q in pts] + [q[2] for q in pts if q[2] is not None]
        lo, hi = min(vals), max(vals)
        pad = max((hi - lo) * 0.08, 1)
        lo, hi = max(0, lo - pad), hi + pad
        X = lambda t: px0 + (t - t0) / max(t1 - t0, 1) * (px1 - px0)
        Y = lambda v: py1 - (v - lo) / (hi - lo) * (py1 - py0)
        grid, faint = mix(p["panel"], p["muted"], 0.25), mix(p["panel"], p["muted"], 0.55)
        for k in range(3):
            v = lo + (hi - lo) * k / 2
            c.create_line(px0, Y(v), px1, Y(v), fill=grid)
            c.create_text(px0 - 6, Y(v), text=f"{v:.0f}", anchor="e", fill=p["muted"], font=ui_font(8))
        top_v = max(q[3] or 0 for q in pts) or 1
        bar = max(1.0, (px1 - px0) / len(pts) - 1)
        for t, _, _, v in pts:
            if v:
                h = (vb1 - vb0) * v / top_v
                c.create_rectangle(X(t) - bar / 2, vb1 - h, X(t) + bar / 2, vb1, fill=grid, outline="")
        meds = [(X(t), Y(m)) for t, _, m, _ in pts if m is not None]
        if len(meds) > 1:
            c.create_line(*[v for xy in meds for v in xy], fill=faint, width=1)
        line = [(X(t), Y(a)) for t, a, _, _ in pts]
        c.create_polygon(px0, py1, *[v for xy in line for v in xy], px1, py1, fill=mix(p["panel"], p["accent"], 0.16),
                         outline="")
        c.create_line(*[v for xy in line for v in xy], fill=p["accent"], width=2)
        c.create_oval(line[-1][0] - 3, line[-1][1] - 3, line[-1][0] + 3, line[-1][1] + 3, fill=p["accent"],
                      outline="")
        fmt = "%b %Y" if t1 - t0 > 300 * core.DAY else "%b %d"
        for t, anchor in ((t0, "w"), (t1, "e")):
            c.create_text(X(t), y1 - 6, text=day_text(t, fmt), anchor=anchor, fill=p["muted"], font=ui_font(8))
        if t1 - t0 > 20 * core.DAY:
            mid = (t0 + t1) / 2
            c.create_text(X(mid), y1 - 6, text=day_text(mid, fmt), fill=p["muted"], font=ui_font(8))
        self._plot = (pts, X, Y, px0, px1, py0, vb1)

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
            c.itemconfigure(self._head, text="Price", fill=p["fg"])
            return
        t, avg, med, vol = min(pts, key=lambda q: abs(X(q[0]) - e.x))
        x, y = X(t), Y(avg)
        c.create_line(x, py0, x, py1, fill=p["border"], tags=("hover",))
        c.create_oval(x - 4, y - 4, x + 4, y + 4, fill=p["accent"], outline=p["fg"], tags=("hover",))
        day = day_text(t, "%b %d %Y")
        if self._spans.get(t, t) != t:                     # a thinned point: the days it covers
            day += " – " + day_text(self._spans[t], "%b %d %Y")
        bits = [day, f"{avg:g}p avg"] + ([f"{med:g}p median"] if med is not None else []) + [f"{vol or 0} sold"]
        c.itemconfigure(self._head, text="   ".join(bits), fill=p["fg"])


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


class PartPane:
    """Prime Parts, right of the list on Mine and on All: the clicked part's card, then the relics that drop it."""

    def __init__(self, paned, app):
        self.app = app
        right = ttk.Frame(paned)
        top = ttk.Frame(right)
        top.pack(fill="x", pady=(6, 8))
        ttk.Label(top, text="Relics that drop it", font=ui_font(10, "bold")).pack(side="left")
        ttk.Checkbutton(top, text="Hide vaulted", variable=app.v_hide_vaulted,
                        command=app._hide_vaulted_changed).pack(side="right")
        self.card = PartCard(right, app, top)
        self.relics = app._tree(right, RELIC_COLS, sortable=False)
        paned.add(right, weight=0)

        def place(e):                                    # its width, once the window's is known; then it's yours to drag
            if e.width > 400:
                paned.unbind("<Configure>")
                app.after_idle(lambda: paned.sashpos(0, e.width - min(440, max(370, round(e.width * 0.34)))))
        paned.bind("<Configure>", place)

    def show(self, row):
        """row: a part as core.part_row gives it; None when none is picked."""
        self.card.show(row)
        t = self.relics
        t.delete(*t.get_children())
        self.app._set_empty(t, "" if row else "Click a part to see\nits price history and\nwhich relics drop it")
        for e in row["relics"] if row else []:
            if self.app.v_hide_vaulted.get() and e["vaulted"] is not False:
                continue
            tag = "vaulted" if e["vaulted"] else ("farmable" if e["vaulted"] is False else "")
            rad = "" if e["radiant"] is None else f"{e['radiant']:g}%"
            t.insert("", "end", tags=(tag,),
                     values=(e["relic"], e["rarity"], f"{e['intact']:g}%", rad, vaulted_text(e["vaulted"])))


# ---------------------------------------------------------------- the Trades page's cards

_fonts = {}


def clip(widget, text, font, room):
    """text as it fits in `room` pixels (or as wide as `room`, a text), cut off with … when it's too long."""
    try:
        from tkinter import font as tkfont
        f = _fonts.get(font) or _fonts.setdefault(font, tkfont.Font(root=widget, font=font))
        room = f.measure(room) if isinstance(room, str) else room
        if f.measure(text) <= room:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            lo, hi = (mid, hi) if f.measure(text[:mid].rstrip() + "…") <= room else (lo, mid - 1)
        return text[:lo].rstrip() + "…"
    except (ImportError, tk.TclError):
        return text


def signed(net):
    """'+65p' / '−36p' / '' for the plat a trade brought in or cost."""
    return f"{'+' if net > 0 else '−'}{abs(net):,}p" if net else ""


def rank_pill(cv, p, x, y, rank, back, tags=()):
    """A trade's rank as a small label at (x, y), its left middle: in its color, Great filled with a ★ (as in Trade
    Watch). Returns where it ends."""
    color, great = p[core.DEAL_COLORS[rank]], rank == "Great"
    i = cv.create_text(x + 8, y, text="★ Great" if great else rank, anchor="w", font=ui_font(9, "bold"),
                       fill=p["fg"] if great else color, tags=tags)
    box = cv.bbox(i)
    end = (box[2] if box else x + 40) + 8
    pill = round_rect(cv, x, y - 10, end, y + 10, 7, fill=mix(back, color, 0.42 if great else 0.16), outline="", tags=tags)
    cv.tag_lower(pill, i)
    return end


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
            c.create_text(x, 45, text=f"{self.rest} not ranked", anchor="w", font=ui_font(9), fill=p["muted"])


class StatTiles:
    """Stats: every stat in a box of its own, what you have of it and what changed. The one you click is on the graph."""
    GAP, LOW, TALL, LEAST = 8, 64, 88, 116       # TALL: with the small graph; LEAST: how narrow one gets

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
        c.create_text(x0, y0, text="Plat from trades, per day", anchor="nw", font=ui_font(10, "bold"), fill=p["fg"])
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
                  "Loading the item list…" if kinds is None else "Nothing sold for plat this week")

    def _sales(self, c, p, x0, y0, x1, y1):
        sales = self.data["sales"]
        c.create_text(x0, y0, text="Biggest sales", anchor="nw", font=ui_font(10, "bold"), fill=p["fg"])
        y = y0 + 26
        if not sales:
            c.create_text(x0, y + 2, text="Nothing sold for plat this week", anchor="nw", font=ui_font(9), fill=p["muted"])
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


class TradeCards:
    """Trades, Cards: every trade as a card with a picture, what it went for and its rank, a few beside each other, under
    the day they were on. Only what's in view is drawn, so years of trades scroll as easily as a week."""
    WIDE, TALL, GAP, HEAD = 280, 88, 10, 34         # a card is at least WIDE; HEAD: the line with the day

    def __init__(self, parent, app, on_pick):
        self.app, self.on_pick = app, on_pick
        self.groups, self.cards, self.places, self.heads, self.empty = [], {}, {}, [], ""
        self.drawn, self.picked, self.over, self.wide = set(), None, None, 0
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
            if y0 <= y + self.TALL and y <= y1 and iid not in self.drawn:
                self.drawn.add(iid)
                self._card(p, self.cards[iid], x, y)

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
                     if cx <= x < cx + self.wide and cy <= y < cy + self.TALL), None)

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
    it, and the single trades of a row of them with one person."""
    MOST = 8         # lines per side; the rest is "and 3 more"

    def __init__(self, parent, app, on_pick):
        self.app, self.on_pick, self.row = app, on_pick, None
        self.cv = tk.Canvas(parent, highlightthickness=0, borderwidth=0, height=300, width=320)
        self.cv.bind("<Configure>", lambda e: self.draw() if abs(e.width - self.width) > 1 else None)
        self.cv.bind("<MouseWheel>", lambda e: self._wheel(-1 if e.delta > 0 else 1))
        self.width = self.tall = 0

    def _wheel(self, way):
        if self.tall > (self.cv.winfo_height() or 0):    # a long one in a low window
            self.cv.yview_scroll(way, "units")

    def show(self, row):
        """row: App._trade_details'; None when no trade is clicked."""
        self.row = row
        self.cv.yview_moveto(0)
        self.draw()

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
        item_picture(c, self.app, p, r["face"], 78, y + 62, 128)
        x, room = 156, w - 156 - 12
        end = text(c, x, y, r["title"], ui_font(11, "bold"), p["fg"], room)
        end = text(c, x, end + 2, r["price"], ui_font(20, "bold"), p["fg"], room)
        if r["rank"]:
            rank_pill(c, p, x, end + 15, r["rank"], p["panel"])
            end += 30
        y = max(y + 130, text(c, x, end + 2, r["who"], small, p["muted"], room)) + 10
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
            for face, label, worth in things[:self.MOST]:
                img = None if not face else self.app.art.get(        # a part by its type, as in the other lists
                    face["part"] if face["part"] and not is_blueprint(face["part"]) else face["thumb"], LIST_SHRINK)
                if img is not None:
                    c.create_image(29, y + 12, image=img)
                left = 48 if face else 16
                i = c.create_text(w - 16, y + 12, text=worth, anchor="e", font=small, fill=p["muted"])
                box = c.bbox(i) if worth else None
                c.create_text(left, y + 12, text=clip(c, label, small, (box[0] if box else w - 16) - 8 - left), anchor="w",
                              font=small, fill=p["fg"])
                y += 28
            if len(things) > self.MOST:
                c.create_text(48, y + 8, text=f"and {len(things) - self.MOST} more", anchor="w", font=small, fill=p["muted"])
                y += 24
            y += 6
        if r["kids"]:
            c.create_line(16, y, w - 16, y, fill=p["border"])
            c.create_text(16, y + 8, text=f"{len(r['kids'])} trades, ranked as one deal" if r["rank"] else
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
        if str(c.cget("height")) != str(tall):
            c.configure(height=tall)
        c.configure(scrollregion=(0, 0, w, tall))
        c.tag_lower(round_rect(c, 0, 0, w - 1, tall - 1, 10, fill=p["panel"], outline=""))

    def _link(self, c, p, x, y, text, iid):
        i = c.create_text(x, y, text=text, anchor="nw", font=ui_font(9), fill=p["link"], tags=("up",))
        self._clickable(c, "up", iid)
        box = c.bbox(i)
        return box[3] if box else y + 16

    def _clickable(self, c, tag, iid, back=None, p=None):
        c.tag_bind(tag, "<Button-1>", lambda e: self.app.after_idle(lambda: self.on_pick(iid)))

        def over(on):
            c.configure(cursor="hand2" if on else "")
            if back:
                c.itemconfigure(back, fill=p["hover"] if on else p["panel"])
        c.tag_bind(tag, "<Enter>", lambda e: over(True))
        c.tag_bind(tag, "<Leave>", lambda e: over(False))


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
                 borderwidth=1, wraplength=self.wrap, padx=6, pady=4).pack()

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
    ttk.Label(body, text=text, justify="left", wraplength=520).pack(anchor="w")
    ttk.Button(body, text="Close", command=win.destroy).pack(anchor="e", pady=(12, 0))
    win.bind("<Escape>", lambda e: win.destroy())
    style_plain(win, PALETTES[current_mode()])
    x, y = anchor.winfo_rootx() + 10, anchor.winfo_rooty() + anchor.winfo_height() + 6
    if middle:
        win.update_idletasks()
        x = anchor.winfo_rootx() + ((anchor.winfo_width() or 0) - (win.winfo_reqwidth() or 0)) // 2
        y = anchor.winfo_rooty() + max(0, (anchor.winfo_height() or 0) - (win.winfo_reqheight() or 0)) // 2
    win.geometry(on_screen(win, x, y))
    dark_titlebar(win, current_mode() == "dark")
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
        text.insert("end", "The patch notes (CHANGELOG.md) aren't next to Reliquary.")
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
    try:                                                 # centred on Reliquary's window (cosmetic)
        root = anchor.winfo_toplevel()
        win.geometry(f"+{root.winfo_rootx() + max(0, (root.winfo_width() - 640) // 2)}"
                     f"+{root.winfo_rooty() + max(0, (root.winfo_height() - 520) // 2)}")
    except (AttributeError, TypeError, tk.TclError):
        pass
    dark_titlebar(win, current_mode() == "dark")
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
            names = "Tip: to host relics, select them in the list first\n(Ctrl+click for several) - or right-click one"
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
        ttk.Label(body, style="Muted.TLabel", text="Bot's default = RelicBot's usual way to run that relic "
                                                   "(or your own RELIC DEFAULTS). 1/4 = just you. A traces farm "
                                                   "only needs the era.",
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
        dark_titlebar(self, current_mode() == "dark")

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
        self.app.v_status.set(f"Copied {len(lines)} VRC host{'s' if len(lines) > 1 else ''} - paste it in VRC's "
                              "#recruitment (one message hosts them all).")
        self.destroy()


# ---------------------------------------------------------------- update popup

class RivenPictureDialog(tk.Toplevel):
    """Rivens > Picture…: your rivens as one picture (stats, grades, rerolls, price) to post where you sell them."""

    def __init__(self, app, rivens, note):
        super().__init__(app)
        self.app, self.rivens = app, rivens[:core.RIVEN_PICTURE_MAX]
        self.closed, self.turn, self.drawn, self.img, self._later = False, 0, False, None, None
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
        Tooltip(c, "What you list each riven at on warframe.market. Ones you don't list show no price")
        ttk.Label(self, text=note, style="Muted.TLabel", padding=(12, 0)).pack(anchor="w")
        mid = ttk.Frame(self, padding=(12, 8))
        mid.pack()
        self.cv = tk.Canvas(mid, width=770, height=480, highlightthickness=0, borderwidth=0,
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
        Tooltip(t, "The same rivens written out, for places that don't take pictures")
        self.v_title.trace_add("write", lambda *_: self.changed())
        self.v_prices.trace_add("write", lambda *_: self.changed())
        self.bind("<Escape>", lambda e: self.destroy())
        self.bind("<MouseWheel>", lambda e: self.cv.yview_scroll(-1 if e.delta > 0 else 1, "units"))
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        style_plain(self, PALETTES[current_mode()])
        dark_titlebar(self, current_mode() == "dark")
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
        self._work("draw", lambda: core.save_riven_picture(self.rivens, big, title, prices, preview=small))

    def done(self, what, turn, error):
        if self.closed or turn != self.turn:         # shut, or changed since
            return
        if what == "copy":
            self._busy(f"Couldn't copy it: {error}" if error else "Copied - paste it with Ctrl+V.")
            return
        if error:
            self._busy(f"Couldn't draw it: {error}")
            return
        self.drawn = True
        self._busy("")
        self.img = tk.PhotoImage(master=self, file=self._file(f"{turn}s.png"))
        self.cv.delete("all")
        self.cv.create_image(0, 0, image=self.img, anchor="nw")
        self.cv.configure(scrollregion=(0, 0, self.img.width(), self.img.height()))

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
        self.lbl.config(text="Copied as text - paste it with Ctrl+V.")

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
        ttk.Label(body, text=f"Reliquary {info['version']} is available", font=ui_font(12, "bold")).pack(anchor="w")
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
        dark_titlebar(self, current_mode() == "dark")

    def close(self):
        self.app.update_dlg = None
        self.destroy()

    def later(self):
        self.close()

    def skip(self):
        self.app.cfg["skip_version"] = self.info["version"]
        self.app.save_cfg()
        self.app.v_status.set(f"Skipping {self.info['version']} - the next version will ask again.")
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
        ttk.Label(body, text="You can keep using Reliquary while it runs. Stop keeps the prices checked so far.",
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
        dark_titlebar(self, current_mode() == "dark")
        self.geometry(f"+{app.winfo_rootx() + max(0, (app.winfo_width() - 500) // 2)}"
                      f"+{app.winfo_rooty() + max(0, (app.winfo_height() - 180) // 3)}")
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


def on_screen(win, x, y, margin=10):
    """'+x+y' moved up / left as needed so the whole window fits on its monitor, above the taskbar."""
    try:
        win.update_idletasks()
        w, h = int(win.winfo_reqwidth()), int(win.winfo_reqheight())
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
             help="Relics, parts, mods, arcanes and rivens you have, from AlecaFrame's lastData.dat whenever it "
                  "changes (at loading screens). No token needed. Only as fresh as AlecaFrame's last sync.\n\n"
                  "Sets, Mods, Arcanes, Rivens and Misc need this.")
        r = line(f, "Public token")
        e = ttk.Entry(r, textvariable=self.v_token, width=30, show="•")
        e.pack(side="left", padx=(6, 0))
        ttk.Checkbutton(r, text="Show", command=lambda: e.config(show="" if e.cget("show") else "•")) \
            .pack(side="left", padx=(8, 0))
        note(f, "For your trades and stats. In AlecaFrame: Stats tab → Create Public Link → tick 'relics' → "
                "Generate token. Use the public token, never your userHash.")
        line(f, tick("Sync before every price check on Relics", self.v_auto),
             help="Gets your relics from AlecaFrame each time you press Check prices on Relics, Mine.")
        line(f, "Sync stats every", number(self.v_sync), "minutes while open  (0 = off)",
             help="Gets your trades and stats. Every 30 seconds while Trade Watch looks for buyers, so what you just sold "
                  "isn't offered again.")

        f = group(left, "warframe.market")
        line(f, "Your name there", entry(self.v_wfm_user, 24),
             help="Marks what you have listed, and lets Trade Chat list your rivens and items for sale. Your "
                  "listings are public, so no password is needed.")
        line(f, "Platform", choice(self.v_platform, [l for l, _ in PLATFORMS]),
             help="Each platform has its own market and prices. Pick the one your account trades on.")

        f = group(left, "Reading trade chat")
        r = line(f, tick("Learn from what it sees", self.v_learn),
                 help="For Trade Watch, Buyers, with the game at 1920x1080.\n\nLearns how letters look from item names and "
                      "times it is certain of. Lines it isn't sure about are saved so you can say what they are "
                      "(Check lines). Those have players' names in them. All of it stays on this PC.")
        self.b_lines = ttk.Button(r, command=lambda: ChatLinesDialog(self))
        self.b_lines.pack(side="left", padx=(10, 0))
        self.count_lines()

        # --- how it looks
        f = group(right, "Look")
        line(f, "Theme", choice(self.v_theme, [l for l, _ in THEME_CHOICES]))
        line(f, tick("Say what each page is for, under its name", self.v_tips))

        # --- prices
        f = group(right, "Prices")
        refresh = time.strftime("%H:%M", time.localtime(core.steady_rollover() + core.DAY))
        line(f, tick("Include full sets in Prime Parts, All", self.v_sets))
        line(f, "Skip parts more than", number(self.v_week), "plat under your minimum this week,",
             help="Only used when prices have to be asked for one by one, which takes a few minutes: parts that were far "
                  "too cheap lately are skipped then, more than this under your minimum, or under half of it (a third for "
                  "this month), whichever skips more. One that suddenly jumps is picked up once its saved price "
                  "gets old.\n\n"
                  f"Prices are warframe.market's daily figures, so each is checked once a day, after they update "
                  f"(about {refresh} your time). Fine to leave alone.")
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
        help_icon(grid, "The keys in game for Trade Chat's Auto-post, as AutoHotkey writes them: F9, ^F9 = Ctrl+F9, "
                        "!F9 = Alt+F9, +F9 = Shift+F9, ^q = Ctrl+Q, Numpad1. Change them if they clash with your "
                        "other scripts, then start auto-post again.").grid(row=2, column=2, sticky="w", padx=(10, 0))

        # --- buttons
        b = ttk.Frame(self, padding=(18, 0, 18, 14))
        b.pack(fill="x")
        ttk.Button(b, text="Reset to defaults", command=self.reset).pack(side="left")
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(b, text="Save", style="Accent.TButton", command=self.save).pack(side="right", padx=8)

        style_plain(self, PALETTES[current_mode()])
        self.geometry(on_screen(self, app.winfo_rootx() + 80, app.winfo_rooty() + 60))
        dark_titlebar(self, current_mode() == "dark")
        self.grab_set()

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
        self.v_learn.set(d["chat_learn"])
        self.v_theme.set(next(l for l, k in THEME_CHOICES if k == d["theme"]))
        self.v_tips.set(True)
        for action, key in core.AUTOPOST_KEYS.items():
            self.v_keys[action].set(key)

    def clear_cache(self):
        if messagebox.askyesno("Forget saved prices",
                               "Delete all saved prices? The next check will get every price again.", parent=self):
            core.clear_price_cache()
            self.app.v_status.set("Saved prices cleared - the next check gets everything.")

    def save(self):
        try:
            week, month = float(self.v_week.get()), float(self.v_month.get())
            sync = float(self.v_sync.get())
        except ValueError:
            messagebox.showerror("Settings", "The plat and minutes boxes need numbers.", parent=self)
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
        Tooltip(self.b_right, "Fix the text first if it's wrong. Enter does the same")
        self.b_skip = ttk.Button(b, text="Can't tell", command=self.skip)
        self.b_skip.pack(side="left", padx=6)
        Tooltip(self.b_skip, "Throws this line away")
        ttk.Button(b, text="Close", command=self.destroy).pack(side="right")
        t = ttk.Button(b, text="Forget everything", command=self.forget)
        t.pack(side="right", padx=6)
        Tooltip(t, "Deletes the saved lines and what was learned. Reading goes back to how it came")
        self.bind("<Escape>", lambda e: self.destroy())
        self.show()
        style_plain(self, PALETTES[current_mode()])
        self.geometry(on_screen(self, settings.winfo_rootx() + 40, settings.winfo_rooty() + 40))
        dark_titlebar(self, current_mode() == "dark")
        self.grab_set()

    def show(self):
        """The oldest line that's left."""
        lines = core.chat_lines_to_check()
        self.line = lines[0] if lines else None
        self.img = tk.PhotoImage(master=self, data=core.chat_line_picture(self.line), format="PPM") if lines else ""
        self.pic.config(image=self.img)
        self.v_text.set(core.chat_line_text(self.line) if lines else "")
        self.lbl.config(text=f"{len(lines)} to check. Not sure about: {'  '.join(core.chat_line_doubts(self.line))}\nIs this what "
                             f"it says? {core.CHAT_PICTURE} is a picture, like the one after a name. Capitals and signs "
                             "count." if lines else
                        "Nothing to check. Lines show up here when Trade Watch, Buyers reads one it isn't sure about.")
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
        if messagebox.askyesno("Forget everything", "Delete the saved lines and what was learned from chat?", parent=self):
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
        self.art = Art(self)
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
        self.sort_state = {}
        self._last_sort = {}  # tree -> (column, numeric, descending): re-applied when a table is refilled
        self.last_params = None
        self._data = None  # in-memory item list + drop tables (see _game_data)
        self._index_for, self._index = None, {}      # the data _relic_index was built from, and the index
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
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._thr_job = None
        self.long_dlg, self._long_ok = None, False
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
            pane.card.draw()
        self.mine.tag_configure("hit", foreground=p["green"])
        self.mine.tag_configure("unknown", foreground=p["red"])
        self._theme_history(p)
        self._draw_trades()
        self._ranks_soon()
        self.runs.tag_configure("ready", foreground=p["green"])
        self.chat_msgs.tag_configure("sent", foreground=p["green"], font=ui_font(9, "bold"))
        self.runs.tag_configure("refine", foreground=p["orange"])
        self.runs.tag_configure("none", foreground=p["grey"])
        self.run_alts.tag_configure("ready", foreground=p["green"])
        if self.trade_watch is not None:
            self.trade_watch._colour()
            self.trade_watch._draw()
        self.prime_rows.tag_configure("ready", foreground=p["green"])
        self.prime_rows.tag_configure("none", foreground=p["grey"])
        if hasattr(self, "stats_canvas"):
            self._draw_stats()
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
        Tooltip(self.b_launch, "Start your own programs, scripts and websites from here - add them once")
        ttk.Button(low, text="Settings", style="Nav.TButton", command=lambda: SettingsDialog(self)).pack(fill="x")
        self.b_help = ttk.Button(low, text="Help", style="Nav.TButton", command=self.show_quick_start)
        self.b_help.pack(fill="x")
        self.b_sync = ttk.Button(low, text="Sync AlecaFrame", command=self._aleca_now)
        self.b_sync.pack(fill="x", padx=4, pady=(8, 3))
        Tooltip(self.b_sync, "Gets what you own, your trades and your stats from AlecaFrame. AlecaFrame itself "
                             "updates at loading screens, so visit your orbiter first.")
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
        need += (len(NAV) + 1) * (HEAD_GAP - self._head_gap) - space(self._nav_pad)          # without any of it
        pad = next((p for p in range(NAV_PAD, 0, -1) if need + space(p) <= have), 0)
        gap = HEAD_GAP if need + space(pad) <= have else 5       # still too short: the groups closer too
        if have > 100 and (pad, gap) != (self._nav_pad, self._head_gap):
            self._nav_pad, self._head_gap = pad, gap
            ttk.Style(s).configure("SideHead.TLabel", padding=(10, gap, 0, 3))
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
        Tooltip(self.b_all, "Everything there is, whether you have it or not")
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
        Tooltip(b, "What changed in your relics each time they updated: bought, cracked, refined, traded")
        b = self.b_mine_more = ttk.Button(box, text="More ▾", command=self._mine_more_menu)
        b.pack(side="left", padx=(6, 0))
        Tooltip(b, "Share your relics with a friend, compare with theirs, or load a list from a file (no AlecaFrame)")
        box = self._head_boxes["Relic Runs"] = ttk.Frame(self.head_more)
        b = ttk.Button(box, text="Host a run…", command=lambda: VrcHostDialog(self, []))
        b.pack(side="left")
        Tooltip(b, "Makes the message for hosting in Vaulted Relic Community (VRC). To host relics, right-click "
                   "them on Relics")

        box = self._head_boxes["Rivens"] = ttk.Frame(self.head_more)
        b = ttk.Button(box, text="Picture…", command=self.open_riven_picture)
        b.pack(side="left")
        Tooltip(b, "Your rivens as one picture with stats, grades and prices, to post where you sell them. Select "
                   "the ones you want first (Ctrl+click for several), or it takes the list as you filtered it")

        box = self._head_boxes["Trades"] = ttk.Frame(self.head_more)
        self.b_trade_views = {}
        for view, tip in (("Cards", "Each trade as a card with its picture, under the day it was on"),
                          ("Table", "Every number in columns. Click a column title to sort"),
                          (TRADE_BEST, "What brings you the most plat per trade, and what of it you have to sell now")):
            b = self.b_trade_views[view] = ttk.Button(box, text=view, command=lambda v=view: self.set_trade_view(v))
            b.pack(side="left")
            Tooltip(b, tip)

        box = self._head_boxes["Stats"] = ttk.Frame(self.head_more)
        self.b_stat_pages = {}
        for name, tip in STAT_PAGES.items():
            b = self.b_stat_pages[name] = ttk.Button(box, text=name, command=lambda n=name: self._set_stat("stat_page", n))
            b.pack(side="left")
            Tooltip(b, tip)

        box = self._head_boxes["Trade Watch"] = ttk.Frame(self.head_more)
        self.v_watch_own = tk.BooleanVar(value=self.cfg.get("watch_own", False))
        self._tick(box, self.v_watch_own, "In its own window", self._watch_own,
                   "Takes it out of this page, e.g. for a second screen. Reading and your list go on, and next time it opens "
                   "the same way").pack_configure(padx=(0, 10))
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
        for name, box in self._head_boxes.items():
            if name == page:
                box.pack(side="left")
            else:
                box.pack_forget()
        if page in self._head_boxes:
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
            m.add_command(label="Nothing here yet - add programs and sites you use often", state="disabled")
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
            return messagebox.showinfo("Reliquary", f"There's no icon in {os.path.basename(path)}. Pick an .ico file, or a "
                                                    "program that has the icon you want.")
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
        ttk.Label(body, style="Muted.TLabel", text="The order here is the order in the menu. Pinned tools also get "
                                                   "their own button in the sidebar, under My tools.") \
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
        Tooltip(self.b_tool_icon, "The picture on its button: its program's own, or another one you choose")
        self.tools_tree = self._tree(body, TOOL_COLS, sortable=False, copyable=False)
        self.tools_tree.bind("<<TreeviewSelect>>", lambda _e: self.v_tool_name.set(
            (self._tool_item() or {}).get("name", "")))
        self._fill_tools(0)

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
            if messagebox.askyesno("Reliquary", f"{item['name']} isn't there any more:\n{path}\n\n"
                                                "Remove it from My tools?"):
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
        icons = None if groups else "part" if cols in (PART_COLS, LOOKUP_PART_COLS, self.INV_COLS["Prime Parts"]) else \
            "relic" if cols in (RELIC_COLS, MINE_COLS, LOOKUP_COLS) else None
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
            anchor = "e" if numeric else anchor          # numbers line up on the right, easier to compare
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
        t._text = {c[0] for c in cols if c[3] == "w" and not c[4]}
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
        Tooltip(sp, f"Only what sells for this or more. Empty = everything.{note}\n{STEADY_HELP}")
        ttk.Label(f, text="under").pack(side="left", padx=(2, 0))
        e = ttk.Entry(f, textvariable=under, width=5)
        e.pack(side="left", padx=(6, 4))
        Tooltip(e, "Only what sells for less than this. Empty = no limit.\nIf it's the first number or less, you see "
                   "everything under it and the first doesn't count.")
        ttk.Label(f, text="plat").pack(side="left")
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
        f = self._worth_box(bar, least, under, " Relics and Prime Parts share this number", show)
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
        bar = self._list_bar(left, PART_HELP, self.v_filter, "Part of a name. Finds parts under your minimum too (grey)")
        self.v_parts_vaulted = tk.StringVar(value=VAULTED_ANY[0])
        self._pick(bar, self.v_parts_vaulted, VAULTED_ANY, self._fill_parts,
                   "Not vaulted = at least one relic with it still drops")
        self.v_parts_under = tk.StringVar(value="")
        self.v_parts_worth = tk.BooleanVar(value=True)     # False: the box is empty, so it's every part
        for v in (self.v_parts_under, self.v_parts_worth):
            v.trace_add("write", lambda *_: self._fill_parts())
        self._minimum_box(bar, self.v_parts_worth, self.v_parts_under)
        self.parts = self._tree(left, PART_COLS)
        self.parts.bind("<<TreeviewSelect>>", lambda e: self._fill_relics())
        self.parts.bind("<Double-1>", self._open_market)
        pw.add(left, weight=1)

        self.v_hide_vaulted = tk.BooleanVar(value=False)
        self.all_pane = PartPane(pw, self)

    def _build_mine_tab(self):
        """Relics > Mine: every relic you own."""
        tab = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(tab, text="Relics, Mine")
        top = ttk.Frame(tab)
        self.v_mine_filter = tk.StringVar()
        self.v_mine_filter.trace_add("write", lambda *_: self._fill_mine())
        bar = self._list_bar(
            top, "Every relic you own, as of the last sync. Saved prices show straight away; Check prices gets "
                 "live ones.\n\n"
                 "Int / Exc / Flaw / Rad = how many you have at each refinement.\n\n"
                 "Worth at least = only relics whose best part sells for that much. Empty it to see them all, "
                 "the ones worth it in green.\n\n"
                 "Avg/crack = what one crack is worth on average: every part's price x its drop "
                 "chance, added up. A Rare part only drops 2% of the time from an Intact relic "
                 "(10% Radiant), so a relic with a 50p Rare can be worth less per crack than one "
                 "with a 30p Common. Compare Avg/crack with Avg Rad to see whether refining "
                 "is worth the Void Traces.\n\n"
                 f"{core.THIN_NOTE}. An * on Avg/crack means at least one part's price was thin.",
            self.v_mine_filter, SEARCH_TIP + "\n"
            "Add:  >30 = best part 30p+  ·  int / exc / flaw / rad  ·  vaulted / unvaulted / resurgence\n"
            "e.g.  lith >30 rad")
        self.v_refine = tk.StringVar(value=REFINE_FILTERS[0])
        self._pick(bar, self.v_refine, REFINE_FILTERS, self._fill_mine,
                   "Only relics you have at least one of at this refinement")
        self.v_mine_vaulted = tk.StringVar(value=VAULTED_ANY[0])
        self._pick(bar, self.v_mine_vaulted, VAULTED_ANY, self._fill_mine)
        self.v_only_worth = tk.BooleanVar(value=True)      # what you want most of the time (False: the box is empty)
        self.v_mine_under = tk.StringVar(value="")
        for v in (self.v_mine_under, self.v_only_worth):
            v.trace_add("write", lambda *_: self._fill_mine())
        self._minimum_box(bar, self.v_only_worth, self.v_mine_under)
        self.v_show_inside, attach = self._inside_box(bar, "mine_inside", False, self._fill_contents)

        self.mine = self._tree(top, MINE_COLS, multi=True)
        self.mine.bind("<<TreeviewSelect>>", lambda e: self._fill_contents())
        self.mine.bind("<Double-1>", lambda e: None)
        tab.add(top, weight=3)

        bot = self.mine_bot = ttk.Frame(tab)
        self.mine_pw = tab
        self.lbl_contents = ttk.Label(bot, text="Click a relic to see everything in it", font=ui_font(10, "bold"))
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
            top, "Thinking of buying a relic? Search for it. Type a relic code to see every relic with that code "
                 "(Lith C6, Meso C6, ...), or a full name for just one.\n\n"
                 "Or search by part / frame / weapon name: 'chroma' lists every relic with a Chroma "
                 "Prime part ('Matches' shows which), 'chroma systems' narrows it, 'axi chroma' keeps "
                 "only Axi relics.\n\n"
                 "It searches as you type. Saved prices show instantly; any older than 2 hours are then "
                 "checked live and update in place - watch the 'Checked' column. Check prices gets all of them "
                 "live.\n\n"
                 "Avg/crack is what one crack is worth on average - a good guide to what the relic itself is worth "
                 "paying for.\n\n"
                 "Pay up to = the most you can pay per relic (and for 6) and still have a Good deal "
                 "(same rule as on Trades). Mostly the best part - 24p of best part for every 3p "
                 "you pay. A third depends on the average per crack vs a typical relic with that best "
                 "part: two good parts or a good common -> a bit more, one good part and junk -> a bit "
                 "less. Never more than the average per crack.\n\n"
                 f"{core.THIN_NOTE}.", self.v_lookup, SEARCH_TIP)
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
        self.lbl_lookup_parts = ttk.Label(bot, text="Click a relic to see everything in it", font=ui_font(10, "bold"))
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
        help_icon(bar, "Every time your relic list updates (Sync AlecaFrame or a relic list file), "
                       "each relic that changed gets a row.\n\n"
                       "Bought 30 → +30. Used in a run → −1. Refined (AlecaFrame only) → 0 with e.g. "
                       "'refined: Radiant +1, Intact −1'.\n\n"
                       "What happened: changes that match a trade AlecaFrame recorded since the last update "
                       "are 'Traded'; other gains are 'Reward' (mission rewards, relic packs, ...) and other "
                       "losses 'Cracked'. Needs your AlecaFrame token in Settings so trades are known - "
                       "without it every purchase looks like a reward. One update can mix runs and trades, "
                       "e.g. 'Traded +6, Reward +2'.\n\n"
                       "Rows from the same update share a background shade. Click a column title to sort; "
                       "search to see one relic's history.\n\n"
                       "Best part = Steady price of the most valuable part in that relic. "
                       "Click a row to see every part; prices older than 2 hours are refreshed live.\n\n"
                       "AlecaFrame only updates at loading screens, so visit your orbiter before you sync.") \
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
        self.lbl_hist_parts = ttk.Label(bot, text="Click a row to see the parts in that relic", font=ui_font(10, "bold"))
        self.lbl_hist_parts.pack(anchor="w", pady=4)
        self.hist_parts = self._tree(bot, LOOKUP_PART_COLS, rows=6)
        self.hist_parts.bind("<Double-1>", self._open_history_part)
        tab.add(bot, weight=0)
        self._hist_part_row = None
        self._theme_history(PALETTES[current_mode()])
        style_plain(win, PALETTES[current_mode()])
        dark_titlebar(win, current_mode() == "dark")
        self._fill_history()

    def _build_stats_tab(self):
        tab = self.stats_page = ttk.Frame(self.nb)
        self.nb.add(tab, text="Stats")
        reset = time.strftime("%H:%M", time.localtime(time.time() // core.STAT_DAY * core.STAT_DAY))
        bar = self._stat_bar = self._list_bar(
            tab, "What you have and how it changed, from the history AlecaFrame records while you play.\n\n"
                 "Each box: what you have now and the change in the period you picked. Relics opened and Trades: how many in that "
                 "period. Click one for its graph (or use the Left and Right keys).\n\n"
                 "Gained = every increase added up. Used = every decrease added up. Net = the two together.\n"
                 "Gained / used shows them per day (per hour for 24 h, per week or month over a long time).\n"
                 "'Days before' = the same number of days just before this period.\n"
                 "Where from (Platinum) = what you sold for plat and what you spent it on, from your trades. Not from trades = "
                 "the rest: the game's market, plat you bought, and what AlecaFrame hasn't seen yet (it looks at loading "
                 "screens).\n\n"
                 "Trades left: you get as many a day as your mastery rank, founders 2 more. If you once did more than your rank "
                 "allows, that number counts.\n\n"
                 f"Week (top right) = one week at a glance, from Monday's reset ({reset} your time) like the game's own week. "
                 "The small number in a box = the week before, up to the same day and hour.\n\n"
                 f"A day here runs from the game's daily reset to the next, {reset} your time. 7 days = today and the 6 days "
                 "before it.\n\n"
                 "AlecaFrame keeps about one point a day, so Reliquary also saves a snapshot every time it "
                 "syncs (Sync AlecaFrame, and automatically every 15 minutes while it's open - "
                 "change in Settings). More snapshots = more detail within a day.")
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
            page, "Every trade AlecaFrame recorded, ranked by what warframe.market's price was on that day.\n\n"
                 "Market = the Steady price (7-day average of completed sales) of what you sold or bought, on the day of the "
                 "trade. vs market = how far over or under it the trade was.\n"
                 "Selling: under the market price = Bad, at it = OK, "
                 f"{core.RATE_GOOD[0]:.0%} over (and {core.RATE_GOOD[1]}p) = Good, "
                 f"{core.RATE_GREAT[0]:.0%} over (and {core.RATE_GREAT[1]}p) = Great. Buying is the other way round: "
                 "over the market price is Bad, half price is as good as selling for double.\n\n"
                 "•  All the parts of a set together count as the set.\n"
                 "•  Several things in one trade are added up. So is anything you got or gave besides plat, at its own "
                 "market price.\n"
                 "•  AlecaFrame doesn't say an arcane's rank: it counts as unranked or maxed, whichever is nearer "
                 "to what was paid.\n"
                 "•  An Ayatan you gave along with something else is a present: it doesn't count. On its own it does.\n"
                 "•  Rivens have no Steady price, so a trade with one gets no rank.\n"
                 "•  '?' = no price saved for that day: press Check prices. warframe.market only goes back 90 days.\n"
                 "•  * = fewer than 3 sales that week.\n\n"
                 "Relic trades (you got relics and nothing else) are ranked by what's inside, at today's prices:\n"
                 "Paid/relic = what you gave (plat, plus parts at their price) ÷ relics you got.\n"
                 "Best part = price of the most valuable part in the relic.\n"
                 "Avg/crack and Avg Rad = average plat per crack at Intact and Radiant.\n"
                 "(Several kinds of relic in one trade: Best part shows the top one; the rank uses each relic's "
                 "best part averaged by count, so 1 good relic in 6 doesn't rate like 6. Averages are "
                 "weighted by count too.)\n"
                 "The rank is mostly the best part's price vs what you paid per relic (a third from the average "
                 "per crack vs a typical relic, so two good parts or a good common count too). At 3p a relic "
                 "(6 for 18p): best part 14p or less = Bad, 24p+ = Good, 33p+ = Great, in between = OK - "
                 "scaled to what you actually paid (at 6p each you'd need 48p+ for Good). One level lower "
                 "if the average per crack (Radiant, or Intact if higher) is below what you paid.\n\n"
                 "Several trades with the same person, each within 30 minutes of the last, are one row, "
                 "ranked as one deal (Axi C11 x12). The single trades are beside the cards, or under ▸ in the table. "
                 "Relic trades together with others: only the single ones have a rank.\n\n"
                 "Cards / Table (top right) changes how the page looks. Both show the same trades.\n\n"
                 "Best sellers (top right): what you sold for plat, the most plat per trade first. You only get so many trades "
                 "a day.\n"
                 "•  Usually for = the middle one of what a trade with it brought you. All the parts of a set count as the set. "
                 "Different things in one trade share its plat by their price that day. An Ayatan next to something else is a "
                 "present and counts for nothing, and what you gave away without plat isn't a sale.\n"
                 "•  You have = the ones you could sell now, not in a build, at that rank.\n"
                 "•  + puts it in a WTS message on Trade Chat, under Custom messages. Nothing is posted by that, unless "
                 "auto-post is already running with those messages.")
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
        self._tick(self._best_boxes[1], self.v_best_have, "Only what I have to sell now", self._best_have_changed)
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
        self.trade_detail = TradeDetail(bot, self, self._pick_trade)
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
                  self.trade_detail.cv, self._trade_part_bar, self.trade_parts.box):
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
            self.trade_detail.cv.pack(fill="x", padx=(6, 0))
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
                 ("spare", "Spare", 52, "center", True), ("price", "R0 p", 56, "center", True),
                 ("max", "Max p", 56, "center", True), ("sold", "Sold/wk", 62, "center", True),
                 ("worth", "Worth", 62, "center", True), ("spare_worth", "Spare worth", 80, "center", True),
                 ("listed", "Listed", 52, "center", False)],
        "Sets": [("name", "Set", 220, "w", False), ("parts", "Parts", 56, "center", True),
                 ("complete", "Full sets", 62, "center", True), ("built", "Built", 46, "center", True),
                 ("mastered", "Mastered", 66, "center", False), ("spare", "Spare", 52, "center", True),
                 ("price", "Set p", 56, "center", True), ("parts_total", "Parts p", 60, "center", True),
                 ("sell_as", "Sell as", 58, "center", False), ("missing", "Missing p", 70, "center", True),
                 ("ducats", "Ducats", 56, "center", True), ("ppd", "p/ducat", 60, "center", True),
                 ("vaulted", "Vaulted", 62, "center", False), ("sold", "Sold/wk", 62, "center", True),
                 ("spare_worth", "Spare worth", 80, "center", True), ("listed", "Listed", 52, "center", False)],
        "Prime Parts": [("name", "Part", 250, "w", False), ("have", "Have", 50, "center", True),
                        ("spare", "Spare", 52, "center", True), ("price", "Price", 56, "center", True),
                        ("sold", "Sold/wk", 62, "center", True), ("worth", "Worth", 62, "center", True),
                        ("spare_worth", "Spare worth", 80, "center", True), ("ducats", "Ducats", 56, "center", True),
                        ("ppd", "p/ducat", 60, "center", True), ("vaulted", "Vaulted", 78, "center", False),
                        ("listed", "Listed", 52, "center", False)],
        "Misc": [("name", "Item", 250, "w", False), ("have", "Have", 50, "center", True),
                 ("spare", "Spare", 52, "center", True), ("price", "Price", 56, "center", True),
                 ("sold", "Sold/wk", 62, "center", True), ("worth", "Worth", 62, "center", True),
                 ("spare_worth", "Spare worth", 80, "center", True), ("listed", "Listed", 52, "center", False)],
    }
    INV_COLS["Rivens"] = [("name", "Riven", 180, "w", False), ("shape", "+/-", 46, "center", False),
                          ("pos", "Positives (at R8)", 450, "w", False), ("neg", "Negative", 170, "w", False),
                          ("rolls", "Rerolls", 62, "center", True), ("low", "Trash p", 60, "center", True),
                          ("listed", "Listed p", 62, "center", True), ("type", "Type", 62, "center", False),
                          ("rank", "Rank", 44, "center", True), ("mr", "MR", 36, "center", True),
                          ("polarity", "Polarity", 66, "center", False), ("equip", "In use", 50, "center", False)]
    INV_COLS["Arcanes"] = [("name", "Arcane", 230, "w", False)] + INV_COLS["Mods"][1:]
    INV_TABS = core.ITEM_TABS + ["Rivens", "Prime Parts"]     # in the order they're built
    # columns left out first when the window is too narrow (like GIVE_WAY)
    INV_GIVE_WAY = {"Sets": ("listed", "ppd", "sell_as", "ducats", "built", "parts_total"),
                    "Prime Parts": ("ppd", "listed", "ducats", "worth", "vaulted", "sold", "spare_worth"),
                    "Mods": ("listed", "sold", "equip"), "Arcanes": ("listed", "sold", "equip"), "Misc": ("listed",),
                    "Rivens": ("type", "polarity", "mr", "rank", "equip", "shape")}
    # how each list's empty page calls what's on it
    INV_NAMES = {"Prime Parts": "prime parts", "Sets": "sets", "Mods": "mods", "Arcanes": "arcanes", "Rivens": "rivens",
                 "Misc": "other items"}
    INV_ANY = {"vaulted": VAULTED_ANY, "prime": ["Prime or not", "Prime", "Not prime"],
               "mastered": ["Mastered or not", "Mastered", "Not mastered"],
               "listed": ["Listed or not", "Listed", "Not listed"]}
    # the filters each list has, in the order they're shown
    INV_FILTERS = {"Prime Parts": ("vaulted", "worth", "listed", "more", "spares"),
                   "Sets": ("vaulted", "prime", "mastered", "listed", "min", "complete", "spares"),
                   "Mods": ("listed", "min", "more", "spares"), "Arcanes": ("listed", "min", "more", "spares"),
                   "Misc": ("listed", "min", "more", "spares"),
                   "Rivens": ("has", "neg", "shape", "clear", "listed", "min", "spares")}
    INV_HELP = {
        "Prime Parts": "The prime parts you have. Click one for its price history and the relics that drop it.\n\n"
                       "p/ducat = plat per ducat: a low one is better given to Baro than sold.",
        "Sets": "Parts = kinds of part you have of all. Full sets = sets your parts make. Built = made in the foundry. "
                "Sell as = set or parts, whichever pays more. Missing p = plat for the parts you lack. "
                "Click ▸ to see the parts.\n\nMastered = maxed rank on the built item.",
        "Mods": "Mods are priced at R0 and at max rank. In use = copies sitting in a build.",
        "Arcanes": "Arcanes are priced at R0 and at max rank. In use = copies in a build.",
        "Misc": "Everything else you have that warframe.market trades: weapon and companion parts, Ayatans, fish, gems "
                "and so on. Fish sizes and Ayatan stars: the cheapest one's price.",
        "Rivens": "Your unveiled ones, stats as they are at R8. S to F after a stat = how good its "
                  "roll is, out of what that stat can be: S is within 0.5% of the top, B is the middle, F is "
                  "the bottom. For a negative, S is the smallest it can be.\n\n"
                  "Trash p = the least anyone online asks for a riven of that weapon, whatever the stats (* = only "
                  "sellers who are offline). Check prices gets yesterday's for all weapons at once; right-click a riven to look "
                  "it up now.\n\nListed p = what you ask on warframe.market (your name in Settings), from your profile as "
                  "it is when you press Check prices.\n\nDouble-click: that weapon's rivens on warframe.market."}
    INV_HELP_ALL = ("\n\nWhat you have comes from AlecaFrame's saved inventory (Settings, AlecaFrame) and updates "
                    "when AlecaFrame saves it. Prices are the 7 day avg of sales.\n\n"
                    "Worth / Spare worth count at most a week of sales: 300 Serrations at 3p that sell 1 a week "
                    "are worth 3p. Spare = copies past the ones you keep: 1, or how many sit in builds. For sets, past "
                    "the one you'd build (none if it's built or mastered).")

    def _build_inv_tab(self):
        tab = ttk.Frame(self.nb)
        self.nb.add(tab, text="Inventory")
        self.v_inv_find = tk.StringVar()
        bar = self._list_bar(tab, self.INV_HELP["Mods"], self.v_inv_find, "Part of a name")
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
                                       " Mods and arcanes: the max rank price counts too", show=False)
        f = boxes["more"] = bar.box(show=False)
        ttk.Label(f, text="More than").pack(side="left")
        e = ttk.Entry(f, textvariable=self.v_inv_more, width=4)
        e.pack(side="left", padx=(6, 4))
        Tooltip(e, "e.g. 5 = you have 6 or more")
        ttk.Label(f, text="copies").pack(side="left")
        for key, var, text, tip in (
                ("complete", self.v_inv_complete, "Full sets only", "You have the parts for at least one"),
                ("spares", self.v_inv_spares, "Spares only", "Copies past the ones you keep: 1, or how many sit in "
                 "builds. Sets: past the one you'd build, none if built or mastered. Rivens: not in a build")):
            boxes[key] = bar.box(show=False)
            self._tick(boxes[key], var, text, tip=tip)
        self.v_inv_worth = tk.BooleanVar(value=False)
        boxes["worth"] = self._minimum_box(bar, self.v_inv_worth, self.v_inv_under, show=False)
        self._build_riven_filters(bar)
        self.inv_nb = ttk.Notebook(tab, style="Pages.TNotebook")
        self.inv_nb.pack(fill="both", expand=True)
        self.inv_trees = {}
        for name in self.INV_TABS:
            f = page = ttk.Frame(self.inv_nb)
            if name == "Prime Parts":                    # with the card and relics beside it, like All
                page = ttk.PanedWindow(self.inv_nb, orient="horizontal")
                f = ttk.Frame(page)
                page.add(f, weight=1)
                self.mine_pane = PartPane(page, self)
            self.inv_nb.add(page, text=name)
            t = self._tree(f, self.INV_COLS[name], groups=(name == "Sets"), multi=True, give_way=self.INV_GIVE_WAY[name])
            t._inv = True
            t.bind("<Double-1>", lambda e, tr=t: self._inv_open(tr))
            self.inv_trees[name] = t
            if name in ("Mods", "Arcanes"):              # what yours are worth, not what a maxed one would be
                self._last_sort[str(t)] = "worth", True, True
                self.sort_state[str(t), "worth"] = False
        self.inv_trees["Rivens"]._text.discard("neg")    # one stat always fits: only the positives give way
        self.inv_trees["Prime Parts"].bind("<<TreeviewSelect>>", lambda e: self._fill_mine_relics())
        self._inv_items, self._inv_rows, self._inv_vaulted, self._inv_ts = None, {}, {}, None
        self._inv_prices = {}                        # the saved prices the list shows
        self._inv_vars = {"find": self.v_inv_find, "more": self.v_inv_more, "min": self.v_inv_min,
                          "under": self.v_inv_under, **self.v_inv,
                          "complete": self.v_inv_complete, "spares": self.v_inv_spares, "worth": self.v_inv_worth}
        self._inv_filters = {}                       # list -> what its filters were set to (kept while it's open)
        self._inv_page, self._inv_hold = None, False
        for v in [*self._inv_vars.values(), self.v_inv_owned]:
            v.trace_add("write", lambda *_: None if self._inv_hold else self._fill_inv())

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
        self._inv_help.set(self.INV_HELP[page] + self.INV_HELP_ALL)
        self.inv_nb.select(self.INV_TABS.index(page))

    def _show_inv_filters(self):
        page = self._inv_page
        keys = ("find",) + self.INV_FILTERS.get(page, ())
        picked = {v.get() for v in [*self.v_riven_stats, self.v_riven_neg, self.v_riven_shape]} \
            - set(self.RIVEN_ANY.values())
        self.inv_bar.show([self._inv_boxes[k] for k in keys if k != "clear" or picked])

    RIVEN_ANY = {"stat": "Any stat", "neg": "Any negative", "shape": "Any +/-"}

    def _build_riven_filters(self, bar):
        """'Has' up to three stats (a riven needs all of them), the negative, and 2p / 2p1n / 3p / 3p1n."""
        self.v_riven_stats = [tk.StringVar(value=self.RIVEN_ANY["stat"]) for _ in range(3)]
        self.v_riven_neg = tk.StringVar(value=self.RIVEN_ANY["neg"])
        self.v_riven_shape = tk.StringVar(value=self.RIVEN_ANY["shape"])
        has = self._inv_boxes["has"] = bar.box(show=False)
        self.cb_riven_stats = []
        for n, v in enumerate(self.v_riven_stats):
            f = ttk.Frame(has)
            f.pack(side="left", padx=(0 if n == 0 else 6, 0))
            self.cb_riven_stats.append(self._pick(
                f, v, [self.RIVEN_ANY["stat"]], width=18, label="" if n else "Has",
                tip="Positive stats. Pick more than one: only rivens with all of them"))
        neg = self._inv_boxes["neg"] = bar.box(show=False)
        self.cb_riven_neg = self._pick(neg, self.v_riven_neg, [self.RIVEN_ANY["neg"]], width=18)
        shape = self._inv_boxes["shape"] = bar.box(show=False)
        self._pick(shape, self.v_riven_shape, [self.RIVEN_ANY["shape"]] + core.RIVEN_SHAPES,
                   tip="3p1n = 3 positives, 1 negative")
        clear = self._inv_boxes["clear"] = bar.box(show=False)
        b = ttk.Button(clear, text="Clear", style="Ghost.TButton", width=5, command=self._clear_riven_filters)
        b.pack(side="left")
        Tooltip(b, "Any stat, any negative, any +/- again")
        for v in [*self.v_riven_stats, self.v_riven_neg, self.v_riven_shape]:
            v.trace_add("write", lambda *_: (self._show_inv_filters(), self._fill_inv()))

    def _clear_riven_filters(self):
        for v in self.v_riven_stats:
            v.set(self.RIVEN_ANY["stat"])
        self.v_riven_neg.set(self.RIVEN_ANY["neg"])
        self.v_riven_shape.set(self.RIVEN_ANY["shape"])

    def _rivens_shown(self, rivens):
        """Your rivens that pass the filters."""
        find = self.v_inv_find.get().lower().split()
        want = {v.get() for v in self.v_riven_stats} - {self.RIVEN_ANY["stat"]}
        neg, shape, listed = self.v_riven_neg.get(), self.v_riven_shape.get(), self.v_inv["listed"].get()
        lo, hi = worth_range(self._inv_int(self.v_inv_min), self._inv_int(self.v_inv_under))
        worth = lambda r: r["price"] or (r["low"] or {}).get("low")
        out = []
        for r in rivens:
            text = " ".join([r["name"], r["type"]] + [x["text"] for x in r["pos"] + r["neg"]]).lower()
            if (all(w in text for w in find) and want <= {x["stat"] for x in r["pos"]}
                    and (neg == self.RIVEN_ANY["neg"] or neg in [x["stat"] for x in r["neg"]])
                    and (shape == self.RIVEN_ANY["shape"] or shape == core.riven_shape(r))
                    and (listed == self.INV_ANY["listed"][0] or (listed == "Listed") == bool(r.get("listed")))
                    and (lo is None or (worth(r) or 0) >= lo) and (hi is None or (worth(r) or hi) < hi)
                    and not (self.v_inv_spares.get() and r["equipped"])):
                out.append(r)
        return out

    def open_riven_picture(self):
        """The selected rivens, or without any the list as shown, minus those in a build."""
        tree = self.inv_trees["Rivens"]
        rivens = lambda ids: [self._inv_rows[i][0] for i in ids if i in self._inv_rows and "pos" in self._inv_rows[i][0]]
        sel = set(tree.selection())
        picked = rivens(i for i in tree.get_children("") if i in sel)
        shown = rivens(tree.get_children(""))
        if not shown:
            return messagebox.showinfo("Rivens as a picture", "No rivens in the list. Clear the filters, or press "
                                                              "Sync AlecaFrame if it's empty.")
        out = picked or [r for r in shown if not r["equipped"]] or shown
        most, n = core.RIVEN_PICTURE_MAX, len(out)
        note = f"{n} selected" if picked else f"{n} in the list" + (
            f" ({len(shown) - n} in a build left out)" if n < len(shown) else "")
        if n > most:
            note += f": showing the first {most}, a picture's limit"
        if not picked and n > 1:
            note += ". To choose, select rivens in the list first (Ctrl+click for several)"
        return RivenPictureDialog(self, out, note + ".")

    def _fill_rivens(self, tree):
        rivens = [r for r in core.rivens_you_have() if "pos" in r]
        stats = lambda key: sorted({x["stat"] for r in rivens for x in r[key]})
        for cb in self.cb_riven_stats:
            cb.config(values=[self.RIVEN_ANY["stat"]] + stats("pos"))
        self.cb_riven_neg.config(values=[self.RIVEN_ANY["neg"]] + stats("neg"))
        self._inv_rows = {}
        shown = self._rivens_shown(rivens)
        for i, r in enumerate(shown):
            low = r["low"] or {}
            cells = {"name": r["name"], "type": r["type"], "shape": core.riven_shape(r),
                     "pos": core.riven_stats(r["pos"]), "neg": core.riven_stats(r["neg"]),
                     "rolls": r["rolls"], "rank": r["rank"], "mr": r["mr"] or "", "polarity": r["polarity"],
                     "equip": "✓" if r["equipped"] else "", "listed": r["price"] or ("✓" if r.get("listed") else ""),
                     "low": star(low["low"], low.get("offline")) if low.get("low") else ""}
            self._inv_rows[f"r{i}"] = (r, None)
            tree.insert("", "end", iid=f"r{i}", values=[cells[c] for c in tree._col_ids])
        self._reapply_sort(tree)
        self._set_empty(tree, "" if shown else "No rivens match the filters" if rivens else "No unveiled rivens")
        n = f"{len(shown)} of {len(rivens)}" if len(shown) != len(rivens) else f"{len(rivens)}"
        on_sale = [r["price"] for r in shown if r["price"]]
        self.lbl_inv_total.config(text=f"{n} rivens" + (f"  ·  {len(on_sale)} listed for {sum(on_sale):,}p" if on_sale else ""))

    def _run_riven_prices(self, shown, live=False):
        """What you list yours at (always from your profile), and each weapon's trash price: from the daily file, or looked up
        now with `live`. On its own thread (riven_worker): lookups can take minutes."""
        t0 = time.time()
        say = lambda text: self.q.put(("riven_status", text))

        def ask(n):
            secs = n * core.RIVEN_LOWS_DELAY
            if secs > core.LONG_CHECK:
                self._ask_first(f"This takes {how_long(secs)}", f"{n:,} weapons to look up on warframe.market, which allows "
                                "10 riven searches a minute. You can check other prices meanwhile.",
                                [f"Check {n:,} weapons"], self.riven_stop)
        try:
            user = core.load_settings().get("wfm_user", "").strip()
            if user:
                say(f"Loading {user}'s rivens from warframe.market...")
                try:
                    core.fetch_my_rivens(user, self.cfg["platform"])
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
                note = f"{shown[0]['weapon']}: " + (f"{low['low']}p is the least anyone {'offline' if low['offline'] else 'online'} "
                                                    "asks now." if low["low"] else "nobody sells one now.")
            elif days and not live:
                noon = (max(days) + 0.5) * core.DAY                # (its own day in any time zone)
                note = f"Rivens: trash prices from {self._day_name(noon)}, your own listings from now."
                note = note if user else note.replace(", your own listings from now", "")
            else:
                note = f"Rivens: trash price checked for {n} weapons." if n else \
                    f"Rivens: trash prices are under {core.RIVEN_LOWS_AGE // 3600} hours old."
        except core.Stopped as e:
            note = str(e) or "Rivens: stopped, prices so far are saved."
        except Exception as e:  # noqa: BLE001
            logger.exception("riven prices failed")
            note = f"Riven prices stopped: {e}"
        self.q.put(("rivens_priced", note))

    def _inv_sub(self):
        return self.INV_TABS[self.inv_nb.index(self.inv_nb.select())] if self.inv_nb.select() else "Mods"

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
        out = []
        for r in rows.values():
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
            out.append((r, v))
        return out

    def _fill_inv(self):
        if "inv_nb" not in self.__dict__:
            return
        if self._inv_sub() != "Prime Parts":
            self._fill_inv_list()
            return
        tree = self.inv_trees["Prime Parts"]             # the part you clicked stays picked, for the card beside it
        sel = tree.selection()
        self._fill_inv_list()
        keep = [i for i in sel if tree.exists(i)] or tree.get_children("")[:1]     # like All: else the top one
        tree.selection_set(keep)
        self._fill_mine_relics()

    def _fill_inv_list(self):
        sub, tree = self._inv_sub(), self.inv_trees[self._inv_sub()]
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
        self._inv_rows = {}
        fmt = lambda x: "" if x is None else (f"{x:g}" if isinstance(x, float) else x)
        tick = lambda x: "✓" if x else ""
        shown = sorted(self._inv_shown(sub, rows, cache, listed), key=lambda rv: -(rv[1]["best"] or 0))
        for r, v in shown:
            self._inv_rows[r["slug"]] = (r, v)
            cells = {"name": r["name"], "have": r["have"], "ranks": core.rank_text(r["ranks"], r["max_rank"]),
                     "equip": r["equipped"] or "", "spare": v["spare"] or "", "price": fmt(v["price"]),
                     "max": fmt(v.get("max")), "sold": fmt(v["sold"]), "worth": fmt(v.get("worth")),
                     "spare_worth": fmt(v["spare_worth"]) if v["spare"] else "", "listed": tick(v["listed"]),
                     "ducats": fmt(r.get("ducats")), "ppd": fmt(v["ppd"]),
                     "vaulted": vaulted_text(r["vaulted"] or False) if r["prime"] else "",
                     "parts": (f"{sum(1 for p in r.get('parts') or [] if p['have'] >= p['need'])}/"
                               f"{len(r.get('parts') or [])}") if r.get("parts") else "",
                     "complete": r.get("complete") or "", "built": r["built"] or "",
                     "mastered": {True: "✓", False: "", None: ""}[r["mastered"]],
                     "parts_total": fmt(v.get("parts_total")), "sell_as": v.get("sell_as", ""),
                     "missing": fmt(v.get("missing")) if v.get("missing") else ""}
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
        self._set_empty(tree, "" if shown else "Nothing matches the filters")
        spare = sum(v["spare_worth"] or 0 for r, v in shown)
        self.lbl_inv_total.config(text=f"{len(shown):,} shown" + (f"  ·  spares worth {round(spare):,}p" if spare else ""))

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
            self.v_status.set("No spares in what you picked - nothing to sell.")
            return
        msgs = self._replace_custom(lines, "WTS", core.RIVEN_MAX_LINKS if rivens else 0, prices)
        if msgs is None:
            return
        left = len(picked) - len(lines)
        self.v_status.set(f"WTS: {len(lines)} items in {len(msgs)} message{'s' if len(msgs) != 1 else ''}"
                          + (f", {left} with no spares left out." if left else "."))

    def _inv_check_prices(self):
        if self._busy() or self._inv_sub() == "Rivens" and self._rivens_busy():
            return
        if not self.cfg.get("aleca_dat"):
            messagebox.showinfo(self._page(), "Turn on 'Read AlecaFrame's saved inventory' in Settings first.")
            return
        rows = self._inv_all_rows()
        if rows is None:
            self.v_status.set("Item list still loading - try again in a moment.")
            self.preload_in_background()
            return
        if self._inv_sub() == "Rivens":
            shown = self._rivens_shown([r for r in core.rivens_you_have() if "pos" in r])
            self._start_riven_prices(shown)
            return
        cache = core.load_cache(self.cfg["platform"])
        listed = {x.get("slug") for x in (core.load_my_listings().get("items") or [])}
        shown = [r for r, v in self._inv_shown(self._inv_sub(), rows, cache, listed)]
        self._begin()
        self.worker = threading.Thread(target=self._run_inv_prices, args=(shown,), daemon=True)
        self.worker.start()

    def _start_riven_prices(self, rivens, live=False):
        if self._rivens_busy():
            return
        self.riven_stop.clear()
        self.riven_worker = threading.Thread(target=self._run_riven_prices, args=(rivens, live), daemon=True)
        self.riven_worker.start()
        self._show_stop()

    def _run_inv_prices(self, shown):
        log = lambda m: self.q.put(("status", m))
        try:
            platform = self.cfg["platform"]
            user = core.load_settings().get("wfm_user", "").strip()
            if user:
                log(f"Loading {user}'s listings...")
                try:
                    core.fetch_my_listings(user, platform, self._data["catalogue"])
                except Exception as e:  # noqa: BLE001 - prices still worth checking
                    logger.warning("listings not loaded: %s", e)
            cache = core.load_cache(platform)
            todo, left = self._pick_prices(core.items_to_price(shown, cache, self._data["catalogue"]), cache)
            log(f"{self._checked}: checking {len(todo)} prices...")
            t0 = time.time()
            core.fetch_prices(todo, platform, cache, progress=lambda d, n: self.q.put(("progress", d, n, t0)),
                              stop=self.stop_evt, by="steady", split=True)
            self.q.put(("inv_priced",))
            self.q.put(("status", f"{self._checked}: {len(todo)} prices checked.{left}"))
        except core.Stopped as e:
            self.q.put(("inv_priced",))
            self.q.put(("status", str(e) or "Stopped - prices so far are saved."))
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
            tab, "Paste hosts' messages from Discord LFG channels, e.g.\n"
                 "   Mira hosts: Axi N14 4b4 Flawless (20+ Cycles) 2/4\n"
                 "   :Gem:-Mira hosts: Axi B10 4b4 Radiant (20+ Cycles) 3/4\n"
                 "or type what you see in the game's recruiting chat:\n"
                 "   Mira: H [Axi A10 Relic] rad 3/4      (H = hosting)\n"
                 "   LF [Axi C11 Relic] int                (looking for a squad)\n"
                 "No squad size = just them (1/4).\n"
                 "Each line becomes a run: relic, refinement, method, cycles and free slots. Mixed "
                 "messages work: 'Neo H5, Hydroid 4b4r' = Neo H5 plus every relic with Hydroid parts, "
                 "4b4 Radiant (4b4r / 2b2f = method + refinement).\n\n"
                 "Or paste a list of Primes (short names work):\n"
                 "   Vaub, Limbo, Nek, Chroma, Oberon, Garuda, Khora, Boar & Vectis\n"
                 "to see the relics with their parts - 65+ or 100 ducat parts only, for ducat runs "
                 "- with the ducats and how many of each relic you own.\n\n"
                 "You have = your relics of that kind by refinement (from Relics).\n"
                 "What to do: Ready = enough at the run's refinement for every cycle (one relic per "
                 "cycle). Refine = some need refining up first - with the void traces it takes "
                 "(Exceptional 25, Flawless 50, Radiant 100 from Intact; the highest ones you have are "
                 "used first, they're cheaper). Relics can't be refined down.\n\n"
                 "Most valuable part / Price / Avg/crack (at the run's refinement) are Steady prices.\n\n"
                 "Missions = how many missions the run takes: a cycle ends when everyone has used their "
                 "relic, so 4b4 is 1 mission a cycle, 2b2 is 2, 1b1 is 4. You use one relic a cycle "
                 "either way.\n\n"
                 "Show what's inside, then click a run: what its relic contains (rarity, chances, price, ducats) "
                 "and, beside it, other relics that drop the same most valuable part, with how many "
                 "you own.\n\n"
                 "Green = ready, orange = refine first, grey = can't do it: not enough relics for every cycle (even "
                 "refining), only higher refinements, or don't own.")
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
                   tip="Which parts of the pasted Primes count (ducat runs want 65 / 100)")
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
        self.lbl_run_parts = ttk.Label(left, text="Click a run to see what its relic contains",
                                       font=ui_font(10, "bold"))
        self.lbl_run_parts.pack(anchor="w", pady=4)
        self.run_parts = self._tree(left, LOOKUP_PART_COLS, rows=6)
        self.run_parts.bind("<Double-1>", self._open_run_part)
        self.lbl_run_alts = ttk.Label(right, text="Click a run to see other relics with its most valuable part",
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
                                                 + (f" · you own {owned_alts}" if owned_alts else ""))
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
        self._set_empty(self.runs, "" if shown else "No runs left to show\nThe ticks above hide the others" if self._runs else
                        "No runs yet\nPaste hosts' messages above, or a list of Primes to find their relics")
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
            self._set_empty(self.prime_rows, f"Press {CHECK} to find the relics for these Primes")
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
        self._set_empty(self.prime_rows, "" if shown else "You have none of these relics" if rows else "No relics with their parts")
        owned = sum(1 for r in rows if r["own"])
        note = f"   ·   not recognised: {', '.join(self._primes_unknown)}" if self._primes_unknown else ""
        self.lbl_runs.config(text=f"{', '.join(self._primes) or 'No Primes recognised'}: {len(rows)} relic(s) with "
                                  f"{'parts' if not min_ducats else f'{min_ducats}+ ducat parts'}, you own {owned}"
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
            self.lbl_run_parts.config(text="Click a run to see what its relic contains")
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
            self.lbl_run_alts.config(text="Click a run to see other relics with its most valuable part")
            return
        run = self._runs[int(sel[0][1:])]
        best = (self._run_info.get(run["relic"]) or {}).get("best")
        alts = self._run_alts.get(run["relic"])
        if not best or alts is None:
            self.lbl_run_alts.config(text=f"{run['relic']}: press  {CHECK}  to price it first")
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
            self.q.put(("status", str(e) or "Stopped - some prices shown are saved ones."))
            self.q.put(("idle",))
        except Exception as e:  # noqa: BLE001
            logger.exception("relic runs failed")
            self.q.put(("error", str(e)))

    def _build_chat_tab(self):
        tab = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(tab, text="Trade Chat")
        top = ttk.Frame(tab)
        bar = self.chat_bar = self._list_bar(top, CHAT_HELP)
        self.v_chat_kind = tk.StringVar(value=core.CHAT_KINDS[0])
        self.v_chat_kind.trace_add("write", lambda *_: (self._chat_kind_changed(), self._update_head()))
        self.v_chat_min = tk.IntVar(value=self.cfg["threshold"])
        self.v_chat_type = tk.StringVar(value=core.CHAT_TYPES[0])
        self.v_chat_vaulted = tk.StringVar(value=core.CHAT_VAULTED[0])
        self.v_chat_popular = tk.BooleanVar(value=False)
        self.v_chat_popular_min = tk.IntVar(value=core.POPULAR_MIN_SELLERS)
        self.v_listing_show = tk.StringVar(value=core.LISTING_SHOW[0])      # My items for sale: what to show,
        self.v_listing_type = tk.StringVar(value=core.LISTING_TYPES[0])     # and which type
        self.v_chat_order = tk.StringVar(value=core.CHAT_ORDERS[0])
        boxes = self._chat_boxes = {k: bar.box(show=False) for k in ("list", "min", "type", "vaulted", "popular",
                                                                     "show", "kind", "order")}
        self._pick(boxes["list"], self.v_chat_kind, core.CHAT_KINDS, label="List")
        self.lbl_chat_min = ttk.Label(boxes["min"], text="at least")
        self.lbl_chat_min.pack(side="left")
        ttk.Spinbox(boxes["min"], from_=0, to=10000, increment=5, textvariable=self.v_chat_min, width=5) \
            .pack(side="left", padx=(6, 4))
        ttk.Label(boxes["min"], text="plat").pack(side="left")
        self._pick(boxes["type"], self.v_chat_type, core.CHAT_TYPES)
        self._pick(boxes["vaulted"], self.v_chat_vaulted, core.CHAT_VAULTED)
        self._tick(boxes["popular"], self.v_chat_popular, "Popular", tip="For each part: the relic with the most "
                   "trades in 90 days and the one with the most sellers on warframe.market. Relics under the min "
                   "sellers are left out. Needs Check prices.")
        sp = ttk.Spinbox(boxes["popular"], from_=0, to=100, increment=1, textvariable=self.v_chat_popular_min, width=3)
        sp.pack(side="left", padx=(4, 4))
        Tooltip(sp, f"Min sellers. Under {core.POPULAR_MIN_SELLERS} is hard to find.")
        ttk.Label(boxes["popular"], text="sellers").pack(side="left")
        self._pick(boxes["show"], self.v_listing_show, core.LISTING_SHOW)
        self._pick(boxes["kind"], self.v_listing_type, core.LISTING_TYPES)
        self.cb_chat_order = self._pick(boxes["order"], self.v_chat_order, core.CHAT_ORDERS, width=18)
        self._chat_mode = "items"
        self._chat_kind = None        # the list whose Start / Between / End / order / Add prices are shown

        head = self.chat_head = ttk.Frame(top)
        head.pack(fill="x", pady=(0, 4))
        self.chat_out_box = ttk.Frame(head)                  # Leave out / Put all back: not for Custom messages
        self.chat_out_box.pack(side="right")
        self.b_chat_back = ttk.Button(self.chat_out_box, text="Put all back", command=self._chat_put_back)
        b = self.b_chat_out = ttk.Button(self.chat_out_box, text="Leave out selected", command=self._chat_leave_out)
        b.pack(side="right")
        Tooltip(b, "Drops the items you selected from the messages (Ctrl / Shift + click for several; Delete works too)")
        self.lbl_chat = ttk.Label(head, text="", font=ui_font(10, "bold"))
        self.lbl_chat.pack(side="left")
        self.chat_items = self._tree(top, CHAT_ITEM_COLS, multi=True)
        self.chat_items.bind("<Delete>", lambda e: self._chat_leave_out())
        # Custom messages: your own text, one message per line (shown instead of the item table)
        self.chat_custom_box = ttk.Frame(top)
        ttk.Label(self.chat_custom_box, style="Muted.TLabel",
                  text="One message per line, sent exactly as you type it. [Item names] in brackets become links "
                       "in game (each counts as 6 extra characters).").pack(anchor="w", pady=(0, 4))
        self.chat_custom = tk.Text(self.chat_custom_box, height=8, wrap="word", undo=True)
        self.chat_custom.pack(fill="both", expand=True)
        self.chat_custom.insert("1.0", self.cfg.get("chat_custom", ""))
        self.chat_custom.edit_modified(False)
        self.chat_custom.bind("<<Modified>>", lambda e: self._chat_custom_changed())
        tab.add(top, weight=3)

        bot = ttk.Frame(tab)
        mbar = ttk.Frame(bot)
        mbar.pack(fill="x", pady=4)
        self.lbl_chat_msgs = ttk.Label(mbar, text="Messages", font=ui_font(10, "bold"))
        self.lbl_chat_msgs.pack(side="left")
        b = ttk.Button(mbar, text="Auto-post…", command=self._chat_autopost)
        b.pack(side="right", padx=(6, 0))
        Tooltip(b, "Type these messages into Warframe's trade chat for you with AutoHotkey: one key sends the "
                   "next one, another posts automatically every ~2 minutes while you watch (keys in Settings).")
        b = ttk.Button(mbar, text="Copy next", command=self._chat_copy_next, style="Accent.TButton")
        b.pack(side="right")
        Tooltip(b, "Copies the first message, then the second, ... Double-click any message to copy that one.")
        # how the messages are written; what you set once, if ever, is under More options
        opts = self.chat_opts = self._list_bar(bot, CHAT_MSG_HELP)
        opts.pack(pady=(0, 6))
        self.v_chat_start, self.v_chat_end = tk.StringVar(value="WTB"), tk.StringVar(value="")
        self.v_chat_sep = tk.StringVar(value="")
        self.v_chat_prices = tk.BooleanVar(value=False)
        self.v_chat_short = tk.BooleanVar(value=False)
        self.v_chat_len = tk.IntVar(value=core.CHAT_MAX_LEN)
        self.v_chat_links = tk.IntVar(value=0)
        self.v_chat_fill = tk.BooleanVar(value=self.cfg.get("chat_fill", True))

        def entry(label, var, width, tip=None, show=True):
            f = opts.box(show)
            ttk.Label(f, text=label).pack(side="left", padx=(0, 6))
            e = ttk.Entry(f, textvariable=var, width=width)
            e.pack(side="left")
            if tip:
                Tooltip(e, tip)
            return f
        self._chat_opts = [entry("Start with", self.v_chat_start, 8),
                           entry("End with", self.v_chat_end, 24, "e.g. a price for all of them: 6:15p = 15p for any 6")]
        f = opts.box()
        self._tick(f, self.v_chat_prices, "Add prices")
        self._chat_opts.append(f)
        f = self.chat_short_box = opts.box()                 # relics only
        self._tick(f, self.v_chat_short, "Short names", tip="Lith C3,C4,C8 Meso C4,K4 instead of [Lith C3 Relic] "
                   "[Lith C4 Relic]... Many more relics fit in one message, but they aren't links in game.")
        self._chat_opts.append(f)
        f = opts.box()
        self.b_chat_more = ttk.Button(f, style="Ghost.TButton",
                                      command=lambda: self._chat_more(not self.cfg.get("chat_more")))
        self.b_chat_more.pack(side="left")
        self._chat_opts.append(f)
        self._chat_opts_more = [
            entry("Between items", self.v_chat_sep, 5, "e.g. | for '[A] 500p | [B] 200p'. Empty = just a space.", False),
            entry("Max length", self.v_chat_len, 5, show=False),
            entry("Max links", self.v_chat_links, 4, "Most links in one message (0 = as many as fit). Lower it if the "
                  "game won't send messages with many links.", False)]
        f = opts.box(show=False)
        self._tick(f, self.v_chat_fill, "Fill last message", tip="When a list needs several messages, top up the last "
                   "one with items from the start of the list - 6 rivens at 5 a message: 1-5, then 6 + 1-4.")
        self._chat_opts_more.append(f)
        f = self.chat_custom_opts = opts.box(show=False)     # Custom messages: the only option that applies
        self.v_custom_prices = tk.BooleanVar(value=False)
        self.cb_custom_prices = self._tick(f, self.v_custom_prices, "Add prices", self._custom_prices_ticked,
                                           tip="Untick to leave out the prices after the [items]. Tick to put them back.")
        self._chat_more(self.cfg.get("chat_more", False))
        self.chat_msgs = self._tree(bot, CHAT_MSG_COLS, sortable=False)
        self.chat_msgs.tag_configure("over", foreground="#d9534f")
        self.chat_msgs.bind("<Double-1>", lambda e: self._chat_copy_selected())
        self.lbl_chat_last = ttk.Label(bot, text="", style="Muted.TLabel", wraplength=900, justify="left")
        self.lbl_chat_last.pack(anchor="w", pady=(4, 0))     # auto-post: the last message it sent
        tab.add(bot, weight=2)

        self._load_chat_list(self.v_chat_kind.get())     # before the traces: nothing to refill yet
        self._show_chat_filters()
        for v in (self.v_chat_kind, self.v_chat_min, self.v_chat_type, self.v_chat_vaulted, self.v_chat_order,
                  self.v_chat_popular, self.v_chat_popular_min, self.v_listing_show, self.v_listing_type,
                  self.v_chat_start, self.v_chat_sep, self.v_chat_end, self.v_chat_prices, self.v_chat_len,
                  self.v_chat_links, self.v_chat_fill, self.v_chat_short):
            v.trace_add("write", lambda *_: self._fill_chat())
        self._chat_excluded = set()   # chat_key()s of the rows left out of the messages
        self._chat_keys = {}          # table row -> its chat_key
        self._autopost_live = False   # once the auto-post script is started, keep its message file current
        self._autopost_last = None    # the last message it sent (core.read_autopost_last)
        self._chat_messages = []
        self._chat_next = 0

    # ---------- Stats ----------

    def _stat_choice(self):
        return next(f for f in core.STAT_FIELDS if f[1] == self.v_stat.get())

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
            self.q.put(("status", f"Got {len(stats['points'])} data points from AlecaFrame."))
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
        """A box, a period, what the graph shows or Graphs / Week was clicked: 'stat', 'stat_range', 'stat_view' or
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
        week = self.v_stat_page.get() == "Week" and bool(points)
        for buttons, on in ((self.b_stat_ranges, period), (self.b_stat_views, self._stat_shows()),
                            (self.b_stat_pages, self.v_stat_page.get())):
            for name, b in buttons.items():
                b.config(style="ScopeOn.TButton" if name == on else "Scope.TButton")
        if key == "plat":
            self.b_stat_views[STAT_FROM].pack(side="left")
        else:
            self.b_stat_views[STAT_FROM].pack_forget()
        self._stat_bar.show([self._week_box] if week else self._stat_boxes[:1] if kind == "count" else self._stat_boxes)
        for show, parts in ((week, (self.week_tiles, self.stat_week)), (not week, (self.stat_tiles, self.stat_sum))):
            for w in parts:                              # (the graph itself is there without any data too: it says so)
                if not show or not points:
                    w.cv.pack_forget()
        if week:
            self.stats_canvas.pack_forget()
            if not self.week_tiles.cv.winfo_manager():
                self.week_tiles.cv.pack(fill="x", pady=(0, 8))
                self.stat_week.cv.pack(fill="both", expand=True, pady=(0, 6))
            return self._draw_week(now)
        if not self.stats_canvas.winfo_manager():
            self.stats_canvas.pack(fill="both", expand=True, pady=(0, 6))
        self._stat_views = {l: core.stat_view(points, k, t, days, now) for k, l, t in core.STAT_FIELDS} if points else {}
        for w in (self.stat_tiles.cv, self.stat_sum.cv):
            if points and not w.winfo_manager():
                w.pack(fill="x", pady=(0, 8), before=self.stats_canvas)
        self.stat_tiles.show([self._stat_tile(l, t, points, k) for k, l, t in core.STAT_FIELDS] if points else [], label)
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
        _key, label, kind = self._stat_choice()
        self._offer_settings(c, not self._stat_views)
        v = self._stat_views.get(label)
        if v is None:
            c.create_text(W / 2, H / 2, fill=p["muted"], width=W - 80, justify="center", font=ui_font(10),
                          text=f"No {label} data for this period." if self._stat_views else
                          "No stats yet. Add your AlecaFrame public token in Settings, then press Sync AlecaFrame.")
            return
        if self._stat_shows() == STAT_FROM:
            rater, trades = self._trade_rater(), self._stat_trades(STAT_RANGES.get(self.v_stat_range.get()), time.time())
            mid, wait = W / 2, "" if rater else "Loading the item list…"
            sold, bought = (core.plat_by_kind(trades, rater, buying) if rater else [] for buying in (False, True))
            for x0, x1, title, kinds, color, none in (
                    (20, mid - 20, "Came from", sold, p["green"], "Nothing sold for plat in this period"),
                    (mid + 20, W - 20, "Went to", bought, p["red"], "Nothing bought with plat in this period")):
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
                       "Nothing sold for plat in this time" if not rows else "You have none of what you sold in this time",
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
            self.v_status.set(f"{r['title']} is in your Trade Chat message already.")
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
            self.lbl_trades.config(text="Trades: none recorded by AlecaFrame yet")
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
                counts += f"   ·   {unpriced} not priced yet"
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
            return ["Not priced yet"]
        return [{"riven": "Rivens aren't ranked", "other": "No market price"}.get((d or {}).get("why"), "")]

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
            "No trades yet. They come from AlecaFrame:\npaste your public token in Settings, then press Sync AlecaFrame"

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
            note = "Relic trades together with others: each one has its own rank."
        if row["unsure"]:
            note = "Not priced yet. Press Check prices."
        whole = [it for it, *_ in (d or {}).get("things") or () if "set" in (it.get("tags") or ())
                 and it.get("gameRef") not in {path for path, _n in t["gave"] + t["got"]}]
        if whole and not note:
            note = f"All the parts together count as {', '.join(core.name_of(it) for it in whole)}."
        priced = {it["slug"]: (price, thin) for it, _n, _rank, price, thin in ((d or {}).get("things") or [])
                  + ((d or {}).get("extra") or [])}
        find = core.trade_finder(self._data["catalogue"]) if self._data else lambda path: (None, None, None)

        def side(which):
            """Its lines; none when they'd say no more than the price and the title do."""
            plat_ = t["plat_out" if which == "gave" else "plat_in"]
            out = [(None, f"{plat_:,} plat", "")] if plat_ else []
            for path, n in t[which]:
                if path != core.PLAT_PATH:
                    face, it = self._item_face(path), find(path)[0]
                    price, thin = priced.get((it or {}).get("slug"), (None, False))
                    if which == "gave" and (d or {}).get("presents") and core.trade_kind(it, path) == "Ayatans":
                        out.append((face, face["name"] + (f" x{n}" if n > 1 else ""), "free"))
                        continue
                    out.append((face, face["name"] + (f" x{n}" if n > 1 else ""),
                                "" if price is None else p(price, thin) + (" each" if n > 1 else "")))
            return [] if len(out) == 1 and (plat_ or main and out[0][1] == self._trade_title(main)) else out
        kids = [(k, time.strftime("%H:%M", time.localtime(r["t"]["ts"])), self._trade_title(self._trade_main(r)),
                 self._trade_price(r), r["deal"]) for k in row["kids"] for r in (self._trade_rows[k],)]
        up = row["all"]
        return {"face": main[0][0] if main else {"thumb": "", "part": "", "kind": "Item"}, "title": self._trade_title(main),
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

    # the filters and columns each kind of list has (relics: the first of core.CHAT_KINDS, 'items' the other prime ones)
    CHAT_FILTERS = {"relics": ("list", "min", "type", "vaulted", "popular", "order"),
                    "items": ("list", "min", "type", "vaulted", "order"), "rivens": ("list", "order"),
                    "listings": ("list", "show", "kind", "order"), "custom": ("list",)}
    CHAT_SHOWS = {"relics": ("name", "best", "price", "pay", "sellers", "trades", "status"),
                  "items": ("name", "type", "price", "sellers", "status")}

    def _chat_kind_changed(self):
        """
        Another list was picked: show only the filters, options and columns that apply to it, with the texts,
        order and 'Add prices' you last used for it (WTB for what you buy, WTS for your own things).
        """
        kind = self.v_chat_kind.get()
        if self._chat_kind and self._chat_kind != kind:
            self._remember_chat_list()                   # the list you're leaving keeps its texts and choices
            self.save_cfg()
        self._chat_mode = mode = self._chat_mode_of(kind)
        self._show_chat_filters()
        self.chat_items.box.pack_forget()
        self.chat_custom_box.pack_forget()
        self.chat_out_box.pack_forget()
        if mode == "custom":
            self.chat_opts.show([self.chat_custom_opts])
            self.chat_custom_box.pack(fill="both", expand=True, after=self.chat_head)
            self.chat_custom.focus_set()
            return
        self.chat_out_box.pack(side="right")
        self._chat_more(self.cfg.get("chat_more", False))
        self.chat_items.box.pack(fill="both", expand=True, after=self.chat_head)
        self.cb_chat_order.config(values={"rivens": core.RIVEN_ORDERS, "listings": core.LISTING_ORDERS}
                                  .get(mode, core.CHAT_ORDERS))
        self._load_chat_list(kind)

    def _show_chat_filters(self):
        kind = self.v_chat_kind.get()
        mode = "relics" if kind == core.CHAT_KINDS[0] else self._chat_mode_of(kind)
        self.chat_bar.show([self._chat_boxes[k] for k in self.CHAT_FILTERS[mode]])
        self.lbl_chat_min.config(text="at least" if mode == "relics" else "worth at least")
        if mode != "custom":
            self._show_cols(self.chat_items, self.CHAT_SHOWS.get(mode, ("name", "type", "price")))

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
        self.v_chat_start.set(saved["start"])
        self.v_chat_sep.set(saved["sep"])
        self.v_chat_end.set(saved["end"])
        self.v_chat_order.set(saved["order"] if saved["order"] in orders else orders[0])
        self.v_chat_prices.set(bool(saved["prices"]))
        self.v_chat_short.set(bool(saved["short"]))
        self.v_chat_popular.set(bool(saved["popular"]))
        self.v_chat_popular_min.set(saved["popular_min"])

    def _show_chat_messages(self, links, cap=0):
        """Items joined with your 'Between' text. cap: the game's own limit on links per message (5 for rivens),
        on top of your Max links."""
        sep = core.chat_separator(self.v_chat_sep.get())
        short = core.short_relics if self.v_chat_short.get() and self.v_chat_kind.get() == core.CHAT_KINDS[0] else None
        max_links = 0 if short else self._chat_int(self.v_chat_links, 0)       # (short names aren't links)
        if cap:
            max_links = min(max_links, cap) if max_links else cap
        self._chat_messages = core.chat_messages(links, self.v_chat_start.get(), self.v_chat_end.get(),
                                                 self._chat_int(self.v_chat_len, core.CHAT_MAX_LEN), sep, max_links,
                                                 fill=self.v_chat_fill.get(), join=short)
        self._chat_next = 0
        for i, m in enumerate(self._chat_messages):
            self.chat_msgs.insert("", "end", iid=f"m{i}", values=(i + 1, m, core.chat_length(m)))
        if self._autopost_live:
            core.save_chat_messages(self._chat_messages)  # the running script picks up the new list
            self._mark_autopost_last()
        self.lbl_chat_msgs.config(text=f"{len(self._chat_messages)} message" +
                                  ("" if len(self._chat_messages) == 1 else "s"))

    def _chat_custom_changed(self, force=False):
        if not force and not self.chat_custom.edit_modified():
            return
        self.chat_custom.edit_modified(False)
        self.cfg["chat_custom"] = self.chat_custom.get("1.0", "end").rstrip("\n")  # saved with the settings
        if not self.cfg["chat_custom"].strip():
            self.cfg["chat_custom_hidden"], self.cfg["chat_custom_links"] = {}, None      # a new start
        if self.v_chat_kind.get() == core.CUSTOM_KIND:
            self.chat_msgs.delete(*self.chat_msgs.get_children())
            self._fill_chat_custom()

    def _set_custom(self, text, hidden, links):
        """Put text in Custom messages. hidden: prices left out of it (core.hide_prices); links: the most links a
        message of it may have (0 = no limit, None = not known)."""
        self.chat_custom.delete("1.0", "end")
        self.chat_custom.insert("1.0", text)
        self.cfg["chat_custom_hidden"], self.cfg["chat_custom_links"] = hidden, links
        self._chat_custom_changed(force=True)

    def _custom_prices_ticked(self):
        """Add prices, for Custom messages: takes the prices out of the text, or puts them back."""
        text, on = self.chat_custom.get("1.0", "end").rstrip("\n"), self.v_custom_prices.get()
        hidden, links = self.cfg.get("chat_custom_hidden") or {}, self.cfg.get("chat_custom_links")
        if on:
            text = core.show_prices(text, hidden, links)
        else:
            text, hidden = core.hide_prices(text, hidden, links)
        self._set_custom(text, hidden, links)
        self.save_cfg()
        n = len(self._chat_messages)
        self.v_status.set(f"Prices {'are back in' if on else 'left out'}: {n} message{'s' if n != 1 else ''} now.")

    def _fill_chat_custom(self):
        shown, can_show = core.custom_price_state(self.chat_custom.get("1.0", "end"), self.cfg.get("chat_custom_hidden"))
        self.v_custom_prices.set(shown)
        self.cb_custom_prices.config(state="normal" if shown or can_show else "disabled")    # no prices to add or hide
        msgs = core.custom_messages(self.chat_custom.get("1.0", "end"))
        self._chat_messages, self._chat_next = msgs, 0
        too_long = 0
        for i, m in enumerate(msgs):
            n = core.chat_length(m)
            over = n > core.CHAT_MAX_LEN
            too_long += over
            self.chat_msgs.insert("", "end", iid=f"m{i}", values=(i + 1, m, f"⚠ {n}" if over else n),
                                  tags=("over",) if over else ())
        if self._autopost_live:
            core.save_chat_messages([m for m in msgs if core.chat_length(m) <= core.CHAT_MAX_LEN])
            self._mark_autopost_last()
        self.lbl_chat_msgs.config(text=f"{len(msgs)} message" + ("" if len(msgs) == 1 else "s"))
        self.lbl_chat.config(text="Your own messages" + (
            f"   ·   ⚠ {too_long} too long for trade chat (over {core.CHAT_MAX_LEN}, links count 6 extra) - "
            "shorten them; auto-post skips them" if too_long else ""))

    def _fill_chat_listings(self):
        saved = core.load_my_listings()
        user = core.load_settings().get("wfm_user", "").strip()
        rows = core.filter_listings(saved.get("items") or [], self.v_listing_show.get(), self.v_listing_type.get())
        rows = core.sort_listings(rows, self.v_chat_order.get())
        left_out = [r for r in rows if chat_key(r) in self._chat_excluded]
        rows = [r for r in rows if chat_key(r) not in self._chat_excluded]
        for i, r in enumerate(rows):
            self._chat_keys[f"c{i}"] = chat_key(r)
            name = r["name"] + (f"  (R{r['rank']})" if r.get("rank") else "") + (f"  x{r['qty']}" if r["qty"] > 1 else "")
            self.chat_items.insert("", "end", iid=f"c{i}", values=(
                name, r["type"], "", "" if r["price"] is None else r["price"], "", "", "", ""))
        self._reapply_sort(self.chat_items)
        prices = self.v_chat_prices.get()   # '[Volt Prime] 75p [Mag Prime Blueprint] 34p' or names only
        self._show_chat_messages([core.listing_link(r, prices) for r in rows])
        if not user:
            text = self._no_market_name(CHAT_LOAD_LISTINGS)
        elif not saved:
            text = f"Press  {CHAT_LOAD_LISTINGS}  to get {user}'s listings from warframe.market."
        else:
            mins = round((time.time() - saved.get("ts", 0)) / 60)
            total = len(saved.get("items") or [])
            text = (f"{len(rows)} of {total} items for sale by {saved.get('user')}, from warframe.market {ago(mins)}"
                    + (f"   ·   {len(left_out)} left out" if left_out else ""))
        self.lbl_chat.config(text=text)

    def _no_market_name(self, load):
        """My items for sale, My rivens, without your name there: says so in the empty list. (Returns the title over the list:
        only if it still has saved ones.)"""
        text = f"Add your warframe.market name in Settings, then press {load}"
        self._set_empty(self.chat_items, text, settings=True)
        return text if self.chat_items.get_children("") else ""

    def _fill_chat_rivens(self):
        saved = core.load_my_rivens()
        user = core.load_settings().get("wfm_user", "").strip()
        rivens = core.sort_rivens(saved.get("rivens") or [], self.v_chat_order.get())
        left_out = [r for r in rivens if chat_key(r) in self._chat_excluded]
        rivens = [r for r in rivens if chat_key(r) not in self._chat_excluded]
        for i, r in enumerate(rivens):
            self._chat_keys[f"c{i}"] = chat_key(r)
            self.chat_items.insert("", "end", iid=f"c{i}", values=(
                r["name"], r.get("type") or "Riven", "", "" if r["price"] is None else r["price"], "", "", "", ""))
        self._reapply_sort(self.chat_items)
        cap = core.RIVEN_MAX_LINKS     # trade chat takes at most 5 riven links per message
        if self.v_chat_prices.get():   # [Sobek Cronican] 500p [Lato Acri-tox] 90p
            self._show_chat_messages([core.riven_link(r) for r in rivens], cap=cap)
        else:                          # [Sobek Cronican] [Lato Acri-tox]
            self._show_chat_messages([r["link"] for r in rivens], cap=cap)
        if not user:
            text = self._no_market_name(CHAT_LOAD_RIVENS)
        elif not saved:
            text = f"Press  {CHAT_LOAD_RIVENS}  to get {user}'s rivens from warframe.market."
        else:
            mins = round((time.time() - saved.get("ts", 0)) / 60)
            text = (f"{len(rivens)} rivens for sale by {saved.get('user')}, from warframe.market {ago(mins)}"
                    + (f"   ·   {len(left_out)} left out" if left_out else ""))
        self.lbl_chat.config(text=text)

    def _fill_chat(self):
        if self._chat_excluded and not self.b_chat_back.winfo_manager():
            self.b_chat_back.pack(side="right", padx=(6, 0), before=self.b_chat_out)     # nothing left out: no button
        elif not self._chat_excluded:
            self.b_chat_back.pack_forget()
        self.chat_items.delete(*self.chat_items.get_children())
        self._set_empty(self.chat_items, "")
        self._chat_keys = {}
        self.chat_msgs.delete(*self.chat_msgs.get_children())
        kind = self.v_chat_kind.get()
        if kind == core.RIVEN_KIND:
            return self._fill_chat_rivens()
        if kind == core.CUSTOM_KIND:
            return self._fill_chat_custom()
        if kind == core.LISTINGS_KIND:
            return self._fill_chat_listings()
        cands = self._chat_candidates()
        if cands is None:
            self.lbl_chat.config(text="Loading the item list...")
            self._chat_messages = []
            return
        d, by = self._data, self.cfg["by"]
        rows = core.chat_rows(cands, core.load_cache(d["platform"]), by,
                              self._chat_int(self.v_chat_min, 0),
                              core.load_popularity(d["platform"]), self.v_chat_order.get())
        left_out = [r for r in rows if chat_key(r) in self._chat_excluded]
        rows = [r for r in rows if chat_key(r) not in self._chat_excluded]
        if kind == core.CHAT_KINDS[0] and self.v_chat_popular.get():
            rows = core.popular_relics(rows, self._chat_int(self.v_chat_popular_min, core.POPULAR_MIN_SELLERS))        # after Leave out: a part's next most sold relic steps in
        relics = kind == core.CHAT_KINDS[0]
        # averages per crack for 'Pay up to' (saved prices, no requests)
        report = self._history_report({r["name"][:-len(" Relic")] for r in rows}) if relics else {}
        links = []
        for i, r in enumerate(rows):
            rep = report.get(r["name"][:-len(" Relic")], {})
            pay = core.max_pay(r["price"], rep.get("ev_intact"), rep.get("ev_radiant")) if relics else None
            self._chat_keys[f"c{i}"] = chat_key(r)
            self.chat_items.insert("", "end", iid=f"c{i}", values=(
                r["name"], r["type"], r["best"], "?" if r["price"] is None else star(r["price"], r["thin"]),
                "" if not relics else core.pay_text(pay).split(" (")[0],
                "?" if r["sellers"] is None else r["sellers"],
                "" if not relics else "?" if r["trades"] is None else r["trades"], vaulted_text(r["vaulted"])))
            link = r["link"]
            if self.v_chat_prices.get():
                p = (int(pay) if pay is not None and pay >= 1 else None) if relics else \
                    (round(r["price"]) if r["price"] is not None else None)
                if p:
                    link += f" {p}p"
            links.append(link)
        self._reapply_sort(self.chat_items)
        self._show_chat_messages(links)
        unpriced = sum(r["price"] is None for r in rows)
        uncounted = sum(r["sellers"] is None for r in rows)
        self.lbl_chat.config(text=f"{len(rows)} items" + (f"   ·   {len(left_out)} left out" if left_out else "")
                             + (f"   ·   {unpriced} without a price yet" if unpriced else "")
                             + (f"   ·   {uncounted} without a seller count - press Check prices" if uncounted else ""))

    def _chat_leave_out(self):
        for iid in self.chat_items.selection():          # every selected row (Ctrl / Shift + click)
            if iid in self._chat_keys:
                self._chat_excluded.add(self._chat_keys[iid])
        self._fill_chat()

    def _chat_put_back(self):
        self._chat_excluded.clear()
        self._fill_chat()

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

    def _row_menu(self, tree, e):
        iid = tree.identify_row(e.y)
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
        if rivens:
            picked = [r for r in (self._inv_rows.get(i, (None,))[0] for i in tree.selection()) if r and "pos" in r]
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
        self.v_status.set(f"Copied {what} - paste with Ctrl+V.")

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
        self._chat_excluded = set()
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
        self.go("Trade Chat")
        kept = len(rows) - len(self._chat_excluded)
        self.v_status.set(f"Trade Chat: {kind}, at least {self.v_chat_min.get()}p - {kept} items, the same as "
                          f"you were looking at ({len(self._chat_excluded)} others left out - Put all back shows them).")
        return True

    def _replace_custom(self, items, start="", links=0, prices=True):
        """Open Trade Chat with these items as Custom messages, at most `links` in one (0 = as many as fit). Asks before
        replacing what's there. Returns the messages, or None if you said no."""
        text, hidden = "\n".join(core.chat_messages(items, start=start, max_links=links)), {}
        if not prices:
            text, hidden = core.hide_prices(text, links=links)
        msgs = core.custom_messages(text)
        if self.chat_custom.get("1.0", "end").strip() and not messagebox.askyesno(
                "Send to Trade Chat", f"Replace your Custom messages with these {len(items)} items "
                f"({len(msgs)} message{'s' if len(msgs) != 1 else ''})?"):
            return None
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
        self.v_status.set(f"{len(names)} items in {len(msgs)} message{'s' if len(msgs) != 1 else ''} - add WTB / WTS "
                          "at the start if you like, then Copy next or Auto-post.")

    def _chat_copy(self, i):
        if not 0 <= i < len(self._chat_messages):
            return
        text = self._chat_messages[i]
        self.clipboard_clear()
        self.clipboard_append(text)
        self._last_copied = text
        self.chat_msgs.selection_set(f"m{i}")
        self.v_status.set(f"Copied message {i + 1} of {len(self._chat_messages)} ({len(text)} characters) - "
                          "paste it in trade chat with Ctrl+V.")

    def _chat_copy_selected(self):
        sel = self.chat_msgs.selection()
        if sel:
            i = int(sel[0][1:])
            self._chat_copy(i)
            self._chat_next = i + 1

    def _chat_copy_next(self):
        if not self._chat_messages:
            return
        if self._chat_next >= len(self._chat_messages):
            self._chat_next = 0
        self._chat_copy(self._chat_next)
        self._chat_next += 1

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
            self._mark_autopost_last()
        if last:
            mins = int((time.time() - last["when"]) // 60)
            self.lbl_chat_last.config(text=f"Last sent  (message {last['n']} of {last['total']}, "
                                           f"{'just now' if mins < 1 else f'{mins} min ago'}" +
                                           f", {time.strftime('%H:%M', time.localtime(last['when']))}):   "
                                           f"{last['msg']}      ({self._autopost_labels()['last']} shows it in game)")

    def _mark_autopost_last(self):
        """Bold the last message auto-post sent in the Messages list (it's matched by its text)."""
        last = self._autopost_last
        for iid in self.chat_msgs.get_children():
            self.chat_msgs.item(iid, tags=tuple(t for t in self.chat_msgs.item(iid, "tags") or () if t != "sent"))
        for i, m in enumerate(self._chat_messages):
            if last and m.replace("\n", " ") == last["msg"] and self.chat_msgs.exists(f"m{i}"):
                tags = tuple(self.chat_msgs.item(f"m{i}", "tags") or ()) + ("sent",)
                self.chat_msgs.item(f"m{i}", tags=tags)
                self.chat_msgs.see(f"m{i}")
                break

    def _autopost_labels(self):
        """The auto-post keys as shown to people: {'next': 'Ctrl+F9', ...} (Settings > Auto-post keys)."""
        return {a: core.key_label(k) for a, k in core.autopost_keys(self.cfg.get("autopost_keys")).items()}

    def _chat_autopost(self):
        """Save the messages and start the AutoHotkey script that types them into trade chat."""
        if not self._chat_messages:
            messagebox.showinfo("Auto-post", "There are no messages yet - make a list first.")
            return
        ok = [m for m in self._chat_messages if core.chat_length(m) <= core.CHAT_MAX_LEN]
        if not ok:
            messagebox.showinfo("Auto-post", "Every message is too long for trade chat - shorten them first.")
            return
        skipped = len(self._chat_messages) - len(ok)
        note = (f"\n\n({skipped} message{'s' if skipped > 1 else ''} too long for trade chat will be skipped.)"
                if skipped else "")
        keys = self._autopost_labels()
        if not messagebox.askokcancel("Auto-post to trade chat",
                                      AUTOPOST_HELP.format(**keys) + note + "\n\nStart auto-post now?"):
            return
        core.save_chat_messages(ok)
        self.v_status.set(f"Auto-post: {len(ok)} messages ready - {keys['next']} sends the next one, "
                          f"{keys['auto']} = automatic, {keys['quit']} = quit.")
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
            if messagebox.askyesno("AutoHotkey needed", "Auto-post needs AutoHotkey v2 (free). Open its download "
                                   f"page?\n\nAfter installing, double-click this file to start it:\n{path}"):
                webbrowser.open("https://www.autohotkey.com/")

    def _chat_check_prices(self):
        """Fetch prices for everything the current list could contain (skipping ones clearly too cheap)."""
        if self._busy():
            return
        if self.v_chat_kind.get() == core.CUSTOM_KIND:
            self.v_status.set("Custom messages are sent as you typed them - nothing to check.")
            return
        if self.v_chat_kind.get() in (core.RIVEN_KIND, core.LISTINGS_KIND):
            user = core.load_settings().get("wfm_user", "").strip()
            label = CHAT_LOAD_RIVENS if self.v_chat_kind.get() == core.RIVEN_KIND else CHAT_LOAD_LISTINGS
            if not user:
                messagebox.showinfo("warframe.market", "Add your warframe.market name in the Settings window that "
                                                       f"opens next, and Save. Then press {label} again.")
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
        self.worker = threading.Thread(target=self._run_chat_prices, args=args, daemon=True)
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
            self.q.put(("status", f"Prices and sellers checked for this list ({len(todo)} prices, "
                                  f"{len(slugs)} seller counts updated)."))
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
        if len(relics) > 1:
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
            return "Not ranked: rivens have no market price to compare with"
        if d["why"] == "other":
            return "Not ranked: something in it has no market price"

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
        if not tree.get_children(""):
            messagebox.showinfo("Export", "Nothing to export yet.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")], initialfile=name)
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow([c[1] for c in cols])
            for i in tree.get_children(""):
                w.writerow([tree.set(i, c[0]) for c in cols])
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
        self.worker = threading.Thread(target=self._run_price_trades, args=(trades,), daemon=True)
        self.worker.start()

    def _run_price_trades(self, trades):
        log = lambda m: self.q.put(("status", m))
        try:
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
            self._ask_if_long(core.live_checks({it["slug"]: it for it in inside + stale + list(then.values())}.values(),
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
            self.q.put(("trades_priced",))
            self.q.put(("status", "Trade values updated."))
        except core.Stopped as e:
            self.q.put(("status", str(e) or "Stopped."))
        except Exception as e:  # noqa: BLE001
            logger.exception("pricing trades failed")
            self.q.put(("status", f"Couldn't check trade prices: {e}"))
        self.q.put(("idle",))

    def _schedule_stats_sync(self):
        mins = self.cfg.get("stats_sync_min") or 0
        if self._sync_job:
            self.after_cancel(self._sync_job)
            self._sync_job = None
        if mins > 0:
            secs = mins * 60
            if self.trade_watch is not None and self.trade_watch.buyers and not self._sync_failed:
                secs = min(secs, TRADE_SYNC_SECS)
            self._sync_job = self.after(int(secs * 1000), self._auto_sync)

    def _sync_for_buyers(self):
        """Buyers was just turned on: get the trades now, and then every TRADE_SYNC_SECS."""
        if self.trade_watch is not None and self.trade_watch.buyers and self.cfg.get("stats_sync_min"):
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
        Tooltip(ver, "What's new - the patch notes")
        logl = ttk.Label(f, text="Open log", style="Help.TLabel", cursor="hand2")
        logl.pack(side="right", padx=8)
        logl.bind("<Button-1>", lambda e: self._open_log())
        Tooltip(logl, "Opens Reliquary.log - send this file if something goes wrong.")
        exp = ttk.Label(f, text="Export CSV", style="Help.TLabel", cursor="hand2")
        exp.pack(side="right", padx=(8, 0))
        exp.bind("<Button-1>", lambda e: self.export())
        Tooltip(exp, "Save what this page lists as a CSV file (opens in Excel / Google Sheets).")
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
            messagebox.showinfo("Log", "No log yet - it's created when the app does something.")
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
        if self._lookup_tab_active():
            self._lookup_typed()
            self.lookup_entry.focus_set()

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
            messagebox.showwarning("Relic list", "No relic names found in that file "
                                                "(looking for things like 'Axi A1' or 'Lith G1 x3').")
            return
        if not messagebox.askyesno("Relic list", f"Found {len(owned)} kinds of relic ({sum(owned.values())} total)."
                                                "\n\nReplace your current relic list with these?"):
            return
        core.save_inventory_text("\n".join(f"{k} x{v}" for k, v in sorted(owned.items())) + "\n")
        entry = self._record_history(owned, None, "File import", note_later=False)
        self._refresh_inventory()
        self.v_status.set(f"Imported {len(owned)} kinds of relic{self._history_note(entry)}.")

    # ----- sharing / comparing relic lists with friends

    def _share_relics(self):
        totals, detail = core.current_inventory()[:2]
        if not totals:
            return messagebox.showinfo("Share my relics", "No relics yet - press Sync AlecaFrame first.")
        who = core.load_settings().get("wfm_user", "").strip()
        path = filedialog.asksaveasfilename(defaultextension=".txt", filetypes=[("Text", "*.txt")],
                                            initialfile=f"{who + ' ' if who else ''}relics.txt".capitalize())
        if not path:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.write(core.share_relics_text(totals, detail, who))
        self.v_status.set(f"Saved {len(totals)} kinds of relic to {os.path.basename(path)} - send it to your friend; "
                          "they open it with  Compare with a friend…")

    def _compare_relics(self):
        if self._busy():
            return
        if not core.current_inventory()[0]:
            return messagebox.showinfo("Compare", "Get your own relics first: press Sync AlecaFrame.")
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
        self.lbl_cmp.config(text=f"You both have {n_both} kinds of relic  ·  you {sum(r['me'] > 0 for r in rows)}, "
                                 f"{self._cmp_who} {sum(r['them'] > 0 for r in rows)}  ·  values from saved prices")

    def _token(self):
        tok = core.load_settings().get("aleca_token", "").strip()
        if not tok:
            messagebox.showinfo("AlecaFrame", "Reliquary reads your relics and stats from AlecaFrame. One-time setup:\n\n"
                                "1. In AlecaFrame: Stats tab → Create Public Link\n"
                                "2. Tick 'relics', then Generate token\n"
                                "3. Paste the public token into the Settings window that opens next, and Save.\n\n"
                                "No AlecaFrame? On Relics, More > 'Load a relic list from a file…' loads a list instead "
                                "(one relic per line, e.g. Axi A1 x3).")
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
            self.q.put(("status", f"Got {sum(totals.values()):,} relics ({len(totals)} kinds) from AlecaFrame"
                                  f"{self._history_note(entry)}."))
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
            text = str(e) if not isinstance(e, FileNotFoundError) else "lastData.dat not found - is AlecaFrame installed?"
            if text != self._dat_error:
                logger.warning("lastData.dat not read: %s", e)
                self.q.put(("status", f"Couldn't read AlecaFrame's saved inventory: {text}"))
            self._dat_error = text
        finally:
            self._dat_busy = False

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
            messagebox.showinfo("Trade Watch", "Trade Watch only works on Windows - it uses Windows' text "
                                               "recognition to read the screen.")
            return
        if self.trade_watch is not None:
            self.stop_trade_watch()
        elif not self.cfg.get(self.watch_area_key()):
            self.pick_watch_area(then_start=True)           # first time: where to look
        else:
            self.start_trade_watch()

    def watch_area_key(self):
        """The trade window and chat (relics or buyers) each have their own remembered area."""
        return "watch_area_chat" if self.cfg.get("watch_mode") in ("chat", "buyers") else "watch_area"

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

    def pick_watch_area(self, then_start=False):
        """Hide Reliquary, let the user drag a box over the game, remember it."""
        chat = self.watch_area_key() == "watch_area_chat"
        self.iconify()
        if self.trade_watch is not None:
            if self.trade_watch.own:
                self.trade_watch.withdraw()
            self.trade_watch.hide_tags()

        def done(area):
            self.deiconify()
            if self.trade_watch is not None:
                if self.trade_watch.own:
                    self.trade_watch.deiconify()
                self.trade_watch.lines = None                # read the new area afresh
                self.trade_watch.found = []
            if area:
                self.cfg[self.watch_area_key()] = list(area)
                self.save_cfg()
                if self.trade_watch is not None:
                    self.trade_watch._show_in_shots()        # it may cover the new area
                what = "chat" if self.watch_area_key() == "watch_area_chat" else "trade window"
                self.v_status.set(f"Trade Watch reads a {area[2]}×{area[3]} area at ({area[0]}, {area[1]}) ({what}).")
                if then_start:
                    self.start_trade_watch()
        self.after(300, lambda: AreaPicker(self, done, **({"chat": True} if chat else {})))     # give the window time to get out of the way

    # ---------- worker ----------

    def start(self, force_live=False, typed=False):
        """Check prices. typed: by itself, after typing on Relics, All or pasting in Relic Runs."""
        if self._busy():
            return
        try:
            threshold = int(self.v_threshold.get())
        except (tk.TclError, ValueError):
            messagebox.showerror("Minimum price", "The minimum price needs to be a whole number.")
            return
        self.save_cfg()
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
        if self._runs_tab_active():
            if not self._has_run_lines and not self._prime_list:
                messagebox.showinfo("Relic Runs", "Paste hosts' messages first, e.g.\n"
                                                  "Mira hosts: Axi N14 4b4 Flawless (20+ Cycles) 2/4\n\n"
                                                  "or a list of Primes, e.g.\n"
                                                  "Vaub, Limbo, Nek, Chroma, Oberon, Garuda, Khora, Boar & Vectis")
                return
            self._begin()
            self._worker_kind = "runs"
            self.last_params = params
            self.worker = threading.Thread(target=self._run_runs, args=(params, force_live, typed), daemon=True)
            self.worker.start()
            return
        query = self.v_lookup.get().strip() if self._lookup_tab_active() else ""
        if query:
            self._begin()
            self._worker_kind, self._last_lookup_query = "lookup", query
            self.last_params = params
            self.worker = threading.Thread(target=self._run_lookup, args=(params, query, force_live, typed), daemon=True)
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
                messagebox.showinfo("Relics", "No relics yet - press Sync AlecaFrame first "
                                              "(or More > Load a relic list from a file… without AlecaFrame).")
                return
        self._begin()
        self._worker_kind = "relics" if owned is not None else "parts"
        self.last_params = params
        self.worker = threading.Thread(target=self._run, args=(params, owned, token, every), daemon=True)
        self.worker.start()

    def _begin(self):
        self.stop_evt.clear()
        self._worker_kind, self._long_ok = None, False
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
            raise core.Stopped("Not checked: the list still shows the saved prices.")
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
            text = (f"{len(first):,} of them are worth {least}p or more, or have no price yet. The other {len(rest):,} "
                    f"are worth less, the oldest price is from {old}." if both else
                    f"They're all worth less than {least}p, the oldest price is from {old}." if rest else "")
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
            self.q.put(("status", str(e) or "Stopped - some prices shown are saved ones (see 'Checked')."))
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
                elif kind == "riven_picture":
                    msg[1].done(*msg[2:])
                elif kind == "chat_priced":
                    if self._chat_tab_active():
                        self._fill_chat()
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
                elif kind == "history_ready":
                    self._history_busy.discard(msg[1])
                    self._draw_cards()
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
                elif kind == "inv_priced":
                    if self._inv_tab_active():
                        self._fill_inv()
                elif kind == "riven_status":             # (another check's progress goes before it)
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
                        self.v_status.set("Prices are up to date.")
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
                        self.v_status.set(f"Priced {len(self._run_info)} relic(s) for {len(self._runs)} run(s)"
                                          + (f" - {missing} relic name(s) not found in the drop tables" if missing
                                             else "") + "." if self._runs else
                                          f"Found the relics for {len(self._primes)} Prime(s).")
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
                                f"some prices from {ago(oldest)} - {CHECK} gets live ones")
                        self.v_status.set(f"{len(self.lookup_rows)} relic(s) match '{query}' ({note}).")
                    self._finish()
                elif kind == "mine_done":
                    self.mine_rows = self._take_relics(msg[1])
                    self._inv_detail = core.current_inventory()[1]
                    hits = sum(r["qualifies"] for r in self.mine_rows)
                    self.v_status.set(f"{hits} of your {len(self.mine_rows)} kinds of relic have a part worth "
                                      f"at least {self.last_params['threshold']} plat{self._pending_note}.")
                    self._pending_note = ""
                    self._fill_mine()
                    self._finish()
                elif kind == "ask_long":
                    if not msg[1]["stop"].is_set():
                        self.v_status.set("Waiting for your answer...")
                        self.long_dlg = LongCheckDialog(self, msg[1])
                elif kind == "stopped":
                    self.v_status.set(msg[1] or "Stopped. Prices checked so far are saved, so the next check picks up "
                                                "where this one left off.")
                    self._finish()
                elif kind == "error":
                    self.v_status.set("Something went wrong - see the message.")
                    messagebox.showerror("Problem", msg[1])
                    self._finish()
        except queue.Empty:
            pass
        finally:                                         # also after an error, or nothing would be updated any more
            self.after(100, self._poll)

    def _finish(self):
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
        for r in rows:
            ratio = (r.get("steady") or 0) / minimum if minimum else None
            tag = "below" if r["slug"] in grey else ("high" if ratio and ratio >= HIGH_RATIO else "")
            have = sum(owned.get(x["relic"], 0) for x in r["relics"])
            self.parts.insert("", "end", iid=r["slug"], tags=(tag,) if tag else (),
                              values=(r["name"], star(r.get("steady"), r.get("thin_steady")),
                                      f"{ratio:.1f}×" if ratio else "",
                                      trend_text(r.get("trend")), (r.get("outlook") or ("",))[0],
                                      fmt(r.get("n_steady")), parts_had.get(r["name"]) or "", have or "",
                                      fmt(r["ducats"]), vaulted_text(r["vaulted"]), ago(r["age_min"])))
        self._reapply_sort(self.parts)           # refilled as you type / prices arrive: keep the user's sort
        self._set_empty(self.parts, "" if rows else "Loading the item list…" if not self._data else
                        "Nothing matches" if self.rows or self.rows_below else
                        f"No prices yet - press {CHECK}")
        under = sum(r["slug"] in grey for r in rows)
        self.lbl_count.config(text=f"{len(rows)} parts" + (f" ({under} under the minimum, grey)" if under else "")
                              if rows else "")
        if sel and self.parts.exists(sel[0]):
            self.parts.selection_set(sel[0])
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
        self.all_pane.show(self._selected_row())

    def _fill_mine_relics(self):
        self.mine_pane.show(self._selected_mine_part())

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
        self._draw_cards()

    def _draw_cards(self):
        self.all_pane.card.draw()
        self.mine_pane.card.draw()
        self._draw_trades()

    def _fetch_history(self, slug):
        """A part with no saved price history: get its 90 days in the background (one request)."""
        if slug in self._history_busy or slug in self._history_tried:
            return
        self._history_busy.add(slug)
        self._history_tried.add(slug)
        platform = self.cfg["platform"]

        def run():
            try:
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
        if ignore_worth:
            pass
        elif "min" in short:                     # '>50' in the filter: instead of the tick box
            rows = [r for r in rows if r["price"] is not None and r["price"] >= short["min"]]
        elif self.v_only_worth.get() and least is not None:
            # hide what's priced and falls short; relics not priced yet stay (before the first search
            # that's all of them - an empty list would look broken)
            rows = [r for r in rows if r["qualifies"] or r["price"] is None]
        detail = self._inv_detail or {}
        for ref in {self.v_refine.get(), short.get("ref")} & set(REFINEMENTS):
            rows = [r for r in rows if detail.get(r["relic"], {}).get(ref, 0) > 0]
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
        self._show_cols(self.mine, cols if self._mine_matches else [c for c in cols if c != "match"])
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
            self.mine.insert("", "end", iid=r["relic"], tags=(tag,) if tag else (), values=vals)
        self._reapply_sort(self.mine)            # refilled on every keystroke in Filter: keep the user's sort
        self._set_empty(self.mine, "" if rows else
                        "Nothing matches\nEmpty 'Worth at least' to see cheaper ones, or press All for relics "
                        "you don't have" if self.mine_rows and self.v_only_worth.get() else
                        "Nothing matches\nPress All to search relics you don't have" if self.mine_rows else
                        "No relics yet - press Sync AlecaFrame\n"
                        "Without AlecaFrame: More, then 'Load a relic list from a file…'")
        ref = self.v_refine.get()
        ref = ref if ref in REFINEMENTS else None

        def count(rs, at=None):
            """'106 kinds, 346 relics' - relics counted at one refinement when filtering by it."""
            n = sum(detail.get(r["relic"], {}).get(at, 0) if at else r["qty"] for r in rs)
            kinds = f"{len(rs):,} kind" + ("" if len(rs) == 1 else "s")
            return f"{kinds}, {n:,} {at + ' ' if at else ''}relic" + ("" if n == 1 else "s")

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
            self.lbl_contents.config(text="Click a relic to see everything in it")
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
        self.lbl_lookup.config(text=f"{len(rows):,} relic{'' if len(rows) == 1 else 's'}  ·  you own {n:,}" if rows else "")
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
            self.lbl_lookup_parts.config(text="Click a relic to see everything in it")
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
        if messagebox.askyesno("Clear history", "Delete all history entries? Your current relic list is kept "
                                                "as the starting point for the next change."):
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
                                   "No history yet - it starts the next time your relic list updates.")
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
            self.lbl_hist_parts.config(text="Click a row to see the parts in that relic")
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
        elif col == "rarity":
            key = lambda v: RARITY_ORDER.get(v[0], 9)
        elif col == "deal":
            key = lambda v: DEAL_ORDER.get(v[0], -1)
        else:
            key = (lambda v: num_key(v[0])) if numeric else (lambda v: str(v[0]).lower())
        items.sort(key=key, reverse=rev)
        for n, (_, i) in enumerate(items):
            tree.move(i, "", n)
        if tree in self._striped:
            self._restripe(tree)
        if tree is self.trades:
            self._ranks_soon()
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
            custom = self.v_chat_kind.get() == core.CUSTOM_KIND
            return self._export_table(*((self.chat_msgs, CHAT_MSG_COLS) if custom else
                                        (self.chat_items, CHAT_ITEM_COLS)), "trade_chat.csv")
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

WATCH_COLS = [  # the other player's relics in a trade, read off the screen
    ("relic", "Relic", 120, "center", False),
    ("best", "Most valuable part", 220, "w", False),
    ("price", "Price", 54, "center", True),
    ("ev", "Avg/crack", 70, "center", True),        # at the refinement shown in the trade, if it was read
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
WATCH_MODES = {"trade": "Relics in a trade", "chat": "Relics in chat", "buyers": "Buyers in chat (WTB)"}  # saved name -> shown
TRADE_SYNC_SECS = 30      # Buyers: how often AlecaFrame is asked for new trades, so what you sold isn't offered again
BOOK_SECS = 60            # Buyers: how often what you own is looked at again
RIVENS_MAX_AGE = 12 * 3600   # Buyers: your riven listings are reloaded when older than this
WATCH_SECS = 1.0          # how often the area is read
WATCH_IDLE_SECS = 3.0     # ...and how often once no relics have been in it for WATCH_IDLE_AFTER reads
WATCH_IDLE_AFTER = 10
WATCH_CHAT_KEEP = 150     # chat: relics kept in the list after they scroll away (oldest dropped first)
# Buyers: how long something stays after it has left chat (seconds chat was being read): what you don't have, and what you
# have. The buyer you clicked or whispered stays, but nothing longer than BUY_MAX_AGE after it was posted, in chat or not.
# Who's on your list stays until they had their whisper
BUY_KEEP, BUY_KEEP_MINE, BUY_MAX_AGE = 20, 120, 300
BUY_FULL_SECS = 15        # Buyers: ...and when the list is full, a new buyer gets the place of one gone this long
BUY_CLOSE_SECS = 8        # Buyers: lines move up into the empty places this long after the first one (or it's full)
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

The first time you drag a box around the part of the screen to read: the other player's side of a trade, or the chat box. Then pick what to look for: relics in a trade, relics in chat, or people buying what you have."""
WATCH_OWN = "Trade Watch is in its own window. Untick In its own window, top right, to have it here."
WATCH_HELP = ("Trade Watch reads the relic names in one part of your screen - pick the other player's side of "
              "the trade window - and prices each relic they put in before you accept. 'Relics in a trade' works for "
              "any screen that holds still, like the inventory grid when you pick what to offer.\n\n"
              "Relics in chat: pick the chat box instead - only for chat, it doesn't look twice at a "
              "name the way the other mode does. No limit on relics, and the list keeps every "
              "relic seen since you started (or hit Clear), best price first - chat scrolls, so it stays after "
              "it's gone. No labels on screen in chat; the lines are too close. Relics need their era written "
              "each time ('Axi A1 Axi A2'); 'Axi A1 A2' only gets A1.\n\n"
              "Buyers in chat: reads the same chat box about once a second and lists people buying something you have: "
              "relics, parts, sets, mods, arcanes, any unveiled riven that isn't in a build. Search trade chat for "
              "'wtb' in game and leave it open. One line per buyer; click ▸ for each thing by itself. The newest is at "
              "the bottom; a line goes 2 minutes after it left chat, or 5 minutes after it was posted (the ⓘ next to the filters has the details). "
              "They offer = the price in their message, if there is one ('6 for 12p' = six relics for 12p). You have = what you "
              "could sell, and at which rank ('1 R0', '1 max'): mods and arcanes in a build don't count, and 'R5' counts arcanes you could rank up; "
              "'3 things' = three of the things they ask for. "
              "Click a relic buyer to see which of your relics fit. Worth = warframe.market's price (for a riven, "
              "what you list it at, or else the weapon's trash price from Rivens). In green: they name no price and it's worth your minimum. "
              "Purple = they want something expensive you have: a whole purple line if they name no price, only its name and Worth if they do. You set "
              "from how much plat under Options. "
              "An offer has the color of its rank, the same ranks as on the Trades page: Bad (red) = under Worth, OK (only bold) = at Worth, "
              f"Good (green) = {core.RATE_GOOD[0]:.0%} and {core.RATE_GOOD[1]}p or more over it, Great (★) = {core.RATE_GREAT[0]:.0%} and {core.RATE_GREAT[1]}p or "
              "more. Click a line to see how much it is over or under. No color when it isn't clear what the price is for: one price behind "
              "several things (unless it's good even for all of them together), a mod that may be a maxed one, or a riven with stats they name. "
              f"Rivens you don't list go by the weapon's trash price, and chat pays less for those: Bad = under {core.RIVEN_OK:.0%} of it, OK = from there, "
              f"Good = the trash price or more, Great = {core.RATE_GREAT[0]:.0%} over it. "
              "Rivens you list are compared with what you ask. "
              "Beep = a sound for each new buyer. What you sell or buy in a trade is counted within a minute (needs your "
              "AlecaFrame token and its saved inventory, both in Settings).\n\n"
              "Click a line and what they wrote opens right under it, with the whisper you'd send.\n\n"
              "To answer a buyer, press Copy on their line and paste it in game (Ctrl+V). The button says what price the whisper "
              "asks; it offers everything they want that you have, cheap things too. 'Copy 5 of 7' = the rest doesn't fit in one message, or you have none maxed (hold the mouse on the button to see what). "
              "Double-clicking the line does the same. An orange time = posted over 3 minutes ago.\n\n"
              "Send whispers that buyer straight away: it brings Warframe to the front, pastes the whisper in chat, sends it and goes back to the window you clicked. One click = "
              "one whisper; click a few and they go out one after the other. Anything typed in chat and not sent is cleared. Nothing is sent if "
              "Warframe isn't running or chat isn't in view (closed, a loading screen): they stay on your list then.\n\n"
              "Untick 'Send right away' under Options to collect buyers first: the button is Add then and puts them on a list, and each press of F9 in game (your Auto-post send key) "
              "whispers the next one. Right-click a line to do that with it ticked. Nobody else gets one, and it stops when the list is empty. Click a number to take "
              "that buyer off. ✓ = copied or sent. If a message is over 3 minutes old, a note at the mouse says so when you copy or add "
              "it, and so does the F9 list. Write the message your way in the Message "
              "box, leave out the price, or ask some % more than Worth (and at least so many plat, for cheap things), "
              "rounded to 5 or 10. All that is under Options.\n\n"
              "Scam price: the same two buttons again, for a higher price (the Scam % on top of Worth instead of the usual one). "
              "The blue number is beside the price they get; press the button beside the other price to change it. If the buyer named a "
              "price, your whisper always asks that one, and there's no Scam price.\n\n"
              "Both chat modes only read while chat is on the Trade tab, and pause on any other. They tell by the gray "
              "SEND MESSAGE TO TRADING in the box you type in, or by the Trade tab's icon while there's text in the box. "
              "Your area doesn't need the tabs in it, as long as they're right above it.\n\n"
              "Buyers reads the game's own letters, which works with the game at 1920x1080. At another size it falls "
              "back to Windows' text recognition: slower, and names can be a letter off.\n\n"
              "The rest uses Windows' own text recognition (nothing to install). Trade Watch only looks at the area you "
              "picked (in chat, also a bit above and below it for the tabs and the box you type in), about once a second (every 3 s when no relics have been in it for a bit), while it's on. Reading never clicks or types in the game.\n\n"
              "Run Warframe in Borderless Fullscreen or Windowed. In its own window Trade Watch stays on top of it (untick Always on top to "
              "let other windows cover it). It's in your screenshots too, except while it's over the area being read: "
              "Reliquary has to see through it there, and a line at the top says so.\n\n"
              "Relic names not showing up? Look at 'Read:' at the bottom - that's the text it saw. Pick a "
              "slightly bigger area, or make sure the relic names are inside it.\n\n"
              "Each relic gets a label right under its name: best part and price, avg per crack (at the "
              "refinement shown, if it's readable), pay up to, and the outlook if there's one worth knowing. "
              "Green = has a part worth your minimum. 'Neo ? · reading' means the code isn't read yet; it "
              "takes another closer look. The labels ignore the mouse, so you can click through "
              "them. 'List here too' shows the same here.\n\n"
              "The top line adds up pay up to for the whole trade. A price with '2d' on it is a saved one, "
              "2 days old.\n\n"
              "'Neo I2/L2 ?' = Windows reads I and L as '1' here, so it can't tell those apart yet. It looks "
              "closer and keeps a clean read; no clean L in 3 looks means it's the I. Chat only lists names read cleanly.")
WHISPER_PRICE_HELP = ("What a whisper asks: the price the buyer named, or else what it's worth plus your %. A % of something cheap "
                      "is next to nothing, so it's at least so many plat more: with + 20 % and at least + 5 p, something "
                      "worth 8p is 13p and something worth 50p is 60p.\n\n"
                      "Scam price = the same for the Scam buttons.\n\n"
                      "Last comes the rounding. None of this changes a price the buyer named.")
BUY_FILTER_HELP = ("One line per buyer, with everything they ask for. Click it for the message and each thing by "
                   "itself. Gray with x0 = they want that too, but you don't have it (+2 = two more).\n\n"
                   "Show: a lit button = you see those. Click Rivens and people buying rivens are gone, click it again and "
                   "they're back (people selling them never show up here). Things I don't have = everyone who's buying, also "
                   "when you can't sell it, in gray. Lowballs = people who offer "
                   f"{1 - BUY_LOWBALL:.0%} or more under Worth ({1 - BUY_LOWBALL * core.RIVEN_OK:.0%} under the trash price for rivens you don't list). Hidden, the top line says how many there are. Someone who names no price, or offers enough for "
                   "one of several things, stays, and so does a buyer you clicked, whispered or put on your list.\n\n"
                   "Only show / Never show: words from an item's name, or a buyer's name, with a comma between them.\n\n"
                   "You have: what you could sell; copies in a build don't count. For mods and arcanes it says the rank: \"1 R0\" = one, not "
                   "ranked up, \"1 max\" = one at its highest rank, \"6 R0 / 1 max\" = both. \"1 (rank up)\" means you have none at the rank they want yet, but can make "
                   "one: 21 arcanes at R0 make an R5. Click the line to see what it takes, and rank it up before you trade.\n\n"
                   "They offer: \"100p each\" = they want several things and say it's for each. \"30p?\" = it isn't clear if that's for "
                   "each one or for everything together; click the line and read the message.\n\n"
                   "The newest message is at the bottom, and a buyer who posts again moves there. Other lines keep their "
                   "place. After a message has scrolled out of chat, things you have stay 2 more minutes, things you "
                   "don't have 20 seconds. A buyer you clicked or whispered stays longer, but every line goes 5 minutes after it was "
                   "posted. Only buyers on your list stay until they had their whisper. That leaves a gap for a few seconds, and then the lines under it move up, "
                   "but not while your mouse is moving over the list.")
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

    def __init__(self, master, on_done, chat=False):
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
                      text="Drag a box around the messages in the chat window.      Esc = cancel" if chat else
                           "Drag a box around the other player's side of the trade window\n"
                           "(where the names of the relics they offer show up).      Esc = cancel")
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


def tag_text(r, ref):
    """The card as one line of text (logs, tests)."""
    return tag_text_from(tag_parts(r, ref))


CARD = {"key": "#010203",               # see-through: the rounded corners
        "bg": "#15181f", "edge": "#343a46", "part": "#f2f2f2", "detail": "#9aa3b2", "dim": "#7d8594",
        "hit": "#46c46a", "miss": "#5b6270",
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
        # line 2: details, then the outlook chip (own line if it doesn't fit)
        if parts["details"] or parts["outlook"]:
            y += L
            x = P
            if parts["details"]:
                x += self._text(x, y, "  ·  ".join(parts["details"]), CARD["detail"], self.F_DETAIL, max_w=inner)
            if parts["outlook"]:
                t, kind = parts["outlook"]
                colors = CARD["chips"].get(kind, CARD["pill_miss"])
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
    bits = [f"{parts['part']} {parts['price']}" if parts["price"] else parts["part"]] + parts["details"]
    if parts["outlook"]:
        bits.append(parts["outlook"][0])
    return "  ·  ".join(bits)


class TradeWatch(tk.Frame, tk.Wm):
    """
    On its page, or in its own window (show_in): the same frame, so everything goes on when it moves.
    While on: reads the picked part of the screen every WATCH_SECS (core.ScreenReader, on its own thread),
    finds relic names and where they are (core.trade_relics_on_screen), prices them like Relics > All, and puts
    a label under each name (RelicTag). It holds the controls, what was read, and an optional list.
    In Buyers mode it lists people in trade chat who want something you own (core.read_buyers) instead.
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
        self.b_clear = ttk.Button(bar, text="Clear", command=self._clear_chat)       # (_show_mode)
        Tooltip(self.b_clear, "Empty the list of what was seen in chat")
        self.b_opts = ttk.Button(bar, text="Options", command=self._toggle_options)      # (Buyers)
        Tooltip(self.b_opts, "What's in the list, what your whisper says, sending, and which part of the screen is read")
        self.lbl = ttk.Label(bar, text="Starting…", font=ui_font(11, "bold"))
        self.lbl.pack(side="left")
        opts = self.opts = FilterBar(body, WATCH_HELP)   # (_show_mode: what each mode has)
        opts.configure(width=640)
        opts.pack(fill="x", pady=(6, 0))
        modes = opts.box()
        ttk.Label(modes, text="Look for").pack(side="left")
        self.v_mode = tk.StringVar(value=WATCH_MODES.get(app.cfg.get("watch_mode"), WATCH_MODES["trade"]))
        cb = ttk.Combobox(modes, textvariable=self.v_mode, values=list(WATCH_MODES.values()), state="readonly",
                          width=22)
        cb.pack(side="left", padx=(6, 0))
        cb.bind("<<ComboboxSelected>>", lambda e: self._switch_mode())
        Tooltip(cb, "In a trade: also anything else that holds still, like the inventory grid. "
                    "In chat: every relic named in the chat box. Buyers: people in chat buying something you have")
        b = ttk.Button(opts.box(), text="Pick area…", command=app.pick_watch_area)
        b.pack(side="left")
        Tooltip(b, "Pick the part of the screen to read again (remembered)")
        self.v_tags = tk.BooleanVar(value=app.cfg.get("watch_tags", True))
        app._tick(opts, self.v_tags, "Labels under the relics", self._apply_options)
        self.v_list = tk.BooleanVar(value=app.cfg.get("watch_list", False))
        app._tick(opts, self.v_list, "List here too", self._apply_options)
        app._tick(opts, self.v_top, "Always on top", self._pin,
                  "Keep this window in front of the game and everything else. Unticked, other windows can "
                  "cover it, and Trade Watch in Reliquary's sidebar brings it back to the front")
        shot = opts.box()                               # only there while it says something (_show_in_shots)
        self.lbl_shot = ttk.Label(shot, text="", style="Muted.TLabel")
        self.lbl_shot.pack(side="left")
        Tooltip(self.lbl_shot, "Reliquary has to see through this window to read what's behind it. Move it off there and "
                               "it's in your screenshots again")
        self.v_beep = tk.BooleanVar(value=app.cfg.get("watch_beep", True))
        self.opt_boxes = list(opts.items)                # mode, area, labels, list, on top, screenshots
        self.bind("<Configure>", lambda e: self._show_in_shots() if e.widget is self else None, add="+")     # moved
        self.hidden = False                             # out of screen grabs (exclude_from_capture)
        self.blind = 0                                  # looks in a row without any text
        self.table = ttk.Frame(body, height=170)
        self.tree = app._tree(self.table, WATCH_COLS, copyable=False)
        self.tree.configure(height=6)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._pick_row())
        self.lbl_parts = ttk.Label(self.table, text="Click a relic to see everything in it", font=ui_font(10, "bold"))
        self.lbl_parts.pack(anchor="w", pady=(6, 2))
        self.parts = app._tree(self.table, LOOKUP_PART_COLS)
        self.parts.configure(height=7)
        self.parts.bind("<Double-1>", self._open_part)
        self.sel_relic, self._row_relic = None, {}
        self.buy_table = ttk.Frame(body)                # Buyers: its own list, in place of the relics one
        self._build_buyers(app)
        self.lbl_seen = ttk.Label(body, text="", style="Muted.TLabel", wraplength=640, justify="left")
        self.lbl_seen.pack(fill="x", pady=(6, 0), side="bottom")
        self._colour()
        style_plain(self, PALETTES[current_mode()])

        self.found, self.relics, self.by_name, self.lines = [], [], {}, None
        self.price_key = None                        # the relic names being priced (sorted: order doesn't matter)
        self.memory = []                             # slots read so far (core.read_trade)
        self.seen = {}                               # chat: (relic, refinement) -> what was read, oldest first
        self.asked = set()                           # chat: relic names already sent off to be priced
        self.chat_stop = threading.Event()           # chat: its fetches add up instead of replacing each other
        self.chat_lock, self.chat_pending, self.chat_worker = threading.Lock(), [], None   # one at a time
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
        self.learning = False                        # learning from chat (_set_learner)
        self.stop_evt = threading.Event()
        self.fetch_stop = threading.Event()
        self.sized = False
        self.show_in(bool(app.cfg.get("watch_own")))
        self._show_mode()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _colour(self):
        """The colours that don't come from a style: again when the theme changes."""
        p = PALETTES[current_mode()]
        self.tree.tag_configure("hit", foreground=p["green"])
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
        self._show_opts()
        self.after(300, self._show_in_shots)

    def _window(self):
        """The window it's in."""
        return self if self.own else self.app

    def _fit_window(self):
        """Its own window: in Buyers the size you gave it, in the other modes as big as what's in it."""
        if self.own and self.buyers and not self.sized:
            self.geometry(self.app.cfg.get("watch_buyers_size") or BUY_SIZE)
        elif self.own and self.sized and not self.buyers:
            self._keep_size()
            self.geometry("")
        self.sized = self.own and self.buyers

    def _keep_place(self):
        """Remember where its own window is, and how big."""
        try:
            self.app.cfg["watch_pos"] = f"+{self.winfo_x()}+{self.winfo_y()}"
            self._keep_size()
            self.app.save_cfg()
        except tk.TclError:
            pass

    def _build_buyers(self, app):
        """Buyers mode's part of the window: the list, what its colours mean, and who the send key whispers. What you set
        once is under Options (_lay_out)."""
        cfg, tree_box = app.cfg, self.buy_table
        p, key = PALETTES[current_mode()], app._autopost_labels()["next"]
        kinds = self.kinds_box = self.opts.box(show=False)       # lit = you see those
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
            Tooltip(c, tip + ". Lit = you see them, click to change", delay=BUY_TIP_MS)
        ttk.Label(kinds, text="Show").pack(side="left", padx=(0, 8))
        self.v_kinds = {}
        off = cfg.get("watch_kinds_off") or []
        for group, label in core.WANT_GROUPS.items():
            v = self.v_kinds[group] = tk.BooleanVar(value=group not in off)
            chip(kinds, v, label, f"People who want {label.lower() if group != 'other' else 'anything else'}")
        ttk.Label(extra, text="Also").pack(side="left", padx=(0, 8))
        self.v_mine_only = tk.BooleanVar(value=cfg.get("watch_mine_only", True))
        chip(extra, self.v_mine_only, "Things I don't have", "People who want something you don't have, in grey", True)
        self.v_hide_single = tk.BooleanVar(value=cfg.get("watch_hide_single", False))
        chip(bar.box(), self.v_hide_single, "Mods/arcanes I have 1 of",
             "Mods and arcanes when they'd get your only copy. Copies in a build count as yours, so a second one always "
             "shows. The same goes for your only maxed arcane, unless your R0 ones make another", True)
        self.v_hide_low = tk.BooleanVar(value=cfg.get("watch_hide_low", False))
        chip(bar.box(), self.v_hide_low, "Lowballs",
             f"People who offer {1 - BUY_LOWBALL:.0%} or more under Worth for everything they want from you. Without a price in the "
             "message it's never one", True)
        self.v_only, self.v_hide = (tk.StringVar(value=cfg.get(k) or "") for k in ("watch_only", "watch_hide"))
        for label, v, tip in (("Only show", self.v_only, "Only lines with one of these words, e.g.  saryn, arcane"),
                              ("Never show", self.v_hide, "Leave these out: items, kinds or buyers, with a comma between, e.g.  "
                                                    "magistar riven, some_buyer. Right-click a line to add it here")):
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
            Tooltip(w, "They want something you have that's worth this much or more. The whole line is purple if they name no "
                       "price, only its name and Worth if they do. 0 = off")
        self.v_dear.trace_add("write", lambda *_: self._dear_changed())

        legend = FilterBar(tree_box)                     # what the colours mean, under the list
        legend.pack(fill="x", pady=(6, 0), side="bottom")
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
        Tooltip(self.lbl_green, "They name no price, and it's worth your minimum ('Worth at least' on the Relics and Prime Parts "
                                "pages)")
        Tooltip(self.lbl_dear, "Expensive things you have. You set from how much under Options")
        self.lbl_list = ttk.Label(tree_box, text="", justify="left")     # (_show_list)

        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(0, weight=1)
        tree_box = self.list_box = ttk.Frame(main)
        tree_box.grid(row=0, column=0, sticky="nsew")
        box = section("YOUR WHISPER")
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Label(row, text="Message").pack(side="left")
        self.v_say = tk.StringVar(value=cfg.get("whisper_text") or core.WHISPER_TEXT)
        e = ttk.Entry(row, textvariable=self.v_say, width=34)
        e.pack(side="left", padx=(6, 0), fill="x", expand=True)
        Tooltip(e, "What you say. {items} is where the things they want go, e.g.  Hey, I have {items}, still buying?")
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
                    (pct, 300, 5, f"{name} = Worth +", "%", f"{tip}. Only when the buyer names no price"),
                    (least, 100, 1, ", at least +", "p", "For cheap things: 20% of 8p is next to nothing. "
                                                       "Doesn't count while the % is 0")):
                ttk.Label(f, text=before, width=-18 if v is pct else 0).pack(side="left", padx=(0, 4))      # (in line)
                sp = ttk.Spinbox(f, from_=0, to=most, increment=step, textvariable=v, width=4)
                sp.pack(side="left")
                Tooltip(sp, more)
                ttk.Label(f, text=after).pack(side="left", padx=(2, 0))
        self.v_round = tk.StringVar(value=WHISPER_ROUND.get(cfg.get("whisper_round") or 0, WHISPER_ROUND[0]))
        last = prices.box()
        app._pick(last, self.v_round, list(WHISPER_ROUND.values()), self._whisper_options,
                  "Round your price, after the % and the least. A price the buyer named stays as it is")
        app._tick(last, self.v_say_price, "Say the price", self._whisper_options,
                  "Unticked, your whisper only says what you have").pack_configure(padx=(14, 0))
        for v in (self.v_say, self.v_boost, self.v_least, self.v_high_pct, self.v_high_least):
            v.trace_add("write", lambda *_: self._whisper_options())

        box = section("SENDING")
        self.v_whisper = tk.BooleanVar(value=False)      # off each time: the key then sends the Trade Chat messages
        self.c_whisper = ttk.Checkbutton(box, text=f"{key} sends my list", variable=self.v_whisper, command=self._whisper_mode)
        self.c_whisper.pack(anchor="w", side="bottom", pady=(6, 0))
        Tooltip(self.c_whisper, f"Each press of {key} in game whispers the next buyer on your list (Add on a line adds them). Goes on "
                                f"by itself when you add the first one. Untick it and {key} sends your Trade Chat messages")
        self.v_now = tk.BooleanVar(value=cfg.get("whisper_now", True))
        self.c_now = ttk.Checkbutton(box, text="Send right away", variable=self.v_now, command=self._now_mode)
        self.c_now.pack(anchor="w")
        Tooltip(self.c_now, "The Send button on a line whispers that buyer straight away, in Warframe, and comes back here. Unticked, it's "
                            f"Add: it puts them on your list and {key} in game sends it")
        box = section("READING CHAT")
        b = ttk.Button(box, text="Pick area…", command=app.pick_watch_area)
        b.pack(side="left")
        Tooltip(b, "Pick the part of the screen to read again (remembered)")
        app._tick(box, self.v_beep, "Beep", self._apply_options, "A sound when someone new wants something you have"
                  ).pack_configure(padx=(14, 0))
        self.c_top = app._tick(box, self.v_top, "Always on top", self._pin, "Keep this window in front of the game")      # (_show_opts)
        self.shape, self.opts_open = None, False
        self._lay_out(0)
        main.bind("<Configure>", lambda e: self._lay_out(e.width, e.height))
        tree = self.buy_tree = app._tree(tree_box, BUY_COLS, groups=True, copyable=False)
        tree.configure(height=14, style="Buy.Treeview")
        tree._most, tree._give_way = BUY_MOST, ("time",)
        for cid in ("copy", "scam"):
            tree.column(cid, anchor="center")            # (so the button covers the price under it)
            tree.heading(cid, anchor="center")
        self._list_heads()
        tree.bind("<<TreeviewSelect>>", lambda e: self._pick_buyer())
        self.card_opened = set()                         # the lines that a click opened: closed again with their message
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
            self.buy_tree.configure(style="BuyTall.Treeview" if shape == "tall" else "Buy.Treeview")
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
        The message of a line above it stays until the mouse is off the list for a bit: closing it would pull the line you
        clicked away from under the mouse, and a double click would land on the next buyer."""
        tree, line, card = self.buy_tree, self._picked_row(), self.cards[-1]
        if card["line"] and card["line"] != line:
            if line and tree.exists(card["line"]) and self._above(card["line"], line):
                self.cards.append(self._new_card())
                new = self.cards[-1]
                for k in ("text", "whisper"):            # (the last one is the one that changes: _show_buyer)
                    new[k].config(text=card[k].cget("text"))
                    card[k].config(text=card["said"][k])
                card, self.lbl_buyer, self.lbl_whisper = new, new["text"], new["whisper"]
            else:
                self._close_card(card)
        if len(self.cards) > 1 and time.monotonic() - self.mouse_at >= BUY_MOUSE_SECS:
            for old in self.cards[:-1]:
                self._close_card(old)
                old["box"].destroy()
            self.cards = [card]
        for old in self.cards[:-1]:                      # (gone, or its rows went when the things in the line changed)
            old["rows"] = [i for i in old["rows"] if tree.exists(i)]
        if not line:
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
            if not tree.item(root, "open"):
                self.card_opened.add(root)
                tree.item(root, open=True)
            self.app.after(BUY_SEE_MS, lambda: self._see_card(rows[-1]))
        self._grey_soon()

    def _above(self, a, b):
        """Is row a higher up in the list than row b?"""
        tree = self.buy_tree
        place = lambda i: (tree.index(i.partition("/")[0]), tree.index(i) + 1 if "/" in i else 0)
        return place(a) < place(b)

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
        """Over the list, or something on top of it (buttons, prices)?"""
        if str(e.widget).startswith(str(self.buy_tree)):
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
            return "Being sent. Click to stop it, if it isn't out yet"
        if not there:
            return f"Put them on your {send} list. When it's their turn, {send} in game sends:\n{line}"
        return f"On your {send} list with this number. Click to take them off"

    def _row_pressed(self, iid):
        self.row_down = self.buy_rows.get(iid)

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

    @property
    def mode(self):
        return next((k for k, v in WATCH_MODES.items() if v == self.v_mode.get()), "trade")

    @property
    def chat(self):
        return self.mode == "chat"

    @property
    def buyers(self):
        return self.mode == "buyers"

    @property
    def paused(self):
        """Chat is on another tab than Trade, so it isn't read (core._other_tab)."""
        return self.mode != "trade" and getattr(self.reader, "tab", "") == "other"

    def _show_mode(self):
        """Only the options this mode has. Chat: list always on, no labels (chat lines are too close for them), a
        Clear button, a taller list.
        Buyers: the same with its own list."""
        chat = self.chat or self.buyers
        self._show_opts()
        self.b_opts.pack_forget()
        if chat:
            self.b_clear.pack(side="right", padx=(0, 6 * self.own), before=self.lbl)      # (so a long line there is cut off, not the button)
            if self.buyers:
                self.b_opts.pack(side="right", padx=(0, 6), before=self.lbl)
        else:
            self.b_clear.pack_forget()
        self.tree.configure(height=14 if chat else 6)
        if self.buyers:
            self.buy_table.pack(fill="both", expand=True, pady=(6, 0))
        else:
            self.buy_table.pack_forget()
        self._fit_window()
        if self.chat or (self.v_list.get() and not self.buyers):
            self.table.pack(fill="both", expand=True, pady=(6, 0))
        else:
            self.table.pack_forget()

    def _show_opts(self):
        look, area, tags, listed, top, shot = self.opt_boxes
        if self.buyers:                                  # (the others are under Options)
            self.opts.show([look, self.kinds_box] + [shot] * self.hidden)
            self.c_top.pack_forget()
            if self.own:
                self.c_top.pack(side="left", padx=(14, 0))
        else:
            self.opts.show([look, area] + ([] if self.chat else [tags, listed]) + [top] * self.own + [shot] * self.hidden)

    def _keep_size(self):
        """Buyers: remember how big you made the window."""
        size = str(self.geometry() or "").partition("+")[0]
        if self.sized and re.fullmatch(r"\d{3,}x\d{3,}", size):
            self.app.cfg["watch_buyers_size"] = size

    def _switch_mode(self):
        if self.app.cfg.get("watch_mode", "trade") == self.mode:
            return                                     # picked the mode it was already in
        self.app.cfg["watch_mode"] = self.mode
        self.app.save_cfg()
        self.lines, self.found, self.relics, self.memory = None, [], [], []
        self.price_key, self.by_name, self.asked, self.buy_asked = None, {}, set(), set()
        self.fetch_stop.set()
        self.chat_stop.set()
        with self.chat_lock:
            self.chat_stop, self.chat_pending, self.chat_worker = threading.Event(), [], None
        self._clear_chat()
        if self.v_whisper.get():
            self.v_whisper.set(False)
            core.save_whispers(None)
        self._show_mode()
        self._show_in_shots()
        self.app._sync_for_buyers()
        if not self.app.cfg.get(self.app.watch_area_key()):
            self.app.pick_watch_area()                 # first time in this mode: where to look

    def _clear_chat(self):
        self.seen, self.buys, self.buy_list, self.sel_buy, self.sel_want = {}, [], [], None, None
        if self.chat:
            self.found = []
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
        area = self.app.cfg.get(self.app.watch_area_key())
        over = bool(area and core.overlap(screen_box(self._window()), area))
        self.lbl_shot.config(text=f"Not in screenshots while it's over the {'trade' if self.mode == 'trade' else 'chat'}"
                             if over else "")
        if over != self.hidden:
            self.hidden = over
            exclude_from_capture(self._window(), over)
            self._show_opts()

    def _apply_options(self):
        self.app.cfg["watch_tags"], self.app.cfg["watch_list"] = bool(self.v_tags.get()), bool(self.v_list.get())
        self.app.cfg["watch_beep"] = bool(self.v_beep.get())
        self.app.save_cfg()
        self._show_mode()
        self._draw()

    def _loop(self):
        wait, idle = 0, 0
        while not self.stop_evt.wait(wait):
            wait = WATCH_SECS
            mode = self.app.cfg.get("watch_mode", "trade")         # cfg, not the Tk variable: another thread
            area = self.app.cfg.get(self.app.watch_area_key())
            if not area:
                continue
            t0, skip, hidden = time.monotonic(), self.reader.skip, self.hidden
            try:
                d = self.app._data
                if d and mode == "buyers":
                    self._set_learner(d)
                if d and mode == "buyers":
                    got = core.read_buyers(self.reader, area, self._book(d))
                elif d:    # combine passes, re-read unread slots, remember slots (core.read_trade)
                    got = core.read_trade(self.reader, area, d["contents"], self.memory, limit=None,
                                          chat=mode == "chat")
                else:
                    got = (self.reader.read(*area), None)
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
            if self.reader.skip != skip or self.hidden != hidden:  # a label or this window moved meanwhile: it may have read that
                continue
            idle = idle + 1 if got[1] == [] and mode == "trade" else 0   # nothing in the area: look less often (not chat)
            wait, took = WATCH_IDLE_SECS if idle >= WATCH_IDLE_AFTER else WATCH_SECS, time.monotonic() - t0
            if mode == "buyers":              # a look a second; when looks are slow, rest as long: the game needs the CPU too
                wait = max(WATCH_SECS - took, took, 0.1)
            self.app.q.put(("watch_read", got + (mode,), took, self))
            learner = getattr(self.reader, "learner", None)
            if learner and mode == "buyers":
                try:
                    learner.work(self.reader)
                except Exception:  # noqa: BLE001 - reading goes on with the letters it has
                    if not self.stop_evt.is_set():
                        logger.exception("chat letters: not learned")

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
        """got: (lines, found) from core.read_trade, found None while the relic list isn't loaded.
        secs: how long the read took."""
        if isinstance(got, tuple) and len(got) > 2 and got[2] != self.mode:
            return                                 # read in the other mode, just before a switch
        lines, found = got[:2] if isinstance(got, tuple) else (got, None)
        texts = [x if isinstance(x, str) else x.get("text", "") for x in lines
                 if isinstance(x, str) or not x.get("pass")]                # the first pass; the rest repeat it
        seen = "  ·  ".join(t for t in texts if t.strip())
        if self.buyers and texts:                  # one line, so the window doesn't change size every second
            seen = f"{len(texts)} lines, the last one: {texts[-1][:55]}{'…' if len(texts[-1]) > 55 else ''}"
        took = f" in {secs:.1f}s" if secs is not None else ""
        self.blind = 0 if texts else self.blind + 1
        self.lbl_seen.config(text="Paused: chat is on another tab. It goes on by itself on the Trade tab."
                             if self.paused else f"Read{took}: {seen[:300]}" if seen else "No chat in the area: it's closed, on another "
                             "tab, or something is in front of it, like Reliquary's main window." if self.buyers else
                             f"Read{took}: (nothing - is the {'chat' if self.mode != 'trade' else 'trade window'} "
                             "inside the area?)")
        if (lines, found) == self.lines and not self.buyers:     # (buyers: lines that left chat run out)
            return
        self.lines = (lines, found)
        d = self.app._data
        if not d:                                  # item list + drop tables not loaded yet
            self.lbl.config(text="Loading the relic list…")
            self.app.preload_in_background()       # one at a time, however many reads come in meanwhile
            self.lines = None                      # look again once it's there
            return
        if self.buyers:
            if found is None:                      # read before the item list was there
                self.lines = None
            else:
                self._add_buyers(found, bool(texts))
            return
        if found is None:
            found = core.trade_relics_on_screen(lines, d["contents"], None)
        if self.chat:
            self._add_chat(found, texts)
            return
        self.found = found
        relics = [(f["relic"], f["ref"]) for f in found]
        if relics != self.relics:
            self.relics = relics
            # what was read and what it became, so a wrong match can be traced (Open log)
            logger.info("trade watch read %r -> %s", texts,
                        ", ".join(f"{r or unread_name(f)} {ref or ''}".strip() for f, (r, ref) in zip(found, relics))
                        or "no relics")
            if any(f.get("maybe") for f in found):     # I or L, O or G: what every pass saw, not just the first
                logger.info("trade watch, letter unsettled (I or L, O or G) - all passes: %r",
                            [x.get("text", "") for x in lines if not isinstance(x, str)])
            key = tuple(sorted({r for r, _ in relics if r}))
            if key != self.price_key:              # the same relics read in another order: keep pricing them
                self.price_key = key
                self._price()
        self._draw()                               # labels follow the names if the window moved

    def _add_chat(self, found, texts=()):
        """Chat: add what was read to the list (each relic + refinement once) and price only the new names.
        The list is only redrawn when something new comes in, so it can be scrolled while chat runs."""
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
                self.seen[key] = {"relic": f["relic"], "ref": f["ref"], "tier": f["tier"], "box": f.get("box")}
        while len(self.seen) > WATCH_CHAT_KEEP:
            self.seen.pop(next(iter(self.seen)))
        self.found = list(self.seen.values())
        if not added:
            return
        # what was read and what it became, so a wrong match can be traced (Open log)
        logger.info("trade watch (chat) read %r -> new: %s", list(texts),
                    ", ".join(f"{r} {ref or ''}".strip() for r, ref in added))
        new = sorted({r for r, _ in added} - self.asked)
        if new:
            self.asked |= set(new)
            self._price(new)
        self._draw()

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
        for b, w in posts:                                 # (once all of a message is in: _low_offer looks at the whole line)
            if self._low_offer(b) == "wait":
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
        slugs = {w["slug"] for b in self.buys for w in b["wants"].values() if w["slug"] and w["have"]} - self.buy_asked
        if slugs:
            self.buy_asked |= slugs
            self._price_buys(slugs)
        self._draw()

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

    def _price_buys(self, slugs):
        """Buyers: prices for new items, saved ones first; waits its turn in the chat pricing thread."""
        with self.chat_lock:
            self.chat_pending += sorted(slugs)
            if self.chat_worker and self.chat_worker.is_alive():
                return
            stop = self.chat_stop
        d = self.app._data

        def send(slugs, cache):
            self.app.q.put(("watch_prices", {s: (core.item_price(cache.get(s)), core.item_price(cache.get(s), "max"))
                                             for s in slugs}, self))

        def work():
            while not stop.is_set():
                with self.chat_lock:
                    batch, self.chat_pending = self.chat_pending, []
                    if not batch:
                        self.chat_worker = None
                        return
                try:
                    cache = core.load_cache(d["platform"])
                    send(batch, cache)
                    todo = core.items_to_price([{"slug": s} for s in batch], cache, d["catalogue"])
                    if todo:
                        try:
                            core.fetch_prices(todo, d["platform"], cache, stop=stop, by="steady", split=True)
                        finally:
                            send(batch, cache)           # (offline: whatever was saved, not '…' for good)
                except core.Stopped:
                    return
                except Exception:  # noqa: BLE001
                    logger.exception("trade watch pricing failed")
        with self.chat_lock:
            self.chat_worker = threading.Thread(target=work, daemon=True)
            self.chat_worker.start()

    def show_prices(self, prices):
        self.buy_prices.update(prices)
        if self.buyers:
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
        if self._rank_meant(b) != b.get("rank"):         # (yours is partly ranked: no price is known for that)
            return (None, "") if top is None or self._rank_meant(b) != "max" else (top, f"{plat(top)} max")
        if b.get("rank") is not None:                    # 'R5 175p': that rank's price (between 0 and max: unknown)
            most = (self.book.items.get(b["slug"]) or {}).get("maxRank") if self.book else None
            at = top if b["rank"] == "max" or b["rank"] == most else price if b["rank"] == 0 else None
            return at, "" if at is None else plat(at)
        _, row = (self.book.have.get(b["slug"]) if self.book else None) or (0, {})
        if top is not None and row.get("max_rank") and any(rk >= row["max_rank"] for rk in core.free_copies(row)):    # a maxed copy you don't use
            return price if price is not None else top, \
                f"{plat(price)} / {plat(top)} max" if price is not None else f"{plat(top)} max"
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
        if self.book and self.book.rank_left(w["slug"]) == "max":
            return top, top                              # yours is maxed, so that's what it has to bring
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
        """The rank they ask for. If they don't say: 'max' when they offer far more than one at R0 costs, else the rank yours is
        if you have none at R0 (core.BuyerBook.rank_left), so it isn't sold at the R0 price."""
        price, top = self.buy_prices.get(w["slug"]) or (None, None)
        if w.get("rank") is None and price and top and (w["offer"] or 0) > max(2 * price, 0.3 * top):
            return "max"
        return self.book.rank_left(w["slug"]) if w.get("rank") is None and self.book else w.get("rank")

    def _to_say(self, wants, high=()):
        """[(a want, your price)] for a whisper. If they named no rank and yours isn't R0, it says so ("sells"). high: the keys
        of the ones at the Scam price."""
        for w in wants:
            left = self.book.rank_left(w["slug"]) if self.book and w["kind"] == "item" and w.get("rank") is None else None
            w["sells"] = left if left == self._rank_meant(w) else None
            w["can"] = self._can_sell(w)
        return [(w, self._my_price(w, w["key"] in high)) for w in wants]

    def _have(self, w):
        """(can you sell them one, what the Have column shows)."""
        if not self.book or w["slug"] not in self.book.have or w["group"] not in ("mods", "arcanes"):
            return bool(w["have"]), w["have"]
        rank = self._rank_meant(w)
        ready, made, _of = self.book.copies(w["slug"], rank)
        if not ready and not made:                       # (only a guess that they mean a maxed one: still in the list)
            return False, "none maxed"
        return True, self.book.copies_text(w["slug"], rank) if ready else f"{made} (rank up)"

    def _can_sell(self, w):
        """How many of it you have for them, at the rank they want. They name no rank: R0 ones, if you have any."""
        if not self.book or w["slug"] not in self.book.have or w["group"] not in ("mods", "arcanes"):
            return w["have"]
        rank = self._rank_meant(w)
        return rank is None and self.book.free_ranks(w["slug"]).get(0) or sum(self.book.copies(w["slug"], rank)[:2])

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
        if self.buyers:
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
        self.lbl_green.config(text=f"Green Worth: {threshold:g}p+, no price named")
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
            else "Watching chat - nobody wants something you have right now"
        low = sum(self._low_offer(b) == "low" for b in self.buys)
        text += f"  ·  {low} lowball{'s' if low != 1 else ''} hidden" if low else ""
        if not self.app.cfg.get("aleca_dat"):            # without it only relics and rivens can match
            text += "  ·  relics and rivens only: tick Read AlecaFrame's saved inventory in Settings"
        cant = "Paused: chat is on another tab" if self.paused else "Can't see trade chat" if self.blind >= 3 else ""
        self.lbl.config(text=(f"{cant}  ·  {text}" if n else cant) if cant else text)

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
        return ("People in trade chat who want something you have show up here.\n\n"
                "Click a line to read what they wrote.\n" +
                ("Send whispers them for you: Warframe comes to the front for it, then this window again.\n" if self.v_now.get() else
                 f"Add puts them on your {key} list. Each press of {key} in game whispers the next one.\n") +
                "Copy gives you the whisper to paste in the game's chat.")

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
        return tall - 1 if tall > 4 else 14              # (less the titles; not on screen yet: what it asks for)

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
                why = have if not can else "ask about those by themselves" if w["kind"] == "any" else "the message is full"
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
            text += f"\n{have[0]['name']}: you have {'another one' if used == 1 else f'{used} more'} in a build. Not counted here"
        ranks = self._offer_ranks(b, have)
        for w in have[:3]:
            together = w["key"] in ranks and ranks[w["key"]][2]
            if together:                                     # (one line for all of them)
                rank, (offer, _low, high), _n = ranks[w["key"]]
                line = f"\n{rank} offer even if the {offer}p is for all {together} together: {plat(offer - high)} over Worth"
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
                text += f"\n{w['name']}: it isn't clear what the {w['offer']}p is for, each one or everything together"
            note = self.book.rank_note(w["slug"], self._rank_meant(w)) if self.book and w["slug"] in self.book.have else ""
            left = self.book.rank_left(w["slug"]) if self.book and w.get("rank") is None else None
            if not note and left and left == self._rank_meant(w):
                note = "they name no rank and yours is maxed, so it's the price of a maxed one" if left == "max" else \
                    f"they name no rank and yours is R{left}. There's no price for that rank, so your whisper names the rank and no price"
            if note:
                text += f"\n{w['name']}: {note}"
        self.lbl_buyer.config(text=text)
        left = "" if self.sel_want else self._left_out(b)
        self.lbl_whisper.config(text=("Your whisper:  " + self._whisper_for(b, mine) + (f"\n{left}" if left else "")) if mine else
                                "Nothing here you have")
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
        if self.buyers:
            self._draw()                                 # (the Scam buttons show their price)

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
            self._note("Not sent: can't see chat. On your list")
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
                ago = "skipped: none left" + (" at that rank" if any(w["slug"] in self.book.have for w in wants) else "")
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
        if names or not self.v_now.get():                # (sending right away nobody needs it)
            self.lbl_list.pack(fill="x", side="bottom", pady=(4, 0), before=self.buy_main)
        else:
            self.lbl_list.pack_forget()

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

    def _price(self, chat_names=None):
        """Price the relics now on screen: saved prices at once, stale ones refreshed live (like Relics > All)."""
        if chat_names:                                # chat: add to what's priced, don't cancel the others
            self._price_chat(chat_names)
            return
        else:
            self.fetch_stop.set()
            self.fetch_stop = stop = threading.Event()
            names = list(self.price_key or ())
            if not names:
                self.show_rows([])
                return
            key = self.price_key
        d, c = self.app._data, self.app.cfg

        def work():
            try:
                core.lookup_relics(names, d["contents"], d["catalogue"], d["platform"], c["by"],
                                   max(c["reuse_min"], c["lookup_hours"] * 60), owned=core.current_inventory()[0],
                                   on_update=lambda rows, done, total: self.app.q.put(("watch_rows", key, rows, self)),
                                   stop=stop)
            except core.Stopped:
                pass
            except Exception:  # noqa: BLE001
                logger.exception("trade watch pricing failed")
        threading.Thread(target=work, daemon=True).start()

    def _price_chat(self, names):
        """Chat: new names wait their turn for one pricing thread, so two lookups never save prices at once."""
        with self.chat_lock:
            self.chat_pending += [n for n in names if n not in self.chat_pending]
            if self.chat_worker and self.chat_worker.is_alive():
                return
            stop = self.chat_stop
        d, c = self.app._data, self.app.cfg

        def work():
            while not stop.is_set():
                with self.chat_lock:
                    batch, self.chat_pending = self.chat_pending, []
                    if not batch:
                        self.chat_worker = None
                        return
                try:
                    core.lookup_relics(batch, d["contents"], d["catalogue"], d["platform"], c["by"],
                                       max(c["reuse_min"], c["lookup_hours"] * 60), owned=core.current_inventory()[0],
                                       on_update=lambda rows, done, total: self.app.q.put(("watch_rows", ("chat",), rows, self)),
                                       stop=stop)
                except core.Stopped:
                    return
                except Exception:  # noqa: BLE001
                    logger.exception("trade watch pricing failed")
        with self.chat_lock:
            self.chat_worker = threading.Thread(target=work, daemon=True)
            self.chat_worker.start()

    def show_rows(self, rows, key=None):
        if key == ("chat",):                        # chat: prices for some of the list, added to the rest
            if self.chat:
                self.by_name.update({r["relic"]: r for r in rows})
                self._draw()
            return
        if key is not None and key != self.price_key:
            return                                  # prices for relics no longer in the trade
        self.by_name = {r["relic"]: r for r in rows}
        self._draw()

    def _draw(self):
        """The list (if shown) and a label under each relic on screen (if on)."""
        if self.buyers:
            self.hide_tags()
            self._draw_buyers()
            return
        threshold = self.app.cfg.get("threshold") or 0
        hit = lambda r: bool(r and r["known"] and r["price"] is not None and r["price"] >= threshold)
        shown = self.found
        if self.chat:                               # best first; not priced yet at the end
            def best(f):
                r = self.by_name.get(f["relic"])
                return (-(r["price"] if r and r["known"] and r["price"] is not None else -1),
                        f["relic"], f["ref"] or "")
            shown = sorted(shown, key=best)
        rows = []                                   # (relic, tags, values, outlook hover)
        for f in shown:
            relic, ref = f["relic"], f["ref"]
            r = self.by_name.get(relic)
            name = relic or unread_name(f)
            name = f"{name} {REF_SHORT[ref]}" if ref else name
            if not r or not r["known"]:
                rows.append((relic, (), (name, "…", "", "", "", "", ""), ""))
                continue
            ev = (r.get("ev_by") or {}).get(ref) if ref else r["ev_intact"]
            rows.append((relic, ("hit",) if hit(r) else (), (
                name, r["best"] or "-",
                star(r["price"], r["thin"]) + (f" ({age_short(r.get('age_min'))})" if age_short(r.get("age_min")) else ""),
                star(ev, r["ev_thin"]),
                (r.get("outlook") or ("",))[0],
                core.pay_text(core.max_pay(r["price"], r["ev_intact"], r["ev_radiant"])), r["qty"] or ""),
                self.app._relic_why(r)))
        if rows != getattr(self, "_list_rows", None):   # unchanged: leave it be (sort, scroll, selection)
            self._list_rows = rows
            top = (self.tree.yview() or (0,))[0]    # where the list was scrolled to, kept across the redraw
            self.tree.delete(*self.tree.get_children())
            self.tree._why, self._row_relic = {}, {}
            for i, (relic, tags, values, why) in enumerate(rows):
                self.tree.insert("", "end", iid=f"w{i}", tags=tags, values=values)
                self.tree._why[f"w{i}"], self._row_relic[f"w{i}"] = why, relic
            self.app._reapply_sort(self.tree)       # the column the user sorted by, if any
            again = next((i for i, rl in self._row_relic.items() if rl and rl == self.sel_relic), None)
            if again:
                self.tree.selection_set(again)
            if top:
                self.tree.yview_moveto(top)
            self._fill_parts()
        self.lbl.config(text=self._total_text(hit))
        placed = [f for f in self.found if f.get("box")] if self.v_tags.get() and not self.chat else []
        while len(self.tags) < len(placed):
            self.tags.append(RelicTag(self.app))
        for tag, f in zip(self.tags, placed):
            nx, ny, nw, nh = f.get("name_box") or f["box"]
            cx = nx + nw / 2
            # as wide as the gap to the next name on the same row allows (slots side by side), else roomy
            gaps = [abs((o.get("name_box") or o["box"])[0] + (o.get("name_box") or o["box"])[2] / 2 - cx)
                    for o in placed if o is not f and abs(o["box"][1] - f["box"][1]) < nh]
            x, y = to_tk_point(cx, ny + nh + 2, self)           # centred just under the name
            # the gap is in screen pixels, the card's width in Tk's (smaller with display scaling on)
            scale = (to_tk_point(cx + 100, ny + nh + 2, self)[0] - x) / 100 or 1
            max_w = int(min(gaps) * scale - 8) if gaps else 320
            r = self.by_name.get(f["relic"]) if f["relic"] else None
            parts = tag_parts(r, f["ref"]) if f["relic"] else \
                {"price": None, "part": f"{unread_name(f)} · reading", "details": [], "outlook": None}
            tag.show(x, y, parts, hit(r), max(120, max_w))
        for tag in self.tags[len(placed):]:
            tag.hide()
        self._note_labels()

    def _pick_row(self):
        sel = self.tree.selection()
        relic = self._row_relic.get(sel[0]) if sel else None
        if relic and relic != self.sel_relic:
            self.sel_relic = relic
            self._fill_parts()

    def _fill_parts(self):
        """The parts pane: everything in the clicked relic, with prices (like Relics')."""
        self.parts.delete(*self.parts.get_children())
        r = self.by_name.get(self.sel_relic) if self.sel_relic else None
        if not r or not r["known"] or not r["parts"]:
            self.lbl_parts.config(text=f"Inside {self.sel_relic}  (checking…)" if self.sel_relic else
                                  "Click a relic to see everything in it")
            return
        self.lbl_parts.config(text=f"Inside {r['relic']}  (double-click a part to open it on warframe.market)")
        self.app._render_parts(self.parts, r)

    def _open_part(self, _e):
        sel, r = self.parts.selection(), self.by_name.get(self.sel_relic)
        if sel and r:
            part = r["parts"][int(sel[0][1:])]
            if part.get("slug"):
                webbrowser.open(f"https://warframe.market/items/{part['slug']}")

    def _total_text(self, hit):
        """The top line: '6 relics  ·  pay up to 28p total  ·  2 over your min'."""
        n = len(self.found)
        if self.chat:
            if not n:
                return "Watching chat - no relics seen yet"
            over = sum(hit(self.by_name.get(f["relic"])) for f in self.found)
            left = sum(not (self.by_name.get(f["relic"]) or {}).get("known") for f in self.found)
            bits = [f"{n} relic{'s' if n != 1 else ''} seen in chat", f"{over} over your min"]
            return "  ·  ".join(bits + ([f"{left} checking"] if left else []))
        if not n:
            return "Watching - no relics in the area yet"
        pay, over, priced, unread = 0, 0, 0, 0
        for f in self.found:
            r = self.by_name.get(f["relic"]) if f["relic"] else None
            if not f["relic"]:
                unread += 1
            elif r and r["known"] and r["price"] is not None:
                priced += 1
                over += hit(r)
                pay += core.max_pay(r["price"], r["ev_intact"], r["ev_radiant"]) or 0
        bits = [f"{n} relic{'s' if n != 1 else ''}"]
        if priced:
            bits += [f"pay up to {int(pay)}p total", f"{over} over your min"]   # whole plat, like pay_text
        if unread:
            bits.append(f"{unread} not read")
        if n - priced - unread:
            bits.append(f"{n - priced - unread} checking")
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
                         f"{val}\n\nDetails were saved to Reliquary.log (bottom right: 'Open log').")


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
