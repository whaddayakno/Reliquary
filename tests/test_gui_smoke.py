"""Drives the GUI's logic end to end against a fake tkinter and fake web APIs (no screen needed)."""
import csv
import threading
import time
import importlib
import sys
import re
import types

import pytest
from fake_tkinter import build_modules

import reliquary_core as core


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


def test_find_parts_flow(gui, tmp_path):
    core.save_inventory_text("Lith G1 x3\nAxi A1 x2\n")
    app = gui.App()
    assert app.b_search.cget("text") == "🔍 Find parts"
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
    assert (ak["steady"], ak["trend"], ak["sold"], ak["owned"]) == ("42", "+20%", 6, 5)   # in Lith G1 + Axi A1
    assert (orphan["trend"], orphan["owned"]) == ("−20%", "")                             # falling; no relic owned
    assert (ash["trend"], ash["owned"]) == ("0%", 2)                                      # flat; Axi A1 x2
    app._sort(app.parts, "trend", True)                  # "−20%" sorts as a number
    assert app.parts.order[0] == "akstiletto_prime_barrel" and app.parts.order[-1] == "orphan_prime_stock"

    app.parts.selection_set("akstiletto_prime_barrel")
    app._fill_relics()
    assert [r["status"] for r in app.relics.rows.values()] == ["No", "Yes"]   # Vaulted: Lith G1 no, Axi A1 yes

    app._sort(app.parts, "steady", True)        # lowest-first after toggling
    app.export()
    with open(tmp_path / "export.csv", encoding="utf-8") as f:
        assert len(list(csv.DictReader(f))) == 3


def test_settings_and_theme(gui):
    app = gui.App()
    assert gui.current_mode() == "light"
    app.toggle_theme()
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
    monkeypatch.setattr(core, "fetch_catalogue", lambda p: (_ for _ in ()).throw(RuntimeError("boom")))
    app.start()
    run(app)
    assert gui.messagebox.shown and "boom" in gui.messagebox.shown[-1][1]
    assert app.b_search.cget("state") == "normal"           # buttons re-enabled after a failure


def test_relic_lookup_tab(gui, tmp_path):
    core.save_inventory_text("Axi A1 x7\n")
    app = gui.App()
    app.nb.cur = 2
    app._tab_changed()
    assert app.b_search.cget("text") == "🔍 Look up"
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
    app.nb.cur = 2
    app._tab_changed()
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
    assert len(web.price_calls()) == first + 2               # ↻ Refresh prices: checked live again
    assert sum(u.endswith("/items") for u in web.calls) == 1  # item list loaded once, kept in memory


def test_lookup_keeps_selection_while_prices_update(gui):
    app = gui.App()
    app.nb.cur = 2
    app._tab_changed()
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

    app.nb.cur = 0
    app._tab_changed()
    assert app.b_search.cget("text") == "🔍 Find parts"


def test_history_window_records_alecaframe_changes(gui, web, tmp_path):
    from conftest import aleca_body, aleca_record
    core.save_settings(aleca_token="tok")
    app = gui.App()
    app.nb.cur = 1                   # My Relics: Get from AlecaFrame, then History…
    app._tab_changed()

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
    trees = [app.parts, app.relics, app.mine, app.contents, app.lookup, app.lookup_parts, app.history,
             app.hist_parts, app.trades, app.trade_parts, app.runs, app.run_alts, app.run_parts, app.prime_rows]
    for t in trees:
        names = ("name", "refs", "match", "outlook", "gave", "got", "what", "with", "host") + \
            (() if t is app.trades else ("best",))  # long text
        for cid in t.cols:
            h, c = t.headings[cid]["anchor"], t.columns[cid]["anchor"]
            assert h == c, (cid, h, c)                                         # title sits over its values
            assert c == ("w" if cid in names else "center"), cid


def test_my_relics_inventory_from_alecaframe(gui, tmp_path):
    app = gui.App()
    core.save_settings(aleca_token="tok")
    assert app.mine.order == [] and "No relics yet" in app.lbl_inv.cget("text")

    app.nb.cur = 1
    app._tab_changed()
    assert app.b_search.cget("text") == "🔍 Check my relics"
    app._aleca_now()                                        # Get from AlecaFrame
    run(app)
    assert app.mine.order == ["Lith G1", "Axi A1"]          # whole inventory shown straight away
    assert "2 kinds, 6 relics" in app.lbl_inv.cget("text")
    g1 = app.mine.rows["Lith G1"]
    assert (g1["int"], g1["rad"]) == ("", 2) and g1["best"] == "…"   # 2 Radiant; item list not loaded yet

    app.v_threshold.set(45)
    app.start()                                             # Check my relics: prices refreshed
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


def test_my_relics_search_ignores_worth_tick_box(gui):
    core.record_relic_update({"Axi A1": 2, "Lith G1": 3}, None, "AlecaFrame")
    app = gui.App()
    app._preload()
    run_queue(app)
    for r in app.mine_rows:                             # only A1 has a part worth the minimum
        r["qualifies"], r["price"] = r["relic"] == "Axi A1", 10
    app.v_only_worth.set(True)
    app._fill_mine()
    assert app.mine.order == ["Axi A1"]
    app.v_mine_filter.set("akstiletto")                 # searching a part: every relic with it, cheap or not
    app._fill_mine()
    assert set(app.mine.order) == {"Axi A1", "Lith G1"}
    assert plain(app.mine.row_tags["Lith G1"]) == ()    # still not highlighted
    assert "1 worth " in app.lbl_mine.cget("text")
    app.v_mine_filter.set("")
    app._fill_mine()
    assert app.mine.order == ["Axi A1"]                 # tick box back in charge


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
    app.nb.cur = 1                                                   # My Relics: the same
    app._tab_changed()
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
    app.nb.cur = 2
    app._tab_changed()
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
    app.nb.cur = 3
    app._tab_changed()                                   # no data yet -> fetches automatically
    assert app.b_search.cget("text") == "⟳ Refresh from AlecaFrame"
    run(app)
    c = app.stats_canvas
    app.v_stat_range.set("All time")
    app._draw_stats()
    assert "Platinum: 4,000 now" in app.lbl_stats.cget("text")
    assert "gained +3,500" in app.lbl_stats.cget("text") and "used −500" in app.lbl_stats.cget("text")
    assert c.count("line") >= 2 and c.count("oval") == 4                 # line + 4 points
    assert {"1,000", "2,000", "3,000", "4,000"} <= set(c.texts())        # y-axis gridline labels

    app.v_stat_range.set("Last 7 days")                  # only the 6-day and 1-day points
    app._draw_stats()
    assert c.count("oval") == 2 and "net +1,500" in app.lbl_stats.cget("text")

    app.v_stat.set("Vitus Essence")                      # early points have no Vitus: skipped
    app.v_stat_range.set("All time")
    app._draw_stats()
    assert c.count("oval") == 2

    app.v_stat.set("Trades")                             # counts: bars, not a line
    app._draw_stats()
    assert c.count("rect") == 4 and "4 in the all time" in app.lbl_stats.cget("text")

    app.v_stat.set("Platinum")
    app._draw_stats()
    x_last = app._stats_pts[-1][0]
    app._stats_hover(type("E", (), {"x": x_last + 3, "y": 50})())
    hover = [v[2].get("text") for v in c.items.values() if "hover" in v[2]["tags"] and v[0] == "text"]
    assert hover and "4,000" in hover[0] and "(+1,500)" in hover[0]


def test_stats_synced_with_alecaframe_and_shown_without_token(gui, web):
    app = gui.App()
    app.nb.cur = 3
    app._tab_changed()                                   # no token, no data: just a message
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

    app.nb.cur = 4                                         # Trades tab
    app._tab_changed()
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
    assert rows[1]["when"] < rows[0]["when"]                                     # dates sort as text

    app.cfg["by"] = "sell"
    app._price_trades()                                    # "Check prices for these trades"
    app.worker.join(timeout=10)
    run_queue(app)
    rows = [app.trades.rows[i] for i in app.trades.order]
    # 10p each for Axi A1 with a 50p best part = 15p at 3p each -> just above Bad (14p or less)
    assert (rows[1]["best"], rows[1]["ev"], rows[1]["ev_rad"], rows[1]["deal"]) == ("50", "5.6", "13.4", "OK")
    assert plain(app.trades.row_tags[app.trades.order[1]]) == ("deal_ok",)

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

    import re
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

    app.nb.cur = 3                                         # the Stats graph no longer has a trade list
    app._tab_changed()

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
    assert app.lbl_mine.cget("text") == "3 kinds, 39 relics shown"
    for ref, expected in [("Radiant", ["Axi A1"]), ("Flawless", ["Lith G1"]), ("Exceptional", ["Neo V9"]),
                          ("Intact", ["Axi A1"]), ("Any refinement", ["Lith G1", "Neo V9", "Axi A1"])]:
        app.v_refine.set(ref)
        app._fill_mine()
        assert app.mine.order == expected, ref
    app.v_refine.set("Radiant")
    app._fill_mine()
    assert app.lbl_mine.cget("text") == "1 kind, 1 Radiant relic shown"
    for r in app.mine_rows:                                  # say A1 and G1 have a part worth the minimum
        r["qualifies"] = r["relic"] in ("Axi A1", "Lith G1")
    app.v_only_worth.set(False)
    app._fill_mine()                                         # Radiant: only A1, and only its 1 Radiant
    assert app.lbl_mine.cget("text").startswith("1 kind, 1 Radiant relic shown  ·  1 worth ")
    app.v_only_worth.set(True)
    app._fill_mine()
    assert app.lbl_mine.cget("text") == "1 kind, 1 Radiant relic shown"      # the tick box says the rest
    app.v_refine.set("Any refinement")
    app._fill_mine()
    # Neo V9 has no prices (not in the drop tables): it stays visible rather than vanishing unjudged
    assert app.lbl_mine.cget("text") == "3 kinds, 39 relics shown"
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
    app.nb.cur = 2
    app._tab_changed()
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
    app.nb.cur = 5
    app._tab_changed()
    assert app.b_search.cget("text") == "🔍 Check prices"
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

    # every vaulted Warframe set, price or not
    app.v_chat_kind.set("Prime sets")
    app.v_chat_min.set(0)
    app.v_chat_type.set("Warframes")
    app.v_chat_vaulted.set("Vaulted only")
    assert app._chat_messages == ["WTB [Ash Prime]"]


def test_guidance_for_new_users(gui, web):
    app = gui.App()
    # each tab says what to do, and the big button is labelled for the tab
    for i in range(7):
        app.nb.cur = i
        app._tab_changed()
        assert app.lbl_tip.cget("text") == gui.TAB_TIPS[i]
        assert app.b_search.cget("text") == gui.SEARCH_LABELS[i]
    assert app.b_search.cget("style") == "Accent.TButton"

    # typing a new minimum on Prime Parts: the status says to press the button, and it flashes
    app.nb.cur = 0
    app._tab_changed()
    app.v_threshold.set(25)
    assert app.v_status.get() == "Press  🔍 Find parts  to update the list."
    assert app.b_search.cget("style") == "Flash.TButton"
    # ...but not on tabs where the minimum doesn't apply
    app._flashing = 0
    app.nb.cur = 2
    app._tab_changed()
    app.v_status.set("unchanged")
    app.v_threshold.set(30)
    assert app.v_status.get() == "unchanged"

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
    app.nb.cur = 2
    app._tab_changed()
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

    app._lookup_now()                                       # Enter / 🔍: searches even if unchanged
    assert app.worker is not first
    app.worker.join(timeout=10)
    run_queue(app)


def test_trade_chat_my_rivens(gui, web):
    app = gui.App()
    app.nb.cur = 5
    app._tab_changed()
    app.v_chat_prices.set(False)                            # the buying lists' choice, kept for later
    app.v_chat_kind.set("My rivens for sale")
    assert app.v_chat_start.get() == "WTS"                  # selling, not buying
    assert "Add your warframe.market name" in app.lbl_chat.cget("text")
    # only what applies to rivens: no minimum / type / vaulted, riven orders, prices on
    assert app.cb_chat_order.cget("values") == gui.core.RIVEN_ORDERS
    assert app.v_chat_order.get() == "Highest price first" and app.v_chat_prices.get() is True
    assert app.chat_items.cget("displaycolumns") == ("name", "type", "price")

    gui.core.save_settings(wfm_user="tenno.")
    app.start()                                             # 🔍 Check prices loads the rivens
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
    assert app.v_chat_prices.get() is False and app.chat_items.cget("displaycolumns") == "#all"
    assert app.cb_chat_order.cget("values") == gui.core.CHAT_ORDERS
    app.v_chat_kind.set("My rivens for sale")               # ...and the riven choices too
    assert app.v_chat_order.get() == "Weapon type" and app.v_chat_prices.get() is True


def test_trade_chat_autopost(gui, web, data_dir, nothing_starts_for_real):
    import os
    app = gui.App()
    app._preload()
    run_queue(app)
    app.nb.cur = 5
    app._tab_changed()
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
    app.nb.cur = 5
    app._tab_changed()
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
    app.nb.cur = 5
    app._tab_changed()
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
    app.nb.cur = 5
    app._tab_changed()
    assert app.b_search.cget("text") == "🔍 Check prices"
    hidden = []
    app.b_search.pack_forget = lambda: hidden.append(True)
    app.v_chat_kind.set("My rivens for sale")               # loads from warframe.market: say so
    assert app.b_search.cget("text") == "⟳ Load my rivens" and app.lbl_tip.cget("text") == gui.CHAT_TIP_RIVENS
    assert not hidden
    app.v_chat_kind.set("Custom messages")                  # nothing to check: no button
    assert hidden and app.lbl_tip.cget("text") == gui.CHAT_TIP_CUSTOM
    app.v_chat_kind.set("Prime parts")
    assert app.b_search.cget("text") == "🔍 Check prices" and app.lbl_tip.cget("text") == gui.TAB_TIPS[gui.TAB_CHAT]


def test_steady_price_is_the_only_price(gui, web):
    gui.core.save_settings(gui={"by": "avg", "threshold": 30})       # an older saved choice is ignored
    app = gui.App()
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
    app.nb.cur = 5
    app._tab_changed()
    app.v_chat_kind.set("My items for sale")
    assert app.b_search.cget("text") == "⟳ Load my listings" and app.v_chat_start.get() == "WTS"
    assert app.cb_chat_order.cget("values") == gui.core.LISTING_ORDERS and app.v_chat_prices.get() is True
    app.start()                                             # ⟳ Load my listings
    app.worker.join(timeout=10)
    run_queue(app)
    assert app._chat_messages == ["WTS [Ash Prime] 75p [Primed Continuity] R10 65p [Ash Prime Systems] 34p"]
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
    assert app.b_search.cget("text") == "⟳ Load my rivens" and app.v_chat_prices.get() is True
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
    assert app.b_launch.cget("text") == "My tools ▾"
    for f in (ahk, ppink, ppink):                                             # the same one twice: kept once
        monkeypatch.setattr(gui.filedialog, "askopenfilename", lambda f=f, **k: str(f))
        app.launch_menu.pick("Add a program or script…")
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
    assert app._tool_btns == []                                     # no top-bar buttons until asked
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


def test_version_opens_the_patch_notes(gui):
    app = gui.App()
    win = gui.show_patch_notes(app.b_search)
    text = win.text
    assert f"{core.__version__.rsplit('.', 1)[0]} (" in text.s          # this version's section is there
    assert "**" not in text.s and "## " not in text.s                    # markdown marks turned into styling
    assert "•  " in text.s


def test_trade_chat_lists_keep_their_own_texts(gui, data_dir):
    app = gui.App()
    app.nb.cur = 5
    app._tab_changed()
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
    app.nb.cur = 6
    app._tab_changed()
    assert app.b_search.cget("text") == "🔍 Check runs"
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
    app.nb.cur = 6
    app._tab_changed()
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
    app.nb.cur = 6
    app._tab_changed()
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
    app.nb.cur = 0
    app._tab_changed()
    app.v_filter.set("ash")                                           # a search Trade Chat can't do itself
    app._row_menu(app.parts, ev)
    app.row_menu.pick("Send all 1 shown to Trade Chat…")
    assert app.v_chat_min.get() == 50 and chat_names() == ["Ash Prime Systems Blueprint"]   # Orphan left out
    assert "1 others left out" in app.v_status.get()
    app._chat_put_back()
    assert len(chat_names()) == 2
    # a list without prices (a part's relics) still goes to Custom messages
    app.chat_custom.insert("1.0", "my old message")
    app.relics.insert("", "end", iid="r0", values=("Axi A1", "Rare", "2%", "10%", "Yes"))
    app._row_menu(app.relics, ev)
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
    app.nb.cur = 5
    app._tab_changed()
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
    app.nb.cur = 1
    app._tab_changed()
    app.start()
    run(app)
    shown = [app.mine.rows[i]["relic"] for i in app.mine.order]
    assert set(shown) == {"Lith G1", "Axi A1"}
    app._row_menu(app.mine, types.SimpleNamespace(x_root=0, y_root=0, y=0))
    app.row_menu.pick(f"Send all {len(shown)} shown to Trade Chat…")
    assert app.v_chat_kind.get() == core.CHAT_KINDS[0]                 # 'Relics with a part worth'
    names = {app.chat_items.rows[i]["name"] for i in app.chat_items.order}
    assert names == {"Lith G1 Relic", "Axi A1 Relic"}                  # only the relics you were looking at


def test_history_is_a_window_opened_from_my_relics(gui):
    app = gui.App()
    assert app.history is None and len(gui.SEARCH_LABELS) == len(gui.TAB_TIPS) == 7      # no History tab
    app._fill_history()                                         # closed: nothing to fill, no error
    app.open_history()
    assert app.history is not None and app._history_tab_active()
    first = app.history
    app.open_history()                                          # already open: the same window comes forward
    assert app.history is first
    app.nb.cur = gui.TAB_RUNS
    app._tab_changed()
    assert app.b_search.cget("text") == "🔍 Check runs"


def test_host_in_vrc_from_my_relics(gui):
    import types
    core.record_relic_update({"Lith G1": 3, "Axi A1": 2}, None, "Relic list")
    app = gui.App()
    app.nb.cur = gui.TAB_MINE
    app._tab_changed()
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
    app.nb.cur = gui.TAB_RUNS
    app._tab_changed()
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
    assert app.cfg["launchers"] == [{"name": "warframe.market", "path": "https://www.warframe.market/profile/someone"},
                                    {"name": "Example", "path": "https://example.com/x"}]
    app.show_launch_menu()
    app.launch_menu.pick("Example")
    assert opened == ["https://example.com/x"] and "Opened Example" in app.v_status.get()


def test_outlook_and_resurgence_in_my_relics_lookup_and_parts(gui, web):
    web.varzia = ["/Lotus/Types/Game/Projections/T4VoidProjectionE"]          # Varzia sells Axi A1
    core.record_relic_update({"Axi A1": 2, "Lith G1": 3}, None, "AlecaFrame")
    app = gui.App()
    app.v_threshold.set(45)
    app.nb.cur = 1
    app._tab_changed()
    app.start()                                                               # Check my relics
    run(app)
    app.v_only_worth.set(False)
    app._fill_mine()
    a1 = app.mine.rows["Axi A1"]
    until = core.resurgence_until_text()
    assert a1["status"] == f"Resurgence to {until}"                           # Vaulted column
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

    app.nb.cur = 2
    app._tab_changed()
    app.v_lookup.set("a1")                                     # Relic Lookup shows it too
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
    assert tw is not None and app.b_watch.cget("text") == "👁 Trade watch: on"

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
    assert re.match(r"Read in \d+\.\ds: Trade with Tenno", tw.lbl_seen.cget("text"))    # and how long it took

    FakeReader.lines = ["nothing here"]                              # trade closed
    end = time.time() + 5
    while tw.relics and time.time() < end:
        time.sleep(0.02)
        run_queue(app)
    assert tw.relics == [] and tw.tree.order == []

    app.toggle_trade_watch()                                         # off again
    assert app.trade_watch is None and tw.stop_evt.is_set()
    assert app.b_watch.cget("text") == "👁 Trade watch"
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
        tree=types.SimpleNamespace(delete=lambda *a: None, get_children=lambda: [], insert=lambda *a, **k: None),
        lbl=gui.ttk.Label())
    tw._total_text = lambda hit: gui.TradeWatch._total_text(tw, hit)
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
                               by_name={"Axi A1": row(50), "Lith G1": row(20)})
    hit = lambda r: bool(r and r["price"] >= 40)
    pay = int(sum(core.max_pay(p, 3.0, 6.0) for p in (50, 20)))
    assert gui.TradeWatch._total_text(tw, hit) == \
        f"4 relics  ·  pay up to {pay}p total  ·  1 over your min  ·  1 not read  ·  1 checking"
    tw.found = []
    assert gui.TradeWatch._total_text(tw, hit) == "Watching - no relics in the area yet"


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
    assert source == "AlecaFrame file" and "Inventory from AlecaFrame's file: 9 relics" in app.v_status.get()
    assert core.my_parts() == {"Akstiletto Prime Barrel": 5}
    reads = []
    monkeypatch.setattr(core, "read_aleca_dat", lambda *a, **k: reads.append(1))
    check()
    assert reads == []                                                       # file unchanged: not read again
    dat.unlink()
    check(force=True)
    assert "lastData.dat not found" in app.v_status.get()


def test_prime_parts_have_column(gui, monkeypatch):
    monkeypatch.setattr(core, "my_parts", lambda: {"Akstiletto Prime Barrel": 5})
    app = gui.App()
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
