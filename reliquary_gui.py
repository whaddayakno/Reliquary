#!/usr/bin/env python3
"""
Reliquary - GUI.  Keep reliquary_core.py in the same folder.

  Double-click Reliquary.pyw  (or build an .exe with build_exe.bat)

Tabs:
  Prime Parts  - every prime part worth at least your minimum, and which relics drop it
  My Relics    - your relics (typed in or pulled from AlecaFrame) that contain a part worth the minimum
  Relic Lookup - any relic by code (e.g. "c6"): best part, average plat per crack, every part's price
"""
import csv
import logging
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox, ttk

import reliquary_core as core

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
                autopost_keys={}, aleca_dat=False)
DAT_CHECK_MS = 60_000     # how often AlecaFrame's lastData.dat is looked at (only its time; read when it changed)

# The tabs, in order (History lives in a window opened from My Relics)
TAB_PARTS, TAB_MINE, TAB_LOOKUP, TAB_STATS, TAB_TRADES, TAB_CHAT, TAB_RUNS = range(7)
# The big button at the top does each tab's main job; 🔍 = search / price check, ⟳ = load from AlecaFrame
SEARCH_LABELS = ["🔍 Find parts", "🔍 Check my relics", "🔍 Look up",
                 "⟳ Refresh from AlecaFrame", "⟳ Refresh from AlecaFrame", "🔍 Check prices", "🔍 Check runs"]
# One-line "what do I do here" for each tab, shown under the toolbar
TAB_TIPS = [
    "①  Type the lowest price you care about     ②  Press Enter or  🔍 Find parts  (the first search takes a "
    "few minutes)     ③  Click a part to see which relics drop it - double-click opens warframe.market",
    "①  Load your relics:  ⟳ Get from AlecaFrame  (one-time setup in ⚙ Settings)  or  Open file…     "
    "②  Press  🔍 Check my relics  to price them     ③  Tick  Show what's inside  to see every part of the relic you click",
    "①  Type relic names (A1, Axi C6, V9) or a part / frame name (chroma) - it searches as you type     "
    "②  Click a relic to see every part, chance and price     ↻ Refresh prices gets live ones",
    "Your plat, ducats, relics opened and more over time, from AlecaFrame (token in ⚙ Settings).     "
    "Pick what to show and the time range - hover the graph to read values",
    "Every trade AlecaFrame recorded, with a Bad → Great rating for relic buys.     "
    "Press  Check prices for these trades  to fill in values  -  click a trade to see inside its relics",
    "①  Pick what to list and a minimum price     ②  Press  🔍 Check prices     "
    "③  Press  Copy next  and paste in game with Ctrl+V",
    "①  Paste hosts' messages (one per line), or a list of Primes like  Vaub, Limbo, Nek & Boar     "
    "②  See which runs / relics you have - with best parts or ducats     (uses My Relics: load it first)",
]
TAB_TIPS = [re.sub(r"\s{3,}", "   ·   ", re.sub(r"[①②③④]\s*", "", t)).strip() for t in TAB_TIPS]
AUTOPOST_HELP = """Auto-post types your messages into Warframe's chat with AutoHotkey v2 (free, autohotkey.com). Change the keys in ⚙ Settings.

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
# Trade Chat's big button and tip depend on what you're listing
CHAT_LOAD_RIVENS = "⟳ Load my rivens"
CHAT_LOAD_LISTINGS = "⟳ Load my listings"
CHAT_TIP_LISTINGS = ("①  Put your warframe.market name in ⚙ Settings (once)     ②  Press  ⟳ Load my listings     "
                     "③  Pick what to show, then  Copy next  or  ⚡ Auto-post…")
CHAT_TIP_RIVENS = ("①  Put your warframe.market name in ⚙ Settings (once)     ②  Press  ⟳ Load my rivens     "
                   "③  Press  Copy next  or  ⚡ Auto-post…")
CHAT_TIP_CUSTOM = ("Type your own messages in the box, one per line - they're sent exactly as written.     "
                   "Then  Copy next  or  ⚡ Auto-post…")
QUICK_START = """Reliquary shows which Warframe prime parts and relics are worth plat, using what they've actually been selling for on warframe.market.

THE BASICS
•  Each tab does one job. The blue button at the top (🔍 / ⟳) runs it - its name changes with the tab.
•  The line under the toolbar tells you what to do on the tab you're on (× hides it).
•  The  ⓘ  icons explain things in detail - hover over them, or click to keep the text open.

WHERE TO START
1.  Prime Parts - type a minimum price (e.g. 30) next to "Worth at least" and press 🔍 Find parts.
     The first search checks every prime part and takes a few minutes; after that it's quick.
2.  My Relics - load the relics you own to see which ones are worth cracking or selling.
     With AlecaFrame: paste your public token in ⚙ Settings once, then press ⟳ Get from AlecaFrame.
     Without it: Open file… loads a list like "Axi A1 x3", one relic per line.
3.  Relic Lookup - thinking of buying a relic? Type it (e.g. Axi A1) to see what it's worth.
4.  Trade Chat - make "WTB …" lists of relics, sets or parts to paste into trade chat.
5.  Relic Runs - paste hosts' messages from recruiting chat to see which runs you have relics for.
6.  Trade watch (top bar) - prices the relics someone puts in a trade with you, read off your screen.

Stats and Trades use AlecaFrame too: your plat over time and how good your relic buys were.
On My Relics, History… shows what changed in your relics each time they updated.

You can open this again any time with the ❓ Quick start button (top right)."""
LOOKUP_DELAY_MS = 700  # Relic Lookup searches this long after you stop typing
DATA_MAX_AGE = 3600  # keep the item list + drop tables in memory this long (seconds)

PART_COLS = [  # (id, heading, width, anchor, numeric)
    ("name", "Part", 250, "w", False),
    ("steady", "Price", 52, "center", True),
    ("vs", "× min", 52, "center", True),           # price ÷ your minimum: 2× and up is bold
    ("trend", "Trend", 58, "center", True),        # 2 weeks
    ("outlook", "Outlook", 118, "w", False),       # core.outlook: Resurgence, new price level, high / falling
    ("sold", "Sold/wk", 62, "center", True),
    ("owned", "Owned", 56, "center", True),        # relics you own that drop it
    ("have", "Have", 48, "center", True),          # copies of the part itself (AlecaFrame's lastData.dat)
    ("ducats", "Ducats", 54, "center", True),
    ("vaulted", "Vaulted", 58, "center", False),
    ("age", "Checked", 72, "center", True),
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
                "beat 'it stays about where it is'. Needs the Steady price (⚙ Settings).")
PART_HELP = ("Price = Steady price: what it has been selling for lately (7-day average of completed sales)\n"
             "Trend = that average now vs two weeks ago (+12% = rising, -8% = falling)\n"
             f"{OUTLOOK_HELP}\n\n"
             "Sold / week = completed sales on warframe.market in the last 7 days - how popular it is\n"
             "Relics owned = how many relics you own (My Relics) that can drop this part\n"
             "Vaulted = Yes if none of the relics with this part still drop, No if at least one does, "
             "Resurgence if Varzia sells one of them right now\n"
             "Checked = how long ago its price was fetched\n"
             f"{core.THIN_NOTE}.\n\n"
             "× min = the price compared with your minimum (2.0× = twice it). Parts worth 2× or more are "
             "bold.\n\n"
             "Click a column title to sort. Double-click a part to open it on warframe.market.")
RELIC_COLS = [
    ("relic", "Relic", 80, "center", False),
    ("rarity", "Rarity", 72, "center", False),
    ("intact", "Int", 50, "center", True),      # drop chance
    ("radiant", "Rad", 50, "center", True),
    ("status", "Vaulted", 62, "center", False),
]
MINE_COLS = [  # the inventory: every relic you own
    ("relic", "Relic", 85, "center", False),
    ("match", "Matches", 190, "w", False),      # parts matching a part / frame search; hidden otherwise
    ("qty", "Owned", 60, "center", True),
    ("int", "Int", 45, "center", True),
    ("exc", "Exc", 45, "center", True),
    ("fla", "Flaw", 45, "center", True),
    ("rad", "Rad", 45, "center", True),
    ("best", "Most valuable part", 230, "w", False),
    ("price", "Price", 54, "center", True),
    ("outlook", "Outlook", 118, "w", False),       # the most valuable part's
    ("rarity", "Rarity", 72, "center", False),
    ("ev", "Avg/crack", 70, "center", True),
    ("ev_rad", "Avg Rad", 64, "center", True),
    ("status", "Vaulted", 62, "center", False),
]
TRADE_COLS = [
    ("when", "When", 135, "center", False),     # 2026-12-01 19:02 - sorts as text
    ("with", "With", 120, "w", False),
    ("gave", "You gave", 170, "w", False),
    ("got", "You got", 210, "w", False),
    ("plat", "Plat", 55, "center", True),
    ("each", "Paid/relic", 72, "center", True),
    ("best", "Best part", 72, "center", True),
    ("ev", "Avg/crack", 72, "center", True),
    ("ev_rad", "Avg/crack Rad", 92, "center", True),
    ("deal", "Deal", 62, "center", False),
]
TRADE_SHOW = ["Relic trades", "All trades"]
CHAT_ITEM_COLS = [
    ("name", "Item", 230, "w", False),
    ("type", "Type", 130, "center", False),
    ("best", "Best part", 260, "w", False),
    ("price", "Price", 60, "center", True),
    ("pay", "Pay up to", 70, "center", True),
    ("sellers", "Sellers", 65, "center", True),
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
    ("own", "You own", 65, "center", True),
    ("best", "Most valuable part", 240, "w", False),
    ("price", "Price", 60, "center", True),
    ("outlook", "Outlook", 118, "w", False),       # the most valuable part's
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
    ("missions", "Missions", 75, "center", True),
    ("slots", "Slots", 50, "center", False),
    ("have", "You have", 110, "center", False),
    ("what", "What to do", 200, "w", False),
    ("best", "Most valuable part", 200, "w", False),
    ("price", "Price", 54, "center", True),
    ("ev", "Avg/crack", 68, "center", True),
    ("alts", "Also in", 120, "center", False),     # other relics with the best part
    ("status", "Vaulted", 62, "center", False),
]
PRIME_LIST_COLS = [  # Relic Runs, when the paste is a list of Primes ("Vaub, Limbo, Nek ... Boar & Vectis")
    ("relic", "Relic", 90, "center", False),
    ("own", "You own", 65, "center", True),
    ("have", "By refinement", 140, "center", False),
    ("name", "Parts from the list  (ducats · Intact chance)", 420, "w", False),
    ("ducats", "Ducats", 60, "center", True),
    ("status", "Vaulted", 65, "center", False),
]
DUCAT_CHOICES = {"65+ ducats": 65, "100 ducats": 100, "Any part": 0}
COMPARE_COLS = [  # My Relics > Compare with a friend: relics you could run together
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
    ("button", "Top bar", 70, "center", False),
    ("path", "File or address", 380, "w", False),
]
RUN_ALT_COLS = [  # other relics with a run's most valuable part
    ("relic", "Relic", 90, "center", False),
    ("own", "You own", 70, "center", True),
    ("have", "By refinement", 140, "center", False),
    ("intact", "Int", 50, "center", True),
    ("radiant", "Rad", 50, "center", True),
    ("status", "Vaulted", 70, "center", False),
]
RUN_RANK = {"ready": 0, "refine": 1, "short": 2, "higher": 3, "none": 4}  # default order: best first
REF_SHORT = {"Intact": "Int", "Exceptional": "Exc", "Flawless": "Flaw", "Radiant": "Rad"}


def short_refs(text):
    """'2 Radiant + refine 18 to Radiant' -> '2 Rad + refine 18 to Rad' (narrow columns)."""
    return re.sub(r"\b(Intact|Exceptional|Flawless|Radiant)\b", lambda m: REF_SHORT[m.group(1)], text)
LOOKUP_PART_COLS = [
    ("name", "Part", 240, "w", False),
    ("rarity", "Rarity", 72, "center", False),
    ("intact", "Int", 50, "center", True),      # drop chance
    ("radiant", "Rad", 50, "center", True),
    ("price", "Price", 54, "center", True),
    ("outlook", "Outlook", 118, "w", False),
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


HIGH_RATIO = 2   # Prime Parts: a part worth this many times your minimum is shown bold


REFINEMENTS = ["Intact", "Exceptional", "Flawless", "Radiant"]
REFINE_FILTERS = ["Any refinement"] + REFINEMENTS

STAT_RANGES = {"Last 7 days": 7, "Last 30 days": 30, "Last 90 days": 90, "All time": None}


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
        return float("-inf")


# ---------------------------------------------------------------- themes

PALETTES = {
    "light": dict(bg="#f3f3f3", panel="#e6e6e6", field="#ffffff", fg="#1b1b1b", muted="#5c5c5c",
                  border="#c4c4c4", hover="#dadada", select="#cde4f7", select_fg="#000000",
                  accent="#2f6fd6", link="#1a5fb4", green="#1a7f37", orange="#b05a00",
                  grey="#8a8a8a", red="#c62828", tip_bg="#ffffe0", band="#eef1f6",
                  accent_hi="#2559b0", flash="#e07b00", tipbar="#e4eefb",
                  tier50="#b26a00", tier40="#7b3fbf", tier30="#1f6fbf", tier20="#2e7d32"),
    "dark": dict(bg="#1e1f22", panel="#2b2d31", field="#26272b", fg="#e3e5e8", muted="#9a9ea6",
                 border="#3b3e44", hover="#35373c", select="#34507a", select_fg="#ffffff",
                 accent="#5b8def", link="#7aa7ff", green="#57c97f", orange="#f0a050",
                 grey="#7d828b", red="#ff6b6b", tip_bg="#3a3c42", band="#303238",
                 accent_hi="#4a7bdb", flash="#e08a1e", tipbar="#25324a",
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
                 rowheight=26, bordercolor=p["field"], lightcolor=p["field"], darkcolor=p["field"], borderwidth=0)
    st.map("Treeview", background=[("selected", p["select"])], foreground=[("selected", p["select_fg"])])
    st.configure("Treeview.Heading", background=p["field"], foreground=p["muted"], relief="flat", padding=(4, 6),
                 lightcolor=p["field"], darkcolor=p["border"], bordercolor=p["field"], font=("", 9, "bold"))
    st.map("Treeview.Heading", background=[("active", p["hover"])])
    st.configure("TNotebook", background=p["bg"], bordercolor=p["border"], lightcolor=p["bg"], darkcolor=p["bg"],
                 tabmargins=(8, 6, 8, 0))
    st.configure("TNotebook.Tab", background=p["bg"], foreground=p["muted"], padding=(16, 7), borderwidth=0,
                 lightcolor=p["bg"], darkcolor=p["bg"], bordercolor=p["bg"])
    st.map("TNotebook.Tab", background=[("selected", p["select"]), ("active", p["hover"])],
           foreground=[("selected", p["select_fg"]), ("active", p["fg"])],
           lightcolor=[("selected", p["select"]), ("active", p["hover"])],
           darkcolor=[("selected", p["select"]), ("active", p["hover"])],
           bordercolor=[("selected", p["select"]), ("active", p["hover"])],
           font=[("selected", ("", 9, "bold"))])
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
    st.configure("Help.TLabel", foreground=p["link"])
    # the main action button: filled with the accent colour so it reads as "the" button
    st.configure("Accent.TButton", background=p["accent"], foreground="#ffffff", lightcolor=p["accent"],
                 darkcolor=p["accent"], bordercolor=p["accent_hi"], font=("", 10, "bold"), padding=(16, 6))
    st.map("Accent.TButton", background=[("disabled", p["panel"]), ("pressed", p["accent_hi"]),
                                         ("active", p["accent_hi"])],
           foreground=[("disabled", p["grey"])], lightcolor=[("active", p["accent_hi"])],
           darkcolor=[("active", p["accent_hi"])])
    st.configure("Flash.TButton", background=p["flash"], foreground="#ffffff", lightcolor=p["flash"],
                 darkcolor=p["flash"], bordercolor=p["flash"], font=("", 10, "bold"), padding=(16, 6))
    st.map("Flash.TButton", background=[("active", p["flash"])])
    # help: a quiet ⓘ next to what it explains
    st.configure("HelpChip.TLabel", background=p["bg"], foreground=p["link"], font=("", 11),
                 padding=(7, 1))
    st.configure("Tip.TLabel", background=p["bg"], foreground=p["muted"], padding=(2, 2))
    # drop-down lists of comboboxes (created later) use the option database
    for k, v in (("background", p["field"]), ("foreground", p["fg"]),
                 ("selectBackground", p["select"]), ("selectForeground", p["select_fg"])):
        root.option_add(f"*TCombobox*Listbox.{k}", v)
    return p


def style_plain(widget, p):
    """Colour a plain (non-ttk) tk widget: windows, Text boxes, combobox drop-downs."""
    try:
        if isinstance(widget, (tk.Tk, tk.Toplevel)):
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


class Tooltip:
    """Hover help for any widget."""

    def __init__(self, widget, text, wrap=420):
        self.widget, self.text, self.wrap, self.tip = widget, text, wrap, None
        widget.bind("<Enter>", self.show, add="+")
        widget.bind("<Leave>", self.hide, add="+")
        widget.bind("<ButtonPress>", self.hide, add="+")

    def show(self, _e=None):
        if self.tip or not self.text:
            return
        x = self.widget.winfo_rootx() + 12
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f"+{x}+{y}")
        pal = PALETTES[current_mode()]
        tk.Label(self.tip, text=self.text, justify="left", background=pal["tip_bg"], foreground=pal["fg"],
                 relief="solid",
                 borderwidth=1, wraplength=self.wrap, padx=6, pady=4).pack()

    def hide(self, _e=None):
        if self.tip:
            self.tip.destroy()
            self.tip = None


_help_win = None


def show_help(anchor, text, title="Help"):
    """Help text in a small window that stays open (one at a time). Esc or Close shuts it."""
    global _help_win
    try:
        if _help_win is not None:
            _help_win.destroy()
    except tk.TclError:
        pass
    win = _help_win = tk.Toplevel(anchor)
    win.title(title)
    win.resizable(False, False)
    body = ttk.Frame(win, padding=14)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text=text, justify="left", wraplength=520).pack(anchor="w")
    ttk.Button(body, text="Close", command=win.destroy).pack(anchor="e", pady=(12, 0))
    win.bind("<Escape>", lambda e: win.destroy())
    style_plain(win, PALETTES[current_mode()])
    win.geometry(f"+{anchor.winfo_rootx() + 10}+{anchor.winfo_rooty() + anchor.winfo_height() + 6}")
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
    text = tk.Text(body, wrap="word", relief="flat", padx=10, pady=8, cursor="arrow", font=("", 10))
    sb = ttk.Scrollbar(body, orient="vertical", command=text.yview)
    text.configure(yscrollcommand=sb.set)
    ttk.Button(body, text="Close", command=win.destroy).pack(side="bottom", anchor="e", pady=(8, 0))
    sb.pack(side="right", fill="y")
    text.pack(side="left", fill="both", expand=True)
    text.tag_configure("h", font=("", 12, "bold"), spacing1=10, spacing3=4)
    text.tag_configure("b", font=("", 10, "bold"))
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
        self.help_text = text
        Tooltip(self, text + "\n\n(Click to keep this open.)")
        self.bind("<Button-1>", lambda e: show_help(self, text))

    def pack(self, *a, **k):
        super().pack(*a, **{"padx": 6, **k})  # a little room next to the controls it explains


help_icon = HelpChip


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
        ttk.Label(body, text="Host in Vaulted Relic Community", font=("", 10, "bold")) \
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
        self.lbl_preview = ttk.Label(body, text="", font=("Consolas", 10), justify="left")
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
        ttk.Label(body, text=f"Reliquary {info['version']} is available", font=("", 12, "bold")).pack(anchor="w")
        ttk.Label(body, text=f"You have {core.__version__}.", style="Muted.TLabel").pack(anchor="w", pady=(2, 8))
        notes = re.sub(r"\*\*(.+?)\*\*", r"\1", info.get("notes") or "").strip()
        if notes:
            ttk.Label(body, text="What's new", font=("", 10, "bold")).pack(anchor="w")
            self.text = tk.Text(body, width=64, height=min(12, max(4, notes.count("\n") + 2)), wrap="word",
                                relief="flat", padx=8, pady=6, font=("", 10))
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

        pad = dict(padx=10, pady=(8, 2))
        body = ttk.Frame(self, padding=10)
        body.pack(fill="both")
        # two columns, so the window isn't taller than a 1080p screen
        left, right = ttk.Frame(body), ttk.Frame(body)
        left.pack(side="left", fill="both", anchor="n")
        right.pack(side="left", fill="both", anchor="n")

        # --- appearance
        f = ttk.LabelFrame(left, text="Appearance", padding=8)
        f.pack(fill="x", **pad)
        ttk.Label(f, text="Theme").grid(row=0, column=0, sticky="w")
        ttk.Combobox(f, textvariable=self.v_theme, values=[l for l, _ in THEME_CHOICES],
                     state="readonly", width=14).grid(row=0, column=1, sticky="w", padx=6)
        self.v_tips = tk.BooleanVar(value=s.get("show_tips", True))
        ttk.Checkbutton(f, text="Show tips under the toolbar", variable=self.v_tips) \
            .grid(row=0, column=2, sticky="w", padx=(16, 0))

        # --- market
        f = ttk.LabelFrame(left, text="Market", padding=8)
        f.pack(fill="x", **pad)
        ttk.Label(f, text="Platform you trade on").grid(row=0, column=0, sticky="w")
        ttk.Combobox(f, textvariable=self.v_platform, values=[l for l, _ in PLATFORMS],
                     state="readonly", width=14).grid(row=0, column=1, sticky="w", padx=6)
        ttk.Label(f, style="Muted.TLabel", wraplength=430, justify="left",
                  text="Each platform has its own market and its own prices. Pick the one your "
                       "account trades on.").grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))
        ttk.Checkbutton(f, text="Include full sets in 'Prime Parts'", variable=self.v_sets) \
            .grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))

        # --- speed
        f = ttk.LabelFrame(left, text="Speed  (fine to leave alone)", padding=8)
        f.pack(fill="x", **pad)
        ttk.Label(f, style="Muted.TLabel", wraplength=430, justify="left",
                  text="Checking every price takes a few minutes, so the app remembers prices and "
                       "skips parts that were recently far too cheap to matter: more than the amount "
                       "below your minimum set here, or under half your minimum (a third for this month), "
                       "whichever skips more. A part that suddenly jumps in price is picked up once its "
                       "saved price gets old.") \
            .grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 6))

        def row(r, before, var, after):
            ttk.Label(f, text=before).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Spinbox(f, from_=0, to=10000, textvariable=var, width=6).grid(row=r, column=1, padx=4)
            ttk.Label(f, text=after).grid(row=r, column=2, sticky="w")

        row(1, "Skip parts that were more than", self.v_week, "plat under your minimum this week")
        row(2, "…or more than", self.v_month, "plat under your minimum this month")
        refresh = time.strftime("%H:%M", time.localtime(core.steady_rollover() + core.DAY))
        ttk.Label(f, style="Muted.TLabel", wraplength=430, justify="left",
                  text=f"Prices are warframe.market's daily figures, so each is checked once a day - after they "
                       f"update (about {refresh} your time). ↻ Refresh in Relic Lookup gets live ones any time.") \
            .grid(row=3, column=0, columnspan=3, sticky="w", pady=2)
        row(4, "Sync AlecaFrame stats every", self.v_sync, "minutes while open  (0 = off)")
        ttk.Button(f, text="Forget saved prices", command=self.clear_cache) \
            .grid(row=5, column=0, sticky="w", pady=(8, 0))
        ttk.Label(f, text="Next search re-checks everything (slow, a few minutes).", style="Muted.TLabel") \
            .grid(row=5, column=1, columnspan=2, sticky="w", pady=(8, 0))

        # --- alecaframe
        f = ttk.LabelFrame(right, text="AlecaFrame (optional)", padding=8)
        f.pack(fill="x", **pad)
        ttk.Label(f, style="Muted.TLabel", wraplength=430, justify="left",
                  text="Lets 'My Relics' read your relics automatically. In AlecaFrame: Stats tab → "
                       "Create Public Link → tick 'relics' → Generate token, then paste it here. "
                       "Use the public token, never your userHash.") \
            .grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(f, text="Public token").grid(row=1, column=0, sticky="w", pady=(6, 0))
        e = ttk.Entry(f, textvariable=self.v_token, width=44, show="•")
        e.grid(row=1, column=1, sticky="w", padx=6, pady=(6, 0))
        ttk.Checkbutton(f, text="Show", command=lambda: e.config(show="" if e.cget("show") else "•")) \
            .grid(row=2, column=1, sticky="w", padx=6)
        ttk.Checkbutton(f, text="Get my relics from AlecaFrame every time I press 'Check my relics'",
                        variable=self.v_auto).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.v_dat = tk.BooleanVar(value=s.get("aleca_dat", False))
        ttk.Checkbutton(f, text="Read AlecaFrame's saved inventory on this PC (relics + prime parts you have)",
                        variable=self.v_dat).grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(f, style="Muted.TLabel", wraplength=430, justify="left",
                  text="Reads lastData.dat whenever AlecaFrame updates it (at loading screens). No token needed. "
                       "Only as fresh as AlecaFrame's last sync.") \
            .grid(row=5, column=0, columnspan=2, sticky="w")

        # --- warframe.market
        f = ttk.LabelFrame(right, text="warframe.market (optional)", padding=8)
        f.pack(fill="x", **pad)
        ttk.Label(f, style="Muted.TLabel", wraplength=430, justify="left",
                  text="Your warframe.market name lets Trade Chat list the rivens you're selling there "
                       "('My rivens for sale'). Your riven listings are public, so no password is needed.") \
            .grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Label(f, text="warframe.market name").grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(f, textvariable=self.v_wfm_user, width=30).grid(row=1, column=1, sticky="w", padx=6, pady=(6, 0))

        # --- auto-post keys
        f = ttk.LabelFrame(right, text="Auto-post keys", padding=8)
        f.pack(fill="x", **pad)
        ttk.Label(f, style="Muted.TLabel", wraplength=430, justify="left",
                  text="AutoHotkey key names: F9, ^F9 = Ctrl+F9, !F9 = Alt+F9, +F9 = Shift+F9, ^q = Ctrl+Q, "
                       "Numpad1. Change them if they clash with your other scripts; restart auto-post to use them.") \
            .grid(row=0, column=0, columnspan=6, sticky="w")
        keys = core.autopost_keys(s.get("autopost_keys"))
        self.v_keys = {}
        for n, (action, label) in enumerate([("next", "Send next"), ("auto", "Automatic"), ("last", "Last sent"),
                                             ("restart", "Restart list"), ("quit", "Quit")]):
            self.v_keys[action] = tk.StringVar(value=keys[action])
            r, c = 1 + n // 3, (n % 3) * 2
            ttk.Label(f, text=label).grid(row=r, column=c, sticky="w", pady=(6, 0), padx=(0 if c == 0 else 10, 0))
            ttk.Entry(f, textvariable=self.v_keys[action], width=9).grid(row=r, column=c + 1, sticky="w", padx=4,
                                                                         pady=(6, 0))

        # --- buttons
        b = ttk.Frame(self, padding=(10, 0, 10, 10))
        b.pack(fill="x")
        ttk.Button(b, text="Reset to defaults", command=self.reset).pack(side="left")
        ttk.Button(b, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(b, text="Save", command=self.save).pack(side="right", padx=6)

        style_plain(self, PALETTES[current_mode()])
        self.geometry(on_screen(self, app.winfo_rootx() + 80, app.winfo_rooty() + 60))
        dark_titlebar(self, current_mode() == "dark")
        self.grab_set()

    def reset(self):
        d = DEFAULTS
        self.v_platform.set(next(l for l, k in PLATFORMS if k == d["platform"]))
        self.v_sets.set(d["include_sets"])
        self.v_week.set(str(d["week_margin"]))
        self.v_month.set(str(d["month_margin"]))
        self.v_sync.set(f"{d['stats_sync_min']:g}")
        self.v_auto.set(d["aleca_auto"])
        self.v_dat.set(d["aleca_dat"])
        self.v_theme.set(next(l for l, k in THEME_CHOICES if k == d["theme"]))
        self.v_tips.set(True)
        for action, key in core.AUTOPOST_KEYS.items():
            self.v_keys[action].set(key)

    def clear_cache(self):
        if messagebox.askyesno("Forget saved prices",
                               "Delete all saved prices? The next search will check every part again "
                               "and take a few minutes.", parent=self):
            core.clear_price_cache()
            self.app.v_status.set("Saved prices cleared - the next search checks everything.")

    def save(self):
        try:
            week, month = float(self.v_week.get()), float(self.v_month.get())
            sync = float(self.v_sync.get())
        except ValueError:
            messagebox.showerror("Settings", "The Speed boxes need numbers.", parent=self)
            return
        keys = {a: v.get().strip() for a, v in self.v_keys.items()}
        problem = core.check_autopost_keys(core.autopost_keys(keys))
        if problem:
            messagebox.showerror("Auto-post keys", problem, parent=self)
            return
        self.app.cfg.update(platform=dict(PLATFORMS)[self.v_platform.get()], include_sets=self.v_sets.get(),
                            week_margin=week, month_margin=month, aleca_auto=self.v_auto.get(),
                            aleca_dat=bool(self.v_dat.get()),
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


# ---------------------------------------------------------------- main window

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Reliquary")
        self._set_icon()
        self.geometry("1150x700")
        self.minsize(950, 520)

        self.cfg = {**DEFAULTS, **core.load_settings().get("gui", {})}
        self._striped = []              # tables with every other row shaded (_tree)
        self.cfg["by"] = "steady"                       # 2.22: the Steady price is the only price
        self.rows, self.mine_rows = [], []
        self.rows_below = []          # parts under "Worth at least": only shown when the search box finds them
        self._showing_saved = False   # a search is showing saved prices while it checks live ones
        self.q = queue.Queue()
        self.stop_evt = threading.Event()
        self.worker = None
        self.trade_watch = None   # the Trade watch window, while it's on
        self.sort_state = {}
        self._last_sort = {}  # tree -> (column, numeric, descending): re-applied when a table is refilled
        self.last_params = None
        self._data = None  # in-memory item list + drop tables (see _game_data)
        self._lookup_matches = {}  # relic -> matching part names, when Relic Lookup searched by name
        self._mine_matches = {}    # the same for the My Relics filter box
        self._stats = core.load_stats()  # AlecaFrame stats history, saved from the last sync
        self._sync_job, self._stats_syncing, self._sync_thread = None, False, None
        self._data_lock = threading.Lock()
        self._preload_lock = threading.Lock()
        self._pending_note = ""

        self._build_top()
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=8)
        self._build_parts_tab()
        self._build_mine_tab()
        self._build_lookup_tab()
        self.history = None             # the History window's table, while it's open (My Relics > History…)
        self.history_rows = []
        self._hist_part_row = None     # relic_report row currently shown in the parts pane
        self._hist_live_relic = None   # relic whose prices were last refreshed live (avoids repeat fetches)
        self._build_stats_tab()
        self._build_trades_tab()
        self._build_chat_tab()
        self._build_runs_tab()
        self._build_status()
        self.nb.bind("<<NotebookTabChanged>>", lambda e: self._tab_changed())
        self._tab_changed()
        self.mine_rows, self._inv_detail = [], {}
        self._refresh_inventory()
        self.apply_theme()
        self.after(100, self._poll)
        self.update_dlg = None          # the "new version" popup, while it's open
        self.after(1500, self._check_updates)
        self.after(300, lambda: threading.Thread(target=self._preload, daemon=True).start())
        self._schedule_stats_sync()
        self._dat_mtime, self._dat_busy, self._dat_error = None, False, None
        self.after(2000, self._watch_aleca_dat)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.v_threshold.trace_add("write", lambda *_: self._threshold_changed())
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
        self.parts.tag_configure("high", font=("", 9, "bold"))   # 2× your minimum or more
        for t in self._striped:
            t.tag_configure("stripe", background=p["band"])
        self.parts.tag_configure("below", foreground=p["grey"])
        self.relics.tag_configure("vaulted", foreground=p["grey"])
        self.relics.tag_configure("farmable", foreground=p["green"])
        self.mine.tag_configure("hit", foreground=p["green"])
        self.mine.tag_configure("unknown", foreground=p["red"])
        self._theme_history(p)
        self.trades.tag_configure("deal_great", foreground=p["green"], font=("", 9, "bold"))
        self.trades.tag_configure("deal_good", foreground=p["green"])
        self.trades.tag_configure("deal_ok", foreground=p["orange"])
        self.trades.tag_configure("deal_bad", foreground=p["red"])
        self.runs.tag_configure("ready", foreground=p["green"])
        self.chat_msgs.tag_configure("sent", foreground=p["green"], font=("", 9, "bold"))
        self.runs.tag_configure("refine", foreground=p["orange"])
        self.runs.tag_configure("none", foreground=p["grey"])
        self.run_alts.tag_configure("ready", foreground=p["green"])
        self.prime_rows.tag_configure("ready", foreground=p["green"])
        self.prime_rows.tag_configure("none", foreground=p["grey"])
        if hasattr(self, "stats_canvas"):
            self._draw_stats()
        dark_titlebar(self, mode == "dark")

    def toggle_theme(self):
        self.cfg["theme"] = "light" if current_mode() == "dark" else "dark"
        self.save_cfg()
        self.apply_theme()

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
        self.lbl_platform.config(text=f"Market: {name}")

    # ---------- layout ----------

    def _build_top(self):
        f = self.top_bar = ttk.Frame(self, padding=(10, 10, 10, 6))
        f.pack(fill="x")
        # Packing order decides who keeps their space in a narrow window: the right-hand buttons first,
        # then the big button and Stop, and the minimum / price choice last (they get squeezed first).
        ttk.Button(f, text="⚙ Settings", command=lambda: SettingsDialog(self)).pack(side="right")
        b = ttk.Button(f, text="❓ Quick start", command=self.show_quick_start)
        b.pack(side="right", padx=(0, 6))
        Tooltip(b, "What each tab does and where to start")
        self.b_watch = ttk.Button(f, text="👁 Trade watch", command=self.toggle_trade_watch)
        self.b_watch.pack(side="right", padx=(0, 6))
        Tooltip(self.b_watch, "Prices the relics the other player puts in a trade, read off your screen, before "
                              "you accept. Click again to stop. Never starts by itself.")
        self.b_launch = ttk.Button(f, text="My tools ▾", command=self.show_launch_menu)
        self.b_launch.pack(side="right", padx=(0, 6))
        Tooltip(self.b_launch, "Optional: start your own programs and scripts (AutoHotkey, tools...) from here - "
                               "add them once")
        self.tool_bar = ttk.Frame(f)                 # tools you gave their own button (My tools > Organize…)
        self.tool_bar.pack(side="right")
        self._tool_btns = []
        self.tools_tree = None                       # the Organize window's list, while it's open
        self._refresh_tool_buttons()

        run = ttk.Frame(f)                           # the big button, and Stop beside it only while it runs
        run.pack(side="left", padx=(14, 4))
        self.b_search = ttk.Button(run, text=SEARCH_LABELS[0], command=self.start, style="Accent.TButton", width=24)
        self.b_search.pack(side="left")
        self._flashing = 0
        self.b_stop = ttk.Button(run, text="Stop", command=self.stop, state="disabled")

        # "Worth at least [40] plat," only applies to Prime Parts and My Relics,
        # so it's its own frame that _tab_changed hides on the other tabs.
        self.thr_frame = ttk.Frame(f)
        ttk.Label(self.thr_frame, text="Worth at least").pack(side="left")
        self.v_threshold = tk.IntVar(value=self.cfg["threshold"])
        sp = ttk.Spinbox(self.thr_frame, from_=1, to=10000, increment=5, textvariable=self.v_threshold, width=6)
        sp.pack(side="left", padx=4)
        sp.bind("<Return>", lambda e: self.start())
        ttk.Label(self.thr_frame, text="plat,").pack(side="left")
        help_icon(self.thr_frame, STEADY_HELP).pack(side="left", padx=(4, 0))
        self._pack_filters()
        # "what do I do here" line for the current tab
        self.tip_bar = ttk.Frame(self)
        self.lbl_tip = ttk.Label(self.tip_bar, text=TAB_TIPS[0], style="Tip.TLabel", anchor="w")
        self.lbl_tip.pack(side="left", fill="x", expand=True)
        x = ttk.Label(self.tip_bar, text="×", style="Tip.TLabel", cursor="hand2")
        x.pack(side="right")
        x.bind("<Button-1>", lambda e: self.show_tips(False))
        Tooltip(x, "Hide these tips (Settings > Show tips brings them back)")
        if self.cfg.get("show_tips", True):
            self.tip_bar.pack(fill="x", padx=14, pady=(0, 4))

    def show_tips(self, on):
        self.cfg["show_tips"] = on
        self.save_cfg()
        if on and not self.tip_bar.winfo_manager():
            self.tip_bar.pack(fill="x", padx=14, pady=(0, 4), after=self.top_bar)
        elif not on:
            self.tip_bar.pack_forget()

    def _update_search_button(self):
        """The big button and the tip line for the current tab (and, on Trade Chat, what's being listed)."""
        text, tip, show = SEARCH_LABELS[self._tab()], TAB_TIPS[self._tab()], True
        if self._lookup_tab_active():
            show = False                                 # Relic Lookup has its own 🔍 next to the box
        elif self._chat_tab_active():
            kind = self.v_chat_kind.get()
            if kind == core.RIVEN_KIND:
                text, tip = CHAT_LOAD_RIVENS, CHAT_TIP_RIVENS   # loads from warframe.market, not a price check
            elif kind == core.LISTINGS_KIND:
                text, tip = CHAT_LOAD_LISTINGS, CHAT_TIP_LISTINGS
            elif kind == core.CUSTOM_KIND:
                tip, show = CHAT_TIP_CUSTOM, False              # nothing to check
        self.b_search.config(text=text)
        self.lbl_tip.config(text=tip)
        if not show:
            self.b_search.pack_forget()
        elif not self.b_search.winfo_manager():
            if self.b_stop.winfo_manager():
                self.b_search.pack(side="left", before=self.b_stop)
            else:
                self.b_search.pack(side="left")

    def _nudge_search(self):
        """Something changed that needs a new search: say so and flash the big button."""
        if not getattr(self, "_ready", False) or (self.worker and self.worker.is_alive()):
            return
        self.v_status.set(f"Press  {self.b_search.cget('text')}  to update the list.")
        if self._flashing:
            return
        self._flashing = 6

        def blink():
            self._flashing -= 1
            self.b_search.config(style="Flash.TButton" if self._flashing % 2 else "Accent.TButton")
            if self._flashing > 0:
                self.after(280, blink)
        blink()

    # ---------- My tools: the user's own programs / scripts ----------

    def show_launch_menu(self):
        """A drop-down under My tools: your programs, Add..., Organize..., then Start all at the bottom."""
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
        m.tk_popup(self.b_launch.winfo_rootx(), self.b_launch.winfo_rooty() + self.b_launch.winfo_height())

    def add_launcher(self):
        path = filedialog.askopenfilename(
            title="Program or script to add to My tools",
            filetypes=[("Programs and scripts", "*.exe *.ahk *.bat *.cmd *.lnk *.py *.pyw"), ("All files", "*.*")])
        if not path:
            return
        path = os.path.normpath(path)
        items = self.cfg.setdefault("launchers", [])
        if not any(it["path"] == path for it in items):
            items.append({"name": os.path.splitext(os.path.basename(path))[0], "path": path})
            self.save_cfg()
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
            items.append({"name": name, "path": url})
            self.save_cfg()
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
        """A button in the top bar for each tool marked 'Top bar', in the list's order."""
        for b in self._tool_btns:
            b.destroy()
        self._tool_btns = []
        for it in self.cfg.get("launchers", []):
            if it.get("button"):
                b = ttk.Button(self.tool_bar, text=it["name"], command=lambda it=it: self.launch(it))
                b.pack(side="left", padx=(0, 6))
                Tooltip(b, f"{'Open' if core.is_web_address(it['path']) else 'Start'} {it['name']}  ({it['path']})")
                self._tool_btns.append(b)

    def organize_tools(self):
        """My tools > Organize…: order, names, top-bar buttons, remove."""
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
        ttk.Label(body, style="Muted.TLabel", text="The order here is the order in the menu and the top bar. "
                                                   "'Top bar' gives a tool its own button next to My tools.") \
            .pack(anchor="w", pady=(0, 6))
        bar = ttk.Frame(body)
        bar.pack(side="bottom", fill="x", pady=(8, 0))
        for text, cmd in [("▲ Up", lambda: self.tool_move(-1)), ("▼ Down", lambda: self.tool_move(1)),
                          ("Top bar on / off", self.tool_toggle_button), ("Remove", self.tool_remove),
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
        win = show_help(self.b_search, QUICK_START, title="Reliquary - Quick start")
        if not self.cfg.get("seen_intro"):
            self.cfg["seen_intro"] = True
            self.save_cfg()
        return win

    def _tree(self, parent, cols, sortable=True, groups=False, multi=False, copyable=True, stripes=True):
        """groups=True: rows can hold rows underneath, opened with the ▸ arrow in a narrow first column.
        multi=True: several rows can be selected (Ctrl / Shift + click, Ctrl+A).
        copyable: a table of parts / relics gets a right-click menu to copy them or send them to Trade Chat."""
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        t = ttk.Treeview(frame, columns=[c[0] for c in cols], show="tree headings" if groups else "headings",
                         selectmode="extended" if multi else "browse")
        if multi:
            t.bind("<Control-a>", lambda e: (t.selection_set(t.get_children("")), "break")[1])
        if groups:
            t.column("#0", width=26, minwidth=26, stretch=False)
        t._heads = {c[0]: c[1] for c in cols}
        for cid, head, w, anchor, numeric in cols:
            cmd = (lambda tr=t, c=cid, n=numeric: self._sort(tr, c, n)) if sortable else ""
            # heading uses the same alignment as its values, so titles sit right above their column:
            # short values are centred, long names ("w") are left-aligned with a left-aligned title
            t.heading(cid, text=head, command=cmd, anchor=anchor)
            t.column(cid, width=w, anchor=anchor, stretch=(anchor == "w"))
        sb = ttk.Scrollbar(frame, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        t.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        t._col_ids = [c[0] for c in cols]
        if stripes:                                      # every other row faintly shaded
            plain_insert = t.insert

            def insert(parent, index, iid=None, **kw):
                if parent == "" and index == "end" and len(t.get_children("")) % 2:
                    kw["tags"] = tuple(kw.get("tags") or ()) + ("stripe",)
                return plain_insert(parent, index, iid=iid, **kw)
            t.insert = insert
            self._striped.append(t)
        t._name_col = next((c[0] for c in cols if c[0] in ("name", "relic")), None) if copyable else None
        if t._name_col:
            t.bind("<Button-3>", lambda e, tr=t: self._row_menu(tr, e))
        if "outlook" in t._col_ids:                      # hover an Outlook cell: why (core.outlook's explanation)
            t._why, t._tip, t._tip_key = {}, None, None
            t.bind("<Motion>", lambda e, tr=t: self._outlook_tip(tr, e), add="+")
            t.bind("<Leave>", lambda e, tr=t: self._outlook_tip(tr, None), add="+")
        t.box = frame  # the frame holding table + scrollbar, to hide / show the whole thing
        t.frame = frame                                  # to hide / show the whole table
        return t

    def _outlook_tip(self, tree, e):
        """Show the explanation for the Outlook cell under the mouse (e None: the mouse left the table)."""
        key = text = None
        if e is not None:
            iid, col = tree.identify_row(e.y), tree.identify_column(e.x)
            shown = tree.cget("displaycolumns")
            shown = tree._col_ids if not shown or "#all" in shown else list(shown)
            try:
                cid = shown[int(col.lstrip("#")) - 1]
            except (ValueError, IndexError):
                cid = None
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
            tip.wm_geometry(f"+{e.x_root + 14}+{e.y_root + 18}")
            pal = PALETTES[current_mode()]
            tk.Label(tip, text=text, justify="left", background=pal["tip_bg"], foreground=pal["fg"],
                     relief="solid", borderwidth=1, wraplength=380, padx=6, pady=4).pack()

    def _build_parts_tab(self):
        pw = ttk.PanedWindow(self.nb, orient="horizontal")
        self.nb.add(pw, text="  Prime Parts  ")

        left = ttk.Frame(pw)
        top = ttk.Frame(left)
        top.pack(fill="x", pady=4)
        ttk.Label(top, text="Search").pack(side="left")
        self.v_filter = tk.StringVar()
        self.v_filter.trace_add("write", lambda *_: self._fill_parts())
        ttk.Entry(top, textvariable=self.v_filter, width=22).pack(side="left", padx=4)
        self.v_farm_only = tk.BooleanVar(value=False)
        ttk.Checkbutton(top, text="Only parts I can still farm", variable=self.v_farm_only,
                        command=self._fill_parts).pack(side="left", padx=8)
        help_icon(top, PART_HELP).pack(side="right")
        self.lbl_count = ttk.Label(top, text="")
        self.lbl_count.pack(side="right", padx=6)
        self.parts = self._tree(left, PART_COLS)
        self.parts.bind("<<TreeviewSelect>>", lambda e: self._fill_relics())
        self.parts.bind("<Double-1>", self._open_market)
        pw.add(left, weight=3)

        right = ttk.Frame(pw)
        top2 = ttk.Frame(right)
        top2.pack(fill="x", pady=4)
        self.lbl_part = ttk.Label(top2, text="Click a part to see which relics drop it",
                                  font=("", 10, "bold"))
        self.lbl_part.pack(side="left")
        self.v_hide_vaulted = tk.BooleanVar(value=False)
        ttk.Checkbutton(top2, text="Hide vaulted", variable=self.v_hide_vaulted,
                        command=self._fill_relics).pack(side="right")
        self.relics = self._tree(right, RELIC_COLS, sortable=False)
        pw.add(right, weight=2)

    def _build_mine_tab(self):
        tab = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(tab, text="  My Relics  ")
        top = ttk.Frame(tab)

        bar = ttk.Frame(top)
        bar.pack(fill="x", pady=(6, 2))
        ttk.Button(bar, text="Get from AlecaFrame", command=self._aleca_now).pack(side="left")
        b = ttk.Button(bar, text="Open file…", command=self._import_list)
        b.pack(side="left", padx=4)
        Tooltip(b, "For players without AlecaFrame: load a text or CSV list of relics "
                   "(e.g. 'Axi A1 x3', one per line). It replaces your current list.")
        b = ttk.Button(bar, text="History…", command=self.open_history)
        b.pack(side="left", padx=(12, 0))
        Tooltip(b, "What changed in your relics each time they updated: bought, cracked, refined, traded")
        b = ttk.Button(bar, text="Host in VRC…", command=lambda: VrcHostDialog(
            self, list(dict.fromkeys(self._item_name(self.mine, i) for i in self.mine.selection()))))
        b.pack(side="left", padx=(6, 0))
        Tooltip(b, "Copy a RelicBot host message for Vaulted Relic Community: the relics you selected (Ctrl+click "
                   "for several), or a traces farm")
        b = ttk.Button(bar, text="Share my relics…", command=self._share_relics)
        b.pack(side="left", padx=(12, 4))
        Tooltip(b, "Save your relic list (with refinements) as a small text file to send a friend, so they can "
                   "compare it with theirs")
        b = ttk.Button(bar, text="Compare with a friend…", command=self._compare_relics)
        b.pack(side="left")
        Tooltip(b, "Open a friend's shared relic list: see which relics you both have, so you can run them together")
        self.lbl_inv = ttk.Label(bar, text="", style="Muted.TLabel")
        self.lbl_inv.pack(side="left", padx=10)
        help_icon(bar, "Every relic you own, from your last 'Get from AlecaFrame'. Saved prices show straight "
                       "away; 'Check my relics' refreshes them.\n\n"
                       "Int / Exc / Flaw / Rad = how many you have at each refinement (from AlecaFrame). "
                       "Use the refinement filter to show only relics you have at that refinement.\n\n"
                       "Green = has a part worth your minimum.\n\n"
                       "Avg/crack = what one crack is worth on average: every part's price x its drop "
                       "chance, added up. A Rare part only drops 2% of the time from an Intact relic "
                       "(10% Radiant), so a relic with a 50p Rare can be worth less per crack than one "
                       "with a 30p Common. Compare Avg/crack with Avg Rad to see whether refining "
                       "is worth the Void Traces.\n\n"
                       f"{core.THIN_NOTE}. An * on Avg/crack means at least one part's price was thin.\n\n"
                       "Tick 'Show what's inside' to see everything in the relic you click.").pack(side="right")

        bar2 = ttk.Frame(top)
        bar2.pack(fill="x", pady=(2, 6))
        ttk.Label(bar2, text="Filter").pack(side="left")
        self.v_mine_filter = tk.StringVar()
        self.v_mine_filter.trace_add("write", lambda *_: self._fill_mine())
        e = ttk.Entry(bar2, textvariable=self.v_mine_filter, width=20)
        e.pack(side="left", padx=4)
        Tooltip(e, "A relic (A1, Axi A1), an era (Axi) or a part / frame (chroma): lists every relic you own "
                   "with any part of it, even below your minimum (those aren't highlighted)")
        self.v_refine = tk.StringVar(value=REFINE_FILTERS[0])
        rc = ttk.Combobox(bar2, textvariable=self.v_refine, values=REFINE_FILTERS, state="readonly", width=15)
        rc.pack(side="left", padx=(8, 0))
        rc.bind("<<ComboboxSelected>>", lambda e: self._fill_mine())
        Tooltip(rc, "Show only relics you have at least one of in this refinement.")
        self.v_only_worth = tk.BooleanVar(value=True)      # what you want most of the time
        ttk.Checkbutton(bar2, text="Only relics with a part worth my minimum", variable=self.v_only_worth,
                        command=self._fill_mine).pack(side="left", padx=8)
        self.v_show_inside = tk.BooleanVar(value=self.cfg.get("mine_inside", False))
        ttk.Checkbutton(bar2, text="Show what's inside", variable=self.v_show_inside,
                        command=lambda: self._toggle_pane("mine_inside", self.mine_pw, self.mine_bot,
                                                          self.v_show_inside.get(), self._fill_contents)) \
            .pack(side="left", padx=(0, 8))
        self.lbl_mine = ttk.Label(bar2, text="")
        self.lbl_mine.pack(side="right")

        self.mine = self._tree(top, MINE_COLS, multi=True)
        self.mine.bind("<<TreeviewSelect>>", lambda e: self._fill_contents())
        self.mine.bind("<Double-1>", lambda e: None)
        tab.add(top, weight=3)

        bot = self.mine_bot = ttk.Frame(tab)         # what's in the selected relic: Show what's inside
        self.mine_pw = tab
        self.lbl_contents = ttk.Label(bot, text="Click a relic to see everything in it", font=("", 10, "bold"))
        self.lbl_contents.pack(anchor="w", pady=4)
        self.contents = self._tree(bot, LOOKUP_PART_COLS)
        self.contents.bind("<Double-1>", self._open_content_part)
        if self.v_show_inside.get():
            tab.add(bot, weight=2)

    def _build_lookup_tab(self):
        tab = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(tab, text="  Relic Lookup  ")

        top = ttk.Frame(tab)
        bar = ttk.Frame(top)
        bar.pack(fill="x", pady=6)
        ttk.Label(bar, text="Relic").pack(side="left")
        self.v_lookup = tk.StringVar()
        e = ttk.Entry(bar, textvariable=self.v_lookup, width=26)
        e.pack(side="left", padx=4)
        e.bind("<Return>", lambda ev: self._lookup_now())
        self.lookup_entry = e
        self.b_lookup = ttk.Button(bar, text="🔍 Look up", style="Accent.TButton", command=self._lookup_now)
        self.b_lookup.pack(side="left", padx=(2, 0))
        ttk.Label(bar, text="e.g.  C6   ·   Axi C6   ·   C6, A1, V9   ·   chroma     (searches as you type)",
                  style="Muted.TLabel").pack(side="left", padx=8)
        b = ttk.Button(bar, text="↻ Refresh prices", command=lambda: self._lookup_now(force_live=True))
        b.pack(side="right")
        Tooltip(b, "Look up the same relics again with live prices for every part, instead of reusing "
                   "recent ones.")
        self._lookup_job, self._last_lookup_query, self._worker_kind = None, None, None
        self.v_lookup.trace_add("write", lambda *_: self._lookup_typed())
        help_icon(bar, "Type a relic code to see every relic with that code (Lith C6, Meso C6, ...), "
                       "or a full name for just one.\n\n"
                       "Or search by part / frame / weapon name: 'chroma' lists every relic with a Chroma "
                       "Prime part ('Matches' shows which), 'chroma systems' narrows it, 'axi chroma' keeps "
                       "only Axi relics.\n\n"
                       "Saved prices show instantly. Any older than 2 hours (change in ⚙ Settings) are then "
                       "checked live and update in place - watch the 'Checked' column. "
                       "↻ Refresh prices re-checks every part.\n\n"
                       "Most valuable part / Price are Steady prices. Avg/crack is what one "
                       "crack is worth on average - a good guide to what the relic itself is worth paying for.\n\n"
                       "You own = how many are in your My Relics list.\n\n"
                       "Pay up to = the most you can pay per relic (and for 6) and still have a Good deal "
                       "(same rule as the Trades tab). Mostly the best part - 24p of best part for every 3p "
                       "you pay. A third depends on the average per crack vs a typical relic with that best "
                       "part: two good parts or a good common -> a bit more, one good part and junk -> a bit "
                       "less. Never more than the average per crack.\n\n"
                       f"{core.THIN_NOTE}.").pack(side="left")
        self.lookup = self._tree(top, LOOKUP_COLS, multi=True)
        self.lookup.bind("<<TreeviewSelect>>", lambda e: self._fill_lookup_parts())
        tab.add(top, weight=2)

        bot = ttk.Frame(tab)
        self.lbl_lookup_parts = ttk.Label(bot, text="Click a relic to see everything in it", font=("", 10, "bold"))
        self.lbl_lookup_parts.pack(anchor="w", pady=4)
        self.lookup_parts = self._tree(bot, LOOKUP_PART_COLS)
        self.lookup_parts.bind("<Double-1>", self._open_lookup_part)
        tab.add(bot, weight=3)
        self.lookup_rows = []

    def _lookup_typed(self):
        """Search a moment after typing stops (each keystroke restarts the wait)."""
        if self._lookup_job:
            self.after_cancel(self._lookup_job)
            self._lookup_job = None
        if len(self.v_lookup.get().strip()) >= 2:
            self._lookup_job = self.after(LOOKUP_DELAY_MS, self._lookup_auto)

    def _lookup_auto(self):
        self._lookup_job = None
        query = self.v_lookup.get().strip()
        if not self._lookup_tab_active() or len(query) < 2 or query == self._last_lookup_query:
            return
        if self.worker and self.worker.is_alive():
            if self._worker_kind == "lookup":
                self.stop_evt.set()          # an earlier lookup is still updating: replace it
            self._lookup_job = self.after(250, self._lookup_auto)  # try again once it has stopped
            return
        self.start()

    def _lookup_now(self, force_live=False):
        """Enter / 🔍 Look up / ↻ Refresh prices: search straight away."""
        if self._lookup_job:
            self.after_cancel(self._lookup_job)
            self._lookup_job = None
        self.start(force_live=force_live)

    def _theme_history(self, p):
        if self.history is not None:
            self.history.tag_configure("band0", background=p["field"])
            self.history.tag_configure("band1", background=p["band"])
            self.history.tag_configure("start", foreground=p["muted"])

    def open_history(self):
        """My Relics > History…: what changed in your relics each update, in its own window."""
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
        ttk.Label(bar, text="Filter").pack(side="left")
        self.v_hist_filter = tk.StringVar()
        self.v_hist_filter.trace_add("write", lambda *_: self._fill_history())
        ttk.Entry(bar, textvariable=self.v_hist_filter, width=20).pack(side="left", padx=4)
        ttk.Label(bar, text="e.g.  A1   ·   Axi   ·   cracked   ·   traded", style="Muted.TLabel").pack(side="left", padx=8)
        help_icon(bar, "Every time your relic list updates ('Get from AlecaFrame' or 'Open file…'), "
                       "each relic that changed gets a row.\n\n"
                       "Bought 30 → +30. Used in a run → −1. Refined (AlecaFrame only) → 0 with e.g. "
                       "'refined: Radiant +1, Intact −1'.\n\n"
                       "What happened: changes that match a trade AlecaFrame recorded since the last update "
                       "are 'Traded'; other gains are 'Reward' (mission rewards, relic packs, ...) and other "
                       "losses 'Cracked'. Needs your AlecaFrame token in ⚙ Settings so trades are known - "
                       "without it every purchase looks like a reward. One update can mix runs and trades, "
                       "e.g. 'Traded +6, Reward +2'.\n\n"
                       "Rows from the same update share a background shade. Click a column title to sort; "
                       "type in Filter to show one relic's history.\n\n"
                       "Best part = Steady price of the most valuable part in that relic. "
                       "Click a row to see every part; prices older than the Relic Lookup window are "
                       "refreshed live.\n\n"
                       "AlecaFrame only updates at loading screens, so visit your orbiter before refreshing.") \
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
        self.lbl_hist_parts = ttk.Label(bot, text="Click a row to see the parts in that relic", font=("", 10, "bold"))
        self.lbl_hist_parts.pack(anchor="w", pady=4)
        self.hist_parts = self._tree(bot, LOOKUP_PART_COLS)
        self.hist_parts.bind("<Double-1>", self._open_history_part)
        tab.add(bot, weight=2)
        self._hist_part_row = None
        self._theme_history(PALETTES[current_mode()])
        style_plain(win, PALETTES[current_mode()])
        dark_titlebar(win, current_mode() == "dark")
        self._fill_history()

    def _build_stats_tab(self):
        pw = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(pw, text="  Stats  ")
        tab = ttk.Frame(pw)
        pw.add(tab, weight=3)
        bar = ttk.Frame(tab)
        bar.pack(fill="x", pady=6)
        ttk.Label(bar, text="Show").pack(side="left")
        self.v_stat = tk.StringVar(value=core.STAT_FIELDS[0][1])
        cb = ttk.Combobox(bar, textvariable=self.v_stat, values=[l for _k, l, _t in core.STAT_FIELDS],
                          state="readonly", width=15)
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self._draw_stats())
        ttk.Label(bar, text="over").pack(side="left", padx=(8, 0))
        self.v_stat_range = tk.StringVar(value="Last 30 days")
        cb2 = ttk.Combobox(bar, textvariable=self.v_stat_range, values=list(STAT_RANGES), state="readonly", width=13)
        cb2.pack(side="left", padx=4)
        cb2.bind("<<ComboboxSelected>>", lambda e: self._draw_stats())
        help_icon(bar, "Your Platinum, Ducats, Endo, Credits, Aya and Vitus Essence over time, plus relics "
                       "opened and trades, from the history AlecaFrame records while you play (about one "
                       "point a day).\n\n"
                       "Gained = every increase added up; Used = every decrease added up; Net = the change "
                       "from start to end. Relics opened and Trades are counts per data point (bars).\n\n"
                       "AlecaFrame keeps about one point a day, so Reliquary also saves a snapshot every time it "
                       "syncs (every 'Get from AlecaFrame', and automatically every 15 minutes while it's open - "
                       "change in ⚙ Settings). More snapshots = more detail within a day.\n\n"
                       "Your individual trades are in the Trades tab.\n\n"
                       "Hover over the graph for exact values.").pack(side="left")
        self.lbl_stats_updated = ttk.Label(bar, text="", style="Muted.TLabel")
        self.lbl_stats_updated.pack(side="right")
        self.lbl_stats = ttk.Label(tab, text="", font=("", 10, "bold"))
        self.lbl_stats.pack(anchor="w", pady=(0, 6))
        self.stats_canvas = tk.Canvas(tab, highlightthickness=0, height=260)
        self.stats_canvas.pack(fill="both", expand=True, pady=(0, 6))
        self.stats_canvas.bind("<Configure>", lambda e: self._draw_stats())
        self.stats_canvas.bind("<Motion>", self._stats_hover)
        self.stats_canvas.bind("<Leave>", lambda e: self.stats_canvas.delete("hover"))
        self._stats_pts = []


    def _build_trades_tab(self):
        tab = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(tab, text="  Trades  ")
        top = ttk.Frame(tab)
        bar = ttk.Frame(top)
        bar.pack(fill="x", pady=6)
        ttk.Label(bar, text="Show").pack(side="left")
        self.v_trade_show = tk.StringVar(value=TRADE_SHOW[0])
        cb = ttk.Combobox(bar, textvariable=self.v_trade_show, values=TRADE_SHOW, state="readonly", width=12)
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self._fill_trades())
        ttk.Label(bar, text="over").pack(side="left", padx=(8, 0))
        self.v_trade_range = tk.StringVar(value="Last 30 days")
        cb2 = ttk.Combobox(bar, textvariable=self.v_trade_range, values=list(STAT_RANGES), state="readonly",
                           width=13)
        cb2.pack(side="left", padx=4)
        cb2.bind("<<ComboboxSelected>>", lambda e: self._fill_trades())
        help_icon(bar, "Every trade AlecaFrame recorded. 'Relic trades' shows only trades where you got "
                       "relics and nothing else - what you gave (plat, plus anything extra) doesn't matter. "
                       "A trade where you also got parts, mods or plat is under 'All trades'.\n\n"
                       "Paid/relic = what you gave (plat, plus parts at their price) ÷ relics you got.\n"
                       "Best part = price of the most valuable part in the relic.\n"
                       "Avg/crack and Avg/crack Rad = average plat per crack at Intact and Radiant.\n"
                       "(Several kinds of relic in one trade: Best part shows the top one; the Deal uses each relic's "
                       "best part averaged by count, so 1 good relic in 6 doesn't rate like 6. Averages are "
                       "weighted by count too.)\n\n"
                       "Deal is mostly the best part's price vs what you paid per relic (a third from the average "
                       "per crack vs a typical relic, so two good parts or a good common count too). At 3p a relic "
                       "(6 for 18p): best part 14p or less = Bad, 24p+ = Good, 33p+ = Great, in between = OK - "
                       "scaled to what you actually paid (at 6p each you'd need 48p+ for Good). One level lower "
                       "if the average per crack (Radiant, or Intact if higher) is below what you paid.\n\n"
                       "All values are today's Steady prices. '?' = not checked yet: press "
                       "'Check prices for these trades'. Click a trade to see what's inside its relics.\n\n"
                       "Several trades with the same person, each within 30 minutes of the last, are one row: "
                       "relics added up (Axi C11 x12), Best part = all their best parts averaged, rated as one deal. "
                       "▸ opens the single trades.") \
            .pack(side="left")
        b = ttk.Button(bar, text="Check prices for these trades", command=self._price_trades)
        b.pack(side="right")
        Tooltip(b, "Fetch prices for the relics (and parts traded for them) in the relic trades listed.")
        self.lbl_trades = ttk.Label(top, text="", font=("", 10, "bold"))
        self.lbl_trades.pack(anchor="w", pady=(0, 6))
        self.trades = self._tree(top, TRADE_COLS, groups=True)
        self.trades.bind("<<TreeviewSelect>>", lambda e: self._on_trade_select())
        tab.add(top, weight=3)

        bot = ttk.Frame(tab)
        pbar = ttk.Frame(bot)
        pbar.pack(fill="x", pady=4)
        self.lbl_trade_parts = ttk.Label(pbar, text="Click a trade to see what's inside its relics",
                                         font=("", 10, "bold"))
        self.lbl_trade_parts.pack(side="left")
        self.v_trade_relic = tk.StringVar()
        self.cb_trade_relic = ttk.Combobox(pbar, textvariable=self.v_trade_relic, state="readonly", width=16)
        self.cb_trade_relic.bind("<<ComboboxSelected>>", lambda e: self._show_trade_relic())
        self.trade_parts = self._tree(bot, LOOKUP_PART_COLS)
        self.trade_parts.bind("<Double-1>", self._open_trade_part)
        tab.add(bot, weight=2)
        self._trade_rows = {}        # tree iid -> {"relics": [relic names]}
        self._trade_part_row = None  # relic_report row shown in the parts pane
        self._trade_live = set()     # relics whose prices were refreshed live from this tab

    def _build_runs_tab(self):
        pw = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(pw, text="  Relic Runs  ")
        tab = ttk.Frame(pw, padding=(0, 6, 0, 0))
        pw.add(tab, weight=3)
        bar = ttk.Frame(tab)
        bar.pack(fill="x")
        ttk.Label(bar, text="Paste hosts' messages (one per line):").pack(side="left")
        ttk.Button(bar, text="Clear", command=lambda: (self.runs_text.delete("1.0", "end"), self._runs_changed())) \
            .pack(side="left", padx=8)
        self.v_runs_hide_full = tk.BooleanVar(value=True)
        self.v_runs_hide_none = tk.BooleanVar(value=False)
        for var, text in ((self.v_runs_hide_full, "Hide full runs (4/4)"),
                          (self.v_runs_hide_none, "Hide runs I can't do / relics I don't own")):
            ttk.Checkbutton(bar, text=text, variable=var).pack(side="left", padx=(8, 0))
            var.trace_add("write", lambda *_: self._fill_runs())
        self.v_runs_details = tk.BooleanVar(value=self.cfg.get("runs_details", False))
        ttk.Checkbutton(bar, text="Show relic details", variable=self.v_runs_details,
                        command=lambda: self._toggle_pane("runs_details", self.runs_pw, self.runs_bot,
                                                          self.v_runs_details.get(), self._fill_run_alts)) \
            .pack(side="left", padx=(8, 0))
        self.v_runs_ducats = tk.StringVar(value=next(iter(DUCAT_CHOICES)))
        ttk.Label(bar, text="Prime lists:").pack(side="left", padx=(12, 4))
        cb = ttk.Combobox(bar, textvariable=self.v_runs_ducats, values=list(DUCAT_CHOICES), state="readonly",
                          width=11)
        cb.pack(side="left")
        Tooltip(cb, "For a pasted list of Primes: which of their parts count (ducat runs want 65 / 100)")
        self.v_runs_ducats.trace_add("write", lambda *_: self._fill_primes())
        help_icon(bar, "Paste hosts' messages from Discord LFG channels, e.g.\n"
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
                       "to see the relics with their parts - 65+ or 100 ducat parts only for ducat runs "
                       "(Prime lists box) - with the ducats and how many of each relic you own.\n\n"
                       "You have = your relics of that kind by refinement (from My Relics).\n"
                       "What to do: Ready = enough at the run's refinement for every cycle (one relic per "
                       "cycle). Refine = some need refining up first - with the void traces it takes "
                       "(Exceptional 25, Flawless 50, Radiant 100 from Intact; the highest ones you have are "
                       "used first, they're cheaper). Relics can't be refined down.\n\n"
                       "Most valuable part / Price / Avg/crack (at the run's refinement) are Steady prices, "
                       "updated like Relic Lookup.\n\n"
                       "Missions = how many missions the run takes: a cycle ends when everyone has used their "
                       "relic, so 4b4 is 1 mission a cycle, 2b2 is 2, 1b1 is 4. You use one relic a cycle "
                       "either way.\n\n"
                       "Tick 'Show relic details', then click a run to see what its relic contains (rarity, "
                       "chances, price, ducats) "
                       "and, beside it, other relics that drop the same most valuable part, with how many "
                       "you own.\n\n"
                       "Green = ready, orange = refine first, grey = can't do it: not enough relics for every cycle (even refining), only higher refinements, or don't own.").pack(side="left", padx=6)
        self.runs_text = tk.Text(tab, height=5, wrap="none", undo=True)
        self.runs_text.pack(fill="x", pady=6)
        self.runs_text.bind("<<Modified>>", lambda e: self._runs_modified())
        self.runs = self._tree(tab, RUN_COLS)
        self.runs.bind("<<TreeviewSelect>>", lambda e: self._fill_run_alts())
        self.prime_rows = self._tree(tab, PRIME_LIST_COLS)    # shown instead, for a list of Primes
        self.prime_rows.frame.pack_forget()
        self._primes, self._primes_unknown, self._prime_list = [], [], ""
        self.lbl_runs = ttk.Label(tab, text="", style="Muted.TLabel")
        self.lbl_runs.pack(anchor="w", pady=(4, 0))
        bot = ttk.PanedWindow(pw, orient="horizontal")       # the selected run: its relic | relics like it
        self.runs_pw, self.runs_bot = pw, bot
        if self.v_runs_details.get():                        # Show relic details
            pw.add(bot, weight=2)
        left, right = ttk.Frame(bot), ttk.Frame(bot)
        bot.add(left, weight=3)
        bot.add(right, weight=2)
        self.lbl_run_parts = ttk.Label(left, text="Click a run to see what its relic contains",
                                       font=("", 10, "bold"))
        self.lbl_run_parts.pack(anchor="w", pady=4)
        self.run_parts = self._tree(left, LOOKUP_PART_COLS)
        self.run_parts.bind("<Double-1>", self._open_run_part)
        self.lbl_run_alts = ttk.Label(right, text="Click a run to see other relics with its most valuable part",
                                      font=("", 10, "bold"))
        self.lbl_run_alts.pack(anchor="w", pady=4)
        self.run_alts = self._tree(right, RUN_ALT_COLS)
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
        if self._runs_tab_active() and not (self.worker and self.worker.is_alive()):
            self.start()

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
                short_refs(plan["text"]) if self._inv_detail else "Load My Relics first",
                info.get("best") or "", star(info.get("price"), info.get("thin")),
                "" if ev is None else f"{ev:.1f}", alts_text,
                core.VAULTED_TEXT[info.get("vaulted")] if info else ""))
        self._reapply_sort(self.runs)
        if sel and self.runs.exists(sel[0]):
            self.runs.selection_set(sel[0])
        self._fill_run_alts()
        ready = sum(1 for _i, _r, p, _h in shown if p["status"] == "ready")
        self.lbl_runs.config(text=(f"{len(shown)} run(s): {ready} ready" + (f"   ·   {hidden} hidden" if hidden else ""))
                             if self._runs else "No runs yet - paste hosts' messages above.")
        self._fill_primes()

    def _fill_primes(self):
        """A pasted list of Primes: the relics with their parts (65 / 100 ducats), shown instead of runs."""
        primes_view = bool(self._prime_list) and not self._runs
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
            self.lbl_runs.config(text="Press  🔍 Check runs  to find the relics for these Primes.")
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
                r["ducats"] if r["ducats"] is not None else "", core.VAULTED_TEXT[r["vaulted"]]))
        self._reapply_sort(self.prime_rows)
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
            self.lbl_run_parts.config(text=f"{run['relic']}: press  🔍 Check runs  to see what's inside")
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
            self.lbl_run_alts.config(text=f"{run['relic']}: press  🔍 Check runs  to price it first")
            return
        detail = self._inv_detail or {}
        self.lbl_run_alts.config(text=f"{best} is also in {len(alts)} other relic{'s' if len(alts) != 1 else ''}"
                                 if alts else f"{best} is only in {run['relic']}")
        pct = lambda x: "" if x is None else f"{x:g}%"
        for a in alts:
            self.run_alts.insert("", "end", iid=a["relic"], tags=("ready",) if a["own"] else (), values=(
                a["relic"], a["own"] or "", self._have_text(detail.get(a["relic"], {})), pct(a["intact"]),
                pct(a["radiant"]), core.VAULTED_TEXT[a["vaulted"]]))
        self._reapply_sort(self.run_alts)

    def _run_runs(self, params, force_live=False):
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
                                      owned=owned, on_update=update, stop=self.stop_evt) if names else []
            alts = {r["relic"]: core.relics_with_part(r["best"], contents, exclude=r["relic"], owned=owned,
                                                      vaulted=vaulted) for r in rows if r.get("best")}
            missing = len({r["relic"] for r in runs if r["relic"] and r["relic"] not in contents})
            self.q.put(("runs_done", rows, missing, alts))
        except core.Stopped:
            self.q.put(("status", "Stopped - some prices shown are saved ones."))
            self.q.put(("idle",))
        except Exception as e:  # noqa: BLE001
            logger.exception("relic runs failed")
            self.q.put(("error", str(e)))

    def _build_chat_tab(self):
        tab = ttk.PanedWindow(self.nb, orient="vertical")
        self.nb.add(tab, text="  Trade Chat  ")
        top = ttk.Frame(tab)
        bar = ttk.Frame(top)
        bar.pack(fill="x", pady=(6, 2))
        ttk.Label(bar, text="List").pack(side="left")
        self.v_chat_kind = tk.StringVar(value=core.CHAT_KINDS[0])
        self.v_chat_kind.trace_add("write", lambda *_: (self._chat_kind_changed(), self._update_search_button()))
        self.v_chat_min = tk.IntVar(value=self.cfg["threshold"])
        self.v_chat_type = tk.StringVar(value=core.CHAT_TYPES[0])
        self.v_chat_vaulted = tk.StringVar(value=core.CHAT_VAULTED[0])
        self.cb_chat_kind = ttk.Combobox(bar, textvariable=self.v_chat_kind, values=core.CHAT_KINDS,
                                         state="readonly", width=22)
        self.cb_chat_kind.pack(side="left", padx=4)
        # minimum price, type and vaulted: hidden when listing rivens, where they mean nothing
        self.chat_filters = filt = ttk.Frame(bar)
        filt.pack(side="left")
        self.lbl_chat_min = ttk.Label(filt, text="at least")
        self.lbl_chat_min.pack(side="left", padx=(6, 0))
        ttk.Spinbox(filt, from_=0, to=10000, increment=5, textvariable=self.v_chat_min, width=6).pack(side="left", padx=4)
        ttk.Label(filt, text="plat").pack(side="left")
        ttk.Combobox(filt, textvariable=self.v_chat_type, values=core.CHAT_TYPES, state="readonly",
                     width=18).pack(side="left", padx=(12, 4))
        ttk.Combobox(filt, textvariable=self.v_chat_vaulted, values=core.CHAT_VAULTED, state="readonly",
                     width=15).pack(side="left", padx=4)
        # My items for sale: what to show and which type (instead of minimum / type / vaulted)
        self.chat_listing_filters = lf = ttk.Frame(bar)
        self.v_listing_show = tk.StringVar(value=core.LISTING_SHOW[0])
        self.v_listing_type = tk.StringVar(value=core.LISTING_TYPES[0])
        ttk.Combobox(lf, textvariable=self.v_listing_show, values=core.LISTING_SHOW, state="readonly",
                     width=16).pack(side="left", padx=4)
        ttk.Combobox(lf, textvariable=self.v_listing_type, values=core.LISTING_TYPES, state="readonly",
                     width=18).pack(side="left", padx=4)
        self.v_chat_order = tk.StringVar(value=core.CHAT_ORDERS[0])
        self.cb_chat_order = ttk.Combobox(bar, textvariable=self.v_chat_order, values=core.CHAT_ORDERS,
                                          state="readonly", width=18)
        self.cb_chat_order.pack(side="left", padx=4)
        self._chat_mode = "items"
        self._chat_kind = None        # the list whose Start / Between / End / order / Add prices are shown
        help_icon(bar, "Make lists to paste into trade chat, e.g.\n"
                       "• every relic with a part worth 35p+ (WTB relics)\n"
                       "• every Prime set worth 100p+\n"
                       "• every vaulted Warframe set: Prime sets · at least 0 · Warframes · Vaulted only\n\n"
                       "Type = what the part / set is for (relics: only parts of that type count).\n"
                       "Prices are your saved Steady prices; press 'Check prices' to "
                       "update them for this list. With a minimum of 0, items without a price are included.\n\n"
                       "Sellers = how many people sell the item on warframe.market (checked with the prices, "
                       "kept for a day). 'Most sellers first' puts common items at the top of the list and the "
                       "first messages, and rare ones (few sellers, fewer people to answer) at the end. "
                       "'Name (A-Z)' lists them alphabetically (Axi A2 before Axi A10).\n\n"
                       "The list is split into messages that fit trade chat (180 characters, where the game "
                       "counts every [link] as 6 extra - the Length column shows that count). Double-click a message (or "
                       "'Copy next') and paste it in game with Ctrl+V. Select items (Ctrl / Shift + click for several, "
                       "Ctrl+A for all) and press 'Leave out' or Delete "
                       "to drop them.\n\n"
                       "Custom messages: type your own, one per line - sent exactly as written (Copy / "
                       "Auto-post work the same).\n\n"
                       "My items for sale: everything else you sell on warframe.market (sets, parts, mods, "
                       "arcanes) - show only sets / parts / mods & arcanes, and only Warframes / Weapons / "
                       "Companions. '[Volt Prime] 75p', '[Galvanized Hell] R10 65p'.\n\n"
                       "My rivens for sale: the rivens you're selling on warframe.market (your name in "
                       "⚙ Settings), e.g. 'WTS [Sobek Cronican] 500p [Lanka Satiata] 200p'. The top button "
                       "becomes '⟳ Load my rivens' and reloads them. Price = buyout, or the starting price for auctions. At most 5 rivens "
                       "go in one message (trade chat's limit). Order them by "
                       "price, name or weapon type; untick 'Add prices' for names only.\n\n"
                       "Add prices: relics get your 'Pay up to' price (a Good deal - see Relic Lookup), sets "
                       "and parts their market price.").pack(side="left")

        bar2 = self.chat_bar2 = ttk.Frame(top)
        bar2.pack(fill="x", pady=(2, 6))
        ttk.Label(bar2, text="Start with").pack(side="left")
        self.v_chat_start = tk.StringVar(value="WTB")
        ttk.Entry(bar2, textvariable=self.v_chat_start, width=8).pack(side="left", padx=4)
        ttk.Label(bar2, text="Between").pack(side="left", padx=(8, 0))
        self.v_chat_sep = tk.StringVar(value="")
        e = ttk.Entry(bar2, textvariable=self.v_chat_sep, width=5)
        e.pack(side="left", padx=4)
        Tooltip(e, "What goes between items, e.g. | for '[A] 500p | [B] 200p'. Empty = just a space.")
        ttk.Label(bar2, text="End with").pack(side="left", padx=(8, 0))
        self.v_chat_end = tk.StringVar(value="")
        ttk.Entry(bar2, textvariable=self.v_chat_end, width=18).pack(side="left", padx=4)
        self.v_chat_prices = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar2, text="Add prices", variable=self.v_chat_prices).pack(side="left", padx=8)
        ttk.Label(bar2, text="Max length").pack(side="left")
        self.v_chat_len = tk.IntVar(value=core.CHAT_MAX_LEN)
        ttk.Spinbox(bar2, from_=40, to=1000, increment=10, textvariable=self.v_chat_len, width=5).pack(side="left", padx=4)
        ttk.Label(bar2, text="Max links").pack(side="left", padx=(8, 0))
        self.v_chat_links = tk.IntVar(value=0)
        sp = ttk.Spinbox(bar2, from_=0, to=50, increment=1, textvariable=self.v_chat_links, width=4)
        sp.pack(side="left", padx=4)
        Tooltip(sp, "Most item / riven links in one message (0 = no limit, just the length; the game counts "
                    "each link as 6 characters longer than it looks, and Reliquary does too). "
                    "Lower it if the game won't send messages with many links.")
        self.v_chat_fill = tk.BooleanVar(value=self.cfg.get("chat_fill", True))
        cb = ttk.Checkbutton(bar2, text="Fill last message", variable=self.v_chat_fill)
        cb.pack(side="left", padx=8)
        Tooltip(cb, "When a list needs several messages, top up the last one with items from the start of the "
                    "list - 6 rivens at 5 a message: 1-5, then 6 + 1-4. Every post is full.")
        ttk.Button(bar2, text="Put all back", command=self._chat_put_back).pack(side="right")
        ttk.Button(bar2, text="Leave out selected", command=self._chat_leave_out).pack(side="right", padx=4)
        self._load_chat_list(self.v_chat_kind.get())     # before the traces: nothing to refill yet
        for v in (self.v_chat_kind, self.v_chat_min, self.v_chat_type, self.v_chat_vaulted, self.v_chat_order,
                  self.v_listing_show, self.v_listing_type,
                  self.v_chat_start, self.v_chat_sep,
                  self.v_chat_end, self.v_chat_prices, self.v_chat_len, self.v_chat_links, self.v_chat_fill):
            v.trace_add("write", lambda *_: self._fill_chat())
        self.lbl_chat = ttk.Label(top, text="", font=("", 10, "bold"))
        self.lbl_chat.pack(anchor="w", pady=(0, 4))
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
        self.lbl_chat_msgs = ttk.Label(mbar, text="Messages", font=("", 10, "bold"))
        self.lbl_chat_msgs.pack(side="left")
        b = ttk.Button(mbar, text="⚡ Auto-post…", command=self._chat_autopost)
        b.pack(side="right", padx=(8, 0))
        Tooltip(b, "Type these messages into Warframe's trade chat for you with AutoHotkey: one key sends the "
                   "next one, another posts automatically every ~2 minutes while you watch (keys in ⚙ Settings).")
        ttk.Button(mbar, text="Copy next", command=self._chat_copy_next).pack(side="right")
        ttk.Button(mbar, text="Copy selected", command=self._chat_copy_selected).pack(side="right", padx=4)
        self.chat_msgs = self._tree(bot, CHAT_MSG_COLS, sortable=False)
        self.chat_msgs.tag_configure("over", foreground="#d9534f")
        self.chat_msgs.bind("<Double-1>", lambda e: self._chat_copy_selected())
        self.lbl_chat_last = ttk.Label(bot, text="", style="Muted.TLabel", wraplength=900, justify="left")
        self.lbl_chat_last.pack(anchor="w", pady=(4, 0))     # auto-post: the last message it sent
        tab.add(bot, weight=2)
        self._chat_excluded = set()   # chat_key()s of the rows left out of the messages
        self._chat_keys = {}          # table row -> its chat_key
        self._autopost_live = False   # once the auto-post script is started, keep its message file current
        self._autopost_last = None    # the last message it sent (core.read_autopost_last)
        self._chat_messages = []
        self._chat_next = 0
        self._chat_index = (None, None)  # (game data it was built from, relic index)

    # ---------- Stats ----------

    def _stat_choice(self):
        return next(f for f in core.STAT_FIELDS if f[1] == self.v_stat.get())

    def _maybe_refresh_stats(self):
        """Opening Stats: fetch fresh data if it's been over 30 min and nothing else is running."""
        fetched = self._stats.get("fetched")
        if fetched and time.time() - fetched < 1800:
            return
        if core.load_settings().get("aleca_token", "").strip() and not (self.worker and self.worker.is_alive()):
            self._refresh_stats()

    def _refresh_stats(self):
        if self.worker and self.worker.is_alive():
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

    def _draw_stats(self):
        c = self.stats_canvas
        p = PALETTES[current_mode()]
        c.delete("all")
        c.configure(background=p["field"])
        self._stats_pts = []
        key, label, kind = self._stat_choice()
        days = STAT_RANGES.get(self.v_stat_range.get())
        since = time.time() - days * 86400 if days else None
        points = core.merged_points(self._stats)
        last = self._stats.get("last_update") or self._stats.get("fetched")
        self.lbl_stats_updated.config(text=f"AlecaFrame data from {ago(round((time.time() - last) / 60))}"
                                      if last else "")
        W, H = max(c.winfo_width(), 300), max(c.winfo_height(), 200)

        def message(text):
            self.lbl_stats.config(text="")
            c.create_text(W / 2, H / 2, text=text, fill=p["muted"], width=W - 80, justify="center")

        if not points:
            message("No stats yet. Add your AlecaFrame public token in ⚙ Settings, then press "
                    "'Refresh from AlecaFrame'.")
            return
        series = core.stat_series(points, key, since)
        if not series:
            message(f"No {label} data for this period.")
            return

        period = self.v_stat_range.get().lower()
        sm = core.stat_summary(series, kind)
        if kind == "count":
            self.lbl_stats.config(text=f"{label}: {sm['total']:,} in the {period} · "
                                       f"{sm['per_point']:.1f} per data point on average")
        else:
            self.lbl_stats.config(text=f"{label}: {sm['now']:,} now   ·   gained +{sm['gained']:,}   ·   "
                                       f"used −{sm['used']:,}   ·   net {sm['net']:+,}   ({period})")

        left, right, top, bottom = 72, 24, 16, 34
        pw, ph = W - left - right, H - top - bottom
        t0, t1 = series[0][0], series[-1][0]
        if t1 - t0 < 3600:
            t0, t1 = t0 - 43200, t1 + 43200
        vals = [v for _t, v in series]
        lo, hi = (0, max(vals) or 1) if kind == "count" else (min(vals), max(vals))
        ticks = nice_ticks(lo, hi)
        lo, hi = ticks[0], ticks[-1]
        X = lambda t: left + (t - t0) / (t1 - t0) * pw
        Y = lambda v: top + ph - (v - lo) / ((hi - lo) or 1) * ph

        for tv in ticks:  # horizontal gridlines + value labels
            y = Y(tv)
            c.create_line(left, y, left + pw, y, fill=p["border"])
            c.create_text(left - 8, y, text=fmt_num(tv), anchor="e", fill=p["muted"])
        n = min(6, max(2, int(pw // 110)))
        for i in range(n + 1):  # date labels
            t = t0 + (t1 - t0) * i / n
            c.create_text(X(t), top + ph + 8, text=time.strftime("%d %b", time.localtime(t)),
                          anchor="n", fill=p["muted"])
        c.create_line(left, top + ph, left + pw, top + ph, fill=p["muted"])

        pts = [(X(t), Y(v), t, v) for t, v in series]
        if kind == "count":
            w = max(2, min(18, pw / max(len(pts), 1) * 0.7))
            for x, y, _t, _v in pts:
                c.create_rectangle(x - w / 2, y, x + w / 2, Y(lo), fill=p["accent"], outline="")
        else:
            if len(pts) > 1:
                c.create_line(*[xy for x, y, _t, _v in pts for xy in (x, y)], fill=p["accent"], width=2)
            for x, y, _t, _v in pts:
                c.create_oval(x - 2.5, y - 2.5, x + 2.5, y + 2.5, fill=p["accent"], outline="")
        self._stats_pts = pts
        self._stats_geom = (top, top + ph, left, left + pw)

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
        """New relic trades count in My Relics right away, before AlecaFrame's relic list catches up."""
        d = self._data
        if not d:
            return
        by_ref = self._catalogue_by_ref(d["catalogue"])
        try:
            added = core.add_trades_to_inventory(self._stats.get("trades") or [],
                                                 lambda path: self._relic_item(path, by_ref))
        except OSError as e:
            logger.warning("couldn't add trades to relics: %s", e)
            return
        if added:
            self._refresh_inventory()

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

    def _trade_since(self):
        days = STAT_RANGES.get(self.v_trade_range.get())
        return time.time() - days * 86400 if days else None

    def _fill_trades(self):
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
        relic_only = self.v_trade_show.get() == TRADE_SHOW[0]
        if relic_only:
            shown = [t for t in shown if self._wants_deal(t, relic_rows)]
        period = self.v_trade_range.get().lower()

        def items(lst):
            return ", ".join(core.item_label(n, names) + (f" x{c}" if c > 1 else "")
                             for n, c in lst if n != core.PLAT_PATH) or ""

        cell = lambda v, thin=False: "?" if v is None else star(v, thin)

        def line(t, when, who, group=False):
            """Row values, deal and relics for one trade - or for a group merged into one (group=True:
            Best part shows the relics' best parts averaged by count, not the single top part)."""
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
            values = (when, who, gave, got, f"{net:+,}" if net else "",
                      "" if not rated else cell(each and round(each, 1)), "" if not rated else cell(best, thin),
                      "" if not rated else cell(ev, ev_thin), "" if not rated else cell(ev_rad, ev_thin),
                      deal or ("?" if rated else ""))
            names_ = list(dict.fromkeys(relic_rows[p][0]["relic"] for p, _c in t["gave"] + t["got"]
                                        if p in relic_rows))
            return values, deal, names_

        stamp = lambda ts: time.strftime("%Y-%m-%d  %H:%M", time.localtime(ts))
        index = {id(t): i for i, t in enumerate(trades)}
        ratings, unpriced = [], 0          # per single trade - a group of 3 counts as 3

        def count(values, deal):
            nonlocal unpriced
            if deal:
                ratings.append(deal)
            elif values[-1] == "?":        # a relic buy whose relics aren't priced yet
                unpriced += 1
        for group in reversed(core.group_trades(shown)):  # newest first
            if len(group) == 1:
                t = group[0]
                values, deal, relics = line(t, stamp(t["ts"]), t.get("user") or "")
                count(values, deal)
                iid = f"t{index[id(t)]}"
                self._trade_rows[iid] = {"relics": relics}
                self.trades.insert("", "end", iid=iid, tags=(("deal_" + deal.lower(),) if deal else ()),
                                   values=values)
            else:
                # several trades with one person: one row with everything added up, rated as one deal;
                # the single trades sit underneath (▸)
                m = core.merge_trades(group)
                end = time.strftime("%H:%M", time.localtime(m["ts"]))
                values, deal, relics = line(m, f"{stamp(m['ts_first'])}–{end}", f"{m['user']} ({m['count']} trades)",
                                            group=True)
                gid = f"g{index[id(group[0])]}"
                self._trade_rows[gid] = {"relics": relics}
                self.trades.insert("", "end", iid=gid, open=gid in was_open,
                                   tags=(("deal_" + deal.lower(),) if deal else ()), values=values)
                for t in reversed(group):
                    v, d, r = line(t, stamp(t["ts"]), "")
                    count(v, d)
                    iid = f"t{index[id(t)]}"
                    self._trade_rows[iid] = {"relics": r}
                    self.trades.insert(gid, "end", iid=iid, tags=(("deal_" + d.lower(),) if d else ()), values=v)
        if not trades:
            self.lbl_trades.config(text="Trades: none recorded by AlecaFrame yet")
        else:
            counts = "   ·   " + ", ".join(f"{ratings.count(d)} {d.lower()}" for d in reversed(core.DEAL_LEVELS)) \
                if any(ratings) else ""
            if unpriced:
                counts += f"   ·   {unpriced} not priced yet"
            if relic_only:
                spent = sum(t["plat_out"] for t in shown)
                got_n = sum(c for t in shown for p, c in t["got"] if p in relic_rows)
                self.lbl_trades.config(text=f"Relic trades ({period}): {len(shown)}   ·   {got_n:,} relics for "
                                            f"{spent:,} plat{counts}")
            else:
                sm = core.trade_summary(trades, since)
                self.lbl_trades.config(text=f"Trades ({period}): {sm['count']}   ·   plat earned +{sm['earned']:,}   ·   "
                                            f"spent −{sm['spent']:,}   ·   net {sm['net']:+,}{counts}")
        self._reapply_sort(self.trades)
        if sel and self.trades.exists(sel[0]):
            self.trades.selection_set(sel[0])
        self.trades.yview_moveto(top)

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
        if self._chat_index[0] is not d:
            self._chat_index = (d, core.build_relic_index(d["relic_data"], d["catalogue"]))
        return core.chat_candidates(self.v_chat_kind.get(), d["catalogue"], self._chat_index[1], d["contents"],
                                    self.v_chat_type.get(), self.v_chat_vaulted.get())

    def _chat_kind_changed(self):
        """
        Switching between buying lists and your rivens: WTB <-> WTS (unless you typed your own start text),
        show only the controls and columns that apply, and keep each mode's own order and 'Add prices'.
        """
        kind = self.v_chat_kind.get()
        mode = self._chat_mode_of(kind)
        if self._chat_kind and self._chat_kind != kind:
            self._remember_chat_list()                   # the list you're leaving keeps its texts and choices
            self.save_cfg()
        if mode == self._chat_mode:
            self._load_chat_list(kind)
            return
        self._chat_mode = mode
        # what each mode shows: filters (min / type / vaulted), order, the options bar, item table or text box
        self.chat_filters.pack_forget()
        self.chat_listing_filters.pack_forget()
        self.cb_chat_order.pack_forget()
        self.chat_bar2.pack_forget()
        self.chat_items.box.pack_forget()
        self.chat_custom_box.pack_forget()
        if mode == "custom":
            self.chat_custom_box.pack(fill="both", expand=True, after=self.lbl_chat)
            self.chat_custom.focus_set()
            return
        filters = {"items": self.chat_filters, "listings": self.chat_listing_filters}.get(mode)
        if filters:
            filters.pack(side="left", after=self.cb_chat_kind)
        self.cb_chat_order.pack(side="left", padx=4, after=filters or self.cb_chat_kind)
        self.chat_bar2.pack(fill="x", pady=(2, 6), before=self.lbl_chat)
        self.chat_items.box.pack(fill="both", expand=True, after=self.lbl_chat)
        self.chat_items.configure(displaycolumns="#all" if mode == "items" else ("name", "type", "price"))
        self.cb_chat_order.config(values={"rivens": core.RIVEN_ORDERS, "listings": core.LISTING_ORDERS}
                                  .get(mode, core.CHAT_ORDERS))
        self._load_chat_list(kind)

    @staticmethod
    def _chat_mode_of(kind):
        return {core.RIVEN_KIND: "rivens", core.LISTINGS_KIND: "listings", core.CUSTOM_KIND: "custom"}.get(kind, "items")

    def _remember_chat_list(self):
        """Keep the shown list's Start / Between / End text, order and Add prices (saved in settings)."""
        if self._chat_kind and self._chat_mode_of(self._chat_kind) != "custom":
            self.cfg.setdefault("chat_lists", {})[self._chat_kind] = {
                "start": self.v_chat_start.get(), "sep": self.v_chat_sep.get(), "end": self.v_chat_end.get(),
                "order": self.v_chat_order.get(), "prices": self.v_chat_prices.get()}

    def _load_chat_list(self, kind):
        """Show a list's own texts and choices - or its defaults the first time: WTS for your rivens and
        items for sale (with prices), WTB for the rest."""
        self._chat_kind = kind
        mode = self._chat_mode_of(kind)
        if mode == "custom":
            return
        orders = {"rivens": core.RIVEN_ORDERS, "listings": core.LISTING_ORDERS}.get(mode, core.CHAT_ORDERS)
        selling = mode in ("rivens", "listings")
        saved = {"start": "WTS" if selling else "WTB", "sep": "", "end": "", "order": orders[0], "prices": selling,
                 **self.cfg.get("chat_lists", {}).get(kind, {})}
        self.v_chat_start.set(saved["start"])
        self.v_chat_sep.set(saved["sep"])
        self.v_chat_end.set(saved["end"])
        self.v_chat_order.set(saved["order"] if saved["order"] in orders else orders[0])
        self.v_chat_prices.set(bool(saved["prices"]))

    def _show_chat_messages(self, links, cap=0):
        """Items joined with your 'Between' text. cap: the game's own limit on links per message (5 for rivens),
        on top of your Max links."""
        sep = core.chat_separator(self.v_chat_sep.get())
        max_links = self._chat_int(self.v_chat_links, 0)
        if cap:
            max_links = min(max_links, cap) if max_links else cap
        self._chat_messages = core.chat_messages(links, self.v_chat_start.get(), self.v_chat_end.get(),
                                                 self._chat_int(self.v_chat_len, core.CHAT_MAX_LEN), sep, max_links,
                                                 fill=self.v_chat_fill.get())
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
        if self.v_chat_kind.get() == core.CUSTOM_KIND:
            self.chat_msgs.delete(*self.chat_msgs.get_children())
            self._fill_chat_custom()

    def _fill_chat_custom(self):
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
                name, r["type"], "", "" if r["price"] is None else r["price"], "", "", ""))
        self._reapply_sort(self.chat_items)
        prices = self.v_chat_prices.get()   # '[Volt Prime] 75p [Mag Prime Blueprint] 34p' or names only
        self._show_chat_messages([core.listing_link(r, prices) for r in rows])
        if not user:
            text = f"Add your warframe.market name in ⚙ Settings, then press  {CHAT_LOAD_LISTINGS}."
        elif not saved:
            text = f"Press  {CHAT_LOAD_LISTINGS}  to get {user}'s listings from warframe.market."
        else:
            mins = round((time.time() - saved.get("ts", 0)) / 60)
            total = len(saved.get("items") or [])
            text = (f"{len(rows)} of {total} items for sale by {saved.get('user')}, from warframe.market {ago(mins)}"
                    + (f"   ·   {len(left_out)} left out" if left_out else ""))
        self.lbl_chat.config(text=text)

    def _fill_chat_rivens(self):
        saved = core.load_my_rivens()
        user = core.load_settings().get("wfm_user", "").strip()
        rivens = core.sort_rivens(saved.get("rivens") or [], self.v_chat_order.get())
        left_out = [r for r in rivens if chat_key(r) in self._chat_excluded]
        rivens = [r for r in rivens if chat_key(r) not in self._chat_excluded]
        for i, r in enumerate(rivens):
            self._chat_keys[f"c{i}"] = chat_key(r)
            self.chat_items.insert("", "end", iid=f"c{i}", values=(
                r["name"], r.get("type") or "Riven", "", "" if r["price"] is None else r["price"], "", "", ""))
        self._reapply_sort(self.chat_items)
        cap = core.RIVEN_MAX_LINKS     # trade chat takes at most 5 riven links per message
        if self.v_chat_prices.get():   # [Sobek Cronican] 500p [Lato Acri-tox] 90p
            self._show_chat_messages([core.riven_link(r) for r in rivens], cap=cap)
        else:                          # [Sobek Cronican] [Lato Acri-tox]
            self._show_chat_messages([r["link"] for r in rivens], cap=cap)
        if not user:
            text = f"Add your warframe.market name in ⚙ Settings, then press  {CHAT_LOAD_RIVENS}."
        elif not saved:
            text = f"Press  {CHAT_LOAD_RIVENS}  to get {user}'s rivens from warframe.market."
        else:
            mins = round((time.time() - saved.get("ts", 0)) / 60)
            text = (f"{len(rivens)} rivens for sale by {saved.get('user')}, from warframe.market {ago(mins)}"
                    + (f"   ·   {len(left_out)} left out" if left_out else ""))
        self.lbl_chat.config(text=text)

    def _fill_chat(self):
        self.chat_items.delete(*self.chat_items.get_children())
        self._chat_keys = {}
        self.chat_msgs.delete(*self.chat_msgs.get_children())
        kind = self.v_chat_kind.get()
        if kind == core.RIVEN_KIND:
            return self._fill_chat_rivens()
        if kind == core.CUSTOM_KIND:
            return self._fill_chat_custom()
        if kind == core.LISTINGS_KIND:
            return self._fill_chat_listings()
        self.lbl_chat_min.config(text="at least" if kind == core.CHAT_KINDS[0] else "worth at least")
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
                "?" if r["sellers"] is None else r["sellers"], core.VAULTED_TEXT[r["vaulted"]]))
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
                             + (f"   ·   {uncounted} without a seller count - press 🔍 Check prices" if uncounted else ""))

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
        """What to write in game chat: [Axi A1 Relic], [Ash Prime] (a set), [Ash Prime Systems], [Octavia Prime] BP."""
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
        m.add_command(label=f"Copy all {len(shown)} shown", command=lambda: self._copy("\n".join(shown), "the list"))
        m.add_command(label=f"Copy all {len(shown)} shown as chat links",
                      command=lambda: self._copy(links(shown), "the list"))
        m.add_command(label=f"Send all {len(shown)} shown to Trade Chat…",
                      command=lambda: self._send_to_chat(shown, tree))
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
        farm_only = tree is self.parts and self.v_farm_only.get()
        self._chat_excluded = set()
        self.v_chat_kind.set(kind)
        self.v_chat_type.set(core.CHAT_TYPES[0])
        self.v_chat_vaulted.set(core.CHAT_VAULTED[2] if farm_only else core.CHAT_VAULTED[0])
        self.v_chat_min.set(int(min(prices)) if prices else 0)
        cands = self._chat_candidates()
        if cands is None:
            return False
        d = self._data
        rows = core.chat_rows(cands, core.load_cache(d["platform"]), self.cfg["by"], self._chat_int(self.v_chat_min, 0))
        bare = lambda r: r["name"][:-len(" Relic")] if r["name"].endswith(" Relic") else r["name"]
        wanted = set(names)
        self._chat_excluded = {chat_key(r) for r in rows if bare(r) not in wanted}
        self.nb.select(TAB_CHAT)                            # Trade Chat
        self._tab_changed()
        self._fill_chat()
        kept = len(rows) - len(self._chat_excluded)
        self.v_status.set(f"Trade Chat: {kind}, at least {self.v_chat_min.get()}p - {kept} items, the same as "
                          f"you were looking at ({len(self._chat_excluded)} others left out - Put all back shows them).")
        return True

    def _send_to_custom(self, names):
        """Into Trade Chat's Custom messages, split into chat-sized messages of links - for DMs or trade chat."""
        msgs = core.chat_messages([self._item_link(n) for n in names], start="", end="")
        old = self.chat_custom.get("1.0", "end").strip()
        if old and not messagebox.askyesno("Send to Trade Chat", "Replace your Custom messages with these "
                                           f"{len(names)} items ({len(msgs)} message{'s' if len(msgs) != 1 else ''})?"):
            return
        self.chat_custom.delete("1.0", "end")
        self.chat_custom.insert("1.0", "\n".join(msgs))
        self.v_chat_kind.set(core.CUSTOM_KIND)
        self._chat_custom_changed(force=True)
        self.save_cfg()
        self.nb.select(TAB_CHAT)                            # Trade Chat
        self._tab_changed()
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
        path = core.write_autopost_script(self.cfg.get("autopost_keys"))
        core.set_autopost_owner(os.getpid())  # the script closes itself when this Reliquary closes
        if not self._autopost_live:
            self.after(2000, self._poll_autopost)
        self._autopost_live = True
        self.v_status.set(f"Auto-post: {len(ok)} messages ready - {keys['next']} sends the next one, "
                          f"{keys['auto']} = automatic, {keys['quit']} = quit.")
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
        if self.worker and self.worker.is_alive():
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
            log(f"Checking {len(todo)} of {len(items)} prices for this list (~{len(todo) * core.DELAY / 60:.1f} min)...")
            t0 = time.time()
            core.fetch_prices(todo, c["platform"], cache, progress=lambda d, n: self.q.put(("progress", d, n, t0)),
                              stop=self.stop_evt, by=c["by"])
            # then how many people sell each item that made the list (kept for a day)
            rows = core.chat_rows(cands, core.load_cache(c["platform"]), c["by"], min_price)
            pop, now = core.load_popularity(c["platform"]), time.time()
            slugs = [r["slug"] for r in rows if r.get("slug") and core.popularity_stale(pop.get(r["slug"]), now)]
            if slugs:
                log(f"Counting sellers for {len(slugs)} items (~{len(slugs) * core.DELAY / 60:.1f} min)...")
                t0 = time.time()
                core.fetch_popularity(slugs, c["platform"], progress=lambda d, n: self.q.put(("progress", d, n, t0)),
                                      stop=self.stop_evt)
            self.q.put(("chat_priced",))
            self.q.put(("status", f"Prices and sellers checked for this list ({len(todo)} prices, "
                                  f"{len(slugs)} seller counts updated)."))
        except core.Stopped:
            self.q.put(("chat_priced",))
            self.q.put(("status", "Stopped."))
        except Exception as e:  # noqa: BLE001
            logger.exception("chat list prices failed")
            self.q.put(("status", f"Couldn't check prices: {e}"))
        self.q.put(("idle",))

    # ----- what's inside a trade's relics

    def _on_trade_select(self):
        sel = self.trades.selection()
        relics = self._trade_rows.get(sel[0], {}).get("relics", []) if sel else []
        self.trade_parts.delete(*self.trade_parts.get_children())
        self._trade_part_row = None
        if not relics:
            self.cb_trade_relic.pack_forget()
            self.lbl_trade_parts.config(text="No relics in this trade" if sel else
                                        "Click a trade to see what's inside its relics")
            return
        self.cb_trade_relic.config(values=relics)
        if len(relics) > 1:
            if not self.cb_trade_relic.winfo_manager():
                self.cb_trade_relic.pack(side="left", padx=8)
        else:
            self.cb_trade_relic.pack_forget()
        self.v_trade_relic.set(relics[0])
        self._show_trade_relic()

    def _show_trade_relic(self):
        relic = self.v_trade_relic.get()
        row = self._history_report([relic]).get(relic)
        if row:
            self._show_trade_parts(row)
        else:
            self.lbl_trade_parts.config(text=f"Inside {relic}  (loading...)")
        if relic not in self._trade_live and not (self.worker and self.worker.is_alive()):
            self._trade_live.add(relic)
            self._begin()
            self.worker = threading.Thread(target=self._run_history_parts, args=(relic, "trade_parts"), daemon=True)
            self.worker.start()

    def _show_trade_parts(self, row):
        self._trade_part_row = row
        self.trade_parts.delete(*self.trade_parts.get_children())
        self.lbl_trade_parts.config(text=f"Inside {row['relic']}  (double-click a part to open it on warframe.market)")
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
        rows = []
        for i in self.trades.get_children(""):
            rows.append([self.trades.set(i, c[0]) for c in TRADE_COLS])
            for k in self.trades.get_children(i):   # a group's single trades, marked with "  └"
                rows.append(["  └ " + self.trades.set(k, "when")] + [self.trades.set(k, c[0]) for c in TRADE_COLS[1:]])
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

    def _price_trades(self):
        """Fetch prices for the relics and prime parts in the trades currently listed (background)."""
        if self.worker and self.worker.is_alive():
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
            for t in trades:
                if t["plat_in"]:
                    continue                                   # sales aren't valued
                found = {p: self._relic_item(p, by_ref) for p, _c in t["gave"] + t["got"]}
                if not any(found.values()):
                    continue                                   # only trades with relics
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
            if relics:
                log(f"Checking prices for {len(relics)} relics in your trades...")
                core.lookup_relics(relics, contents, catalogue, self.cfg["platform"], self.cfg["by"], reuse,
                                   on_update=lambda rows, d, n: prog(d, n), stop=self.stop_evt)
            cache, now = core.load_cache(self.cfg["platform"]), time.time()
            stale = [it for it in parts.values()
                     if core.decide(cache.get(it["slug"]), self.cfg["by"], 0, float("inf"), float("inf"),
                                    reuse * 60, now) == "fetch"]
            if stale:
                log(f"Checking prices for {len(stale)} prime parts in your trades...")
                core.fetch_prices(stale, self.cfg["platform"], cache, progress=prog, stop=self.stop_evt,
                                  by=self.cfg["by"])
            self.q.put(("trades_priced",))
            self.q.put(("status", "Trade values updated."))
        except core.Stopped:
            self.q.put(("status", "Stopped."))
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
            self._sync_job = self.after(int(mins * 60_000), self._auto_sync)

    def _auto_sync(self):
        """Every N minutes while open: grab stats quietly (own thread, a different site from the price checks)."""
        self._sync_job = None
        tok = core.load_settings().get("aleca_token", "").strip()
        if tok and not self._stats_syncing:
            self._stats_syncing = True

            def work():
                try:
                    self.q.put(("stats", core.fetch_aleca_stats(tok)))
                except Exception as e:  # noqa: BLE001
                    logger.info("auto stats sync skipped: %s", e)
                finally:
                    self._stats_syncing = False
            self._sync_thread = threading.Thread(target=work, daemon=True)
            self._sync_thread.start()
        self._schedule_stats_sync()

    def _stats_hover(self, e):
        c = self.stats_canvas
        c.delete("hover")
        if not self._stats_pts:
            return
        i = min(range(len(self._stats_pts)), key=lambda k: abs(self._stats_pts[k][0] - e.x))
        x, y, t, v = self._stats_pts[i]
        p = PALETTES[current_mode()]
        y0, y1, x0, x1 = self._stats_geom
        c.create_line(x, y0, x, y1, fill=p["muted"], dash=(3, 3), tags="hover")
        c.create_oval(x - 5, y - 5, x + 5, y + 5, outline=p["accent"], width=2, tags="hover")
        _key, _label, kind = self._stat_choice()
        text = f"{time.strftime('%a %d %b %H:%M', time.localtime(t))}\n{v:,}"
        if kind == "balance" and i > 0:
            text += f"  ({v - self._stats_pts[i - 1][3]:+,})"
        anchor = "w" if x < (x0 + x1) / 2 else "e"
        tx = x + 10 if anchor == "w" else x - 10
        item = c.create_text(tx, max(y0 + 18, y - 22), text=text, anchor=anchor, fill=p["fg"], tags="hover")
        bbox = c.bbox(item)
        if bbox:
            c.create_rectangle(bbox[0] - 5, bbox[1] - 3, bbox[2] + 5, bbox[3] + 3, fill=p["tip_bg"],
                               outline=p["border"], tags="hover")
            c.tag_raise(item)

    def _build_status(self):
        f = self.status_bar = ttk.Frame(self, padding=(10, 6))
        # packed before the tabs so it keeps its space: otherwise a short window squeezes it (and the
        # progress bar) out of sight and there's no sign a search is running
        f.pack(fill="x", side="bottom", before=self.nb)
        ttk.Separator(self, orient="horizontal").pack(fill="x", side="bottom", before=f)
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
        Tooltip(exp, "Save the list on this tab as a CSV file (opens in Excel / Google Sheets).")
        self.lbl_platform = ttk.Label(f, style="Muted.TLabel")
        self.lbl_platform.pack(side="right", padx=8)
        self.refresh_platform_label()
        self.lbl_update = ttk.Label(f, text="", style="Help.TLabel", cursor="hand2")
        self.lbl_update.pack(side="right", padx=8)
        self.pb = ttk.Progressbar(f, mode="determinate", length=180)   # shown while something runs
        self.v_status = tk.StringVar(value="Type a minimum price and press  🔍 Find parts  at the top. "
                                           "The first search takes a few minutes; later ones are much faster.")
        self.lbl_status = ttk.Label(f, textvariable=self.v_status)
        self.lbl_status.pack(side="left", padx=8)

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
        threading.Thread(target=work, daemon=True).start()

    def _tab(self):
        if "nb" not in self.__dict__:                    # while the toolbar is built: Prime Parts
            return 0
        return self.nb.index(self.nb.select())

    def _parts_tab_active(self):
        return self._tab() == TAB_PARTS

    def _threshold_changed(self):
        if self._parts_tab_active() or self._mine_tab_active():  # the tabs the minimum applies to
            self._nudge_search()

    def _mine_tab_active(self):
        return self._tab() == TAB_MINE

    def _lookup_tab_active(self):
        return self._tab() == TAB_LOOKUP

    def _history_tab_active(self):
        """History is a window now (My Relics > History…): True while it's open."""
        return self.history is not None

    def _stats_tab_active(self):
        return self._tab() == TAB_STATS

    def _trades_tab_active(self):
        return self._tab() == TAB_TRADES

    def _chat_tab_active(self):
        return self._tab() == TAB_CHAT

    def _runs_tab_active(self):
        return self._tab() == TAB_RUNS

    def _tab_changed(self):
        self._update_search_button()
        if self._history_tab_active():
            self._fill_history()
        if self._stats_tab_active():
            self._pack_filters()
            self._draw_stats()
            self._maybe_refresh_stats()
            return
        if self._trades_tab_active():
            self._fill_trades()
            self._maybe_refresh_stats()
        if self._chat_tab_active():
            self._fill_chat()
        self._pack_filters()
        if self._lookup_tab_active():
            self.lookup_entry.focus_set()

    def _pack_filters(self):
        """(Re)place 'Worth at least [40] plat' before the big button - only on Prime Parts and My Relics.
        Packed after every button, so in a narrow window it squeezes first instead of a button disappearing."""
        self.thr_frame.pack_forget()
        if not (self._parts_tab_active() or self._mine_tab_active()):
            return
        # the big button is hidden on Relic Lookup, and Tk can't place things before a hidden widget
        anchor = self.b_search if self.b_search.winfo_manager() else self.b_stop
        self.thr_frame.pack(side="left", before=anchor)

    # ---------- inventory ----------

    def _inventory_rows(self, totals):
        """My Relics rows for `totals` from saved prices (instant, no requests)."""
        d = self._data
        if d:
            return core.relic_report(totals, d["contents"], d["catalogue"], d["platform"], self.cfg["by"],
                                     self.cfg["threshold"])
        # item list not loaded yet: show what we own, prices fill in once it is
        return [dict(relic=r, qty=q, known=True, best=None, price=None, rarity="", thin=False, ev_intact=None,
                     ev_radiant=None, ev_thin=False, vaulted=None, qualifies=False, parts=[])
                for r, q in sorted(totals.items(), key=lambda kv: core.relic_sort_key(kv[0]))]

    def _refresh_inventory(self):
        """Redraw My Relics from the current relic list and saved prices."""
        totals, self._inv_detail, ts, source = core.current_inventory()
        self.mine_rows = self._inventory_rows(totals) if totals else []
        if ts:
            mins = round((time.time() - ts) / 60)
            note = "" if self._inv_detail else " · refinements unknown - press 'Get from AlecaFrame'"
            self.lbl_inv.config(text=f"{len(totals)} kinds, {sum(totals.values())} relics · from "
                                     f"{source or 'your list'}, {ago(mins)}{note}")
        else:
            self.lbl_inv.config(text="No relics yet - press 'Get from AlecaFrame'.")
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
            messagebox.showwarning("Open file", "No relic names found in that file "
                                                "(looking for things like 'Axi A1' or 'Lith G1 x3').")
            return
        if not messagebox.askyesno("Open file", f"Found {len(owned)} kinds of relic ({sum(owned.values())} total)."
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
            return messagebox.showinfo("Share my relics", "No relics yet - press 'Get from AlecaFrame' first.")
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
        if self.worker and self.worker.is_alive():
            return
        if not core.current_inventory()[0]:
            return messagebox.showinfo("Compare", "Load your own relics first ('Get from AlecaFrame').")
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
                core.VAULTED_TEXT[r["vaulted"]]))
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
                                "No AlecaFrame? On My Relics, 'Open file…' loads a list instead "
                                "(one relic per line, e.g. Axi A1 x3).")
            SettingsDialog(self)
        return tok

    def _aleca_now(self):
        if self.worker and self.worker.is_alive():
            return
        tok = self._token()
        if tok:
            self._begin()
            self.worker = threading.Thread(target=self._run_aleca_only, args=(tok,), daemon=True)
            self.worker.start()

    def _run_aleca_only(self, tok):
        try:
            totals, detail, source, when = self._aleca_relics(tok, log=lambda m: self.q.put(("status", m)))
            core.save_inventory_text(core.owned_to_text(totals, detail))  # also used by the command line
            entry = self._record_history(totals, detail, source, note_later=False, now=when)
            self.q.put(("inventory",))
            self._sync_stats(tok)
            self.q.put(("status", f"Got {sum(totals.values())} relics ({len(totals)} kinds) from AlecaFrame"
                                  f"{self._history_note(entry)}."))
            self.q.put(("idle",))
        except Exception as e:  # noqa: BLE001
            logger.exception("AlecaFrame import failed")
            self.q.put(("error", str(e)))

    # ---------- AlecaFrame's saved inventory (lastData.dat) ----------

    def _watch_aleca_dat(self):
        """Every DAT_CHECK_MS while open, if turned on in Settings: read lastData.dat when AlecaFrame changed it."""
        self.check_aleca_dat()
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
                                             now=got["mtime"])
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
                return got["totals"], got["detail"], "AlecaFrame file", got["mtime"]
            except Exception as e:  # noqa: BLE001
                logger.warning("lastData.dat not read, using AlecaFrame's API: %s", e)
        totals, detail = core.fetch_aleca_relics(token, log=log)
        return totals, detail, "AlecaFrame", None

    def _on_close(self):
        try:
            if self.trade_watch is not None:
                self.stop_trade_watch()
            self.save_cfg()
            if self._autopost_live:
                core.clear_autopost_owner()  # the auto-post script notices and closes too
        finally:
            self.destroy()

    # ---------- Trade watch ----------

    def toggle_trade_watch(self):
        if sys.platform != "win32" and self.trade_watch is None:
            messagebox.showinfo("Trade watch", "Trade watch only works on Windows - it uses Windows' text "
                                               "recognition to read the screen.")
            return
        if self.trade_watch is not None:
            self.stop_trade_watch()
        elif not self.cfg.get("watch_area"):
            self.pick_watch_area(then_start=True)           # first time: where to look
        else:
            self.start_trade_watch()

    def start_trade_watch(self):
        if self.trade_watch is None:
            self.trade_watch = TradeWatch(self)
            self.b_watch.config(text="👁 Trade watch: on", style="Accent.TButton")

    def stop_trade_watch(self):
        tw, self.trade_watch = self.trade_watch, None
        if tw is not None:
            tw.close()
        self.b_watch.config(text="👁 Trade watch", style="TButton")

    def pick_watch_area(self, then_start=False):
        """Hide Reliquary, let the user drag a box over the game, remember it."""
        self.iconify()
        if self.trade_watch is not None:
            self.trade_watch.withdraw()
            self.trade_watch.hide_tags()

        def done(area):
            self.deiconify()
            if self.trade_watch is not None:
                self.trade_watch.deiconify()
                self.trade_watch.lines = None                # read the new area afresh
                self.trade_watch.found = []
            if area:
                self.cfg["watch_area"] = list(area)
                self.save_cfg()
                self.v_status.set(f"Trade watch reads a {area[2]}×{area[3]} area at ({area[0]}, {area[1]}).")
                if then_start:
                    self.start_trade_watch()
        self.after(300, lambda: AreaPicker(self, done))     # give the window time to get out of the way

    # ---------- worker ----------

    def start(self, force_live=False):
        if self.worker and self.worker.is_alive():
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
        if self._stats_tab_active() or self._trades_tab_active():
            self._refresh_stats()
            return
        if self._chat_tab_active():
            self._chat_check_prices()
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
            self.worker = threading.Thread(target=self._run_runs, args=(params, force_live), daemon=True)
            self.worker.start()
            return
        if self._lookup_tab_active():
            query = self.v_lookup.get().strip()
            if not query:
                messagebox.showinfo("Relic Lookup", "Type a relic, e.g. C6 or Axi C6.")
                return
            self._begin()
            self._worker_kind, self._last_lookup_query = "lookup", query
            self.last_params = params
            self.worker = threading.Thread(target=self._run_lookup, args=(params, query, force_live), daemon=True)
            self.worker.start()
            return
        owned, token = None, None
        if self._mine_tab_active():
            params["include_sets"] = False
            if c["aleca_auto"]:
                token = self._token()
                if not token:
                    return
                owned = {}
            else:
                owned = core.current_inventory()[0]
                if not owned:
                    messagebox.showinfo("My Relics", "No relics yet - press 'Get from AlecaFrame' first "
                                                     "(or 'Open file…' if you don't use AlecaFrame).")
                    return
        self._begin()
        self.last_params = params
        self.worker = threading.Thread(target=self._run, args=(params, owned, token), daemon=True)
        self.worker.start()

    def _begin(self):
        self.stop_evt.clear()
        self._worker_kind = None
        self.b_search.config(state="disabled")
        self.b_lookup.config(state="disabled")
        self.b_stop.config(state="normal")
        self.b_stop.pack(side="left", padx=(6, 0))
        self.pb.config(value=0, maximum=1)
        self.pb.pack(side="left", before=self.lbl_status)

    def stop(self):
        self.stop_evt.set()
        self.v_status.set("Stopping...")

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

    def _run_lookup(self, params, query, force_live=False):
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
                                      on_update=update, stop=self.stop_evt)
            self.q.put(("lookup_done", rows, query, force_live))
        except core.Stopped:
            self.q.put(("status", "Stopped - some prices shown are saved ones (see 'Checked')."))
            self.q.put(("idle",))
        except Exception as e:  # noqa: BLE001
            logger.exception("relic lookup failed")
            self.q.put(("error", str(e)))

    def _run(self, params, owned, token=None):
        log = lambda m: self.q.put(("status", m))
        try:
            if token:
                totals, detail, source, when = self._aleca_relics(token, log)
                core.save_inventory_text(core.owned_to_text(totals, detail))
                self._record_history(totals, detail, source, now=when)
                self.q.put(("inventory",))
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
                                 stop=self.stop_evt, progress=prog, below=below, preview=preview)
                self.q.put(("done", rows, below))
            else:
                report = lambda: core.relic_report(owned, contents, catalogue, params["platform"],
                                                   params["by"], params["threshold"])
                core.scan(**params, catalogue=catalogue, log=log, stop=self.stop_evt, progress=prog,
                          only_names=core.owned_part_names(owned, contents),
                          preview=lambda *_: self.q.put(("mine_preview", report())))   # saved prices first
                rows = core.relic_report(owned, contents, catalogue, params["platform"],
                                         params["by"], params["threshold"])
                self.q.put(("mine_done", rows))
        except core.Stopped:
            logger.info("search stopped by user")
            self.q.put(("stopped",))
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
                        else:
                            tw.on_error(msg[1])
                elif kind == "update":
                    info = msg[1]
                    self.lbl_update.config(text=f"⬆ Version {info['version']} available")
                    self.lbl_update.bind("<Button-1>", lambda e, i=info: UpdateDialog(self, i))
                    if self.cfg.get("skip_version") != info["version"]:
                        UpdateDialog(self, info)
                elif kind == "update_progress":
                    if self.update_dlg is not None:
                        self.update_dlg.progress(msg[1], msg[2])
                elif kind == "update_ready":
                    self._install_update(msg[1])
                elif kind == "update_failed":
                    if self.update_dlg is not None:
                        self.update_dlg.failed(msg[1])
                elif kind == "chat_priced":
                    if self._chat_tab_active():
                        self._fill_chat()
                elif kind == "trades_priced":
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
                    self._stats = msg[1]
                    self._trades_to_relics()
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
                    if self.rows or self.rows_below:
                        self._fill_parts()                # the Have column
                    if announce:
                        self.v_status.set(f"Inventory from AlecaFrame's file: {sum(got['totals'].values())} relics, "
                                          f"{sum(got['parts'].values())} prime parts{self._history_note(entry)}.")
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
                elif kind == "data_ready":
                    self._trades_to_relics()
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
                    self._refresh_inventory()
                elif kind == "history":
                    if msg[2]:
                        self._pending_note = self._history_note(msg[1])  # shown with the next result message
                    if self._history_tab_active():
                        self._fill_history()
                elif kind == "idle":
                    self._finish()
                elif kind == "progress":
                    d, t, t0 = msg[1:]
                    self.pb.config(maximum=t, value=d)
                    eta = (time.time() - t0) / d * (t - d) if d else 0
                    left = f"{eta / 60:.0f} min" if eta >= 90 else f"{eta:.0f} s"
                    lead = "Showing saved prices - updating" if self._showing_saved else "Checking prices:"
                    self.v_status.set(f"{lead} {d} of {t}  (about {left} left)")
                elif kind == "parts_preview":                    # saved prices while live ones load
                    self.rows, self.rows_below = msg[1], msg[2]
                    self._showing_saved = True
                    self._fill_parts()
                elif kind == "mine_preview":
                    self.mine_rows = msg[1]
                    self._showing_saved = True
                    self._fill_mine()
                elif kind == "done":
                    self.rows, self.rows_below = msg[1], msg[2] if len(msg) > 2 else []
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
                        self.v_status.set(f"Showing saved prices - updating {msg[2] + 1} of {msg[3]}...")
                elif kind == "lookup_update":
                    self.lookup_rows, query, done, total = msg[1], msg[2], msg[3], msg[4]
                    self._fill_lookup()
                    if total and done < total:
                        self.v_status.set(f"Showing saved prices - updating {done + 1} of {total}...")
                elif kind == "lookup_done":
                    self.lookup_rows, query = msg[1], msg[2]
                    live = len(msg) > 3 and msg[3]
                    self._fill_lookup()
                    if not self.lookup_rows:
                        self.v_status.set(f"No relic matches '{query}'.")
                    else:
                        oldest = max((p["age_min"] or 0 for r in self.lookup_rows for p in r["parts"]), default=0)
                        note = ("all prices live" if live or oldest < 1 else
                                f"some prices from {ago(oldest)} - ↻ Refresh prices for live ones")
                        self.v_status.set(f"{len(self.lookup_rows)} relic(s) match '{query}' ({note}).")
                    self._finish()
                elif kind == "mine_done":
                    self.mine_rows = msg[1]
                    self._inv_detail = core.current_inventory()[1]
                    hits = sum(r["qualifies"] for r in self.mine_rows)
                    self.v_status.set(f"{hits} of your {len(self.mine_rows)} kinds of relic have a part worth "
                                      f"at least {self.last_params['threshold']} plat{self._pending_note}.")
                    self._pending_note = ""
                    self._fill_mine()
                    self._finish()
                elif kind == "stopped":
                    self.v_status.set("Stopped. Prices checked so far are saved, so the next search picks up "
                                      "where this one left off.")
                    self._finish()
                elif kind == "error":
                    self.v_status.set("Something went wrong - see the message.")
                    messagebox.showerror("Problem", msg[1])
                    self._finish()
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _finish(self):
        self._showing_saved = False
        self.b_search.config(state="normal")
        self.b_lookup.config(state="normal")
        self.b_stop.config(state="disabled")
        self.b_stop.pack_forget()
        self.pb.config(value=0)
        self.pb.pack_forget()

    # ---------- Prime Parts ----------

    def _visible_rows(self):
        f = self.v_filter.get().lower().strip()
        out = [r for r in self.rows if f in r["name"].lower()]
        if f:                                    # searching: parts under "Worth at least" too, greyed
            out += sorted((r for r in self.rows_below if f in r["name"].lower()),
                          key=lambda r: r.get(self.last_params.get("by", "steady") if self.last_params else "steady") or 0,
                          reverse=True)
        if self.v_farm_only.get():
            out = [r for r in out if r["farmable"]]
        return out

    def _fill_parts(self):
        sel = self.parts.selection()
        self.parts.delete(*self.parts.get_children())
        fmt = lambda v: "" if v is None else v
        rows = self._visible_rows()
        owned = core.current_inventory()[0] or {}
        parts_had = core.my_parts()
        minimum = (self.last_params or {}).get("threshold") or 0
        self.parts._why = {r["slug"]: (r.get("outlook") or ("", ""))[1] for r in rows}
        for r in rows:
            ratio = (r.get("steady") or 0) / minimum if minimum else None
            tag = "below" if r in self.rows_below else ("high" if ratio and ratio >= HIGH_RATIO else "")
            have = sum(owned.get(x["relic"], 0) for x in r["relics"])
            self.parts.insert("", "end", iid=r["slug"], tags=(tag,) if tag else (),
                              values=(r["name"], star(r.get("steady"), r.get("thin_steady")),
                                      f"{ratio:.1f}×" if ratio else "",
                                      trend_text(r.get("trend")), (r.get("outlook") or ("",))[0],
                                      fmt(r.get("n_steady")), have or "", parts_had.get(r["name"]) or "",
                                      fmt(r["ducats"]), core.VAULTED_TEXT[r["vaulted"]], ago(r["age_min"])))
        under = sum(r in self.rows_below for r in rows)
        self.lbl_count.config(text=f"{len(rows)} parts" + (f" ({under} under the minimum, grey)" if under else ""))
        if sel and self.parts.exists(sel[0]):
            self.parts.selection_set(sel[0])
        else:
            self._fill_relics()

    def _selected_row(self):
        sel = self.parts.selection()
        return next((r for r in self.rows + self.rows_below if r["slug"] == sel[0]), None) if sel else None

    def _fill_relics(self):
        self.relics.delete(*self.relics.get_children())
        r = self._selected_row()
        if not r:
            self.lbl_part.config(text="Click a part to see which relics drop it")
            return
        self.lbl_part.config(text=r["name"])
        for e in r["relics"]:
            if self.v_hide_vaulted.get() and e["vaulted"] is not False:
                continue
            status = core.VAULTED_TEXT[e["vaulted"]]
            tag = "vaulted" if e["vaulted"] else ("farmable" if e["vaulted"] is False else "")
            rad = "" if e["radiant"] is None else f"{e['radiant']:g}%"
            self.relics.insert("", "end", tags=(tag,),
                               values=(e["relic"], e["rarity"], f"{e['intact']:g}%", rad, status))

    def _open_market(self, _e):
        row = self._selected_row()
        if row:
            webbrowser.open(row["url"])

    # ---------- My Relics ----------

    def _mine_visible(self, ignore_worth=False):
        """Inventory rows after the filter box (relic name, code, or part / frame name) and the tick box."""
        rows = self.mine_rows
        f = self.v_mine_filter.get().strip()
        self._mine_matches = {}
        # typing a search shows every match, worth the minimum or not (those stay highlighted), like Prime Parts
        if self.v_only_worth.get() and not ignore_worth and not f:
            # hide what's priced and falls short; relics not priced yet stay (before the first search
            # that's all of them - an empty list would look broken)
            rows = [r for r in rows if r["qualifies"] or r["price"] is None]
        ref = self.v_refine.get()
        if ref in REFINEMENTS:
            detail = self._inv_detail or {}
            rows = [r for r in rows if detail.get(r["relic"], {}).get(ref, 0) > 0]
        if not f:
            return rows
        fl = f.lower()
        named = set()
        if self._data:  # "chroma", "axi chroma", "a1" ... same search as Relic Lookup, within what you own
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
        self.mine._why = {r["relic"]: self._relic_why(r) for r in rows}
        cols = [c[0] for c in MINE_COLS]
        self.mine.configure(displaycolumns=cols if self._mine_matches else [c for c in cols if c != "match"])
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
                        star(r["ev_radiant"], r["ev_thin"]), core.VAULTED_TEXT[r["vaulted"]])
                tag = "hit" if r["qualifies"] else ""
            self.mine.insert("", "end", iid=r["relic"], tags=(tag,) if tag else (), values=vals)
        ref = self.v_refine.get()
        ref = ref if ref in REFINEMENTS else None

        def count(rs, at=None):
            """'106 kinds, 346 relics' - relics counted at one refinement when filtering by it."""
            n = sum(detail.get(r["relic"], {}).get(at, 0) if at else r["qty"] for r in rs)
            kinds = f"{len(rs):,} kind" + ("" if len(rs) == 1 else "s")
            return f"{kinds}, {n:,} {at + ' ' if at else ''}relic" + ("" if n == 1 else "s")

        # same filters as the table (refinement, search), whether or not the tick box is on
        hits = [r for r in self._mine_visible(ignore_worth=True) if r["qualifies"]]
        searching = bool(self.v_mine_filter.get().strip())
        worth = "" if self.v_only_worth.get() and not searching else f"  ·  {len(hits):,} worth {self.cfg['threshold']}+"
        self.lbl_mine.config(text=f"{count(rows, ref)} shown{worth}" if self.mine_rows else "")
        if sel and self.mine.exists(sel[0]):
            self.mine.selection_set(sel[0])
        self._fill_contents()

    def _selected_mine_row(self):
        sel = self.mine.selection()
        return next((x for x in self.mine_rows if x["relic"] == sel[0]), None) if sel else None

    def _toggle_pane(self, key, paned, pane, on, refill):
        """Show / hide a bottom pane (My Relics' contents, Relic Runs' details); remembered."""
        self.cfg[key] = on
        self.save_cfg()
        if on:
            paned.add(pane, weight=2)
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

    # ---------- Relic Lookup ----------

    def _fill_lookup(self):
        """Redraw the lookup table, keeping the selected relic selected (it's redrawn as prices arrive)."""
        sel = self.lookup.selection()
        self.lookup.delete(*self.lookup.get_children())
        self.lookup._why = {r["relic"]: self._relic_why(r) for r in self.lookup_rows}
        for r in self.lookup_rows:
            status = core.VAULTED_TEXT[r["vaulted"]]
            match = ", ".join(self._lookup_matches.get(r["relic"], []))
            self.lookup.insert("", "end", iid=r["relic"],
                               values=(r["relic"], match, r["qty"] or "", r["best"] or "-",
                                       star(r["price"], r["thin"]), (r.get("outlook") or ("",))[0], r["rarity"],
                                       star(r["ev_intact"], r["ev_thin"]), star(r["ev_radiant"], r["ev_thin"]),
                                       "" if not r["known"] else
                                       core.pay_text(core.max_pay(r["price"], r["ev_intact"], r["ev_radiant"])),
                                       status))
        if sel and self.lookup.exists(sel[0]):
            self.lookup.selection_set(sel[0])
        elif self.lookup_rows:  # show the top one's contents straight away
            self.lookup.selection_set(self.lookup_rows[0]["relic"])
        self._fill_lookup_parts()

    def _fill_lookup_parts(self):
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
            when = time.strftime("%a %d %b  %H:%M", time.localtime(e["ts"]))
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
        if relic != self._hist_live_relic and not (self.worker and self.worker.is_alive()):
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
        if self._runs_tab_active():
            return self._export_table(self.runs, RUN_COLS, "relic_runs.csv")
        if self._trades_tab_active():
            return self._export_trades()
        mine = self._mine_tab_active() or self._lookup_tab_active()
        rows = (self.lookup_rows if self._lookup_tab_active() else self._mine_visible()) if mine \
            else self._visible_rows()
        if not rows:
            messagebox.showinfo("Export", "Nothing to export yet - run a search first.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")],
                                            initialfile=("relic_lookup.csv" if self._lookup_tab_active() else "my_relics.csv")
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


# ---------------------------------------------------------------- Trade watch

WATCH_COLS = [  # the other player's relics in a trade, read off the screen
    ("relic", "Relic", 120, "center", False),
    ("best", "Most valuable part", 220, "w", False),
    ("price", "Price", 54, "center", True),
    ("ev", "Avg/crack", 70, "center", True),        # at the refinement shown in the trade, if it was read
    ("outlook", "Outlook", 118, "w", False),
    ("pay", "Pay up to", 100, "center", True),
    ("own", "You own", 60, "center", True),
]
WATCH_SECS = 1.0          # how often the area is read
WATCH_IDLE_SECS = 3.0     # ...and how often once no relics have been in it for WATCH_IDLE_AFTER reads
WATCH_IDLE_AFTER = 10
WATCH_HELP = ("Trade watch reads the relic names in one part of your screen - pick the other player's side of "
              "the trade window - and prices each relic they put in, up to 6, before you accept.\n\n"
              "It uses Windows' own text recognition (nothing to install) and only looks at the area you "
              "picked, about once a second (every 3 s when no relics have been in it for a bit), while this window is open. Nothing is clicked or typed in the game.\n\n"
              "Run Warframe in Borderless Fullscreen or Windowed so this window can stay on top of it.\n\n"
              "Relic names not showing up? Look at 'Read:' at the bottom - that's the text it saw. Pick a "
              "slightly bigger area, or make sure the relic names are inside it.\n\n"
              "Each relic gets a label right under its name: best part and price, avg per crack (at the "
              "refinement shown, if it's readable), pay up to, and the outlook if there's one worth knowing. "
              "Green = has a part worth your minimum. 'Neo ? · reading' means the code isn't read yet; it "
              "takes another closer look. The labels ignore the mouse, so you can click through "
              "them. 'List here too' shows the same in this window.\n\n"
              "The top line adds up pay up to for the whole trade. A price with '2d' on it is a saved one, "
              "2 days old.")
REF_SHORT = {"Intact": "Int", "Exceptional": "Exc", "Flawless": "Flaw", "Radiant": "Rad"}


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


def exclude_from_capture(win):
    """Keep a window out of screen grabs (Windows 10 2004+), so Trade watch never reads its own text."""
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x11)   # WDA_EXCLUDEFROMCAPTURE
    except (AttributeError, OSError, tk.TclError):
        pass


class AreaPicker(tk.Toplevel):
    """A see-through layer over every screen: drag a box, and on_done gets (x, y, w, h) in screen pixels
    (None if cancelled with Esc or a click without dragging)."""

    def __init__(self, master, on_done):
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
        c.create_text(cx, cy, fill="white", font=("Segoe UI", 16, "bold"),
                      text="Drag a box around the other player's side of the trade window\n"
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


def click_through(win):
    """Make a window ignore the mouse (clicks go to the game under it), stay off the taskbar and never take
    focus - and keep it out of screen grabs, so Trade watch doesn't read its own labels."""
    try:
        import ctypes
        u = ctypes.windll.user32
        hwnd = u.GetParent(win.winfo_id()) or win.winfo_id()
        GWL_EXSTYLE, LAYERED, TRANSPARENT, TOOLWINDOW, NOACTIVATE = -20, 0x80000, 0x20, 0x80, 0x08000000
        u.SetWindowLongW(hwnd, GWL_EXSTYLE, u.GetWindowLongW(hwnd, GWL_EXSTYLE) | LAYERED | TRANSPARENT
                         | TOOLWINDOW | NOACTIVATE)
    except (AttributeError, OSError, tk.TclError):
        pass
    exclude_from_capture(win)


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
    F_PRICE, F_PART, F_DETAIL, F_CHIP = ("Segoe UI", 9, "bold"), ("Segoe UI Semibold", 9), ("Segoe UI", 8), \
        ("Segoe UI", 8, "bold")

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


class TradeWatch(tk.Toplevel):
    """
    While open: reads the picked part of the screen every WATCH_SECS (core.ScreenReader, on its own thread),
    finds relic names and where they are (core.trade_relics_on_screen), prices them like Relic Lookup, and puts
    a label under each name (RelicTag). This window holds the controls, what was read, and an optional list.
    Messages come back through the app's queue ('watch_read', 'watch_error', 'watch_rows').
    """

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("Reliquary - Trade watch")
        self.attributes("-topmost", True)
        if app.cfg.get("watch_pos"):
            self.geometry(app.cfg["watch_pos"])
        body = ttk.Frame(self, padding=8)
        body.pack(fill="both", expand=True)
        bar = ttk.Frame(body)
        bar.pack(fill="x")
        self.lbl = ttk.Label(bar, text="Starting…")
        self.lbl.pack(side="left")
        ttk.Button(bar, text="Stop", command=app.stop_trade_watch).pack(side="right")
        b = ttk.Button(bar, text="Pick area…", command=app.pick_watch_area)
        b.pack(side="right", padx=6)
        Tooltip(b, "Pick the part of the screen to read again (remembered)")
        help_icon(bar, WATCH_HELP).pack(side="right")
        opts = ttk.Frame(body)
        opts.pack(fill="x", pady=(6, 0))
        self.v_tags = tk.BooleanVar(value=app.cfg.get("watch_tags", True))
        ttk.Checkbutton(opts, text="Labels under the relics", variable=self.v_tags,
                        command=self._apply_options).pack(side="left")
        self.v_list = tk.BooleanVar(value=app.cfg.get("watch_list", False))
        ttk.Checkbutton(opts, text="List here too", variable=self.v_list,
                        command=self._apply_options).pack(side="left", padx=10)
        self.table = ttk.Frame(body, height=170)
        self.tree = app._tree(self.table, WATCH_COLS, sortable=False, copyable=False)
        self.tree.configure(height=6)
        p = PALETTES[current_mode()]
        self.tree.tag_configure("hit", foreground=p["green"])
        self.lbl_seen = ttk.Label(body, text="", style="Muted.TLabel", wraplength=520, justify="left")
        self.lbl_seen.pack(fill="x", pady=(6, 0), side="bottom")
        if self.v_list.get():
            self.table.pack(fill="both", expand=True, pady=(6, 0))
        style_plain(self, p)
        dark_titlebar(self, current_mode() == "dark")
        self.protocol("WM_DELETE_WINDOW", app.stop_trade_watch)
        self.after(300, lambda: exclude_from_capture(self))

        self.found, self.relics, self.by_name, self.lines = [], [], {}, None
        self.price_key = None                        # the relic names being priced (sorted: order doesn't matter)
        self.memory = []                             # slots read so far (core.read_trade)
        self.tags = []                               # RelicTag windows, reused
        self.reader = core.ScreenReader()
        self.stop_evt = threading.Event()
        self.fetch_stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _apply_options(self):
        self.app.cfg["watch_tags"], self.app.cfg["watch_list"] = bool(self.v_tags.get()), bool(self.v_list.get())
        self.app.save_cfg()
        if self.v_list.get():
            self.table.pack(fill="both", expand=True, pady=(6, 0))
        else:
            self.table.pack_forget()
        self._draw()

    def _loop(self):
        wait, idle = 0, 0
        while not self.stop_evt.wait(wait):
            wait = WATCH_SECS
            area = self.app.cfg.get("watch_area")
            if not area:
                continue
            t0 = time.monotonic()
            try:
                d = self.app._data
                if d:      # combine passes, re-read unread slots, remember slots (core.read_trade)
                    got = core.read_trade(self.reader, area, d["contents"], self.memory)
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
            idle = idle + 1 if got[1] == [] else 0              # nothing in the area: look less often
            wait = WATCH_IDLE_SECS if idle >= WATCH_IDLE_AFTER else WATCH_SECS
            self.app.q.put(("watch_read", got, time.monotonic() - t0, self))

    def on_error(self, text):
        self.lbl.config(text=f"Can't read the screen: {text}")
        self.lines = None                          # the next good read puts the trade line back, even if unchanged

    def on_read(self, got, secs=None):
        """got: (lines, found) from core.read_trade, found None while the relic list isn't loaded.
        secs: how long the read took."""
        lines, found = got if isinstance(got, tuple) else (got, None)
        texts = [x if isinstance(x, str) else x.get("text", "") for x in lines
                 if isinstance(x, str) or not x.get("pass")]                # the first pass; the rest repeat it
        seen = "  ·  ".join(t for t in texts if t.strip())
        took = f" in {secs:.1f}s" if secs is not None else ""
        self.lbl_seen.config(text=f"Read{took}: {seen[:300]}" if seen else
                             f"Read{took}: (nothing - is the trade window inside the area?)")
        if (lines, found) == self.lines:
            return
        self.lines = (lines, found)
        d = self.app._data
        if not d:                                  # item list + drop tables not loaded yet
            self.lbl.config(text="Loading the relic list…")
            self.app.preload_in_background()       # one at a time, however many reads come in meanwhile
            self.lines = None                      # look again once it's there
            return
        if found is None:
            found = core.trade_relics_on_screen(lines, d["contents"])
        self.found = found
        relics = [(f["relic"], f["ref"]) for f in found]
        if relics != self.relics:
            self.relics = relics
            # what was read and what it became, so a wrong match can be traced (Open log)
            logger.info("trade watch read %r -> %s", texts,
                        ", ".join(f"{r or f['tier'] + ' ?'} {ref or ''}".strip() for f, (r, ref) in zip(found, relics))
                        or "no relics")
            key = tuple(sorted({r for r, _ in relics if r}))
            if key != self.price_key:              # the same relics read in another order: keep pricing them
                self.price_key = key
                self._price()
        self._draw()                               # labels follow the names if the window moved

    def _price(self):
        """Price the relics now on screen: saved prices at once, stale ones refreshed live (like Relic Lookup)."""
        self.fetch_stop.set()
        self.fetch_stop = stop = threading.Event()
        names = list(self.price_key or ())
        if not names:
            self.show_rows([])
            return
        d, c, key = self.app._data, self.app.cfg, self.price_key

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

    def show_rows(self, rows, key=None):
        if key is not None and key != self.price_key:
            return                                  # prices for relics no longer in the trade
        self.by_name = {r["relic"]: r for r in rows}
        self._draw()

    def _draw(self):
        """The list (if shown) and a label under each relic on screen (if on)."""
        threshold = self.app.cfg.get("threshold") or 0
        hit = lambda r: bool(r and r["known"] and r["price"] is not None and r["price"] >= threshold)
        self.tree.delete(*self.tree.get_children())
        self.tree._why = {}
        for i, f in enumerate(self.found):
            relic, ref = f["relic"], f["ref"]
            r = self.by_name.get(relic)
            name = relic or f"{f['tier']} ?"
            name = f"{name} {REF_SHORT[ref]}" if ref else name
            if not r or not r["known"]:
                self.tree.insert("", "end", iid=f"w{i}", values=(name, "…", "", "", "", "", ""))
                continue
            ev = (r.get("ev_by") or {}).get(ref) if ref else r["ev_intact"]
            self.tree._why[f"w{i}"] = self.app._relic_why(r)
            self.tree.insert("", "end", iid=f"w{i}", tags=("hit",) if hit(r) else (), values=(
                name, r["best"] or "-",
                star(r["price"], r["thin"]) + (f" ({age_short(r.get('age_min'))})" if age_short(r.get("age_min")) else ""),
                star(ev, r["ev_thin"]),
                (r.get("outlook") or ("",))[0],
                core.pay_text(core.max_pay(r["price"], r["ev_intact"], r["ev_radiant"])), r["qty"] or ""))
        self.lbl.config(text=self._total_text(hit))
        placed = [f for f in self.found if f.get("box")] if self.v_tags.get() else []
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
                {"price": None, "part": f"{f['tier']} ? · reading", "details": [], "outlook": None}
            tag.show(x, y, parts, hit(r), max(120, max_w))
        for tag in self.tags[len(placed):]:
            tag.hide()

    def _total_text(self, hit):
        """The top line: '6 relics  ·  pay up to 28p total  ·  2 over your min'."""
        n = len(self.found)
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

    def close(self):
        self.stop_evt.set()
        self.fetch_stop.set()
        threading.Thread(target=self.reader.close, daemon=True).start()   # may wait up to a moment
        for tag in self.tags:
            tag.destroy()
        self.tags = []
        try:
            self.app.cfg["watch_pos"] = f"+{self.winfo_x()}+{self.winfo_y()}"
            self.app.save_cfg()
        except tk.TclError:
            pass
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
