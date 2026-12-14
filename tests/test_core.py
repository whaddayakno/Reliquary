import json
import sys
import threading
import time
import urllib.error

REAL_SLEEP = time.sleep  # captured before fixtures stub it out

import pytest
from conftest import CATALOGUE, DROP_TABLES, aleca_body, aleca_record

import reliquary_core as core


# ---------------------------------------------------------------- relic list text

@pytest.mark.parametrize("text, expected", [
    ("Axi A1 x3", {"Axi A1": 3}),
    ("3x Lith G1", {"Lith G1": 3}),
    ("Meso B3 Radiant, 2", {"Meso B3": 2}),
    ("neo_n5_relic 4", {"Neo N5": 4}),
    ("Axi A1 Relic (Intact) 10", {"Axi A1": 10}),
    ("Lith G1, Neo N5 x2, Axi V8", {"Lith G1": 1, "Neo N5": 2, "Axi V8": 1}),
    ("Axi A1 x2\naxi a1 x3", {"Axi A1": 5}),                       # duplicates add up
    ("# e.g. Axi A1 x3\nLith G1 2", {"Lith G1": 2}),                # comments ignored
    ("Axi A21 x36   # 1 Exceptional, 35 Intact", {"Axi A21": 36}),   # our own export format
    ("garbage line 55\n\n", {}),
])
def test_parse_relic_list(text, expected):
    assert core.parse_relic_list(text) == expected


def test_owned_to_text_round_trips():
    totals = {"Axi A21": 36, "Lith G1": 2, "Meso B3": 0}
    detail = [("Axi A21", "Intact", 35), ("Axi A21", "Exceptional", 1), ("Lith G1", "Radiant", 2)]
    text = core.owned_to_text(totals, detail)
    assert "Meso B3" not in text                       # zero-count relics dropped
    assert text.index("Lith G1") < text.index("Axi A21")  # Lith before Axi
    assert core.parse_relic_list(text) == {"Axi A21": 36, "Lith G1": 2}


# ---------------------------------------------------------------- AlecaFrame decoding

def test_decode_real_response_prefix():
    # First bytes of a real AlecaFrame reply (Dec 2026): JSON string, base64, cut mid-record.
    raw = (b'"xQEAAAMAQTIwDgAAAAMBQTIxAQAAAAMAQTIxIwAAAAMAQTIyHQAAAAMAQTIzAgAAAAMAIEE1AQAAAAMAIEI2AQAAAAMA'
           b'IEI4AQAAAAMAQzEwDgAAAAMAQzE"')
    records, note = core.decode_aleca_relics(raw)
    assert records[:4] == [("Axi A20", "Intact", 14), ("Axi A21", "Exceptional", 1),
                           ("Axi A21", "Intact", 35), ("Axi A22", "Intact", 29)]
    assert ("Axi A5", "Intact", 1) in records          # space-padded name " A5"
    assert "header said 453" in note                   # header count bigger than data sent


def test_decode_raw_binary_and_refinements():
    body = aleca_body([aleca_record(2, 6, "N5", 1), aleca_record(4, 0, "IV", 9)])
    records, _ = core.decode_aleca_relics(body)
    assert records == [("Neo N5", "Radiant", 1), ("Requiem IV", "Intact", 9)]


def test_decode_rejects_garbage():
    with pytest.raises(ValueError):
        core.decode_aleca_relics(b'{"error": "not found"}')


def test_fetch_aleca_uses_default_endpoint_and_drops_requiem(data_dir, web):
    web.aleca = aleca_body([aleca_record(3, 0, "A1", 4), aleca_record(3, 3, "A1", 1),
                            aleca_record(4, 0, "IV", 9)])
    totals, detail = core.fetch_aleca_relics("tok/with+chars", log=lambda m: None)
    assert totals == {"Axi A1": 5}
    assert len(detail) == 2
    assert web.calls == [core.ALECA_DEFAULT_ENDPOINT.replace("{token}", "tok%2Fwith%2Bchars")]


def test_fetch_aleca_bad_token_message(data_dir, monkeypatch):
    def deny(url, timeout=30):
        raise urllib.error.HTTPError(url, 403, "Forbidden", None, None)
    monkeypatch.setattr(core, "http_bytes", deny)
    with pytest.raises(RuntimeError, match="PUBLIC token"):
        core.fetch_aleca_relics("x", log=lambda m: None)


# ---------------------------------------------------------------- matching & relic index

def test_norm_lines_up_blueprint_names():
    assert core.norm("Ash Prime Systems Blueprint") == core.norm("ash prime  systems")


def test_is_prime_part_filters():
    names = [i["slug"] for i in CATALOGUE if core.is_prime_part(i, False)]
    assert names == ["ash_prime_systems_blueprint", "soma_prime_barrel", "akstiletto_prime_barrel",
                     "orphan_prime_stock"]
    assert any(i["slug"] == "ash_prime_set" for i in CATALOGUE if core.is_prime_part(i, True))


def test_relic_index_rarity_vaulted_and_order():
    index = core.build_relic_index(DROP_TABLES["relics"], CATALOGUE)
    ak = index[core.norm("Akstiletto Prime Barrel")]
    assert [e["relic"] for e in ak] == ["Lith G1", "Axi A1"]   # farmable first
    assert ak[0]["vaulted"] is False and ak[1]["vaulted"] is True
    assert ak[1]["rarity"] == "Uncommon" and ak[1]["radiant"] == 20
    assert index[core.norm("Ash Prime Systems Blueprint")][0]["rarity"] == "Rare"


def test_unmatched_parts_reported():
    index = core.build_relic_index(DROP_TABLES["relics"], CATALOGUE)
    assert core.unmatched_parts(CATALOGUE, index) == ["Orphan Prime Stock"]


# ---------------------------------------------------------------- skip rules & scanning

@pytest.mark.parametrize("entry_age_days, price, expected", [
    (None, None, "fetch"),       # never seen
    (0.01, 5, "reuse"),          # checked 15 min ago -> reuse whatever it was
    (3, 25, "skip"),             # this week, 25 < 40-10
    (3, 35, "fetch"),            # this week but close to the line
    (20, 15, "skip"),            # this month, 15 < 40-20
    (20, 25, "fetch"),           # this month, not far enough below
    (40, 1, "fetch"),            # older than a month
])
def test_decide(entry_age_days, price, expected):
    now = time.time()
    entry = None if entry_age_days is None else {"ts": now - entry_age_days * 86400, "sell": price, "n_sell": 5}
    assert core.decide(entry, "sell", 40, 10, 20, 30 * 60, now) == expected


@pytest.mark.parametrize("entry, metric, expected", [
    ({"sell": 5, "n_sell": 1}, "sell", "fetch"),     # one seller -> don't trust a low price
    ({"sell": 5, "n_sell": 2}, "avg", "fetch"),
    ({"sell": 5, "n_sell": 3}, "sell", "skip"),      # enough sellers
    ({"buy": 5, "n_buy": 1}, "buy", "fetch"),        # one lowball buy order
    ({"buy": 5, "n_buy": 2}, "buy", "skip"),
    ({"sell": 5}, "sell", "fetch"),                  # old cache entry without counts
])
def test_decide_never_skips_thin_prices(entry, metric, expected):
    now = time.time()
    entry = {**entry, "ts": now - 86400, "avg": entry.get("sell")}
    assert core.decide(entry, metric, 40, 10, 20, 0, now) == expected


def test_summarize_counts_orders():
    top = {"data": {"sell": [{"platinum": 9}, {"platinum": 7}], "buy": []}}
    assert core.summarize(top) == {"fmt": 2, "sell": 7, "avg": 8.0, "buy": None, "n_sell": 2, "n_buy": 0}


def test_lone_undercutter_does_not_hide_a_part(data_dir, web):
    """The scenario that prompted the fix: one seller online at 5p for a part really worth ~60p."""
    real = web.http_json

    def one_cheap_seller(url, *a, **k):
        if url.endswith("/orders/item/orphan_prime_stock/top"):
            web.calls.append(url)
            return {"data": {"sell": [{"platinum": 5}], "buy": []}}
        return real(url, *a, **k)

    web.http_json = one_cheap_seller
    core.http_json = one_cheap_seller
    first = core.scan(40, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=0)
    assert "orphan_prime_stock" not in [r["slug"] for r in first]      # looks cheap right now...
    core.http_json = real                                               # ...market fills back up at 60p
    web.calls.clear()
    second = core.scan(40, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=0)
    assert "orphan_prime_stock" in web.order_calls()                    # thin price was re-checked
    assert "orphan_prime_stock" in [r["slug"] for r in second]
    assert "soma_prime_barrel" not in web.order_calls()                 # 3 sellers at 5p -> still skipped


def test_thin_flags_in_rows(data_dir, web):
    row = next(r for r in core.scan(1, catalogue=CATALOGUE, log=lambda m: None) if r["slug"] == "soma_prime_barrel")
    assert (row["n_sell"], row["n_buy"], row["thin_sell"], row["thin_buy"]) == (3, 1, False, True)


def test_scan_then_rescan_skips_cheap_parts(data_dir, web):
    rows = core.scan(40, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=0)
    assert [r["slug"] for r in rows] == ["orphan_prime_stock", "ash_prime_systems_blueprint",
                                         "akstiletto_prime_barrel"]
    assert sorted(web.order_calls()) == sorted(["ash_prime_systems_blueprint", "soma_prime_barrel",
                                                "akstiletto_prime_barrel", "orphan_prime_stock"])
    web.calls.clear()
    core.scan(40, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=0)
    assert "soma_prime_barrel" not in web.order_calls()      # 5p was far below 40 -> skipped
    web.calls.clear()
    core.scan(40, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=30)
    assert web.order_calls() == []                           # everything fresh -> no requests


def test_scan_price_metrics(data_dir, web):
    row = next(r for r in core.scan(1, catalogue=CATALOGUE, log=lambda m: None)
               if r["slug"] == "soma_prime_barrel")
    assert (row["sell"], row["avg3_sell"], row["buy"]) == (5, 7.0, 2)


def test_scan_stop(data_dir, web):
    ev = threading.Event()
    ev.set()
    with pytest.raises(core.Stopped):
        core.scan(40, catalogue=CATALOGUE, log=lambda m: None, stop=ev, full=True)


# ---------------------------------------------------------------- owned relics report

def test_relic_report_best_part_and_expected_value(data_dir, web):
    contents = core.relic_contents(DROP_TABLES["relics"])
    owned = {"Axi A1": 4, "Lith G1": 2, "Neo Z9": 1}
    core.scan(40, by="sell", catalogue=CATALOGUE, log=lambda m: None,
              only_names=core.owned_part_names(owned, contents))
    rows = {r["relic"]: r for r in core.relic_report(owned, contents, CATALOGUE, "pc", "sell", 40)}

    a1 = rows["Axi A1"]
    assert (a1["best"], a1["price"], a1["rarity"], a1["qualifies"]) == ("Ash Prime Systems Blueprint", 50, "Rare", True)
    assert a1["vaulted"] is True
    # Intact: 11% x 42 + 2% x 50 + Forma 0 = 5.62 ; Radiant: 20% x 42 + 10% x 50 = 13.4
    assert a1["ev_intact"] == pytest.approx(5.6, abs=0.05)
    assert a1["ev_radiant"] == pytest.approx(13.4, abs=0.05)
    forma = next(p for p in a1["parts"] if p["name"] == "Forma Blueprint")
    assert forma["tradable"] is False

    assert rows["Lith G1"]["qualifies"] is True and rows["Lith G1"]["best"] == "Akstiletto Prime Barrel"
    assert rows["Neo Z9"]["known"] is False


def test_expected_value_ignores_unknown_prices():
    assert core.expected_value({"a": 50, "b": 50}, {"a": 10, "b": None}.get) == 5.0


# ---------------------------------------------------------------- settings & files

def test_settings_survive_concurrent_writes(data_dir):
    def writer(i):
        for j in range(20):
            core.save_settings(**{f"k{i}": j})
    threads = [threading.Thread(target=writer, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert core.load_settings() == {f"k{i}": 19 for i in range(5)}


def test_clear_price_cache(data_dir):
    core.save_cache("pc", {"a": {"ts": 1, "sell": 1}})
    core.save_cache("xbox", {"b": {"ts": 1, "sell": 1}})
    core.clear_price_cache("pc")
    assert core.load_cache("pc") == {} and core.load_cache("xbox")
    core.clear_price_cache()
    assert core.load_cache("xbox") == {}


# ---------------------------------------------------------------- updates

def test_update_check(monkeypatch):
    monkeypatch.setattr(core, "GITHUB_REPO", "")
    assert core.check_for_update() is None
    monkeypatch.setattr(core, "GITHUB_REPO", "me/reliquary")
    monkeypatch.setattr(core, "__version__", "1.3.0")
    for tag, newer in [("v1.4.0", True), ("v1.3.0", False), ("v1.2.9", False), ("v1.10.0", True)]:
        monkeypatch.setattr(core, "http_json", lambda *a, t=tag, **k: {"tag_name": t, "html_url": "u"})
        found = core.check_for_update()
        assert (found["version"], found["url"]) == (tag[1:], "u") if newer else found is None
    release = {"tag_name": "v1.4.0", "html_url": "u", "body": "- **New:** things",
               "assets": [{"name": "Reliquary-v1.4.0.zip", "browser_download_url": "z", "size": 9},
                          {"name": "Reliquary.exe", "browser_download_url": "x", "size": 12}]}
    monkeypatch.setattr(core, "http_json", lambda *a, **k: release)
    assert core.check_for_update() == {"version": "1.4.0", "url": "u", "notes": "- **New:** things",
                                       "exe_url": "x", "exe_size": 12}

    def boom(*a, **k):
        raise OSError("offline")
    monkeypatch.setattr(core, "http_json", boom)
    assert core.check_for_update() is None


# ---------------------------------------------------------------- relic lookup search

LOOKUP_NAMES = {n: {} for n in ["Lith C6", "Meso C6", "Axi C6", "Axi C1", "Axi C10", "Axi C11",
                                "Neo V9", "Axi A1", "Requiem I"]}


@pytest.mark.parametrize("query, expected", [
    ("c6", ["Lith C6", "Meso C6", "Axi C6"]),
    ("axi c6", ["Axi C6"]),
    ("Axi C6 relic", ["Axi C6"]),
    ("neo_v9_relic", ["Neo V9"]),
    ("C6, a1 neo v9", ["Lith C6", "Meso C6", "Neo V9", "Axi A1", "Axi C6"]),
    ("c1", ["Axi C1"]),                       # exact code wins over C10/C11
    ("c1 c10", ["Axi C1", "Axi C10"]),
    ("zz9", []),
    ("", []),
    ("c", []),                                # too vague
    ("Axi C6 x3", ["Axi C6"]),
])
def test_find_relics(query, expected):
    assert core.find_relics(query, LOOKUP_NAMES) == expected


def test_relic_report_parts_carry_slug(data_dir, web):
    contents = core.relic_contents(DROP_TABLES["relics"])
    core.scan(0, catalogue=CATALOGUE, log=lambda m: None)
    row = core.relic_report({"Lith G1": 0}, contents, CATALOGUE, "pc", "sell", 40)[0]
    assert {p["name"]: p["slug"] for p in row["parts"]} == {
        "Soma Prime Barrel": "soma_prime_barrel", "Akstiletto Prime Barrel": "akstiletto_prime_barrel"}


# ---------------------------------------------------------------- rename from "Prime Prices"

def test_old_files_migrate_to_new_names(data_dir):
    (data_dir / "wfm_settings.json").write_text('{"aleca_token": "tok"}', encoding="utf-8")
    (data_dir / "wfm_my_relics.txt").write_text("Axi A1 x3\n", encoding="utf-8")
    (data_dir / "wfm_price_cache.json").write_text('{"pc": {}}', encoding="utf-8")
    (data_dir / "reliquary_drop_tables.json").write_text("{}", encoding="utf-8")   # new one already exists
    (data_dir / "wfm_relics_cache.json").write_text('{"old": true}', encoding="utf-8")

    moved = core.migrate_old_files()

    assert core.load_settings() == {"aleca_token": "tok"}
    assert core.parse_relic_list(core.load_inventory_text()) == {"Axi A1": 3}
    assert not (data_dir / "wfm_settings.json").exists()
    assert (data_dir / "wfm_relics_cache.json").exists()          # never overwrite an existing new file
    assert (data_dir / "reliquary_drop_tables.json").read_text(encoding="utf-8") == "{}"
    assert len(moved) == 3
    assert core.migrate_old_files() == []                          # second run: nothing to do


def test_icon_files_present():
    """build_exe.bat bundles these; a missing icon would otherwise only show up as a failed build."""
    import os
    root = os.path.dirname(os.path.abspath(core.__file__))
    with open(os.path.join(root, "reliquary.ico"), "rb") as f:
        head = f.read(6)
    assert head[:4] == b"\x00\x00\x01\x00" and int.from_bytes(head[4:6], "little") >= 5   # ICO with many sizes
    with open(os.path.join(root, "reliquary.png"), "rb") as f:
        assert f.read(8) == b"\x89PNG\r\n\x1a\n"


# ---------------------------------------------------------------- faster fetching

def test_rate_limiter_spaces_request_starts():
    # Checks the slots handed out, not when threads woke up: Windows' clock ticks every ~16 ms and threads
    # wake late, so measured gaps between wake-ups could look shorter than the limit (a flaky test).
    lim = core.RateLimiter(0.05)
    slots, lock = [], threading.Lock()

    def worker():
        for _ in range(3):
            slot = lim.wait()
            with lock:
                slots.append(slot)
    t0 = time.monotonic()
    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    slots.sort()
    gaps = [b - a for a, b in zip(slots, slots[1:])]
    assert len(slots) == 9 and min(gaps) >= 0.05 - 1e-9       # never two requests closer than the limit
    assert time.monotonic() - t0 >= 8 * 0.05 - 0.02           # and callers really waited for their slot


def test_fetch_prices_parallel_fills_cache(data_dir, web):
    items = [i for i in CATALOGUE if core.is_prime_part(i, False)]
    cache, seen = {}, []
    core.fetch_prices(items, "pc", cache, progress=lambda d, t: seen.append((d, t)))
    assert set(cache) == {i["slug"] for i in items}
    assert seen[-1] == (len(items), len(items))
    assert core.load_cache("pc").keys() == cache.keys()   # saved to disk too


def test_fetch_prices_stop_keeps_what_was_fetched(data_dir, web, monkeypatch):
    ev = threading.Event()
    items = [i for i in CATALOGUE if core.is_prime_part(i, False)] * 5   # 20 requests
    monkeypatch.setattr(core.time, "sleep", REAL_SLEEP)   # real pacing, like the live site
    monkeypatch.setattr(core, "DELAY", 0.02)
    cache = {}
    with pytest.raises(core.Stopped):
        core.fetch_prices(items, "pc", cache, progress=lambda d, t: ev.set() if d == 2 else None, stop=ev)
    assert 1 <= len(web.order_calls()) < 20               # stopped early
    assert core.load_cache("pc") == cache and cache       # fetched prices were saved


def test_lookup_relics_reports_saved_prices_before_fetching(data_dir, web):
    contents = core.relic_contents(DROP_TABLES["relics"])
    core.save_cache("pc", {"akstiletto_prime_barrel": {"ts": time.time() - 5 * 3600, "sell": 30, "avg": 30,
                                                       "buy": 25, "n_sell": 5, "n_buy": 5}})
    updates = []

    def on_update(rows, done, total):
        updates.append((rows, done, total, len(web.order_calls())))

    final = core.lookup_relics(["Axi A1"], contents, CATALOGUE, "pc", "sell", reuse_min=120,
                               owned={"Axi A1": 3}, on_update=on_update)
    first_rows, done, total, calls_so_far = updates[0]
    assert (done, total, calls_so_far) == (0, 2, 0)                 # shown before any request
    first = first_rows[0]
    assert first["qty"] == 3 and first["best"] == "Akstiletto Prime Barrel" and first["price"] == 30  # saved
    assert [u[1] for u in updates] == [0, 1, 2]                     # one update per live price
    assert final[0]["best"] == "Ash Prime Systems Blueprint" and final[0]["price"] == 50   # live
    assert {p["name"]: p["price"] for p in final[0]["parts"]}["Akstiletto Prime Barrel"] == 42


def test_lookup_relics_fresh_prices_need_no_requests(data_dir, web):
    contents = core.relic_contents(DROP_TABLES["relics"])
    core.lookup_relics(["Lith G1"], contents, CATALOGUE, "pc", "sell", reuse_min=120)
    web.calls.clear()
    updates = []
    core.lookup_relics(["Lith G1"], contents, CATALOGUE, "pc", "sell", reuse_min=120,
                       on_update=lambda r, d, t: updates.append((d, t)))
    assert web.order_calls() == [] and updates == [(0, 0)]


# ---------------------------------------------------------------- relic history

def test_history_first_update_is_starting_point(data_dir):
    e = core.record_relic_update({"Axi A1": 5, "Lith G1": 2}, None, "AlecaFrame", now=1000)
    assert e["start"] and e["total_after"] == 7 and e["changes"] == {}
    assert core.record_relic_update({"Axi A1": 5, "Lith G1": 2}, None, "Edited list") is None   # no change


def test_history_bought_and_used(data_dir):
    core.record_relic_update({"Axi A1": 5, "Lith G1": 2}, now=1000)
    bought = core.record_relic_update({"Axi A1": 35, "Lith G1": 2}, None, "AlecaFrame", now=2000)
    assert bought["changes"] == {"Axi A1": {"net": 30, "refs": {}}}
    assert core.entry_summary(bought) == (30, 0)
    run = core.record_relic_update({"Axi A1": 34, "Neo V9": 1}, None, "AlecaFrame", now=3000)
    assert run["changes"] == {"Axi A1": {"net": -1, "refs": {}}, "Lith G1": {"net": -2, "refs": {}},
                              "Neo V9": {"net": 1, "refs": {}}}
    assert core.entry_summary(run) == (1, 3)
    entries = core.load_history()["entries"]
    assert [e["ts"] for e in entries] == [1000, 2000, 3000] and entries[-1]["total_after"] == 35


def test_history_refining_with_alecaframe_detail(data_dir):
    core.record_relic_update({"Axi A1": 5}, [("Axi A1", "Intact", 5)], "AlecaFrame")
    e = core.record_relic_update({"Axi A1": 5}, [("Axi A1", "Intact", 4), ("Axi A1", "Radiant", 1)], "AlecaFrame")
    assert e["changes"] == {"Axi A1": {"net": 0, "refs": {"Intact": -1, "Radiant": 1}}}
    assert core.entry_summary(e) == (0, 0)


def test_history_typed_list_after_alecaframe_compares_totals_only(data_dir):
    core.record_relic_update({"Axi A1": 5}, [("Axi A1", "Intact", 4), ("Axi A1", "Radiant", 1)], "AlecaFrame")
    assert core.record_relic_update({"Axi A1": 5}, None, "Edited list") is None   # same totals, no refinements
    e = core.record_relic_update({"Axi A1": 6}, None, "Edited list")
    assert e["changes"] == {"Axi A1": {"net": 1, "refs": {}}}


def test_history_ignores_requiem_and_zero_counts(data_dir):
    core.record_relic_update({"Axi A1": 1}, None)
    assert core.record_relic_update({"Axi A1": 1, "Requiem I": 4, "Lith G1": 0}, None) is None


def test_history_clear_keeps_starting_point(data_dir):
    core.record_relic_update({"Axi A1": 1}, None)
    core.record_relic_update({"Axi A1": 2}, None)
    core.clear_history()
    assert core.load_history()["entries"] == []
    e = core.record_relic_update({"Axi A1": 3}, None)
    assert e["changes"] == {"Axi A1": {"net": 1, "refs": {}}}       # compared with the kept list, not a fresh start


# ---------------------------------------------------------------- part vaulted status

def test_part_vaulted_from_its_relics():
    v, f, u = {"vaulted": True}, {"vaulted": False}, {"vaulted": None}
    assert core.part_vaulted([v, v]) is True             # every relic vaulted
    assert core.part_vaulted([v, f]) is False            # one still drops
    assert core.part_vaulted([u, v]) is True             # unknown relics are ignored
    assert core.part_vaulted([], {"vaulted": True}) is True    # no relic matched: market flag
    assert core.part_vaulted([], {}) is None                    # nothing known


def test_scan_part_vaulted_ignores_missing_market_flag(data_dir, web):
    """warframe.market doesn't flag parts as vaulted - the relics decide."""
    catalogue = [dict(i, vaulted=None) if "relic" not in i["tags"] else i for i in CATALOGUE]
    index = core.build_relic_index(DROP_TABLES["relics"], catalogue)
    rows = {r["slug"]: r for r in core.scan(1, catalogue=catalogue, relic_index=index, log=lambda m: None)}
    assert rows["ash_prime_systems_blueprint"]["vaulted"] is True    # only in Axi A1 (vaulted)
    assert rows["akstiletto_prime_barrel"]["vaulted"] is False       # also in Lith G1 (drops)
    assert rows["soma_prime_barrel"]["vaulted"] is False
    assert rows["orphan_prime_stock"]["vaulted"] is None             # in no relic


# ---------------------------------------------------------------- AlecaFrame stats history

def test_parse_ts_handles_alecaframe_7_digit_fractions():
    assert core.parse_ts("2026-12-01T18:13:05.1362345Z") == pytest.approx(core.parse_ts("2026-12-01T18:13:05Z") + 0.1362345)
    assert core.parse_ts("2026-12-01T18:13:05+02:00") == core.parse_ts("2026-12-01T16:13:05Z")
    with pytest.raises(ValueError):
        core.parse_ts("yesterday")


def test_parse_stats_and_summaries():
    from conftest import STATS_REPLY
    st = core.parse_stats(STATS_REPLY)
    assert len(st["points"]) == 4 and st["points"][0]["vitus"] is None
    plat = core.stat_series(st["points"], "plat")
    assert [v for _t, v in plat] == [2400, 5000, 4000, 4200]
    assert core.stat_summary(plat, "balance") == {"now": 4200, "start": 2400, "gained": 2600 + 200,
                                                  "used": 1000, "net": 1800}
    assert len(core.stat_series(st["points"], "vitus")) == 3          # early None skipped
    trades = core.stat_summary(core.stat_series(st["points"], "trades"), "count")
    assert trades["total"] == 33 and trades["points"] == 4
    later = core.stat_series(st["points"], "plat", since=st["points"][2]["ts"])
    assert [v for _t, v in later] == [4000, 4200]
    assert core.stat_summary([], "balance") is None


def test_fetch_aleca_stats_saves_and_reports_bad_token(data_dir, web, monkeypatch):
    st = core.fetch_aleca_stats("tok/1")
    assert web.calls[-1] == core.ALECA_STATS_URL.replace("{token}", "tok%2F1")
    assert core.load_stats()["points"] == st["points"] and st["fetched"]

    def deny(url, timeout=30):
        raise urllib.error.HTTPError(url, 401, "no", None, None)
    monkeypatch.setattr(core, "http_bytes", deny)
    with pytest.raises(RuntimeError, match="public link"):
        core.fetch_aleca_stats("x")


# ---------------------------------------------------------------- trades + own snapshots

def test_trades_plat_in_and_out():
    from conftest import STATS_REPLY
    trades = core.parse_stats(STATS_REPLY)["trades"]
    assert [(t["plat_in"], t["plat_out"]) for t in trades] == [(40, 0), (0, 300), (0, 0)]
    assert core.trade_summary(trades) == {"count": 3, "earned": 40, "spent": 300, "net": -260}
    assert core.trade_summary(trades, since=trades[1]["ts"])["count"] == 2


def test_item_labels():
    names = {"/Lotus/Types/Game/Projections/T4VoidProjectionE": "Axi A1 Relic"}
    assert core.item_label("/Lotus/Types/Game/Projections/T4VoidProjectionE", names) == "Axi A1 Relic"
    assert core.item_label("/Lotus/Types/Recipes/Weapons/WeaponParts/PanderoPrimeReceiver") == "Pandero Prime Receiver"
    assert core.item_label("/AF_Special/Platinum") == "Platinum"


def test_each_sync_saves_a_snapshot_when_something_changed(data_dir, web):
    import copy
    from conftest import STATS_REPLY
    core.fetch_aleca_stats("tok")
    st = core.load_stats()
    assert len(st["own_points"]) == 1 and st["own_points"][0]["plat"] == 4200
    assert len(core.merged_points(st)) == 4                   # snapshot = AlecaFrame's last point: not doubled

    core.fetch_aleca_stats("tok")                              # nothing changed: no new snapshot
    assert len(core.load_stats()["own_points"]) == 1

    later = copy.deepcopy(STATS_REPLY)                         # same day, AlecaFrame updated: +500 plat at 21:00
    later["generalDataPoints"][-1].update(ts="2026-11-29T21:00:00Z", plat=4700)
    later["lastUpdate"] = "2026-11-29T21:00:00Z"
    web.stats = later
    core.fetch_aleca_stats("tok")
    st = core.load_stats()
    assert [p["plat"] for p in st["own_points"]] == [4200, 4700]
    merged = core.merged_points(st)
    assert [p["plat"] for p in merged][-2:] == [4200, 4700]   # the 18:13 value survives in the graph


@pytest.mark.parametrize("threshold, price, age_days, expected", [
    (10, 3, 3, "skip"),      # low minimum: under half of 10 -> skipped (used to re-check everything)
    (10, 6, 3, "fetch"),     # 6p at a 10p minimum: close enough to check
    (10, 3, 20, "skip"),     # this month: under a third of 10
    (10, 4, 20, "fetch"),
    (25, 14, 3, "skip"),     # 25 - 10 = 15 beats half (12.5)
    (40, 29, 3, "skip"),     # 40 and up: same as before (40 - 10 = 30)
    (40, 31, 3, "fetch"),
    (0, 0, 3, "fetch"),      # Relic Lookup (minimum 0): never skips
])
def test_decide_scales_skip_with_minimum(threshold, price, age_days, expected):
    now = time.time()
    entry = {"ts": now - age_days * 86400, "avg": price, "n_sell": 5}
    assert core.decide(entry, "avg", threshold, 10, 20, 0, now) == expected


def test_scan_at_low_minimum_skips_cheap_parts(data_dir, web):
    core.scan(12, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=0)
    web.calls.clear()
    core.scan(12, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=0)
    assert "soma_prime_barrel" not in web.order_calls()       # 5p: under half of 12 -> skipped
    assert "akstiletto_prime_barrel" in web.order_calls()     # 42p: above the minimum, re-checked


def test_alecaframe_refinements_saved_even_when_counts_unchanged(data_dir):
    core.record_relic_update({"Axi A1": 3}, None, "Relic list", now=1000)          # typed list: no refinements
    e = core.record_relic_update({"Axi A1": 3}, [("Axi A1", "Intact", 2), ("Axi A1", "Radiant", 1)],
                                 "AlecaFrame", now=2000)
    assert e is None                                                              # nothing for History...
    totals, detail, ts, source = core.current_inventory()
    assert detail == {"Axi A1": {"Intact": 2, "Radiant": 1}}                      # ...but refinements saved
    assert (ts, source) == (2000, "AlecaFrame")                                   # and the time moves on
    core.record_relic_update({"Axi A1": 3}, None, "Relic list", now=3000)         # a typed list doesn't wipe them
    assert core.current_inventory()[1] == {"Axi A1": {"Intact": 2, "Radiant": 1}}


def test_value_trade():
    t = {"gave": [(core.PLAT_PATH, 300)], "got": [("/relic", 30)]}
    v = core.value_trade(t, {"/relic": 5.62}.get)
    assert round(v["deal"]) == -131 and v["unknown"] == []
    v = core.value_trade({"gave": [("/mod", 1)], "got": [("/part", 2)]}, {"/part": 10}.get)
    assert v["deal"] is None and v["unknown"] == ["/mod"] and v["got"] == 20


def test_relic_paths_match_whatever_the_refinement():
    p = "/Lotus/Types/Game/Projections/T3VoidProjectionWukongPrimeC"
    assert core.split_refinement(p + "Bronze") == (p, "Intact")
    assert core.split_refinement(p + "Platinum") == (p, "Radiant")
    assert core.split_refinement("/Lotus/Types/Items/MiscItems/Gold") == ("/Lotus/Types/Items/MiscItems/Gold", None)
    names = {p: "Neo W1 Relic"}
    assert core.item_label(p + "Bronze", names) == "Neo W1 Relic"
    assert core.item_label(p + "Platinum", names) == "Neo W1 Relic (Radiant)"


def test_rate_relic_buy():
    r = core.rate_relic_buy
    # the user's rule: 6 relics for 18p (3p each) - best part <=14 bad, 24+ good, 33+ great (Steady prices)
    assert [r(3, b) for b in (14, 15, 23.9, 24, 32, 33, 80)] == ["Bad", "OK", "OK", "Good", "Good", "Great", "Great"]
    assert r(6, 28) == "Bad" and r(6, 48) == "Good"  # scales with what you paid
    assert r(3, 24, 2.0, 2.5) == "Bad"              # weak average: scores 22.7 (OK), below what you paid: down
    assert r(3, 24, 7.1, 2.5) == "Good"             # Intact average counts when it's the better one
    assert r(0, 5) == "Great"                        # free
    assert r(None, 50) is None and r(2, None) is None


def test_deal_value_counts_the_average_per_crack():
    v = core.deal_value
    assert v(30) == 30                                # no average known: just the best part
    normal = 3.76 + 0.136 * 24
    assert abs(v(24, None, normal) - 24) < 1e-9       # a typical relic scores exactly its best part
    # two good parts / a good common (high average) beat a lone good part with junk (low average)
    lone, two, common = v(30, 1.6, 4.5), v(30, 6.4, 12.0), v(30, 11.0, 8.0)
    assert lone < 30 < common < two
    assert core.max_pay(30, 6.4, 12.0) > core.max_pay(30) > core.max_pay(30, 1.6, 4.5)
    # Lith G2: every part 10-20p, best 19.9p, averages 15.7p a crack - well above normal (6.5p)
    assert core.max_pay(19.9, 15.7, 15.5) > 3.5 > core.max_pay(19.9) == 19.9 / 8
    assert core.max_pay(30, 1.6, 2.0) == 2.0          # never more than the average per crack


def test_weighted_best_for_mixed_trades():
    # Meso P7 x5 (10p best part) + Neo N20 x1 (30p): rated on 13.3p, not 30p
    assert round(core.weighted_best([(10, 5), (30, 1)]), 1) == 13.3
    assert core.rate_relic_buy(3, core.weighted_best([(10, 5), (30, 1)])) == "Bad"
    assert core.rate_relic_buy(3, 30) == "Good"                       # what the top part alone said
    assert core.weighted_best([(25, 6)]) == 25                         # one kind: unchanged
    assert core.weighted_best([(25, 4), (None, 2)]) is None and core.weighted_best([]) is None


def test_max_pay():
    assert core.max_pay(24) == 3 and core.max_pay(33, level="Great") == 3
    assert core.max_pay(80, 4.5, 6.0) == 6.0         # capped at the average per crack
    assert core.max_pay(None) is None
    assert core.pay_text(3.0) == "3p (18p for 6)" and core.pay_text(2.12) == "2p (12p for 6)"
    assert core.pay_text(0.5) == "<1p (3p for 6)" and core.pay_text(None) == "?"


PLAT = core.PLAT_PATH


def test_explain_history():
    relic_of = {"/r/NeoZ3Bronze": "Neo Z3", "/r/NeoZ4Bronze": "Neo Z4", "/r/LithC4Bronze": "Lith C4"}.get
    ch = lambda net, refs=None: {"net": net, "refs": refs or {}}
    entries = [
        {"ts": 1000, "start": True, "changes": {}},
        {"ts": 2000, "changes": {"Lith C4": ch(-5), "Neo Z3": ch(3), "Neo V9": ch(0, {"Intact": -1, "Radiant": 1})}},
        {"ts": 3000, "changes": {"Neo Z3": ch(12), "Neo Z4": ch(6)}},
        {"ts": 4000, "changes": {"Lith C4": ch(-3)}},
    ]
    trades = [
        {"ts": 500, "gave": [], "got": [("/r/NeoZ3Bronze", 6)]},            # before tracking: ignored
        {"ts": 2500, "gave": [(PLAT, 18)], "got": [("/r/NeoZ3Bronze", 6)]},
        {"ts": 2600, "gave": [(PLAT, 12)], "got": [("/r/NeoZ4Bronze", 6)]},
        {"ts": 2900, "gave": [("/r/LithC4Bronze", 2)], "got": [(PLAT, 4)]},  # shows up one update late
    ]
    n = core.explain_history(entries, trades, relic_of)
    assert n[(1, "Lith C4")] == "Cracked -5" and n[(1, "Neo Z3")] == "Reward +3"
    assert n[(1, "Neo V9")] == "Refined"
    assert n[(2, "Neo Z3")] == "Traded +6, Reward +6" and n[(2, "Neo Z4")] == "Traded +6"
    assert n[(3, "Lith C4")] == "Traded -2, Cracked -1"


# ---------------------------------------------------------------- trade chat lists

def _chat_setup():
    from conftest import CATALOGUE, DROP_TABLES
    contents = core.relic_contents(DROP_TABLES["relics"])
    index = core.build_relic_index(DROP_TABLES["relics"], CATALOGUE)
    e = lambda p: {"sell": p, "avg": p, "buy": p, "n_sell": 5, "n_buy": 5, "ts": time.time()}
    cache = {"ash_prime_systems_blueprint": e(50), "soma_prime_barrel": e(5), "akstiletto_prime_barrel": e(42)}
    return CATALOGUE, index, contents, cache


def test_chat_relic_lists():
    cat, index, contents, cache = _chat_setup()
    rows = lambda ptype="Any type", v="Vaulted or not", mn=40: core.chat_rows(
        core.chat_candidates("Relics with a part worth", cat, index, contents, ptype, v), cache, "sell", mn)
    assert [(r["link"], r["price"], r["best"]) for r in rows()] == [
        ("[Axi A1 Relic]", 50, "Ash Prime Systems Blueprint"), ("[Lith G1 Relic]", 42, "Akstiletto Prime Barrel")]
    assert [r["name"] for r in rows(mn=45)] == ["Axi A1 Relic"]
    # only Weapon parts count: Axi A1's best is now the 42p barrel
    assert [(r["name"], r["price"]) for r in rows("Weapons")] == [("Axi A1 Relic", 42), ("Lith G1 Relic", 42)]
    assert [r["name"] for r in rows(v="Not vaulted only")] == ["Lith G1 Relic"]


def test_chat_sets_and_parts():
    cat, index, contents, cache = _chat_setup()
    assert [p["slug"] for p in core.set_parts(cat)["ash_prime_set"]] == ["ash_prime_systems_blueprint"]
    # every vaulted Warframe set, price or not
    sets = core.chat_rows(core.chat_candidates("Prime sets", cat, index, contents, "Warframes", "Vaulted only"),
                          cache, "sell", 0)
    assert [(r["link"], r["vaulted"], r["price"]) for r in sets] == [("[Ash Prime]", True, None)]
    assert core.chat_rows(core.chat_candidates("Prime sets", cat, index, contents), cache, "sell", 10) == []
    parts = core.chat_rows(core.chat_candidates("Prime parts", cat, index, contents, "Weapons"), cache, "sell", 10)
    assert [r["link"] for r in parts] == ["[Akstiletto Prime Barrel]"]


def test_chat_messages_fit_the_limit():
    links = [f"[Neo Z{i} Relic]" for i in range(1, 21)]       # 14-15 characters each
    msgs = core.chat_messages(links, "WTB", "3p each", max_len=80)
    assert all(len(m) <= 80 for m in msgs) and len(msgs) > 1
    assert all(m.startswith("WTB [") and m.endswith(" 3p each") for m in msgs)
    assert " ".join(m[len("WTB "):-len(" 3p each")] for m in msgs) == " ".join(links)   # all there, in order
    assert core.chat_messages(["[a]", "[b]"], "", "") == ["[a] [b]"]
    assert core.chat_messages([], "WTB") == []


def test_count_sellers_and_popularity_order():
    reply = {"data": [{"type": "sell", "visible": True, "user": {"status": "ingame"}},
                      {"type": "sell", "visible": True, "user": {"status": "offline"}},
                      {"type": "sell", "visible": False, "user": {"status": "online"}},   # hidden: not counted
                      {"type": "buy", "visible": True, "user": {"status": "online"}}]}
    assert core.count_sellers(reply) == {"sellers": 2, "online": 1}
    assert core.count_sellers(None) == {"sellers": 0, "online": 0}
    assert core.popularity_stale(None) and not core.popularity_stale({"ts": time.time()})
    assert core.popularity_stale({"ts": time.time() - core.POPULARITY_MAX_AGE - 1})

    cat, index, contents, cache = _chat_setup()
    cands = core.chat_candidates("Relics with a part worth", cat, index, contents)
    pop = {"lith_g1_relic": {"sellers": 30}}                     # Axi A1 not counted yet: goes last
    rows = core.chat_rows(cands, cache, "sell", 40, pop, "Most sellers first")
    assert [(r["name"], r["sellers"]) for r in rows] == [("Lith G1 Relic", 30), ("Axi A1 Relic", None)]
    assert [r["name"] for r in core.chat_rows(cands, cache, "sell", 40, pop)] == ["Axi A1 Relic", "Lith G1 Relic"]


def test_fetch_popularity_saves(web, data_dir):
    pop = core.fetch_popularity(["axi_a1_relic", "lith_g1_relic"], "pc")
    assert (pop["axi_a1_relic"]["sellers"], pop["lith_g1_relic"]["online"]) == (4, 9)
    assert core.load_popularity("pc")["lith_g1_relic"]["sellers"] == 25


def test_riven_names_and_messages():
    from conftest import RIVEN_AUCTIONS
    assert core.riven_name("Sobek", "cronican") == "Sobek Cronican"
    weapons = {"sobek": {"name": "Sobek", "type": "Shotgun"}, "lato": "Lato"}   # Kuva Bramma unknown: from slug
    rivens = core.parse_rivens(RIVEN_AUCTIONS, weapons)
    assert [(r["link"], r["price"], r["type"]) for r in rivens] == [
        ("[Kuva Bramma Vexi-critacan]", 500, ""), ("[Sobek Cronican]", 200, "Shotgun"), ("[Lato Acri-tox]", 90, "")]
    links = [core.riven_link(r) for r in rivens[:2]]
    assert core.chat_messages(links, "WTS", "pm me", sep=" | ") == [
        "WTS [Kuva Bramma Vexi-critacan] 500p | [Sobek Cronican] 200p pm me"]
    assert core.chat_messages(links, "WTS", sep=" | ", max_links=1) == [
        "WTS [Kuva Bramma Vexi-critacan] 500p", "WTS [Sobek Cronican] 200p"]
    assert core.parse_rivens(None, {}) == []


def test_sort_rivens():
    rv = [{"name": "Sobek Cronican", "price": 200, "type": "Shotgun"}, {"name": "Lato Acri-tox", "price": 90,
          "type": "Pistol"}, {"name": "Kuva Bramma Vexi-critacan", "price": 500, "type": "Rifle"},
          {"name": "Arca Plasmor Visi-tox", "price": None, "type": ""}]
    names = lambda order: [r["name"].split()[0] for r in core.sort_rivens(rv, order)]
    assert names("Highest price first") == ["Kuva", "Sobek", "Lato", "Arca"]
    assert names("Lowest price first") == ["Arca", "Lato", "Sobek", "Kuva"]
    assert names("Name (A-Z)") == ["Arca", "Kuva", "Lato", "Sobek"]
    assert names("Weapon type") == ["Lato", "Kuva", "Sobek", "Arca"]   # Pistol, Rifle, Shotgun, unknown last


def test_fetch_my_rivens(web, data_dir):
    rivens = core.fetch_my_rivens(" tenno. ", "pc")
    assert [(r["name"], r["type"]) for r in rivens] == [
        ("Kuva Bramma Vexi-critacan", "Rifle"), ("Sobek Cronican", "Shotgun"), ("Lato Acri-tox", "Pistol")]
    assert core.load_my_rivens()["user"] == "tenno." and len(core.load_my_rivens()["rivens"]) == 3
    with pytest.raises(RuntimeError, match="check the name"):
        core.fetch_my_rivens("nobody", "pc")


def test_autopost_files(data_dir):
    core.save_chat_messages(["WTB [Axi A1 Relic]", "WTB [Neo Z3 Relic]"])
    with open(core.CHAT_FILE, "rb") as f:
        assert f.read() == b"WTB [Axi A1 Relic]\r\nWTB [Neo Z3 Relic]\r\n"   # one per line, Windows line ends
    path = core.write_autopost_script()
    with open(path, "rb") as f:
        raw = f.read()
    assert raw.startswith(b"\xef\xbb\xbf#Requires AutoHotkey v2.0")              # UTF-8 BOM for AutoHotkey
    text = raw.decode("utf-8-sig")
    for hotkey in ("F7:: ShowLast()", "F9:: SendNext()", "F10:: ToggleAuto()", "F11:: Restart()", "F12:: ExitApp()"):
        assert hotkey in text
    assert "INTERVAL_SEC := 125" in text                                          # F10: never faster than trade chat allows
    assert 'A_ScriptDir "\\reliquary_chat_messages.txt"' in text
    assert text.count("{") == text.count("}")                                     # braces balanced
    assert 'SendEvent "{Ctrl down}"' in text and "OPEN_DELAY   := 700" in text    # held Ctrl, time to open chat
    assert 'SendInput "{End}{BS 200}"' in text                                    # leftover draft cleared
    assert "F8::" not in text and "COOLDOWN_MS" not in text                       # F9 sends straight away, no F8


def test_chat_length_counts_links_like_the_game():
    # measured in game: this message was "18 over" the 180 limit; the same text without brackets went through
    msg = ("WTS [Boar Toxi-acrican] 750p | [Strun Sati-visidra] 750p | [Sobek Visi-satitox] 700p | "
           "[Sobek Sati-toxiata] 650p | [Dread Acri-satiata] 500p | [Boar Satidex] 400p")
    assert len(msg) == 162 and core.chat_length(msg) == 180 + 18
    assert core.chat_length(msg.replace("[", "").replace("]", "")) == 150
    links = ["[Boar Toxi-acrican] 750p", "[Strun Sati-visidra] 750p", "[Sobek Visi-satitox] 700p",
             "[Sobek Sati-toxiata] 650p", "[Dread Acri-satiata] 500p", "[Boar Satidex] 400p"]
    msgs = core.chat_messages(links, "WTS", sep=" | ")
    assert len(msgs) == 2 and all(core.chat_length(m) <= 180 for m in msgs)
    assert " | ".join(m[4:] for m in msgs) == " | ".join(links)                  # nothing lost


def test_autopost_follows_reliquary(data_dir):
    import os
    core.set_autopost_owner(4321)
    with open(core.AUTOPOST_OWNER_FILE, encoding="utf-8") as f:
        assert f.read() == "4321"
    core.clear_autopost_owner()
    assert not os.path.exists(core.AUTOPOST_OWNER_FILE)
    core.clear_autopost_owner()                             # already gone: fine
    text = core.AUTOPOST_AHK
    assert 'OWNER_FILE := A_ScriptDir "\\reliquary_autopost_owner.txt"' in text
    assert "SetTimer CheckReliquary, 3000" in text and "ProcessExist(Integer(pid))" in text
    assert text.index("SetTimer CheckReliquary") < text.index("__K_NEXT__::")   # set up before the hotkeys
    assert text.count("{") == text.count("}")


# ---------------------------------------------------------------- set caps

def _euphona():
    from conftest import mk_item
    cat = [mk_item("euphona_prime_set", "Euphona Prime Set", ["prime", "set", "weapon"], setRoot=True),
           mk_item("euphona_prime_receiver", "Euphona Prime Receiver", ["prime", "weapon", "component"]),
           mk_item("euphona_prime_barrel", "Euphona Prime Barrel", ["prime", "weapon", "component"]),
           mk_item("euphona_prime_blueprint", "Euphona Prime Blueprint", ["prime", "weapon", "blueprint"]),
           mk_item("kamas_prime_set", "Kamas Prime Set", ["prime", "set", "weapon"], setRoot=True),
           mk_item("kamas_prime_blade", "Kamas Prime Blade", ["prime", "weapon", "component"]),
           mk_item("dual_kamas_prime_set", "Dual Kamas Prime Set", ["prime", "set", "weapon"], setRoot=True),
           mk_item("dual_kamas_prime_blade", "Dual Kamas Prime Blade", ["prime", "weapon", "component"],
                   quantityInSet=2),
           mk_item("dual_kamas_prime_handle", "Dual Kamas Prime Handle", ["prime", "weapon", "component"])]
    e = lambda p, buy=None, n=5: {"ts": time.time(), "sell": p, "avg": p, "buy": buy, "n_sell": n, "n_buy": 2 if buy else 0}
    # the user's real prices (avg): the receiver is listed at the price of the whole set
    cache = {"euphona_prime_set": e(35), "euphona_prime_receiver": e(35, buy=25),
             "euphona_prime_barrel": e(5.7), "euphona_prime_blueprint": e(3)}
    return cat, cache, e


def test_avg_ignores_sellers_asking_far_more():
    # Kavasa Prime Buckle: one seller at 22p, one at 80p - not a 51p part
    top = {"data": {"sell": [{"platinum": 80}, {"platinum": 22}], "buy": []}}
    assert core.summarize(top)["avg"] == 22
    top = {"data": {"sell": [{"platinum": p} for p in (34, 35, 37)], "buy": []}}   # normal spread: all count
    assert core.summarize(top)["avg"] == 35.3
    # saved the old way with a skewed avg: checked again; a normal old one isn't
    assert core.decide({"ts": time.time(), "sell": 22, "avg": 51.0, "n_sell": 2}, "avg", 0, 10, 20, 9999, time.time()) == "fetch"
    assert core.decide({"ts": time.time(), "sell": 34, "avg": 35.3, "n_sell": 5}, "avg", 0, 10, 20, 9999, time.time()) == "reuse"


def _day(days_ago, volume, median, ma=None):
    t = time.strftime("%Y-%m-%dT00:00:00.000+00:00", time.gmtime(time.time() - days_ago * 86400))
    return {"datetime": t, "volume": volume, "median": median, "moving_avg": ma}


def test_steady_price_from_history():
    # Akjagara Prime Barrel's real history: AlecaFrame said 28p while live sellers asked 34-37p
    days = [_day(40, 50, 45, 44.0), _day(6, 23, 30, 30), _day(5, 21, 30, 29.6), _day(4, 54, 28, 29.1),
            _day(3, 29, 28, 28.8), _day(2, 18, 29, 28.5), _day(1, 19, 28, 28.2)]
    got = core.summarize_stats({"statistics_closed": {"90days": days}})
    assert got.pop("steady_day") == core._iso_ts(days[-1]["datetime"])           # the day the price is from
    assert got == {"steady": 28.2, "n_steady": 23 + 21 + 54 + 29 + 18 + 19,      # the 40-day-old day isn't counted
                   "trend": None, "fmt_steady": core.STEADY_FORMAT,              # no price two weeks before
                   "shift": None, "month_avg": None, "released": None}           # too little history for either
    assert core.summarize_stats({"statistics_closed": {"90days": [_day(2, 1, 20)]}})["steady"] == 20  # no average yet: median
    old_only = core.summarize_stats({"statistics_closed": {"90days": [_day(45, 9, 99, 99.0)]}})
    assert (old_only["steady"], old_only["n_steady"], old_only["trend"]) == (None, 0, None)
    assert core.is_thin({"steady": 20, "n_steady": 2}, "steady") and not core.is_thin({"steady": 20, "n_steady": 3}, "steady")


def test_fetch_steady_keeps_live_prices_and_back(web, data_dir):
    cache = {"soma_prime_barrel": {"ts": 1.0, "sell": 5, "avg": 7.0, "buy": 2, "n_sell": 3, "n_buy": 1}}
    item = {"slug": "soma_prime_barrel"}
    core.fetch_prices([item], "pc", cache, by="steady")
    e = cache["soma_prime_barrel"]
    assert (e["steady"], e["n_steady"], e["sell"], e["ts"]) == (5, 6, 5, 1.0) and e["ts_steady"] > 1
    core.fetch_prices([item], "pc", cache)                   # live again: steady stays
    assert cache["soma_prime_barrel"]["steady"] == 5 and cache["soma_prime_barrel"]["ts"] > 1


def test_decide_for_steady_prices():
    now = time.time()
    d = lambda e: core.decide(e, "steady", 30, 10, 20, 1800, now)
    assert d({"ts": now, "sell": 40}) == "fetch"                         # live only so far: needs a steady price
    assert d({"ts_steady": now - 60, "steady": 5, "n_steady": 1, "fmt_steady": core.STEADY_FORMAT}) == "reuse"
    # saved before Trend existed: checked once more to get it - unless it's far too cheap anyway
    assert d({"ts_steady": now - 60, "steady": 28, "n_steady": 9}) == "fetch"
    assert d({"ts_steady": now - 60, "steady": 5, "n_steady": 1}) == "skip"
    old = now - 2 * 86400
    assert d({"ts_steady": old, "steady": None, "n_steady": 0}) == "skip"  # no sales lately: not re-checked each time
    assert d({"ts_steady": old, "steady": 5, "n_steady": 1}) == "skip"     # few sales isn't a reason to re-check
    assert d({"ts_steady": old, "steady": 28, "n_steady": 9}) == "fetch"   # close to the minimum: re-check


def test_scan_with_steady_prices(web, data_dir):
    web.steady.update(akstiletto_prime_barrel=31, ash_prime_systems_blueprint=24)   # live: 42 and 50
    rows = core.scan(30, by="steady", catalogue=CATALOGUE, log=lambda m: None)
    assert [(r["name"], r["steady"]) for r in rows] == [("Orphan Prime Stock", 60), ("Akstiletto Prime Barrel", 31)]
    assert not [u for u in web.calls if u.endswith("/top")]              # only the history was fetched


# ---------------------------------------------------------------- your other listings

def test_listings_find_the_account_and_read_sell_orders(web, data_dir):
    rows = core.fetch_my_listings("tenno.", "pc", CATALOGUE)
    # the name isn't the slug: found through the owner of the riven auctions, then remembered
    assert core.load_settings()["wfm_slugs"] == {"tenno.": "tenno-1234"}
    assert [(r["link"], r["price"], r["kind"], r["type"], r["qty"]) for r in rows] == [
        ("[Ash Prime]", 75, "set", "Warframes", 1),
        ("[Primed Continuity] R10", 65, "mod", "Mods & arcanes", 8),
        ("[Ash Prime Systems]", 34, "part", "Warframes", 2)]      # hidden / buy / unknown left out
    n = len(web.calls)
    core.fetch_my_listings("https://warframe.market/profile/tenno.", "pc", CATALOGUE)   # a link works too
    assert not [u for u in web.calls[n:] if "/userId/" in u or "/auctions" in u]        # slug remembered
    with pytest.raises(RuntimeError, match="profile link"):
        core.wfm_user_slug("nobody", "pc")


def test_listing_filters_order_and_links():
    rows = [{"name": "Volt Prime Set", "link": "[Volt Prime]", "price": 75, "kind": "set", "type": "Warframes"},
            {"name": "Akbolto Prime Set", "link": "[Akbolto Prime]", "price": 75, "kind": "set", "type": "Weapons"},
            {"name": "Mag Prime Blueprint", "link": "[Mag Prime Blueprint]", "price": 34, "kind": "part", "type": "Warframes"},
            {"name": "Galvanized Hell", "link": "[Galvanized Hell] R10", "price": 65, "kind": "mod", "type": "Mods & arcanes"}]
    names = lambda rs: [r["name"].split()[0] for r in rs]
    assert names(core.filter_listings(rows, "Sets only")) == ["Volt", "Akbolto"]
    assert names(core.filter_listings(rows, "Sets only", "Weapons")) == ["Akbolto"]
    assert names(core.filter_listings(rows, "Everything", "Warframes")) == ["Volt", "Mag"]
    assert names(core.filter_listings(rows, "Mods & arcanes", "Weapons")) == ["Galvanized"]   # type doesn't apply
    assert names(core.sort_listings(rows, "Type")) == ["Mag", "Volt", "Akbolto", "Galvanized"]
    assert names(core.sort_listings(rows, "Lowest price first")) == ["Mag", "Galvanized", "Akbolto", "Volt"]
    assert core.listing_link(rows[3]) == "[Galvanized Hell] R10 65p" and core.listing_link(rows[0], False) == "[Volt Prime]"


def test_chat_separator():
    assert core.chat_separator("") == " " and core.chat_separator(" | ") == " | " and core.chat_separator(",") == " , "
    assert core.chat_messages(["[A] 5p", "[B] 3p"], "WTS", sep=core.chat_separator("/")) == ["WTS [A] 5p / [B] 3p"]


def test_steady_prices_are_reused_until_the_daily_update():
    day = 1_796_515_200                                       # a UTC midnight
    now = day + 15 * 3600                                     # 15:00 UTC: today's update (02:00) is out
    e = {"steady": 40, "n_steady": 9, "fmt_steady": core.STEADY_FORMAT}
    decide = lambda entry, at=now, reuse=45 * 60: core.decide(entry, "steady", 20, 10, 20, reuse, at)
    assert decide({**e, "ts_steady": day + 3 * 3600}) == "reuse"              # fetched after today's update
    assert decide({**e, "ts_steady": day - 2 * 3600}) == "fetch"              # before it: there's a new day
    assert decide({**e, "ts_steady": day - 2 * 3600, "steady_day": day - 86400}) == "reuse"  # already has yesterday
    assert decide({**e, "ts_steady": day + 3 * 3600}, reuse=0) == "fetch"     # ↻ Refresh: always live
    early = day + 3600                                        # 01:00 UTC: today's update isn't out yet
    assert decide({**e, "ts_steady": day - 20 * 3600}, at=early) == "reuse"   # fetched after yesterday's 02:00
    assert decide({**e, "ts_steady": day - 30 * 3600}, at=early) == "fetch"
    assert core.steady_rollover(now) == day + 2 * 3600 and core.steady_rollover(early) == day - 22 * 3600
    live = {"avg": 40, "ts": now - 3 * 3600, "n_sell": 9}
    assert core.decide(live, "avg", 20, 10, 20, 45 * 60, now) == "fetch"      # live prices keep 45 min


def test_trades_with_one_person_are_grouped():
    P = core.PLAT_PATH
    t = lambda ts, user, paid, n: {"ts": ts, "user": user, "plat_in": 0, "plat_out": paid,
                                   "gave": [(P, paid)], "got": [("axi_c11", n)]}
    trades = [t(0, "A", 18, 6), t(60, "B", 10, 2), t(120, "A", 18, 6), t(5000, "A", 5, 1), t(5100, None, 3, 1),
              t(5200, None, 3, 1)]
    groups = core.group_trades(trades)
    assert [[x["ts"] for x in g] for g in groups] == [[0, 120], [60], [5000], [5100], [5200]]  # >30 min / no name
    m = core.merge_trades(groups[0])
    assert (m["plat_out"], m["got"], m["gave"], m["count"], m["ts_first"], m["ts"]) == (
        36, [("axi_c11", 12)], [(P, 36)], 2, 0, 120)
    raw = [{"ts": "2026-11-20T10:00:00Z", "user": " Seller ", "tx": [], "rx": []},
           {"ts": "2026-11-20T11:00:00Z", "tx": [], "rx": []}]
    assert [x["user"] for x in core.parse_trades(raw)] == ["Seller", None]


def test_trend_compares_with_two_weeks_earlier():
    now = time.time()
    day = lambda n, v: {"datetime": time.strftime("%Y-%m-%dT00:00:00.000+00:00", time.gmtime(now - n * 86400)),
                        "volume": 3, "moving_avg": v, "median": v}
    got = core.summarize_stats({"statistics_closed": {"90days": [day(16, 40), day(15, 45), day(1, 54)]}}, now)
    assert (got["steady"], got["trend"]) == (54, 20)                  # vs 45p two weeks before the latest day
    got = core.summarize_stats({"statistics_closed": {"90days": [day(15, 60), day(1, 45)]}}, now)
    assert got["trend"] == -25
    got = core.summarize_stats({"statistics_closed": {"90days": [day(30, 60), day(1, 45)]}}, now)
    assert got["trend"] is None                                       # nothing near two weeks back


def test_chat_rows_name_order_counts_numbers():
    cands = [{"name": n, "item": None, "slug": None, "parts": [], "type": "", "link": f"[{n}]", "vaulted": None}
             for n in ("Axi A10 Relic", "Lith G1 Relic", "Axi A2 Relic")]
    rows = core.chat_rows(cands, {}, "steady", 0, {}, "Name (A-Z)")
    assert [r["name"] for r in rows] == ["Axi A2 Relic", "Axi A10 Relic", "Lith G1 Relic"]


def test_autopost_background_mode():
    text = core.AUTOPOST_AHK
    assert "BACKGROUND   := true" in text and "script version 8" in text
    # brings Warframe forward to send, then puts your window back; still waits for you to stop typing
    i_idle, i_bring, i_send, i_back = (text.index(x) for x in (
        "A_TimeIdlePhysical < 2000", "WinActivate GAME", "    SendNext()\n    if (back", "WinActivate back"))
    assert i_idle < i_bring < i_send < i_back


def test_chat_links_use_the_game_names():
    link = lambda n: core.chat_link(n, "Prime parts")
    assert link("Vauban Prime Systems Blueprint") == "[Vauban Prime Systems]"       # component blueprints
    assert link("Valkyr Prime Chassis Blueprint") == "[Valkyr Prime Chassis]"
    assert link("Atlas Prime Neuroptics Blueprint") == "[Atlas Prime Neuroptics]"
    assert link("Octavia Prime Blueprint") == "[Octavia Prime] BP"                  # main BPs can't be linked
    assert link("Kronen Prime Blueprint") == "[Kronen Prime] BP"
    assert link("Kronen Prime Blade") == "[Kronen Prime Blade]"
    assert link("Carrier Prime Systems") == "[Carrier Prime Systems]"
    assert core.chat_link("Ash Prime Set", "Prime sets") == "[Ash Prime]"


def test_parse_runs_reads_host_messages():
    runs = core.parse_runs("Mira hosts: Axi N14 4b4 Flawless (20+ Cycles) 2/4\n"
                           ":Gem:-Mira hosts: Axi B10 4b4 Radiant (20+ Cycles) 3/4\n"
                           ":Crown:Tenno42 hosts: Axi N14 2b2 Radiant 3/4\n"
                           "lfm anyone?\n")
    pick = lambda r: (r["host"], r["relic"], r["refinement"], r["method"], r["cycles"], r["slots"])
    assert [pick(r) for r in runs] == [("Mira", "Axi N14", "Flawless", "4b4", "20+", "2/4"),
                                       ("Mira", "Axi B10", "Radiant", "4b4", "20+", "3/4"),
                                       ("Tenno42", "Axi N14", "Radiant", "2b2", None, "3/4")]


def test_plan_run():
    run = {"refinement": "Radiant", "cycles": "20+", "cycles_n": 20}
    plan = lambda have: core.plan_run(run, have)
    assert plan({"Radiant": 25})["status"] == "ready"
    p = plan({"Radiant": 2, "Flawless": 3, "Intact": 30})          # Flawless first: cheaper to refine
    assert (p["status"], p["refine"], p["traces"]) == ("refine", 18, 3 * 50 + 15 * 100)
    p = plan({"Radiant": 4})                                     # 4 of 20 cycles: you wouldn't run it
    assert (p["status"], p["text"]) == ("short", "Not enough - 4 relics for 20+ cycles")
    p = plan({"Radiant": 4, "Intact": 6})                       # refining still isn't enough
    assert (p["status"], p["text"]) == ("short", "Not enough - 10 relics for 20+ cycles (4 Radiant + 6 to refine)")
    assert core.plan_run({**run, "refinement": None}, {"Intact": 3})["status"] == "short"
    assert plan({})["status"] == "none"
    assert core.plan_run({**run, "refinement": "Flawless"}, {"Radiant": 9})["status"] == "higher"  # no refining down
    assert core.plan_run({**run, "refinement": None}, {"Intact": 25})["status"] == "ready"         # any refinement


def test_run_missions_and_alternatives():
    run = lambda m, c: core.parse_runs(f"x hosts: Axi A1 {m} Radiant ({c} cycles)")[0]
    assert [core.run_missions(run(m, "20+")) for m in ("4b4", "2b2", "1b1")] == ["20+", "40+", "80+"]
    assert core.run_missions(core.parse_runs("x hosts: Axi A1 2b2 Radiant")[0]) == "2 per cycle"
    contents = {"Axi A1": {"Intact": {"Part": 2, "Junk": 25}, "Radiant": {"Part": 10}},
                "Lith B2": {"Intact": {"Part": 11}}, "Neo C3": {"Intact": {"Part": 11}},
                "Meso D4": {"Intact": {"Other": 11}}}
    alts = core.relics_with_part("Part", contents, exclude="Axi A1", owned={"Neo C3": 4},
                                 vaulted={"lith b2": False, "neo c3": True})
    assert [(a["relic"], a["own"], a["intact"]) for a in alts] == [("Neo C3", 4, 11), ("Lith B2", 0, 11)]


def test_match_primes_short_names():
    names = ["Boar", "Chroma", "Gara", "Garuda", "Khora", "Limbo", "Nekros", "Oberon", "Vauban", "Vectis"]
    found, unknown = core.match_primes("Vaub, Limbo, Nek, Chroma, Oberon, Garuda, Khora, Boar & Vectis", names)
    assert found == ["Vauban", "Limbo", "Nekros", "Chroma", "Oberon", "Garuda", "Khora", "Boar", "Vectis"]
    assert unknown == []
    assert core.match_primes("Gar and nekros prime relics", names) == (["Nekros"], ["gar"])   # Gara or Garuda?


def test_parse_runs_mixed_messages():
    names = ["Hydroid", "Ash", "Vauban"]
    runs = core.parse_runs("Neo H5, Hydroid 4b4r\nAsh hosts: Meso V9, Axi A1 2b2f 1/4\nVaub, Ash", names)
    pick = lambda r: (r["host"], r["relic"], r["prime"], r["method"], r["refinement"], r["slots"])
    assert [pick(r) for r in runs] == [
        ("", "Neo H5", None, "4b4", "Radiant", None), ("", None, "Hydroid", "4b4", "Radiant", None),
        ("Ash", "Meso V9", None, "2b2", "Flawless", "1/4"),            # a host called Ash isn't Ash Prime
        ("Ash", "Axi A1", None, "2b2", "Flawless", "1/4")]              # the last line is a Prime list
    assert not core.is_run_line("Vaub, Ash") and core.is_run_line("Hydroid 4b4r")
    contents = {"Lith H1": {"Intact": {"Hydroid Prime Blueprint": 2}}, "Neo H5": {"Intact": {"Other Prime Stock": 2}},
                "Axi H2": {"Intact": {"Hydroid Prime Chassis Blueprint": 11}}}
    out = core.expand_prime_runs(runs[:2], contents)
    assert [(r["relic"], r["prime"]) for r in out] == [("Neo H5", None), ("Lith H1", "Hydroid"), ("Axi H2", "Hydroid")]


def test_parse_runs_slash_parts_and_prime_labels():
    runs = core.parse_runs("Nidus/Saryn Lith S17 4b4r / Neo S19 2b2f 3/4", ["Nidus", "Saryn"])
    assert [(r["relic"], r["prime"], r["method"], r["refinement"], r["slots"]) for r in runs] == [
        ("Lith S17", None, "4b4", "Radiant", "3/4"),      # Primes next to a relic are labels, not runs
        ("Neo S19", None, "2b2", "Flawless", "3/4")]      # each ' / ' part has its own method


def test_parse_runs_either_refinement():
    a, b = core.parse_runs("Neo h5 2b2r|Axi n14 2b2f/r 2 cycles", [])
    assert (a["relic"], a["refinements"], b["relic"], b["refinements"]) == (
        "Neo H5", ["Radiant"], "Axi N14", ["Flawless", "Radiant"])
    assert core.plan_run(b, {"Flawless": 1, "Radiant": 1})["text"] == "Ready - 2 Flawless/Radiant"
    plan = core.plan_run(b, {"Intact": 3})                  # lower ones refine to the cheapest it takes
    assert (plan["status"], plan["refine"], plan["traces"]) == ("refine", 2, 100)


def test_read_autopost_last(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "AUTOPOST_LAST_FILE", str(tmp_path / "last.txt"))
    assert core.read_autopost_last() is None
    (tmp_path / "last.txt").write_text("\ufeff3\n7\n20261205143000\nWTB [Axi A1] 10p\n", encoding="utf-8")
    last = core.read_autopost_last()
    assert (last["n"], last["total"], last["msg"]) == (3, 7, "WTB [Axi A1] 10p")
    assert core.time.localtime(last["when"])[3:5] == (14, 30)
    (tmp_path / "last.txt").write_text("garbage", encoding="utf-8")
    assert core.read_autopost_last() is None


def test_scan_preview_shows_saved_prices_first(data_dir, web):
    first = core.scan(40, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=0)
    web.calls.clear()
    seen = []
    preview = lambda rows, low: seen.append(([r["slug"] for r in rows], len(web.order_calls())))
    rows = core.scan(40, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=0, preview=preview)
    assert seen[0] == ([r["slug"] for r in first], 0)          # saved results, before any live check
    assert web.order_calls() and [r["slug"] for r in rows] == [r["slug"] for r in first]
    seen.clear()
    core.scan(40, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=30, preview=preview)
    assert seen == []                                          # nothing to check live: no preview needed


def test_share_relics_round_trip_and_compare():
    text = core.share_relics_text({"Axi A1": 5, "Lith G1": 2, "Meso B3": 0}, {"Axi A1": {"Intact": 3, "Radiant": 2}}, "Alex")
    assert core.parse_shared_relics(text) == ("Alex", {"Lith G1": 2, "Axi A1": 5}, {"Axi A1": {"Intact": 3, "Radiant": 2}})
    assert core.parse_shared_relics("Axi A1 x3\nNeo N5 2")[1:] == ({"Axi A1": 3, "Neo N5": 2}, {})   # any plain list
    report = [{"relic": "Axi A1", "best": "X", "price": 50, "ev_intact": 9.5, "ev_radiant": 15, "vaulted": True}]
    rows = core.compare_relics({"Axi A1": 5, "Lith G1": 2}, {}, {"Axi A1": 1, "Neo N5": 3}, {}, report)
    assert [(r["relic"], r["both"]) for r in rows][0] == ("Axi A1", True) and rows[0]["ev"] == 9.5
    assert {r["relic"] for r in rows} == {"Axi A1", "Lith G1", "Neo N5"}


def test_parse_runs_in_game_recruiting_chat():
    text = ("* H [Axi A10 Relic] rad 3/4\nLF [Axi c11 relic] int\nH [axi a10 relic]\n"
            "Tenno42: H [Neo N5 Relic] flaw\nMira hosts: Axi N14 4b4 Flawless 2/4\n")
    runs = core.parse_runs(text, ["Hydroid"])
    assert [(r["host"], r["relic"], r["refinement"], r["slots"]) for r in runs] == [
        ("", "Axi A10", "Radiant", "3/4"),
        ("(LF)", "Axi C11", "Intact", "1/4"),                  # looking for a squad: a squad of one
        ("", "Axi A10", None, "1/4"),                          # no size given: just the host
        ("Tenno42", "Neo N5", "Flawless", "1/4"),              # 'Name: H ...' keeps the name
        ("Mira", "Axi N14", "Flawless", "2/4")]                # Discord messages unchanged
    assert core.parse_runs("Lith G1 4b4", [])[0]["slots"] is None   # only H / LF lines assume 1/4


def test_autopost_custom_keys(data_dir):
    path = core.write_autopost_script({"next": "^F9", "auto": "!a", "quit": " "})   # blank = default
    text = open(path, encoding="utf-8-sig").read()
    for line in ("F7:: ShowLast()", "^F9:: SendNext()", "!a:: ToggleAuto()", "F11:: Restart()", "F12:: ExitApp()"):
        assert line in text
    assert "Ctrl+F9 = send next" in text and "(Alt+A = stop)" in text and "__" not in text
    assert core.key_label("^+F9") == "Ctrl+Shift+F9" and core.key_label("Numpad1") == "Numpad1"
    assert core.check_autopost_keys(core.autopost_keys({"next": "^F9"})) is None
    assert "used twice" in core.check_autopost_keys({"next": "F9", "auto": "f9"})
    assert "stop you typing" in core.check_autopost_keys({"next": "q"})   # a bare letter would block typing
    assert "isn't a key" in core.check_autopost_keys({"next": "F9:: Run calc"})


def test_vrc_host_lines():
    assert core.vrc_host_lines(["Meso V6"]) == ["Meso V6"]                                # the bot's defaults
    assert core.vrc_host_lines(["Axi E1"], "2b2", "Radiant") == ["Axi E1 2b2 rad"]
    assert core.vrc_host_lines(["Axi V8"], "4b4", "Radiant", 2) == ["Axi V8 4b4 rad 2/4"]
    assert core.vrc_host_lines(["Lith T3"], "4b4", "Flawless", steel_path=True) == ["Lith T3 4b4 flaw SP"]
    assert core.vrc_host_lines(["Neo S5", "Neo V10"], "2b2", "Exceptional", railjack=True) == [
        "Neo S5 2b2 exc RJ", "Neo V10 2b2 exc RJ"]                                        # one line per host
    assert core.vrc_host_lines(["Axi A1"], "Bot's default", "Intact", 1) == ["Axi A1 intact"]
    assert core.vrc_host_message(["Neo S15", "Neo N17", "Neo M1"]) == "@relicbot Neo S15\nNeo N17\nNeo M1"


def test_vrc_traces_line():
    assert core.vrc_traces_line("Axi") == "Traces Axi"
    assert core.vrc_traces_line("Lith", 2, steel_path=True) == "Traces Lith 2/4 SP"
    assert core.vrc_host_message([core.vrc_traces_line("Neo")]) == "@relicbot Traces Neo"


class _FakeDownload:
    def __init__(self, data):
        self.data, self.headers = data, {"Content-Length": str(len(data))}

    def read(self, n):
        out, self.data = self.data[:n], self.data[n:]
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_and_install_update(tmp_path, monkeypatch):
    exe = tmp_path / "Reliquary.exe"
    exe.write_bytes(b"MZ old")
    new = b"MZ" + b"x" * 600_000
    monkeypatch.setattr(core.urllib.request, "urlopen", lambda req, timeout=0: _FakeDownload(new))
    seen = []
    path = core.download_update({"exe_url": "https://example.invalid/Reliquary.exe", "exe_size": len(new)}, folder=str(tmp_path),
                                progress=lambda d, t: seen.append((d, t)))
    assert open(path, "rb").read() == new and seen[-1] == (len(new), len(new))
    core.install_update(path, exe=str(exe), launch=False)                 # swap: running exe renamed away
    assert exe.read_bytes() == new and (tmp_path / "Reliquary.old.exe").read_bytes() == b"MZ old"
    assert not (tmp_path / "Reliquary.new.exe").exists()
    core.cleanup_old_update(str(exe))                                      # next start: old one deleted
    assert not (tmp_path / "Reliquary.old.exe").exists() and exe.exists()
    # a cut-off or wrong download is refused and leaves nothing behind
    monkeypatch.setattr(core.urllib.request, "urlopen", lambda req, timeout=0: _FakeDownload(b"MZ short"))
    with pytest.raises(ValueError):
        core.download_update({"exe_url": "https://example.invalid/Reliquary.exe", "exe_size": 999}, folder=str(tmp_path))
    monkeypatch.setattr(core.urllib.request, "urlopen", lambda req, timeout=0: _FakeDownload(b"<html>"))
    with pytest.raises(ValueError):
        core.download_update({"exe_url": "https://example.invalid/Reliquary.exe", "exe_size": None}, folder=str(tmp_path))
    assert sorted(f.name for f in tmp_path.iterdir()) == ["Reliquary.exe"]


def test_update_starts_the_new_exe_with_a_clean_environment(monkeypatch):
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", r"C:\\Temp\\_MEI123")
    monkeypatch.setenv("_MEIPASS2", r"C:\\Temp\\_MEI123")
    monkeypatch.setenv("TCL_LIBRARY", r"C:\\Temp\\_MEI123\\tcl")
    monkeypatch.setenv("PATH", "keep-me")
    env = core.fresh_process_env()
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1" and env["PATH"] == "keep-me"
    assert not any(k.startswith(("_PYI", "_MEI")) for k in env) and "TCL_LIBRARY" not in env


def test_parse_runs_traces_farms():
    runs = core.parse_runs("MaBriO hosts: @Traces Lith 4b4 Intact 1/4 | 8 Daily TennoBaum\n"
                           "@relicbot Traces Axi\nMira hosts: Axi A1 4b4 rad", ["Hydroid"])
    assert [(r["host"], r["relic"], r["traces"], r["method"], r["refinement"], r["slots"]) for r in runs] == [
        ("MaBriO", None, "Lith", "4b4", "Intact", "1/4"),       # '| 8 Daily TennoBaum' is just their note
        ("", None, "Axi", None, None, None),
        ("Mira", "Axi A1", None, "4b4", "Radiant", None)]
    plan = core.plan_run(runs[0], {"Intact": 12, "Radiant": 2})
    assert (plan["status"], plan["text"]) == ("ready", "Ready - 12 Intact")


def test_trades_count_before_the_relic_list_catches_up(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "HISTORY_FILE", str(tmp_path / "h.json"))
    relic_of = {"/R/LithG1": ("Lith G1", "Intact"), "/R/AxiA1Rad": ("Axi A1", "Radiant")}.get
    core.record_relic_update({"Lith G1": 2, "Axi A1": 1}, [("Lith G1", "Intact", 2), ("Axi A1", "Radiant", 1)],
                             "AlecaFrame", now=1000)
    old = {"ts": 900, "gave": [], "got": [("/R/LithG1", 5)]}                  # before the list: already in it
    new = {"ts": 1100, "gave": [("/R/AxiA1Rad", 1)], "got": [("/R/LithG1", 3), ("/Plat", 20)]}
    assert core.add_trades_to_inventory([old, new], relic_of, now=1200)
    assert not core.add_trades_to_inventory([old, new], relic_of, now=1200)   # each trade counts once
    totals, detail, _ts, source = core.current_inventory()
    assert totals == {"Lith G1": 5} and detail == {"Lith G1": {"Intact": 5}} and source == "AlecaFrame + 1 trade"
    # AlecaFrame hasn't updated yet: same list again, the trade still counts
    core.record_relic_update({"Lith G1": 2, "Axi A1": 1}, [("Lith G1", "Intact", 2), ("Axi A1", "Radiant", 1)],
                             "AlecaFrame", now=1300)
    assert core.current_inventory()[0] == {"Lith G1": 5}
    # now it has (one already cracked: +2), and Axi A1 is gone - no double counting
    core.record_relic_update({"Lith G1": 4}, [("Lith G1", "Intact", 4)], "AlecaFrame", now=1400)
    assert core.current_inventory()[0] == {"Lith G1": 4} and core.current_inventory()[3] == "AlecaFrame"


def test_trade_settled_by_the_next_list_when_it_shows(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "HISTORY_FILE", str(tmp_path / "h.json"))
    relic_of = {"/R/LithG1": ("Lith G1", "Intact"), "/R/NeoV9": ("Neo V9", "Intact")}.get
    core.record_relic_update({"Lith G1": 2}, [("Lith G1", "Intact", 2)], "AlecaFrame", now=1000)
    core.add_trades_to_inventory([{"ts": 1100, "gave": [], "got": [("/R/LithG1", 3), ("/R/NeoV9", 2)]}],
                                 relic_of, now=1100)
    # the next list could be from before or after the trade: it shows Lith G1 (settled) but not Neo V9 yet
    core.record_relic_update({"Lith G1": 5}, [("Lith G1", "Intact", 5)], "AlecaFrame", now=1200)
    assert core.current_inventory()[0] == {"Lith G1": 5, "Neo V9": 2}


def test_web_address():
    assert core.web_address(" warframe.market ") == "https://warframe.market"
    assert core.web_address("http://localhost:8080/x") == "http://localhost:8080/x"
    assert [core.web_address(t) for t in ("", "ppink", "two words.com", "C:\\x.exe")] == [None] * 4
    assert core.site_name("https://www.warframe.market/x") == "warframe.market"
    assert core.is_web_address("HTTPS://a.b") and not core.is_web_address("C:\\tools\\a.ahk")


# ---------- Prime Resurgence ----------

def test_projection_ref_matches_market_game_ref():
    assert core._projection_ref("/Lotus/StoreItems/Types/Game/Projections/T1VoidProjectionSevagothHydroidVaultABronze") \
        == "/Lotus/Types/Game/Projections/T1VoidProjectionSevagothHydroidVaultA"


def test_resurgence_marks_varzias_relics(web, data_dir):
    web.varzia = ["/Lotus/Types/Game/Projections/T4VoidProjectionE"]          # Axi A1
    cat = core.fetch_catalogue("pc")                                           # loads Varzia's list too
    vmap = core.relic_vaulted_map(cat)
    assert vmap["axi a1"] == core.RESURGENCE and vmap["lith g1"] is False
    until = core.resurgence_until_text()
    assert until and core.VAULTED_TEXT[core.RESURGENCE] == f"Resurgence to {until}"
    assert core.VAULTED_CSV[core.RESURGENCE] == "resurgence"
    # a part: farmable if any relic still drops, Resurgence if only Varzia's has it, else vaulted
    assert core.part_vaulted([{"vaulted": core.RESURGENCE}, {"vaulted": True}]) == core.RESURGENCE
    assert core.part_vaulted([{"vaulted": core.RESURGENCE}, {"vaulted": False}]) is False
    assert core.part_vaulted([{"vaulted": True}]) is True
    # saved: the next load doesn't ask again
    n = len(web.calls)
    core.load_resurgence()
    assert len(web.calls) == n


def test_resurgence_over_or_unavailable(web, data_dir):
    web.varzia = ["/Lotus/Types/Game/Projections/T4VoidProjectionE"]
    web.varzia_until = time.time() - 60                          # rotation already over
    core.load_resurgence()
    assert core.relic_vaulted_map(core.CATALOGUE if hasattr(core, "CATALOGUE") else []) == {}
    assert core._resurgence["refs"] == []

    def broken(*a, **k):
        raise OSError("offline")
    web.http_json = broken
    core.http_json = broken
    assert core.load_resurgence() == {"refs": [], "until": None}     # never stops a search


# ---------- price shifts and outlook ----------

def _series(prices, volume=10):
    """Daily history ending yesterday, one day per price (median = moving average)."""
    n = len(prices)
    return [_day(n - i, volume, p, p) for i, p in enumerate(prices)]


def test_shift_found_and_used_as_the_price():
    # Mag Prime Blueprint after the Tau update: ~28p for weeks, then 18, 15, 15, 15
    days = _series([28, 29, 28, 30, 28, 29, 29, 28, 27, 26, 27, 27, 28, 29, 28, 27, 18, 15, 15, 15])
    for d in days:                                     # the site's 7-day average still remembers 27p
        d["moving_avg"] = 22.0
    got = core.summarize_stats({"statistics_closed": {"90days": days}})
    assert got["shift"]["pct"] == -46 and got["shift"]["day"] == core._iso_ts(days[-4]["datetime"])
    assert got["steady"] == 15                         # the price since the drop, not the 7-day average
    text, why, kind = core.outlook(got)
    assert kind == "drop" and text.startswith("▼46% ") and "stayed there" in why


def test_no_shift_for_one_odd_day_or_a_slow_slide():
    assert core.find_shift(_series([30] * 15 + [15])) is None              # one day isn't a level
    assert core.find_shift(_series([30, 29, 28, 27, 26, 25, 24, 23, 22, 21, 20, 19, 18, 17, 16])) is None
    rise = core.find_shift(_series([10] * 15 + [14, 14, 14]))
    assert rise["pct"] == 40


def test_outlook_labels():
    assert core.outlook(None) == ("", "", "")
    assert core.outlook({"steady": 20})[2] == ""                                     # no 30-day average
    assert core.outlook({"steady": 20, "month_avg": 20.5})[0] == "Steady"
    text, why, kind = core.outlook({"steady": 16, "month_avg": 20})
    assert (text, kind) == ("↓ falling (-20%)", "falling") and "back up 2 weeks later only 44%" in why
    text, why, kind = core.outlook({"steady": 26, "month_avg": 20})
    assert (text, kind) == ("↑ high (+30%)", "high") and "came back down within 2 weeks 69%" in why
    assert core.outlook({"steady": 16, "month_avg": 20}, core.RESURGENCE)[2] == "resurgence"


def test_relic_report_outlook_follows_the_best_part(web, data_dir):
    web.varzia = ["/Lotus/Types/Game/Projections/T4VoidProjectionE"]          # Axi A1: only relic with Ash Sys
    cat = core.fetch_catalogue("pc")
    contents = core.relic_contents(core.load_relic_data())
    cache = {"ash_prime_systems_blueprint": {"steady": 50, "n_steady": 9, "month_avg": 50},
             "akstiletto_prime_barrel": {"steady": 30, "n_steady": 9, "month_avg": 20},
             "soma_prime_barrel": {"steady": 5, "n_steady": 9, "month_avg": 5}}
    rows = {r["relic"]: r for r in core.relic_report({"Axi A1": 1, "Lith G1": 1}, contents, cat, "pc", "steady",
                                                       30, cache=cache)}
    assert rows["Axi A1"]["vaulted"] == core.RESURGENCE
    assert rows["Axi A1"]["outlook"][2] == "resurgence"            # Ash Prime Systems: only in Varzia's relic
    parts = {p["name"]: p["outlook"][2] for p in rows["Axi A1"]["parts"]}
    assert parts["Akstiletto Prime Barrel"] == "high"              # also in Lith G1, which still drops
    assert rows["Lith G1"]["best"] == "Akstiletto Prime Barrel" and rows["Lith G1"]["outlook"][2] == "high"


# ---------- Trade watch: relic names from OCR'd text ----------

def test_trade_relics_from_text_forgives_ocr_slips():
    known = ["Axi A1", "Axi A10", "Neo N25", "Lith S20", "Meso O5", "Lith G1"]
    read = lambda *lines: core.trade_relics_from_text(list(lines), known)
    assert read("AXI A1 RELIC", "NEO N25 RELIC [RADIANT]", "LITH S20 RELIC", "Meso 05 Relic") == \
        [("Axi A1", None), ("Neo N25", "Radiant"), ("Lith S20", None), ("Meso O5", None)]
    assert read("AXl AI RELlC") == [("Axi A1", None)]                       # l for i, I for 1
    assert read("AXIA1RELIC  NE0 N25") == [("Axi A1", None), ("Neo N25", None)]   # no space read
    assert read("x2 Axi A10 Relic [Flawless]") == [("Axi A10", "Flawless")]   # A10, not A1
    assert read("LITH G1 RELIC", "LITH G1 RELIC") == [("Lith G1", None)]      # once
    assert read("Lith G1 Relic", "Lith G1 Relic [Radiant]") == [("Lith G1", None), ("Lith G1", "Radiant")]
    assert read("Trade with Tenno: 40 platinum", "Neo Z99 Relic") == []      # not a relic that exists
    six = core.trade_relics_from_text([f"Axi A{n} Relic" for n in range(1, 9)], [f"Axi A{n}" for n in range(1, 9)])
    assert len(six) == 6


def test_screen_reader_reports_a_missing_helper(monkeypatch):
    import subprocess

    class Proc:
        stdin = None

        def __init__(self, *a, **k):
            import io
            self.stdout = io.StringIO('{"error": "no OCR language installed"}\n')

        def poll(self):
            return 1
    monkeypatch.setattr(subprocess, "Popen", Proc)
    with pytest.raises(core.OcrError, match="no OCR language"):
        core.ScreenReader().read(0, 0, 10, 10)


def test_new_prime_priced_from_latest_days_with_a_falling_outlook():
    # Kullervo Prime Blueprint's first 5 days (released Dec 9 2026)
    days = _series([25, 20, 19, 15, 14], volume=800)
    for d, ma in zip(days, [25, 22.5, 21.3, 19.8, 18.6]):
        d["moving_avg"] = ma                          # the site's average lags the fall
    got = core.summarize_stats({"statistics_closed": {"90days": days}})
    assert got["released"] == core._iso_ts(days[0]["datetime"])
    assert got["steady"] == 14.5 and got["shift"] is None      # last 2 days, not 18.6
    text, why, kind = core.outlook(got)
    assert kind == "new" and text == f"↓ new: ~{round(core.new_prime_estimate(14.5, 5, 14))}p in 2 wk"
    assert "Released" in why and "in a month" in why
    # the curve: half gone by day 14, and estimates scale from where the part is now
    assert core.new_prime_curve(14) == 0.49 and core.new_prime_curve(200) == 0.28
    assert round(core.new_prime_estimate(14.5, 5, 25), 1) == round(14.5 * 0.45 / 0.76, 1)
    # a part with a full 90 days of history isn't new
    old = _series([20] * 89, volume=800)
    assert core.summarize_stats({"statistics_closed": {"90days": old}})["released"] is None
    rare = [d for i, d in enumerate(_series([20] * 30, volume=800)) if i % 3 == 0]   # sold now and then
    assert core.summarize_stats({"statistics_closed": {"90days": rare}})["released"] is None
    quiet = _series([20] * 10, volume=3)                                             # few sales a day
    assert core.summarize_stats({"statistics_closed": {"90days": quiet}})["released"] is None


def test_trade_relics_codes_split_by_ocr_and_other_eras():
    known = ["Lith C1", "Lith C15", "Neo N25", "Meso O5", "Axi A1", "Axi I1", "Axi L1", "Vanguard C1"]
    read = lambda *lines: core.trade_relics_from_text(list(lines), known)
    assert read("LITH C1 5 RELIC") == [("Lith C15", None)]            # one code read as two words
    assert read("Lith C 15 Relic") == [("Lith C15", None)]
    assert read("Neo N2 5 Relic [Radiant]") == [("Neo N25", "Radiant")]
    assert read("Lith C1 Relic") == [("Lith C1", None)]               # a real C1 stays C1
    assert read("Axi A1 x3") == [("Axi A1", None)]                    # a quantity isn't part of the code
    assert read("Axi l1 Relic") == [("Axi I1", None)]                 # OCR's lowercase l is mostly a capital I
    assert read("AXI L1 RELIC") == [("Axi L1", None)]
    assert read("Vanguard C1 Relic", "VanguardC1Relic") == [("Vanguard C1", None)]   # eras from the relic list


def test_every_relic_survives_common_ocr_slips():
    import itertools
    known = [f"{t} {l}{n}" for t, l, n in itertools.product(["Lith", "Meso", "Neo", "Axi"], "ABCGILOSTZ",
                                                            [1, 2, 5, 10, 15, 21])]
    for k in known:
        tier, code = k.split()
        letters, digits = code[:1], code[1:]
        for text in (f"{tier} {code} Relic", f"{tier.upper()}{code}RELIC", f"{tier} {letters} {digits} Relic",
                     f"{tier} {code.replace('O', '0')} Relic", f"{tier} {letters}{digits.replace('1', 'I')} Relic",
                     f"{tier} {code[:-1]} {code[-1]} Relic" if len(digits) == 2 else f"{tier} {code} Relic"):
            assert core.trade_relics_from_text([text], known) == [(k, None)], text


def test_read_trade_combines_passes_and_remembers_slots():
    known = ["Lith G9", "Neo K6", "Neo K7", "Neo S18"]
    line = lambda n, *words: {"text": " ".join(w[0] for w in words), "pass": n, "words": list(words)}
    # pass 0 loses K7, pass 1 loses K6 - like the real trade window; G9 read as 'Gg'
    main = [line(0, ("Lith", 250, 420, 30, 14), ("Gg", 284, 420, 18, 14), ("Relic", 306, 420, 40, 14),
                 ("Neo", 480, 420, 30, 14), ("K6", 514, 420, 18, 14), ("Relic", 536, 420, 40, 14),
                 ("Neo", 940, 420, 30, 14), ("Relic", 974, 420, 40, 14)),
            line(1, ("Neo", 480, 420, 30, 14), ("Relic", 514, 420, 40, 14),
                 ("Neo", 941, 421, 30, 14), ("K7", 975, 421, 18, 14), ("Relic", 997, 421, 40, 14))]

    class Reader:
        calls = []

        def read(self, *area, passes=None):
            Reader.calls.append(passes)
            return main if passes is None else []          # close re-reads find nothing here

    memory = []
    lines, found = core.read_trade(Reader(), (0, 0, 1400, 300), known, memory)
    assert [f["relic"] for f in found] == ["Lith G9", "Neo K6", "Neo K7"]
    assert found[0]["name_box"][2] > found[0]["box"][2]       # the whole name, 'Relic' included
    # next read: K7 lost by every pass - the slot keeps what it was, without a close re-read
    main[:] = [line(0, ("Neo", 940, 420, 30, 14), ("Relic", 974, 420, 40, 14))]
    Reader.calls.clear()
    _, found = core.read_trade(Reader(), (0, 0, 1400, 300), known, memory)
    assert [f["relic"] for f in found] == ["Neo K7"] and Reader.calls == [None]
    # a slot never read: a close read of just that name
    memory.clear()
    _, found = core.read_trade(Reader(), (0, 0, 1400, 300), known, memory)
    assert found[0]["relic"] is None and Reader.calls[-1] == core.SLOT_PASSES
    # slots gone for a few reads are forgotten
    main[:] = []
    for _ in range(core.SLOT_FORGET):
        core.read_trade(Reader(), (0, 0, 1400, 300), known, memory)
    assert memory == []


def test_read_trade_slows_close_reads_of_a_slot_it_cant_read():
    known = ["Neo K7"]
    main = [{"text": "Neo Relic", "pass": 0, "words": [("Neo", 940, 420, 30, 14), ("Relic", 974, 420, 40, 14)]}]

    class Reader:
        close_reads = 0

        def read(self, *area, passes=None):
            if passes is None:
                return main
            Reader.close_reads += 1
            return []
    memory, per_look = [], []
    for _ in range(20):
        before = Reader.close_reads
        core.read_trade(Reader(), (0, 0, 1400, 300), known, memory)
        per_look.append(Reader.close_reads - before)
    # every look for the first SLOT_TRIES, then one in SLOT_EVERY
    assert per_look[:core.SLOT_TRIES] == [1] * core.SLOT_TRIES
    assert sum(per_look) == core.SLOT_TRIES + len([n for n in range(core.SLOT_TRIES, 20) if n % core.SLOT_EVERY == 0])


def test_screen_reader_never_starts_a_helper_after_close(monkeypatch):
    import subprocess
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: started.append(a))
    r = core.ScreenReader()
    r.close()
    with pytest.raises(core.OcrError, match="stopped"):
        r.read(0, 0, 10, 10)                    # Stop pressed mid-look: no new PowerShell nobody would close
    assert started == []


def test_resurgence_kept_when_the_worldstate_doesnt_answer(web, data_dir):
    web.varzia = ["/Lotus/Types/Game/Projections/T4VoidProjectionE"]          # Axi A1
    core.load_resurgence()
    saved = core._read_json(core.RESURGENCE_FILE, {})
    saved["fetched"] -= core.RESURGENCE_MAX_AGE + 60                           # time to ask again...
    core._write_json(core.RESURGENCE_FILE, saved)
    web.http_json = core.http_json = lambda *a, **k: None                      # ...and no answer (site down)
    got = core.load_resurgence()
    assert got["refs"] == saved["refs"] and got["refs"]                         # still Varzia's until it ends


def test_one_bad_reply_doesnt_stop_the_rest(data_dir, web):
    items = [i for i in CATALOGUE if core.is_prime_part(i, False)]
    real = web.http_json

    def flaky(url, *a, **k):
        if items[0]["slug"] in url:
            raise ValueError("Expecting value: line 1 column 1")              # an error page, not JSON
        return real(url, *a, **k)
    core.http_json = flaky
    cache = {}
    core.fetch_prices(items, "pc", cache)
    assert set(cache) == {i["slug"] for i in items[1:]}


def test_http_json_retries_a_page_that_isnt_json(monkeypatch):
    import io
    replies = [io.BytesIO(b"<html>Cloudflare</html>"), io.BytesIO(b'{"ok": 1}')]

    class Reply:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self.body

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(core.urllib.request, "urlopen", lambda req, timeout=0: Reply(replies.pop(0)))
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    assert core.http_json("https://example.invalid/x") == {"ok": 1}


def test_all_fetches_share_one_rate_limit():
    assert core._LIMITER.interval is None          # follows DELAY, and every _fetch_many uses this one


def test_screen_reader_tries_again_after_a_failed_start(monkeypatch):
    import io
    import subprocess
    replies = ['{"error": "no OCR language installed"}\n', '{"ready": true}\n{"lines": []}\n']

    class Proc:
        def __init__(self, *a, **k):
            self.stdout, self.stdin = io.StringIO(replies.pop(0)), io.StringIO()

        def poll(self):
            return None

        def kill(self):
            pass
    monkeypatch.setattr(subprocess, "Popen", Proc)
    r = core.ScreenReader()
    with pytest.raises(core.OcrError, match="no OCR language"):
        r.read(0, 0, 10, 10)
    assert r.read(0, 0, 10, 10) == []           # not stuck on "stopped": the next look starts it again


def test_screen_reader_stopped_while_starting_ends_that_helper(monkeypatch):
    import io
    import subprocess
    killed = []
    r = core.ScreenReader()

    class Proc:
        def __init__(self, *a, **k):
            self.stdout, self.stdin = io.StringIO('{"ready": true}\n'), io.StringIO()
            r.close()                          # Stop lands while PowerShell is starting

        def poll(self):
            return None

        def kill(self):
            killed.append(self)
    monkeypatch.setattr(subprocess, "Popen", Proc)
    with pytest.raises(core.OcrError, match="stopped"):
        r._start()
    assert len(killed) == 1


def test_resurgence_kept_when_the_worldstate_sends_an_error(web, data_dir):
    web.varzia = ["/Lotus/Types/Game/Projections/T4VoidProjectionE"]
    core.load_resurgence()
    saved = core._read_json(core.RESURGENCE_FILE, {})
    saved["fetched"] -= core.RESURGENCE_MAX_AGE + 60
    core._write_json(core.RESURGENCE_FILE, saved)
    web.http_json = core.http_json = lambda *a, **k: {"error": "Internal Server Error", "code": 500}
    assert core.load_resurgence()["refs"] == saved["refs"]
    assert core._read_json(core.RESURGENCE_FILE, {})["refs"] == saved["refs"]   # saved copy not overwritten


def test_a_reply_in_an_odd_shape_doesnt_stop_the_rest(data_dir, web):
    items = [i for i in CATALOGUE if core.is_prime_part(i, False)]
    real = web.http_json
    core.http_json = lambda url, *a, **k: ["odd"] if items[0]["slug"] in url else real(url, *a, **k)
    cache = {}
    core.fetch_prices(items, "pc", cache)
    assert set(cache) == {i["slug"] for i in items[1:]}


# ---------- AlecaFrame's lastData.dat ----------

DAT_INVENTORY = {"PremiumCredits": 1234, "MiscItems": [
    {"ItemType": "/Lotus/Types/Game/Projections/T4VoidProjectionEBronze", "ItemCount": 3},      # Axi A1 Intact
    {"ItemType": "/Lotus/Types/Game/Projections/T4VoidProjectionEPlatinum", "ItemCount": 2},    # Axi A1 Radiant
    {"ItemType": "/Lotus/Types/Game/Projections/T1VoidProjectionGOneSilver", "ItemCount": 4},   # not on the market
    {"ItemType": "/Lotus/Types/Game/Projections/T5VoidProjectionReqBronze", "ItemCount": 9},    # Requiem: left out
    {"ItemType": "/Lotus/Types/Recipes/Weapons/WeaponParts/AkstilettoPrimeBarrel", "ItemCount": 5},
    {"ItemType": "/Lotus/Types/Items/MiscItems/Ferrite", "ItemCount": 900}]}
DE_NAMES = {"/Lotus/Types/Game/Projections/T1VoidProjectionGOneSilver": "Lith G1",
            "/Lotus/Types/Game/Projections/T5VoidProjectionReqBronze": "Requiem I"}


def test_aleca_dat_relics_and_parts():
    totals, detail, unknown = core.aleca_dat_relics(DAT_INVENTORY, CATALOGUE)
    assert totals == {"Axi A1": 5} and len(unknown) == 2                    # Lith G1 has no gameRef on the market
    totals, detail, unknown = core.aleca_dat_relics(DAT_INVENTORY, CATALOGUE, DE_NAMES)
    assert totals == {"Axi A1": 5, "Lith G1": 4} and unknown == []
    assert sorted(detail) == [("Axi A1", "Intact", 3), ("Axi A1", "Radiant", 2), ("Lith G1", "Exceptional", 4)]
    assert core.aleca_dat_parts(DAT_INVENTORY, CATALOGUE) == {"Akstiletto Prime Barrel": 5}


def test_import_aleca_dat_only_when_it_changed(data_dir, web, monkeypatch):
    path = data_dir / "lastData.dat"
    path.write_text(json.dumps(DAT_INVENTORY), encoding="utf-8")
    monkeypatch.setattr(core, "aes_cbc_decrypt", lambda data, key, iv: data)       # (the real one: Windows test)
    monkeypatch.setattr(core, "de_relic_names", lambda: DE_NAMES)
    got = core.import_aleca_dat(CATALOGUE, path=str(path))
    assert got["totals"] == {"Axi A1": 5, "Lith G1": 4} and got["plat"] == 1234
    assert core.my_parts() == {"Akstiletto Prime Barrel": 5}
    assert core.import_aleca_dat(CATALOGUE, path=str(path), last_mtime=got["mtime"]) is None
    path.write_text(json.dumps({"MiscItems": "nope"}), encoding="utf-8")
    with pytest.raises(ValueError):
        core.read_aleca_dat(str(path))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' own crypto")
def test_aes_cbc_decrypt_reads_what_aes_cbc_wrote():
    import ctypes
    import ctypes.wintypes as wt
    plain = json.dumps(DAT_INVENTORY).encode()
    bc = ctypes.WinDLL("bcrypt")                      # encrypt the way AlecaFrame does, with Windows' AES
    alg, key = wt.HANDLE(), wt.HANDLE()
    bc.BCryptOpenAlgorithmProvider(ctypes.byref(alg), "AES", None, 0)
    mode = "ChainingModeCBC\0".encode("utf-16-le")
    bc.BCryptSetProperty(alg, "ChainingMode", mode, len(mode), 0)
    k = core._ALECA_DAT_KEY
    bc.BCryptGenerateSymmetricKey(alg, ctypes.byref(key), None, 0, ctypes.create_string_buffer(k, len(k)), len(k), 0)
    n = wt.ULONG()
    out = ctypes.create_string_buffer(len(plain) + 16)
    iv = ctypes.create_string_buffer(core._ALECA_DAT_IV, 16)
    assert bc.BCryptEncrypt(key, ctypes.create_string_buffer(plain, len(plain)), len(plain), None, iv, 16,
                            out, len(out), ctypes.byref(n), 1) == 0
    bc.BCryptDestroyKey(key)
    bc.BCryptCloseAlgorithmProvider(alg, 0)
    assert core.aes_cbc_decrypt(out.raw[:n.value], core._ALECA_DAT_KEY, core._ALECA_DAT_IV) == plain
    with pytest.raises(OSError):
        core.aes_cbc_decrypt(b"x" * 32, core._ALECA_DAT_KEY, core._ALECA_DAT_IV)   # bad padding: not a crash


def test_de_relic_names_from_the_public_export(data_dir, web):
    import lzma
    index = lzma.compress(b"ExportCustoms_en.json!00_x\r\nExportRelicArcane_en.json!00_abc\r\n", format=lzma.FORMAT_ALONE)
    export = json.dumps({"ExportRelicArcane": [
        {"uniqueName": "/Lotus/Types/Game/Projections/T2VoidProjectionKullervoPrimeEBronze", "name": "Meso V21 Relic"},
        {"uniqueName": "/Lotus/Upgrades/CosmeticEnhancers/Offensive/X", "name": "Arcane X"}]}).encode()
    asked = []

    def http_bytes(url, timeout=30):
        asked.append(url)
        return index if url == core.DE_EXPORT_INDEX else export
    web.http_bytes = core.http_bytes = http_bytes
    names = core.de_relic_names()
    assert names == {"/Lotus/Types/Game/Projections/T2VoidProjectionKullervoPrimeEBronze": "Meso V21"}
    assert asked[1].endswith("ExportRelicArcane_en.json!00_abc")
    assert core.de_relic_names() == names and len(asked) == 2                     # saved for a day

    def offline(url, timeout=30):
        raise OSError("offline")
    core.http_bytes = offline
    assert core.de_relic_names(max_age=0) == names                                # stale copy beats nothing
