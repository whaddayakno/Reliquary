"""Drives the GUI's logic end to end against a fake tkinter and fake web APIs (no screen needed)."""
import csv
import json
import threading
import time
import importlib
import sys
import re
import types

import pytest
from fake_tkinter import build_modules

import os

import reliquary_core as core
from conftest import CATALOGUE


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
    # most tests were written for the live "Typical sell price"; the steady price has its own tests
    g.core.save_settings(gui={"by": "avg", "steady_default": True})
    yield g
    sys.modules.pop("reliquary_gui", None)


def plain(tags):
    """A row's tags without the 'stripe' shading every other row gets."""
    return tuple(t for t in tags if t != "stripe")


def run(app):
    """Wait for the background worker, then process its messages like the real event loop would."""
    app.worker.join(timeout=10)
    run_queue(app)


def run_queue(app):
    while not app.q.empty():
        app._poll()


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
    assert tw.parts in app._striped and app.hist_parts in app._striped
    for tree in (tw.tree, tw.parts, tw.buy_tree, app.history, app.hist_parts):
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
    assert first == 2                                        # Akstiletto + Ash (Forma isn't on the market)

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
    app.start()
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
        names = ("name", "refs", "match", "outlook", "gave", "got", "what", "with", "host") + \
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
    assert "2 kinds, 6 relics" in app.lbl_mine.cget("text")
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
    assert "You both have 1 kinds" in app.lbl_cmp.cget("text") and "Bob 2" in app.lbl_cmp.cget("text")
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
    assert "1 under the minimum" in app.lbl_count.cget("text")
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
    assert facts()["Now"] == "4,000" and facts()["Gained"] == "+3,500" and facts()["Used"] == "−500"
    assert c.count("line") >= 2 and c.count("oval") == 4                 # line + 4 points
    assert {"1,000", "2,000", "3,000", "4,000"} <= set(c.texts())        # y-axis gridline labels
    assert len(app.stat_tiles.tiles) == 8 and tile("Platinum")["note"] == "▲ 3,000"

    app._set_stat("stat_range", "Last 7 days")           # only the 6-day and 1-day points
    assert c.count("oval") == 2 and facts()["Net"] == "+1,500"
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
    assert c.count("rect") == 4 and facts()["Total"] == "4"              # counts: bars, not a line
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
    assert dict(app.stat_sum.numbers)["Today"] == "5 of 12" and dict(app.stat_sum.numbers)["Left today"] == "7"

    app._set_stat("stat", "Platinum")
    app._set_stat("stat_view", gui.STAT_FROM)
    assert dict(app.stat_sum.numbers)["Sold for"] == "360" and {"Rivens", "Prime parts", "300p"} <= set(app.stats_canvas.texts())
    y0, y1, x0, x1, _ = app._kind_rows[0]
    app._stats_hover(type("E", (), {"x": x0 + 5, "y": (y0 + y1) / 2})())
    assert any("Most: Strun, 300p" in (t or "") for t in app.stats_canvas.texts())
    app._set_stat("stat", "Ducats")                      # no such thing there: the amount
    assert app._stat_shows() == "Amount" and app.v_stat_view.get() == gui.STAT_FROM

    app._set_stat("stat_page", "Week")
    tiles = {t["id"]: t["number"] for t in app.week_tiles.tiles}
    assert tiles["sold"] == "360" and tiles["Trades"] == "2"
    sales = app.stat_week.data["sales"]
    assert [s["price"] for s in sales] == ["360p"] and "to Buyer" in sales[0]["note"]     # one person: one deal
    app._week_step(1)
    assert app.stat_week.data["sales"] == [] and not app.lbl_week.cget("text").startswith("This week")
    app._week_picked("sold")
    assert app.v_stat_page.get() == "Graphs" and app.v_stat.get() == "Platinum"


def test_stats_synced_with_alecaframe_and_shown_without_token(gui, web):
    app = gui.App()
    open_page(app, "Stats")                                          # no token, no data: just a message
    assert any("token" in (t or "") for t in app.stats_canvas.texts())

    core.save_settings(aleca_token="tok")
    app._aleca_now()                                     # Get from AlecaFrame also grabs stats
    run(app)
    assert any(u.startswith(core.ALECA_STATS_URL.split("{")[0]) for u in web.calls)
    assert len(core.load_stats()["points"]) == 4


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


def test_my_relics_refinement_columns_and_filter(gui, tmp_path):
    core.record_relic_update({"Axi A1": 36, "Lith G1": 2, "Neo V9": 1},
                             [("Axi A1", "Intact", 35), ("Axi A1", "Radiant", 1), ("Lith G1", "Flawless", 2),
                              ("Neo V9", "Exceptional", 1)], "AlecaFrame")
    app = gui.App()
    a1 = app.mine.rows["Axi A1"]
    assert (a1["qty"], a1["int"], a1["exc"], a1["fla"], a1["rad"]) == (36, 35, "", "", 1)
    assert app.lbl_mine.cget("text") == "3 kinds, 39 relics"
    for ref, expected in [("Radiant", ["Axi A1"]), ("Flawless", ["Lith G1"]), ("Exceptional", ["Neo V9"]),
                          ("Intact", ["Axi A1"]), ("Any refinement", ["Lith G1", "Neo V9", "Axi A1"])]:
        app.v_refine.set(ref)
        app._fill_mine()
        assert app.mine.order == expected, ref
    app.v_refine.set("Radiant")
    app._fill_mine()
    assert app.lbl_mine.cget("text") == "1 kind, 1 Radiant relic"
    for r in app.mine_rows:                                  # say A1 and G1 have a part worth the minimum
        r["qualifies"] = r["relic"] in ("Axi A1", "Lith G1")
    app.v_only_worth.set(False)
    app._fill_mine()                                         # Radiant: only A1, and only its 1 Radiant
    assert app.lbl_mine.cget("text").startswith("1 kind, 1 Radiant relic  ·  1 worth ")
    app.v_only_worth.set(True)
    app._fill_mine()
    assert app.lbl_mine.cget("text") == "1 kind, 1 Radiant relic"      # the tick box says the rest
    app.v_refine.set("Any refinement")
    app._fill_mine()
    # Neo V9 has no prices (not in the drop tables): it stays visible rather than vanishing unjudged
    assert app.lbl_mine.cget("text") == "3 kinds, 39 relics"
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
    assert app.lookup_parts.headings["ducats"]["text"] == "Ducats"   # arrow only on the sorted column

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


def test_trade_chat_tab(gui, web):
    app = gui.App()
    app._preload()
    run_queue(app)
    app.cfg["by"] = "sell"
    open_page(app, "Trade Chat")
    assert app.b_search.cget("text") == "Check prices"
    app.v_chat_min.set(40)
    assert "0 items" in app.lbl_chat.cget("text")             # nothing priced yet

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

    app.chat_items.selection_set("c0")                      # leave out Axi A1
    app._chat_leave_out()
    assert app._chat_messages == ["WTB [Lith G1 Relic]"] and "1 left out" in app.lbl_chat.cget("text")
    app.v_chat_prices.set(True)                             # 42p best part, rest of the relic below normal:
    app.v_chat_end.set("pm me")                             # pay up to 4p for a Good deal (5p on the best part alone)
    assert app._chat_messages == ["WTB [Lith G1 Relic] 4p pm me"]
    app._chat_put_back()
    app.v_chat_prices.set(False)
    app.v_chat_end.set("")

    app.v_chat_len.set(25)                                  # short limit: one relic per message
    assert app._chat_messages == ["WTB [Axi A1 Relic]", "WTB [Lith G1 Relic]"]
    app._chat_copy_next()
    app._chat_copy_next()
    assert app._last_copied == "WTB [Lith G1 Relic]"
    app.v_chat_len.set(180)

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
    app.chat_items.selection_set("c1")                      # leave out Lith G1: Axi A1 still covers the barrel
    app._chat_leave_out()
    assert app._chat_messages == ["WTB [Axi A1 Relic]"] and "1 left out" in app.lbl_chat.cget("text")
    app._chat_put_back()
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
            assert app.lbl_page.cget("text") == name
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
    assert "Add your warframe.market name" in app.chat_items._empty.cget("text")
    # only what applies to rivens: no minimum / type / vaulted, riven orders, prices on
    assert app.cb_chat_order.cget("values") == gui.core.RIVEN_ORDERS
    assert app.v_chat_order.get() == "Highest price first" and app.v_chat_prices.get() is True
    assert app.chat_items.cget("displaycolumns") == ["name", "type", "price"]

    gui.core.save_settings(wfm_user="tenno.")
    app.start()                                             # Check prices loads the rivens
    app.worker.join(timeout=10)
    run_queue(app)
    rows = [app.chat_items.rows[i] for i in app.chat_items.order]
    assert [(r["name"], r["type"]) for r in rows] == [
        ("Kuva Bramma Vexi-critacan", "Rifle"), ("Sobek Cronican", "Shotgun"), ("Lato Acri-tox", "Pistol")]
    assert app._chat_messages == ["WTS [Kuva Bramma Vexi-critacan] 500p [Sobek Cronican] 200p [Lato Acri-tox] 90p"]
    assert "3 rivens for sale by tenno." in app.lbl_chat.cget("text")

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
    app.v_chat_links.set(1)                                 # one riven link per message
    assert app._chat_messages[0] == "WTS [Lato Acri-tox] 90p PM offers" and len(app._chat_messages) == 3
    app.chat_items.selection_set("c0")
    app._chat_leave_out()
    assert len(app._chat_messages) == 2 and "Lato" not in " ".join(app._chat_messages)

    app.v_chat_kind.set("Prime sets")                       # back to buying: its own choices come back
    assert app.v_chat_start.get() == "WTB" and app.v_chat_order.get() == "Most sellers first"
    assert app.v_chat_prices.get() is False and app.chat_items.cget("displaycolumns") == ["name", "type", "price", "sellers",
                                                                                         "status"]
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
    assert f"of {len(app._chat_messages)}" in app.lbl_chat_last.cget("text") and second in app.lbl_chat_last.cget("text")
    assert "14:30" in app.lbl_chat_last.cget("text")
    last = f"m{len(app._chat_messages) - 1}"
    assert "sent" in plain(app.chat_msgs.row_tags[last]) and app.chat_msgs.seen == last
    app.v_chat_end.set("x")                                 # list rebuilt: the mark moves with the text, or goes
    assert not any("sent" in t for t in app.chat_msgs.row_tags.values())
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
    rows = [app.chat_msgs.rows[i] for i in app.chat_msgs.order]
    assert [r["len"] for r in rows] == [38, 171, "⚠ 181"]
    assert plain(app.chat_msgs.row_tags["m2"]) == ("over",) and "1 too long" in app.lbl_chat.cget("text")

    app._chat_autopost()                                    # the too-long one is skipped
    with open(gui.core.CHAT_FILE, encoding="utf-8") as f:
        assert f.read().splitlines() == app._chat_messages[:2]
    assert "skipped" in gui.messagebox.shown[-1][1]
    app._chat_copy_next()
    assert app._last_copied == "WTS [Sobek Cronican] 200p, pm me"

    app._on_close()                                         # kept for next time
    assert gui.core.load_settings()["gui"]["chat_custom"].startswith("WTS [Sobek Cronican] 200p")
    app.v_chat_kind.set("Prime sets")                       # other lists unaffected
    assert app.v_chat_start.get() == "WTB"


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
    app.v_chat_links.set(3)                                 # a lower Max links still wins
    assert [m.count("[") for m in app._chat_messages] == [3, 3]
    app.v_chat_links.set(9)                                 # a higher one can't go past 5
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
    assert "3 of 3 items for sale by tenno." in app.lbl_chat.cget("text")

    app.v_listing_show.set("Sets only")
    assert app._chat_messages == ["WTS [Ash Prime] 75p"]
    app.v_listing_show.set("Everything")
    # Leave out works for rows shown with a count or rank ("x8", "(R10)"), several at once
    rows = {app.chat_items.rows[i]["name"]: i for i in app.chat_items.order}
    app.chat_items.selection_set(rows["Primed Continuity  (R10)  x8"], rows["Ash Prime Systems Blueprint  x2"])
    app._chat_leave_out()
    assert app._chat_messages == ["WTS [Ash Prime] 75p"]
    assert "1 of 3 items" in app.lbl_chat.cget("text") and "2 left out" in app.lbl_chat.cget("text")
    app._chat_put_back()
    assert len(app.chat_items.order) == 3
    app.v_listing_type.set("Warframes")                     # the mod isn't a Warframe item
    assert app._chat_messages == ["WTS [Ash Prime] 75p [Ash Prime Systems] 34p"]
    app.v_chat_prices.set(False)
    assert app._chat_messages == ["WTS [Ash Prime] [Ash Prime Systems]"]

    app.v_chat_kind.set("My rivens for sale")               # each mode keeps its own choices
    assert app.b_search.cget("text") == "Load my rivens" and app.v_chat_prices.get() is True
    app.v_chat_kind.set("My items for sale")
    assert app.v_chat_prices.get() is False


def test_launch_menu(gui, monkeypatch, tmp_path):
    app = gui.App()
    ahk, ppink = tmp_path / "farm keys.ahk", tmp_path / "ppink.exe"
    ahk.write_text("")
    ppink.write_text("")
    started = []
    monkeypatch.setattr(gui.os, "startfile", started.append, raising=False)
    app.show_launch_menu()
    assert app.launch_menu.labels() == ["Nothing here yet - add programs and sites you use often",
                                        "Add a program or script…", "Add a website…"]          # nothing added yet
    assert app.b_launch.cget("text") == "Add a tool ▸" and app._tool_btns == []
    for f in (ahk, ppink, ppink):                                             # the same one twice: kept once
        monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda f=f, **k: str(f))
        app.launch_menu.pick("Add a program or script…")
    assert [b.cget("text") for b in app._tool_btns] == ["farm keys", "ppink"]   # each has its button straight away
    assert app.b_launch.cget("text") == "Add / organize ▸"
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
    assert [b.cget("text") for b in app._tool_btns] == ["Farm keys", "b"]        # in the list's order
    app._tool_btns[1].cget("command")()
    assert started == [str(files[1])]
    saved = gui.core.load_settings()["gui"]["launchers"]
    assert [(i["name"], bool(i.get("button"))) for i in saved] == [("Farm keys", True), ("a", False), ("b", True)]
    assert [b.cget("text") for b in gui.App()._tool_btns] == ["Farm keys", "b"]  # still there next time
    app.tools_tree.selection_set("t0")
    app.tool_remove()                                               # removing a tool removes its button
    assert [b.cget("text") for b in app._tool_btns] == ["b"] and rows() == ["a", "b"]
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
    start, site = app._tool_pics[gui.current_mode()]                # none of its own: a mark, another one for websites
    assert start is not site and [b.cget("image") for b in app._tool_btns[1:]] == [start, site]
    app.cfg["theme"] = "light" if gui.current_mode() == "dark" else "dark"
    app.apply_theme()                                               # drawn afresh in the new theme's colours
    assert app._tool_btns[1].cget("image") is app._tool_pics[gui.current_mode()][0] is not start

    said, it = [], app.cfg["launchers"][0]
    monkeypatch.setattr(gui.messagebox, "showinfo", lambda _t, text: said.append(text))
    monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda **k: str(tmp_path / "plain.exe"))
    app._tool_icon_menu(it, 0, 0)
    app.tool_icon_menu.pick("Choose an icon…")
    assert "no icon in plain.exe" in said[0] and "icon" not in it   # nothing in there: kept as it was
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
    assert g1["what"] == "Ready - 5 Int" and plain(app.runs.row_tags[app.runs.order[0]]) == ("ready",)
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
    assert "Priced 2 relic(s) for 4 run(s)" in app.v_status.get()
    rows = {(app.runs.rows[i]["relic"], app.runs.rows[i]["ref"]): app.runs.rows[i] for i in app.runs.order}
    assert rows[("Axi A1", "Rad")]["missions"] == "20+"                # 4b4: one mission a cycle
    assert rows[("Lith G1", "Int")]["missions"] == "8"                  # 2b2: 4 cycles x 2 missions
    assert rows[("Axi A1", "Rad")]["alts"] == "none"                   # Ash Prime Systems: only in Axi A1
    assert rows[("Lith G1", "Int")]["alts"] == "1 relic · you own 1"    # Akstiletto Prime Barrel: in Axi A1 too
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
    assert "not recognised: frost" in app.lbl_runs.cget("text")
    app.v_runs_ducats.set("Any part")                                   # Lith G1: Akstiletto (45), Soma (15)
    assert list(app.prime_rows.order) == ["Axi A1", "Lith G1"]           # owned first
    assert app.prime_rows.rows["Lith G1"]["name"] == "Akstiletto Prime Barrel  (45 · 11%)   ·   Soma Prime Barrel  (15 · 25.33%)"
    app.v_runs_hide_none.set(True)
    assert list(app.prime_rows.order) == ["Axi A1"]
    assert "Found the relics for 3 Prime(s)" in app.v_status.get()


def test_relic_runs_mixed_message(gui, web):
    core.record_relic_update({"Axi A1": 2}, [("Axi A1", "Radiant", 2)], "AlecaFrame")
    app = gui.App()
    open_page(app, "Relic Runs")
    app.runs_text.insert("1.0", "Lith G1, Ash 4b4r\n")                  # a relic and a Prime, Radiant
    app._runs_changed()
    assert [r["relic"] for r in app._runs] == ["Lith G1"]               # Primes need the drop tables first
    app.start()
    run(app)
    rows = {app.runs.rows[i]["relic"]: app.runs.rows[i] for i in app.runs.order}
    assert set(rows) == {"Lith G1", "Axi A1  (Ash)"}                    # Ash: every relic with Ash parts
    ash = rows["Axi A1  (Ash)"]
    assert (ash["ref"], ash["method"], ash["what"]) == ("Rad", "4b4", "Ready - 2 Rad")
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
    assert labels == ["Copy Ash Prime Systems Blueprint", "Copy as chat link", "-", "Copy all 3 shown",
                      "Copy all 3 shown as chat links", "Send all 3 shown to Trade Chat…"]
    app.row_menu.pick("Copy as chat link")
    assert app._last_copied == "[Ash Prime Systems]"
    app.row_menu.pick("Copy all 3 shown")
    assert app._last_copied == "Orphan Prime Stock\nAsh Prime Systems Blueprint\nAkstiletto Prime Barrel"
    chat_names = lambda: [app.chat_items.rows[i]["name"] for i in app.chat_items.order]
    app.row_menu.pick("Send all 3 shown to Trade Chat…")             # priced parts -> the Prime parts list
    assert app.nb.cur == 5 and app.v_chat_kind.get() == "Prime parts" and app.v_chat_min.get() == 42
    assert chat_names() == ["Orphan Prime Stock", "Ash Prime Systems Blueprint", "Akstiletto Prime Barrel"]
    open_page(app, "Prime Parts", mine=False)
    app.v_filter.set("ash")                                           # a search Trade Chat can't do itself
    app._row_menu(app.parts, ev)
    app.row_menu.pick("Send all 1 shown to Trade Chat…")
    assert app.v_chat_min.get() == 50 and chat_names() == ["Ash Prime Systems Blueprint"]   # Orphan left out
    assert "1 others left out" in app.v_status.get()
    app._chat_put_back()
    assert len(chat_names()) == 2
    open_page(app, "Prime Parts", mine=False)                         # only the ones you selected
    app.v_filter.set("")
    app.parts.selection_set("orphan_prime_stock", "akstiletto_prime_barrel")
    app._row_menu(app.parts, types.SimpleNamespace(x_root=0, y_root=0, y="orphan_prime_stock"))
    app.row_menu.pick("Send 2 selected to Trade Chat…")
    assert chat_names() == ["Orphan Prime Stock", "Akstiletto Prime Barrel"]
    # a list without prices (a part's relics) still goes to Custom messages
    app.chat_custom.insert("1.0", "my old message")
    app.all_pane.relics.insert("", "end", iid="r0", values=("Axi A1", "Rare", "2%", "10%", "Yes"))
    app._row_menu(app.all_pane.relics, ev)
    app.row_menu.pick("Send all 1 shown to Trade Chat…")             # asks first (fake: yes), then replaces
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
    assert "Ctrl+F9  -  send the next message" in explained and "Alt+A posts on its own" in explained
    assert "Ctrl+F9 sends the next one, Alt+A = automatic, F12 = quit" in app.v_status.get()
    text = open(gui.core.AUTOPOST_FILE, encoding="utf-8-sig").read()
    assert "^F9:: SendNext()" in text and "!a:: ToggleAuto()" in text and "F7:: ShowLast()" in text
    dlg = gui.SettingsDialog(app)
    dlg.reset()                                                    # Reset to defaults puts the F-keys back
    assert [dlg.v_keys[a].get() for a in ("next", "auto")] == ["F9", "F10"]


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
    app.row_menu.pick(f"Send all {len(shown)} shown to Trade Chat…")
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
    assert app.lbl_page.cget("text") == "Relic Runs"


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
    assert dlg.lbl_relics.cget("text").startswith("Tip: to host relics, select them")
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
    app.runs_text.insert("1.0", "MaBriO hosts: @Traces Lith 4b4 Intact 1/4 | 8 Daily TennoBaum\n")
    app._runs_changed()
    row = app.runs.rows[app.runs.order[0]]
    assert (row["host"], row["relic"], row["ref"], row["what"]) == ("MaBriO", "Traces Lith", "Int",
                                                                     "Ready - 6 Int")   # every Lith relic counts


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
    assert [b.cget("text") for b in app._tool_btns] == ["warframe.market", "Example"]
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
        app.q.put(msg)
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
    app.toggle_trade_watch()                                         # first time: pick the area first
    assert app.trade_watch is None and len(picked) == 1
    picked[-1]((100, 200, 400, 300))
    assert app.cfg["watch_area"] == [100, 200, 400, 300] and core.load_settings()["gui"]["watch_area"]
    tw = app.trade_watch
    assert tw is not None and app.b_watch.cget("text") == "Trade Watch · on"

    wait_for(app, "watch_read")
    assert FakeReader.areas[-1] == (100, 200, 400, 300)
    assert tw.relics == [("Axi A1", "Radiant"), ("Lith G1", None)]
    rows = lambda: [tw.tree.rows[i] for i in tw.tree.order]
    end = time.time() + 5                                            # saved prices first, then live ones
    while not (rows() and rows()[0]["best"] == "Ash Prime Systems Blueprint") and time.time() < end:
        time.sleep(0.02)                                             # (until A1's best part has its price)
        run_queue(app)
    rows = rows()
    assert [r["relic"] for r in rows] == ["Axi A1 Rad", "Lith G1"]
    a1 = rows[0]
    assert a1["best"] == "Ash Prime Systems Blueprint" and a1["own"] == 2 and a1["pay"] != ""
    tw.tree.sel = (tw.tree.order[0],)                               # click a relic: what's in it, priced
    tw._pick_row()
    assert tw.lbl_parts.cget("text").startswith("Inside Axi A1")
    parts = [tw.parts.rows[i] for i in tw.parts.order]
    assert parts[0]["name"] == "Ash Prime Systems Blueprint" and parts[0]["price"] not in ("", "?")
    app._sort(tw.tree, "relic", False)                               # sortable, and stays sorted when redrawn
    app._sort(tw.tree, "relic", False)
    assert [tw.tree.rows[i]["relic"] for i in tw.tree.order] == ["Lith G1", "Axi A1 Rad"]
    tw._list_rows = None
    tw._draw()
    assert [tw.tree.rows[i]["relic"] for i in tw.tree.order] == ["Lith G1", "Axi A1 Rad"]
    assert re.match(r"Read in \d+\.\ds: Trade with Tenno", tw.lbl_seen.cget("text"))    # and how long it took

    FakeReader.lines = ["nothing here"]                              # trade closed
    end = time.time() + 5
    while tw.relics and time.time() < end:
        time.sleep(0.02)
        run_queue(app)
    assert tw.relics == [] and tw.tree.order == []

    app.toggle_trade_watch()                                         # off again
    assert app.trade_watch is None and tw.stop_evt.is_set()
    assert app.b_watch.cget("text") == "Trade Watch"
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


def test_trade_watch_chat_mode_keeps_every_relic_seen(gui, monkeypatch):
    monkeypatch.setattr(core, "ScreenReader", FakeReader)
    monkeypatch.setattr(FakeReader, "lines", ["Tenno: WTS [Axi A1 Relic] [Lith G1 Relic] 3p each"])
    monkeypatch.setattr(gui.sys, "platform", "win32")
    monkeypatch.setattr(gui, "WATCH_SECS", 0.05)
    app = gui.App()
    app._preload()
    run_queue(app)
    app.cfg["watch_area"] = [0, 0, 100, 100]
    app.start_trade_watch()
    tw = app.trade_watch
    picked = []
    monkeypatch.setattr(gui, "AreaPicker", lambda master, done, **k: picked.append(done))
    monkeypatch.setattr(app, "after", lambda ms, fn: fn() if ms == 300 else None)
    looks, (_look, area, tags, listed, _top, _shot) = {}, tw.opt_boxes
    monkeypatch.setattr(tw.b_clear, "pack", lambda **k: looks.__setitem__("clear", True), raising=False)
    monkeypatch.setattr(tw.b_clear, "pack_forget", lambda: looks.__setitem__("clear", False), raising=False)
    on = lambda: [b in tw.opts.items for b in (tags, listed)] + [looks["clear"]]           # which options are on screen
    tw._show_mode()
    assert on() == [True, True, False] and area in tw.opts.items
    tw.v_mode.set(gui.WATCH_MODES["chat"])
    tw._switch_mode()                                                 # no chat area yet: pick one
    assert on() == [False, False, True]                               # chat has no labels, and always its list
    assert app.cfg["watch_mode"] == "chat" and len(picked) == 1
    picked[-1]((10, 600, 500, 300))
    assert app.cfg["watch_area_chat"] == [10, 600, 500, 300] and app.cfg["watch_area"] == [0, 0, 100, 100]

    FakeReader.areas.clear()
    end = time.time() + 5
    while len(tw.found) < 2 and time.time() < end:
        time.sleep(0.02)
        run_queue(app)
    assert set(FakeReader.areas) == {(10, 600, 500, 300)}
    tw._add_chat([{"relic": None, "ref": None, "tier": "Neo"}])       # half-read names never make the list
    FakeReader.lines = ["Other: WTB [Lith G1 Relic]"]                 # chat scrolled: A1 kept in the list
    end = time.time() + 1
    while time.time() < end:
        time.sleep(0.02)
        run_queue(app)
    assert {f["relic"] for f in tw.found} == {"Axi A1", "Lith G1"}
    assert not any(t.shown for t in tw.tags)
    assert "2 relics seen in chat" in tw.lbl.cget("text")
    assert gui.unread_name({"tier": "Neo", "maybe": ["Neo I2", "Neo L2"]}) == "Neo I2/L2 ?"
    assert gui.unread_name({"tier": "Neo", "maybe": None}) == "Neo ?"
    assert not tw.hidden and tw.lbl_shot.cget("text") == ""           # in screenshots, and still reading
    FakeReader.areas.clear()
    end = time.time() + 5
    while not FakeReader.areas and time.time() < end:
        time.sleep(0.02)
    assert FakeReader.areas
    tw._clear_chat()
    assert tw.found == [] and tw.tree.order == []
    app.stop_trade_watch()


def test_trade_watch_says_it_needs_windows(gui, monkeypatch):
    monkeypatch.setattr(gui.sys, "platform", "linux")
    app = gui.App()
    app.toggle_trade_watch()
    assert app.trade_watch is None and "only works on Windows" in gui.messagebox.shown[-1][1]


def test_trade_watch_labels_go_under_each_relic(gui, monkeypatch):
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
    while not (len(texts()) == 2 and "Ash Prime Systems BP" in texts()[0]) and time.time() < end:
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

    class User32:
        def GetParent(self, hwnd):
            return 0

        def PhysicalToLogicalPointForPerMonitorDPI(self, hwnd, ref):
            pt = ref._obj
            pt.x, pt.y = round(pt.x / 1.25), round(pt.y / 1.25)       # 125% scaling
            return 1
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(user32=User32()), raising=False)
    w = types.SimpleNamespace(winfo_id=lambda: 7)
    assert gui.to_tk_point(500, 250, w) == (400, 200)
    monkeypatch.delattr(ctypes, "windll")
    assert gui.to_tk_point(500, 250, w) == (500, 250)                 # no Windows: unchanged


def test_trade_watch_cards_fit_the_gap_with_display_scaling(gui, monkeypatch):
    # two slots side by side, 200 screen px apart: at 125% the card may be at most 160 - 8 Tk px wide
    monkeypatch.setattr(gui, "to_tk_point", lambda x, y, w: (int(x / 1.25), int(y / 1.25)))
    app = gui.App()
    tw = types.SimpleNamespace(app=app, found=[
        {"relic": "Axi A1", "ref": None, "tier": "Axi", "box": (100, 300, 40, 12), "name_box": (100, 300, 80, 12)},
        {"relic": "Lith G1", "ref": None, "tier": "Lith", "box": (300, 300, 40, 12), "name_box": (300, 300, 80, 12)}],
        by_name={}, tags=[], v_tags=types.SimpleNamespace(get=lambda: True),
        tree=types.SimpleNamespace(delete=lambda *a: None, get_children=lambda: [], insert=lambda *a, **k: None,
                                   yview=lambda: (0.0, 1.0)),
        lbl=gui.ttk.Label(), chat=False, buyers=False,
        _note_labels=lambda: None)
    tw._total_text = lambda hit: gui.TradeWatch._total_text(tw, hit)
    tw.tree.selection_set, tw.sel_relic, tw._fill_parts = lambda iid: None, None, lambda: None
    widths = []
    monkeypatch.setattr(gui, "RelicTag", lambda master: types.SimpleNamespace(
        show=lambda x, y, parts, hit, max_w: widths.append(max_w), hide=lambda: None))
    gui.TradeWatch._draw(tw)
    assert widths == [152, 152]


def test_trade_watch_total_line(gui):
    app = gui.App()
    app.cfg["threshold"] = 40
    row = lambda price: {"known": True, "best": "X", "price": price, "thin": False, "ev_intact": 3.0,
                         "ev_radiant": 6.0, "ev_by": {}, "ev_thin": False, "outlook": ("", "", "")}
    tw = types.SimpleNamespace(found=[{"relic": "Axi A1"}, {"relic": "Lith G1"}, {"relic": None}, {"relic": "Neo Z10"}],
                               by_name={"Axi A1": row(50), "Lith G1": row(20)}, chat=False)
    hit = lambda r: bool(r and r["price"] >= 40)
    pay = int(sum(core.max_pay(p, 3.0, 6.0) for p in (50, 20)))
    assert gui.TradeWatch._total_text(tw, hit) == \
        f"4 relics  ·  pay up to {pay}p total  ·  1 over your min  ·  1 not read  ·  1 checking"
    tw.found = []
    assert gui.TradeWatch._total_text(tw, hit) == "Watching - no relics in the area yet"
    tw.chat = True                                                    # chat: a count, no total to pay
    tw.found = [{"relic": "Axi A1"}, {"relic": "Lith G1"}, {"relic": "Neo Z10"}]
    assert gui.TradeWatch._total_text(tw, hit) == "3 relics seen in chat  ·  1 over your min  ·  1 checking"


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
    tw.on_read(["AXI A1 RELIC", "LITH G1 RELIC"])
    tw.on_read(["LITH G1 RELIC", "AXI A1 RELIC"])                # read in the other order: not priced again
    assert priced == [("Axi A1", "Lith G1")]
    tw.on_read(["LITH G1 RELIC"])
    assert priced[-1] == ("Lith G1",)
    tw.on_error("boom")
    tw.on_read(["LITH G1 RELIC"])                                # same as before the error: the line comes back
    assert "Can't read" not in tw.lbl.cget("text")
    # a stopped Trade watch's last messages don't reach the next one
    app.stop_trade_watch()
    app.start_trade_watch()
    app.q.put(("watch_read", (["AXI A1 RELIC"], None), 0.1, tw))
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
    assert "lastData.dat not found" in app.v_status.get()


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
                                winfo_reqheight=lambda: 700)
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
    assert row["ranks"] == "300× R0, R10" and row["max"] == 30 and row["spare_worth"] == 3
    assert app.lbl_inv_total.cget("text") == "1 shown  ·  spares worth 3p"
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
    assert "Price" in cv.texts() and "90d" in cv.texts()
    assert cv.count("line") >= 4                                          # grid lines + the price line
    # hover: the day under the mouse
    pts, X, Y, px0, px1, py0, py1 = app.all_pane.card._plot
    app.all_pane.card._hover(types.SimpleNamespace(x=X(pts[-1][0]), y=py0 + 5))
    assert "42p avg" in cv.items[app.all_pane.card._head][2]["text"] and cv.count("line", "hover") == 1
    app.all_pane.card._hover(None)
    assert cv.items[app.all_pane.card._head][2]["text"] == "Price" and cv.count("line", "hover") == 0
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
    app.cfg.update(watch_mode="buyers", watch_area_chat=[10, 600, 500, 300], aleca_dat=True, threshold=40)
    app.start_trade_watch()
    tw = app.trade_watch
    assert tw.buyers and not tw.chat and app.watch_area_key() == "watch_area_chat"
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
    tw.on_read((lines, core.buyers_in_chat(lines, tw._book(d)), "buyers"))
    assert list(rows())[-1] == "Syruplite" and len(rows()) == 3 and rows()["Syruplite"]["offer"] == "50p"     # same place
    assert beeps == [1]
    tw.on_read((lines, [], "chat"))                                      # read in the other mode, before a switch
    assert len(rows()) == 3
    tw._clear_chat()
    assert tw.buy_tree.order == [] and "nobody wants" in tw.lbl.cget("text")
    tw.v_mode.set(gui.WATCH_MODES["chat"])
    tw._switch_mode()                                                    # same chat box: no new area to pick
    assert app.cfg["watch_mode"] == "chat" and app.watch_area_key() == "watch_area_chat"
    app.stop_trade_watch()


def buyers_window(gui, monkeypatch, lines, rivens=(), **cfg):
    """Trade Watch in Buyers mode, by the game's letters, with one look taken: (app, tw, look(lines), who is where)."""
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
    app.cfg.update(watch_mode="buyers", watch_area_chat=[10, 600, 500, 300], aleca_dat=True, threshold=40, **cfg)
    monkeypatch.setattr(gui.sys, "platform", "win32")
    app.start_trade_watch()
    monkeypatch.setattr(gui.sys, "platform", "linux")
    tw = app.trade_watch

    def look(lines, secs=1):
        """[(time, who, text)] in chat, secs after the last look."""
        tw.clock += secs
        found = core._buyers([(t, who, [text]) for t, who, text in lines], tw._book(app._data), str.__eq__)
        tw.on_read((["[%s] %s: %s" % x for x in lines], found, "buyers"))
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
    tw.on_read(([], [], "buyers"))                                           # in another tab: nothing runs out
    tw.clock_at -= 900
    tw.on_read(([], [], "buyers"))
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
    tw.on_read(([], [], "buyers"))                                           # in another tab: only what's too old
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
    assert green() == {"Ann", "Bob"} and "no price named" in tw.lbl_green.cget("text")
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
    assert "bad offer, 1p under Worth" in tw.lbl_buyer.cget("text")
    assert "great" not in tw.lbl.cget("text")
    assert shown("WTB [Lavos Prime] set") == ("", "")                        # no price: neither
    assert shown("WTB [Lavos Prime Systems] 60p") == ("Great", "60p ★")
    # one price behind two things: for each, or for both? 70p is a lot for one, but not for the two of them
    assert shown("WTB [Lavos Prime Set][Saryn Prime Set] 80p") == ("hit", "80p?")
    assert shown("WTB [Lavos Prime Set][Saryn Prime Set] 130p") == ("Great", "130p? ★")    # good even for both together
    tree.sel = (tree.get_children()[0],)
    tw._pick_buyer()
    assert tw.lbl_buyer.cget("text").count("Great offer even if the 130p is for all 2 together: 43p over Worth") == 1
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
    # mods: a price that's great for R0 can be meant for a maxed one
    assert shown("WTB [Bite] 38p") == ("hit", "38p") and shown("WTB [Bite] R0 38p") == ("Great", "38p ★")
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


def test_buyers_who_name_no_rank_pay_for_the_one_you_have(gui, monkeypatch, nothing_starts_for_real):
    """Only a maxed one to sell: its price everywhere, and the whisper says maxed. A partly ranked one: its rank, no price."""
    app, tw, look, places = buyers_window(gui, monkeypatch, [], whisper_text="i have {items}", whisper_boost=20, whisper_least=5,
                                          whisper_high=50, whisper_high_least=15, whisper_round=5)
    cat = [{"slug": s, "tags": [t], "maxRank": 10, "i18n": {"en": {"name": n}}} for s, n, t in (
        ("bite", "Bite", "mod"), ("maul", "Maul", "mod"), ("rage", "Rage", "mod"), ("arcane_grace", "Arcane Grace", "arcane_enhancement"))]
    own = {"bite": ({10: 1}, 0), "maul": ({0: 1, 10: 1}, 0), "rage": ({5: 1, 10: 1}, 1), "arcane_grace": ({3: 1, 10: 1}, 0)}
    tw.book = core.BuyerBook(cat, {})
    tw.book.own({i["slug"]: {"name": core.name_of(i), "tab": core._tab_of(i), "max_rank": 10, "ranks": own[i["slug"]][0],
                             "equipped": own[i["slug"]][1], "in_use": {10: own[i["slug"]][1]}, "have": sum(own[i["slug"]][0].values())} for i in cat}, {}, [])
    assert [tw.book.rank_left(i["slug"]) for i in cat] == ["max", None, 5, "max"] and tw.book.rank_left("nope") is None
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
    assert line("WTB [Bite]") == ("62p max", "Copy 75p", "Copy 95p", "[Bite] maxed 75p", "[Bite] maxed 95p", 3)
    assert "yours is maxed" in (setattr(tw, "sel_buy", tw.buys[0]), tw._show_buyer(), tw.lbl_buyer.cget("text"))[2]
    monkeypatch.setattr(tw, "_warn_old", lambda secs: None)                  # F9 says the same
    tw.v_whisper.set(True)
    tw._put_on_list(tw.buys[0], None)
    assert open(core.WHISPER_FILE, encoding="utf-8").read().rstrip().endswith("[Bite] maxed 75p")
    tw._put_on_list(tw.buys[0], None)
    tw.v_whisper.set(False)
    assert line("WTB [Arcane Grace]")[3] == "[Arcane Grace] maxed 75p"
    # what they offer is against that price too, and it's still what the whisper asks
    assert line("WTB [Bite] 20p")[3] == "[Bite] maxed 20p" and tw.buy_good[tree.get_children()[0]]["offer"] == "Bad"
    # one at each rank, or a rank named: as before
    assert line("WTB [Maul]") == ("10p / 62p max", "Copy 15p", "Copy 25p", "[Maul] 15p", "[Maul] 25p", 0)
    assert line("WTB [Bite] R10")[3] == "[Bite] r10 75p"
    # partly ranked (the maxed one is in a build): neither price
    assert line("WTB [Rage]") == ("", "Copy", "", "[Rage] r5", "[Rage] r5", 0)
    assert "There's no price for that rank" in (setattr(tw, "sel_buy", tw.buys[0]), tw._show_buyer(), tw.lbl_buyer.cget("text"))[2]
    assert line("WTB [Rage] 12p")[3] == "[Rage] r5 12p"
    tw.buy_prices["bite"] = (10, None)                                       # no maxed price known: not the R0 one
    assert line("WTB [Bite]")[:4] == ("", "Copy", "", "[Bite] maxed")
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
        ["1 (rank up)", "1 max", "6 R0 / 1 max", "1 R0", "1 R0"]            # (Eve: the maxed one is in a build)
    assert row("Cat")["worth"] == "4p / 80p max" and row("Eve")["worth"] == "4p"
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
    assert to() == ["Cat", "Gus"] and "1 Bob (skipped: none left at that rank)" in tw.lbl_list.cget("text")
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
    shot = tw.opt_boxes[5]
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
        return [], []
    monkeypatch.setattr(core, "read_buyers", read)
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
    assert app.b_watch.cget("text") == "Trade Watch · on" and app.b_watch.cget("style") == "NavLive.TButton"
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
    assert start.cget("text") == "Start" and app.b_watch.cget("text") == "Trade Watch" and "off" in app.lbl_watch_off.cget("text")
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
    app.q.put(("watch_read", ([], [], "buyers"), 0.1, tw))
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
    assert to() == ["Bob"] and "Barrel" not in lines()[0][2] and "1 Ann (skipped: none left)" in tw.lbl_list.cget("text")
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
    pick("Ann")                                                              # a line above it: the other one closes at once
    assert list(cards()) == ["Ann"] and not tree.item(b, "open")
    c = pick("Cat")                                                          # one under it: what's above stays, or Cat's line would
    assert list(cards()) == ["Ann", "Cat"] and len(tw.cards) == 2            # move away from under the mouse
    assert tw.cards[0]["text"].cget("text") == A[2] and tw.lbl_buyer.cget("text") == C[2]
    look([A, B, C])
    assert list(cards()) == ["Ann", "Cat"]
    clock[0] += gui.BUY_MOUSE_SECS + 1                                       # the mouse is somewhere else
    look([A, B, C])
    assert list(cards()) == ["Cat"] and len(tw.cards) == 1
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
    assert places() == [] and "Click a line to read what they wrote" in tree._empty.cget("text")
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
    assert list(app.nav) == [p for _group, pages in gui.NAV for p in pages]
    assert app._page() == "Relics" and app.nb.cur == gui.TAB_MINE           # first start: your relics
    for name in gui.PAGES:
        app.go(name)
        assert app._page() == name and app.lbl_page.cget("text") == name
        assert [n for n, b in app.nav.items() if b.cget("style") == "NavOpen.TButton"] == [name]
        assert app.cfg["page"] == name
    app._next_page(1)                                                       # Ctrl+Tab goes round
    assert app._page() == gui.PAGES[0]
    app._next_page(-1)
    assert app._page() == gui.PAGES[-1]
    app.save_cfg()
    assert gui.App()._page() == gui.PAGES[-1]                               # opens where you left off
    core.save_settings(gui={**core.load_settings()["gui"], "page": "My Relics"})      # a page that's gone: the first one
    assert gui.App()._page() == "Relics"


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
    assert {"find", "has", "neg", "shape"} <= on() and "more" not in on() and "clear" not in on()
    app.v_riven_shape.set("2p1n")
    assert "clear" in on()
    app._clear_riven_filters()
    assert app.v_riven_shape.get() == "Any +/-" and "clear" not in on()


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
    assert app.v_status.get() == "Prices are up to date." and app.b_search.cget("state") == "normal"
    assert sorted(web.price_calls()) == sorted(set(web.price_calls())) and len(web.price_calls()) == 3   # each part once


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
    assert app.mine.order == ["Axi A1"] and app.v_status.get().startswith("1 of your 2 kinds")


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
    assert app.v_status.get().startswith("Not checked")
    app.start()
    answer(app, "stop")
    assert not web.price_calls()
    app.start()
    answer(app, 0)
    assert len(web.price_calls()) == 4 and app.v_status.get().startswith("Found")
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
    answer(app, 0)                                                 # prices, then sellers: one question
    assert len(asks) == 1 and "Prices and sellers checked" in app.v_status.get()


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
    assert app.v_status.get().startswith("Found") and app._rivens_busy()
    assert app.b_stop.cget("state") == "normal"                    # still something to stop
    app.stop()
    first.join(5)
    app._poll()
    assert app.v_status.get() == "Rivens: stopped, prices so far are saved." and app.b_stop.cget("state") == "disabled"


def test_riven_prices_from_the_file_and_looked_up_now(gui, monkeypatch, data_dir):
    from test_core import INV_CATALOGUE, INV_DAT, INV_INFO, RIVEN_DAT, RIVEN_INFO
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), time.time(),
                       core.inventory_rivens(RIVEN_DAT, RIVEN_INFO))
    app = gui.App()
    app._data = {"catalogue": INV_CATALOGUE}
    app.cfg["aleca_dat"] = True
    open_page(app, "Rivens")
    monkeypatch.setattr(core, "get", lambda *a: {"data": []})
    monkeypatch.setattr(core, "http_bytes", lambda url, timeout=30: json.dumps(
        {"format": 1, "day": time.strftime("%Y-%m-%d", time.gmtime(time.time() - core.DAY)),
         "weapons": {"hek": [9, 10], "sobek": [20, 30]}}).encode())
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
    app.start()
    done()
    t = app.inv_trees["Rivens"]
    lows = lambda: {t.set(i, "name").split()[0]: t.set(i, "low") for i in t.get_children("")}
    assert lows()["Hek"] == "9" and lows()["Sobek"] == "20" and loaded == ["Tenno"]      # your own: always from your profile
    assert app.v_status.get().startswith("Rivens: trash prices from ") and app.v_status.get().endswith("listings from now.")
    asked.clear()
    hek = next(r for r, _ in app._inv_rows.values() if r["weapon"] == "Hek")
    app._start_riven_prices([hek], live=True)
    done()
    assert len(asked) == 1 and lows()["Hek"] == "4" and lows()["Sobek"] == "20"
    assert app.v_status.get() == "Hek: 4p is the least anyone online asks now."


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

    def draw(rivens, path, title, prices, preview):
        drawn.append(([r["weapon"] for r in rivens], title, prices))
        for p in (path, preview):
            with open(p, "wb") as f:
                f.write(title.encode())
    monkeypatch.setattr(core, "save_riven_picture", draw)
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
    d = app.open_riven_picture()
    app._poll()
    assert len(drawn[-1][0]) == 1
    monkeypatch.setattr(core, "save_riven_picture", lambda *a, **k: 1 / 0)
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
    app.row_menu.pick("Send all 3 shown to Trade Chat, no prices…")
    assert "[Sobek Crita-acrican]" in text() and "1000p" not in text() and "Hek" not in text()   # Hek: in a build
    open_page(app, "Rivens")
    app._row_menu(t, ev)
    app.row_menu.pick("Send all 3 shown to Trade Chat…")
    assert "[Sobek Crita-acrican] 1000p" in text()
    open_page(app, "Rivens")
    t.selection_set("r0", "r1")
    app._row_menu(t, ev)
    app.row_menu.pick("Send 2 selected to Trade Chat, no prices…")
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
    assert shown("market", "vs", "deal") == [("40", "-50%", "Great"), ("", "", ""), ("40", "+50%", "Great"),
                                             ("40", "0%", "OK"), ("40", "-3%", "Bad")]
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
    assert "market" not in app.trades._show and "best" in app.trades._show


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
    assert (riven["rank"], riven["notes"]) == (None, ["Rivens aren't ranked"])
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


def test_mods_start_with_what_yours_are_worth(gui, web):
    app = gui.App()
    for name in ("Mods", "Arcanes"):
        t = app.inv_trees[name]
        assert app._last_sort[str(t)] == ("worth", True, True)
    assert "worth" not in app.INV_GIVE_WAY["Mods"]                 # so it's never the one left out
    t = app.inv_trees["Mods"]
    blank = dict.fromkeys(t._col_ids, "")
    for iid, worth in (("a", 5), ("b", ""), ("c", 90)):
        t.insert("", "end", iid=iid, values=[{**blank, "name": iid, "worth": worth}[c] for c in t._col_ids])
    app._reapply_sort(t)
    assert list(t.get_children("")) == ["c", "a", "b"] and "▼" in t.headings["worth"]["text"]
    app._sort(t, "worth", True)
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
    assert tw._left_out(b) == "Leaves out Soma Prime Barrel: the message is full" and tw._left_out(b) in tw._button_tip(bob, "copy")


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
    app.row_menu.pick("Send all 2 shown to Trade Chat, no prices…")
    assert text() == "WTS [Kronen Prime]" and tick() == (False, "normal")
    click(True)
    assert text() == "WTS [Kronen Prime] 50p"
    app.chat_custom.delete("1.0", "end")                                 # nothing to add or leave out
    app._chat_custom_changed(force=True)
    assert tick() == (False, "disabled")


def test_trade_chat_short_relic_names(gui, web, data_dir):
    app = gui.App()
    app._data = None
    open_page(app, "Trade Chat")
    relics = [f"[{e} C{n} Relic]" for n in range(1, 16) for e in ("Lith", "Neo")]
    assert app.v_chat_kind.get() == core.CHAT_KINDS[0] and app.v_chat_short.get() is False        # off unless you tick it
    assert app.chat_short_box in app.chat_opts.items

    def show():
        app.chat_msgs.delete(*app.chat_msgs.get_children())
        app._show_chat_messages(relics)
        return app._chat_messages
    assert len(show()) > 1
    app.v_chat_short.set(True)
    app.v_chat_links.set(5)                                              # they aren't links: no limit on those
    app.v_chat_end.set("6:15p")
    cs = ",".join(f"C{n}" for n in range(1, 16))
    assert show() == [f"WTB Lith {cs} Neo {cs} 6:15p"]
    app.v_chat_kind.set("Prime sets")                                    # only for relics
    assert app.chat_short_box not in app.chat_opts.items and not app.v_chat_short.get()
    app.v_chat_kind.set(core.CHAT_KINDS[0])                              # and remembered there
    assert app.v_chat_short.get() and app.chat_short_box in app.chat_opts.items
