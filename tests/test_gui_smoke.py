"""Drives the GUI's logic end to end against a fake tkinter and fake web APIs (no screen needed)."""
import csv
import gc
import gzip
import itertools
import json
import threading
import time
import importlib
import sys
import re
import struct
import types

import pytest
from fake_tkinter import build_modules

import os

import reliquary_core as core
import reliquary_rolls as gui_rolls
from conftest import CATALOGUE, mk_item, world_fissure


@pytest.fixture
def gui(monkeypatch, data_dir, web, tmp_path):
    for name, mod in build_modules(str(tmp_path / "export.csv")).items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "reliquary_gui", raising=False)
    g = importlib.import_module("reliquary_gui")
    monkeypatch.setattr(g, "system_prefers_dark", lambda: False)
    # no real Windows calls (display scaling, cursor, monitors): results would depend on this PC's screens
    import ctypes
    monkeypatch.delattr(ctypes, "windll", raising=False)
    monkeypatch.setattr(g, "real_game_at", g.game_at, raising=False)
    monkeypatch.setattr(g, "game_at", lambda *a: True)                  # (whatever is on this PC's screen)
    monkeypatch.setattr(g, "PAGE_FIRST", 0)
    g.real_art = g.GameArt.get                                          # (the strip's pictures: a thread and messages of their own)
    monkeypatch.setattr(g.GameArt, "get", lambda self, key, size, kind=None: None)
    # most tests were written for the live "Typical sell price"; the steady price has its own tests
    g.core.save_settings(gui={"by": "avg", "steady_default": True})
    before = set(threading.enumerate())
    yield g
    # a thread that outlives its test asks the real sites, and saves into the next test's files
    for _ in range(40):
        left = [t for t in threading.enumerate() if t not in before]
        for t in left:
            loop = getattr(t, "_target", None)                   # (gone when it just ended)
            if t.name.endswith("(_loop)") and loop:              # Trade Watch's: it goes on until it's closed
                loop.__self__.stop_evt.set()
        if not left:
            break
        try:
            left[0].join(0.25)
        except RuntimeError:                                     # not started yet
            threading.Event().wait(0.01)
    gc.enable()                                                  # (main() turns it off: tidy_here)
    gc.unfreeze()
    sys.modules.pop("reliquary_gui", None)


def plain(tags):
    """A row's tags without the 'stripe' shading every other row gets."""
    return tuple(t for t in tags if t != "stripe")


def run(app):
    """Wait for the background worker, then process its messages like the real event loop would."""
    app.worker.join(timeout=10)
    run_queue(app)


def test_the_window_opens_all_drawn(gui, monkeypatch):
    """d, Dec 29: 'it always opens in light mode for a split second, then changes to dark'."""
    did, style = [], gui.style_ttk
    gui.core.save_settings(gui={"theme": "dark"})
    monkeypatch.setattr(gui.App, "attributes", lambda self, *a: did.append(a), raising=False)
    monkeypatch.setattr(gui.App, "configure", lambda self, **k: did.append(k), raising=False)
    monkeypatch.setattr(gui.App, "update", lambda self: did.append("drawn"), raising=False)
    monkeypatch.setattr(gui.App, "_set_icon", lambda self: did.append("made"))           # (that's when Windows gets the window)
    monkeypatch.setattr(gui.App, "_build_side", lambda self, build=gui.App._build_side: (did.append("filled"), build(self)))
    monkeypatch.setattr(gui, "style_ttk", lambda root, mode: (did.append(mode), style(root, mode))[1])
    monkeypatch.setattr(gui, "dark_titlebar", lambda win, dark: did.append(("title bar", dark)))
    gui.App()
    dark = {"background": gui.PALETTES["dark"]["bg"]}
    assert did[:5] == [("-alpha", 0), "dark", dark, "made", "filled"]
    assert did[-3:] == [("title bar", True), "drawn", ("-alpha", 1)] and "light" not in did


def run_queue(app):
    while True:
        while not app.q.empty():
            app._poll()
        counting = app._count_thread                                 # Trade Chat's seller counts come in by themselves
        if counting is None or not counting.is_alive():
            if app.q.empty():
                return
            continue
        counting.join(10)


def open_page(app, name, mine=None):
    """What clicking a page in the sidebar does, then its Mine / All switch."""
    app.go(name)
    if mine is not None and app._is_mine(name) != mine:
        app.set_scope(mine)


def test_find_parts_flow(gui, tmp_path):
    core.save_inventory_text("Lith G1 x3\nAxi A1 x2\n")
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    assert app.b_search.cget("text") == "Check prices"
    assert app.cfg["by"] == "steady"                    # the only price now
    app.v_threshold.set(40)
    app.start()
    run(app)
    names = [app.parts.rows[i]["name"] for i in app.parts.order]
    assert names == ["Orphan Prime Stock", "Ash Prime Systems Blueprint", "Akstiletto Prime Barrel"]
    assert {i: app.parts.rows[i]["vaulted"] for i in app.parts.order} == {
        "orphan_prime_stock": "?", "ash_prime_systems_blueprint": "Yes", "akstiletto_prime_barrel": "No"}
    ak, orphan, ash = (app.parts.rows[s] for s in ("akstiletto_prime_barrel", "orphan_prime_stock",
                                                   "ash_prime_systems_blueprint"))
    assert (ak["steady"], ak["trend"], ak["sold"], ak["relics"]) == ("42", "+20%", 6, 5)   # in Lith G1 + Axi A1
    assert (orphan["trend"], orphan["relics"]) == ("−20%", "")                             # falling; no relic owned
    assert (ash["trend"], ash["relics"]) == ("0%", 2)                                     # flat; Axi A1 x2
    app._sort(app.parts, "trend", True)                  # "−20%" sorts as a number
    assert app.parts.order[0] == "akstiletto_prime_barrel" and app.parts.order[-1] == "orphan_prime_stock"

    app.parts.selection_set("akstiletto_prime_barrel")
    app._fill_relics()
    assert [r["status"] for r in app.all_pane.relics.rows.values()] == ["No", "Yes"]   # Vaulted: Lith G1 no, Axi A1 yes

    app._sort(app.parts, "steady", True)        # lowest-first after toggling
    app.export()
    with open(tmp_path / "export.csv", encoding="utf-8") as f:
        assert len(list(csv.DictReader(f))) == 3


def test_closed_windows_tables_are_forgotten(gui):
    # Settings, Save colors every table: with Trade Watch closed before, one that was gone stopped it halfway
    app = gui.App()
    before = list(app._striped), list(app._icon_trees)
    tw = gui.TradeWatch(app)
    app.open_history()
    assert tw.tree in app._striped and app.hist_parts in app._striped
    for tree in (tw.tree, tw.buy_tree, app.history, app.hist_parts):
        tree._binds["<Destroy>"](None)                          # what Tk calls when the window closes
    assert (app._striped, app._icon_trees) == before


def test_settings_and_theme(gui):
    app = gui.App()
    assert gui.current_mode() == "light"
    app.cfg["theme"] = "dark"
    app.apply_theme()
    assert gui.current_mode() == "dark"
    d = gui.SettingsDialog(app)
    d.v_platform.set("Xbox")
    d.v_theme.set("Match Windows")
    d.v_token.set("  my-token  ")
    d.save()
    assert app.cfg["platform"] == "xbox" and app.cfg["theme"] == "system"
    assert core.load_settings()["aleca_token"] == "my-token"
    assert app.lbl_platform.cget("text") == "Market: Xbox"


def test_unexpected_errors_are_logged(gui, monkeypatch):
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    monkeypatch.setattr(core, "fetch_catalogue", lambda p: (_ for _ in ()).throw(RuntimeError("boom")))
    app.start()
    run(app)
    assert gui.messagebox.shown and "boom" in gui.messagebox.shown[-1][1]
    assert app.b_search.cget("state") == "normal"           # buttons re-enabled after a failure


def test_relic_lookup_tab(gui, tmp_path):
    core.save_inventory_text("Axi A1 x7\n")
    app = gui.App()
    open_page(app, "Relics", mine=False)
    assert app.b_search.cget("text") == "Check prices"
    app.v_threshold.set(40)
    app.v_lookup.set("a1")
    app.start()
    run(app)
    rows = [app.lookup.rows[i] for i in app.lookup.order]
    assert [r["relic"] for r in rows] == ["Axi A1"]
    assert rows[0]["own"] == 7 and rows[0]["best"] == "Ash Prime Systems Blueprint" and rows[0]["ev"]
    assert rows[0]["status"] == "Yes"                            # Axi A1 is vaulted
    parts = list(app.lookup_parts.rows.values())                 # first relic auto-selected
    assert {p["name"] for p in parts} == {"Ash Prime Systems Blueprint", "Akstiletto Prime Barrel",
                                          "Forma Blueprint"}
    assert any(p["intact"] == "2%" and p["radiant"] == "10%" for p in parts)

    app.v_lookup.set("zz9")
    app.start()
    run(app)
    assert app.lookup.order == [] and "No relic matches" in app.v_status.get()

    app.v_lookup.set("a1 g1")
    app.start()
    run(app)
    app.export()
    with open(tmp_path / "export.csv", encoding="utf-8") as f:
        assert len(f.read().strip().splitlines()) == 3          # header + 2 relics


def test_relic_lookup_reuses_recent_prices_and_refresh_forces_live(gui, web):
    app = gui.App()
    open_page(app, "Relics", mine=False)
    app.v_lookup.set("a1")
    app.start()
    run(app)
    first = len(web.price_calls())
    assert first == len(set(web.price_calls())) == 6         # every page's prices, each once

    app.v_lookup.set("a1")
    app.start()
    run(app)
    assert len(web.price_calls()) == first                   # within 6 h: reused, no requests
    assert "all prices live" in app.v_status.get()           # they're seconds old in the test

    app.start(force_live=True)
    run(app)
    assert len(web.price_calls()) == first + 2               # Refresh prices: checked live again
    assert sum(u.endswith("/items") for u in web.calls) == 1  # item list loaded once, kept in memory


def test_lookup_keeps_selection_while_prices_update(gui):
    app = gui.App()
    open_page(app, "Relics", mine=False)
    app.v_lookup.set("a1 g1")
    app.start(typed=True)
    app.worker.join(timeout=10)
    messages = []
    while not app.q.empty():
        messages.append(app.q.get())
    seen_updates = 0
    for msg in messages:                                         # deliver one at a time, like the event loop
        if msg[0] == "lookup_update" and app.lookup.order:
            app.lookup.selection_set("Lith G1")                 # user clicks a relic mid-update
        seen_updates += msg[0] == "lookup_update"
        app.q.put(msg)
        app._poll()
    assert seen_updates >= 2                                     # saved first, then live updates
    assert app.lookup.selection() == ("Lith G1",)
    assert app.lbl_lookup_parts.cget("text").startswith("Inside Lith G1")
    assert "relic(s) match" in app.v_status.get()

    open_page(app, "Prime Parts", mine=False)
    assert app.lbl_page.cget("text") == "Prime Parts" and app.b_search.cget("text") == "Check prices"


def test_history_window_records_alecaframe_changes(gui, web, tmp_path):
    from conftest import aleca_body, aleca_record
    core.save_settings(aleca_token="tok")
    app = gui.App()
    open_page(app, "Relics", mine=True)                              # My Relics: Get from AlecaFrame, then History…

    app._aleca_now()                 # first import: starting point
    run(app)
    web.aleca = aleca_body([aleca_record(3, 0, "A1", 33), aleca_record(3, 3, "A1", 1),   # bought 30
                            aleca_record(0, 3, "G1", 1)])                                   # used 1 G1
    app._aleca_now()
    run(app)
    app.open_history()
    assert "+30 / −1 since last time" in app.v_status.get()

    rows = [(i, app.history.rows[i]) for i in app.history.order]
    relics = [r["relic"] for _, r in rows]
    assert relics == ["Axi A1", "Lith G1", "—"]                  # newest update first, start row last
    a1, g1, start = (r for _, r in rows)
    assert (a1["change"], a1["source"]) == ("+30", "AlecaFrame") and "Intact +29" in a1["refs"]
    assert g1["change"] == "-1" and a1["when"] == g1["when"]
    assert start["what"] == "Started tracking" and start["refs"] == "6 relics"
    assert a1["best_price"] == ""                               # nothing priced yet (see the click test)

    # What happened: 20 of the 30 Axi A1 came from an AlecaFrame trade, the rest were rewards; G1 was cracked
    app._preload()
    run_queue(app)
    h = core.load_history()
    h["entries"][0]["ts"] -= 3600                               # started tracking an hour before the update
    core._write_json(core.HISTORY_FILE, h)
    last = h["entries"][-1]["ts"]
    app._stats["trades"] = [{"ts": last - 1, "plat_in": 0, "plat_out": 60, "gave": [(core.PLAT_PATH, 60)],
                             "got": [("/Lotus/Types/Game/Projections/T4VoidProjectionEBronze", 20)]}]
    app._fill_history()
    what = {app.history.rows[i]["relic"]: app.history.rows[i]["what"] for i in app.history.order}
    assert what["Axi A1"] == "Traded +20, Reward +10" and what["Lith G1"] == "Cracked -1"
    app.v_hist_filter.set("cracked")                            # the filter searches What happened too
    app._fill_history()
    assert [app.history.rows[i]["relic"] for i in app.history.order] == ["Lith G1"]

    app.v_hist_filter.set("g1")
    app._fill_history()
    assert [app.history.rows[i]["relic"] for i in app.history.order] == ["Lith G1"]

    app._export_history()                                       # the History window's Export CSV
    with open(tmp_path / "export.csv", encoding="utf-8") as f:
        assert "Axi A1,30,\"Traded +20, Reward +10\"" in f.read()


def test_history_rows_shaded_by_update_and_sort_by_time(gui):
    for i, totals in enumerate([{"Axi A1": 1}, {"Axi A1": 2, "Lith G1": 1}, {"Axi A1": 1, "Lith G1": 3}]):
        core.record_relic_update(totals, None, "Edited list", now=1000 + i * 60)
    app = gui.App()
    app.open_history()
    ids = app.history.order
    assert [i.split(":")[0] for i in ids] == ["e0", "e0", "e1", "e1", "e2"]   # newest update first
    band = lambda i: next(t for t in plain(app.history.row_tags[i]) if t.startswith("band"))
    assert [band(i) for i in ids] == ["band0", "band0", "band1", "band1", "band0"]  # same shade per update
    app._sort(app.history, "when", True)                         # oldest first...
    assert app.history.order[0].startswith("e2")
    app._sort(app.history, "when", True)                         # ...then newest first again
    assert app.history.order[0].startswith("e0")


def test_history_row_click_shows_parts_and_refreshes_prices(gui, web):
    core.record_relic_update({"Axi A1": 1}, None, "Edited list", now=1000)
    core.record_relic_update({"Axi A1": 3}, None, "Edited list", now=2000)
    app = gui.App()
    app._preload()
    run_queue(app)
    app.open_history()
    assert app.history.rows["e0:Axi A1"]["best_price"] == ""    # no saved prices yet

    app.history.selection_set("e0:Axi A1")
    app._on_history_select()                                    # what clicking the row does
    run(app)
    parts = {p["name"]: p for p in app.hist_parts.rows.values()}
    assert set(parts) == {"Ash Prime Systems Blueprint", "Akstiletto Prime Barrel", "Forma Blueprint"}
    assert parts["Ash Prime Systems Blueprint"]["price"] != "?"   # fetched live
    assert parts["Forma Blueprint"]["age"] == "can't trade"
    assert app.history.rows["e0:Axi A1"]["best_price"] != ""    # Best part cell filled in
    assert app.lbl_hist_parts.cget("text").startswith("Inside Axi A1")

    calls = len(web.order_calls())
    app._on_history_select()                                    # clicking it again: no repeat fetch
    assert not (app.worker and app.worker.is_alive()) and len(web.order_calls()) == calls

    app.history.selection_set("e1:start")
    app._on_history_select()
    assert app.hist_parts.order == []                           # start row has no parts


def test_headings_line_up_with_their_columns(gui):
    app = gui.App()
    app.open_history()
    trees = [app.parts, app.all_pane.relics, app.mine, app.contents, app.lookup, app.lookup_parts, app.history,
             app.hist_parts, app.trades, app.trade_parts, app.runs, app.run_alts, app.run_parts, app.prime_rows]
    for t in trees:
        names = ("name", "refs", "match", "outlook", "gave", "got", "what", "with", "host", "sell") + \
            (("when",) if t is app.trades else ("best",))  # long text
        for cid in t.cols:
            h, c = t.headings[cid]["anchor"], t.columns[cid]["anchor"]
            assert h == c, (cid, h, c)                                         # title sits over its values
            # long text left, numbers right (easier to compare), short codes / words centred
            assert c == ("w" if cid in names else "e" if cid in t._numeric else "center"), cid


def test_my_relics_inventory_from_alecaframe(gui, tmp_path):
    app = gui.App()
    core.save_settings(aleca_token="tok")
    assert app.mine.order == [] and "Not synced yet" in app.lbl_inv.cget("text")

    open_page(app, "Relics", mine=True)
    assert app.b_search.cget("text") == "Check prices"
    app._aleca_now()                                        # Sync AlecaFrame
    run(app)
    assert app.mine.order == ["Lith G1", "Axi A1"]          # whole inventory shown straight away
    assert "2 different, 6 relics" in app.lbl_mine.cget("text")
    g1 = app.mine.rows["Lith G1"]
    assert (g1["int"], g1["rad"]) == ("", 2) and g1["best"] == "…"   # 2 Radiant; item list not loaded yet

    app.v_threshold.set(45)
    app.start()                                             # Check prices
    run(app)
    assert app.mine.order == ["Axi A1"]                     # on by default: only relics worth the minimum
    app.v_only_worth.set(False)
    app._fill_mine()
    rows = app.mine.rows
    assert rows["Axi A1"]["best"] == "Ash Prime Systems Blueprint" and rows["Axi A1"]["status"] == "Yes"
    assert (rows["Axi A1"]["int"], rows["Axi A1"]["rad"]) == (4, "") and rows["Axi A1"]["ev"] != ""
    assert plain(app.mine.row_tags["Axi A1"]) == ("hit",)          # green: 50p part, worth 45+
    assert plain(app.mine.row_tags["Lith G1"]) == ()               # best part 42p: not green

    app.mine.selection_set("Axi A1")
    app._fill_contents()
    assert app.contents.rows == {}                                      # hidden until you ask for it
    app.v_show_inside.set(True)                                         # Show what's inside
    app._toggle_pane("mine_inside", app.mine_pw, app.mine_bot, True, app._fill_contents)
    assert any(r["age"] == "can't trade" for r in app.contents.rows.values())   # Forma
    assert any(r["intact"] == "2%" for r in app.contents.rows.values())          # chances shown

    app.v_only_worth.set(True)
    app._fill_mine()
    assert app.mine.order == ["Axi A1"]                     # tick box hides Lith G1
    assert app.contents.order                               # selection kept, parts still shown
    app.export()
    with open(tmp_path / "export.csv", encoding="utf-8") as f:
        assert "avg_per_crack" in f.readline()


def test_my_relics_filter_by_code_and_part_name(gui):
    core.record_relic_update({"Axi A1": 2, "Lith G1": 3}, None, "AlecaFrame")
    app = gui.App()
    app._preload()
    run_queue(app)
    assert app.mine.rows["Axi A1"]["best"] == "-"       # item list loaded, nothing priced yet
    app.v_mine_filter.set("g1")
    app._fill_mine()
    assert app.mine.order == ["Lith G1"]
    app.v_mine_filter.set("soma")                       # part name: only Lith G1 has Soma Prime
    app._fill_mine()
    assert app.mine.order == ["Lith G1"]
    app.v_mine_filter.set("akstiletto")                 # in both relics
    app._fill_mine()
    assert set(app.mine.order) == {"Axi A1", "Lith G1"}
    app.v_mine_filter.set("axi akstiletto")             # tier word narrows it
    app._fill_mine()
    assert app.mine.order == ["Axi A1"]
    assert app.mine.rows["Axi A1"]["match"] == "Akstiletto Prime Barrel"   # Matches: which part it has
    assert "match" in app.mine.cget("displaycolumns")
    app.v_mine_filter.set("g1")                         # relic code: no Matches column
    app._fill_mine()
    assert app.mine.rows["Lith G1"]["match"] == "" and "match" not in app.mine.cget("displaycolumns")


def test_my_relics_search_keeps_worth_tick_box(gui):
    core.record_relic_update({"Axi A1": 2, "Lith G1": 3}, None, "AlecaFrame")
    app = gui.App()
    app._preload()
    run_queue(app)
    for r in app.mine_rows:                             # only A1 has a part worth the minimum
        r["qualifies"], r["price"] = r["relic"] == "Axi A1", 10
    app.v_only_worth.set(True)
    app._fill_mine()
    assert app.mine.order == ["Axi A1"]
    app.v_mine_filter.set("akstiletto")                 # in both relics, but the tick box still applies
    app._fill_mine()
    assert app.mine.order == ["Axi A1"]
    app.v_mine_filter.set("lith")                       # era search: Lith G1's best part is under the minimum
    app._fill_mine()
    assert app.mine.order == []
    app.v_only_worth.set(False)                         # untick: every match, cheap or not
    app._fill_mine()
    assert app.mine.order == ["Lith G1"]
    assert plain(app.mine.row_tags["Lith G1"]) == ()    # not highlighted
    assert "0 worth " in app.lbl_mine.cget("text")


def test_my_relics_filter_shortcuts(gui):
    core.record_relic_update({"Axi A1": 2, "Lith G1": 3}, [("Axi A1", "Intact", 2), ("Lith G1", "Radiant", 3)],
                             "AlecaFrame")
    app = gui.App()
    app._preload()
    run_queue(app)
    prices = {"Axi A1": 50, "Lith G1": 20}
    for r in app.mine_rows:
        r["price"], r["qualifies"] = prices[r["relic"]], prices[r["relic"]] >= 30
    app.v_only_worth.set(True)
    app.v_mine_filter.set(">10")                        # replaces the tick box's minimum
    assert set(app.mine.order) == {"Axi A1", "Lith G1"}
    app.v_mine_filter.set(">40")
    assert app.mine.order == ["Axi A1"]
    app.v_mine_filter.set("rad >10")                    # only relics you have Radiant
    assert app.mine.order == ["Lith G1"]
    app.v_mine_filter.set("akstiletto >10 int")         # with a part search
    assert app.mine.order == ["Axi A1"]
    app.v_mine_filter.set("rad")                        # no price shortcut: tick box applies again
    assert app.mine.order == []


def test_my_relics_with_more_than_x_copies(gui):
    # d, Dec 24: "it'd be good to have an option for "more than x copies" in the my relics tab too"
    core.record_relic_update({"Axi A1": 6, "Lith G1": 3}, [("Axi A1", "Intact", 5), ("Axi A1", "Radiant", 1), ("Lith G1", "Radiant", 3)], "AlecaFrame")
    app = gui.App()
    app._preload()
    run_queue(app)
    app.v_only_worth.set(False)

    def shown(more, ref=gui.REFINE_FILTERS[0]):
        app.v_refine.set(ref)
        app.v_mine_more.set(more)
        app._fill_mine()
        return sorted(app.mine.order)
    assert shown("") == shown("x") == shown("0") == shown("2") == ["Axi A1", "Lith G1"]
    assert shown("3") == ["Axi A1"] and shown("6") == []                     # more than, so 3 isn't more than 3
    assert shown("2", "Radiant") == ["Lith G1"] and shown("", "Radiant") == ["Axi A1", "Lith G1"]        # only counts the radiant ones
    app.v_mine_filter.set("rad")                                                 # the shortcut in Search too
    assert shown("2") == ["Lith G1"]


def test_my_relics_green_only_when_cheaper_ones_show(gui):
    core.record_relic_update({"Axi A1": 2, "Lith G1": 3}, None, "AlecaFrame")
    app = gui.App()
    app._preload()
    run_queue(app)
    for r in app.mine_rows:
        r["price"], r["qualifies"] = (50, True) if r["relic"] == "Axi A1" else (20, False)
    app.v_only_worth.set(True)
    app._fill_mine()
    assert app.mine.order == ["Axi A1"] and plain(app.mine.row_tags["Axi A1"]) == ()   # all of them: no green
    app.v_only_worth.set(False)
    app._fill_mine()
    assert plain(app.mine.row_tags["Axi A1"]) == ("hit",)                            # mixed: green marks it
    app.v_only_worth.set(True)
    app.v_mine_filter.set(">10")                                                     # shortcut shows cheap ones
    assert plain(app.mine.row_tags["Axi A1"]) == ("hit",)


def test_my_relics_more_menu(gui):
    app = gui.App()
    app._mine_more_menu()
    assert [l for l in app.mine_more_menu.labels() if l != "-"] == [
        "Share my relics…", "Compare with a friend…", "Load a relic list from a file…"]


def test_empty_tables_say_what_to_do(gui):
    app = gui.App()
    assert "Sync AlecaFrame" in app.mine._empty.cget("text")
    assert "Loading the item list" in app.lookup._empty.cget("text")      # ...which fills these two once it's there
    assert "Loading the item list" in app.parts._empty.cget("text")
    app._preload()
    run_queue(app)
    open_page(app, "Prime Parts", mine=False)
    assert "Check prices" in app.parts._empty.cget("text")


def test_my_relics_sort_kept_while_filtering(gui):
    core.record_relic_update({"Axi A1": 3, "Lith G1": 2}, None, "AlecaFrame")
    app = gui.App()
    app._preload()
    run_queue(app)
    app.v_only_worth.set(False)
    app._fill_mine()
    app._sort(app.mine, "qty", True)                    # Have, most first
    app._sort(app.mine, "qty", True)                    # second click: fewest first
    assert app.mine.order == ["Lith G1", "Axi A1"]
    app.v_mine_filter.set("akstiletto")                 # typing refills the table...
    app._fill_mine()
    assert app.mine.order == ["Lith G1", "Axi A1"]      # ...in the order the user picked
    assert app.mine.headings["qty"]["text"] == "Have ▲"


def test_my_relics_part_search_typed_before_data_loads(gui):
    core.record_relic_update({"Axi A1": 2, "Lith G1": 3}, None, "AlecaFrame")
    app = gui.App()
    app.v_mine_filter.set("soma")                       # drop tables not loaded: no part names yet
    app._fill_mine()
    assert app.mine.order == []
    app._preload()
    run_queue(app)                                      # data_ready refills the list
    assert app.mine.order == ["Lith G1"]


def test_open_file_replaces_inventory_and_records_history(gui, tmp_path, monkeypatch):
    core.record_relic_update({"Axi A1": 2}, None, "AlecaFrame")
    f = tmp_path / "relics.txt"
    f.write_text("Axi A1 x1\nLith G1 x4\n", encoding="utf-8")
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(f))
    app = gui.App()
    app._import_list()
    assert core.current_inventory()[0] == {"Axi A1": 1, "Lith G1": 4}
    assert "+4 / −1 since last time" in app.v_status.get()
    assert set(app.mine.order) == {"Axi A1", "Lith G1"}
    entries = core.load_history()["entries"]
    assert entries[-1]["source"] == "File import"


def test_typed_list_from_older_version_is_picked_up(gui):
    core.save_inventory_text("Axi A1 x7\n")          # what a pre-2.0 install has on disk
    app = gui.App()
    assert app.mine.order == ["Axi A1"] and app.mine.rows["Axi A1"]["qty"] == 7


def test_change_summary_shown_once(gui, web):
    from conftest import aleca_body, aleca_record
    core.save_settings(aleca_token="tok")
    app = gui.App()
    app.cfg["aleca_auto"] = True
    app.nb.cur = 1
    app.start()
    run(app)
    web.aleca = aleca_body([aleca_record(3, 0, "A1", 7), aleca_record(0, 3, "G1", 2)])
    app.start()
    run(app)
    assert "+3 / −0 since last time" in app.v_status.get()      # shown with this result...
    app.start()
    run(app)
    assert "since last time" not in app.v_status.get()          # ...and not repeated next time


def test_prime_parts_compared_with_your_minimum(gui):
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(25)
    app.start()
    run(app)
    vs = {i: app.parts.rows[i]["vs"] for i in app.parts.order}
    tags = {i: plain(app.parts.row_tags[i]) for i in app.parts.order}
    assert vs == {"orphan_prime_stock": "2.4×", "ash_prime_systems_blueprint": "2.0×",
                  "akstiletto_prime_barrel": "1.7×"}                # price ÷ your minimum
    assert tags["orphan_prime_stock"] == ("high",) and tags["ash_prime_systems_blueprint"] == ("high",)  # 2×+: bold
    assert tags["akstiletto_prime_barrel"] == ()
    assert app.parts.tags["high"]["font"][2] == "bold"
    app.v_threshold.set(40)                                         # it follows your minimum
    app.start()
    run(app)
    assert {i: plain(app.parts.row_tags[i]) for i in app.parts.order} == {
        "orphan_prime_stock": (), "ash_prime_systems_blueprint": (), "akstiletto_prime_barrel": ()}
    app._sort(app.parts, "vs", True)
    assert app.parts.order[0] == "orphan_prime_stock"               # sorts as a number


def test_searches_show_saved_prices_while_checking(gui):
    core.save_inventory_text("Lith G1 x3\nAxi A1 x2\n")
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(40)
    app.start()
    run(app)
    app.cfg["reuse_min"] = 0                                         # a new day: every saved price is old
    kinds, put = [], app.q.put
    app.q.put = lambda m: (kinds.append(m[0]), put(m))
    app.start()
    run(app)
    assert kinds.index("parts_preview") < kinds.index("progress") < kinds.index("done")
    assert len(app.parts.order) == 3 and not app._showing_saved
    open_page(app, "Relics", mine=True)                              # My Relics: the same
    kinds.clear()
    app.start()
    run(app)
    assert "mine_preview" in kinds and kinds.index("mine_preview") < kinds.index("mine_done")


def test_share_and_compare_relics(gui, monkeypatch, tmp_path):
    core.record_relic_update({"Axi A1": 5, "Lith G1": 2}, [("Axi A1", "Intact", 3), ("Axi A1", "Radiant", 2),
                                                          ("Lith G1", "Intact", 2)], "AlecaFrame")
    core.save_settings(wfm_user="alex")
    app = gui.App()
    app.v_threshold.set(1)                                         # prices saved by an earlier search
    app.start()
    run(app)
    mine = tmp_path / "share.txt"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **k: str(mine))
    app._share_relics()
    text = mine.read_text(encoding="utf-8")
    assert text.startswith("# Reliquary relics - alex ") and "Axi A1 x5   # 3 Intact, 2 Radiant" in text
    friend = tmp_path / "Bob relics.txt"                           # a friend's list: one relic in common
    friend.write_text("# Reliquary relics - Bob 2026-12-07 18:00\nAxi A1 x4   # 4 Radiant\nMeso B3 x1\n",
                      encoding="utf-8")
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(friend))
    app._compare_relics()
    run(app)
    rows = [app.cmp_tree.rows[i] for i in app.cmp_tree.order]
    assert [(r["relic"], r["me"], r["them"]) for r in rows] == [("Axi A1", "2 Rad · 3 Int", "4 Rad")]
    assert rows[0]["best"] == "Ash Prime Systems Blueprint" and rows[0]["ev"]
    assert "You both have 1 of the same relics" in app.lbl_cmp.cget("text") and "Bob 2" in app.lbl_cmp.cget("text")
    app.v_cmp_both.set(False)                                      # everything either of you has
    app._fill_compare()
    relics = [app.cmp_tree.rows[i]["relic"] for i in app.cmp_tree.order]
    assert relics[0] == "Axi A1" and set(relics) == {"Axi A1", "Lith G1", "Meso B3"}   # in common first


def test_prime_parts_search_finds_parts_under_the_minimum(gui):
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(40)
    app.start()
    run(app)
    assert "soma_prime_barrel" not in app.parts.order                  # 5p: under 40, not listed
    app.v_filter.set("soma")                                           # but searching for it finds it
    assert app.parts.order == ["soma_prime_barrel"] and plain(app.parts.row_tags["soma_prime_barrel"]) == ("below",)
    assert "1 under the min" in app.lbl_count.cget("text")
    app.parts.selection_set("soma_prime_barrel")
    assert app._selected_row()["name"] == "Soma Prime Barrel"           # its relics still show
    app.v_filter.set("")
    assert "soma_prime_barrel" not in app.parts.order
    app.start()                                                        # next search: skipped (cheap), still found
    run(app)
    app.v_filter.set("soma")
    assert app.parts.order == ["soma_prime_barrel"]


def test_relic_lookup_by_part_name_shows_matches(gui):
    app = gui.App()
    open_page(app, "Relics", mine=False)
    app.v_lookup.set("akstiletto")
    app.start()
    run(app)
    rows = {app.lookup.rows[i]["relic"]: app.lookup.rows[i] for i in app.lookup.order}
    assert set(rows) == {"Lith G1", "Axi A1"}
    assert rows["Axi A1"]["match"] == "Akstiletto Prime Barrel"
    app.v_lookup.set("a1")                                     # relic-code search: no Matches text
    app.start()
    run(app)
    assert app.lookup.rows["Axi A1"]["match"] == ""


def _stats_now(days_ago_plat):
    """Stats reply with points N days before now: {days_ago: plat}."""
    now = time.time()
    pts = [{"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - d * 86400)), "plat": v, "endo": 10 * v,
            "credits": 0, "ducats": 0, "aya": 0, "vitus": None if d > 20 else v // 2, "relicOpened": d % 5,
            "trades": 1} for d, v in days_ago_plat.items()]
    return {"generalDataPoints": pts, "lastUpdate": pts[-1]["ts"]}


def test_stats_tab_graph_summary_and_hover(gui, web):
    web.stats = _stats_now({40: 1000, 25: 3000, 6: 2500, 1: 4000})
    core.save_settings(aleca_token="tok")
    app = gui.App()
    open_page(app, "Stats")                                          # no data yet -> fetches automatically
    assert not app.b_search.winfo_manager()              # nothing to price: Sync AlecaFrame is in the sidebar
    run(app)
    c = app.stats_canvas
    facts = lambda: dict(app.stat_sum.numbers)
    tile = lambda name: next(t for t in app.stat_tiles.tiles if t["id"] == name)
    app._set_stat("stat_range", "All time")
    assert not facts()                                                   # no band that says what the boxes say (d, Jan 1)
    assert c.count("line") >= 2 and c.count("oval") == 4                 # line + 4 points
    assert {"1,000", "2,000", "3,000", "4,000"} <= set(c.texts())        # y-axis gridline labels
    assert len(app.stat_tiles.tiles) == 8 and tile("Platinum")["note"] == "▲ 3,000"

    app._set_stat("stat_range", "Last 7 days")           # only the 6-day and 1-day points
    assert c.count("oval") == 2 and tile("Platinum")["note"] == "▲ 1,500"
    assert app.cfg["stat_range"] == "Last 7 days"        # remembered

    x_last = app._stats_pts[-1][0]
    hover = lambda: [v[2].get("text") for v in c.items.values() if "hover" in v[2]["tags"] and v[0] == "text"]
    app._stats_hover(type("E", (), {"x": x_last + 3, "y": 50})())
    assert hover() and "4,000" in hover()[0] and "(+1,500)" in hover()[0]

    app._set_stat("stat_range", "All time")
    app._set_stat("stat_view", "Gained / used")          # bars: what came in and what went out
    app._stats_hover(type("E", (), {"x": app._stats_pts[-2][0], "y": 50})())
    assert "Gained 1,500" in hover()[0] and "Net +1,500" in hover()[0] and "Gained" in c.texts()
    app._set_stat("stat_view", "Amount")

    app._set_stat("stat", "Vitus Essence")               # early points have no Vitus: skipped
    assert c.count("oval") == 2

    x0, y0, x1, y1, _ = next(p for p in app.stat_tiles.places if p[4] == "Trades")
    app.stat_tiles._click(type("E", (), {"x": (x0 + x1) / 2, "y": (y0 + y1) / 2})())      # a click on its box
    assert app.v_stat.get() == app.cfg["stat"] == "Trades"
    assert c.count("rect") == 4 and tile("Trades")["number"] == "4"      # counts: bars, not a line
    app.stat_tiles._step(1)                              # the Right key, round to the first
    assert app.v_stat.get() == "Platinum"

    app._stats = {"points": []}
    app._draw_stats()
    assert not app.stat_tiles.tiles and any("token" in (t or "") for t in c.texts())


def test_stats_where_the_plat_came_from_trades_left_and_week(gui, web):
    app = gui.App()
    app._preload()
    run_queue(app)
    now = time.time()
    part = "/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel"
    sale = lambda ts, plat, what: {"ts": ts, "user": "Buyer", "plat_in": plat, "plat_out": 0, "gave": [(what, 1)],
                                   "got": [(core.PLAT_PATH, plat)]}
    app._stats = {"points": [{"ts": now - 86400 * 9, "plat": 10, "trades": 3}, {"ts": now - 2, "plat": 500, "trades": 5}], "mr": 12,
                  "trades": [sale(now - 3, 300, "/AF_Special/Riven/Strun/Crita-satitis"), sale(now - 2, 60, part)],
                  "last_update": now}
    open_page(app, "Stats")
    assert "7 of 12 trades left" in app.lbl_stats_updated.cget("text")
    assert next(t for t in app.stat_tiles.tiles if t["id"] == "Trades")["note"] == "7 left today"
    app._set_stat("stat", "Trades")
    assert not app.stat_sum.numbers

    app._set_stat("stat", "Platinum")
    app._set_stat("stat_view", gui.STAT_FROM)
    assert dict(app.stat_sum.numbers)["Sold for"] == "360" and {"Rivens", "Prime parts", "300p"} <= set(app.stats_canvas.texts())
    y0, y1, x0, x1, _ = app._kind_rows[0]
    app._stats_hover(type("E", (), {"x": x0 + 5, "y": (y0 + y1) / 2})())
    assert any("Most: Strun, 300p" in (t or "") for t in app.stats_canvas.texts())
    app._set_stat("stat", "Ducats")                      # no such thing there: the amount
    assert app._stat_shows() == "Amount" and app.v_stat_view.get() == gui.STAT_FROM and not app.stat_sum.numbers

    app._set_stat("stat_page", "Week")
    tiles = {t["id"]: t["number"] for t in app.week_tiles.tiles}
    assert tiles["sold"] == "360" and tiles["Trades"] == "2"
    sales = app.stat_week.data["sales"]
    assert [s["price"] for s in sales] == ["360p"] and "to Buyer" in sales[0]["note"]     # one person: one deal
    app._week_step(1)
    assert app.stat_week.data["sales"] == [] and not app.lbl_week.cget("text").startswith("This week")
    app._week_picked("sold")
    assert app.v_stat_page.get() == "Graphs" and app.v_stat.get() == "Platinum"


def test_profit_on_stats_and_on_the_strip(gui, monkeypatch, data_dir):
    app = gui.App()
    app._preload()
    run_queue(app)
    bar, now = app.world_bar, core.parse_ts("2026-12-23T12:00:00Z")
    monkeypatch.setattr(gui.time, "time", lambda: now)
    app.cfg["world_size_pages"] = "big"
    cell = lambda: next(c for c in bar.cells(now) if c["id"] == "profit")
    app._stats = {"points": [], "trades": []}
    assert cell()["say"][0] == "No trades yet" and "No trades yet" in bar.more("profit", now)[3] and bar.says("profit", now) == "No trades yet"
    part, riven = "/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel", "/AF_Special/Riven/Strun/Crita-satitis"
    trade = lambda days, plat, what: {"ts": now - 86400 * days, "user": "Buyer", "plat_in": max(plat, 0), "plat_out": max(-plat, 0),
                                      "gave": [(what, 1)] if plat > 0 else [(core.PLAT_PATH, -plat)], "got": [(core.PLAT_PATH, plat)] if plat > 0 else [(what, 1)]}
    app._stats = {"points": [], "trades": [trade(30, -50, riven), trade(12, -500, part), trade(2, 300, riven), trade(1, -40, part)]}
    c = cell()
    assert (c["say"], c["color"], c["under"], c["name"][0]) == (["+260p", "+260"], "green", ("−240p in Dec", ""), "Profit this week")
    assert c["bars"] == (300, -40, 0, None, None, None, None)
    # its name picks another time, the rest of the box still opens the window
    menus = []
    monkeypatch.setattr(gui.tk.Menu, "tk_popup", lambda m, x, y: menus.append(m), raising=False)
    monkeypatch.setattr(bar.cv, "winfo_width", lambda: 1700)
    bar.draw()
    x0, y0, x1, y1 = next(b[:4] for b in bar.boxes if b[4] == "profit")
    assert bar.at(x0 + 20, y0 + 12) == "profit_time" and bar.at(x0 + 20, y0 + 60) == "profit"
    bar.click("profit_time")
    assert menus and bar.window is None and bar.span.get() == "week" and bar.more("profit_time", now)[0] == "Pick a time"
    seen = {}
    for span in ("today", "month", "year", "week"):
        bar.set_profit_span(span)
        c = cell()
        seen[span] = c["say"][0], c["color"], c["under"]
        assert core.load_settings()["gui"]["world_profit"] == span and bar.shown["profit"][1] == c["say"][0]
    assert seen["today"] == ("0p", "muted", ("+260p this week", "")) and seen["month"] == ("−240p", "red", ("sold 300, paid 540", ""))
    assert seen["year"] == ("−290p", "red", ("Since Nov 23", ""))
    app.cfg["world_profit"] = "nonsense"
    assert bar.profit_span() == "week"
    for wide in (1700, 1084):                            # one row, and two
        monkeypatch.setattr(bar.cv, "winfo_width", lambda: wide)
        bar.draw()
        assert bar.shown["profit"][1] == "+260p" and any(b[4] == "profit" for b in bar.boxes)
    rows = bar.more("profit", now)[2]
    assert [r[1][0] for r in rows] == ["0p", "+260p", "−240p", "−290p"] and bar.says("profit", now) == "+260p this week, −240p in Dec"
    # a click: the small window, and from there the page. It works without any stats from AlecaFrame
    bar.click("profit")
    bar.window.go()
    assert app._page() == "Stats" and app.v_stat_page.get() == "Profit"
    tiles = {t["id"]: (t["name"], t["number"]) for t in app.profit_tiles.tiles}
    assert tiles["month"] == ("December", "−240p") and tiles["before"] == ("November", "−50p") and app.profit_tiles.picked == "month"
    data = app.stat_profit.data
    assert [(k["kind"], k["net"]) for k in data["kinds"]] == [("Rivens", 300), (core.PRIME_STUFF, -540)] and data["total"]["net"] == -240
    assert [(s["title"], s["price"], s["note"], s["sold"]) for s in data["sales"]] == [("Strun riven", "+250p", "Paid 50p, Nov 23", "sold 300p")]
    app._set_stat("stat_profit", "before")
    assert app.stat_profit.data["sales"] == [] and app.stat_profit.data["total"]["net"] == -50 and app.cfg["stat_profit"] == "before"
    app._stats = {**app._stats, "trades": [t for t in app._stats["trades"] if t["ts"] > now - 86400 * 20]}         # no trades last month: no box for it
    app._draw_stats()
    assert "before" not in [t["id"] for t in app.profit_tiles.tiles] and app.profit_tiles.picked == "month"


def test_the_profit_table_in_a_low_window(gui):
    app = gui.App()
    kinds = [{"kind": k, "earned": n, "spent": 0, "net": n} for k, n in (("Rivens", 900), ("Mods", 50), ("Arcanes", 40), ("Ayatans", 5))]
    kinds.append({"kind": core.PRIME_STUFF, "earned": 0, "spent": 700, "net": -700})
    page = app.stat_profit
    page.data = {"kinds": kinds, "total": {"earned": 995, "spent": 700, "net": 295}}
    def said(tall):
        page.cv.delete("all")
        page._kinds(page.cv, gui.PALETTES["dark"], 0, 0, 380, tall)
        return page.cv.texts()
    assert "The rest" not in said(400) and "Ayatans" in said(400) and any("cracked" in (t or "") for t in said(400))
    low = said(46 + 18 * 4)
    assert {"Rivens", core.PRIME_STUFF, "The rest", "+95p", "Together", "+295p"} <= set(low) and "Mods" not in low


def test_stats_synced_with_alecaframe_and_shown_without_token(gui, web):
    app = gui.App()
    open_page(app, "Stats")                                          # no token, no data: just a message
    assert any("token" in (t or "") for t in app.stats_canvas.texts())

    core.save_settings(aleca_token="tok")
    app._aleca_now()                                     # Get from AlecaFrame also grabs stats
    run(app)
    assert any(u.startswith(core.ALECA_STATS_URL.split("{")[0]) for u in web.calls)
    assert len(core.load_stats()["points"]) == 4


def test_stats_shows_kuva_once_the_saved_inventory_has_it(gui, web):
    app = gui.App()
    now = time.time()
    core.note_kuva(5000, now - 86400)
    core.note_kuva(6200, now - 60)
    open_page(app, "Stats")
    assert not app.stat_tiles.tiles
    app.q.put(("dat_read", {"totals": {}, "parts": {}}, None, False))        # what reading lastData.dat ends with
    run_queue(app)
    tile = next(t for t in app.stat_tiles.tiles if t["id"] == "Kuva")
    assert (tile["number"], tile["note"]) == ("6,200", "▲ 1,200")
    assert any("token" in (t or "") for t in app.stats_canvas.texts())       # the rest still needs the token
    app._set_stat("stat", "Kuva")
    assert not any("token" in (t or "") for t in app.stats_canvas.texts())
    app._stats = {"points": [{"ts": now, "plat": 5}]}
    app._draw_stats()
    assert len(app.stat_tiles.tiles) == 8                                    # not known: no box for it


def test_number_formatting_and_ticks(gui):
    assert [gui.fmt_num(v) for v in (58, 4200, 927845, 1200000, 352608468, 2.5e9)] == \
        ["58", "4,200", "928k", "1.2M", "352.6M", "2.5B"]
    assert gui.nice_ticks(2400, 5000) == [2000, 3000, 4000, 5000]
    assert gui.nice_ticks(0, 74)[0] == 0 and gui.nice_ticks(0, 74)[-1] >= 74
    assert len(gui.nice_ticks(5, 5)) >= 2


def test_stats_trade_list_and_auto_sync(gui, web):
    core.save_settings(aleca_token="tok")
    app = gui.App()
    app._preload()
    run_queue(app)
    app._auto_sync()                                       # what the 15-minute timer does
    app._sync_thread.join(timeout=10)
    run_queue(app)
    assert len(app._stats["trades"]) == 3 and app._stats["own_points"]

    open_page(app, "Trades")                                         # Trades tab
    app.v_trade_range.set("All time")
    app.v_trade_show.set("All trades")
    app._fill_trades()
    rows = [app.trades.rows[i] for i in app.trades.order]
    assert [r["plat"] for r in rows] == ["", "-300", "+40"]                    # newest first
    assert rows[1]["gave"] == "300 plat" and rows[1]["got"] == "Axi A1 Relic x30"   # name via gameRef
    assert rows[2]["got"] == "40 plat" and "Akstiletto Prime Barrel" in rows[2]["gave"]
    assert "Pandero Prime Blueprint" in rows[2]["gave"]                         # name from the path
    assert rows[0]["got"] == "Soma Prime Barrel x2"
    assert "earned +40" in app.lbl_trades.cget("text") and "spent −300" in app.lbl_trades.cget("text")
    assert (rows[1]["each"], rows[1]["best"], rows[1]["deal"]) == ("10", "?", "?")   # no prices saved yet
    assert rows[0]["deal"] == rows[2]["deal"] == "" and rows[2]["each"] == ""   # not relic buys: not rated
    assert re.fullmatch(r"[A-Z][a-z]{2} \d{1,2}(–| \d{4})?  \d\d:\d\d(–\d\d:\d\d)?", rows[0]["when"])
    order = list(app.trades.get_children(""))
    app._sort(app.trades, "when", False)                                       # by the real time, not as text
    assert list(app.trades.get_children("")) == order[::-1]
    app._sort(app.trades, "when", False)
    assert list(app.trades.get_children("")) == order

    app.cfg["by"] = "sell"
    app._price_trades()                                    # "Check prices"
    app.worker.join(timeout=10)
    run_queue(app)
    rows = [app.trades.rows[i] for i in app.trades.order]
    # 10p each for Axi A1 with a 50p best part = 15p at 3p each -> just above Bad (14p or less)
    assert (rows[1]["best"], rows[1]["ev"], rows[1]["ev_rad"], rows[1]["deal"]) == ("50", "5.6", "13.4", "OK")

    app.v_trade_show.set("Relic trades")                   # the default: relic buys only
    app._stats["trades"].append({"ts": time.time(), "plat_in": 0, "plat_out": 12, "gave": [(core.PLAT_PATH, 12)],
                                 "got": [("/Lotus/Types/Game/Projections/T4VoidProjectionEPlatinum", 6)]})
    app._stats["trades"].append({"ts": time.time() - 5, "plat_in": 0, "plat_out": 10, "gave": [
        (core.PLAT_PATH, 10)], "got": [("/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel", 1)]})
    app._fill_trades()
    rows = [app.trades.rows[i] for i in app.trades.order]
    assert [r["got"] for r in rows] == ["Axi A1 Relic (Radiant) x6", "Axi A1 Relic x30"]   # part buy hidden
    assert (rows[0]["each"], rows[0]["deal"]) == ("2", "Great")   # 2p each, 50p best part = 75p at 3p
    assert "1 great, 0 good, 1 ok, 0 bad" in app.lbl_trades.cget("text")
    app._sort(app.trades, "deal", False)
    assert [app.trades.rows[i]["deal"] for i in app.trades.order] == ["OK", "Great"]

    rated = lambda: sum(int(n) for n in re.findall(r"(\d+) (?:great|good|ok|bad)", app.lbl_trades.cget("text")))
    before = rated()
    # two buys from the same person a few minutes apart: one row, x12, rated as one deal, trades underneath
    now = time.time()
    for k, (paid, ts) in enumerate(((18, now - 120), (12, now - 60))):
        app._stats["trades"].append({"ts": ts, "user": "Seller", "plat_in": 0, "plat_out": paid,
                                     "gave": [(core.PLAT_PATH, paid)],
                                     "got": [("/Lotus/Types/Game/Projections/T4VoidProjectionEBronze", 6)]})
    app._fill_trades()
    top = app.trades.get_children("")
    group = next(i for i in top if i.startswith("g"))
    g = app.trades.rows[group]
    assert g["with"] == "Seller (2 trades)" and g["got"] == "Axi A1 Relic x12" and g["plat"] == "-30"
    assert g["each"] == "2.5" and g["deal"] in core.DEAL_LEVELS and "–" in g["when"]
    kids = app.trades.get_children(group)
    assert [app.trades.rows[k]["got"] for k in kids] == ["Axi A1 Relic x6", "Axi A1 Relic x6"]
    assert [app.trades.rows[k]["each"] for k in kids] == ["2", "3"]          # newest first underneath
    assert rated() == before + 2                    # the summary counts each trade, not the group
    app._sort(app.trades, "deal", False)
    assert app.trades.get_children(group) == kids                             # trades stay under their group
    app.trades.item(group, open=True)                                         # open it, pick a trade inside,
    app.trades.selection_set(kids[1])
    app.trades.yview_moveto(0.4)
    app._fill_trades()                                                        # then prices arrive: rebuilt
    assert app.trades.item(group, "open") and app.trades.selection() == (kids[1],)
    assert app.trades.yview()[0] == 0.4                                       # still open, same row, same spot
    # a group of two different relics: Best part = their best parts averaged by count, not the top one
    real = app._trade_valuer

    def with_cheap_relic(shown):
        value_of, relic_rows = real(shown)
        row, state = relic_rows["/Lotus/Types/Game/Projections/T4VoidProjectionEBronze"]
        relic_rows["cheap"] = ({**row, "relic": "Lith Z9", "price": 10, "thin": False}, state)
        return value_of, relic_rows
    app._trade_valuer = with_cheap_relic
    app._stats["trades"][-1]["got"] = [("cheap", 6)]                         # 2nd trade: 6 cheap relics
    app._fill_trades()
    g = app.trades.rows[next(i for i in app.trades.get_children("") if i.startswith("g"))]
    single = [app.trades.rows[k]["best"] for k in app.trades.get_children(group)]
    assert g["best"] == "30" and single == ["10", "50"]                      # (6 x 50 + 6 x 10) / 12
    app._trade_valuer = real
    for t in list(app._stats["trades"]):
        if t.get("user") == "Seller":
            app._stats["trades"].remove(t)
    app._fill_trades()

    app.trades.selection_set(app.trades.order[0])          # click a trade: what's inside its relic
    app._on_trade_select()
    app.worker.join(timeout=10)
    run_queue(app)
    assert "Inside Axi A1" in app.lbl_trade_parts.cget("text")
    assert {app.trade_parts.rows[i]["name"] for i in app.trade_parts.order} >= {"Akstiletto Prime Barrel"}

    open_page(app, "Stats")                                          # the Stats graph no longer has a trade list

    app.cfg["stats_sync_min"] = 0                          # 0 = off: nothing scheduled
    app._schedule_stats_sync()
    assert app._sync_job is None


def test_a_sync_in_between_doesnt_make_two_timers(gui, monkeypatch):
    app = gui.App()
    app.cfg["stats_sync_min"], waiting, n = 15, [], iter(range(1, 99))
    monkeypatch.setattr(app, "after", lambda ms, *a: (waiting.append(next(n)), waiting[-1])[1])
    monkeypatch.setattr(app, "after_cancel", waiting.remove)
    app._schedule_stats_sync()
    app._auto_sync()                                       # at the opening (auto_update), not from the timer
    app._auto_sync()
    assert waiting == [app._sync_job] == [3]


def test_my_relics_refinement_columns_and_filter(gui, tmp_path):
    core.record_relic_update({"Axi A1": 36, "Lith G1": 2, "Neo V9": 1},
                             [("Axi A1", "Intact", 35), ("Axi A1", "Radiant", 1), ("Lith G1", "Flawless", 2),
                              ("Neo V9", "Exceptional", 1)], "AlecaFrame")
    app = gui.App()
    a1 = app.mine.rows["Axi A1"]
    assert (a1["qty"], a1["int"], a1["exc"], a1["fla"], a1["rad"]) == (36, 35, "", "", 1)
    assert app.lbl_mine.cget("text") == "3 different, 39 relics"
    for ref, expected in [("Radiant", ["Axi A1"]), ("Flawless", ["Lith G1"]), ("Exceptional", ["Neo V9"]),
                          ("Intact", ["Axi A1"]), ("Any refinement", ["Lith G1", "Neo V9", "Axi A1"])]:
        app.v_refine.set(ref)
        app._fill_mine()
        assert app.mine.order == expected, ref
    app.v_refine.set("Radiant")
    app._fill_mine()
    assert app.lbl_mine.cget("text") == "1 different, 1 Radiant relic"
    for r in app.mine_rows:                                  # say A1 and G1 have a part worth the minimum
        r["qualifies"] = r["relic"] in ("Axi A1", "Lith G1")
    app.v_only_worth.set(False)
    app._fill_mine()                                         # Radiant: only A1, and only its 1 Radiant
    assert app.lbl_mine.cget("text").startswith("1 different, 1 Radiant relic  ·  1 worth ")
    app.v_only_worth.set(True)
    app._fill_mine()
    assert app.lbl_mine.cget("text") == "1 different, 1 Radiant relic"      # the tick box says the rest
    app.v_refine.set("Any refinement")
    app._fill_mine()
    # Neo V9 has no prices (not in the drop tables): it stays visible rather than vanishing unjudged
    assert app.lbl_mine.cget("text") == "3 different, 39 relics"
    app.v_only_worth.set(False)
    app.v_refine.set("Radiant")
    app.v_mine_filter.set("g1")                              # combines with the text filter
    app._fill_mine()
    assert app.mine.order == []
    app.v_mine_filter.set("")
    app._fill_mine()
    app.nb.cur = 1                                           # export from the My Relics tab
    app.export()
    with open(tmp_path / "export.csv", encoding="utf-8") as f:
        lines = f.read().splitlines()
    assert lines[0].startswith("relic,owned,intact,exceptional,flawless,radiant")
    assert lines[1].startswith("Axi A1,36,35,0,0,1")


def test_relic_parts_show_ducats_and_sort_sticks_through_live_updates(gui, web):
    app = gui.App()
    open_page(app, "Relics", mine=False)
    app.v_lookup.set("a1")
    app.start()
    run(app)
    parts = {r["name"]: r for r in app.lookup_parts.rows.values()}
    assert parts["Ash Prime Systems Blueprint"]["ducats"] == 100
    assert parts["Akstiletto Prime Barrel"]["ducats"] == 45
    assert parts["Forma Blueprint"]["ducats"] == ""                 # no ducat value

    names = lambda: [app.lookup_parts.rows[i]["name"] for i in app.lookup_parts.order]
    app._sort(app.lookup_parts, "price", True)                      # first click: highest price first
    assert names() == ["Ash Prime Systems Blueprint", "Akstiletto Prime Barrel", "Forma Blueprint"]
    assert app.lookup_parts.headings["price"]["text"] == "Price ▼"
    assert app.lookup_parts.headings["ducats"]["text"] == gui.with_sign("Ducats")   # arrow only on the sorted column

    app.start(force_live=True)                                      # live refresh redraws the list...
    run(app)
    assert names()[0] == "Ash Prime Systems Blueprint"              # ...and the sort is kept

    app._sort(app.lookup_parts, "intact", True)                     # chances like "25.33%" sort as numbers
    assert names()[0] == "Forma Blueprint"
    app._sort(app.lookup_parts, "rarity", False)                    # Common < Uncommon < Rare
    assert [app.lookup_parts.rows[i]["rarity"] for i in app.lookup_parts.order] == ["Common", "Uncommon", "Rare"]


def test_my_relics_contents_sortable(gui):
    core.record_relic_update({"Axi A1": 2}, None, "AlecaFrame")
    app = gui.App()
    app._preload()
    run_queue(app)
    app.mine.selection_set("Axi A1")
    app.v_show_inside.set(True)
    app._fill_contents()
    app._sort(app.contents, "ducats", True)
    assert [app.contents.rows[i]["ducats"] for i in app.contents.order] == [100, 45, ""]


def test_trade_chat_tab(gui, web, monkeypatch):
    app = gui.App()
    app._preload()
    run_queue(app)
    app.cfg["by"] = "sell"
    open_page(app, "Trade Chat")
    assert app.b_search.cget("text") == "Check prices"
    app.v_chat_min.set(40)
    assert app.lbl_chat.cget("text") == "0 relics"            # nothing priced yet

    app.start()                                             # 'Check prices' for this list
    app.worker.join(timeout=10)
    run_queue(app)
    items = [app.chat_items.rows[i] for i in app.chat_items.order]
    # most sellers first (the default): Lith G1 has 25 sellers, Axi A1 only 4 -> the rarer relic goes last
    assert [(r["name"], r["price"], r["best"], r["sellers"]) for r in items] == [
        ("Lith G1 Relic", "42", "Akstiletto Prime Barrel", 25), ("Axi A1 Relic", "50", "Ash Prime Systems Blueprint", 4)]
    assert app._chat_messages == ["WTB [Lith G1 Relic] [Axi A1 Relic]"]
    assert sorted(u.split("/")[-1] for u in web.calls if u.endswith("_relic")) == ["axi_a1_relic", "lith_g1_relic"]
    app.v_chat_order.set("Highest price first")
    assert app._chat_messages == ["WTB [Axi A1 Relic] [Lith G1 Relic]"]
    app.v_chat_order.set("Name (A-Z)")
    assert app._chat_messages == ["WTB [Axi A1 Relic] [Lith G1 Relic]"]
    assert [app.chat_items.rows[i]["name"] for i in app.chat_items.order] == ["Axi A1 Relic", "Lith G1 Relic"]
    n = len(web.calls)
    app.start()                                             # seller counts are kept for a day: not re-counted
    app.worker.join(timeout=10)
    run_queue(app)
    assert not [u for u in web.calls[n:] if u.endswith("_relic")]

    app._chat_copy_next()
    assert app._last_copied == "WTB [Axi A1 Relic] [Lith G1 Relic]" and "Copied message 1 of 1" in app.v_status.get()

    app._chat_toggle("c0")                                  # a click on Axi A1's card leaves it out
    assert app._chat_messages == ["WTB [Lith G1 Relic]"] and "1 left out" in app.lbl_chat_note.cget("text")
    assert [(c["title"], c["out"]) for c in app.chat_cards.cards.values()] == [("Axi A1", True), ("Lith G1", False)]   # still there
    app.v_chat_prices.set(True)                             # 42p best part, rest of the relic below normal:
    app.v_chat_end.set("pm me")                             # pay up to 4p for a Good deal (5p on the best part alone)
    assert app._chat_messages == ["WTB [Lith G1 Relic] 4p pm me"]
    assert app.b_chat_all.cget("text") == "Tick all"
    app._chat_all()
    assert len(app.chat_items.order) == 2 and app.b_chat_all.cget("text") == "Untick all"
    app._chat_all()                                         # everything out, to pick a few
    assert app._chat_messages == [] and len(app.chat_cards.cards) == 2
    app._chat_toggle("c1")
    app._chat_toggle("c0")
    app.v_chat_prices.set(False)
    app.v_chat_end.set("")

    monkeypatch.setattr(core, "CHAT_MAX_LEN", 25)           # short limit: one relic per message
    app._fill_chat()
    assert app._chat_messages == ["WTB [Axi A1 Relic]", "WTB [Lith G1 Relic]"]
    app._chat_copy_next()
    assert [app._chat_state(i)[0] for i in (0, 1)] == ["✓ Copied", "Copy"] and app.chat_msgs.picked == "m1"
    app._chat_copy_next()
    assert app._last_copied == "WTB [Lith G1 Relic]"
    app._chat_copy_next()                                   # the first one again
    assert app._last_copied == "WTB [Axi A1 Relic]" and app._chat_state(1)[0] == "Copy"
    app.chat_msgs.on_pick("m1")                             # or a click on any of them
    assert app._last_copied == "WTB [Lith G1 Relic]"
    monkeypatch.setattr(core, "CHAT_MAX_LEN", 180)
    app._fill_chat()

    # Popular only. Weapons: Axi A1 (4 sellers, 300 trades) and Lith G1 (25 sellers, 40 trades) both have the
    # 42p Akstiletto barrel. Axi A1 trades more but is under 8 sellers -> just Lith G1. Kept per list, and
    # after a restart.
    items = [app.chat_items.rows[i] for i in app.chat_items.order]
    assert {(r["name"], r["sellers"], r["trades"]) for r in items} == {("Axi A1 Relic", 4, 300), ("Lith G1 Relic", 25, 40)}
    app.v_chat_type.set("Weapons")
    assert app._chat_messages == ["WTB [Axi A1 Relic] [Lith G1 Relic]"]            # Name (A-Z), set above
    app.v_chat_popular.set(True)
    assert app._chat_messages == ["WTB [Lith G1 Relic]"]
    app.v_chat_popular_min.set(0)                           # no floor: most trades (Axi) + most sellers (Lith)
    assert app._chat_messages == ["WTB [Axi A1 Relic] [Lith G1 Relic]"]
    app.v_chat_popular_min.set(4)
    app._chat_toggle("c1")                                  # leave out Lith G1: Axi A1 still covers the barrel
    assert app._chat_messages == ["WTB [Axi A1 Relic]"] and "1 left out" in app.lbl_chat_note.cget("text")
    app._chat_all()
    app.v_chat_type.set("Any type")
    app.v_chat_kind.set("Prime parts")
    assert not app.v_chat_popular.get()                     # relics only
    app.v_chat_kind.set(gui.core.CHAT_KINDS[0])
    assert app.v_chat_popular.get()
    app._on_close()
    app2 = gui.App()
    assert app2.v_chat_popular.get() and app2.v_chat_popular_min.get() == 4
    app.v_chat_popular.set(False)

    # every vaulted Warframe set, price or not
    app.v_chat_kind.set("Prime sets")
    app.v_chat_min.set(0)
    app.v_chat_type.set("Warframes")
    app.v_chat_vaulted.set("Vaulted only")
    assert app._chat_messages == ["WTB [Ash Prime]"]


def test_guidance_for_new_users(gui, web):
    app = gui.App()
    # each page has its name at the top and says what it's for; the big button does the same thing on all of them
    for name in gui.PAGES:
        for mine in ((True, False) if name in gui.SCOPED else (None,)):
            open_page(app, name, mine)
            assert app.lbl_page.cget("text") == gui.named(name)
            assert app.lbl_tip.cget("text") == (gui.PAGE_TIPS.get((name, mine)) or gui.PAGE_TIPS[name])
            assert app.b_search.cget("text") == "Check prices"
    assert app.b_search.cget("style") == "Accent.TButton"


    # help chips: hover shows the text, a click keeps it open in a window
    chip = gui.HelpChip(app, "How this works")
    assert chip.cget("text") == "ⓘ" and chip.cget("style") == "HelpChip.TLabel"
    chip._binds["<Button-1>"](None)
    assert gui._help_win is not None

    # quick start: shown on first run (scheduled), remembered once seen
    assert not app.cfg["seen_intro"]
    app.show_quick_start()
    assert app.cfg["seen_intro"] and gui.core.load_settings()["gui"]["seen_intro"] is True


def test_status_bar_always_visible(gui):
    app = gui.App()
    # reserved at the bottom before the tabs take their space, so a short window can't hide it
    assert app.status_bar._pack["side"] == "bottom" and app.status_bar._pack["before"] is app.nb


def test_relic_lookup_searches_as_you_type(gui, web):
    import types
    app = gui.App()
    open_page(app, "Relics", mine=False)
    timers, cancelled = [], []
    app.after = lambda ms, fn: timers.append((ms, fn)) or len(timers)
    app.after_cancel = cancelled.append

    app.v_lookup.set("a")                                   # too short to search
    assert timers == []
    app.v_lookup.set("a1")
    app.v_lookup.set("axi a1")                              # each keystroke restarts the wait
    assert [ms for ms, _ in timers] == [gui.LOOKUP_DELAY_MS] * 2 and cancelled == [1]

    timers[-1][1]()                                         # typing stopped: search
    app.worker.join(timeout=10)
    run_queue(app)
    assert [r["relic"] for r in app.lookup_rows] == ["Axi A1"]
    first = app.worker
    app._lookup_auto()                                      # same text again: no new search
    assert app.worker is first

    # still updating an earlier lookup when typing stops: it's stopped and the new one retried shortly
    app.worker, app._worker_kind = types.SimpleNamespace(is_alive=lambda: True), "lookup"
    app.v_lookup.set("g1")
    timers[-1][1]()
    assert app.stop_evt.is_set() and timers[-1][0] == 250
    app.worker = first
    app.stop_evt.clear()
    timers[-1][1]()                                         # the retry runs the new search
    app.worker.join(timeout=10)
    run_queue(app)
    assert [r["relic"] for r in app.lookup_rows] == ["Lith G1"]

    app._lookup_now()                                       # Enter / Look up: searches even if unchanged
    assert app.worker is not first
    app.worker.join(timeout=10)
    run_queue(app)


def test_trade_chat_my_rivens(gui, web):
    app = gui.App()
    open_page(app, "Trade Chat")
    app.v_chat_prices.set(False)                            # the buying lists' choice, kept for later
    app.v_chat_kind.set("My rivens for sale")
    assert app.v_chat_start.get() == "WTS"                  # selling, not buying
    assert "Add your warframe.market name" in app.chat_cards.empty
    # only what applies to rivens: no minimum / type / vaulted, riven orders, prices on
    assert app.cb_chat_order.cget("values") == gui.core.RIVEN_ORDERS
    assert app.v_chat_order.get() == "Highest price first" and app.v_chat_prices.get() is True
    assert app.chat_bar.items == [app._chat_boxes["show"], app._chat_boxes["order"]] and app.v_chat_show.get() == "Rivens"

    gui.core.save_settings(wfm_user="tenno.")
    app.start()                                             # Check prices loads the rivens
    app.worker.join(timeout=10)
    run_queue(app)
    rows = [app.chat_items.rows[i] for i in app.chat_items.order]
    assert [(r["name"], r["type"]) for r in rows] == [
        ("Kuva Bramma Vexi-critacan", "Rifle"), ("Sobek Cronican", "Shotgun"), ("Lato Acri-tox", "Pistol")]
    assert app._chat_messages == ["WTS [Kuva Bramma Vexi-critacan] 500p [Sobek Cronican] 200p [Lato Acri-tox] 90p"]
    assert app.lbl_chat.cget("text") == "3 rivens" and "just now" in app.lbl_chat_note.cget("text")

    app.v_chat_order.set("Name (A-Z)")
    assert app._chat_messages == ["WTS [Kuva Bramma Vexi-critacan] 500p [Lato Acri-tox] 90p [Sobek Cronican] 200p"]
    app.v_chat_order.set("Weapon type")                     # Pistol, Rifle, Shotgun
    assert [app.chat_items.rows[i]["type"] for i in app.chat_items.order] == ["Pistol", "Rifle", "Shotgun"]
    app.v_chat_prices.set(False)                            # names only
    assert app._chat_messages == ["WTS [Lato Acri-tox] [Kuva Bramma Vexi-critacan] [Sobek Cronican]"]
    app.v_chat_prices.set(True)
    app.v_chat_sep.set("|")                                 # your own text between items
    assert app._chat_messages == ["WTS [Lato Acri-tox] 90p | [Kuva Bramma Vexi-critacan] 500p | [Sobek Cronican] 200p"]
    app.v_chat_sep.set("")

    app.v_chat_end.set("PM offers")
    assert app._chat_messages[0].endswith("[Sobek Cronican] 200p PM offers")
    app._chat_toggle("c0")
    assert "Lato" not in " ".join(app._chat_messages)

    app.v_chat_kind.set("Prime sets")                       # back to buying: its own choices come back
    assert app.v_chat_start.get() == "WTB" and app.v_chat_order.get() == "Most sellers first"
    assert app.v_chat_prices.get() is False
    assert app.cb_chat_order.cget("values") == gui.core.CHAT_ORDERS
    app.v_chat_kind.set("My rivens for sale")               # ...and the riven choices too
    assert app.v_chat_order.get() == "Weapon type" and app.v_chat_prices.get() is True


def test_trade_chat_autopost(gui, web, data_dir, nothing_starts_for_real):
    import os
    app = gui.App()
    app._preload()
    run_queue(app)
    open_page(app, "Trade Chat")
    app.v_chat_kind.set("Prime sets")
    app.v_chat_min.set(0)
    gui.messagebox.answer = False                           # changed my mind at the explanation
    app._chat_autopost()
    assert not os.path.exists(gui.core.CHAT_FILE) and not app._autopost_live
    gui.messagebox.answer = True
    app._chat_autopost()                                    # writes the messages and the script
    with open(gui.core.CHAT_FILE, encoding="utf-8") as f:
        assert f.read().splitlines() == app._chat_messages
    assert os.path.exists(gui.core.AUTOPOST_FILE) and "F9 sends the next one" in app.v_status.get()
    if sys.platform == "win32":                             # would start AutoHotkey (blocked in tests)
        assert nothing_starts_for_real == [(gui.core.AUTOPOST_FILE,)]
    app.v_chat_start.set("WTB cheap")                       # list changes while it runs: file follows
    with open(gui.core.CHAT_FILE, encoding="utf-8") as f:
        assert f.read().splitlines()[0].startswith("WTB cheap [")
    with open(gui.core.AUTOPOST_OWNER_FILE, encoding="utf-8") as f:   # the script follows this Reliquary
        assert f.read() == str(os.getpid())
    assert "F7:: ShowLast()" in open(gui.core.AUTOPOST_FILE, encoding="utf-8-sig").read()
    second = app._chat_messages[-1]                         # the script sent the last one (it writes this file)
    with open(gui.core.AUTOPOST_LAST_FILE, "w", encoding="utf-8") as f:
        f.write(f"{len(app._chat_messages)}\n{len(app._chat_messages)}\n20261205143000\n{second}\n")
    app._poll_autopost()
    n = len(app._chat_messages)
    assert f"message {n} of {n}" in app.lbl_chat_last.cget("text") and second not in app.lbl_chat_last.cget("text")
    assert app._chat_state(n - 1) == ("✓ Sent 14:30", "green")               # marked in the list
    app.v_chat_end.set("x")                                 # list rebuilt: the mark moves with the text, or goes
    assert not any("Sent" in app._chat_state(i)[0] for i in range(len(app._chat_messages)))
    app._poll_autopost()
    assert second in app.lbl_chat_last.cget("text")         # not in the list: the line says what it was
    app._on_close()                                         # closing Reliquary closes the script too
    assert not os.path.exists(gui.core.AUTOPOST_OWNER_FILE)


def test_trade_chat_custom_messages(gui, web, data_dir):
    app = gui.App()
    open_page(app, "Trade Chat")
    app.v_chat_kind.set("Custom messages")
    assert app._chat_messages == []
    long_one = "WTB " + " ".join(f"[Neo Z{i} Relic]" for i in range(1, 9))   # 8 links: 123 chars, 171 in game
    longer = long_one + " cheap pls"                                      # 181 in game: too long
    app.chat_custom.insert("1.0", f"WTS [Sobek Cronican] 200p, pm me\n\n  {long_one}  \n{longer}\n")
    app._chat_custom_changed()                              # (Tk fires <<Modified>> on typing)
    assert app._chat_messages == ["WTS [Sobek Cronican] 200p, pm me", long_one, longer]   # as typed, no WTB added
    assert [c["length"] for c in app.chat_msgs.cards.values()] == ["38 of 180", "171 of 180", "181 of 180"]
    assert app._chat_state(2) == ("1 too long", "red") and "1 too long" in app.lbl_chat_note.cget("text")

    app._chat_autopost()                                    # the too-long one is skipped
    with open(gui.core.CHAT_FILE, encoding="utf-8") as f:
        assert f.read().splitlines() == app._chat_messages[:2]
    assert "It'll skip 1 message" in gui.messagebox.shown[-1][1]
    app._chat_copy_next()
    assert app._last_copied == "WTS [Sobek Cronican] 200p, pm me"

    app._on_close()                                         # kept for next time
    assert gui.core.load_settings()["gui"]["chat_custom"].startswith("WTS [Sobek Cronican] 200p")
    app.v_chat_kind.set("Prime sets")                       # other lists unaffected
    assert app.v_chat_start.get() == "WTB"


def test_custom_messages_can_be_saved_for_later(gui, data_dir, monkeypatch):
    """d, Dec 24: 'I don't always want to use them all, so I have to remove them, and then retype again later'."""
    app = gui.App()
    open_page(app, "Trade Chat")
    app.v_chat_kind.set(core.CUSTOM_KIND)
    text = lambda: app.chat_custom.get("1.0", "end")
    saved = lambda: [m["text"] for m in app.cfg.get("chat_saved") or []]
    click = lambda iid, x: app.chat_msgs._click(types.SimpleNamespace(x=x, y=app.chat_msgs.places[iid][1] + 5))
    app._set_custom("WTB [Axi A1 Relic] 5p\n\nWTS [Ash Prime] 60p\nWTB forma", {}, None)
    click("m1", 20)                                                      # its tick: saved, and no longer sent
    assert app._chat_messages == ["WTB [Axi A1 Relic] 5p", "WTB forma"] and saved() == ["WTS [Ash Prime] 60p"]
    click("m1", 200)                                                     # beside the tick: copies, as before
    assert app._last_copied == "WTB forma" and len(app._chat_messages) == 2
    app._on_close()
    app = gui.App()                                                      # still there after a restart
    assert saved() == ["WTS [Ash Prime] 60p"] and [g[0] for g in app.chat_msgs.groups] == ["", "Saved for later"]
    click("s0", 200)                                                     # back in
    assert app._chat_messages == ["WTB [Axi A1 Relic] 5p", "WTB forma", "WTS [Ash Prime] 60p"] and saved() == []

    app.v_custom_prices.set(False)                                       # a price that was left out comes back with it
    app._custom_prices_ticked()
    app._chat_all()                                                      # Untick all
    assert text() == "" and saved() == ["WTB [Axi A1 Relic]", "WTB forma", "WTS [Ash Prime]"]
    click("s2", 100)
    app.v_custom_prices.set(True)
    app._custom_prices_ticked()
    assert text() == "WTS [Ash Prime] 60p"

    app._send_to_custom(["Axi A1"])                                      # a list from another page: yours is saved (the fake says yes)
    assert text() == "[Axi A1 Relic]" and saved()[-1] == "WTS [Ash Prime] 60p"
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: None)
    app._send_to_custom(["Lith G1"])                                     # Cancel: nothing changes
    assert text() == "[Axi A1 Relic]" and len(saved()) == 3
    monkeypatch.setattr(gui.messagebox, "askyesnocancel", lambda *a, **k: False)
    app._send_to_custom(["Lith G1"])
    assert text() == "[Lith G1 Relic]" and len(saved()) == 3
    click("s0", 690)                                                     # its x (the canvas is 700 wide)
    assert saved() == ["WTB forma", "WTS [Ash Prime] 60p"]


def test_trade_chat_at_most_5_rivens_per_message(gui, web, data_dir):
    names = ["Sobek Sati-cronides", "Sobek Visican", "Galariak Prime Acrinent", "Kuva Ayanga Manti-acritin",
             "Lex Cronitis", "Caustacyst Critacon"]
    gui.core._write_json(gui.core.RIVENS_FILE, {"user": "tenno.", "ts": 0, "rivens": [
        {"name": n, "link": f"[{n}]", "price": 100, "type": ""} for n in names]})
    app = gui.App()
    open_page(app, "Trade Chat")
    app.v_chat_kind.set("My rivens for sale")
    app.v_chat_prices.set(False)
    app.v_chat_order.set("Name (A-Z)")
    # all 6 would fit in 180 characters, but trade chat refuses more than 5 riven links in one message;
    # the 2nd message is topped up from the start of the list (Fill last message), so every post has 5
    assert [m.count("[") for m in app._chat_messages] == [5, 5]
    assert app._chat_messages[1].startswith("WTS [Sobek Visican]") and "[Caustacyst Critacon]" in app._chat_messages[1]
    app.v_chat_fill.set(False)
    assert [m.count("[") for m in app._chat_messages] == [5, 1]


def test_trade_chat_button_says_what_it_does(gui, web):
    app = gui.App()
    open_page(app, "Trade Chat")
    assert app.b_search.cget("text") == "Check prices"
    hidden = []
    app.b_search.pack_forget = lambda: hidden.append(True)
    app.v_chat_kind.set("My rivens for sale")               # loads from warframe.market: say so
    assert app.b_search.cget("text") == "Load my rivens" and app.lbl_tip.cget("text") == gui.CHAT_TIP_RIVENS
    assert not hidden
    app.v_chat_kind.set("Custom messages")                  # nothing to check: no button
    assert hidden and app.lbl_tip.cget("text") == gui.CHAT_TIP_CUSTOM
    app.v_chat_kind.set("Prime parts")
    assert app.b_search.cget("text") == "Check prices" and app.lbl_tip.cget("text") == gui.PAGE_TIPS["Trade Chat"]


def test_steady_price_is_the_only_price(gui, web):
    gui.core.save_settings(gui={"by": "avg", "threshold": 30})       # an older saved choice is ignored
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    assert app.cfg["by"] == "steady"
    web.steady.update(akstiletto_prime_barrel=31, ash_prime_systems_blueprint=24)
    app.v_threshold.set(30)
    app.start()
    app.worker.join(timeout=10)
    run_queue(app)
    rows = [app.parts.rows[i] for i in app.parts.order]
    assert [(r["name"], r["steady"]) for r in rows] == [("Orphan Prime Stock", "60"), ("Akstiletto Prime Barrel", "31")]
    assert not web.order_calls()                                      # no live orders fetched for prices


def test_trade_chat_my_items_for_sale(gui, web):
    gui.core.save_settings(wfm_user="tenno.")
    app = gui.App()
    app._preload()
    run_queue(app)
    open_page(app, "Trade Chat")
    app.v_chat_kind.set("My items for sale")
    assert app.b_search.cget("text") == "Load my listings" and app.v_chat_start.get() == "WTS"
    assert app.cb_chat_order.cget("values") == gui.core.LISTING_ORDERS and app.v_chat_prices.get() is True
    app.start()                                             # Load my listings
    app.worker.join(timeout=10)
    run_queue(app)
    assert app._chat_messages == ["WTS [Ash Prime] 75p [Primed Continuity] r10 65p [Ash Prime Systems] 34p"]
    assert [app.chat_items.rows[i]["name"] for i in app.chat_items.order] == [
        "Ash Prime Set", "Primed Continuity  (R10)  x8", "Ash Prime Systems Blueprint  x2"]
    assert app.lbl_chat.cget("text") == "3 items"

    app.v_listing_show.set("Sets only")
    assert app._chat_messages == ["WTS [Ash Prime] 75p"]
    app.v_listing_show.set("Everything")
    # Leave out works for rows shown with a count or rank ("x8", "(R10)"), several at once
    rows = {app.chat_items.rows[i]["name"]: i for i in app.chat_items.order}
    app._chat_toggle(rows["Primed Continuity  (R10)  x8"])
    app._chat_toggle(rows["Ash Prime Systems Blueprint  x2"])
    assert app._chat_messages == ["WTS [Ash Prime] 75p"]
    assert app.lbl_chat.cget("text") == "1 item" and "2 left out" in app.lbl_chat_note.cget("text")
    app._chat_all()
    assert len(app.chat_items.order) == 3
    app.v_chat_prices.set(False)
    assert app._chat_messages == ["WTS [Ash Prime] [Primed Continuity] r10 [Ash Prime Systems]"]

    app.v_chat_show.set("Rivens")                           # rivens: the last choice in the same list
    app._chat_show_picked()
    assert app.v_chat_kind.get() == "My rivens for sale"
    assert app.b_search.cget("text") == "Load my rivens" and app.v_chat_prices.get() is True    # each keeps its own choices
    app._chat_list(gui.CHAT_LISTS[0][1])
    app._chat_list(gui.CHAT_LISTS[3][1])                    # back to the one you had last
    assert app.v_chat_kind.get() == "My rivens for sale"
    app.v_chat_show.set("Sets only")
    app._chat_show_picked()
    assert app.v_chat_kind.get() == "My items for sale" and app._chat_messages == ["WTS [Ash Prime]"]


def test_launch_menu(gui, monkeypatch, tmp_path):
    app = gui.App()
    ahk, ppink = tmp_path / "farm keys.ahk", tmp_path / "ppink.exe"
    ahk.write_text("")
    ppink.write_text("")
    started = []
    monkeypatch.setattr(gui.os, "startfile", started.append, raising=False)
    app.show_launch_menu()
    assert app.launch_menu.labels() == ["Nothing here yet. Add programs and sites you use a lot",
                                        "Add a program or script…", "Add a website…"]          # nothing added yet
    assert app.b_launch.cget("text") == "Add a tool ▸" and app._tool_btns == []
    for f in (ahk, ppink, ppink):                                             # the same one twice: kept once
        monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda f=f, **k: str(f))
        app.launch_menu.pick("Add a program or script…")
    assert [b.cget("text") for b in app._tool_btns] == ["F", "P"]             # each has its button straight away (no icon: its first letter)
    assert app.b_launch.cget("text") == "⋯"
    app.show_launch_menu()
    assert app.launch_menu.labels() == ["farm keys", "ppink", "-", "Add a program or script…", "Add a website…",
                                        "Organize…", "-", "Start all"]
    app.launch_menu.pick("ppink")
    assert started == [str(ppink)]
    app.launch_menu.pick("Start all")
    assert started == [str(ppink), str(ahk), str(ppink)]
    assert [i["name"] for i in gui.core.load_settings()["gui"]["launchers"]] == ["farm keys", "ppink"]  # remembered
    app.launch_menu.pick("Organize…")                                         # remove one in Organize
    app.tools_tree.selection_set("t0")
    app.tool_remove()
    app.show_launch_menu()
    assert app.launch_menu.labels() == ["ppink", "-", "Add a program or script…", "Add a website…", "Organize…"]
    ppink.unlink()                                                             # moved: offer to remove it
    app.launch_menu.pick("ppink")
    assert started == [str(ppink), str(ahk), str(ppink)] and app.cfg["launchers"] == []


def test_organize_tools_order_rename_and_top_bar_buttons(gui, monkeypatch, tmp_path):
    files = [tmp_path / n for n in ("a.ahk", "b.exe", "c.exe")]
    for f in files:
        f.write_text("")
    core.save_settings(gui={"launchers": [{"name": f.stem, "path": str(f)} for f in files]})
    started = []
    monkeypatch.setattr(gui.os, "startfile", started.append, raising=False)
    app = gui.App()
    assert app._tool_btns == []                                     # not pinned: only in the menu
    assert app.b_launch.cget("text") == "More tools ▸"
    app.organize_tools()
    rows = lambda: [app.tools_tree.rows[i]["name"] for i in app.tools_tree.order]
    assert rows() == ["a", "b", "c"] and app.tools_tree.selection() == ("t0",)
    app.tools_tree.selection_set("t2")
    app.tool_move(-1)                                               # c up
    assert rows() == ["a", "c", "b"] and app.tools_tree.selection() == ("t1",)   # stays selected
    app.tool_move(-1)
    app.tool_move(-1)                                               # already first: nothing happens
    assert rows() == ["c", "a", "b"]
    app.v_tool_name.set("Farm keys")
    app.tool_rename()
    app.tool_toggle_button()                                        # c ("Farm keys") gets a top-bar button
    app.tools_tree.selection_set("t2")
    app.tool_toggle_button()                                        # and b
    assert app.tools_tree.rows["t0"]["button"] == "✓"
    assert [b.cget("text") for b in app._tool_btns] == ["F", "B"]        # in the list's order
    app._tool_btns[1].cget("command")()
    assert started == [str(files[1])]
    saved = gui.core.load_settings()["gui"]["launchers"]
    assert [(i["name"], bool(i.get("button"))) for i in saved] == [("Farm keys", True), ("a", False), ("b", True)]
    assert [b.cget("text") for b in gui.App()._tool_btns] == ["F", "B"]  # still there next time
    app.tools_tree.selection_set("t0")
    app.tool_remove()                                               # removing a tool removes its button
    assert [b.cget("text") for b in app._tool_btns] == ["B"] and rows() == ["a", "b"]
    app.show_launch_menu()
    assert app.launch_menu.labels()[:2] == ["a", "b"]               # the menu follows the same order


def test_tools_show_their_own_icon(gui, monkeypatch, tmp_path):
    """d, Dec 23: 'can the icons be changed maybe? like the scanner to scout's icon?'."""
    monkeypatch.setattr(core, "_read_icon", lambda path, size, nr=0: path.encode() if "plain" not in path else None)
    (tmp_path / "scanner.ico").write_text("")
    script, other = tmp_path / "scan.pyw", tmp_path / "other.exe"
    for f in (script, other):
        f.write_text("")
    core.save_settings(gui={"launchers": [{"name": "Scanner", "path": str(script), "button": True},
                                          {"name": "Line", "path": "C:/line.ahk", "button": True},
                                          {"name": "Wiki", "path": "https://example.com/x", "button": True}]})
    app = gui.App()
    data = lambda: gui.base64.b64decode(app._tool_btns[0].cget("image").opts["data"]).decode()
    assert data() == str(tmp_path / "scanner.ico")                  # a script: the icon beside it
    assert app._tool_btns[0].cget("compound") == "image"
    assert [(b.cget("text"), b.cget("image")) for b in app._tool_btns[1:]] == [("L", ""), ("W", "")]      # none of its own: its first letter

    said, it = [], app.cfg["launchers"][0]
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda _t, text: said.append(text))
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(tmp_path / "plain.exe"))
    app._tool_icon_menu(it, 0, 0)
    app.tool_icon_menu.pick("Choose an icon…")
    assert "plain.exe doesn't have an icon" in said[0] and "icon" not in it   # nothing in there: kept as it was
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(other))
    app.organize_tools()
    app._organize_icon()                                            # the same menu from Organize…
    app.tool_icon_menu.pick("Choose an icon…")
    assert data() == str(other) == core.load_settings()["gui"]["launchers"][0]["icon"]
    app._organize_icon()
    app.tool_icon_menu.pick("Use its own icon")
    assert data() == str(tmp_path / "scanner.ico") and "icon" not in it


def test_version_opens_the_patch_notes(gui):
    app = gui.App()
    win = gui.show_patch_notes(app.b_search)
    text = win.text
    assert f"{core.__version__.rsplit('.', 1)[0]} (" in text.s          # this version's section is there
    assert "**" not in text.s and "## " not in text.s                    # markdown marks turned into styling
    assert "•  " in text.s


def test_trade_chat_lists_keep_their_own_texts(gui, data_dir):
    app = gui.App()
    open_page(app, "Trade Chat")
    assert app.v_chat_start.get() == "WTB"                              # Relics: WTB by default
    app.v_chat_end.set("pm me")
    app.v_chat_kind.set("My rivens for sale")
    assert (app.v_chat_start.get(), app.v_chat_end.get(), app.v_chat_prices.get()) == ("WTS", "", True)
    app.v_chat_start.set("WTS rivens:")
    app.v_chat_sep.set("|")
    app.v_chat_kind.set("Prime parts")
    assert (app.v_chat_start.get(), app.v_chat_sep.get()) == ("WTB", "")   # its own defaults
    app.v_chat_start.set("WTS")                                          # selling parts
    app.v_chat_kind.set(gui.core.CHAT_KINDS[0])
    assert (app.v_chat_start.get(), app.v_chat_end.get()) == ("WTB", "pm me")
    app._on_close()
    app2 = gui.App()                                                     # and after a restart
    assert (app2.v_chat_start.get(), app2.v_chat_end.get()) == ("WTB", "pm me")
    app2.v_chat_kind.set("My rivens for sale")
    assert (app2.v_chat_start.get(), app2.v_chat_sep.get()) == ("WTS rivens:", "|")
    app2.v_chat_kind.set("Prime parts")
    assert app2.v_chat_start.get() == "WTS"


def test_relic_runs_from_host_messages(gui, web):
    # My Relics: Axi A1 - 2 Radiant, 3 Flawless, 30 Intact; Lith G1 - 5 Intact
    core.record_relic_update({"Axi A1": 35, "Lith G1": 5},
                             [("Axi A1", "Radiant", 2), ("Axi A1", "Flawless", 3), ("Axi A1", "Intact", 30),
                              ("Lith G1", "Intact", 5)], "AlecaFrame")
    app = gui.App()
    open_page(app, "Relic Runs")
    app.set_runs_view("paste")
    assert app.b_search.cget("text") == "Check prices"
    app.runs_text.insert("1.0", ":Gem:-Mira hosts: Axi A1 4b4 Radiant (20+ Cycles) 3/4\n"
                                "Tenno42 hosts: Lith G1 2b2 Intact (4 cycles) 2/4\n"
                                "someone hosts: Axi A1 4b4 Flawless 4/4\n"
                                "nobody hosts: Neo V9 4b4 Radiant 1/4\n"
                                "just chatting\n")
    app._runs_changed()
    assert [r["relic"] for r in app._runs] == ["Axi A1", "Lith G1", "Axi A1", "Neo V9"]
    rows = [app.runs.rows[i] for i in app.runs.order]
    assert [(r["host"], r["relic"]) for r in rows] == [("Tenno42", "Lith G1"), ("Mira", "Axi A1"), ("nobody", "Neo V9")]
    g1, a1, v9 = rows                                            # ready first; the 4/4 run is hidden
    assert g1["what"] == "Ready: 5 Int" and plain(app.runs.row_tags[app.runs.order[0]]) == ("ready",)
    assert a1["have"] == "2 Rad · 3 Flaw · 30 Int" and (a1["ref"], a1["cycles"], a1["slots"]) == ("Rad", "20+", "3/4")
    assert a1["what"] == "2 Rad + refine 18 to Rad: 1650 traces"   # 3 Fla x50 + 15 Int x100
    assert v9["what"] == "Don't own"
    app.v_runs_hide_full.set(False)
    assert len(app.runs.order) == 4
    app.v_runs_hide_none.set(True)
    assert len(app.runs.order) == 3
    app.start()                                                  # prices: best part and avg per crack
    run(app)
    a1 = next(app.runs.rows[i] for i in app.runs.order if app.runs.rows[i]["relic"] == "Axi A1"
              and app.runs.rows[i]["ref"] == "Rad")
    assert a1["best"] == "Ash Prime Systems Blueprint" and a1["price"] == "50" and a1["ev"] != ""
    assert "Got prices for 2 relic(s) in 4 run(s)" in app.v_status.get()
    rows = {(app.runs.rows[i]["relic"], app.runs.rows[i]["ref"]): app.runs.rows[i] for i in app.runs.order}
    assert rows[("Axi A1", "Rad")]["missions"] == "20+"                # 4b4: one mission a cycle
    assert rows[("Lith G1", "Int")]["missions"] == "8"                  # 2b2: 4 cycles x 2 missions
    assert rows[("Axi A1", "Rad")]["alts"] == "none"                   # Ash Prime Systems: only in Axi A1
    assert rows[("Lith G1", "Int")]["alts"] == "1 relic · you have 1"    # Akstiletto Prime Barrel: in Axi A1 too
    g1 = next(i for i in app.runs.order if app.runs.rows[i]["relic"] == "Lith G1")
    app.runs.selection_set(g1)
    app.v_runs_details.set(True)                                          # Show relic details
    app._fill_run_alts()
    assert app.lbl_run_alts.cget("text") == "Akstiletto Prime Barrel is also in 1 other relic"
    assert app.lbl_run_parts.cget("text").startswith("Inside Lith G1")       # and everything in the relic
    parts = [app.run_parts.rows[i] for i in app.run_parts.order]
    barrel = next(p for p in parts if p["name"] == "Akstiletto Prime Barrel")
    assert barrel["rarity"] and barrel["intact"].endswith("%") and barrel["price"] not in ("", "?")
    alt = app.run_alts.rows["Axi A1"]
    assert (alt["own"], alt["have"], alt["intact"], alt["radiant"], alt["status"]) == (
        35, "2 Rad · 3 Flaw · 30 Int", "11%", "20%", "Yes")
    app._fill_runs()                                                       # prices update: still selected
    assert app.runs.selection() == (g1,) and "Axi A1" in app.run_alts.rows


def test_relic_runs_list_of_primes(gui, web):
    core.record_relic_update({"Axi A1": 5}, [("Axi A1", "Radiant", 5)], "AlecaFrame")
    app = gui.App()
    open_page(app, "Relic Runs")
    app.set_runs_view("paste")
    app.runs_text.insert("1.0", "Ash, Akst & Soma, Frost\n")             # short names work
    app._runs_changed()
    assert app._runs == [] and app._prime_list
    app.start()
    run(app)
    assert app._primes == ["Ash", "Akstiletto", "Soma"] and app._primes_unknown == ["frost"]
    rows = app.prime_rows.rows
    assert list(app.prime_rows.order) == ["Axi A1"]                     # 65+ ducats: only Ash Prime Systems (100)
    assert rows["Axi A1"]["own"] == 5 and rows["Axi A1"]["ducats"] == 100 and rows["Axi A1"]["have"] == "5 Rad"
    assert rows["Axi A1"]["name"] == "Ash Prime Systems  (100 · 2%)"
    assert "didn't get: frost" in app.lbl_runs.cget("text")
    app.v_runs_ducats.set("Any part")                                   # Lith G1: Akstiletto (45), Soma (15)
    assert list(app.prime_rows.order) == ["Axi A1", "Lith G1"]           # owned first
    assert app.prime_rows.rows["Lith G1"]["name"] == "Akstiletto Prime Barrel  (45 · 11%)   ·   Soma Prime Barrel  (15 · 25.33%)"
    app.v_runs_hide_none.set(True)
    assert list(app.prime_rows.order) == ["Axi A1"]
    assert "Found the relics for 3 prime(s)" in app.v_status.get()


def test_relic_runs_mixed_message(gui, web):
    core.record_relic_update({"Axi A1": 2}, [("Axi A1", "Radiant", 2)], "AlecaFrame")
    app = gui.App()
    open_page(app, "Relic Runs")
    app.set_runs_view("paste")
    app.runs_text.insert("1.0", "Lith G1, Ash 4b4r\n")                  # a relic and a Prime, Radiant
    app._runs_changed()
    assert [r["relic"] for r in app._runs] == ["Lith G1"]               # Primes need the drop tables first
    app.start()
    run(app)
    rows = {app.runs.rows[i]["relic"]: app.runs.rows[i] for i in app.runs.order}
    assert set(rows) == {"Lith G1", "Axi A1  (Ash)"}                    # Ash: every relic with Ash parts
    ash = rows["Axi A1  (Ash)"]
    assert (ash["ref"], ash["method"], ash["what"]) == ("Rad", "4b4", "Ready: 2 Rad")
    assert ash["best"] == "Ash Prime Systems Blueprint"
    assert rows["Lith G1"]["what"] == "Don't own"
    app.runs_text.insert("end", "more chat\n")                         # typing again keeps the Prime runs
    app._runs_changed()
    assert len(app.runs.order) == 2


def test_relic_trade_means_you_got_only_relics(gui):
    relic, part, plat = "/Lotus/Types/Game/Projections/T4VoidProjectionEBronze", "/Lotus/Part", gui.core.PLAT_PATH
    paths = {relic: None}
    wants = lambda gave, got: gui.App._wants_deal({"gave": gave, "got": got,
                                                   "plat_in": sum(c for p, c in got if p == plat)}, paths)
    assert wants([(plat, 300)], [(relic, 30)])                       # plain buy
    assert wants([(plat, 300), ("/Lotus/Ayatan", 1)], [(relic, 30)])  # plat + a bonus from you: still counts
    assert wants([(part, 1)], [(relic, 5)])                          # swapping a part for relics
    assert not wants([(plat, 300)], [(relic, 30), (part, 1)])       # got a part along with the relics
    assert not wants([(relic, 5)], [(plat, 40)])                     # selling relics
    assert not wants([(part, 1)], [])


def test_right_click_copy_and_send_to_trade_chat(gui):
    import types
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(40)
    app.start()
    run(app)                                                         # Orphan Stock, Ash Systems BP, Akstiletto Barrel
    ev = types.SimpleNamespace(x_root=0, y_root=0, y=0)
    app.parts.selection_set("ash_prime_systems_blueprint")
    app._row_menu(app.parts, ev)
    labels = app.row_menu.labels()
    assert labels == ["Copy Ash Prime Systems Blueprint", "Copy as chat link", "-", "Add to your wanted list…", "-", "Copy all 3 shown",
                      "Copy all 3 shown as chat links", "Send all 3 shown to Post in chat…"]
    app.row_menu.pick("Copy as chat link")
    assert app._last_copied == "[Ash Prime Systems]"
    app.row_menu.pick("Copy all 3 shown")
    assert app._last_copied == "Orphan Prime Stock\nAsh Prime Systems Blueprint\nAkstiletto Prime Barrel"
    chat_names = lambda: [app.chat_items.rows[i]["name"] for i in app.chat_items.order]
    app.row_menu.pick("Send all 3 shown to Post in chat…")             # priced parts -> the Prime parts list
    assert app.nb.cur == 5 and app.v_chat_kind.get() == "Prime parts" and app.v_chat_min.get() == 42
    assert chat_names() == ["Orphan Prime Stock", "Ash Prime Systems Blueprint", "Akstiletto Prime Barrel"]
    open_page(app, "Prime Parts", mine=False)
    app.v_filter.set("ash")                                           # a search Trade Chat can't do itself
    app._row_menu(app.parts, ev)
    app.row_menu.pick("Send all 1 shown to Post in chat…")
    assert app.v_chat_min.get() == 50 and chat_names() == ["Ash Prime Systems Blueprint"]   # Orphan left out
    assert "1 left out" in app.v_status.get()
    assert [g[0] for g in app.chat_cards.groups] == ["", "Not in your list"]           # at the end, one click away
    app._chat_toggle(app.chat_cards.groups[1][2][0]["id"])
    assert len(chat_names()) == 2 and len(app.chat_cards.groups) == 1
    open_page(app, "Prime Parts", mine=False)                         # only the ones you selected
    app.v_filter.set("")
    app.parts.selection_set("orphan_prime_stock", "akstiletto_prime_barrel")
    app._row_menu(app.parts, types.SimpleNamespace(x_root=0, y_root=0, y="orphan_prime_stock"))
    app.row_menu.pick("Send 2 selected to Post in chat…")
    assert chat_names() == ["Orphan Prime Stock", "Akstiletto Prime Barrel"]
    # a list without prices (a part's relics) still goes to Custom messages
    app.chat_custom.insert("1.0", "my old message")
    app.all_pane.relics.insert("", "end", iid="r0", values=("Axi A1", "Rare", "2%", "10%", "Yes"))
    app._row_menu(app.all_pane.relics, ev)
    app.row_menu.pick("Send all 1 shown to Post in chat…")             # asks first (fake: yes), then replaces
    assert app.v_chat_kind.get() == core.CUSTOM_KIND and app._chat_messages == ["[Axi A1 Relic]"]
    assert core.load_settings()["gui"]["chat_custom"] == app._chat_messages[0]
    # relic tables: names cleaned up, relic links
    assert app._item_link("Axi A1") == "[Axi A1 Relic]" and app._item_link("Ash Prime Set") == "[Ash Prime]"
    app.mine.insert("", "end", iid="x", values=("Axi C11 x12",) + ("",) * (len(gui.MINE_COLS) - 1))
    assert app._item_name(app.mine, "x") == "Axi C11"
    assert app.tools_tree is None or app.tools_tree._name_col is None   # My tools' list isn't an item table


def test_autopost_keys_in_settings(gui, web, data_dir):
    import os
    app = gui.App()
    dlg = gui.SettingsDialog(app)
    assert dlg.v_keys["next"].get() == "F9"
    dlg.v_keys["next"].set("^F9")
    dlg.v_keys["auto"].set("^f9")                                  # same key twice: refused, nothing saved
    gui.messagebox.shown.clear()
    dlg.save()
    assert "used twice" in gui.messagebox.shown[-1][1] and app.cfg["autopost_keys"] == {}
    dlg.v_keys["auto"].set("!a")
    dlg.save()
    assert app.cfg["autopost_keys"] == {"next": "^F9", "auto": "!a"}            # only the changed ones
    assert gui.core.load_settings()["gui"]["autopost_keys"] == {"next": "^F9", "auto": "!a"}
    app._preload()
    run_queue(app)
    open_page(app, "Trade Chat")
    app.v_chat_kind.set("Prime sets")
    app.v_chat_min.set(0)
    gui.messagebox.shown.clear()
    app._chat_autopost()
    explained = gui.messagebox.shown[-1][1]
    assert "Ctrl+F9  -  send the next message" in explained and "Alt+A posts by itself" in explained
    assert "Ctrl+F9 sends the next one, Alt+A = automatic, F12 = quit" in app.v_status.get()
    text = open(gui.core.AUTOPOST_FILE, encoding="utf-8-sig").read()
    assert "^F9:: SendNext()" in text and "!a:: ToggleAuto()" in text and "F7:: ShowLast()" in text
    dlg = gui.SettingsDialog(app)
    dlg.v_trade_only.set(False)
    dlg.reset()                                                    # Reset to defaults puts the F-keys back
    assert [dlg.v_keys[a].get() for a in ("next", "auto")] == ["F9", "F10"] and dlg.v_trade_only.get()


def test_send_relics_to_the_relics_list(gui):
    import types
    core.save_inventory_text("Lith G1 x3\nAxi A1 x2\n")
    core.record_relic_update({"Lith G1": 3, "Axi A1": 2}, None, "Relic list")
    app = gui.App()
    app.v_threshold.set(1)
    app.start()
    run(app)                                                           # prices saved
    open_page(app, "Relics", mine=True)
    app.start()
    run(app)
    shown = [app.mine.rows[i]["relic"] for i in app.mine.order]
    assert set(shown) == {"Lith G1", "Axi A1"}
    app.v_chat_popular.set(True)
    app._row_menu(app.mine, types.SimpleNamespace(x_root=0, y_root=0, y=0))
    app.row_menu.pick(f"Send all {len(shown)} shown to Post in chat…")
    assert app.v_chat_kind.get() == core.CHAT_KINDS[0]                 # 'Relics with a part worth'
    assert not app.v_chat_popular.get()                                # you picked them: all of them listed
    names = {app.chat_items.rows[i]["name"] for i in app.chat_items.order}
    assert names == {"Lith G1 Relic", "Axi A1 Relic"}                  # only the relics you were looking at


def test_history_is_a_window_opened_from_my_relics(gui):
    app = gui.App()
    assert app.history is None and "History" not in gui.PAGES                 # not a page of its own
    app._fill_history()                                         # closed: nothing to fill, no error
    app.open_history()
    assert app.history is not None and app._history_tab_active()
    first = app.history
    app.open_history()                                          # already open: the same window comes forward
    assert app.history is first
    open_page(app, "Relic Runs")
    app.set_runs_view("paste")
    assert app.lbl_page.cget("text") == "Find relic runs"


def test_host_in_vrc_from_my_relics(gui):
    import types
    core.record_relic_update({"Lith G1": 3, "Axi A1": 2}, None, "Relic list")
    app = gui.App()
    open_page(app, "Relics", mine=True)
    app._fill_mine()
    app.mine.selection_set("Axi A1", "Lith G1")                       # several relics at once
    app._row_menu(app.mine, types.SimpleNamespace(x_root=0, y_root=0, y=0))
    assert "Host 2 in VRC…" in app.row_menu.labels()
    dlg = gui.VrcHostDialog(app, ["Axi A1", "Lith G1"])
    assert dlg.lbl_preview.cget("text") == "@relicbot Axi A1\nLith G1"   # bot's defaults to start with
    dlg.v_method.set("4b4")
    dlg.v_ref.set("Radiant")
    dlg.v_squad.set("2/4")
    dlg.v_sp.set(True)
    assert dlg.lbl_preview.cget("text") == "@relicbot Axi A1 4b4 rad 2/4 SP\nLith G1 4b4 rad 2/4 SP"
    dlg.copy()
    assert app._last_copied == "@relicbot Axi A1 4b4 rad 2/4 SP\nLith G1 4b4 rad 2/4 SP"
    assert core.load_settings()["gui"]["vrc"]["method"] == "4b4"       # remembered for next time
    assert gui.VrcHostDialog(app, ["Neo N5"]).lines() == ["Neo N5 4b4 rad 2/4 SP"]
    app.parts.insert("", "end", iid="p", values=("Ash Prime Systems Blueprint",) + ("",) * (len(gui.PART_COLS) - 1))
    app.parts.selection_set("p")
    app._row_menu(app.parts, types.SimpleNamespace(x_root=0, y_root=0, y=0))
    assert not any("VRC" in label for label in app.row_menu.labels())                   # parts lists: no


def test_host_traces_farm_in_vrc(gui):
    app = gui.App()
    dlg = gui.VrcHostDialog(app, ["Meso V6"])                      # era from the relic you picked
    assert dlg.v_kind.get() == "Selected relics" and dlg.v_era.get() == "Meso"
    dlg.v_kind.set("Traces farm")
    dlg.v_squad.set("2/4")
    assert dlg.lbl_preview.cget("text") == "@relicbot Traces Meso 2/4"
    assert dlg.boxes["method"].cget("state") == "disabled" and dlg.boxes["era"].cget("state") == "readonly"
    dlg.copy()
    assert app._last_copied == "@relicbot Traces Meso 2/4"
    dlg = gui.VrcHostDialog(app, [])                               # nothing selected: straight to traces
    assert dlg.v_kind.get() == "Traces farm" and dlg.v_era.get() == "Meso"   # remembers the era
    assert dlg.lbl_relics.cget("text").startswith("To host relics, tick them")
    dlg.v_era.set("Axi")
    assert dlg.lines() == ["Traces Axi 2/4"]


def test_says_when_updates_could_not_be_checked(gui, monkeypatch):
    opened = []
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    app = gui.App()
    done = threading.Event()
    monkeypatch.setattr(core, "check_for_update", lambda: (done.set(), False)[1])
    app._check_updates()
    assert done.wait(5)
    for _ in range(100):
        app._poll()
        if app.lbl_update.cget("text"):
            break
        done.wait(0.01)
        threading.Event().wait(0.01)
    assert app.lbl_update.cget("text") == "Couldn't check for updates" and app.update_dlg is None


def test_update_popup(gui, monkeypatch):
    info = {"version": "9.0.0", "url": "page", "notes": "- **New:** stuff", "exe_url": "x", "exe_size": 10}
    opened = []
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    app = gui.App()
    app.q.put(("update", info))
    run_queue(app)
    dlg = app.update_dlg
    assert dlg is not None and "9.0.0" in app.lbl_update.cget("text")
    assert dlg.text.s.strip() == "- New: stuff"                       # the release's notes, bold marks removed
    assert dlg.b_update.cget("text") == "Open download page"          # running from source: no exe to swap
    dlg.update_now()
    assert opened == ["page"] and app.update_dlg is None
    app.q.put(("update", info))
    run_queue(app)
    app.update_dlg.skip()                                             # Skip this version: no popup for it again
    assert core.load_settings()["gui"]["skip_version"] == "9.0.0"
    app.q.put(("update", info))
    run_queue(app)
    assert app.update_dlg is None and "9.0.0" in app.lbl_update.cget("text")   # the status-bar link stays
    # as the exe: Update now downloads, then swaps and restarts
    monkeypatch.setattr(gui.core, "can_self_update", lambda: True)
    calls = []
    monkeypatch.setattr(gui.core, "download_update", lambda i, progress=None: (progress(5, 10), "new.exe")[1])
    monkeypatch.setattr(gui.core, "install_update", lambda p: calls.append(p))
    closed = []
    monkeypatch.setattr(app, "_on_close", lambda: closed.append(True))
    dlg = gui.UpdateDialog(app, info)
    assert dlg.b_update.cget("text") == "Update now"
    dlg.update_now()
    import time as _t
    for _ in range(50):
        if calls:
            break
        _t.sleep(0.02)
        run_queue(app)
    assert calls == ["new.exe"] and closed == [True]


def test_tables_shade_every_other_row_and_keep_it_after_sorting(gui):
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(1)
    app.start()
    run(app)
    striped = lambda: ["stripe" in app.parts.row_tags[i] for i in app.parts.order]
    assert striped() == [False, True, False, True]
    app._sort(app.parts, "steady", True)
    assert striped() == [False, True, False, True]                 # re-shaded in the new order
    assert app.history is None or app.history not in app._striped
    assert not app.b_stop.winfo_manager() and not app.pb.winfo_manager()   # Stop / progress only while running


def test_relic_runs_traces_farm(gui):
    core.record_relic_update({"Lith G1": 5, "Lith A2": 3, "Axi A1": 2},
                             [("Lith G1", "Intact", 5), ("Lith A2", "Intact", 1), ("Lith A2", "Radiant", 2),
                              ("Axi A1", "Intact", 2)], "AlecaFrame")
    app = gui.App()
    open_page(app, "Relic Runs")
    app.set_runs_view("paste")
    app.runs_text.insert("1.0", "Someone hosts: @Traces Lith 4b4 Intact 1/4 | 8 Daily TennoBaum\n")
    app._runs_changed()
    row = app.runs.rows[app.runs.order[0]]
    assert (row["host"], row["relic"], row["ref"], row["what"]) == ("Someone", "Traces Lith", "Int",
                                                                     "Ready: 6 Int")   # every Lith relic counts


def test_my_tools_websites(gui, monkeypatch):
    app = gui.App()
    opened = []
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    app.show_launch_menu()
    app.launch_menu.pick("Add a website…")
    url, name = app._website_vars
    url.set("not a site")
    app._website_add()
    assert app.cfg.get("launchers", []) == []                              # refused, box stays open
    url.set("www.warframe.market/profile/someone")
    app._website_add()
    assert app._save_website("https://example.com/x", "Example")
    assert app.cfg["launchers"] == [{"name": "warframe.market", "path": "https://www.warframe.market/profile/someone",
                                     "button": True},
                                    {"name": "Example", "path": "https://example.com/x", "button": True}]
    assert [b.cget("text") for b in app._tool_btns] == ["W", "E"]
    app.show_launch_menu()
    app.launch_menu.pick("Example")
    assert opened == ["https://example.com/x"] and "Opened Example" in app.v_status.get()


def test_outlook_and_resurgence_in_my_relics_lookup_and_parts(gui, web):
    web.varzia = ["/Lotus/Types/Game/Projections/T4VoidProjectionE"]          # Varzia sells Axi A1
    core.record_relic_update({"Axi A1": 2, "Lith G1": 3}, None, "AlecaFrame")
    app = gui.App()
    app.v_threshold.set(45)
    open_page(app, "Relics", mine=True)
    app.start()                                                               # Check prices
    run(app)
    app.v_only_worth.set(False)
    app._fill_mine()
    a1 = app.mine.rows["Axi A1"]
    until = core.resurgence_until_text()
    assert a1["status"] == "Resurgence"                                       # Vaulted column; until when: Outlook
    assert a1["best"] == "Ash Prime Systems Blueprint" and a1["outlook"] == f"Resurgence → {until}"
    assert app.mine.rows["Lith G1"]["status"] == "No"
    # hovering the Outlook cell explains it; anywhere else, nothing
    app._outlook_tip(app.mine, types.SimpleNamespace(x="outlook", y="Axi A1", x_root=0, y_root=0))
    assert app.mine._tip is not None and app.mine._tip_key == ("Axi A1", "outlook")
    app._outlook_tip(app.mine, types.SimpleNamespace(x="price", y="Axi A1", x_root=0, y_root=0))
    assert app.mine._tip is None
    assert app.mine._why["Axi A1"].startswith("Ash Prime Systems Blueprint: In Prime Resurgence")
    # the parts inside show each part's own outlook
    app.v_show_inside.set(True)
    app._toggle_pane("mine_inside", app.mine_pw, app.mine_bot, True, app._fill_contents)
    app.mine.selection_set("Axi A1")
    app._fill_contents()
    inside = {r["name"]: r["outlook"] for r in app.contents.rows.values()}
    assert inside["Ash Prime Systems Blueprint"].startswith("Resurgence")
    assert inside["Akstiletto Prime Barrel"] == ""             # also in Lith G1 (drops), and no price history

    open_page(app, "Relics", mine=False)
    app.v_lookup.set("a1")                                     # Relics > All shows it too
    app._lookup_now()
    run(app)
    assert app.lookup.rows["Axi A1"]["outlook"].startswith("Resurgence")


class FakeReader:
    """Stands in for core.ScreenReader: 'reads' whatever the test puts in .lines."""
    lines = ["Trade with Tenno", "AXI A1 RELIC [RADIANT]", "LITH G1 RELIC", "40 Platinum"]
    areas = []

    def __init__(self, alone=False):
        self.alone = alone

    def read(self, *area, passes=None):
        FakeReader.areas.append(area)
        return list(FakeReader.lines)

    def close(self):
        pass


def wait_for(app, kind, timeout=5):
    """Process queue messages until one of `kind` has been handled."""
    end = time.time() + timeout
    while time.time() < end:
        msg = app.q.get(timeout=timeout)
        with app.q.mutex:
            app.q.queue.appendleft(msg)                              # (first in line again: at the end, its old prices would come after newer ones)
        run_queue(app)
        if msg[0] == kind:
            return msg
    raise AssertionError(f"no {kind}")


def test_trade_watch_reads_and_prices_relics(gui, monkeypatch):
    monkeypatch.setattr(core, "ScreenReader", FakeReader)
    monkeypatch.setattr(FakeReader, "lines", list(FakeReader.lines))
    monkeypatch.setattr(gui.sys, "platform", "win32")               # (the tests also run on Linux)
    monkeypatch.setattr(gui, "WATCH_SECS", 0.05)
    core.record_relic_update({"Axi A1": 2}, None, "AlecaFrame")
    app = gui.App()
    app._preload()
    run_queue(app)
    assert app.trade_watch is None                                   # never on by itself

    picked = []
    monkeypatch.setattr(gui, "AreaPicker", lambda master, done: picked.append(done))
    monkeypatch.setattr(app, "after", lambda ms, fn: fn() if ms == 300 else None)
    app.pick_watch_area("trade")
    assert app.trade_watch is None and len(picked) == 1
    picked[-1]((100, 200, 400, 300))
    assert app.cfg["watch_area"] == [100, 200, 400, 300] and core.load_settings()["gui"]["watch_area"]
    app.toggle_trade_watch()
    tw = app.trade_watch
    assert tw.view == "prices"                                       # chat has no place yet
    assert tw is not None and app.b_watch.cget("style") == "NavLive.TButton"

    wait_for(app, "watch_read")
    assert FakeReader.areas[-1] == (100, 200, 400, 300)
    assert tw.relics == [("Axi A1", "Radiant"), ("Lith G1", None)]
    rows = lambda: [tw.tree.rows[i] for i in tw.tree.get_children()]
    end = time.time() + 5                                            # saved prices first, then live ones
    while not (rows() and rows()[0]["best"] == "Ash Prime Systems Blueprint") and time.time() < end:
        time.sleep(0.02)                                             # (until A1's best part has its price)
        run_queue(app)
    rows = rows()
    assert [r["relic"] for r in rows] == ["Axi A1 Rad", "Lith G1"]
    a1 = rows[0]
    assert a1["best"] == "Ash Prime Systems Blueprint" and a1["own"] == 2 and a1["pay"] != ""
    assert a1["seen"] == "On screen now"
    first, second = tw.tree.get_children()
    tw.tree.sel = (first,)                                          # click a relic: what's in it, priced, under it
    tw._pick_row()
    assert tw.tree.opened[first] and tw.sel_relic == "Axi A1"
    part = tw.tree.rows[tw.tree.get_children(first)[0]]
    assert part["best"] == "Ash Prime Systems Blueprint" and part["price"] not in ("", "?") and part["seen"].endswith("%")
    opened = []
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    tw._open_part(types.SimpleNamespace(x="best", y=tw.tree.get_children(first)[0]))
    assert opened == ["https://warframe.market/items/ash_prime_systems_blueprint"]
    tw._open_part(types.SimpleNamespace(x="best", y=first))
    assert len(opened) == 1
    tw.tree.sel = (second,)                                         # another one: that one opens, the first closes
    tw._pick_row()
    assert tw.tree.opened[second] and not tw.tree.opened[first]
    click = types.SimpleNamespace(x="best", y=second)
    assert tw._click_relic(click) == "break" and not tw.tree.opened[second] and tw.sel_relic is None      # again: closed
    assert tw._click_relic(click) is None                           # (and Tk selects it, which opens it)
    app._sort(tw.tree, "relic", False)                               # sortable, and stays sorted when redrawn
    app._sort(tw.tree, "relic", False)
    assert [tw.tree.rows[i]["relic"] for i in tw.tree.get_children()] == ["Lith G1", "Axi A1 Rad"]
    tw._list_rows = None
    tw._draw()
    assert [tw.tree.rows[i]["relic"] for i in tw.tree.get_children()] == ["Lith G1", "Axi A1 Rad"]
    assert re.match(r"Read in \d+\.\ds: Trade with Tenno", tw.lbl_seen.cget("text"))    # and how long it took

    monkeypatch.setattr(gui, "TRADE_OVER_SECS", 0)
    FakeReader.lines = ["nothing here"]                              # trade closed
    end = time.time() + 5
    while (tw.relics or tw.on_screen) and time.time() < end:
        time.sleep(0.02)
        run_queue(app)
    assert tw.relics == [] and tw.tree.order == []

    app.toggle_trade_watch()                                         # off again
    assert app.trade_watch is None and tw.stop_evt.is_set()
    assert app.b_watch.cget("style") != "NavLive.TButton"
    app.toggle_trade_watch()                                         # area remembered: straight on
    assert app.trade_watch is not None
    app.stop_trade_watch()


@pytest.mark.parametrize("screens, expected", [
    ((0, 0, 1920, 1080), "1920x1080+0+0"),                 # one monitor
    ((-1080, -313, 4920, 1920), "4920x1920+-1080+-313"),   # a portrait monitor left of the main one, higher up
    ((0, -1440, 2560, 2520), "2560x2520+0+-1440"),         # one above the main monitor
    ((0, 0, 5760, 1080), "5760x1080+0+0"),                 # three side by side, main on the left
])
def test_area_picker_covers_every_monitor(gui, monkeypatch, screens, expected):
    monkeypatch.setattr(gui, "virtual_screen", lambda widget=None: screens)
    placed = []
    monkeypatch.setattr(gui.AreaPicker, "geometry", lambda self, g: placed.append(g), raising=False)
    gui.AreaPicker(gui.App(), lambda area: None)
    assert placed == [expected]            # "-1080" without the + would mean 1080 from the right edge


def test_virtual_screen_without_windows_monitor_info(gui, monkeypatch):
    import ctypes
    monkeypatch.delattr(ctypes, "windll", raising=False)
    screen = types.SimpleNamespace(winfo_screenwidth=lambda: 2560, winfo_screenheight=lambda: 1440)
    assert gui.virtual_screen(screen) == (0, 0, 2560, 1440)
    assert gui.virtual_screen(None) == (0, 0, 1920, 1080)


def test_trade_watch_keeps_every_relic_named_in_chat(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [("13:01", "Ann", "WTS [Axi A1 Relic] [Lith G1 Relic] 3p each")])
    names = lambda: {tw.tree.rows[i]["relic"] for i in tw.tree.get_children()}
    end = time.time() + 5
    while "Ash Prime Systems Blueprint" not in {r.get("best") for r in tw.by_name.values()} and time.time() < end:
        time.sleep(0.02)
        run_queue(app)
    assert tw.view == "buyers" and tw.b_views["prices"].cget("text") == "Price check · 2"      # chat doesn't open it
    tw.show_view("prices")
    assert names() == {"Axi A1", "Lith G1"} and tw.lbl.cget("text").startswith("2 relics seen  ·  ")
    assert {tw.tree.rows[i]["seen"] for i in tw.tree.get_children()} == {"Trade chat"}
    tw._add_chat([{"relic": None, "ref": None, "tier": "Neo"}])       # half-read names never make the list
    look([("13:02", "Bob", "WTB [Lith G1 Relic] [Axi A1 Relic]")])    # chat scrolled: A1 kept in the list
    look([A])
    assert names() == {"Axi A1", "Lith G1"} and places() == ["Bob", "Ann"]         # the buyers go on meanwhile
    assert tw.b_views["buyers"].cget("text") == "Buyers · 2" and not any(t.shown for t in tw.tags)
    tw._clear_chat()                                                  # only the list that's open
    assert tw.tree.order == [] and len(tw.buys) == 2 and tw.lbl.cget("text").startswith("Watching for relics, prime parts, mods and arcanes")
    tw.show_view("buyers")
    tw._clear_chat()
    assert tw.buys == [] and core.load_settings()["gui"]["watch_view"] == "buyers"
    assert gui.unread_name({"tier": "Neo", "maybe": ["Neo I2", "Neo L2"]}) == "Neo I2/L2 ?"
    assert gui.unread_name({"tier": "Neo", "maybe": None}) == "Neo ?"
    app.stop_trade_watch()


def test_relics_on_screen_come_first_and_open_their_tab(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A], watch_area=[700, 100, 400, 300])
    monkeypatch.setattr(tw, "_price", lambda: None)
    monkeypatch.setattr(tw, "_price_later", lambda *a: None)
    t = [time.monotonic() + 100]
    monkeypatch.setattr(gui.time, "monotonic", lambda: t[0])
    slot = {"ref": None, "maybe": None, "box": (710, 120, 60, 14), "name_box": (710, 120, 90, 14)}

    def screen(*relics, secs=1.0):
        t[0] += secs
        tw.on_read(("trade", [f"{r} Relic" for r in relics], [{**slot, "relic": r, "tier": r.split()[0]} for r in relics]), 0.4)
    rows = lambda: [(tw.tree.rows[i]["relic"], tw.tree.rows[i]["seen"]) for i in tw.tree.get_children()]
    tw._add_chat([{"relic": r, "ref": None, "tier": r.split()[0]} for r in ("Lith G1", "Axi A1")])
    screen()
    assert rows() == [("Axi A1", "Trade chat"), ("Lith G1", "Trade chat")] and tw.view == "buyers"
    screen("Lith G1")                                                     # once in the list, where it is now
    assert rows() == [("Lith G1", "On screen now"), ("Axi A1", "Trade chat")] and sum(x.shown for x in tw.tags) == 1
    assert tw.view == "prices" and tw.lbl.cget("text") == "1 relic on screen  ·  1 checking  ·  1 more seen"
    assert tw.b_views["prices"].cget("style") == "ScopeOn.TButton" and tw.b_views["buyers"].cget("text") == "Buyers · 1"
    look([A, B])                                                          # chat is read on meanwhile
    assert places() == ["Ann", "Bob"] and rows()[0] == ("Lith G1", "On screen now")
    screen()
    assert tw.view == "prices" and rows()[0] == ("Lith G1", "On screen now") and not any(x.shown for x in tw.tags)     # (they may just have swapped one)
    screen(secs=gui.TRADE_OVER_SECS)
    assert rows() == [("Axi A1", "Trade chat"), ("Lith G1", "Trade chat")]

    assert tw.view == "buyers" and "watch_view" not in app.cfg            # over: back to where you were

    tw.mouse_at = t[0]                                                    # about to click a buyer: not now
    screen("Lith G1")
    assert tw.view == "buyers" and sum(x.shown for x in tw.tags) == 1      # (the labels in the game are there at once)
    screen("Lith G1", secs=gui.BUY_MOUSE_SECS)
    assert tw.view == "prices"
    tw.show_view("buyers")                                                # you'd rather see those meanwhile: they stay
    screen("Lith G1", "Axi A1")
    assert tw.view == "buyers"
    screen(secs=10)
    tw._toggle_options()
    screen("Lith G1")
    assert tw.view == "buyers"                                            # not while you're setting something
    tw.show_view("prices")                                                # (a click on a tab closes them)
    screen(secs=10)
    screen(secs=10)
    assert not tw.opts_open and tw.view == "prices"                       # you opened it: it stays after
    app.stop_trade_watch()


def test_trade_watch_asks_where_to_look(gui, monkeypatch):
    monkeypatch.setattr(core, "ScreenReader", FakeReader)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(gui, "WATCH_SECS", 3600)
    app, picked = gui.App(), []
    monkeypatch.setattr(gui, "AreaPicker", lambda master, done, **k: picked.append((done, k)))
    monkeypatch.setattr(app, "after", lambda ms, fn: fn() if ms == 300 else None)
    app.toggle_trade_watch()
    tw = app.trade_watch
    shown = []
    for name, w in (("chat", tw.where_parts["chat"]), ("trade", tw.where_parts["trade"]), ("list", tw.buy_box), ("relics", tw.table),
                    ("trade line", tw.where_trade)):
        monkeypatch.setattr(w, "grid", lambda name=name, **k: shown.append(name), raising=False)
    tw._show_view()
    assert shown == ["chat", "trade"] and "show it where" in tw.lbl.cget("text")
    shown.clear()
    app.pick_watch_area("chat")
    picked[-1][0]((10, 600, 500, 300))
    assert picked[-1][1] == {"chat": True} and shown == ["list"] and app.cfg["watch_area_chat"] == [10, 600, 500, 300]
    shown.clear()
    tw.show_view("prices")
    assert shown == ["relics", "trade line"]
    app.pick_watch_area("trade")
    picked[-1][0](None)                                                   # Esc
    assert "watch_area" not in app.cfg
    picked[-1][0]((700, 100, 400, 300))
    assert app.cfg["watch_area"] == [700, 100, 400, 300] and shown[-1] == "relics"
    app.stop_trade_watch()


def test_trade_watch_looks_at_chat_and_the_trade(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [], watch_area=[700, 100, 400, 300])
    tw.stop_evt.set()                                                     # the real loop: here it's run by hand
    tw.thread.join(5)
    run_queue(app)
    t, sent, asked, game = [time.monotonic() + 100], [], [], [True]
    monkeypatch.setattr(gui.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(app.q, "put", lambda m: sent.append((m[0], m[1][0])))
    monkeypatch.setattr(gui, "game_at", lambda area, own: game[0])
    monkeypatch.setattr(core, "look_at_chat", lambda reader, area, *a: setattr(reader, "chat_at", (1, 2, 3, 4)) or ([], [], []))
    monkeypatch.setattr(core, "read_trade", lambda reader, area, *a, **k: asked.append((area, k["chat_at"])) or ([], []))

    class Stop:
        left = 0

        def wait(self, secs):
            t[0] += secs
            self.left -= 1
            return self.left < 0

        def is_set(self):
            return False
    tw.stop_evt = Stop()

    def looks(n):
        sent.clear()
        tw.stop_evt.left = n
        tw._loop()
        return [what for _, what in sent]
    monkeypatch.setattr(gui, "WATCH_SECS", 1.0)
    assert looks(3) == ["chat", "trade"] * 3 and asked[0] == ([700, 100, 400, 300], (1, 2, 3, 4))
    got = looks(40)                                                       # nothing in it for a while: less often
    assert got.count("chat") == 40 and 18 <= got.count("trade") <= 21
    game[0] = False                                                       # something else is on screen there: not read at all
    asked.clear()
    looks(3)
    assert asked == [] and ("watch_read", "trade") in sent
    tw.stop_evt = gui.threading.Event()
    app.stop_trade_watch()


def test_trade_watch_remembers_it_can_read_trades(gui, monkeypatch):
    """Or Windows' reader, which is slow, looks for a trade over and over after every Start, and after it turned itself off."""
    app, tw, look, _ = buyers_window(gui, monkeypatch, [], watch_area=[1, 1, 50, 50])
    monkeypatch.setattr(gui.TradeWatch, "_loop", lambda self: None)
    found = [{"relic": "Axi A1", "ref": None, "box": None, "name_box": None, "tier": "Axi", "maybe": None, "raw": "Axi A1"}]
    tw.reader.by_shape = True
    tw.on_trade([], [])
    assert not app.cfg.get("watch_names")                                  # nothing read yet
    tw.on_trade(["Axi A1 Relic"], found)
    assert app.cfg["watch_names"]
    tw.rest()
    tw.wake()
    assert tw.reader.by_shape
    tw.reader.by_shape = False                                             # only Windows' reader could read this one
    tw.on_trade(["Axi A1 Relic"], found)
    assert not app.cfg["watch_names"]
    app.stop_trade_watch()


def test_trade_watch_says_it_needs_windows(gui, monkeypatch):
    monkeypatch.setattr(gui.sys, "platform", "linux")
    app = gui.App()
    app.toggle_trade_watch()
    assert app.trade_watch is None and "only works on Windows" in gui.messagebox.shown[-1][1]


def test_trade_watch_labels_go_under_each_relic(gui, monkeypatch):
    import ctypes
    monkeypatch.delattr(ctypes, "WinDLL", raising=False)            # (this PC's own display scaling stays out of it)
    monkeypatch.setattr(core, "ScreenReader", FakeReader)
    monkeypatch.setattr(FakeReader, "lines", [            # what ScreenReader returns: word boxes in screen pixels
        {"text": "Trade", "words": [("Trade", 300, 300, 40, 12)]},
        {"text": "Axi A1 Relic [Radiant]", "words": [("Axi", 310, 350, 24, 12), ("A1", 338, 350, 16, 12),
                                                     ("Relic", 358, 350, 34, 12), ("[Radiant]", 396, 350, 60, 12)]},
        {"text": "Lith G1 Relic", "words": [("Lith", 310, 390, 28, 12), ("G1", 342, 390, 16, 12),
                                            ("Relic", 362, 390, 34, 12)]}])
    monkeypatch.setattr(gui, "WATCH_SECS", 0.05)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    placed = {}
    monkeypatch.setattr(gui.RelicTag, "geometry", lambda self, g: placed.__setitem__(id(self), g), raising=False)
    app = gui.App()
    app._preload()
    run_queue(app)
    app.cfg["watch_area"] = [290, 290, 300, 150]
    app.start_trade_watch()
    tw = app.trade_watch
    end = time.time() + 5
    texts = lambda: [t.text for t in tw.tags if t.shown]
    while not (len(texts()) == 2 and "Ash Prime Systems BP" in texts()[0] and "Akstiletto" in texts()[1]) and time.time() < end:
        time.sleep(0.02)
        run_queue(app)
    def centre_top(g):
        w, _, x, y = (int(v) for v in re.match(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", g).groups())
        return x + w // 2, y
    # centred on the whole name ('Axi A1 Relic': 310 to 392), 2 px under it
    assert [centre_top(placed[id(t)]) for t in tw.tags] == [(351, 364), (353, 404)]
    a1, g1 = texts()
    assert a1.startswith("Ash Prime Systems BP 50p") and " rad" in a1 and "pay up to" in a1
    assert g1.startswith("Akstiletto Prime Barrel 42p")
    assert tw.tags[0].hit                                 # 50p, over the minimum (40): green

    for i, t in enumerate(tw.tags):                       # they're in screen grabs: the reader skips where they are
        at(monkeypatch, gui, t, [250, 364 + 40 * i, 200, 38])
    tw._note_labels()
    assert tw.reader.skip == [(250, 364, 200, 38), (250, 404, 200, 38)]
    monkeypatch.setattr(FakeReader, "lines", FakeReader.lines[:2])            # one relic taken out: still reading
    end = time.time() + 5
    while len(texts()) == 2 and time.time() < end:
        time.sleep(0.02)
        run_queue(app)
    assert len(texts()) == 1 and tw.reader.skip == [(250, 364, 200, 38)]

    tw.v_tags.set(False)                                  # labels off: hidden, the rest keeps going
    tw._apply_options()
    assert not any(t.shown for t in tw.tags) and app.cfg["watch_tags"] is False
    app.stop_trade_watch()
    assert tw.tags == []


def test_tag_text_is_short(gui):
    r = {"known": True, "best": "Atlas Prime Neuroptics Blueprint", "price": 49.1, "thin": False, "ev_intact": 6.8,
         "ev_radiant": 9.0, "ev_by": {"Radiant": 9.0}, "ev_thin": False,
         "outlook": ("Resurgence → Jan 7", "", "resurgence")}
    assert gui.tag_text(r, None).startswith("Atlas Prime Neuro BP 49.1p  ·  avg 6.8  ·  pay up to ")
    assert gui.tag_text(r, "Radiant").split("  ·  ")[1] == "avg 9 rad"
    assert gui.tag_text(r, None).endswith("Resurgence → Jan 7")
    assert gui.tag_text({**r, "outlook": ("Steady", "", "steady")}, None).count("  ·  ") == 2   # steady: left out
    assert gui.tag_text(None, None) == "checking…"


def test_to_tk_point_follows_display_scaling(gui, monkeypatch):
    import ctypes
    aware = []                                                        # is this thread told the real pixels?

    def tell(context):
        aware.append(context == -4)
        return -1

    def info(screen, ref):
        by = 1 if aware and aware[-1] else 1.25                       # 125% scaling
        ref._obj.rect.right, ref._obj.rect.bottom = int(1920 / by), int(1080 / by)
        return 1

    def window(point):
        seen.append((point.x, point.y, bool(aware and aware[-1])))
        return 7
    seen = []
    fake = types.SimpleNamespace(SetThreadDpiAwarenessContext=tell, MonitorFromPoint=lambda point, how: 1, GetMonitorInfoW=info,
                                 WindowFromPhysicalPoint=window, GetAncestor=lambda hwnd, how: hwnd, FindWindowW=lambda a, b: 7,
                                 GetWindowThreadProcessId=lambda hwnd, ref: 0, GetWindowTextW=lambda hwnd, name, size: setattr(name, "value", "Warframe"))
    for name in ("SetThreadDpiAwarenessContext", "GetAncestor", "FindWindowW", "WindowFromPhysicalPoint", "MonitorFromPoint", "GetMonitorInfoW",
                 "GetWindowThreadProcessId", "GetWindowTextW"):
        call = getattr(fake, name)
        setattr(fake, name, lambda *a, call=call: call(*a))           # (its own: argtypes get set on it)
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: fake, raising=False)
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=types.SimpleNamespace(GetCurrentProcessId=lambda: 5)), raising=False)
    assert gui.to_tk_point(500, 250, None) == (400, 200)              # wherever the app's own window is, minimized too
    assert gui.to_tk_point(1919, 1079, None) == (1535, 863)
    assert gui.real_game_at((0, 0, 1920, 1080)) and (1536, 864, True) in seen and all(real for _, _, real in seen)
    assert aware[-1] is False                                         # put back after
    monkeypatch.delattr(ctypes, "WinDLL")
    assert gui.to_tk_point(500, 250, None) == (500, 250)              # no Windows: unchanged


def test_trade_watch_cards_fit_the_gap_with_display_scaling(gui, monkeypatch):
    # two slots side by side, 200 screen px apart: at 125% the card may be at most 160 - 8 Tk px wide
    monkeypatch.setattr(gui, "to_tk_point", lambda x, y, w: (int(x / 1.25), int(y / 1.25)))
    app = gui.App()
    tw = types.SimpleNamespace(app=app, found=[
        {"relic": "Axi A1", "ref": None, "tier": "Axi", "box": (100, 300, 40, 12), "name_box": (100, 300, 80, 12)},
        {"relic": "Lith G1", "ref": None, "tier": "Lith", "box": (300, 300, 40, 12), "name_box": (300, 300, 80, 12)}],
        by_name={}, full_sets={}, tags=[], v_tags=types.SimpleNamespace(get=lambda: True), _hit=lambda relic: False,
        _note_labels=lambda: None)
    widths = []
    monkeypatch.setattr(gui, "RelicTag", lambda master: types.SimpleNamespace(
        show=lambda x, y, parts, hit, max_w: widths.append(max_w), hide=lambda: None))
    gui.TradeWatch._draw_tags(tw)
    assert widths == [152, 152]


def test_trade_watch_total_line(gui):
    app = gui.App()
    app.cfg["threshold"] = 40
    row = lambda price: {"known": True, "best": "X", "price": price, "thin": False, "ev_intact": 3.0,
                         "ev_radiant": 6.0, "ev_by": {}, "ev_thin": False, "outlook": ("", "", "")}
    some = [{"relic": "Axi A1"}, {"relic": "Lith G1"}, {"relic": None}, {"relic": "Neo Z10"}]
    tw = types.SimpleNamespace(on_screen=some, by_name={"Axi A1": row(50), "Lith G1": row(20)}, app=app, full_sets={})
    tw._hit, tw._worth = (lambda f: gui.TradeWatch._hit(tw, f)), (lambda f: gui.TradeWatch._worth(tw, f))
    tw._listed_relics = lambda: [(f, "") for f in some]
    pay = int(sum(core.max_pay(p, 3.0, 6.0) for p in (50, 20)))
    says = lambda: gui.TradeWatch._relics_say(tw)
    assert says() == f"4 relics on screen  ·  pay up to {pay}p total  ·  1 over your min  ·  1 not read  ·  1 checking"
    tw.on_screen = some * 2                                               # your own relics, not a trade: no total to pay
    assert says().startswith("8 relics on screen  ·  2 over your min")
    tw.on_screen = []
    assert says() == "4 relics seen  ·  1 over your min  ·  1 not read  ·  1 checking"


def test_card_shows_age_of_a_saved_price(gui):
    r = {"known": True, "best": "Atlas Prime Neuroptics Blueprint", "price": 49, "thin": False, "ev_intact": 6.8,
         "ev_radiant": 9.0, "ev_by": {}, "ev_thin": False, "outlook": ("", "", ""), "age_min": 3 * 1440 + 5}
    assert gui.tag_parts(r, None)["price"] == "49p · 3d"
    assert gui.tag_parts({**r, "age_min": 600}, None)["price"] == "49p"       # under a day: current
    assert gui.age_short(None) == ""


def test_trade_watch_same_relics_in_another_order_keep_their_prices(gui, monkeypatch):
    monkeypatch.setattr(core, "ScreenReader", FakeReader)
    monkeypatch.setattr(FakeReader, "lines", ["nothing here"])   # its own reads see no trade
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(gui, "WATCH_SECS", 3600)
    app = gui.App()
    app._preload()
    run_queue(app)
    app.cfg["watch_area"] = [0, 0, 100, 100]
    app.start_trade_watch()
    tw = app.trade_watch
    priced = []
    monkeypatch.setattr(tw, "_price", lambda: priced.append(tw.price_key))
    trade = lambda *lines: ("trade", list(lines), core.trade_relics_on_screen(lines, app._data["contents"], None))
    tw.on_read(trade("AXI A1 RELIC", "LITH G1 RELIC"))
    tw.on_read(trade("LITH G1 RELIC", "AXI A1 RELIC"))           # read in the other order: not priced again
    assert priced == [(("Axi A1", "Lith G1"), ())]
    tw.on_read(trade("LITH G1 RELIC"))
    assert priced[-1] == (("Lith G1",), ())
    tw.on_error("boom")
    tw.on_read(trade("LITH G1 RELIC"))                           # same as before the error: the line comes back
    assert "Can't read" not in tw.lbl.cget("text")
    # a stopped Trade watch's last messages don't reach the next one
    app.stop_trade_watch()
    app.start_trade_watch()
    app.q.put(("watch_read", trade("AXI A1 RELIC"), 0.1, tw))
    run_queue(app)
    assert app.trade_watch.relics == []
    app.stop_trade_watch()


def test_preload_runs_one_at_a_time(gui, monkeypatch):
    app = gui.App()
    started, go = [], threading.Event()
    monkeypatch.setattr(app, "_game_data", lambda *a, **k: started.append(1) or go.wait(5))
    app.preload_in_background()
    end = time.time() + 5
    while not started and time.time() < end:
        pass
    for _ in range(5):
        app.preload_in_background()                              # a read every second while it loads
        app._preload()
    go.set()
    end = time.time() + 5
    while app._preload_lock.locked() and time.time() < end:
        pass
    assert started == [1]


def test_my_relics_csv_has_matches_after_a_part_search(gui, tmp_path):
    app = gui.App()
    app._lookup_tab_active = lambda: False
    app._mine_tab_active = lambda: True
    app._runs_tab_active = app._trades_tab_active = lambda: False
    row = {"relic": "Axi A1", "qty": 2, "best": "Ash Prime Systems Blueprint", "price": 50, "outlook": ("", "", ""),
           "rarity": "Rare", "ev_intact": 5.0, "ev_radiant": 7.0, "vaulted": False}
    app._mine_visible = lambda: [row]
    app._mine_matches = {"Axi A1": ["Ash Prime Systems Blueprint"]}
    app.export()
    with open(tmp_path / "export.csv", encoding="utf-8") as f:
        head, first = f.read().splitlines()[:2]
    assert head.startswith("relic,matches,owned,") and first.startswith("Axi A1,Ash Prime Systems Blueprint,2,")
    app._mine_matches = {}
    app.export()
    with open(tmp_path / "export.csv", encoding="utf-8") as f:
        assert f.readline().startswith("relic,owned,")


def test_update_keeps_the_old_exe_until_the_new_one_is_up(gui, monkeypatch):
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)          # main() sets its own; put it back after
    monkeypatch.setattr(core, "can_self_update", lambda: True)
    monkeypatch.setattr(core, "setup_logging", lambda *a, **k: None)   # no log file handler left behind
    monkeypatch.setattr(core, "migrate_old_files", lambda: [])
    cleaned, timers = [], []
    monkeypatch.setattr(core, "cleanup_old_update", lambda: cleaned.append(1))

    class App(gui.App):
        def after(self, ms, fn=None, *a):
            timers.append((ms, fn))
    monkeypatch.setattr(gui, "App", App)
    gui.main()
    assert cleaned == []                                             # not before the window is up...
    assert (gui.KEEP_OLD_EXE_MS, core.cleanup_old_update) in timers  # ...a minute after


def start_with(gui, monkeypatch, mainloop):
    """main() with a small app of which only the main loop runs. -> what it asked to do later, [(ms, function)]"""
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(core, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(core, "migrate_old_files", lambda: [])
    later = []
    monkeypatch.setattr(gui, "App", type("App", (), {"after": lambda self, ms, fn: later.append((ms, fn)), "mainloop": lambda self: mainloop(later)}))
    gui.main()
    return later


def test_closed_windows_are_only_cleaned_up_on_the_windows_thread(gui, monkeypatch):
    """A tk variable that Python cleans up on another thread waits for the window. While the window waited for that thread's file, both waited forever."""
    where = []

    class Variable:                                                  # (in a closed window: they hold on to each other, so only Python's clean-up gets it)
        def __init__(self):
            self.window = [self]

        def __del__(self):
            where.append(threading.current_thread() is threading.main_thread())

    def mainloop(later):
        Variable()
        busy = threading.Thread(target=lambda: [[i] for i in range(200_000)])        # enough new things for a clean-up
        busy.start()
        busy.join()
        assert where == []
        next(fn for ms, fn in later if ms == gui.TIDY_MS)()
        assert where == [True]
    later = start_with(gui, monkeypatch, mainloop)
    assert sum(ms == gui.TIDY_MS for ms, _ in later) == 2            # and again after a while


def test_a_freeze_goes_in_the_log(gui, monkeypatch, caplog):
    monkeypatch.setattr(gui.FreezeLog, "SECS", 0.2)
    said = lambda: [r.getMessage() for r in caplog.records if "stopped responding" in r.getMessage()]

    def the_window_waits():
        end = time.monotonic() + 0.8
        while time.monotonic() < end:
            threading.Event().wait(0.05)

    def mainloop(later):
        beat = next(fn for ms, fn in later if ms == gui.FreezeLog.BEAT_MS)
        beat()
        assert said() == []                                          # nothing wrong
        the_window_waits()
        beat()
        assert len(said()) == 1 and "the_window_waits" in said()[0]
        beat()
        assert len(said()) == 1                                      # said once
    start_with(gui, monkeypatch, mainloop)
    assert not os.path.exists(core.FREEZE_FILE) and len(said()) == 1


def test_a_freeze_that_never_ended_is_told_at_the_next_start(gui, monkeypatch, caplog):
    with open(core.FREEZE_FILE, "w") as f:
        f.write('Thread 0x1 (most recent call first):\n  File "reliquary_core.py", line 314 in _update_json\n')
    start_with(gui, monkeypatch, lambda later: None)
    assert [r.getMessage() for r in caplog.records if "the last time" in r.getMessage() and "_update_json" in r.getMessage()]
    caplog.clear()
    start_with(gui, monkeypatch, lambda later: None)
    assert not [r for r in caplog.records if "the last time" in r.getMessage()]


def test_the_freeze_log_stays_off_github():
    ignored = open(os.path.join(os.path.dirname(core.__file__), ".gitignore"), encoding="utf-8").read().split()
    assert os.path.basename(core.FREEZE_FILE) in ignored


def test_aleca_dat_off_reads_nothing(gui, monkeypatch):
    app = gui.App()
    read = []
    monkeypatch.setattr(core, "import_aleca_dat", lambda *a, **k: read.append(1))
    app.check_aleca_dat()
    app.check_aleca_dat(force=True)
    assert read == [] and app.cfg["aleca_dat"] is False                     # off unless turned on


def test_aleca_dat_on_updates_relics_parts_and_history(gui, monkeypatch, data_dir):
    import json
    from test_core import DAT_INVENTORY, DE_NAMES
    dat = data_dir / "AlecaFrame" / "lastData.dat"
    dat.parent.mkdir()
    dat.write_text(json.dumps(DAT_INVENTORY), encoding="utf-8")
    monkeypatch.setattr(core, "aes_cbc_decrypt", lambda data, key, iv: data)
    monkeypatch.setattr(core, "de_relic_names", lambda: DE_NAMES)
    app = gui.App()
    app.cfg["aleca_dat"] = True

    def check(force=False):
        app.check_aleca_dat(force)
        end = time.time() + 5
        while app._dat_busy and time.time() < end:
            time.sleep(0.01)
        run_queue(app)
    check()
    totals, detail, _ts, source = core.current_inventory()
    assert totals == {"Axi A1": 5, "Lith G1": 4} and detail["Axi A1"] == {"Intact": 3, "Radiant": 2}
    assert source == "AlecaFrame file" and "Synced with AlecaFrame: 9 relics" in app.v_status.get()
    assert core.my_parts() == {"Akstiletto Prime Barrel": 5}
    reads = []
    monkeypatch.setattr(core, "read_aleca_dat", lambda *a, **k: reads.append(1))
    check()
    assert reads == []                                                       # file unchanged: not read again
    dat.unlink()
    check(force=True)
    assert "Can't find lastData.dat" in app.v_status.get()


def test_prime_parts_have_column(gui, monkeypatch):
    monkeypatch.setattr(core, "my_parts", lambda *a: {"Akstiletto Prime Barrel": 5})
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set("10")
    app.start()
    run(app)
    cols = [c[0] for c in gui.PART_COLS]
    vals = {app.parts.rows[i]["name"]: app.parts.rows[i] for i in app.parts.order}
    assert vals["Akstiletto Prime Barrel"]["have"] == 5 and vals["Ash Prime Systems Blueprint"]["have"] == ""
    assert "have" in cols


def test_dialogs_stay_on_screen(gui, monkeypatch):
    monkeypatch.setattr(gui, "work_area", lambda x, y, w=None: (0, 0, 1920, 1040))    # 1080p minus the taskbar
    win = types.SimpleNamespace(update_idletasks=lambda: None, winfo_reqwidth=lambda: 1000,
                                winfo_reqheight=lambda: 700, winfo_width=lambda: 1, winfo_height=lambda: 1)
    assert gui.on_screen(win, 100, 100) == "+100+100"
    assert gui.on_screen(win, 1500, 600) == "+910+300"          # pulled back so all of it shows
    assert gui.on_screen(win, -50, -20) == "+0+0"


def test_inventory_tab_filters_totals_and_wts(gui, monkeypatch, data_dir):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time())
    core.save_cache("pc", {"serration": {"steady": 3, "n_steady": 1, "max": {"steady": 30, "n_steady": 60}, "split": True},
                           "arcane_energize": {"steady": 7, "n_steady": 900, "max": {"steady": 120, "n_steady": 600}},
                           "kronen_prime_set": {"steady": 50, "n_steady": 10}, "kronen_prime_blade": {"steady": 10},
                           "kronen_prime_handle": {"steady": 20}})
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    open_page(app, "Mods", mine=True)
    assert "Turn it on in Settings" in app.inv_trees["Mods"]._empty.cget("text")   # off unless turned on
    assert app.inv_trees["Mods"].get_children("") == []
    app.cfg["aleca_dat"] = True
    app._fill_inv()
    mods = app.inv_trees["Mods"]
    assert list(mods.get_children("")) == ["serration"]
    row = {c: mods.set("serration", c) for c in mods._col_ids}
    assert row["ranks"] == "300× R0, 1× R10" and row["max"] == 30 and row["spare_worth"] == "900"
    assert app.lbl_inv_total.cget("text") == "1 shown  ·  spares worth 900p"
    app.v_inv_min.set("40")                                                    # min plat: on the best price
    assert app.inv_trees["Mods"].get_children("") == []
    app.v_inv_min.set("")
    app.go("Sets")
    sets = app.inv_trees["Sets"]
    assert list(sets.get_children("")) == ["kronen_prime_set", "aeolak_set"]       # Aeolak: 1 of 2 parts, shown
    assert len(sets.get_children("kronen_prime_set")) == 2                     # its parts under the ▸
    app.v_inv["prime"].set("Not prime")
    assert list(app.inv_trees["Sets"].get_children("")) == ["aeolak_set"]
    app.v_inv["prime"].set("Prime or not")
    app.v_inv["mastered"].set("Mastered")
    assert list(app.inv_trees["Sets"].get_children("")) == ["kronen_prime_set"]
    app.v_inv["mastered"].set("Mastered or not")
    app.v_inv_complete.set(True)
    assert list(app.inv_trees["Sets"].get_children("")) == ["kronen_prime_set"]
    app.v_inv_complete.set(False)
    app.set_scope(False)                                                       # All. Ash Prime: mastered, not owned
    assert "ash_prime_set" in app.inv_trees["Sets"].get_children("")
    assert app.inv_trees["Sets"].set("ash_prime_set", "mastered") == "✓"
    app.set_scope(True)
    app._send_to_chat(["Kronen Prime Set"], app.inv_trees["Sets"])           # WTS with prices, as Custom messages
    assert app.chat_custom.get("1.0", "end").strip() == "WTS [Kronen Prime] 50p"
    assert app.v_chat_kind.get() == core.CUSTOM_KIND


def test_inventory_rivens_filter_sort_and_wts(gui, monkeypatch, data_dir):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    rivens = core.inventory_rivens(RIVEN_DAT, RIVEN_INFO)
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), rivens)
    core._write_json(core.RIVENS_FILE, {"rivens": [{"name": "Sobek Crita-acrican", "link": "[Sobek Crita-acrican]",
                                                    "price": 1000, "weapon": "Sobek", "type": "Shotgun"}]})
    core._write_json(core.RIVEN_LOWS_FILE, {"weapons": {"Hek": {"low": 7, "offline": True, "ts": 1}}})
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app.inv_nb.select(app.INV_TABS.index("Rivens"))
    app._fill_inv()
    t = app.inv_trees["Rivens"]
    names = lambda: [t.set(i, "name") for i in t.get_children("")]
    assert names()[0] == "Sobek Crita-acrican" and len(names()) == 3
    row = {c: t.set("r0", c) for c in t._col_ids}
    assert row["rolls"] == 51 and row["shape"] == "3p1n" and row["listed"] == 1000 and "Multishot" in row["pos"]
    assert "7*" in [t.set(i, "low") for i in t.get_children("")]                 # only offline sellers
    assert "3 rivens  ·  1 listed for 1,000p" in app.lbl_inv_total.cget("text")
    assert "Fire Rate" in app.cb_riven_stats[0].cget("values")
    app.v_riven_stats[0].set("Multishot")
    assert names() == ["Sobek Crita-acrican"]
    app.v_riven_stats[1].set("Fire Rate")                                          # both: none has them
    assert names() == []
    app.v_riven_stats[0].set("Any stat")
    assert len(names()) == 1 and names()[0].startswith("Hek")
    app._clear_riven_filters()
    app.v_riven_shape.set("3p1n")
    assert names() == ["Sobek Crita-acrican"]
    app._clear_riven_filters()
    app.v_riven_neg.set("Zoom")
    assert names() == ["Sobek Crita-acrican"]
    app._clear_riven_filters()
    app._sort(t, "rolls", True)
    assert [t.set(i, "rolls") for i in t.get_children("")][0] == 51
    app._send_to_chat(names(), t)                                                  # Hek is in a build: left out
    text = app.chat_custom.get("1.0", "end")
    assert "[Sobek Crita-acrican] 1000p" in text and "Hek" not in text
    opened = []
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    t.selection_set("r0")
    app._inv_open(t)
    assert "type=riven&weapon_url_name=sobek" in opened[0]


def test_part_card_icons_and_price_graph(gui, monkeypatch):
    # a picture index and the part icon already on disk: lists show it, the card shows both pictures
    items = [dict(it, i18n={"en": {**it["i18n"]["en"], "thumb": "items/ak.png",
                                   "subIcon": "sub_icons/weapon/prime_barrel_128x128.png"}})
             for it in CATALOGUE if it["slug"] == "akstiletto_prime_barrel"]
    core.save_art_index(items)
    monkeypatch.setattr(core, "save_art_index", lambda cat: None)      # the test catalogue has no pictures
    os.makedirs(core.IMAGE_DIR, exist_ok=True)
    for rel in ("items/ak.png", "sub_icons/weapon/prime_barrel_128x128.png"):
        with open(core.image_file(rel), "wb") as f:
            f.write(b"\x89PNG")
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(40)
    app.start()
    run(app)
    assert "akstiletto_prime_barrel" in app.parts.images                  # its type icon
    assert "orphan_prime_stock" not in app.parts.images                   # no picture known: no icon
    app.parts.selection_set("akstiletto_prime_barrel")
    app._fill_relics()
    cv = app.all_pane.card.cv
    assert "Akstiletto Prime Barrel" in cv.texts() and "42p" in cv.texts()
    assert cv.count("image") == 2                                         # the weapon and the barrel icon
    assert gui.NOT_PROJECTED in cv.texts() and "90d" in cv.texts()
    assert cv.count("line") >= 4                                          # grid lines + the price line
    # hover: the day under the mouse
    pts, X, Y, px0, px1, py0, py1 = app.all_pane.card._plot
    app.all_pane.card._hover(types.SimpleNamespace(x=X(pts[-1][0]), y=py0 + 5))
    assert "42p   " in cv.items[app.all_pane.card._head][2]["text"] and cv.count("line", "hover") == 1
    app.all_pane.card._hover(None)
    assert cv.items[app.all_pane.card._head][2]["text"] == gui.NOT_PROJECTED and cv.count("line", "hover") == 0
    # a part never checked: the card asks warframe.market for its history once
    calls = []
    monkeypatch.setattr(gui.threading, "Thread", lambda target, daemon: types.SimpleNamespace(
        start=lambda: calls.append(target)))
    app.rows[0] = dict(app.rows[0], slug="new_part", name="New Part")
    app.all_pane.card.show(app.rows[0])
    assert len(calls) == 1 and "Getting price history…" in cv.texts()
    app.all_pane.card.draw()
    assert len(calls) == 1                                                # asked once, not on every redraw


def test_prime_parts_mine_has_the_card_and_relics_too(gui):
    """d, Dec 22: the price history only showed under All."""
    core.save_my_items({"akstiletto_prime_barrel": {"have": 3}, "soma_prime_barrel": {"have": 1}}, time.time())
    app = gui.App()
    app.cfg["aleca_dat"] = True
    app.preload_in_background = lambda: None                             # (loaded below instead)
    app.v_threshold.set(21)
    open_page(app, "Prime Parts", mine=True)
    pane, tree = app.mine_pane, app.inv_trees["Prime Parts"]
    assert pane.card.row is None and "Click a part" in pane.relics._empty.cget("text")     # item list not loaded yet
    app._preload()
    run_queue(app)
    app.start()                                                          # Check prices, on Mine
    run(app)
    assert tree.get_children("")[0] == "akstiletto_prime_barrel" == tree.selection()[0]    # the top one, like All
    texts = pane.card.cv.texts()
    assert "Akstiletto Prime Barrel" in texts and "42p" in texts and "2.0× your min   +20% in 2 wk" in texts
    assert "90d" in texts and pane.card._plot                            # the check saved its price history
    assert [r["relic"] for r in pane.relics.rows.values()] == ["Lith G1", "Axi A1"]
    app.v_hide_vaulted.set(True)
    app._hide_vaulted_changed()
    assert [r["relic"] for r in pane.relics.rows.values()] == ["Lith G1"]
    # another one clicked: it stays picked when the list is filled again
    tree.selection_set("soma_prime_barrel")
    app._fill_mine_relics()
    assert pane.card.row["name"] == "Soma Prime Barrel"
    app._fill_inv()
    assert tree.selection() == ("soma_prime_barrel",) and pane.card.row["name"] == "Soma Prime Barrel"
    # filtered out: the top one of what's left; nothing left: no card
    app.v_inv_find.set("akst")
    assert pane.card.row["name"] == "Akstiletto Prime Barrel"
    app.v_inv_find.set("nothing like it")
    assert pane.card.row is None and pane.relics.rows == {}
    # several picked: the one clicked last
    app.v_inv_find.set("")
    tree.selection_set("akstiletto_prime_barrel", "soma_prime_barrel")
    tree.focus = lambda: "soma_prime_barrel"
    app._fill_mine_relics()
    assert pane.card.row["name"] == "Soma Prime Barrel"


def test_what_else_is_in_a_relic(gui):
    """d, Dec 23, on a relic beside Prime Parts: "I want to be able to see what else is in this relic from here"."""
    core._write_json(core.MY_PARTS_FILE, {"ts": time.time(), "parts": {"Ash Prime Systems Blueprint": 2}})
    core.save_inventory_text("Axi A1 x2\n")
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(40)
    app.start()
    run(app)
    pane, tree = app.all_pane, app.parts
    inside = pane.inside

    def pick(relic):
        pane.relics.selection_set(next(i for i, r in pane.relics.rows.items() if r["relic"] == relic))
        pane._relic_clicked()
    click = lambda n: inside._click(100, inside.HEAD + n * inside.ROW + 5)
    tree.selection_set("akstiletto_prime_barrel")
    pane.picked()
    assert inside.row is None and inside.cv.texts() == []                # nothing until you click a relic
    pick("Axi A1")
    texts = inside.cv.texts()
    assert "Inside Axi A1" in texts and "you have 2" in texts and "have 2" in texts
    assert [p["name"] for p in inside.row["parts"]] == ["Ash Prime Systems Blueprint", "Akstiletto Prime Barrel", "Forma Blueprint"]
    assert "Ash Prime Systems" in texts and "50p" in texts and "Rare  ·  2% intact, 10% radiant" in texts and "can't trade" in texts
    # the part it's about and Forma don't open; another one does, and the relic stays open
    click(1), click(2)
    assert pane.card.row["name"] == "Akstiletto Prime Barrel"
    click(0)
    assert tree.selection() == ("ash_prime_systems_blueprint",) and pane.card.row["name"] == "Ash Prime Systems Blueprint"
    assert pane.relic == "Axi A1" == inside.row["relic"] and inside.part == "ash_prime_systems_blueprint"
    # one the list hasn't got (you searched for something else) opens too, and stays when prices arrive
    app.v_filter.set("ash")
    pick("Axi A1")
    click(1)
    assert tree.selection() == () and pane.card.row["name"] == "Akstiletto Prime Barrel" and pane.relic == "Axi A1"
    app._fill_parts()
    assert tree.selection() == () and pane.card.row["name"] == "Akstiletto Prime Barrel"
    # until you pick one in the list, or search again
    tree.selection_set("ash_prime_systems_blueprint")
    pane.picked()
    assert pane.card.row["name"] == "Ash Prime Systems Blueprint"
    click(1)
    app.v_filter.set("orphan")
    assert pane.card.row["name"] == "Orphan Prime Stock" and pane.relic is None and inside.row is None     # it's in no relic
    # the x closes it
    app.v_filter.set("")
    tree.selection_set("akstiletto_prime_barrel")
    pane.picked()
    pick("Lith G1")
    assert "you have none" in inside.cv.texts() and "Soma Prime Barrel" in inside.cv.texts()
    inside._click(690, 10)
    assert pane.relic is None and pane.relics.selection() == () and inside.row is None


def test_a_relic_on_mine_opens_parts_you_dont_have(gui):
    core.save_my_items({"akstiletto_prime_barrel": {"have": 3}}, time.time())
    app = gui.App()
    app.cfg["aleca_dat"] = True
    app._preload()
    run_queue(app)
    open_page(app, "Prime Parts", mine=True)
    pane, tree = app.mine_pane, app.inv_trees["Prime Parts"]
    pane.relics.selection_set(next(i for i, r in pane.relics.rows.items() if r["relic"] == "Axi A1"))
    pane._relic_clicked()
    pane.open_part("ash_prime_systems_blueprint")
    assert pane.card.row["name"] == "Ash Prime Systems Blueprint" and tree.selection() == ()
    app._fill_inv()                                                      # your things were read again: still there
    assert pane.card.row["name"] == "Ash Prime Systems Blueprint" and pane.relic == "Axi A1"
    pane.open_part("akstiletto_prime_barrel")
    assert tree.selection() == ("akstiletto_prime_barrel",) and pane.card.row["name"] == "Akstiletto Prime Barrel"


def test_a_relics_parts_find_room_in_a_low_window(gui):
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(40)
    app.start()
    run(app)
    app.parts.selection_set("akstiletto_prime_barrel")
    app.all_pane.picked()
    pane = app.all_pane
    shown = {}
    for name, w in (("relics", pane.relics.box), ("back", pane.back), ("inside", pane.inside.cv)):
        w.pack = lambda n=name, **k: shown.__setitem__(n, True)
        w.pack_forget = lambda n=name: shown.pop(n, None)

    def at(height):
        pane.right.winfo_height = lambda: height
        pane._fit()
        return set(shown), pane.card.graph
    assert at(900) == ({"relics"}, True)
    pane.relics.selection_set(next(i for i, r in pane.relics.rows.items() if r["relic"] == "Axi A1"))
    pane._relic_clicked()
    assert at(900) == ({"relics", "inside"}, True)
    assert at(500) == ({"back", "inside"}, True)                         # in place of the relics
    assert at(400) == ({"back", "inside"}, False)                        # and of the price graph
    pane.close_relic()
    assert (set(shown), pane.card.graph) == ({"relics"}, True)


def test_mine_card_matches_all(gui):
    core.save_my_items({"akstiletto_prime_barrel": {"have": 3}}, time.time())
    app = gui.App()
    app.cfg["aleca_dat"] = True
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(40)
    app.start()
    run(app)
    app.parts.selection_set("akstiletto_prime_barrel")
    app._fill_relics()
    open_page(app, "Prime Parts", mine=True)
    assert app.mine_pane.card.row == app.all_pane.card.row
    assert app.mine_pane.card.cv.texts() == app.all_pane.card.cv.texts()


def test_main_blueprints_show_the_item(gui, monkeypatch):
    """d, Dec 22: the drawn blueprint sheet looked like a picture that failed to load; just the item, no blue."""
    bp = "sub_icons/blueprint_128x128.png"
    arts = {"Ash Prime Blueprint": ("items/ash.png", bp), "Bo Prime Blueprint": ("items/bo.png", bp),
            "Caliban Prime Blueprint": ("", bp), "Ash Prime Systems Blueprint": ("items/sys.png", "sub_icons/sys.png")}
    monkeypatch.setattr(core, "part_art", lambda name: arts.get(name, ("", "")))
    os.makedirs(core.IMAGE_DIR, exist_ok=True)
    for rel in ("items/ash.png", "sub_icons/sys.png"):
        with open(core.image_file(rel), "wb") as f:
            f.write(b"\x89PNG")
    app = gui.App()
    art, started = app.art, []
    monkeypatch.setattr(gui.threading, "Thread", lambda target, daemon: types.SimpleNamespace(
        start=lambda: started.append(target)))
    icon = lambda name: art.list_icon("part", name)[1]
    assert icon("Ash Prime Blueprint") is art.get("items/ash.png", gui.LIST_SHRINK) is not None
    assert icon("Ash Prime Systems Blueprint") is art.get("sub_icons/sys.png", gui.LIST_SHRINK)   # its type's icon
    letters = icon("Caliban Prime Blueprint")                                 # warframe.market has no picture
    assert letters is not None and letters is art.photos["BP"]
    # not on disk yet: no icon until it's downloaded, and 'BP' when that fails
    assert icon("Bo Prime Blueprint") is None and art.wanted == ["items/bo.png"] and len(started) == 1
    monkeypatch.setattr(core, "fetch_image", lambda rel: None)
    started[0]()
    assert app.q.get_nowait() == ("art_ready",) and icon("Bo Prime Blueprint") is letters
    # the card: the item's own picture with a BP badge
    app.all_pane.card.show({"slug": "ash_prime_blueprint", "name": "Ash Prime Blueprint", "steady": 5})
    assert "BP" in app.all_pane.card.cv.texts() and app.all_pane.card.cv.count("image") == 1


def test_clicked_picture_downloads_before_the_lists(gui, monkeypatch):
    app = gui.App()
    monkeypatch.setattr(gui.threading, "Thread", lambda target, daemon: types.SimpleNamespace(start=lambda: None))
    art = app.art
    for rel in ("a.png", "b.png", "c.png"):
        art.get(rel, gui.LIST_SHRINK)
    art.get("card.png")                                                       # the part you clicked
    assert art.wanted == ["a.png", "card.png", "b.png", "c.png"]              # a.png is being downloaded
    art.get("c.png")
    art.get("a.png")
    art.get("b.png", gui.LIST_SHRINK)
    assert art.wanted == ["a.png", "c.png", "card.png", "b.png"]


def test_rows_have_no_focus_box(gui):
    """d, Dec 22: a small dotted box beside the picture of the selected row."""
    gui.App()
    for name in ("Treeview.Item", "Icon.Treeview.Item"):
        assert "focus" not in str(gui.ttk.STYLES["layouts"][name])


def test_a_graph_has_round_prices_at_its_side(gui):
    # d, Dec 24: "try to make this graph more readable. simplify" (it said 73, 125 and 177)
    assert gui.axis_steps(73, 177) == [50, 100, 150, 200] and gui.axis_steps(19, 20) == [19, 20] and gui.axis_steps(5, 5) == [4, 5, 6]
    for lo in (0, 0.4, 3, 47, 999, 45000):
        for more in (0, 0.3, 8, 77, 3000):
            steps = gui.axis_steps(lo, lo + more)
            assert 2 <= len(steps) <= 5 and steps[0] <= lo and steps[-1] >= lo + more and len({b - a for a, b in zip(steps, steps[1:])}) == 1


def test_price_graph_thins_long_ranges(gui):
    day0 = int(time.time() // core.DAY) - 800
    core.record_price_history("pc", {"akstiletto_prime_barrel": {day0 + i: (10 + i % 5, 10, 2, 9, 11)
                                                                 for i in range(800)}})
    app = gui.App()
    row = {"slug": "akstiletto_prime_barrel", "name": "Akstiletto Prime Barrel", "steady": 42, "relics": []}
    app.all_pane.card.show(row)
    assert "2y" in app.all_pane.card.cv.texts() and "All" in app.all_pane.card.cv.texts()   # the saved history reaches that far
    assert len(app.all_pane.card._points()) == 90 and not app.all_pane.card._spans         # 90 days: every day
    app.all_pane.card._set_range(None)
    pts = app.all_pane.card._points()
    assert len(pts) <= gui.GRAPH_POINTS and sum(v for *_, v in pts) == 1600   # every sale still counted
    first, last = pts[0][0], app.all_pane.card._spans[pts[0][0]]
    assert last > first                                                   # a point covers a few days
    pts, X, Y, px0, px1, py0, py1 = app.all_pane.card._plot
    app.all_pane.card._hover(types.SimpleNamespace(x=X(first), y=py0 + 5))
    assert " – " in app.all_pane.card.cv.items[app.all_pane.card._head][2]["text"]


def test_trade_watch_buyers_lists_people_who_want_what_you_have(gui, monkeypatch):
    monkeypatch.setattr(core, "ScreenReader", FakeReader)
    monkeypatch.setattr(FakeReader, "lines", [
        "[22:51] SyrupliteG: WTB [Akstiletto Prime Barrel] 45p", "[22:51] OtherO: WTB [Soma Prime Barrel] 20p",
        "[22:52] RelicguyO: wtb [Axi A1 Relic] pmo", "[22:52] RivenguyO: WTB riven [Sobek] 90p"])
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(gui, "WATCH_SECS", 3600)
    monkeypatch.setattr(gui, "BOOK_SECS", 0)
    late = time.mktime((2026, 12, 22, 22, 52, 5, 0, 0, -1)) - time.perf_counter()
    monkeypatch.setattr(gui.time, "time", lambda: late + gui.time.perf_counter())
    beeps = []
    monkeypatch.setattr(gui, "beep", lambda: beeps.append(1))
    core.record_relic_update({"Axi A1": 2}, None, "AlecaFrame")
    core._write_json(core.MY_ITEMS_FILE, {"ts": 1, "items": {"akstiletto_prime_barrel": {"have": 3, "ranks": {"0": 3}}}})
    core._write_json(core.RIVENS_FILE, {"ts": time.time(), "rivens": [
        {"name": "Sobek Crita-acrican", "link": "", "price": 100, "weapon": "Sobek", "type": "Shotgun"},
        {"name": "Sobek Visi-satitox", "link": "", "price": 700, "weapon": "Sobek", "type": "Shotgun"}]})
    app = gui.App()
    app._preload()
    run_queue(app)
    app.cfg.update(watch_area_chat=[10, 600, 500, 300], aleca_dat=True, threshold=40)
    app.start_trade_watch()
    tw = app.trade_watch
    wait_for(app, "watch_read")
    rows = lambda: {r["who"].removesuffix("  ✓"): r for r in (tw.buy_tree.rows[i] for i in tw.buy_tree.get_children()) if r["who"]}
    assert set(rows()) == {"Syruplite", "Relicguy", "Rivenguy"}          # no Soma barrel: that buyer isn't shown
    assert list(rows())[0] == "Syruplite" and beeps == [1]               # newest last, one beep
    end = time.time() + 5
    while rows()["Syruplite"]["worth"] in ("", "\u2026") and time.time() < end:
        time.sleep(0.02)
        run_queue(app)
    got = rows()["Syruplite"]
    assert (got["offer"], got["worth"], got["have"]) == ("45p", "42p", 3)
    assert rows()["Rivenguy"]["worth"] == "100-700p" and rows()["Rivenguy"]["have"] == 2

    tw.buy_tree.sel = (tw.buy_tree.order[list(rows()).index("Syruplite")],)
    tw._pick_buyer()
    assert "WTB [Akstiletto Prime Barrel] 45p" in tw.lbl_buyer.cget("text")
    tw._copy_whisper()
    assert app._last_copied == "/w Syruplite hi! wts [Akstiletto Prime Barrel] 45p"
    assert rows()["Syruplite"]["who"].endswith("✓")                      # had theirs

    d = app._data                                                        # posts again, name read a bit differently
    lines = ["[22:55] Syrup1iteG: WTB [Akstiletto Prime Barrel] 50p"]
    tw.on_read(("chat", lines, core.buyers_in_chat(lines, tw._book(d)), []))
    assert list(rows())[-1] == "Syruplite" and len(rows()) == 3 and rows()["Syruplite"]["offer"] == "50p"     # same place
    assert beeps == [1]
    tw._clear_chat()
    assert tw.buy_tree.order == [] and "nobody wants" in tw.lbl.cget("text")
    app.stop_trade_watch()


def buyers_window(gui, monkeypatch, lines, rivens=(), **cfg):
    """Trade Watch reading chat, by the game's letters, with one look taken: (app, tw, look(lines), who is where)."""
    class Exact(FakeReader):
        exact = True
    monkeypatch.setattr(core, "ScreenReader", Exact)
    monkeypatch.setattr(FakeReader, "lines", [])
    monkeypatch.setattr(gui, "WATCH_SECS", 3600)
    noon = time.mktime((2026, 12, 22, 13, 0, 30, 0, 0, -1))                  # before the messages: none is too old
    noon -= time.perf_counter()
    monkeypatch.setattr(gui.time, "time", lambda: noon + gui.time.perf_counter())
    monkeypatch.setattr(gui, "beep", lambda: None)
    monkeypatch.setattr(core, "riven_weapons", lambda: ["Torid", "Magistar", "Verglas", "Sobek"])
    core.record_relic_update({"Axi A1": 2}, None, "AlecaFrame")
    core._write_json(core.MY_ITEMS_FILE, {"ts": 1, "items": {"akstiletto_prime_barrel": {"have": 3, "ranks": {"0": 3}}}})
    core._write_json(core.RIVENS_FILE, {"ts": time.time(), "rivens": [
        {"name": f"{w} Crita-acrican", "link": "", "price": 100, "weapon": w, "type": "Shotgun"} for w in rivens]})
    app = gui.App()
    app._preload()
    run_queue(app)
    app.cfg.update(watch_area_chat=[10, 600, 500, 300], aleca_dat=True, threshold=40, **cfg)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    app.start_trade_watch()
    monkeypatch.setattr(gui.sys, "platform", "linux")
    tw = app.trade_watch
    for _ in range(400):                         # its own first look (nothing there), and your rivens: done before the test goes on
        if tw.rivens_asked and not app.q.empty() and not any(t.name.endswith("(_refresh_rivens)") for t in threading.enumerate()):
            break
        threading.Event().wait(0.005)

    def look(lines, secs=1):
        """[(time, who, text)] in chat, secs after the last look."""
        tw.clock += secs
        found = core._buyers([(t, who, [text]) for t, who, text in lines], tw._book(app._data), str.__eq__)
        named = core.trade_relics_from_text([text for _, _, text in lines], app._data["contents"], None, strict=True)
        tw.on_read(("chat", ["[%s] %s: %s" % x for x in lines], found, [{"relic": r, "ref": ref, "tier": r.split()[0]} for r, ref in named]))
    look(lines)
    return app, tw, look, lambda: [tw.buy_tree.rows[i]["who"] for i in tw.buy_tree.get_children()]


A, B, C, D = (("13:0%d" % n, who, "WTB [Akstiletto Prime Barrel]") for n, who in enumerate(("Ann", "Bob", "Cat", "Dee")))


def test_buyers_keep_their_place_and_run_out_after_leaving_chat(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A, B, C])
    assert places() == ["Ann", "Bob", "Cat"]                                 # like chat: the newest at the bottom
    tree = tw.buy_tree
    bob = tree.get_children()[1]
    look([A, C, D], 1)
    dee = tree.get_children()[3]
    assert places() == ["Ann", "Bob", "Cat", "Dee"]
    assert "new" in tree.item(dee, "tags") and "new" not in tree.item(bob, "tags")       # tinted for a moment
    look([A, C, D], 130)                                                     # Bob left chat two minutes ago
    assert "new" not in tree.item(dee, "tags")
    assert places() == ["Ann", "", "Cat", "Dee"] and tree.get_children()[1] != bob       # a gap, the others don't move
    tree.sel = (tree.get_children()[2],)
    tw._pick_buyer()
    look([D, ("13:09", "Bob", A[2])])
    assert places() == ["Ann", "", "Cat", "Dee", "Bob"]
    look([D], 300)                                                           # the one you clicked stays
    assert places() == ["", "", "Cat", "Dee"]
    tw.on_read(("chat", [], [], []))                                           # in another tab: nothing runs out
    tw.clock_at -= 900
    tw.on_read(("chat", [], [], []))
    assert places() == ["", "", "Cat", "Dee"]
    app._sort(tree, "who", False)
    app._sort(tree, "who", False)                                            # sorting is up to you: Z to A
    look([D, C, ("13:10", "Ann", A[2])])
    assert places() == ["Dee", "Cat", "Ann"]                                 # and new ones don't move the lines again
    app.stop_trade_watch()


def test_buyers_go_five_minutes_after_their_post(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [], whisper_now=False)
    at = lambda h, m, s=0: monkeypatch.setattr(gui.time, "time", lambda: time.mktime((2026, 12, 22, h, m, s, 0, 0, -1)))
    monkeypatch.setattr(tw, "after", lambda ms, fn: None)
    at(13, 4, 30)
    e = ("13:04", "Eve", A[2])
    look([A, B, C, D, e])                                                    # 13:00 can be from 13:00:59: over at 13:06
    tw.buy_sent.add(("Ann", next(iter(tw.buys[0]["wants"]))))                # whispered: the ✓ doesn't keep her any longer
    line = lambda who: next(i for i in tw.buy_tree.get_children() if tw.buy_tree.rows[i]["who"].startswith(who))
    tw._click_list(types.SimpleNamespace(x="list", y=line("Dee")))
    tw.buy_tree.sel = (line("Bob"),)
    tw._pick_buyer()
    seen = lambda: [w.split()[0] for w in places() if w]
    at(13, 5, 59)
    look([A, B, C, D, e])
    assert seen() == ["Ann", "Bob", "Cat", "Dee", "Eve"]
    at(13, 6, 1)
    look([A, B, C, D, e])                                                    # still in chat, and it doesn't come back
    look([A, B, C, D, e])
    assert seen() == ["Bob", "Cat", "Dee", "Eve"]
    at(13, 7, 1)
    look([A, B, C, D, e, ("13:07", "Ann", A[2])])                            # posted again: a new five minutes
    assert seen() == ["Cat", "Dee", "Eve", "Ann"] and tw.sel_buy is None     # also the one you clicked
    at(13, 10, 1)
    tw.on_read(("chat", [], [], []))                                           # in another tab: only what's too old
    assert seen() == ["Dee", "Ann"]                                          # Dee is on your list: until her whisper
    tw._empty_list()
    look([])
    assert seen() == ["Ann"]
    app.stop_trade_watch()


def test_buyers_who_post_again_go_to_the_bottom(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A, B, C, D])
    tree = tw.buy_tree
    ann = tree.get_children()[0]
    tree.sel = (ann,)
    tw._pick_buyer()
    look([A, B, C, D])
    assert places() == ["Ann", "Bob", "Cat", "Dee"]                          # the same posts, read again
    again = ("13:08", "Ann", "WTB [Akstiletto Prime Barrel] 50p")
    look([A, B, C, D, again])                                                # her first post is still in chat too
    assert places() == ["", "Bob", "Cat", "Dee", "Ann"] and tree.get_children()[-1] == ann
    assert (tree.rows[ann]["time"], tree.rows[ann]["offer"]) == ("13:08", "50p") and "new" in tree.item(ann, "tags")
    assert tw.sel_buy["who"] == "Ann"                                        # still the one you clicked
    look([A, B, C, D, again])
    assert places() == ["", "Bob", "Cat", "Dee", "Ann"]
    look([again, ("13:09", "Ann", A[2])])                                    # already at the bottom: nothing moves
    assert places() == ["", "Bob", "Cat", "Dee", "Ann"] and tree.rows[ann]["time"] == "13:09"
    look([("13:09", "Bob", B[2]), ("13:10", "Dee", D[2])])
    assert places() == ["", "", "Cat", "", "Ann", "Bob", "Dee"]
    look([("13:11", "Cat", C[2])])
    assert places() == ["", "", "", "", "Ann", "Bob", "Dee", "Cat"]          # nothing moves up yet
    app.stop_trade_watch()


def test_buyers_move_up_into_empty_places_soon(gui, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    app, tw, look, places = buyers_window(gui, monkeypatch, [A, B, C, D])
    tree = tw.buy_tree
    cat = tree.get_children()[2]
    now[0] += 500                                                            # full of buyers all that time
    look([A, B, C, D])
    tree.sel = (cat,)
    tw._pick_buyer()
    b2 = ("13:08", "Bob", B[2])
    look([A, C, D, b2])
    assert places() == ["Ann", "", "Cat", "Dee", "Bob"]
    now[0] += 4
    a2 = ("13:09", "Ann", A[2])
    look([C, D, b2, a2])
    now[0] += gui.BUY_CLOSE_SECS - 5
    look([C, D, b2, a2])
    assert places() == ["", "", "Cat", "Dee", "Bob", "Ann"]                  # not yet
    now[0] += 1
    look([C, D, b2, a2])
    assert places() == ["Cat", "Dee", "Bob", "Ann"]                          # all at once, a few seconds after the first one
    assert tree.get_children()[0] == cat and tree.selection() == (cat,) and tw.sel_buy["who"] == "Cat"
    d2 = ("13:10", "Dee", D[2])
    look([C, b2, a2, d2])
    now[0] += gui.BUY_CLOSE_SECS + 20
    tw._mouse_moved(types.SimpleNamespace(widget=tree))                      # you're about to click one
    look([C, b2, a2, d2])
    now[0] += gui.BUY_MOUSE_SECS - 1
    tw._mouse_moved(types.SimpleNamespace(widget=tw.lbl_green))              # (elsewhere: doesn't count)
    look([C, b2, a2, d2])
    assert places() == ["Cat", "", "Bob", "Ann", "Dee"]
    now[0] += 1
    look([C, b2, a2, d2])
    assert places() == ["Cat", "Bob", "Ann", "Dee"]
    look([C, a2, d2, ("13:11", "Bob", B[2])])
    assert places() == ["Cat", "", "Ann", "Dee", "Bob"]
    monkeypatch.setattr(tw, "_room", lambda: 4)
    look([C, a2, d2, ("13:11", "Bob", B[2])])
    assert places() == ["Cat", "Ann", "Dee", "Bob"]                          # full: right away
    app.stop_trade_watch()


def test_buyers_name_cut_short_isnt_another_buyer(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [("13:01", "Some_On", A[2]), ("13:01", "Bob", B[2] + " 5p")])
    look([("13:01", "Some_One", A[2])])
    assert places() == ["Some_One", "Bob"]                                   # the mouse was over its end
    look([("13:01", "Some", A[2]), ("13:02", "Some_O", A[2])])               # (another minute: somebody else)
    assert places() == ["Some_One", "Bob", "Some_O"]
    app.stop_trade_watch()


def test_buyers_full_list_drops_the_longest_gone(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A, B, C])
    monkeypatch.setattr(tw, "_room", lambda: 3)
    look([B, C], 20)
    look([C, D], 5)
    assert places() == ["Bob", "Cat", "Dee"]                                 # Ann was gone 20 s
    look([C, D, ("13:05", "Ann", A[2])], 5)
    assert places() == ["Bob", "Cat", "Dee", "Ann"] and tw.buy_tree.top == 1       # Bob only 5 s: scrolled to the end
    app.stop_trade_watch()


def test_buyers_one_line_each_with_what_you_have_first(gui, monkeypatch):
    long = ("13:01", "Ann", "WTB rivens [Torid] 90p [Sobek] 60p [Magistar] 80p [Verglas] 20p")
    app, tw, look, places = buyers_window(gui, monkeypatch, [long, ("13:02", "Bob", "WTB [Soma Prime Barrel] 20p")],
                                          rivens=("Sobek", "Verglas"))
    tree = tw.buy_tree
    row = lambda who: next(tree.rows[i] for i in tree.get_children() if tree.rows[i]["who"].startswith(who))
    assert places() == ["Ann"]                                               # Bob wants what you don't have
    assert row("Ann")["want"] == "Sobek, Verglas rivens"                     # and behind it, in grey:
    assert tw.buy_missing == {tree.get_children()[0]: ["Torid riven", "Magistar riven"]}
    assert (row("Ann")["offer"], row("Ann")["have"]) == ("60p, 20p", "1, 1")     # (you list them at 100p)
    kids = [tree.rows[i] for i in tree.get_children(tree.get_children()[0])]
    assert [(k["want"], k["offer"]) for k in kids] == [("Sobek riven", "60p"), ("Verglas riven", "20p"),
                                                       ("Torid riven, Magistar riven", "")]
    tree.sel = (tree.get_children(tree.get_children()[0])[1],)               # one of them: a whisper about that
    tw._pick_buyer()
    tw._copy_whisper()
    assert app._last_copied == "/w Ann hi! wts verglas riven 20p"
    tw.v_mine_only.set(False)
    tw._filter_buyers()
    assert set(places()) == {"Ann  ✓", "Bob"} and row("Bob")["have"] == "-"
    look([long], 30)                                                         # what you don't have goes a lot sooner
    assert places() == ["Ann  ✓"] and app.cfg["watch_mine_only"] is False
    app.stop_trade_watch()


def test_buyers_lowballs_can_be_hidden(gui, monkeypatch):
    """Off until you want it. A quarter or more under Worth for everything they want from you; never without a price."""
    want = "WTB [Akstiletto Prime Barrel]"
    lines = [("13:01", "Ann", want + " 30p"), ("13:02", "Bob", want + " 32p"), ("13:03", "Cat", want),
             ("13:04", "Dee", want + " 10p, any [Sobek] riven"), ("13:05", "Eve", want + " 10p"), ("13:06", "Fay", want + " 60p")]
    app, tw, look, places = buyers_window(gui, monkeypatch, [], rivens=("Sobek",))
    tw.buy_prices["akstiletto_prime_barrel"] = (40, None)
    look(lines)
    assert places() == ["Ann", "Bob", "Cat", "Dee", "Eve", "Fay"] and "hidden" not in tw.lbl.cget("text")
    tw.v_hide_low.set(True)
    tw._filter_buyers()
    assert places() == ["Bob", "Cat", "Dee", "Fay"] and app.cfg["watch_hide_low"] is True        # at once, no gaps
    assert tw.lbl.cget("text").endswith("2 lowballs hidden") and tw.lbl.cget("text").startswith("4 buyers")
    dee = next(b for b in tw.buys if b["who"] == "Dee")
    assert len(tw._wants_on(dee, None)) == 2                                  # the whisper still offers both
    # who you clicked, whispered or put on your list stays, also when they post a lower price
    who = {b["who"]: b for b in tw.buys}
    monkeypatch.setattr(tw, "_warn_old", lambda secs: None)
    tw.v_whisper.set(True)
    tw._put_on_list(who["Bob"], None)
    tw._copy_line(who["Fay"], None)
    look([(t, w, want + " 5p") for t, w in (("13:07", "Bob"), ("13:08", "Fay"), ("13:09", "Cat"))])
    assert [p for p in places() if p] == ["Dee", "Bob", "Fay  ✓"]
    tw.v_hide_low.set(False)
    tw._filter_buyers()
    assert {"Ann", "Eve", "Cat"} <= set(places()) and app.cfg["watch_hide_low"] is False
    app.stop_trade_watch()


def test_buyers_hidden_lowballs_dont_beep_or_flash(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [], watch_hide_low=True)
    beeps, want = [], "WTB [Akstiletto Prime Barrel]"
    monkeypatch.setattr(gui, "beep", lambda: beeps.append(1))
    monkeypatch.setattr(tw, "_price_buys", lambda slugs: None)
    tw.buy_prices.clear()
    low, fair = ("13:01", "Ann", want + " 10p"), ("13:02", "Bob", want + " 45p")
    look([low, fair])
    assert places() == [] and not beeps and "hidden" not in tw.lbl.cget("text")       # its price isn't in yet
    tw.show_prices({"akstiletto_prime_barrel": (40, None)})
    assert places() == ["Bob"] and "1 lowball hidden" in tw.lbl.cget("text")
    look([low, fair])
    look([low, fair])
    assert places() == ["Bob"] and len(beeps) == 1
    tw._clear_chat()
    tw.buy_prices.clear()                                                     # it never comes: shown after a few seconds
    look([low])
    assert places() == []
    look([low], gui.BUY_PRICE_SECS)
    assert places() == ["Ann"]
    app.stop_trade_watch()


def test_buyers_filters_by_kind_word_and_buyer(gui, monkeypatch):
    lines = [("13:01", "Ann", "WTB [Sobek] riven 60p"), ("13:02", "Bob", "WTB [Axi A1 Relic] 5p"), D]
    app, tw, look, places = buyers_window(gui, monkeypatch, lines, rivens=("Sobek",))
    assert places() == ["Ann", "Bob", "Dee"]
    tw.v_kinds["rivens"].set(False)
    tw._filter_buyers()
    assert places() == ["Bob", "Dee"] and app.cfg["watch_kinds_off"] == ["rivens"]
    tw.v_kinds["rivens"].set(True)
    tw.v_only.set("relic, sobek")
    tw._filter_buyers()
    assert set(places()) == {"Ann", "Bob"}
    tw.v_only.set("")
    tree = tw.buy_tree
    tw._buyer_menu(types.SimpleNamespace(y=next(i for i in tree.get_children() if tree.rows[i]["who"] == "Dee"),
                                         x_root=0, y_root=0))
    assert "Hide all prime parts" in app.trade_watch.row_menu.labels()
    tw.row_menu.pick("Hide Akstiletto Prime Barrel")
    assert set(places()) == {"Ann", "Bob"} and app.cfg["watch_hide"] == "Akstiletto Prime Barrel"
    tw._hide("Bob")
    assert places() == ["Ann"] and tw.v_hide.get() == "Akstiletto Prime Barrel, Bob"
    app.stop_trade_watch()


def test_buyers_says_what_green_means(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A, ("13:05", "Bob", "WTB [Akstiletto Prime Barrel] 150p")])
    tree = tw.buy_tree
    green = lambda: {tree.rows[i]["who"] for i in tree.get_children() if {"hit", "great"} & set(tree.item(i, "tags"))}
    tw.show_prices({"akstiletto_prime_barrel": (45, None)})
    assert green() == {"Ann", "Bob"} and "they didn't say a price" in tw.lbl_green.cget("text")
    assert "40p+" in tw.lbl_green.cget("text")
    tw.show_prices({"akstiletto_prime_barrel": (8, 170)})                    # 150p for something of 8p: a maxed one
    assert green() == set()
    assert [tree.rows[i]["worth"] for i in tree.get_children()] == ["8p", "170p max"]
    app.stop_trade_watch()


def test_buyers_offers_have_a_rank(gui, monkeypatch):
    """An offer has the colour of its rank (core.rate_price), but only when it's clear what the price is for."""
    app, tw, look, places = buyers_window(gui, monkeypatch, [], rivens=("Sobek", "Verglas"), watch_dear=0)
    mk = lambda slug, name, *tags, **k: {"slug": slug, "tags": list(tags), "i18n": {"en": {"name": name}}, **k}
    cat = [mk("lavos_prime_set", "Lavos Prime Set", "set", "prime", "warframe", setRoot=True),
           mk("lavos_prime_systems_blueprint", "Lavos Prime Systems Blueprint", "prime", "warframe", "blueprint"),
           mk("saryn_prime_set", "Saryn Prime Set", "set", "prime", "warframe", setRoot=True),
           mk("bite", "Bite", "mod", maxRank=5), mk("axi_a1_relic", "Axi A1 Relic", "relic")]
    tw.book = core.BuyerBook(cat, {"Axi A1": {}})
    rivens = [{"weapon": "Sobek", "price": 100}, {"weapon": "Verglas", "price": None, "low": {"low": 20}}]
    tw.book.own({i["slug"]: {"name": core.name_of(i), "tab": core._tab_of(i), "have": 2, "complete": 1, "ranks": {0: 2},
                             "max_rank": i.get("maxRank")} for i in cat[:4]}, {"Axi A1": 6}, rivens)
    monkeypatch.setattr(tw, "_book", lambda data: tw.book)
    tw.buy_prices.update({"lavos_prime_set": (27.2, None), "lavos_prime_systems_blueprint": (10, None),
                          "saryn_prime_set": (60, None), "bite": (20, 50), "axi_a1_relic": (3, None)})
    tree = tw.buy_tree

    def shown(text):
        """(the line's look, its Offers) for a message."""
        tw._clear_chat()
        look([("13:01", "Ann", text)], 60)
        look([("13:01", "Ann", text)], 60)                                   # (no longer new)
        i = tree.get_children()[0]
        assert ("offer" in tw.buy_good[i]) == bool(tw._offer_ranks(tw.buys[0], tw.buys[0]["wants"].values()))
        return tw.buy_good[i].get("offer", (tree.item(i, "tags") or ("",))[0]), tree.rows[i]["offer"]
    assert shown("WTB [Lavos Prime] set 60p") == ("Great", "60p ★")
    assert "1 great" in tw.lbl.cget("text")
    assert shown("WTB [Lavos Prime] set 30p") == ("Good", "30p") and "1 worth a look" in tw.lbl.cget("text")
    assert shown("WTB [Lavos Prime] set 27p") == ("OK", "27p") and "1 worth a look" in tw.lbl.cget("text")
    assert shown("WTB [Lavos Prime] set 26p") == ("Bad", "26p") and "0 worth a look" in tw.lbl.cget("text")
    tree.sel = (tree.get_children()[0],)
    tw._pick_buyer()
    assert "bad offer, 1p under what it goes for" in tw.lbl_buyer.cget("text")
    assert "great" not in tw.lbl.cget("text")
    assert shown("WTB [Lavos Prime] set") == ("", "")                        # no price: neither
    assert shown("WTB [Lavos Prime Systems] 60p") == ("Great", "60p ★")
    # one price behind two things: for each, or for both? 70p is a lot for one, but not for the two of them
    assert shown("WTB [Lavos Prime Set][Saryn Prime Set] 80p") == ("hit", "80p?")
    assert shown("WTB [Lavos Prime Set][Saryn Prime Set] 130p") == ("Great", "130p? ★")    # good even for both together
    tree.sel = (tree.get_children()[0],)
    tw._pick_buyer()
    assert tw.lbl_buyer.cget("text").count("Great offer even if the 130p is for all 2: 43p over what they go for") == 1
    assert shown("WTB [Lavos Prime Set][Saryn Prime Set] 87p")[0] == "OK"
    assert shown("WTB [Lavos Prime Set][Saryn Prime Set] 20p")[0] == "Bad"
    assert shown("WTB [Lavos Prime Set][Saryn Prime Set] 80p each") == ("Great", "80p each ★")
    assert shown("WTB [Lavos Prime] and [Saryn Prime] offering 80pl for each") == ("Great", "80p each ★")
    assert shown("WTB [Lavos Prime Set] [Saryn Prime Set] 130p total")[0] == "Great"
    assert shown("WTB [Lavos Prime Set] [Saryn Prime Set] 60p total")[0] == "Bad"          # (30p for Lavos isn't a hit here)
    # several with a price of their own: all of them together, but a bad one doesn't count between others
    assert shown("WTB [Lavos Prime Set] 27p [Saryn Prime Set] 80p") == ("Good", "27p, 80p")
    assert shown("WTB [Lavos Prime Set] 30p [Saryn Prime Set] 30p") == ("Good", "30p")
    kids = tree.get_children(tree.get_children()[0])
    assert [tuple(tree.item(k, "tags")) for k in kids] == [("hit",), ("low",)]
    # mods: no rank named is R0 (d: "assume rank 0 unless they specify")
    assert shown("WTB [Bite] 38p") == ("Great", "38p ★") and shown("WTB [Bite] R0 38p") == ("Great", "38p ★")
    # relics by the six, also what you don't have six of
    assert shown("WTB [Axi A1 Relic] 6 for 36p")[0] == "Great"
    assert shown("WTB [Axi A1 Relic] 6x36p") == ("Great", "6 for 36p ★") and shown("WTB [Axi A1 Relic] 6x6p")[0] == "Bad"
    tw.book.relics["Axi A1"] = 4
    tw.book._read = {}
    assert shown("WTB [Axi A1 Relic] 6 for 36p")[0] == "hit"
    # rivens: against what you list it at, or the trash price if you don't
    assert shown("WTB [Sobek] riven 150p")[0] == "Great" and shown("WTB [Sobek] riven 50p")[0] == "Bad"
    assert shown("WTB [Verglas] riven 60p")[0] == "Great" and shown("WTB any [Verglas] riven 60p")[0] == "Great"
    assert shown("WTB cc cd [Verglas] riven 60p")[0] == "hit"             # yours may not be what they want
    assert shown("WTB [Verglas] riven 10p")[0] == "Bad"
    assert shown("WTB unrolled [Verglas] riven 60p")[0] == "hit"             # yours isn't known to be
    tw.book.rivens[core._fold("Verglas")][0]["rolls"] = 0
    assert shown("WTB unrolled [Verglas] riven 60p")[0] == "Great"
    app.stop_trade_watch()


def test_riven_offers_go_by_the_trash_price(gui, monkeypatch):
    """d, Dec 23: "a lot of these are people trying to buy trash rivens at lowball prices", "warframe market trash prices should
    be the low end of 'good'"."""
    monkeypatch.setattr(core, "rivens_you_have", lambda: [{"name": f"{w} Crita-acrican", "weapon": w, "price": None, "rolls": 3, "low": {"low": low}}
                                                          for w, low in (("Torid", 300), ("Magistar", 440))])
    app, tw, look, places = buyers_window(gui, monkeypatch, [], watch_hide_low=False)
    tree = tw.buy_tree

    def rank(text, n=0):
        look([("13:0%d" % (len(tw.buys) % 10), f"Who{time.perf_counter_ns()}", text)])
        line = tree.get_children()[-1]
        kids = tree.get_children(line)
        return tw.buy_good[kids[n] if kids else line].get("offer", "")
    for offer, want in (150, "Bad"), (224, "Bad"), (225, "OK"), (299, "OK"), (300, "Good"), (374, "Good"), (375, "Great"):
        assert rank(f"WTB [Torid] riven {offer}p") == want, offer
    assert rank("WTB trash riv [Torid]/[Magistar] 300p", 0) == "Good" and rank("WTB trash riv [Torid]/[Magistar] 300p", 1) == "Bad"
    assert rank("WTB any [Torid] and [Magistar] rivens 340p", 1) == "OK"                # for each: that's how rivens are bought
    assert rank("WTB unrolled [Torid] riven 400p") == "" and rank("WTB unrolled [Torid] riven 100p") == "Bad"     # yours are rolled
    assert rank("WTB [Torid] riven") == ""                                               # no price
    look([("13:09", "Ann", "WTB [Torid] riven 200p")])
    tree.sel = (tree.get_children()[-1],)
    tw._pick_buyer()
    assert "bad offer, 67% of the trash price (300p)" in tw.lbl_buyer.cget("text")
    tree.sel = ()
    tw._pick_buyer()
    low = lambda: {b["who"] for b in tw.buys if tw._low_offer(b)}
    tw.v_hide_low.set(True)
    look([("13:10", "Low", "WTB any [Torid] 150p [Magistar] 200p rivens"), ("13:10", "One", "WTB any [Torid] 150p [Magistar] 350p rivens")])
    assert "Low" in low() and "One" not in low()                                         # hidden only if all of it is far too low
    app.stop_trade_watch()


def test_trade_watch_gets_trash_prices_from_the_file(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [])
    asked = []
    monkeypatch.setattr(core, "rivens_you_have", lambda: [{"weapon": "Torid", "pos": []}])
    monkeypatch.setattr(core, "fetch_riven_lows", lambda rivens, platform, me="", look=True: asked.append((rivens[0]["weapon"], look)) or 1)
    tw.book_at = 5
    tw._refresh_rivens()
    assert asked == [("Torid", False)] and tw.book_at == 0                               # no lookups one by one, your rivens read again
    app.stop_trade_watch()


def test_buyers_worth_lists_each_price(gui, monkeypatch):
    """Several things: Worth has each one's price, whole plat, in the order of their names, and counts what doesn't fit."""
    app, tw, look, places = buyers_window(gui, monkeypatch, [], whisper_text="i have {items}", whisper_prices=True)
    mk = lambda slug, name: {"slug": slug, "tags": ["prime", "warframe", "blueprint"], "i18n": {"en": {"name": name}}}
    cat = [mk("xaku_prime_blueprint", "Xaku Prime Blueprint"), mk("gyre_prime_neuroptics_blueprint", "Gyre Prime Neuroptics Blueprint"),
           {"slug": "xaku_prime_set", "tags": ["set", "prime", "warframe"], "setRoot": True, "i18n": {"en": {"name": "Xaku Prime Set"}}}]
    tw.book = core.BuyerBook(cat, {})
    tw.book.own({i["slug"]: {"name": core.name_of(i), "tab": core._tab_of(i), "have": 2, "complete": 1, "ranks": {},
                             "max_rank": None} for i in cat}, {}, [])
    monkeypatch.setattr(tw, "_book", lambda data: tw.book)
    look([("13:01", "Ann", "WTB Xaku Prime Blueprint")])
    look([("13:02", "Ann", "Wtb [Gyre Prime Neuroptics] Xaku prime blue print/ 15p each")])
    tw.show_prices({"xaku_prime_blueprint": (14.6, None), "gyre_prime_neuroptics_blueprint": (8.1, None), "xaku_prime_set": (29.4, None)})
    tree = tw.buy_tree
    row = lambda who: next(tree.rows[i] for i in tree.get_children() if tree.rows[i]["who"].split()[0] == who)
    assert row("Ann")["want"] == "Xaku Prime Blueprint, Gyre Prime Neuroptics"                 # no set
    assert row("Ann")["worth"] == "15p, 8p" and row("Ann")["offer"] == "15p each ★"
    assert row("Ann")["scam"] == ""                                          # they named the price
    ann = tw.buys[0]
    assert tw._whisper_for(ann, tw._wants_on(ann, None)) == "/w Ann i have [Xaku Prime] bp 15p, [Gyre Prime Neuroptics] 15p"
    look([("13:03", "Bob", "WTB [Xaku Prime] bp, [Gyre Prime Neuroptics], [Xaku Prime]")])
    assert row("Bob")["worth"] == "15p, 8p, 29p"
    bob = next(i for i in tree.get_children() if tree.rows[i]["who"] == "Bob")
    assert [tree.rows[k]["worth"] for k in tree.get_children(bob)] == ["15p", "8p", "29p"]

    class Font:
        measure = staticmethod(lambda text: 7 * len(text))
    tw.grey_font = tw.bold_font = Font
    monkeypatch.setattr(tw, "_grey_label", gui.tk.Label)
    monkeypatch.setattr(tree, "winfo_exists", lambda: True, raising=False)
    monkeypatch.setattr(tree, "column", lambda cid, opt=None, **k: 80 if cid == "worth" else 400)
    tw._draw_grey()
    assert row("Bob")["worth"] == "15p, 8p +1" and row("Ann")["worth"] == "15p, 8p"
    monkeypatch.setattr(tree, "column", lambda cid, opt=None, **k: 400)
    tw._draw_grey()
    assert row("Bob")["worth"] == "15p, 8p, 29p"                             # a wider column: all of them again
    app.stop_trade_watch()


def test_buyers_expensive_things_stand_out(gui, monkeypatch):
    """Something you have that's worth 50p or more: the whole line if they name no price, less if they do, hardly for a bad offer."""
    app, tw, look, places = buyers_window(gui, monkeypatch, [])
    mk = lambda slug, name, *tags, **k: {"slug": slug, "tags": list(tags), "i18n": {"en": {"name": name}}, **k}
    cat = [mk("saryn_prime_set", "Saryn Prime Set", "set", "prime", "warframe", setRoot=True),
           mk("lavos_prime_set", "Lavos Prime Set", "set", "prime", "warframe", setRoot=True),
           mk("lavos_prime_systems_blueprint", "Lavos Prime Systems Blueprint", "prime", "warframe", "blueprint"),
           mk("bite", "Bite", "mod", maxRank=5), mk("maul", "Maul", "mod", maxRank=5)]
    ranks = {"bite": {0: 2}, "maul": {5: 1}}
    tw.book = core.BuyerBook(cat, {})
    own = lambda: tw.book.own({i["slug"]: {"name": core.name_of(i), "tab": core._tab_of(i), "have": 2, "complete": 1,
                                           "ranks": ranks.get(i["slug"], {}), "max_rank": i.get("maxRank")} for i in cat[:1] + cat[2:]}, {}, [])
    own()
    monkeypatch.setattr(tw, "_book", lambda data: tw.book)
    tw.buy_prices.update({"saryn_prime_set": (59.7, None), "lavos_prime_set": (90, None), "lavos_prime_systems_blueprint": (10, None),
                          "bite": (4, 80), "maul": (4, 80)})
    tree = tw.buy_tree

    def shown(text):
        """(how much the line stands out, for what), and whether it's purple as a whole."""
        tw._clear_chat()
        look([("13:01", "Ann", text)])
        i = tree.get_children()[0]
        level, names, _every = tw.buy_dear.get(i, (0, [], True))
        tags = set(tree.item(i, "tags"))
        assert ("dear" in tags) == (level == 3) and not (level == 3 and {"new", "great"} & tags)
        return level, names
    assert shown("WTB [Saryn Prime Set]") == (3, ["Saryn Prime Set"]) and ", 1 expensive" in tw.lbl.cget("text")
    assert "worth" not in tw.buy_good[tree.get_children()[0]]                # not green too
    assert shown("WTB [Saryn Prime Set] 60p") == (2, ["Saryn Prime Set"])
    assert shown("WTB [Saryn Prime Set] 20p") == (1, ["Saryn Prime Set"]) and "expensive" not in tw.lbl.cget("text")
    assert tw.buy_good[tree.get_children()[0]]["offer"] == "Bad"             # still red
    assert shown("WTB [Lavos Prime Systems]") == (0, [])
    # one of several is enough: it goes first, so it's always in view, and it's the only one that's marked
    several = "WTB [Lavos Prime Systems] [Saryn Prime Set] [Lavos Prime Set]"
    assert shown(several) == (3, ["Saryn Prime Set"])                        # (you don't have the Lavos set)
    line = tree.rows[tree.get_children()[0]]
    assert line["want"] == "Saryn Prime Set, Lavos Prime Systems" and line["worth"] == "60p, 10p"
    kids = tree.get_children(tree.get_children()[0])
    assert ["dear" in tree.item(k, "tags") for k in kids] == [True, False, False]
    assert shown("WTB [Saryn Prime Set] 20p [Lavos Prime Systems] 10p") == (0, [])       # a bad offer among others: on its own line
    assert tw.buy_dear[tree.get_children(tree.get_children()[0])[0]][0] == 1
    # at the rank they want, and only what you have at it
    assert shown("WTB [Bite] R0")[0] == 0 and shown("WTB [Bite] R5")[0] == 0 and shown("WTB [Maul] R5") == (3, ["Maul R5"])
    # your own amount, 0 = off
    tw.v_dear.set("61")
    tw._dear_changed()
    assert shown("WTB [Saryn Prime Set]")[0] == 0 and app.cfg["watch_dear"] == 61
    tw.v_dear.set("")
    tw._dear_changed()
    assert shown("WTB [Maul] R5")[0] == 0 and app.cfg["watch_dear"] == 0
    app.stop_trade_watch()


def test_name_spot_finds_a_name_in_a_buyers_line():
    find = lambda text, name: (lambda s: s and text[slice(*s)])(core.name_spot(text, name))
    assert core.name_spot("Bite, Xaku Prime Set", "Xaku Prime Set") == (6, 20)
    assert core.name_spot("Xaku Prime Blueprint", "Xaku Prime") is None
    assert find("Torid, Sobek rivens, Bite", "Sobek riven") == "Sobek" and find("Torid riven", "Torid riven") == "Torid riven"
    assert find("Primed Conti… +2", "Primed Continuity") == "Primed Conti…" and find("Primed Conti… +2", "Bite") is None
    assert find("Bite +3", "Bite") == "Bite" and find("Bite  ✓", "Bite") == "Bite"


def test_buyers_who_name_no_rank_mean_r0(gui, monkeypatch, nothing_starts_for_real):
    """d: "assume rank 0 unless they specify". Only a maxed or partly ranked one to sell: no match, unless they offer what a
    maxed one costs. The whisper says maxed then."""
    app, tw, look, places = buyers_window(gui, monkeypatch, [], whisper_text="i have {items}", whisper_boost=20, whisper_least=5,
                                          whisper_high=50, whisper_high_least=15, whisper_round=5)
    cat = [{"slug": s, "tags": [t], "maxRank": 10, "i18n": {"en": {"name": n}}} for s, n, t in (
        ("bite", "Bite", "mod"), ("maul", "Maul", "mod"), ("rage", "Rage", "mod"), ("arcane_grace", "Arcane Grace", "arcane_enhancement"))]
    own = {"bite": ({10: 1}, 0), "maul": ({0: 1, 10: 1}, 0), "rage": ({5: 1, 10: 1}, 1), "arcane_grace": ({3: 1, 10: 1}, 0)}
    tw.book = core.BuyerBook(cat, {})
    tw.book.own({i["slug"]: {"name": core.name_of(i), "tab": core._tab_of(i), "max_rank": 10, "ranks": own[i["slug"]][0],
                             "equipped": own[i["slug"]][1], "in_use": {10: own[i["slug"]][1]}, "have": sum(own[i["slug"]][0].values())} for i in cat}, {}, [])
    assert [tw.book.unranked(i["slug"]) for i in cat] == [0, 1, 0, 0] and tw.book.unranked("nope") is None
    monkeypatch.setattr(tw, "_book", lambda data: tw.book)
    tw.buy_prices.update({s: (10, 62) for s in own})
    tree = tw.buy_tree

    def line(text):
        tw._clear_chat()
        look([("13:01", "Ann", text)])
        b = tw.buys[0]
        wants = tw._wants_on(b, None)
        said = [tw._whisper_for(b, wants, high).removeprefix("/w Ann i have ") for high in ((), {w["key"] for w in wants})]
        row = tree.rows[tree.get_children()[0]]
        return row["worth"], row["copy"], row["scam"], *said, tw.buy_dear.get(b["id"], (0,))[0]
    places_of = lambda text: (tw._clear_chat(), look([("13:01", "Ann", text)]), len(tree.get_children()))[2]
    for text in ("WTB [Bite]", "WTB [Bite] 20p", "WTB [Rage]", "WTB [Rage] 12p", "WTB [Arcane Grace]"):
        assert places_of(text) == 0, text
    assert line("WTB [Maul]") == ("10p", "Copy 15p", "Copy 25p", "[Maul] 15p", "[Maul] 25p", 0)
    assert line("WTB [Bite] R10")[3] == "[Bite] r10 75p"
    # with something else you do have at R0: only that is in the whisper
    assert line("WTB [Bite] [Maul]")[3] == "[Maul] 15p"
    # far more than one at R0 costs: a maxed one
    assert line("WTB [Bite] 60p")[0] == "62p max" and line("WTB [Bite] 60p")[3] == "[Bite] maxed 60p"
    assert "offer what a maxed one costs" in (setattr(tw, "sel_buy", tw.buys[0]), tw._show_buyer(), tw.lbl_buyer.cget("text"))[2]
    assert line("WTB [Bite] 30p")[0] == "62p max" and tw.buy_good[tree.get_children()[0]]["offer"] == "Bad"
    monkeypatch.setattr(tw, "_warn_old", lambda secs: None)                  # F9 says the same
    tw.v_whisper.set(True)
    tw._put_on_list(tw.buys[0], None)
    assert open(core.WHISPER_FILE, encoding="utf-8").read().rstrip().endswith("[Bite] maxed 30p")
    tw._put_on_list(tw.buys[0], None)
    tw.v_whisper.set(False)
    # its price isn't known yet: asked for, and the line comes when it says they mean a maxed one
    asked, now = [], tw.buy_prices.pop("bite")
    tw.buy_asked.discard("bite")
    monkeypatch.setattr(tw, "_price_later", lambda kind, names: asked.extend(names))
    assert places_of("WTB [Bite] 60p") == 0 and asked == ["bite"]
    tw.show_prices({"bite": now})
    assert len(tree.get_children()) == 1
    app.stop_trade_watch()


def test_buyers_arcanes_to_rank_up_and_single_copies(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [])
    cat = [{"slug": s, "tags": [t], "maxRank": 5, "i18n": {"en": {"name": n}}} for s, n, t in (
        ("arcane_grace", "Arcane Grace", "arcane_enhancement"), ("arcane_fury", "Arcane Fury", "arcane_enhancement"),
        ("bite", "Bite", "mod"), ("maul", "Maul", "mod"))]
    ranks = {"arcane_grace": {0: 30}, "arcane_fury": {5: 1, 0: 6}, "bite": {0: 1}, "maul": {0: 1, 5: 1}}
    tw.book = core.BuyerBook(cat, {})
    tw.book.own({i["slug"]: {"name": core.name_of(i), "tab": core._tab_of(i), "ranks": ranks[i["slug"]], "max_rank": 5,
                             "have": sum(ranks[i["slug"]].values()), "equipped": int(i["slug"] == "maul"),
                             "in_use": {5: int(i["slug"] == "maul")}} for i in cat}, {}, [])
    monkeypatch.setattr(tw, "_book", lambda data: tw.book)
    lines = [("13:01", "Ann", "WTB [Arcane Grace] R5 90p"), ("13:02", "Bob", "WTB [Arcane Fury] R5 90p"),
             ("13:03", "Cat", "WTB [Arcane Fury] 5p"), ("13:04", "Dee", "WTB [Bite] 5p"), ("13:05", "Eve", "WTB [Maul] 5p"),
             ("13:06", "Fay", "WTB [Bite] [Arcane Grace] r0")]
    look(lines)
    tw.show_prices({"arcane_grace": (4, 80), "arcane_fury": (4, 80), "bite": (4, 9), "maul": (4, 9)})
    row = lambda who: next(tw.buy_tree.rows[i] for i in tw.buy_tree.get_children() if tw.buy_tree.rows[i]["who"] == who)
    assert places() == ["Ann", "Bob", "Cat", "Dee", "Eve", "Fay"]
    assert [row(w)["have"] for w in ("Ann", "Bob", "Cat", "Dee", "Eve")] == \
        ["1 (rank up)", "1 max", "6 R0", "1 R0", "1 R0"]            # (Eve: the maxed one is in a build)
    assert row("Cat")["worth"] == "4p" and row("Eve")["worth"] == "4p"
    assert row("Fay")["have"] == "1 R0, 30 R0"
    tw.sel_buy, tw.sel_want = tw.buys[0], None
    tw._show_buyer()
    assert "Arcane Grace R5: none at R5 yet, rank one up first (30\u00d7 R0 make 1)" in tw.lbl_buyer.cget("text")
    tw.sel_buy = next(b for b in tw.buys if b["who"] == "Eve")
    tw._show_buyer()
    assert "Maul: you have another one in a build" in tw.lbl_buyer.cget("text")
    tw.v_hide_single.set(True)
    tw._filter_buyers()
    assert places() == ["Ann", "Cat", "Eve", "Fay"] and app.cfg["watch_hide_single"] is True     # (Eve: the other Maul is in a build)
    assert row("Fay")["want"] == "Arcane Grace R0"
    look([("13:07", "Gus", "WTB [Arcane Grace] 90p")])                       # no rank named, but that's a maxed one's price
    assert row("Gus")["have"] == "1 (rank up)" and row("Gus")["worth"] == "80p max"
    tw.book.have["arcane_grace"][1]["ranks"] = {0: 20}
    tw._draw()
    i = next(i for i in tw.buy_tree.get_children() if tw.buy_tree.rows[i]["who"] == "Gus")
    assert row("Gus")["have"] == "none maxed" and "hit" not in tw.buy_tree.item(i, "tags")

    # on the send key's list: the last one at the rank they want is sold, lower ones are left
    tw.v_hide_single.set(False)
    tw._filter_buyers()
    monkeypatch.setattr(tw, "_warn_old", lambda secs: None)
    tw.v_whisper.set(True)
    to = lambda: [x.split("\t")[2].split()[1] for x in open(core.WHISPER_FILE, encoding="utf-8").read().splitlines()]
    buyer = lambda who: next(b for b in tw.buys if b["who"] == who)
    for who in ("Bob", "Cat", "Gus"):
        tw._put_on_list(buyer(who), None)
    assert to() == ["Bob", "Cat", "Gus"]                                     # (Gus: 'none maxed', but you picked them)
    n, r = tw.book.have["arcane_fury"]
    tw.book.have["arcane_fury"] = (n - 1, {**r, "have": 6, "ranks": {0: 6}})
    tw._draw()
    assert to() == ["Cat", "Gus"] and "1 Bob (skipped, none left at that rank)" in tw.lbl_list.cget("text")
    tw.v_whisper.set(False)
    app.stop_trade_watch()


def at(monkeypatch, gui, win, box):
    """Put a fake window at box = [x, y, w, h] (change the list to move it)."""
    for i, name in enumerate(("rootx", "rooty", "width", "height")):
        monkeypatch.setattr(win, f"winfo_{name}", lambda i=i: box[i], raising=False)


def test_buyers_keeps_reading_while_shown_in_screenshots(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A])             # chat: 10, 600, 500 x 300
    hidden, box = [], [0, 0, 400, 500]
    tw.show_in(True)
    monkeypatch.setattr(gui, "exclude_from_capture", lambda win, hide=True: hidden.append(hide))
    at(monkeypatch, gui, tw, box)
    tw._show_in_shots()
    shot = tw.shot_box
    assert hidden == [] and tw.lbl_shot.cget("text") == "" and shot not in tw.opts.items      # always, no tick for it
    look([A, B])
    assert places() == ["Ann", "Bob"]
    box[1] = 300                                    # moved over the chat: a grab has to see through it, and it says so
    tw._show_in_shots()
    tw._show_in_shots()
    assert hidden == [True] and "over the chat" in tw.lbl_shot.cget("text") and shot in tw.opts.items
    look([A, B, C])
    assert places() == ["Ann", "Bob", "Cat"]
    box[0] = 600                                    # next to it
    tw._show_in_shots()
    assert hidden == [True, False] and tw.lbl_shot.cget("text") == "" and shot not in tw.opts.items
    app.stop_trade_watch()


def test_trade_watch_drops_a_look_while_its_window_moved_over_the_chat(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [])
    tw.stop_evt.set()                                                       # the real loop: here it's run by hand
    tw.thread.join(5)
    run_queue(app)
    seen = []
    monkeypatch.setattr(app.q, "put", lambda m: seen.append(m[0]))
    monkeypatch.setattr(gui, "WATCH_SECS", 0)

    class Stop:
        def __init__(self, looks):
            self.left = looks

        def wait(self, _secs):
            self.left -= 1
            return self.left < 0

        def is_set(self):
            return False

    def read(*_a):
        tw.hidden = moved or tw.hidden                                      # (what _show_in_shots does, on the other thread)
        return [], [], []
    monkeypatch.setattr(core, "look_at_chat", read)
    for moved, want in ((False, 1), (True, 0)):
        seen.clear()
        tw.stop_evt = Stop(1)
        tw._loop()
        assert seen.count("watch_read") == want
    tw.stop_evt = gui.threading.Event()
    app.stop_trade_watch()


def test_buyers_says_when_it_cant_see_chat(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A])
    look([])
    assert tw.lbl.cget("text").startswith("1 buyer")                         # one look without chat is nothing
    look([])
    look([])
    assert tw.lbl.cget("text").startswith("Can't see trade chat  ·  1 buyer") and "in front" in tw.lbl_seen.cget("text")
    look([A])
    assert tw.lbl.cget("text").startswith("1 buyer")
    app.stop_trade_watch()


def test_relics_in_a_private_message_come_first(gui, monkeypatch, caplog):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A], watch_area=[700, 100, 400, 300])
    monkeypatch.setattr(tw, "_price_later", lambda *a: None)
    t = [time.monotonic() + 100]
    monkeypatch.setattr(gui.time, "monotonic", lambda: t[0])

    def message(*relics, tab="private"):
        t[0] += 1
        tw.reader.tab = tab
        tw.on_read(("chat", ["[13:05] Cat: a secret"], None, [{"relic": r, "ref": None, "tier": r.split()[0], "box": None} for r in relics]), 0.2)
    tw._add_chat([{"relic": "Axi A1", "ref": None, "tier": "Axi"}])
    rows = lambda: [(tw.tree.rows[i]["relic"], tw.tree.rows[i]["seen"]) for i in tw.tree.get_children()]
    message()                                                             # nothing to price in it
    assert rows() == [("Axi A1", "Trade chat")] and places() == ["Ann"]
    message("Lith G1")
    assert tw.view == "prices" and rows() == [("Lith G1", "Private message"), ("Axi A1", "Trade chat")]     # theirs first
    assert tw.sel_relic == "Lith G1" and "private message" in tw.lbl_seen.cget("text") and "secret" not in caplog.text
    assert places() == ["Ann"]
    tw.sel_relic = None                                                   # you closed it: it stays closed, until they name a new one
    message("Lith G1")
    assert tw.sel_relic is None
    tw.show_view("buyers")                                                # and so does the tab you open
    message("Lith G1")
    assert tw.view == "buyers"
    message("Lith G1", "Axi A1")
    assert tw.view == "prices" and tw.sel_relic == "Axi A1"
    t[0] += gui.TRADE_OVER_SECS
    tw.reader.tab = "trade"
    look([A])
    assert tw.view == "buyers" and places() == ["Ann"] and not tw.asked_me                        # back on the Trade tab
    assert len(tw.seen) == 2                                              # (still in the list)
    app.stop_trade_watch()


def test_prime_parts_in_a_private_message_are_priced(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A])
    asked = []
    monkeypatch.setattr(tw, "_price_later", lambda kind, names: asked.append((kind, names)))
    tw.reader.tab = "private"
    part = {"relic": "Akstiletto Prime Barrel", "slug": "akstiletto_prime_barrel", "ref": None, "tier": "", "box": None}
    tw.on_read(("chat", ["[13:05] Cat: x"], None, [part, {"relic": "Axi A1", "ref": None, "tier": "Axi", "box": None}]), 0.2)
    assert asked == [("relics", ["Axi A1"]), ("parts", ["akstiletto_prime_barrel"])] and tw.view == "prices"
    row = lambda: next(tw.tree.rows[i] for i in tw.tree.get_children() if tw.tree.rows[i]["best"] == "Akstiletto Prime Barrel")
    assert row()["price"] == "…" and tw.lbl.cget("text") == "1 relic, 1 prime part seen  ·  2 checking"
    monkeypatch.setattr(core, "fetch_prices", lambda *a, **k: None)
    tw._price_parts(["akstiletto_prime_barrel"], app._data, threading.Event())
    run_queue(app)
    assert row()["price"] != "…" and row()["own"] == 3 and row()["seen"] == "Private message" and row()["pay"] == ""
    opened = []
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    tw._open_part(types.SimpleNamespace(x="best", y=next(i for i in tw.tree.get_children() if tw.tree.rows[i] is row())))
    assert opened == ["https://warframe.market/items/akstiletto_prime_barrel"]
    app.stop_trade_watch()


def test_prime_parts_in_a_trade_and_the_price_of_their_set(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A])
    monkeypatch.setattr(core, "fetch_prices", lambda *a, **k: None)
    item = lambda slug, name, *tags: {"slug": slug, "tags": ["prime", *tags], "ducats": 45, "i18n": {"en": {"name": name}}}
    app._data["catalogue"] = [*app._data["catalogue"], item("rhino_prime_set", "Rhino Prime Set", "set"), item("rhino_prime_blueprint", "Rhino Prime Blueprint"),
                              item("rhino_prime_systems", "Rhino Prime Systems Blueprint")]
    parts = tw._parts_known(app._data)
    st, its = "rhino_prime_set", tw.sets_known["rhino_prime_set"]
    names = [core.name_of(p) for p in its]
    assert set(names) <= set(parts)
    monkeypatch.setattr(core, "load_cache", lambda *a, **k: {st: {app.cfg["by"]: 120}, **{p["slug"]: {app.cfg["by"]: 15} for p in its}})
    put = lambda some: [{"relic": n, "slug": parts[n], "ref": None, "tier": n[:n.index(" Prime ") + 6], "maybe": None, "raw": n,
                         "box": (100 + 250 * i, 300, 180, 14), "name_box": (100 + 250 * i, 300, 180, 14)} for i, n in enumerate(some)]

    def trade(some):
        tw.on_read(("trade", list(some), put(some)), 0.2)
        run_queue(app)
        deadline = time.time() + 5
        while any(n not in tw.by_name for n in some) and time.time() < deadline:
            time.sleep(0.01)
            run_queue(app)
        return [tw.tree.rows[i] for i in tw.tree.get_children()]
    rows = trade(names[:-1])
    assert tw.view == "prices" and [x["best"] for x in rows] == names[:-1] and "Set" not in tw.lbl.cget("text")
    assert all(not t.text.count("full set") for t in tw.tags if t.shown)
    rows = trade(names)
    whole = core.name_of(next(i for i in app._data["catalogue"] if i["slug"] == st))
    assert (rows[0]["best"], rows[0]["relic"]) == (whole, "Full set") and str(rows[0]["price"]).startswith("120")
    assert f"{whole} 120p" in tw.lbl.cget("text") and f"parts worth {15 * len(names)}p" in tw.lbl.cget("text")
    shown = [t.text for t in tw.tags if t.shown]
    assert len(shown) == len(names) and all("15" in t and "full set 120" in t for t in shown)
    app.stop_trade_watch()


def test_mods_and_arcanes_in_a_trade_get_the_price_of_their_rank(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A])
    asked = []
    monkeypatch.setattr(core, "fetch_prices", lambda items, *a, by=None, split=False, **k: asked.append((sorted(i["slug"] for i in items), by, split)))
    app.cfg["threshold"] = 40
    item = lambda slug, name, tag, top: {"slug": slug, "tags": [tag], "maxRank": top, "i18n": {"en": {"name": name}}}
    app._data["catalogue"] = [*app._data["catalogue"], item("blood_rush", "Blood Rush", "mod", 10), item("arcane_grace", "Arcane Grace", "arcane_enhancement", 5),
                              item("maiming_strike", "Maiming Strike", "mod", 5)]
    monkeypatch.setattr(core, "load_cache", lambda *a, **k: {
        "blood_rush": {"steady": 8, "n_steady": 90, "ts_steady": time.time(), "max": {"steady": 45, "n_steady": 2}},
        "arcane_grace": {"steady": 21, "n_steady": 90, "ts_steady": time.time(), "max": {"steady": 400, "n_steady": 90}}})
    slot = lambda name, slug, kind, top, rank, i: {
        "relic": name, "slug": slug, "kind": kind, "top": top, "rank": rank, "ref": None, "tier": name, "maybe": None, "raw": f"{name} R{rank}",
        "box": (100 + 250 * i, 300, 80, 50), "name_box": (100 + 250 * i, 300, 80, 50)}

    def trade(*found):
        tw.on_read(("trade", [f["raw"] for f in found], list(found)), 0.2)
        deadline = time.time() + 5
        while any(f["relic"] not in tw.by_name for f in found) and time.time() < deadline:
            time.sleep(0.01)
            run_queue(app)
        return ([tuple(tw.tree.rows[i][c] for c in ("relic", "best", "price")) for i in tw.tree.get_children()], [t.text for t in tw.tags if t.shown],
                [t.hit for t in tw.tags if t.shown], tw.lbl.cget("text"))
    rush, grace = ("Blood Rush", "blood_rush", "Mod", 10), ("Arcane Grace", "arcane_grace", "Arcane", 5)
    rows, tags, hits, says = trade(slot(*rush, 10, 0), slot(*rush, 0, 1), slot(*grace, 5, 2))
    assert rows == [("Mod maxed", "Blood Rush", "45*"), ("Mod R0", "Blood Rush", "8"), ("Arcane maxed", "Arcane Grace", "400")]
    assert tags == ["maxed 45*p", "R0 8p", "maxed 400p"] and hits == [True, False, True]
    assert says.startswith("2 mods, 1 arcane on screen  ·  mods and arcanes worth 453p  ·  2 over your min")
    rows, tags, hits, _says = trade(slot(*rush, 3, 0), slot(*grace, None, 1))            # in between, and not clear: both prices
    assert rows == [("Mod R3", "Blood Rush", "8-45"), ("Arcane", "Arcane Grace", "21-400")] and hits == [False, False]
    assert tags == ["R0 8p, maxed 45*p R3", "R0 21p, maxed 400p R?"]
    rows, tags, _hits, _says = trade(slot("Maiming Strike", "maiming_strike", "Mod", 5, 5, 0))
    assert rows == [("Mod maxed", "Maiming Strike", "?")] and tags == ["maxed, no price yet"]
    assert (["maiming_strike"], "steady", True) in asked                                 # ranks priced apart
    app.stop_trade_watch()


def test_buyers_says_its_paused_on_another_chat_tab(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A])
    tw.reader.tab = "other"
    look([])
    assert tw.lbl.cget("text").startswith("Paused: chat is on another tab  ·  1 buyer") and places() == ["Ann"]
    assert "Trade tab" in tw.lbl_seen.cget("text")
    tw.reader.tab = "trade"
    look([A])
    assert tw.lbl.cget("text").startswith("1 buyer") and "Paused" not in tw.lbl_seen.cget("text")
    app.stop_trade_watch()


def test_trade_watch_doesnt_have_to_stay_on_top(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A], watch_own=True)
    assert tw.own and tw.v_top.get()
    did = []
    for name in ("attributes", "deiconify", "lift"):
        monkeypatch.setattr(tw, name, lambda *a, name=name: did.append((name, *a)), raising=False)
    tw.v_top.set(False)
    tw._pin()
    assert did == [("attributes", "-topmost", False)] and app.cfg["watch_top"] is False
    app.nav["Trade Watch"].cget("command")()                                 # it's behind something: to the front, not off
    assert app.trade_watch is tw and did[1:] == [("deiconify",), ("lift",)]
    app.stop_trade_watch()
    monkeypatch.setattr(gui.sys, "platform", "win32")
    app.toggle_trade_watch()
    assert app.trade_watch is not None and not app.trade_watch.v_top.get()   # remembered
    app.trade_watch.v_top.set(True)
    app.toggle_trade_watch()
    assert app.trade_watch is None


def test_trade_watch_is_a_page_or_a_window(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A, B])
    start = app.b_watch_run
    assert not tw.own and app._page() != "Trade Watch"                           # a page unless you want it otherwise
    assert app.b_watch.cget("style") == "NavLive.TButton"
    app.nav["Trade Watch"].cget("command")()
    assert app._page() == "Trade Watch" and app.b_watch.cget("style") == "NavOpen.TButton" and app.trade_watch is tw
    assert start.cget("text") == "Stop"

    moved, hidden = [], []
    for name in ("wm_manage", "wm_forget", "geometry"):
        monkeypatch.setattr(tw, name, lambda *a, name=name: moved.append((name, *a)), raising=False)
    monkeypatch.setattr(gui, "exclude_from_capture", lambda win, hide=True: hidden.append((win, hide)))
    monkeypatch.setattr(gui, "screen_box", lambda win: (0, 0, 2000, 1000))   # both windows cover chat
    tw._show_in_shots()
    assert hidden == [(app, True)]                                           # on the page it's this window that's in the way
    app.cfg.update(watch_pos="+2000+40", watch_buyers_size="900x1200")
    tw.v_whisper.set(True)
    tw._put_on_list(tw.buys[0], None, send=False)
    app.v_watch_own.set(True)
    app._watch_own()
    assert tw.own and app.trade_watch is tw and hidden[1:] == [(app, False)]
    assert moved == [("wm_manage", tw), ("geometry", "+2000+40"), ("geometry", "900x1200")]
    tw._show_in_shots()
    assert hidden[2:] == [(tw, True)]
    assert "own window" in app.lbl_watch_off.cget("text") and core.load_settings()["gui"]["watch_own"]
    look([A, B, C])                                                          # chat, the list and its whispers just go on
    assert places() == ["Ann", "Bob", "Cat"] and len(tw.buy_list) == 1 and tw.v_whisper.get()

    app.go("Mods")
    app.watch_to_page()                                                      # its button in the window
    assert not tw.own and moved[-1] == ("wm_forget", tw) and app._page() == "Trade Watch" and hidden[3:] == [(tw, False)]
    assert not app.v_watch_own.get() and not core.load_settings()["gui"]["watch_own"] and len(tw.buy_list) == 1
    tw._show_in_shots()
    app.stop_trade_watch()
    assert hidden[4:] == [(app, True), (app, False)]                         # stopped: Reliquary is in screenshots again
    assert start.cget("text") == "Start" and not app._watches("Trade Watch") and "off" in app.lbl_watch_off.cget("text")
    app.v_watch_own.set(True)                                                # off: how it opens the next time
    app._watch_own()
    app.start_trade_watch()
    assert app.trade_watch.own
    app.stop_trade_watch()


def test_an_error_doesnt_stop_the_app_updating(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [("13:01", "Ann", "WTB [Akstiletto Prime Barrel]")])
    look([("", "Ann", "WTB [Akstiletto Prime Barrel]")])                     # Windows' reader made nothing of the time
    look([("13:02", "Ann", "WTB [Akstiletto Prime Barrel]")])
    assert places() == ["Ann"] and not gui.chat_later("", "13:01") and gui.chat_later("00:01", "23:59")
    again = []
    monkeypatch.setattr(app, "after", lambda ms, fn, *a: again.append(fn))
    monkeypatch.setattr(tw, "on_read", lambda *a: 1 / 0)
    app.q.put(("watch_read", ("chat", [], [], []), 0.1, tw))
    with pytest.raises(ZeroDivisionError):
        app._poll()
    assert again == [app._poll]
    app.stop_trade_watch()


def test_posted_at_goes_by_the_minute_chat_shows(gui):
    at = lambda h, m, s: time.mktime((2026, 12, 22, h, m, s, 0, 0, -1))
    now = at(14, 34, 10)
    assert gui.posted_at("14:34", now) == gui.posted_at("", now) == gui.posted_at("14:36", now) == now
    assert now - gui.posted_at("14:33", now) == 10                           # as late as it can have been
    assert now - gui.posted_at("14:30", now) == 190
    assert at(0, 2, 0) - gui.posted_at("23:57", at(0, 2, 0)) == 240          # over midnight


def test_copying_a_whisper_for_an_old_message_warns(gui, monkeypatch):
    now = [time.mktime((2026, 12, 22, 13, 5, 30, 0, 0, -1))]
    app, tw, look, places = buyers_window(gui, monkeypatch, [])
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    notes = []
    monkeypatch.setattr(gui.tk, "Label", lambda *a, **k: notes.append(k["text"]) or types.SimpleNamespace(pack=lambda: None))
    monkeypatch.setattr(tw, "_put_card", lambda picked=False: None)          # (labels of its own)

    def copy(who):
        notes.clear()
        tw.buy_tree.sel = (next(i for i, (b, key) in tw.buy_rows.items() if b["who"] == who and key is None),)
        tw._pick_buyer()
        app._last_copied = None
        tw._copy_whisper()
        assert app._last_copied.startswith(f"/w {who} ")                     # copied either way
        return list(notes)
    ann, bob = ("13:05", "Ann", A[2]), ("13:00", "Bob", A[2])
    look([bob, ann])                                                         # Bob's was there before Trade Watch was
    assert copy("Ann") == [] and copy("Bob") == ["Old message: posted 4 min ago"]
    now[0] += 175
    look([bob, ann])
    assert copy("Ann") == []                                                 # seen coming in: known to the second
    now[0] += 10
    look([bob, ("", "Ann", A[2])])                                           # its time can't be read now
    assert copy("Ann") == ["Old message: posted 3 min ago"] and tw.old_note
    look([bob, ann, ("13:08", "Ann", A[2])])                                 # posts again
    assert copy("Ann") == [] and tw.old_note is None
    look([bob, ann])                                                         # the new one is covered: the old one doesn't count
    assert copy("Ann") == []
    now[0] += 7200
    assert "Bob" not in places()                                             # (over 5 minutes old by then)
    assert copy("Ann") == ["Old message: posted over an hour ago"]           # no look since
    app.stop_trade_watch()


def test_the_send_key_whispers_the_buyers_you_put_on_your_list(gui, monkeypatch, nothing_starts_for_real):
    now = [time.mktime((2026, 12, 22, 13, 5, 30, 0, 0, -1))]
    barrel = "WTB [Akstiletto Prime Barrel]"
    ann, cat = ("13:05", "Ann", barrel + " 45p"), ("13:05", "Cat", barrel)
    bob, bob2 = ("13:05", "Bob", barrel + " 5p"), ("13:05", "Bob", "WTB [Axi A1 Relic] 1p")
    app, tw, look, places = buyers_window(gui, monkeypatch, [], whisper_now=False)
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    notes = []
    monkeypatch.setattr(tw, "_warn_old", lambda secs: notes.append(gui.posted_ago(secs)))
    look([ann, bob, bob2, cat])
    tree = tw.buy_tree
    row = lambda who: next(i for i, (b, key) in tw.buy_rows.items() if b["who"] == who and key is None)
    mark = lambda who: tree.rows[row(who)]["list"]
    click = lambda iid, col="list": tw._click_list(types.SimpleNamespace(x=col, y=iid))
    lines = lambda: [x.split("\t") for x in open(core.WHISPER_FILE, encoding="utf-8").read().splitlines()]
    to = lambda: [x[2].split()[1] for x in lines()]

    def f9():                                                                # the script sends the first one
        with open(core.WHISPER_SENT_FILE, "a", encoding="utf-8") as f:
            f.write(lines()[0][0] + "\n")
        tw._poll_whispers()
    assert [mark(w) for w in ("Ann", "Bob", "Cat")] == ["Add"] * 3 and "empty" in tw.lbl_list.cget("text")

    click(row("Bob"), "who")                                                 # only the button adds them
    assert tw.buy_list == []
    started = []
    monkeypatch.setattr(tw, "after", lambda ms, fn: started.append(fn) if fn == tw._list_on else None)
    click(row("Bob"))
    assert mark("Bob") == 1 and started and not os.path.exists(core.WHISPER_FILE)
    gui.messagebox.answer = False
    tw._list_on()                                                            # changed my mind at the explanation
    assert not tw.v_whisper.get() and not os.path.exists(core.WHISPER_FILE) and not app._autopost_live
    gui.messagebox.answer = True
    tw._list_on()
    assert tw.v_whisper.get() and app._autopost_live and app.cfg["whisper_list_ok"]
    assert "SendWhisper()" in open(core.AUTOPOST_FILE, encoding="utf-8-sig").read()
    click(row("Ann"))
    assert to() == ["Bob", "Ann"] and len(started) == 1                      # your order, green or not; never Cat
    assert lines()[0][2] == "/w Bob hi! wts [Akstiletto Prime Barrel] 5p, [Axi A1 Relic] 1p" and lines()[0][1] == "20261222130530"
    tree.sel = (row("Cat"),)
    tw._pick_buyer()
    assert to() == ["Bob", "Ann"]                                            # looking at someone doesn't add them

    kid = next(i for i in tree.get_children(row("Bob")) if tree.rows[i]["want"].startswith("Axi"))
    click(kid)                                                               # take one thing out of Bob's
    assert lines()[0][2] == "/w Bob hi! wts [Akstiletto Prime Barrel] 5p" and tree.rows[kid]["list"] == "Add"
    click(row("Bob"))                                                        # and Bob off the list
    assert to() == ["Ann"] and mark("Bob") == "Add" and mark("Ann") == 1
    click(row("Bob"))
    assert to() == ["Ann", "Bob"]

    now[0] += 200
    look([cat], 900)                                                         # long gone from chat: they stay while listed
    assert {"Ann", "Bob"} <= set(places()) and to() == ["Ann", "Bob"]
    assert tw.lbl_list.cget("text") == "F9 list:  1 Ann (old: posted 3 min ago)  ·  2 Bob (old: posted 3 min ago)"
    click(row("Cat"))                                                        # an old one: the note at the mouse
    assert notes[-1] == "posted 3 min ago" and notes[0] == ""
    look([("13:08", "Bob", barrel + " 50p")])                                # posts again: the new price, the same place
    assert to() == ["Ann", "Bob", "Cat"] and "Barrel] 50p" in lines()[1][2] and "Bob (old" not in tw.lbl_list.cget("text")

    slist = lambda who: tree.rows[row(who)]["slist"]
    tw.show_prices({"akstiletto_prime_barrel": (40, None)})
    assert (slist("Ann"), slist("Bob"), slist("Cat")) == ("", "", "Add")       # Ann and Bob named a price
    click(row("Cat"), "slist")                                               # the other button: the Scam price, same place
    assert to() == ["Ann", "Bob", "Cat"] and (mark("Cat"), slist("Cat")) == ("Add", 3)
    assert "Barrel] 55p" in lines()[2][2] and "3 Cat at Scam price" in tw.lbl_list.cget("text")
    assert "scam" not in lines()[2][2].lower() and mark("Bob") == 2
    click(row("Cat"))
    assert "Barrel] 40p" in lines()[2][2] and mark("Cat") == 3
    had = dict(tw.book.have)
    tw.book.have.clear()                                                     # sold: Bob still wants the relic, the others nothing
    tw._draw()
    assert to() == ["Bob"] and "Barrel" not in lines()[0][2] and "1 Ann (skipped, none left)" in tw.lbl_list.cget("text")
    tw.book.have.update(had)
    tw._draw()
    assert to() == ["Ann", "Bob", "Cat"]

    f9()
    assert to() == ["Bob", "Cat"] and {who for who, _key in tw.buy_sent} == {"Ann"} and mark("Bob") == 1
    tree.sel = (row("Bob"),)
    tw._pick_buyer()
    tw._copy_whisper()                                                       # copied by hand: F9 doesn't do it again
    assert to() == ["Cat"]
    f9()
    assert lines() == [] and tw.v_whisper.get()                              # empty: the key sends nothing at all
    click(row("Cat"))                                                        # once more, on purpose
    assert to() == ["Cat"] and lines()[0][0] not in "123"
    menu = lambda: (tw._buyer_menu(types.SimpleNamespace(x=0, y=row("Cat"), x_root=0, y_root=0)), tw.row_menu)[1]
    menu().pick("Take off F9 list")
    assert to() == []
    menu().pick("Add to F9 list")
    menu().pick("Empty F9 list")
    assert to() == [] and mark("Cat") == "Add"
    click(row("Cat"))
    tw._double_click(types.SimpleNamespace(x="list", y=row("Cat")))          # a second click on it copies nothing
    assert to() == ["Cat"]
    tw.v_whisper.set(False)
    tw._whisper_mode()
    assert not os.path.exists(core.WHISPER_FILE) and mark("Cat") == 1        # F9 sends the Trade Chat messages again


def test_send_right_away(gui, monkeypatch, nothing_starts_for_real):
    barrel = "WTB [Akstiletto Prime Barrel]"
    now = [time.mktime((2026, 12, 22, 13, 5, 30, 0, 0, -1))]
    app, tw, look, places = buyers_window(gui, monkeypatch, [])
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    look([("13:05", who, f"{barrel} {n}p") for n, who in ((45, "Ann"), (46, "Bob"), (47, "Cat"), (48, "Dee"))])
    tree, later, asked, notes = tw.buy_tree, [], gui.messagebox.shown, []
    monkeypatch.setattr(tw, "after", lambda ms, fn: later.append(fn) if ms == 10 else None)
    monkeypatch.setattr(tw, "_note", notes.append)
    row = lambda who: next(i for i, (b, key) in tw.buy_rows.items() if b["who"] == who and key is None)
    mark = lambda who: tree.rows[row(who)]["list"]
    lines = lambda: [x.split("\t") for x in open(core.WHISPER_FILE, encoding="utf-8").read().splitlines()]
    listed = lambda: tw.lbl_list.cget("text")

    def click(who):
        tw._click_list(types.SimpleNamespace(x="list", y=row(who)))
        while later:
            later.pop(0)()

    def script(said):                                                        # what the script says it did
        with open(core.WHISPER_SENT_FILE, "a", encoding="utf-8") as f:
            f.write(f"{said}\n")
        tw._poll_whispers()
    assert tw.v_now.get() and tree._heads["list"] == "Reply" and mark("Ann") == "Send"                  # on until you untick it
    assert "right away" in tw._button_tip(row("Ann"), "list")
    del asked[:]
    gui.messagebox.answer = False
    click("Ann")                                                             # changed my mind at the explanation: nothing at all
    assert len(asked) == 1 and not tw.v_now.get() and tw.buy_list == [] and not os.path.exists(core.WHISPER_FILE)
    assert app.cfg["whisper_now"] is False and tree._heads["list"] == "F9 list" and mark("Ann") == "Add" and not app._autopost_live
    gui.messagebox.answer = True
    tw.v_now.set(True)
    tw._now_mode()
    click("Ann")
    assert len(asked) == 2 and app._autopost_live and tw.v_whisper.get()     # explained once, not F9's as well
    click("Bob")
    assert len(asked) == 2 and [x[3] for x in lines()] == ["1|20261222130530", "2|20261222130530"]
    assert lines()[0][2].startswith("/w Ann ") and "1 Ann (sending)" in listed()
    click("Bob")                                                             # clicked again before it went out: not sent
    assert [x[2].split()[1] for x in lines()] == ["Ann"] and mark("Bob") == "Send"
    script(lines()[0][0])
    assert lines() == [] and ("Ann", "akstiletto_prime_barrel") in tw.buy_sent and mark("Ann") == "Send"

    click("Cat")
    script(f"-{lines()[0][3].split('|')[0]}")                                # Warframe isn't running: stays, for F9
    assert len(lines()[0]) == 3 and "1 Cat (not sent, F9 sends it)" in listed() and mark("Cat") == 1
    click("Bob")
    now[0] += core.WHISPER_NOW_SECS + 6                                      # the script never said anything
    tw._poll_whispers()
    assert [len(x) for x in lines()] == [3, 3] and "2 Bob (not sent" in listed()

    tw.blind = 3                                                             # chat closed, or a loading screen
    click("Dee")
    assert len(lines()[2]) == 3 and "can't see chat" in notes[-1] and "3 Dee (not sent" in listed()
    monkeypatch.setattr(tw.reader, "tab", "other", raising=False)            # on a player's tab: chat is there
    monkeypatch.setattr(tw.reader, "tab_at", time.monotonic(), raising=False)
    click("Dee")
    click("Dee")
    assert len(lines()[2]) == 4
    monkeypatch.setattr(tw.reader, "tab_at", time.monotonic() - 20)
    assert not tw._chat_in_view()
    tw._empty_list()
    menu = (tw._buyer_menu(types.SimpleNamespace(x=0, y=row("Cat"), x_root=0, y_root=0)), tw.row_menu)[1]
    menu.pick("Add to F9 list")                                              # only on the list
    assert later == [] and len(lines()[0]) == 3
    assert "scam" not in gui.WHISPER_NOW_HELP.lower()


def test_copy_buttons_on_each_line(gui, monkeypatch):
    barrel = "[Akstiletto Prime Barrel]"
    app, tw, look, places = buyers_window(gui, monkeypatch, [
        A, ("13:05", "Bob", f"WTB {barrel} 45p"), ("13:06", "Cat", "WTB [Axi A1 Relic] 6 for 30p"),
        ("13:07", "Dee", "WTB [Sobek] riven")], rivens=("Sobek",))
    tree, later = tw.buy_tree, []
    monkeypatch.setattr(tw, "_warn_old", lambda secs: None)
    monkeypatch.setattr(tree, "bbox", lambda i, col: (400, 26, 72, 26), raising=False)
    monkeypatch.setattr(app, "after", lambda ms, fn=None, *a: later.append(fn))
    line = lambda who: next(i for i in tree.get_children() if tree.rows[i]["who"].startswith(who))
    shown = lambda col: [tree.rows[line(who)][col] for who in ("Ann", "Bob", "Cat", "Dee")]
    double = lambda who, col="want": tw._double_click(types.SimpleNamespace(x=col, y=line(who)))
    text = lambda who, col: (tw._draw_buttons(), tw.row_btns[line(who), col].cget("text"))[1]

    def press(who, col):
        tw._draw_buttons()
        assert (line(who), col) in tw.row_btns
        tw._row_pressed(line(who))
        tw._row_clicked(col)
        assert "scam" not in app._last_copied.lower()                        # that word stays in the app
        return app._last_copied
    tw.v_high_least.set("0")                                                 # (the least: test_cheap_things_get_a_bigger_bump)
    tw.show_prices({"akstiletto_prime_barrel": (None, None)})
    assert shown("copy") == ["Copy", "Copy 45p", "Copy 2 for 10p", "Copy"]   # what the whisper will ask, if anything
    assert shown("scam") == shown("slist") == [""] * 4                       # they named a price, or there's none to raise
    tw._draw_buttons()
    assert {cid for _i, cid in tw.row_btns} == {"copy", "list"} and len(tw.row_btns) == 8
    tw.show_prices({"akstiletto_prime_barrel": (40, None)})
    assert shown("copy")[0] == "Copy 40p" and shown("scam") == ["Copy 48p", "", "", ""]
    assert tw.sel_buy is None and press("Ann", "scam") == f"/w Ann hi! wts {barrel} 48p" and tw.sel_buy is None    # one click
    assert places()[0] == "Ann  ✓" and text("Ann", "scam") == "Copied ✓" and text("Ann", "copy") == "Copy 40p"
    later[-1]()
    assert text("Ann", "scam") == "Copy 48p"
    assert press("Ann", "copy") == f"/w Ann hi! wts {barrel} 40p" and text("Ann", "copy") == "Copied ✓"
    assert press("Bob", "copy") == f"/w Bob hi! wts {barrel} 45p" and text("Ann", "copy") == "Copy 40p"
    assert press("Cat", "copy") == "/w Cat hi! wts [Axi A1 Relic] 2 for 10p"     # (there are only 2: their share)
    tips = [tw._button_tip(line("Ann"), cid) for cid in ("copy", "list", "scam", "slist")]
    assert ["40p" in t for t in tips] == [True, True, False, False] and ["48p" in t for t in tips] == [False, False, True, True]

    tree.sel = (line("Ann"),)
    tw._pick_buyer()
    double("Ann")                                                            # double-click: the regular price too
    assert app._last_copied == f"/w Ann hi! wts {barrel} 40p" and text("Ann", "copy") == "Copied ✓"
    app._last_copied = ""
    for cid in ("list", "scam", "slist"):                                    # just beside those buttons: nothing
        double("Ann", cid)
    assert app._last_copied == ""
    tw._buyer_menu(types.SimpleNamespace(x=0, y=line("Ann"), x_root=0, y_root=0))
    assert not [x for x in tw.row_menu.labels() if "scam" in x.lower()]
    assert app._shown_cols(tree)[-5:] == ["copy", "list", "scam", "slist", "fill"]       # the two pairs, side by side

    tw.v_least.set("0")
    tw.v_boost.set("10")
    tw.v_high_pct.set("100")
    tw._whisper_options()
    assert shown("copy")[:2] == ["Copy 44p", "Copy 45p"]                     # never on top of the price they named
    assert shown("scam") == ["Copy 80p", "", "", ""] and app.cfg["whisper_high"] == 100
    tw.v_high_pct.set("5")                                                   # never under the regular %
    tw._whisper_options()
    assert shown("scam")[0] == ""
    tw.v_high_pct.set("50")
    tw.v_say_price.set(False)                                                # no price in it
    tw._whisper_options()
    assert shown("copy") == ["Copy"] * 4 and shown("scam") == [""] * 4
    app.stop_trade_watch()


def test_scam_price_on_the_f9_list(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [
        A, ("13:05", "Bob", "WTB [Akstiletto Prime Barrel]"), ("13:06", "Cat", "WTB [Akstiletto Prime Barrel] 45p")])
    tw.show_prices({"akstiletto_prime_barrel": (40, None)})
    monkeypatch.setattr(tw, "after", lambda ms, fn: None)
    row = lambda who: next(i for i in tw.buy_tree.get_children() if tw.buy_tree.rows[i]["who"].startswith(who))
    click = lambda who, col="list": tw._click_list(types.SimpleNamespace(x=col, y=row(who)))
    price = lambda n: tw._whisper_for(tw.buy_list[n]["b"], tw._listed_wants(tw.buy_list[n]), tw.buy_list[n]["high"]).split()[-1]
    marks = lambda who: [tw.buy_tree.rows[row(who)][c] for c in ("list", "slist")]
    monkeypatch.setattr(tw.buy_tree, "bbox", lambda i, col: (400, 26, 50, 26), raising=False)
    tw._draw_buttons()
    for col, now in (("list", [1, "Send"]), ("list", ["Send", "Send"]), ("slist", ["Send", 1]), ("slist", ["Send", "Send"])):
        tw._row_pressed(row("Ann"))                                          # the buttons do what a click there does
        tw._row_clicked(col)
        tw._draw_buttons()
        assert marks("Ann") == now
        for cid, text in zip(("list", "slist"), now):
            b = tw.row_btns[row("Ann"), cid]
            assert (b.cget("text"), b.cget("style")) == (str(text), "RowOn.TButton" if text == 1 else "Row.TButton")
    click("Ann")
    click("Bob", "slist")
    assert (marks("Ann"), marks("Bob")) == ([1, "Send"], ["Send", 2]) and (price(0), price(1)) == ("40p", "55p")
    menu = lambda who: (tw._buyer_menu(types.SimpleNamespace(x=0, y=row(who), x_root=0, y_root=0)), tw.row_menu)[1]
    assert all("Take off F9 list" in menu(who).labels() for who in ("Ann", "Bob"))
    click("Ann", "slist")                                                    # the other button: the other price, same place
    assert (marks("Ann"), marks("Bob")) == (["Send", 1], ["Send", 2]) and price(0) == "55p"
    click("Ann")
    assert marks("Ann") == [1, "Send"] and price(0) == "40p"
    click("Ann")                                                             # its number: off
    assert marks("Ann") == ["Send", "Send"] and marks("Bob") == ["Send", 1]
    menu("Bob").pick("Take off F9 list")
    click("Bob")                                                             # off and on again: regular
    assert marks("Bob") == [1, "Send"] and price(0) == "40p"
    click("Cat", "slist")                                                    # named a price: no Scam price for this one
    assert marks("Cat") == ["Send", ""] and len(tw.buy_list) == 1
    click("Cat")
    assert marks("Cat") == [2, ""] and price(1) == "45p"

    click("Bob", "slist")                                                    # at the Scam price, and then they name one
    assert "1 Bob at Scam price" in tw.lbl_list.cget("text")
    look([A, ("13:09", "Bob", "WTB [Akstiletto Prime Barrel] 30p")])
    assert price(0) == "30p" and marks("Bob") == [1, ""] and "Scam" not in tw.lbl_list.cget("text")
    app.stop_trade_watch()


def test_cheap_things_get_a_bigger_bump(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A, ("13:05", "Bob", "WTB [Akstiletto Prime Barrel] 6p")])
    row = lambda who: next(i for i in tw.buy_tree.get_children() if tw.buy_tree.rows[i]["who"].startswith(who))

    def asks(worth):
        """(regular, Scam) for something worth that."""
        tw.show_prices({"akstiletto_prime_barrel": (worth, None)})
        b, key = tw.buy_rows[row("Ann")]
        return tw._my_price(tw._wants_on(b, key)[0]), tw.buy_tree.rows[row("Ann")]["scam"]
    assert asks(8) == (8, "Copy 23p")                                             # no % set: just the price
    tw.v_boost.set("20")
    tw.v_high_pct.set("65")
    tw._whisper_options()
    assert (app.cfg["whisper_least"], app.cfg["whisper_high_least"]) == (gui.BUY_LEAST, gui.BUY_HIGH_LEAST) == (5, 15)
    assert asks(8) == (13, "Copy 23p") and asks(100) == (120, "Copy 165p")             # the % or the least, whichever is more
    tw.v_round.set("Nearest 5")
    assert asks(8) == (15, "Copy 25p") and asks(18) == (25, "Copy 35p")
    assert "6p" in tw._whisper_for(tw.buy_rows[row("Bob")][0], tw._wants_on(*tw.buy_rows[row("Bob")]))        # they named it
    tw.v_least.set("0")
    tw.v_high_least.set("")
    tw._whisper_options()
    assert asks(8) == (10, "Copy 15p") and (app.cfg["whisper_least"], app.cfg["whisper_high_least"]) == (0, 0)
    tw.v_least.set("30")                                                     # the Scam price is never the lower one
    assert asks(8)[0] == 40 and asks(8)[1] == ""
    app.stop_trade_watch()


def test_a_buyers_message_opens_right_under_their_line(gui, monkeypatch):
    two = ("13:04", "Eve", "WTB [Akstiletto Prime Barrel] [Sobek] riven pm me")
    app, tw, look, places = buyers_window(gui, monkeypatch, [A, B, C], rivens=("Sobek",))
    monkeypatch.setattr(tw.buy_tree, "bbox", lambda i, c=None: (0, 0, 40, 30), raising=False)
    tree, clock = tw.buy_tree, [1000.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: clock[0])
    later = []
    monkeypatch.setattr(app, "after", lambda ms, fn=None, *a: later.append(fn))

    def settle():
        while later:
            later.pop(0)()

    def pick(who, kid=None):
        tw.mouse_at = clock[0]
        i = next(i for i in tree.get_children() if tree.rows[i]["who"].split("  ")[0] == who)
        tree.selection_set(i if kid is None else f"{i}/{kid}")
        tw._pick_buyer()
        return i

    def cards():
        return {tree.rows[i]["who"]: len(kids) for i in tree.get_children() if (kids := [k for k in tree.get_children(i) if "/m" in k])}
    b = pick("Bob")
    assert tw.lbl_buyer.cget("text") == B[2] and tw.lbl_whisper.cget("text").startswith("Your whisper:  /w Bob")
    assert list(cards()) == ["Bob"] and tree.item(b, "open") and tree.get_children() == [x["id"] for x in tw.buys]
    a = pick("Ann")
    settle()                                                                 # the other one closes
    assert list(cards()) == ["Ann"] and not tree.item(b, "open")
    c = pick("Cat")                                                          # not at once: a double click would land on the
    assert list(cards()) == ["Ann", "Cat"] and len(tw.cards) == 2            # line that came under the mouse
    assert tw.cards[0]["text"].cget("text") == A[2] and tw.lbl_buyer.cget("text") == C[2]
    first = later.pop(0)
    pick("Cat")
    first()                                                                  # (you clicked again: it waits for that one)
    assert list(cards()) == ["Ann", "Cat"]
    settle()                                                                 # also with the mouse still on the list
    assert list(cards()) == ["Cat"] and len(tw.cards) == 1 and not tree.item(a, "open")
    tree.item(a, open=True)                                                  # one open without its message closes too
    pick("Bob")
    settle()
    assert list(cards()) == ["Bob"] and not tree.item(a, "open") and not tree.item(c, "open")
    pick("Cat")
    settle()
    tree.item(c, open=False)                                                 # its arrow closes it, and Tk says you clicked it
    monkeypatch.setattr(tree, "focus", lambda *i: c, raising=False)
    tw._arrow_closed()
    pick("Cat")
    settle()
    assert not tree.item(c, "open")
    clock[0] += 1
    pick("Cat")                                                              # a normal click opens it again
    settle()
    assert list(cards()) == ["Cat"] and tree.item(c, "open")
    tw.moved_at = clock[0]                                                   # the lines just moved: that was another buyer's button
    tw._row_pressed(c)
    assert tw.row_down is None
    clock[0] += gui.BUY_MOVED_SECS + 0.1
    tw._row_pressed(c)
    assert tw.row_down == tw.buy_rows[c]
    look([A, B, C, D])                                                       # someone new: it stays where it is
    assert list(cards()) == ["Cat"] and places() == ["Ann", "Bob", "Cat", "Dee"]
    tree.selection_set(f"{c}/m0")                                            # arrow down: on to the next buyer, not the message
    tw._pick_buyer()
    assert tree.selection() == (tw.buys[3]["id"],)

    look([A, B, C, D, two])
    e = pick("Eve")                                                          # several things: the message, then each thing
    assert tree.get_children(e)[0] == f"{e}/m0" and f"{e}/0" in tree.get_children(e)
    pick("Eve", kid=0)                                                       # one of them: under that one
    kids = tree.get_children(e)
    assert kids[kids.index(f"{e}/0") + 1] == f"{e}/0/m0" and tree.item(e, "open")
    tw._clear_chat()
    assert places() == [] and "Click a line to see what they wrote" in tree._empty.cget("text")
    app.stop_trade_watch()


def test_buyers_window_wide_tall_and_small(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A])
    monkeypatch.setattr(tw, "after", lambda ms, fn: None)
    tw._put_on_list(*tw.buy_rows[tw.buy_tree.get_children()[0]])
    assert tw.shape == "small" and tw.lbl_list.cget("text").startswith("F9 list:  1 Ann")
    grids = []
    monkeypatch.setattr(tw.side, "grid", lambda **k: grids.append((k["row"], k["column"])), raising=False)
    monkeypatch.setattr(tw.list_box, "grid_forget", lambda: grids.append("list gone"), raising=False)
    tw._lay_out(gui.BUY_WIDE)
    assert tw.shape == "wide" and grids == []                                # what you set once is out of the way
    tw._toggle_options()
    assert grids == [(0, 1)] and tw.b_opts.cget("text") == "Close options"   # beside the list
    tw._lay_out(gui.BUY_WIDE - 1, 2000)                                      # a tall window: under it
    assert tw.shape == "tall" and grids[1:] == [(1, 0)] and tw.buy_tree.cget("style") == "BuyTall.Treeview"
    monkeypatch.setattr(tw.buy_tree, "winfo_height", lambda: 1200, raising=False)
    assert tw._room() == 1200 // gui.BUY_ROW_TALL - 1
    tw._lay_out(gui.BUY_TALL_WIDE - 1, 2000)                                 # too narrow for two side by side
    assert tw.shape == "small" and grids[2:] == ["list gone", (0, 0)]        # a small one: in its place
    tw._toggle_options()
    assert len(grids) == 4 and tw.b_opts.cget("text") == "Options"
    tw._lay_out(gui.BUY_WIDE - 1, gui.BUY_TALL - 1)
    assert tw.shape == "small" and "\n" not in tw.lbl_list.cget("text") and tw.buy_tree.cget("style") == "Buy.Treeview"

    tree = tw.buy_tree                                                       # the numbers stay close to the names
    monkeypatch.setattr(tree, "winfo_width", lambda: 1900, raising=False)
    widths = {}
    monkeypatch.setattr(tree, "column", lambda c, opt=None, width=None, **k: widths.__setitem__(c, width) if width else widths.get(c))
    app._fit(tree)
    assert {c: widths[c] for c in gui.BUY_MOST} == gui.BUY_MOST and widths["fill"] > 300
    assert sum(widths.values()) == 1900 - tree._side - 2
    app.stop_trade_watch()


def test_scam_price_only_for_what_they_named_no_price_for(gui, monkeypatch):
    post = ("13:01", "Ann", "WTB [Akstiletto Prime Barrel], rivens [Sobek] 105p")
    app, tw, look, places = buyers_window(gui, monkeypatch, [post], rivens=("Sobek",), watch_dear=0)
    tw.show_prices({"akstiletto_prime_barrel": (40, None)})
    tree, row = tw.buy_tree, tw.buy_tree.get_children()[0]
    cells = lambda col: [tree.rows[i][col] for i in (row, *tree.get_children(row))]
    assert cells("offer") == ["–, 105p", "", "105p"] and cells("have") == ["3, 1", 3, 1]
    assert cells("copy") == ["Copy 40-105p", "Copy 40p", "Copy 105p"]
    assert cells("scam") == ["Copy 55-105p", "Copy 55p", ""]
    tw._copy_line(*tw.buy_rows[row], scam=True)
    assert app._last_copied == "/w Ann hi! wts [Akstiletto Prime Barrel] 55p, sobek riven 105p"
    app.stop_trade_watch()


def test_whispers_in_your_own_words(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A, ("13:05", "Bob", "WTB [Akstiletto Prime Barrel] 45p")])
    tw.show_prices({"akstiletto_prime_barrel": (40, None)})
    pick = lambda who: (setattr(tw.buy_tree, "sel", (next(i for i in tw.buy_tree.get_children() if
                                                          tw.buy_tree.rows[i]["who"].startswith(who)),)), tw._pick_buyer())
    said = lambda: tw.lbl_whisper.cget("text").removeprefix("Your whisper:  ")
    pick("Ann")
    assert said() == "/w Ann hi! wts [Akstiletto Prime Barrel] 40p"
    tw.v_boost.set("25")
    tw._whisper_options()
    assert said() == "/w Ann hi! wts [Akstiletto Prime Barrel] 50p"
    tw.v_least.set("0")
    tw.v_round.set("Nearest 10")
    tw.v_boost.set("12")                                                     # 44.8
    tw._whisper_options()
    assert said().endswith("40p") and app.cfg["whisper_round"] == 10
    tw.v_round.set("Nearest 5")
    tw._whisper_options()
    assert said().endswith("45p")
    tw.v_round.set("No rounding")
    tw.v_boost.set("25")
    tw._whisper_options()
    pick("Bob")                                                              # they named a price: that one
    assert said() == "/w Bob hi! wts [Akstiletto Prime Barrel] 45p"
    tw.v_say.set("hey, {items} here, still need it?")
    tw.v_say_price.set(False)
    tw._whisper_options()
    assert said() == "/w Bob hey, [Akstiletto Prime Barrel] here, still need it?"
    tw._copy_whisper()
    assert app._last_copied == said()
    assert (app.cfg["whisper_text"], app.cfg["whisper_prices"], app.cfg["whisper_boost"]) == \
        ("hey, {items} here, still need it?", False, 25)
    tw.v_boost.set("lots")                                                   # not a number: nothing on top
    tw.v_say_price.set(True)
    tw._whisper_options()
    pick("Ann")
    assert "40p" in said()
    app.stop_trade_watch()


# ---------- the layout: sidebar pages, Mine / All, saved prices at once ----------

def test_sidebar_opens_every_page(gui):
    app = gui.App()
    assert set(app.nav) == set(gui.PAGES) - {"Contracts"} and list(app.nav_groups) == ["Items", "Rivens", "Market", "History"]
    assert [g or "Today" for g, _pages in gui.NAV] == ["Today", "Items", "Rivens", "Market", "Planner", "History", "IN GAME"]      # d's order, "Make rivens its own tab"
    assert app._page() == "Relics" and app.nb.cur == gui.TAB_MINE           # first start: your relics
    for name in gui.PAGES:
        app.go(name)
        assert app._page() == name and app.lbl_page.cget("text") == gui.named(name)
        assert [n for n, b in app.nav.items() if b.cget("style") in ("NavOpen.TButton", "TabOpen.TButton")] == [gui.SIDE_OF.get(name, name)]
        assert [g for g, b in app.nav_groups.items() if b.cget("style") == "NavOpen.TButton"] == [g for g in [gui.GROUP_OF.get(name)] if g]
        assert app.cfg["page"] == name
    app._next_page(1)                                                       # Ctrl+Tab goes round
    assert app._page() == gui.PAGES[0]
    app._next_page(-1)
    assert app._page() == gui.PAGES[-1]
    app.save_cfg()
    assert gui.App()._page() == gui.PAGES[-1]                               # opens where you left off
    core.save_settings(gui={**core.load_settings()["gui"], "page": "My Relics"})      # a page that's gone: the first one
    assert gui.App()._page() == "Relics"


def test_pages_that_go_together_are_tabs(gui):
    """d, Dec 25: "the side bar is getting a bit crowded", and on this version: "tabs on top looks great!"."""
    app = gui.App()
    for g, row in app.tab_rows.items():
        row.pack_forget = lambda row=row: row.__dict__.pop("_pack", None)
    there = lambda: [g for g, row in app.tab_rows.items() if "_pack" in row.__dict__]
    app.go("Today")
    assert there() == []
    app.nav_groups["Items"].cget("command")()
    assert app._page() == "Relics" and there() == ["Items"]                 # the last one you had there, at first the first one
    app.nav["Mods"].cget("command")()                                       # its tab
    assert app._page() == "Mods" and app._tab_lines["Mods"].cget("style") == "TabOpen.TFrame"
    assert app._tab_lines["Relics"].cget("style") == "Tab.TFrame"
    app.nav_groups["Market"].cget("command")()
    assert app._page() == "Listings" and there() == ["Market"]              # d: "listings should be the first page"
    app.nav["Planner"].cget("command")()                                    # not in a group (d: "maybe it needs its own tab"): its views are the tabs
    assert there() == ["Planner"] and app.nav["Planner"].cget("style") == "NavOpen.TButton"
    app.view_buttons["Planner"]["Baro"].cget("command")()
    assert app._page() == "Planner" and app.planner.view() == "Baro" and there() == ["Planner"]
    assert [v for v in gui.PLAN_VIEWS if app._tab_lines[v].cget("style") == "TabOpen.TFrame"] == ["Baro"]
    app.nav_groups["Rivens"].cget("command")()                              # d: "Make rivens its own tab. I want to add the riven grading later and checking rolls"
    assert app._page() == "Rivens" and there() == ["Rivens"] and app.nav["Rivens"].cget("text") == "My rivens"
    app.nav["Roll odds"].cget("command")()
    assert app._page() == "Roll odds" and there() == ["Rivens"] and app.nav_groups["Rivens"].cget("style") == "NavOpen.TButton"
    app.nav_groups["Items"].cget("command")()
    assert app._page() == "Mods"
    app.go("Trade Chat")
    assert there() == []
    app.save_cfg()
    assert gui.App()._last_of("Items") == "Mods"                            # also after a restart
    for odd in ("Mods", {"Items": "My Relics"}, {"Items": ["Mods"]}, {"Items": "Rivens"}):       # a page that's gone, or a broken setting: the first one
        app.cfg["tab_of"] = odd
        assert app._last_of("Items") == "Relics"


def test_the_eyes_in_the_sidebar_turn_the_tools_on_and_off(gui, monkeypatch):
    monkeypatch.setattr(gui.RunWatch, "_loop", lambda self: None)
    monkeypatch.setattr(gui.TradeWatch, "_loop", lambda self: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    app = gui.App()
    assert set(app.eyes) == {"Trade Watch", "Relic Runs", "Roll grades"}
    app.cfg["watch_area_chat"] = [10, 600, 500, 300]
    for page in ("Trade Watch", "Relic Runs"):
        app.go("Relics")
        click, look = app.eyes[page].cget("command"), lambda: (app.nav[page].cget("style"), app.eyes[page].cget("style"))
        off = str(app.eyes[page].cget("image"))
        click()
        assert app._watches(page) and app._page() == "Relics"                                   # on, and you stay where you were
        assert look() == ("NavLive.TButton", "Eye.NavLive.TButton") and str(app.eyes[page].cget("image")) != off
        app.nav[page].cget("command")()                                                         # its name opens the page, as always
        assert app._watches(page) and app._page() == page and look() == ("NavOpen.TButton", "Eye.NavOpen.TButton")
        app.go("Relics")
        click()
        assert not app._watches(page) and app._page() == "Relics"
        assert look() == ("Nav.TButton", "Eye.Nav.TButton") and str(app.eyes[page].cget("image")) == off


def test_a_tool_turns_itself_off_after_3_minutes_without_chat(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    app.go("Relics")
    monkeypatch.setattr(gui.sys, "platform", "win32")
    now = [time.monotonic()]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    app.quiet_bar.pack_forget = lambda: app.quiet_bar.__dict__.pop("_pack", None)
    there = lambda: "_pack" in app.quiet_bar.__dict__
    eye = lambda name: app.nav[name].cget("style")

    def later(minutes):
        now[0] += minutes * 60
        app._rest_quiet()
    look(("13:00", "Ann", "H [Axi A1 Relic] rad 1/4"))
    w, first = app.run_watch, app.run_watch.stop_evt
    later(2)
    app.chat_seen()                                                                              # (its thread saw chat)
    later(2.9)
    assert not there() and eye("Relic Runs") == "NavLive.TButton" and not first.is_set()
    later(0.2)
    assert there() and app.lbl_quiet.cget("text") == "Find relic runs turned itself off, no chat for 3 min"
    assert eye("Relic Runs") == "NavQuiet.TButton" and first.is_set() and app.b_run_watch.cget("text") == "Start"
    assert app.run_watch is w and w.posts and app._runs_say() == gui.WATCH_RESTED                # what it saw stays
    app.q.put(("recruits", [("13:00", "Bob", "H [Axi A1 Relic]")], "on"))                        # a look that was still going on
    run_queue(app)
    assert len(w.posts) == 1
    app.b_quiet_on.cget("command")()
    assert not there() and eye("Relic Runs") == "NavLive.TButton" and app.b_run_watch.cget("text") == "Stop"
    assert app.run_watch is w and w.posts and w.stop_evt is not first and not w.stop_evt.is_set()
    later(3.01)                                                                                  # (exactly 3 can come out a hair under it)
    app.b_quiet_ok.cget("command")()
    assert not there() and eye("Relic Runs") == "Nav.TButton" and w.asleep
    later(5)
    assert not there()                                                                           # it says so once
    app.click_eye("Relic Runs")
    assert not w.asleep and eye("Relic Runs") == "NavLive.TButton"
    app.cfg["watch_area_chat"] = None
    later(4)
    assert not w.asleep                                                                          # you're still showing it where chat is


def test_both_tools_turn_off_and_on_together(gui, web, monkeypatch):
    app, tw, look, _ = buyers_window(gui, monkeypatch, [])
    monkeypatch.setattr(gui.RunWatch, "_loop", lambda self: None)
    monkeypatch.setattr(gui.TradeWatch, "_loop", lambda self: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    app.toggle_run_watch()
    look([("13:00", "Ann", "WTB [Akstiletto Prime Barrel]")])
    rows = len(tw.buy_tree.get_children())
    now = [time.monotonic() + 170]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    app._rest_quiet()
    app.chat_seen()                                                                              # one of them saw it, that counts for both
    now[0] += 170
    app._rest_quiet()
    assert not app._rested
    now[0] += 20
    app._rest_quiet()
    assert app.lbl_quiet.cget("text") == "Buyers & prices and Find relic runs turned themselves off, no chat for 3 min"
    assert app.trade_watch is tw and tw.asleep and tw.stop_evt.is_set() and len(tw.buy_tree.get_children()) == rows > 0
    assert tw.lbl.cget("text") == gui.WATCH_RESTED and tw.b_own_run.cget("text") == app.b_watch_run.cget("text") == "Start"
    assert app.b_quiet_on.cget("text") == "Turn them back on"
    app.b_quiet_on.cget("command")()
    assert not tw.asleep and not app.run_watch.asleep and not tw.stop_evt.is_set() and not app._rested
    assert tw.lbl.cget("text") != gui.WATCH_RESTED and tw.b_own_run.cget("text") == "Stop"
    app.cfg.update(watch_area_chat=None, watch_area=[1, 1, 50, 50])                        # only trades: while the game runs it stays on
    monkeypatch.setattr(core, "game_running", lambda: True)
    now[0] += 700
    app._rest_quiet()
    assert not tw.asleep
    monkeypatch.setattr(core, "game_running", lambda: False)
    now[0] += 200
    app._rest_quiet()
    assert tw.asleep
    app.stop_trade_watch()
    assert app.trade_watch is None and "Trade Watch" not in app._rested


def test_the_longer_there_is_no_chat_the_less_often_it_looks(gui, web, monkeypatch):
    loop = gui.RunWatch._loop
    app, _ = recruiting(gui, monkeypatch)
    w, now, seen, waits = app.run_watch, [1000.0], [False], []
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    w.seen_at = now[0]
    w.reader = types.SimpleNamespace(use_font=lambda f: None, close=lambda: None, tab_at=-1)

    def look(reader, area):
        reader.tab_at = now[0] if seen[0] else -1                                                # (chat's on another tab: that counts)
    monkeypatch.setattr(core, "look_at_recruiting", look)

    def wait(secs):
        waits.append(secs)
        now[0] += secs
        seen[0] = now[0] > 1170
        return now[0] > 1180
    w.stop_evt = types.SimpleNamespace(wait=wait, is_set=lambda: False, set=lambda: None)
    loop(w)
    slow = [s for s in waits[1:] if s > 1]
    assert waits[1:19] == [1.0] * 18 and slow == sorted(slow) and max(slow) == 5
    assert waits[-3:] == [1.0] * 3                                                               # chat's back: at once every second again


def test_relic_runs_has_a_copy_button(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    look(("13:00", "Ann", "H [Axi A1 Relic] rad 1/4"))
    copied = []
    monkeypatch.setattr(app, "_copy", lambda text, what: copied.append(text))
    app._copy_run(app.run_chat.order[0])
    assert copied == ["/w Ann inv"] and app._run_copied == app.run_chat.order[0]
    assert "double-click" in gui.PAGE_TIPS["Relic Runs"]


def test_an_eye_opens_the_page_when_it_was_never_shown_where_chat_is(gui, monkeypatch):
    monkeypatch.setattr(gui.RunWatch, "_loop", lambda self: None)
    monkeypatch.setattr(gui.TradeWatch, "_loop", lambda self: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    app = gui.App()
    app.cfg["runs_view"] = "paste"
    app.go("Relics")
    app.click_eye("Relic Runs")
    assert app._page() == "Relic Runs" and app._runs_view == "chat" and "doesn't know where chat is" in app._runs_say()
    app.click_eye("Relic Runs")
    app.go("Relics")
    app.click_eye("Trade Watch")
    assert app._page() == "Trade Watch" and app.trade_watch.asks                                # (it asks where to look)
    app.click_eye("Trade Watch")
    app.go("Relics")
    app.cfg["watch_area"] = [10, 10, 500, 300]                                                  # only trades: enough to start
    app.click_eye("Trade Watch")
    assert app._watches("Trade Watch") and app._page() == "Relics"
    app.click_eye("Trade Watch")


def test_mine_all_switch_is_remembered_and_keeps_your_search(gui):
    app = gui.App()
    app.go("Relics")
    assert app.b_mine.cget("style") == "ScopeOn.TButton" and app.b_all.cget("style") == "Scope.TButton"
    app.v_mine_filter.set("a1")
    app.set_scope(False)
    assert app.nb.cur == gui.TAB_LOOKUP and app.v_lookup.get() == "a1"
    assert app.b_all.cget("style") == "ScopeOn.TButton"
    app.v_lookup.set("g1")
    app.set_scope(True)
    assert app.nb.cur == gui.TAB_MINE and app.v_mine_filter.get() == "g1"
    app.go("Prime Parts")                                                   # opens on All: what's worth farming
    assert app.nb.cur == gui.TAB_PARTS
    app.v_filter.set("ash")
    app.set_scope(True)
    assert app.nb.cur == gui.TAB_INV and app._page() == "Prime Parts" and app.v_inv_find.get() == "ash"
    app.go("Stats")
    app.go("Prime Parts")                                                   # each page keeps its own side
    assert app._is_mine("Prime Parts") and app.nb.cur == gui.TAB_INV
    app.go("Relics")
    assert app._is_mine("Relics")
    app.save_cfg()
    assert gui.App()._is_mine("Prime Parts")


def test_each_list_keeps_its_own_filters(gui):
    app = gui.App()
    app.go("Mods")
    app.v_inv_find.set("serr")
    app.v_inv_more.set("5")
    app.go("Sets")                                                          # none of it carries over
    assert app.v_inv_find.get() == "" and app.v_inv_more.get() == ""
    app.v_inv["mastered"].set("Mastered")
    app.go("Mods")
    assert (app.v_inv_find.get(), app.v_inv_more.get()) == ("serr", "5")
    assert app.v_inv["mastered"].get() == "Mastered or not"
    # and shows only the filters that mean something for it
    on = lambda: {k for k, b in app._inv_boxes.items() if b in app.inv_bar.items}
    assert "more" in on() and "mastered" not in on() and "has" not in on()
    app.go("Rivens")
    assert {"find", "has", "fold"} <= on() and "more" not in on() and "clear" not in on()
    app.v_riven_shape.set("2p1n")
    assert "clear" in on()
    app._clear_riven_filters()
    assert app.v_riven_shape.get() == "Any +/-" and "clear" not in on()


def test_symbols_on_buttons(gui, data_dir):
    # d, Jan 1: "add icons instead of text wherever it makes sense". The words stay the button's text, and hovering says what it does
    app = gui.App()
    app.go("Sets")
    fold = app._inv_boxes["fold"].button
    assert app._symbols[fold] == ("filter", False, False) and fold.cget("compound") == "image" and fold.cget("image")
    fold.cget("command")()
    assert app._symbols[fold] == ("filter", False, True)                     # lit while the other filters show
    for b in (app.b_settings, app.b_help, app.listings.b_edit, app.listings.b_hide, app.contracts.b_down, app.b_item_views["Mods", "Cards"]):
        assert b in app._symbols and b.cget("text") and "<Enter>" in b._binds
    app.apply_theme()                                                        # (every color again)
    for what in gui.SYMBOLS:
        shape = gui.symbol_shape(what, 16)
        assert len(shape) == 256 and max(shape) > 200 and min(shape) == 0, what


def test_no_worth_column_on_the_items_pages(gui, data_dir):
    # d, Jan 1: "the worth column doesn't make sense", "just take that out"
    app = gui.App()
    assert all("worth" not in [c[0] for c in app.INV_COLS[page]] for page in ("Prime Parts", "Misc", "Sets", "Mods", "Arcanes"))


def test_more_filters(gui, data_dir):
    # d, Dec 25: the filters you rarely touch go behind a button, like on Trade Chat, and one that's in use always shows
    app = gui.App()
    app.go("Sets")
    on = lambda: [k for b in app.inv_bar.items for k, box in app._inv_boxes.items() if box is b]
    fold = app._inv_boxes["fold"].button
    few = ["find", "spares", "good", "sort", "fold"]
    assert on() == few and fold.cget("text") == "More filters"
    fold.cget("command")()
    assert on() == ["find", "spares", "good", "sort", "vaulted", "prime", "mastered", "listed", "min", "complete", "fold"]
    assert fold.cget("text") == "Fewer filters" and core.load_settings()["gui"]["more_filters"] == ["Sets"]
    app.go("Mods")                                                          # every page has its own
    assert on() == few and fold.cget("text") == "More filters"
    app.go("Sets")
    app.v_inv["mastered"].set("Mastered")
    app.v_inv_under.set("20")
    fold.cget("command")()
    assert on() == ["find", "spares", "good", "sort", "mastered", "min", "fold"]
    app.v_inv["mastered"].set("Mastered or not")
    app.go("Mods")
    app.go("Sets")                                                          # (it doesn't go away while you're at it)
    assert on() == ["find", "spares", "good", "sort", "min", "fold"]
    for page, keys in app.INV_MORE.items():                                 # each of them is a filter of that page, and knows if it's in use
        app.open_ducanator() if page == gui.DUCATS else app.go(page)
        app.v_inv_min.set("")
        app.v_inv_under.set("")
        assert set(keys) <= set(app.INV_FILTERS[page]) and not any(app._inv_used(k) for k in keys)
    app.cfg["more_filters"] = None                                          # (an odd setting)
    app.go("Sets")
    fold.cget("command")()
    assert "prime" in on()


def test_more_filters_on_relics(gui, monkeypatch, data_dir):
    app = gui.App()
    open_page(app, "Relics", mine=True)
    shown, real = [], gui.FilterBar.show
    monkeypatch.setattr(gui.FilterBar, "show", lambda self, boxes: (shown.append(len(boxes)), real(self, boxes))[1])
    app._show_mine_filters()
    app.v_mine_more.set("5")
    app._show_mine_filters()
    app.cfg["more_filters"] = ["Relics"]
    app._show_mine_filters()
    assert shown == [5, 6, 8]                                               # Search, Worth, Good, Show what's inside, the button; + copies; all of them


def test_every_tab_says_what_it_is_for(gui, data_dir):
    """d, Jan 1: "i find myself not knowing what a tab does sometimes", then of four ways: "D and C together" (names that say it, and a line for the open tab that stays) and "use this on all tabs"."""
    app = gui.App()
    bar, there = app.tip_bar, []
    bar.pack, bar.pack_forget, bar.winfo_manager = lambda **k: there.append(k), there.clear, lambda: "pack" if there else ""
    says = lambda: app.lbl_tip.cget("text")
    for _ in range(5):                                                      # (it used to go away after 3 visits)
        for page in gui.PAGES:
            app.go(page)
            row = app.tab_rows.get(gui.GROUP_OF.get(page) or page)
            assert len(there) == 1 and there[0]["after"] is (row or app.head) and len(says()) > 20, page      # right under the tabs
    # each view has its own line
    for page, (_key, views, tips, _help) in gui.VIEW_PAGES.items():
        app.go(page)
        seen = {view: (app.set_view(page, view), says())[1] for view in views}
        assert seen == tips and len(set(seen.values())) == len(views)
    app.go("Stats")
    for view in gui.STAT_PAGES:
        app._set_stat("stat_page", view)
        assert says() == gui.STAT_TIPS[view]
    assert set(gui.WATCH_TIPS) == set(gui.WATCH_VIEWS)
    # a name for every page and view, no two the same, and short enough for the sidebar and a line of tabs
    names = [gui.named(p) for p in gui.PAGES]
    assert len(set(names)) == len(names) and max(map(len, names)) <= 18 and set(gui.TAB_NAMES) <= set(gui.PAGES)
    assert all(len(t) <= 155 for t in gui.PAGE_TIPS.values())
    assert app.nav["Find a riven"].cget("text") == "Buy one to reroll" and app.nav["Trade Watch"].cget("text") == "Buyers & prices"
    # off: then it's in the page's ⓘ
    app.go("Sets")
    assert app._inv_help.whole() == app._inv_help.help_text
    app.show_tips(False)
    assert not there and app._inv_help.whole().startswith(gui.PAGE_TIPS["Sets"])
    app.go("Planner")
    assert not there
    app.show_tips(True)
    assert there
    # Search everything finds them by both names
    titles = {p.title: p for p in gui.all_places(app)}
    for old, new in (("find a riven", "Buy one to reroll"), ("trade watch", "Buyers & prices"), ("lately", "Popular"), ("misc", "Everything else"), ("projections", "Past projections")):
        assert titles[new].match(old.split()) == 0 and titles[new].match(gui.core._find_words(new)) == 0, new
    assert titles["Check a riven"].on == "Rivens"

def test_a_tip_goes_when_the_mouse_does(gui, monkeypatch):
    """d, Jan 1: "sometimes when i hover over a button and it gives the tooltip, it gets stuck there, and stays there until i close reliquary"."""
    jobs, under, front = [], [".page.button"], [1]

    class Tip:
        def __init__(self, *a):
            self.there = True
        after = lambda self, ms, fn: jobs.append(fn)
        winfo_exists = lambda self: self.there
        def destroy(self):
            self.there = False

    class Named(types.SimpleNamespace):
        __str__ = lambda self: ".page.button"

    widget = Named(winfo_viewable=lambda: 1, winfo_pointerxy=lambda: (5, 5), tk=types.SimpleNamespace(call=lambda *a: under[0]))
    if True:
        monkeypatch.setattr(gui, "window_in_front", lambda: front[0])
        on = lambda: gui.mouse_on(widget)
        assert on() and not (under.__setitem__(0, ".page.button2") or on()) and not (under.__setitem__(0, "") or on())      # beside it; another program is over it
        under[0] = ".page.button.part"
        assert on()
        widget.winfo_viewable = lambda: 0                                   # its page isn't the open one anymore
        assert not on()
        widget.winfo_viewable = lambda: 1

        def opened():
            jobs.clear()
            under[0], front[0] = ".page.button", 1
            tip, told = Tip(), []
            gui.watch_tip(tip, widget, lambda: told.append(1))
            return tip, told
        tip, told = opened()
        for _ in range(20):                                                 # as long as you stay on it
            jobs.pop()()
        assert tip.there and not told and len(jobs) == 1
        under[0] = ""
        jobs.pop()()
        assert not tip.there and told and not jobs                          # also one nobody knows about anymore: gone() did nothing here
        tip, told = opened()
        front[0] = 2                                                        # Alt+Tab, with the mouse still there
        jobs.pop()()
        assert not tip.there and told and not jobs
        tip, told = opened()
        tip.destroy()                                                       # closed the usual way
        jobs.pop()()
        assert not told and not jobs

    # and a tip that waited doesn't open when the mouse is somewhere else by then
    made = []
    monkeypatch.setattr(gui.tk, "Toplevel", lambda *a, **k: made.append(1) or Tip())
    monkeypatch.setattr(gui, "mouse_on", lambda w: False)
    gui.Tooltip(gui.tk.Label(), "help", delay=400).show()
    assert not made



def test_riven_prices_update_by_themselves(gui, monkeypatch, data_dir):
    """d, Dec 29: "yes!" to riven prices updating when Reliquary opens."""
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    day, loads = int(time.time() // core.DAY) - 1, []

    def file(day, plat):
        return gzip.compress(json.dumps({"format": 2, "day": day, "days": [day - 1, day], "weeks": [], "weapons": {
            s: {"asks": [plat] * 3, "trash": [None, plat], "sold": []} for s in ("hek", "sobek")}}).encode())
    with open(core.RIVEN_DAY_FILE, "wb") as f:
        f.write(file(day - 1, 1500))
    there = [file(day, 30)]
    monkeypatch.setattr(core, "RIVEN_URL", "https://example.test/r.json")
    monkeypatch.setattr(core, "http_bytes", lambda url, timeout=30: loads.append(url) or there[0])
    monkeypatch.setattr(core, "get", lambda *a: {"data": []})
    monkeypatch.setattr(core, "get_v1", lambda *a, **k: 1 / 0)                                    # never one by one
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    monkeypatch.setattr(core, "riven_rolled_saved", lambda: (20815, {"hek": [(20815, 60, 100, 90, 900, 22)]}))
    monkeypatch.setattr(app, "_get_riven_kinds", lambda *a, **k: None)
    monkeypatch.setattr(app.what_to_roll.worker, "work", lambda *a: None)
    app._riven_kinds = {"Hek": "Shotgun"}
    app.go("What to roll")
    low = lambda: app.what_to_roll.tree.set("hek", "low")
    assert low() == "1,500p" and not loads                                                         # opening the window waits for nothing
    app.ask_rivens()
    until(app, lambda: not app._rivens_asking)
    assert [u for u in loads if "rolled" not in u] == ["https://example.test/r.json"] and low() == "30p" and core.load_riven_lows()["Hek"]["low"] == 30 and app._riven_day == day
    app.ask_rivens()
    assert not app._rivens_asking                                                                 # not again for a while
    app._rivens_asked = 0
    monkeypatch.setattr(app, "_busy", lambda: True)
    app.ask_rivens()
    assert not app._rivens_asking and app._rivens_asked == 0                                      # Check prices is at it
    monkeypatch.setattr(app, "_busy", lambda: False)
    monkeypatch.setattr(core, "fetch_riven_lows", lambda *a, **k: 1 / 0)
    app.ask_rivens()
    until(app, lambda: not app._rivens_asking)
    assert low() == "30p"


def test_everything_quick_updates_by_itself(gui, monkeypatch, data_dir):
    """d, Dec 29: "update everything that it can do quickly when it opens (if there's new stuff)"."""
    app = gui.App()
    done, cat = [], [{"slug": "a_mod", "id": "1", "tags": ["mod"]}, *({"slug": f"new_{n}", "id": f"n{n}", "tags": ["mod"]} for n in range(50))]
    app._data = {"catalogue": cat}
    monkeypatch.setattr(app, "_game_data", lambda *a: (cat, {}, {}))
    monkeypatch.setattr(app, "_auto_sync", lambda: done.append("trades"))
    monkeypatch.setattr(app, "_get_my_listings", lambda *a: done.append("listings"))
    monkeypatch.setattr(app, "_get_my_rivens", lambda *a: done.append("rivens"))
    monkeypatch.setattr(app, "_tab_changed", lambda *a: done.append("page"))
    monkeypatch.setattr(core, "save_projections", lambda *a: 0)
    monkeypatch.setattr(core, "fetch_prices", lambda items, *a, **k: done.append([i["slug"] for i in items]))
    monkeypatch.setattr(core, "DELAY", 1)
    monkeypatch.setattr(core, "daily_has", lambda items, *a: [i for i in items if i["id"] == "1"])
    at = [core.steady_rollover() + gui.OLD_AFTER + 60]
    monkeypatch.setattr(gui.time, "time", lambda: at[0])
    there = [core.daily_wanted(at[0])]
    monkeypatch.setattr(core, "daily_newest", lambda *a: done.append("looked") or there[0])
    core.save_settings(wfm_user="Tenno")

    def look():
        done.clear()
        app.auto_update()
        until(app, lambda: not app._auto_asking and not app._busy())
        run_queue(app)
        for t in threading.enumerate():
            if t.name == "listings":
                t.join(5)
        run_queue(app)
        return list(done)
    assert not done                                                                               # opening the window waits for nothing
    app.cfg["prices_got"] = {"platform": "pc", "day": there[0] - 1, "ts": at[0] - 60}
    app.v_status.set(core.DAILY_GETTING)
    assert look() == ["trades", "looked", "listings", "rivens", "looked", ["a_mod"], "page"]      # only what the day's file has: the rest would take long
    assert app.v_status.get().startswith("Updated 1 prices") and app.cfg["prices_got"]["day"] == there[0]
    assert look() == []                                                                           # you have the newest
    at[0] += core.DAY
    assert look() == ["looked"]                                                                   # nothing newer yet: no check, the line says so
    assert app._old_prices()[0][0] == "prices" and app._prices_old()
    assert look() == []                                                                           # not again right away
    there[0] += 1
    at[0] += gui.PRICES_AGAIN
    assert look()[0] == "looked" and ["a_mod"] in done and app._old_prices() is None
    # opened again
    app._auto_at = None
    app.v_status.set("")
    assert look() == ["trades", "listings", "rivens"]                                             # no new prices: still what can change any time
    app._auto_at = None
    at[0] += core.DAY - gui.OLD_AFTER
    app.v_status.set(core.DAILY_GETTING)
    assert "looked" in look() and app.v_status.get() == "" and not app._prices_old()              # GitHub needs some hours: Check prices stays gray
    app._auto_at, there[0] = None, None
    assert ["a_mod"] not in look()
    # something else is running
    app._auto_at, there[0] = 0, core.daily_wanted(at[0])
    at[0] += gui.PRICES_AGAIN
    monkeypatch.setattr(app, "_busy", lambda: True)
    app.auto_update()
    assert app._auto_at == 0 and not app._auto_asking
    app._auto_day("pc", there[0], False)
    assert app._auto_at == 0
    monkeypatch.setattr(app, "_busy", lambda: False)
    app.cfg["platform"] = "xbox"                                                                  # one by one there: only when you press it
    monkeypatch.setattr(core, "daily_newest", lambda *a: 1 / 0)
    app.auto_update()
    assert not app._auto_asking


def test_a_line_says_when_prices_are_out_of_date(gui, monkeypatch, data_dir):
    """d, Dec 29: "also notification if prices are out of date"."""
    app = gui.App()
    app.go("Stats")
    line = app.old_bar
    line.pack_forget = lambda: line.__dict__.pop("_pack", None)
    up = lambda: (app._color_check(), "_pack" in line.__dict__)[1]
    out = core.steady_rollover()
    at = [out + gui.OLD_AFTER + 60]
    monkeypatch.setattr(gui.time, "time", lambda: at[0])
    want = core.daily_wanted(at[0])
    app._auto_at = at[0]
    assert not up()                                                                               # never checked: the pages say so
    app.cfg["prices_got"] = {"platform": "pc", "day": want, "ts": at[0]}
    assert not up()
    app.cfg["prices_got"] = {"platform": "pc", "day": want - 1, "ts": at[0] - core.DAY}
    app._auto_at = None
    assert not up()                                                                               # just opened: they may come in by themselves
    app._auto_at = at[0]
    assert up() and app.lbl_old.cget("text") == f"Your prices are from {app._day_name((want - 0.5) * core.DAY)}, couldn't get newer ones yet"
    at[0] = out + 3600
    assert app._prices_old() and not up()                                                         # GitHub needs some hours
    at[0] = out + gui.OLD_AFTER + 60
    app._answer_old(False)
    assert not up()
    at[0] += core.DAY
    assert up()                                                                                   # Later was for the day before
    ran = []
    monkeypatch.setattr(app, "_check_all", lambda *a: ran.append(a))
    app._answer_old(True)
    app.worker.join(5)
    assert ran == [()]                                                                            # Stats has no Check prices of its own
    app.q.put(("prices_got", "pc", want, False))
    app.q.put(("idle",))
    run_queue(app)
    at[0] += gui.PRICES_AGAIN
    assert app._prices_old() and not up()                                                         # you just tried: that's enough for today
    at[0] += core.DAY
    assert up()
    app.go("Sets")
    app.b_search.winfo_manager = lambda: "pack"
    monkeypatch.setattr(app, "start", lambda: ran.append("start"))
    app._answer_old(True)
    assert ran[-1] == "start"                                                                     # what the button on the page does
    app.cfg["prices_got"] = {"platform": "pc", "day": None, "ts": at[0] - 2 * core.DAY}
    assert up() and app.lbl_old.cget("text").startswith("You last checked prices on ")
    # rivens: only when they're days behind, and there's nothing to press
    app.cfg["prices_got"] = {"platform": "pc", "day": core.daily_wanted(at[0]), "ts": at[0]}
    app._riven_day = int(at[0] // core.DAY) - 2
    assert not up()
    app._riven_day -= 1
    assert up() and app.lbl_old.cget("text").startswith("Riven prices are from ") and app.b_old_later.cget("text") == "OK"
    app._answer_old(False)
    assert not up()


def test_check_prices_is_blue_when_prices_are_old(gui, monkeypatch, data_dir):
    app = gui.App()
    app.go("Sets")
    style = lambda: (app._color_check(), app.b_search.cget("style"))[1]
    at = [core.steady_rollover() + 3600]
    monkeypatch.setattr(gui.time, "time", lambda: at[0])
    assert style() == "Accent.TButton"                                      # never checked
    app.q.put(("prices_got", "pc", core.daily_wanted(at[0]), False))
    run_queue(app)
    assert app.b_search.cget("style") == "Calm.TButton" and core.load_settings()["gui"]["prices_got"]["platform"] == "pc"
    assert "newest" in app._check_tip()
    at[0] += core.DAY                                                       # the next day's are out
    assert style() == "Accent.TButton"
    app.q.put(("prices_got", "pc", core.daily_wanted(at[0]) - 1, False))           # GitHub doesn't have them yet
    run_queue(app)
    assert style() == "Calm.TButton"
    at[0] += gui.PRICES_AGAIN
    assert style() == "Accent.TButton"
    app.q.put(("prices_got", "pc", core.daily_wanted(at[0]), False))
    run_queue(app)
    app.go("Listings")                                                      # the sellers there are from right now
    assert app.b_search.cget("style") == "Accent.TButton"
    app.listings.when = at[0] - 60
    assert style() == "Calm.TButton"
    app.go("Trade Chat")
    app.v_chat_kind.set(core.RIVEN_KIND)
    app._update_head()
    assert app.b_search.cget("text") == "Load my rivens" and app.b_search.cget("style") == "Accent.TButton"
    app.go("Sets")
    app.cfg["platform"] = "xbox"
    assert style() == "Accent.TButton"
    app.q.put(("prices_got", "xbox", None, False))                                 # checked one by one
    run_queue(app)
    assert style() == "Calm.TButton"


def test_lists_show_saved_prices_without_a_check(gui, web, monkeypatch):
    monkeypatch.setattr(gui.App, "_fetch_history", lambda self, slug: None)    # (the card's graph: one request a part)
    core.save_cache("pc", {"ash_prime_systems_blueprint": {"steady": 50, "n_steady": 9, "ts_steady": time.time()},
                           "akstiletto_prime_barrel": {"steady": 42, "n_steady": 9, "ts_steady": time.time()},
                           "soma_prime_barrel": {"steady": 5, "n_steady": 9, "ts_steady": time.time()}})
    core.save_inventory_text("Lith G1 x3\n")
    app = gui.App()
    app._preload()
    run_queue(app)
    app.v_threshold.set(40)
    app._threshold_changed()
    assert app.mine.order == ["Lith G1"]
    open_page(app, "Prime Parts", mine=False)
    assert app.parts.order == ["ash_prime_systems_blueprint", "akstiletto_prime_barrel"]
    app.v_threshold.set(45)                                                 # the minimum counts straight away
    app._threshold_changed()
    assert app.parts.order == ["ash_prime_systems_blueprint"]
    app.v_filter.set("soma")
    assert app.parts.order == ["soma_prime_barrel"]                         # under it: found by searching, grey
    open_page(app, "Relics", mine=False)
    app.v_lookup.set("")
    assert app.lookup.order[0] == "Axi A1" and {"Axi A1", "Lith G1"} <= set(app.lookup.order)   # every relic, best first
    assert app.lookup.rows["Lith G1"]["own"] == 3 and app.lookup.rows["Axi A1"]["price"] == "50"
    app.v_lookup.set("a1")
    assert app.lookup.order == ["Axi A1"]                                   # while you type, before anything's checked
    assert web.price_calls() == []


def test_check_prices_on_all_relics(gui, web):
    core.save_inventory_text("Lith G1 x3\n")
    app = gui.App()
    open_page(app, "Relics", mine=False)
    app.start()                                                             # nothing typed: every relic there is
    run(app)
    assert {"Axi A1", "Lith G1"} <= set(app.lookup.order) and app.lookup.rows["Axi A1"]["price"] == "50"
    assert app.v_status.get() == "Updated 6 prices." and app.b_search.cget("state") == "normal"
    assert sorted(web.price_calls()) == sorted(set(web.price_calls())) and len(web.price_calls()) == 6   # each thing once
    app.start()                                                             # d, Dec 23: not again when it's still the same data
    run(app)
    assert app.v_status.get() == "Prices are up to date." and len(web.price_calls()) == 6


def test_a_new_minimum_counts_while_a_check_runs(gui, web, monkeypatch):
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(40)
    app.start()
    run(app)
    assert len(app.parts.order) == 3 and "soma_prime_barrel" not in app.parts.order
    monkeypatch.setattr(app, "_busy", lambda: True)
    for kind in (None, "parts"):                                   # checking another page's prices, or this one's
        app._worker_kind = kind
        app.v_threshold.set(55)
        app._threshold_changed()
        assert app.cfg["threshold"] == 55 and app.parts.order == ["orphan_prime_stock"]
        app.v_threshold.set(1)
        app._threshold_changed()
        assert "soma_prime_barrel" in app.parts.order
    old = app.rows + app.rows_below                                # rows the check made with the minimum it began with
    app.v_threshold.set(55)
    app._threshold_changed()
    app.q.put(("parts_preview", old, []))
    run_queue(app)
    assert app.parts.order == ["orphan_prime_stock"]
    app._sort(app.parts, "name", False)                            # sorting works too
    app.q.put(("done", old, []))
    run_queue(app)
    assert app.parts.order == ["orphan_prime_stock"] and "at least 55 plat" in app.v_status.get()


def test_a_new_minimum_counts_for_relics_being_checked(gui, web):
    core.save_inventory_text("Lith G1 x3\nAxi A1 x2\n")
    app = gui.App()
    open_page(app, "Relics", mine=True)
    app.v_threshold.set(1)
    app.start()
    app.worker.join(timeout=10)
    app.v_threshold.set(45)                                        # changed before its last rows came in
    app._threshold_changed()
    run_queue(app)
    assert [r["relic"] for r in app.mine_rows if r["qualifies"]] == ["Axi A1"]
    assert app.mine.order == ["Axi A1"] and "1 of your 2 different relics" in app.v_status.get()


def test_worth_under(gui, web):
    core.save_inventory_text("Lith G1 x3\nAxi A1 x2\n")
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(45)
    app.start()
    run(app)
    assert set(app.parts.order) == {"orphan_prime_stock", "ash_prime_systems_blueprint"}
    app.v_parts_under.set("55")                                    # from 45 to 55
    assert app.parts.order == ["ash_prime_systems_blueprint"]
    app.v_parts_under.set("45")                                    # not over the minimum: everything under 45, not grey
    assert "akstiletto_prime_barrel" in app.parts.order and "soma_prime_barrel" in app.parts.order
    assert "ash_prime_systems_blueprint" not in app.parts.order
    assert plain(app.parts.row_tags["soma_prime_barrel"]) == () and "grey" not in app.lbl_count.cget("text")
    app.set_scope(True)                                            # stays when you switch to Mine and back
    assert app.v_inv_under.get() == "45"
    app.v_inv_under.set("")
    app.set_scope(False)
    assert app.v_parts_under.get() == "" and "soma_prime_barrel" not in app.parts.order
    open_page(app, "Relics", mine=True)
    app._threshold_changed()
    assert app.mine.order == ["Axi A1"]
    app.v_mine_under.set("45")
    assert app.mine.order == ["Lith G1"]
    assert gui.worth_range(25, 10) == (None, 10) and gui.worth_range(25, 50) == (25, 50)
    assert gui.worth_range(None, 10) == (None, 10) and gui.worth_range(25, None) == (25, None)


def answer(app, pick):
    """Run the check that's going, and answer its 'this takes a while' window. Returns that window's question."""
    end = time.time() + 10
    asked = None
    while app.worker.is_alive() and time.time() < end:
        run_queue(app)
        if app.long_dlg is not None:
            asked = app.long_dlg.ask
            if pick == "stop":
                app.stop()
            else:
                app.long_dlg.pick(pick)
        app.worker.join(timeout=0.02)
    assert not app.worker.is_alive()
    run_queue(app)
    assert app.long_dlg is None and app.b_search.cget("state") == "normal"
    return asked


def test_a_long_check_asks_first(gui, web, monkeypatch):
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    monkeypatch.setattr(core, "LONG_CHECK", -1)
    app.start()
    asked = answer(app, None)                                      # Not now
    assert asked["choices"] == ["Check 4 prices"] and not web.price_calls()
    assert app.v_status.get().startswith("Didn't check")
    app.start()
    answer(app, "stop")
    assert not web.price_calls()
    app.start()
    answer(app, 0)
    assert len(web.price_calls()) == 4                             # no daily file, and all of them would take long: this page's
    assert app.v_status.get().startswith("Only checking this page for now, all 6 prices would take") and "Found" in app.v_status.get()
    app.start()                                                    # all fresh: nothing to ask about
    assert answer(app, 0) is None


def test_typing_never_opens_the_long_check_window(gui, web, monkeypatch):
    app = gui.App()
    app._preload()
    run_queue(app)
    open_page(app, "Relics", mine=False)
    monkeypatch.setattr(core, "LONG_CHECK", -1)
    app.v_lookup.set("a1")
    app._lookup_auto()
    assert answer(app, 0) is None and not web.price_calls()
    assert "Press Check prices for today's" in app.v_status.get() and app.lookup.order
    app._lookup_now()                                              # Enter: that's asking for it
    assert answer(app, 0) and web.price_calls()


def test_seller_counts_come_by_themselves(gui, web, monkeypatch):
    app = gui.App()
    app._preload()
    run_queue(app)
    core.save_cache("pc", {"akstiletto_prime_barrel": {"steady": 42, "n_steady": 90, "ts_steady": core.time.time(), "fmt_steady": core.STEADY_FORMAT}})
    monkeypatch.setattr(core, "LONG_CHECK", -1)                    # anything that asks would ask now
    monkeypatch.setattr(app, "_ask_first", lambda *a: pytest.fail("it asked"))
    counted = lambda: [u.split("/")[-1] for u in web.calls if u.endswith("_relic") and "/orders/" in u]
    sellers = lambda: {app.chat_items.rows[i]["name"]: app.chat_items.rows[i]["sellers"] for i in app.chat_items.order}
    app.v_chat_kind.set(core.CHAT_KINDS[0])
    app.v_chat_min.set(40)
    app.v_chat_order.set("Name (A-Z)")
    run_queue(app)
    assert not counted()                                           # not on that page
    open_page(app, "Trade Chat")
    run_queue(app)
    assert not counted() and sellers() == {"Axi A1 Relic": "?", "Lith G1 Relic": "?"}         # nothing here goes by them
    app.v_chat_popular.set(True)
    run_queue(app)
    assert sorted(counted()) == ["axi_a1_relic", "lith_g1_relic"] and sellers() == {"Lith G1 Relic": 25}
    app._fill_chat()
    run_queue(app)
    assert len(counted()) == 2

    # the file from GitHub: no counting at all
    made = int(core.steady_rollover()) + 60
    monkeypatch.setattr(core, "SELLERS_URL", "https://example.com/seller-counts.json")
    monkeypatch.setattr(core, "http_bytes", lambda *a, **k: json.dumps({"made": made, "sellers": {"axi_a1_relic": 90, "lith_g1_relic": 70}}).encode())
    core._update_json(core.POPULARITY_FILE, lambda d: [e.update(ts=made - 9 * core.DAY) for e in d["pc"].values()])
    app._counted.clear()
    app._fill_chat()
    run_queue(app)
    assert len(counted()) == 2 and sellers() == {"Axi A1 Relic": 90}
    app._on_close()
    assert app._count_stop.is_set()


def test_every_long_check_asks_once(gui, web, monkeypatch):
    app = gui.App()
    app._preload()
    run_queue(app)
    monkeypatch.setattr(core, "LONG_CHECK", -1)
    open_page(app, "Trade Chat")
    app.v_chat_kind.set(core.CHAT_KINDS[0])
    app.v_chat_min.set(1)
    asks, real = [], app._ask_first
    monkeypatch.setattr(app, "_ask_first", lambda *a: (asks.append(a), real(*a))[1])
    app.start()
    answer(app, 0)                                                 # (sellers are counted by themselves, it never asks about those)
    assert len(asks) == 1 and "Checked prices for this list" in app.v_status.get()


def test_mods_are_all_checked_when_they_come_from_the_file(gui, monkeypatch):
    app = gui.App()
    items = [{"slug": f"mod_{i}"} for i in range(10)]
    monkeypatch.setattr(core, "DELAY", 1)
    monkeypatch.setattr(core, "LONG_CHECK", 5)
    monkeypatch.setattr(core, "live_checks", lambda items, platform, stop=None: 2)
    monkeypatch.setattr(app, "_ask_first", lambda *a: pytest.fail("asked"))
    assert app._pick_prices(items, {}) == (items, "")


def test_riven_prices_do_not_hold_up_other_checks(gui, monkeypatch):
    app = gui.App()
    app._preload()
    run_queue(app)
    app.cfg["aleca_dat"] = True
    monkeypatch.setattr(core, "rivens_you_have", lambda: [])
    go, on, asks = threading.Event(), threading.Event(), []

    def lows(rivens, platform, me="", progress=None, stop=None, status=None, ask=None, live=False):
        ask(74)
        progress(12, 74)
        on.set()
        while not go.wait(0.01):
            if stop.is_set():
                raise core.Stopped
        return 74
    monkeypatch.setattr(core, "fetch_riven_lows", lows)
    monkeypatch.setattr(app, "_ask_first", lambda *a: asks.append(a))
    open_page(app, "Rivens")
    app.start()
    run(app)                                                       # every page's prices first, then the lookups
    assert on.wait(5)
    app._poll()
    assert asks[0][0] == "This takes about 7 min" and asks[0][3] is app.riven_stop
    assert app.v_status.get() == "Rivens: checking 12 of 74  (about 6 min left)"
    first = app.riven_worker
    app.start()                                                    # pressed again: the same one goes on
    assert app.riven_worker is first and not app._busy() and app.b_stop.cget("state") == "normal"
    open_page(app, "Prime Parts", mine=False)
    app.start()                                                    # another page: checked meanwhile
    app.worker.join(5)
    app._poll()
    assert "Found" in app.v_status.get() and app._rivens_busy()
    assert app.b_stop.cget("state") == "normal"                    # still something to stop
    app.stop()
    first.join(5)
    app._poll()
    assert app.v_status.get().endswith("Rivens: stopped. The prices it got so far are saved.") and app.b_stop.cget("state") == "disabled"


def test_riven_prices_from_the_file_and_looked_up_now(gui, monkeypatch, data_dir):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(),
                       core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    open_page(app, "Rivens")
    monkeypatch.setattr(core, "get", lambda *a: {"data": []})
    day = int(time.time() // core.DAY) - 1
    past = lambda asks, trash, sold: {"asks": asks, "trash": trash, "sold": sold}
    raw = gzip.compress(json.dumps({"format": 2, "day": day, "days": [day - 2, day - 1, day], "weeks": [day - 40, day - 5], "weapons": {
        "hek": past([5, 9, 10], [7, 8, 9], [20, 12]), "sobek": past([20, 30], [None, None, 20], [None, None])}}).encode())
    monkeypatch.setattr(core, "http_bytes", lambda url, timeout=30: raw)
    monkeypatch.setattr(core, "RIVEN_URL", "https://example.test/r.json")
    monkeypatch.setattr(core, "RIVEN_LOWS_DELAY", 0)
    asked = []
    monkeypatch.setattr(core, "get_v1", lambda path, *a, **k: (asked.append(path), {"payload": {"auctions": [
        {"buyout_price": 4, "owner": {"status": "ingame", "ingame_name": "Someone"}}]}})[1])
    loaded = []
    core.save_settings(wfm_user="Tenno")
    monkeypatch.setattr(core, "fetch_my_rivens", lambda user, platform: loaded.append(user))

    def done():
        app.riven_worker.join(5)
        app._poll()
    monkeypatch.setattr(core, "fetch_prices", lambda *a, **k: None)
    app.start()
    run(app)
    done()
    t = app.inv_trees["Rivens"]
    lows = lambda: {t.set(i, "name").split()[0]: t.set(i, "low") for i in t.get_children("")}
    assert lows()["Hek"] == "9" and lows()["Sobek"] == "20" and set(loaded) == {"Tenno"}      # your own: always from your profile
    row = {t.set(i, "name").split()[0]: i for i in t.get_children("")}
    assert [t.set(row[w], "sold") for w in ("Hek", "Sobek")] == ["9p", ""]        # not rolled: the trash price. Rolled, and nothing known about what those go for: nothing
    graph = app.riven_graph                                                       # d, Dec 23: "yes build with history graph"
    texts = lambda: " | ".join(str(k.get("text")) for kind, _, k in graph.cv.items.values() if kind == "text")
    t.selection_set((row["Hek"],))
    app._show_riven_graph()
    assert graph.riven["weapon"] == "Hek" and "Hek trash price 9p" in texts() and "sold" not in texts()          # (one price: d, Jan 1)
    assert graph._plot[0] == {day - 40: 20, day - 5: 12, day - 2: 7, day - 1: 8, day: 9}
    graph._set_range(30)
    assert graph._plot[0] == {day - 5: 12, day - 2: 7, day - 1: 8, day: 9}
    graph._hover(types.SimpleNamespace(x=graph._plot[1](day), y=100))
    assert "   9p" in texts() and "trash price" not in texts()                 # (the mouse is on the last day)
    graph._hover(None)
    t.selection_set((row["Sobek"],))
    app._show_riven_graph()
    assert graph._plot is None and "No old prices for this weapon yet." in texts()
    t.selection_set((row["Hek"],))
    app._show_riven_graph()
    assert "Rivens: trash prices from " in app.v_status.get() and app.v_status.get().endswith("listings are up to date.")
    asked.clear()
    hek = next(r for r, _ in app._inv_rows.values() if r["weapon"] == "Hek")
    app._start_riven_prices([hek], live=True)
    done()
    assert len(asked) == 1 and lows()["Hek"] == "4" and lows()["Sobek"] == "20"
    assert app.v_status.get() == "Hek: trash price is 4p right now, the cheapest one is 4p."
    assert "Hek trash price 4p" in texts()                       # the graph's numbers follow
    raw = gzip.compress(json.dumps({"format": 2, "day": day, "days": list(range(day - 7, day + 1)), "weeks": [], "weapons": {"hek": past([9], [9] * 8, [])}}).encode())
    with open(core.RIVEN_DAY_FILE, "wb") as f:
        f.write(raw)
    monkeypatch.setattr(core, "get_v1", lambda path, *a, **k: {"payload": {"auctions": [{"buyout_price": 1500, "owner": {"status": "ingame", "ingame_name": "Someone"}}]}})
    app._start_riven_prices([hek], live=True)
    done()
    assert lows()["Hek"] == "9" and app.v_status.get() == "Hek: only one person is selling a trash one, for 1500p. It's usually 9p, so it stays at that."
    app.roll_pane.close()
    app._fill_inv()
    assert app.roll_pane.riven is None and not t.selection()                             # put away: it stays away


def test_check_prices_updates_every_page(gui, monkeypatch, data_dir):
    """d, Dec 23: "make it the "check prices" button, whenever it gets pressed it updates all prices", "it shouldn't reach out for
    an update when it's still the same data"."""
    app = gui.App()
    done, cat = [], [{"slug": "a_mod", "tags": ["mod"]}, {"slug": "lith_a1_relic", "tags": ["relic"]}, {"slug": "b_arcane"}]
    app._data = {"catalogue": cat}
    app._stats = {"trades": [{"ts": 1}]}
    monkeypatch.setattr(app, "_game_data", lambda *a: (cat, {}, {}))
    core.save_settings(wfm_user="Tenno")
    listings = lambda *a: (done.append("listings"), core._write_json(core.LISTINGS_FILE, {"user": "Tenno", "platform": "pc", "ts": time.time()}))
    monkeypatch.setattr(core, "fetch_my_listings", listings)

    def broken(*a):
        raise RuntimeError("503")
    monkeypatch.setattr(core, "fetch_my_rivens", broken)
    monkeypatch.setattr(core, "rivens_you_have", lambda: [{"weapon": "Hek", "pos": []}])
    monkeypatch.setattr(core, "riven_saved_day", lambda: (20000, {}))
    monkeypatch.setattr(core, "fetch_riven_lows", lambda rivens, *a, look=True, **k: done.append(("rivens", len(rivens), look)))
    monkeypatch.setattr(core, "live_checks", lambda items, *a: 0)
    now = time.time()
    monkeypatch.setattr(core, "daily_newest", lambda *a: core._daily_newest.update(day=int(now // core.DAY) - 1, ts=now) or int(now // core.DAY) - 1)

    def prices(items, platform, cache, *a, by, split, **k):
        done.append((sorted(i["slug"] for i in items), by, split))
        core.save_cache(platform, {i["slug"]: {"steady": 5, "ts_steady": now, "file_day": core._daily_newest["day"], "split": True,
                                               "fmt_steady": core.STEADY_FORMAT} for i in items})
    monkeypatch.setattr(core, "fetch_prices", prices)
    monkeypatch.setattr(app, "_get_trade_prices", lambda trades, ask=None: done.append(("trades", len(trades))))
    app.cfg["by"] = "steady"
    open_page(app, "Relic Runs")                                   # nothing pasted there: the prices anyway
    assert app.b_search.cget("text") == "Check prices"
    app.start()
    run(app)
    assert done == ["listings", ("rivens", 1, False), (["a_mod", "b_arcane"], "steady", True), ("trades", 1)]
    assert app.v_status.get().startswith("Updated 2 prices (sales up to ") and not app._busy()
    assert app.v_status.get().endswith("). Not updated: your riven listings.")
    done.clear()
    app.start()                                                    # pressed again: nothing is newer
    run(app)
    assert done == [("rivens", 1, False), ("trades", 1)] and app.v_status.get().startswith("Prices are up to date (sales up to ")
    core._write_json(core.LISTINGS_FILE, {"user": "Tenno", "platform": "pc", "ts": time.time() - 90})
    core._daily_newest["day"] += 1                                  # your listings can change any time; the next day's file is there
    monkeypatch.setattr(core, "daily_newest", lambda *a: core._daily_newest["day"])
    done.clear()
    app.start()
    run(app)
    assert done[0] == "listings" and (["a_mod", "b_arcane"], "steady", True) in done
    done.clear()
    core.save_cache("pc", {})
    monkeypatch.setattr(core, "DELAY", 1)
    monkeypatch.setattr(core, "live_checks", lambda items, *a: 9999)                 # no file today: never all of them one by one
    app.start()
    run(app)
    assert app.v_status.get().startswith("Only checking this page for now, all 2 prices would take") and len(done) == 1


def test_mods_check_what_is_worth_it_first(gui, monkeypatch):
    app = gui.App()
    now, day = time.time(), 86400
    items = [{"slug": f"mod_{i}"} for i in range(10)]
    old = lambda price, days: {"steady": price, "ts_steady": now - days * day}
    cache = {f"mod_{i}": old(30 if i < 3 else 2, 2) for i in range(9)}        # 3 worth it, 6 cheap, 1 never checked
    app.cfg["threshold"] = 20
    asks = []
    monkeypatch.setattr(app, "_ask_first", lambda title, text, choices: (asks.append((title, text, choices)), pick[0])[1])
    pick = [0]
    monkeypatch.setattr(core, "DELAY", 1)
    monkeypatch.setattr(core, "LONG_CHECK", 10)
    assert app._pick_prices(items, cache) == (items, "") and not asks         # quick: all of them
    monkeypatch.setattr(core, "LONG_CHECK", 5)
    first, left = app._pick_prices(items, cache)
    assert [i["slug"] for i in first] == ["mod_0", "mod_1", "mod_2", "mod_9"] and not asks
    assert "6 under 20p kept their saved price" in left
    rest = [i for i in items if i not in first]
    assert app._pick_prices(rest, cache) == (rest, "") and len(asks) == 1     # pressed again: the others, asked first
    assert asks[0][2] == ["Check all 6 (about 6 s)"] and "2 d ago" in asks[0][1]
    cache["mod_5"] = old(2, 9)                                                # over a week old: which ones?
    assert app._pick_prices(items, cache)[0] == first and "9 d ago" in asks[1][1]
    assert asks[1][2] == ["Check 4 (about 4 s)", "Check all 10 (about 10 s)"]
    pick[0] = 1
    assert app._pick_prices(items, cache) == (items, "")
    cache["mod_5"] = old(2, 2)
    monkeypatch.setattr(core, "LONG_CHECK", 3)                                # what's worth it takes long too
    app._pick_prices(items, cache)
    assert len(asks) == 4 and asks[3][2][0].startswith("Check 4 ")


def test_sync_without_a_token_uses_the_saved_inventory(gui, monkeypatch):
    got = {"totals": {"Axi A1": 4}, "detail": [("Axi A1", "Intact", 4)], "parts": {}, "mtime": time.time(), "synced": time.time()}
    monkeypatch.setattr(core, "import_aleca_dat", lambda *a, **k: got)
    monkeypatch.setattr(core, "fetch_aleca_relics", lambda *a, **k: pytest.fail("no token: nothing to ask"))
    app = gui.App()
    app._aleca_now()                                                        # neither set up: says how, no sync
    assert gui.messagebox.shown and app.worker is None
    app.cfg["aleca_dat"] = True
    app._aleca_now()
    run(app)
    assert app.mine.rows["Axi A1"]["qty"] == 4 and app.lbl_inv.cget("text").startswith("Synced")
    app.cfg["aleca_auto"] = True                                            # and before a price check
    got["totals"], got["detail"] = {"Axi A1": 5}, [("Axi A1", "Intact", 5)]
    shown_before = len(gui.messagebox.shown)
    app.go("Relics")
    app.start()
    run(app)
    assert app.mine.rows["Axi A1"]["qty"] == 5 and len(gui.messagebox.shown) == shown_before


def test_a_trade_is_counted_at_once_while_buyers_is_on(gui, monkeypatch):
    barrel = "/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel"
    app, tw, look, places = buyers_window(gui, monkeypatch, [A, B])
    have = lambda: [tw.buy_tree.rows[i]["have"] for i in tw.buy_tree.get_children()]
    assert places() == ["Ann", "Bob"] and have() == [3, 3]
    timers = []
    monkeypatch.setattr(app, "after", lambda ms, fn=None, *a: timers.append(ms))
    app._schedule_stats_sync()
    app._sync_failed = True
    app._schedule_stats_sync()                                               # offline: back to every 15 minutes
    assert timers == [gui.TRADE_SYNC_SECS * 1000, 15 * 60_000]

    def trade(n):
        stats = {"points": [], "own_points": [], "last_update": None, "trades": app._stats["trades"] + [
            {"ts": time.time(), "user": "x", "plat_in": 40, "plat_out": 0, "gave": [(barrel, n)], "got": [], "gave_ranks": [None],
             "got_ranks": []}]}
        core._write_json(core.STATS_FILE, stats)
        app.q.put(("stats", stats))
        run_queue(app)
    trade(1)
    look([B])                                                                # Ann's message isn't on screen any more
    assert places() == ["Ann", "Bob"] and have() == [2, 2]
    trade(2)
    look([B])
    assert not any(places()) and not tw._still_have({"kind": "item", "slug": "akstiletto_prime_barrel", "key": ""})
    app.stop_trade_watch()


def test_export_saves_what_the_page_lists(gui, monkeypatch, tmp_path):
    names, out = [], tmp_path / "out.csv"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **k: (names.append(k["initialfile"]), str(out))[1])
    core.save_inventory_text("Lith G1 x3\nAxi A1 x2\n")
    core.save_cache("pc", {"ash_prime_systems_blueprint": {"steady": 50, "n_steady": 9, "ts_steady": time.time()}})
    app = gui.App()
    app._preload()
    run_queue(app)
    read = lambda: list(csv.reader(out.open(encoding="utf-8")))
    app.export()
    assert names[-1] == "my_relics.csv" and {r[0] for r in read()[1:]} == {"Lith G1", "Axi A1"}
    app.set_scope(False)
    app.v_lookup.set("a1")
    app.export()
    assert names[-1] == "relics.csv" and [r[0] for r in read()[1:]] == ["Axi A1"]
    open_page(app, "Prime Parts", mine=False)
    app.export()
    assert names[-1] == "prime_parts.csv" and len(read()) > 1
    app.go("Trade Chat")
    app.v_chat_min.set(40)
    app.export()
    assert names[-1] == "trade_chat.csv" and read()[1][0] == "Axi A1 Relic"
    app.go("Relic Runs")
    app.set_runs_view("paste")
    app.runs_text.insert("1.0", "Mira hosts: Axi A1 4b4 Radiant 3/4\n")
    app._runs_changed()
    app.export()
    assert names[-1] == "relic_runs.csv" and "Axi A1" in read()[1]
    app._stats["points"] = [{"ts": 1000, "plat": 5}, {"ts": 90000, "plat": 9}]
    app.go("Stats")
    app.export()
    assert names[-1] == "stats.csv" and read()[0][:2] == ["When", "Platinum"] and [r[1] for r in read()[1:]] == ["5", "9"]
    n = len(names)
    app.go("Rivens")                                                        # empty: says so instead of an empty file
    app.export()
    assert len(names) == n and "Nothing to export" in gui.messagebox.shown[-1][1]


def test_window_opens_as_you_left_it(gui, monkeypatch):
    app = gui.App()
    sizes = []
    for name, val in (("winfo_screenwidth", 1920), ("winfo_screenheight", 1080), ("winfo_width", 1300),
                      ("winfo_height", 800), ("state", "normal")):
        monkeypatch.setattr(app, name, lambda *a, v=val: v, raising=False)
    monkeypatch.setattr(app, "geometry", sizes.append, raising=False)
    app._open_size()
    assert sizes[-1] == "1440x860"                                          # first time: what suits the screen
    app._remember_size()
    app._open_size()
    assert sizes[-1] == "1300x800" and not app.cfg["window"]["max"]
    monkeypatch.setattr(app, "state", lambda *a: "zoomed", raising=False)
    monkeypatch.setattr(app, "winfo_width", lambda: 1920, raising=False)
    app._remember_size()                                                    # maximized: the size behind it is kept
    assert app.cfg["window"] == {"w": 1300, "h": 800, "max": True}
    app.cfg["window"] = {"w": 3000, "h": 1500, "max": False}                # from a bigger screen
    app._open_size()
    assert sizes[-1] == "1440x860"


def test_narrow_window_leaves_out_the_least_needed_columns(gui, monkeypatch):
    app = gui.App()
    t = app.parts
    monkeypatch.setattr(t, "column", lambda c, o=None, **k: t.columns.setdefault(c, {}).get(o) if o
                        else t.columns.setdefault(c, {}).update(k))
    room = [1200]
    monkeypatch.setattr(t, "winfo_width", lambda: room[0], raising=False)
    app._fit(t)
    everything = [c[0] for c in gui.PART_COLS]
    assert list(app._shown_cols(t)) == everything
    wide = t.columns["name"]["width"]
    room[0] = 560
    app._fit(t)
    left = list(app._shown_cols(t))
    assert {"name", "steady"} <= set(left) and len(left) < len(everything)
    assert left == [c for c in everything if c in left]                     # in the same order
    assert sum(t.columns[c]["width"] for c in left) <= room[0] and t.columns["name"]["width"] < wide
    room[0] = 1200
    app._fit(t)
    assert list(app._shown_cols(t)) == everything                           # wider again: all back


def test_filter_bar_goes_on_to_a_second_line(gui, monkeypatch):
    bar = gui.FilterBar(gui.App(), "help")
    spots = {}

    def box(name, w):
        b = bar.box()
        for attr, val in (("winfo_reqwidth", w), ("winfo_reqheight", 24)):
            monkeypatch.setattr(b, attr, lambda v=val: v, raising=False)
        monkeypatch.setattr(b, "place", lambda x, y: spots.__setitem__(name, (x, y)), raising=False)
        monkeypatch.setattr(b, "place_forget", lambda: spots.pop(name, None), raising=False)
        return b
    a, _b, c = box("a", 200), box("b", 200), box("c", 200)
    monkeypatch.setattr(bar, "winfo_width", lambda: 900, raising=False)
    bar.flow()
    assert len({y for _x, y in spots.values()}) == 1 and spots["a"][0] < spots["b"][0] < spots["c"][0]
    one = bar.cget("height")
    monkeypatch.setattr(bar, "winfo_width", lambda: 450, raising=False)
    bar.flow()
    assert spots["c"][0] == 0 and spots["c"][1] > spots["b"][1] == spots["a"][1] and bar.cget("height") > one
    bar.show([a, c])
    assert "b" not in spots and spots["c"][1] == spots["a"][1] and bar.cget("height") == one


def test_settings_that_cant_be_read_stay(gui, monkeypatch, in_use):
    clock = itertools.count(0, 0.3)
    core.save_settings(aleca_token="made-up", wfm_user="tenno.", gui={"threshold": 33})
    monkeypatch.setattr(core.time, "perf_counter", lambda: next(clock))
    in_use(core.SETTINGS_FILE)                                       # the whole time Reliquary starts
    app = gui.App()
    dlg = gui.SettingsDialog(app)
    assert app.cfg["threshold"] == gui.DEFAULTS["threshold"] and dlg.v_token.get() == ""
    in_use(core.SETTINGS_FILE, 0)
    dlg.save()
    app.save_cfg()
    saved = core.load_settings()
    assert (saved["aleca_token"], saved["wfm_user"], saved["gui"]) == ("made-up", "tenno.", {"threshold": 33})
    # Settings opened at a bad moment: the empty boxes don't replace what's saved, a name you type does
    app = gui.App()
    in_use(core.SETTINGS_FILE)
    dlg = gui.SettingsDialog(app)
    in_use(core.SETTINGS_FILE, 0)
    dlg.v_wfm_user.set("other")
    dlg.save()
    saved = core.load_settings()
    assert (saved["aleca_token"], saved["wfm_user"], saved["gui"]["threshold"]) == ("made-up", "other", 33)
    dlg = gui.SettingsDialog(app)
    dlg.v_token.set("")                                              # taking it out yourself still works
    dlg.save()
    assert core.load_settings()["aleca_token"] == ""


def test_settings_apply_to_the_page_behind_them(gui, monkeypatch):
    app = gui.App()
    app.go("Mods")
    assert "Turn it on in Settings" in app.inv_trees["Mods"]._empty.cget("text")
    loaded = []
    monkeypatch.setattr(app, "preload_in_background", lambda: loaded.append(app.cfg["platform"]))
    monkeypatch.setattr(app, "check_aleca_dat", lambda force=False: None)
    d = gui.SettingsDialog(app)
    d.v_dat.set(True)
    d.v_wfm_user.set(" tenno. ")
    d.save()
    assert "Turn it on" not in app.inv_trees["Mods"]._empty.cget("text")
    assert core.load_settings()["wfm_user"] == "tenno."
    loaded.clear()
    d = gui.SettingsDialog(app)
    d.v_platform.set("Switch")                                              # another market: its own items and prices
    d.save()
    assert "switch" in loaded and app.lbl_platform.cget("text") == "Market: Switch"


def test_riven_picture_dialog(gui, monkeypatch, data_dir, tmp_path):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(),
                       core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    drawn, copied = [], []

    def draw(cards, words, path, preview, wide):
        said = [x.split("\t")[8] for x in words.split("\n") if x.startswith("text")]
        title = said[0]
        drawn.append(([w for w in ("Sobek", "Gram", "Hek") if any(x.startswith(w) for x in said)], title, any(x.endswith("0p") for x in said)))
        assert cards[:2] == b"BM" and wide == d_wide
        for p in (path, preview):
            with open(p, "wb") as f:
                f.write(title.encode())
    monkeypatch.setattr(core, "save_picture", draw)
    monkeypatch.setattr(core, "card_art", lambda rel, size: None)
    monkeypatch.setattr(gui, "text_width", lambda widget, text, font: 8 * len(text))
    monkeypatch.setattr(gui.RivenPictureDialog, "winfo_screenwidth", lambda self: 1200, raising=False)
    monkeypatch.setattr(gui.RivenPictureDialog, "winfo_screenheight", lambda self: 800, raising=False)
    d_wide = 1040                                                 # a bigger preview on a bigger screen
    monkeypatch.setattr(core, "copy_picture", copied.append)

    class Now:                                                    # the worker, without waiting for it
        def __init__(self, target, daemon=None):
            self.start = target
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app.inv_nb.select(app.INV_TABS.index("Rivens"))
    app._fill_inv()
    monkeypatch.setattr(gui.threading, "Thread", Now)
    monkeypatch.setattr(gui.tk, "PhotoImage", lambda **k: gui.tk.Label(), raising=False)
    t = app.inv_trees["Rivens"]
    d = app.open_riven_picture()                                  # nothing selected: all but the one in a build
    app._poll()
    assert "Hek" not in drawn[-1][0] and len(drawn[-1][0]) == 2 and d.drawn
    assert d.b_copy.cget("state") == "normal"
    d.v_title.set("Cheap rivens")                                 # old picture can't be copied any more
    assert not d.drawn and d.b_copy.cget("state") == "disabled"
    d.copy()
    assert copied == []
    d.draw()
    app._poll()
    assert drawn[-1][1] == "Cheap rivens" and d.drawn
    d.copy()
    app._poll()
    assert len(copied) == 1 and "Copied" in d.lbl.cget("text")
    out = tmp_path / "mine.png"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **k: str(out), raising=False)
    d.save()
    assert out.read_bytes() == b"Cheap rivens"
    d.copy_text()
    assert "rerolls" in app._last_copied
    folder = d.dir
    d.destroy()
    assert not os.path.exists(folder)
    d.done("draw", d.turn, None)                                  # a late answer after closing does nothing
    t.selection_set("r0")
    app._riven_auto = None                                        # (you clicked it, it wasn't picked for you)
    d = app.open_riven_picture()
    app._poll()
    assert len(drawn[-1][0]) == 1
    monkeypatch.setattr(core, "save_picture", lambda *a, **k: 1 / 0)
    d.draw()
    app._poll()
    assert "Couldn't draw it" in d.lbl.cget("text") and d.b_copy.cget("state") == "disabled"
    d.destroy()


def test_rivens_to_trade_chat_without_prices(gui, data_dir):
    """d, Dec 22: some Sobeks listed, some not - 'WTS [a] 200p [b]' should be able to leave the prices out."""
    import types
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(),
                       core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    core._write_json(core.RIVENS_FILE, {"rivens": [{"name": "Sobek Crita-acrican", "link": "[Sobek Crita-acrican]",
                                                    "price": 1000, "weapon": "Sobek", "type": "Shotgun"}]})
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    open_page(app, "Rivens")
    app._fill_inv()
    t = app.inv_trees["Rivens"]
    ev = types.SimpleNamespace(x_root=0, y_root=0, y="r0")
    text = lambda: app.chat_custom.get("1.0", "end")
    app._row_menu(t, ev)
    app.row_menu.pick("Send all 3 shown to Post in chat, no prices…")
    assert "[Sobek Crita-acrican]" in text() and "1000p" not in text() and "Hek" not in text()   # Hek: in a build
    open_page(app, "Rivens")
    app._row_menu(t, ev)
    app.row_menu.pick("Send all 3 shown to Post in chat…")
    assert "[Sobek Crita-acrican] 1000p" in text()
    open_page(app, "Rivens")
    t.selection_set("r0", "r1")
    app._row_menu(t, ev)
    app.row_menu.pick("Send 2 selected to Post in chat, no prices…")
    assert text().startswith("WTS [Sobek Crita-acrican]") and "1000p" not in text()


def test_learning_from_chat_follows_the_setting(gui, monkeypatch):
    app, tw, look, _ = buyers_window(gui, monkeypatch, [])
    fonts = []
    tw.reader.use_font = fonts.append
    tw._set_learner(app._data)
    assert fonts == [] and app.cfg["chat_learn"] is False                       # off unless you tick it
    d = gui.SettingsDialog(app)
    d.v_learn.set(True)
    monkeypatch.setattr(app, "check_aleca_dat", lambda force=False: None)
    d.save()
    tw._set_learner(app._data)
    first = tw.reader.learner
    tw._set_learner(app._data)
    assert tw.reader.learner is first and fonts == [core.CHAT_FONT] and first.names
    app.cfg["chat_learn"] = False
    tw._set_learner(app._data)
    assert tw.reader.learner is None and fonts == [core.CHAT_FONT] * 2
    app.stop_trade_watch()


def test_relic_runs_learns_from_recruiting_chat(gui, web, monkeypatch):
    loop = gui.RunWatch._loop
    app, look = recruiting(gui, monkeypatch, chat_learn=True)
    w, fonts, did = app.run_watch, [], []
    w.reader = types.SimpleNamespace(use_font=fonts.append, close=lambda: None)
    monkeypatch.setattr(core, "look_at_recruiting", lambda reader, area: did.append(bool(getattr(reader, "learner", None))))
    monkeypatch.setattr(core.ChatLearner, "work", lambda self, reader: did.append("work"))
    monkeypatch.setattr(core.ChatLearner, "save", lambda self: did.append("save"))

    def once():
        did.clear()
        turns = iter([False, True])                                             # one look, then stop
        w.stop_evt = types.SimpleNamespace(wait=lambda s: next(turns), is_set=lambda: False, set=lambda: None)
        loop(w)
        return did[:]
    assert once() == [True, "work"] and once() == [True, "work"] and fonts == [core.CHAT_FONT]
    app.trade_watch = types.SimpleNamespace(reader=types.SimpleNamespace(box_seen=True, tab="recruit"), blind=0, asleep=False)
    assert once() == ["save"] and w.reader.learner is None                      # Trade Watch looks, and learns
    app.trade_watch = None
    assert once() == [True, "work"]
    did.clear()
    app.toggle_run_watch()
    assert did == ["save"]                                                      # what it had when you pressed Stop


def test_check_chat_lines_window(gui, monkeypatch):
    app = gui.App()
    ink = core._pack_ink(bytes(20 * 30))
    core._write_json(core.CHAT_LINES_FILE, {"lines": [
        {"id": str(n), "read": f"[13:06] Bob\x01 : WTB [Fl{c}w]", "pens": [], "odd": [21], "ink": ink} for n, c in enumerate("0oa")]})
    s = gui.SettingsDialog(app)
    assert s.b_lines.cget("text") == "Check lines (3)…"
    d = gui.ChatLinesDialog(s)
    assert d.v_text.get() == f"[13:06] Bob{core.CHAT_PICTURE} : WTB [Fl0w]"
    assert "Not sure about: [Fl0w]" in d.lbl.cget("text")
    d.v_text.set(d.v_text.get().replace("0w", "ow"))
    d.right()
    assert core._load_chat_lines()[0]["right"] == "[13:06] Bob\x01 : WTB [Flow]"
    d.skip()
    assert [x["id"] for x in core._load_chat_lines()] == ["0", "2"] and s.b_lines.cget("text") == "Check lines (1)…"
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: True)
    d.forget()
    assert not os.path.exists(core.CHAT_LINES_FILE) and d.line is None and s.b_lines.cget("text") == "Check lines…"


def test_trades_page_ranks_sales(gui, web):
    app = gui.App()
    app._preload()
    run_queue(app)
    barrel, now = "/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel", time.time()
    web.steady["akstiletto_prime_barrel"] = 40

    def trade(plat, item, ago):
        paid, thing = [(core.PLAT_PATH, abs(plat))], [(item, 1)]
        return {"ts": now - ago, "user": None, "plat_in": max(plat, 0), "plat_out": max(-plat, 0),
                "gave": thing if plat > 0 else paid, "got": paid if plat > 0 else thing}
    app._stats["trades"] = [trade(39, barrel, 50), trade(40, barrel, 40), trade(60, barrel, 30),
                            trade(90, "/AF_Special/Riven/Lato/Sati-argi", 20), trade(-20, barrel, 10)]
    open_page(app, "Trades")
    assert app.v_trade_show.get() == "All trades"                             # every trade, at first
    shown = lambda *cols: [tuple(app.trades.rows[i][c] for c in cols) for i in app.trades.order]
    assert shown("deal") == [("?",), ("",), ("?",), ("?",), ("?",)]           # no prices saved yet; a riven has none
    app._price_trades()
    app.worker.join(timeout=10)
    run_queue(app)
    assert shown("vs", "deal") == [("-50%", "Great"), ("", ""), ("+50%", "Great"), ("0%", "OK"), ("-3%", "Bad")]
    assert "2 great, 0 good, 1 ok, 1 bad" in app.lbl_trades.cget("text")
    assert "sold 16% over market" in app.lbl_trades.cget("text")              # 139p for 120p worth
    app.trades.selection_set(app.trades.order[2])
    app._on_trade_select()
    assert app.lbl_trade_parts.cget("text") == "Sold for 60p.  Market that day: Akstiletto Prime Barrel 40p"
    before = len(web.price_calls())
    app._price_trades()                                                       # nothing new to ask
    app.worker.join(timeout=10)
    run_queue(app)
    assert len(web.price_calls()) == before
    for show, n in (("Sales", 4), ("Buys", 1), ("Relic trades", 0)):
        app.v_trade_show.set(show)
        app._fill_trades()
        assert len(app.trades.order) == n
    assert "vs" not in app.trades._show and "best" in app.trades._show


def test_trades_page_as_cards(gui, web):
    app = gui.App()
    app._preload()
    run_queue(app)
    barrel, relic = "/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel", \
        "/Lotus/Types/Game/Projections/T4VoidProjectionEBronze"
    noon = time.mktime((*time.localtime()[:3], 12, 0, 0, 0, 0, -1)) - 3 * 86400       # (never across midnight)

    def trade(plat, item, ago, user=None, n=1):
        paid, thing = [(core.PLAT_PATH, abs(plat))], [(item, n)]
        return {"ts": noon - ago, "user": user, "plat_in": max(plat, 0), "plat_out": max(-plat, 0),
                "gave": thing if plat > 0 else paid, "got": paid if plat > 0 else thing}
    app._stats["trades"] = [trade(30, barrel, 86400, "Buyer"), trade(-18, relic, 120, "Seller", 6),
                            trade(-12, relic, 60, "Seller", 6), trade(90, "/AF_Special/Riven/Lato/Sati-argi", 30),
                            trade(60, barrel, 0, "Buyer")]
    open_page(app, "Trades")
    app._price_trades()
    app.worker.join(timeout=10)
    run_queue(app)
    core.record_price_history("pc", {"akstiletto_prime_barrel": {int(noon // core.DAY) - k: (40, 40, 9) for k in range(-1, 12)}})
    app._rater = None
    app._fill_trades()
    cards = lambda: [c for _d, _n, some in app.trade_cards.groups for c in some]
    assert app._trade_view() == "Cards" and [len(some) for _d, _n, some in app.trade_cards.groups] == [3, 1]
    day, note, _some = app.trade_cards.groups[0]
    assert day.endswith(app._day_name(noon)) and note == "4 trades  ·  +120p"          # the two buys are one card
    assert [(c["title"], c["price"]) for c in cards()] == [
        ("Akstiletto Prime Barrel", "+60p"), ("Lato Sati-argi", "+90p"), ("Axi A1 x12", "−30p"),
        ("Akstiletto Prime Barrel", "+30p")]
    sold, riven, relics, bad = cards()
    assert (sold["rank"], sold["notes"][0], bad["rank"]) == ("Great", "50% over market (40p)", "Bad")
    assert (riven["rank"], riven["notes"]) == (None, ["Rivens don't get a rating"])
    assert relics["who"].endswith("from Seller  ·  2 trades") and relics["notes"][0].startswith("2.5p a relic")
    assert app.trade_cards.places.keys() == {c["id"] for c in cards()}                 # all of them on the page
    assert {"★ Great", "+60p", "Bad"} <= set(app.trade_cards.cv.texts())
    assert dict(app.trade_sum.numbers)["Net"] == "+150p" and app.trade_sum.rest == 1

    x, y = app.trade_cards.places[relics["id"]]                                        # click the relics
    app.trade_cards._click(types.SimpleNamespace(x=x + 5, y=y + 5))
    if app.worker:
        app.worker.join(timeout=10)
    run_queue(app)
    assert app.trade_cards.picked == relics["id"] == app.trades.selection()[0]
    shown = app.trade_detail.row
    assert [k[2:4] for k in shown["kids"]] == [("Axi A1 x6", "−12p"), ("Axi A1 x6", "−18p")]
    assert app.lbl_trade_parts.cget("text") == "Inside Axi A1" and app.trade_parts.order
    app._pick_trade(shown["kids"][0][0])                                               # one of its two trades
    assert app.trade_detail.row["title"] == "Axi A1 x6" and app.trade_detail.row["back"][0] == relics["id"]
    assert app.trade_cards.picked == relics["id"]                                      # its card stays marked
    app._pick_trade(sold["id"])
    assert app.trade_detail.row["numbers"] == [("Sold for", "60p"), ("Market then", "40p"), ("Difference", "+50%")]

    for order, first in (("Most plat", riven), ("Best deals", sold), ("Worst deals", bad)):
        app.v_trade_sort.set(order)
        app._show_trade_cards()
        assert cards()[0]["title"] == first["title"] and cards()[0]["price"] == first["price"], order
        assert len(app.trade_cards.groups) == 1 and cards()[0]["who"].startswith(app._day_name(noon)[:3])
    assert cards()[-1]["title"] == "Lato Sati-argi"                                    # no rank: last, either way

    app.set_trade_view("Table")                                                        # the table has them too
    assert app.cfg["trade_view"] == "Table" and len(app.trades.get_children("")) == 4
    assert "–" in app.trades.rows[relics["id"]]["when"]
    app.set_trade_view("Cards")
    app.v_trade_show.set("Relic trades")
    app._fill_trades()
    assert [c["title"] for c in cards()] == ["Axi A1 x12"] and dict(app.trade_sum.numbers)["Per relic"] == "2.5p"
    app._stats["trades"] = []
    app._fill_trades()
    assert not app.trade_cards.groups and "Sync AlecaFrame" in app.trade_cards.empty


def test_click_a_relic_in_a_trade(gui, web):
    """Trades, Cards: each relic in the clicked trade opens its own parts; the table keeps the dropdown."""
    app = gui.App()
    app._preload()
    run_queue(app)
    path = "/Lotus/Types/Game/Projections/"                                            # Lith G1 can be in a trade too
    app._data = {**app._data, "catalogue": [{**it, "gameRef": path + "T1VoidProjectionG"} if it["slug"] == "lith_g1_relic" else it
                                            for it in app._data["catalogue"]]}
    axi, lith, barrel = path + "T4VoidProjectionEBronze", path + "T1VoidProjectionGBronze", \
        "/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel"

    def trade(got, ago):
        return {"ts": time.time() - ago, "user": f"Seller{ago}", "plat_in": 0, "plat_out": 18, "gave": [(core.PLAT_PATH, 18)], "got": got}
    app._stats["trades"] = [trade([(axi, 4), (lith, 2)], 60), trade([(barrel, 1), (axi, 1), (lith, 1)], 7200),
                            trade([(axi, 6)], 14400)]
    dropdown, clicks = [], {}
    app.cb_trade_relic.pack = lambda *a, **k: dropdown.append("shown")
    app.trade_detail.cv.tag_bind = lambda tag, ev, do: clicks.__setitem__((tag, ev), do)
    open_page(app, "Trades")
    row = {t: next(i for i, r in app._trade_rows.items() if r["t"]["user"] == t) for t in ("Seller60", "Seller7200", "Seller14400")}

    def settle():
        if app.worker:
            app.worker.join(timeout=10)
        run_queue(app)
    app._pick_trade(row["Seller60"])
    settle()
    detail = app.trade_detail
    assert [(label, relic) for _face, label, _worth, relic in detail.row["got"]] == [("Axi A1 x4", "Axi A1"), ("Lith G1 x2", "Lith G1")]
    assert detail.relic == "Axi A1" and app.lbl_trade_parts.cget("text") == "Inside Axi A1"
    app.after_idle = lambda fn: fn()
    clicks["relic:got1", "<Button-1>"](None)
    settle()
    assert detail.relic == "Lith G1" and app.lbl_trade_parts.cget("text") == "Inside Lith G1"
    assert {app.trade_parts.rows[i]["name"] for i in app.trade_parts.order} == {"Soma Prime Barrel", "Akstiletto Prime Barrel"}
    app._fill_trades()                                                                 # prices came in: still that relic
    assert detail.relic == "Lith G1" and app.lbl_trade_parts.cget("text") == "Inside Lith G1"
    clicks.clear()
    app._pick_trade(row["Seller7200"])                                                 # with a part: that isn't one to click
    settle()
    assert {tag for tag, _ev in clicks} == {"relic:got0", "relic:got1"}
    clicks.clear()
    app._pick_trade(row["Seller14400"])                                                # one relic: nothing to pick
    settle()
    assert not clicks and app.lbl_trade_parts.cget("text") == "Inside Axi A1" and not dropdown
    app.set_trade_view("Table")
    app.trades.selection_set(row["Seller60"])
    app._on_trade_select()
    settle()
    assert dropdown


def test_best_sellers_on_the_trades_page(gui, monkeypatch, data_dir):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO
    now, plat = time.time(), core.PLAT_PATH
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE, "platform": "pc", "relic_data": [], "contents": {}}
    ref = {i["slug"]: i["gameRef"] for i in INV_CATALOGUE}

    def sold(days, price, *what, rank=0):
        return {"ts": now - days * 86400, "user": None, "plat_in": price, "plat_out": 0, "gave": [(w, 1) for w in what],
                "got": [(plat, price)], "gave_ranks": [rank] * len(what), "got_ranks": None}
    set_ = [ref["kronen_prime_blade"], ref["kronen_prime_handle"]]
    app._stats["trades"] = [sold(60, 500, ref["arcane_energize"], rank=5), sold(9, 30, ref["serration"]),
                            sold(6, 300, core.AF_RIVEN + "Strun/Crita-satitis"),
                            sold(5, 60, set_[0], *set_, "/Lotus/Types/Items/FusionTreasures/OroFusexC"),
                            sold(1, 32, ref["serration"])]
    open_page(app, "Trades")
    app.set_trade_view(gui.TRADE_BEST)
    assert app.cfg["trade_view"] == gui.TRADE_BEST and app.lbl_tip.cget("text") == gui.TRADE_TIP_BEST
    best = app.best
    names = lambda: [r["title"] for r in best.rows]
    assert names()[0] == "Strun riven" and "Serration" in names() and "Arcane Energize r5" not in names()
    assert best.kinds[0] == ("Rivens", 300, 1) and not any(k[0] == "Ayatans" for k in best.kinds)
    assert {r["have"] for r in best.rows} == {None} and "Settings" in best.note.cget("text")      # not turned on
    app._best_days("All time")
    assert names()[0] == "Arcane Energize r5"
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), now)
    app.cfg["aleca_dat"] = True
    app._stock_changed()
    serration = next(r for r in best.rows if r["title"] == "Serration")
    assert serration["have"] == 300 and serration["sales"] == 2 and "Settings" not in best.note.cget("text")
    app.v_best_have.set(True)
    app._best_have_changed()
    assert "Strun riven" not in names() and "Serration" in names() and app.cfg["best_have"]

    # + puts it in the Trade Chat message: once, after what's there
    core.save_cache("pc", {"serration": {"steady": 34.6}})
    app._set_custom("WTS [Ash Prime] 80p", {}, None)
    app._best_to_chat(serration)
    text = lambda: app.chat_custom.get("1.0", "end").strip()
    assert text() == "WTS [Ash Prime] 80p [Serration] 35p" and app.v_chat_kind.get() == core.CUSTOM_KIND
    assert serration["key"] in best.added and app._page() == "Trades"
    app._best_to_chat(serration)
    assert text() == "WTS [Ash Prime] 80p [Serration] 35p" and "already" in app.v_status.get()
    app.v_chat_kind.set(core.CHAT_KINDS[0])                        # auto-post is on with something else: that stays
    app._autopost_live = True
    app._best_to_chat(next(r for r in best.rows if r["have"] and r is not serration and r["key"] != serration["key"]))
    assert app.v_chat_kind.get() == core.CHAT_KINDS[0] and text().count("[") == 3
    app._autopost_live = False

    path = data_dir / "best.csv"
    monkeypatch.setattr(gui.filedialog, "asksaveasfilename", lambda **k: str(path))
    app.export()
    assert path.read_text(encoding="utf-8").startswith("Item,Sold,Trades") and "Serration,2,2,31" in path.read_text(encoding="utf-8")
    app.set_trade_view("Cards")
    assert app.trade_cards.groups and app.lbl_tip.cget("text") == gui.PAGE_TIPS["Trades"]
    gave = [line for i, r in app._trade_rows.items() if r["net"] == 60 for line in app._trade_details(i)["gave"]]
    assert [line[2] for line in gave if "Ayatan" in line[1] or "Orokin" in line[1] or "Fusex" in line[1]] == ["free"], gave
    app._stats["trades"] = []
    app.set_trade_view(gui.TRADE_BEST)
    assert best.rows == [] and "No trades yet" in best.empty


def test_how_often_something_sells(gui):
    say = gui.often_text
    assert [say(d) for d in (None, 0.4, 1, 3.2, 7, 14, 30, 61)] == [
        "", "2 a day", "every day", "every 3 days", "every week", "every 2 weeks", "every month", "every 2 months"]


def test_only_the_trade_cards_in_view_are_drawn(gui):
    app = gui.App()
    barrel, now = "/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel", time.time()
    app._stats["trades"] = [{"ts": now - i * 7200, "user": None, "plat_in": 5, "plat_out": 0, "gave": [(barrel, 1)],
                             "got": [(core.PLAT_PATH, 5)]} for i in range(300, 0, -1)]
    open_page(app, "Trades")
    cards = app.trade_cards
    assert len(cards.places) == 300 and 0 < sum(isinstance(i, str) for i in cards.drawn) < 30


def test_worth_at_least_is_one_number_with_an_empty_box_per_page(gui, web):
    app = gui.App()
    app.v_threshold.set(25)
    app._threshold_changed()
    bar = gui.FilterBar(app, "help")
    ons = [gui.tk.BooleanVar(value=v) for v in (True, True, False)]
    a, b, c = (app._minimum_box(bar, on, gui.tk.StringVar(value="")).least.cget("textvariable") for on in ons)
    said = lambda: [v.get() for v in (a, b, c)]
    assert said() == ["25", "25", ""]                              # c shows everything
    a.set("40")
    assert said() == ["40", "40", ""] and app.v_threshold.get() == 40
    for text in ("4", ""):                                         # emptied with backspace: your minimum isn't 4 now
        a.set(text)
    assert said() == ["", "40", ""] and app.v_threshold.get() == 40 and not ons[0].get() and ons[1].get()
    c.set("15")
    assert said() == ["", "15", "15"] and ons[2].get()
    c.set("15x")                                                   # half-typed: nothing happens
    assert app.v_threshold.get() == 15
    a.set("15")
    assert ons[0].get() and said()[:2] == ["15", "15"]


def test_prime_parts_with_an_empty_minimum_shows_all(gui, web):
    app = gui.App()
    open_page(app, "Prime Parts", mine=False)
    app.v_threshold.set(45)
    app.start()
    run(app)
    few = len(app.parts.order)
    app.v_parts_worth.set(False)
    assert len(app.parts.order) > few and "soma_prime_barrel" in app.parts.order
    app.v_parts_worth.set(True)
    assert len(app.parts.order) == few


def test_columns_stay_together_with_space_after_numbers(gui, monkeypatch):
    app = gui.App()
    t = app._tree(app, [("name", "Item", 200, "w", False), ("have", "Have", 50, "center", True),
                        ("ranks", "Ranks", 100, "w", False), ("price", "Price", 50, "center", True)])
    monkeypatch.setattr(t, "column", lambda c, o=None, **k: t.columns.setdefault(c, {}).get(o) if o
                        else t.columns.setdefault(c, {}).update(k))
    room = [420]
    monkeypatch.setattr(t, "winfo_width", lambda: room[0], raising=False)
    app._fit(t)
    shown = lambda: list(t.cget("displaycolumns"))
    wide = lambda: {c: t.columns[c]["width"] for c in shown()}
    assert [c for c in shown() if c != "~end"] == ["name", "have", "~0", "ranks", "price"]
    assert wide()["~0"] == gui.NUM_GAP and sum(wide().values()) <= 420
    room[0] = 1600
    app._fit(t)
    w = wide()
    assert shown()[-1] == "~end" and w["name"] == 300 and w["ranks"] == 150 and w["have"] <= 65        # the rest stays empty
    assert sum(w.values()) == 1600 - t._side - 2
    assert app._shown_cols(t) == ["name", "have", "ranks", "price"]
    monkeypatch.setattr(t, "identify_column", lambda x: x)
    assert [app._col_at(t, f"#{n}") for n in range(7)] == [None, "name", "have", None, "ranks", "price", None]
    t.columns["name"]["width"] = 500                               # you dragged it, and an empty one
    t.columns["~0"]["width"] = 90
    app._dragged(t)
    assert wide()["name"] == 500 and wide()["~0"] == gui.NUM_GAP


def test_mods_start_with_the_price_at_max_rank(gui, web):
    # d, Dec 24: "price of my best copy is likely max rank. just make one for max rank, one for unranked"
    app = gui.App()
    for name in ("Mods", "Arcanes"):
        t = app.inv_trees[name]
        assert app._last_sort[str(t)] == ("max", True, True) and list(app.CARD_SORTS[name])[:2] == ["max", "price"]
        assert "one" not in app.CARD_SORTS[name] and not {"max", "price"} & set(app.INV_GIVE_WAY[name])      # (never the ones left out)
    t = app.inv_trees["Mods"]
    blank = dict.fromkeys(t._col_ids, "")
    for iid, plat in (("a", 5), ("b", ""), ("c", 90)):
        t.insert("", "end", iid=iid, values=[{**blank, "name": iid, "max": plat}[c] for c in t._col_ids])
    app._reapply_sort(t)
    assert list(t.get_children("")) == ["c", "a", "b"] and "▼" in t.headings["max"]["text"]
    app._sort(t, "max", True)
    assert list(t.get_children(""))[-1] == "c"                     # the first click turns it round


def test_a_check_says_which_page_it_is_for(gui, web):
    app = gui.App()
    open_page(app, "Mods")
    app._begin()
    app.go("Relics")
    app.q.put(("progress", 20, 34, time.time() - 5))
    run_queue(app)
    assert app.v_status.get().startswith("Mods: checking 20 of 34  (about")
    assert app._check_text(2, 1129, True) == "Mods: showing saved prices, checking 2 of 1,129"


def test_empty_pages_open_settings(gui, web, monkeypatch):
    app = gui.App()
    app.cfg["aleca_dat"] = False
    opened = []
    monkeypatch.setattr(gui, "SettingsDialog", lambda a: opened.append(a))
    open_page(app, "Misc")
    t = app.inv_trees["Misc"]
    assert t._empty.cget("text").startswith("Your other items come from")
    t._settings_button.cget("command")()
    assert opened == [app]
    open_page(app, "Relic Runs")
    app.set_runs_view("paste")
    assert "No runs yet" in app.runs._empty.cget("text") and app.lbl_runs.cget("text") == ""
    assert "_settings_button" not in vars(app.runs)


def test_off_by_rounding_is_at_market(gui):
    vs = lambda price, steady, buying=False: gui.App._vs_market(
        {"why": "", "price": price, "steady": steady, "buying": buying, "level": core.rate_price(price, steady, buying)})
    assert vs(12, 12.9) == "0%" and vs(13, 12.1, True) == "0%"     # OK: not under (or over) market at once
    assert vs(11, 12.9) == "−15%" and vs(14, 12.1, True) == "+16%"           # Bad
    assert vs(13, 12) == "+8%" and vs(11, 12, True) == "−8%"       # OK, and better than market


def test_dates_are_all_written_the_same(gui):
    ts = time.mktime((time.localtime().tm_year, 12, 3, 19, 2, 0, 0, 0, -1))
    assert gui.App._when(ts) == "Dec 3  19:02" and gui.App._day_name(ts) == "Dec 3"
    assert gui.App._day_name(ts - 366 * 86400).endswith(str(time.localtime().tm_year - 1))


def test_a_whisper_offers_cheap_things_too(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A])
    one = {"have": 3, "ranks": {"0": 3}}
    core._write_json(core.MY_ITEMS_FILE, {"ts": 2, "items": {"akstiletto_prime_barrel": one, "soma_prime_barrel": one}})
    tw.restock = True
    look([A, ("13:05", "Bob", "WTB [Akstiletto Prime Barrel] [Soma Prime Barrel]")])
    tree = tw.buy_tree
    bob = next(i for i in tree.get_children() if tree.rows[i]["who"].startswith("Bob"))
    tw.show_prices({"akstiletto_prime_barrel": (50, None), "soma_prime_barrel": (5, None)})        # your minimum here: 40
    b, both = tw.buy_rows[bob][0], ("[Akstiletto Prime Barrel]", "[Soma Prime Barrel]")
    offers = lambda text: [x in text for x in both]
    assert " of " not in tree.rows[bob]["copy"] and tw._left_out(b) == ""
    assert offers(tw._button_tip(bob, "copy")) == offers(tw._button_tip(bob, "scam")) == [True, True]
    tree.sel = (bob,)
    tw._pick_buyer()
    assert offers(tw.lbl_whisper.cget("text")) == [True, True] and "Leaves out" not in tw.lbl_whisper.cget("text")
    assert tw.buy_names[bob][1] == ["Akstiletto Prime Barrel", "Soma Prime Barrel"]
    tw._put_on_list(b, None)                                       # the send key's list too
    assert offers(tw._whisper_for(b, tw._listed_wants(tw.buy_list[0]))) == [True, True]
    look([A, ("13:06", "Bob", "WTB [Akstiletto Prime Barrel] 60p [Soma Prime Barrel] 2p")])      # a bad offer for one of them
    assert offers(tw._whisper_for(b, tw._wants_on(b, None))) == [True, True]

    tw.v_say.set("x" * 110 + " {items}")                           # no room for both: what's worth it goes first
    look([A, ("13:07", "Bob", "WTB [Soma Prime Barrel] [Akstiletto Prime Barrel]")])
    tw._draw()
    assert [w["name"] for w in tw._wants_on(b, None)] == ["Akstiletto Prime Barrel"]
    assert tree.rows[bob]["copy"].startswith("Copy 1 of 2: ")
    assert tw._left_out(b) == "Leaves out Soma Prime Barrel: it doesn't fit" and tw._left_out(b) in tw._button_tip(bob, "copy")


def test_buyers_marks_old_messages(gui, monkeypatch):
    app, tw, look, places = buyers_window(gui, monkeypatch, [A])
    ann = tw.buy_tree.get_children()[0]
    b = tw.buy_rows[ann][0]
    for w in b["wants"].values():
        w["posted"] = time.time() - 60
    tw._draw_buyers()
    assert "time" not in tw.buy_good[ann]
    for w in b["wants"].values():
        w["posted"] = time.time() - core.BUY_OLD_SECS - 5
    tw._draw_buyers()
    assert tw.buy_good[ann]["time"] == "old"


def test_sets_to_trade_chat_prices_can_be_left_out(gui, data_dir):
    """d, Dec 23: 'prices are attached, and I can't remove them because custom messages doesn't have the box'."""
    import types
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time())
    core.save_cache("pc", {"kronen_prime_set": {"steady": 50, "n_steady": 10}})
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    open_page(app, "Sets", mine=True)
    app._fill_inv()
    sets = app.inv_trees["Sets"]
    text = lambda: app.chat_custom.get("1.0", "end").strip()
    tick = lambda: (app.v_custom_prices.get(), app.cb_custom_prices.cget("state"))

    def click(on):
        app.v_custom_prices.set(on)
        app._custom_prices_ticked()
    app._send_to_chat(["Kronen Prime Set"], sets)
    assert text() == "WTS [Kronen Prime] 50p" and tick() == (True, "normal")
    assert app.chat_opts.items == [app.chat_custom_opts]                 # the only option shown there
    click(False)
    assert text() == "WTS [Kronen Prime]" == app._chat_messages[0] and tick() == (False, "normal")
    app._on_close()                                                      # still there after a restart
    app = gui.App()
    app.v_chat_kind.set(core.CUSTOM_KIND)
    assert tick() == (False, "normal")
    click(True)
    assert text() == "WTS [Kronen Prime] 50p"
    app.v_chat_kind.set("Prime sets")                                    # the other lists keep their own options
    assert app.chat_custom_opts not in app.chat_opts.items and app._chat_opts[0] in app.chat_opts.items

    app._data = {"catalogue": INV_CATALOGUE}                             # or without prices right away
    open_page(app, "Sets", mine=True)
    core.save_cache("pc", {"kronen_prime_set": {"steady": 50, "n_steady": 10}})     # (a check left running by another test
    app._fill_inv()                                                      # can write over the saved prices)
    app._row_menu(app.inv_trees["Sets"], types.SimpleNamespace(x_root=0, y_root=0, y="kronen_prime_set"))
    app.row_menu.pick("Send all 2 shown to Post in chat, no prices…")
    assert text() == "WTS [Kronen Prime]" and tick() == (False, "normal")
    click(True)
    assert text() == "WTS [Kronen Prime] 50p"
    app.chat_custom.delete("1.0", "end")                                 # nothing to add or leave out
    app._chat_custom_changed(force=True)
    assert tick() == (False, "disabled")


def test_trade_chat_opens_on_your_last_list_with_few_filters(gui, data_dir):
    app = gui.App()
    open_page(app, "Trade Chat")
    names = lambda: [k for k, b in app._chat_boxes.items() if b in app.chat_bar.items]
    assert names() == ["min", "order", "more"]                           # the rest is behind More filters
    app._chat_more_filters()
    assert names() == ["min", "order", "type", "vaulted", "popular", "have", "more"]
    app._chat_more_filters()
    app.v_chat_vaulted.set("Vaulted")
    app._chat_list(gui.CHAT_LISTS[1][1])
    assert names() == ["sets", "min", "order", "vaulted", "more"]        # one that's in use never hides
    app.v_chat_sets.set("Whole sets")
    app.v_chat_kind.set("Prime sets")
    app._on_close()
    app = gui.App()
    assert app.v_chat_kind.get() == "Prime sets" and app.v_chat_sets.get() == "Whole sets"


def test_trade_chat_says_whats_in_varzia(gui, web):
    web.varzia = ["/Lotus/Types/Game/Projections/T4VoidProjectionE"]          # Varzia sells Axi A1
    app = gui.App()
    open_page(app, "Trade Chat")
    app.v_chat_min.set(40)
    app.start()
    run(app)
    said = lambda: {c["title"]: (c["note"].split("  ·  ")[-1], c["varzia"]) for c in app.chat_cards.cards.values()}
    assert said()["Axi A1"] == ("Vaulted", "Varzia") and said()["Lith G1"][1] == ""
    app.v_chat_vaulted.set("Vaulted")
    assert list(said()) == ["Axi A1"] and app._chat_messages == ["WTB [Axi A1 Relic]"]
    app.v_chat_min.set(0)
    for kind in ("Prime parts", "Prime sets"):
        app.v_chat_kind.set(kind)
        app.v_chat_vaulted.set("Vaulted")
        assert said() == {"Ash Prime": ("Vaulted", "Varzia")}
    # both are on the card, hers in orange; a card you left out is all gray
    drawn = lambda: {k["text"]: k["fill"] for kind, _c, k in app.chat_cards.cv.items.values() if kind == "text"}
    app.chat_cards.wide = 300
    card = {**next(iter(app.chat_cards.cards.values())), "id": "x"}
    p = gui.PALETTES[gui.current_mode()]
    for out, orange in ((False, p["orange"]), (True, p["grey"])):
        app.chat_cards.cv.items.clear()
        app.chat_cards.cards["x"] = {**card, "out": out}
        app.chat_cards._card(p, app.chat_cards.cards["x"], 0, 0)
        assert drawn()["Varzia"] == orange and any(t.endswith("Vaulted") for t in drawn())


def test_a_chat_message_in_lines(gui):
    wrap = lambda text, room: [["".join(t for _x, t, _l in line), [t for _x, t, link in line if link]]
                               for line in gui.wrap_chat(text, room, len)]
    assert wrap("WTB [Axi A1 Relic] [Neo B2 Relic] 5p", 20) == [
        ["WTB [Axi A1 Relic] ", ["[Axi A1 Relic]"]], ["[Neo B2 Relic] 5p", ["[Neo B2 Relic]"]]]      # a link stays whole
    assert "".join(line[0] for line in wrap("x" * 50, 20)) == "x" * 50 and len(wrap("x" * 50, 20)) == 3
    assert wrap("a [ b", 20) == [["a [ b", []]] and wrap("[" + "y" * 30 + "]", 20)[0][1] == ["[" + "y" * 19]


def test_trade_chat_short_relic_names(gui, web, data_dir):
    app = gui.App()
    app._data = None
    open_page(app, "Trade Chat")
    relics = [f"[{e} C{n} Relic]" for n in range(1, 16) for e in ("Lith", "Neo")]
    assert app.v_chat_kind.get() == core.CHAT_KINDS[0] and app.v_chat_short.get() is False        # off unless you tick it
    assert app.chat_short_box in app.chat_opts.items

    def show():
        app._show_chat_messages(relics)
        return app._chat_messages
    assert len(show()) > 1
    app.v_chat_short.set(True)
    app.v_chat_end.set("6:15p")
    cs = ",".join(f"C{n}" for n in range(1, 16))
    assert show() == [f"WTB Lith {cs} Neo {cs} 6:15p"]
    app.v_chat_kind.set("Prime sets")                                    # only for relics
    assert app.chat_short_box not in app.chat_opts.items and not app.v_chat_short.get()
    app.v_chat_kind.set(core.CHAT_KINDS[0])                              # and remembered there
    assert app.v_chat_short.get() and app.chat_short_box in app.chat_opts.items


def test_rivens_rated_with_the_sheet_of_good_rolls(gui, monkeypatch, data_dir):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO, second_sheet_tabs, sheets_on_google
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app.inv_nb.select(app.INV_TABS.index("Rivens"))
    asked = []
    monkeypatch.setattr(core, "http_bytes", lambda url, **k: asked.append(url) or sheets_on_google(second_sheet_tabs())(url))
    app._fill_inv()
    t, pane = app.inv_trees["Rivens"], app.roll_pane
    assert not t.selection() and pane.riven is None                                                 # nothing's open until you pick one
    t.selection_set(t.get_children("")[:1])
    app._show_riven_graph()
    rates = lambda: {t.set(i, "name").split(" ")[0]: t.set(i, "rate") for i in t.get_children("")}
    assert not any(rates().values()) and "Get the sheet" in pane.text.get("1.0", "end") and not asked       # only when you ask for it
    monkeypatch.setattr(gui.threading, "Thread", lambda target, args=(), daemon=None: type("T", (), {"start": lambda self: target(*args)})())
    pane.update_sheet()
    app._poll()
    assert asked[0] == core.RIVEN_SHEET_URL and all(url.startswith(core.RIVEN_SHEET2_URL) for url in asked[1:]) and not pane.busy
    # both sheets' rolls, each with a link to it (d: "Show both", "link both of them")
    pane.show(next(row for row, *_more in app._inv_rows.values() if row["weapon"] == "Sobek"), core.riven_rolls())
    text = pane.text.get("1.0", "end")
    assert text.startswith("For any build\tCommunity sheet\n") and "From Someone Else\tTheir sheet\n" in text.split("Community sheet")[1]
    # d, Dec 31: "I want the builds to look similar to the way they do on the live riven grading": in the same columns, what's on this one marked
    first, second = [w for w in pane.parts if "Required" in w.texts()]
    assert {"Toxin", "2 of these", "Harmless", "Zoom", "Recoil"} <= set(second.texts())
    # d, Dec 31: "it looks like the harmless neg is only for the top build": one list for all of them says so, and has a line along all of them
    assert second.texts().count("Zoom") == second.texts().count("for all of these") == 1
    cv, look = types.SimpleNamespace(made=[]), pane._look()
    cv.create_text = lambda x, y, text="", **k: cv.made.append((text, x, y))
    cv.create_line = lambda *at, **k: cv.made.append(("line", *at))
    cv.create_rectangle = lambda *at, **k: None
    monkeypatch.setattr(gui, "text_width", lambda _cv, text, _font: 6 * len(text))
    roll = lambda pos, neg: {"pos": [[[(s, "")]] for s in pos], "neg": [[(s, "") for s in neg]], "note": "", "any": False}
    a, b, other = roll(["Multishot"], ["Zoom", "Recoil"]), roll(["Heat", "Cold", "Toxin"], ["Zoom", "Recoil"]), roll(["Heat"], ["Impact"])
    end = gui.draw_best_rolls(cv, look, 0, 0, 340, [a, b])
    (_l, x1, y1, x2, y2), = [m for m in cv.made if m[0] == "line" and m[1] == m[3]]
    assert y1 < 20 and end - y2 < 5 and all(x > x1 for text, x, *_ in cv.made if text in ("Zoom", "Harmless", "for all of these"))
    cv.made.clear()
    gui.draw_best_rolls(cv, look, 0, 0, 340, [a, other])                                            # each has its own: beside it, and the line between them goes all the way
    texts = [m[0] for m in cv.made]
    assert "for all of these" not in texts and "Impact" in texts and [m[3] for m in cv.made if m[0] == "line"] == [340]
    cv.made.clear()
    gui.draw_best_rolls(cv, look, 0, 0, 340, [a])                                                   # only one: nothing to say
    assert [m[0] for m in cv.made].count("Harmless") == 1 and not {"for all of these", "line"} & {m[0] for m in cv.made}
    assert first.count("rect") and any(o.get("fill") == look.new for kind, _at, o in first.items.values() if kind == "rect")
    assert rates()["Sobek"] in core.RIVEN_RANKS
    t.selection_set(next(i for i in t.get_children("") if t.set(i, "name").startswith("Sobek")))
    app._show_riven_graph()
    assert "Best rolls" in pane.top.texts() and {"Multishot", "Crit Damage", "Fire Rate"} <= set(pane_says(pane).split("\n"))
    app._sort(t, "rate", False)
    order = [t.set(i, "rate") for i in t.get_children("")]
    assert order == sorted(order, key=lambda x: core.RIVEN_RANKS.index(x) if x else 9)


def test_riven_pane_beside_the_list(gui, data_dir):
    # d, Dec 23: "looks good but very cramped"
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app.inv_nb.select(app.INV_TABS.index("Rivens"))
    app._fill_inv()
    t, pane = app.inv_trees["Rivens"], app.roll_pane
    # d, Dec 31: "dont start with a riven open ,only open when one is selected. second click (aka deselecting) should close"
    assert pane.riven is None and not t.selection() and "mr" in t._show
    click = lambda i: app._riven_again(types.SimpleNamespace(y=i, state=0)) or t.selection_set((i,)) or app._show_riven_graph()
    t.identify_row = lambda y: y
    click("r0")
    assert pane.riven is app._inv_rows["r0"][0] and pane.tabs() == ["Best rolls"]
    app.set_item_view("Rivens", "List")                                                           # d, Dec 31: the card has its stats and prices, so only here the pane does
    assert pane.tabs() == ["Best rolls", "Prices"] and "unrolled" in pane.top.texts()
    assert "mr" not in t._show and "rolls" in t._show                                             # in the pane, so not in the list
    t.selection_set(("r2",))
    app._show_riven_graph()
    name = pane.riven["name"]
    assert name == t.set("r2", "name") == app.riven_graph.riven["name"]
    app._sort(t, "name", False)
    app._fill_inv()
    assert pane.riven["name"] == name and t.set(t.selection()[0], "name") == name                 # stays after a refill
    assert app._riven_again(types.SimpleNamespace(y=t.selection()[0], state=4)) is None and t.selection()       # (Ctrl+click is Tk's)
    assert app._riven_again(types.SimpleNamespace(y=t.selection()[0], state=0)) == "break"
    app._fill_inv()
    assert pane.riven is None and "mr" in t._show and not t.selection()                           # closed: every column, stays closed
    opened = []
    app._inv_open, was = lambda tree: opened.append(tree.selection()), app._inv_open
    app._inv_double(t, types.SimpleNamespace(y="r1"))                                             # a double-click on one that was open: it's picked again
    app._inv_open = was
    assert opened == [("r1",)]
    t.selection_set(("r1",))
    app._show_riven_graph()
    assert pane.riven is not None and "mr" not in t._show
    t.selection_set(())
    app._show_riven_graph()
    assert pane.riven is None                                                                     # the last tick off too
    t.selection_set(("r1",))
    app._show_riven_graph()
    app.v_riven_rate.set("Top")                                                                   # no sheet: none has a rating
    assert not t.get_children("") and pane.riven is None
    app._clear_riven_filters()
    assert len(t.get_children("")) == 3


def test_rivens_as_cards(gui, monkeypatch, data_dir):
    # d, Dec 23: "would be good to have a card option instead of list"
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    t, cards = app.inv_trees["Rivens"], app._item_cards["Rivens"]
    sort_box = app._inv_boxes["sort"]
    assert cards.on and sort_box in app.inv_bar.items                                               # it starts with cards (d, Dec 23)
    names = [t.set(i, "name") for i in t.get_children("")]
    texts = cards.cv.texts()
    assert len(names) == 3 and all(n in texts for n in names) and any("reroll" in x for x in texts if x)
    # a click selects in the list underneath, so the pane, the picture and the menu follow
    ids = list(cards.places)
    spot = lambda i, dx=150, dy=20: types.SimpleNamespace(x=cards.places[i][0] + dx, y=cards.places[i][1] + dy, x_root=0, y_root=0)
    cards.cv.canvasy = lambda y: 0
    assert t.selection() == () and cards.sel == cards.ticked == set() and app.roll_pane.riven is None
    # d, Dec 25: "can you add a select box so people know they can select more than one. its not obvious you can ctrl+click unless you know"
    cards._click(spot(ids[1], 12, 12))
    cards._click(spot(ids[2], 12, 12))
    assert set(t.selection()) == {ids[1], ids[2]} == cards.ticked
    cards._click(spot(ids[2], 12, 12))
    assert t.selection() == (ids[1],) and cards.ticked == {ids[1]}
    app._fill_inv()                                                                                 # (new prices: what's ticked stays ticked)
    assert t.selection() == (ids[1],) and app._ticked(t) == {ids[1]}
    cards._click(spot(ids[1]))
    assert t.selection() == (ids[1],) and cards.sel == {ids[1]} and app._riven_auto is None
    app._show_riven_graph()
    assert app.roll_pane.riven["name"] == t.set(ids[1], "name")
    cards._click(spot(ids[2]), "add")
    assert set(t.selection()) == {ids[1], ids[2]}
    cards._click(spot(ids[0]))
    cards._click(spot(ids[2]), "range")
    assert list(t.selection()) == ids and cards.sel == set(ids)
    asked = []
    monkeypatch.setattr(app, "_row_menu", lambda *a: asked.append(a))
    cards._menu(spot(ids[1]))
    assert asked[0][0] is t and asked[0][2] == ids[1]
    # sorted by the box, as by a column title
    app.v_card_sort.set("Rerolls")
    app._sort_cards()
    rolls = [int(t.set(i, "rolls")) for i in cards.places]
    assert rolls == sorted(rolls, reverse=True)
    app._sort_cards(turn=True)
    assert [int(t.set(i, "rolls")) for i in cards.places] == sorted(rolls)
    app.v_inv_find.set("no such riven")
    assert not t.get_children("")                                                                   # the list's own note shows
    app.v_inv_find.set("")
    app.set_item_view("Rivens", "List")
    assert not cards.on and sort_box not in app.inv_bar.items
    assert core.load_settings()["gui"]["item_look"] == {"Rivens": "List"}


def test_a_clicked_riven_opens_its_card(gui, monkeypatch, data_dir):
    # d, Dec 31: "I like the 3rd design, with the chart on the selected riven. but what happens when you select multiple? or shift+click selecting a bunch? I wouldn't want them to open.
    # maybe have it able to open 2-3 at once? but no more"
    app = rivens_app(gui, monkeypatch)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    t, cards, pane = app.inv_trees["Rivens"], app._item_cards["Rivens"], app.roll_pane
    monkeypatch.setattr(type(cards), "MOST", 2)                                                     # (there are only three here)
    cards.cv.canvasy = lambda y: 0
    a, b, c = cards.places
    at = lambda i, dx=150, dy=20: types.SimpleNamespace(x=cards.places[i][0] + dx, y=cards.places[i][1] + dy, x_root=0, y_root=0)
    titles = lambda: [x for x in cards.cv.texts() if x and " trash price" in x and not x.startswith("trash")]
    assert cards.open == [] and cards.tall(a) == cards.tall(b) == cards.TALL and not titles() and pane.riven is None          # none, until you pick one
    cards._click(at(a))
    app._show_riven_graph()
    assert cards.open == [a] and cards.ticked == {a} and gui.RivenCards.MORE + cards.TALL == cards.tall(a) and len(titles()) == 1 and pane.riven is app._inv_rows[a][0]
    cards._click(at(a))
    assert cards.open == [] and t.selection() == () and not titles() and pane.riven is None         # and again: closed, and not picked anymore
    app._fill_inv()
    assert cards.open == [] and not t.selection()                                                   # (new prices don't open it)
    opened = []
    monkeypatch.setattr(app, "_inv_open", lambda tree: opened.append(tree.selection()))
    cards._click(at(a))
    cards._click(at(a))
    cards._double(at(a))                                                                            # (a double-click on an open one: the first click closed it)
    assert opened == [(a,)] and cards.open == [a]
    cards._click(at(b))
    app._show_riven_graph()
    assert cards.open == [b] and pane.riven is app._inv_rows[b][0]
    cards._click(at(a), "add")
    assert cards.open == [b, a] and len(titles()) == 2
    cards._click(at(c), "add")
    assert cards.open == [b, a] and set(t.selection()) == {a, b, c}                                 # no more than that, it's only picked
    cards._click(at(b), "add")
    assert cards.open == [a] and set(t.selection()) == {a, c}
    cards._click(at(a))
    cards._click(at(b, 12, 12))                                                                     # a tick, or Shift: nothing opens
    assert cards.open == [a] and cards.ticked == {a, b}
    cards._click(at(a))
    cards._click(at(c), "range")
    assert cards.open == [a] and cards.ticked == {a, b, c}
    name = lambda i: app._inv_rows[i][0]["name"]
    was = name(a)
    app._sort(t, "name", True)
    app._fill_inv()
    assert [name(i) for i in cards.open] == [was]                                                   # it stays open when the list changes
    # 30d is for the lines of all of them, and doesn't close the card
    cards.cv.gettags = lambda tag: ("range", "range:30", "current")
    cards._click(at(cards.open[0], 150, 170))
    assert app.riven_graph.range == 30 and [name(i) for i in cards.open] == [was]
    cards.cv.gettags = lambda tag: ()
    t.selection_set((b,))                                                                           # picked from somewhere else, like Search
    cards.mark()
    assert cards.open == [b]
    pane.close()
    assert cards.open == [] and pane.riven is None and not t.selection()
    # what rolls like it go for is on the open card, with the trash price and what you ask on a scale
    r = app._inv_rows[a][0]
    r["price"], r["low"] = 900, {"low": 40}
    monkeypatch.setattr(core, "riven_range", lambda *a, **k: {"low": 350, "middle": 600, "high": 950, "god": False})
    app._ranges.clear()
    cards._click(at(a))
    texts = [x for x in cards.cv.texts() if x]
    assert {"350p to 950p", "for rolls like this", "trash", "yours"} <= set(texts) and sum("40p" in x for x in texts) == 1 and cards.tall(a) == cards.TALL + cards.MORE + cards.RANGE
    app.set_item_view("Rivens", "List")
    pane.show(r)
    assert {"350p to 950p", "for rolls like this"} <= set(pane.top.texts())


def test_what_a_roll_is_for_is_its_title(gui, monkeypatch):
    """d, Jan 1: "on the bottom it says cyte rolls, etc. just put these above where it shows the stats as a little title"."""
    assert gui.roll_title("Cyte rolls") == ("Cyte rolls", "") and gui.roll_title("made up roll") == ("Made up roll", "") and gui.roll_title("") == ("", "")
    assert gui.roll_title("[Some Mod] rolls  |  Gets more of something") == ("Some Mod rolls", "Gets more of something")
    assert gui.roll_title("[Some Mod] [Other Mod] rolls") == ("Some Mod + Other Mod rolls", "")
    for note in ("* A made up negative", "* Made up rolls", "* -ZOOM only for made up rolls", "nothing helps here"):
        assert gui.roll_title(note) == ("", note)                                                        # (those are about a stat, or not what it's for)
    monkeypatch.setattr(gui, "text_width", lambda _cv, text, _font: 6 * len(text))
    roll = lambda stat, note: {"pos": [[[(stat, "")]]], "neg": [], "note": note, "any": False}
    cv, p = DrawnOn(), gui.PALETTES["dark"]
    gui.draw_best_rolls(cv, gui.roll_look(p, p["panel"], p["fg"], p["muted"], p["border"]), 0, 0, 340, [roll("Heat", "Incarnon rolls"), roll("Toxin", ""), roll("Fire Rate", "Cyte rolls")])
    assert [k["text"] for name, _a, k in cv.drawn if name == "create_text"] == ["Required", "Incarnon rolls", "Heat", "Toxin", "Cyte rolls", "Fire Rate"]


def test_the_price_range_on_its_scale(gui, monkeypatch):
    monkeypatch.setattr(gui, "text_width", lambda _cv, text, _font: 6 * len(text))
    p = gui.PALETTES["dark"]

    def texts(trash, ask, got=None):
        cv = DrawnOn()
        gui.range_bar(cv, p, 10, 0, 300, got or {"low": 170, "middle": 370, "high": 950, "god": False}, trash, ask, p["panel"])
        return [(k["text"], a[0], 3 * len(k["text"])) for name, a, k in cv.drawn if name == "create_text"]
    assert [t for t, *_ in texts(30, 1000)] == ["trash", "yours"] and [t for t, *_ in texts(None, None)] == [] and [t for t, *_ in texts(500, 20)] == ["yours", "trash"]
    for trash, ask in ((30, 35), (900, 1000), (20, 9000), (300, 300)):                               # never over each other or past the ends
        (_t, a, half), (_u, b, other) = texts(trash, ask)
        assert b - a >= half + other + 9 and a - half >= 9.9 and b + other <= 310.1


def test_riven_page_has_small_cards(gui, monkeypatch, data_dir):
    # d, Dec 24: "I think these rivens show have a thumnail with the card, instead of the "see it as a card" thing", "the stat tier rating
    # should be on the left, not right. and the alignment should look nice"
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    drawn_at_once(gui, monkeypatch, art=False)
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    run_queue(app)
    cards, pane = app._item_cards["Rivens"], app.roll_pane
    cards.draw()
    assert sum(kind == "image" and o.get("anchor") == "nw" for kind, _at, o in cards.cv.items.values()) == len(cards.places) == 3
    # the grade, the number, what it is: each in its own column
    r = next(row for row, *_more in app._inv_rows.values() if row["weapon"] == "Sobek")
    pane.show(r)
    assert pane.top.texts()[0] == r["name"] and not any("%" in x for x in pane.top.texts())           # d, Dec 31: "the picture and stats can be removed since it's already shown on the riven card"
    beside = gui.CheckedPane(app, app, None)                                                             # (Check a riven has no card for it)
    beside.place_it = lambda *a: None
    beside.show(r)
    where = {o["text"]: at for kind, at, o in beside.top.items.values() if kind == "text"}
    rows = [(x["grade"].replace("-", "\u2212"), *x["text"].partition(" ")[::2]) for x in r["pos"] + r["neg"]]
    assert all(where[number][0] < where[name][0] and where[number][1] == where[name][1] for _g, number, name in rows)
    assert len({where[number][0] for _g, number, _n in rows}) == len({where[name][0] for _g, _n, name in rows}) == 1
    assert all(where[grade][0] < where[number][0] for grade, number, _n in rows)
    assert pane.tabs() == ["Best rolls"]                                                               # (no sales file)
    # d, Dec 31: "I dont think we need a what sells tab. since we can't reliably learn what is selling". Who had it open gets the best rolls
    app.cfg["riven_tab"] = "What sells"
    pane.draw()
    assert pane.tab() == "Best rolls" and "Edit \u25be" in pane.top.texts() and "Get the sheet" in pane.text.get("1.0", "end")
    # d, Dec 31: "its hard to tell if 'what sells' or 'best rolls' is selected": the open one is bold, with a line under it
    fonts = lambda: {o["text"]: "bold" in o["font"] for kind, _at, o in beside.top.items.values() if kind == "text" and o["text"] in pane.TABS}
    lines = lambda: sum(o.get("fill") == gui.PALETTES[gui.current_mode()]["accent"] for kind, _at, o in beside.top.items.values() if kind == "rect")
    beside.draw()
    assert fonts() == {"Best rolls": True, "Prices": False} and lines() == 1
    beside.turn("Prices")
    assert fonts() == {"Best rolls": False, "Prices": True} and lines() == 1 and "Edit \u25be" not in beside.top.texts()
    assert core.load_settings()["gui"]["riven_tab"] == "Prices"
    # a click on either opens the big one; beside it on the list, it doesn't
    iid = next(iter(cards.places))
    cards.cv.canvasy = lambda y: 0
    x0, y0, _x1, _y1 = cards.art_spot(iid)
    at = lambda x, y: types.SimpleNamespace(x=x, y=y, x_root=0, y_root=0, state=0)
    assert cards.art_at(at(x0 + 5, y0 + 5)) == iid and cards.art_at(at(x0 - 5, y0 + 5)) is None
    cards._say(at(x0 + 5, y0 + 5))
    assert cards.tip is not None
    cards.cv._binds["<Leave>"](at(x0 + 5, y0 + 5))                          # d, Jan 1: its tip "gets stuck there": another page or window over it, the mouse still on the picture
    assert cards.tip is None and cards.tip_text is None
    cards._say(at(x0 + 5, y0 + 5))
    assert cards.tip_text == "See the card"
    cards._click(at(x0 + 5, y0 + 5))
    assert app._look.row is app._inv_rows[iid][0]


def test_tables_have_a_box_to_tick(gui, monkeypatch, data_dir):
    # d, Dec 25: "can you add a select box so people know they can select more than one. its not obvious you can ctrl+click unless you know"
    app, _asked = item_page(gui, monkeypatch, "Sets")
    app.set_item_view("Sets", "List")
    app._fill_inv()
    t = app.inv_trees["Sets"]
    ids, on, off = t.get_children(""), gui.TICKED[1], gui.TICKED[0]
    assert t.cget("displaycolumns")[0] == "~tick" and "~tick" not in app._shown_cols(t) and len(ids) > 1

    def click(iid, col="~tick", how="Button", state=0):
        got = t._binds[f"own <{how}-1>"](types.SimpleNamespace(x=col, y=iid, state=state))
        if got != "break" and how == "Button":           # what Tk does with a plain click
            t.selection_set(iid)
        app._show_ticks(t)
        return got
    boxes = lambda: [i for i in ids if t.boxes[i] == on]
    app._show_ticks(t)
    assert t.selection() == (ids[0],) and boxes() == [] and set(t.boxes.values()) == {off}                 # that one is only on show beside the list
    assert click(ids[1]) == "break" and boxes() == [ids[1]] and t.selection() == (ids[1],)
    assert click(ids[0]) == "break" and boxes() == ids[:2] and app.v_status.get().startswith("2 picked. Right-click one of them to ")
    assert click(ids[0], how="Double") == "break" and boxes() == [ids[1]] and app.v_status.get() == ""      # a second quick click: off again
    # elsewhere in the row it's as before, and Shift+click is Tk's
    assert click(ids[0], "name") is None and boxes() == [ids[0]] and click(ids[1], state=1) is None
    # the box above them: all, or none
    t.headings["~tick"]["command"]()
    app._show_ticks(t)
    assert boxes() == list(ids) and t.headings["~tick"]["text"] == on
    t.headings["~tick"]["command"]()
    app._show_ticks(t)
    assert boxes() == [] and t.headings["~tick"]["text"] == off
    # filled again: what's ticked stays ticked
    click(ids[1])
    app._fill_inv()
    app._show_ticks(t)
    assert boxes() == [ids[1]]
    # a table for one at a time has none, nor has the one under Trade Chat's cards
    assert "~tick" not in app.planner.crack_tree.cget("displaycolumns") and "~tick" not in app.chat_items.cget("displaycolumns")


def item_page(gui, monkeypatch, page, mine=True):
    """The app with a made-up inventory and prices, on Sets, Mods or Arcanes."""
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO
    core._write_json(core.DE_ITEMS_FILE, {"qty": INV_INFO["qty"]})
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time())
    price = lambda p, n=9, **k: {"steady": p, "n_steady": n, "ts_steady": time.time(), "split": True, **k}
    core.save_cache("pc", {"kronen_prime_set": price(100.4, trend=5), "kronen_prime_blade": price(20), "kronen_prime_handle": price(10.2),
                           "aeolak_set": price(30), "aeolak_barrel_blueprint": price(12), "aeolak_stock_blueprint": price(22),
                           "serration": price(2.4, max={"steady": 46, "n_steady": 3, "trend": -8}, max_rank=10),
                           "arcane_energize": price(8, max={"steady": 200, "n_steady": 5, "trend": 1}, max_rank=5)})
    asked = []
    monkeypatch.setattr(core, "fetch_trade_prices", lambda items, platform, *a: asked.append([i["slug"] for i in items]))
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app._inv_open_page(page, mine)
    app._fill_inv()
    return app, asked


def save_days(key, avgs, last=20000, sold=4):
    core.record_price_history("pc", {key: {last - i: (a, a + 1, sold, a, a) for i, a in enumerate(reversed(avgs))}})


def test_sets_show_parts_and_past_prices_beside_the_list(gui, monkeypatch, data_dir):
    # d, Dec 23: "do the sets not have price history too? those should get history and graphs if possible"
    app, asked = item_page(gui, monkeypatch, "Sets")
    t, pane = app.inv_trees["Sets"], app.item_panes["Sets"]
    assert t.selection() == ("kronen_prime_set",) and pane.row["slug"] == "kronen_prime_set"                 # the first one, at once
    text = pane.text.get("1.0", "end")
    assert "2 full sets  ·  built  ·  mastered  ·  2 spare, 201p" in text
    assert "Blade\t4/2\t20p" in text and "Handle\t5/2\t10p" in text and "All parts\t\t60p" in text and "40p more than its parts" in text
    assert "100p" in pane.graph.cv.texts() and "60p as parts" in pane.graph.cv.texts()
    # no history saved: asked for once, for the item (a mod's ranks are kept apart that way)
    for _ in range(50):
        if asked:
            break
        time.sleep(0.01)
    assert asked == [["kronen_prime_set"]]
    save_days("kronen_prime_set", [90, 95, 100])
    save_days("kronen_prime_blade", [20, 21, 22])
    save_days("kronen_prime_handle", [10, 11, 12])
    app.q.put(("history_ready", "kronen_prime_set"))
    run_queue(app)
    g = pane.graph
    assert g._second() == [(19998 * core.DAY, 60), (19999 * core.DAY, 64), (20000 * core.DAY, 68)]
    pts, X, _y, _x0, _x1, py0, _y1 = g._plot
    g._hover(types.SimpleNamespace(x=X(pts[1][0]), y=py0 + 5))
    assert any(s and "95p   parts 64p   4 sold" in s for s in g.cv.texts())
    # the pane has these, so the list has room for the rest; the × gives them back
    assert "ducats" not in t._show and "missing" in t._show
    pane.close()
    app._item_picked("Sets")
    assert pane.closed and not t.selection() and "ducats" in t._show
    app._fill_inv()
    assert pane.closed and not t.selection()
    t.selection_set((t.get_children("aeolak_set")[0],))                                                      # a part in an opened set
    app._item_picked("Sets")
    assert not pane.closed and pane.row["slug"] == "aeolak_set" and "You need 1 more part, about 22p." in pane.text.get("1.0", "end")
    app._fill_inv()
    assert pane.row["slug"] == "aeolak_set"                                                                  # it stays there
    app.v_inv_find.set("no such set")
    assert pane.row is None


def test_all_sets_have_their_parts_price(gui, monkeypatch, data_dir):
    app, _asked = item_page(gui, monkeypatch, "Sets", mine=False)
    core.save_my_items({}, time.time())
    app._inv_items = {}
    monkeypatch.setattr(app, "check_aleca_dat", lambda **k: None)
    rows = app._inv_all_rows()
    assert [(p["need"], p["have"]) for p in rows["kronen_prime_set"]["parts"]] == [(2, 0), (2, 0)]
    v = core.item_values(rows["kronen_prime_set"], core.load_cache("pc"))
    assert v["parts_total"] == 60.4 and "sell_as" not in v                                                   # (it said 0)
    assert core.item_values(rows["ash_prime_set"], core.load_cache("pc"))["parts_total"] is None or not rows["ash_prime_set"]["parts"]
    # Check prices doesn't look up the parts of sets you have nothing of
    got = []
    monkeypatch.setattr(app, "_run_inv_prices", lambda shown: got.extend(shown))
    app._inv_items = {"kronen_prime_blade": {**rows["kronen_prime_blade"], "have": 1}}
    app._inv_check_prices()
    app.worker.join(timeout=10)
    assert {r["slug"] for r in got} >= {"kronen_prime_set", "aeolak_set"} and [r["slug"] for r in got if r["parts"]] == ["kronen_prime_set"]


def test_mods_pane_has_a_graph_per_rank(gui, monkeypatch, data_dir):
    app, _asked = item_page(gui, monkeypatch, "Mods")
    save_days("serration#0", [2, 3])
    save_days("serration#10", [40, 44, 46])
    pane = app.item_panes["Mods"]
    pane.graph.again()
    g, text = pane.graph, pane.text.get("1.0", "end")
    assert "You have 301  ·  1 in a build  ·  300 R0 spare" in text and "Unranked\t300\t2.5p" in text and "R10 (max)\t1\t46p" in text
    assert g._top() and "46p" in g.cv.texts() and "R10 price" in g.cv.texts() and [q[1] for q in g._history()] == [40, 44, 46]
    g.pick_rank(False)
    assert "2.5p" in g.cv.texts() and "unranked price" in g.cv.texts() and [q[1] for q in g._history()] == [2, 3]
    assert "ranks" not in app.inv_trees["Mods"]._show


def test_sets_mods_and_arcanes_as_cards(gui, monkeypatch, data_dir):
    # d, Dec 23: "would be good to have a card option instead of list"
    app, _asked = item_page(gui, monkeypatch, "Sets")
    app.set_item_view("Sets", "Cards")
    app._fill_inv()
    cards = app._item_cards["Sets"]
    texts = cards.cv.texts()
    assert {"Kronen Prime", "100p", "2 full sets  ·  built  ·  mastered", "60p as parts", "2 spare, 201p", "+5% in 2 wk"} <= set(texts)
    assert "1 of 2 parts  ·  built" in texts and "22p to finish it" in texts
    assert app.v_card_sort.get() == "Price"
    app._inv_open_page("Mods", True)
    app.set_item_view("Mods", "Cards")
    app._fill_inv()
    assert {"Serration", "46p", "300× R0, 1× R10  ·  1 in a build", "R0 2.5p  ·  R10 46p"} <= set(app._item_cards["Mods"].cv.texts())
    cards.draw()                                                                    # its rows aren't loaded now: nothing to draw, no error
    assert not [x for x in cards.cv.texts() if x]
    app._inv_open_page("Arcanes", True)
    app._fill_inv()
    assert app._item_view("Arcanes") == "Cards" and app.item_panes["Arcanes"].row["slug"] == "arcane_energize"


def test_ctrl_click_leaves_out_the_row_picked_for_you(gui, monkeypatch, data_dir):
    app, _asked = item_page(gui, monkeypatch, "Sets")
    app.set_item_view("Sets", "Cards")
    app._fill_inv()
    t, cards = app.inv_trees["Sets"], app._item_cards["Sets"]
    assert t.selection() == ("kronen_prime_set",)
    cards.choose("aeolak_set", "add")
    assert t.selection() == ["aeolak_set"] or t.selection() == ("aeolak_set",)
    cards.choose("kronen_prime_set", "add")
    assert set(t.selection()) == {"aeolak_set", "kronen_prime_set"}


def test_riven_card_says_what_its_prices_are(gui, monkeypatch, data_dir):
    # d, Dec 23: "this shows the trash price like it's the price of the riven"
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    have = [{**r, "price": ask, "listed": bool(ask), "low": {"low": 29}} for r, ask in zip(core.rivens_you_have(), (1500, None, None))]
    monkeypatch.setattr(core, "rivens_you_have", lambda: have)
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    app.set_item_view("Rivens", "Cards")
    app._fill_inv()
    texts = [x for x in app._item_cards["Rivens"].cv.texts() if x]
    assert texts.count("1,500p") == texts.count("you ask") + texts.count("ask") == 1      # the big one is yours, or there's none
    assert "29p" not in texts
    assert sum(x.startswith("trash price 29p") for x in texts) == len(have)
    cards = app._item_cards["Rivens"]
    cards.choose(next(iter(cards.places)))
    texts = [x for x in cards.cv.texts() if x]
    assert sum("29p" in x for x in texts) == len(have) and sum(x.endswith(" trash price 29p") for x in texts) == 1          # (on the open card, over its lines)
    # d: "can we add a symbol for the polarity in the top right"; its name shows under the mouse
    cards = app._item_cards["Rivens"]
    says = [t for _kind, _at, o in cards.cv.items.values() for t in o["tags"] if t.startswith("say:") and t[4:] != gui.TICK_SAY]
    assert sorted(says) == sorted("say:" + r["polarity"] for r in have if r["polarity"]) and says
    cards.cv.canvasy, (x, y) = (lambda y: 0), next(iter(cards.places.values()))
    cards.cv.gettags = lambda tag: ("say:Naramon", "current")
    cards._say(types.SimpleNamespace(x=x + 5, y=y + 5, x_root=0, y_root=0))
    assert cards.tip_text == "Naramon" and cards.tip is not None
    cards._draw_view()
    assert cards.tip is None and gui.polarity_picture(app, "Other", "#ffffff") is None
    # d: "sort by riven? what does that mean, alphabetical?", "instead of "spares only" say "unequipped only""
    names = lambda: [app.inv_trees["Rivens"].set(i, "name") for i in app._item_cards["Rivens"].places]
    app.v_card_sort.set("Name (A to Z)")
    app._sort_cards()
    assert app.v_card_sort.get() == "Name (A to Z)" and names() == sorted(names(), key=str.lower)
    app._sort_cards(turn=True)
    assert app.v_card_sort.get() == "Name (Z to A)" and names() == sorted(names(), key=str.lower, reverse=True)
    app._sort_cards(turn=True)
    assert app.v_card_sort.get() == "Name (A to Z)"
    assert {"Trash price", "Goes for", "What you ask"} <= set(app.cb_card_sort.cget("values"))
    app._inv_boxes["fold"].button.cget("command")()
    assert app._inv_boxes["unequipped"] in app.inv_bar.items and app._inv_boxes["spares"] not in app.inv_bar.items
    have[0]["equipped"], have[1]["equipped"], have[2]["equipped"] = True, False, False
    app.v_inv_spares.set(True)
    assert len(names()) == 2 and have[0]["name"] not in names()


def test_mods_sort_by_price_or_how_many(gui, monkeypatch, data_dir):
    # d, Dec 23: "the sort by options are a bit vague [...] which single mod is worth the most plat (r0 plat or r10 plat). or which mod is
    # worth the most with all my duplicates combined (add up all the duplicates), or sort by duplicate count"
    app, _asked = item_page(gui, monkeypatch, "Mods")
    app._fill_inv()
    cards, sorts = app._item_cards["Mods"], app.CARD_SORTS["Mods"]
    assert app.v_card_sort.get() == sorts["max"] and cards.on and len(set(sorts.values())) == len(sorts) and "spare" not in sorts

    def by(col):
        if col not in sorts:                                                          # (a column of the list)
            app._sort(app.inv_trees["Mods"], col, True)
            return cards.cv.texts()
        app.v_card_sort.set(sorts[col])
        app._sort_cards()
        assert app.v_card_sort.get() == sorts[col]
        return cards.cv.texts()
    r, v = app._inv_rows["serration"]
    assert (v["one"], v["one_rank"], r["have"]) == (46, 10, 301) and v["total"] == 300 * 2.4 + 46
    assert {"46p", "R10"} <= set(by("name")) and {"2.5p", "R0"} <= set(by("price")) and {"46p", "R10"} <= set(by("max"))
    assert not {"one", "total"} & {*sorts, *app.inv_trees["Mods"]._col_ids, *app.inv_trees["Sets"]._col_ids}     # (d, Jan 1: no totals, no best copy)
    assert "9 sold a week" in by("sold") and "766p" not in cards.cv.texts()
    text = app.item_panes["Mods"].text.get("1.0", "end")
    assert "766p" not in text and "300 R0 spare, 720p" in text
    # sorted by a rank you have none of: grey, and it says so
    r["ranks"], r["have"] = {0: 3}, 3
    assert "no R10" in by("max") and "3× R0  ·  1 in a build" in cards.cv.texts() and "no R0" not in by("price")
    # one without ranks (a veiled riven): its one price, and it isn't sorted last for that
    r["max_rank"], v["max"], v["one"], v["one_rank"] = None, None, v["price"], None
    with monkeypatch.context() as only:
        only.setattr(app, "_inv_shown", lambda *a: [(r, v)])
        app._fill_inv()
    assert app.inv_trees["Mods"].set("serration", "max") == "2.4" and "2.5p" in cards.cv.texts() and not any("no R" in x for x in cards.cv.texts())
    # the lowest first where that's the best, and the sets with nothing to finish after those
    app._inv_open_page("Sets", True)
    app._fill_inv()
    app.v_card_sort.set("Cheapest to finish")
    app._sort_cards()
    t = app.inv_trees["Sets"]
    left = [t.set(i, "missing") for i in t.get_children("")]
    assert app.b_card_sort.cget("text") == "▲" and left[0] == "22" and left[-1] == ""
    app._inv_open_page("Rivens", True)                                               # none here, but the box has its own list's names
    assert app.v_card_sort.get() == "Name (A to Z)" and "Trash price" in app.cb_card_sort.cget("values")


def test_the_rank_buttons_stay_while_you_read_the_graph(gui, monkeypatch, data_dir):
    # d, Dec 23: "i didnt even see the option to switch the graphs", "can you make the buttons stand out more"
    app, _asked = item_page(gui, monkeypatch, "Mods")
    save_days("serration#0", [2, 3])
    save_days("serration#10", [40, 44, 46])
    g = app.item_panes["Mods"].graph
    g.again()
    assert {"Unranked", "R10 (max)", "R10 price"} <= set(g.cv.texts())
    pts, X, _y, _x0, _x1, py0, _y1 = g._plot
    g._hover(types.SimpleNamespace(x=X(pts[1][0]), y=py0 + 5))
    assert {"Unranked", "R10 (max)"} <= set(g.cv.texts())


def test_adding_a_good_riven_roll(gui, monkeypatch, data_dir):
    # d, Dec 23: "Could you add a way to add specific riven rolls to the rating"
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    t, pane = app.inv_trees["Rivens"], app.roll_pane
    text = lambda: pane.text.get("1.0", "end")
    t.selection_set(t.get_children("")[:1])
    app._show_riven_graph()
    r = pane.riven
    menu = []
    monkeypatch.setattr(gui.tk, "Menu", lambda *a, **k: types.SimpleNamespace(add_command=lambda **k: menu.append(k["label"]), add_separator=lambda: None, tk_popup=lambda x, y: None))
    pane.edit_menu()
    assert menu == ["Add your own roll\u2026", "Harmless negatives\u2026", "Add builds from Best in Slots\u2026"] and app._inv_boxes["rate"] not in app.inv_bar.items
    d = app.open_my_rolls(r)
    assert [v.get() for v in d.v_pos][:len(r["pos"])] == [x["stat"] for x in r["pos"]] and d.at is None       # the clicked riven's roll
    d.v_rank.set("God")
    d.save()
    rate = lambda: next(t.set(i, "rate") for i in t.get_children("") if t.set(i, "name") == r["name"])
    assert rate() == "God" and "Yours, God" in pane_says(pane) and "Get the sheet" in text()
    menu.clear()
    pane.edit_menu()
    assert menu[0] == "Your own rolls\u2026"
    assert app._inv_boxes["rate"] in app.inv_bar.items
    app.v_riven_rate.set("God")
    assert len(t.get_children("")) == 1
    app.v_riven_rate.set(app.RIVEN_ANY["rate"])
    app._sort(t, "rate", False)
    assert t.set(t.get_children("")[0], "rate") == "God"
    # the same positives again: no second one; change it, take it away, put it back
    d.fill(None, d.rolls[0])
    d.save()
    assert len(core.load_my_rolls()[r["weapon"]]) == 1 and "already" in d.lbl_say.cget("text")
    d.fill(0)
    d.v_rank.set("Good")
    d.save()
    assert rate() == "Good" and len(d.rolls) == 1
    d.remove(0)
    assert rate() == "" and not core.load_my_rolls()
    d.save()
    assert rate() == "Good"
    d.fill(None)
    d.v_pos[0].set("Damage")
    d.save()
    assert "2 or 3" in d.lbl_say.cget("text") and len(d.rolls) == 1
    d.close()
    assert app.rolls_dlg is None and app.open_my_rolls(r).at == 0                               # it's yours already: change it


def test_builds_in_the_riven_pane(gui, data_dir, monkeypatch):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    r = core.rivens_you_have()[0]
    core._write_json(core.RIVEN_BUILDS_FILE, {"weapons": {r["weapon"]: [
        {"name": "other", "general": True, "rolls": [{"pos": ["Heat", "Cold"], "gain": 50}]},
        {"name": "odd", "pick": {"pos": [["Gas"], ["Slash", "Viral"]], "neg": ["Zoom"]}, "note": "With Bane", "rolls": [{"pos": ["Heat", "Cold"], "gain": 50}]},
        {"name": "fits", "general": True, "rolls": [{"pos": [x["stat"] for x in r["pos"]], "gain": 200}, {"pos": ["Heat", "Cold"], "gain": 50}]}]}})
    app = gui.App()
    tips = []
    monkeypatch.setattr(gui, "Tooltip", lambda widget, text, **k: tips.append(text))
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    t = app.inv_trees["Rivens"]
    t.selection_set((next(i for i in t.get_children("") if app._inv_rows[i][0]["name"] == r["name"]),))
    app._show_riven_graph()
    pane = app.roll_pane
    drawn = [w.texts() for w in pane.parts if "Required" in (w.texts() or ())]
    assert [x[0] for x in drawn] == ["Fits", "Other", "Odd"] and "Yours: 100% of the best DPS" in drawn[0] and not any("%" in x for x in drawn[1] + drawn[2])
    # d, Dec 31: "I think the % damage added can be removed. just list them in order"
    assert "Most DPS" not in drawn[0] and drawn[0][drawn[0].index("2."):] == ["2.", "Heat", "Cold"]
    assert {"Gas", "Slash", "Viral", "Zoom", "Harmless"} <= set(drawn[2]) and "Harmless" not in drawn[1] and drawn[2][drawn[2].index("Most DPS"):] == ["Most DPS", "1.", "Heat", "Cold"]
    # d: "can we make it clear that it's the BIS server build"
    assert "Best in Slots server builds\tTheir Discord\n" in pane.text.get("1.0", "end") and "With Bane\n" in pane.text.get("1.0", "end")
    # d: "if we don't have the build for any of the builds, say so ... so they don't think they should use the other build"
    states = lambda: [str(w.cget("state")) for w in pane.parts if w.cget("text") == "Show build"]
    assert states() == ["disabled"] * 3 and tips.count("Build not available, check the BIS server") >= 3 and not pane.buttons
    monkeypatch.setattr(app, "_get_effects", lambda *a: None)
    core.set_build(r["weapon"], "fits", pick={"pos": [["Heat"], ["Cold"]], "neg": ["Zoom"]}, mods={"mods": ["Vital Sense", core.RIVEN_SPOT, "Crack Shot R2"], "exilus": "", "arcane": "Cascadia Flare", "evolutions": "II.1"})
    app.my_rolls_changed()
    build = lambda: next(b for b in pane._rating()["builds"] if b["mods"])
    says = lambda: [button.cget("text") for _b, button in pane.buttons]
    assert says() == ["Show build"] and states() == ["normal", "disabled", "disabled"]
    pane.show_build(build())
    win = app.build_win
    assert says() == ["Hide build"]
    assert win.build["name"] == "fits" and win.build["mods"]["arcane"] == "Cascadia Flare"
    win.draw()
    win.follow("Hek", [])                                                                       # another riven, without a build: it stays open and says so
    assert app.build_win is win and win.build is None
    win.draw()
    pane.show(r)
    assert win.build["name"] == "fits"
    pane.show_build(build())                                                                    # the same button again: closed
    assert app.build_win is None and says() == ["Show build"]
    assert t.set(t.selection()[0], "rate") in ("God", "Top")


def test_adding_builds_from_files(gui, data_dir, monkeypatch, tmp_path):
    from test_core import BUILD_CSV
    monkeypatch.setattr(core, "load_riven_kinds", lambda *a, **k: {"Sobek": "Shotgun"})
    app = gui.App()
    dlg = app.open_builds()
    paths = [str(tmp_path / n) for n in ("sobek_slam.csv", "what.csv")]
    for path in paths:
        with open(path, "w", newline="") as f:
            f.write(BUILD_CSV)
    monkeypatch.setattr(gui.filedialog, "askopenfilenames", lambda **k: paths, raising=False)
    dlg.pick()
    for _ in range(400):
        run_queue(app)
        if "Reading" not in dlg.lbl_say.cget("text"):
            break
        threading.Event().wait(0.005)
    assert "Added Sobek: Slam." in dlg.lbl_say.cget("text") and "Left out what.csv" in dlg.lbl_say.cget("text")
    (row,) = dlg.tree.get_children("")
    dlg.count()
    assert "Pick a build" in dlg.lbl_say.cget("text")
    dlg.tree.selection_set((row,))
    dlg.count()
    build = lambda: core.load_riven_builds()["Sobek"][0]
    assert build()["general"] and dlg.tree.set(dlg.tree.get_children("")[0], "general") == "yes"
    dlg.tree.selection_set(dlg.tree.get_children(""))
    dlg.picked()
    dlg.v_pick.set("ms, luck")
    dlg.save()
    assert "Don't know" in dlg.lbl_say.cget("text") and build()["pick"] is None
    dlg.v_pick.set("ms, cold/heat, -zoom")
    dlg.v_note.set(" with  Bane ")
    dlg.v_mods.set("Vital Sense, riven")
    dlg.save()
    assert build()["pick"] == {"pos": [["Multishot"], ["Cold", "Heat"]], "neg": ["Zoom"]} and build()["note"] == "with Bane"
    assert build()["mods"]["mods"] == ["Vital Sense", core.RIVEN_SPOT] and "no mod called Vital Sense" in dlg.lbl_say.cget("text")      # (no list of them here)
    dlg.tree.selection_set(dlg.tree.get_children(""))
    dlg.picked()
    assert dlg.v_pick.get() == "ms, cold/heat, -z" and dlg.v_name.get() == "Slam" and dlg.v_mods.get() == "Vital Sense, Riven"
    asked = []
    monkeypatch.setattr(gui.messagebox, "askyesno", lambda *a, **k: asked.append(a[1]) or len(asked) == 2, raising=False)
    found = {("Sobek", "Slam 2"): {"neg": [], "rolls": [{"pos": ["Heat", "Cold"], "gain": 9}]}}
    dlg.added((found, [], []))
    assert len(core.load_riven_builds()["Sobek"]) == 2                                          # No = both stay
    core.set_build("Sobek", "Slam 2")
    dlg.added((found, [], []))
    assert len(asked) == 2 and [b["name"] for b in core.load_riven_builds()["Sobek"]] == ["Slam 2"] and "Check if their roll" in dlg.lbl_say.cget("text")
    dlg.tree.selection_set(dlg.tree.get_children(""))
    dlg.remove()
    assert core.load_riven_builds() == {} and not dlg.tree.get_children("")
    dlg.close()
    assert app.builds_dlg is None


# ---------- listing on warframe.market ----------

def entry(text=""):
    """A box to type in (the fake tkinter's keeps nothing)."""
    e = types.SimpleNamespace(text=text, focus_set=lambda: None)
    e.get, e.delete = lambda: e.text, lambda a, b=None: setattr(e, "text", "")
    return e


def settle(app):
    """Let the threads of App.market_work finish, and handle what they bring."""
    for _ in range(200):
        run_queue(app)
        if not any(t.name == "warframe.market account" for t in threading.enumerate()) and app.q.empty():
            return
        threading.Event().wait(0.005)                    # (time.sleep does nothing in these tests)
    raise AssertionError("still busy")


def market_page(gui, monkeypatch, market, page="Mods", sign_in=True):
    from test_core import INV_CATALOGUE
    open(core.LISTING_ON_FILE, "w").close()
    for it in INV_CATALOGUE:
        monkeypatch.setitem(it, "id", "id-" + it["slug"])
    app, _asked = item_page(gui, monkeypatch, page)
    app._data["platform"] = "pc"
    if sign_in:
        app.set_market(core.market_sign_in(market.EMAIL, market.PASSWORD))
        market.asked.clear()
    return app


def test_sell_asks_you_to_sign_in_first(gui, monkeypatch, market, data_dir):
    app = market_page(gui, monkeypatch, market, sign_in=False)
    d = app.open_listing("serration")
    assert isinstance(d, gui.SignInDialog) and market.asked == []
    d.e_email, d.e_password = entry(market.EMAIL), entry("wrong")
    d.sign_in()
    assert d.e_password.text == "" and d.b_go.cget("state") == "disabled"               # gone from the box as soon as it's sent
    d.sign_in()                                                                         # a second press does nothing
    settle(app)
    assert len(market.asked) == 1 and "Wrong email or password" in d.lbl_say.cget("text") and app.market is None and app.list_dlg is None
    d.e_password = entry(market.PASSWORD)
    d.sign_in()
    settle(app)
    assert app.market.name == "tenno." and core.load_settings()["wfm_user"] == "tenno." and core._test_credentials == {}
    assert isinstance(app.list_dlg, gui.ListingDialog) and app.list_dlg.mine == []
    # nothing the window or the app holds has the password
    assert market.PASSWORD not in str(vars(d)) + str(vars(app))
    # cancelled while it was on its way: signed out again
    app.set_market(None)
    d = app.open_listing("serration")
    d.e_email, d.e_password = entry(market.EMAIL), entry(market.PASSWORD)
    d.sign_in()
    d.close()
    settle(app)
    assert app.market is None and market.ended


def test_listing_a_mod_from_its_card(gui, monkeypatch, market, data_dir):
    app = market_page(gui, monkeypatch, market)
    cards = app._item_cards["Mods"]
    assert "Sell…" in cards.cv.texts()
    cards.cv.canvasy, (x, y) = (lambda y: 0), cards.places["serration"]
    cards.cv.gettags = lambda tag: ("sell:serration", "say:x", "current")
    cards._click(types.SimpleNamespace(x=x + 5, y=y + 5, x_root=0, y_root=0))
    w = app.list_dlg
    assert w.b_go.cget("state") == "disabled"                                           # until it's known what's up already
    settle(app)
    assert [p for _m, p, _b in market.asked] == ["/v2/orders/my"]                       # opening it lists nothing
    assert w.kind() == {"rank": 0} and w.v_price.get() == "2" and w.b_go.cget("text") == "List it for 2p"      # the spares, not the one in a build
    w.v_kind["rank"].set("R10 (max), you have 1")
    assert w.v_price.get() == "46" and w.b_go.cget("text") == "List it for 46p"
    # a price like a slip takes a second press
    w.v_price.set("5")
    w.go()
    assert w.b_go.cget("text") == "Yes, list it for 5p" and "way under the 46p" in w.lbl_say.cget("text")
    w.v_price.set("50")
    w.v_count.set("2")
    assert "1 of these isn't ready yet, you still have to rank it up." in w.lbl_say.cget("text") and w.b_go.cget("text") == "List 2 for 50p each"
    w.v_count.set("400")
    assert "You only have 1 and can rank up 300 more." in w.lbl_say.cget("text") and w.lbl_have.cget("text") == "you have 1, can rank up 300 more"
    w.v_count.set("1")
    w.go()
    w.go()                                                                              # twice pressed is still one listing
    settle(app)
    assert market.orders == [{"itemId": "id-serration", "type": "sell", "platinum": 50, "quantity": 1, "visible": True, "rank": 10, "id": "o0"}]
    assert w.lbl_say.cget("text") == "Listed for 50p." and w.b_go.cget("state") == "disabled" and w.b_go.cget("text") == "Save the change"
    assert "Edit listing…" in cards.cv.texts() and core.load_my_listings()["items"][0]["price"] == 50
    # change it, then take it down
    w.v_price.set("48")
    assert w.b_go.cget("state") == "normal"
    w.go()
    settle(app)
    assert market.orders[0]["platinum"] == 48 and len(market.orders) == 1
    now = [100.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    w.take_down()
    w.take_down()                                                                       # it can't be undone: asks once, a double click doesn't answer
    assert w.b_down.cget("text") == "Yes, take it down" and "You can't undo that" in w.lbl_say.cget("text") and not w.busy
    w.v_price.set("47")
    assert w.b_down.cget("text") == "Take it down"                                      # something else first: it asks again
    w.take_down()
    now[0] += 1
    w.take_down()
    settle(app)
    assert market.orders == [] and "Taken down" in w.lbl_say.cget("text") and "Edit listing…" not in cards.cv.texts()
    w.close()
    assert app.list_dlg is None


def test_a_double_click_doesnt_get_past_the_low_price_question(gui, monkeypatch, market, data_dir):
    app = market_page(gui, monkeypatch, market)
    w = app.open_listing("serration")
    settle(app)
    now = [100.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    w.v_kind["rank"].set("R10 (max), you have 1")
    w.v_price.set("5")
    for _ in range(5):                                                                  # a double click, or Enter held down
        w.go()
        now[0] += 0.3
    assert market.bodies("POST", "/v2/order") == [] and not w.busy and w.b_go.cget("text") == "Yes, list it for 5p"
    now[0] += 1
    w.go()
    settle(app)
    assert [b["platinum"] for b in market.bodies("POST", "/v2/order")] == [5]


def test_opened_again_while_its_still_being_listed(gui, monkeypatch, market, data_dir):
    """Closed right after the click and opened again: the new window waits for the first one, so it knows it's up."""
    app = market_page(gui, monkeypatch, market)
    w = app.open_listing("serration")
    settle(app)
    sending, go_on, real = threading.Event(), threading.Event(), market.answer

    def slow(req, method, path, body):
        if (method, path) == ("POST", "/v2/order"):
            sending.set()
            assert go_on.wait(10)
        return real(req, method, path, body)
    monkeypatch.setattr(market, "answer", slow)
    w.go()
    assert sending.wait(10)
    w.close()
    again, asked = app.open_listing("serration"), len(market.asked)
    threading.Event().wait(0.1)
    run_queue(app)
    assert len(market.asked) == asked and again.b_go.cget("state") == "disabled"        # it hasn't looked yet, and can't list
    go_on.set()
    settle(app)
    assert len(market.orders) == 1 and again.there["id"] == "o0" and again.b_go.cget("text") == "Save the change"


def test_an_answer_that_got_lost_never_lists_twice(gui, monkeypatch, market, data_dir):
    app = market_page(gui, monkeypatch, market)
    w = app.open_listing("serration")
    settle(app)
    market.fail["POST", "/v2/order"] = "lost"
    w.go()
    settle(app)
    assert len(market.orders) == 1 and "didn't answer" in w.lbl_say.cget("text") and w.b_go.cget("text") == "Save the change"      # it found it
    w.take_down()
    w.down_at -= 1
    w.take_down()
    settle(app)
    # not even the look afterwards works: the button looks again first, it doesn't list
    market.fail.update({("POST", "/v2/order"): "lost", ("GET", "/v2/orders/my"): TimeoutError()})
    w.go()
    settle(app)
    assert w.b_go.cget("text") == "Look again"
    w.go()
    settle(app)
    assert len(market.bodies("POST", "/v2/order")) == 2 and len(market.orders) == 1 and w.there["id"] == market.orders[0]["id"]


def test_a_sign_in_that_ended_asks_again(gui, monkeypatch, market, data_dir):
    app = market_page(gui, monkeypatch, market)
    w = app.open_listing("serration")
    settle(app)
    asked = []
    monkeypatch.setattr(gui, "SignInDialog", lambda *a: asked.append(a))
    market.ended = True
    w.go()
    settle(app)
    assert market.orders == [] and app.market is None and len(asked) == 1 and w.b_go.cget("text") == "Sign in…"


def test_listing_a_riven_from_the_app(gui, monkeypatch, market, data_dir):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    open(core.LISTING_ON_FILE, "w").close()
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    lows = core.rivens_you_have()
    monkeypatch.setattr(core, "load_riven_lows", lambda: {r["weapon"]: {"low": 29} for r in lows})
    monkeypatch.setattr(core, "market_riven_weapons", lambda platform: [
        {"slug": core.riven_slug(r["weapon"]), "i18n": {"en": {"name": r["weapon"]}}} for r in lows])
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE, "platform": "pc"}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    app.set_market(core.market_sign_in(market.EMAIL, market.PASSWORD))
    iid = lambda name: next(i for i, (r, _v) in app._inv_rows.items() if r["name"].startswith(name))
    w = app.open_listing(iid("Sobek"))
    settle(app)
    assert w.v_price.get() == "" and w.b_go.cget("state") == "disabled" and "Trash Sobek" in w.lbl_price.cget("text")      # no price made up for you
    w.v_price.set("20")
    w.go()
    assert w.b_go.cget("text") == "Yes, list it for 20p" and market.auctions == []
    w.v_price.set("450")
    w.go()
    settle(app)
    sent = market.auctions[0]
    assert (sent["starting_price"], sent["buyout_price"], sent["item"]["name"], len(sent["item"]["attributes"])) == (450, 450, "crita-acrican", 4)
    assert w.lbl_say.cget("text") == "Listed for 450p." and w.b_go.cget("state") == "disabled"
    assert next(r["price"] for r in core.rivens_you_have() if r["name"] == "Sobek Crita-acrican") == 450
    texts = app._item_cards["Rivens"].cv.texts()
    assert "Listed…" in texts and "450p" in texts
    opened = []
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    w.open_profile()
    settle(app)
    assert opened == ["https://warframe.market/profile/tenno-1234"]                     # not the one of a player whose address is your name
    # it's up already: this app can't change it
    w = app.open_listing(iid("Sobek"))
    settle(app)
    assert w.b_go.cget("state") == "disabled" and "already" in w.lbl_say.cget("text") and len(market.auctions) == 1
    # one with a stat the app doesn't know isn't listed at all
    w = app.open_listing(iid("Gram"))
    settle(app)
    assert "the stat Brand New Stat" in w.lbl_say.cget("text") and w.b_go.cget("state") == "disabled"


def test_without_the_file_nothing_offers_to_sign_in(gui, monkeypatch, market, data_dir):
    app = market_page(gui, monkeypatch, market, sign_in=False)
    d = gui.SettingsDialog(app)
    assert d.lbl_market.cget("text") == "Not signed in"
    os.remove(core.LISTING_ON_FILE)
    app._fill_inv()
    assert "Sell…" not in app._item_cards["Mods"].cv.texts() and app.open_listing("serration") is None
    assert "lbl_market" not in vars(gui.SettingsDialog(app)) and market.asked == []


def test_signing_out_in_settings(gui, monkeypatch, market, data_dir):
    app = market_page(gui, monkeypatch, market, sign_in=False)
    app.set_market(core.market_sign_in(market.EMAIL, market.PASSWORD, keep=True))
    d = gui.SettingsDialog(app)
    d.winfo_exists = lambda: True
    assert d.lbl_market.cget("text") == "Signed in as tenno."
    d.b_market.cget("command")()
    settle(app)
    assert app.market is None and market.ended and core._test_credentials == {} and d.lbl_market.cget("text") == "Not signed in"


# ---------- trades from Warframe's own log ----------

def _read_log(app):
    app.check_game_log()
    deadline = time.time() + 10
    while app._log_busy and time.time() < deadline:
        time.sleep(0.01)
    run_queue(app)


def test_trades_from_the_games_log_show_without_alecaframe(gui):
    from test_core import LOG_BEGAN, _log_head, _log_trade, _write_log
    app = gui.App()
    _write_log(_log_head())
    _read_log(app)                                                  # the item list isn't there yet: nothing's read, so nothing's lost
    assert app._game_log.at == 0
    app._preload()
    run_queue(app)
    open_page(app, "Trades")
    changed = []
    app._stock_changed = lambda: changed.append(1)
    _write_log(_log_trade(100, ["Akstiletto Prime Barrel"], ["Platinum x 40"]), "ab")
    _read_log(app)
    assert [(t["ts"] - LOG_BEGAN, t["plat_in"]) for t in app._stats["trades"]] == [(100, 40)] and changed == [1]
    assert app.v_status.get() == "Read 1 trade from Warframe's log (+40p)."
    _read_log(app)
    assert changed == [1]

    app.cfg["log_trades"] = False
    _write_log(_log_trade(200, ["Akstiletto Prime Barrel"], ["Platinum x 50"]), "ab")
    _read_log(app)
    assert len(app._stats["trades"]) == 1                           # turned off in Settings


def test_a_log_that_cant_be_read_is_said_once(gui):
    from test_core import _log_head, _log_trade, _write_log
    app = gui.App()
    app._preload()
    run_queue(app)
    app.v_status.set("")
    _read_log(app)
    assert app.v_status.get() == ""                                 # no game on this PC: not a word
    odd = lambda at: _log_trade(at, ["A"], ["Platinum x 5"]).replace("and will receive from", "and gets from")
    _write_log(_log_head() + odd(10))
    _read_log(app)
    assert "Couldn't read a trade in Warframe's log" in app.v_status.get()
    app.v_status.set("")
    _write_log(odd(60), "ab")
    _read_log(app)
    assert app.v_status.get() == "" and not app._log_busy


def test_settings_turn_the_games_log_off(gui):
    app = gui.App()
    dlg = gui.SettingsDialog(app)
    assert dlg.v_log.get() is True
    dlg.v_log.set(False)
    dlg.save()
    assert app.cfg["log_trades"] is False


def sell_days(gui):
    """Made-up prices: Serration used to go for 20p at R0 and goes for 40p now, the Kronen Prime Set is cheap."""
    last = int(time.time() // core.DAY) - 1
    core._save_weeks({"serration#0": {last - 7 * k: (20, 20, 50) for k in range(2, 100)}})
    save_days("serration#0", [40] * 10, last=last, sold=9)
    save_days("kronen_prime_set", [150] * 300 + [100] * 14, last=last, sold=9)
    cache = core.load_cache("pc")
    cache["serration"].update(steady=40, n_steady=60)
    core.save_cache("pc", cache)


def sells(app):
    """Wait for the thread of App._sells, and handle what it brings."""
    for _ in range(400):
        run_queue(app)
        if app._sell_for and app._sell_known and not any(t.name == "good to sell" for t in threading.enumerate()) and app.q.empty():
            return
        threading.Event().wait(0.005)
    raise AssertionError("still busy")


def test_mods_show_whats_good_to_sell_now(gui, monkeypatch, data_dir):
    # d, Dec 23: "can you add a sort that shows things that are at their all time high price? or whatever you can think to show
    # the stuff I should sell"
    app, _asked = item_page(gui, monkeypatch, "Mods")
    sell_days(gui)
    t, cards = app.inv_trees["Mods"], app._item_cards["Mods"]
    app._fill_inv()
    assert "sell" not in t._show
    assert gui.SELL not in app.cb_card_sort.cget("values")                          # the tick does that (d, Dec 24: "too many options")
    app._sort(t, "sell", True)
    sells(app)
    assert t.get_children("") and {"highest in a year, usually 20p", "40p", "R0"} <= set(cards.cv.texts()) and "sell" in t._show
    assert t.set("serration", "sell") == "R0: highest in a year (+20p)"
    assert "Good to sell now: R0: highest in a year, 20p over its usual 20p" in app.item_panes["Mods"].text.get("1.0", "end")
    assert "40p" in app.item_panes["Mods"].graph.cv.texts()                          # the graph is the R0 one, that's the one to sell
    # sorted by something else again: gone
    app.v_card_sort.set(app.CARD_SORTS["Mods"]["max"])
    app._sort_cards()
    assert "highest in a year, usually 20p" not in cards.cv.texts() and "sell" not in t._show


def test_the_good_to_sell_tick_leaves_the_rest_out_and_puts_the_sort_back(gui, monkeypatch, data_dir):
    # d, Dec 23: "that can be for the other tabs too"
    app, _asked = item_page(gui, monkeypatch, "Mods")
    sell_days(gui)
    app._fill_inv()
    before = app._last_sort.get(str(app.inv_trees["Mods"]))
    app.v_inv_good.set(True)
    app._good_ticked()
    sells(app)
    assert app.inv_trees["Mods"].get_children("") == ["serration"] and app.v_card_sort.get() == gui.SELL
    app.v_inv_good.set(False)
    app._good_ticked()
    assert app._last_sort.get(str(app.inv_trees["Mods"]))[0] == (before or ("max",))[0]
    # each page keeps its own tick, and says so when there's nothing
    app._inv_open_page("Sets", True)
    app._fill_inv()
    t = app.inv_trees["Sets"]
    assert not app.v_inv_good.get() and t.get_children("")
    app.v_inv_good.set(True)
    app._good_ticked()
    sells(app)
    assert t.get_children("") == [] and "Nothing here is good to sell right now" in t._empty.cget("text")
    app.v_inv_good.set(False)
    app._good_ticked()
    t.selection_set("kronen_prime_set")
    app._inv_open_page("Mods", True)
    app._inv_open_page("Sets", True)
    app._fill_inv()
    assert "Low now: 33% under its usual 150p" in app.item_panes["Sets"].text.get("1.0", "end")


def test_a_set_projected_to_go_up_says_hold(gui, monkeypatch, data_dir):
    # d, Dec 24, with the Xaku Prime Set under Good to sell now: "I should hold"
    app, _asked = item_page(gui, monkeypatch, "Sets")
    save_days("kronen_prime_set", [80] * 300 + [100] * 14, last=int(time.time() // core.DAY) - 1, sold=9)
    app._sell_for = None                                                             # (new past prices: work it out again)
    t, pane, guess = app.inv_trees["Sets"], app.item_panes["Sets"], []
    monkeypatch.setattr(core, "long_term", lambda slug, *a, **k: guess[0] if guess and slug == "kronen_prime_set" else None)
    app.v_inv_good.set(True)
    app._good_ticked()
    sells(app)
    assert t.get_children("") == ["kronen_prime_set"] and "Good to sell now: highest in" in pane.text.get("1.0", "end")
    guess.append({"ahead": {90: None, 180: {"price": 120, "low": 95, "high": 140, "when": "late June"}}, "why": "vaulted Dec 9", "more": "They climb."})
    app._fill_inv()
    assert t.get_children("") == [] and "1 to hold, projected to go up" in app.lbl_inv_total.cget("text")
    app.v_inv_good.set(False)
    app._good_ticked()
    t.selection_set("kronen_prime_set")
    app._item_picked("Sets")
    text = pane.text.get("1.0", "end")
    assert "Hold: projected to go up, about 120p by late June\nHighest in" in text and "Good to sell" not in text
    assert "to hold" not in app.lbl_inv_total.cget("text")


def test_whats_past_its_top_comes_after_whats_at_it(gui):
    order = lambda top, over, good=True: gui.App._sell_order({"good": good, "top": top, "over": over, "pct": 40})
    assert order(True, 2) > order(False, 50) > order(False, 3) > order(False, 99, good=False) > gui.App._sell_order(None)


def test_relics_good_to_sell_whatever_their_parts_are_worth(gui, monkeypatch, data_dir):
    core.save_inventory_text("Lith G1 x9\nAxi A1 x9\n")
    last = int(time.time() // core.DAY) - 1
    core.record_price_history("pc", {"lith_g1_relic": {last - d: ((16 if d < 14 else 8,) * 2 + (9, 1, 99)) for d in range(500)}})
    app = gui.App()
    app.go("Relics")
    app.v_threshold.set(45)
    app.start()
    run(app)
    assert "Lith G1" not in app.mine.get_children("")                                # its best part is worth less than your minimum
    app.v_mine_good.set(True)
    app._good_ticked()
    sells(app)
    assert app.mine.get_children("") == ["Lith G1"] and app.mine.set("Lith G1", "sell").startswith("16p, highest in a year (+8p)")
    app.v_mine_good.set(False)
    app._good_ticked()
    assert "sell" not in app.mine._show and "Lith G1" not in app.mine.get_children("")


def test_rivens_good_to_sell(gui, monkeypatch, data_dir):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    lows, today = core.rivens_you_have(), int(time.time() // core.DAY)
    monkeypatch.setattr(core, "load_riven_lows", lambda: {r["weapon"]: {"low": 40, "slug": core.riven_slug(r["weapon"])} for r in lows})
    sold = [(today - 7 * k, 40 if k < 2 else 20) for k in range(40)][::-1]
    monkeypatch.setattr(core, "riven_history", lambda slug: {"trash": [], "sold": sold if slug == "sobek" else []})
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE, "platform": "pc"}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    n = len(app._inv_rows)
    app.v_inv_good.set(True)
    app._good_ticked()
    assert n > 1 and [r["weapon"] for r, _v in app._inv_rows.values()] == ["Sobek"]
    assert any("highest in" in text for text in app._item_cards["Rivens"].cv.texts())


def test_clicking_a_mods_picture_shows_what_it_does(gui, monkeypatch, data_dir):
    # d, Dec 23: "I should be able to click on the picture of a mod/arcane to see what it does. / here I can't actually see any of the text"
    app, _asked = item_page(gui, monkeypatch, "Mods")
    cards, pane, tree = app._item_cards["Mods"], app.item_panes["Mods"], app.inv_trees["Mods"]
    monkeypatch.setattr(core, "load_item_effects", lambda age: False)
    listed = []
    monkeypatch.setattr(app, "open_listing", listed.append)
    row = app._inv_rows["serration"][0]
    core._write_json(core.EFFECTS_FILE, {"ts": time.time(), "items": {row["item"].get("gameRef") or "x": [
        "Serration", [f"+{15 * n}% Damage" for n in range(1, 12)]]}})
    assert "What it does" not in pane.text.get("1.0", "end")
    app.q.put(("effects_ready",))                                                        # they came in
    run_queue(app)
    text = pane.text.get("1.0", "end")
    assert "What it does at R10\n+165% Damage\nUnranked: +15%\n" in text
    cards.cv.canvasy, (x, y) = (lambda y: 0), cards.places["serration"]
    at = lambda dx, dy: types.SimpleNamespace(x=x + dx, y=y + dy, x_root=0, y_root=0)
    cards.cv.gettags = lambda tag: ()
    cards._say(at(44, 50))
    assert cards.tip_text == "See what it does" and cards.cv.count("oval", "magnifier")
    cards._say(at(150, 50))
    assert cards.tip_text is None and not cards.cv.count("oval", "magnifier")
    cards._click(at(150, 50))                                                            # not the picture
    assert app._look is None and tree.selection() == ("serration",)
    cards._click(at(44, 50))
    view = app._look
    assert view.row["slug"] == "serration" and tree.selection() == ("serration",) and not listed
    text = view.text.get("1.0", "end")
    assert "At max rank, R10\n+165% Damage\n" in text and all(f"R{n}\t" in text for n in range(11)) and "+75%" in text
    cards._say(at(44, 50))
    assert cards.tip_text is None                                                        # it's under the big one
    view._outside(types.SimpleNamespace(x=5, y=5))
    assert view.row
    view._outside(types.SimpleNamespace(x=-5, y=5))                                      # a click beside it
    assert view.row is None and tree.selection() == ("serration",)
    app.look_at(row)
    view._binds["<Escape>"](None)
    assert view.row is None
    app.look_at({"tab": "Sets", "item": row["item"]})
    assert view.row is None


def test_a_picture_without_a_known_effect_says_so(gui, monkeypatch, data_dir):
    app, _asked = item_page(gui, monkeypatch, "Arcanes")
    ages = []
    monkeypatch.setattr(app, "_get_effects", lambda age: ages.append(age))
    app._effects_busy = True
    app.look_at(app._inv_rows["arcane_energize"][0])
    assert ages == [core.DAY] and "Looking up what it does" in app._look.text.get("1.0", "end")          # maybe it's new
    app._effects_busy = False
    app._effects_landed()
    assert "Couldn't find what this one does" in app._look.text.get("1.0", "end")


def test_new_windows_are_drawn_before_they_show(gui, monkeypatch, data_dir):
    # d, Dec 23: "it opens up but it looks like the window flashes in full screen, then minimizes"
    app, _asked = item_page(gui, monkeypatch, "Mods")
    core._write_json(core.EFFECTS_FILE, {"ts": time.time(), "items": {"/Mods/Serration": ["Serration", [f"+{n}% Damage" for n in range(1, 12)]]}})
    put = []
    monkeypatch.setattr(gui.LookView, "place", lambda self, **k: put.append(k), raising=False)
    monkeypatch.setattr(app, "winfo_width", lambda: 1900, raising=False)
    monkeypatch.setattr(app, "winfo_height", lambda: 1000, raising=False)
    row = app._inv_rows["serration"][0]
    app.look_at(row)
    seen = [k for k in put if k["relx"] == 0.5]
    assert len(put) == 3 and all(k["x"] < -k["width"] for k in put[:2]) and len(seen) == 1 and put[-1] is seen[0]
    assert (seen[0]["width"], seen[0]["height"]) == app._look.size and seen[0]["height"] < 500
    app._look.place_it()                                                                 # its picture came in: it stays where it is
    assert len(put) == 3
    app._look.close()
    app.look_at(row)
    assert len(put) == 6 and put[-1] == seen[0]                                          # the second time too
    # the other windows: their first place on Windows is off the screen, their second one is final
    places = []
    win = types.SimpleNamespace(geometry=places.append, update_idletasks=lambda: None, winfo_reqwidth=lambda: 400, winfo_width=lambda: 1,
                                winfo_reqheight=lambda: 200, winfo_height=lambda: 1, master=app)
    monkeypatch.setattr(gui, "dark_titlebar", lambda w, dark: places.append("title bar"))
    monkeypatch.setattr(gui, "work_area", lambda x, y, w: (0, 0, 1920, 1040))
    monkeypatch.setattr(gui.sys, "platform", "win32")
    gui.show_window(win, 30, 40)
    gui.show_window(win)
    assert places == ["+-20000+-20000", "title bar", "+30+40", "+-20000+-20000", "title bar", "+750+400"]


def test_the_big_picture_opens_with_its_picture(gui, monkeypatch, data_dir):
    # d, Dec 23: "the mod picture itself now appears small when the window first comes up, then gets bigger to the correct size"
    app, _asked = item_page(gui, monkeypatch, "Mods")
    row = app._inv_rows["serration"][0]
    row["item"]["i18n"]["en"].update(icon="big.webp", thumb="small.webp")
    art, later, small, big = app.art, [], gui.tk.PhotoImage(), gui.tk.PhotoImage()
    monkeypatch.setattr(app, "after", lambda ms, fn: later.append(fn))
    monkeypatch.setattr(art, "_want", lambda rel, first=False: None)
    art.photos.update({("small.webp", s): small for s in (1, 2, 5)})
    app.look_at(row)
    view = app._look
    app.look_at(row)                                                                     # a second click changes nothing
    assert view.row is None and len(later) == 1                                          # nothing shows before it's here
    later.pop()()
    assert view.row is None and len(later) == 1
    art.photos["big.webp", 1] = big
    later.pop()()
    pictures = lambda: [v[2]["image"] for v in view.cv.items.values() if v[0] == "image"]
    assert view.row is row and pictures() == [big] and not later
    view.close()
    app.look_at(row)                                                                     # it's on the PC now: at once
    assert view.row is row and not later
    view.close()
    # a slow one: the window opens with room for it, not with the small one
    del art.photos["big.webp", 1]
    monkeypatch.setattr(view, "WAIT", -1)
    app.look_at(row)
    assert view.row is row and pictures() == []
    art.photos["big.webp", 1] = big
    app._art_landed()
    assert pictures() == [big]
    view.close()
    del art.photos["big.webp", 1]                                                        # there is none: the small one has to do
    art.failed.add("big.webp")
    app.look_at(row)
    assert pictures() == [small]


def pane_says(pane):
    """Everything under the tabs of a riven's pane: its words, and what's drawn between them."""
    return "\n".join([pane.text.get("1.0", "end"), *(str(x) for w in pane.parts for x in w.texts() or ())])


def drawn_at_once(gui, monkeypatch, art=True):
    """Cards are drawn on the spot, and this says which artwork was asked for."""
    asked = []
    monkeypatch.setattr(core, "card_art", lambda rel, size: asked.append(rel) or (bytes(size * size * 4) if art else None))
    monkeypatch.setattr(gui, "text_width", lambda widget, text, font: 7 * len(text))
    monkeypatch.setattr(gui.LookView, "WAIT", -1)
    monkeypatch.setattr(gui.threading, "Thread", lambda target, args=(), daemon=None, **k: types.SimpleNamespace(start=lambda: target(*args)))
    return asked


def view_words(view):
    return [v[2]["text"] for v in view.cv.items.values() if v[0] == "text"]


def test_a_mod_opens_as_a_card_like_in_the_game(gui, monkeypatch, data_dir):
    # d, Dec 23: "yes do mods and rivens"
    app, _asked = item_page(gui, monkeypatch, "Mods")
    row = app._inv_rows["serration"][0]
    path = row["item"].get("gameRef") or "x"
    core._write_json(core.EFFECTS_FILE, {"ts": time.time(), "items": {path: ["Serration", [f"+{15 * n}% Damage" for n in range(1, 12)]]},
                                         "cards": {path: ["Uncommon", "Madurai", 4, 10, "RIFLE", "/Serration.jpg", None]}})
    asked = drawn_at_once(gui, monkeypatch)
    app.look_at(row)
    run_queue(app)
    view = app._look
    pictures = lambda: [v for v in view.cv.items.values() if v[0] == "image"]
    assert asked == ["/Serration.jpg"] and len(pictures()) == 1
    assert view_words(view) == [t for t in ("Serration", "+165% Damage", "RIFLE", "14") for _ in range(2)]                  # (with a shadow)
    view.close()
    app.look_at(row)
    assert len(asked) == 1 and len(pictures()) == 1                                      # it's kept
    view.close()
    # a drop-down list has the keyboard: tkinter raises a KeyError for those
    monkeypatch.setattr(app, "focus_get", lambda: {}["popdown"])
    app.look_at(row)
    assert view.row is row
    view.close()
    # its artwork can't be had: warframe.market's picture, without the card's words
    app.drawn_cards = gui.DrawnCards(app)
    asked = drawn_at_once(gui, monkeypatch, art=False)
    app.look_at(row)
    run_queue(app)
    assert asked and "RIFLE" not in view_words(view)


def test_a_riven_as_a_card(gui, monkeypatch, data_dir):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app.inv_nb.select(app.INV_TABS.index("Rivens"))
    app._fill_inv()
    drawn_at_once(gui, monkeypatch, art=False)                                           # (the frame does without its mark)
    riven = app._inv_rows["r0"][0]
    app.look_at(riven)
    run_queue(app)
    view = app._look
    words, text = " ".join(dict.fromkeys(view_words(view))), view.text.get("1.0", "end")
    assert view.row is riven and [v for v in view.cv.items.values() if v[0] == "image"]
    assert riven["weapon"] in words and f"MR {riven['mr']}" in words and "+48.9% Attack Speed" in words
    assert riven["name"] in text and all("\t{}\t{}\t{}\n".format(x["grade"].replace("-", "\u2212"), *x["text"].split(" ", 1)) in text
                                       for x in riven["pos"] + riven["neg"] if x["text"] != x["stat"])
    view._binds["<Escape>"](None)
    assert view.row is None


def test_sets_and_prime_parts_say_what_they_may_go_for_later(gui, monkeypatch, data_dir):
    """The In 6 months column, the lines on the card and in the pane, and sorting by it."""
    day = int(time.time() // core.DAY)
    monkeypatch.setattr(core, "track_primes", lambda *a, **k: {"released": {}, "vaulted": {"ash": day - 20}, "left": {}})
    monkeypatch.setattr(core, "inv_vaulted", lambda *a: {"ash_prime_set": True, "ash_prime_systems_blueprint": True})
    core.save_cache("pc", {"ash_prime_set": {"steady": 100, "ts_steady": time.time(), "n_steady": 50},
                           "ash_prime_systems_blueprint": {"steady": 50, "ts_steady": time.time(), "n_steady": 50},
                           "akstiletto_prime_barrel": {"steady": 60, "ts_steady": time.time(), "n_steady": 50}})
    app = gui.App()
    app.cfg["aleca_dat"] = True
    core.save_my_items({"ash_prime_set": {"have": 1, "owned": 1, "complete": 1}, "ash_prime_systems_blueprint": {"have": 2}}, time.time())
    app._preload()
    run_queue(app)
    app.v_threshold.set(10)
    open_page(app, "Prime Parts", mine=False)
    app._show_saved_parts()
    assert app.parts.rows["ash_prime_systems_blueprint"]["later"] == "can't tell"             # a part: 3 months only
    assert app.parts.rows["akstiletto_prime_barrel"]["later"] == "can't tell"
    g = app.long_term("ash_prime_systems_blueprint", 50, True)
    assert g["ahead"][90] and core.long_lines(g)[1] == "In 6 months: can't tell"
    open_page(app, "Sets", mine=True)
    app._fill_inv()
    tree = app.inv_trees["Sets"]
    assert tree.rows["ash_prime_set"]["later"] == "145p (+45%)"
    app._sort(tree, "later", True)
    assert app._card_sorted("Sets") == "later" and app.v_card_sort.get() == "Likely change in 6 months"
    # d, Dec 24: "I want this projected price to be built into the graph too. maybe an option to enable projected price?"
    core.record_price_history("pc", {"ash_prime_set": {day - 1 - i: (100 + i, 100, 9, 90, 110) for i in range(30)}})
    app._item_picked("Sets")
    g, cv = app.item_panes["Sets"].graph, app.item_panes["Sets"].graph.cv
    g.again()
    assert {"Projected price", "Now", "145p"} <= set(cv.texts()) and cv.count("polygon", "projected") == 1
    pts, X, _y, _x0, px1, py0, _y1 = g._plot
    assert X(pts[-1][0]) < px1 - 100 and X(g._ahead[-1][0]) == px1
    g._hover(types.SimpleNamespace(x=px1, y=py0 + 5))
    assert any("about 145p" in (s or "") for s in cv.texts()) and "Projected price" not in cv.texts()
    app.show_projected(False)
    assert app.cfg["graph_ahead"] is False and "145p" not in cv.texts() and "Projected price" in cv.texts() and g._plot[1](pts[-1][0]) == px1
    # d, Dec 24: "confusing that there's the option on some and not others. maybe say there's no projected price?"
    with monkeypatch.context() as m:
        m.setattr(app, "long_term", lambda *a: None)
        g.draw()
        assert gui.NOT_PROJECTED in cv.texts() and "Projected price" not in cv.texts()
    app.cfg["platform"] = "ps4"                                                               # only tried on PC prices
    assert app.long_term("ash_prime_set", 100, True) is None


def test_insights_page(gui, web, monkeypatch, data_dir):
    # d, Dec 24: "can we add an insights tab too. market conditions are a very good thing to know"
    soon = {"from": 1799348400.0, "until": 1801767600.0, "frames": ["zephyr"], "primes": {"zephyr", "kronen"}}
    monkeypatch.setattr(core, "varzia_next", lambda now=None: soon)
    line = [(1.7e9 + k * 7 * core.DAY, 110 - k) for k in range(11)]
    kinds = {k: {"change": {7: 0.0, 30: -5.4, 90: None}, "line": line if k == "Prime sets" else line[-1:]} for k in core.MARKET_KINDS}
    monkeypatch.setattr(core, "market", lambda cat, now=None: {"day": 20000, "kinds": kinds, "news": [("Ash can be farmed", 20000, -16.0, 0.0)], "season": []})
    app = gui.App()
    app._data = {"catalogue": core.fetch_catalogue("pc"), "contents": {}}
    app.go("Insights")
    for t in threading.enumerate():
        if t.name == "market":
            t.join(5)
    run_queue(app)
    page = app.insights
    assert page.view() == "Prices" and "costs 5% less than a month ago" in page.lead.cget("text")
    assert "Ash can be farmed" in page.why.cget("text") and "Varzia sells Zephyr" in page.why.cget("text")
    assert {"−5% in 30 days", "? in 90 days"} <= set(page.tiles.cv.texts())
    assert "Prime sets: higher or lower than now" in page.graph.texts() and "now" in page.graph.texts()
    page._hover(types.SimpleNamespace(x=0, y=0))
    assert any("10% higher than now" in (s or "") for s in page.graph.texts())
    page._pick("Mods")                                                               # too few prices for a graph: none, and no error
    assert page.graph.texts() == []
    checked = []
    monkeypatch.setattr(app, "_check_all", lambda: checked.append(1))
    app.start()
    app.worker.join(5)
    assert checked == [1]                                                            # Check prices works from here too


def test_set_flips_and_what_varzia_sells_next(gui, monkeypatch, data_dir):
    # d, Dec 24, on sets that sell for more than their parts: "it'd be good to have an actual place for it though. add it", and "yes" to a
    # warning for anything Varzia is about to sell
    soon = {"from": 1799348400.0, "until": 1801767600.0, "frames": ["zephyr"], "primes": {"zephyr", "kronen"}}
    monkeypatch.setattr(core, "varzia_next", lambda now=None: soon)
    app, _asked = item_page(gui, monkeypatch, "Sets")
    cache = core.load_cache("pc")
    for slug in ("kronen_prime_set", "kronen_prime_blade", "kronen_prime_handle"):
        cache[slug]["n_steady"] = 40
    core.save_cache("pc", cache)
    app._data = {**app._data, "contents": {}}
    app.go("Deals")                                                       # (d, Dec 25: "Move set flips to deals")
    app.set_view("Deals", "Set flips")
    page = app.deals.set_flips
    assert "Set flips" not in gui.INSIGHT_VIEWS and app.deals.export()[2] == "set_flips.csv" and not app.deals.on_screen()
    assert page.tree.get_children("") == ["kronen_prime_set"] and page.tree.set("kronen_prime_set", "gain") == "40p"
    assert page.parts.cget("text").startswith("Kronen Prime: 2× Blade 20p") and "Buy the parts" in app.lbl_tip.cget("text")
    monkeypatch.setattr(page.tree, "identify_row", lambda y: "kronen_prime_set")
    page.open(types.SimpleNamespace(y=5))
    page = app.insights
    assert app._page() == "Sets" and not app._is_mine("Sets") and app.inv_trees["Sets"].selection() == ("kronen_prime_set",)
    # a set can't be in the Prime parts list of Trade Chat, so it goes to Custom messages
    app._data["platform"] = "pc"
    app._row_menu(app.deals.set_flips.tree, types.SimpleNamespace(x_root=0, y_root=0, y=0))
    app.row_menu.pick("Send all 1 shown to Post in chat…")
    assert app.v_chat_kind.get() == core.CUSTOM_KIND and app._chat_messages == ["[Kronen Prime]"]
    # Varzia: your spares of what she sells next
    for r in app._inv_items.values():
        if r["slug"].startswith("kronen"):
            r["vaulted"] = True
    app.go("Insights")
    app.set_view("Insights", "Varzia")
    assert "Zephyr" in page.next.cget("text") and "kronen_prime_blade" in page.soon_tree.get_children("")
    assert "worth" in page.next_note.cget("text") and app.cfg["insight"] == "Varzia"


def test_whats_good_to_sell_before_varzia_has_it(gui, monkeypatch, data_dir):
    soon = {"from": 1799348400.0, "until": 1801767600.0, "frames": ["zephyr"], "primes": {"zephyr", "kronen"}}
    app, _asked = item_page(gui, monkeypatch, "Sets")
    save_days("kronen_prime_set", [100] * 314, last=int(time.time() // core.DAY) - 1, sold=9)
    monkeypatch.setattr(core, "varzia_soon", lambda slug, vaulted, now=None: soon if slug.startswith("kronen") else None)
    app._sell_for = None
    app.v_inv_good.set(True)
    app._good_ticked()
    sells(app)
    text = app.item_panes["Sets"].text.get("1.0", "end")
    assert app.inv_trees["Sets"].get_children("") == ["kronen_prime_set"] and "Good to sell now: Varzia sells it from Jan 7" in text
    assert "17% cheaper" in text and "can't tell" not in text                       # said once, under Later


def test_how_projected_prices_turned_out(gui, web, monkeypatch, data_dir):
    day = int(time.time() // core.DAY)
    row = lambda slug, ago, days, price, guess, real=None: {"slug": slug, "day": day - ago, "days": days, "price": price, "guess": guess, "low": guess - 5,
                                                            "high": guess + 5, "why": "", "real": real}
    core._write_json(core.PROJECTIONS_FILE, {"rows": [row("ash_prime_set", 5, 180, 100, 120), row("ash_prime_set", 5, 90, 100, 110),
                                                      row("ash_prime_set", 100, 90, 80, 100, 99.0), row("soma_prime_barrel", 95, 90, 20, 30, 10.0),
                                                      row("ash_prime_set", 300, 90, 80, 100)]})          # no price was saved around its day: left out
    core.save_cache("pc", {"ash_prime_set": {"steady": 104, "ts_steady": time.time(), "n_steady": 50}})
    app = gui.App()
    app._data = {"catalogue": core.fetch_catalogue("pc"), "contents": {}}
    app.go("Insights")
    app.set_view("Insights", "Projections")
    t = app.insights.record_tree
    got = [tuple(t.set(i, c) for c in ("name", "guess", "real", "went")) for i in t.get_children("")]
    assert got == [("Soma Prime Barrel", "30p (25 to 35)", "10p", "67% off, wrong way"), ("Ash Prime Set", "100p (95 to 105)", "99p", "1% off, in range"),
                   ("Ash Prime Set", "110p (105 to 115)", "104p now", ""), ("Ash Prime Set", "120p (115 to 125)", "104p now", "")]
    assert app.insights.record.cget("text").startswith("2 projected prices came due, usually about 34% off. 1 went the way it said, 1 ended")
    app._sort(t, "due", True)
    assert t.set(t.get_children("")[0], "guess").startswith("120p")


def test_check_prices_saves_the_projected_prices(gui, web, monkeypatch, data_dir):
    saved = []
    monkeypatch.setattr(core, "save_projections", lambda cat, relics, cache, now=None: saved.append((bool(cat), bool(relics), "ash_prime_set" in cache)) or 2)
    app = gui.App()
    app.go("Insights")
    app.start()
    run(app)
    assert saved == [(True, True, True)]


# ---------------------------------------------------------------- d, Dec 24: "expand on the ideas i've given and see where you can add"

def rivens_app(gui, monkeypatch):
    """The app on Rivens with made-up ones, and warframe.market's list of riven weapons."""
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core._write_json(core.DE_ITEMS_FILE, RIVEN_INFO)
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    monkeypatch.setattr(core, "load_riven_kinds", lambda platform="pc", **k: {"Sobek": "Shotgun", "Hek": "Shotgun", "Gram": "Melee", "Gram Prime": "Melee"})
    monkeypatch.setattr(gui.threading, "Thread", lambda target, args=(), daemon=None, name=None: types.SimpleNamespace(start=lambda: target(*args)))
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app.inv_nb.select(app.INV_TABS.index("Rivens"))
    app._fill_inv()
    return app


def test_past_sales_slots_and_what_to_reroll(gui, monkeypatch, data_dir):
    # d, Dec 26: "Show past sales but only for similar rolls", "this can still show me which rivens to roll instead of keeping as is"
    from test_core import RIVEN_DAT, RIVEN_INFO, _sales_file
    rates = {"Sobek": "Decent", "Hek": "Unclear", "Gram": "Trash?"}
    monkeypatch.setattr(core, "riven_rating", lambda r, sheet: {"rank": rates[r["weapon"]], "why": "", "rolls": [], "roll": None})
    monkeypatch.setattr(core, "riven_rolls", lambda: {"weapons": {"Sobek": {}}})
    monkeypatch.setattr(core, "riven_harmless", lambda *a: frozenset(["Zoom", "Impact"]))
    with open(core.RIVEN_SALES_FILE, "wb") as f:
        f.write(_sales_file(20809, {"sobek": [[20800, 900, 5, [0, 1, 2], [3]], [20802, 300, 5, [2, 1, 0], [4]]]}, ("Crit Damage", "Multishot", "Crit Chance", "Zoom", "Impact")))
    drawn_at_once(gui, monkeypatch, art=False)
    app = rivens_app(gui, monkeypatch)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    assert app.lbl_inv_total.cget("text") == "3 rivens"                              # (how many slots isn't known)
    core.save_my_items({}, time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO), slots=4)
    app._fill_inv()
    assert app.lbl_inv_total.cget("text") == "3 rivens  \u00b7  1 slot left"
    core.save_my_items({}, time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO), slots=3)
    app._fill_inv()
    assert app.lbl_inv_total.cget("text") == "3 rivens  \u00b7  no slots left"
    row = {r["weapon"]: r for r, _v in app._inv_rows.values()}
    assert [bool(row[w]["reroll"]) for w in ("Sobek", "Hek", "Gram")] == [False, False, True]          # (Hek is in a build)
    # on the cards
    cards = app._item_cards["Rivens"]
    cards.draw()
    texts = [o["text"] for kind, _at, o in cards.cv.items.values() if kind == "text"]
    assert texts.count(gui.RIVEN_AGAIN) == texts.count("$") == 1                    # d, from three looks: "C small label"
    says = [t for kind, _at, o in cards.cv.items.values() if kind == "text" for t in o.get("tags") or () if t.startswith("say:")]
    assert "say:Same roll likely sold for 900p, a similar one for 300p." in says and any(t.startswith("say:Reroll it. ") for t in says)
    # what rolls like it go for, the same as on its card (d, Jan 1), and d: "How can I see which rivens have previous sales"
    goes = {"Sobek": {"low": 350, "middle": 600, "high": 950, "god": False}, "Hek": {"low": 40, "middle": 60, "high": 90, "god": False}}
    monkeypatch.setattr(core, "riven_range", lambda weapon, *a, **k: goes.get(weapon))
    app._fill_inv()
    t = app.inv_trees["Rivens"]
    sold = lambda: {app._inv_rows[i][0]["weapon"]: t.set(i, "sold") for i in t.get_children("")}
    assert sold()["Sobek"] == "350p to 950p $" and sold()["Hek"] == "40p to 90p" and "$" not in sold()["Gram"]
    app._sort(t, "sold", True)
    assert list(sold())[:2] == ["Sobek", "Hek"]
    app._riven_columns()                                                            # the one it's sorted by never makes room for the others
    assert "sold" not in t._give_way and "low" in t._give_way
    app._sort(t, "low", True)
    app._riven_columns()
    assert "sold" in t._give_way and "low" not in t._give_way
    app._sort(t, "sold", True)
    cards.draw()
    assert "goes for 350p to 950p" in [o["text"] for kind, _at, o in cards.cv.items.values() if kind == "text"]
    app.v_riven_past.set(True)
    assert list(sold()) == ["Sobek"] and app._inv_boxes["clear"] in app.inv_bar.items
    app._clear_riven_filters()
    assert len(sold()) == 3
    row = {r["weapon"]: r for r, _v in app._inv_rows.values()}
    # beside them
    pane = app.roll_pane
    app.set_item_view("Rivens", "List")
    pane.show(row["Gram"])
    assert "Reroll" in pane.top.texts()
    pane._over(types.SimpleNamespace(x_root=0, y_root=0), "reroll")
    assert pane.tip is not None
    pane.show(row["Sobek"])
    assert "Reroll" not in pane.top.texts()
    # only those
    app.v_riven_reroll.set(True)
    assert [r["weapon"] for r, _v in app._inv_rows.values()] == ["Gram"] and app._inv_boxes["clear"] in app.inv_bar.items
    app._clear_riven_filters()
    assert len(app._inv_rows) == 3 and not app.v_riven_reroll.get()


def test_your_reroll_tool_opens_from_rivens(gui, monkeypatch, tmp_path):
    # d, Dec 26: a button for the tool d has, "for now til we build one". Its name is only in a file on the PC
    app, starter = gui.App(), "Launch RollTool - Windows.cmd"
    shown = lambda: "_pack" in app.b_reroll_tool.__dict__
    places = lambda: [p.name for p in gui.all_places(app)]
    app.b_reroll_tool.pack_forget = lambda: app.b_reroll_tool.__dict__.pop("_pack", None)
    app.go("Rivens")
    assert app.reroll_tool is None and not shown() and "Reroll tool" not in places()          # who doesn't have it sees nothing of it
    with open(core.REROLL_TOOL_FILE, "w", encoding="utf-8") as f:
        f.write("RollTool\n")
    for folder, when in (("RollTool", 1000), ("RollTool (1)/RollTool", 2000)):
        path = tmp_path / "tools" / folder / starter
        path.parent.mkdir(parents=True)
        path.write_text("rem")
        os.utime(path, (when, when))
    app.go("Mods")
    app.go("Rivens")
    assert app.reroll_tool == str(path) and shown() and "Reroll tool" in places()             # the newest one
    started, window = [], [None]
    monkeypatch.setattr(gui.os, "startfile", started.append, raising=False)
    monkeypatch.setattr(gui, "reroll_tool_window", lambda: window[0])
    app.b_reroll_tool.cget("command")()
    assert started == [str(path)] and "Start OCR" in app.v_status.get()
    mine = tmp_path / "mine" / starter                                       # one of your tools goes first
    mine.parent.mkdir()
    mine.write_text("rem")
    app.cfg["launchers"] = [{"name": "Mine", "path": str(mine)}, {"name": "Gone", "path": str(tmp_path / "gone" / starter)}]
    path.unlink()
    app.b_reroll_tool.cget("command")()
    assert started[1:] == [str(mine)]
    monkeypatch.setattr(gui.os, "startfile", lambda p: (_ for _ in ()).throw(OSError("no")), raising=False)
    said = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *a, **k: said.append(a[1]))
    app.b_reroll_tool.cget("command")()
    assert "Couldn't start your reroll tool" in said[0]
    mine.unlink()
    app.cfg["launchers"], app.reroll_tool = [], None
    monkeypatch.setattr(core, "REROLL_TOOL_PLACES", ())
    app.b_reroll_tool.cget("command")()
    assert "isn't there anymore" in app.v_status.get() and not shown()


def test_calling_a_negative_harmless(gui, monkeypatch, data_dir):
    # d, Dec 26: "Can you add a way to add a neg to the harmless list (for that weapon only)"
    core.save_my_rolls("Sobek", [{"pos": ["Crit Damage", "Multishot", "Crit Chance"], "neg": [], "rank": "Top", "note": ""}])
    app = rivens_app(gui, monkeypatch)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    sobek = lambda: next(r for r, _v in app._inv_rows.values() if r["weapon"] == "Sobek")
    app.roll_pane.show(sobek())
    monkeypatch.setattr(core, "RIVEN_FINE_NEG", ("Impact",))
    menu = []
    monkeypatch.setattr(gui.tk, "Menu", lambda *a, **k: types.SimpleNamespace(add_command=lambda **k: menu.append(k["label"]), add_separator=lambda: None, tk_popup=lambda x, y: None))
    app.roll_pane.edit_menu()
    assert sobek()["rate"] == "Good" and "Harmless negatives\u2026" in menu          # -Zoom isn't one it knows: a tier lower
    dlg = app.open_harmless(sobek())
    known, zoom = dlg.ticks["Impact"], dlg.ticks["Zoom"]
    assert known[0].get() and str(known[1].cget("state")) == "disabled" and not zoom[0].get() and "Heat" not in dlg.ticks
    zoom[0].set(True)
    dlg.ticked("Zoom")
    assert core.load_my_negs() == {"Sobek": ["Zoom"]} and "is harmless on Sobek" in dlg.lbl_say.cget("text")
    assert sobek()["rate"] == "Top"                                                 # everywhere at once
    app.roll_pane.show(sobek(), core.riven_rolls())
    app.roll_pane.edit_menu()
    assert "Harmless negatives\u2026  (yours: Zoom)" in menu
    dlg = app.open_harmless(sobek())                                                # opened again: still ticked, and it can be taken back
    assert dlg.ticks["Zoom"][0].get() and str(dlg.ticks["Zoom"][1].cget("state")) == "normal"
    dlg.ticks["Zoom"][0].set(False)
    dlg.ticked("Zoom")
    assert core.load_my_negs() == {} and sobek()["rate"] == "Good"
    monkeypatch.setattr(core, "save_my_neg", lambda *a: (_ for _ in ()).throw(OSError("no room")))
    dlg.ticks["Zoom"][0].set(True)
    dlg.ticked("Zoom")
    assert "Not saved: no room" in dlg.lbl_say.cget("text") and not dlg.ticks["Zoom"][0].get()
    dlg.close()
    assert app.harmless_dlg is None


def test_the_rivens_you_sold_on_the_trades_page(gui, monkeypatch, data_dir):
    # d, Dec 26: "(maybe just show in history tab)"
    from test_core import RIVEN_DAT, RIVEN_INFO
    now, app = time.time(), rivens_app(gui, monkeypatch)
    app._data = {**app._data, "platform": "pc", "relic_data": [], "contents": {}}
    trade = lambda days, plat, *gave: {"ts": now - days * 86400, "user": "Someone", "plat_in": plat, "plat_out": 0, "gave": [(g, 1) for g in gave],
                                       "got": [(core.PLAT_PATH, plat)], "gave_ranks": None, "got_ranks": None}
    app._stats["trades"] = [trade(200, 900, core.AF_RIVEN + "Strun/Crita-satitis"), trade(9, 40, core.AF_RIVEN + "Lex/Satido"), trade(8, 60, "/R/Part"),
                            trade(2, 300, core.AF_RIVEN + "Sobek/Crita-acrican")]
    open_page(app, "Trades")
    app.set_trade_view(gui.TRADE_RIVENS)
    t = app.riven_sales
    rows = lambda: [(t.set(i, "name"), str(t.set(i, "price"))) for i in t.get_children("")]
    assert app.cfg["trade_view"] == gui.TRADE_RIVENS and app.lbl_tip.cget("text") == gui.TRADE_TIP_RIVENS
    assert rows() == [("Sobek Crita-acrican", "300"), ("Lex Satido", "40")] and t.set(t.get_children("")[1], "pos") == "Multishot + Cold"
    assert "neg" not in app._shown_cols(t) and "with" not in app._shown_cols(t)
    assert app.trade_sum.numbers == [("Rivens sold", "2"), ("Earned", "340p"), ("Usually", "170p"), ("Most", "300p")]
    app._best_days("All time")
    assert [n for n, _p in rows()] == ["Sobek Crita-acrican", "Lex Satido", "Strun Crita-satitis"] and app.b_best_days["All time"].cget("style") == "ScopeOn.TButton"
    app._sort(t, "when", False)
    assert [n for n, _p in rows()] == ["Strun Crita-satitis", "Lex Satido", "Sobek Crita-acrican"]
    # one that was still there at the last sync: its negative and rerolls too
    mine = core.inventory_rivens(RIVEN_DAT, RIVEN_INFO)
    core.save_my_items({}, now - 3 * 86400, mine)
    core.save_my_items({}, now, [r for r in mine if r["weapon"] != "Sobek"])
    app._stock_changed()
    sobek = next(i for i in t.get_children("") if t.set(i, "name").startswith("Sobek"))
    assert (t.set(sobek, "neg"), str(t.set(sobek, "rolls"))) == ("Zoom", "51") and "neg" in app._shown_cols(t)
    saved = []
    monkeypatch.setattr(app, "_export_rows", lambda *a: saved.append(a))
    app.export()
    assert saved[0][0][0] == "When" and len(saved[0][1]) == 3
    # by weapon: d, "allow for grouping but default is by date"
    app._stats["trades"].append(trade(1, 100, core.AF_RIVEN + "Lex/Satitis"))
    assert not app.v_sales_grouped.get()
    app.v_sales_grouped.set(True)
    app._sales_grouped()
    tops = [(t.set(i, "name"), str(t.set(i, "n")), str(t.set(i, "usual")), str(t.set(i, "total"))) for i in t.get_children("")]
    assert tops == [("Strun", "1", "900", "900"), ("Sobek", "1", "300", "300"), ("Lex", "2", "70", "140")] and core.load_settings()["gui"]["riven_sales_grouped"]
    assert [t.set(i, "name") for i in t.get_children(t.get_children("")[2])] == ["Lex Satitis", "Lex Satido"] and "when" not in app._shown_cols(t)
    app._sort(t, "last", False)
    assert [t.set(i, "name") for i in t.get_children("")] == ["Strun", "Sobek", "Lex"]
    app.export()
    assert saved[1][0][0] == "Riven" and len(saved[1][1]) == 4
    app.v_sales_grouped.set(False)
    app._sales_grouped()
    assert [t.set(i, "name") for i in t.get_children("")][0] == "Lex Satitis" and app._shown_cols(t)[0] == "when"
    app._stats["trades"] = []
    app._fill_trades()
    assert not t.get_children("") and app.trade_sum.numbers == []
    app.set_trade_view("Cards")
    assert app.lbl_tip.cget("text") == gui.PAGE_TIPS["Trades"]


def test_checking_a_riven_someone_sells(gui, monkeypatch, data_dir):
    from test_core import _sales_file
    with open(core.RIVEN_SALES_FILE, "wb") as f:
        f.write(_sales_file(20809, {"sobek": [[20800, 900, 5, [0, 1, 2], [3]], [20802, 300, 5, [2, 1, 0], [4]], [20801, 50, 5, [0, 1], []]]},
                            ("Crit Damage", "Multishot", "Crit Chance", "Zoom", "Impact")))
    core._write_json(core.RIVEN_LOWS_FILE, {"platform": "pc", "weapons": {"Sobek": {"low": 40, "ts": 1}}})
    app = rivens_app(gui, monkeypatch)
    mine = next(r for r in core.rivens_you_have() if r["weapon"] == "Sobek")
    dlg = app.open_check_riven()
    assert "Getting the list" in dlg.lbl_note.cget("text")
    run_queue(app)
    assert dlg.lbl_note.cget("text") == "Pick a weapon." and app.open_check_riven() is dlg and dlg.pane.riven is None
    dlg.v_weapon.set("sob")                                                       # a start only one has
    dlg.v_said.set(" ".join(x["text"] for x in mine["pos"]))
    assert [s.get() for s, _n in dlg.stats[:3]] == [x["stat"] for x in mine["pos"]] and dlg.stats[3][0].get() == "None"
    dlg.v_asked.set("350")
    dlg.check()
    assert dlg.pane.riven is None and "Check the number, and that every stat is in" in dlg.lbl_note.cget("text")          # its negative is missing
    dlg.v_said.set(" ".join(x["text"] for x in mine["pos"] + mine["neg"]))
    dlg.check()
    r = dlg.pane.riven
    assert (r["name"], [x["grade"] for x in r["pos"] + r["neg"]]) == (mine["name"], [x["grade"] for x in mine["pos"] + mine["neg"]])
    assert "Unrolled Sobek rivens go for about 40p." in dlg.lbl_say.cget("text") and "Same roll likely sold for 900p, a similar one for 300p." in dlg.lbl_say.cget("text")
    assert dlg.lbl_note.cget("text").startswith("Similar = the same positives, but another harmless negative")
    assert not app._can_list(r) and "Sell" not in " ".join(x or "" for x in dlg.pane.top.texts())                        # it isn't yours to sell
    assert dlg.pane.tabs() == ["Best rolls", "Prices"]                               # (no card beside it that has them)
    # another weapon: only its own stats stay
    dlg.v_weapon.set("Gram")
    assert dlg.kind == "Melee" and "Attack Speed" in dlg.cbs[0].cget("values") and "Multishot" not in dlg.cbs[0].cget("values")
    dlg.check()
    assert dlg.pane.riven is None
    dlg.clear()
    dlg.check()
    assert dlg.lbl_note.cget("text") == "Pick a weapon." and dlg.stats[3][0].get() == "None" and dlg.stats[0][0].get() == ""
    dlg.v_weapon.set("sobekk")
    dlg.check()
    assert "Which weapon?" in dlg.lbl_note.cget("text")
    dlg.close()
    assert app.check_dlg is None


def test_no_list_of_weapons_to_check_a_riven(gui, monkeypatch, data_dir):
    app = rivens_app(gui, monkeypatch)
    monkeypatch.setattr(core, "load_riven_kinds", lambda *a, **k: {})
    dlg = app.open_check_riven()
    run_queue(app)
    assert "Couldn't get the list" in dlg.lbl_note.cget("text")
    dlg.check()                                                                   # (nothing to check it with: no error)


def test_whats_worth_ranking_up(gui, monkeypatch, data_dir):
    app, _asked = item_page(gui, monkeypatch, "Mods")
    cache = core.load_cache("pc")
    cache["serration"]["max"].update(n_steady=40)
    cache["arcane_energize"]["max"].update(n_steady=40)
    core.save_cache("pc", cache)
    app._data["catalogue"] = [{**it, "tags": ["mod", "uncommon"]} if it["slug"] == "serration" else it for it in app._data["catalogue"]]
    app._data["contents"] = {}
    app._inv_items = None
    app.go("Planner")
    app.set_view("Planner", "Rank up")
    page = app.planner
    mods, arcanes = page.rank_tree, page.arcane_tree
    assert mods.get_children("") == ["serration"] and mods.set("serration", "gain") == "44p" and mods.set("serration", "have") == "300 R0"
    assert arcanes.set("arcane_energize", "gain") == "32p" and arcanes.set("arcane_energize", "have") == "5 of 21"
    mods.selection_set(("serration",))
    page._rank_picked(mods)
    assert "takes 20,460 Endo and 988k credits" in page.rank_say.cget("text").replace(".0k", "k")
    arcanes.selection_set(("arcane_energize",))
    page._rank_picked(arcanes)
    assert "You need 16 more, about 128p at R0 price." in page.rank_say.cget("text") and not mods.selection()
    assert page._spares_text({0: 14, 2: 1}) == "14 R0 + 1 R2" and page._spares_text({2: 1, 3: 2, 8: 1}) == "4 (R2 to R8)"
    app._inv_items = {}
    page._show_ranks(app._data)
    assert mods.get_children("") == [] and "Untick" in page.rank_tree._empty.cget("text")
    page.v_rank_mine.set(False)
    app.cfg["rank_mine"] = False
    page.show()
    assert mods.get_children("") == ["serration"]
    saved = []
    monkeypatch.setattr(app, "_export_table", lambda *a: saved.append(a))
    app.export()
    assert saved == [(page.rank_tree, gui.RANK_COLS, "rank_up.csv")]
    app._inv_items = None
    monkeypatch.setattr(mods, "identify_row", lambda y: "serration")
    page._open_rank(mods, types.SimpleNamespace(y=5))
    assert app._page() == "Mods" and app._is_mine("Mods") and app.v_inv_find.get() == "Serration"


def test_what_trash_prices_did_is_on_what_to_roll(gui, monkeypatch, data_dir):
    """d, Jan 1: "Yes do 10 and 11 too" (11: no rivens on Insights, its Last 30 days goes here)."""
    import gzip
    import json
    app = rivens_app(gui, monkeypatch)
    names = ("Mios", "Batoten", "Hek", "Laetum", "Lex")
    raw = gzip.compress(json.dumps({"format": 2, "day": 20000, "days": [19970, 20000], "weeks": [20000], "weapons": {n.lower(): {"asks": [now] * 3, "trash": [was, now], "sold": [None]} for n, now, was in
                                    zip(names, (10, 1450, 40, 240, 90), (5, 600, 90, 173, None))}}).encode())
    with open(core.RIVEN_DAY_FILE, "wb") as f:
        f.write(raw)
    monkeypatch.setattr(core, "riven_rolled_saved", lambda: (20815, {n.lower(): [(20815, 60, 100, 90, 900, 50)] for n in names}))
    monkeypatch.setattr(app, "_get_riven_kinds", lambda *a, **k: None)
    monkeypatch.setattr(app.what_to_roll.worker, "work", lambda *a: None)
    app._riven_kinds = dict.fromkeys(names, "Rifle")
    app.cfg["insight"] = "Rivens"                                                                   # the one that's gone was open last
    app.go("Insights")
    assert app.insights.view() == "Prices" and "Rivens" not in gui.INSIGHT_VIEWS
    app.go("What to roll")
    t = app.what_to_roll.tree
    app._apply_sort(t, "change", True, True)                                                        # d: "a lot of these percents are because the rivens are worth so little"
    assert [t.set(i, "change") for i in t.get_children("")] == ["+850p  (+142%)", "+67p  (+39%)", "+5p  (+100%)", "\u221250p  (\u221256%)", ""]
    assert gui.moved_text(0, 0) == "0p"


def test_rivens_for_sale_are_the_other_side_of_listings(gui):
    """d, Jan 1: "Yes do 10 and 11 too" (10: Contracts inside My listings, with a switch)."""
    app = gui.App()
    on = lambda here: [page for (at, page), b in app.b_sides.items() if at == here and b.cget("style") == "ScopeOn.TButton"]
    assert [b.cget("text") for b in app.b_sides.values()] == ["Items", "Rivens"] * 2 and on("Listings") == ["Listings"] and on("Contracts") == ["Contracts"]
    app.go("Listings")
    app.b_sides["Listings", "Contracts"].cget("command")()
    assert app._page() == "Contracts" and app.nav["Listings"].cget("style") == "TabOpen.TButton" and app.nav_groups["Market"].cget("style") == "NavOpen.TButton"
    assert app.lbl_tip.cget("text") == gui.PAGE_TIPS["Contracts"]
    app.go("Today")
    app.nav_groups["Market"].cget("command")()                                                      # the side you had open last
    assert app._page() == "Contracts"
    app.nav["Listings"].cget("command")()
    assert app._page() == "Listings"


def test_what_your_stuff_is_worth_and_the_plat_goal(gui, monkeypatch, data_dir):
    app, _asked = item_page(gui, monkeypatch, "Mods")
    app._note_worth()
    assert len(core.load_worth()) == 1
    app.go("Stats")
    app._set_stat("stat_page", "Worth")                                           # also without any stats from AlecaFrame
    page = app.stat_worth
    total = core.load_worth()[0]["total"]
    assert [t["id"] for t in app.worth_tiles.tiles] == ["stuff"] and app.worth_tiles.tiles[0]["number"] == f"{total:,}p" and total > 0
    assert any("from tomorrow" in (x or "") for x in page.cv.texts()) and "Worth the most" in page.cv.texts()
    now = time.time()
    core._write_json(core.WORTH_FILE, {"points": [{"ts": now - 86400 * n, "total": total + 10 * n, "plat": 5, "kinds": {}} for n in (40, 20, 1)]})
    app._stats = {"points": [{"ts": now - 86400 * n, "plat": 500 - 10 * n, "trades": 1} for n in range(30, 0, -1)], "trades": [], "mr": 9, "last_update": now}
    app._worth_at = None
    app._draw_stats()
    tiles = {t["id"]: t for t in app.worth_tiles.tiles}
    assert tiles["stuff"]["note"].startswith("▼") and tiles["Platinum"]["number"] == "490p" and tiles["goal"]["number"] == "Set one"
    assert len(page.spots) == 4
    x, y, *_ = page.spots[0]
    page._hover(types.SimpleNamespace(x=x, y=y))
    assert any(f"{total + 400:,}p" in (s or "") for s in page.cv.texts())
    app._worth_picked("goal")
    app.goal_dlg.v_goal.set("1,000 plat")
    app.goal_dlg.save()
    goal = {t["id"]: t for t in app.worth_tiles.tiles}["goal"]
    assert app.goal_dlg is None and app.cfg["plat_goal"] == 1000 and goal["number"] == "1,000p" and goal["note"].startswith("about ")
    app._worth_picked("goal")
    app.goal_dlg.save("")
    assert not app.cfg["plat_goal"]
    app._worth_picked("Platinum")
    assert app.v_stat_page.get() == "Graphs" and app.v_stat.get() == "Platinum"


def test_worth_isnt_saved_without_your_relics(gui, monkeypatch, data_dir):
    app, _asked = item_page(gui, monkeypatch, "Mods")
    core.record_relic_update({"Axi A1": 3}, None, "Relic list")
    app._note_worth()
    assert core.load_worth() == []
    app.mine_rows = [{"relic": "Axi A1", "qty": 3, "ev_intact": 5, "ev_by": {}, "parts": []}]
    app._note_worth()
    assert core.load_worth()[0]["kinds"]["Relics"] == 15


# ---------------------------------------------------------------- d, Dec 24: "lets do 1, 2, 5, 6", "this too actually" (3)

def planner_app(gui, monkeypatch, blades=1):
    """The app on the Planner: part of a Kronen Prime, relics with the rest, and arcanes."""
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO
    app, _asked = item_page(gui, monkeypatch, "Mods")
    dat = {**INV_DAT, "Recipes": [{"ItemType": "/R/KronenPrimeBlade", "ItemCount": blades}]}
    core.save_my_items(core.inventory_items(dat, INV_CATALOGUE, INV_INFO), time.time())
    app._inv_items = None
    app.mine_rows, app._inv_detail = [{"relic": "Axi K1", "qty": 3}], {"Axi K1": {"Intact": 1, "Radiant": 2}}
    drops = lambda blade, handle: {"Kronen Prime Blade": blade, **({"Kronen Prime Handle": handle} if handle else {})}
    app._data["platform"] = "pc"
    app._data["contents"] = {"Axi K1": {"Intact": drops(2, 25.33), "Radiant": drops(10, 16.67)}, "Lith K2": {"Intact": drops(11, None), "Radiant": drops(20, None)}}
    return app


def test_sets_to_finish_and_the_relics_for_them(gui, monkeypatch, data_dir):
    app = planner_app(gui, monkeypatch)
    app.go("Planner")
    page = app.planner
    assert page.view() == "Finish sets" and app.view_buttons["Planner"]["Finish sets"].cget("style") == "TabOpen.TButton"
    t, relics = page.set_tree, page.relic_tree
    got = {c: t.set("kronen_prime_set", c) for c in t._col_ids}
    assert (got["name"], got["have"], got["missing"], got["cost"], got["price"], got["relics"]) == ("Kronen Prime", "0 of 2", "Blade, Handle ×2", "40p", "100p", "3")
    assert got["chance"] == "2%" and t.selection() == ("kronen_prime_set",)
    rows = [tuple(relics.set(i, c) for c in ("part", "relic", "own", "intact", "rad", "four")) for i in relics.get_children("")]
    assert rows == [("Blade", "Axi K1", "3 (2 refined)", "2%", "10%", "34%"), ("Blade", "Lith K2", "", "11%", "20%", "59%"), ("Handle", "Axi K1", "3 (2 refined)", "25%", "17%", "69%")]
    assert "none" in relics.item("kronen_prime_blade Lith K2", "tags")                                              # you don't have that one
    text = page.set_say.cget("text")
    assert "buy the rest for about 40p, the set sells for 100p." in text and "Blade: refine to Radiant, that's 10% instead of 2%." in text
    assert "Handle: leave them Intact, that's 25% and Radiant is only 17%." in text and "mastered it already" in text
    # what's missing goes on the wanted list with one button
    assert page.b_want.cget("text") == "Add the 2 missing parts to your wanted list"
    page.b_want.cget("command")()
    assert [(w["slug"], w["of"], w["most"]) for w in app.deals.wanted.items] == [("kronen_prime_blade", {}, 17), ("kronen_prime_handle", {}, 8)]
    assert app.v_status.get().startswith("2 things are on your wanted list now, each for 15% under") and page.b_want.cget("state") == "disabled"
    # the ticks are remembered. It's mastered, and without relics it can't be finished
    page.v_new.set(True)
    page.show()
    assert t.get_children("") == [] and "Untick" in t._empty.cget("text") and page.set_say.cget("text") == "" and relics.get_children("") == []
    page.v_new.set(False)
    app.mine_rows, app._inv_detail = [], {}
    page.show()
    assert t.get_children("") == []
    page.v_can.set(False)
    page.show()
    assert t.set("kronen_prime_set", "chance") == "0%" and "Blade: none of your relics have it." in page.set_say.cget("text")
    assert [page._chance(p) for p in (0, 0.004, 0.007, 0.034, 0.996, 1)] == ["0%", "0.1%", "0.5%", "3%", "99%", "100%"]
    saved = []
    monkeypatch.setattr(app, "_export_table", lambda *a: saved.append(a))
    app.export()
    assert saved == [(t, gui.SET_PLAN_COLS, "finish_sets.csv")]
    app.mine_rows = [{"relic": "Axi K1", "qty": 3, "price": 2, "qualifies": False, "vaulted": False}]
    monkeypatch.setattr(app, "_fill_mine", lambda: None)
    app.v_only_worth.set(True)                           # cheap ones are hidden to start with
    app.v_mine_more.set("5")
    assert app._mine_visible() == []
    monkeypatch.setattr(relics, "identify_row", lambda y: "kronen_prime_blade Axi K1")
    page._open_relic(types.SimpleNamespace(y=5))
    assert app._page() == "Relics" and app._is_mine("Relics") and app.v_mine_filter.get() == "Axi K1"
    assert [r["relic"] for r in app._mine_visible()] == ["Axi K1"] and app.v_mine_more.get() == ""       # not an empty list
    app.open_relic("Lith K2")
    assert not app._is_mine("Relics") and app.v_lookup.get() == "Lith K2"
    app.go("Planner")
    monkeypatch.setattr(t, "identify_row", lambda y: "kronen_prime_set")
    page._open_set(types.SimpleNamespace(y=5))
    assert app._page() == "Sets"


def test_opening_an_item_takes_off_the_filters_that_hide_it(gui, monkeypatch, data_dir):
    app = planner_app(gui, monkeypatch)
    app.cfg["aleca_dat"] = True
    app.go("Mods")
    name = next(r["name"] for r in app._inv_items.values() if app._inv_list_of(r) == "Mods" and r["have"])
    app.v_inv_more.set("5000")
    assert not app._inv_rows
    app.go("Planner")
    app.open_item("Mods", name)
    assert [r["name"] for r, _v in app._inv_rows.values()] == [name] and app.v_inv_more.get() == "" and app.v_inv_find.get() == name


def test_a_planner_without_anything(gui, monkeypatch, data_dir):
    app = gui.App()
    app._data, app._inv_items = None, None
    app.go("Planner")
    for view in gui.PLAN_VIEWS:
        app.set_view("Planner", view)
    assert "Loading" in app.planner.set_tree._empty.cget("text") and "Loading" in app.planner.vosfor_tree._empty.cget("text")
    app._data, app._inv_items = {"catalogue": [], "contents": {}}, {}
    for view in gui.PLAN_VIEWS:
        app.set_view("Planner", view)
    assert "Sync AlecaFrame" in app.planner.set_tree._empty.cget("text") and "Sync AlecaFrame" in app.planner.ducat_tree._empty.cget("text")


def test_what_to_crack(gui, web, monkeypatch, data_dir):
    # d, Dec 25: "the fissures are repeat info, I already basically chose a fissure to run and now its showing them all again"
    app = planner_app(gui, monkeypatch)
    core._write_json(core.MY_PARTS_FILE, {"parts": {"/R/KronenPrimeBlade": 4}})
    monkeypatch.setattr(core, "my_parts", lambda catalogue=None: {"Kronen Prime Blade": 4})
    app.go("Planner")
    app.set_view("Planner", "What to crack")
    page, relics = app.planner, app.planner.crack_tree
    got = {c: relics.set("Axi K1", c) for c in relics._col_ids}
    assert relics.get_children("") == ["Axi K1"] and relics.selection() == ("Axi K1",)
    assert got["own"] == "3 (2 refined)" and got["avg"].endswith("p Rad") and got["best"] == "Kronen Prime Blade" and got["chance"] == "10%"
    # what's in the one you picked, rare ones first (d: "it should show what's in the relic if I want to see")
    inside = page.crack_parts
    assert page.crack_say.cget("text") == "In Axi K1, with the chances for your Radiant ones"
    assert [(q["name"], q["chance"]) for q in inside.parts] == [("Kronen Prime Blade", 10), ("Kronen Prime Handle", 16.67)]
    monkeypatch.setattr(inside.cv, "winfo_width", lambda: 1000)
    inside.draw()
    assert {"Kronen Blade", "20p", "10%", "you have 4", "Kronen Handle", "17%", "you have none"} <= set(inside.cv.texts())
    opened, spot = [], lambda x: types.SimpleNamespace(x=x, y=20, x_root=0, y_root=0)
    monkeypatch.setattr(app, "open_item", lambda *a: opened.append(a))
    inside.hover(spot(700))
    assert inside.over == 1 and inside.tip is not None
    inside.cv._binds["<Button-1>"](spot(700))
    inside.hover(None)
    assert opened == [("Prime Parts", "Kronen Prime Handle")] and inside.tip is None
    chips = page.crack_chips
    assert [t for t in chips.cv.texts() if t in chips.eras or t == "All"] == ["All", "Lith", "Meso", "Neo", "Axi"]
    click = lambda who, n: who.cv._binds["<Button-1>"](types.SimpleNamespace(x=n * who.wide // len(who.eras) + 9, y=9))
    click(chips, 1)
    assert page.crack_era == "Lith" and relics.get_children("") == [] and "You don't have any Lith relics" in relics._empty.cget("text") and page.crack_say.cget("text") == ""
    assert inside.parts == [] and "you have 4" not in inside.cv.texts()
    # the Fissures window opens on that one, and My best relics comes back with the one you picked there
    bar = app.world_bar
    bar.show_fissures(page.crack_era)
    assert bar.window.era == "Lith"
    click(bar.window.chips, 4)
    assert bar.window.era == "Axi" and page.crack_era == "Lith"
    app.go("Relics")
    bar.window.go()
    assert app._page() == "Planner" and page.view() == "What to crack" and page.crack_era == "Axi" and relics.get_children("") == ["Axi K1"]
    bar.show_fissures("Omnia")                                                                                          # (takes any relic)
    bar.window.go()
    assert page.crack_era == "" and relics.get_children("") == ["Axi K1"]
    monkeypatch.setattr(relics, "identify_row", lambda y: "Axi K1")
    app.mine_rows = [{"relic": "Axi K1", "qty": 3, "price": 2, "qualifies": False, "vaulted": False}]
    monkeypatch.setattr(app, "_fill_mine", lambda: None)
    page._open_crack(types.SimpleNamespace(y=5))
    assert app._page() == "Relics" and app.v_mine_filter.get() == "Axi K1"


def test_the_fissures_window_without_the_strip(gui, web, monkeypatch, data_dir):
    now = time.time()
    web.fissures = [world_fissure(4, "N1", "MT_CAPTURE", now - 60, now + 3000)]
    app = planner_app(gui, monkeypatch)
    bar, asked = app.world_bar, lambda: web.calls.count(core.WORLD_URL)
    bar.set(False)
    app.world.ask()
    assert asked() == 0
    app.go("Planner")
    app.set_view("Planner", "What to crack")
    assert asked() == 0                                                                                                 # (the relics don't need it)
    bar.show_fissures()
    until(app, lambda: not app.world.busy)
    assert asked() == 1 and [f["id"] for f in bar.window.rows] == ["Axi N1 Normal"]
    bar.close()
    app.world.tried = 0
    app.world.ask()
    assert asked() == 1 and bar.window is None


def test_the_fastest_fissures_first(gui, web, monkeypatch, data_dir):
    app, now = planner_app(gui, monkeypatch), time.time()
    f = lambda era, mission: {"id": f"{era} {mission}", "era": era, "mission": mission, "kind": "Normal", "where": "", "until": now + 3000}
    bar = app.world_bar
    bar.world["fissures"] = [f("Axi", "Defense"), f("Lith", "Capture"), f("Lith", "Survival")]
    bar.show_fissures()
    order = lambda: [x["mission"] for x in bar.window.rows]
    assert order() == ["Capture", "Defense", "Survival"]
    dlg = gui.SpeedOrderDialog(app)
    assert str(dlg.tree.set("Extermination", "n")) == "1" and dlg.tree.selection() == ("Extermination",)
    dlg.move(-1)
    assert dlg.order[:2] == ["Extermination", "Capture"]
    dlg.tree.selection_set("Survival")
    for _ in range(30):
        dlg.move(-1)
    dlg.save()
    assert app.cfg["fissure_speed"][:3] == ["Survival", "Extermination", "Capture"] and order() == ["Survival", "Capture", "Defense"]
    dlg = gui.SpeedOrderDialog(app)
    dlg.fill(core.speed_order())
    dlg.save()
    assert "fissure_speed" not in app.cfg and order() == ["Capture", "Defense", "Survival"]


def test_a_notification_when_a_fissure_you_want_opens(gui, web, monkeypatch, data_dir):
    now, beeps, playing = time.time(), [], [False]
    f = lambda tier, node, mission, mins=50, **k: world_fissure(tier, node, mission, now - 60, now + mins * 60 + 5, **k)
    web.fissures = [f(4, "N1", "MT_CAPTURE"), f(4, "N2", "MT_CAPTURE", hard=True), f(1, "N3", "MT_SURVIVAL")]
    app = planner_app(gui, monkeypatch)
    monkeypatch.setattr(gui, "beep", lambda: beeps.append(1))
    monkeypatch.setattr(core, "game_running", lambda: playing[0])
    page, asked = app.planner, lambda: web.calls.count(core.WORLD_URL)
    app.cfg["world_bar"] = False                                                                                        # (the strip needs it too)
    app.world.ask()
    assert asked() == 0                                                                                                 # it's off: nothing is looked up
    app.world_bar.show_fissures("Axi")
    until(app, lambda: page.fissures is not None)
    dlg = gui.FissureNotifyDialog(app)
    assert dlg.v_on.get() and dlg.rules() == [{"era": "Axi", "mission": "Capture"}]                                      # the first time: Captures, of what you're looking at
    dlg.add({"era": "Axi", "mission": "Capture", "kind": "Normal"})
    dlg.remove(dlg.rows[0][0])
    dlg.example()
    assert page.card.shown and "Axi Capture" in page.card.text and not page.told
    page.card.hide()
    dlg.add({"era": "Lith"})
    dlg.add()
    assert dlg.rules()[1:] == [{"era": "Lith"}, {}]
    dlg.remove(dlg.rows[-1][0])
    beeps.clear()
    dlg.save()
    win = app.world_bar.window
    win.pick("")
    green = gui.PALETTES[gui.current_mode()]["green"]
    assert app.cfg["fissure_notify"] and [f["id"] for f in win.rows][:2] == ["Axi N1 Normal", "Lith N3 Normal"]
    assert sum(1 for _kind, _at, k in win.list.cv.items.values() if k.get("fill") == green) == 2 and "Green = you get a notification" in win.hint.cget("text")
    assert not beeps and asked() == 1                                                                                   # the game isn't open
    app.world_bar.close()
    playing[0], app.world.tried = True, 0
    app.world.ask()
    until(app, lambda: not app.world.busy)
    assert asked() == 2 and len(beeps) == 1 and page.card.shown and page.card.text.count("\n") == 1
    assert "Axi Capture 50 min left  ·  your best: Axi K1, " in page.card.text and "Lith Survival 50 min left" in page.card.text
    app.world.ask()
    assert asked() == 2                                                                                                 # that was just now
    app.world.tried = 0
    web.fissures = [f(4, "N1", "MT_CAPTURE"), f(1, "N4", "MT_SPY"), f(4, "N5", "MT_SPY")]
    app.world.ask()
    until(app, lambda: not app.world.busy)
    assert len(beeps) == 2 and page.card.text.startswith("Lith Spy ") and "\n" not in page.card.text                    # each one once
    page.show_card([{"id": str(n), "era": "Axi", "mission": "Spy", "kind": "Steel Path", "where": "Mot (Void)", "until": now + 900} for n in range(6)])
    assert page.card.text.count("\n") == 3 and any("and 2 more" in str(k.get("text")) for _kind, _at, k in page.card.cv.items.values())
    app.world.tried = 0
    app.cfg["fissure_notify"] = False
    app.world.ask()
    assert asked() == 3


def test_closing_a_notification_yourself(gui, monkeypatch, data_dir):
    # d, Dec 25: "for these notifications, there should be a button to dismiss them faster if you want to"
    from test_core import SEEN
    game, main = 77, 5
    front, went, passes, later, now = [game], [], [], [], time.time()
    monkeypatch.setattr(gui, "click_through", lambda win, clicks=False: passes.append(not clicks))
    monkeypatch.setattr(gui, "window_in_front", lambda: front[0])
    monkeypatch.setattr(gui, "beep", lambda: None)
    app = planner_app(gui, monkeypatch)
    back = gui.back_to
    monkeypatch.setattr(gui, "back_to", lambda win: went.append((win, front[0])))
    page, bar = app.planner, app.world_bar
    f = {"id": "", "era": "Axi", "mission": "Capture", "kind": "Normal", "where": "Ukko (Void)", "until": now + 3600}
    page.show_card([f, f])
    bar.show_card(gui.reliquary_world.arbitrations(SEEN, 1)[0])
    a, b = page.card, bar.card
    monkeypatch.setattr(a, "after", lambda ms, do: later.append(do))
    assert passes == [False, False] and a.shown and b.shown and "×" in a.cv.texts() and "×" in b.cv.texts()
    assert b.place[0] == a.place[1] + 8                                                                                 # both at once: under each other
    # a click closes that one, and you're back in the game when Windows went to another window for it
    a.cv._binds["<Enter>"](None)
    front[0] = main
    a.cv._binds["<Button-1>"](None)
    assert not a.shown and b.shown and went == [(game, main)]
    later.pop()()
    assert went == [(game, main)] * 2
    page.show_card([f])
    assert a.shown and a.place[1] <= b.place[0]                                                                         # there's room on top again
    b.close()
    assert not b.shown and a.shown
    back(None)                                                                                                          # (not known: nothing to go back to)
    assert gui.RelicTag(app) and passes[-1] is True                                                                     # the prices over a trade still let every click through


def test_what_goes_to_baro(gui, web, monkeypatch, data_dir):
    iso, now = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t)), time.time()
    web.baro = {"activation": iso(now + 2 * 86400 + 60), "expiry": iso(now + 4 * 86400), "location": "Kronia Relay (Saturn)", "inventory": []}
    app = planner_app(gui, monkeypatch, blades=9)
    app.go("Planner")
    app.set_view("Planner", "Baro")
    page = app.planner
    assert "Looking up when Baro comes" in page.baro_say.cget("text") or page.baro
    until(app, lambda: page.baro)
    assert page.baro_say.cget("text").startswith("Baro comes ") and "in 2 days. Kronia Relay (Saturn)." in page.baro_say.cget("text")
    boxed = []                                                                                                      # nothing to show of him yet
    page.baro_box.pack, page.baro_box.pack_forget = lambda **k: boxed.append(1), lambda: boxed.clear()
    t = page.ducat_tree
    assert t.get_children("") == [] and "under" in t._empty.cget("text")                                              # a blade is 20p for 45 ducats
    page.v_under.set("44")
    assert t.get_children("") == []
    page.v_under.set("45")
    assert t.set("kronen_prime_blade", "spare") == "7" and t.set("kronen_prime_blade", "per") == "44p" and app.cfg["ducat_under"] == 45
    assert page.ducat_say.cget("text") == gui.with_sign("7 parts = 315 ducats. They'd sell for about 140p.")
    page.v_under.set("")
    assert t.get_children("") == ["kronen_prime_blade"] and app.ducats_under() is None
    # he's here
    web.baro = {**web.baro, "activation": iso(now - 60), "inventory": [{"uniqueName": "/StoreItems/Mods/Serration", "item": "Serration", "ducats": 300, "credits": 110_000},
                                                                       {"uniqueName": "/x", "item": "A Sigil", "ducats": 50, "credits": 5}]}
    os.remove(core.BARO_FILE)
    page.baro_at = 0
    page.show()
    until(app, lambda: page.baro and page.baro["stock"])
    assert page.baro_say.cget("text").startswith("Baro is here until ") and boxed
    b = page.baro_tree
    assert [b.set(i, "name") for i in b.get_children("")] == ["Serration", "A Sigil"] and b.set("serration", "price") == "2.5p"
    assert b.set(b.get_children("")[1], "price") == "can't trade"
    assert page._baro_says(now + 9 * 86400).startswith("Baro comes")                                                   # (an old one: no crash)
    page.baro = {}
    assert "Couldn't find out" in page._baro_says(now)


def test_the_ducat_symbol(gui, monkeypatch):
    # d, Dec 26: "for any time it says ducat, where it makes sense, can you replace that with the ducat symbol?"
    monkeypatch.setattr(gui, "SIGN", "#")
    assert [gui.with_sign(x) for x in ("Ducats", "45 ducats", "p/ducat", "p/100 ducats", "100+ ducat parts", "Ducanator")] == ["#", "45 #", "p/#", "p/100 #", "100+ # parts", "Ducanator"]
    assert gui.ducat_text(1250) == "1,250 #"
    # exported it's the word again
    assert [gui.without_sign(x) for x in ("#", "45 #", "p/#", "All #", "Ash", 45, None)] == ["Ducats", "45 ducats", "p/ducat", "All ducats", "Ash", 45, None]
    monkeypatch.setattr(gui, "SIGN", "")                 # Windows didn't take the font: words everywhere
    assert gui.with_sign("45 ducats") == gui.without_sign("45 ducats") == gui.ducat_text(45) == "45 ducats"
    # the font: one letter, the sums in it add up
    made = gui.reliquary_cards.sign_font()
    assert made[:4] == bytes((0, 1, 0, 0)) and len(made) % 4 == 0 and sum(struct.unpack(f">{len(made) // 4}I", made)) & 0xFFFFFFFF == 0xB1B0AFBA
    tables = {made[i:i + 4]: struct.unpack(">3I", made[i + 4:i + 16]) for i in range(12, 12 + 16 * made[5], 16)}
    assert list(tables) == sorted(tables) and len(tables) == 10 and all(start % 4 == 0 and start + size <= len(made) for _sum, start, size in tables.values())
    letters = made[tables[b"cmap"][1]:][:tables[b"cmap"][2]]
    assert struct.pack(">H", ord(gui.reliquary_cards.SIGN)) in letters


def test_the_ducanator_on_prime_parts(gui, web, monkeypatch, data_dir):
    # d, Dec 26: "add this to prime parts tab and have it come up in search as Ducanator", "it should sort by plat per ducat"
    app = planner_app(gui, monkeypatch, blades=9)
    monkeypatch.setattr(app.planner, "ask_baro", lambda: None)
    parts = [mk_item(s, n, ["prime", "weapon", "component"], ducats=k) for s, n, k in (("ash_prime_blade", "Ash Prime Blade", 100), ("ash_prime_hilt", "Ash Prime Hilt", 15), ("ash_prime_grip", "Ash Prime Grip", 45))]
    app._data["catalogue"] = [*app._data["catalogue"], *parts]
    app._data["relic_data"] = []
    app._inv_all_rows()
    for it, have in zip(parts, (3, 2, 2)):
        app._inv_items[it["slug"]] = {**core._item_row(it), "have": have, "owned": True, "vaulted": True}
    prices = {**core.load_cache("pc"), "ash_prime_blade": {"steady": 4, "n_steady": 9, "ts_steady": time.time()}, "ash_prime_hilt": {"steady": 2, "n_steady": 9, "ts_steady": time.time()}}
    monkeypatch.setattr(core, "saved_prices", lambda platform: prices)
    app.go("Prime Parts")
    app.set_scope(True)
    t = app.inv_trees[gui.DUCATS]
    app.v_ducats_under.set("")
    app.b_ducats.cget("command")()
    assert app._page() == "Prime Parts" and app._inv_sub() == gui.DUCATS and app._is_mine("Prime Parts")
    assert [b.cget("style") for b in (app.b_mine, app.b_all, app.b_ducats)] == ["Scope.TButton", "Scope.TButton", "ScopeOn.TButton"]
    # the least plat per ducat first, one without a price at the end, and the same parts as on Planner, Baro
    order = lambda: list(t.get_children(""))
    assert order() == ["ash_prime_blade", "ash_prime_hilt", "kronen_prime_blade", "ash_prime_grip"] and sorted(order()) == sorted(r["slug"] for r in core.ducat_rows(app._inv_items, prices))
    assert [t.set("ash_prime_blade", c) for c in ("spare", "ducats", "price", "per", "all", "vaulted")] == ["2", 100, "4p", "4p", "200", "Yes"]
    assert t.headings["per"]["text"].endswith(" ▲") and t.selection() == ("ash_prime_blade",) and app.own_panes[gui.DUCATS].card.row["slug"] == "ash_prime_blade"
    app._sort(t, "per", True)
    assert order() == ["kronen_prime_blade", "ash_prime_hilt", "ash_prime_blade", "ash_prime_grip"]
    app._sort(t, "per", True)
    # one number for both pages
    app.v_ducats_under.set("11")
    assert order() == ["ash_prime_blade"] and gui.with_sign("15 ducats under 1.5p, 45 ducats under 5p, 65 ducats under 7p, 100 ducats under 11p") in app._ducats_tip()       # (the hilt: 2p for 15)
    app.v_ducats_under.set("14")
    assert order() == ["ash_prime_blade", "ash_prime_hilt"] and app.cfg["ducat_under"] == 14 and app.planner.v_under.get() == "14"
    says = lambda: [(t["name"], t["number"], t["note"]) for t in app.ducat_tiles.tiles]
    assert says()[-3:] == [("Turn these in for", gui.with_sign("215 ducats"), "3 parts"), ("Or sell them for", "10p", "about 3.5p each"), ("Baro", "?", "Don't know when")]
    app.v_inv["vaulted"].set(gui.VAULTED_ANY[2])
    assert not order() and "Nothing matches" in t._empty.cget("text")
    app.v_inv["vaulted"].set(gui.VAULTED_ANY[0])
    # Baro and your ducats over it
    now = time.time()
    app._stats = {"points": [{"ts": now, "ducats": 1467}]}
    at = lambda ts: time.strftime("%H:%M", time.localtime(ts))
    app.planner.got_baro({"from": now + 9 * 86400, "until": now + 11 * 86400, "where": "", "stock": []})
    assert says()[0] == ("You have", gui.with_sign("1,467 ducats"), "1,682 with these")
    assert says()[3] == ("Baro", gui.Today._soon(now + 9 * 86400), f"comes at {at(now + 9 * 86400)}")
    app.planner.got_baro({"from": now - 60, "until": now + 86400, "where": "Kronia Relay (Saturn)", "stock": []})
    assert says()[3] == ("Baro", "Tomorrow", f"leaves at {at(now + 86400)}") and app.ducat_tiles.tiles[3]["color"] == "green"
    # only Baro's box does something: his page
    boxes = app.ducat_tiles
    for wide, first in ((800, "You have"), (380, "Turn these in for"), (200, "Baro")):                                # (a narrow list has less of them, not two rows)
        boxes.cv.winfo_width = lambda wide=wide: wide
        boxes.draw()
        assert boxes.places[0][4] == first and boxes.places[-1][4] == "Baro" and {p[1] for p in boxes.places} == {0}
    boxes.places = [(0, 0, 100, 60, "You have"), (110, 0, 210, 60, "Baro")]
    assert boxes._at(50, 30) is None and boxes._at(150, 30) == "Baro"
    boxes._click(types.SimpleNamespace(x=150, y=30))
    assert app._page() == "Planner" and app.planner.view() == "Baro"
    app.open_ducanator()
    # what you searched for comes along, it's where you left it, and Mine and All bring you back
    app.v_inv_find.set("hilt")
    app.go("Trades")
    app.go("Prime Parts")
    assert order() == ["ash_prime_hilt"] and app._page() == "Prime Parts"
    app.b_ducats.cget("command")()
    assert app.v_inv_find.get() == "hilt"
    app.set_scope(True)
    assert app._inv_sub() == "Prime Parts" and app.v_inv_find.get() == "hilt" and app.b_mine.cget("style") == "ScopeOn.TButton" and app.b_ducats.cget("style") == "Scope.TButton"
    app.open_ducanator()
    monkeypatch.setattr(app, "_show_saved_parts", lambda: None)
    app.set_scope(False)
    assert app._tab() == gui.TAB_PARTS and app.v_filter.get() == "hilt" and app.b_all.cget("style") == "ScopeOn.TButton"
    # search finds it, with nothing in the way
    app.open_search()
    d = app.find_dlg
    for text in ("Ducanator", "ducan", "duc"):
        d.v_find.set(text)
        assert found_places(d)[0] == ("Ducanator", "Prime Parts"), text
    d.v_find.set("ducanator")
    assert d.tree.selection() == (d.tree.get_children("")[0],) and "Ash Prime Blade" in [d.tree.set(i, "name") for i in d.tree.get_children("")]
    d.open()
    assert app._inv_sub() == gui.DUCATS and app.v_inv_find.get() == "" and order() == ["ash_prime_blade", "ash_prime_hilt"]
    # a part you search for is on Mine, not every part is on here
    app.open_item("Prime Parts", "Kronen Prime Blade")
    assert app._tab() == gui.TAB_INV and app._inv_sub() == "Prime Parts" and not app._ducats_on() and app.inv_trees["Prime Parts"].selection() == ("kronen_prime_blade",)
    app.open_ducanator()
    app.open_search()
    app.find_dlg.v_find.set("prime parts")
    app.find_dlg.open()
    assert not app._ducats_on() and app._inv_sub() == "Prime Parts"                                  # (the page, not the Ducanator you had open last)
    # what you see is what's exported, and what Check prices looks up
    app.open_ducanator(True)
    saved = []
    monkeypatch.setattr(app, "_export_rows", lambda titles, rows, name: saved.append((titles[:2], [r[0] for r in rows], name)))
    app.export()
    assert saved == [(["Part", "Extra"], ["Ash Prime Blade", "Ash Prime Hilt"], "my_ducanator.csv")]
    assert [r["slug"] for r, _v in app._inv_shown(gui.DUCATS, {}, prices, set())] == ["ash_prime_blade", "ash_prime_hilt"]
    app._inv_items = {"ash_prime_grip": {**app._inv_items["ash_prime_grip"], "have": 1}}
    app._fill_inv()
    assert "any extra prime parts" in t._empty.cget("text")


def until(app, there):
    for _ in range(400):
        run_queue(app)
        if there():
            return
        threading.Event().wait(0.005)
    raise AssertionError("it never came")


def test_what_goes_into_vosfor(gui, monkeypatch, data_dir):
    app = planner_app(gui, monkeypatch)
    cat = [{**it, "maxRank": 5, "slug": slug, "gameRef": "/A/" + slug, "id": slug, "i18n": {"en": {"name": name}}} for slug, name in
           (("arcane_steadfast", "Arcane Steadfast"), ("arcane_ice", "Arcane Ice")) for it in app._data["catalogue"] if it["slug"] == "arcane_energize"]
    app._data["catalogue"] = app._data["catalogue"] + cat
    cache = core.load_cache("pc")
    cache["arcane_energize"].update(steady=2, max={"steady": 5, "n_steady": 5})
    cache |= {"arcane_steadfast": {"steady": 40, "n_steady": 90, "ts_steady": time.time()}, "arcane_ice": {"steady": 1, "n_steady": 90, "ts_steady": time.time()}}
    core.save_cache("pc", cache)
    app._inv_all_rows()
    app._inv_items["arcane_energize"].update(ranks={0: 500, 2: 1, 5: 2}, have=503)
    app.go("Planner")
    app.set_view("Planner", "Vosfor")
    page, t = app.planner, app.planner.vosfor_tree
    assert t.get_children("") == ["arcane_energize"] and t.set("arcane_energize", "spare") == "500 R0 + 1 R2" and t.set("arcane_energize", "vosfor") == 98
    assert "good" in t.item("arcane_energize", "tags") and t.set("arcane_energize", "gets") == f"{506 * 98:,}"
    pool = page.pool_tree
    assert pool.set("Necralisk", "plat") == "120p" and "Steadfast 40p (100%)" in pool.set("Necralisk", "best")
    assert page.vosfor_say.cget("text").startswith("The green ones make 49,588 Vosfor. That buys 247 Necralisk collections (and costs 12.3M credits)")
    page.v_every.set(True)
    page.show()
    assert "arcane_ice" not in t.get_children("")                                                                     # (you don't have that one)
    monkeypatch.setattr(t, "identify_row", lambda y: "arcane_energize")
    page._open_arcane(types.SimpleNamespace(y=5))
    assert app._page() == "Arcanes" and app.v_inv_find.get() == "Arcane Energize"


def listings_page(gui, monkeypatch, market, web, sign_in=True):
    """The app on Listings: a maxed Serration for 75p, an unranked one for 3p and a Kronen Prime Set for 130p, as warframe.market has them."""
    app = market_page(gui, monkeypatch, market, sign_in=sign_in)
    order = lambda n, slug, p, **k: {"id": f"o{n}", "itemId": "id-" + slug, "type": "sell", "platinum": p, "quantity": 1, "visible": True, **k}
    market.orders = [order(0, "serration", 75, rank=10), order(1, "serration", 3, rank=0), order(2, "kronen_prime_set", 130)]
    core.save_settings(wfm_user="tenno.")
    core.market_note_orders(market.orders, "tenno.", "pc", app._data["catalogue"])
    web.tops = {"serration?rank=10": [(45, 1, "Someone"), (20, 1, "tenno.")], "serration?rank=0": [(2, 9, "Someone")], "kronen_prime_set": [(3, 1, "Joker"), (90, 2, "Other")]}
    app._data["contents"] = {}
    app.go("Listings")
    return app


def test_your_listings_page(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web)
    page, t = app.listings, app.listings.tree
    row = lambda name: {"max": "serration rank=10", "r0": "serration rank=0", "set": "kronen_prime_set"}[name]
    get = lambda name, *cols: tuple(t.set(row(name), c) for c in cols)
    assert get("max", "name", "of", "ask", "low") == ("Serration", "R10", "75p", "") and page.lbl_when.cget("text") == ""
    # Check prices: your listings, then who else sells them
    monkeypatch.setattr(app, "_update_prices", lambda *a: ("", False))
    app.start()
    run(app)
    assert get("max", "low", "over", "usual") == ("45p", "30p", "46p") and page.lbl_when.cget("text") == "Checked just now"
    assert get("r0", "low") == ("2p",) and get("set", "low") == ("90p",) and "new" not in t._col_ids                 # d: "The new price column isnt needed"
    assert [m for m, *_ in market.asked if m != "GET"] == []                                                         # looking changes nothing
    page.v_find.set("kronen")
    assert len(t.get_children("")) == 1
    page.v_find.set("")
    # what one of them says
    t.selection_set((row("set"),))
    page.picked()
    assert page.say.cget("text") == "Kronen Prime Set: the cheapest ones online are 3p, 2× 90p. The cheapest one doesn't count, way under the usual 100p."
    page.pick_all()
    assert len(t.selection()) == 3 and app.b_adjust.cget("state") == "normal" and page.say.cget("text") == "3 picked."
    saved = []
    monkeypatch.setattr(app, "_export_table", lambda *a: saved.append(a))
    app.export()
    assert saved == [(t, gui.LISTINGS_COLS, "my_listings.csv")]


def test_adjust_prices_by_any_plat_or_percent(gui, web, monkeypatch, market, data_dir):
    # d, Dec 24: "i think there should just be an "adjust prices" button where you can adjust by any plat or percent you want"
    app = listings_page(gui, monkeypatch, market, web)
    page = app.listings
    core.fetch_listing_sellers([("serration", {"rank": 10}), ("serration", {"rank": 0}), ("kronen_prime_set", {})], "pc", app.market_names())
    page.show()
    market.asked.clear()
    new = lambda: {i: d.tree.set(i, "new") for i in d.tree.get_children("")}
    d = page.adjust()                                                                                                # nothing picked: all of them
    assert d.v_from.get() == "My price" and d.v_amount.get() == "" and set(new().values()) == {""}
    assert d.lbl_say.cget("text") == "Type how much, like +10, -5 or 10%." and (d.b_go.cget("text"), d.b_go.cget("state")) == ("Change prices", "disabled")
    d.v_amount.set("-10%")
    assert new() == {"serration rank=10": "68p", "serration rank=0": "same", "kronen_prime_set": "117p"} and d.b_go.cget("text") == "Change 2 prices"
    assert "Nothing changes there until you press" in d.lbl_say.cget("text")
    d.v_amount.set("lots")
    assert "That amount doesn't work" in d.lbl_say.cget("text") and d.b_go.cget("state") == "disabled"
    d.v_amount.set("+10")                                                                                            # 13p for a 2.5p mod: only when you say so
    assert new()["serration rank=0"] == "13p" and "odd" in d.tree.item("serration rank=0", "tags") and d.b_go.cget("text") == "Change 2 prices"
    assert d.lbl_say.cget("text") == "1 would end up far off what it usually goes for (orange), so it stays the way it is." and d.b_odd.cget("text") == "Change that one too"
    d.v_odd.set(True)
    d.fill()
    assert d.b_go.cget("text") == "Change 3 prices" and "stays" not in d.lbl_say.cget("text")
    d.v_odd.set(False)
    # from the cheapest seller, with the amount you had last
    d.v_from.set("Cheapest seller")
    assert d.v_amount.get() == "+10" and new() == {"serration rank=10": "55p", "serration rank=0": "12p", "kronen_prime_set": "100p"} and app.cfg["list_from"] == "low"
    d.v_amount.set("-1")
    assert new()["serration rank=10"] == "44p" and app.cfg["list_amount"] == "-1"
    d.v_amount.set("+10")
    assert market.asked == [] and d.b_go.cget("text") == "Change 2 prices"
    market.orders[2]["platinum"] = 125                                                                               # you changed that one on the site meanwhile
    d.go()
    d.go()                                                                                                           # twice pressed is still one time
    settle(app)
    assert [(p, b["platinum"]) for m, p, b in market.asked if m == "PATCH"] == [("/v2/order/o0", 55)]
    assert [o["platinum"] for o in market.orders] == [55, 3, 125] and (d.b_go.cget("text"), d.b_go.cget("state")) == ("Done", "disabled")
    assert d.lbl_say.cget("text") == "Changed 1 price.\nLeft Kronen Prime Set alone: it's 125p there now, not 130p."
    assert {r["name"]: r["price"] for r in page.rows.values() if r["of"] != {"rank": 0}} == {"Serration": 55, "Kronen Prime Set": 125}     # the page has what's really up now
    # another amount in the same window goes on top of what's there now
    d.v_from.set("My price")
    d.v_amount.set("+5")
    assert (new()["serration rank=10"], new()["kronen_prime_set"]) == ("60p", "130p") and [d.tree.set("kronen_prime_set", "ask")] == ["125p"]
    d.close()
    # only the ones you picked, and one that's far off by itself just says so
    page.tree.selection_set(("serration rank=0",))
    page.picked()
    d = page.adjust()
    d.v_amount.set("+10")
    assert list(new()) == ["serration rank=0"] and d.b_go.cget("text") == "Change 1 price" and d.lbl_say.cget("text") == "1 would end up far off what it usually goes for (orange)."
    # signed out by the site: it says so, asks for your password, and nothing changed
    market.ended = True
    d.go()
    settle(app)
    assert app.market is None and d.b_go.cget("text") == "Sign in…" and market.orders[1]["platinum"] == 3
    d.close()
    # old prices of the others: it says that first, when they matter
    d = gui.AdjustPricesDialog(app, "price", list(page.rows.values()), 200)
    d.v_amount.set("+1")
    assert "from 3 h ago" not in d.lbl_say.cget("text")
    d.v_from.set("Cheapest seller")
    assert "from 3 h ago" in d.lbl_say.cget("text")
    d.close()


def test_wanted_list(gui, monkeypatch, data_dir):
    # picked by d on Dec 25: a list with a top price each, and a notification
    app = planner_app(gui, monkeypatch)
    page, looks, beeps, state = app.deals.wanted, [], [], {}
    t = page.tree

    def look(wanted, catalogue, platform, me=()):
        looks.append([core.wanted_key(w) for w in wanted])
        if isinstance(state.get("wrong"), str):
            raise RuntimeError(state["wrong"])
        return dict(state)
    monkeypatch.setattr(page.finder, "look", look)
    monkeypatch.setattr(app.deals.finder, "look", lambda *a: ([], 0))
    monkeypatch.setattr(gui, "beep", lambda: beeps.append(1))
    monkeypatch.setattr(core, "game_running", lambda: False)
    monkeypatch.setattr(core, "wanted_usual", lambda item, of, platform="pc": (50.4, 70) if of.get("rank") else (None, 0) if item["slug"] == "kronen_prime_blade" else (3, 900))
    app.go("Deals")
    app.set_view("Deals", "Wanted")
    settled = lambda: until(app, lambda: not page.busy)
    assert "Nothing on your list yet" in t._empty.cget("text") and looks == [] and app.lbl_tip.cget("text") == gui.DEAL_TIPS["Wanted"]
    assert page.b_copy.cget("state") == page.b_change.cget("state") == page.b_remove.cget("state") == "disabled"
    # search for something, then its price. It starts 15% under what that kind goes for, until you type one
    d = page.search()
    d.v_find.set("serration")
    assert [d.tree.set(i, "name") for i in d.tree.get_children("")] == ["Serration"] and "picks it" in d.lbl_say.cget("text")
    ask = []
    monkeypatch.setattr(gui, "WantDialog", lambda app, item, was=None, real=gui.WantDialog: ask.append(real(app, item, was)) or ask[-1])
    d.open()
    d = ask[-1]
    assert list(d.kinds) == ["R0", "R10", "Any rank"] and (d.v_kind.get(), d.v_most.get()) == ("R0", "2")
    d.v_kind.set("R10")
    assert d.v_most.get() == "42" and d.lbl_say.cget("text") == "It usually goes for 50p. 70 sold in the last week."
    d.v_most.set("lots")
    assert d.b_go.cget("state") == "disabled"
    d.v_most.set("40")
    d.v_kind.set("R0")
    d.v_kind.set("R10")
    assert d.v_most.get() == "40"
    order = lambda n, price, who="Some One", **k: {"id": f"o{n}", "price": price, "qty": 1, "seller": who, "in_game": True, "ts": time.time() - 120, "of": {"rank": 10}, **k}
    state["serration rank=10"] = {"ts": time.time(), "low": 38, "asks": [order(1, 38), order(2, 39, "Other"), order(3, 44)]}
    d.save()
    settled()
    # it's up already: you see that on the page, so no notification
    get = lambda row, *cols: tuple(t.set(row, c) for c in cols)
    assert looks == [["serration rank=10"]] and page.card is None and beeps == []
    assert get("serration rank=10", "name", "of", "most", "low", "usual", "sold", "who", "ago") == ("Serration", "R10", "40p", "38p", "50p", "70", "Some One and 1 more", "2 min ago")
    assert "good" in t.item("serration rank=10", "tags") and core.load_wanted()[0]["told"] == {"o1": 38, "o2": 39}
    t.selection_set(("serration rank=10",))
    page.picked()
    said = "/w 'Some One' Hi! I want to buy: \"Serration (rank 10)\" for 38 platinum. (warframe.market)"
    assert page.say.cget("text") == said
    # d, Dec 31: "just showing the price history chart is sufficient": what it went for each day, with a line at your price
    graph, asked = page.graph, []
    there = packs(graph.cv)
    monkeypatch.setattr(app, "_fetch_history", lambda slug, item=None: asked.append((slug, bool(item))))
    core.record_price_history("pc", {"serration#10": {20000 + n: (50.0 + n, 50, 9, 40, 70) for n in range(30)}, "serration#0": {20000: (3.0, 3, 9, 2, 4), 20001: (4.0, 3, 9, 2, 4)}})
    page.picked()
    assert there and len(graph._read) == 30 and {"Serration R10", "you'd pay 40p"} <= set(graph.cv.texts()) and asked == []
    graph.show({"slug": "serration", "of": {"rank": 5}, "most": 9})
    assert graph._read == [] and asked == [("serration", True)] and "No sales in the last 90 days." in graph.cv.texts()
    t.selection_set(())
    page.picked()
    assert not there
    t.selection_set(("serration rank=10",))
    page.picked()
    page.copy()
    assert app._last_copied == said
    # a minute later, on another page: a new one gives a notification over the game, with the whisper
    app.go("Today")
    page.look()
    assert len(looks) == 1                               # (not sooner than a minute)
    state["serration rank=10"]["asks"].insert(0, order(4, 30, "Cheap"))
    page.at -= 61
    page.look()
    settled()
    assert beeps == [1] and "30p Serration R10 Cheap" in page.card.text and page.card.shown
    page.card.clicked(("copy:0",))
    assert app._last_copied.startswith("/w Cheap Hi!") and not page.card.shown
    page.at -= 61
    page.look()
    settled()
    assert beeps == [1]                                  # told once
    # not while the game is closed, when you say so. Nor without notifications, unless you look at the page
    n = len(looks)
    page.v_game.set(True)
    page.at -= 61
    page.keep()
    assert len(looks) == n and app.cfg["want_in_game"]
    page.v_game.set(False)
    page.v_tell.set(False)
    page.keep()
    assert len(looks) == n
    app.go("Deals")
    settled()
    assert len(looks) == n + 1
    # several at once, from another list: with the price they'd start with. One that nobody knows a price for needs its own
    items = {i["slug"]: i for i in app._data["catalogue"]}
    page.add_items([items["serration"], items["kronen_prime_handle"], items["kronen_prime_blade"]])
    settled()
    assert [(core.wanted_key(w), w["most"]) for w in page.items] == [("serration rank=10", 40), ("serration rank=0", 2), ("kronen_prime_handle", 2)]
    assert "2 things are on your wanted list" in app.v_status.get() and "Kronen Prime Blade goes for" in app.v_status.get()
    assert get("kronen_prime_handle", "of", "low", "who") == ("", "…", "") and app.items_named(["Kronen Prime Handle", "Nope"]) == [items["kronen_prime_handle"]]
    # another price, another kind, and off the list
    t.selection_set(("serration rank=0",))
    d = page.change()
    assert d.b_go.cget("text") == "Save" and (d.v_kind.get(), d.v_most.get()) == ("R0", "2")
    d.v_kind.set("Any rank")
    d.save()
    settled()
    assert [core.wanted_key(w) for w in core.load_wanted()] == ["serration rank=10", "kronen_prime_handle", "serration"] and get("serration", "of") == ("Any rank",)
    page.card.keys = ["serration"]
    page.card.clicked(("off:0",))
    t.selection_set(("serration rank=10", "kronen_prime_handle"))
    page.picked()
    assert page.b_remove.cget("text") == "Remove 2"
    page.remove()
    assert core.load_wanted() == [] and t.get_children("") == []
    # offline: it says so
    page.add([{"slug": "serration", "of": {"rank": 0}, "most": 5}])
    settled()
    state["wrong"] = "Couldn't get the new listings from warframe.market"
    page.again()
    settled()
    assert page.lbl_when.cget("text") == state["wrong"] + ". Trying again in a minute"
    saved = []
    monkeypatch.setattr(app, "_export_table", lambda *a: saved.append(a))
    app.export()
    assert saved == [(t, gui.WANTED_COLS, "wanted.csv")]


def test_deals_page(gui, monkeypatch, data_dir):
    app = planner_app(gui, monkeypatch)
    page, t, looks, beeps, later = app.deals, app.deals.tree, [], [], []
    deal = lambda n, price, saves, **k: {"id": f"o{n}", "slug": "serration", "name": "Serration", "of": {"rank": 10}, "price": price, "qty": 1, "usual": price + saves, "sold": 70, "next": None,
                                         "saves": saves, "seller": "Some One", "in_game": True, "ts": time.time() - 60 * n, **k}
    found = [deal(1, 20, 30.4), deal(2, 40, 10, in_game=False, next=50.0), deal(3, 10, 3)]

    def look(catalogue, platform, me=()):
        looks.append(me)
        if isinstance(found, str):
            raise RuntimeError(found)
        return list(found), 99
    monkeypatch.setattr(page.finder, "look", look)
    monkeypatch.setattr(gui, "beep", lambda: beeps.append(1))
    monkeypatch.setattr(app, "after", lambda ms, fn: later.append((ms, fn)) or len(later))
    monkeypatch.setattr(app, "after_cancel", lambda job: None)
    monkeypatch.setattr(app, "state", lambda *a: "normal")
    core.save_settings(wfm_user="tenno.")
    app.go("Deals")
    until(app, lambda: page.deals)
    assert looks == [["tenno."]] and t.get_children("") == ["o1", "o2"]                                              # (the third one only saves 3p)
    assert [t.set("o1", c) for c in ("of", "price", "saves", "usual", "next", "who", "ago")] == ["R10", "20p", "30p (60%)", "50p", "nobody", "Some One", "1 min ago"]
    assert "good" in t.item("o1", "tags") and "none" in t.item("o2", "tags") and page.lbl_when.cget("text") == "Looked just now"
    page.v_saves.set("3p")
    page.filter()
    assert len(t.get_children("")) == 3 and app.cfg["deal_saves"] == "3p"
    page.v_under.set("50%")
    page.filter()
    assert t.get_children("") == ["o1"]
    # the whisper
    assert page.b_copy.cget("state") == "disabled"
    t.selection_set(("o1",))
    page.picked()
    said = "/w 'Some One' Hi! I want to buy: \"Serration (rank 10)\" for 20 platinum. (warframe.market)"
    assert page.say.cget("text") == said and page.b_copy.cget("state") == "normal"
    page.copy()
    assert app._last_copied == said and app.v_status.get() == "Copied the whisper for Serration. Paste it with Ctrl+V."
    opened = []
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    page.open()
    assert opened == ["https://warframe.market/items/serration"]
    # again after a minute, not sooner. It only beeps for a new one that's shown
    assert 50_000 < [ms for ms, fn in later if fn == page.look][-1] <= 60_000 and len(looks) == 1
    page.v_beep.set(True)
    page.filter()
    found[:] = [found[0], deal(4, 50, 10)]
    page.again()
    until(app, lambda: len(looks) == 2 and not page.busy)
    assert beeps == [] and t.selection() == ("o1",)                                                                  # (what you picked stays picked)
    page.at = time.time() - page.LOOK_SECS
    found.append(deal(0, 5, 45))
    page.look()
    until(app, lambda: len(looks) == 3 and not page.busy)
    assert beeps == [1] and t.get_children("")[0] == "o0"
    # offline: it says so, and keeps what it had
    found = "Couldn't get the new listings from warframe.market"
    page.again()
    until(app, lambda: page.wrong)
    assert page.lbl_when.cget("text") == found + ". Trying again in a minute" and len(t.get_children("")) == 2
    # minimized, or on another page: it doesn't ask anything
    page.at = 0
    page.v_beep.set(False)
    monkeypatch.setattr(app, "state", lambda *a: "iconic")
    page.look()
    app.go("Mods")
    monkeypatch.setattr(app, "state", lambda *a: "normal")
    page.look()
    assert len(looks) == 4 and not page.busy
    saved = []
    monkeypatch.setattr(app, "_export_table", lambda *a: saved.append(a))
    app.go("Deals")
    app.export()
    assert saved == [(t, gui.DEALS_COLS, "deals.csv")]
    until(app, lambda: not page.busy)


def test_changing_prices_asks_you_to_sign_in(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web, sign_in=False)
    app.cfg["list_from"] = "low"
    d = app.listings.adjust()
    assert "Close this and press Check prices first" in d.lbl_say.cget("text")
    d.close()
    core.fetch_listing_sellers([("serration", {"rank": 10})], "pc")
    app.listings.show()
    d, opened = app.listings.adjust(), []
    assert d.b_go.cget("text") == "Sign in…" and "2 aren't checked yet, press Check prices for those." in d.lbl_say.cget("text")
    monkeypatch.setattr(gui, "SignInDialog", lambda *a: opened.append(a))
    d.go()
    assert len(opened) == 1 and market.asked == []
    app.set_market(core.market_sign_in(market.EMAIL, market.PASSWORD))
    market.asked.clear()
    opened[0][2]()                                                                                                   # signed in: still nothing goes out by itself
    assert d.b_go.cget("text") == "Change 1 price" and market.asked == []
    # without listing turned on there are no buttons, only the comparison
    d.close()
    os.remove(core.LISTING_ON_FILE)
    box, packed = app.listing_buttons, []
    box.pack = lambda **k: packed.append(1)
    app.go("Listings")
    assert packed == [] and app.listings.adjust() is None


def test_your_listings_next_to_what_you_own(gui, web, monkeypatch, market, data_dir):
    # d, Dec 24: "can this show how many I own too, so I know how many I can list?", "also have a check for more things listed than I own"
    app = listings_page(gui, monkeypatch, market, web)
    page, t = app.listings, app.listings.tree
    market.orders[0]["quantity"], market.orders[2]["quantity"] = 7, 2
    core.market_note_orders(market.orders, "tenno.", "pc", app._data["catalogue"])
    app.go("Mods")
    app.go("Listings")
    cells = lambda: [(t.set(i, "qty"), t.set(i, "own"), t.set(i, "rank_up"), "loss" in t.item(i, "tags")) for i in ("serration rank=10", "serration rank=0", "kronen_prime_set")]
    assert cells() == [(7, "1", "299", False), (1, "300", "", False), (2, "2", "", False)]                           # (a mod only takes Endo; one's listed at R0)
    assert page.say.cget("text") == "1 of your listings needs some ranked up first. What you own is from just now." and page.cb_extra.cget("text") == "More than I own"
    app._inv_items["serration"]["ranks"][0] = 3
    page.show()
    assert cells()[:2] == [(7, "1", "2", True), (1, "3", "", False)]
    assert page.cb_extra.cget("text") == "More than I own (1)" and page.b_edit.cget("state") == "disabled"
    assert page.say.cget("text") == "1 of your listings has more up than you own and can rank up (red). What you own is from just now."
    page.v_extra.set(True)
    page.show()
    assert t.get_children("") == ["serration rank=10"] and page.b_lower.cget("text") == "Lower 1 to what I own…"
    page.pick_all()
    assert t.selection() == ("serration rank=10",) and "You have 7 listed, 1 ready at R10, and can rank up 2 more. That's 4 too many." in page.say.cget("text")
    # lower it: you see it first, and then only the number changes
    market.asked.clear()
    d = page.lower()
    row = d.tree.get_children("")[0]
    assert [d.tree.set(row, c) for c in ("name", "qty", "own", "rank_up", "to")] == ["Serration R10", "7", "1", "2", "3"] and market.asked == []
    assert d.lbl_say.cget("text") == "What you own is from just now. The new numbers count the ones you still have to rank up." and d.b_go.cget("text") == "Change 1 listing"
    d.go()
    settle(app)
    assert [b for m, _p, b in market.asked if m == "PATCH"] == [{"platinum": 75, "quantity": 3, "visible": True}]
    assert d.lbl_say.cget("text") == "Changed how many you're selling on 1 listing." and d.b_go.cget("text") == "Done"
    assert page.cb_extra.cget("text") == "More than I own" and t.get_children("") == [] and "You own everything" in t._empty.cget("text")
    d.close()
    # sold your only one: there's nothing to lower it to, so it gets hidden
    app._inv_items["serration"]["ranks"] = {0: 1}
    page.show()
    d = page.lower()
    assert d.tree.set("serration rank=10", "to") == "hidden" and "none of get hidden" in d.lbl_say.cget("text")
    d.go()
    settle(app)
    d.close()
    page.v_extra.set(False)
    page.show()
    assert market.orders[0]["visible"] is False and t.set("serration rank=10", "name") == "Serration (hidden)" and page.lower() is None


def test_galvanized_mods_are_never_too_many(gui, web, monkeypatch, market, data_dir):
    # d, Dec 24: "for the galvanized mods, I can buy them with vitus essence, and I always have enough endo and credits"
    app = listings_page(gui, monkeypatch, market, web)
    page, t = app.listings, app.listings.tree
    item = {"id": "id-galvanized_hell", "slug": "galvanized_hell", "tags": ["mod"], "maxRank": 10, "i18n": {"en": {"name": "Galvanized Hell"}}}
    app._data["catalogue"].append(item)
    monkeypatch.setattr(app, "_item_of", lambda slug, was=app._item_of: item if slug == "galvanized_hell" else was(slug))
    market.orders.append({"id": "o9", "itemId": item["id"], "type": "sell", "platinum": 75, "quantity": 7, "visible": True, "rank": 10})
    core.market_note_orders(market.orders, "tenno.", "pc", app._data["catalogue"])
    app._inv_items["galvanized_hell"] = {**app._inv_items["serration"], "slug": "galvanized_hell", "name": "Galvanized Hell", "item": item, "have": 4, "ranks": {10: 1, 0: 3},
                                         "equipped": 0, "in_use": {}, "max_rank": 10}
    page.show()
    row = "galvanized_hell rank=10"
    pick = lambda: (t.selection_set((row,)), page.picked(), page.say.cget("text"))[2]
    assert (t.set(row, "own"), t.set(row, "rank_up")) == ("1", "3") and "loss" not in t.item(row, "tags") and page.cb_extra.cget("text") == "More than I own"
    assert pick().endswith("You have 7 listed, 1 ready at R10, and can rank up 3 more. You can buy more with Vitus Essence.")
    app._stats = {"points": [{"ts": 5, "vitus": 90}, {"ts": 9, "vitus": None}], "own_points": [{"ts": 7, "vitus": 2293}]}
    page.show()
    assert t.set(row, "rank_up") == "117" and pick().endswith("and can rank up 3 more. Your Vitus Essence buys 114 more.") and page.b_lower.cget("state") == "disabled"
    w = page.edit()
    settle(app)
    assert w.lbl_have.cget("text") == "you have 1, can rank up 3 more, Vitus buys 114"
    assert "6 of these aren't ready yet, you still have to buy some and rank them up." in w.lbl_say.cget("text")
    w.v_count.set("2")
    assert "1 of these isn't ready yet, you still have to rank it up." in w.lbl_say.cget("text")
    w.v_count.set("1")
    assert "ready yet" not in w.lbl_say.cget("text")
    w.close()


def test_listings_as_cards(gui, web, monkeypatch, market, data_dir):
    # d, Dec 24: "listings should also be able to be shown in card form"
    app = listings_page(gui, monkeypatch, market, web)
    page, t, cards = app.listings, app.listings.tree, app.listings.cards
    assert app._item_view("Listings") == "Cards" and cards.on and page.sort_box in page.bar.items                    # d, Jan 1: "make card mode default for all tabs"
    app.set_item_view("Listings", "List")
    assert not cards.on and page.sort_box not in page.bar.items
    core.fetch_listing_sellers([("serration", {"rank": 10}), ("serration", {"rank": 0}), ("kronen_prime_set", {})], "pc", app.market_names())
    market.orders[0]["quantity"] = 7
    core.market_note_orders(market.orders, "tenno.", "pc", app._data["catalogue"])
    app._inv_all_rows()
    app._inv_items["serration"]["ranks"][0] = 3
    page.show()
    cards.cv.winfo_width, cards.cv.winfo_height = lambda: 900, lambda: 600
    texts, make = [], cards.cv.create_text
    cards.cv.create_text = lambda *a, **k: (texts.append((k.get("text"), k.get("fill"))), make(*a, **k))[1]
    app.b_item_views["Listings", "Cards"].cget("command")()
    assert cards.on and app.cfg["item_look"]["Listings"] == "Cards" and page.sort_box in page.bar.items and page.v_sort.get() == "Most over the cheapest"
    assert list(cards.places) == list(t.get_children("")) == ["kronen_prime_set", "serration rank=10", "serration rank=0"]
    said, red = dict(texts), gui.PALETTES[gui.current_mode()]["red"]
    assert {"Serration R10", "75p", "Cheapest 45p  ·  30p over", "Sells slow  ·  usually 46p", "Kronen Prime", "3p", "Cheapest 2p  ·  1p over"} <= set(said)
    assert said["7 listed  ·  own 1  ·  can rank up 2"] == red == said["4 too many"] and said["1 listed  ·  own 3"] != red
    # picking works like in the list: one, more with Ctrl, a range with Shift; the buttons go by it
    cards.choose("serration rank=10")
    page.picked()                                                                   # Tk does this by itself when the pick changes
    assert t.selection() == ("serration rank=10",) and page.b_edit.cget("state") == "normal" and "That's 4 too many." in page.say.cget("text")
    cards.choose("serration rank=0", "add")
    page.picked()
    assert set(t.selection()) == {"serration rank=10", "serration rank=0"} == cards.sel and page.say.cget("text") == "2 picked."
    opened = []
    monkeypatch.setattr(app, "open_listing_for", lambda slug, of: opened.append((slug, of)))
    cards.choose("serration rank=0")
    cards.open_it()
    assert opened == [("serration", {"rank": 0})]
    # hidden: it says so, and it goes to the end, whatever they're sorted by
    cards.choose("kronen_prime_set")
    texts.clear()
    page.hide()
    settle(app)
    assert list(cards.places)[-1] == "kronen_prime_set" and "hidden" in dict(texts) and page.say.cget("text") == "Hid 1 listing." and cards.sel == {"kronen_prime_set"}
    page.v_sort.set("What you ask")
    page.sort()
    assert list(cards.places) == ["serration rank=10", "serration rank=0", "kronen_prime_set"] and page.b_sort.cget("text") == "▼"
    page.sort(turn=True)
    assert list(cards.places) == ["serration rank=0", "serration rank=10", "kronen_prime_set"] and page.b_sort.cget("text") == "▲"
    assert app._item_name(t, "kronen_prime_set") == "Kronen Prime Set"
    # what the list shows, the cards show
    page.v_extra.set(True)
    page.show()
    assert list(cards.places) == ["serration rank=10"]
    app.set_item_view("Listings", "List")
    assert not cards.on and page.sort_box not in page.bar.items


def test_the_buttons_on_a_listings_card(gui, web, monkeypatch, market, data_dir):
    """d, Jan 1: "when it's in card mode, have the buttons be on the card", as symbols. The minus waits a bit, a sale can't be taken back there."""
    from types import SimpleNamespace
    app = listings_page(gui, monkeypatch, market, web)
    page, cards, key = app.listings, app.listings.cards, "kronen_prime_set"
    cards.cv.winfo_width, cards.cv.winfo_height = lambda: 900, lambda: 600
    timers = {}
    monkeypatch.setattr(app, "after", lambda ms, do=None, *a: timers.setdefault(len(timers) + 1, (ms, do)) and len(timers))
    monkeypatch.setattr(app, "after_cancel", lambda job: timers.__setitem__(job, None))
    waiting = lambda: [do for ms, do in filter(None, timers.values()) if ms == page.UNDO_SECS * 1000]
    tags, make = set(), cards.cv.create_image
    cards.cv.create_image = lambda *a, **k: (tags.update(k.get("tags") or ()), make(*a, **k))[1]
    page.show()
    assert {f"do:{what}:{key}" for what in ("sold", "more", "edit", "hide", "down")} <= tags
    order = lambda: next((o for o in market.orders if o["itemId"] == "id-" + key), None)
    order()["quantity"] = 5
    core.market_note_orders(market.orders, "tenno.", "pc", app._data["catalogue"])
    page.show()
    sent = lambda: [(m, p, b) for m, p, b in market.asked if m not in ("GET",) and "/auth/" not in p]
    # a click on a button: the card isn't picked, and the minus sends nothing yet
    spot = SimpleNamespace(x=cards.places[key][0] + 90, y=cards.places[key][1] + 120, x_root=0, y_root=0, state=0)
    under = [f"do:sold:{key}"]
    cards.cv.gettags = lambda *a: tuple(under)
    cards._click(spot)
    assert not page.tree.selection() and page.selling[key][1] == 1 and len(waiting()) == 1 and not sent()
    cards._double(spot)                                                              # (fast: Tk calls the second one a double-click)
    assert page.selling[key][1] == 2 and len(waiting()) == 1
    page.act("more", key)                                                            # one too many
    assert page.selling[key][1] == 1
    page.act("undo", key)
    assert not page.selling and not waiting() and not sent()
    for _ in range(9):
        page.act("sold", key)
    assert page.selling[key][1] == 5                                                 # (no more than are listed)
    page.act("undo", key)
    page.act("sold", key)
    page.act("sold", key)
    page.busy = True                                                                 # something else is being sent: it waits
    waiting()[0]()
    assert page.selling and not sent()
    page.busy = False
    page.sell_now(key)
    settle(app)
    assert not page.selling and sent() == [("POST", f"/v2/order/{order()['id']}/close", {"quantity": 2})] and order()["quantity"] == 3
    assert "Marked 2 as sold. 3 left." in page.app.v_status.get()
    # the others, right away or with their window
    page.act("more", key)
    settle(app)
    assert order()["quantity"] == 4
    page.act("hide", key)
    settle(app)
    assert order()["visible"] is False
    page.act("show", key)
    settle(app)
    assert order()["visible"] is True
    n = len(sent())
    d = page.act("down", key)
    assert len(sent()) == n and order()
    opened = []
    monkeypatch.setattr(app, "open_listing_for", lambda slug, of: opened.append(slug))
    page.act("edit", key)
    assert opened == [key]
    # under the cards they're only there for a few at once
    pick, packed = lambda *rows: (page.tree.selection_set(rows), page.picked()), {"sales"}
    for name in ("sold", "down"):
        b = getattr(page, "b_" + name)
        b.pack, b.pack_forget = lambda n=name, **k: packed.add(n), lambda n=name: packed.discard(n)
    page.picked()
    pick(key)
    assert packed == {"sales"}
    pick(key, "serration rank=0")
    assert packed == {"sales", "sold", "down"}
    pick()
    assert packed == {"sales"}
    app.set_item_view("Listings", "List")
    pick(key)
    assert "sold" in packed
    # signed out: it asks first, and nothing counts
    asked = []
    monkeypatch.setattr(gui, "SignInDialog", lambda parent, a, then, note="": asked.append(then))
    app.set_market(None)
    page.act("sold", key)
    assert len(asked) == 1 and not page.selling


def test_cards_everywhere_once(gui, data_dir):
    """d, Jan 1: "make card mode default for all tabs". A list picked after that stays."""
    look = lambda app: [app._item_view(page) for page in ("Listings", "Contracts", "Rivens", "Sets", "Mods", "Arcanes")] + [app._trade_view()]
    was = {"item_look": {"Sets": "List", "Listings": "List"}, "trade_view": "Table"}
    core.save_settings(gui=was)
    assert look(gui.App()) == ["List", "Cards", "Cards", "List", "Cards", "Cards", "Table"]     # somebody who picked lists keeps them
    open(core.LISTING_ON_FILE, "w").close()
    app = gui.App()
    assert look(app) == ["Cards"] * 7
    app.set_item_view("Listings", "List")
    app.set_trade_view("Table")
    assert look(gui.App()) == ["List"] + ["Cards"] * 5 + ["Table"]


def test_hiding_and_taking_down_listings(gui, web, monkeypatch, market, data_dir):
    # d, Dec 24: "I should be able to change quantities and remove or hide/show listings too"
    app = listings_page(gui, monkeypatch, market, web)
    page, t = app.listings, app.listings.tree
    market.asked.clear()
    pick = lambda *rows: (t.selection_set(rows), page.picked())
    pick("serration rank=0", "kronen_prime_set")
    assert (page.b_edit.cget("state"), page.b_hide.cget("state"), page.b_hide.cget("text"), page.b_down.cget("state")) == ("disabled", "normal", "Hide", "normal")
    page.hide()
    assert page.b_hide.cget("state") == page.b_down.cget("state") == "disabled" and "Sending it" in page.say.cget("text")
    page.hide()                                                                                                      # twice pressed is still one time
    settle(app)
    assert [o["visible"] for o in market.orders] == [True, False, False] and len([m for m, *_ in market.asked if m == "PATCH"]) == 2
    assert page.say.cget("text") == "Hid 2 listings." and t.selection() == ("serration rank=0", "kronen_prime_set") or set(t.selection()) == {"serration rank=0", "kronen_prime_set"}
    assert "none" in t.item("kronen_prime_set", "tags") and page.b_hide.cget("text") == "Show"
    page.v_find.set("hidden")
    assert len(t.get_children("")) == 2
    page.v_find.set("")
    # looked up again, signed in: they're still there
    pick("kronen_prime_set")
    page.hide()
    settle(app)
    assert page.say.cget("text") == "Buyers can see 1 listing again." and [o["visible"] for o in market.orders] == [True, False, True]
    pick("serration rank=10")
    assert page.say.cget("text") != "Buyers can see 1 listing again."
    # taking down can't be undone: a window says so first
    market.asked.clear()
    pick("serration rank=0", "serration rank=10")
    d = page.take_down()
    assert "You can't undo this" in d.lbl_say.cget("text") and d.b_go.cget("text") == "Take down 2 listings" and market.asked == []
    d.go()
    settle(app)
    assert [o["itemId"] for o in market.orders] == ["id-kronen_prime_set"] and d.lbl_say.cget("text") == "Took down 2 listings." and t.get_children("") == ["kronen_prime_set"]
    d.close()
    # one you have none of can still be changed
    app._inv_items = {}
    pick("kronen_prime_set")
    w = page.edit()
    settle(app)
    assert w.v_price.get() == "130" and w.lbl_have.cget("text") == "you have 0" and w.b_go.cget("text") == "Save the change"
    w.v_count.set("3")
    w.go()
    settle(app)
    assert market.orders[0]["quantity"] == 3
    w.close()


def test_sold_and_one_more_on_listings(gui, web, monkeypatch, market, data_dir):
    """d, Jan 1: "add a + and - button to mark as sold"."""
    app = listings_page(gui, monkeypatch, market, web)
    page, t = app.listings, app.listings.tree
    pick = lambda *rows: (t.selection_set(rows), page.picked())
    left = lambda: {o["itemId"]: o["quantity"] for o in market.orders if o["itemId"] == "id-kronen_prime_set"}.get("id-kronen_prime_set")
    pick()
    assert page.b_sold.cget("state") == page.b_more.cget("state") == "disabled"
    pick("kronen_prime_set")
    was = left()
    market.asked.clear()
    page.more()
    page.more()                                                                      # (twice pressed is one time)
    settle(app)
    assert left() == was + 1 and t.set("kronen_prime_set", "qty") in (was + 1, str(was + 1)) and "Changed how many" in page.say.cget("text")
    for n in range(was, -1, -1):
        page.sold()
        page.sold()
        assert page.b_sold.cget("state") == "disabled"
        settle(app)
        assert left() == (n or None) and f"Marked 1 as sold. {f'{n} left' if n else 'That was the last one'}" in page.say.cget("text")
    assert "the last one" in page.say.cget("text") and "kronen_prime_set" not in t.get_children("")
    assert [b for m, p, b in market.asked if p.endswith("/close")] == [{"quantity": 1}] * (was + 1)
    # a few at once: one of each
    pick("serration rank=0", "serration rank=10")
    before = [o["quantity"] for o in market.orders]
    page.sold()
    settle(app)
    assert "Marked 2 as sold." in page.say.cget("text") and sum(before) - sum(o["quantity"] for o in market.orders) == 2


def test_hiding_asks_you_to_sign_in_and_keeps_the_hidden_ones(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web, sign_in=False)
    page, t, opened = app.listings, app.listings.tree, []
    monkeypatch.setattr(gui, "SignInDialog", lambda *a: opened.append(a))
    t.selection_set(("serration rank=0",))
    page.hide()
    assert len(opened) == 1 and market.asked == [] and not page.busy
    app.set_market(core.market_sign_in(market.EMAIL, market.PASSWORD))
    opened[0][2]()
    settle(app)
    assert market.orders[1]["visible"] is False
    # Check prices reads your listings signed in, so a hidden one doesn't drop out, and it gets a price too
    core.save_settings(wfm_user="tenno.")
    saved = core.load_my_listings()
    core._write_json(core.LISTINGS_FILE, {**saved, "ts": 0, "hidden": []})
    monkeypatch.setattr(app, "_update_prices", lambda *a: ("", False))
    monkeypatch.setattr(core, "fetch_my_listings", lambda *a: pytest.fail("not needed when you're signed in"))
    app._get_my_listings("tenno.", app._data["catalogue"])
    assert [r["slug"] for r in core.load_my_listings()["hidden"]] == ["serration"]
    app.start()
    run(app)
    assert t.set("serration rank=0", "low") == "2p" and t.set("serration rank=0", "name") == "Serration (hidden)"
    # something it won't do: it says so, and the rest goes on
    news = gui.listing_news({"done": [{"what": "show", "to": True}], "left": [({"slug": "x", "of": {}}, "it isn't listed anymore")], "problem": None}, {"x": "X"})
    assert news == ("Buyers can see 1 listing again.\nLeft X alone: it isn't listed anymore.", "orange")
    # without listing turned on there are no buttons under the list
    os.remove(core.LISTING_ON_FILE)
    forgot = []
    page.strip.pack_forget = lambda: forgot.append(1)
    page.show()
    assert forgot and page.take_down() is None


def test_what_you_own_isnt_known_without_alecaframe(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web)
    app._inv_items = {}
    page, t = app.listings, app.listings.tree
    page.show()
    assert {t.set(i, "own") for i in t.get_children("")} == {""} and page.cb_extra.cget("text") == "More than I own"
    page.v_extra.set(True)
    page.show()
    assert "AlecaFrame's saved inventory" in t._empty.cget("text")


def test_listings_without_a_name_in_settings(gui, monkeypatch, data_dir):
    app = gui.App()
    app.go("Listings")
    assert "Put your warframe.market name in Settings" in app.listings.tree._empty.cget("text")
    monkeypatch.setattr(app, "_update_prices", lambda *a: ("", False))
    app.start()
    run(app)
    core.save_settings(wfm_user="tenno.")
    app.listings.show()
    assert "Press Check prices" in app.listings.tree._empty.cget("text")
    assert [app.listings.of_text(of) for of in ({}, {"rank": 0}, {"subtype": "radiant"}, {"amberStars": 1, "cyanStars": 2})] == ["", "R0", "Radiant", "1 amber 2 cyan"]


def test_the_cheapest_seller_in_the_listing_window(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web)
    monkeypatch.setattr(app.listings.tree, "identify_row", lambda y: next(i for i in app.listings.rows if i.startswith("serration rank=10")))
    app.listings._open(types.SimpleNamespace(y=5))                                                                    # a double-click on one of them
    w = app.list_dlg
    settle(app)
    assert w.kind() == {"rank": 10} and w.v_price.get() == "75" and w.b_go.cget("text") == "Save the change"
    assert w.lbl_low.cget("text") == "Cheapest seller right now: 45p" and w.b_low.cget("text") == "Use 55p" and w.v_low.get() == "+10"
    market.asked.clear()
    # d, Dec 25: "a price confirmation screen where I can edit, do +5 over market, or whatever"
    w.v_low.set("+5")
    assert w.b_low.cget("text") == "Use 50p" and app.cfg["list_amount"] == "+5"
    w.v_low.set("what")
    assert w.b_low.cget("state") == "disabled" and app.cfg["list_amount"] == "+5"
    w.v_low.set("+10")
    w.take_low()
    assert w.v_price.get() == "55" and market.asked == []                                                            # only in the box
    w.v_kind["rank"].set("Unranked, you have 300")
    settle(app)
    assert w.lbl_low.cget("text") == "Cheapest seller right now: 2p"
    w.close()
    assert app.open_listing_for("not_an_item", {}) is False


def test_a_riven_from_a_picture(gui, monkeypatch, data_dir):
    app = rivens_app(gui, monkeypatch)
    dlg = app.open_check_riven()
    run_queue(app)
    mine = next(r for r in core.rivens_you_have() if r["weapon"] == "Sobek")
    shows = [(x["stat"], core.riven_number(x, 8)) for x in mine["pos"] + mine["neg"]]
    card = ["Sobek"] + [(f"x{n:.2f} Damage to {s}" if s in core.RIVEN_FACTIONS else f"{n:+.1f}% " + {v: k for k, v in core._RIVEN_WORDS.items()}.get(s, s)) for s, n in shows] + ["MR 9 @ 51"]
    looked, closed = [], []

    class Reader:
        def read_picture(self, path, passes):
            looked.append((path, passes, os.path.exists(path)))
            return [{"text": t, "pass": 0} for t in card]

        def read(self, *a):
            looked.append(a)
            return [{"text": t, "pass": 0} for t in card]

        def close(self):
            closed.append(1)
    monkeypatch.setattr(core, "ScreenReader", Reader)
    monkeypatch.setattr(core, "paste_picture", lambda path: None)
    dlg.paste()
    run_queue(app)
    path, passes, there = looked[0]
    assert there and passes == core.RIVEN_PASSES and not os.path.exists(path)                                         # the copy is gone after
    assert dlg.v_weapon.get() == "Sobek" and dlg.v_rank.get() == "8" and dlg.v_rolls.get() == "51" and dlg.lbl_read.cget("text").startswith("Got it.")
    assert [(s.get(), float(n.get())) for s, n in dlg.stats if n.get()] == [(s, pytest.approx(abs(n), abs=0.06)) for s, n in shows]
    dlg.check()
    assert dlg.pane.riven["name"] == mine["name"]
    # nothing on the clipboard, nothing in the picture, and stats without a weapon
    monkeypatch.setattr(core, "paste_picture", lambda path: (_ for _ in ()).throw(RuntimeError("There is no picture on your clipboard.")))
    dlg.paste()
    run_queue(app)
    assert dlg.lbl_read.cget("text") == "There is no picture on your clipboard." and dlg.v_weapon.get() == "Sobek" and dlg.b_pics[0].cget("state") == "normal"
    whole, card[:] = list(card), ["WTS stuff"]
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: "C:/shots/riven.png")
    dlg.open_picture()
    run_queue(app)
    assert looked[-1][0] == "C:/shots/riven.png" and "Couldn't find a riven" in dlg.lbl_read.cget("text")
    card[:] = whole[1:]
    dlg.open_picture()
    run_queue(app)
    assert dlg.v_weapon.get() == "" and "not the weapon" in dlg.lbl_read.cget("text")
    # a box on the screen: Reliquary is out of the way until it's read
    card[:], states = whole, []
    monkeypatch.setattr(app, "iconify", lambda: states.append("away"))
    monkeypatch.setattr(app, "deiconify", lambda: states.append("back"))
    monkeypatch.setattr(dlg, "after", lambda ms, do=None, *a: do() if do and ms in (120, 300) else None)
    boxes = []
    monkeypatch.setattr(gui, "AreaPicker", lambda master, done, text=None: boxes.append(text) or done((10, 20, 300, 400)))
    dlg.grab()
    assert states == ["away"] and "whole card" in boxes[0] and looked[-1] == (10, 20, 300, 400, core.RIVEN_PASSES)
    run_queue(app)
    assert states == ["away", "back"] and dlg.v_weapon.get() == "Sobek"
    monkeypatch.setattr(gui, "AreaPicker", lambda master, done, text=None: done(None))                                # Esc
    dlg.grab()
    assert states[-2:] == ["away", "back"] and not dlg.reading
    dlg.close()
    assert closed == [1] and app.check_dlg is None


def test_ctrl_v_with_text_stays_text(gui, monkeypatch, data_dir):
    app = rivens_app(gui, monkeypatch)
    dlg, pasted = app.open_check_riven(), []
    monkeypatch.setattr(dlg, "paste", lambda: pasted.append(1))
    monkeypatch.setattr(dlg, "clipboard_get", lambda: "cd 100", raising=False)
    dlg._pasted(None)
    assert pasted == []
    monkeypatch.setattr(dlg, "clipboard_get", lambda: (_ for _ in ()).throw(gui.tk.TclError("no text")), raising=False)
    dlg._pasted(None)
    assert pasted == [1]


def recruiting(gui, monkeypatch, **cfg):
    """Relic Runs reading Recruiting chat: (app, look([(time, who, text)]))."""
    core.record_relic_update({"Axi A1": 32, "Lith G1": 5}, [("Axi A1", "Radiant", 2), ("Axi A1", "Intact", 30), ("Lith G1", "Intact", 5)],
                             "AlecaFrame")
    monkeypatch.setattr(core, "ScreenReader", FakeReader)
    noon = time.mktime((2026, 12, 24, 13, 0, 30, 0, 0, -1)) - time.perf_counter()
    monkeypatch.setattr(gui.time, "time", lambda: noon + gui.time.perf_counter())
    monkeypatch.setattr(gui.RunWatch, "_loop", lambda self: None)
    app = gui.App()
    app._preload()
    run_queue(app)
    app.cfg.update(watch_area_chat=[10, 600, 500, 300], **cfg)
    open_page(app, "Relic Runs")
    monkeypatch.setattr(gui.sys, "platform", "win32")
    app.toggle_run_watch()
    monkeypatch.setattr(gui.sys, "platform", "linux")

    def look(*lines, state="on"):
        app.run_watch.on_read(list(lines) or None, state)
        for _ in range(500):
            if app.run_pricer.thread is None:
                break
            threading.Event().wait(0.01)
        run_queue(app)
    return app, look


def run_lines(app):
    return [(r["host"], r["relic"], r["ref"], r["slots"], r["what"]) for r in (app.run_chat.rows[i] for i in app.run_chat.order)]


def test_runs_in_recruiting_chat(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    look(("12:58", "Ann", "H [Lith G1 Relic] int 2/4"), ("12:59", "Bob", "lf [Axi A1 Relic] raad"), ("12:59", "Cat", "Lf icebind"),
         ("12:59", "Dee", "H [Neo V9 Relic] rad 1/4"), ("13:00", "Eve", "hosting [Axi A1 Relic] rad need 1"), ("13:00", "Fay", "h axi a1 4/4"))
    assert run_lines(app) == [("Ann", "Lith G1", "Int", "2/4", "Ready"), ("Bob", "Axi A1", "Rad", "", "Host"),
                              ("Dee", "Neo V9", "Rad", "1/4", "Don't own"), ("Eve", "Axi A1", "Rad", "3/4", "Ready")]      # newest last (4/4 is hidden)
    row = app.run_chat.rows[app.run_chat.order[-1]]
    assert "Akstiletto" in row["best"] or "Ash" in row["best"]                                              # prices came by themselves
    assert "4 runs, 1 hidden" in app.lbl_runs.cget("text") and "Reading Recruiting chat" in app.lbl_runs.cget("text")
    first = app.run_chat.order[-1]
    look(("12:58", "Ann", "H [Lith G1 Relic] int 2/4"), ("13:00", "Ann", "H [Lith G1 Relic] int 3/4"), ("13:00", "Eve", "full"))
    assert [r[:4] for r in run_lines(app)] == [("Bob", "Axi A1", "Rad", ""), ("Dee", "Neo V9", "Rad", "1/4"), ("Ann", "Lith G1", "Int", "3/4")]
    look(("13:00", "Ann", "3/4"), ("12:58", "Ann", "H [Lith G1 Relic] int 2/4"))                             # an older one doesn't bring 2/4 back
    assert run_lines(app)[-1][3] == "3/4" and first not in app.run_chat.order
    app._runs_keep["runs_looks"].set(False)
    assert [r[0] for r in run_lines(app)] == ["Dee", "Ann"] and {r["kind"] for r in app.run_chat.rows.values()} == {"Hosting"} and app.cfg["runs_looks"] is False
    look(state="other")
    assert "Paused" in app.lbl_runs.cget("text") and len(app.run_chat.order) == 2                            # (what was there stays a while)
    app.toggle_run_watch()
    assert app.run_watch is None and not app.run_chat.order


def test_what_to_do_beside_how_many_you_have(gui):
    plan = lambda have, looks=False, ref="Radiant", cycles=None: gui.chat_plan_text(core.plan_run(
        {"relic": "Axi A27", "refinement": ref, "cycles": cycles and str(cycles), "cycles_n": cycles}, have), looks)
    assert plan({"Intact": 2}) == "Refine: 100" and plan({"Intact": 2}, True) == "Host: 100"
    assert plan({"Radiant": 1}) == "Ready" and plan({"Radiant": 1}, True) == "Host" and plan({"Intact": 2}, ref=None) == "Ready"
    assert plan({"Intact": 2}, cycles=2) == "Refine 2: 200" and plan({}) == "Don't own" and plan({"Radiant": 3}, ref="Intact") == "Only higher ones"


def test_a_clicked_run_shows_its_message(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    chat = [("12:59", "Ann", "H [Lith G1 Relic] int 2/4 fast pls"), ("13:00", "Bob", "h [Axi A1 Relic] rad 1/4 " + "bring your own snacks " * 12)]
    look(*chat)
    t = app.run_chat
    monkeypatch.setattr(t, "winfo_width", lambda: 900, raising=False)
    line = {app._chat_runs[i][0]["who"]: i for i in t.get_children()}
    t.selection_set(line["Ann"])
    app._run_picked()
    assert app.run_msg.text.cget("text") == "Ann: H [Lith G1 Relic] int 2/4 fast pls" and t.get_children(line["Ann"]) == [line["Ann"] + "~0"]
    look(*chat, ("13:00", "Cat", "H [Neo V9 Relic] rad 1/4"))                                               # the list changes: it stays there
    assert t.selection() == (line["Ann"],) and t.get_children(line["Ann"]) and len(t.get_children()) == 3
    app._sort(t, "host", False)
    assert [app._chat_runs[i][0]["who"] for i in t.get_children()] == ["Ann", "Bob", "Cat"]
    t.selection_set(line["Ann"] + "~0")                                                                     # Down: on to the next line
    app._run_picked()
    app._run_picked()
    assert t.selection() == (line["Bob"],) and not t.get_children(line["Ann"]) and len(t.get_children(line["Bob"])) == 2       # (a long one)
    app._clear_runs()
    assert not t.order and app.run_msg.text.cget("text") == ""


def test_runs_under_a_price_are_hidden(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    look(("12:59", "Ann", "H [Lith G1 Relic] int 2/4"), ("12:59", "Bob", "H [Axi A1 Relic] rad 1/4"), ("12:59", "Cat", "h any axi rad 2/4"))
    price = {r: app._chat_info[r]["price"] for r in ("Lith G1", "Axi A1")}
    low, high = sorted(price, key=price.get)
    assert price[low] < price[high]
    app.v_runs_least.set(str(price[high]))
    relics = lambda: {r[1] for r in run_lines(app)}
    assert relics() == {high, "Any Axi"} and "1 hidden" in app.lbl_runs.cget("text") and app.cfg["runs_least"] == str(price[high])
    assert app.run_watch._least() == price[high]                                                            # nothing hidden beeps
    app.set_runs_view("lately")
    assert {r["relic"] for r in app._late_rows.values()} == {high}
    app.set_runs_view("chat")
    app.v_runs_least.set("what")                                                                            # no number: everything
    assert relics() == {low, high, "Any Axi"}


def test_a_name_read_two_ways_is_one_player(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    look(("12:59", "EmberOwI", "H [Axi A1 Relic] rad 1/4"))                                                 # (an I here, an l in the next looks)
    look(("12:59", "EmberOwl", "H [Axi A1 Relic] rad 1/4"))
    look(("12:59", "EmberOwl", "H [Axi A1 Relic] rad 1/4"))
    assert [r[:2] for r in run_lines(app)] == [("EmberOwl", "Axi A1")]                                      # the way it was read most
    app._clear_runs()
    look(("12:59", "EmberOwI", "H [Axi A1 Relic] rad 1/4"))
    assert not app.run_chat.order


def test_runs_go_by_time_unless_you_sort_them(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    chat = [("12:58", "Ann", "H [Axi A1 Relic] rad"), ("13:00", "Bob", "H [Lith G1 Relic] int"), ("13:00", "Cat", "H [Neo V9 Relic] rad")]
    look(*chat)
    hosts = lambda: [r[0] for r in run_lines(app)]
    assert hosts() == ["Ann", "Bob", "Cat"]                                                                 # like chat: the newest at the bottom
    look(*chat, ("13:00", "Ann", "H [Axi A1 Relic] rad 2/4"))                                               # posted again: down there
    assert hosts() == ["Bob", "Cat", "Ann"] and app.run_chat.top == 1                                       # it follows along
    monkeypatch.setattr(app.run_chat, "yview", lambda: (1 / 3, 2 / 3), raising=False)                       # you scrolled up, to Cat
    app.run_chat._follow = False
    look(*chat, ("13:00", "Ann", "H [Axi A1 Relic] rad 2/4"), ("13:00", "Dee", "H [Axi A1 Relic] rad 1/4"))
    assert hosts() == ["Bob", "Cat", "Ann", "Dee"] and app.run_chat.top == 1 / 4                            # Cat's still at the top
    app._sort(app.run_chat, "host", False)
    look(*chat, ("13:00", "Abe", "H [Axi A1 Relic] rad 2/4"))
    assert hosts() == ["Abe", "Ann", "Bob", "Cat", "Dee"]


def test_run_columns_fit_their_text(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    look(("13:00", "A_Player_With_A_Long_Name", "H [Axi A1 Relic] rad 1/4"))
    t = app.run_chat
    wide = lambda text: gui.text_width(app, text, gui.ui_font(9))
    assert t._want["host"] >= wide("A_Player_With_A_Long_Name") + 8 and t._want["best"] >= wide(t.rows[t.order[0]]["best"]) + 8
    got = {}
    monkeypatch.setattr(app, "_set_widths", lambda tree, cols, width: (got.clear(), got.update(width)))
    fit = lambda w: app._fit_text(t, w, list(t._show), list(t._give_way))
    fit(2000)
    assert all(got[c] >= t._want[c] for c in t._col_ids) and 1900 < sum(got.values()) <= 2000
    fit(sum(t._want[c] for c in t._col_ids) - t._want["sets"] - t._want["ev"] - t._want["kind"] - 40)       # these go first, then the part's name gets shorter
    assert not {"sets", "ev", "kind"} & set(got) and got["have"] == t._want["have"] and got["host"] == t._want["host"] and got["best"] < t._want["best"]


def test_clear_empties_the_runs_and_keeps_lately(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch, runs_others=True)
    chat = [("12:58", "Ann", "H [Lith G1 Relic] int 1/4"), ("12:59", "Cat", "Lf icebind"), ("13:00", "Bob", "H [Axi A1 Relic] rad 1/4"),
            ("13:00", "Bob", "H [Axi A1 Relic] rad 2/4"), ("13:00", "Ann", "2/4")]
    look(*chat)
    assert {r[0] for r in run_lines(app)} == {"Ann", "Bob"} and app.run_groups.order
    log = json.dumps(app.run_log.hours, sort_keys=True)
    assert "Axi A1|Radiant" in log
    app.b_runs_clear.cget("command")()
    assert not app.run_chat.order and not app.run_groups.order and app.run_watch is not None
    look(*chat)                                                                                             # still on screen: they stay away
    assert not app.run_chat.order and not app.run_groups.order and json.dumps(app.run_log.hours, sort_keys=True) == log
    look(*chat, ("13:00", "Bob", "H [Axi A1 Relic] rad 3/4"), ("13:00", "Dee", "H [Neo V9 Relic] rad 1/4"))        # new ones come in
    assert {(r[0], r[3]) for r in run_lines(app)} == {("Bob", "3/4"), ("Dee", "1/4")}
    app.toggle_run_watch()
    app.b_runs_clear.cget("command")()                                                                      # (off: nothing to clear)


def test_run_whispers(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    look(("13:00", "Some Player", "H [Axi A1 Relic] rad 1/4"), ("13:00", "Bob", "lf [Lith G1 Relic]"), ("13:00", "Cat", "h any axi rad 2/4"),
         ("13:00", "Dee", "lf/h [Axi A1 Relic] rad"))
    got = {app.run_chat.rows[i]["host"]: app._run_whisper(i) for i in app.run_chat.order}
    assert got == {"Some Player": "/w 'Some Player' inv", "Bob": "/w Bob i can host [Lith G1 Relic]", "Cat": "/w Cat inv", "Dee": "/w Dee inv"}
    app.cfg["run_messages"] = {"host": "inv {relic} pls"}
    ids = {app.run_chat.rows[i]["host"]: i for i in app.run_chat.order}
    assert app._run_whisper(ids["Some Player"]) == "/w 'Some Player' inv [Axi A1 Relic] rad pls" and app._run_whisper(ids["Cat"]) == "/w Cat inv axi rad pls"
    app._copy_run(ids["Dee"])
    assert app._last_copied == "/w Dee inv [Axi A1 Relic] rad pls"
    d = gui.RunMessagesDialog(app)
    d.v["host"].set("inv")
    d.v["own"].set("hosting {relic} {squad}")
    d.save()
    assert app.cfg["run_messages"] == {"own": "hosting {relic} {squad}"}                                   # only what's different


def test_run_send_right_away(gui, web, data_dir, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    started = []
    monkeypatch.setattr(app, "_start_autopost", lambda: (started.append(1), setattr(app, "_autopost_live", True)))
    look(("13:00", "Ann", "H [Axi A1 Relic] rad 1/4"), ("13:00", "Bob", "H [Lith G1 Relic] int 1/4"))
    ann, bob = ({app.run_chat.rows[i]["host"]: i for i in app.run_chat.order}[n] for n in ("Ann", "Bob"))
    says = lambda i: app.run_chat.rows[i]["copy"]
    gui.messagebox.answer = False                                                                          # changed my mind at the explanation
    app._send_run(ann)
    assert not os.path.exists(core.RUN_WHISPER_FILE) and says(ann) == "Send" and not started
    gui.messagebox.answer = True
    app._send_run(ann)
    app._send_run(ann)                                                                                     # clicked twice: once
    (n, _at, text, click), = [l.split("\t") for l in open(core.RUN_WHISPER_FILE, encoding="utf-8").read().splitlines()]
    assert text == "/w Ann inv" and n[1:] == click.split("|")[0] and says(ann) == "Sending…" and started == [1]
    with open(core.WHISPER_SENT_FILE, "w", encoding="utf-8") as f:
        f.write(n + "\n")
    app._poll_run_sends()
    assert says(ann) == "Sent ✓" and not os.path.exists(core.RUN_WHISPER_FILE) and not os.path.exists(core.WHISPER_FILE)
    app._send_run(bob)
    with open(core.WHISPER_SENT_FILE, "a", encoding="utf-8") as f:
        f.write(f"-{app._run_clicks}\n")
    app._poll_run_sends()
    assert says(bob) == "Try again" and "didn't go out" in app.v_status.get()
    app.run_watch.state, app.run_watch.blind = "", 9                                                       # a loading screen
    app._send_run(bob)
    assert not app._run_sends and "can't see chat" in app.v_status.get()


def test_tab_helper_answers_the_autopost_script(gui, data_dir, monkeypatch):
    class Reader:
        def read_tab(self, *box):
            return "private" if box == (10, 600, 500, 300) else ""

        def read(self, *_box, passes=None):
            raise core.OcrError("no reader")

        def close(self):
            pass
    monkeypatch.setattr(core, "ScreenReader", Reader)
    there, answer = threading.Event(), core.answer_tab                  # (Windows doesn't open a file that's just being replaced: read it after that)
    monkeypatch.setattr(core, "answer_tab", lambda *a: (answer(*a), there.set()))

    class App:
        cfg = {"watch_area_chat": [10, 600, 500, 300]}
    helper = gui.TabHelper(App())
    for n, (area, tab) in enumerate((([10, 600, 500, 300], "private"), ([1, 1, 5, 5], ""))):              # (the second: the reader fails)
        App.cfg["watch_area_chat"] = area
        with open(core.CHAT_ASK_FILE, "w", encoding="utf-8") as f:
            f.write(f"{n} 0 0 1920 1080\n")
        assert there.wait(5)
        there.clear()
        assert open(core.CHAT_TAB_FILE).read() == f"{n} {tab}"
    helper.close()


def test_runs_lately(gui, web, data_dir, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    look(("12:57", "Ann", "H [Lith G1 Relic] int 1/4"), ("12:58", "Bob", "lf [Axi A1 Relic] rad"), ("12:59", "Cat", "lf [Axi A1 Relic] radshare"),
         ("12:59", "Eve", "lf [Axi A1 Relic]"), ("12:59", "Ann", "H [Lith G1 Relic] int 2/4"), ("13:00", "Dee", "H [Neo V9 Relic] rad 1/4"))
    app.set_runs_view("lately")
    rows = [app.run_late.rows[i] for i in app.run_late.order]
    assert [(r["relic"], r["ref"], r["looks"], r["joined"], r["hosts"], r["wait"]) for r in rows] == \
        [("Axi A1", "Rad 2 · any 1", 3, "", "", ""), ("Lith G1", "Int", "", 1, 1, "2 min"), ("Neo V9", "Rad", "", "", 1, "")]
    assert rows[0]["best"] and rows[0]["ev"].endswith(" Rad") and rows[1]["ev"].endswith(" Int") and app.lbl_host.cget("text") == "Click a relic below to host it"
    app.run_late.selection_set(app.run_late.order[1])
    app._host_picked()
    app.v_host_squad.set("2/4")
    assert app.lbl_host.cget("text") == "H [Lith G1 Relic] int 2/4"
    app._copy_host()
    assert app._last_copied == "H [Lith G1 Relic] int 2/4"
    app.v_host_relic.set("axi a1")
    app.v_host_ref.set("Radiant")
    assert app._host_says() == "H [Axi A1 Relic] rad 2/4"
    app.v_runs_hide_none.set(True)
    assert [app.run_late.rows[i]["relic"] for i in app.run_late.order] == ["Axi A1", "Lith G1"]
    app._on_close()
    assert "Ann" not in open(core.RUN_LOG_FILE, encoding="utf-8").read()


def test_runs_beep_over_a_price_or_for_words(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    app._runs_keep["runs_beep"].set(True)
    beeps = []
    monkeypatch.setattr(gui, "beep", lambda: beeps.append(1))
    app.v_beep_words.set("icebind, orb")
    look(("13:00", "Ann", "H [Axi A1 Relic] rad 1/4"), ("13:00", "Bob", "LF icebind"))
    assert not beeps                                                                                       # not a word, and someone without a group
    look(("13:00", "Cat", "H ice bind 1/6"))
    look(("13:00", "Cat", "H ice bind 1/6"))
    assert len(beeps) == 1
    app.v_beep_words.set("")
    app.v_beep_price.set("100000")
    look(("13:00", "Dee", "H [Axi A1 Relic] rad 1/4"))
    assert len(beeps) == 1
    app.v_beep_price.set("1")
    look(("13:00", "Eve", "H [Axi A1 Relic] rad 1/4"))
    assert len(beeps) == 2


def test_other_groups_in_recruiting_chat(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch)
    look(("13:00", "Ann", "H Icebind 1/6"), ("13:00", "Bob", "LF ice bind"), ("13:00", "Cat", "lf bounties on fornax"), ("13:00", "Dee", "H [Lith G1 Relic]"))
    assert not app.run_groups.frame.winfo_manager() and [r[0] for r in run_lines(app)] == ["Dee"]            # off at first
    app._runs_keep["runs_others"].set(True)
    seen = lambda: [(r["host"], r["kind"], r["slots"]) for r in (app.run_groups.rows[i] for i in app.run_groups.order)]
    assert seen() == [("Ann", "Hosting", "1/6"), ("Bob", "Looking", ""), ("Cat", "Looking", "")]
    app.v_runs_words.set("icebind, kuva")
    assert [r[0] for r in seen()] == ["Ann", "Bob"] and app.cfg["runs_words"] == "icebind, kuva"


def test_runs_beep_only_for_a_new_run_you_can_join(gui, web, monkeypatch):
    app, look = recruiting(gui, monkeypatch, runs_beep=True)
    app._runs_keep["runs_beep"].set(True)
    beeps = []
    monkeypatch.setattr(gui, "beep", lambda: beeps.append(1))
    look(("13:00", "Ann", "H [Neo V9 Relic] rad 1/4"), ("13:00", "Bob", "lf [Axi A1 Relic]"), ("13:00", "Cat", "H [Axi A1 Relic] rad 4/4"))
    assert not beeps
    look(("13:00", "Dee", "H [Axi A1 Relic] rad 1/4"))
    look(("13:00", "Dee", "H [Axi A1 Relic] rad 2/4"))
    assert len(beeps) == 1


def test_trade_watch_passes_recruiting_chat_on(gui, web, monkeypatch):
    app, tw, look, who = buyers_window(gui, monkeypatch, [])
    tw.reader.tab = "recruit"
    assert tw.paused                                                          # no buyers are read there
    app.run_watch = gui.RunWatch.__new__(gui.RunWatch)
    got, app.run_watch.asleep = [], False
    app.run_watch.on_read, app.run_watch.close = lambda *a: got.append(a), lambda: None
    app.q.put(("recruits", [("13:00", "Ann", "H [Axi A1 Relic]")], "on"))
    run_queue(app)
    assert got == [([("13:00", "Ann", "H [Axi A1 Relic]")], "on")]
    app.stop_trade_watch()


def test_trade_chat_skips_relics_you_have_enough_of(gui, web, monkeypatch, data_dir):
    app = gui.App()
    open_page(app, "Trade Chat")
    app.start()
    run(app)
    names = lambda: {app.chat_items.rows[i]["name"] for i in app.chat_items.order}
    monkeypatch.setattr(core, "current_inventory", lambda: ({"Lith G1": 25, "Axi A1": 3}, {}, time.time(), "test"))
    app._fill_chat()
    assert names() == {"Axi A1 Relic", "Lith G1 Relic"} and {c["title"]: c["own"] for c in app.chat_cards.cards.values()} == {"Axi A1": 3, "Lith G1": 25}
    app.v_chat_have.set(True)
    app._fill_chat()
    assert names() == {"Axi A1 Relic"} and app._chat_messages == ["WTB [Axi A1 Relic]"]
    app.v_chat_have_min.set(30)
    app._fill_chat()
    assert len(names()) == 2
    app._on_close()                                                                  # kept for next time
    again = gui.App()
    assert again.v_chat_have.get() and again.v_chat_have_min.get() == 30


def ledger(app):
    """The listings of listings_page, as if they've been up for three days and nothing came off."""
    saved, now = core.load_my_listings(), time.time()
    seen = {r["id"]: {"qty": r["qty"], "since": now - 3 * core.DAY, "down": 0, "drop": 0} for r in [*saved["items"], *saved["hidden"]]}
    core._write_json(core.LISTINGS_FILE, {**saved, "ts": now, "seen": seen})


def test_sales_alecaframe_missed(gui, web, monkeypatch, market, data_dir):
    # d, Dec 24: "it would be nice for reliquary to go through and make sure it was all accounted for". Dec 25: "this should only show things that are listed
    # more than I own", "Highlight the things that i have 0 of that are still listed"
    app = listings_page(gui, monkeypatch, market, web)
    page, now = app.listings, time.time()
    market.orders[1]["quantity"] = 5
    core.market_note_orders(market.orders, "tenno.", "pc", app._data["catalogue"])
    ledger(app)
    monkeypatch.setattr(core, "sold_in", lambda t, rater: t["sold"])
    page.show()
    assert page.missed == [] and page.b_sales.cget("text") == "Missed sales…"
    sale = lambda hours, *sold: {"ts": now - hours * 3600, "user": "Buyer", "plat_in": 5, "plat_out": 0, "gave": [], "got": [], "sold": list(sold)}
    app._stats["trades"] = [sale(30, ("serration", 0, 2)), sale(2, ("kronen_prime_set", None, 1))]
    page.show()
    assert page.missed == [] and page.b_sales.cget("text") == "Missed sales…"          # you have enough left for what's listed
    app._inv_items["serration"]["ranks"][0] = 3
    app._inv_items["kronen_prime_set"].update(complete=0, have=0, built=0)
    page.show()
    assert page.b_sales.cget("text") == "Missed sales (2)…" and page.tree.item("kronen_prime_set", "tags") == ("gone",)
    assert page.tree.item("serration rank=0", "tags") == ("loss",) and page.say.cget("text") == (
        "2 of your listings have more up than you own and can rank up (red). You have none left of 1. What you own is from just now.")
    app.go("Today")
    card = next(c for c in app.today.cards.what if c["id"] == "Listings")
    assert card["number"] == "2 to fix" and card["lines"][:2] == ["2 with more up than you own", "You have none left of 1"]
    app.go("Listings")
    # pressed: it looks at your listings as they are first
    looked, opened = [], []
    monkeypatch.setattr(app, "_get_my_listings", lambda *a: looked.append(a))
    real = gui.MissedSalesDialog
    monkeypatch.setattr(gui, "MissedSalesDialog", lambda *a: opened.append(real(*a)) or opened[-1])
    market.asked.clear()
    page.check_sales()
    assert page.busy and page.b_sales.cget("state") == "disabled"
    page.check_sales()
    settle(app)
    d = opened[0]
    assert len(looked) == len(opened) == 1 and not page.busy and market.asked == []
    cell = lambda key, *cols: [d.tree.set(key, c) for c in cols]
    assert d.tree.get_children("") == ["kronen_prime_set", "serration rank=0"]
    assert cell("kronen_prime_set", "tick", "name", "qty", "own", "gone", "to") == ["✓", "Kronen Prime Set", "1", "0", "1", "take down"]
    assert cell("serration rank=0", "tick", "name", "qty", "own", "gone", "to") == ["✓", "Serration R0", "5", "3", "2", "3"]
    assert [d.tree.item(i, "tags") for i in d.tree.get_children("")] == [("gone",), ("stripe",)] and d.b_go.cget("text") == "Fix 2 listings"
    assert d.lbl_say.cget("text") == ("You have none left of the red ones, but people can still buy them. Click one to leave it alone."
                                      "\nWhat you own is from just now.")
    # you'll get another one of the set, so that listing stays
    monkeypatch.setattr(d.tree, "identify_row", lambda y: "kronen_prime_set")
    d.click(types.SimpleNamespace(x=5, y=5))
    assert cell("kronen_prime_set", "tick") == [""] and d.tree.item("kronen_prime_set", "tags") == ("none",) and d.b_go.cget("text") == "Fix 1 listing"
    d.go()
    settle(app)
    assert [(m, b) for m, _p, b in market.asked if m != "GET"] == [("PATCH", {"platinum": 3, "quantity": 3, "visible": True})]
    assert d.tree.get_children("") == ["kronen_prime_set"] and page.b_sales.cget("text") == "Missed sales (1)…"
    d.tick_all()
    d.leave()                                                                        # "Leave them listed": it doesn't come back
    assert d.closed and page.missed == [] and len(market.orders) == 3
    page.check_sales()
    settle(app)
    assert len(opened) == 1 and page.say.cget("text") == "All good, you still have everything that's listed. What you own is from just now."
    app._inv_ts -= 2 * core.DAY
    page.check_sales()
    settle(app)
    assert page.say.cget("text").endswith("What you own is from 2 d ago, open AlecaFrame for a newer one.") and page.say.cget("foreground") == gui.PALETTES["light"]["orange"]
    monkeypatch.setattr(app, "_get_my_listings", lambda *a: (_ for _ in ()).throw(OSError("no internet")))
    page.check_sales()
    settle(app)
    assert "Couldn't load your listings" in page.say.cget("text")


def several_cells(d, key, *cols):
    return [d.tree.set(key, c) for c in cols]


def sellers(web):
    """What was asked about who sells something right now."""
    return [url for url in web.calls if "/top" in url]


def pick(d, key):
    """A click on one of its rows."""
    d.tree.identify_row = lambda y: y
    d.click(types.SimpleNamespace(x=1, y=key, x_root=0, y_root=0))


def test_listing_several_spares(gui, web, monkeypatch, market, data_dir):
    # d, Dec 24, on the picture of it: "add it". Dec 25: "it starts looking up cheapest sellers", "just use steady price maybe?"
    app = listings_page(gui, monkeypatch, market, web)
    page = app.listings
    market.orders.clear()
    core.market_note_orders([], "tenno.", "pc", app._data["catalogue"])
    monkeypatch.setattr(core, "MANY_SOLD", 5)
    cache = core.load_cache("pc")
    cache["serration"].update(steady=20)
    core.save_cache("pc", cache)
    web.tops = {"serration?rank=0": [(18, 9, "Someone")], "arcane_energize?rank=0": [(1, 1, "Someone")], "kronen_prime_set": [(300, 1, "Greedy")]}
    market.asked.clear()
    web.calls.clear()
    d = page.list_several()
    cell = lambda key, *cols: several_cells(d, key, *cols)
    assert sellers(web) == [] and market.asked == [] and d.b_go.cget("text") == "List 2 things" and d.b_go.cget("state") == "normal"   # there at once
    assert set(d.tree.get_children("")) == {"kronen_prime_set", "serration rank=0"}  # (the arcane goes for 8p, and it's 15p or more)
    assert cell("serration rank=0", "tick", "name", "own", "n", "ask", "usual", "low") == ["✓", "Serration R0", "300", "3", "20p", "20p", ""]
    assert "2 picked, about 260p if it all sells" in d.lbl_say.cget("text")
    # another amount, and how many
    d.v_amount.set("+2")
    d.v_most.set("1")
    assert cell("serration rank=0", "n", "ask") == ["1", "22p"] and app.cfg["many_amount"] == "+2" and app.cfg["many_most"] == 1
    d.v_amount.set("what")
    assert "That amount doesn't work" in d.lbl_say.cget("text") and app.cfg["many_amount"] == "+2"
    d.v_amount.set("+2")
    # the cheapest sellers, when you ask for them
    d.v_from.set("Cheapest seller")
    assert sellers(web) == [] and "2 have the steady price until you press Check cheapest sellers." in d.lbl_say.cget("text")
    d.check()
    assert d.b_low.cget("text") == "Stop checking" and d.b_go.cget("state") == "disabled" and "Looking up the cheapest sellers" in d.lbl_say.cget("text")
    settle(app)
    assert cell("serration rank=0", "tick", "ask", "low") == ["✓", "20p", "18p"] and app.cfg["many_start"] == "low"
    assert cell("kronen_prime_set", "tick", "ask") == ["", "302p"] and "odd" in d.tree.item("kronen_prime_set", "tags")          # 3 times the usual price: up to you
    assert "The orange one is far off the steady price, so it isn't picked." in d.lbl_say.cget("text")
    n = len(sellers(web))
    d.check()
    assert len(sellers(web)) == n and "from the last 30 minutes" in d.lbl_say.cget("text")
    # a price of your own
    monkeypatch.setattr(d.tree, "bbox", lambda *a: (0, 0, 50, 20))
    d.edit("kronen_prime_set", "ask")
    d.end_edit(False, True)                                                          # Esc: it isn't ticked for that
    assert cell("kronen_prime_set", "tick", "ask") == ["", "302p"]
    monkeypatch.setattr(d.tree, "identify_row", lambda y: "kronen_prime_set")
    d.click(types.SimpleNamespace(x=5, y=5))                                         # (a double-click is a click first)
    d.edit("kronen_prime_set", "ask")
    d.end_edit(False, True)
    assert cell("kronen_prime_set", "tick", "ask") == ["", "302p"]
    d.edit("kronen_prime_set", "ask")
    d.editor[2].set("110")
    d.end_edit(True, True)
    assert cell("kronen_prime_set", "tick", "ask", "n") == ["✓", "110p", "1"] and d.b_go.cget("text") == "List 2 things"
    assert [m for m, *_ in market.asked if m != "GET"] == []                         # nothing goes up by looking at it
    d.go()
    settle(app)
    assert sorted((o["itemId"], o["platinum"], o["quantity"]) for o in market.orders) == [("id-kronen_prime_set", 110, 1), ("id-serration", 20, 1)]
    assert d.tree.get_children("") == [] and "Listed 2 things." in d.lbl_say.cget("text")
    d.close()
    app._inv_items = {}
    page.list_several()
    assert "don't have any spares" in page.say.cget("text") or "AlecaFrame's saved inventory" in page.say.cget("text")
    os.remove(core.LISTING_ON_FILE)
    assert page.list_several() is None


def test_sorting_the_things_to_list(gui, web, monkeypatch, market, data_dir):
    # d, Dec 25: "for the list several menu, i should be able to sort by price or spares or any of the columns"
    app = listings_page(gui, monkeypatch, market, web)
    row = lambda slug, own, usual, sold: {"slug": slug, "name": slug.title(), "of": {}, "item": {"slug": slug}, "own": own, "usual": usual, "sold": sold}
    d = gui.ListSeveralDialog(app, [row("b", 9, 40, 90), row("a", 100, 20.4, 80), row("c", 20, 100, 700)])
    order, click = lambda: "".join(d.tree.get_children("")), lambda col: app._sort(d.tree, col, col in d.tree._numeric)
    assert order() == "bac"
    for col, want in (("ask", "cba"), ("own", "acb"), ("sold", "cba"), ("name", "abc"), ("usual", "cba")):
        click(col)
        assert (col, order()) == (col, want)
    pick(d, "b")
    assert order() == "cba" and d.tree.set("b", "tick") == "" and d.b_go.cget("text") == "List 2 things"                       # it stays where it is
    click("tick")
    assert order()[-1] == "b"
    d.v_amount.set("+5")                                                             # sorted again, the way you left it
    assert order()[-1] == "b" and d.tree.set("a", "ask") == "25p"
    d.close()


def pick_menu(app, tree, *iids):
    tree.selection_set(iids)
    app._row_menu(tree, types.SimpleNamespace(x_root=0, y_root=0, y=iids[0]))
    return app.row_menu


def test_list_what_you_picked(gui, web, monkeypatch, market, data_dir):
    # d, Dec 25, on the Sets page with 4 picked: "put an option in the right click menu, which brings me to a price confirmation screen where I can edit"
    app = listings_page(gui, monkeypatch, market, web)
    monkeypatch.setattr(core, "MANY_SOLD", 5)
    app.go("Mods")
    t = app.inv_trees["Mods"]
    monkeypatch.setattr(t, "identify_row", lambda y: y)
    m = pick_menu(app, t, "serration")
    assert "List on warframe.market…" in m.labels()
    m.pick("List on warframe.market…")
    settle(app)
    assert isinstance(app.list_dlg, gui.ListingDialog)
    app.list_dlg.close()
    market.asked.clear()
    web.calls.clear()
    made = []
    real = gui.ListSeveralDialog.__init__
    monkeypatch.setattr(gui.ListSeveralDialog, "__init__", lambda self, *a, **k: made.append(self) or real(self, *a, **k))
    app.list_picked([app._inv_items["serration"], app._inv_items["arcane_energize"]], [], [])
    d = made[-1]
    assert sellers(web) == [] and market.asked == [] and d.kind == "picked" and d.v_least.get() and len(d.boxes) == 2          # no "Worth at least" for what you picked
    # both ranks are up already: they show, and stay the way they are
    assert several_cells(d, "serration rank=0", "tick", "name", "ask") == ["", "Serration R0 (listed)", "3p"]
    pick(d, "serration rank=0")
    assert d.tree.set("serration rank=0", "tick") == "" and "listed already" in d.lbl_say.cget("text")
    d.tree.bbox = lambda *a: (0, 0, 50, 20)
    d.double(types.SimpleNamespace(x=1, y="serration rank=0"))
    assert d.editor is None
    d.close()
    # not up: ticked, at the steady price, and only sent when you press it
    market.orders.clear()
    core.market_note_orders([], "tenno.", "pc", app._data["catalogue"])
    app.go("Sets")
    sets = app.inv_trees["Sets"]
    monkeypatch.setattr(sets, "identify_row", lambda y: y)
    m = pick_menu(app, sets, *sets.get_children(""))
    m.pick(f"List {len(sets.get_children(''))} on warframe.market…")
    d = made[-1]
    assert several_cells(d, "kronen_prime_set", "tick", "own", "n", "ask") == ["✓", "2", "2", "100p"] and market.asked == []
    d.go()
    settle(app)
    assert [(o["itemId"], o["platinum"], o["quantity"]) for o in market.orders] == [("id-kronen_prime_set", 100, 2)]
    d.close()
    # the same menu on a card
    app.go("Sets")
    m = pick_menu(app, sets, "kronen_prime_set")
    assert "List on warframe.market…" in m.labels()
    # not where it's up already, and not without listing
    app.go("Listings")
    lt = app.listings.tree
    monkeypatch.setattr(lt, "identify_row", lambda y: y)
    assert not any("List on" in x for x in pick_menu(app, lt, lt.get_children("")[0]).labels())
    os.remove(core.LISTING_ON_FILE)
    assert not any("warframe.market" in x for x in pick_menu(app, sets, "kronen_prime_set").labels())


def test_list_the_relics_you_picked(gui, web, monkeypatch, market, data_dir):
    from test_core import INV_CATALOGUE
    app = listings_page(gui, monkeypatch, market, web)
    relic = lambda name: {"slug": name.lower().replace(" ", "_") + "_relic", "id": "id-" + name, "tags": ["relic"], "i18n": {"en": {"name": name + " Relic"}},
                          "subtypes": ["intact", "exceptional", "flawless", "radiant"]}
    app._data["catalogue"] = [*INV_CATALOGUE, relic("Axi A1"), relic("Lith G1")]
    app.mine_rows = [{"relic": "Axi A1", "qty": 12}, {"relic": "Lith G1", "qty": 3}]
    app._inv_detail = {"Axi A1": {"Intact": 10, "Radiant": 2}, "Lith G1": {"Radiant": 3}}
    monkeypatch.setattr(core, "kind_steady", lambda items, platform="pc": {"axi_a1_relic subtype=intact": (11.4, 900), "axi_a1_relic subtype=radiant": (30, 40)})
    t = app.mine
    for iid in "ab":
        t.insert("", "end", iid=iid, values=("",) * len(t.cols))
    monkeypatch.setattr(app, "_item_name", lambda tree, iid: {"a": "Axi A1", "b": "Lith G1"}[iid])
    monkeypatch.setattr(t, "identify_row", lambda y: y)
    made = []
    real = gui.ListSeveralDialog.__init__
    monkeypatch.setattr(gui.ListSeveralDialog, "__init__", lambda self, *a, **k: made.append(self) or real(self, *a, **k))
    pick_menu(app, t, "a", "b").pick("List 2 on warframe.market…")
    d = made[-1]
    assert several_cells(d, "axi_a1_relic subtype=intact", "tick", "name", "own", "n", "ask") == ["✓", "Axi A1 Intact", "10", "3", "11p"]
    assert several_cells(d, "axi_a1_relic subtype=radiant", "tick", "ask") == ["", "30p"]
    assert several_cells(d, "lith_g1_relic subtype=radiant", "tick", "ask", "usual") == ["", "", "none"] and "1 has no steady price" in d.lbl_say.cget("text")
    pick(d, "lith_g1_relic subtype=radiant")                                          # no price, so there's nothing to tick yet
    assert d.tree.set("lith_g1_relic subtype=radiant", "tick") == "" and d.b_go.cget("text") == "List 1 thing"
    d.close()
    # just one: which refinement, and what that goes for
    pick_menu(app, t, "a").pick("List on warframe.market…")
    w = app.list_dlg
    settle(app)
    assert w.kind() == {"subtype": "intact"} and w.v_price.get() == "11" and "you have 10" in w.v_kind["subtype"].get()
    w.v_kind["subtype"].set(next(x for x in w.v_kind["subtype"].box["values"] if "Radiant" in x) if hasattr(w.v_kind["subtype"], "box") else "Radiant, you have 2")
    assert w.kind() == {"subtype": "radiant"} and w.usual()[0] == 30
    w.close()


def test_list_ayatans_you_picked(gui, web, monkeypatch, market, data_dir):
    # d, Dec 25: "Ayatans and a few Misc things have to be listed one at a time." "why is that" "isn't that similar to a mod's rank?"
    app = listings_page(gui, monkeypatch, market, web)
    market.orders.clear()
    core.market_note_orders([], "tenno.", "pc", app._data["catalogue"])
    slug = "ayatan_anasa_sculpture"
    monkeypatch.setattr(core, "kind_steady", lambda items, platform="pc": {f"{slug} amberStars=2": (8, 900), f"{slug} amberStars=0": (6, 40)})
    made = []
    real = gui.ListSeveralDialog.__init__
    monkeypatch.setattr(gui.ListSeveralDialog, "__init__", lambda self, *a, **k: made.append(self) or real(self, *a, **k))
    things = [app._inv_items[slug], app._inv_items["kronen_prime_set"]]
    app.list_picked(things, [], [])
    d, key = made[-1], slug + " ?"
    assert several_cells(d, key, "tick", "kind", "ask", "usual") == ["", "Pick… ▾", "", ""] and "Pick the kind for 1 of them first" in d.lbl_say.cget("text")
    d.tick_all()
    d.tick_all()                                                                     # (off and on again: still nothing to list of that one)
    assert d.tree.set(key, "tick") == "" and d.b_go.cget("text") == "List 1 thing"
    pick(d, key)                                                                     # a click asks which one it is, with what each goes for
    assert d.menu.labels() == ["Full (2 amber), 8p", "Empty, 6p", "1 amber"]
    d.menu.pick("Empty, 6p")
    assert several_cells(d, key, "tick", "kind", "own", "ask") == ["✓", "Empty ▾", "2", "6p"] and d.b_go.cget("text") == "List 2 things"
    d.go()
    settle(app)
    assert sorted((o["itemId"], o["platinum"], o.get("amberStars")) for o in market.orders) == [("id-" + slug, 6, 0), ("id-kronen_prime_set", 100, None)]
    assert list(d.tree.get_children("")) == [] and "Listed 2 things." in d.lbl_say.cget("text")
    d.close()
    # your inventory says which ones they are: two rows, nothing to pick. The full ones are up now
    app._inv_items[slug]["kinds"] = [[{"amberStars": 0}, 1], [{"amberStars": 2}, 1]]
    app.list_picked(things, [], [])
    d = made[-1]
    assert several_cells(d, slug + " amberStars=2", "tick", "name", "kind", "own", "ask") == ["✓", "Ayatan Anasa Sculpture", "Full", "1", "8p"]
    assert several_cells(d, slug + " amberStars=0", "tick", "name", "kind") == ["", "Ayatan Anasa Sculpture (listed)", "Empty"]
    d.close()
    # by itself: the same prices, and the ones you have the most of
    app._inv_items[slug]["kinds"] = [[{"amberStars": 2}, 2]]
    w = app._open_listing(app._inv_items[slug], core.item_values(app._inv_items[slug], core.load_cache("pc")))
    settle(app)
    assert w.kind() == {"amberStars": 2} and w.v_price.get() == "8" and "Goes for about 8p." in w.lbl_price.cget("text")
    w.close()


def test_list_the_rivens_you_picked(gui, monkeypatch, market, data_dir):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    open(core.LISTING_ON_FILE, "w").close()
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(), core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    lows = core.rivens_you_have()
    monkeypatch.setattr(core, "load_riven_lows", lambda: {r["weapon"]: {"low": 29} for r in lows})
    monkeypatch.setattr(core, "market_riven_weapons", lambda platform: [
        {"slug": core.riven_slug(r["weapon"]), "i18n": {"en": {"name": r["weapon"]}}} for r in lows])
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE, "platform": "pc"}
    app.cfg["aleca_dat"] = True
    app.nb.select(gui.TAB_INV)
    app._inv_open_page("Rivens", True)
    app._fill_inv()
    app.set_market(core.market_sign_in(market.EMAIL, market.PASSWORD))
    core.save_settings(wfm_user="tenno.")
    t = app.inv_trees["Rivens"]
    monkeypatch.setattr(t, "identify_row", lambda y: y)
    made = []
    real = gui.ListSeveralDialog.__init__
    monkeypatch.setattr(gui.ListSeveralDialog, "__init__", lambda self, *a, **k: made.append(self) or real(self, *a, **k))
    market.asked.clear()
    n = len(t.get_children(""))
    pick_menu(app, t, *t.get_children("")).pick(f"List {n} on warframe.market…")
    d = made[-1]
    assert isinstance(d, gui.ListRivensDialog) and market.asked == [] and d.b_low is None and d.cb_from is None and "Rivens have no steady price" in d.lbl_say.cget("text")
    sobek = next(i for i in d.tree.get_children("") if d.tree.set(i, "name").startswith("Sobek"))
    assert several_cells(d, sobek, "ask", "usual") == ["29p", "29p"]
    for i in d.tree.get_children(""):
        d.picked[i] = i == sobek
    d.v_amount.set("+5")
    assert d.tree.set(sobek, "ask") == "34p" and d.b_go.cget("text") == "List 1 riven" and "many_amount" not in {k for k, v in app.cfg.items() if v == "+5"}
    d.go()
    settle(app)
    assert [(a["starting_price"], a["buyout_price"]) for a in market.auctions] == [(34, 34)] and "Listed 1 riven." in d.lbl_say.cget("text")
    assert next(r["price"] for r in core.rivens_you_have() if r["weapon"] == "Sobek") == 34
    d.close()


def test_search_everything(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web)
    app._data.update(contents={"Axi A1": {}, "Lith G1": {}}, relic_data=[])
    app.open_search()
    d, t = app.find_dlg, app.find_dlg.tree
    assert t.get_children("") == [] and "Any item, page or tab" in t._empty.cget("text")
    app.open_search()
    assert app.find_dlg is d                                                         # one at a time
    d.v_find.set("kron")
    rows = lambda: [[t.set(i, c) for c in ("name", "page", "have", "price", "more")] for i in t.get_children("")]
    assert rows() == [["Kronen Prime Set", "Sets", "2", "100p", "you list 1 for 130p"], ["Kronen Prime Blade", "Prime Parts", "4", "20p", ""],
                      ["Kronen Prime Handle", "Prime Parts", "5", "10p", ""]]
    d.v_find.set("serr")
    assert rows() == [["Serration", "Mods", "301", "2.5p", "46p at max rank, you list 1 for 75p, you list 1 for 3p"]]
    d.v_find.set("zzz")
    assert rows() == [] and t._empty.cget("text") == "Nothing like that"
    d.open()                                                                         # Enter with nothing found does nothing
    assert app.find_dlg is d
    # Down, then Enter
    d.v_find.set("kron")
    d.step(1)
    d.open()
    assert app.find_dlg is None and app._page() == "Prime Parts" and app.v_inv_find.get() == "Kronen Prime Blade"
    for text, page in (("kronen set", "Sets"), ("planner", "Planner"), ("serration", "Mods"), ("axi a1", "Relics")):
        app.open_search()
        app.find_dlg.v_find.set(text)
        app.find_dlg.open()
        assert app._page() == page and app.find_dlg is None


def test_search_everything_lists_the_relics_too(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web)
    blade, handle = "Kronen Prime Blade", "Kronen Prime Handle"
    app._data.update(contents={"Axi A1": {"Intact": {blade: 2, handle: 11}}, "Lith G1": {"Intact": {handle: 25.33, "Forma Blueprint": 11}},
                               "Meso K2": {"Intact": {handle: 2, blade: 11}}, "Neo Z1": {"Intact": {"Forma Blueprint": 11}}}, relic_data=[])
    monkeypatch.setattr(core, "current_inventory", lambda: ({"Meso K2": 3}, {}))
    app.open_search()
    d, t = app.find_dlg, app.find_dlg.tree
    rows = lambda: [[t.set(i, c) for c in ("name", "page", "have", "price", "more")] for i in t.get_children("")]
    d.v_find.set("kronen")
    assert [r[0] for r in rows()] == ["Kronen Prime Set", blade, handle, "Meso K2", "Lith G1", "Axi A1"]        # under the parts, yours first
    assert rows()[3:5] == [["Meso K2", "Relics", "3", "20p", "best part: Kronen Blade, also Kronen Handle"], ["Lith G1", "Relics", "", "10p", f"best part: {handle}"]]
    d.v_find.set("kronen handle")
    assert rows()[1:3] == [["Meso K2", "Relics", "3", "20p", "has Kronen Handle, best part: Kronen Blade"], ["Lith G1", "Relics", "", "10p", f"best part: {handle}"]]
    assert "more relics" not in d.lbl_say.cget("text")
    # too many: it says so. One you search by its own name is there once
    monkeypatch.setattr(d, "MOST_RELICS", 1)
    d.v_find.set("kronen")
    assert [r[0] for r in rows()][3:] == ["Meso K2"] and "2 more relics have it" in d.lbl_say.cget("text")
    d.v_find.set("axi a1")
    assert [r[0] for r in rows()] == ["Axi A1"] and "more relics" not in d.lbl_say.cget("text")
    d.v_find.set("lith kronen")
    d.open()
    assert app._page() == "Relics" and app.v_lookup.get() == "Lith G1" and app.find_dlg is None


def found_places(d):
    return [(d.found[i][1].name, d.found[i][1].where) for i in d.tree.get_children("") if d.found[i][0] == "place"]


def test_search_everything_finds_pages_and_tabs(gui, web, monkeypatch, market, data_dir):
    # d, Dec 26: "I should be able to search for the tabs and sub tabs also"
    app = listings_page(gui, monkeypatch, market, web)
    monkeypatch.setattr(app.planner, "ask_baro", lambda: None)
    monkeypatch.setattr(app.world, "ask", lambda *a, **k: None)

    def find(text):
        app.open_search()
        app.find_dlg.v_find.set(text)
        return found_places(app.find_dlg)

    def go(text):
        assert find(text), text
        app.find_dlg.open()
        assert app.find_dlg is None
        return app._page()

    # every page and every tab has words here: a new one shows up in this test until it does
    places = [(p.name, p.where) for p in gui.all_places(app)]
    assert set(gui.PAGE_WORDS) == set(gui.PAGES) and len(places) == len(set(places))
    tabs = [(v, page) for page, (_key, views, _tips, _help) in gui.VIEW_PAGES.items() for v in views] + [(v, "Stats") for v in gui.STAT_PAGES] + \
        [(name, "Trade Chat") for name, _kinds, _tip in gui.CHAT_LISTS] + [(name, "Trade Watch") for name, _tip in gui.WATCH_VIEWS.values()] + \
        [(name, "Relic Runs") for name, _tip in gui.RUN_VIEWS.values()] + [(gui.TRADE_BEST, "Trades"), (gui.TRADE_RIVENS, "Trades")]
    assert set(tabs) <= set(places) and {name for name, where in places if where == "World state"} >= {app.world_bar.BOXES[w] for w in gui.BOX_WORDS}
    for p in gui.all_places(app):
        assert (p.name, p.where) in find(p.name), p.name
        assert isinstance(p.says() if callable(p.says) else p.says, str), p.name
    # by name, by another word for it, with its page's name, and by the group it's in
    assert find("rank up")[0] == ("Rank up", "Planner") and find("set flips") == [("Set flips", "Deals")] and find("stats week") == [("Week", "Stats")]
    assert find("market")[:3] == [("Listings", "Market"), ("Contracts", "Market"), ("Deals", "Market")] and ("Theme", "Settings") in find("dark mode")
    assert find("arbi")[0] == ("Arbitration schedule", "World state") and find("f9") == [("Auto-post keys", "Settings")] and find("pl") == [] == find("zzz")
    assert [n for n, w in find("fissures")][:2] == ["Fissures", "Lith fissures"] and ("Lith fissures", "World state") not in find("lith")
    assert find("lith fissure") == [("Lith fissures", "World state")]
    # it opens the tab, not just the page
    assert go("vosfor") == "Planner" and app.cfg[gui.VIEW_PAGES["Planner"][0]] == "Vosfor"
    assert go("projections") == "Insights" and app.cfg[gui.VIEW_PAGES["Insights"][0]] == "Projections"
    assert go("worth stats") == "Stats" and app.cfg["stat_page"] == "Worth"
    assert go("kuva") == "Stats" and (app.cfg["stat_page"], app.cfg["stat"]) == ("Graphs", "Kuva")
    assert go("lately") == "Relic Runs" and app.cfg["runs_view"] == "lately"
    assert go("best sellers") == "Trades" and app.cfg["trade_view"] == gui.TRADE_BEST
    assert go("price check") == "Trade Watch" and app.cfg["watch_view"] == "prices"
    app.go("Mods")
    app.set_scope(False)
    assert not app._is_mine("Mods") and go("my mods") == "Mods" and app._is_mine("Mods")
    assert go("vaulted relics") == "Relics" and app._is_mine("Relics") and app.v_mine_vaulted.get() == gui.VAULTED_ANY[1]
    # while the item list is loading: the pages already work
    data, app._data = app._data, None
    assert find("planner")[0] == ("Planner", "Page") and "Still loading" in app.find_dlg.lbl_say.cget("text")
    assert find("serration") == [] and app.find_dlg.tree._empty.cget("text") == "Loading the item list…"
    app.find_dlg.close()
    app._data = data
    # an item goes before a page that you only call that, a page that's called that goes first
    d = (app.open_search(), app.find_dlg)[1]
    d.things = [*core.everything(app._data["catalogue"], {}), ("Steel Fiber", "Mods", "steel_fiber")]
    d.data = app._data
    d.read_at = time.time()
    monkeypatch.setattr(d, "_known", lambda: True)
    d.items, d.relics, d.rivens, d.have, d.up = {}, {}, [], set(), {}
    d.v_find.set("steel")
    assert [d.found[i][0] for i in d.tree.get_children("")][:2] == ["Mods", "place"]


def test_search_everything_finds_what_varzia_and_baro_have(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web)
    asked, now = [], time.time()
    monkeypatch.setattr(app.planner, "ask_baro", lambda: asked.append(1))
    monkeypatch.setattr(core, "_resurgence", {"refs": ["/x"], "until": now + 14 * core.DAY, "later": []})
    app._data.update(contents={"Axi K1": {"Intact": {"Kronen Prime Blade": 2}}, "Lith G1": {"Intact": {"Forma Blueprint": 11}}}, relic_data=[])
    app._inv_all_rows()
    app._inv_vaulted = {"kronen_prime_set": core.RESURGENCE, "kronen_prime_blade": core.RESURGENCE}
    monkeypatch.setattr(app, "_inv_all_rows", lambda *a, **k: None)
    monkeypatch.setattr(core, "relic_vaulted_map", lambda catalogue: {"axi k1": core.RESURGENCE, "lith g1": False})
    app.open_search()
    d, t = app.find_dlg, app.find_dlg.tree
    rows = lambda: [[t.set(i, c) for c in ("name", "page", "have", "price", "more")] for i in t.get_children("")]
    until = core.resurgence_until_text()
    d.v_find.set("varzia")
    assert found_places(d) == [("Varzia", "Insights")] and [r[:2] for r in rows()] == [["Varzia", "Price trends"], ["Axi K1", "Relics"], ["Kronen Prime Set", "Sets"]]
    assert rows()[1][4] == f"Varzia has it until {until}, best part: Kronen Prime Blade" and rows()[2] == ["Kronen Prime Set", "Sets", "2", "100p", f"Varzia has it until {until}, you list 1 for 130p"]
    d.v_find.set("varzia blade")
    assert [r[0] for r in rows()] == ["Axi K1", "Kronen Prime Blade", "Varzia"]                                # her stuff, then the page about her
    d.v_find.set("vaulted sets")
    assert [r[0] for r in rows()] == ["Kronen Prime Set"]
    monkeypatch.setattr(d, "MOST", 1)
    d.v_find.set("varzia")
    assert len(rows()) == 2 and "1 more, add a word" in d.lbl_say.cget("text")
    monkeypatch.setattr(d, "MOST", 60)
    # Baro: only when he's coming, then what he has once that's known
    d.v_find.set("baro")
    assert rows() == [["Baro", "Planner", "", "", gui.PLAN_VIEWS["Baro"]]] and asked
    got = [{"slug": "serration", "ducats": 300, "per": 5.0}]
    monkeypatch.setattr(core, "baro_rows", lambda *a: got)
    visit = {"from": now - 60, "until": now + core.DAY, "where": "Kronia Relay (Saturn)", "stock": []}
    app.planner.got_baro(visit)
    assert rows()[0][4].startswith("Here until ") and rows()[0][4].endswith("Kronia Relay (Saturn)")
    assert rows()[1][:2] == ["Serration", "Mods"] and rows()[1][4].startswith(gui.with_sign("Baro has it, 300 ducats, 5p per 100 ducats"))
    app.planner.baro = {**visit, "from": now + 60}
    d.groups.clear()
    d.fill()
    assert len(rows()) == 1 and rows()[0][4].startswith("Comes ")
    # picking one for the wanted list: items only
    d.close()
    d = gui.SearchDialog(app, lambda item: asked.append(item["slug"]))
    d.v_find.set("planner")
    assert not d.found
    d.v_find.set("varzia sets")
    d.open()
    assert asked[-1] == "kronen_prime_set"


def test_every_search_result_opens_its_own_page_with_it_picked(gui, web, monkeypatch, market, data_dir):
    # d, Dec 26: "Ensure that every search result can be clicked on to bring you to its main page"
    app = listings_page(gui, monkeypatch, market, web)
    prime = {"blueprint": "Ash Prime Blueprint", "relics": [], "vaulted": True, "ducats": 45, "age_min": None, "steady": 9, "n_steady": 9, "outlook": ("", "")}
    more = [mk_item(s, n, ["prime", "weapon", "component"]) for s, n in (("ash_prime_blueprint", "Ash Prime Blueprint"), ("ash_prime_blade", "Ash Prime Blade"))]
    app._data["catalogue"] = [*app._data["catalogue"], *more]
    app._data.update(contents={"Axi A1": {"Intact": {"Ash Prime Blueprint": 2}}, "Lith G1": {"Intact": {"Forma Blueprint": 11}}, "Requiem I": {"Intact": {"Forma Blueprint": 11}},
                               "Requiem II": {"Intact": {"Forma Blueprint": 11}}}, relic_data=[])
    monkeypatch.setattr(core, "current_inventory", lambda: ({"Lith G1": 3}, {}))
    monkeypatch.setattr(app, "_show_saved_parts", lambda: None)
    app.rows, app.rows_below = [{**prime, "slug": "ash_prime_blueprint", "name": "Ash Prime Blueprint"}, {**prime, "slug": "kronen_prime_blade", "name": "Kronen Prime Blade"}], []
    app.mine_rows = [{"relic": "Lith G1", "qty": 3, "price": 2, "best": "", "qualifies": False, "vaulted": False, "known": False}]
    monkeypatch.setattr(app, "_fill_mine", lambda: (app.mine.delete(*app.mine.get_children()), [app.mine.insert("", "end", iid=r["relic"]) for r in app._mine_visible()]))

    def click(text):
        app.open_search()
        d = app.find_dlg
        d.v_find.set(text)
        d.open(d.tree.get_children("")[0])
        assert app.find_dlg is None

    # a prime part you don't have: All, with that in Search and picked, whatever the filters were
    app.go("Prime Parts")
    app.set_scope(False)
    app.v_filter.set("kronen")
    app.v_parts_vaulted.set(gui.VAULTED_ANY[2])
    app.v_parts_under.set("2")
    app.go("Trades")
    click("ash prime blueprint")
    assert app._page() == "Prime Parts" and not app._is_mine("Prime Parts") and app.v_filter.get() == "Ash Prime Blueprint" and app.v_parts_under.get() == ""
    assert app.parts.selection() == ("ash_prime_blueprint",)
    click("ash prime blade")                                                         # no price, so it isn't in the list: its card shows
    assert app.parts.selection() == () and app.all_pane.aside() == "ash_prime_blade"
    # relics: yours and any other, with a filter on, and the ones without a code
    app.v_lookup_vaulted.set(gui.VAULTED_ANY[2])
    app.v_mine_more.set("50")
    click("lith g1")
    assert app._is_mine("Relics") and app.mine.selection() == ("Lith G1",) and app._ticked(app.mine) == set()       # on show, not ticked
    for relic in ("Axi A1", "Requiem I", "Requiem II", "Axi A1"):
        click(relic.lower())
        assert app._page() == "Relics" and not app._is_mine("Relics") and app.lookup.selection() == (relic,) and app.v_lookup.get() == relic, relic
    # a filter that hides it, while something else with that in its name is on show
    app._inv_items["flow"] = {**app._inv_items["serration"], "slug": "flow", "name": "Serration Flow", "have": 9000}
    app.go("Mods")
    app.v_inv_more.set("5000")
    assert [r["name"] for r, _v in app._inv_rows.values()] == ["Serration Flow"]
    click("serration")
    assert app.inv_trees["Mods"].selection() == ("serration",) and app.v_inv_more.get() == ""
    click("kronen prime set")
    assert app._page() == "Sets" and app.inv_trees["Sets"].selection() == ("kronen_prime_set",)
    app.open_set("Kronen Prime", "kronen_prime_set")                                 # (Planner's names have no Set)
    assert app.inv_trees["Sets"].selection() == ("kronen_prime_set",)
    # a double-click beside the rows opens nothing
    app.open_search()
    d = app.find_dlg
    d.v_find.set("serration")
    monkeypatch.setattr(d.tree, "identify_row", lambda y: "")
    d.tree._binds["<Double-1>"](types.SimpleNamespace(y=5))
    assert app.find_dlg is d


def test_today_shows_whats_worth_doing(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web)
    assert gui.App()._page() != "Today"                                              # new here: you still start on Relics
    now = time.time()
    monkeypatch.setattr(app.planner, "ask_baro", lambda: None)
    settle(app)
    web.status = "offline"
    core.save_settings(wfm_slugs={"tenno.": "tenno-1234"})
    app.wfm_status_at = 0
    app.go("Today")
    settle(app)
    page = app.today
    card = lambda name: next(c for c in page.cards.what if c["id"] == name)
    assert card("Baro")["number"] == "Don't know when" and card("Varzia")["id"] == "Varzia"
    assert card("Listings")["number"] == "3 up, all good" and card("Listings")["lines"][-1] == "Loaded just now, you show as offline"
    app.planner.baro = {"from": now + 2 * core.DAY, "until": now + 4 * core.DAY, "where": "Kronia Relay (Saturn)", "stock": []}
    page.show()
    assert card("Baro")["number"].startswith("Comes ") and card("Baro")["lines"][0] == "Kronia Relay (Saturn)"
    app.planner.baro["from"] = now - 60
    page.show()
    assert card("Baro")["number"].startswith("Here until ") and card("Baro")["color"] == "green"
    # too many up
    app._inv_items["kronen_prime_set"].update(complete=0, have=0, built=0)
    page.show()
    assert card("Listings")["number"] == "1 to fix" and card("Listings")["color"] == "orange" and "1 with more up than you own" in card("Listings")["lines"]
    # what's good to sell, and a double-click on it
    sell_days(gui)
    app._inv_all_rows()
    page.show_sells()
    sells(app)
    t = page.tree
    assert [t.set(t.get_children("")[0], c) for c in ("name", "page", "price", "why")] == ["Serration", "Mods", "40p", "Highest in a year, usually 20p"]
    assert page.head.cget("text") == "Good to sell now" and page.head_note.cget("text").startswith("1 thing, 1 up already. ")
    page.open_item(t.get_children("")[0])
    assert app._page() == "Mods"
    # a box is a way to its page
    for box, where in (("Baro", "Baro"), ("Varzia", "Varzia"), ("Listings", None), ("Trades", None)):
        app.go("Today")
        page.open(box)
        assert app._page() == {"Baro": "Planner", "Varzia": "Insights"}.get(box, box)
        assert where is None or app.cfg[gui.VIEW_PAGES[app._page()][0]] == where
    # somebody else's PC: no name in Settings, nothing from AlecaFrame
    core.save_settings(wfm_user="")
    app._inv_items, app._inv_ts = {}, None
    app.go("Today")
    assert card("Listings")["number"] == "Not loaded yet"


def test_what_sells_and_what_does_not_on_the_lists(gui, web, monkeypatch, market, data_dir):
    # picked by d on Dec 25: sells fast or slow on Today, Listings and List several, and which of the listings sat for weeks
    app = listings_page(gui, monkeypatch, market, web)
    settle(app)
    page, t, now = app.listings, app.listings.tree, time.time()
    day = lambda n: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - n * core.DAY))
    for o, n in zip(market.orders, (40, 40, 3)):
        o["createdAt"] = day(n)
        o["updatedAt"] = day(1)                          # (you changed its price yesterday: that doesn't count)
    core.market_note_orders(market.orders, "tenno.", "pc", app._data["catalogue"])
    cache = core.load_cache("pc")
    cache["serration"].update(n_steady=600, max={**cache["serration"]["max"], "n_steady": 100})
    cache["kronen_prime_set"].update(n_steady=70)
    core._write_json(core.CACHE_FILE, {"pc": cache})
    core._write_json(core.POPULARITY_FILE, {"pc": {"serration": {"ts": now, "ranked": [200, 900]}, "kronen_prime_set": {"ts": now, "sellers": 140}}})
    monkeypatch.setattr(app, "last_sales", lambda: {("serration", 0): now - 2 * core.DAY})
    page.show()
    get = lambda col: {i: t.set(i, col) for i in t.get_children("")}
    assert get("sold") == {"serration rank=10": "100", "serration rank=0": "600", "kronen_prime_set": "70"} and "speed" not in t._col_ids      # (d, Jan 1: one of the two)
    assert {i: gui.speed_word(r["speed"]) for i, r in page.rows.items()} == {"serration rank=10": "Slow", "serration rank=0": "Fast", "kronen_prime_set": "Normal"}
    assert get("idle") == {"serration rank=10": "5 weeks", "serration rank=0": "2 days", "kronen_prime_set": "3 days"}
    assert page.cb_idle.cget("text") == "Not selling (1)"
    page.v_idle.set(True)
    page.show()
    assert t.get_children("") == ["serration rank=10"]
    t.selection_set(("serration rank=10",))
    page.picked()
    assert "It's been up 5 weeks without selling (100 sold in the last week, 900 listings are up). It's a slow one, so that's not just your price." in page.say.cget("text")
    page.v_idle.set(False)
    page.show()
    app._sort(t, "idle", True)
    assert t.get_children("") == ["serration rank=10", "kronen_prime_set", "serration rank=0"]          # (weeks are longer than days)
    # what you'd list
    d = gui.ListSeveralDialog(app, [{"slug": s, "name": s, "of": of, "item": app._item_of(s), "own": 1, "usual": 20, "sold": n} for s, of, n in (
        ("serration", {"rank": 0}, 600), ("kronen_prime_set", {}, 3), ("kronen_prime_blade", {}, 90))])
    assert [d.tree.set(i, "sold") for i in ("serration rank=0", "kronen_prime_set", "kronen_prime_blade")] == ["600", "3", "90"]
    d.close()
    assert gui.long_time(13 * core.DAY) == "13 days" and gui.long_time(100 * core.DAY) == "3 months" and gui.long_time(None) == "" and gui.long_time(60) == "under a day"
    # new counts come in by themselves, at most every half hour
    asked = []
    monkeypatch.setattr(core, "sellers_ready", lambda platform: asked.append(platform) or True)
    app.ask_sellers()
    until(app, lambda: not app._sellers_busy)
    app.ask_sellers()
    assert asked == ["pc"]


def test_the_last_sale_of_each_thing(gui, monkeypatch, data_dir):
    class Rater:
        sets = {}

        def without_presents(self, t):
            return t

        def things(self, trades, side):
            return [({"slug": s, "maxRank": top}, n, rank) for s, top, n, rank in trades[0][side]], []
    trades = [{"ts": 100, "plat_in": 5, "gave": [("fury", 5, 1, 0)]}, {"ts": 200, "plat_in": 5, "gave": [("fury", 5, 1, 0), ("ash_prime_set", None, 1, 0)]},
              {"ts": 300, "plat_in": 0, "gave": [("fury", 5, 1, 0)]}]
    assert core.last_sales(trades, Rater(), 0) == {("fury", 0): 200, ("ash_prime_set", None): 200} and core.last_sales(trades, Rater(), 200) == {}


def test_backups_in_settings(gui, monkeypatch, data_dir):
    core._write_json(core.WORTH_FILE, {"days": [1]})
    app = gui.App()
    d = gui.SettingsDialog(app)
    assert d.v_backup.get() and d.lbl_backup.cget("text") == "In reliquary_backups, next to Reliquary. None yet."
    d.back_up()
    assert "The last one is from" in d.lbl_backup.cget("text") and len(core.backups()) == 1
    app.check_backup()                                   # not a week yet
    assert app._backup_tried == 0
    # another folder, and the weekly one goes there by itself
    monkeypatch.setattr(gui.filedialog, "askdirectory", lambda **k: str(data_dir / "sync"))
    d.pick_backup_dir()
    d.save()
    assert app.cfg["backup_dir"] == str(data_dir / "sync")
    app.check_backup()
    until(app, lambda: core.backups(app.cfg["backup_dir"]))
    app.cfg["backup"], app._backup_tried = False, 0
    monkeypatch.setattr(core, "make_backup", lambda folder: 1 / 0)
    app.check_backup()
    # one that can't be saved says so
    app.cfg["backup"] = True

    def full(folder):
        raise OSError("disk full")
    monkeypatch.setattr(core, "make_backup", full)
    monkeypatch.setattr(core, "backup_due", lambda folder: True)
    app.check_backup()
    until(app, lambda: "Couldn't save the weekly backup" in app.v_status.get())
    # put one back: it asks, and then it closes
    closed, d = [], gui.SettingsDialog(app)
    monkeypatch.setattr(app, "_on_close", lambda: closed.append(1))
    r = gui.RestoreDialog(d, app, core.BACKUP_DIR)
    assert r.b_go.cget("state") == "disabled" and len(r.rows) == 1
    r.tree.selection_set(tuple(r.rows))
    r.show()
    gui.messagebox.answer = True
    r.go()
    assert closed == [1] and core._read_json(core.RESTORE_FILE, {})["path"] == next(iter(r.rows))
    assert not gui.RestoreDialog(d, app, str(data_dir / "nowhere")).rows


def test_listing_whats_good_to_sell_from_today(gui, web, monkeypatch, market, data_dir):
    # d, Dec 25: "relics shouldn't be included on the good to sell now. we buy relics not sell them", "I should be able to list all the one's i have directly from this page"
    app = listings_page(gui, monkeypatch, market, web)
    settle(app)
    market.asked.clear()
    line = [(d, 20 + d % 7) for d in range(360, 0, -7)] + [(0, 40)]
    sig = lambda rank=None: {"kind": "high", "good": True, "top": True, "over": 20, "usual": 20, "pct": 100, "why": "highest in a year", "line": line, "rank": rank}
    got = {"kronen_prime_set": sig(), "kronen_prime_blade": sig(), "aeolak_barrel_blueprint": sig(), "serration": sig(0), ("Axi A1", "Intact"): sig()}
    monkeypatch.setattr(app, "_sells", lambda *a: got)
    monkeypatch.setattr(app, "_sell_known", True, raising=False)
    page = app.today
    app.go("Today")
    settle(app)
    # no relics, and what's up already comes last
    t, rows = page.tree, {s["name"]: s for s in page.sells.values()}
    assert list(rows) == ["Kronen Prime Blade", "Aeolak Barrel Blueprint", "Kronen Prime Set", "Serration"]
    assert [bool(r["listed"]) for r in rows.values()] == [False, False, True, True] and not any(r["in_set"] for r in rows.values())
    assert page.head_note.cget("text").startswith("4 things, 2 up already. ") and page.b_all.cget("text") == "List all 2…"
    # each on its card: how much, why, and a button
    monkeypatch.setattr(page.sell_cards.cv, "winfo_width", lambda: 1000)
    monkeypatch.setattr(page.sell_cards.cv, "winfo_height", lambda: 600)
    page.sell_cards.lay_out()
    texts = page.sell_cards.cv.texts()
    assert {"Kronen Prime Blade", "Highest in a year, usually 20p", "40p", "3 spare, 120p"} <= set(texts) and texts.count("List…") == 2 and "Listed for 130p" in texts
    # all of them in the window that asks first: the blades in the set that's up already aren't in there
    d = page.list_all()
    assert d.kind == "picked" and [(r["slug"], r["spare"]) for r in d.all] == [("kronen_prime_blade", 2), ("aeolak_barrel_blueprint", 1)] and market.asked == [] and sellers(web) == []
    d.close()
    # only the ones you tick: d, Dec 25, "can you add a select box so people know they can select more than one". A click anywhere on a card does it
    cards, blade, barrel, kronen, mod = page.sell_cards, *page.sells
    cards.cv.canvasy = lambda y: 0

    def click(iid, dx=150, dy=60, how="", pill=False):
        monkeypatch.setattr(cards.cv, "gettags", lambda what: ("sell:" + iid,) if pill else (), raising=False)
        cards._click(types.SimpleNamespace(x=cards.places[iid][0] + dx, y=cards.places[iid][1] + dy, x_root=0, y_root=0), how)
        page._button()
    click(blade)
    assert cards.ticked == {blade} and page.b_all.cget("text") == "List it…" and page.head_note.cget("text") == "1 picked. All your spares of it are worth about 120p"
    assert [r["slug"] for r in page._picks()[0]] == ["kronen_prime_blade"]
    click(kronen)
    click(mod, 12, 12)
    assert cards.ticked == {blade, kronen, mod} and page.b_all.cget("text") == "List the one that isn't up…" and page.head_note.cget("text").startswith("3 picked, 2 up already. ")
    click(kronen)
    click(blade)
    assert cards.ticked == {mod} and page.b_all.cget("text") == "Already listed" and page.b_all.cget("state") == "disabled"
    click(mod)
    assert not cards.ticked and page.b_all.cget("text") == "List all 2…" and page.head_note.cget("text").startswith("4 things")
    click(blade)
    click(barrel, how="range")
    assert cards.ticked == {blade, barrel} and page.b_all.cget("text") == "List the 2 you picked…"
    # they stay ticked when the page is drawn again, and Clear takes them off
    page.show_sells()
    assert cards.ticked == {blade, barrel} and page.b_all.cget("text") == "List the 2 you picked…"
    page.b_clear._opts["command"]()
    cards.mark()
    page._button()
    assert not cards.ticked and page.b_all.cget("text") == "List all 2…"
    # right-click in the list: a mod with its rank behind its name is still that mod
    assert app._item_link("Serration R10") == "[Serration] r10" and app._item_link("Axi R1") == "[Axi R1 Relic]"
    assert [i["slug"] for i in app.items_named(["Serration R10"])] == ["serration"]
    t.set(mod, "name", "Serration R10")
    t.selection_set((mod,))
    assert [r["slug"] for r in app._yours_picked(t)[0]] == ["serration"]
    t.selection_set(())
    page.show_sells()
    # a double-click opens it and leaves its tick as it was, and the button on a card doesn't tick it
    gone = []
    monkeypatch.setattr(page, "open_item", gone.append)
    click(barrel)
    cards._double(types.SimpleNamespace(x=cards.places[barrel][0] + 150, y=cards.places[barrel][1] + 60))
    assert gone == [barrel] and not cards.ticked
    opened = []
    monkeypatch.setattr(app, "_open_listing", lambda row, values, of=None: opened.append((row["slug"], of)))
    click(barrel, pill=True)
    click(mod, pill=True)
    assert opened == [("aeolak_barrel_blueprint", None), ("serration", {"rank": 0})] and market.asked == [] and not cards.ticked
    # a part whose copies all go in sets you're about to list
    app._inv_items["kronen_prime_set"].update(complete=1, have=1, built=0)
    app._inv_items["kronen_prime_blade"].update(have=2)
    page.show()
    assert not any(r["slug"] == "kronen_prime_blade" for r in page.up)
    # for everyone else there's no listing in the app: the cards, without buttons
    monkeypatch.setattr(core, "listing_on", lambda: False)
    page.show()
    assert page.sells and page.up == [] and not any(s.get("listed") for s in page.sells.values())
    page.sell_cards.lay_out()
    assert "List…" not in page.sell_cards.cv.texts()


def test_your_status_on_warframe_market(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web)
    page, sent = app.listings, []
    monkeypatch.setattr(core, "market_set_status", lambda account, status, seconds=None: sent.append((account.name, status, seconds)))
    settle(app)
    core.save_settings(wfm_slugs={"tenno.": "tenno-1234"})
    web.status, app.wfm_status_at = "offline", 0
    page.show()
    settle(app)
    assert page.b_status.cget("text") == "Offline ▾" and sent == []
    n = len(web.calls)
    page.show()
    settle(app)
    assert len(web.calls) == n                                                       # (not looked up again right away)
    app.pick_status("ingame", 3600)
    settle(app)
    assert sent == [("tenno.", "ingame", 3600)] and page.b_status.cget("text") == "In game ▾" and "in game on warframe.market for the next hour" in page.say.cget("text")
    app.pick_status("invisible")
    settle(app)
    app._status_in("offline")
    assert page.b_status.cget("text") == "Invisible ▾"                               # that's how it looks to others
    # keeping you in game is off until you turn it on, and then it only does something while Warframe's open
    sent.clear()
    app._keep_status()
    settle(app)
    monkeypatch.setattr(core, "game_running", lambda: True)
    app._keep_status()
    settle(app)
    assert sent == [] and not app.cfg.get("wfm_in_game")
    web.status = "ingame"
    app.keep_in_game(True)
    settle(app)
    assert sent == [] and app.cfg["wfm_in_game"] and page.b_status.cget("text") == "In game ▾"        # AlecaFrame did it
    web.status, app._keeper.next = "offline", 0
    app._keep_status()
    settle(app)
    assert sent == [("tenno.", "ingame", 600)] and page.b_status.cget("text") == "In game ▾"
    app.keep_in_game(False)
    app._keeper.next = 0
    app._keep_status()
    settle(app)
    assert len(sent) == 1 and not app.cfg["wfm_in_game"]
    # it didn't work: it says so
    monkeypatch.setattr(core, "market_set_status", lambda *a: (_ for _ in ()).throw(core.MarketError("offline", "Couldn't change your status.")))
    app.pick_status("online", 3600)
    settle(app)
    assert page.say.cget("text") == "Couldn't change your status." and page.b_status.cget("text") != "Online ▾"
    # not signed in: that comes first
    opened = []
    monkeypatch.setattr(gui, "SignInDialog", lambda *a: opened.append(a))
    app.set_market(None)
    app.pick_status("ingame", 3600)
    app.keep_in_game(True)
    assert len(opened) == 2 and not app.cfg["wfm_in_game"]


def test_warframe_market_in_the_sidebar(gui, web, monkeypatch, market, data_dir):
    """d, Jan 1: "either a sign in button if you haven't signed in, or a button indicating online status, with buttons to go to my listings, my contracts"."""
    app = listings_page(gui, monkeypatch, market, web, sign_in=False)
    core.save_settings(wfm_slugs={"tenno.": "tenno-1234"})
    web.status, packed = "ingame", []
    for name in ("market_box", "b_sign_in", "b_side_status", "market_links"):
        w = getattr(app, name)
        w.pack = lambda name=name, **k: name in packed or packed.append(name)
        w.pack_forget = lambda name=name: packed.remove(name) if name in packed else None
    app._market_here = None
    app.show_market()
    assert packed == ["b_sign_in", "market_box"]
    d = app.b_sign_in.cget("command")() or app.sign_in_market()
    d.e_email, d.e_password = entry(market.EMAIL), entry(market.PASSWORD)
    d.sign_in()
    settle(app)
    assert app.market.name == "tenno." and set(packed) == {"b_side_status", "market_links", "market_box"}
    assert app.b_side_status.cget("text").strip() == "In game ▾" == app.listings.b_status.cget("text")       # looked up right away
    # d: "i meant link to the tab inside reliquary"
    monkeypatch.setattr(app.contracts, "look", lambda: None)
    for b, page in zip(app.market_goes, ("Listings", "Contracts")):
        b.cget("command")()
        assert app._page() == page and app.nav_groups["Market"].cget("style") == "NavOpen.TButton"
    # another status, on a page that isn't Listings: the line at the bottom says how it went
    sent = []
    monkeypatch.setattr(core, "market_set_status", lambda account, status, seconds=None: sent.append(status))
    app.go("Today")
    app.pick_status("invisible")
    settle(app)
    assert sent == ["invisible"] and app.b_side_status.cget("text").strip() == "Invisible ▾" and "You're invisible" in app.v_status.get()
    # it's looked up again by itself, every few minutes
    web.status, n = "online", len(web.calls)
    app._status_clock()
    settle(app)
    assert len(web.calls) == n
    app.wfm_status_at -= gui.STATUS_EVERY + 1
    app._status_clock()
    settle(app)
    assert app.b_side_status.cget("text").strip() == "Online ▾"
    app.set_market(None)
    assert set(packed) == {"b_sign_in", "market_box"}
    # for everyone else there's no listing in the app, so none of this either
    monkeypatch.setattr(core, "listing_on", lambda: False)
    app.show_market()
    assert "market_box" not in packed


def contracts_settle(app):
    for t in threading.enumerate():
        if t.name == "contracts":
            t.join(timeout=10)
    run_queue(app)


def test_your_contracts(gui, web, monkeypatch, data_dir):
    """d, Jan 1: "not sure if there's one for contracts yet but if not we need that"."""
    import conftest
    app = gui.App()
    page, t, opened = app.contracts, app.contracts.tree, []
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    app.go("Contracts")
    assert t.get_children("") == () or not t.get_children("")
    assert not page.busy and "Settings" in t._empty.cget("text")                     # no name yet: nothing is asked
    stat = lambda name, n, good=True: {"url_name": name, "value": n, "positive": good}
    sobek = conftest.riven_auction("sobek", "crita-acrican", buyout=500)
    sobek.update(id="a1", created="2026-12-20T00:00:00Z")
    sobek["item"].update(mastery_level=12, re_rolls=7, mod_rank=8, attributes=[stat("critical_chance", 1), stat("recoil", -2)])       # (a riven can't have that)
    lato = conftest.riven_auction("lato", "acri-tox", start=90)
    lato.update(id="a2", created="2026-12-31T00:00:00Z")
    lato["item"].update(mastery_level=8, re_rolls=0, mod_rank=8, attributes=[stat("multishot", 9999), stat("toxin_damage", 9999), stat("zoom", -9999, False)])
    monkeypatch.setattr(conftest, "RIVEN_AUCTIONS", {"payload": {"auctions": [sobek, lato]}})
    mine = {"id": "m1", "weapon": "Sobek", "name": "Sobek Crita-acrican", "type": "Shotgun", "rank": 8, "rolls": 7, "mr": 12, "polarity": "Madurai", "equipped": False,
            "pos": [{"stat": "Crit Chance", "text": "+90% Crit Chance", "grade": "A", "how": 0}, {"stat": "Damage", "text": "+100% Damage", "grade": "B", "how": 0}], "neg": []}
    core._write_json(core.MY_ITEMS_FILE, {"ts": time.time(), "rivens": [mine]})
    core.save_settings(wfm_user="tenno.")
    page.show()
    assert page.busy
    contracts_settle(app)
    rows = {r["name"]: (i, r) for i, r in page.rows.items()}
    i, r = rows["Sobek Crita-acrican"]
    assert r["have"] is True and t.set(i, "ask") == "500p" and "Crit Chance" in t.set(i, "pos") and t.set(i, "rolls") in (7, "7")       # its own stats, when the listing's make no sense
    j, gone = rows["Lato Acri-tox"]
    assert gone["have"] is False and t.set(j, "ask") == "90p bid" and "Multishot" in t.set(j, "pos") and "Zoom" in t.set(j, "neg")
    assert page.cb_gone.cget("text") == "Don't have anymore (1)" and "You don't have 1 of these anymore" in page.say.cget("text")
    # opening it again right away asks nobody
    n = len(web.calls)
    page.show()
    assert not page.busy and len(web.calls) == n
    # changing or removing one is for the site, the one you still have is on My rivens too
    t.selection_set((j,))
    page.picked()
    assert page.b_mine.cget("state") == "disabled" and "probably sold it" in page.say.cget("text")
    page.open_there()
    assert opened == ["https://warframe.market/auction/a2"]
    page.v_gone.set(True)
    page.show()
    assert [r["name"] for r in page.rows.values()] == ["Lato Acri-tox"]
    page.v_gone.set(False)
    page.show()
    t.selection_set((i,))
    page.open_mine()
    assert app._page() == "Rivens" and app.v_inv_find.get() == "Sobek Crita-acrican"
    # what an older version saved has no stats: it's looked up again
    saved = core.load_my_rivens()
    core._write_json(core.RIVENS_FILE, {**saved, "rivens": [{k: v for k, v in r.items() if k != "on"} for r in saved["rivens"]]})
    page.looked = 0
    app.go("Contracts")
    assert page.busy and len(page.rows) == 2
    contracts_settle(app)
    assert all("on" in r for r in core.load_my_rivens()["rivens"])
    # it doesn't answer: what's saved still shows, and it says so
    monkeypatch.setattr(core, "fetch_my_rivens", lambda *a: (_ for _ in ()).throw(OSError("offline")))
    core._write_json(core.RIVENS_FILE, {**core.load_my_rivens(), "ts": 1000})
    page.looked = 0
    page.show()
    contracts_settle(app)
    assert len(page.rows) == 2 and "Couldn't reach warframe.market" in page.say.cget("text")


def test_changing_contracts_on_the_page(gui, web, market, monkeypatch, data_dir):
    """d, Jan 1, about changing and removing them: "alecaframe is able to"."""
    from test_core import contract, signed_in
    open(core.LISTING_ON_FILE, "w").close()
    core.save_settings(wfm_user="tenno.")
    app = gui.App()
    monkeypatch.setattr(core, "market_riven_weapons", lambda platform="pc": [{"slug": "sobek", "rivenType": "shotgun", "i18n": {"en": {"name": "Sobek"}}}])
    page, t, asked = app.contracts, app.contracts.tree, []
    monkeypatch.setattr(gui, "SignInDialog", lambda parent, a, then, note="": asked.append(then))
    market.auctions = [contract(0, 500), contract(1, 90, private=True, visible=False)]
    app.set_market(signed_in(market))

    def work():
        for th in threading.enumerate():
            if th.name in ("warframe.market account", "contracts"):
                th.join(timeout=10)
        run_queue(app)
    work()
    app.go("Contracts")
    work()
    pick = lambda id: (t.selection_set(next(i for i, r in page.rows.items() if r["id"] == id)), page.picked())
    texts = lambda: {r["id"]: (t.set(i, "name"), t.set(i, "ask")) for i, r in page.rows.items()}
    puts = lambda: [(p, b) for m, p, b in market.asked if m == "PUT"]
    assert texts() == {"c0": ("Sobek Crita-acrican", "500p"), "c1": ("Sobek Crita-acrican (hidden)", "90p")}
    assert [b.cget("state") for b in page.changers] == ["disabled"] * 4
    # a price: nothing goes out before the button
    pick("c0")
    d = page.ask("price")
    assert d.b_go.cget("state") == "disabled" and not puts()
    for text in ("x", "0", "500"):
        d.v_price.set(text)
        assert d.b_go.cget("state") == "disabled"
    d.v_price.set("480")
    assert d.b_go.cget("text") == "Change it to 480p" and not puts()
    d.go()
    assert page.busy and page.b_price.cget("state") == "disabled"
    page.send(page.row(), "down")                                                    # (one at a time)
    work()
    assert len(puts()) == 1 and texts()["c0"][1] == "480p" and "480p now" in page.say.cget("text") and page.row()["id"] == "c0"
    # under the trash price: a second press
    page.row()["low"] = 50
    d = page.ask("price")
    d.v_price.set("40")
    d.go()
    d.go()
    assert len(puts()) == 1 and d.b_go.cget("text") == "Yes, change it to 40p"
    d.sure_at -= 1
    d.go()
    work()
    assert texts()["c0"][1] == "40p"
    # hide and show
    assert page.b_hide.cget("text") == "Hide"
    page.hide()
    work()
    assert "(hidden)" in texts()["c0"][0] and page.b_hide.cget("text") == "Show" and "obody else sees it" in page.say.cget("text")
    page.hide()
    work()
    assert "(hidden)" not in texts()["c0"][0] and "thers can see it again" in page.say.cget("text")
    # changed on the site in the meantime: left alone, and the list says what it is now
    market.auctions[0].update(starting_price=77, buyout_price=77)
    n = len(puts())
    page.send(page.row(), "price", 60)
    work()
    assert len(puts()) == n and "77p there now" in page.say.cget("text") and texts()["c0"][1] == "77p"
    # down, after asking
    d = page.ask("down")
    assert "can't undo" in d.lbl_say.cget("text") and len(puts()) == n
    d.go()
    work()
    assert list(texts()) == ["c1"] and "aken down" in page.say.cget("text") and puts()[-1][0].endswith("/c0/close")
    # sold: the same, in its own words
    market.auctions.append(contract(2, 300))
    page.looked = 0
    core._write_json(core.RIVENS_FILE, {**core.load_my_rivens(), "ts": 1000})
    page.show()
    work()
    pick("c2")
    n = len(puts())
    d = page.ask("sold")
    assert d.b_go.cget("text") == "Yes, it's sold" and len(puts()) == n
    d.go()
    work()
    assert list(texts()) == ["c1"] and "old. It's off" in page.say.cget("text") and puts()[-1] == ("/v1/auctions/entry/c2/close", {})
    # somebody else's name in Settings, signed out: nothing goes out
    n = len(puts())
    pick("c1")
    assert "off warframe.market" not in page.say.cget("text") and "aken down" not in page.say.cget("text")
    monkeypatch.setattr(app, "is_me", lambda a: False)
    page.hide()
    assert "igned in as" in page.say.cget("text") and len(puts()) == n
    monkeypatch.undo()
    monkeypatch.setattr(gui, "SignInDialog", lambda parent, a, then, note="": asked.append(then))
    app.set_market(None)
    page.hide()
    assert len(asked) == 1 and len(puts()) == n and not page.busy


def test_contracts_as_cards(gui, web, market, monkeypatch, data_dir):
    """d, Jan 1: cards on all tabs, "have the buttons be on the card"."""
    from types import SimpleNamespace
    from test_core import contract, signed_in
    open(core.LISTING_ON_FILE, "w").close()
    weapons = [{"slug": "sobek", "rivenType": "shotgun", "i18n": {"en": {"name": "Sobek"}}}]
    stat = lambda name, n: {"url_name": name, "value": n, "positive": True}
    ups = [contract(0, 500), contract(1, 90, private=True, visible=False), contract(2, 300, bid=True)]
    ups[0]["item"] = {**ups[0]["item"], "polarity": "madurai", "attributes": [stat("critical_chance", 1), stat("multishot", 2)]}      # (numbers it can't have)
    core.market_note_rivens(ups, "tenno.", "pc", weapons, True)
    core.save_settings(wfm_user="tenno.")
    app = gui.App()
    page, cards, t = app.contracts, app.contracts.cards, app.contracts.tree
    app.set_market(signed_in(market))
    cards.cv.winfo_width, cards.cv.winfo_height = lambda: 900, lambda: 600
    texts, tags, text, image = [], set(), cards.cv.create_text, cards.cv.create_image
    cards.cv.create_text = lambda *a, **k: (texts.append(k.get("text")), text(*a, **k))[1]
    cards.cv.create_image = lambda *a, **k: (tags.update(k.get("tags") or ()), image(*a, **k))[1]
    app.go("Contracts")
    page.fill_rows()
    assert app._item_view("Contracts") == "Cards" and cards.on and page.sort_box in page.bar.items and list(cards.places) == ["c0", "c2", "c1"]
    assert {"500p", "300p", "90p", "ask", "bids from", "hidden", "Crit Chance", "Stats not known"} <= set(texts)
    assert {"do:check:c0", "do:edit:c0", "do:hide:c0", "do:down:c0", "do:show:c1"} <= tags and "do:hide:c1" not in tags
    page.v_sort.set("Name (A to Z)")
    page.sort()
    page.v_sort.set("What you ask")
    page.sort()
    assert list(cards.places) == ["c0", "c2", "c1"]
    # a button is for its own card, whatever was picked, and a fast second click doesn't open a second window
    asked, hid = [], []
    monkeypatch.setattr(page, "ask", lambda what: asked.append((what, page.row()["id"])))
    monkeypatch.setattr(page, "hide", lambda: hid.append(page.row()["id"]))
    t.selection_set(("c0",))
    spot, under = SimpleNamespace(x=20, y=170, x_root=0, y_root=0, state=0), ["do:check:c2"]
    cards.cv.gettags = lambda *a: tuple(under)
    cards._click(spot)
    cards._double(spot)
    assert asked == [("sold", "c2")]
    for under[0] in ("do:edit:c0", "do:down:c1", "do:show:c1"):
        cards._click(spot)
    assert asked[1:] == [("price", "c0"), ("down", "c1")] and hid == ["c1"] and not [m for m, *_ in market.asked if m == "PUT"]
    cards.choose("c0", "add")                                                        # (one at a time)
    assert t.selection() == ("c0",)
    app.set_item_view("Contracts", "List")
    assert not cards.on and page.sort_box not in page.bar.items


def test_contracts_without_listing(gui, data_dir):
    page = gui.App().contracts
    assert page.changers == () and page.ask("price") is None


# ---------------------------------------------------------------- the world state strip at the bottom of the window

def fissures_now(now):
    """core.open_fissures' answer, made up."""
    row = lambda era, mission, mins, kind="Normal", where="Ares (Mars)": {"id": f"{era} {mission} {kind}", "era": era, "mission": mission, "kind": kind, "where": where,
                                                                          "until": now + mins * 60}
    return [row("Lith", "Survival", 80), row("Lith", "Capture", 40), row("Lith", "Capture", 30, "Railjack"), row("Meso", "Capture", 1), row("Meso", "Spy", 50, "Steel Path"),
            row("Axi", "Defense", 5), row("Requiem", "Capture", 60), row("Omnia", "Capture", 60)]


def test_world_state_strip(gui, monkeypatch, data_dir):
    from test_core import SEEN, world_now
    app = gui.App()
    bar, now = app.world_bar, [SEEN]
    app.cfg["world_size_pages"] = "big"
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    bar.arbies = (None, [], None, [])
    monkeypatch.setattr(bar.cv, "winfo_width", lambda: 1700)
    app.cfg["world_boxes"] = [w for w in bar.BOXES if w != "circuit"]                                                  # (a lot of them: two rows)
    bar.draw()
    ids = lambda: [b[4] for b in bar.boxes if not b[4].startswith("era:") and b[4] != "profit_time"]
    assert not bar.tall and ids() == ["arby", "fissures", *bar.picked(), "x", "size"]
    said, there = lambda name: bar.shown[name][1], lambda: bar.cv.texts()
    assert said("cetus").startswith("Day ") and said("baro") == "…" and "F" in there() and "Survival" in " ".join(there())                 # (nothing downloaded yet)
    app.world.got(world_now(), fissures_now(SEEN))
    core._world.update(data=world_now(), at=now[0])
    assert said("cetus").startswith("Day 11m") and said("baro") == "In 15h 0m" and said("invasions") == "1 good" and said("alerts") == "1h 0m"
    assert said("gone") == "19s" and said("arby 1") == "in 19s" and "Yursa, Neptune" in " ".join(there())
    now[0] += 20
    bar.tick()
    assert said("gone") == "59m 59s" and "Titan, Saturn" in " ".join(there())
    # the fastest of every era that you can still get into. Steel Path like What to crack has it, Railjack only when that's on there
    assert {era: f and (f["mission"], f["kind"]) for era, f in bar.best_fissures(now[0]).items()} == {
        "Lith": ("Capture", "Normal"), "Meso": ("Spy", "Steel Path"), "Neo": None, "Axi": ("Defense", "Normal"),
        "Omnia": ("Capture", "Normal")}
    assert said("era:Lith") == "39m" and said("fissures") == "5 open" and "None open" in there()
    app.cfg["crack_steel"] = False
    bar.tick()
    assert bar.best_fissures(now[0])["Meso"] is None and "era:Meso" not in bar.shown
    # a fissure you want a notification for goes first
    app.cfg.update(fissure_notify=True, fissure_rules=[{"era": "Lith", "mission": "Survival", "kind": ""}])
    assert bar.best_fissures(now[0])["Lith"]["mission"] == "Survival"
    app.cfg.update(fissure_notify=False)
    # it's kept for the next start
    assert core._read_json(core.WORLD_FILE, {})["baro"]["where"] == "Kronia Relay (Saturn)" and core._read_json(core.WORLD_FILE, {})["fissures"]
    app.world.got(world_now(), None)                                                                                   # (no fissures in this one: the ones from before)
    assert bar.best_fissures(now[0])["Lith"]
    # how old it can get: less once something in it is over, and it doesn't matter while nobody sees it
    core._world.update(at=now[0])
    assert bar.need() == bar.AGAIN
    now[0] += 5 * 60
    assert bar.need() == bar.SOON
    monkeypatch.setattr(app, "state", lambda: "iconic")
    assert bar.need() is None
    monkeypatch.setattr(app, "state", lambda: "normal")
    # hidden, and back
    middle = lambda who: next(((x0 + x1) / 2, (y0 + y1) / 2) for x0, y0, x1, y1, w in bar.boxes if w == who)
    assert bar.at(*middle("x")) == "x" and bar.at(*middle("size")) == "size" and bar.at(*middle("era:Neo")) == "era:Neo"
    bar.click("x")
    assert app.cfg["world_bar"] is False and core.load_settings()["gui"]["world_bar"] is False and bar.need() is None
    asked = []
    monkeypatch.setattr(app.world, "ask", lambda: asked.append(1))
    bar.set(True)
    assert bar.need() is not None and asked
    # what's in it is up to you. A pick from before there were an Archon Hunt, a week and your profit gets those too
    app.cfg["world_boxes"], app.cfg["world_boxes_2"] = ["baro", "cetus"], True
    assert "archon" not in bar.picked() and "profit" in bar.picked()
    del app.cfg["world_boxes_2"]
    assert [w for w in bar.picked() if w in ("archon", "weekly", "baro", "cetus", "profit", "alerts")] == ["archon", "weekly", "baro", "cetus", "profit"]
    for who in [w for w in bar.picked() if w != "cetus"]:
        bar.pick(who)
    assert app.cfg["world_boxes"] == ["cetus"] and ids() == ["arby", "fissures", "cetus", "x", "size"]
    bar.pick("cetus")
    assert bar.picked() == [] and ids() == ["arby", "fissures", "x", "size"]
    bar.pick("circuit")
    assert core.load_settings()["gui"]["world_boxes"] == ["circuit"]


def test_small_world_state(gui, monkeypatch, data_dir):
    from test_core import SEEN, world_now
    app = gui.App()
    bar = app.world_bar
    monkeypatch.setattr(gui.time, "time", lambda: SEEN)
    monkeypatch.setattr(bar.cv, "winfo_width", lambda: 1084)
    assert app._page() != "Today" and not bar.big()                                                                    # d, Dec 25: small everywhere but on Today
    app.go("Today")
    assert bar.big() and bar.cv.cget("height") == bar.BIG
    app.go("Sets")
    assert not bar.big() and bar.cv.cget("height") == bar.SMALL
    bar.click("size")                                                                                                  # the arrow: for all the other pages
    app.go("Mods")
    assert bar.big() and app.cfg["world_size_pages"] == "big" and "world_size" not in app.cfg
    bar.click("size")
    app.go("Today")
    bar.got(world_now(), fissures_now(SEEN))
    assert bar.big() and bar.picked() == ["circuit", "archon", "weekly", "vendors", "baro", "varzia", "alerts", "profit"]
    bar.click("size")                                                                                                  # one line: arbitrations and fissures
    assert app.cfg["world_size"] == "small" == core.load_settings()["gui"]["world_size"]
    assert sorted(b[4] for b in bar.boxes) == ["arby", "era:Axi", "era:Lith", "era:Meso", "era:Neo", "era:Omnia", "fissures", "size", "x"]
    said = lambda name: bar.shown[name][1]
    assert said("arby 0").startswith("in 19s, Titan") and said("era:Lith") == "Lith · 40m" and said("era:Omnia") == "Omnia · 1h 0m" and "None open" in bar.cv.texts()
    now = [SEEN + 19 + 1800]                                                                                           # the good one's on: until there's hardly any left of it
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    bar.update()
    assert said("arby 0").startswith("30m 0s left, Titan")
    now[0] += 1300
    bar.update()
    assert said("arby 0").startswith("in ") and "Titan" not in said("arby 0")
    now[0] = SEEN
    monkeypatch.setattr(bar.cv, "winfo_width", lambda: 780)
    bar.draw()
    core._world.update(data=world_now(), at=SEEN)
    assert bar.need() == bar.AGAIN
    for b in list(bar.boxes):
        bar.hover(b[4])
        bar.show_tip()
        bar.update()
        bar.hover(None)
    rows = [[text for text, _color in row if isinstance(text, str)] for row in bar.more("era:Lith", SEEN)[2]]
    assert rows == [["Capture", "Ares (Mars)", "40m"], ["Survival", "Ares (Mars)", "1h 20m"]] and bar.more("fissures", SEEN)[1] == "5 open"
    bar.click("size")
    assert bar.big() and "circuit" in [b[4] for b in bar.boxes]


def test_pictures_in_the_world_state(gui, monkeypatch, data_dir):
    from test_core import SEEN, world_now
    app, gone, asked = gui.App(), {"nova"}, []
    bar = app.world_bar
    app.cfg["world_size_pages"] = "big"

    def card_art(rel, size):
        asked.append((rel, size))
        return None if any(rel == gui.reliquary_world.art(key) for key in gone) else bytes(size * size * 4)
    monkeypatch.setattr(core, "card_art", card_art)
    monkeypatch.setattr(gui.GameArt, "get", gui.real_art)
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    now = [SEEN]
    monkeypatch.setattr(bar.cv, "winfo_width", lambda: 1700)
    bar.art = gui.GameArt(app)
    pictures = lambda: sum(1 for kind, _c, how in bar.cv.items.values() if kind == "image" and how["image"] in bar.art.photos.values())

    def wait():
        for t in [t for t in threading.enumerate() if t.name == "Game art"]:
            t.join(10)
        bar.art_landed()
    bar.got(world_now(), fissures_now(SEEN))
    assert bar.tall and "Saryn" in bar.cv.texts() and "Nova" in bar.cv.texts() and "1 open" in bar.cv.texts()          # the names until they're there
    wait()
    assert "Saryn" in bar.cv.texts() and "1 open" not in bar.cv.texts() and pictures() >= 8                            # one is missing: names for both
    tries = len(asked)
    bar.draw()
    wait()
    assert len(asked) == tries
    gone.clear()
    now[0] += bar.art.AGAIN + 1
    bar.draw()                                                                                                         # tried again later
    wait()
    assert "Saryn" not in bar.cv.texts()
    bar.hover("circuit")
    bar.show_tip()
    wait()
    assert (gui.reliquary_world.art("namisolo"), bar.TIP_ART) in asked
    bar.hover(None)


def test_more_about_the_world_state(gui, monkeypatch, data_dir):
    from test_core import SEEN, world_now
    app = gui.App()
    bar = app.world_bar
    monkeypatch.setattr(gui.time, "time", lambda: SEEN)
    said = lambda who: [" | ".join(text for text, _color in row if isinstance(text, str)) for row in bar.more(who, SEEN)[2]]
    assert said("sortie") == [] and "tries again" in bar.more("sortie", SEEN)[3]
    bar.got(world_now())
    assert said("sortie") == ["Rescue | Larissa (Neptune) | Snipers only", "Disruption | Tau | More magnetic damage"]
    assert said("archon") == ["Crimson shard", "Defense | Tharsis (Mars) | "] and bar.more("archon", SEEN)[0] == "Archon Hunt: Amar"
    assert said("invasions")[0] == "Pallas (Ceres) | Snipetron Vandal Receiver or 3x Fieldron | 16% done"
    assert said("circuit") == ["", "Warframes | Saryn | Nova", "", "Steel Path | Nami Solo"] and said("alerts") == ["Disruption | Olympus (Mars) | Umbra Forma | 1h 0m left"]
    assert said("arby")[0] == "Now | F | Defection | Yursa (Neptune) | Infested" and len(said("arby")) > 8
    app.cfg["world_boxes"] = list(bar.BOXES)
    bar.draw()
    for b in list(bar.boxes):                                                                                                # every one of them opens
        bar.hover(b[4])
        bar.show_tip()
        bar.update()
        bar.hover(None)
    assert bar.tip is None


def test_windows_over_the_strip(gui, monkeypatch, data_dir):
    from test_core import SEEN, world_now
    app, now = gui.App(), [SEEN]
    bar = app.world_bar
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    bar.got(world_now(), fissures_now(SEEN))
    bar.click("era:Lith")                                                                                              # only the Lith ones
    win = bar.window
    ids = lambda: [f["id"] for f in win.rows]
    assert win.era == "Lith" and ids() == ["Lith Capture Normal", "Lith Survival Normal"] and win.list.shown[0][1] == "40m"
    win.pick("")
    assert ids() == ["Omnia Capture Normal", "Lith Capture Normal", "Meso Spy Steel Path", "Axi Defense Normal", "Lith Survival Normal"]
    win.ticks["crack_steel"].set(False)
    win.tick("crack_steel")
    assert "Meso Spy Steel Path" not in ids() and app.cfg["crack_steel"] is False
    now[0] += 240
    win.times(now[0])
    assert "Axi Defense Normal" not in ids()                                                                           # too late for that one
    bar.click("era:Lith")                                                                                              # the same one again: closed
    assert bar.window is None
    for who in bar.BOXES:
        bar.click(who)
        assert bar.window.who == who and bar.window.shown is not None
        bar.window.times(now[0] + 1)
    bar.click("baro")
    bar.window.go()
    bar.window = None
    assert app._page() == "Planner" and app.planner.view() == "Baro"
    bar.click("fissures")
    bar.window.go()
    assert app.planner.view() == "What to crack"


def test_the_running_man_on_fast_fissures(gui, web, monkeypatch, data_dir):
    from types import SimpleNamespace as At
    from test_core import world_now
    app = planner_app(gui, monkeypatch)
    bar, page, now = app.world_bar, app.planner, time.time()
    monkeypatch.setattr(gui.GameArt, "get", lambda self, key, size, kind=None: f"runner {kind}" if key == "fast" else None)
    row = lambda era, mission, where, mins=50, kind="Normal": {"id": f"{era} {mission} {kind}", "era": era, "mission": mission, "kind": kind, "where": where,
                                                               "until": now + mins * 60}
    lex, puck, spy = row("Lith", "Capture", "Lex (Ceres)"), row("Lith", "Extermination", "Puck (Uranus)"), row("Axi", "Spy", "Cambria (Earth)", kind="Steel Path")
    bar.got(world_now(), [lex, puck, spy])
    runners = lambda cv, faint=False: [k for _kind, _at, k in cv.items.values() if str(k.get("image")).startswith("runner") and (k.get("state") == "hidden") == faint]
    assert [page.is_fast(f) for f in (lex, puck, spy)] == [True, False, False] and not runners(bar.cv)                 # (Puck is the fastest Lith one, it hasn't got one)
    assert [row[2][0] for row in bar.more("fissures", now)[2]] == [(), ("fast",), ("steelessence",)]
    bar.click("fissures")
    win, at = bar.window, lambda n: win.ROW * n + 5
    assert [f["id"] for f in win.rows] == [puck["id"], lex["id"], spy["id"]] and len(runners(win.list.cv)) == 1 and len(runners(win.list.cv, True)) == 2
    # a click there puts it on or takes it off, everywhere
    win.point(200, at(2))
    assert win.over is spy and win.list.cv.cget("cursor") == "hand2"
    win.point(20, at(2))
    assert win.list.cv.cget("cursor") == ""
    win.mark(at(2))
    win.mark(at(1))
    win.mark(at(7))                                                                                                    # (no row there)
    assert app.cfg["fissure_fast"] == {"Spy, Cambria (Earth)": True, "Capture, Lex (Ceres)": False} == core.load_settings()["gui"]["fissure_fast"]
    assert len(runners(win.list.cv)) == 1 and len(runners(bar.cv)) == 1 and bar.more("era:Axi", now)[2][0][1][0] == ("fast", "steelessence")
    page.mark_fast(lex)                                                                                                # as usual again: not kept
    assert app.cfg["fissure_fast"] == {"Spy, Cambria (Earth)": True}
    page.mark_fast({**spy, "where": ""})
    assert list(app.cfg["fissure_fast"]) == ["Spy, Cambria (Earth)"]
    # and with a right-click
    page.fast_menu(puck, At(x_root=0, y_root=0))
    page.menu.pick("Mark Puck as a fast one")
    assert page.is_fast(puck) and len(runners(win.list.cv)) == 3
    page.fast_menu(puck, At(x_root=0, y_root=0))
    page.menu.pick("Take the runner off Puck")
    assert not page.is_fast(puck) and len(runners(win.list.cv)) == 2
    # and a notification for only those
    dlg = gui.FissureNotifyDialog(app)
    dlg.remove(dlg.rows[0][0])
    dlg.add({"era": "Lith", "fast": True})
    assert dlg.rules() == [{"era": "Lith", "fast": True}]
    dlg.save()
    assert win.rows[0] is lex
    page.show_card([lex, puck])
    assert len(runners(page.card.cv)) == 1


def test_your_week(gui, monkeypatch, data_dir):
    from test_core import SEEN
    app, now = gui.App(), [SEEN]
    bar = app.world_bar
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    usual = list(gui.reliquary_world.WEEKLY_USUAL)
    assert bar.weekly(SEEN) == (usual, [])
    bar.window = None
    bar.click("weekly")
    win = bar.window
    bar.tick_weekly("Netracells")
    bar.tick_weekly("Archon Hunt")
    bar.tick_weekly("Archon Hunt")
    box = lambda: next(c for c in bar.cells(now[0]) if c["id"] == "weekly")
    assert bar.weekly(SEEN)[1] == ["Netracells"] and box()["say"][0] == "12 to do" and "Netracells" not in box()["lines"]
    win.toggle_edit()
    win.change([*usual[3:6], "Buy Kuva", "Buy Kuva"])
    assert bar.weekly(SEEN) == ([*usual[3:6], "Buy Kuva"], ["Netracells"]) and core.load_settings()["gui"]["weekly_list"][-1] == "Buy Kuva"
    for what in [*usual[4:6], "Buy Kuva"]:
        bar.tick_weekly(what)
    assert box()["say"] == ["All done"]
    now[0] += 7 * 86400                                                                                                # another week
    assert bar.weekly(now[0])[1] == [] and box()["say"][0] == "4 to do"
    win.change([])
    assert box()["say"] == ["Nothing"]


def test_vendors_and_the_circuit_in_your_week(gui, monkeypatch, data_dir):
    world = sys.modules["reliquary_world"]
    now = world.WEEKS_FROM + 3600
    monkeypatch.setattr(gui.time, "time", lambda: now)
    monkeypatch.setattr(gui.GameArt, "get", lambda self, key, size, kind=None: None)
    # a list from before there were vendors gets them once
    core.save_settings(gui={"weekly_list": ["Archon Hunt", "The Circuit", "Steel Path Circuit", "Buy Kuva"]})
    app = gui.App()
    bar, vendors = app.world_bar, list(world.VISITS.values())
    assert bar.weekly(now)[0] == ["Archon Hunt", "The Circuit", "Steel Path Circuit", "Buy Kuva", *vendors]
    bar.world = {"circuit": {"until": now + 9999, "frames": ["Nekros", "Valkyr", "Oberon"], "weapons": ["Vectis", "Stug", "Ballistica", "Destreza", "Obex"]}}
    about = bar.about_weekly(now)
    assert about["Teshin's weekly item"] == "Shotgun Riven Mod" and about["Palladino"] == "2 Riven Mods, 3 Riven Transmuters and 3 more" and "The Circuit" not in about
    assert bar.skip_text(now) == "" and bar.more("circuit", now)[3] == ""                                               # AlecaFrame's file wasn't read: says nothing
    bar.click("weekly")
    win = bar.window
    core.save_my_items({}, now, circuit={"subsumed": ["Nekros", "Valkyr", "Oberon"], "incarnons": ["Vectis Prime"]})
    bar.got_inventory()
    todo = bar.weekly(now)[0]
    assert "The Circuit" not in todo and "Steel Path Circuit" in todo and bar.about_weekly(now)["Steel Path Circuit"] == "You need Stug, Ballistica, Destreza and Obex"
    assert bar.skip_text(now) == "No Circuit this week, you already subsumed this week's warframes" and "The Circuit" not in win.ticks and "Teshin's weekly item" in win.ticks
    title, _right, rows, foot = bar.more("circuit", now)
    assert rows[1][1] == ("✓ Nekros", "green") and rows[3][2] == ("Stug", "fg") and "Next warframes you need: Hydroid Jan 4, Mirage Jan 4" in foot
    assert foot.startswith("✓ subsumed or an incarnon you have\n") and "No Circuit this week" in bar.more("weekly", now)[3]
    # taking something off doesn't take the Circuit off too, and what you took off doesn't come back
    win.toggle_edit()
    assert "The Circuit" in win.ticks
    win.change([w for w in bar.weekly_list() if w not in ("Yonta", "Buy Kuva")])
    assert bar.weekly_list() == ["Archon Hunt", "The Circuit", "Steel Path Circuit", *(w for w in vendors if w != "Yonta")]
    bar.world["circuit"]["frames"] = ["Hydroid", "Mirage", "Limbo"]                                                     # next week's
    assert "The Circuit" in bar.weekly(now)[0]


def vendors_now(now):
    """What the vendors' file says at that time, like core.vendor_stock has it."""
    world = sys.modules["reliquary_world"]
    of = lambda kind, **two: {"from": world.weapons(kind, now)["from"], "weapons": {k.replace("_", " "): v for k, v in two.items()}}
    week = world.resets(now)[1] - world.WEEK
    return {"coda": of("coda", Coda_Bubonico=("Electricity", 54.0), Coda_Tysis=("Radiation", 42.8)), "tenet": of("tenet", Tenet_Exec=("Impact", 30.1)),
            "acrithis": {"from": week, "items": [("Forma", ""), ("10,000 Kuva", "")]}, "natahgasa": {"from": week, "items": [("Omni Forma", "70 Universal Amniotika")]}}


def test_vendors_on_the_strip(gui, monkeypatch, data_dir):
    from test_core import SEEN
    app, now = gui.App(), [SEEN]
    bar = app.world_bar
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    monkeypatch.setattr(gui.GameArt, "get", lambda self, key, size, kind=None: None)
    box = lambda: next(c for c in bar.cells(now[0]) if c["id"] == "vendors")
    assert box()["say"][0] == "7 to visit" and box()["under"] == "" and "days" not in bar.says("vendors", now[0]) and bar.says("vendors", now[0]).startswith("Coda for ")
    bar.click("vendors")
    board, there = bar.window.board, lambda: " | ".join(bar.window.board.cv.texts())
    assert "Not reported yet. It's five of: 10,000 Kuva" in there() and there().count("Nobody reported their elements yet") == 2 and "Rifle Riven Mod" in there()
    bar.got_stock(vendors_now(SEEN))
    assert "Electricity | 54%" in there() and "not reported yet" in there() and "It's five of" not in there() and "Omni Forma" in there()
    assert box()["under"] == "Bubonico 54%" and box()["art"] == ("codabubonico",)
    title, _right, rows, foot = bar.more("vendors", now[0])
    assert title == "Vendors" and rows[0][0] == ("Coda", "bold") and rows[1][0][0] == "Bubonico" and rows[1][1][0] == "Electricity 54%" and "Teshin" in foot
    # ticks: the same ones as your week's
    bar.tick_weekly("Netracells")
    board.click("teshin")
    board.click("acrithis")
    assert bar.visited(SEEN) == ["teshin", "acrithis"] and box()["say"][0] == "5 to visit" and "Teshin" not in bar.more("vendors", now[0])[3]
    assert core.load_settings()["gui"]["weekly_done"]["done"] == ["Netracells", "Teshin's weekly item", "Acrithis"] and bar.weekly(SEEN)[1] == ["Netracells", "Teshin's weekly item", "Acrithis"]
    bar.set_weekly(["Netracells", "Teshin's weekly item"])
    assert bar.weekly(SEEN)[1] == ["Netracells", "Teshin's weekly item"]
    board.click("teshin")
    assert bar.visited(SEEN) == ["acrithis"] and bar.weekly(SEEN)[1] == ["Netracells"]
    for who in ("teshin", "bird3", "natahgasa", "palladino", "yonta", "catulast"):
        board.click(who)
    assert box()["say"][0] == "All visited" and bar.more("vendors", now[0])[3] == "You visited all of them this week"
    # prices of their own show when you point at that one
    jobs = []
    monkeypatch.setattr(app, "after", lambda ms, fn=None, *a: jobs.append(fn) or len(jobs))
    board.hover("natahgasa")
    assert jobs == [board.show_prices]
    jobs[0]()
    assert board.tip is not None
    board.hover("teshin")
    assert board.tip is None and board.tip_job is None and len(jobs) == 1
    # the next week, and other weapons
    now[0] += 7 * 86400
    bar.window.times(now[0])
    assert bar.visited(now[0]) == [] and "Shotgun Riven Mod" in there() and "54%" not in there() and "Not reported yet" in there()
    now[0] += 4 * 86400
    bar.window.times(now[0])
    assert "Hema" in there().partition("Next:")[0] and "Hema" not in there().partition("Next:")[2]
    assert any(place.name == "Vendors" for place in gui.all_places(app))


def test_the_vendors_file_is_only_read_when_somebody_needs_it(gui, monkeypatch, data_dir):
    app = gui.App()
    bar, got = app.world_bar, []
    monkeypatch.setattr(core, "VENDORS_URL", "https://example.com/game-vendors.json")
    monkeypatch.setattr(core, "get_vendors", lambda: got.append(1) or vendors_now(time.time()))
    monkeypatch.setattr(core, "vendors_due", lambda missing, now=None: not got)
    app.go("Relics")
    bar.window = None
    app.cfg.update(world_size_pages="small", world_size="big")
    bar.look_for_stock(time.time())
    assert not got and not bar.stock_busy                                                                            # (the small one hasn't got a box for it)
    app.cfg.update(weapon_notify=True, weapon_rules=[{"weapon": "Tenet Exec"}])
    bar.look_for_stock(time.time())
    until(app, lambda: bar.stock and not bar.stock_busy)
    assert got == [1] and "Tenet Exec" in bar.stock["tenet"]["weapons"]
    bar.got_stock(None)                                                                                              # it couldn't be had: the old one stays
    assert bar.stock


def test_a_notification_when_a_weapon_you_want_is_in(gui, monkeypatch, data_dir):
    from test_core import SEEN
    app, now, shown, plays = gui.App(), [SEEN], [], [True]
    bar = app.world_bar
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    monkeypatch.setattr(core, "game_running", lambda: plays[0])
    monkeypatch.setattr(bar, "show_weapons", lambda found: shown.append([w["name"] for _kind, w in found]))
    dlg = gui.WeaponNotifyDialog(app)
    assert len(dlg.rows) == 1 and dlg.rules() == []
    pick = lambda n, **two: [dlg.rows[n][1][k].set(v) for k, v in two.items()]
    pick(0, weapon="Coda Bubonico", bonus="50% or more")
    dlg.add()
    pick(1, element="Impact")
    dlg.add()                                                                                                        # (nothing picked: left out)
    dlg.save()
    assert app.cfg["weapon_rules"] == [{"weapon": "Coda Bubonico", "bonus": 50}, {"element": "Impact"}] and app.cfg["weapon_notify"] is True
    bar.tell_weapons(now[0])
    assert shown == []                                                                                               # nobody reported a bonus yet
    bar.got_stock(vendors_now(SEEN))
    plays[0] = False
    now[0] += 30
    bar.tell_weapons(now[0])
    assert shown == []                                                                                               # the game isn't open
    plays[0] = True
    now[0] += 30
    bar.tell_weapons(now[0])
    assert shown == [["Coda Bubonico", "Tenet Exec"]] and next(c for c in bar.cells(now[0]) if c["id"] == "vendors")["say"][0] == "2 you want"
    now[0] += 30
    bar.tell_weapons(now[0])
    assert len(shown) == 1 and gui.App().cfg["weapon_told"]["coda"][1] == ["Coda Bubonico"]                          # once, also after a restart
    # the next time they're in: again
    now[0] += 8 * 86400
    bar.got_stock(vendors_now(now[0]))
    bar.tell_weapons(now[0])
    assert shown[1:] == [["Coda Bubonico", "Tenet Exec"]]
    # any bonus: right away, without waiting for a report. What's in when you save it is green already, so no notification
    bar.stock = {}
    app.cfg["weapon_told"] = {}
    dlg = gui.WeaponNotifyDialog(app)
    assert [r["weapon"].get() for _f, r in dlg.rows] == ["Coda Bubonico", "Any weapon"]
    dlg.remove(dlg.rows[1][0])
    pick(0, bonus="Any bonus")
    dlg.example()
    assert shown.pop() == ["Coda Bubonico"]
    dlg.save()
    now[0] += 30
    bar.tell_weapons(now[0])
    assert len(shown) == 2 and app.cfg["weapon_told"]["coda"][1] == ["Coda Bubonico"]
    monkeypatch.undo()
    card = gui.WeaponCard(app)
    card.show([("coda", {"name": f"Coda {n}", "element": "Heat" if n % 2 else None, "bonus": 54.0 if n % 2 else None}) for n in range(6)])
    assert "Coda 1 Heat" in card.text and "Eleanor" in card.text and "Coda 5" not in card.text


def test_a_notification_before_a_good_arbitration(gui, monkeypatch, data_dir):
    from test_core import SEEN
    app, now, beeps, playing = gui.App(), [SEEN - 1500], [], [False]
    bar = app.world_bar
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    monkeypatch.setattr(gui, "beep", lambda: beeps.append(1))
    monkeypatch.setattr(core, "game_running", lambda: playing[0])

    def later(secs):
        now[0] += secs
        bar.notify(now[0])
        return len(beeps)
    playing[0] = True
    assert later(1200) == 0                                                                                            # it's off until you turn it on
    app.cfg.update(arby_notify=True, arby_minutes=5)
    assert later(0) == 0 and later(60) == 1 and "SP Survival Titan" in bar.card.text                                   # (Titan starts 19 seconds after SEEN)
    assert later(60) == 1                                                                                              # once
    bar.told, playing[0] = 0, False
    assert later(30) == 1                                                                                              # Warframe isn't open
    playing[0] = True
    app.cfg["arby_notify_tiers"] = "Only S"
    assert later(30) == 1
    app.cfg["arby_notify_tiers"] = "Only SP"
    assert later(30) == 2


def test_arbitrations_window(gui, monkeypatch, data_dir):
    from test_core import SEEN
    app, now = gui.App(), [SEEN]
    monkeypatch.setattr(gui.time, "time", lambda: now[0])
    app.world_bar.click("arby")
    win = app.world_bar.schedule
    monkeypatch.setattr(win.list.cv, "canvasy", lambda y: 0)
    win.fill()
    first = lambda n: [(a["tier"], a["mission"], a["name"]) for a in win.rows[:n]]
    assert first(2) == [("F", "Defection", "Yursa"), ("SP", "Survival", "Titan")] and len(win.rows) == win.MOST
    assert "Now" in win.list.cv.texts() and "Today" in win.list.cv.texts() and win.list.shown[0][1] == "1m left"
    assert len([i for i in win.drawn if isinstance(i, int)]) < 30                                                      # (only what's in view)
    assert [a["tier"] for a in win.next] == ["SP", "S", "A"] and win.next[0]["start"] > now[0]
    now[0] += 3600
    win.tick()
    assert first(1) == [("SP", "Survival", "Titan")] and win.top.shown["gone"][1] == "19s"
    win.pick(1)                                                                                                        # only S, then S and A
    assert {a["tier"] for a in win.rows} == {"S"}
    win.pick(2)
    assert {a["tier"] for a in win.rows} == {"S", "A"} and core.load_settings()["gui"]["arby_tiers"] == ["S", "A"]
    win.v_find.set("cinxia")
    win.fill()
    assert {a["name"] for a in win.rows} == {"Cinxia"}
    win.v_find.set("nowhere")
    win.fill()
    assert win.rows == [] and "None like that" in " ".join(win.list.cv.texts())
    # a click copies it for Discord
    win.v_find.set("")
    win.fill()
    copied = []
    monkeypatch.setattr(win, "clipboard_clear", copied.clear, raising=False)
    monkeypatch.setattr(win, "clipboard_append", copied.append, raising=False)
    monkeypatch.setattr(win.list.cv, "winfo_width", lambda: 700)
    a = win.rows[1]
    win.copy(win.list, 200, win.places[1] + 5)
    assert copied == [f"{a['name']} {core.discord_time(a['start'], now[0])}"] and "Copied" in win.list.cv.texts()
    win._wipe()
    win.copy(win.list, 200, 2)                                                                                         # (the line with the day)
    assert len(copied) == 1 and win.wiping is None
    monkeypatch.setattr(win.top.cv, "winfo_width", lambda: 700)
    win.copy(win.top, 690, 20)
    assert copied[0].startswith(win.next[2]["name"] + " ")
    # the hours you're asleep
    win.v_from.set("23:00")
    win.v_to.set("07:00")
    win.v_hide.set(True)
    win.save_options()
    hours = {gui.time.localtime(a["start"]).tm_hour for a in win.rows if a["start"] > now[0]}
    assert hours and not hours & {23, 0, 1, 2, 3, 4, 5, 6} and core.load_settings()["gui"]["arby_hide"] == {"on": True, "from": 23, "to": 7}
    win._closed(types.SimpleNamespace(widget=win))
    assert app.world_bar.schedule is None


def test_the_icon_is_big_enough_for_the_taskbar(gui, monkeypatch):
    """d, Dec 25: 'why does this look so low quality compared to those': Windows stretched the 16 pixel one."""
    import ctypes
    import types
    sent = []
    user = types.SimpleNamespace(
        LoadImageW=lambda _h, path, kind, w, h, how: 77 if (path, kind, w, h, how) == ("x.ico", 1, 72, 72, 0x8010) else 0,
        GetParent=lambda hwnd: hwnd + 1, SendMessageW=lambda *a: sent.append(a))
    for name in ("LoadImageW", "GetParent", "SendMessageW"):                # functions that take restype and argtypes
        setattr(user, name, types.FunctionType(getattr(user, name).__code__, globals(), name, None, getattr(user, name).__closure__))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: user, raising=False)
    monkeypatch.setattr(gui, "taskbar_icon_size", lambda: 72)               # 150% scaling
    win = types.SimpleNamespace(winfo_id=lambda: 4)
    assert gui.sharp_icon(win, "x.ico") is True
    assert sent == [(5, 0x0080, 0, 77), (5, 0x0080, 1, 77)]                 # the small one and the big one
    del sent[:]
    assert gui.sharp_icon(win, "gone.ico") is False and sent == []          # no picture: Tk's stays


def test_the_icon_file_has_every_size_the_taskbar_asks_for(gui):
    with open(os.path.join(os.path.dirname(os.path.abspath(gui.__file__)), "reliquary.ico"), "rb") as f:
        data = f.read()
    sizes = {data[6 + 16 * i] or 256 for i in range(int.from_bytes(data[4:6], "little"))}
    assert {16, 20, 24, 32, 48, 60, 72, 84, 96, 256} <= sizes


# ---------- prices on the relic reward screen ----------

def _named(name, x):
    return {"relic": name, "slug": {"Akstiletto Prime Barrel": "akstiletto_prime_barrel", "Soma Prime Barrel": "soma_prime_barrel"}.get(name), "box": (x, 429, 170, 14),
            "name_box": (x, 429, 170, 14)}


def _reward_watch(gui, monkeypatch, looks, log):
    """A RewardWatch that only does what the test asks: `looks` is what the reader sees, `log` what Warframe's log says, one after the other."""
    app = gui.App()
    app._preload()
    run_queue(app)
    monkeypatch.setattr(gui.threading.Thread, "start", lambda self: None)
    watch = gui.RewardWatch(app)
    monkeypatch.setattr(gui, "game_picture", lambda: (0, 0, 1920, 1080))
    watch.stop_evt.wait = lambda s=None: watch.stop_evt.is_set()
    watch.reader = types.SimpleNamespace(read_names=lambda *a: next(looks), close=lambda: None)
    watch.log = types.SimpleNamespace(look=lambda: next(log, None), late=0.2)
    d = app._data
    watch.knows = gui.reliquary_rewards.Knows(d["catalogue"], d["relic_data"], "pc", {})
    said = []
    watch._say = lambda rows, places=(), scale=1.0: said.append((rows and [r["slug"] for r in rows], list(places), scale))
    return app, watch, said


def test_reward_prices_follow_the_screen(gui, monkeypatch):
    a, b = _named("Akstiletto Prime Barrel", 500), _named("Soma Prime Barrel", 720)
    looks = iter([[], [b], [b, a], [a], [a, b, {**a, "slug": None}], [a, b]])
    _app, watch, said = _reward_watch(gui, monkeypatch, looks, iter([None] * 5 + ["closed"]))
    watch._screen()
    assert [s[0] for s in said] == [["soma_prime_barrel"], ["akstiletto_prime_barrel", "soma_prime_barrel"], None]     # left to right; one missed in a look stays
    assert said[1][1:] == ([(585, 533), (805, 533)], 1.0)


def test_reward_prices_go_when_the_names_do(gui, monkeypatch):
    a = _named("Akstiletto Prime Barrel", 500)
    _app, watch, said = _reward_watch(gui, monkeypatch, iter([[a], [], [], []]), iter([]))
    watch._screen()                                                 # the log is late with "closed"
    assert [s[0] for s in said] == [["akstiletto_prime_barrel"], None]


def test_reward_prices_dont_wait_for_the_log(gui, monkeypatch):
    a, now, place, line = _named("Akstiletto Prime Barrel", 500), [1000.0], ["mission"], [90]
    monkeypatch.setattr(gui, "game_at", lambda *x: True)
    log = iter([])
    _app, watch, said = _reward_watch(gui, monkeypatch, iter([[], [a], [a], [], [], []]), log)
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    asked = []
    watch.reader.glance = lambda *area: asked.append(area) or line[0]
    watch.missions = types.SimpleNamespace(where=lambda: place[0])

    def check(secs):
        now[0] += secs
        watch._check()
        return [s[0] for s in said]
    assert check(1) == [] and not asked                             # only in a fissure
    place[0], line[0] = "fissure", 20
    assert check(1) == [] and asked == [(790, 470, 340, 40, "h")]
    line[0] = 90
    assert check(0.1) == [] and len(asked) == 1                     # (not that often)
    assert check(1) == [] and len(asked) == 2                       # a line, but no names
    assert check(1) == [["akstiletto_prime_barrel"], None]
    line[0], watch.log = 0, types.SimpleNamespace(look=lambda: "open", late=8)
    assert len(check(5)) == 2                                       # the log says it too, late
    watch.reader.read_names = lambda *x: [a] if len(said) < 3 else []
    assert check(60)[2:] == [["akstiletto_prime_barrel"], None]     # the line wasn't seen: then the log does


def test_reward_cards_have_the_sets_price_and_one_to_take(gui):
    app = gui.App()
    its = {"name": "X Prime", "price": 50, "done": False, "left": 2, "need": False, "extra": 0, "built": True, "mastered": False,
           "parts": [{"name": "A Prime Barrel", "have": 3, "need": 2, "this": True}, {"name": "A Prime Stock", "have": 0, "need": 1, "this": False}]}
    row = {"slug": "a", "name": "A Prime Barrel", "price": 5, "thin": False, "sales": 50, "ducats": 15, "outlook": ("", "", ""), "set": its, "later": None, "past": None}
    better = {**row, "slug": "b", "price": 20, "thin": True, "ducats": 0, "set": {**its, "done": True, "left": 0, "parts": [], "built": None, "mastered": None}}
    cards = gui.RewardCards(app)
    cards.show([row, None, better], [(10, 5), (20, 5), (30, 5)])
    assert [c.text for c in cards.cards if c.shown] == [f"5p  ·  {gui.ducat_text(15)}  ·  set 50p  ·  3/2  ·  0  ·  ✓ crafted  ·  not mastered",
                                                              "20p*  ·  TAKE IT  ·  set 50p  ·  finishes a set"]
    assert len({c.size for c in cards.cards if c.shown}) == 1       # all the same size
    forma = {**row, "slug": "forma", "name": "Forma Blueprint", "price": None, "ducats": 0, "set": None, "forma": {"built": 31, "blueprints": 1}}
    cards.show([row, forma], [(10, 5), (20, 5)])
    assert cards.cards[1].text == "31 crafted  ·  1 blueprint" and cards.cards[0].size == cards.cards[1].size
    cards.show([row], [(10, 5)])
    assert [c.shown for c in cards.cards] == [True, False, False] and "TAKE IT" in cards.cards[0].text
    cards.hide()
    assert not any(c.shown for c in cards.cards)
    cards.close()
    assert cards.cards == []


def test_boxes_over_the_game_with_display_scaling(gui, monkeypatch):
    app = gui.App()
    app._preload()
    monkeypatch.setattr(gui, "to_tk_point", lambda x, y, widget: (int(x * 0.8), int(y * 0.8)))      # 125%: Tk's pixels are bigger
    monkeypatch.setattr(gui.threading.Thread, "start", lambda self: None)
    watch, shown = gui.RewardWatch(app), []
    monkeypatch.setattr(watch.cards, "show", lambda *a: shown.append(a))
    watch.on_say(["row"], [(1000, 500), (1218.4, 500)], 1.0)
    assert shown == [(["row"], [(800, 400), (974, 400)], 0.8, 0.8)]
    assert gui.RewardCard(app, app, 0.8, least=0.8).scale == 0.8 and gui.RewardCard(app, app, 0.8).scale == 1.0       # as big as without scaling, and side by side
    rolls = gui.RollWatch(app)
    rolls.now = {**rolls.now, "area": (0, 0, 1920, 1080)}
    assert rolls.game() == (0, 0, 1536, 864)


def test_reward_cards_go_where_you_drag_them(gui):
    app = gui.App()
    row = {"slug": "a", "name": "A Prime Barrel", "price": 5, "thin": False, "sales": 50, "ducats": 15, "outlook": ("", "", ""), "set": None, "later": None, "past": None}
    at = []
    ex, game = gui.RewardCards(app, can_drag=True), gui.RewardCards(app)
    ex.show([row], [(500, 300)])
    ex.cards[0].show = lambda x, y, r, why=None: at.append((x, y))
    mouse = lambda x, y: types.SimpleNamespace(x_root=x, y_root=y)
    ex._drag_from(mouse(10, 10))
    ex._drag(mouse(30, 15))
    ex._drag(mouse(60, -40))
    assert at == [(520, 305), (550, 250)] and tuple(app.cfg["reward_moved"]) == (50, -50)
    app.save_cfg()
    assert tuple(core.load_settings()["gui"]["reward_moved"]) == (50, -50)

    hidden = []
    gui.exclude_from_capture = lambda win, hide=True: hidden.append(hide)
    game.show([row], [(1000, 1100)], 2.0)                           # 4K: twice as far
    game.cards[0].show = lambda x, y, r, why=None: at.append((x, y))
    game.show([row], [(1000, 1100)], 2.0)
    assert at[-1] == (1100, 1000) and hidden[-1] is True            # over the names: they have to stay readable
    ex.move(0, 9999)
    assert app.cfg["reward_moved"] == (0, 441)                      # never off the screen
    game.show([row], [(1000, 1100)], 2.0)
    assert hidden[-1] is False
    app.cfg["reward_moved"] = "x"
    assert game.moved() == (0, 0)


def test_settings_turn_reward_prices_on(gui):
    app = gui.App()
    app.watch_rewards()
    assert app.reward_watch is None                                 # off until you tick it
    dlg = gui.SettingsDialog(app)
    assert dlg.v_rewards.get() is False
    dlg.v_rewards.set(True)
    dlg.save()
    watch = app.reward_watch
    assert app.cfg["reward_prices"] is True and watch is not None
    app.watch_rewards()
    assert app.reward_watch is watch
    app.cfg["reward_prices"] = False
    app.watch_rewards()
    assert app.reward_watch is None and watch.stop_evt.is_set()


def test_the_example_shows_rewards_out_of_your_relics(gui):
    app = gui.App()
    app._preload()
    run_queue(app)
    ex = gui.RewardExample(app, app)
    ex._wait()
    for forma in (None, {"built": 1, "blueprints": 2}):
        ex.knows.forma = forma
        for _ in range(30):
            ex.another()
            assert len(ex.rows) == 4 and all(r["slug"] != "forma" or forma for r in ex.rows)
    assert core.FORMA in {r["name"] for _ in range(30) for r in (ex.another(), ex.rows)[1]}
    ex.close()
    assert ex.cards.cards == []


def test_a_table_filled_again_starts_its_stripes_over(gui):
    app = gui.App()
    t = app.inv_trees["Prime Parts"]
    row = lambda n: [f"Part {n}"] + [""] * (len(t.cols) - 1)
    striped = lambda: ["stripe" in t.row_tags[i] for i in t.order]
    for ids in ("abc", "de", "fghi"):                               # (3 rows, then the next lot starts unshaded again)
        t.delete(*t.get_children())
        for n, i in enumerate(ids):
            t.insert("", "end", iid=i, values=row(n))
        assert striped() == [n % 2 == 1 for n in range(len(ids))]
        assert set(t.boxes.values()) == {gui.TICKED[False]}         # every row has its box
    t.delete("f")
    t.insert("", "end", iid="j", values=row(9))
    assert "stripe" in t.row_tags["j"]                              # the 4th again


def test_pages_are_made_ready_before_theyre_opened(gui, monkeypatch, data_dir):
    app = gui.App()
    app._warm()                                                     # no item list yet: nothing to do
    assert not app._warming
    app._preload()
    run_queue(app)
    later, asked = [], []
    monkeypatch.setattr(app, "after", lambda ms, fn=None: later.append(fn), raising=False)
    monkeypatch.setattr(gui.core, "fetch_image", lambda rel: asked.append(rel))
    monkeypatch.setattr(gui.core, "riven_sales_saved", lambda: asked.append("sales") or (None, {}))
    app._warm()
    for t in [t for t in gui.threading.enumerate() if t.name == "warm"]:
        t.join(10)
    while later:
        later.pop(0)()
    assert asked == ["sales"] and not app._warming                  # (pictures that aren't here aren't downloaded for this)
    assert app._index_for is app._data and app._parts_for is app._data and app._items_for is app._data


def test_polarity_symbols_are_smooth_and_right(gui, monkeypatch):
    made = []
    monkeypatch.setattr(gui.core, "png", lambda w, h, rgba: made.append((w, h, rgba)) or b"")
    gui._polarity_pictures.clear()

    def inside(x, y, shape):
        odd = False
        for (ax, ay), (bx, by) in zip(shape, shape[1:] + shape[:1]):
            if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
                odd = not odd
        return odd
    for name, shapes in gui.POLARITY_SHAPES.items():
        gui.polarity_picture(None, name, "#102030")
        w, h, rgba = made.pop()
        assert (w, h, len(rgba)) == (18, 18, 18 * 18 * 4) and rgba[:3] == bytes((16, 32, 48))
        at = lambda k, i: (k + (i + 0.5) / 5) * 100 / 18
        for x, y in ((9, 9), (3, 4), (14, 6), (5, 12), (0, 0), (8, 5)):
            hits = sum(sum(inside(at(x, i), at(y, j), s) for s in shapes) % 2 for i in range(5) for j in range(5))
            assert rgba[(y * 18 + x) * 4 + 3] == round(hits * 255 / 25)
    gui._polarity_pictures.clear()


def test_new_game_pictures_are_one_redraw_together(gui, monkeypatch):
    app = gui.App()
    art, some = gui.GameArt(app), ["one", "two", "three"]
    monkeypatch.setattr(gui.reliquary_world, "art", lambda key: key + ".png")
    monkeypatch.setattr(gui.core, "card_art", lambda rel, size: bytes(size * size * 4))
    monkeypatch.setattr(gui.core, "png", lambda w, h, rgba: b"png")
    while not app.q.empty():
        app.q.get()
    art.busy = True                                                 # (all asked for before the first one is made)
    for key in some:
        assert gui.real_art(art, key, 20) is None
    art._make()
    assert [app.q.get() for _ in range(app.q.qsize())] == [("game_art",)] and not art.want and not art.busy
    assert all(gui.real_art(art, key, 20) for key in some)


# ---------- Rivens: Roll grades and Roll odds. d, Dec 26: "Let's build our own"

def a_roll(name, rate, pos=("Multishot", "Heat"), neg=("Zoom",), past=(), low=20, rolls=3):
    """A riven as RollWatch has it: core.check_riven's, with its rating and what the same roll sold for."""
    stat = lambda s: {"stat": s, "text": f"+90.0% {s}", "value": 90.0, "grade": "A-", "roll": 0.7, "low": 80.0, "high": 100.0}
    return {"weapon": "Sobek", "type": "Shotgun", "name": f"Sobek {name}", "pos": [stat(s) for s in pos], "neg": [stat(s) for s in neg], "rank": 8, "mr": 12, "rolls": rolls,
            "low": {"low": low}, "rate": rate, "best": [], "second": [], "second_by": "", "past": [{"price": p, "neg": neg, "rerolls": 0, "day": 1, "yours": False, "same": True} for p in past], "polarity": "madurai", "disposition": 1.0}


def said(watch):
    """What's in the boxes over the game: {"old" / "new": its text}, only the ones that show."""
    return {slot: over.text for slot, over in watch.overs.items() if over.shown}


def rolls_seen(watch, screen, old=None, new=None, warn=(), there=True, fresh=(), at=(960, 480)):
    """The message its thread sends."""
    now = {"screen": screen, "old": old, "new": new, "better": gui_rolls.better(old, new) if old and new else ("", ""), "warn": warn, "there": there,
           "places": ({"old": None, "new": None} if screen else {"old": at}) if there else {}, "area": (0, 0, 1920, 1080)}
    return ("rolls", watch, {"now": now, "state": "", "error": "", "fresh": list(fresh)})


def test_roll_grades_shows_both_rolls_and_which_is_better(gui, monkeypatch):
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    beeps = []
    monkeypatch.setattr(gui, "play_sound", lambda name, loud=None: beeps.append(name))
    app = gui.App()
    app.go("Roll grades")
    page, say = app.roll_grades, lambda: app.roll_grades.say.cget("text")
    assert say().startswith("Off. Press Start") and app.b_roll_watch.cget("text") == "Start"
    app.b_roll_watch.cget("command")()
    w = app.roll_watch
    assert app._watches("Roll grades") and app.b_roll_watch.cget("text") == "Stop" and say().startswith("Watching.")

    def see(*a, **k):
        app.q.put(rolls_seen(w, *a, **k))
        run_queue(app)
    old, new, bad = a_roll("Igni-hexalis", "Unclear"), a_roll("Sati-toxitis", "God", past=(300,)), a_roll("Acri-visitox", "Trash?")
    see("one", old)
    assert say().startswith("Got it.") and list(said(w)) == ["old"]
    app.cfg["roll_sounds"] = {"good": {"on": True, "sound": "Bell"}, "lost": {"on": True}}
    see("two", old, new, fresh=[new])
    assert say() == "The new one is better: God instead of Unclear." and beeps == ["Bell"]
    assert "TAKE IT" in said(w)["new"] and "Same roll likely sold for 300p" in said(w)["new"] and "KEEP IT" not in said(w)["old"]
    see("two", old)
    assert "Reading it" in said(w)["new"] and "Unclear" in said(w)["old"]
    see("two", new, bad, fresh=[bad])
    assert say() == "The old one is better: God instead of Trash?." and beeps == ["Bell"] and "KEEP IT" in said(w)["old"]
    assert [r["name"] for r in w.log] == ["Sobek Acri-visitox", "Sobek Sati-toxitis"] and len(page.tree.get_children()) == 2          # the newest first
    see("two", None, new, warn=("old",))
    assert say() == "Can't read the old roll. Check it yourself before you pick." and "Can't read" in said(w)["old"] and "Good" not in said(w)["old"]
    see("two", new, None, warn=("new",))
    see("two", new, None, warn=("new",))
    assert beeps == ["Bell", "Low"]                                                                                                          # (once, not at every look)
    assert say().startswith("Can't read the new roll") and "Can't read" in say() and "Can't read" in said(w)["new"]                                                             # never the last roll's grades
    page.v_over.set(False)
    page.keep()
    assert not said(w)
    page.v_over.set(True)
    page.keep()
    assert list(said(w)) == ["old", "new"]
    see("", new, bad, there=False)
    assert not said(w) and say().startswith("Watching.")
    app.b_roll_watch.cget("command")()
    assert app.roll_watch is None and w.stop_evt.is_set() and app.b_roll_watch.cget("text") == "Start"
    app.q.put(rolls_seen(w, "two", old, new))                                                                                        # a look that was still going on
    run_queue(app)
    assert say().startswith("Off.")


def test_the_rivens_eye_starts_roll_grades_and_it_rests_without_a_riven(gui, monkeypatch):
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    app = gui.App()
    app.go("Relics")
    row, eye = app.nav_groups["Rivens"], app.eyes["Roll grades"]
    app.click_eye("Roll grades")
    assert app._watches("Roll grades") and app._page() == "Relics" and row.cget("style") == "NavLive.TButton" and eye.cget("style") == "Eye.NavLive.TButton"
    w = app.roll_watch
    w.log.append({**a_roll("Igni-hexalis", "Good"), "at": time.time()})
    now = [time.monotonic()]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    now[0] += 14 * 60
    app._rest_quiet()
    assert app._watches("Roll grades")
    now[0] += 2 * 60
    app._rest_quiet()
    assert w.asleep and not app._watches("Roll grades") and "no riven for 15 min" in app.lbl_quiet.cget("text")
    app.go("Roll grades")
    assert app.roll_grades.say.cget("text").startswith("Off. It turned itself off") and len(app.roll_grades.tree.get_children()) == 1    # its rolls stay
    app.click_eye("Roll grades")
    assert app.roll_watch is w and app._watches("Roll grades") and w.log


def test_roll_grades_reads_the_game_on_its_own_thread(gui, monkeypatch):
    app, seen = gui.App(), []
    monkeypatch.setattr(gui.threading.Thread, "start", lambda self: None)
    card = lambda side, pos: {"weapon": "Sobek", "kind": "Shotgun", "pos": [(s, 50.0) for s in pos], "neg": [], "rank": 8, "mr": 12, "rolls": 2, "fits": True, "side": side,
                              "mid": 600 + 360 * (side + 1), "top": 700, "low": 900, "h": 20, "last": 844, "step": 23}
    two = ("two", [card(-1, ["Heat", "Zoom"]), card(0, ["Multishot", "Toxin"])], (1, 2, 3, 4))
    looks, asked = iter([two, two, two, gui.core.OcrError("no English"), two]), []

    def look_at(_reader, area, _kinds, near=None, whole=True, known=()):
        asked.append(near)
        got = next(looks, None)
        if got is None:
            w.stop_evt.set()
            return "", [], None
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(gui.reliquary_rolls, "look_at", look_at)
    monkeypatch.setattr(gui.core, "load_riven_kinds", lambda *a, **k: {"Sobek": "Shotgun"})
    monkeypatch.setattr(gui.core, "ScreenReader", lambda: types.SimpleNamespace(close=lambda: seen.append("closed")))
    monkeypatch.setattr(gui.core, "check_riven", lambda weapon, kind, pos, neg, *a: {**a_roll("X", "", [s for s, _n in pos], [s for s, _n in neg]), "graded": seen.append("graded")})
    monkeypatch.setattr(gui, "game_picture", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(gui, "game_at", lambda *a, **k: True)
    w = gui.RollWatch(app)
    stop = w.stop_evt
    stop.wait = lambda s=None: stop.is_set()
    w._loop(stop)
    said = []
    while not app.q.empty():
        m = app.q.get()
        if m[0] == "rolls":
            said.append(m[2])
    assert seen == ["graded", "graded", "closed"] and asked[:3] == [None, (1, 2, 3, 4), (1, 2, 3, 4)]                               # each riven is graded once
    assert [len(m["fresh"]) for m in said].count(1) == 1 and any(m["error"] == "no English" for m in said)
    both = next(m["now"] for m in said if m["now"]["new"])
    assert both["places"] == {"old": None, "new": None} and both["screen"] == "two" and both["there"]
    assert not any("kuva" in m for m in said)                                       # no Kuva budget: it doesn't look at it
    # with one it reads your Kuva too, and a number counts once it's there twice
    app.cfg["kuva_budget"], looks = {"most": 9000, "used": 0}, iter([two] * 8)
    shown = iter([50_000, 50_000, 50_000, 5000, None, 46_500, 46_500])
    monkeypatch.setattr(gui.core, "ScreenReader", lambda: types.SimpleNamespace(close=lambda: None, pixels=lambda *a: (1, 1, b"")))
    monkeypatch.setattr(gui.reliquary_rolls, "kuva_in", lambda *a: (n, (1, 2, 3)) if (n := next(shown, 46_500)) else None)
    monkeypatch.setattr(gui.RollWatch, "KUVA_SECS", 0)
    w.stop_evt = stop = threading.Event()
    stop.wait = lambda s=None: stop.is_set()
    w._loop(stop)
    said = [m[2] for m in iter(lambda: None if app.q.empty() else app.q.get(), None) if m[0] == "rolls"]
    assert [m for m in said if "kuva" in m] == [{"kuva": 50_000, "again": True}, {"kuva": 46_500, "again": False}]
    # you marked another negative as harmless: graded again
    done, one = {}, {**card(0, ["Heat", "Zoom"])}
    seen.clear()
    w._graded(one, done), w._graded(one, done)
    monkeypatch.setattr(app.odds, "_stamp", lambda: "another negative is harmless")
    w._graded(one, done)
    assert seen == ["graded", "graded"]


def test_no_roll_is_better_while_one_cant_be_read(gui, monkeypatch):
    app = gui.App()
    monkeypatch.setattr(gui.threading.Thread, "start", lambda self: None)
    old, new = ({"weapon": "Sobek", "kind": "Shotgun", "pos": [(s, 50.0) for s in pos], "neg": [], "rank": 8, "mr": 12, "rolls": 2, "fits": True} for pos in (["Heat"], ["Multishot"]))
    follow = types.SimpleNamespace(old=old, new=new, screen="two", warn=(), rolls=[], seen_at=0, see=lambda *a: None)
    monkeypatch.setattr(gui.reliquary_rolls, "Follow", lambda: follow)
    looks = iter([(), ("new",)])

    def look_at(*_a, **_k):
        follow.warn = next(looks, None)
        if follow.warn is None:
            w.stop_evt.set()
        return "two", [], None
    monkeypatch.setattr(gui.reliquary_rolls, "look_at", look_at)
    monkeypatch.setattr(gui.core, "load_riven_kinds", lambda *a, **k: {"Sobek": "Shotgun"})
    monkeypatch.setattr(gui.core, "ScreenReader", lambda: types.SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(gui, "game_picture", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(gui, "game_at", lambda *a, **k: True)
    w = gui.RollWatch(app)
    monkeypatch.setattr(w, "_graded", lambda r, done: r and a_roll("X", "Good" if r is new else "Trash?"))
    stop = w.stop_evt
    stop.wait = lambda s=None: stop.is_set()
    w._loop(stop)
    said = []
    while not app.q.empty():
        m = app.q.get()
        if m[0] == "rolls":
            said.append((m[2]["now"]["warn"], m[2]["now"]["better"][0]))
    assert said == [((), "new"), (("new",), "")]


def test_roll_odds_says_what_to_lock(gui, monkeypatch):
    app = gui.App()
    app._riven_kinds = {"Sobek": "Shotgun", "Boar": "Shotgun", "Furis": "Pistol"}
    monkeypatch.setattr(app, "_get_riven_kinds", lambda *a, **k: None)
    mine = a_roll("Sati-toxitis", "God")
    monkeypatch.setattr(gui.core, "rivens_you_have", lambda *a, **k: [mine])
    monkeypatch.setattr(gui.core, "can_rate_rivens", lambda sheet: True)
    row = lambda lock, shape, chance, each=7000, **more: {"lock": lock, "shape": shape, "chance": chance, "rolls": 1 / chance if chance else None, "kuva": each / chance if chance else None,
                                                          "worth": bool(lock) and chance > 0.2, **more}
    rows = [row(("Toxin", True), (3, 0), 0.32), row(("Multishot", True), (2, 1), 0.25), row(None, None, 0.039, 3500, way=45000, way_rolls=9), row(("Zoom", False), (2, 1), 0.05), row(("Magazine", True), (3, 0), 0)]
    goal = lambda rows, all_of_it: types.SimpleNamespace(rows=rows, plan=None, all=all_of_it, want="Good", splice=None, lock=0, done=lambda r: False, on=lambda r: {"do": "lock"})
    monkeypatch.setattr(app.odds, "get", lambda weapon, kind, want, splice=None, least=0, lock=0: {"Sobek": goal(rows, 45000), "Boar": None, "Furis": goal([row(None, None, 0, way=None)], None)}[weapon])
    app.go("Roll odds")
    page, says = app.roll_odds, lambda: (app.roll_odds.say.cget("text"), app.roll_odds.note.cget("text"))
    assert page.v_weapon.get() == "Sobek"                                                       # yours, without picking anything
    page.v_least.set("Good or better")
    page.v_riven.set("Any")
    page.show()
    # d, Jan 1: "don't even show non locked odds, just show the cheapest way"
    assert says()[0] == "About 45,000 Kuva and 9.0 rolls on average until a Sobek riven is Good or better: roll until it has Toxin or Multishot on a 2p1n or 3p, lock that and keep rolling."
    assert "A guess" in says()[1] and [gui.lock_name(x) for x in page.shown] == ["Toxin", "Multishot"] and len(page.tree.get_children()) == 2
    page.v_riven.set("Sobek Sati-toxitis")
    page.show()
    assert says()[0] == "Lock Multishot: about 25% of rolls are Good or better, that's 28,000 Kuva on average."
    assert [gui.lock_name(x) for x in page.shown] == ["Multishot"]          # only what's on it, for a riven like it
    mine = a_roll("Igni-hexalis", "Good")                                                       # you rerolled it and synced
    page.show()
    assert page.v_riven.get() == "Any" and list(page.mine) == ["Sobek Igni-hexalis"]
    page.v_weapon.set("boar")
    assert says()[0] == "Working it out…" and page.v_riven.get() == "Any"
    page.v_weapon.set("Furis")
    assert says()[0].startswith("There's nothing to say what a good roll is on Furis.") and not page.tree.get_children()
    page.v_weapon.set("Bo")
    page.show()
    assert says()[0] == "Pick a weapon."
    page.v_least.set("Top or better")
    page.keep()
    assert app.cfg["odds_get"] == "Top or better"


def test_what_to_lock_over_the_game(gui, monkeypatch):
    """d, Dec 26: the boxes say what to lock next, "but there will need to be logic behind it": "what negatives are acceptable, what grades are needed"."""
    R = gui.reliquary_rolls
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(gui.core, "_sales_of", lambda weapon: [])
    monkeypatch.setattr(gui.core, "riven_rolls", lambda: {})
    app = gui.App()
    app._riven_kinds = {"Sobek": "Shotgun"}
    app.go("Roll grades")
    app.b_roll_watch.cget("command")()
    w, page, odds, wish = app.roll_watch, app.roll_grades, app.roll_odds, {"pos": [["Multishot"], ["Crit Damage"], []], "neg": ["Zoom", "Impact", "Puncture", "Ammo Max", "Recoil"]}
    see = lambda *a, **k: (app.q.put(rolls_seen(w, *a, **k)), run_queue(app))
    good, bad = a_roll("Sati-toxitis", "Good", ("Multishot", "Heat", "Cold"), ("Impact",)), a_roll("Igni-hexalis", "Good", ("Multishot", "Heat", "Cold"), ("Impact",))
    bad["pos"][0]["grade"] = "C-"
    see("two", good, bad)
    assert not any("ock" in text.partition("For sale")[0] for text in said(w).values()) and page.lock_line(good) == ("", "")      # no sheet and nothing picked: nothing to go by
    app.cfg["odds_wishes"] = {"Sobek": wish}
    odds.v_least.set(gui.ODDS_PICK)
    made = {}
    monkeypatch.setattr(app.odds, "get", lambda weapon, kind, want, splice=None, least=0, lock=0: made.get((lock, want.shape)) or made.setdefault((lock, want.shape), R.Goal(R.Odds(weapon, kind, {}), want, splice, least, lock)))
    # d, Jan 1: "when there's no splice you can lock anything decent", Splice from is only for the halves of a splice
    assert app.v_lock.get() == "A or better" and page.half not in page.bar.items
    see("two", {**good}, {**bad, "mr": 13})
    assert {lock for lock, _shape in made} == {0.125}
    assert "Lock Multishot  \u00b7  about " in said(w)["old"] and "Lock \u2212Impact to keep 3p1n  \u00b7  about " in said(w)["new"]
    app.roll_odds.v_shape.set("Any")
    app.roll_odds.keep()
    assert "Lock Multishot  \u00b7  about " in said(w)["old"] and "Don't lock Multishot, it's only C-" in said(w)["new"] and app.cfg["odds_shape"] == "Any"
    assert "Target: ms, cd, -z/imp/punc/ammo/rec" in said(w)["old"] and "Target: ms, cd" in said(w)["new"]
    # d, Jan 1: "even if the grade is lower than I specified it should show that it's a stat I want"
    assert page.wanted(good) == page.wanted(bad) == {("Multishot", True), ("Impact", False)} and sum("want" in (o.get("tags") or ()) for _kind, _at, o in w.overs["new"].cv.items.values()) == 2
    line = lambda *a, grade="A-": gui.lock_short(app.odds.get("Sobek", "Shotgun", odds.want("Sobek", "Shotgun")[0], None, 0, app.lock_least()), {**(r := a_roll("X", "Good", *a)),
                                                 "pos": [{**x, "grade": grade} for x in r["pos"]]})
    assert line(("Heat", "Cold", "Magazine"), ("Impact",)) == ("Nothing to lock, reroll for MS or CD", "")
    assert line(("Multishot", "Crit Damage", "Heat"), ("Zoom",)) == ("Matches your target roll", "hit")
    assert line(("Multishot", "Crit Damage", "Heat"), ("Zoom",), grade="C") == ("Matches your target roll", "hit")
    assert line(("Multishot", "Crit Damage", "Heat"), ("Zoom",), grade="C-") == ("Matches your target, but Multishot is only C-", "low")
    see("two", good, None, warn=("new",))                                                            # nothing about one it can't read
    assert "ock Multishot" not in said(w)["new"] and "Lock Multishot" in said(w)["old"]
    say = gui.goal_say(app.odds.get("Sobek", "Shotgun", odds.want("Sobek", "Shotgun")[0], None, 0, app.lock_least()), bad, gui.ODDS_PICKED)
    assert say.startswith("Multishot is worth locking, but not when it's only C-. Reroll it until it has ") and "(C or better)" in say


def packs(w):
    """Keeps track of whether the fake widget is packed: [] = it isn't."""
    there = []
    w.pack, w.pack_forget, w.winfo_manager = lambda **k: there.append(1), there.clear, lambda: "pack" if there else ""
    return there


def test_a_kuva_budget(gui, monkeypatch, data_dir):
    """d, Dec 31, on a Kuva budget: "yes"."""
    typed = {"500k": 500_000, "1.5m": 1_500_000, "500,000": 500_000, "500": 500_000, "3500": 3500, " 2 M ": 2_000_000, "": None, "lots": None, "-5": None, "0": None}
    assert {text: gui.kuva_typed(text) for text in typed} == typed
    # what a roll took: a lock doubles it, the first ones are cheaper, and one it can't read the number of counts as a full one
    lock = lambda r, stat, text: {**r, "pos": [{**x, "text": text} if x["stat"] == stat else x for x in r["pos"]]}
    old, new = (lock(lock(a_roll(name, "Good", pos, (neg,), rolls=rolls), "Multishot", "+90.0% Multishot"), "Heat", f"+{rolls}% Heat")
                for name, pos, neg, rolls in (("A", ("Multishot", "Heat"), "Zoom", 40), ("B", ("Multishot", "Heat"), "Impact", 41)))
    assert gui.roll_cost(new, (old,)) == 7000 and gui.roll_cost(new, (new, old)) == 7000 and gui.roll_cost(new, ()) == gui.roll_cost(new, (None, {**old, "weapon": "Hek"})) == 3500
    free = lock(new, "Multishot", "+91.0% Multishot")
    assert gui.roll_cost(free, (old,)) == 3500 and gui.roll_cost({**free, "rolls": 1}, ({**old, "rolls": 0},)) == 900 and gui.roll_cost({**free, "rolls": 0}, ({**old, "rolls": 0},)) == 3500
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    app = gui.App()
    app._riven_kinds = {"Sobek": "Shotgun"}
    app.go("Roll grades")
    app.b_roll_watch.cget("command")()
    w, page = app.roll_watch, app.roll_grades
    line, button = packs(page.spent), packs(page.b_budget)
    see = lambda old, new: (app.q.put(rolls_seen(w, "two", old, new, fresh=[new])), run_queue(app))
    see(old, new)
    assert not app.cfg.get("kuva_budget") and "Kuva left" not in said(w)["old"] and not line          # none: nothing counts and nothing shows
    page.v_budget.set("20k")
    page.keep_budget()
    assert page.v_budget.get() == "20,000" and page.spent.cget("text") == "0 of 20,000 Kuva used. 20,000 left, good for 5 rolls." and line and not button
    see(new, lock(old, "Heat", "+44% Heat"))
    assert app.cfg["kuva_budget"] == {"most": 20_000, "used": 7000} and button
    assert "13,000 Kuva left  \u00b7  3 rolls" in said(w)["old"] and "13,000 Kuva left" in said(w)["new"]
    # the Kuva on the screen knows better than what it should cost
    kuva = lambda n, again=False: (app.q.put(("rolls", w, {"kuva": n, "again": again})), run_queue(app))
    kuva(50_000, True)
    see(old, lock(free, "Heat", "+45% Heat"))
    assert app.cfg["kuva_budget"]["used"] == 10_500
    kuva(49_100)
    assert app.cfg["kuva_budget"]["used"] == 7900 and "12,100 Kuva left" in said(w)["old"] and page.spent.cget("text").startswith("7,900 of 20,000")
    app.cfg["kuva_budget"]["used"] = 7000
    # how likely that's enough, from what's needed on average
    goal = types.SimpleNamespace(on=lambda r: {"do": "lock", "lock": ("Heat", True), "kuva": 13_000}, done=lambda r: False)
    monkeypatch.setattr(page, "goal", lambda r: (goal, "Good or better") if r else ("", ""))
    monkeypatch.setattr(gui, "goal_say", lambda *a: "")
    monkeypatch.setattr(gui, "lock_short", lambda *a: ("", ""))
    page.show()
    assert page.spent.cget("text") == "7,000 of 20,000 Kuva used. 13,000 left, good for 1 roll with a lock. About 65% chance that's enough."
    page.v_budget.set("9k")
    page.keep_budget()
    assert page.spent.cget("text") == "Kuva budget used up, 2,000 left" and app.cfg["kuva_budget"]["used"] == 7000
    page.v_budget.set("nope")
    page.keep_budget()
    assert page.v_budget.get() == "9,000"
    page.keep_budget(again=True)
    assert app.cfg["kuva_budget"] == {"most": 9000, "used": 0} == core.load_settings()["gui"]["kuva_budget"]
    page.v_budget.set("")
    page.keep_budget()
    assert page.budget() is None and not line and not button and "Kuva left" not in said(w)["old"]


def test_for_sale_rows_are_short(gui, monkeypatch):
    """d, Dec 28: "try to condense the for sale section to make it less crowded": the price, the grades under your stats' short names ("since it only gives the grades I can't tell"), and the negative when it's another one."""
    monkeypatch.setattr(gui, "text_width", lambda _cv, text, _font: 6 * len(text))
    look = gui.roll_look(gui.PALETTES["dark"], "#15181f", "#ffffff", "#aaaaaa", "#888888")
    s = lambda stat, grade: {"stat": stat, "grade": grade}
    ad = lambda n, neg: {"id": n, "price": 80, "ts": time.time() - 3 * 86400, "same": not n, "pos": [s("Multishot", "S"), s("Heat", "A-")], "neg": neg}
    ads = [ad(0, [s("Zoom", "B")]), ad(1, [s("Recoil", "B")]), ad(2, []), ad(3, [])]

    def texts(wide, found=ads):
        cv = DrawnOn()
        gui.draw_for_sale(cv, look, 0, 0, wide, {"pos": [s("Heat", "B"), s("Multishot", "B")]}, found)
        return [k["text"] for name, _a, k in cv.drawn if name == "create_text"]
    assert texts(262) == ["For sale now", "3 of 4", "HEAT", "MS", "80p", "A\u2212", "S", "identical", "80p", "A\u2212", "S", "\u2212Recoil", "80p", "A\u2212", "S", "no negative"]
    assert "3 d" in texts(400) and texts(262, [])[1] == "none" and texts(262, ads[:2])[1] == ""                   # how old it is only with room, on the page


def test_what_to_lock_is_never_cut_off(gui, monkeypatch):
    """d, Dec 28: "the riven grade boxes are a bit too wide". Narrower, so the line gets shorter in words, and the stat stays whole."""
    monkeypatch.setattr(gui, "text_width", lambda cv, text, font: 6 * len(text))
    fit = lambda text, letters: gui.lock_fits(None, text, 9, 6 * letters)[0]
    long = "Lock Multishot  \u00b7  about 270,000 Kuva to go"
    assert fit(long, 50) == long and fit(long, 42) == "Lock Multishot  \u00b7  about 270,000 Kuva" and fit(long, 35) == "Lock Multishot  \u00b7  270,000 Kuva" and fit(long, 20) == "Lock Multishot"
    assert fit("Matches your target, but Multishot is only C", 40) == "Your target, but Multishot is only C"


def test_it_says_what_to_lock_to_keep_the_shape(gui, monkeypatch):
    """d, Dec 28, about this Kohm: "this is saying nothing to lock, even though I want a 3p1n in the end. It should tell me to lock something to keep it a 3p1n"."""
    R = gui.reliquary_rolls
    monkeypatch.setattr(gui.core, "_sales_of", lambda weapon: [])
    monkeypatch.setattr(gui.core, "riven_rolls", lambda: {})
    kohm = a_roll("Hera-lexipha", "Unclear", ("Zoom", "Heat", "Punch Through"), ("Corpus",))
    app = gui.App()
    app._riven_kinds = {"Sobek": "Shotgun"}
    odds = app.roll_odds
    odds.v_least.set(gui.ODDS_PICK)
    app.cfg["odds_wishes"] = {"Sobek": {"pos": [["Multishot"], ["Crit Damage"], []], "neg": []}}
    assert odds.v_shape.get() == "3p1n"

    def says(r, shape="3p1n", wish=None):
        app.cfg["odds_wishes"] = {"Sobek": wish or {"pos": [["Multishot"], ["Crit Damage"], []], "neg": []}}
        odds.v_shape.set(shape)
        want, called = odds.want("Sobek", "Shotgun")
        goal = R.Goal(R.Odds("Sobek", "Shotgun", {}), want, None, 0, 0.425)
        return gui.lock_short(goal, r)[0], gui.goal_say(goal, r, called), goal
    short, long, _goal = says(kohm)
    assert short.startswith("Lock \u2212Corpus to keep 3p1n  \u00b7  about ") and long.startswith("Lock \u2212Corpus to keep it a 3p1n, and switch the lock when it gets ")
    assert "Multishot" in long and "Crit Damage" in long and "(B or better)" in long
    assert says(kohm, "Any")[0] == "Nothing to lock, reroll for MS or CD"
    assert says({**kohm, "neg": []})[0] == "Nothing to lock, reroll for a 3p1n" and "Reroll it until it's a 3p1n." in says({**kohm, "neg": []})[1]
    three = {**kohm, "neg": []}
    assert " to keep 3p  " in says(three, "3p")[0] and "\u2212" not in says(three, "3p")[0]                    # no negative on that one: a positive keeps it
    assert says(a_roll("X", "Good", ("Multishot", "Crit Damage", "Heat"), ()))[0] == "Nothing to lock, reroll for a 3p1n" or "Lock" not in says(three)[0]
    assert says(a_roll("X", "Good", ("Multishot", "Crit Damage", "Heat"), ("Zoom",)))[0] == "Matches your target roll"
    assert says(a_roll("X", "Good", ("Multishot", "Cold", "Heat"), ("Zoom",)))[0].startswith("Lock Multishot  ")          # a stat you want goes first
    none = {"pos": [["Multishot"], ["Crit Damage"], []], "neg": [R.Wish.NO_NEG]}
    assert says(kohm, "3p1n", none)[2].want.shape is None                                                # no negative at all can't be a 3p1n: then what you picked goes first


def test_your_target_roll_goes_before_the_rating(gui, monkeypatch):
    """d, Dec 26: "Target stats should override everything", "Add the sound and the green border"."""
    R = gui.reliquary_rolls
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(gui.core, "_sales_of", lambda weapon: [])
    monkeypatch.setattr(gui.core, "riven_rolls", lambda: {})
    played = []
    monkeypatch.setattr(gui, "play_sound", lambda name, loud=None: played.append(name))
    app = gui.App()
    app._riven_kinds = {"Sobek": "Shotgun"}
    app.go("Roll grades")
    app.b_roll_watch.cget("command")()
    w, page, odds, made = app.roll_watch, app.roll_grades, app.roll_odds, {}
    app.cfg["odds_wishes"] = {"Sobek": {"pos": [["Multishot"], ["Crit Damage"], []], "neg": ["Zoom", "Impact", "Puncture", "Ammo Max", "Recoil"]}}
    ready = [True]
    odds.v_least.set("Good or better")
    monkeypatch.setattr(app.odds, "get", lambda weapon, kind, want, splice=None, least=0, lock=0: ready[0] and (
        made.get((want, lock)) or made.setdefault((want, lock), R.Goal(R.Odds(weapon, kind, {}), want, splice, least, lock))) or None)

    def see(old, new):
        app.q.put(rolls_seen(w, "two", old, new, fresh=[new]))
        run_queue(app)
        return page.better()[0], {slot: next((t for t in ("TAKE IT", "KEEP IT") if t in text), "") for slot, text in said(w).items()}, [w.overs[slot].hit for slot in ("old", "new")]
    graded = lambda r, how, grade: {**r, "pos": [{**x, "how": how, "grade": grade} for x in r["pos"]]}
    hit = a_roll("Sati-toxitis", "Trash?", ("Multishot", "Crit Damage", "Heat"), ("Zoom",))
    god, half = a_roll("Igni-hexalis", "God", ("Damage", "Heat", "Cold"), ("Impact",), past=(900,)), a_roll("Acri-visitox", "Trash?", ("Multishot", "Heat", "Cold"), ("Impact",))
    assert see(god, hit) == ("old", {"old": "KEEP IT", "new": ""}, [0, 0]) and played == []           # no roll picked: the rating
    odds.v_least.set(gui.ODDS_PICK)
    assert see(god, hit) == ("new", {"old": "", "new": "TAKE IT"}, [0, 2]) and played == ["Double ding"]
    assert "Matches your target roll" in said(w)["new"] and page.says()[0] == "The new one is better: it matches your target roll."
    assert see(hit, god) == ("old", {"old": "KEEP IT", "new": ""}, [2, 0]) and played == ["Double ding"]          # only a new one makes a sound
    low = graded(hit, 0.1, "C-")
    either = R.Wish([["Multishot"], ["Heat", "Cold"]], [])                                          # one of these: the better one counts
    some = lambda ms, heat, cold: {"pos": [{"stat": s, "how": how, "grade": ""} for s, how in (("Multishot", ms), ("Heat", heat), ("Cold", cold))], "neg": []}
    assert [R.on_target(either, some(*hows), 0.425) for hows in ((0.8, 0.1, 0.6), (0.8, 0.1, 0.2), (0.1, 0.8, 0.8))] == [2, 1, 1] and R.on_target("Good", some(1, 1, 1), 0) == 0
    assert [x["stat"] for x in either.wanted(some(0.8, 0.1, 0.6))] == ["Multishot", "Cold"]
    assert see(god, low)[::2] == ("new", [0, 1]) and "Matches your target, but Multishot is only C-" in said(w)["new"] and len(played) == 2          # still the target
    assert see(hit, low)[::2] == ("old", [2, 1]) and page.better()[1] == "better grades on your target stats"
    assert see(hit, graded(hit, 0.95, "S"))[0] == "new"                                             # both are: the better grades
    other = a_roll("Hexa-critacan", "Unclear", ("Damage", "Heat", "Cold"), ("Impact",), past=(50,))
    assert see(other, half)[::2] == ("new", [0, 0]) and page.better()[1].startswith("less Kuva")     # neither is: closer to it
    assert see(half, other)[0] == "old" and see(god, half)[0] == "old" and see(half, god)[0] == "new"          # but a good roll isn't thrown away for that
    assert see({**other, "past": []}, other)[0] == "new"                                            # nothing to lock on either: what it sold for
    ready[0] = False
    assert see(other, half)[0] == "" and see(god, hit)[0] == "new"                                     # it doesn't say one and then the other
    app.cfg["roll_sounds"] = {"target": {"on": False}}
    many = len(played)
    see(god, hit)
    assert len(played) == many


def test_a_high_offer_for_a_riven_never_means_a_maxed_one(gui):
    """d, Dec 26, about a high offer that names no rank meaning a maxed one: "Yes for regular mods. No for rivens"."""
    tw = types.SimpleNamespace(buy_prices={"x": (10, 100)}, book=types.SimpleNamespace(unranked=lambda slug: 2), clock=0)
    want = lambda group, offer: {"slug": "x", "kind": "item", "group": group, "offer": offer, "rank": None, "first": 0}
    meant = lambda *a: gui.TradeWatch._rank_meant(tw, want(*a))
    assert meant("mods", 90) == "max" and meant("mods", 12) == 0 and meant("rivens", 90) == 0
    tw.buy_prices, tw.book = {}, types.SimpleNamespace(unranked=lambda slug: 0)
    assert gui.TradeWatch._price_tells(tw, want("mods", 90)) and not gui.TradeWatch._price_tells(tw, want("rivens", 90))


def test_the_stats_you_want_are_picked_on_roll_grades(gui, monkeypatch):
    """d, Dec 28: "how do i choose the stats I want to roll for? this should ideally be in the same tab", and "i want to be able to choose any riven stats"."""
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(gui.core, "rivens_you_have", lambda *a, **k: [])
    app = gui.App()
    app._riven_kinds = {"Sobek": "Shotgun", "Boar": "Shotgun"}
    app.go("Roll grades")
    page, odds = app.roll_grades, app.roll_odds
    odds.v_shape.set("Any")                                                                          # (these two are a 2p1n)
    rows = lambda: {key: stats for key, _name, stats, _more, _note in page.wish_rows.rows}
    assert odds.v_least.get() == gui.ODDS_PICK                                                       # d: "it should default to a custom riven stat"
    assert not page.wishing and page.goes.cget("text") == "Pick a weapon."
    app.b_roll_watch.cget("command")()
    old, new = a_roll("Igni-hexalis", "Good", pos=("Heat", "Zoom")), a_roll("Sati-toxitis", "Unclear", pos=("Multishot", "Crit Damage"))
    app.q.put(rolls_seen(app.roll_watch, "two", old, new))
    run_queue(app)
    assert odds.v_weapon.get() == "Sobek" and page.wishing and rows()["must"] == [] and "Good or better" in page.goes.cget("text")
    assert "KEEP IT" in said(app.roll_watch)["old"]                                                  # by the rating
    odds.v_least.set("Top or better")
    odds.keep()
    assert "goes by the rating, Top or better." in page.goes.cget("text")
    page.pick_stats("must")
    assert odds.v_least.get() == gui.ODDS_PICK and set(odds.wish_dlg.ticks) >= set(gui.reliquary_rolls._ALWAYS["gun"])          # every stat there is
    for stat in ("Multishot", "Crit Damage"):
        odds.wish_dlg.ticks[stat].set(True)
        odds.wish_dlg.keep()
    odds.wish_dlg.close()
    assert rows()["must"] == ["Multishot", "Crit Damage"] == odds.wish_rows.rows[0][2] and "your target" in page.goes.cget("text")
    assert "TAKE IT" in said(app.roll_watch)["new"] and "KEEP IT" not in said(app.roll_watch)["old"]          # right away, also over the game
    page.wish_rows.drop("must", "Crit Damage")
    assert rows()["must"] == ["Multishot"]
    odds.v_least.set("Good or better")                                                               # back to the rating: what you picked is kept
    odds.keep()
    assert rows()["must"] == [] and odds.v_line.get() == "" and "KEEP IT" in said(app.roll_watch)["old"] and odds.wish("Sobek")["pos"][0] == ["Multishot"]
    odds.v_line.set("ms, cd")                                                                        # typing does it too
    odds.read_line()
    odds.v_line.set("ms, banana")
    odds.read_line()
    assert "banana" in page.goes.cget("text") and rows()["must"] == ["Multishot", "Crit Damage"]                       # it says so, and what you had stays
    odds.v_line.set("ms, cd")
    odds.read_line()
    assert odds.v_least.get() == gui.ODDS_PICK == app.cfg["odds_get"] and rows()["must"] == ["Multishot", "Crit Damage"] and odds.v_line.get() == "ms, cd"
    odds.v_weapon.set("Boar")                                                                        # another weapon than the one on screen: it doesn't jump back
    app.q.put(rolls_seen(app.roll_watch, "two", old, new))
    run_queue(app)
    assert odds.v_weapon.get() == "Boar"
    # the list of rolls is folded until you click it
    assert page.lbl_rolls.cget("text") == "\u25b8  Rolls since you started" and not app.cfg.get("rolls_open")
    page.open_rolls(True)
    assert page.lbl_rolls.cget("text").startswith("\u25be") and app.cfg["rolls_open"]
    # a stat the weapon can't have isn't there, and it says so
    monkeypatch.setattr(gui.reliquary_rolls, "pool", lambda weapon, kind: ([s for s in gui.reliquary_rolls._ALWAYS["gun"] if s not in ("Slash", "Zoom")], ["Recoil"]))
    assert gui.reliquary_rolls.never_on("Boar", "Shotgun") == ["Zoom", "Slash"]
    page.pick_stats("must")
    assert "Slash" not in odds.wish_dlg.ticks
    odds.wish_dlg.close()


def test_odds_of_a_roll_you_pick(gui, monkeypatch):
    app, asked = gui.App(), []
    W = gui.reliquary_rolls.Wish
    app._riven_kinds = {"Sobek": "Shotgun", "Boar": "Shotgun", "Nikana": "Melee"}
    monkeypatch.setattr(app, "_get_riven_kinds", lambda *a, **k: None)
    mine = a_roll("Sati-toxitis", "God", ("Multishot", "Gas"), ("Zoom",))
    monkeypatch.setattr(gui.core, "rivens_you_have", lambda *a, **k: [mine])
    monkeypatch.setattr(gui.core, "riven_rolls", lambda: {})
    monkeypatch.setattr(gui.core, "can_rate_rivens", lambda sheet: False)                           # that's only needed for the ratings
    free = {"lock": None, "shape": None, "chance": 0.0001, "rolls": 10000, "kuva": 35e6, "worth": False, "way": 2.1e6, "way_rolls": 310}
    rows = [{"lock": ("Multishot", True), "shape": (3, 1), "chance": 0.0035, "rolls": 285.7, "kuva": 2e6, "worth": True}, free]
    monkeypatch.setattr(app.odds, "get", lambda weapon, kind, want, splice=None, least=0, lock=0: asked.append((weapon, want, splice)) or types.SimpleNamespace(want=want,
        rows=rows, plan=None, all=rows[-1]["way"], splice=splice, lock=0, done=lambda r: False, on=lambda r: {"do": "lock"}))
    app.roll_odds.v_least.set("Good or better")
    app.go("Roll odds")
    page, says = app.roll_odds, lambda: app.roll_odds.say.cget("text")
    page.v_shape.set("Any")
    assert not page.wishing and says().startswith("First it has to know")
    page.v_weapon.set("Sobek")
    page.v_riven.set("Any")
    page.v_least.set(gui.ODDS_PICK)
    page.keep()
    rows_now = lambda: {key: stats for key, _name, stats, _more, _note in page.wish_rows.rows}
    can_add = lambda: [key for key, _name, _stats, more, _note in page.wish_rows.rows if more]
    assert page.wishing and says() == "Say which roll you want." and rows_now() == {"must": [], "some0": [], "neg": []} and not asked and "harmless" in page.wish_rows.rows[-1][4]
    for row, names in (("must", ["Multishot", "Fire Rate"]), ("some0", ["Status Chance", "Status Duration", "Crit Damage"]), ("neg", [W.HARMLESS])):          # with + Add
        page.wish_rows.pick(row)
        dlg = page.wish_dlg
        assert ("Gas" in dlg.ticks) == (row == "must") and (W.HARMLESS in dlg.ticks) == (row == "neg") and ("Toxin" in dlg.ticks) == (row != "neg")
        for name in names:
            dlg.ticks[name].set(True)
            dlg.keep()
            assert page.wish("Sobek")["neg"] == [W.HARMLESS]                                        # from the first one on, without saying it
        dlg.close()
    assert rows_now() == {"must": ["Multishot", "Fire Rate"], "some0": ["Status Chance", "Status Duration", "Crit Damage"], "neg": [W.HARMLESS]} and can_add() == ["some0", "neg"]
    assert page.v_line.get() == "ms, fr, sc/sd/cd, -harmless"                                       # the line says the same
    want = W([["Multishot"], ["Fire Rate"], ["Status Chance", "Status Duration", "Crit Damage"]], [W.HARMLESS], gui.core.riven_harmless("Sobek", "Shotgun", {}))
    assert asked[-1] == ("Sobek", want, None) and "Zoom" in want.harmless and app.cfg["odds_wishes"]["Sobek"]["pos"][0] == ["Multishot"]
    assert says() == ("About 2,100,000 Kuva and 310 rolls on average until a Sobek riven is what you picked: roll until it has Multishot on a 3p1n, "
                      "lock that and keep rolling.")
    page.v_riven.set("Sobek Sati-toxitis")                                                          # a riven with a splice: that one stays by itself
    page.show()
    assert asked[-1][2] == ("Gas", (2, 1)) and says().startswith("Gas stays by itself, so you can lock one more. ")
    page.pick_stats("must")
    page.wish_dlg.ticks["Fire Rate"].set(False)
    page.wish_dlg.ticks["Gas"].set(True)
    page.wish_dlg.keep()
    assert page.v_line.get() == "ms, gas, sc/sd/cd, -harmless" and page.wish_dlg.boxes["Viral"].cget("state") == "disabled"               # one splice a riven
    page.wish_dlg.close()
    page.v_line.set("ms, fr, sc/sd/cd, -harmless")
    page.read_line()
    page.v_weapon.set("Boar")                                                                       # another weapon starts with the same roll...
    assert page.wish("Boar") == app.cfg["odds_wishes"]["Sobek"] and "Boar" not in app.cfg["odds_wishes"] and asked[-1][0] == "Boar"
    page.v_weapon.set("Nikana")                                                                     # ...unless it can't have that
    assert says() == "Say which roll you want." and page.v_line.get() == ""
    assert page.want("Nikana", "Melee") == ("Good", "Good or better") and page.want("Sobek", "Shotgun") == (want, gui.ODDS_PICKED)          # what Roll grades goes by
    page.v_weapon.set("Sobek")
    page.pick_stats("neg")
    page.wish_dlg.clear()
    page.wish_dlg.close()
    assert page.wish("Sobek")["neg"] == [] and rows_now()["neg"] == [] and page.v_line.get() == "ms, fr, sc/sd/cd, -any"
    page.wish_rows.drop("some0", "Crit Damage")                                                     # the cross on a stat
    page.wish_rows.drop("some0", "Status Chance")
    assert rows_now() == {"must": ["Multishot", "Fire Rate", "Status Duration"], "some0": [], "neg": []} and can_add() == ["neg"]
    page.v_line.set("MS>CD  fr -z")                                                                 # typed, like on the sheet
    page.read_line()
    assert page.wish("Sobek") == {"pos": [["Multishot", "Crit Damage"], ["Fire Rate"], []], "neg": ["Zoom"]} and page.v_line.get() == "MS>CD  fr -z"          # (as you typed it)
    assert rows_now() == {"must": ["Fire Rate"], "some0": ["Multishot", "Crit Damage"], "some1": [], "neg": ["Zoom"]}
    page.v_line.set("ms, frr")
    page.read_line()
    assert "frr" in page.lbl_line.cget("text") and page.wish("Sobek")["neg"] == ["Zoom"]             # nothing changes until it makes sense
    page.show()
    assert page.v_line.get() == "ms, frr" and "frr" in page.lbl_line.cget("text")
    page.wish_rows.drop("neg", "Zoom")
    assert page.v_line.get() == "fr, ms/cd, -any" and not page.lbl_line.cget("text")
    rows[:] = [{**free, "chance": 0, "rolls": None, "kuva": None, "way": None}]
    page.show()
    assert says() == "A Sobek riven can't roll that." and not page.tree.get_children()
    page.v_least.set("Good or better")
    page.keep()
    assert not page.wishing


def wait_for_odds(app):
    while app.odds.thread is not None:
        t = app.odds.thread
        if t is not None:
            t.join(10)
    run_queue(app)


def test_roll_odds_plans_a_splice(gui, monkeypatch):
    """d, Dec 26: "add 1, 2, 3": how to get to a roll with a splice in it, step by step."""
    app = gui.App()
    app._riven_kinds = {"Sobek": "Shotgun"}
    for name, does in (("riven_rolls", lambda: {}), ("_sales_of", lambda weapon: []), ("rivens_you_have", lambda *a, **k: [half])):
        monkeypatch.setattr(gui.core, name, does)
    monkeypatch.setattr(app, "_get_riven_kinds", lambda *a, **k: None)
    half = a_roll("Igni-visitox", "Unclear", ("Heat", "Damage", "Cold"), ("Zoom",))
    app.go("Roll odds")
    page, says = app.roll_odds, lambda: app.roll_odds.say.cget("text")
    page.v_weapon.set("Sobek")
    page.v_riven.set("Any")
    page.v_least.set(gui.ODDS_PICK)
    page.keep()
    page.v_line.set("gas, ms, -z")
    page.read_line()
    wait_for_odds(app)
    assert says().startswith("About ") and says().endswith("and one Riven Splicer. Gas is made of Heat + Toxin.")
    assert [s["do"] for s in page.steps.steps][-2:] == ["Splice them into Gas", "Roll until it has Multishot + Zoom as the negative"] and page.half in page.bar.items
    app.v_lock.set("Any")
    app._lock_picked()
    wait_for_odds(app)
    page.v_riven.set("Sobek Igni-visitox")
    page.show()
    assert says().startswith("Lock Heat, roll until it has Toxin too, then splice them into Gas: about ") and len(page.steps.steps) == 3
    app.v_lock.set("A or better")                                                                # its Heat is an A-
    app._lock_picked()
    wait_for_odds(app)
    assert app.cfg["lock_least"] == "A or better" and page.least(page.want("Sobek", "Shotgun")[0]) > 0.5
    page.v_line.set("ms, cd")
    page.read_line()
    wait_for_odds(app)
    assert not page.steps.steps and page.half not in page.bar.items and page.tree.get_children()


def test_the_best_rolls_to_pick_from(gui, monkeypatch):
    """d, Jan 1: "make it easier to select a roll to go for"."""
    rolls, H = gui.reliquary_rolls, gui.reliquary_rolls.Wish.HARMLESS
    sheet = {"weapons": {"Sobek": [{"pos": ["MS", "FR", "NONE / CD / DMG"], "neg": "Z", "note": "Cyte rolls"}, {"pos": ["MS", "CD", "COR / VIR > CC / MS"], "neg": "Z", "note": ""}]}}
    monkeypatch.setattr(gui.core, "_sales_of", lambda weapon: [])
    monkeypatch.setattr(gui.core, "riven_rolls", lambda: sheet)
    monkeypatch.setattr(gui.core, "rivens_you_have", lambda *a, **k: [])
    got = gui.ready_rolls("Sobek", "Shotgun")
    assert [gui.ready_text(*x) for x in got] == ["Cyte: MS + FR + CD/DMG", "MS + CD + COR", "MS + CD + CC"]                # the splice too, and a stat is never in there twice
    assert all(rolls.read_wish(rolls.wish_text(wish), "Sobek", "Shotgun")[0] and wish["neg"] == [H] for _title, wish in got)
    app = gui.App()
    app._riven_kinds = {"Sobek": "Shotgun"}
    monkeypatch.setattr(app, "_get_riven_kinds", lambda *a, **k: None)
    monkeypatch.setattr(app.odds, "get", lambda *a, **k: None)
    app.go("Roll odds")
    page = app.roll_odds
    page.v_weapon.set("Sobek")
    page.v_least.set("Good or better")
    page.keep()
    page.wish_rows.ready[2][2]()
    assert page.v_least.get() == app.cfg["odds_get"] == gui.ODDS_PICK and page.wish("Sobek")["pos"] == [["Multishot"], ["Crit Damage"], ["Crit Chance"]]
    assert [on for _text, on, _does in page.wish_rows.ready] == [False, False, True] == [on for _text, on, _does in app.roll_grades.wish_rows.ready] and page.v_line.get() == "ms, cd, cc, -harmless"


def test_the_weapon_youre_rerolling_fills_itself_in(gui, monkeypatch):
    """d, Jan 1: "autofill the weapon I'm currently rolling if possible"."""
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    for name, does in (("riven_rolls", lambda: {}), ("_sales_of", lambda weapon: []), ("rivens_you_have", lambda *a, **k: [])):
        monkeypatch.setattr(gui.core, name, does)
    app, clock = gui.App(), [1000.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: clock[0])
    app._riven_kinds = {"Sobek": "Shotgun", "Boar": "Shotgun"}
    monkeypatch.setattr(app, "_get_riven_kinds", lambda *a, **k: None)
    monkeypatch.setattr(app.odds, "get", lambda *a, **k: None)
    app.go("Roll odds")
    page = app.roll_odds
    page.v_weapon.set("Boar")
    assert "Turn on the eye" in page.note.cget("text")
    app.b_roll_watch.cget("command")()
    w, see = app.roll_watch, lambda *a, **k: (app.q.put(rolls_seen(app.roll_watch, *a, **k)), run_queue(app))
    one, two = a_roll("Sati-toxitis", "Good", ("Multishot", "Heat", "Cold"), ("Impact",)), a_roll("Igni-hexalis", "Good", ("Multishot", "Heat", "Cold"), ("Impact",))
    see("one", one, None)
    assert (page.v_weapon.get(), page.v_riven.get()) == ("Sobek", one["name"]) and "Turn on the eye" not in page.note.cget("text")
    see("one", two, None)
    assert page.v_riven.get() == two["name"]                                                        # it goes along with every roll
    page.v_weapon.set("Boar")
    see("two", two, one)
    assert page.v_weapon.get() == "Boar"                                                            # yours stays while you're rerolling the same one
    see("", None, None, there=False)
    clock[0] += 30
    see("one", one, None)
    assert page.v_weapon.get() == "Boar"
    see("", None, None, there=False)
    clock[0] += 90
    see("one", one, None)
    assert page.v_weapon.get() == "Sobek" and w is app.roll_watch                                    # back after a while: a new start


def test_a_list_opens_while_you_type_a_weapon(gui):
    """d, Jan 1: "make it easier to search for weapons, autocomplete/filter results"."""
    names = ["Akbolto", "Boar", "Boltor", "Bo", "Dual Coda Torxica", "Tonkor", "Torid", "Vinquibus (Melee)"]
    assert gui.like_names("bo", names) == ["Bo", "Boar", "Boltor", "Akbolto"] and gui.like_names("tor dual", names) == ["Dual Coda Torxica"]
    assert gui.like_names("vinq mel", names) == ["Vinquibus (Melee)"] and gui.like_names("xyz", names) == []
    cb, var = gui.ttk.Combobox(None), gui.tk.StringVar(value="Boar")
    x, key = gui.NameList(cb, var, lambda: names, back=True), lambda k: cb._binds[k](types.SimpleNamespace(y=0))

    def type_it(text):
        key("<FocusIn>")
        var.set(text)
        key("<KeyRelease>")
    type_it("to")
    assert x.box.lines == ["Tonkor", "Torid", "Dual Coda Torxica", "Boltor", "Akbolto"][:3] + ["Akbolto", "Boltor"] and x.box.placed and x.box.picked == 0
    assert key("<Down>") == "break" and x.box.picked == 1 and key("<Return>") == "break"
    assert var.get() == "Torid" and not x.box.placed
    key("<KeyRelease>")                                                                             # (Enter goes up again)
    assert not x.box.placed
    type_it("bol")
    key("<FocusOut>")
    assert var.get() == "Torid" and not x.box.placed                                                # half typed: the one that was there
    type_it("boltor")
    assert not x.box.placed and key("<Down>") is None                                                # all of it is there already


def test_find_a_riven_to_start_from(gui, monkeypatch):
    app = gui.App()
    app._riven_kinds = {"Sobek": "Shotgun"}
    for name, does in (("riven_rolls", lambda: {}), ("_sales_of", lambda weapon: []), ("rivens_you_have", lambda *a, **k: []), ("load_riven_lows", lambda: {"Sobek": {"low": 40}})):
        monkeypatch.setattr(gui.core, name, does)
    monkeypatch.setattr(app, "_get_riven_kinds", lambda *a, **k: None)
    now, copied, opened, asked = time.time(), [], [], []
    ad = lambda n, price, pos, neg=("Impact",), status="offline", days=1, **more: {**a_roll(n, "", pos, neg), "id": n, "price": price, "seller": "Tenno", "status": status,
                                                                                   "ts": now - days * 86400, **more}
    ads = [ad("cheap", 30, ("Cold", "Heat", "Magazine"), ("Zoom",)), ad("ms", 50, ("Multishot", "Cold", "Heat"), status="ingame"), ad("later", 60, ("Multishot", "Cold", "Heat")),
           ad("old", 70, ("Multishot", "Cold", "Heat"), days=200), ad("done", 90, ("Multishot", "Crit Damage"), ("Zoom",))]

    def fetch(weapon, kind, searches, platform, me, progress):
        asked.append(searches)
        progress(0, len(searches))
        if len(asked) == 3:
            raise RuntimeError("warframe.market didn't answer. Try again in a minute.")
        return ads
    monkeypatch.setattr(gui.core, "fetch_riven_finds", fetch)
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    monkeypatch.setattr(app, "_copy", lambda text, what: copied.append(text))
    app.go("Find a riven")
    page, says = app.find_riven, lambda: app.find_riven.say.cget("text")
    odds = app.roll_odds
    odds.v_weapon.set("Sobek")
    odds.v_shape.set("Any")
    odds.v_least.set(gui.ODDS_PICK)
    odds.keep()
    assert says() == "Say which roll you want." and app.b_find.cget("state") == "disabled"
    odds.v_line.set("ms, cd, -any")                                                              # the same line as on Roll odds
    odds.read_line()
    wait_for_odds(app)
    assert says() == "Press Search for Sobek rivens with Multishot or Crit Damage." and app.b_find.cget("state") == "normal"

    def search():
        page.search()
        for t in threading.enumerate():
            if t.name == "Find a riven":
                t.join(10)
        run_queue(app)
    search()
    kids = page.tree.get_children()
    assert asked == [[(("Multishot",), ()), (("Crit Damage",), ())]] and says() == "3 rivens for sale that get you closer, from 50p."
    assert set(page.rows) == {"ms", "later", "done"} and len(kids) == 3 and "40p" in page.note.cget("text") and "1 more" in page.note.cget("text")          # (the old one's hidden)
    assert page.tree.set("ms", "do") == "Lock Multishot (A-)" and page.tree.set("done", "do") == "Nothing, that's the roll" and page.tree.set("done", "kuva") == "0"
    assert "good" in page.tree.item("ms", "tags") and "good" not in page.tree.item("later", "tags") and "good" in page.tree.item("done", "tags")             # nothing cheaper gets closer
    page.tree.selection_set("ms")
    page.picked()
    page.copy()
    page.show_there()
    assert copied == ['/w Tenno Hi! I want to buy: "Sobek ms riven" for 50 platinum. (warframe.market)'] and opened == ["https://warframe.market/auction/ms"]
    page.v_now.set(True)
    page.keep()
    assert set(page.rows) == {"ms"} and app.cfg["find_now"]
    page.v_now.set(False)
    page.v_grade.set("A or better")
    page.keep()
    assert set(page.rows) == {"done"}
    page.v_grade.set("Any")
    page.keep()
    # nothing that saves much: why, not just 0
    found = page.found["rows"]
    page.found.update(rows=[r for r in found if r["id"] != "done"], at=1)
    page.LESS = 0.999
    page.show()
    assert says() == "4 for sale with a stat you want, but they barely save you any Kuva."
    assert "The most one saves you is about" in page.note.cget("text") and not page.rows
    page.found.update(rows=[], at=2)
    page.show()
    assert says() == "0 rivens for sale that get you closer." and not page.rows
    page.found.update(rows=found, at=3)
    page.LESS = 0.05
    page.show()
    odds.v_line.set("gas, ms, -z")                                                               # another roll: other rivens
    odds.read_line()
    wait_for_odds(app)
    assert says() == "Press Search for Sobek rivens with Gas, Heat + Toxin, Heat or Toxin." and not page.rows
    search()
    assert {i: page.tree.set(i, "do") for i in page.rows}["ms"] == "Lock Heat (A-)"
    app.go("Roll odds")
    app.find_riven.open()                                                                        # from its button: it looks right away
    for t in threading.enumerate():
        if t.name == "Find a riven":
            t.join(10)
    run_queue(app)
    assert app._page() == "Find a riven" and len(asked) == 3 and says().startswith("warframe.market didn't answer") and not page.busy
    assert gui.halves([(("Gas",), ()), ((), ("Zoom",))]) == "Gas or \u2212Zoom"
    # Search, and another weapon before the odds are there: it doesn't look for that one by itself
    app._riven_kinds = {"Sobek": "Shotgun", "Hek": "Shotgun"}
    odds.set_kinds()
    get = app.odds.get
    monkeypatch.setattr(app.odds, "get", lambda *a, **k: None)
    page.search()
    assert page.waiting == "Sobek"
    monkeypatch.setattr(app.odds, "get", get)
    odds.v_weapon.set("Hek")
    wait_for_odds(app)
    assert not page.waiting and not page.busy and len(asked) == 3


def test_what_to_roll(gui, monkeypatch):
    """d, Dec 31: "i want to know what the god rolls sell for. so i can decide which rivens i want to roll and sell"."""
    core, opened, worked = gui.core, [], []
    weeks = lambda median, average, spread, most, trades: [(20815, median, average, spread, most, trades)]
    monkeypatch.setattr(core, "riven_rolled_saved", lambda: (20815, {"magistar": weeks(500, 667, 550, 5666, 990), "hek": weeks(60, 100, 90, 900, 22), "torid": weeks(390, 528, 440, 3200, 1380)}))
    monkeypatch.setattr(core, "rivens_you_have", lambda *a, **k: [{**a_roll("Sati-toxitis", "God"), "weapon": "Hek"}])
    monkeypatch.setattr(core, "can_rate_rivens", lambda sheet: True)
    monkeypatch.setattr(core, "riven_god_sales", lambda weapon, *a: [(20801, 550)] if weapon == "Magistar" else [])
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    costs = {"Magistar": {"rolls": 15, "god_roll": [["Crit Chance"], ["Damage"], ["Crit Damage"]], "god_rolls": 872}, "Hek": {"rolls": 9, "god_roll": [["Multishot"], ["Heat"], ["Toxin", "Damage"]],
             "god_rolls": 130}, "Torid": {"rolls": 13, "god_roll": [["Damage"], ["Crit Damage"], ["Viral"]], "splice": True, "god_rolls": 78}}
    heads = [head for _key, head, *_ in gui.ROLL_COLS]
    assert len(set(heads)) == len(heads) and "Rolls for good" in heads and "Rolls for god" in heads                     # d, Jan 1: "the 'kuva' column is confusing"
    monkeypatch.setattr(gui.reliquary_rolls, "roll_costs", lambda weapon, kind, sheet: worked.append(weapon) or costs[weapon])
    app = gui.App()
    app._riven_kinds = {"Magistar": "Melee", "Hek": "Shotgun", "Torid": "Rifle"}
    monkeypatch.setattr(app, "_get_riven_kinds", lambda *a, **k: None)
    page = app.what_to_roll

    def wait():
        for t in threading.enumerate():
            if t.name == "roll costs":
                t.join(10)
        run_queue(app)
        page.fill_rows()
    app.go("What to roll")
    wait()
    tree = page.tree
    assert app._page() == "What to roll" and worked == ["Hek", "Magistar", "Torid"]                # yours first
    assert set(tree.get_children("")) == {"magistar", "hek", "torid"} and tree.set("magistar", "god") == "2,400p" and tree.set("hek", "god") == "too few sold" and tree.set("magistar", "god_rolls") == "~870"
    assert tree.set("magistar", "rolls") == "~15" and tree.set("torid", "god_rolls") == "~78 + splice" and gui.reliquary_rolls.one_splice([["Gas"], ["Viral"], ["Damage"]]) == [] and tree.set("hek", "trades") == "under 33" and str(tree.set("hek", "have")) == "1"
    app._sort(tree, "god_rolls", True)
    assert list(tree.get_children("")) == ["magistar", "hek", "torid"]
    tree.selection_set("magistar")
    page.picked()
    said = [w.cget("text") for w in page.lines]
    assert page.name.cget("text") == "Magistar" and said[0] == "Crit Chance, Damage and Crit Damage, with a harmless negative" and said[1].startswith("the top 1 in 20 for 1,700p and up, 2,400p on average.") and "5,666p" in said[1] and said[2].startswith("550p until Dec 14")
    page.open_market()
    assert opened == [core.riven_market_url("Magistar")] and page.export()[0] is tree
    page.v_mine.set(True)
    page.keep()
    assert tree.get_children("") == ("hek",) or list(tree.get_children("")) == ["hek"]
    assert app.cfg["what_mine"] and "or Damage" in page.lines[0].cget("text")
    page.open_odds()
    assert app._page() == "Roll odds" and app.roll_odds.v_weapon.get() == "Hek"
    worked.clear()                                                                               # it's all in the file: nothing to work out again
    page.worker = gui.RollCosts(app)
    app.go("What to roll")
    wait()
    assert not worked and page.worker.costs() == costs
    assert gui.god_text([["Multishot", "Heat", "Toxin", "Cold"]] * 3).startswith("any 3 of Multishot, Heat")


def test_sounds_while_you_reroll(gui, monkeypatch):
    """d, Dec 26: "add 1, 2, 3": a sound for a stat you're after, from a grade you pick, and one when it can't read the new roll."""
    stat = lambda name, grade, text: {"stat": name, "grade": grade, "text": text}
    r = lambda rate, *pos: {"rate": rate, "pos": list(pos)}
    hears = lambda cfg, r, old=None, lost=False: gui.heard(cfg, [r] if r else [], old, lost)
    ms = r("Unclear", stat("Multishot", "A-", "+105% Multishot"))
    assert hears({}, ms) == "" and hears({"roll_beep": True}, r("Good")) == "good" and hears({"roll_beep": True}, ms) == ""             # nothing's on at first
    cfg = {"roll_sounds": {"good": {"on": True}, "stat": {"on": True, "stat": "Multishot", "least": "A-"}, "lost": {"on": True}}}
    assert hears(cfg, ms) == "stat" and hears(cfg, ms, old=ms) == "" and hears(cfg, r("Good", *ms["pos"]), old=ms) == "good"             # (it's locked: that's no news)
    assert hears(cfg, r("", stat("Multishot", "B+", "+101% Multishot"))) == "" and hears(cfg, None, lost=True) == "lost" and hears(cfg, r("God")) == "good"
    assert gui.sound_wave("Chime", 0.5)[:4] == b"RIFF" and set(gui.SOUNDS) >= {sound for _t, _m, sound in gui.ROLL_SOUNDS.values()} - {gui.SOUND_WINDOWS}
    app, played = gui.App(), []
    monkeypatch.setattr(gui, "play_sound", lambda name, loud=None: played.append((name, loud)))
    page = app.roll_grades
    dlg = gui.SoundsDialog(page)
    assert page.b_sounds.cget("text") == "Sounds (1 on)…"                                          # your target
    dlg.vars["stat"]["stat"].set("Toxin")
    dlg.stat_picked()
    dlg.vars["stat"]["least"].set("A or better")
    dlg.vars["stat"]["sound"].set("Bell")
    dlg.v_loud.set("Loud")
    dlg.keep("stat")
    assert played == [("Bell", "Loud")] and page.b_sounds.cget("text") == "Sounds (2 on)…"
    assert gui.roll_sound(app.cfg, "stat") == {"on": True, "sound": "Bell", "stat": "Toxin", "least": "A"} and not gui.roll_sound(app.cfg, "good")["on"]
    dlg.close()
    assert page.sounds_dlg is None


def test_best_rolls_while_you_reroll(gui, monkeypatch):
    """d, Dec 26: "it should show the top rolls on the riven rolling screen"."""
    step = lambda *stats: [[(s, "") for s in stats]]
    roll = lambda pos, neg=(), **more: {"pos": pos, "neg": step(*neg) if neg else [], "note": "", "any": False, **more}
    a, b = roll([step("Multishot"), step("Crit Damage"), [[("Toxin", "")], [("Heat", "inc")]]], ("Zoom",)), roll([step("Damage"), step("Nothing")], mine="Good")
    assert gui.best_rolls({"rolls": [b, a], "roll": 1, "builds": [{"name": "fire", "rolls": [{"pos": ["Heat"], "gain": 3}]}]})[1:] == [a, b]          # the closest first, after the builds
    must = lambda r: [[name for name, _stat, _best in stats] for stats in (gui.roll_columns(r)[0], gui.roll_columns(r)[2])]
    assert must(a) == [["Multishot", "Crit Damage"], ["Zoom"]]                                       # d: "Just say 'required', nothing, and 'harmless'"
    assert gui.roll_columns(a)[1] == [(1, [("Toxin", "Toxin", True), ("Heat (inc)", "Heat", False)])]          # one of these, the first is a bit better
    assert gui.roll_columns({**a, "any": True})[:2] == ([], [(3, [("Multishot", "Multishot", True)])]) and gui.roll_columns({**a, "two": 2})[1][0][0] == 2
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    app = gui.App()
    app.go("Roll grades")
    app.b_roll_watch.cget("command")()
    w, page = app.roll_watch, app.roll_grades
    old, new = {**a_roll("Igni-hexalis", "Unclear"), "best": [a, b]}, {**a_roll("Sati-toxitis", "Good"), "best": [a, b], "second": [a], "second_by": "someone"}
    app.q.put(rolls_seen(w, "two", old, new))
    run_queue(app)
    assert list(said(w)) == ["old", "new"] and all("Best rolls" in text for text in said(w).values())
    marked = []
    monkeypatch.setattr(gui, "draw_best_rolls", lambda cv, look, x, y, right, rolls, old=None, new=None, bottom=None: marked.append((old and old["name"], new and new["name"])) or y)
    app.q.put(rolls_seen(w, "two", old, None, warn=("new",)))                                        # nothing's marked for one it can't read
    run_queue(app)
    assert (None, None) in marked and "Best rolls" in said(w)["new"]              # (the page draws them too, sooner or later)
    page.v_best.set(False)
    page.keep()
    assert not any("Best rolls" in text for text in said(w).values()) and app.cfg["roll_best"] is False
    page.v_best.set(True)
    page.keep()
    assert ("Sobek Igni-hexalis", None) in marked                                                    # each box marks its own
    page.v_over.set(False)
    page.keep()
    assert not said(w)
    page.v_over.set(True)
    app.q.put(rolls_seen(w, "", old))                                                                # a riven from a chat link: one box
    run_queue(app)
    assert list(said(w)) == ["old"] and "Best rolls" in said(w)["old"]
    app.q.put(rolls_seen(w, "two", old, a_roll("Acri-visitox", "Trash?")))                           # nothing to look for on that weapon
    run_queue(app)
    assert "Best rolls" not in said(w)["new"]


def test_rivens_like_the_ones_you_reroll_that_are_for_sale(gui, monkeypatch):
    """d, Dec 26: "allow for the listed rivens to be shown too (can show similar (different harmless neg) and identical)"."""
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(gui.core, "RIVEN_FIND_GAP", 0)
    monkeypatch.setattr(gui.core, "riven_harmless", lambda *a: {"Zoom", "Impact"})
    asked, stat = [], lambda s: {"stat": s, "text": f"+90% {s}", "grade": "A-"}
    ad = lambda id_, price, neg: {"id": id_, "price": price, "ts": time.time() - 3 * 86400, "pos": [stat("Heat"), stat("Multishot")], "neg": [stat(neg)]}

    def fetch(weapon, kind, searches, platform, me=(), progress=None):
        asked.append((weapon, searches))
        if "Heat" not in searches[0][0]:
            raise OSError("offline")
        return [ad("a", 400, "Impact"), ad("b", 900, "Zoom"), ad("c", 5, "Damage")]
    monkeypatch.setattr(gui.core, "fetch_riven_finds", fetch)
    app = gui.App()
    app.go("Roll grades")
    app.b_roll_watch.cget("command")()
    w, page, sale = app.roll_watch, app.roll_grades, app.for_sale

    def see(*a, **k):
        app.q.put(rolls_seen(w, *a, **k))
        run_queue(app)
        if sale.thread is not None:
            sale.thread.join(10)
        run_queue(app)
    old, new = a_roll("Igni-hexalis", "Unclear"), a_roll("Sati-toxitis", "Good", pos=("Multishot", "Toxin"))
    see("two", old, new)
    assert sorted(asked) == [("Sobek", [(("Heat", "Multishot"), ())]), ("Sobek", [(("Multishot", "Toxin"), ())])]
    assert [(x["id"], x["same"]) for x in sale.like(old)] == [("b", True), ("a", False)] and sale.like(new) is False          # the identical one first, and never the harmful one
    assert all("For sale" in text for text in said(w).values())
    see("two", old, new)
    assert len(asked) == 2                                                                           # it doesn't ask again at every look
    # no answer for one of them: it asks again after a while, by itself, but not once you pressed Stop
    later = []
    monkeypatch.setattr(app, "after", lambda ms, does: later.append((ms, does)))
    page.on_sale()
    assert len(later) == 1 and later[0][0] > 1000 * sale.AGAIN
    sale.known = {key: (at - sale.AGAIN - 1, found) for key, (at, found) in sale.known.items()}
    later[0][1]()
    if sale.thread is not None:
        sale.thread.join(10)
    assert asked[2:] == [("Sobek", [(("Multishot", "Toxin"), ())])]
    monkeypatch.setattr(app, "roll_watch", None)
    later[0][1]()
    monkeypatch.setattr(app, "roll_watch", w)
    assert asked.pop() and len(asked) == 2
    rows, opened = page.cv.items.values(), []
    texts = [o.get("text") for kind, _at, o in rows if kind == "text"] if hasattr(page.cv, "items") else []
    if texts:
        assert "900p" in texts and "identical" in texts and "\u2212Impact" in texts and "warframe.market didn't answer" in texts
    monkeypatch.setattr(gui.webbrowser, "open", opened.append)
    monkeypatch.setattr(page.cv, "gettags", lambda _what: ("sale", "sale:b", "current"), raising=False)
    page.open_sale(None)
    assert opened == [gui.core.riven_listing_url("b")]
    page.v_sale.set(False)
    page.keep()
    assert not any("For sale" in text for text in said(w).values()) and app.cfg["roll_sale"] is False
    see("two", old, a_roll("Acri-visitox", "Trash?", pos=("Cold", "Toxin")))
    assert len(asked) == 2                                                                           # off: it doesn't look


def test_the_box_over_the_reroll_screen_can_be_dragged(gui, monkeypatch):
    """d, Dec 26: "I'm thinking we should just have 2 boxes, similar to what alecaframe does". Each one is dragged on its own."""
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(gui, "to_tk_point", lambda x, y, _widget: (x, y))
    monkeypatch.setattr(gui, "virtual_screen", lambda _widget=None: (0, 0, 3840, 1080))
    app = gui.App()
    app.go("Roll grades")
    app.b_roll_watch.cget("command")()
    w, page, saved = app.roll_watch, app.roll_grades, []
    monkeypatch.setattr(app, "save_cfg", lambda: saved.append(dict(app.cfg.get("roll_at") or {})))
    page.v_sale.set(False)
    a = {"pos": [[[("Multishot", "")]]], "neg": [], "note": "", "any": False}
    old, new = {**a_roll("Igni-hexalis", "Unclear"), "best": [a]}, {**a_roll("Sati-toxitis", "Good"), "best": [a]}

    def see(*args, **k):
        app.q.put(rolls_seen(w, *args, **k))
        run_queue(app)
    mouse = lambda x, y: types.SimpleNamespace(x_root=x, y_root=y)
    see("two", old, new)
    left, right = w.overs["old"], w.overs["new"]
    wide, high = left.size
    assert wide == 290 and right.size == (wide, high) and [left.spot, right.spot] == [(960 - 466 - 290, 662 - high / 2), (960 + 466, 662 - high / 2)]          # on both sides, lined up
    was, stays = left.spot, right.spot
    # d, Dec 26: "the overlay keeps shifting". On the reroll screen nothing moves them, whatever is read
    for args, more in ((("one", old), {}), (("two", old), {}), (("two", old, new), {}), (("two", None, new), {"warn": ("old",)}), (("two", new, old), {}), (("two", old, new), {})):
        see(*args, **more)
        assert left.spot == was and left.size == (wide, high) and (not right.shown or right.spot == stays and right.size == left.size)
    see("", old, at=(960, 300))                                                                      # a chat link's: beside it, and it only follows when that riven really moves
    linked = left.spot
    assert linked == (960 - 162 - 290, 300) and not right.shown
    see("", old, at=(975, 320))
    assert left.spot == linked
    see("", old, at=(420, 320))
    assert left.spot == (582, 320)                                                                   # no room left of it
    see("two", old, new)
    assert (left.spot, right.spot) == (was, stays)
    left._take(mouse(500, 400))
    left._drag(mouse(501, 401))
    left._let_go(w.moved_it)
    assert left.spot == was and w.moved("old") is None and not saved                                 # a click isn't a drag
    left._take(mouse(500, 400))
    left._drag(mouse(560, 450))
    assert left.spot == (was[0] + 60, was[1] + 50) and not saved
    see("two", old, new)                                                                             # it goes on looking while you drag
    left._drag(mouse(600, 300))
    left._let_go(w.moved_it)
    at = was[0] + 100, was[1] - 100
    assert left.spot == at and right.spot == stays and len(saved) == 1 and list(saved[0]) == ["old"] and page.back in page.bar.items
    see("two", old, {**new, "best": []})                                                             # both are as high as the higher one
    assert left.spot == at and right.size == left.size
    left._take(mouse(0, 0))
    left._drag(mouse(-900, 5000))
    assert left.spot == (0, 1080 - high)                                                     # never off the screen
    left._drag(mouse(2400, 0))
    assert left.spot[0] > 1920                                                                       # another monitor is fine
    left._let_go(w.moved_it)
    right._take(mouse(0, 0))
    right._drag(mouse(50, 0))
    right._let_go(w.moved_it)
    w.put_back("old")                                                                                # a double-click on that one
    see("two", old, new)
    assert left.spot == was and right.spot == (stays[0] + 50, stays[1]) and page.back in page.bar.items
    page.put_back()
    see("two", old, new)
    assert (left.spot, right.spot) == (was, stays) and app.cfg["roll_at"] == {} and page.back not in page.bar.items
    see("two", {**old, "best": [a] * 9}, new)
    assert left.size == right.size and left.size[1] > 400 and left.spot[1] + left.size[1] <= 985 and right.spot[1] == left.spot[1]
    big = left.size
    see("two", old, new)                                                                             # the same weapon: they don't get smaller again
    assert left.size == big
    for odd in ("nonsense", [0.1, 0.2], {"old": "x"}, {"old": [None, 1]}, None):                     # (0.1, 0.2: where the one box was)
        app.cfg["roll_at"] = odd
        assert w.moved("old") is None
        page.show_back()
    w.move("old", 192, 108)
    assert w.moved("old") == (0.1, 0.1)


def test_best_rolls_fold_on_the_box(gui, monkeypatch):
    """d, Dec 28: "i want to be able to hide the best rolls tab directly from the overlay, just a collapsible section"."""
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(gui, "to_tk_point", lambda x, y, _widget: (x, y))
    monkeypatch.setattr(gui, "virtual_screen", lambda _widget=None: (0, 0, 1920, 1080))
    app = gui.App()
    app.go("Roll grades")
    app.b_roll_watch.cget("command")()
    w, saved = app.roll_watch, []
    monkeypatch.setattr(app, "save_cfg", lambda: saved.append(app.cfg.get("roll_best_folded")))
    a = {"pos": [[[("Multishot", "")]], [[("Toxin", "")]]], "neg": [], "note": "", "any": False}
    old, new = {**a_roll("Igni-hexalis", "Unclear"), "best": [a]}, {**a_roll("Sati-toxitis", "Good"), "best": [a]}

    def see(*args, **k):
        app.q.put(rolls_seen(w, *args, **k))
        run_queue(app)

    def click(box, move=0):
        at = types.SimpleNamespace(x_root=box.spot[0] + 50, y_root=box.spot[1] + sum(box.fold_at) / 2)
        box._take(at)
        box._drag(types.SimpleNamespace(x_root=at.x_root + move, y_root=at.y_root))
        box._let_go(w.moved_it)
    see("two", old, new)
    left, right = w.overs["old"], w.overs["new"]
    high, where = left.size[1], left.fold_at
    click(right)
    assert saved == [True] and all("Best rolls folded" in text for text in said(w).values())         # both, with one click
    assert left.size == right.size and left.size[1] < high and left.spot[1] == right.spot[1] == round(662 - left.size[1] / 2) and left.fold_at == where
    see("two", old, None)                                                                            # the next roll: still folded
    assert all("Best rolls folded" in text for text in said(w).values())
    click(left, move=60)                                                                             # dragging it by that line only moves it
    assert app.cfg["roll_best_folded"] and w.moved("old")
    click(left)
    assert not app.cfg["roll_best_folded"] and left.size[1] == high and "folded" not in said(w)["old"]
    see("two", {**old, "best": []}, {**new, "best": []})                                             # nothing to fold: a click there does nothing
    click(left)
    assert left.fold_at == (0, 0) and not app.cfg["roll_best_folded"]


class DrawnOn:
    """A canvas that only writes down what's drawn on it."""
    def __init__(self):
        self.drawn = []

    def __getattr__(self, name):
        return lambda *a, **k: self.drawn.append((name, a, k))


def test_every_stat_has_a_scale_from_f_to_s(gui):
    """d, Dec 26: "For each stat, have a scale. So I know if the A+ is closer to S or A". Dec 27: filled in its own color, because "I see the red on the scale and assume it's bad"."""
    p, back = gui.PALETTES["dark"], "#15181f"

    def filled(grade, how):
        cv, tone = DrawnOn(), gui.grade_tone(grade, p, back)
        gui.grade_scale(cv, 100, 10, 200, {"stat": "Gas", "text": "+90% Gas", "grade": grade, "how": how}, p, back)
        rest = [at for _n, at, k in cv.drawn if k["fill"] != tone]
        assert len(rest) == 11 and rest[0][0] == 100 and rest[-1][2] == 300 and len({k["fill"] for _n, _at, k in cv.drawn}) == 2          # only its own color on it
        return max(at[2] for _n, at, k in cv.drawn if k["fill"] == tone)
    assert filled("F", 0) == 102 and filled("B", 0.5) == 200 and filled("S", 1) == 300 and 275 < filled("A+", 0.9) < filled("A+", 0.97) < 295
    assert len({gui.grade_tone(g, p, back) for g in ("S", "A+", "B", "C-", "F")}) == 5 and gui.grade_tone("A-", p, back) == gui.grade_tone("A+", p, back)
    cv = DrawnOn()
    gui.grade_scale(cv, 100, 10, 200, {"stat": "Gas", "text": "Gas", "grade": "A"}, p, back)
    assert not cv.drawn                                                                              # nothing known, nothing drawn


def test_best_rolls_highlight_what_is_on_the_old_and_the_new_roll(gui, monkeypatch):
    """d, Dec 26: "Can it also show in the best rolls section which stats match the roll I have now, or in the new roll. Just highlight it"."""
    step = lambda *stats: [[(s, "") for s in stats]]
    best = {"pos": [step("Multishot"), step("Crit Damage"), step("Toxin", "Heat")], "neg": step("Zoom", "Recoil"), "note": "", "any": False}
    riven = lambda pos, neg: {"pos": [{"stat": s} for s in pos], "neg": [{"stat": s} for s in neg]}
    old, new = riven(["Crit Damage", "Toxin", "Damage"], ["Zoom"]), riven(["Crit Damage", "Multishot"], ["Recoil"])
    monkeypatch.setattr(gui, "text_width", lambda _cv, text, _font: 6 * len(text))
    look = gui.roll_look(gui.PALETTES["dark"], "#15181f", "#ffffff", "#aaaaaa", "#888888")

    def on(*two, wide=400):
        """{what's marked: its colors}, by where the marks are."""
        cv = DrawnOn()
        gui.draw_best_rolls(cv, look, 10, 20, 10 + wide, [best], *two)
        texts, got = [(a[:2], k["text"]) for name, a, k in cv.drawn if name == "create_text"], {}
        for name, a, k in cv.drawn:
            if name == "create_rectangle" and k.get("fill"):
                x1, y1, x2, y2 = a
                text = next(t for (x, y), t in sorted(texts, key=lambda t: -t[0][0]) if y1 < y < y2 and x <= x2)
                got.setdefault(text, []).append({look.old: "old", look.new: "new"}[k["fill"]])
        return got
    assert look.old != look.new
    assert on(old, new) == {"Multishot": ["new"], "Crit Damage": ["old", "new"], "Toxin": ["old"], "Zoom": ["old"], "Recoil": ["new"]}          # half and half on both
    assert on(old) == {"Crit Damage": ["old"], "Toxin": ["old"], "Zoom": ["old"]} and on(None, new)["Crit Damage"] == ["new"] and on(None) == {}
    assert on(riven(["Zoom"], ["Multishot"])) == {}                                                  # a positive isn't a negative
    assert on(old, wide=250) == on(old)                                                              # too narrow for three columns: the negatives go under them, marked too


def test_odds_are_worked_out_once_on_their_own_thread(gui, monkeypatch):
    app, made = gui.App(), []
    monkeypatch.setattr(gui.core, "riven_rolls", lambda: {})
    monkeypatch.setattr(gui.reliquary_rolls, "Odds", lambda weapon, kind, sheet: weapon)
    monkeypatch.setattr(gui.reliquary_rolls, "Goal", lambda odds, want, splice, least, lock: made.append((odds, want)) or [odds])
    assert app.odds.get("Sobek", "Shotgun", "Good") is None
    t = app.odds.thread
    if t is not None:
        t.join(10)
    run_queue(app)
    assert app.odds.get("Sobek", "Shotgun", "Good") == ["Sobek"] and made == [("Sobek", "Good")] and app.odds.thread is None
    monkeypatch.setattr(app.odds, "_stamp", lambda: "you marked another negative as harmless")
    assert app.odds.get("Sobek", "Shotgun", "Good") is None                                     # worked out again
    t = app.odds.thread
    if t is not None:
        t.join(10)
    app.odds.done()
    assert len(made) == 2 and len(app.odds.known) == 1


# ---------- one look for all the tools (Lookout), and always on

class Signs:
    """core.ScreenReader for the lookout: what's on screen is in .there."""
    there, asked = {}, []

    def __init__(self, alone=False):
        pass

    def chat_there(self):
        Signs.asked.append("chat")
        return Signs.there.get("chat")

    def glance(self, x, y, w, h, what):
        Signs.asked.append(what)
        return Signs.there.get(what, 0)

    def close(self):
        pass


def lookout_app(gui, monkeypatch, on=("Trade Watch", "Relic Runs", "Roll grades"), **cfg):
    monkeypatch.setattr(core, "ScreenReader", Signs)
    monkeypatch.setattr(Signs, "there", {"chat": False})
    monkeypatch.setattr(Signs, "asked", [])
    monkeypatch.setattr(gui, "game_picture", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(gui, "game_window", lambda: True)
    monkeypatch.setattr(gui, "game_at", lambda *a: True)
    areas = {"watch_area_chat": [10, 600, 500, 300], "watch_area": [900, 200, 500, 300]}
    tool = types.SimpleNamespace(asleep=False, area=lambda what: areas[gui.WATCH_AREAS[what]])
    return types.SimpleNamespace(cfg={**areas, **cfg}, _watches=lambda page: page in on, _tool=lambda page: tool)


def one_look(lookout, riven=True):
    needs = lookout._needs()
    game, area = lookout._where(needs)
    lookout._tell(game, lookout._signs(Signs(), area, needs, riven) if game == "on" else {})


def test_the_lookout_says_which_tool_has_something_to_read(gui, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    look = gui.Lookout(lookout_app(gui, monkeypatch))
    assert all(look.on(kind) for kind in ("chat", "menu", "reroll", "riven"))                    # nothing known yet: as without it
    one_look(look)
    assert look.game == "on" and not look.on("chat", "menu", "reroll", "riven") and "v" not in Signs.asked       # (no chat and no menu: no riven to look for)
    Signs.there = {"chat": True}
    one_look(look)
    assert look.on("chat") and not look.on("menu", "reroll", "riven")
    Signs.there = {"chat": False, "h": 100, "u": 100, "v": 2000}
    now[0] += look.HOLD + 1
    one_look(look)
    assert look.on("menu") and look.on("reroll") and look.on("riven") and not look.on("chat")
    Signs.there = {"chat": False}
    now[0] += 1
    one_look(look)
    assert look.on("reroll")                                                                     # (one missed look isn't gone)
    now[0] += look.HOLD
    one_look(look)
    assert not look.on("reroll", "menu", "riven")
    Signs.there = {"chat": None}                                                                 # it can't tell where chat is: that one looks all the time
    one_look(look)
    assert look.on("chat") and not look.on("menu")


def test_the_lookout_only_asks_what_the_tools_need(gui, monkeypatch):
    for on, asks in ((("Relic Runs",), {"chat"}), (("Trade Watch",), {"chat", "h"}), (("Roll grades",), {"chat", "h", "u"})):
        look = gui.Lookout(lookout_app(gui, monkeypatch, on))
        one_look(look)
        assert set(Signs.asked) == asks


def test_nothing_is_read_while_the_game_is_away(gui, monkeypatch):
    app = lookout_app(gui, monkeypatch)
    look = gui.Lookout(app)
    monkeypatch.setattr(gui, "game_picture", lambda: None)                                       # minimized
    one_look(look)
    assert look.game == "away" and not look.on("chat", "menu", "reroll", "riven") and not Signs.asked
    stop, looks = threading.Event(), []
    t = threading.Thread(target=lambda: [looks.append(1) for _ in iter(lambda: look.sleep(stop, 0.01, "chat"), True)], daemon=True)
    t.start()
    threading.Event().wait(0.2)
    assert looks == [1]                                                                          # one more, so its boxes go
    monkeypatch.setattr(gui, "game_picture", lambda: (0, 0, 1920, 1080))
    Signs.there = {"chat": True}
    one_look(look)
    threading.Event().wait(0.2)
    stop.set()
    t.join(2)
    assert len(looks) > 4 and not t.is_alive()
    monkeypatch.setattr(gui, "game_picture", lambda: None)
    monkeypatch.setattr(gui, "game_window", lambda: False)                                       # no window by that name: streamed, or a picture of it
    one_look(look)
    assert look.game == "?" and look.on("chat")
    app.cfg["always_on"] = True
    one_look(look)
    assert look.game == "away"


def test_nothing_is_read_in_a_mission_that_isnt_a_fissure(gui, monkeypatch):
    now, rests = [1000.0], [True]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    look = gui.Lookout(lookout_app(gui, monkeypatch))
    look.missions = types.SimpleNamespace(resting=lambda: rests[0])

    def looks(secs=0):
        now[0] += secs
        Signs.asked.clear()
        look._tell(*look._look(now[0]))
        return look.game, bool(Signs.asked)
    assert looks() == ("away", True) and looks(2) == ("away", False) and looks(look.MISSION_SECS) == ("away", True)
    rests[0] = False                                                                             # you left, or it's a fissure
    assert looks(2) == ("on", True) and not look.on("chat")
    rests[0] = True
    assert looks(1) == ("away", False)
    Signs.there = {"chat": True}                                                                 # chat is open: the log is late, or you want to trade in the mission
    assert looks(look.MISSION_SECS) == ("on", True) and look.on("chat")
    Signs.there = {"chat": False}
    assert looks(look.UP_SECS - 1) == ("on", True) and looks(2) == ("away", False)
    monkeypatch.setattr(gui, "game_picture", lambda: None)
    assert looks(look.MISSION_SECS) == ("away", False)


def test_a_tool_wakes_up_when_its_sign_comes(gui, monkeypatch):
    look, stop, looks = gui.Lookout(lookout_app(gui, monkeypatch)), threading.Event(), []
    one_look(look)
    t = threading.Thread(target=lambda: [looks.append(1) for _ in iter(lambda: look.sleep(stop, 0.05, "chat"), True)], daemon=True)
    t.start()
    threading.Event().wait(0.3)
    assert not looks                                                                             # (its next one would be after SLOW seconds)
    Signs.there = {"chat": True}
    one_look(look)
    threading.Event().wait(0.3)
    stop.set()
    t.join(2)
    assert len(looks) > 2


def test_a_sign_that_misses_isnt_trusted(gui, monkeypatch):
    look = gui.Lookout(lookout_app(gui, monkeypatch))
    one_look(look)
    for n in range(look.MISSES):
        assert not look.on("menu")
        look.found("menu")                                                                       # Trade Watch read a trade anyway
    assert look.on("menu") and not look.on("chat")
    one_look(look)
    assert look.on("menu")


def test_a_missed_chat_looks_for_its_tabs(gui, monkeypatch):
    look, asked = gui.Lookout(lookout_app(gui, monkeypatch)), []
    reader = types.SimpleNamespace(find_tabs=lambda *area: asked.append(area) or True)
    one_look(look)
    look.found("chat", reader, [10, 600, 500, 300])
    assert asked == [(10, 600, 500, 300)] and not look.on("chat")
    Signs.there = {"chat": True}
    one_look(look)
    look.found("chat", reader, [10, 600, 500, 300])
    assert len(asked) == 1 and look.on("chat")


def always_on(gui, monkeypatch, **cfg):
    for tool in (gui.RunWatch, gui.TradeWatch):
        monkeypatch.setattr(tool, "_loop", lambda self: None)
    monkeypatch.setattr(gui.RollWatch, "_loop", lambda self, stop: None)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(core, "ScreenReader", FakeReader)
    now, game = [time.monotonic()], [False]
    monkeypatch.setattr(gui.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(gui, "game_window", lambda: game[0])
    app = gui.App()
    app._preload()
    run_queue(app)
    app.cfg.update(watch_area_chat=[10, 600, 500, 300], always_on=True, **cfg)
    app.go("Relics")
    app.set_always_on()
    return app, now, game


def test_always_on_starts_and_stops_the_tools_with_the_game(gui, web, monkeypatch):
    app, now, game = always_on(gui, monkeypatch)
    tools = list(gui.WATCHERS)
    assert not any(app._watches(p) for p in tools) and all(app._waits(p) for p in tools)
    assert "waiting for Warframe" in app._eye_says("Relic Runs") and app._runs_say() == gui.WATCH_WAITS and app.b_run_watch.cget("text") == "Stop"
    game[0] = True
    app._quiet_clock()
    assert all(app._watches(p) for p in tools) and app._page() == "Relics"                       # you stay on your page
    now[0] += 3600
    app._quiet_clock()
    assert all(app._watches(p) for p in tools) and not app._rested                                # an hour without chat or a riven: still on
    game[0] = False
    app._quiet_clock()
    assert all(app._watches(p) for p in tools)                                                   # (it may only be starting again)
    now[0] += gui.GAME_GONE_SECS
    app._quiet_clock()
    assert not any(app._watches(p) for p in tools)
    assert not app._rested and app.trade_watch.asleep and app.trade_watch.lbl.cget("text") == gui.WATCH_WAITS
    tw, game[0] = app.trade_watch, True
    app._quiet_clock()
    assert app.trade_watch is tw and not tw.asleep                                               # its lists are still there


def test_an_eye_leaves_a_tool_out_of_always_on(gui, web, monkeypatch):
    app, now, game = always_on(gui, monkeypatch)
    app.click_eye("Relic Runs")                                                                  # while it waits
    assert app.cfg["always_off"] == ["Relic Runs"] and not app._waits("Relic Runs")
    game[0] = True
    app._quiet_clock()
    assert app._watches("Trade Watch") and not app._watches("Relic Runs")
    app.click_eye("Trade Watch")                                                                 # while it's on
    app._quiet_clock()
    assert app.trade_watch is None and app.cfg["always_off"] == ["Relic Runs", "Trade Watch"]
    app.click_eye("Relic Runs")
    assert app._watches("Relic Runs") and app.cfg["always_off"] == ["Trade Watch"]
    game[0] = False
    app.click_eye("Trade Watch")
    assert app._waits("Trade Watch") and app.trade_watch is None and app.cfg["always_off"] == []


def test_always_on_never_starts_a_tool_that_doesnt_know_where_chat_is(gui, web, monkeypatch):
    app, now, game = always_on(gui, monkeypatch)
    app.cfg["watch_area_chat"], game[0] = None, True
    app._quiet_clock()
    assert app._watches("Roll grades") and not app._watches("Trade Watch") and not app._watches("Relic Runs")


def test_always_on_in_settings(gui, web, monkeypatch):
    app = gui.App()
    dlg, turned = gui.SettingsDialog(app), []
    monkeypatch.setattr(app, "set_always_on", lambda: turned.append(1))
    monkeypatch.setattr(app, "watch_rewards", lambda: None)
    assert not dlg.v_always.get() and not app.cfg["always_on"]                                   # off until you tick it
    dlg.v_always.set(True)
    dlg.save()
    assert app.cfg["always_on"] and turned == [1]


def bar(app):
    """Is the line about always on there?"""
    return "_pack" in app.always_bar.__dict__


def test_starting_a_tool_says_once_that_it_can_do_that_by_itself(gui, web, monkeypatch):
    app, now, game = always_on(gui, monkeypatch)
    app.always_bar.pack_forget = lambda: app.always_bar.__dict__.pop("_pack", None)
    app.cfg.update(always_on=False, always_told=False)
    app.set_always_on()
    assert not bar(app)                                                                # you know about the tick when you turned it off there
    app.cfg["always_told"] = False
    for page in gui.WATCHERS:
        app._toggle_tool(page)
        assert bar(app)
        app._toggle_tool(page)
    app._answer_always(False)
    app._toggle_tool("Roll grades")
    assert not bar(app) and not app.cfg["always_on"] and app._watches("Roll grades")
    app.cfg["always_told"] = False
    app._toggle_tool("Relic Runs")
    app.cfg["always_off"], game[0] = ["Trade Watch"], True
    app.b_always.cget("command")()
    assert not bar(app) and app.cfg["always_on"] and all(app._watches(page) for page in gui.WATCHERS)
    app._toggle_tool("Relic Runs")
    app._toggle_tool("Relic Runs")
    assert not bar(app)


def test_new_trades_come_in_fast_only_while_theres_chat(gui, web, monkeypatch):
    app, now, game = always_on(gui, monkeypatch, stats_sync_min=15)
    asked = []
    monkeypatch.setattr(app, "_auto_sync", lambda: asked.append(1))
    monkeypatch.setattr(app, "after", lambda ms, *a: asked.append(ms))
    game[0] = True
    app._quiet_clock()
    asked.clear()
    app._schedule_stats_sync()
    now[0] += gui.SYNC_CHAT_SECS + 1
    app._quiet_clock()
    app._schedule_stats_sync()
    assert [x for x in asked if x != gui.SOON_SECS * 1000] == [gui.TRADE_SYNC_SECS * 1000, 15 * 60_000]
    app.chat_seen()
    app._quiet_clock()
    assert asked[-2] == 1                                                                        # chat is back: right away


def test_today_says_when_the_most_sells(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web)
    monkeypatch.setattr(app.planner, "ask_baro", lambda: None)
    settle(app)
    app.go("Today")
    cards = lambda: [c["id"] for c in app.today.cards.what]
    assert cards() == ["Trades", "Listings", "Baro", "Varzia"]                       # nothing known yet: no box
    level, hour = [1.34], [10]
    monkeypatch.setattr(core, "busy_hours", lambda data, now=None: {"today": [1.0] * 24, "hour": hour[0], "level": level[0], "from": 8, "until": 13} if data else None)
    monkeypatch.setattr(core, "hours_ready", lambda platform: core._write_json(core.HOURS_FILE, {
        "made": int(time.time()), "days": 14, "sold": [1.0] * 168, "price": [1.0] * 24}) or True)
    app.ask_hours()
    until(app, lambda: not app._hours_busy)
    assert cards() == ["Trades", "Listings", "Sales", "Baro", "Varzia"]              # it came in by itself
    box = lambda: next(c for c in app.today.cards.what if c["id"] == "Sales")
    assert (box()["number"], box()["color"], box()["lines"]) == ("Usually busy, +34%", "green", ["Most sells 08:00 to 13:00"])
    for level[0], text in ((0.85, "Usually quiet, \u221215%"), (1.0, "About average")):
        app._hour = None                                                             # a new hour
        app.ask_hours()
        assert box()["number"] == text
    app.cfg["platform"] = "ps4"
    app.today.show_cards()
    assert "Sales" not in cards()


def test_five_boxes_on_today_fit_and_one_is_not_a_link(gui, web, monkeypatch, market, data_dir):
    app = listings_page(gui, monkeypatch, market, web)
    t = app.today.cards
    boxes, real = [], t._box
    monkeypatch.setattr(t, "_box", lambda x0, y0, x1, y1, who, **k: boxes.append((x0, y0, x1, y1)) or real(x0, y0, x1, y1, who, **k))
    tile = lambda n: {"id": str(n), "name": "x", "number": "x", "color": "fg", "lines": [], "still": n == 2}
    for wide, rows in ((1088, 1), (788, 2)):
        monkeypatch.setattr(t.cv, "winfo_width", lambda w=wide: w, raising=False)
        boxes.clear()
        t.show([tile(n) for n in range(5)])
        assert len({b[1] for b in boxes}) == rows and max(b[2] for b in boxes) <= wide and all(b[2] - b[0] >= t.LEAST for b in boxes)
        assert {b[4] for b in t.boxes} == {"0", "1", "3", "4"}
