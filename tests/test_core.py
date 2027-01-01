import calendar
import csv
import gzip
import hashlib
import io
import itertools
import json
import math
import os
import random
import re
import socket
import statistics
import string
import sys
import threading
import time
import types
import urllib.error
import urllib.parse
import zipfile
import zlib

REAL_SLEEP = time.sleep  # captured before fixtures stub it out

import pytest
from conftest import CATALOGUE, DROP_TABLES, aleca_body, aleca_record, mk_item, world_fissure, world_state

import reliquary_cards as cards
import reliquary_core as core
import reliquary_rewards as rewards
import reliquary_rolls as rolls
import reliquary_world as world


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
    # d, Dec 24: "the default sort on relics should be rarity. gold at top, commons at bottom"; the best one is still the dearest
    assert [p["rarity"] for p in a1["parts"]] == sorted((p["rarity"] for p in a1["parts"]), key=core.RARITIES.index)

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


def test_settings_in_use_for_a_moment(data_dir, in_use):
    # seen once on GitHub's Windows: another thread was just replacing the file, and the name came back empty
    core.save_settings(aleca_token="made-up", wfm_user="tenno.")
    in_use(core.SETTINGS_FILE, 3)
    assert core.load_settings()["wfm_user"] == "tenno."
    in_use(core.SETTINGS_FILE, 3)
    core.save_settings(wfm_device="x")
    assert core.load_settings() == {"aleca_token": "made-up", "wfm_user": "tenno.", "wfm_device": "x"}


def test_replacing_a_file_in_use(data_dir, monkeypatch):
    core.save_settings(wfm_user="tenno.")
    real, tries = os.replace, []

    def replace(a, b):
        tries.append(b)
        if len(tries) < 4:
            raise PermissionError(13, "Permission denied")
        real(a, b)
    monkeypatch.setattr(core.os, "replace", replace)
    core.save_settings(wfm_device="x")
    assert len(tries) == 4 and core.load_settings() == {"wfm_user": "tenno.", "wfm_device": "x"}


def test_a_file_that_cant_be_read_isnt_saved_over(data_dir, in_use, monkeypatch):
    clock = itertools.count(0, 0.3)                                  # (nobody waits for real here)
    monkeypatch.setattr(core.time, "perf_counter", lambda: next(clock))
    trade = {"ts": 5, "user": "x"}
    core.save_settings(aleca_token="made-up")
    core.record_relic_update({"Axi A1": 4}, now=100)
    core.note_kuva(700, 100)
    core.save_log_trades([trade])
    saves = {core.SETTINGS_FILE: lambda: core.save_settings(wfm_device="x"), core.HISTORY_FILE: lambda: core.record_relic_update({"Axi A1": 5}, now=200),
             core.KUVA_FILE: lambda: core.note_kuva(900, 200), core.LOG_TRADES_FILE: lambda: core.save_log_trades([{**trade, "ts": 9}])}
    for path, save in saves.items():
        with open(path, "rb") as f:
            before = f.read()
        in_use(path)
        with pytest.raises(PermissionError):
            save()
        with open(path, "rb") as f:
            assert f.read() == before
        in_use(path, 0)
        save()                                                       # and once it's free again, it's saved
        with open(path, "rb") as f:
            assert f.read() != before
    in_use(core.SETTINGS_FILE)
    assert core.load_settings() == {}                                # only looking: goes on without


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
                          {"name": "Reliquary.exe", "browser_download_url": "x", "size": 12,
                           "digest": "sha256:ABC123"}]}
    monkeypatch.setattr(core, "http_json", lambda *a, **k: release)
    assert core.check_for_update() == {"version": "1.4.0", "url": "u", "notes": "- **New:** things",
                                       "exe_url": "x", "exe_size": 12, "exe_sha256": "abc123"}

    def boom(*a, **k):
        raise OSError("offline")
    monkeypatch.setattr(core, "http_json", boom)
    assert core.check_for_update() is False                               # couldn't ask: not the same as nothing new
    monkeypatch.setattr(core, "http_json", lambda *a, **k: None)
    assert core.check_for_update() is False


def test_a_refused_certificate_is_checked_again_never_skipped(monkeypatch):
    """d's PC, Dec 2026: Windows remembered an old USERTrust ECC certificate, and GitHub was refused every other start."""
    import ssl
    refused = ssl.SSLCertVerificationError(1, "unable to get issuer certificate")
    refused.verify_message = "unable to get issuer certificate"
    tries, bad = [], [1]

    def urlopen(req, timeout=None, context=None):
        tries.append(context)
        if len(tries) <= bad[0]:
            raise urllib.error.URLError(refused)
        return io.BytesIO(b'{"a": 1}')
    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(core.time, "sleep", lambda s: None)
    monkeypatch.setattr(ssl, "enum_certificates", lambda store: [(b"junk", "x509_asn", True)] if store == "ROOT" else 1 / 0,
                        raising=False)
    assert core.http_json("https://api.github.com/x") == {"a": 1} and core.http_bytes("https://x.test") == b'{"a": 1}'
    again = tries[1]
    assert tries[0] is None and again.verify_mode == ssl.CERT_REQUIRED and again.check_hostname
    tries.clear()
    bad[0] = 99                                                           # really wrong: refused, both times
    with pytest.raises(urllib.error.URLError):
        core.http_bytes("https://x.test")
    assert len(tries) == 2
    tries.clear()
    monkeypatch.setattr(core.urllib.request, "urlopen", lambda *a, **k: tries.append(k) or (_ for _ in ()).throw(
        urllib.error.URLError("offline")))
    with pytest.raises(urllib.error.URLError):
        core.http_bytes("https://x.test")
    assert len(tries) == 1                                                # anything else isn't tried again here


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
    ("requiem i", ["Requiem I"]),             # no code like C6 in it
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
    assert core.stat_summary(plat) == {"now": 4200, "start": 2400, "gained": 2600 + 200,
                                                  "used": 1000, "net": 1800}
    assert len(core.stat_series(st["points"], "vitus")) == 3          # early None skipped
    assert sum(n for _t, n in core.stat_counts(st["points"], "trades")) == 33
    later = core.stat_series(st["points"], "plat", since=st["points"][2]["ts"])
    assert [v for _t, v in later] == [4000, 4200]
    assert core.stat_summary([]) is None


def test_stat_counts_dont_add_up_the_snapshots_of_a_day():
    day = 20_000 * core.STAT_DAY
    pts = [{"ts": day + h * 3600, "relicOpened": n} for h, n in ((1, 0), (5, 3), (9, 3), (20, 8), (26, 2), (30, 5))]
    assert core.stat_counts(pts, "relicOpened") == [(day + 5 * 3600, 3), (day + 20 * 3600, 5), (day + 26 * 3600, 2),
                                                    (day + 30 * 3600, 3)]                 # 8 one day, 5 the next: not 21
    v = core.stat_view(pts, "relicOpened", "count", 7, now=day + 31 * 3600)
    assert (v["gained"], v["today"], v["best"], v["per_day"]) == (13, 5, (day, 8), 6.5)
    assert len(v["bars"]) == 7 and [b[2] for b in v["bars"]][-2:] == [8, 5] and v["before"] is None


def test_stat_view_of_something_you_have():
    day = 20_000 * core.STAT_DAY
    now = day + 10 * 3600
    pts = [{"ts": day + d * core.STAT_DAY + 3600, "plat": v} for d, v in ((-20, 500), (-8, 900), (-7, 1000), (-3, 700), (0, 1100))]
    v = core.stat_view(pts, "plat", "balance", 7, now)
    assert v["series"][0] == (day - 6 * core.STAT_DAY, 1000)                              # what you had when it started
    assert (v["gained"], v["used"], v["net"], v["now"], v["today"]) == (400, 300, 100, 1100, 400)
    assert v["before"] == 500 and v["best"] == (day, 400)
    assert sum(b[2] for b in v["bars"]) == 400 and v["bars"][3][3] == 300 and v["bars"][-1][:2] == (day, day + core.STAT_DAY)
    # too long ago to know what you had at the start: that change isn't counted
    late = core.stat_view([pts[0], *pts[3:]], "plat", "balance", 7, now)
    assert late["series"][0][1] == 700 and late["net"] == 400
    whole = core.stat_view(pts, "plat", "balance", None, now)
    assert whole["net"] == 600 and whole["before"] is None and whole["step"] == core.STAT_DAY
    assert core.stat_view(pts, "plat", "balance", 1, now)["step"] == 3600
    assert core.stat_view(pts, "aya", "balance", 7, now) is None
    long = core.stat_view([{"ts": day - 400 * core.STAT_DAY, "plat": 1}, pts[-1]], "plat", "balance", None, now)
    assert long["step"] == 7 * core.STAT_DAY and long["bars"][-1][2] == 1099


def test_fetch_aleca_stats_saves_and_reports_bad_token(data_dir, web, monkeypatch):
    st = core.fetch_aleca_stats("tok/1")
    assert web.calls[-1] == core.ALECA_STATS_URL.replace("{token}", "tok%2F1")
    assert core.load_stats()["points"] == st["points"] and st["fetched"]

    def deny(url, timeout=30, packed=False):
        raise urllib.error.HTTPError(url, 401, "no", None, None)
    monkeypatch.setattr(core, "http_bytes", deny)
    with pytest.raises(RuntimeError, match="public link"):
        core.fetch_aleca_stats("x")


def _trade(ts, plat, gave=(), got=(), ranks=None):
    """Sold gave for plat; a negative plat: bought got."""
    paid = [(core.PLAT_PATH, abs(plat))]
    return {"ts": ts, "user": None, "plat_in": max(plat, 0), "plat_out": max(-plat, 0), "gave": list(gave) + (paid if plat < 0 else []),
            "got": list(got) + (paid if plat > 0 else []), "gave_ranks": ranks, "got_ranks": None}


def test_trades_left_today():
    day = 20_000 * core.STAT_DAY
    now = day + 3600
    stats = lambda *per_day, **k: {"points": [{"ts": day - (len(per_day) - 1 - i) * core.STAT_DAY + 60, "trades": n}
                                              for i, n in enumerate(per_day)], **k}
    assert core.trades_left(stats(3, 5, mr=20), now) == {"used": 5, "limit": 20, "left": 15, "resets": day + core.STAT_DAY}
    assert core.trades_left(stats(32, 5, mr=30), now)["left"] == 27                       # a founder: 2 more than the rank
    assert core.trades_left(stats(3, 5), now)["limit"] is None                            # no rank known
    assert core.trades_left(stats(12, 4, 12, 12, 12), now)["left"] == 0                   # ...but always stopping at 12 says it
    assert core.trades_left(stats(3, 5, mr=20), now + core.STAT_DAY)["left"] == 20        # after the reset
    from conftest import STATS_REPLY
    assert core.parse_stats(STATS_REPLY)["mr"] == 20 and core.parse_stats({})["mr"] is None


def test_plat_by_kind():
    from conftest import mk_item
    ref = "/Lotus/Types/Recipes/WarframeRecipes/"
    items = [mk_item("ash_prime_set", "Ash Prime Set", ["prime", "set"], setRoot=True),
             mk_item("ash_prime_chassis", "Ash Prime Chassis", ["prime", "blueprint"], gameRef=ref + "Chassis"),
             mk_item("ash_prime_systems", "Ash Prime Systems", ["prime", "blueprint"], gameRef=ref + "Systems"),
             mk_item("flow", "Primed Flow", ["mod"], gameRef="/Lotus/Upgrades/Mods/Flow", maxRank=10),
             mk_item("axi_a1_relic", "Axi A1 Relic", ["relic"], gameRef="/Lotus/Types/Game/Projections/A")]

    class Prices:
        def at(self, it, ts, rank=0):
            return {"flow": 30, "ash_prime_chassis": 10}.get(it["slug"]), False
    rater = core.TradeRater(items, Prices())
    chassis, systems, flow = (ref + "Chassis", 1), (ref + "Systems", 1), ("/Lotus/Upgrades/Mods/Flow", 1)
    trades = [_trade(1, 100, [chassis, systems]),                                         # both parts: the set
              _trade(2, 40, [chassis, flow]),                                             # shared 10 : 30
              _trade(3, 350, [("/AF_Special/Riven/Strun/Crita-satitis", 1)]),
              _trade(4, 20, [systems, ("/Lotus/Types/Items/FusionTreasures/X", 1)]),      # an Ayatan as a present
              _trade(5, -18, got=[("/Lotus/Types/Game/Projections/A", 6)]),
              _trade(6, 0, [chassis, systems], [("/Lotus/Types/Items/Fish", 1)]),         # given away for a fish: not a sale
              _trade(7, 12, [("/Lotus/Types/Items/FusionTreasures/X", 3)])]
    sold = core.plat_by_kind(trades, rater)
    assert [(k["kind"], k["plat"]) for k in sold] == [("Rivens", 350), ("Sets", 100), ("Prime parts", 30), ("Mods", 30), ("Ayatans", 12)]
    assert sold[0]["top"] == ("Strun", 350) and sold[2]["trades"] == 2
    assert [(k["kind"], k["plat"]) for k in core.plat_by_kind(trades, rater, buying=True)] == [("Relics", 18)]


def test_an_ayatan_with_something_else_is_a_present():
    from conftest import mk_item
    flow, ayatan = "/Lotus/Upgrades/Mods/Flow", "/Lotus/Types/Items/FusionTreasures/X"
    items = [mk_item("flow", "Primed Flow", ["mod"], gameRef=flow, maxRank=10),
             mk_item("anasa", "Ayatan Anasa Sculpture", ["ayatan_sculpture"], gameRef=ayatan)]

    class Prices:
        def at(self, it, ts, rank=0):
            return {"flow": 100 if rank else 40, "anasa": 5}[it["slug"]], False
    rate = core.TradeRater(items, Prices()).rate
    d = rate([_trade(1, 100, [(ayatan, 4), (flow, 1)], ranks=[None, 10])])
    assert (d["steady"], d["level"], d["presents"], [x[0]["slug"] for x in d["things"]]) == (100, "OK", True, ["flow"])
    d = rate([_trade(1, 30, [(ayatan, 6)])])                                              # sold on their own
    assert (d["steady"], d["presents"]) == (30, False)
    d = rate([_trade(1, 100, [(flow, 1)], ranks=[10]), _trade(60, 30, [(ayatan, 6)])])    # both sold, to the same person
    assert (d["price"], d["steady"], d["presents"]) == (130, 130, False)
    d = rate([_trade(1, -100, got=[(flow, 1), (ayatan, 4)])])                             # you got them: they count
    assert d["steady"] in (60, 120) and not d["presents"]


def test_best_sellers():
    from conftest import mk_item
    ref, relic, ayatan = "/Lotus/Types/Recipes/", "/Lotus/Types/Game/Projections/A", ("/Lotus/Types/Items/FusionTreasures/X", 2)
    items = [mk_item("ash_prime_set", "Ash Prime Set", ["prime", "set"], setRoot=True),
             mk_item("ash_prime_chassis", "Ash Prime Chassis", ["prime", "blueprint"], gameRef=ref + "Chassis"),
             mk_item("ash_prime_systems", "Ash Prime Systems", ["prime", "blueprint"], gameRef=ref + "Systems"),
             mk_item("flow", "Primed Flow", ["mod"], gameRef="/Lotus/Upgrades/Mods/Flow", maxRank=10),
             mk_item("axi_a1_relic", "Axi A1 Relic", ["relic"], gameRef=relic)]

    class Prices:
        def at(self, it, ts, rank=0):
            return {"flow": 100 if rank else 25, "ash_prime_set": 80, "ash_prime_chassis": 20}.get(it["slug"]), False
    rater, day = core.TradeRater(items, Prices()), 86400
    chassis, systems, flow = (ref + "Chassis", 1), (ref + "Systems", 1), ("/Lotus/Upgrades/Mods/Flow", 1)
    trades = [_trade(0, 100, [chassis, systems, ayatan]), _trade(4 * day, 80, [chassis, systems]),
              _trade(5 * day, 30, [flow], ranks=[0]), _trade(6 * day, 110, [flow, ayatan], ranks=[10, None]),
              _trade(7 * day, 20, [chassis]), _trade(8 * day, 300, [("/AF_Special/Riven/Strun/Crita-satitis", 1)]),
              _trade(8 * day, 24, [(relic, 6)]), _trade(8 * day, 26, [flow], ranks=[0]),
              _trade(9 * day, 0, [chassis, systems], [("/Lotus/Fish", 1)])]             # given away: not a sale
    rows = core.best_sellers(trades, rater, now=10 * day)
    assert [(r["name"], r["rank"], r["sold"], r["sales"], r["price"]) for r in rows] == [
        ("Strun", None, 1, 1, 300), ("Primed Flow", 10, 1, 1, 110), ("Ash Prime Set", 0, 2, 2, 90), ("Primed Flow", 0, 2, 2, 28),
        ("Axi A1 Relic", None, 6, 1, 24) if rows[4]["rank"] is None else ("Axi A1 Relic", 0, 6, 1, 24),
        ("Ash Prime Chassis", 0, 1, 1, 20)]                                              # no Ayatans, no second Ash
    by = {(r["name"], r["rank"]): r for r in rows}
    ash = by["Ash Prime Set", 0]
    assert (ash["vs"], ash["every"], ash["last"]) == (12, 5, 4 * day) and rows[0]["every"] is None and rows[0]["vs"] is None
    assert rows[4]["each"] == 4 and by["Primed Flow", 10]["vs"] == 10
    assert [r["name"] for r in core.best_sellers(trades, rater, 7.5 * day, 10 * day)] == ["Strun", "Primed Flow", "Axi A1 Relic"]
    assert core.best_sellers([], rater) == []

    # what you have of it
    have = lambda items_, **k: {(r["name"], r["rank"]): (r["have"], r["say"]) for r in
                                core.best_sellers_you_have(core.best_sellers(trades, rater, now=10 * day), items_, **k)}
    parts = [{"slug": "ash_prime_chassis", "need": 1, "have": 3}, {"slug": "ash_prime_systems", "need": 1, "have": 1}]
    mine = {"ash_prime_set": {"complete": 1, "parts": parts}, "ash_prime_chassis": {"have": 3},
            "flow": {"have": 5, "ranks": {0: 5}, "in_use": {0: 1}, "equipped": 1}}
    got = have(mine, relics={"Axi A1": 12}, rivens=[{"weapon": "Strun", "price": None, "link": "[Strun Crita-satitis]"}], typical=60)
    assert got == {("Strun", None): (1, "List it"), ("Primed Flow", 10): (0, "You have it at r0"),
                   ("Ash Prime Set", 0): (1, core.SELL_FIRST), ("Primed Flow", 0): (4, "List 3 at once"),
                   ("Axi A1 Relic", rows[4]["rank"]): (12, "List 6 at once"), ("Ash Prime Chassis", 0): (3, "Worth more as a set")}
    parts[1]["have"], mine["ash_prime_set"]["complete"] = 0, 0
    got = have(mine, relics={}, listed={"flow"}, typical=60)
    assert got["Ash Prime Set", 0] == (0, "You need 1 more part") and got["Primed Flow", 0] == (4, "Listed already")
    assert got["Ash Prime Chassis", 0] == (3, "List with other parts") and got["Strun", None] == (0, "You're out of these")
    assert set(have(None).values()) == {(None, "")}                                       # AlecaFrame's inventory isn't read


def test_a_best_seller_goes_into_the_trade_chat_message():
    row = {"path": "", "kind": "Mods", "item": {"slug": "flow", "i18n": {"en": {"name": "Primed Flow"}}}, "name": "Primed Flow",
           "rank": 10, "each": 109.5}
    assert core.sell_line(row) == "[Primed Flow] r10 110p" and core.sell_line(row, 95.2) == "[Primed Flow] r10 95p"
    riven = {"path": core.AF_RIVEN + "Strun/x", "name": "Strun", "rivens": [{"link": "[Strun Crita]", "price": 300}]}
    assert core.sell_line(riven) == "[Strun Crita] 300p" and core.sell_line({**riven, "rivens": []}) == ""
    add = core.add_to_wts
    assert add("", "[Ash Prime] 80p") == "WTS [Ash Prime] 80p"
    assert add("WTS [Ash Prime] 80p\nhi\n", "[Primed Flow] r10 95p") == "WTS [Ash Prime] 80p [Primed Flow] r10 95p\nhi"
    assert add("WTB [Ash Prime] 60p", "[Ash Prime] 80p") == "WTB [Ash Prime] 60p\nWTS [Ash Prime] 80p"    # buying isn't selling
    assert add("WTS [Ash Prime] 75p", "[Ash Prime] 80p") is None
    assert add("WTS [Primed Flow] 25p", "[Primed Flow] r10 95p").endswith("[Primed Flow] 25p [Primed Flow] r10 95p")
    full = "WTS " + " ".join(f"[Some Long Item Name {i}] 10p" for i in range(5))
    assert add(full, "[Ash Prime] 80p") == full + "\nWTS [Ash Prime] 80p"
    five = "WTS " + " ".join(f"[S{i}] 9p" for i in range(5))
    assert add(five, "[Strun Crita] 300p", 5) == five + "\nWTS [Strun Crita] 300p"


def test_a_week_and_the_one_before():
    monday = core.week_start(core.parse_ts("2026-12-23T08:00:00Z"))
    assert monday == core.parse_ts("2026-12-21T00:00:00Z") == core.week_start(monday) and core.week_start(monday - 1) == monday - 7 * 86400
    now = monday + 2 * 86400 + 3600                                                       # Wednesday
    at = lambda d, h=1: monday + d * 86400 + h * 60
    stats = {"points": [{"ts": at(d), "plat": p, "trades": n} for d, p, n in
                        ((-9, 100, 0), (-7, 150, 2), (-5, 200, 1), (-2, 900, 9), (0, 950, 4), (2, 1000, 3))],
             "trades": [_trade(at(-8), 5), _trade(at(-7), 50), _trade(at(-3), 700), _trade(at(0), 60), _trade(at(2), -10)]}
    w = core.stat_week(stats, monday, now)
    assert w["stats"]["plat"] == (100, 100) and w["stats"]["trades"] == (7, 3)            # last week up to Wednesday, not all of it
    assert w["sold"] == (60, 50) and w["bought"] == (10, 0) and w["count"] == (2, 1)
    assert [d[1:] for d in w["days"]] == [(60, 0), (0, 0), (0, 10)] + [(0, 0)] * 4
    assert w["stats"]["aya"] == (None, None)
    assert core.stat_week(stats, monday - 7 * 86400, now)["sold"] == (750, None)          # before that, there's no history


def test_profit_per_week_and_month():
    now = core.parse_ts("2026-12-23T01:00:00Z")                                           # a Wednesday
    at = lambda text: core.parse_ts(f"2026-{text}T12:00:00Z")
    trades = [_trade(at("10-30"), 40), _trade(at("11-30"), -100), _trade(at("12-01"), 300), _trade(at("12-20"), -500), _trade(at("12-21"), 90), _trade(at("12-22"), -20),
              _trade(now - 60, 5)]
    got = core.profit_times(trades, now)
    assert {who: (got[who]["earned"], got[who]["spent"], got[who]["net"]) for who in ("today", "week", "month", "before", "all")} == {
        "today": (5, 0, 5), "week": (95, 20, 75), "month": (395, 520, -125), "before": (0, 100, -100), "all": (435, 620, -185)}
    assert got["week"]["bars"] == [90, -20, 5, None, None, None, None]                    # (the days that aren't here yet)
    assert got["month"]["bars"] == [300, 0, -410, -15, None] and got["today"]["bars"] == []
    assert got["year"]["net"] == -185 and got["year"]["bars"] == [0] * 9 + [40, -100, -125]
    new_year = core.profit_times(trades, core.parse_ts("2027-02-03T00:00:00Z"))           # a new year starts at 0, and this February has 4 weeks
    assert new_year["year"]["count"] == 0 and new_year["all"]["net"] == -185 and new_year["year"]["bars"] == [0, 0] + [None] * 10
    assert new_year["month"]["bars"] == [0, None, None, None]
    weeks = core.profit_weeks(trades, now)
    assert [s["net"] for _start, s in weeks] == [40, 0, 0, 0, 0, 200, 0, -500, 75] and weeks[-1][0] == core.week_start(now)
    assert len(core.profit_weeks(trades, now, most=3)) == 3
    assert core.month_start(core.parse_ts("2027-01-05T00:00:00Z"), 1) == core.parse_ts("2026-12-01T00:00:00Z")
    nothing = core.profit_times([], now)
    assert nothing["all"]["count"] == 0 and nothing["week"]["net"] == 0 and core.profit_weeks([], now) == []


def test_what_you_bought_and_then_sold():
    from conftest import mk_item
    ref, relic, dust = "/Lotus/Types/Recipes/", "/Lotus/Types/Game/Projections/A", "/Lotus/Upgrades/CosmeticEnhancers/Dust"
    parts = ["chassis", "systems", "neuroptics", "blueprint"]
    items = [mk_item("ash_prime_set", "Ash Prime Set", ["prime", "set"], setRoot=True),
             *[mk_item(f"ash_prime_{x}", f"Ash Prime {x.capitalize()}", ["prime", "blueprint"], gameRef=ref + x) for x in parts],
             mk_item("dust", "Arcane Dust", ["arcane_enhancement"], gameRef=dust, maxRank=5),
             mk_item("axi_a1_relic", "Axi A1 Relic", ["relic"], gameRef=relic)]

    class Prices:
        def at(self, it, ts, rank=0):
            return {"ash_prime_chassis": 10, "ash_prime_systems": 30, "dust": 200 if rank else 10}.get(it["slug"]), False
    rater, riven = core.TradeRater(items, Prices()), core.AF_RIVEN + "Strun/"
    whole = [(ref + x, 1) for x in parts]
    trades = [_trade(1, -40, got=[(ref + "chassis", 1), (ref + "systems", 1)]), _trade(2, -50, got=[(riven + "Crita-satitis", 1)]), _trade(3, -18, got=[(relic, 6)]),
              _trade(4, 100, whole),                                                      # two of the four parts were bought
              _trade(5, 400, [(riven + "Visi-critatis", 1)]),                             # rolled since
              _trade(6, 300, [(riven + "Visi-critatis", 1)]),                             # another one, not bought
              _trade(7, -5, got=[(ref + "chassis", 1)]), _trade(8, 90, whole),            # one of four: too little
              _trade(9, -150, got=[(dust, 15)]), _trade(10, 200, [(dust, 1)], ranks=[5]),
              _trade(11, -60, got=[(ref + "systems", 1)]), _trade(12, 25, [(ref + "systems", 1)])]
    trades[8]["got_ranks"] = [0, None]
    got = core.resold(trades, rater)
    assert [(r["name"], round(r["plat"]), round(r["paid"]), r["had"], r["of"], r["bought"], r["ts"]) for r in got] == [
        ("Ash Prime Set", 100, 40, 2, 4, 1, 4), ("Strun", 400, 50, 1, 1, 2, 5), ("Arcane Dust", 200, 150, 15, 21, 9, 10), ("Ash Prime Systems", 25, 60, 1, 1, 11, 12)]
    # relics and what's in them are one kind
    kinds = {k["kind"]: (k["earned"], k["spent"], k["net"]) for k in core.profit_kinds(trades, rater)}
    assert kinds == {core.PRIME_STUFF: (215, 123, 92), "Rivens": (700, 50, 650), "Arcanes": (200, 150, 50)}
    assert list(kinds)[0] == "Rivens" and core.resold([], rater) == [] == core.profit_kinds([], rater)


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
    assert [r["name"] for r in rows(v="Not vaulted")] == ["Lith G1 Relic"]


def test_chat_sets_and_parts():
    cat, index, contents, cache = _chat_setup()
    assert [p["slug"] for p in core.set_parts(cat)["ash_prime_set"]] == ["ash_prime_systems_blueprint"]
    # every vaulted Warframe set, price or not
    sets = core.chat_rows(core.chat_candidates("Prime sets", cat, index, contents, "Warframes", "Vaulted"),
                          cache, "sell", 0)
    assert [(r["link"], r["vaulted"], r["price"]) for r in sets] == [("[Ash Prime]", True, None)]
    assert core.chat_rows(core.chat_candidates("Prime sets", cat, index, contents), cache, "sell", 10) == []
    parts = core.chat_rows(core.chat_candidates("Prime parts", cat, index, contents, "Weapons"), cache, "sell", 10)
    assert [r["link"] for r in parts] == ["[Akstiletto Prime Barrel]"]


def test_what_varzia_sells_now_counts_as_vaulted_in_trade_chat(monkeypatch):
    # d, Dec 26: "Varzia's stuff should show as vaulted still, but also show that it's in varzia"
    from conftest import DROP_TABLES
    cat, index, contents, cache = _chat_setup()
    ref = next(i["gameRef"] for i in cat if i["slug"] == "axi_a1_relic")
    monkeypatch.setattr(core, "_resurgence", {"refs": [ref], "until": time.time() + 14 * core.DAY})
    index = core.build_relic_index(DROP_TABLES["relics"], cat)
    names = lambda kind, v: {r["name"]: r["vaulted"] for r in core.chat_candidates(kind, cat, index, contents, vaulted=v)}
    kinds = ("Relics with a part worth", "Prime parts", "Prime sets")
    assert [names(k, "Vaulted") for k in kinds] == [
        {"Axi A1 Relic": core.RESURGENCE}, {"Ash Prime Systems Blueprint": core.RESURGENCE}, {"Ash Prime Set": core.RESURGENCE}]
    assert not [n for k in kinds for n in names(k, "Not vaulted") if n.startswith(("Ash", "Axi"))]
    for k in kinds[:2]:                                                      # nothing is under neither of them, or both
        both = names(k, "Vaulted"), names(k, "Not vaulted")
        assert {**both[0], **both[1]} == {n: v for n, v in names(k, "Vaulted or not").items() if v is not None} and not both[0].keys() & both[1].keys()
    assert core.all_vaulted([None, True]) is True and core.all_vaulted([core.RESURGENCE, True, False]) is False and core.all_vaulted([None]) is None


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


def test_seller_counts_come_from_one_file(web, data_dir, monkeypatch):
    now, asked, there = core.DAY * 20000 + 5 * 3600, [], {}          # 05:00 UTC: the job is done
    made = core.DAY * 20000 + 3 * 3600

    def http_bytes(url, timeout=30, packed=False):
        asked.append(url)
        if not there:
            raise urllib.error.HTTPError(url, 404, "nope", {}, None)
        return json.dumps(there).encode()
    monkeypatch.setattr(core, "http_bytes", http_bytes)
    monkeypatch.setattr(core.time, "time", lambda: now)
    assert not core.sellers_ready("pc") and not asked                # (tests have no address)
    monkeypatch.setattr(core, "SELLERS_URL", "https://example.com/seller-counts.json")
    assert not core.sellers_ready("xbox") and not asked
    assert not core.sellers_ready("pc") and not core.sellers_ready("pc") and len(asked) == 1      # not there: once per half hour
    core._sellers_failed["ts"] = 0
    there.update(made=made, sellers={"axi_a1_relic": "lots"})
    assert not core.sellers_ready("pc") and core.load_popularity("pc") == {}                      # not what it should be

    core._write_json(core.POPULARITY_FILE, {"pc": {"axi_a1_relic": {"ts": made - core.DAY, "sellers": 1, "online": 1, "trades": 7, "ts_trades": now},
                                                   "lith_g1_relic": {"ts": now, "sellers": 3}}, "xbox": {"a": {"sellers": 2}}})
    core._sellers_failed["ts"] = 0
    there.update(sellers={"axi_a1_relic": 12, "lith_g1_relic": 20, "ash_prime_set": 0}, ranked={"fury": [5]})
    assert not core.sellers_ready("pc") and core.load_popularity("pc")["axi_a1_relic"]["sellers"] == 1
    core._sellers_failed["ts"] = 0
    there.update(ranked={"fury": [50, 7]})                           # (a mod or arcane: unranked and maxed)
    assert core.sellers_ready("pc") and core.load_popularity("pc")["fury"] == {"ts": made, "ranked": [50, 7], "file": True}
    pop = core.load_popularity("pc")
    assert pop["axi_a1_relic"] == {"ts": made, "sellers": 12, "file": True, "trades": 7, "ts_trades": now}
    assert (pop["lith_g1_relic"]["sellers"], pop["ash_prime_set"]["sellers"]) == (3, 0)           # counted here after it: stays
    assert core.load_popularity("xbox") == {"a": {"sellers": 2}}
    n = len(asked)
    assert not core.sellers_due("pc") and not core.sellers_ready("pc") and len(asked) == n        # today's is here
    assert core.sellers_due("pc", now + core.DAY)
    old = lambda days: core.popularity_stale(pop["axi_a1_relic"], made + days * core.DAY)
    assert not old(3) and old(5)                                     # the job is late: good enough for some days

    got = core.fetch_popularity(["lith_g1_relic", "axi_c1_relic"], "pc", trades=True, live=False)
    assert "axi_c1_relic" not in got and not web.price_calls()       # nothing one by one


def sellers_job():
    sys.path.insert(0, os.path.join(os.path.dirname(core.__file__), "tools"))
    try:
        import seller_counts as job
    finally:
        sys.path.pop(0)
    return job


def test_the_job_counts_sellers(web, data_dir, monkeypatch, tmp_path):
    job = sellers_job()
    monkeypatch.setattr(core, "setup_logging", lambda: None)
    path = tmp_path / "seller-counts.json"
    assert job.main([str(path)]) == 1 and not path.exists()          # far too few: no file
    monkeypatch.setattr(job, "LEAST", 1)
    get, catalogue = core.get, [*core.fetch_catalogue("pc"), mk_item("fury", "Fury", ["mod"], id="id-fury", maxRank=5)]
    order = lambda rank, **k: {"type": "sell", "visible": True, "rank": rank, "platinum": 5, **k}
    fury = [order(0), order(0), order(3), order(5), order(0, type="buy"), order(5, visible=False)]
    monkeypatch.setattr(core, "fetch_catalogue", lambda platform: catalogue)
    monkeypatch.setattr(core, "get", lambda p, platform: {"data": fury} if p == "/orders/item/fury" else {"data": []} if p.startswith("/orders/item/") and not p.endswith("_relic") else get(p, platform))
    assert job.main([str(path)]) == 0
    made = json.loads(path.read_text(encoding="utf-8"))
    assert made["sellers"]["axi_a1_relic"] == 4 and made["sellers"]["lith_g1_relic"] == 25 and made["sellers"]["ash_prime_set"] == 0
    assert "primed_continuity" not in made["sellers"] and made["ranked"] == {"fury": [2, 1]} and job.main([str(path)]) == 3              # once a day


def test_the_job_only_counts_mods_and_arcanes_that_sell(monkeypatch, tmp_path):
    job = sellers_job()
    catalogue, *_ = deals_market(monkeypatch, tmp_path)
    catalogue.append(mk_item("dust", "Dust", ["mod"], id="id-dust", maxRank=3))
    monkeypatch.setattr(core, "daily_newest", lambda platform: int(time.time() // core.DAY) - 1)
    assert job.ranked(catalogue) == {"fury": 5}
    monkeypatch.setattr(core, "daily_ready", lambda platform: False)  # no prices to go by: all of them
    assert job.ranked(catalogue) == {"fury": 5, "dust": 3}


def test_the_job_keeps_the_counts_of_every_day(monkeypatch, tmp_path):
    job = sellers_job()
    monkeypatch.setattr(core, "setup_logging", lambda: None)
    path, history = tmp_path / "seller-counts.json", tmp_path / "seller-history-2026-12.json.gz"

    def day(n, sellers, ranked):
        path.write_text(json.dumps({"made": n * core.DAY + 9000, "sellers": sellers, "ranked": ranked}), encoding="utf-8")
        return job.main([str(path), "--keep", str(history)])
    kept = lambda: json.loads(gzip.decompress(history.read_bytes()))
    assert day(20000, {"a": 4, "b": 2}, {"m": [3, 1]}) == 0 and day(20000, {"a": 9}, {}) == 3         # once a day
    assert day(20002, {"a": 5, "c": 7}, {"n": [8, 0]}) == 0
    got = kept()
    assert got["days"] == [20000, 20002] and got["sellers"] == {"a": [4, 5], "b": [2, None], "c": [None, 7]}
    assert got["ranked"] == {"m": [[3, 1], None], "n": [None, [8, 0]]}
    history.write_bytes(b"cut off")                                  # one that can't be read isn't replaced by an empty one
    with pytest.raises((OSError, EOFError)):
        day(20003, {"a": 1}, {})
    assert history.read_bytes() == b"cut off"


def test_what_sells_fast_or_slow():
    speed = lambda sold, sellers: (core.sell_speed(sold, sellers) or {"speed": None})["speed"]
    assert speed(6239, 447) == "fast" and speed(113, 586) == "slow" and speed(300, 600) == ""
    assert speed(20, 10) == ""                                       # (few sold: not fast, however few people sell it)
    assert speed(4, None) == speed(0, 3) == "slow"                   # it hardly sells: slow without a count too
    assert speed(300, None) is None and speed(None, 40) is None
    assert core.speed_text(core.sell_speed(6239, 447)) == "6,239 sold in the last week, 447 listings are up"
    assert core.speed_text(core.sell_speed(3, None)) == "3 sold in the last week" and core.speed_text(None) == ""
    now = time.time()
    pop = {"ash_prime_set": {"ts": now, "sellers": 40}, "fury": {"ts": now, "ranked": [90, 7]}, "old": {"ts": now - 5 * core.DAY, "sellers": 3}, "axi_a1_relic": {"ts": now, "sellers": 5}}
    count = lambda slug, of, **k: core.sellers_of(pop, mk_item(slug, slug, k.pop("tags", []), **k), of)
    assert count("ash_prime_set", {}) == 40 and [count("fury", {"rank": r}, maxRank=5) for r in (0, 3, 5)] == [90, None, 7]
    assert count("old", {}) is None and count("axi_a1_relic", {}, tags=["relic"]) is None and count("nope", {}) is None


def test_how_long_a_listing_goes_without_a_sale():
    now, day = 1_800_000_000, core.DAY
    row = {"slug": "fury", "of": {"rank": 5}, "created": now - 40 * day}
    idle = lambda row, last=(), seen=None: core.listing_idle(row, dict(last), seen, now)
    assert idle(row) == 40 * day and idle(row, {("fury", 0): now - day}) == 40 * day                 # (another rank sold)
    assert idle(row, {("fury", 5): now - 3 * day}) == 3 * day and idle(row, (), {"drop": now - 9 * day}) == 9 * day
    assert idle({**row, "created": None}) is None and idle({**row, "hidden": True}) is None
    got = core.parse_listings({"data": [{"id": "o1", "itemId": "id-fury", "type": "sell", "platinum": 5, "rank": 5, "createdAt": "2026-11-20T00:00:00Z", "updatedAt": "2026-12-20T00:00:00Z"}]},
                              [mk_item("fury", "Fury", ["mod"], id="id-fury", maxRank=5)])
    assert got[0]["created"] == core._iso_ts("2026-11-20T00:00:00Z") and got[0]["updated"] > got[0]["created"]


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
    with pytest.raises(RuntimeError, match="Check the name"):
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
    now = time.time() // 86400 * 86400 + 43200          # noon: "a minute ago" is before the daily update just after it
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
        ("[Primed Continuity] r10", 65, "mod", "Mods & arcanes", 8),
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
            {"name": "Galvanized Hell", "link": "[Galvanized Hell] r10", "price": 65, "kind": "mod", "type": "Mods & arcanes"}]
    names = lambda rs: [r["name"].split()[0] for r in rs]
    assert names(core.filter_listings(rows, "Sets only")) == ["Volt", "Akbolto"]
    assert names(core.filter_listings(rows, "Sets only", "Weapons")) == ["Akbolto"]
    assert names(core.filter_listings(rows, "Everything", "Warframes")) == ["Volt", "Mag"]
    assert names(core.filter_listings(rows, "Mods & arcanes", "Weapons")) == ["Galvanized"]   # type doesn't apply
    assert names(core.sort_listings(rows, "Type")) == ["Mag", "Volt", "Akbolto", "Galvanized"]
    assert names(core.sort_listings(rows, "Lowest price first")) == ["Mag", "Galvanized", "Akbolto", "Volt"]
    assert core.listing_link(rows[3]) == "[Galvanized Hell] r10 65p" and core.listing_link(rows[0], False) == "[Volt Prime]"
    assert core.listing_link({"link": "[Galvanized Hell] R10", "price": 65}) == "[Galvanized Hell] r10 65p"      # saved before 2.45


def test_chat_separator():
    assert core.chat_separator("") == " " and core.chat_separator(" | ") == " | " and core.chat_separator(",") == " , "
    assert core.chat_messages(["[A] 5p", "[B] 3p"], "WTS", sep=core.chat_separator("/")) == ["WTS [A] 5p / [B] 3p"]


def test_steady_prices_are_reused_until_the_daily_update():
    day = 1_796_515_200                                       # a UTC midnight
    now = day + 15 * 3600                                     # 15:00 UTC: today's update (03:30) is out
    e = {"steady": 40, "n_steady": 9, "fmt_steady": core.STEADY_FORMAT}
    decide = lambda entry, at=now, reuse=45 * 60: core.decide(entry, "steady", 20, 10, 20, reuse, at)
    assert decide({**e, "ts_steady": day + 4 * 3600}) == "reuse"              # fetched after today's update
    assert decide({**e, "ts_steady": day - 2 * 3600}) == "fetch"              # before it: there's a new day
    assert decide({**e, "ts_steady": day - 2 * 3600, "steady_day": day - 86400}) == "reuse"  # already has yesterday
    assert decide({**e, "ts_steady": day + 4 * 3600}, reuse=0) == "fetch"     # Refresh: always live
    early = day + 3600                                        # 01:00 UTC: today's update isn't out yet
    assert decide({**e, "ts_steady": day - 20 * 3600}, at=early) == "reuse"   # fetched after yesterday's 03:30
    assert decide({**e, "ts_steady": day - 30 * 3600}, at=early) == "fetch"
    assert core.steady_rollover(now) == day + 3.5 * 3600 and core.steady_rollover(early) == day - 20.5 * 3600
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


DROP_PAGE = ("<h3 id=\"missionRewards\">Missions:</h3><table><tr><th colspan=\"2\">Hydron</th></tr>"
             "<tr><td>Meso V21 Relic</td><td>Rare (7.69%)</td></tr><tr><td>Lith G1 Relic</td><td>Rare (7.69%)</td>"
             "</tr><tr><td>Requiem Eterna Relic</td><td>Common</td></tr></table><h3 id=\"relicRewards\">Relics:</h3>"
             "<table><tr><th colspan=\"2\">Meso V20 Relic (Intact)</th></tr><tr><td>Vitrica Prime Handle</td>"
             "<td>Rare (2.00%)</td></tr></table>")


def test_vaulted_comes_from_de_drop_tables(monkeypatch, tmp_path):
    assert core.parse_relic_drops(DROP_PAGE) == {"meso v21", "lith g1", "requiem eterna"}   # not V20's contents
    monkeypatch.setattr(core, "RELIC_DROPS_FILE", str(tmp_path / "drops.json"))
    monkeypatch.setattr(core, "_relic_drops", {"names": None, "tried": 0})
    monkeypatch.setattr(core, "RELIC_DROPS_MIN", 2)
    rel = lambda n, vaulted, ref=None: {"slug": n.lower().replace(" ", "_") + "_relic", "tags": ["relic"],
                                        "i18n": {"en": {"name": n + " Relic"}}, "vaulted": vaulted, "gameRef": ref}
    cat = [rel("Meso V20", True), rel("Lith G1", True), rel("Axi A2", False), rel("Requiem I", False),
           rel("Vanguard C1", False), rel("Neo X1", True, "/Proj/X")]
    # no drop tables yet: the market's flags
    assert core.relic_vaulted_map(cat) == {"meso v20": True, "lith g1": True, "axi a2": False, "requiem i": False,
                                           "vanguard c1": False, "neo x1": True}
    calls = []
    monkeypatch.setattr(core, "http_bytes", lambda url, timeout=30: calls.append(url) or DROP_PAGE.encode())
    monkeypatch.setattr(core, "_resurgence", {"refs": ["/Proj/X"], "until": time.time() + 99})
    assert core.load_relic_drops() == {"meso v21", "lith g1", "requiem eterna"}
    assert calls == [core.DROPTABLES_URL]
    # DE's word for Lith-Axi (Meso V21 isn't on the market yet), the market's for Requiem / Vanguard, Varzia's
    assert core.relic_vaulted_map(cat) == {"meso v20": True, "lith g1": False, "axi a2": True, "requiem i": False,
                                           "vanguard c1": False, "neo x1": core.RESURGENCE, "meso v21": False}
    # a part in a vaulted relic and one the market doesn't list yet: not vaulted
    index = core.build_relic_index([{"tier": "Meso", "relicName": n, "state": "Intact",
                                     "rewards": [{"itemName": "Vitrica Prime Handle", "chance": 2}]}
                                    for n in ("V20", "V21")], cat)
    assert core.part_vaulted(index["vitrica prime handle"]) is False
    # saved for a day; a failed download keeps the saved copy and isn't retried for an hour
    assert core.load_relic_drops() and len(calls) == 1
    monkeypatch.setattr(core, "http_bytes", lambda url, timeout=30: calls.append(url) or b"<html>new layout</html>")
    later = time.time() + core.DAY + 1
    assert core.load_relic_drops(now=later) == {"meso v21", "lith g1", "requiem eterna"} and len(calls) == 2
    assert core.load_relic_drops(now=later + 60) and len(calls) == 2


def test_chat_rows_popular_only_keeps_the_most_traded_and_most_sold_relic_per_part():
    part = lambda slug: {"slug": slug, "name": slug}
    cand = lambda n, *parts: {"name": n, "item": None, "slug": n, "parts": [part(p) for p in parts], "type": "",
                              "link": f"[{n}]", "vaulted": None}
    e = lambda p: {"steady": p, "ts": time.time()}
    cache = {"a": e(50), "b": e(40), "c": e(35), "cheap": e(5)}
    cands = [cand("R1", "a"), cand("R2", "a", "b"), cand("R3", "b"), cand("R4", "a"), cand("R5", "cheap"),
             cand("R6", "c")]
    pc = lambda sellers, trades=None: {"sellers": sellers, "trades": trades}
    rows = lambda pop, cs=cands, mn=8, **kw: [r["name"] for r in core.chat_rows(
        cs, cache, "steady", 30, pop, "Name (A-Z)", min_sellers=mn, **kw)]
    pop = {"R1": pc(30, 100), "R2": pc(10, 500), "R3": pc(12, 20), "R4": pc(20, 50), "R6": pc(3, 900)}
    assert rows(pop) == ["R1", "R2", "R3", "R4", "R6"]
    # a: most trades R2, most sellers R1. b: most trades R2, most sellers R3. c: R6 has 3 sellers -> dropped
    assert rows(pop, popular_only=True) == ["R1", "R2", "R3"]
    assert rows(pop, mn=0, popular_only=True) == ["R1", "R2", "R3", "R6"]
    # the same relic tops both: one link
    assert rows({**pop, "R1": pc(30, 900), "R3": pc(9, 20)}, popular_only=True) == ["R1", "R2"]
    # a tie goes to a relic already kept, then one with more such parts
    tie = {n: pc(30, 100) for n in ("R1", "R2", "R3", "R4")}
    assert rows(tie, popular_only=True) == ["R2", "R6"]                # R6: c has no counts yet
    # no counts yet: nothing is dropped; only some counted: an uncounted relic doesn't make the cut
    assert rows({}, popular_only=True) == ["R1", "R2", "R3", "R4", "R6"]
    assert rows({"R4": pc(9, 1)}, popular_only=True) == ["R2", "R3", "R4", "R6"]


def test_count_trades_and_popularity_staleness():
    assert core.count_trades({"payload": {"statistics_closed": {"90days": [{"volume": 4}, {"volume": None},
                                                                           {"volume": 6}]}}}) == 10
    assert core.count_trades(None) == 0
    now = time.time()
    fresh = {"ts": now, "sellers": 5}
    assert not core.popularity_stale(fresh, now) and core.popularity_stale(fresh, now, trades=True)
    assert not core.popularity_stale({**fresh, "ts_trades": now, "trades": 3}, now, trades=True)


def test_autopost_background_mode():
    text = core.AUTOPOST_AHK
    assert "BACKGROUND   := true" in text and "script version 16" in text
    text = text[text.index("\nAutoTick() {"):]
    # brings Warframe forward to send, then puts your window back; still waits for you to stop typing
    i_idle, i_bring, i_send, i_back = (text.index(x) for x in (
        "A_TimeIdlePhysical < 2000", "WinActivate GAME", "SendNext(ONLY_TRADE)", "WinActivate back"))
    assert i_idle < i_bring < i_send < i_back


def test_autopost_never_types_into_another_window():
    text = core.AUTOPOST_AHK
    assert f"NOW_SEC := {core.WHISPER_NOW_SECS} " in text and "SetTimer SendClicked, 200" in text
    send = text[text.index("\nSendChat(msg, trade := false) {"):text.index("\nToggleAuto() {")]
    for keys in ('SendInput "{End}{BS 200}"', "if PASTE {", 'Send "{Enter}"'):       # looked just before each of them
        assert " ".join(send[:send.index(keys)].split()).endswith("if Lost(saved) return false")
    assert re.search(r'if WinActive\(GAME\)\n +SendEvent "v"', send)


def test_autopost_selects_the_text_box_and_checks_the_text_got_there():
    text = core.AUTOPOST_AHK
    assert 'BOX_FILE := A_ScriptDir "\\reliquary_chat_box.txt"' in text and os.path.basename(core.CHAT_BOX_FILE) == "reliquary_chat_box.txt"
    send = text[text.index("\nSendChat(msg, trade := false) {"):text.index("\nToggleAuto() {")]
    order = [send.index(x) for x in ("ClickBox(x, y)", 'SendInput "{End}{BS 200}"', 'SendEvent "v"', "missed := BoxEmpty()",
                                     "if missed {", 'Send "{Enter}"')]
    assert order == sorted(order)
    click = text[text.index("\nClickBox(x, y) {"):text.index("\nSendChat(msg, trade := false) {")]
    assert click.index("WinActive(GAME) && BoxEmpty()") < click.index("{Click Down}")        # never into the game itself


def test_autopost_only_posts_on_the_trade_tab(data_dir):
    text = open(core.write_autopost_script(), encoding="utf-8-sig").read()
    assert "ONLY_TRADE   := true " in text and "ONLY_TRADE   := false " in open(core.write_autopost_script(only_trade=False), encoding="utf-8-sig").read()
    assert "if !SendNext(ONLY_TRADE)" in text[text.index("\nAutoTick() {"):] and text.count("ONLY_TRADE)") == 2          # automatic posting only...
    assert "\nF9:: SendNext()" in text and "SendNext(trade := false) {" in text and "SendChat(buyer[3])" in text              # ...the key and whispers: any tab
    send = text[text.index("\nSendChat(msg, trade := false) {"):text.index("\nToggleAuto() {")]
    assert send.index('if (trade && tab != "trade")') < send.index('SendInput "{End}{BS 200}"') < send.index('Send "{Enter}"')
    for const in ("CHAT_ASK_FILE", "CHAT_TAB_FILE", "RUN_WHISPER_FILE"):
        assert f'A_ScriptDir "\\{os.path.basename(getattr(core, const))}"' in text


def test_which_tab_is_open_for_the_autopost_script(data_dir):
    assert core.tab_asked() is None
    with open(core.CHAT_ASK_FILE, "w", encoding="utf-8") as f:
        f.write("55-1 0 0 1920")                          # still writing
    assert core.tab_asked() is None
    with open(core.CHAT_ASK_FILE, "w", encoding="utf-8") as f:
        f.write("55-1 0 0 1920 1080\n")
    assert core.tab_asked() == ("55-1", (0, 0, 1920, 1080)) and core.tab_asked() is None
    core.answer_tab("55-1", "trade")
    assert open(core.CHAT_TAB_FILE, encoding="utf-8").read() == "55-1 trade"

    class Reader:
        def __init__(self, tab, y=0, lines=()):
            self.says, self.y, self.lines, self.looks = tab, y, lines, []

        def read_tab(self, *box):
            self.looks.append(box)
            return self.says if box[1] >= self.y else ""

        def read(self, *_box, passes=None):
            return list(self.lines)
    r = Reader("trade")
    assert core.find_tab(r, [5, 600, 500, 300], (0, 0, 1920, 1080)) == "trade" and r.looks == [(5, 600, 500, 300)]       # where you said it is first
    assert core.find_tab(Reader("recruit", 500), None, (0, 0, 1920, 1080)) == "recruit"                    # then all of the game's window
    assert core.find_tab(Reader(""), None, (0, 0, 1920, 1080)) == ""
    assert core.find_tab(Reader("", lines=["SEND MESSAGE TO TRADING"]), [5, 600, 500, 300], (0, 0, 1920, 1080)) == "trade"      # chat of another size


def test_run_whispers_stay_apart_from_the_buyers(data_dir):
    core.save_run_whispers([(7, "/w Ann inv", 0, (7, 0))])
    assert open(core.RUN_WHISPER_FILE, encoding="utf-8").read().startswith("r7\t") and not os.path.exists(core.WHISPER_FILE)
    with open(core.WHISPER_SENT_FILE, "w", encoding="utf-8") as f:
        f.write("r7\n3\n-9\n")
    assert core.read_runs_sent() == {7} and core.read_whispers_sent() == {3} and core.read_whispers_sent(failed=True) == {9}
    core.save_run_whispers(None)
    assert not os.path.exists(core.RUN_WHISPER_FILE) and core.read_runs_sent() == {7}


def test_run_message():
    run = {"relic": "Axi A1", "traces": None, "refinement": "Radiant"}
    assert core.run_message("inv", run) == "inv" and core.run_message("inv {relic} pls", run) == "inv [Axi A1 Relic] rad pls"
    assert core.run_message("H {relic} {squad}", {**run, "refinement": None}, "1/4") == "H [Axi A1 Relic] 1/4"
    assert core.run_message("i can host {relic}") == "i can host"


def test_run_log(data_dir):
    known, now = {"Axi A1", "Lith G1"}, time.time()
    log = core.RunLog()

    def see(who, text, ago):
        log.see(who, core.group_message(text, known), now - ago * 60)
    see("Ann", "H [Axi A1 Relic] rad 1/4", 20)
    see("Ann", "H [Axi A1 Relic] rad 1/4", 20)            # still on screen
    see("Ann", "H [Axi A1 Relic] rad 3/4", 16)            # two joined in 4 minutes
    see("Bob", "lf [Axi A1 Relic] rad", 15)
    see("Cat", "lf/h [Axi A1 Relic] rad", 14)
    see("Dee", "H [Lith G1 Relic] int 1/4", 13)
    see("Dee", "H [Lith G1 Relic] int 1/4", 11)           # nobody joined
    see("Eve", "h any axi rad 2/4", 10)                   # no relic: not counted
    want = [{"relic": "Axi A1", "refs": {"Radiant": 4}, "hosts": 2, "looks": 2, "joined": 2, "wait": 2.0},
            {"relic": "Lith G1", "refs": {"Intact": 1}, "hosts": 1, "looks": 0, "joined": 0, "wait": None}]
    near = lambda rows: [{**r, "wait": r["wait"] and round(r["wait"], 3)} for r in rows]
    assert near(log.recent(24)) == want
    log.save()
    text = open(core.RUN_LOG_FILE, encoding="utf-8").read()
    assert not any(name in text for name in ("Ann", "Bob", "Cat", "Dee", "Eve"))                  # no names in the file
    log = core.RunLog()
    see("Ann", "H [Axi A1 Relic] rad 3/4", 16)            # the app was closed: what's still on screen doesn't count again
    assert near(log.recent(24)) == want
    hour = {"Axi A1|": [9, 0, 1, 8], "Axi A1|Flawless": [1, 1, 0, 0], "Axi A1|Radiant": [2, 0, 1, 2], "Axi A1|Intact": [1, 0, 0, 0]}
    log.hours, kept = {time.strftime("%Y-%m-%dT%H"): hour}, log.hours                             # one row per relic
    row = log.recent(24)[0]
    assert row == {"relic": "Axi A1", "refs": {"Radiant": 2, "Flawless": 2, "Intact": 1, "": 9}, "hosts": 13, "looks": 1, "joined": 2, "wait": 5.0}
    assert list(row["refs"]) == ["Radiant", "Flawless", "Intact", ""]                              # most first, then the higher one; not said: last
    log.hours = kept
    log.hours = {"2020-01-01T10": {"Axi A1|": [1, 0, 0, 0]}, **log.hours}
    log.changed = True
    log.save()
    assert "2020" not in open(core.RUN_LOG_FILE, encoding="utf-8").read()


def test_send_right_away_goes_back_to_the_window_you_clicked():
    text = core.AUTOPOST_AHK
    clicked = text[text.index("\nSendClicked() {"):text.index("\nGoBack() {")]
    assert clicked.index('backTo := from') < clicked.index("WinActivate GAME") < clicked.index("if Whisper(buyer)")
    assert "if !NextClicked()             ; more to send" in clicked                   # only after the last one
    back = text[text.index("\nGoBack() {"):text.index("\nNextClicked() {")]
    assert "WinActive(GAME) && WinExist(back)" in back                               # not if you went somewhere else yourself


def test_chat_links_use_the_game_names():
    link = lambda n: core.chat_link(n, "Prime parts")
    assert link("Vauban Prime Systems Blueprint") == "[Vauban Prime Systems]"       # component blueprints
    assert link("Valkyr Prime Chassis Blueprint") == "[Valkyr Prime Chassis]"
    assert link("Atlas Prime Neuroptics Blueprint") == "[Atlas Prime Neuroptics]"
    assert link("Octavia Prime Blueprint") == "[Octavia Prime] bp"                  # main BPs can't be linked
    assert link("Kronen Prime Blueprint") == "[Kronen Prime] bp"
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
    assert (p["status"], p["text"]) == ("short", "Not enough: 4 relics for 20+ cycles")
    p = plan({"Radiant": 4, "Intact": 6})                       # refining still isn't enough
    assert (p["status"], p["text"]) == ("short", "Not enough: 10 relics for 20+ cycles (4 Radiant + 6 to refine)")
    assert core.plan_run({**run, "refinement": None}, {"Intact": 3})["status"] == "short"
    assert plan({})["status"] == "none"
    assert core.plan_run({**run, "refinement": "Flawless"}, {"Radiant": 9})["status"] == "higher"  # no refining down
    assert core.plan_run({**run, "refinement": None}, {"Intact": 25})["status"] == "ready"         # any refinement
    assert plan({"Radiant": 1})["text"] == "Not enough: 1 relic for 20+ cycles"
    assert core.plan_run({"refinement": None, "cycles": "1", "cycles_n": 1}, {"Intact": 1})["text"] == "Ready: 1 relic"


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
    assert core.plan_run(b, {"Flawless": 1, "Radiant": 1})["text"] == "Ready: 2 Flawless/Radiant"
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


def test_scan_saved_prices_only(data_dir, web):
    scan = lambda **k: core.scan(40, by="sell", catalogue=CATALOGUE, log=lambda m: None, reuse_min=0, **k)
    assert scan(saved=True) == [] and not web.order_calls()    # nothing saved yet, and nothing asked
    first = scan()
    web.calls.clear()
    below = []
    assert [r["slug"] for r in scan(saved=True, below=below)] == [r["slug"] for r in first]   # old ones count too
    assert below and not web.order_calls()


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
    assert "stop you from typing" in core.check_autopost_keys({"next": "q"})   # a bare letter would block typing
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
    # right size, wrong bytes: the release's SHA-256 catches it
    monkeypatch.setattr(core.urllib.request, "urlopen", lambda req, timeout=0: _FakeDownload(new))
    good = hashlib.sha256(new).hexdigest()
    with pytest.raises(ValueError, match="checksum"):
        core.download_update({"exe_url": "https://example.invalid/Reliquary.exe", "exe_size": len(new), "exe_sha256": "0" * 64}, folder=str(tmp_path))
    assert sorted(f.name for f in tmp_path.iterdir()) == ["Reliquary.exe"]
    assert core.download_update({"exe_url": "https://example.invalid/Reliquary.exe", "exe_size": len(new), "exe_sha256": good}, folder=str(tmp_path))


def _lnk(target, icon=None, nr=0):
    """A Windows shortcut file (.lnk), with only what core._shortcut reads."""
    word = lambda n, size=4: n.to_bytes(size, "little", signed=n < 0)
    head = word(76) + bytes(16) + word(1 | 2 | 8 | 0x80 | (0x40 if icon else 0)) + bytes(32) + word(nr) + bytes(16)
    ids = word(4, 2) + b"abcd"
    info = word(28) + word(1) + word(0) + word(28) + word(0) + word(0) + target.encode() + b"\0"
    text = lambda s: word(len(s), 2) + s.encode("utf-16-le")
    return head + ids + word(len(info) + 4) + info + text("..\\x") + (text(icon) if icon else b"")


def test_tool_icon_finds_the_right_file(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "_read_icon", lambda path, size, nr=0: (os.path.basename(path), nr))
    icon = lambda p: core.tool_icon(str(p), 24)
    for f in ("scan.pyw", "line.ahk", "Scanner.ico"):
        (tmp_path / f).write_text("")
    assert icon(tmp_path / "scout.exe") == ("scout.exe", 0)                 # a program has its own
    assert icon(tmp_path / "scan.pyw") == ("Scanner.ico", 0)                # a script: the only one beside it...
    (tmp_path / "LINE.ico").write_text("")
    assert icon(tmp_path / "line.ahk") == ("LINE.ico", 0)                   # ...or the one with its name
    assert icon(tmp_path / "scan.pyw") is None                              # two, and neither is its
    assert icon(tmp_path / "gone" / "x.ahk") is None and icon(tmp_path / "gone.lnk") is None
    short = tmp_path / "s.lnk"
    short.write_bytes(_lnk(str(tmp_path / "line.ahk")))                     # a shortcut: what it starts
    assert icon(short) == ("LINE.ico", 0)
    short.write_bytes(_lnk("C:\\x.exe", icon=str(tmp_path / "set.dll"), nr=-5))    # with an icon of its own
    assert icon(short) == ("set.dll", -5)
    short.write_bytes(b"junk")
    assert icon(short) is None


def test_tool_icon_takes_the_one_the_script_names(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "_read_icon", lambda path, size, nr=0: os.path.basename(path) if os.path.isfile(path) else None)
    icon = lambda p: core.tool_icon(str(p), 24)
    script = lambda name, text, code="utf-8": ((tmp_path / name).write_bytes(text.encode(code)), tmp_path / name)[1]
    (tmp_path / "pics").mkdir()
    for f in ("timer.ico", "tech.ico", "pics/deep.ico"):
        (tmp_path / f).write_text("")
    v2 = 'if FileExist(A_ScriptDir "\\%s.ico")\r\n    TraySetIcon(A_ScriptDir "\\%s.ico")\r\n'
    assert icon(script("ability display.ahk", v2 % ("timer", "timer"))) == "timer.ico"
    assert icon(script("auto.ahk", v2 % ("tech", "tech"), "utf-8-sig")) == "tech.ico"
    assert icon(script("wide.ahk", v2 % ("tech", "tech"), "utf-16")) == "tech.ico"
    assert icon(script("old.ahk", "Menu, Tray, Icon, %A_ScriptDir%/timer.ico")) == "timer.ico"
    assert icon(script("win.pyw", "root.iconbitmap('pics/deep.ico')")) == "deep.ico"
    assert icon(script("none.ahk", '; TraySetIcon "tech.ico"\nTraySetIcon "gone.ico"\nMsgBox "hi"')) is None      # a comment, one that's gone
    short = tmp_path / "s.lnk"
    short.write_bytes(_lnk(str(tmp_path / "auto.ahk"), icon=str(tmp_path / "gone.ico")))    # the shortcut's icon is gone
    assert icon(short) == "tech.ico"


def test_png(tmp_path):
    data = core.png(2, 1, bytes((255, 0, 0, 255, 0, 0, 255, 0)))
    assert data[:8] == b"\x89PNG\r\n\x1a\n" and data[16:26] == b"\0\0\0\2\0\0\0\1\x08\x06"
    assert zlib.decompress(data[41:data.index(b"IEND") - 8]) == b"\0\xff\0\0\xff\0\0\xff\0"


def test_install_update_when_last_old_exe_is_locked(tmp_path, monkeypatch):
    exe, old, new = tmp_path / "Reliquary.exe", tmp_path / "Reliquary.old.exe", tmp_path / "Reliquary.new.exe"
    exe.write_bytes(b"MZ current")
    old.write_bytes(b"MZ older, still running")
    new.write_bytes(b"MZ newest")
    real_remove = os.remove

    def locked(path):
        if os.path.basename(path) == "Reliquary.old.exe":
            raise PermissionError("in use")
        real_remove(path)
    monkeypatch.setattr(core.os, "remove", locked)
    core.install_update(str(new), exe=str(exe), launch=False)            # doesn't fail
    assert exe.read_bytes() == b"MZ newest"
    parked = [f.name for f in tmp_path.iterdir() if f.name.startswith("Reliquary.old") and f.name != "Reliquary.old.exe"]
    assert len(parked) == 1
    monkeypatch.setattr(core.os, "remove", real_remove)
    core.cleanup_old_update(str(exe))                                     # next start: both cleaned up
    assert sorted(f.name for f in tmp_path.iterdir()) == ["Reliquary.exe"]


def test_read_json_falls_back_on_unreadable_files(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_bytes(b"\xff\xfe not utf-8")
    assert core._read_json(str(bad), {"d": 1}) == {"d": 1}
    assert core._read_json(str(tmp_path), {"d": 2}) == {"d": 2}          # a folder: OSError


def test_update_starts_the_new_exe_with_a_clean_environment(monkeypatch):
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", r"C:\\Temp\\_MEI123")
    monkeypatch.setenv("_MEIPASS2", r"C:\\Temp\\_MEI123")
    monkeypatch.setenv("TCL_LIBRARY", r"C:\\Temp\\_MEI123\\tcl")
    monkeypatch.setenv("PATH", "keep-me")
    env = core.fresh_process_env()
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1" and env["PATH"] == "keep-me"
    assert not any(k.startswith(("_PYI", "_MEI")) for k in env) and "TCL_LIBRARY" not in env


def test_parse_runs_part_note_after_pipe_is_not_a_run():
    runs = core.parse_runs(
        "2. :RelicGod:Dex_Metta hosts: @Meso N2 @Meso V8 4b4 Radiant (4+ Cycles) 1/4 | Vauban Neuro\n"
        "17. :RelicGod:Dex_Metta hosts: @Meso O3 2b2 Flawless (4+ Cycles) 3/4 | | Volt Loki \n"
        "Neo H5, Hydroid 4b4r", ["Vauban", "Volt", "Loki", "Hydroid"])
    assert [(r["host"], r["relic"], r["prime"], r["method"], r["slots"]) for r in runs] == [
        ("Dex_Metta", "Meso N2", None, "4b4", "1/4"), ("Dex_Metta", "Meso V8", None, "4b4", "1/4"),
        ("Dex_Metta", "Meso O3", None, "2b2", "3/4"),            # the bot already picked relics for the part
        ("", "Neo H5", None, "4b4", None), ("", None, "Hydroid", "4b4", None)]   # no '|': still a Prime run


def test_parse_runs_traces_farms():
    runs = core.parse_runs("Someone hosts: @Traces Lith 4b4 Intact 1/4 | 8 Daily TennoBaum\n"
                           "@relicbot Traces Axi\nMira hosts: Axi A1 4b4 rad", ["Hydroid"])
    assert [(r["host"], r["relic"], r["traces"], r["method"], r["refinement"], r["slots"]) for r in runs] == [
        ("Someone", None, "Lith", "4b4", "Intact", "1/4"),       # '| 8 Daily TennoBaum' is just their note
        ("", None, "Axi", None, None, None),
        ("Mira", "Axi A1", None, "4b4", "Radiant", None)]
    plan = core.plan_run(runs[0], {"Intact": 12, "Radiant": 2})
    assert (plan["status"], plan["text"]) == ("ready", "Ready: 12 Intact")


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


def test_a_relic_list_from_alecaframes_file_has_every_trade_before_it(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "HISTORY_FILE", str(tmp_path / "h.json"))
    relic_of = {"/R/LithG1": ("Lith G1", "Intact")}.get
    file = lambda n, now: core.record_relic_update({"Lith G1": n}, [("Lith G1", "Intact", n)], "AlecaFrame file", now=now)
    sold = [{"ts": 1100, "gave": [("/R/LithG1", 6)], "got": []}]
    file(10, 1000)
    assert core.add_trades_to_inventory(sold, relic_of, now=1110) and core.current_inventory()[0] == {"Lith G1": 4}
    assert not core.add_trades_to_inventory(sold, relic_of, now=1120)
    file(10, 1200)                                        # sold 6, and got 6 from a mission: the file is right
    assert core.current_inventory()[0] == {"Lith G1": 10}
    sold.append({"ts": 1250, "gave": [("/R/LithG1", 1)], "got": []})
    file(9, 1300)                                         # the file is read before the trade is known: it's in there
    assert not core.add_trades_to_inventory(sold, relic_of, now=1310)
    assert core.current_inventory()[0] == {"Lith G1": 9}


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
        def __init__(self, *a, **k):
            import io
            self.stdin = io.StringIO()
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
            close = area[3] < 60                            # a close read: one name's height
            Reader.calls.append("close" if close else "main")
            return [] if close else main                    # close re-reads find nothing here

    memory = []
    lines, found = core.read_trade(Reader(), (0, 0, 1400, 300), known, memory)
    assert [f["relic"] for f in found] == ["Lith G9", "Neo K6", "Neo K7"]
    assert found[0]["name_box"][2] > found[0]["box"][2]       # the whole name, 'Relic' included
    # next read: K7 lost by every pass - the slot keeps what it was, without a close re-read
    main[:] = [line(0, ("Neo", 940, 420, 30, 14), ("Relic", 974, 420, 40, 14))]
    Reader.calls.clear()
    _, found = core.read_trade(Reader(), (0, 0, 1400, 300), known, memory)
    assert [f["relic"] for f in found] == ["Neo K7"] and Reader.calls == ["main"]
    # a slot never read: a close read of just that name
    memory.clear()
    _, found = core.read_trade(Reader(), (0, 0, 1400, 300), known, memory)
    assert found[0]["relic"] is None and Reader.calls[-1] == "close"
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
            if area[3] >= 60:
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


def test_screen_reader_skips_our_own_labels(monkeypatch):
    import io
    import subprocess

    class Proc:
        def __init__(self, *a, **k):
            self.stdout, self.stdin = io.StringIO('{"ready": true}\n' + '{"lines": []}\n' * 3), io.StringIO()

        def poll(self):
            return None
    monkeypatch.setattr(subprocess, "Popen", Proc)
    r = core.ScreenReader()
    r.read(100, 200, 300, 50, passes="3x3g")
    r.skip = [(90, 210, 50, 20), (150, 240, 60, 40), (400, 200, 10, 10)]      # the last one is next to it
    r.read(100, 200, 300, 50, passes="3x3g")
    assert r.proc.stdin.getvalue().splitlines()[1:] == ["100 200 300 50 3x3g", "100 200 300 50 3x3g -10,10,50,20;50,40,60,40"]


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


def test_kuva_is_noted_when_it_changed_and_once_a_day(data_dir, monkeypatch):
    kuva = lambda n: {"MiscItems": [{"ItemType": "/Lotus/Types/Items/MiscItems/Ferrite", "ItemCount": 9},
                                    {"ItemType": core.KUVA_PATH, "ItemCount": n}]}
    assert core.aleca_dat_kuva(kuva(45_000)) == 45_000 and core.aleca_dat_kuva(DAT_INVENTORY) is None
    day = 20_000 * core.STAT_DAY
    had = lambda: [(p["ts"] - day, p["kuva"]) for p in core.load_kuva()]
    core.note_kuva(None, day)                                               # never had any: nothing to show
    assert had() == []
    for ts, n in ((10, 5000), (20, 5000), (30, 5600), (25, 1), (core.STAT_DAY + 5, 5600), (core.STAT_DAY + 9, None)):
        core.note_kuva(n, day + ts)
    assert had() == [(10, 5000), (30, 5600), (core.STAT_DAY + 5, 5600), (core.STAT_DAY + 9, 0)]
    stats = {**core.load_stats(), "points": [{"ts": day + 10, "plat": 7}]}
    assert core.stat_series(core.merged_points(stats), "kuva")[-1] == (day + core.STAT_DAY + 9, 0)      # beside AlecaFrame's own points
    assert core.stat_series(core.merged_points(stats), "plat") == [(day + 10, 7)]
    monkeypatch.setattr(core, "KUVA_POINTS_MAX", 4)                         # too many: old days keep their last one
    core.note_kuva(800, day + 2 * core.STAT_DAY)
    assert had() == [(30, 5600), (core.STAT_DAY + 5, 5600), (core.STAT_DAY + 9, 0), (2 * core.STAT_DAY, 800)]


def test_the_saved_inventory_brings_your_kuva_into_stats(data_dir, web, monkeypatch):
    path = data_dir / "lastData.dat"
    path.write_text(json.dumps({"MiscItems": [*DAT_INVENTORY["MiscItems"], {"ItemType": core.KUVA_PATH, "ItemCount": 12_345}]}), encoding="utf-8")
    monkeypatch.setattr(core, "aes_cbc_decrypt", lambda data, key, iv: data)
    monkeypatch.setattr(core, "de_relic_names", lambda: DE_NAMES)
    core.import_aleca_dat(CATALOGUE, path=str(path))
    assert [p["kuva"] for p in core.load_stats()["kuva"]] == [12_345]
    assert [p["kuva"] for p in core.fetch_aleca_stats("tok")["kuva"]] == [12_345]         # a sync with AlecaFrame's stats keeps it
    assert "kuva" not in core._read_json(core.STATS_FILE, {})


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


# ---------- Inventory tab ----------

def _cat(slug, name, ref, tags, **k):
    return {"id": slug, "slug": slug, "gameRef": ref, "tags": tags, "i18n": {"en": {"name": name}}, **k}


INV_CATALOGUE = [
    _cat("serration", "Serration", "/Mods/Serration", ["mod", "rifle"], maxRank=10),
    _cat("arcane_energize", "Arcane Energize", "/Arc/Energize", ["arcane_enhancement"], maxRank=5),
    _cat("kronen_prime_set", "Kronen Prime Set", "/W/KronenPrime", ["set", "prime", "weapon"], ducats=200),
    _cat("kronen_prime_blade", "Kronen Prime Blade", "/R/KronenPrimeBlade", ["component", "prime", "weapon"], ducats=45),
    _cat("kronen_prime_handle", "Kronen Prime Handle", "/R/KronenPrimeHandle", ["component", "prime", "weapon"], ducats=45),
    _cat("aeolak_set", "Aeolak Set", "/W/Aeolak", ["set", "weapon"]),
    _cat("aeolak_barrel_blueprint", "Aeolak Barrel Blueprint", "/R/AeolakBarrel", ["blueprint", "weapon"]),
    _cat("aeolak_stock_blueprint", "Aeolak Stock Blueprint", "/R/AeolakStock", ["blueprint", "weapon"]),
    _cat("ash_prime_set", "Ash Prime Set", "/P/AshPrime", ["set", "prime", "warframe"]),
    _cat("ayatan_anasa_sculpture", "Ayatan Anasa Sculpture", "/F/Anasa", ["ayatan_sculpture"], maxAmberStars=2),
]
INV_DAT = {
    "Upgrades": [{"ItemType": "/Mods/Serration", "UpgradeFingerprint": '{"lvl":10}', "ItemId": {"$oid": "a" * 24}},
                 {"ItemType": "/Arc/Energize", "UpgradeFingerprint": '{"lvl":5}', "ItemId": {"$oid": "b" * 24}}],
    "RawUpgrades": [{"ItemType": "/Mods/Serration", "ItemCount": 300}, {"ItemType": "/Arc/Energize", "ItemCount": 5}],
    "Recipes": [{"ItemType": "/R/KronenPrimeBlade", "ItemCount": 4}, {"ItemType": "/R/KronenPrimeHandle", "ItemCount": 5},
                {"ItemType": "/R/AeolakBarrel", "ItemCount": 2}],
    "FusionTreasures": [{"ItemType": "/F/Anasa", "ItemCount": 2}],
    "Melee": [{"ItemType": "/W/KronenPrime", "XP": 1, "Configs": [{"Upgrades": ["a" * 24]}]}],
    "LongGuns": [{"ItemType": "/W/Aeolak"}],
    "XPInfo": [{"ItemType": "/W/KronenPrime", "XP": 450000}, {"ItemType": "/W/Aeolak", "XP": 10},
               {"ItemType": "/P/AshPrime", "XP": 900000}],                  # Ash Prime: mastered, then sold
}
INV_INFO = {"caps": {}, "qty": {"/W/KronenPrime": {"/R/KronenPrimeBlade": 2, "/R/KronenPrimeHandle": 2}}}


def test_inventory_items_mods_sets_and_misc():
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    s = items["serration"]
    assert s["tab"] == "Mods" and s["have"] == 301 and s["ranks"] == {10: 1, 0: 300} and s["equipped"] == 1
    k = items["kronen_prime_set"]
    assert k["tab"] == "Sets" and k["built"] == 1 and k["mastered"] is True          # 500 x 30^2 = 450000
    assert [(p["name"], p["need"], p["have"]) for p in k["parts"]] == [
        ("Kronen Prime Blade", 2, 4), ("Kronen Prime Handle", 2, 5)]
    assert k["complete"] == 2 and k["have"] == 3                                    # 2 from parts + 1 built
    a = items["aeolak_set"]                                                          # not prime: still a set
    assert a["tab"] == "Sets" and a["prime"] is False and a["mastered"] is False
    assert a["complete"] == 0 and a["owned"] and a["have"] == 1                     # 1 of 2 parts + 1 built
    ash = items["ash_prime_set"]
    assert ash["mastered"] is True and not ash["owned"] and ash["have"] == 0        # still says mastered
    assert items["ayatan_anasa_sculpture"]["tab"] == "Misc" and items["aeolak_barrel_blueprint"]["tab"] == "Misc"


def test_mod_history_is_priced_per_rank():
    days = [dict(_day(d, 50, 3, 3.0), mod_rank=0) for d in (3, 2, 1)] + \
           [dict(_day(d, 20, 30, 30.0), mod_rank=10) for d in (3, 2, 1)]
    got = core.summarize_ranked({"statistics_closed": {"90days": days}}, max_rank=10)
    assert got["steady"] == 3 and got["max"]["steady"] == 30 and got["split"]
    only_max = core.summarize_ranked({"statistics_closed": {"90days": days[3:]}}, max_rank=10)
    assert only_max["steady"] is None and only_max["max"]["steady"] == 30          # maxed sales aren't the R0 price
    quiet = core.summarize_ranked({"statistics_closed": {"90days": []}}, max_rank=10)
    assert quiet["split"] and quiet["steady"] is None                               # no sales: still marked done
    stars = [dict(_day(1, 9, 50, 50.0), amber_stars=2, cyan_stars=2), dict(_day(1, 90, 8, 8.0), amber_stars=0, cyan_stars=0)]
    got = core.summarize_ranked({"statistics_closed": {"90days": stars}})
    assert got["steady"] == 8 and got["variants"] == 2                              # the cheapest variant


def test_items_to_price_refetches_old_mixed_prices_once():
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    now = time.time()
    fresh = {"ts_steady": now, "steady": 5, "steady_day": now, "fmt_steady": core.STEADY_FORMAT}
    cache = {slug: dict(fresh) for slug in items}
    cache.update({p: dict(fresh) for p in ("kronen_prime_blade", "kronen_prime_handle", "aeolak_barrel_blueprint",
                                           "aeolak_stock_blueprint")})
    todo = {it["slug"] for it in core.items_to_price(list(items.values()), cache, INV_CATALOGUE, now)}
    assert todo == {"serration", "arcane_energize", "ayatan_anasa_sculpture"}      # saved before the split
    for slug in todo:
        cache[slug]["split"] = True
    assert core.items_to_price(list(items.values()), cache, INV_CATALOGUE, now) == []


def test_split_by_worth():
    now = time.time()
    e = lambda steady, top=None, days=1, **k: {"steady": steady, "ts_steady": now - days * 86400, "split": True,
                                               "max": {"steady": top}, **k}
    mod = lambda slug: {"slug": slug, "maxRank": 10}
    cache = {"dear": e(25), "maxed": e(2, 40), "cheap": e(3, 5, days=4), "unsold": e(None), "mixed": e(1, split=False)}
    first, rest, oldest = core.split_by_worth([mod(s) for s in [*cache, "new"]], cache, 20, now)
    assert [i["slug"] for i in first] == ["dear", "maxed", "mixed", "new"]          # (mixed: ranks not priced apart yet)
    assert [i["slug"] for i in rest] == ["cheap", "unsold"] and oldest == pytest.approx(4 * 86400)


def test_item_values_count_every_copy():
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    cache = {"serration": {"steady": 3, "n_steady": 1, "max": {"steady": 30, "n_steady": 60}},
             "kronen_prime_set": {"steady": 50, "n_steady": 10},
             "kronen_prime_blade": {"steady": 10}, "kronen_prime_handle": {"steady": 20}}
    v = core.item_values(items["serration"], cache)
    assert v["spare"] == 300 and v["total"] == 930 and v["spare_worth"] == 900       # the R10 in use is kept
    k = core.item_values(items["kronen_prime_set"], cache, listed={"kronen_prime_set"})
    assert k["parts_total"] == 60 and k["sell_as"] == "parts" and k["missing"] == 0
    assert k["spare"] == 2 and k["spare_worth"] == 100 and k["listed"] and k["ppd"] == 0.25
    assert core.wts_line(items["serration"], v) == "[Serration] 3p"               # the R10 is in use: R0 spares
    two = dict(items["serration"], equipped=0, ranks={10: 2}, have=2)
    assert core.wts_line(two, core.item_values(two, cache)) == "[Serration] r10 30p"
    assert core.rank_text({0: 300, 10: 1}, 10) == "300× R0, 1× R10"


def test_my_items_saved_and_read_back(data_dir):
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    core.save_my_items(items, 123.0)
    back, ts = core.load_my_items(INV_CATALOGUE)
    assert ts == 123.0 and back["serration"]["ranks"] == {10: 1, 0: 300}
    assert back["kronen_prime_set"]["parts"] == items["kronen_prime_set"]["parts"]


def _traded(ts, gave=(), got=(), gave_ranks=None, got_ranks=None):
    return {"ts": ts, "gave": [list(x) for x in gave], "got": [list(x) for x in got],
            "gave_ranks": gave_ranks or [None] * len(gave), "got_ranks": got_ranks or [None] * len(got)}


def _my_items_with(*trades, now=100.0, rivens=()):
    core.save_my_items(core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO), now, rivens)
    core._write_json(core.STATS_FILE, {"trades": list(trades)})
    return core.load_my_items(INV_CATALOGUE)[0]


def test_trades_after_the_saved_inventory_are_counted_and_never_twice(data_dir):
    sold = _traded(150, [("/R/KronenPrimeBlade", 2), ("/R/KronenPrimeHandle", 2)], [(core.PLAT_PATH, 60)])
    for _ in range(2):                                    # however often it's looked at
        items = _my_items_with(sold)
        assert items["kronen_prime_blade"]["have"] == 2 and items["kronen_prime_handle"]["have"] == 3
        k = items["kronen_prime_set"]
        assert k["complete"] == 1 and k["have"] == 2 and [p["have"] for p in k["parts"]] == [2, 3]
    items = _my_items_with(sold, now=150.0)               # the next inventory from AlecaFrame has it already
    assert items["kronen_prime_blade"]["have"] == 4 and items["kronen_prime_set"]["complete"] == 2
    items = _my_items_with(sold, _traded(160, [("/R/KronenPrimeBlade", 2)]), _traded(170, [("/F/Anasa", 5)]))
    assert "kronen_prime_blade" not in items and items["kronen_prime_set"]["complete"] == 0      # sold out
    assert items["kronen_prime_set"]["have"] == 1 and "ayatan_anasa_sculpture" not in items      # one is built
    items = _my_items_with(_traded(150, [], [("/R/AeolakStock", 1), ("/P/AshPrime", 1)]))
    assert items["aeolak_stock_blueprint"]["have"] == 1 and items["aeolak_set"]["complete"] == 1 # bought the missing part


def test_a_bought_part_starts_its_set(data_dir):
    core.save_my_items({}, 100.0)
    core._write_json(core.DE_ITEMS_FILE, INV_INFO)
    core._write_json(core.STATS_FILE, {"trades": [_traded(150, [], [("/R/KronenPrimeBlade", 2), ("/R/KronenPrimeHandle", 2)])]})
    items = core.load_my_items(INV_CATALOGUE)[0]
    assert items["kronen_prime_set"]["complete"] == 1 and items["kronen_prime_set"]["owned"]     # it takes 2 of each


def test_traded_mods_and_arcanes_go_by_their_rank(data_dir):
    ranks = lambda items, slug: items[slug]["ranks"]
    # an R10 went, and the only R10 is in a build: an R0 one was ranked up for it
    assert ranks(_my_items_with(_traded(150, [("/Mods/Serration", 1)], gave_ranks=[10])), "serration") == {10: 1, 0: 299}
    got = _my_items_with(_traded(150, [], [("/Mods/Serration", 2)], got_ranks=[10]))
    assert ranks(got, "serration") == {10: 3, 0: 300}
    got = _my_items_with(_traded(150, [], [("/Mods/Serration", 2)], got_ranks=[10]), _traded(151, [("/Mods/Serration", 1)], gave_ranks=[10]))
    assert ranks(got, "serration") == {10: 2, 0: 300}
    # AlecaFrame doesn't say an arcane's rank: one by itself is the best one, several are R0
    assert ranks(_my_items_with(_traded(150, [("/Arc/Energize", 1)])), "arcane_energize") == {0: 5}
    assert ranks(_my_items_with(_traded(150, [("/Arc/Energize", 3)])), "arcane_energize") == {5: 1, 0: 2}
    assert ranks(_my_items_with(_traded(150, [], [("/Arc/Energize", 1)])), "arcane_energize") == {5: 1, 0: 6}
    r = {"tab": "Arcanes", "max_rank": 5, "have": 31, "ranks": {5: 1, 0: 30}, "equipped": 1, "in_use": {5: 1}}
    core._take_copies(r, 1, 5)                            # known to be an R5: made from 21 R0
    assert r["ranks"] == {5: 1, 0: 9} and r["have"] == 10


def test_names_in_trades():
    cat = INV_CATALOGUE + [
        _cat("ash_prime_systems_blueprint", "Ash Prime Systems Blueprint", "/R/AshPrimeSystemsBlueprint", ["prime", "blueprint"]),
        _cat("axi_a1_relic", "Axi A1 Relic", "/Lotus/Types/Game/Projections/T4VoidProjectionEBronze", ["relic"]),
        _cat("melee_riven_mod_veiled", "Melee Riven Mod (Veiled)", "/x", ["mod"])]
    find = core.trade_finder(cat)
    slug = lambda path: (find(path)[0] or {}).get("slug")
    assert slug("/R/AshPrimeSystemsComponent") == "ash_prime_systems_blueprint"       # what trades call it
    assert slug("/Lotus/Upgrades/Mods/Randomized/RawMeleeRandomMod") == "melee_riven_mod_veiled"
    assert core.trade_relic(cat, "/Lotus/Types/Game/Projections/T4VoidProjectionEPlatinum") == ("Axi A1", "Radiant")
    assert core.trade_relic(cat, "/AF_Special/Other/Axi A1 Relic [RADIANT]") == ("Axi A1", "Radiant")
    assert core.trade_relic(cat, "/AF_Special/Other/Axi A1 Relic") == ("Axi A1", "Intact")
    assert core.trade_relic(cat, "/Mods/Serration") is None
    assert slug("/AF_Special/Other/\ue09b Ash Prime Systems Blueprint") == "ash_prime_systems_blueprint"
    dots = lambda full: "/AF_Special/Other/Arcane Energize " + "\ue08f" * full + "\ue090" * (5 - full)
    assert [find(dots(n))[2] for n in (0, 1, 5)] == [0, 1, 5] and slug(dots(5)) == "arcane_energize"
    assert find("/AF_Special/Other/Serration (UNCOMMON RANK 3)")[2] == 3
    assert find("/AF_Special/Riven/Sobek/Crita-acrican")[0] is None and find("/nope")[0] is None


def test_sold_rivens_and_parts_are_gone(data_dir):
    rivens = [{"id": n, "weapon": w, "name": f"{w} {s}", "link": "", "rank": 8, "mr": 8, "pos": [], "neg": []}
              for n, (w, s) in enumerate([("Kohm", "Sati-argitio"), ("Kohm", "Satinok"), ("Bramma", "Conci-deciton")])]
    sold = _traded(150, [("/AF_Special/Riven/Kohm/Satinok", 1), ("/AF_Special/Riven/Kuva Bramma/Conci-deciton", 1),
                         ("/AF_Special/Riven/Hek/Sati-argitio", 1), ("/R/KronenPrimeBlade", 1)])
    _my_items_with(sold, rivens=rivens)
    assert [r["name"] for r in core.rivens_you_have()] == ["Kohm Sati-argitio"]
    core._write_json(core.MY_PARTS_FILE, {"ts": 100, "parts": {"Kronen Prime Blade": 4}})
    assert core.my_parts(INV_CATALOGUE) == {"Kronen Prime Blade": 3} and core.my_parts() == {"Kronen Prime Blade": 4}
    _my_items_with(sold, now=200.0, rivens=rivens)
    assert len(core.rivens_you_have()) == 3               # (they're in a newer inventory: bought back)


def test_when_an_inventory_is_from():
    at = lambda secs: {"LastInventorySync": {"$oid": f"{secs:08x}" + "a" * 16}}
    assert core.inventory_time(at(1_790_000_000), 1_790_000_001.5) == 1_790_000_001.5      # the file's time
    assert core.inventory_time(at(1_790_000_000), 1_790_009_000) == 1_790_000_000          # only written again
    assert core.inventory_time(at(1_790_000_300), 1_790_000_000) == 1_790_000_000          # this PC's clock is behind
    assert core.inventory_time({}, 5) == 5


MODS = "/Lotus/Upgrades/Mods/Randomized/"
TOP = 0x3FFFFFFF                 # the best roll a stat can have


def _riven_mod(kind, compat, buffs, curses=(), oid="c", **k):
    fp = {"compat": compat, "lvlReq": 14, "pol": "AP_DEFENSE", "buffs": [{"Tag": t, "Value": v} for t, v in buffs],
          "curses": [{"Tag": t, "Value": v} for t, v in curses], **k}
    return {"ItemType": f"{MODS}{kind}RandomModRare", "UpgradeFingerprint": json.dumps(fp), "ItemId": {"$oid": oid * 24}}


RIVEN_INFO = {"caps": {}, "qty": {}, "weapons": {"/W/Sobek": ["Sobek", 1.0], "/W/QuadShotgun": ["Hek", 1.2],
                                                 "/W/CodaBass": ["Coda Bassocyst", 0.5], "/W/Gram": ["Gram", 1.0]}}
RIVEN_DAT = {
    "Upgrades": [
        _riven_mod("LotusShotgun", "/W/Sobek", [("WeaponCritDamageMod", TOP // 2), ("WeaponFireIterationsMod", 5),
                                                ("WeaponCritChanceMod", TOP)], [("WeaponZoomFovMod", 0)],
                   oid="c", lvl=8, rerolls=51),
        _riven_mod("LotusShotgun", "/W/QuadShotgunBase", [("WeaponFireRateMod", 9), ("WeaponFactionDamageGrineer", TOP)], oid="d"),
        _riven_mod("PlayerMeleeWeapon", "/W/Gram", [("WeaponFireRateMod", 2), ("BrandNewStatMod", 1)], oid="e"),
        # a veiled one whose challenge is showing: no weapon yet
        {"ItemType": f"{MODS}LotusShotgunRandomModRare", "UpgradeFingerprint": '{"challenge":{}}', "ItemId": {"$oid": "f" * 24}}],
    "RawUpgrades": [{"ItemType": f"{MODS}RawShotgunRandomMod", "ItemCount": 4}],
    "LongGuns": [{"ItemType": "/W/Sobek", "Configs": [{"Upgrades": ["d" * 24]}]}],
}


def test_unveiled_rivens_are_not_counted_as_veiled():
    cat = [_cat("shotgun_riven_mod_veiled", "Shotgun Riven Mod (Veiled)", f"{MODS}LotusShotgunRandomModRare", ["mod"], maxRank=8)]
    items = core.inventory_items(RIVEN_DAT, cat, RIVEN_INFO)
    assert items["shotgun_riven_mod_veiled"]["have"] == 5                           # 4 + the one with a challenge


def test_inventory_rivens():
    sobek, hek, gram = core.inventory_rivens(RIVEN_DAT, RIVEN_INFO)
    assert sobek["name"] == "Sobek Crita-acrican" and sobek["type"] == "Shotgun"   # highest roll first
    assert (sobek["rank"], sobek["rolls"], sobek["mr"], sobek["polarity"], sobek["equipped"]) == (8, 51, 14, "Vazarin", False)
    # base x 90 x disposition x 0.9375 (3p1n) x 0.9-1.1 for the roll; the negative x -0.75
    assert [x["text"] for x in sobek["pos"]] == ["+84.4% Crit Damage", "+101.0% Multishot", "+92.8% Crit Chance"]
    assert [x["text"] for x in sobek["neg"]] == ["-28.3% Zoom"] and core.riven_shape(sobek) == "3p1n"
    assert hek["weapon"] == "Hek" and hek["equipped"] and core.riven_shape(hek) == "2p" and hek["rank"] == hek["rolls"] == 0
    assert [x["text"] for x in hek["pos"]] == ["+96.2% Fire Rate", "x1.59 Grineer"]
    assert [x["stat"] for x in gram["pos"]] == ["Attack Speed", "Brand New Stat"] and gram["name"] == "Gram"
    assert [x["grade"] for x in sobek["pos"]] == ["B", "F", "S"] and sobek["neg"][0]["grade"] == "S"   # smallest negative
    assert core.riven_stats(sobek["neg"]) == "-28.3% Zoom (S)"
    live = core.inventory_rivens(RIVEN_DAT, {**RIVEN_INFO, "rivens": {"Shotgun": {"WeaponFireIterationsMod": 0.0266}}})
    assert live[0]["pos"][1]["text"] == "+202.0% Multishot"                         # DE's own number wins over ours
    lost = core.inventory_rivens(RIVEN_DAT, {})                                     # DE's export not reachable
    assert lost[0]["weapon"] == "Sobek" and lost[0]["pos"][0]["text"] == "Crit Damage"


def test_rivens_you_have_joins_listings_and_trash_prices(data_dir):
    core._write_json(core.RIVENS_FILE, {"rivens": [
        {"name": "Sobek Crita-acrican", "link": "[Sobek Crita-acrican]", "price": 1000, "weapon": "Sobek", "type": "Shotgun", "mr": 14},
        {"name": "Lex Gone", "link": "[Lex Gone]", "price": 5, "weapon": "Lex", "type": "Pistol"}]})
    assert [r["name"] for r in core.rivens_you_have()] == ["Sobek Crita-acrican", "Lex Gone"]   # no file: what you list
    first = core.inventory_rivens(RIVEN_DAT, RIVEN_INFO)
    twin = dict(first[0], mr=9, id="x")                                             # same name, other mastery
    core.save_my_items({}, 1.0, [twin] + first)
    core._write_json(core.RIVEN_LOWS_FILE, {"platform": "pc", "weapons": {"Sobek": {"low": 7, "offline": False, "ts": 1}}})
    mine = core.rivens_you_have()
    assert [(r["name"], r["mr"], r["price"]) for r in mine][0] == ("Sobek Crita-acrican", 14, 1000)
    assert [r["price"] for r in mine].count(None) == 3 and "Lex Gone" not in [r["name"] for r in mine]     # sold
    assert mine[0]["low"]["low"] == 7
    assert core.riven_text(mine[0]).startswith("Crita-acrican 1000p: +84.4% Crit Damage")


def _auction(price, status="ingame", **k):
    return {"buyout_price": price, "closed": False, "visible": True, "owner": {"status": status, "ingame_name": "x"}, **k}


def test_riven_jumps_with_one_seller(data_dir):
    days = list(range(19991, 20001))
    past = lambda *last: list(zip(days, ([50, 40, 50, 30, 50, 50, 50, 50, 50, 50] + list(last))[-10:]))
    assert core.riven_low([1500], past(1500), 20000) == 50 == core.riven_low([1500], past())                     # from the file, and looked up now
    assert core.riven_low([1500], past(1500, 1500), 20000) == 50                                               # up yesterday too: not yet
    assert core.riven_low([150], past(90, 110, 150), 20000) == 150                                             # that's three days: it's real
    assert core.riven_low([99], past(99), 20000) == 99 and core.riven_low([10], past(10), 20000) == 10         # not twice as much, or cheaper
    assert core.riven_low([1500, 1600], past(1500), 20000) == 1500                                             # two who want that
    assert core.riven_low([1500], past()[-4:]) == 1500 == core.riven_low([1500], []) and core.riven_low([], past()) is None    # what's usual isn't known

    def save(day, asks, trash):
        raw = gzip.compress(json.dumps({"format": 2, "day": day, "days": list(range(day - len(trash) + 1, day + 1)), "weeks": [],
                                        "weapons": {"dex_nikana": {"asks": asks, "trash": trash, "sold": []}}}).encode())
        with open(core.RIVEN_DAY_FILE, "wb") as f:
            f.write(raw)
        got, row = core.riven_history("dex_nikana")["trash"], core.riven_saved_day()[1]["dex_nikana"]
        return [plat for _d, plat in got], core.riven_low(row["asks"], row["trash"], day), core.riven_moved(row, day)[0]
    flat = [30] * 5 + [50] * 28
    assert save(20000, [1500], flat + [1500]) == (flat, 50, 20)
    assert save(20001, [15, 30, 50], flat + [1500, 30]) == (flat + [30], 30, 0)                                # gone from the days before too
    assert save(20002, [15, 30, 50], flat + [1500, 1500, 30]) == (flat + [30], 30, -20)
    assert save(20003, [80, 90, 95], flat + [250, 240, 80, 90]) == (flat + [250, 240, 80, 90], 90, 40)         # (one that's real comes down slowly)
    row = core.riven_saved_day()[1]["dex_nikana"]
    assert row["trash"][-4][1] == 250                                                                          # (the job keeps what it was)


def test_riven_trash_price(data_dir, monkeypatch):
    reply = lambda *a: {"payload": {"auctions": list(a)}}
    who = lambda price, name, status="ingame", **k: _auction(price, owner={"status": status, "ingame_name": name}, **k)
    asks = lambda *a, me="": core.riven_asks(reply(*a), me)
    assert asks(who(1, "a", "offline"), who(None, "b"), who(12, "c"), who(9, "b"), who(20, "b")) == ([9, 12], False)
    assert asks(who(5, "a", "offline"), who(3, "b", closed=True)) == ([5], True)
    assert asks(who(2, "Me"), who(9, "b"), me="me") == ([9], False) and asks() == ([], False)
    assert asks(who(4, "a", item={"re_rolls": 7}), who(9, "b", item={"re_rolls": 0})) == ([9], False)            # only unrolled ones
    # d, Dec 23: the cheapest one is too low for a trash price, the middle one of the 3 cheapest is closer
    assert [core.riven_trash(x) for x in ([], [9], [9, 30], [9, 20, 30], [9, 20, 30, 40], [9, 20, 30, 40, 50, 60])] == [None, 9, 9, 20, 20, 20]
    asked = []
    monkeypatch.setattr(core, "RIVEN_LOWS_DELAY", 0)
    monkeypatch.setattr(core, "get", lambda path, platform: {"data": [{"slug": "hek_market", "gameRef": "/W/QuadShotgunBase"}]})
    monkeypatch.setattr(core, "get_v1", lambda path, platform, **k: asked.append(path.split("=")[-1]) or reply(_auction(11)))
    mine = core.inventory_rivens(RIVEN_DAT, RIVEN_INFO)
    assert core.fetch_riven_lows(mine, "pc") == 3 and asked == ["sobek", "hek_market", "gram"]
    assert core.load_riven_lows()["Sobek"]["low"] == 11
    assert core.fetch_riven_lows(mine, "pc") == 0 and len(asked) == 3              # fresh: not asked again
    assert core.riven_market_url("Cobra & Crane").split("weapon_url_name=")[1].startswith("cobra_and_crane&")


def test_buyers_two_relics_with_the_same_code_have_their_own_price():
    book = core.BuyerBook([], {r: {"Intact": {}} for r in ("Lith B1", "Axi B1", "Lith A1", "Lith A12")})
    offers = lambda text: {w["key"]: w["offer"] for w in book.wants(text)}
    assert offers("WTB [Lith B1 Relic] 5p [Axi B1 Relic] 20p") == {"Lith B1": 5, "Axi B1": 20}
    assert offers("WTB [Lith A12 Relic] 5p [Lith A1 Relic] 10p") == {"Lith A12": 5, "Lith A1": 10}


def test_buyers_see_unlisted_rivens():
    mine = [dict(r, price=None, low=None) for r in core.inventory_rivens(RIVEN_DAT, RIVEN_INFO)]
    mine.append(dict(mine[0], weapon="Coda Bassocyst", name="Coda Bassocyst Satitis"))
    book = core.BuyerBook([], {})
    book.own({}, {}, mine)
    got = core.buyer_wants("WTB [Sobek] riven 200p", book)
    assert [(w["name"], w["offer"], w["have"]) for w in got] == [("Sobek riven", 200, 1)]
    assert "+101.0% Multishot" in got[0]["detail"]
    assert core.buyer_wants("WTB [Coda Bassocyst] riven", book)[0]["name"] == "Coda Bassocyst riven"   # its own riven


def test_only_the_inventory_prices_variants_apart(data_dir, monkeypatch):
    # a relic's history mixes refinements the same way: other tabs keep pricing it all together
    rows = [dict(_day(1, 9, 50, 50.0), subtype="radiant"), dict(_day(1, 90, 8, 8.0), subtype="intact")]
    monkeypatch.setattr(core, "get_v1", lambda path, platform: {"payload": {"statistics_closed": {"90days": rows}}})
    cache = {}
    core.fetch_prices([{"slug": "axi_a1_relic"}], "pc", cache, by="steady")
    assert "split" not in cache["axi_a1_relic"] and "variants" not in cache["axi_a1_relic"]
    core.fetch_prices([{"slug": "axi_a1_relic"}], "pc", cache, by="steady", split=True)
    assert cache["axi_a1_relic"]["steady"] == 8 and cache["axi_a1_relic"]["split"]
    core.fetch_prices([{"slug": "axi_a1_relic"}], "pc", cache, by="steady")
    assert "split" not in cache["axi_a1_relic"]                                    # not kept from before


def test_de_item_info_failure_is_remembered(data_dir, monkeypatch):
    calls = []
    monkeypatch.setattr(core, "http_bytes", lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(OSError("down")))
    assert core.de_item_info() == {"ts": pytest.approx(time.time() - core.DAY + 3600, abs=5), "caps": {}, "qty": {},
                                   "weapons": {}, "frames": {}, "rivens": {}}
    core.de_item_info()
    assert len(calls) == 1                                                         # not again for an hour


def test_relics_in_chat_have_no_cap_and_half_read_names_are_dropped():
    known = [f"Axi A{n}" for n in range(1, 13)] + ["Neo K7"]
    words = []
    for n in range(1, 13):                                   # 12 relics over 3 chat lines
        x, y = 100 + (n % 4) * 120, 400 + (n // 4) * 20
        words += [("[Axi", x, y, 30, 14), (f"A{n}", x + 34, y, 18, 14), ("Relic]", x + 56, y, 40, 14)]
    words += [("Neo", 100, 500, 30, 14), ("Relic", 134, 500, 40, 14)]    # code not read
    lines = [{"text": " ".join(w[0] for w in words), "pass": 0, "words": words}]

    class Reader:
        calls = []

        def read(self, *area, passes=None):
            Reader.calls.append("close" if area[3] < 60 else "main")
            return [] if area[3] < 60 else lines

    memory = []
    found = core.look_at_chat(Reader(), (0, 0, 800, 300), core.BuyerBook([], dict.fromkeys(known, [])), memory)[2]
    assert sorted(f["relic"] for f in found) == sorted(f"Axi A{n}" for n in range(1, 13))
    # 'Neo Relic' gets a close look (nothing there: left out), so do A1 / A2 (A10-A12 exist: a lost digit?)
    assert Reader.calls[0] == "main" and 1 <= Reader.calls.count("close") <= core.CLOSE_PER_LOOK
    assert len(core.trade_relics_on_screen(lines, known, None)) == 13     # Neo ? still found without a cap


def test_read_trade_one_for_i_or_l_is_a_guess_not_a_read():
    # Windows' reader never reads Warframe's I as I - always '1' - and reads L as '1' about 2 times in 3
    known = ["Neo I2", "Neo L2", "Meso K3", "Axi I3"]
    line = lambda n, code, x=100: {"text": f"Neo {code} Relic", "pass": n,
                                   "words": [("Neo", x, 400, 30, 14), (code, x + 34, 400, 18, 14),
                                             ("Relic", x + 56, 400, 40, 14)]}

    class Reader:
        close = []                                       # what a close read of one name gives
        calls = []

        def read(self, *area, passes=None):
            close = area[3] < 60
            Reader.calls.append("close" if close else "main")
            return Reader.close if close else main

    # one clean 'L2' among '12' guesses: L2
    main = [line(0, "12"), line(1, "12"), line(2, "L2"), line(3, "12")]
    memory = []
    _, found = core.read_trade(Reader(), (0, 0, 800, 300), known, memory)
    assert found[0]["relic"] == "Neo L2" and not found[0]["maybe"]
    # next look only '12': the slot keeps the L2 it read cleanly, without a close read
    main[:] = [line(0, "12"), line(1, "l2")]
    Reader.calls.clear()
    _, found = core.read_trade(Reader(), (0, 0, 800, 300), known, memory)
    assert found[0]["relic"] == "Neo L2" and Reader.calls == ["main"]
    # never read cleanly: a close read; nothing clean there either - left open, not priced as I2
    memory.clear()
    _, found = core.read_trade(Reader(), (0, 0, 800, 300), known, memory)
    assert found[0]["relic"] is None and found[0]["maybe"] == ["Neo I2", "Neo L2"]
    assert Reader.calls[-1] == "close"
    # still no clean L after a few looks: it's an I (Windows never reads an I as I)
    for _ in range(core.IL_SETTLE - 1):
        _, found = core.read_trade(Reader(), (0, 0, 800, 300), known, memory)
    assert found[0]["relic"] == "Neo I2"
    _, found = core.read_trade(Reader(), (0, 0, 800, 300), known, memory)
    assert found[0]["relic"] == "Neo I2"                               # and stays it
    main[:] = [line(0, "L2")]                                          # the other player swapped in an L2
    _, found = core.read_trade(Reader(), (0, 0, 800, 300), known, memory)
    assert found[0]["relic"] == "Neo L2"
    main[:] = [line(0, "12"), line(1, "l2")]
    # ...unless the close read is clean
    Reader.close = [line(0, "L2")]
    memory.clear()
    _, found = core.read_trade(Reader(), (0, 0, 800, 300), known, memory)
    assert found[0]["relic"] == "Neo L2"
    # no L sibling: no doubt ('Axi 13' is I3)
    main[:] = [{"text": "Axi 13 Relic", "pass": 0, "words": [("Axi", 100, 400, 30, 14), ("13", 134, 400, 18, 14),
                                                             ("Relic", 156, 400, 40, 14)]}]
    _, found = core.read_trade(Reader(), (0, 0, 800, 300), ["Axi I3"], [])
    assert found[0]["relic"] == "Axi I3"
    # chat: clean reads only - a guess added there would stay
    main[:] = [line(0, "12"), {**line(0, "L2", x=400)}]
    Reader.close = []
    found = core.look_at_chat(Reader(), (0, 0, 800, 300), core.BuyerBook([], dict.fromkeys(known, [])))[2]
    assert [f["relic"] for f in found] == ["Neo L2"]
    Reader.close = [line(0, "L2")]                                     # ...or the close look reads it cleanly
    found = core.look_at_chat(Reader(), (0, 0, 800, 300), core.BuyerBook([], dict.fromkeys(known, [])))[2]
    assert [f["relic"] for f in found] == ["Neo L2", "Neo L2"]


def test_read_trade_zero_for_o_or_g_is_a_guess_not_a_read():
    # Windows' reader gives Warframe's O as 0, always, and its G now and then: six Axi G5 were shown as O5 (2026-12-19)
    known = ["Axi O5", "Axi G5", "Lith G9", "Meso O2"]
    slot = lambda code, x: [("Axi", x, 400, 30, 14), (code, x + 34, 400, 18, 14), ("Relic", x + 56, 400, 40, 14)]

    class Reader:
        def read(self, *area, passes=None):
            return [] if area[3] < 60 else [{"text": "", "pass": 0, "words": slot(c, 100 + 200 * n)} for n, c in enumerate(codes)]

    memory = []
    look = lambda: [f["relic"] for f in core.read_trade(Reader(), (0, 0, 1400, 300), known, memory)[1]]
    codes = ["G5", "05", "G5", "05"]
    assert look() == ["Axi G5", None, "Axi G5", None]                  # not O5: it could be either
    codes = ["05", "G5", "05", "05"]
    assert look() == ["Axi G5", "Axi G5", "Axi G5", None]              # read as G before, so it still is
    codes = ["05"] * 4
    assert look() == ["Axi G5"] * 3 + ["Axi O5"]                       # never a G: an O
    codes = ["05", "05", "05", "G5"]
    assert look() == ["Axi G5"] * 4                                    # ...until it's read as one after all
    codes = ["05"] * 4
    seen = [look() for _ in range(core.O_AGAIN + 1)]
    assert seen[0] == ["Axi G5"] * 4 and seen[-1] == ["Axi O5"] * 4    # a G for so long no more: swapped for an O
    # six real O: all of them known after the same few looks, not three at a time
    memory.clear()
    codes = ["05"] * 6
    for _ in range(core.IL_SETTLE - 1):
        assert look() == [None] * 6
    assert look() == ["Axi O5"] * 6
    # no doubt when only one of the two exists
    read = lambda text, **k: core.trade_relics_from_text([text], known, **k)
    assert read("Lith 09 Relic") == [("Lith G9", None)] and read("Meso 02 Relic") == [("Meso O2", None)]
    assert read("Lith 09 Relic", strict=True) == []                    # chat: a G is read as G there, so this is something else
    assert read("[Axi 05 Relic]", strict=True) == [("Axi O5", None)] and read("[Axi G5 Relic]", strict=True) == [("Axi G5", None)]


def test_an_h_read_as_1_1_isnt_an_i():
    known = ["Axi H6", "Axi I1", "Axi L1", "Meso H3"]
    read = lambda text, **k: core.trade_relics_from_text([text], known, **k)
    assert read("Axi 1-16 Relic") == [("Axi H6", None)] and read("Meso 1--13 Relic") == [("Meso H3", None)]


def test_buyers_every_relic_name_is_found_in_chat():
    import itertools
    known = [f"{t} {l}{n}" for t, l, n in itertools.product(["Lith", "Meso", "Neo", "Axi"], "ABCDEFGHIKLMNOPQRSTVWXYZ", [1, 2, 5, 8, 10, 11, 15, 20])]
    book = core.BuyerBook([], {k: {} for k in known})
    book.own({}, {k: 2 for k in known}, [])
    relics = lambda text: [(w["key"], w["offer"]) for w in core.buyer_wants(text, book)]
    for k in known:
        for text in (f"WTB [{k} Relic] 10p", f"WTB {k} 10p", f"wtb {k.lower()} relic 10p", f"wtb {k.lower()} 10p"):
            assert relics(text) == [(k, 10)], text
    assert relics("WTB [Meso I2 Relic] [Neo I1 Relic] I5p each") == [("Meso I2", 15), ("Neo I1", 15)]     # the price is still put right
    assert relics("WTB [Neo A1 Relic] l5p") == [("Neo A1", 15)] and relics("wtb any neo l5p") == [("any relics", None)]
    assert relics("wtb lith i1 l1") == [("Lith I1", None)]                                                # l1 isn't 11p, nor I11
    assert relics("wtb lith g1 s2") == [("Lith G1", None)]                                                # (not G15)
    # Windows' reader: an l in a link is an I (links have no small letters there), a code read as two words is one
    assert relics("WTB [Meso l2 Relic]") == [("Meso I2", None)] and relics("WTB [Neo Nl 5 Relic)") == [("Neo N15", None)]


def test_chat_lines_from_real_trade_chat():
    # read off real in-game chat (2026-12-14), first pass: '[Meso SS Relicl' etc. are OCR's, not typos
    known = ["Meso S5", "Lith P1", "Neo Z8", "Neo L1", "Neo I1", "Meso I1", "Meso L1", "Lith V2", "Neo K8",
             "Axi G1", "Axi L6", "Meso S12", "Axi C6", "Axi A17", "Axi T4", "Axi A11", "Meso V20", "Lith Z2",
             "Neo F2", "Lith O3", "Lith A5", "Neo E1"]
    lines = ['[20:29) tennos: [Meso SS Relicl (Lith Pl Relic] [Neo Z8 Relicl [Neo LI Relic] (Meso II Relic] '
             '(Lith V2 Relic] [Neo K8 Relic] [Axi GI Relic]',
             '(20:30) tennos: (Axi L6 Relic] [Meso S12 Relicl (Axi C6 Relic] (Axi A1 7 Relicl [Axi T4 Relic] '
             '[Axi All Relic] [Meso V20 Relic]',
             '[20:32) tenno." : zephyr systems is th xp ns', '[201331 tenno." : meso or lith z2',
             '[20:32) tennos: zephyr systems s the expensive one f', 'e from hats']
    got = [r for r, _ in core.trade_relics_from_text(lines, known, limit=None, strict=True)]
    assert got == ["Meso S5", "Lith P1", "Neo Z8", "Neo L1", "Meso I1", "Lith V2", "Neo K8", "Axi G1",
                   "Axi L6", "Meso S12", "Axi C6", "Axi A17", "Axi T4", "Axi A11", "Meso V20", "Lith Z2"]


def test_screen_order_joins_an_era_word_read_as_its_own_line():
    # Windows' reader gave a grid back as 'Axi', 'Lith', 'B13 Relic', 'N27 Relic' - out of place
    w = lambda t, x, y: (t, x, y, len(t) * 8, 16)
    lines = [{"text": "Axi", "pass": 0, "words": [w("Axi", 100, 140)]},
             {"text": "Lith", "pass": 0, "words": [w("Lith", 90, 320)]},
             {"text": "B13 Relic", "pass": 0, "words": [w("B13", 135, 141), w("Relic", 165, 141)]},
             {"text": "N27 Relic", "pass": 0, "words": [w("N27", 128, 321), w("Relic", 158, 321)]},
             {"text": "Meso xn 9 Relic", "pass": 0, "words": [w("Meso", 300, 140), w("xn", 340, 140), w("9", 360, 140),
                                                              w("Relic", 372, 140)]}]
    found = core.trade_relics_on_screen(lines, ["Axi B13", "Lith N27", "Meso V19"], None)
    assert [(f["tier"], f["relic"]) for f in found] == [("Axi", "Axi B13"), ("Meso", None), ("Lith", "Lith N27")]


def test_passes_follow_the_size_of_the_names():
    assert core._scaled("4x3x,4x3m", 0.5) == "2x1.5x,2x1.5m"
    assert core._scaled("6x4x", 17 / 25) == "4.08x2.72x"
    seen = []

    class Reader:
        def read(self, *area, passes=None):
            seen.append(passes)
            return [{"text": "Axi A1 Relic", "pass": 0, "words": [("Axi", 0, 0, 40, 34), ("A1", 45, 0, 30, 34),
                                                                  ("Relic", 80, 0, 60, 34)]}]
    r = Reader()
    core.read_trade(r, (0, 0, 800, 300), ["Axi A1"], [])
    core.read_trade(r, (0, 0, 800, 300), ["Axi A1"], [])
    assert seen == [core.OCR_PASSES, "2x1.5x,2x1.5m"] and r.text_h == 34    # names twice as tall: half the size


def test_chat_doesnt_take_a_digit_for_a_lost_letter():
    # 'Meso 23 Relic' was Meso S23 with the S lost, not Meso Z3; '08' is O8 either way
    known = ["Meso Z3", "Meso S23", "Lith O8"]
    assert core.trade_relics_from_text(["Meso 23 Relic", "Lith 08 Relic"], known, strict=True) == [("Lith O8", None)]
    assert core.trade_relics_from_text(["Meso 23 Relic"], known) == [("Meso Z3", None)]     # trade: votes settle it


def test_filter_shortcuts():
    assert core.filter_shortcuts("lith >30 rad") == ("lith", {"min": 30, "ref": "Radiant"})
    for text in (">30", ">= 30", "30+", "30p+", "> 30p"):
        assert core.filter_shortcuts(text) == ("", {"min": 30}), text
    assert core.filter_shortcuts("axi chroma vaulted") == ("axi chroma", {"vaulted": "vaulted"})
    assert core.filter_shortcuts("farmable flaw")[1] == {"vaulted": "unvaulted", "ref": "Flawless"}
    assert core.filter_shortcuts("A1 C6") == ("A1 C6", {})              # relic codes aren't shortcuts
    assert core.vaulted_matches(core.RESURGENCE, "vaulted") and not core.vaulted_matches(False, "vaulted")
    assert core.vaulted_matches(False, "unvaulted") and not core.vaulted_matches(None, "unvaulted")


# ---------- price history ----------

def _stat_day(day, avg, med, vol, **extra):
    return {"datetime": time.strftime("%Y-%m-%dT00:00:00.000+00:00", time.gmtime(day * core.DAY)),
            "moving_avg": avg, "median": med, "volume": vol, **extra}


def test_history_points_keeps_the_busiest_row_of_a_day():
    payload = {"statistics_closed": {"90days": [
        _stat_day(20000, 10, 11, 3, subtype="intact"), _stat_day(20000, 30, 31, 9, subtype="radiant"),
        _stat_day(20001, None, 12, 2, min_price=10, max_price=14), {"datetime": "junk", "moving_avg": 5},
        _stat_day(20001, 99, 99, 50, order_type="buy")]}}                  # buy orders, not sales
    assert core.history_points(payload) == {20000: (30, 31, 9, None, None), 20001: (12, 12, 2, 10, 14)}


def test_price_history_keeps_days_older_than_90(data_dir):
    with open(core._OLD_HISTORY_JSON, "w") as f:                        # 2.42 test builds' JSON is moved over
        json.dump({"pc": {"c": {"day0": 19000, "p": [5, None, 6], "m": [5, None, 6], "v": [1, None, 2]}}}, f)
    core.record_price_history("pc", {"a": {20000: (10, 10, 1), 20002: (12, 11, 3)}})
    core.record_price_history("pc", {"a": {20002: (13, 13, 4), 20100: (20, 19, 5)}, "b": {}})   # later check
    got = core.price_history("pc", "a")
    assert [(int(t // core.DAY), avg, vol) for t, avg, _, vol in got] == [
        (20000, 10, 1), (20002, 13, 4), (20100, 20, 5)]                  # the gap day isn't a point
    assert core.price_history("pc", "b") == [] and core.price_history("xbox", "a") == []
    assert [int(t // core.DAY) for t, *_ in core.price_history("pc", "c")] == [19000, 19002]
    assert not os.path.exists(core._OLD_HISTORY_JSON)


def test_steady_price_check_saves_price_history(data_dir, web):
    cache = {}
    core.fetch_prices([{"slug": "akstiletto_prime_barrel"}], "pc", cache, by="steady")
    assert [avg for _, avg, _, _ in core.price_history("pc", "akstiletto_prime_barrel")] == [35, 42]
    assert cache["akstiletto_prime_barrel"]["steady"] == 42
    os.remove(core.PRICE_HISTORY_DB)
    part = {"slug": "akstiletto_prime_barrel", "tags": ["prime", "weapon", "component"]}
    core.fetch_prices([part], "pc", {}, by="steady", split=True)         # checked from Prime Parts > Mine
    assert len(core.price_history("pc", part["slug"])) == 2
    os.remove(core.PRICE_HISTORY_DB)
    core.fetch_prices([dict(part, tags=["mod"])], "pc", {}, by="steady", split=True)
    assert core.price_history("pc", part["slug"]) == []                   # a mod's days mix its ranks: not saved


# ---------- pictures ----------

ART_ITEMS = [
    {"slug": "limbo_prime_chassis_blueprint", "tags": ["prime", "warframe", "blueprint"],
     "i18n": {"en": {"name": "Limbo Prime Chassis Blueprint", "thumb": "items/limbo.png",
                     "subIcon": "sub_icons/warframe/prime_chassis_128x128.png"}}},
    {"slug": "axi_a1_relic", "tags": ["relic"], "i18n": {"en": {"name": "Axi A1 Relic", "thumb": "items/axi.png"}}},
    {"slug": "axi_a2_relic", "tags": ["relic"], "i18n": {"en": {"name": "Axi A2 Relic", "thumb": "items/axi2.png"}}},
    {"slug": "primed_flow", "tags": ["mod", "prime"], "i18n": {"en": {"name": "Primed Flow", "thumb": "m.png"}}},
]


def test_art_index_by_part_name_and_relic_era(data_dir):
    core.save_art_index(ART_ITEMS)
    core._art["index"] = None                                       # read back from the file
    assert core.part_art("Limbo Prime Chassis") == ("items/limbo.png",
                                                    "sub_icons/warframe/prime_chassis_128x128.png")
    assert core.relic_art("Axi C11") == "items/axi.png"             # any Axi relic: they all look the same
    assert core.part_art("Primed Flow") == ("", "") and core.relic_art("Lith G1") == ""


def test_fetch_image_saves_once_and_skips_junk(data_dir, monkeypatch):
    got = []

    def fake(url, timeout=30):
        got.append(url)
        return b"\x89PNG fake" if url.endswith("good.png") else b"<html>"
    monkeypatch.setattr(core, "http_bytes", fake)
    path = core.fetch_image("items/good.png")
    assert path and open(path, "rb").read() == b"\x89PNG fake"
    assert core.fetch_image("items/good.png") == path and len(got) == 1   # second time from disk
    assert core.fetch_image("items/bad.png") is None
    assert core.fetch_image("../../evil") is None
    assert got[0] == core.ASSET_URL + "items/good.png"
    with monkeypatch.context() as m:                                      # it can't be saved: no picture, but no error either
        m.setattr(core.os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError("in use")))
        assert core.fetch_image("items/other/good.png") is None
    assert core.fetch_image("items/other/good.png")


def test_backfill_order_weekly_first_then_newest_years():
    import datetime as dt
    days = core.backfill_days(today=dt.date(2026, 12, 20))
    assert days[0] == "2026-12-19" and days[1] == "2026-12-12"           # one a week, newest first...
    weekly = days.index("2026-12-18")                                    # ...then the last year, every day
    assert all((dt.date(2026, 12, 19) - dt.date.fromisoformat(d)).days % 7 == 0 for d in days[:weekly])
    assert days[weekly:weekly + 2] == ["2026-12-18", "2026-12-17"]
    assert days.index("2025-12-19") < days.index("2024-12-19") < days.index("2021-09-13")
    assert len(days) == len(set(days)) and min(days) == "2021-09-12"


def test_backfill_from_relics_run_archives_and_resumes(data_dir, monkeypatch):
    day1 = {"Limbo Prime Chassis": [                                     # old name, without ' Blueprint'
                _stat_day(19000, 60, 61, 5), _stat_day(19000, 1, 1, 99, order_type="sell")],
            "Lith C11 Relic": [_stat_day(19000, 3, 3, 40, subtype="intact"),
                               _stat_day(19000, 9, 9, 2, subtype="radiant")],
            "Some Mod": [_stat_day(19000, 5, 5, 5)]}
    calls = []

    def fake(url, timeout=30):
        calls.append(url)
        if url.endswith("2022-01-01.json"):
            return json.dumps(day1).encode()
        if url.endswith("2022-01-02.json"):
            raise urllib.error.HTTPError(url, 404, "nope", {}, None)
        raise OSError("timed out")
    monkeypatch.setattr(core, "http_bytes", fake)
    cat = [{"slug": "limbo_prime_chassis_blueprint", "tags": ["prime", "blueprint"],
            "i18n": {"en": {"name": "Limbo Prime Chassis Blueprint"}}},
           {"slug": "lith_c11_relic", "tags": ["relic"], "i18n": {"en": {"name": "Lith C11 Relic"}}},
           {"slug": "some_mod", "tags": ["mod"], "i18n": {"en": {"name": "Some Mod"}}}]
    days = ["2022-01-01", "2022-01-02", "2022-01-03"]
    got = core.backfill_history(cat, days, delay=0)
    assert got == {"downloaded": 1, "from_archive": 0, "missing": 1, "failed": 1}
    assert core.price_history("pc", "limbo_prime_chassis_blueprint") == [(19000 * core.DAY, 60, 61, 5)]
    assert core.price_history("pc", "lith_c11_relic")[0][1] == 3          # the refinement with the most sales
    assert core.price_history("pc", "some_mod") == []                    # only primes and relics
    assert os.path.exists(core.archive_file("2022-01-01"))               # the whole file is kept
    calls.clear()
    got = core.backfill_history(cat, days, delay=0)                      # run again: read back, retry the rest
    assert got["from_archive"] == 1 and len(calls) == 2


def _book():
    mk = lambda slug, name, *tags: {"slug": slug, "tags": list(tags), "i18n": {"en": {"name": name}}}
    cat = [mk("kullervo_prime_set", "Kullervo Prime Set", "prime", "set"),
           mk("kullervo_prime_blueprint", "Kullervo Prime Blueprint", "prime", "blueprint"),
           mk("kullervo_prime_neuroptics_blueprint", "Kullervo Prime Neuroptics Blueprint", "prime", "blueprint"),
           mk("akbolto_prime_set", "Akbolto Prime Set", "prime", "set"),
           mk("boar_prime_set", "Boar Prime Set", "prime", "set"),
           mk("arcane_energize", "Arcane Energize", "arcane_enhancement"),
           mk("arcane_grace", "Arcane Grace", "arcane_enhancement"), mk("flow", "Flow", "mod"),
           mk("primed_flow", "Primed Flow", "mod"),
           mk("shotgun_riven_mod_veiled", "Shotgun Riven Mod (Veiled)", "mod")]
    cat += [mk(s, n, "prime", *t) for s, n, *t in [
        ("khora_prime_set", "Khora Prime Set", "set"), ("khora_prime_blueprint", "Khora Prime Blueprint", "blueprint"),
        ("khora_prime_neuroptics_blueprint", "Khora Prime Neuroptics Blueprint", "blueprint"),
        ("limbo_prime_chassis_blueprint", "Limbo Prime Chassis Blueprint", "blueprint"),
        ("burston_prime_stock", "Burston Prime Stock", "component"),
        ("burston_prime_receiver", "Burston Prime Receiver", "component"),
        ("cobra_and_crane_prime_set", "Cobra & Crane Prime Set", "set")]]
    cat += [mk("epitaph_set", "Epitaph Set", "set"), mk("bite", "Bite", "mod"),
            mk("rifle_riven_mod_veiled", "Rifle Riven Mod (Veiled)", "mod"),
            mk("kitgun_riven_mod_veiled", "Kitgun Riven Mod (Veiled)", "mod"),
            mk("axi_a1_relic", "Axi A1 Relic", "relic")]
    next(i for i in cat if i["slug"] == "axi_a1_relic")["vaulted"] = True
    for slug, top in (("arcane_energize", 5), ("arcane_grace", 5), ("bite", 10), ("primed_flow", 10)):
        next(i for i in cat if i["slug"] == slug)["maxRank"] = top
    book = core.BuyerBook(cat, {"Axi A1": {"Intact": {"Limbo Prime Chassis Blueprint": 2, "Forma Blueprint": 25}},
                                "Lith G1": {"Intact": {"Khora Prime Blueprint": 11}}, "Neo Z3": {}})
    have = {"kullervo_prime_blueprint": 2, "kullervo_prime_neuroptics_blueprint": 1, "arcane_energize": 6,
            "arcane_grace": 3, "flow": 900, "shotgun_riven_mod_veiled": 5, "rifle_riven_mod_veiled": 4,
            "kitgun_riven_mod_veiled": 2, "bite": 3, "primed_flow": 1, "khora_prime_blueprint": 12,
            "khora_prime_neuroptics_blueprint": 1, "limbo_prime_chassis_blueprint": 1, "burston_prime_stock": 4,
            "burston_prime_receiver": 3}
    ranks = {"arcane_energize": {0: 43, 5: 1}, "arcane_grace": {0: 3}, "bite": {0: 1, 10: 2}, "primed_flow": {10: 1}}
    have.update({slug: sum(r.values()) for slug, r in ranks.items()})
    used = {"arcane_energize": 1, "bite": 1, "primed_flow": 1}
    items = {i["slug"]: {"name": core.name_of(i), "tab": core._tab_of(i), "have": have[i["slug"]],
                         "ranks": ranks.get(i["slug"], {}), "equipped": used.get(i["slug"], 0),
                         "in_use": {max(ranks[i["slug"]]): 1} if i["slug"] in used else {},
                         "max_rank": i.get("maxRank")} for i in cat if i["slug"] in have}
    items["cobra_and_crane_prime_set"] = {"name": "Cobra & Crane Prime Set", "tab": "Sets", "have": 1, "complete": 1}
    items["epitaph_set"] = {"name": "Epitaph Set", "tab": "Sets", "have": 1, "complete": 1}
    items["akbolto_prime_set"] = {"name": "Akbolto Prime Set", "tab": "Sets", "have": 3, "complete": 2}
    items["boar_prime_set"] = {"name": "Boar Prime Set", "tab": "Sets", "have": 1, "complete": 0}   # only a built one
    book.own(items, {"Axi A1": 4, "Lith G1": 7, "Neo Z3": 0},
             [{"weapon": "Akarius", "price": 2000}, {"weapon": "Dual Toxocyst", "price": 1500}])
    return book


@pytest.mark.parametrize("message, wants", [
    ("wtb [Arcane Esprit Helmet] pm your offer", []),
    ("WTB[Kullervo Prime Neuroptics] 30PL", [("Kullervo Prime Neuroptics Blueprint", 30)]),
    ("WTB [Kullervo Prime Neuroptlcs] for 3Op", [("Kullervo Prime Neuroptics Blueprint", 30)]),   # misread letters
    ("wtb kullervo prime neuro 25p, kullervo prime bp 10p", [("Kullervo Prime Neuroptics Blueprint", 25),
                                                             ("Kullervo Prime Blueprint", 10)]),
    ("WTB [Kullervo Prime] BP", [("Kullervo Prime Blueprint", None)]),
    ("WTB [Akbolto Prime] [Boar Prime] PMO", [("Akbolto Prime Set", None)]),      # a built Boar can't be traded
    ("WTB any riven [Magistar][Akarius]310 [Verglas]250 [Dual Toxocyst][Nukor]70 PMO",
     [("Akarius riven", 310), ("Dual Toxocyst riven", 70)]),
    ("WTB Lacerten hound riven PMO", []),
    ("WTB Veiled rivens (shotgun, pistol, melee, rifle) full trade = 70p", [("Veiled rivens", None)]),
    ("WTB any unveiled shotgun riven", []),
    ("WTB any Lith/Meso relic x6 for 5/5/6/10", [("Any Lith/Meso relics", None)]),
    ("WTB [Axi A1 Relic] 8p [Neo Z3 Relic]", [("Axi A1 Relic", 8)]),               # (no Neo Z3 left)
    ("WTS [Arcane Energize] 50p WTB [Arcane Grace] x2 45p each", [("Arcane Grace", 45)]),
    ("WTS [Arcane Energize] 50p", []),
    ("WTB go with the flow of trade", []),                                         # 'flow' is just a word there
    ("WTB [Flow]", [("Flow", None)]),
    ("WTB [Primed Flow]", []),                              # not the plain one; your only copy is in a build
    # how people wrote it in game, 2026-12-22
    ("WTB khora neuro and bp 20 p", [("Khora Prime Neuroptics Blueprint", None), ("Khora Prime Blueprint", 20)]),
    ("WTB [Khora Prime Neuroptics] and khora bp 20 p for all", [("Khora Prime Neuroptics Blueprint", None),
                                                               ("Khora Prime Blueprint", 20)]),
    ("wtb burston prime stock and receiver", [("Burston Prime Stock", None), ("Burston Prime Receiver", None)]),
    ("wtb cobra and crane prime set", [("Cobra & Crane Prime Set", None)]),
    ("wtb kullervo p neuro 10p", [("Kullervo Prime Neuroptics Blueprint", 10)]),
    ("WTB Burston prime stock for like 500,000 creds", [("Burston Prime Stock", None)]),
    ("WTB Riven[Magistar]300,[Akarius]280,[Verglas][Torid]200 WTB[Arcane Fury][Arcane Energize][Arcane Aegis]R5 50p",
     [("Akarius riven", 280), ("Arcane Energize R5", 50)]),
    ("WTB[Magistar]/[Akarius]riven mod200p.[Verglas]/[Okina]riven mod150p", [("Akarius riven", 200)]),
    ("WTB any [Akarius] & [Magistar] Riven mod 250  (No matter how bad) ^^", [("Akarius riven", 250)]),
    ("WTB AnyRivenOf [Magistar] 245 [Akarius] 225 [Verglas] 205", [("Akarius riven", 225)]),
    ("wtb akairus riv", [("Akarius riven", None)]),
    ("WTB trash [Torid] [Akarius Prime] [Nami Solo] pmo", [("Akarius riven", None)]),
    ("WTB Spliced [Epitaph] status riv, pm", []),
    ("wtb Rifle Riven 20p", [("Rifle Riven Mod (Veiled)", 20)]),
    ("Wtb veiled Rivens (no zaw or kitgun) - pm type, amount, and price", [("Veiled rivens", None)]),
    ("Wtb arcane energize singles", [("Arcane Energize R0", None)]),
    ("WTB 10 r0 [Arcane Grace] 5p per Arcane 50 total", [("Arcane Grace R0", 5)]),
    ("WTB R5[Arcane Grace] 100p", []),                                             # 3 copies don't make an R5
    ("wtb r10 [Bite] 35p", [("Bite R10", 35)]),
    ("wtb [Bite] (10/10) 35p?", [("Bite R10", 35)]),
    ("wtb [Bite] (max) 35p", [("Bite R10", 35)]),
    ("wtb [Bite] 10 / 10 35p", [("Bite R10", 35)]),
    ("wtb [Bite] (r3) 35p", [("Bite R3", 35)]),
    ("WTB prime junk 1/1/2/3/6=15/25/45/65/100", [("Prime parts (any)", None)]),
    ("Wtb relic Limbo chassis 6:40  all relic limbo 4pl ea", [("Relics with Limbo Prime Chassis, Limbo", None)]),
    ("WTB[Khora][Wukong]relics 6:12  [Aya]x6=15", [("Relics with Khora", None)]),
    ("WTB any relic vaulted Lith/Meso/Neo x6 for 10  axi 15", [("Any vaulted Lith/Meso/Neo/Axi relics", None)]),
    ("WTB any relic Lith/Axi  not limbo", [("Any Lith/Axi relics", None)]),
])
def test_buyer_wants(message, wants):
    assert [(w["name"], w["offer"]) for w in core.buyer_wants(message, _book())] == wants


def _messages(rows):
    return [(when, who, texts[0]) for when, who, texts in core.chat_buy_messages([core._chat_rows(rows)])]


def test_chat_messages_with_misread_times_icons_and_wrapped_rows():
    rows = ["half a message from above", "[22:51] Syruplite@\u2122 : WTB [A]", "[B] 30p",
            "Type /? to view available chat commands.", "122:511 Abelmir EE: WTB x", "[04:1 2] Two%': wtb y",
            "[041 2] ThreeO: wtb z", "NoClockG: WTB q", "[22:59] ~~~~"]
    assert _messages(rows) == [
        ("22:51", "Syruplite", "WTB [A] [B] 30p"), ("22:51", "Abelmir", "WTB x"), ("04:12", "Two", "wtb y"),
        ("04:12", "Three", "wtb z"), ("", "NoClock", "WTB q")]


@pytest.mark.parametrize("read, name", [
    ("Falcon650", "Falcon65"), ("marbleO", "marble"), ("MasonTiG", "MasonTi"), ("kai.leeg\xe4", "kai.lee"),
    ("zzkbolt345K\xe4", "zzkbolt345"), ("Cinnamon-Rollz@\u2022.", "Cinnamon-Rollz"), ("Captainl67 g", "Captain167"),
    ("melonzal 230", "melonza123"), ("TUNASI819200", "TUNAS181920"), ("Rested\u2014on\u2014Zen110", "Rested_on_Zen11"),
    ("walter tangoO", "walter tango"), ("Pomelicious450\u2022.", "Pomelicious45"), ("gazobatora", "gazobator")])
def test_chat_name_drops_the_platform_icon(read, name):
    assert core._chat_name(read) == name


@pytest.mark.parametrize("read, wants", [       # as Windows' reader gave them, 2026-12-22
    ("WTB ANY Rivens for: [AkariusJ250p e [Magistar]300p [Dual Toxocystll OOP", [("Akarius riven", 250),
                                                                               ("Dual Toxocyst riven", 100)]),
    ("WTB[Magistarl/[Akariuslriven mod200p", [("Akarius riven", 200)]),
    ("WTB (Akarius) & [Magistarl Riven mod 1 65 e (No matter how bad)", [("Akarius riven", 165)]),
    ("wtb rl O [Bite] 60p", [("Bite R10", 60)]),
    ("WTB [Bite) rl 0/10 35p", [("Bite R10", 35)]),
    ("Wtb [Arcane Grace] ro 1 Op ea", [("Arcane Grace R0", 10)]),
    ("WTB[Arcane Velocityl[Arcane Energizel[Arcane Steadfast)R5 50p", [("Arcane Energize R5", 50)]),
    ("wtb (Arcane Energize) r5 1 75p", [("Arcane Energize R5", 175)]),
    ("WTB [Khora Prime Neuropticsl 1 oop", [("Khora Prime Neuroptics Blueprint", 100)]),
    ("wtb [Flowl WTS (Boar Cari-critatis]", [("Flow", None)]),
    ("WTB Riven [Torid] [Dual Toxocystj [Burstonl 200, 1AkariusJ tOcucorl i50", [("Dual Toxocyst riven", 200),
                                                                               ("Akarius riven", 150)]),
    ("WTB [Akariusl 4 [Dual Toxocyst) riven modl 50p; [Nukorl riven mod60p", [("Akarius riven", 150),
                                                                             ("Dual Toxocyst riven", 150)]),
])
def test_buyer_wants_as_windows_reads_it(read, wants):
    assert [(w["name"], w["offer"]) for w in core.buyer_wants(read, _book())] == wants


def test_read_buyers_combines_passes_and_split_rows():
    line = lambda n, text, x, y: {"text": text, "pass": n, "words": [(text.split()[0], x, y, 40, 16)]}

    class Reader:
        passes = []

        def read(self, *area, passes):
            self.passes.append(passes)
            return [line(0, "[Arcane Grace] 45p", 300, 101), line(0, "[22:51] BuyerO: WTB", 0, 100),   # one row, two pieces
                    line(0, "[22:51] LostG: WTB [Arcxxx Exxxize]", 0, 130),
                    line(0, "nothing like a time wtb [Bite]", 0, 160),       # looks like Lost's next row in this pass
                    line(1, "[22:51] BuyerO: WTB [Arcane Grace]", 0, 100),
                    line(1, "[22:51] LostG: WTB [Arcane Energize]", 0, 130),
                    line(1, "[22:52] ThirdO: wtb [Bite] 9Op", 0, 161)]
    r = Reader()
    found = core.look_at_chat(r, (0, 0, 800, 300), _book())[1]
    assert [(f["who"], f["name"], f["offer"]) for f in found] == [
        ("Buyer", "Arcane Grace", 45), ("Lost", "Arcane Energize", None), ("Third", "Bite", 90)]
    core.look_at_chat(r, (0, 0, 800, 300), _book())
    assert r.passes[0] == core.CHAT_PASSES and r.passes[1] == core._scaled(core.CHAT_PASSES, core.TEXT_H / 16)


def test_messages_by_the_games_letters():
    """Rows as RqRead gives them: exact names, \x01 where a picture is (the platform's comes after the name)."""
    rows = [(10, "the end of a message whose start is out of view", 300),
            (30, "[13:06] a2.somebody\x01 : WTB [Arcane Grace] 35\x02", 280),
            (50, "[13:06] -Some_One-\x01 : \x01 WTB rivens [Akarius] 150p, [Dual Toxocyst] 150p, [Torid]", 590),
            (70, "[Verglas] 250p", 100),                                          # no room for it on the row above
            (90, "[13:07] XxNobodyxX_\x01 : WTB [Flow]", 200),
            (110, "No online player found with alias 'a2_somebody'", 400),
            (130, "[1 3:07] Third Two: WTS [Bite] WTB [Flow] x2", 300)]
    got = core.messages_in_chat(rows)
    assert got[:3] == [
        ("13:06", "a2.somebody", "WTB [Arcane Grace] 35p"),
        ("13:06", "-Some_One-", "WTB rivens [Akarius] 150p, [Dual Toxocyst] 150p, [Torid] [Verglas] 250p"),
        ("13:07", "XxNobodyxX_", "WTB [Flow]")]

    class Reader:
        looks = 0

        def read_chat(self, *area):
            self.looks += 1
            return rows if self.looks == 1 else []

        def read(self, *area, passes):
            raise AssertionError("no need for Windows' reader")
    r = Reader()
    lines, found, _relics = core.look_at_chat(r, (0, 0, 600, 200), _book())
    assert lines[0] == "[13:06] a2.somebody: WTB [Arcane Grace] 35p"
    mine = [(f["who"], f["name"], f["offer"]) for f in found if f["have"]]
    assert ("-Some_One-", "Akarius riven", 150) in mine and ("XxNobodyxX_", "Flow", None) in mine
    assert not any(who == "XxNobodyxX_" and "riven" in name for who, name, _ in mine)      # that's the one above's
    assert core.look_at_chat(r, (0, 0, 600, 200), _book()) == ([], [], [])      # another tab: nobody, and no slow second try


def test_one_look_at_chat_gives_buyers_and_every_relic_named():
    book = core.BuyerBook([], {"Axi A1": [], "Lith G1": [], "Neo K7": []})
    book.own({}, {"Axi A1": 2}, [])
    rows = [(40, "[13:06] a2.somebody\x01 : WTS [Lith G1 Relic] [Radiant] 5\x02 [Neo", 590),
            (60, "K7 Relic]", 90),                                                # a name over two rows
            (80, "[13:07] Axi A1\x01 : hello", 200),                              # (a player's name isn't a relic)
            (100, "[13:07] Buyer\x01 : WTB [Axi A1 Relic] 10\x02", 300)]
    r = types.SimpleNamespace(read_chat=lambda *a: rows)
    lines, buyers, relics = core.look_at_chat(r, (10, 20, 600, 200), book)
    assert len(lines) == 3 and [(b["who"], b["key"], b["offer"]) for b in buyers if b["have"]] == [("Buyer", "Axi A1", 10)]
    assert [(f["relic"], f["ref"]) for f in relics] == [("Lith G1", "Radiant"), ("Neo K7", None), ("Axi A1", None)]
    x, y, w, h = r.chat_at                                                        # just where its rows are
    assert (x, y) == (10, 26) and x + w == 604 and y + h == 114
    rows.clear()
    assert core.look_at_chat(r, (10, 20, 600, 200), book) == ([], [], []) and r.chat_at is None


def test_a_relic_named_in_chat_over_the_trade_isnt_in_the_trade():
    r, asked = core.ScreenReader(), []
    r.skip = [(0, 0, 50, 50)]
    r._tell = lambda line: asked.append(line) or {"lines": []}
    core.read_trade(r, (100, 100, 400, 300), ["Axi A1"], [], chat_at=(20, 300, 300, 200))
    assert asked[-1].endswith(" -80,200,300,200")                                 # painted over, like our own labels
    core.read_trade(r, (100, 100, 400, 300), ["Axi A1"], [])
    assert "," not in asked[-1].split(core.OCR_PASSES)[1] and r.cover == []


class NamesReader:
    """Reads relic names by their shapes, like ScreenReader.read_names."""

    def __init__(self, *names):
        self.names, self.windows, self.skip = names, 0, []

    def read_names(self, x, y, w, h, known):
        out = []
        for i, name in enumerate(self.names):
            name, _, ref = name.partition("/")
            box = (x + 200 * i, y + 50, 60, 14)
            out.append({"relic": None if name.endswith("?") else name, "ref": ref or None, "box": box, "name_box": (*box[:2], 100, 14),
                        "tier": name.split()[0], "maybe": None, "raw": name})
        return out

    def read(self, *area, passes):
        self.windows += 1
        return []


def test_trade_names_by_the_games_letters_need_no_windows_reader():
    known, memory = ["Lith S1", "Lith S15", "Lith G4", "Axi A1"], []
    r = NamesReader("Lith S15/Radiant", "Lith G4")
    look = lambda: [(f["relic"], f["ref"]) for f in core.read_trade(r, (0, 0, 900, 300), known, memory, limit=None)[1]]
    assert look() == [("Lith S15", "Radiant"), ("Lith G4", None)] and r.windows == 0
    assert core.read_trade(r, (0, 0, 900, 300), known, memory)[0] == ["Lith S15 Relic [Radiant]", "Lith G4 Relic"]
    r.names, r.skip = ("Lith S15", "Lith G4"), [(0, 66, 120, 40)]          # our label lies over [RADIANT] now
    assert look() == [("Lith S15", "Radiant"), ("Lith G4", None)]
    r.names, r.skip = ("Lith S1", "Lith G4"), []                           # another relic there: not a digit lost
    assert look() == [("Lith S1", None), ("Lith G4", None)] and r.windows == 0
    r.names = ("Lith S1", "Lith ?")                                        # not clear in this look: what it was
    assert look() == [("Lith S1", None), ("Lith G4", None)] and r.windows == 0
    r.names = ()                                                           # the window is closed: the slow reader seldom looks
    assert [look() for _ in range(core.NAMES_BLIND)] == [[]] * core.NAMES_BLIND and r.windows == 1
    r = NamesReader()                                                      # it never worked here: every time
    look(), look()
    assert r.windows == 2


def test_the_slow_reader_rests_while_theres_no_trade():
    """Windows' reader takes 2 seconds of CPU a look at the trade window. Where the game's letters can be read it's only asked now and then, also before
    the first trade; but once it finds a relic they don't, it goes on."""
    for can in ("by_shape", "exact"):
        r, slow, there = NamesReader(), [], []
        setattr(r, can, True)
        r.read = lambda *a, passes: slow.append(r.no_names) or list(there)
        look = lambda: [f["relic"] for f in core.read_trade(r, (0, 0, 900, 300), ["Axi A1"], [], limit=None)[1]]
        assert not any(look() for _ in range(200)) and slow == [10, 20, 30, 60, 120, 180]
        there.append("Axi A1 Relic")
        assert [n for n in range(201, 251) if look()] == list(range(240, 251)) and not r.by_shape
        there.clear()
        assert not look() and not look() and slow[-1] == (251 if can == "exact" else 252)          # gone: it rests again if chat's letters are known


def test_prime_parts_in_a_trade_are_read_by_the_games_letters():
    catalogue = [{"slug": s, "tags": t, "i18n": {"en": {"name": n}}} for s, t, n in [
        ("rhino_prime_set", ["prime", "set"], "Rhino Prime Set"), ("rhino_prime_blueprint", ["prime"], "Rhino Prime Blueprint"),
        ("rhino_prime_systems", ["prime"], "Rhino Prime Systems Blueprint"), ("primed_flow", ["prime", "mod"], "Primed Flow"),
        ("ash_prime_blueprint", ["prime"], "Ash Prime Blueprint")]]
    parts = core.part_names(catalogue)
    assert parts == {"Rhino Prime Blueprint": "rhino_prime_blueprint", "Rhino Prime Systems Blueprint": "rhino_prime_systems",
                     "Ash Prime Blueprint": "ash_prime_blueprint"}
    r, told = core.ScreenReader(), []
    names = [["Rhino Prime Systems Blueprint", 300, 82, 180, 35, 480, ""], ["Rhino Prime Blueprint", 40, 103, 170, 14, 210, ""],
             ["Rhino Prime ?", 302, 83, 90, 14, 392, ""], ["Axi A1", 560, 103, 50, 14, 640, ""]]        # (the same one twice: the surest is first)
    r._tell = lambda line: told.append(line) or {"names": names}
    memory, area = [], (100, 200, 800, 300)
    look = lambda: core.read_trade(r, area, {"Axi A1": []}, memory, limit=None, parts=parts)[1]
    found = look()
    assert told[0] == "names Axi A1;Ash Prime Blueprint;Rhino Prime Blueprint;Rhino Prime Systems Blueprint"
    assert {(f["relic"], f.get("slug")) for f in found} == {
        ("Rhino Prime Blueprint", "rhino_prime_blueprint"), ("Rhino Prime Systems Blueprint", "rhino_prime_systems"), ("Axi A1", None)}
    sets = core.set_parts(catalogue)
    assert core.full_sets(found, sets) == {"rhino_prime_set": ["rhino_prime_blueprint", "rhino_prime_systems"]}
    names[0][0], names[2:3] = "Rhino Prime ?", []                          # not clear in this look: what it was, without Windows' reader
    assert {(f["relic"], f.get("slug")) for f in look()} == {(f["relic"], f.get("slug")) for f in found}
    names[1][2] += 400                                                     # on the other side of the trade: no full set
    assert not core.full_sets(look(), sets)
    assert not core.full_sets([f for f in found if f["relic"] != "Rhino Prime Blueprint"], sets)


def test_no_labels_while_the_game_asks_to_accept_the_trade():
    r, known, memory = NamesReader("Lith S15", "Lith G4"), ["Lith S15", "Lith G4", "Axi A1"], []
    look = lambda: [(f["relic"], bool(f["box"])) for f in core.read_trade(r, (0, 0, 900, 300), known, memory, limit=None)[1]]
    trade = look()
    assert trade == [("Lith S15", True), ("Lith G4", True)]
    r.names, r.asking = ("Lith G4",), True
    assert look() == look() == [("Lith S15", False), ("Lith G4", False)]      # the trade is still what it was, without labels
    r.names, r.asking = ("Lith S15", "Lith G4"), False                        # Cancel
    assert look() == trade
    slot = lambda x, y: {"box": (x, y, 60, 14), "name_box": (x, y, 100, 14)}
    assert core._in_a_text([slot(100, 50), slot(102, 75)])                    # lines of a text, in any language
    assert not core._in_a_text([slot(100, 50), slot(300, 50), slot(100, 268)])


def test_relic_screens_arent_taken_for_chat(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    r = NamesReader("Axi A1")
    r.read = lambda *a, passes: setattr(r, "windows", r.windows + 1) or list(chat)
    chat = ["Axi A1 Relic"]
    core.read_trade(r, (0, 0, 900, 300), ["Axi A1"], [])
    look = lambda: core.look_at_chat(r, (0, 0, 600, 200), core.BuyerBook([], {"Axi A1": []}))
    assert [look() for _ in range(10)] == [([], [], [])] * 10 and r.windows == 1
    chat = ["[22:51] Somebody: WTS [Axi A1 Relic]"]                        # chat after all, of a size only Windows' reader reads
    assert sum(bool(look()[2]) for _ in range(10)) == 1
    clock[0] += core.NAMES_KEEP + 1
    assert look()[2]


def test_chat_thats_closed_when_trade_watch_starts():
    """The window says chat was read exactly before (watch_exact), so the reader starts with that and nothing else."""
    r = core.ScreenReader()
    r.exact = True
    r._tell = lambda line: {"tab": "", "chat": []}
    assert core.look_at_chat(r, (0, 0, 600, 200), _book()) == ([], [], []) and r.blind == 1


def test_the_slow_reader_rests_while_chat_is_closed():
    """Windows' reader takes seconds of CPU a look: with chat closed for long it gets a try now and then, on Trade Watch and on Relic Runs."""
    for look in (lambda r: core.look_at_chat(r, (0, 0, 600, 200), _book()), lambda r: core.look_at_recruiting(r, (0, 0, 600, 200))):
        r, slow = core.ScreenReader(), []
        r.exact = True
        r._tell = lambda line: {"tab": "", "chat": []}
        r.read = lambda *a, passes: slow.append(r.blind) or []
        for _ in range(300):
            look(r)
        assert slow == [60, 70, 80, 90, 100, 110, 120, 180, 240, 300]


def test_relic_runs_reads_chat_of_another_size_every_look():
    r = core.ScreenReader()
    r.exact, r.blind = True, core.CHAT_BLIND - 1
    r._tell = lambda line: {"tab": "", "chat": []}
    r.read = lambda *a, passes: ["[13:00] Ann: H [Axi A1 Relic] rad 2/4", "SEND MESSAGE TO RECRUITING"]
    assert core.look_at_recruiting(r, (0, 0, 500, 300)) and core.look_at_recruiting(r, (0, 0, 500, 300))


def test_read_names_teaches_a_new_helper_the_relics():
    r, asked, knows = core.ScreenReader(), [], []

    def tell(line):
        asked.append(line)
        if line.startswith("names "):
            knows.append(line)
            return {"ok": True}
        return {"names": [["Lith G4", 300, 90, 58, 14, 402, ""], ["Neo ?", 10, 91, 40, 14, 120, "Radiant"]] if knows else None}
    r._tell = tell
    found = r.read_names(100, 200, 500, 300, {"Lith G4": [], "Axi A1": []})
    assert asked == ["names Axi A1;Lith G4", "100 200 500 300 r"]
    assert [(f["relic"], f["tier"], f["ref"], f["box"], f["name_box"]) for f in found] == [
        (None, "Neo", "Radiant", (110, 291, 40, 14), (110, 291, 110, 14)), ("Lith G4", "Lith", None, (400, 290, 58, 14), (400, 290, 102, 14))]
    r.read_names(100, 200, 500, 300, {"Lith G4": [], "Axi A1": []})
    assert len(asked) == 3                                                 # told once
    knows.clear()                                                          # the helper was started again
    assert len(r.read_names(100, 200, 500, 300, {"Lith G4": [], "Axi A1": []})) == 2 and len(knows) == 1


def _ranked_items():
    item = lambda slug, name, tag, top: {"slug": slug, "gameRef": f"/Lotus/{slug}", "tags": [tag], "maxRank": top, "i18n": {"en": {"name": name}}}
    return [item("hit_and_run", "Hit And Run", "mod", 3), item("blood_rush", "Blood Rush", "mod", 10), item("arcane_grace", "Arcane Grace", "arcane_enhancement", 5),
            item("rifle_riven_mod_(veiled)", "Rifle Riven Mod", "mod", 8), item("rhino_prime_set", "Rhino Prime Set", "set", None)]


def test_mods_and_arcanes_to_look_for_in_a_trade(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "EFFECTS_FILE", str(tmp_path / "effects.json"))
    assert core.ranked_names(_ranked_items()) == {
        "Hit And Run*3": ("Hit And Run", "hit_and_run", 3, "Mod"), "Blood Rush*10": ("Blood Rush", "blood_rush", 10, "Mod"),
        "Arcane Grace*5a": ("Arcane Grace", "arcane_grace", 5, "Arcane")}
    was = core.effects_at()
    core._write_json(core.EFFECTS_FILE, {"ts": 1, "items": {"/Lotus/hit_and_run": ["Hit and Run", ["x"]], "/Lotus/blood_rush": ["Blood Rush", ["x"]]},
                                         "cards": {"/Lotus/blood_rush": ["Rare", "Madurai", 4, 10, "MELEE", "", None]}})
    assert core.effects_at() != was                                          # the game's own spelling, and what they drain at R0
    assert core.ranked_names(_ranked_items()) == {
        "Hit and Run*3": ("Hit And Run", "hit_and_run", 3, "Mod"), "Blood Rush*10/4": ("Blood Rush", "blood_rush", 10, "Mod"),
        "Arcane Grace*5a": ("Arcane Grace", "arcane_grace", 5, "Arcane")}


def test_read_names_finds_mods_and_arcanes_with_their_rank():
    r, asked = core.ScreenReader(), []
    ranked = {"Hit and Run*3": ("Hit And Run", "hit_and_run", 3, "Mod"), "Arcane Grace*5a": ("Arcane Grace", "arcane_grace", 5, "Arcane")}
    r._tell = lambda line: asked.append(line) or ({"ok": True} if line.startswith("names ") else {"names": [
        ["Rhino Prime Blueprint", 700, 410, 90, 30, 790, ""], ["Hit and Run", 500, 780, 76, 51, 576, "3"],
        ["Arcane Grace", 420, 398, 120, 49, 540, "-1"], ["Hit and Run", 100, 318, 76, 51, 176, "0"]]})
    parts = {"Rhino Prime Blueprint": "rhino_prime_blueprint"}
    lines, found = core.read_trade(r, (0, 0, 1900, 1000), ["Axi A1"], [], None, parts=parts, ranked=ranked)
    assert asked[0] == "names Axi A1;Rhino Prime Blueprint;Arcane Grace*5a;Hit and Run*3"
    assert [(f["relic"], f["slug"], f.get("rank"), f.get("top")) for f in found] == [                  # one side of the trade after the other
        ("Hit And Run", "hit_and_run", 0, 3), ("Arcane Grace", "arcane_grace", None, 5), ("Rhino Prime Blueprint", "rhino_prime_blueprint", None, None),
        ("Hit And Run", "hit_and_run", 3, 3)]
    assert lines == ["Hit And Run R0", "Arcane Grace R?", "Rhino Prime Blueprint", "Hit And Run R3"]
    assert core._same_side(found[0], found[2]) and not core._same_side(found[0], found[3]) and not core.full_sets(found, {})


def test_a_mod_is_worth_the_price_at_its_rank():
    cache = {"blood_rush": {"steady": 8, "n_steady": 90, "max": {"steady": 45, "n_steady": 2}}}
    rush, grace = core.part_report(["blood_rush", "arcane_grace"], _ranked_items(), {}, cache, "sell", {"blood_rush": 4})
    assert [core.rank_price(rush, k) for k in (0, 3, 10, None)] == [(8, False), (None, False), (45, True), (None, False)]
    assert (rush["qty"], rush["max_rank"]) == (4, 10) and core.rank_price(grace, 5)[0] is None


def test_name_font_has_every_letter_of_a_relic_or_part_name():
    import base64
    import zlib
    d, i, letters = zlib.decompress(base64.b64decode(core.NAME_FONT), -15), 0, ""
    while i < len(d):
        letters += chr(d[i])
        i += 6 + (d[i + 4] * d[i + 5] + 7) // 8
    assert i == len(d) and set("LithMesoNeoAxiRequiemVanguardRelic[RADIANTFLAWLESSEXCEPTIONALINTACT]&'()-" + string.ascii_letters + string.digits) <= set(letters)
    source = core._helper_parts()[1]
    assert core.NAME_FONT in base64.b64decode(source).decode()


class TabReader:
    """Chat with a box to type in that says which tab is open."""
    rows = [(30, "[13:06] a2.somebody\x01 : WTB [Arcane Grace] 35\x02", 280)]

    def __init__(self, tab):
        self.says, self.looks = tab, 0

    def read_tab(self, *area):
        return self.says

    def read_chat(self, *area):
        self.looks += 1
        return self.rows

    def read(self, *area, passes):
        self.looks += 1
        return ["Bob: WTS [Axi A1 Relic]"]


def test_chat_is_only_read_on_the_trade_tab(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    r = TabReader("trade")
    look = lambda: bool(core.look_at_chat(r, (0, 0, 600, 200), _book())[0])
    assert look()
    r.says = "other"                                       # clan chat: not even looked at
    looks = r.looks
    assert not look() and r.looks == looks and r.tab == "other"
    assert r.chat_at == (0, 0, 600, 200)                   # (it's open, though: what lies under it isn't the trade)
    assert core.read_trade(r, (0, 0, 600, 200), ["Axi A1"], [])[1]        # the trade window has no tabs
    r.says = ""                                            # typing there: still that tab, for a while
    assert not look()
    clock[0] += core.TAB_KEEP + 1
    assert look()
    r.says = "trade"
    assert look() and r.tab == "trade"
    r.says = ""                                            # typing in trade chat
    clock[0] += 1000
    assert look() and r.tab == "trade"
    r.says, r.looks = "private", 0                         # a player's: the relics in it, but no buyers
    r.rows = [(30, "[13:06] a2.somebody\x01 : [Axi A1 Relic] if u want those, wtb [Arcane Grace]", 280)]
    book = core.BuyerBook([], {"Axi A1": []})
    lines, buyers, relics = core.look_at_chat(r, (0, 0, 600, 200), book)
    assert len(lines) == 1 and buyers is None and [f["relic"] for f in relics] == ["Axi A1"]
    r.says = ""                                            # typing an answer: still theirs
    assert core.look_at_chat(r, (0, 0, 600, 200), book)[1] is None
    r = TabReader("")                                      # it never said: read what's there
    assert look()


def test_prime_parts_in_a_private_message():
    mk = lambda slug, name, ducats, *tags: {"slug": slug, "ducats": ducats, "tags": list(tags), "i18n": {"en": {"name": name}}}
    cat = [mk("ash_prime_set", "Ash Prime Set", None, "warframe", "prime", "set"),
           mk("ash_prime_systems_blueprint", "Ash Prime Systems Blueprint", 100, "warframe", "prime", "blueprint"),
           mk("cernos_prime_grip", "Cernos Prime Grip", 45, "weapon", "prime", "component"),
           mk("primed_flow", "Primed Flow", None, "mod")]
    book = core.BuyerBook(cat, {"Axi A1": []})
    named = lambda text: [f["slug"] for f in core._parts_in([("13:06", "Somebody", text)], book)]
    assert named("[Ash Prime Systems] if u want those") == ["ash_prime_systems_blueprint"]
    assert named("wts [Cernos Prime Grip] 5p, wtb [Primed Flow]") == ["cernos_prime_grip"]           # bought or sold, no mods
    assert named("or [Ash Prime] for 60p") == named("the ash prime set?") == ["ash_prime_set"]
    assert named("thanks ash, brb") == [] and named("[Axi A1 Relic] is all") == []

    cache = {"ash_prime_systems_blueprint": {"steady": 31.0, "n_steady": 50, "steady_ts": time.time()}}
    part, whole = core.part_report(["ash_prime_systems_blueprint", "ash_prime_set", "gone"], cat, {}, cache, "steady",
                                   {"ash_prime_systems_blueprint": 2})
    assert (part["relic"], part["price"], part["qty"], part["ducats"], part["set"]) == ("Ash Prime Systems Blueprint", 31.0, 2, 100, False)
    assert whole["set"] and whole["price"] is None and whole["known"]


def test_chat_tab_at_another_size_from_windows_reader():
    class Reader:
        lines = []

        def read(self, *area, passes):
            return self.lines
    r = Reader()

    def look(*lines):
        r.lines = list(lines)
        return bool(core.look_at_chat(r, (0, 0, 600, 200), _book())[0])
    wtb = "[22:51] Somebody: WTB [Arcane Grace] 45p"
    assert look(wtb, "V SEND MESSAGE TO TRAOING") and not look(wtb, "SEND MESSAGE TO CLAN")
    assert not look(wtb)                                   # typing there
    assert look(wtb, "SEND MESSAGE TO TRADING")
    assert look(wtb, "[22:52] Other: SEND MESSAGE TO ME")  # someone's words, not the box


def test_the_tab_is_looked_for_around_the_picked_area_too(data_dir):
    r, asked = core.ScreenReader(), []
    r._ask = lambda *a: asked.append(a) or {"tab": "other"}
    assert r.read_tab(24, 397, 1308, 500) == "other"
    assert asked == [(24, 397 - core.TAB_AROUND, 1308, 500 + 2 * core.TAB_AROUND, "b")]
    assert not os.path.exists(core.CHAT_BOX_FILE)
    r._ask = lambda *a: {"tab": "trade", "box": "50 540 1,2,4;9,3,6"}      # it saw the text box: on screen that's here
    assert r.read_tab(24, 397, 1308, 500) == "trade"
    with open(core.CHAT_BOX_FILE, encoding="utf-8") as f:
        assert f.read() == f"74 {397 - core.TAB_AROUND + 540} 1,2,4;9,3,6"
    r._ask = lambda *a: {"tab": "", "box": ""}                             # typing there: it stays where it was
    os.remove(core.CHAT_BOX_FILE)
    assert r.read_tab(24, 397, 1308, 500) == "" and not os.path.exists(core.CHAT_BOX_FILE)


def test_buyers_things_you_dont_have_and_rivens_in_a_build():
    book = _book()
    book.add_weapons(["Torid", "Kuva Bramma", "Braton Prime", "Akarius"])
    names = lambda text: [(w["name"], bool(w["have"])) for w in core.buyer_wants(text, book, missing=True)]
    assert names("WTB rivens [Akarius] [Torid] [Bramma]") == [("Akarius riven", True), ("Torid riven", False),
                                                              ("Bramma riven", False)]
    assert [w["name"] for w in core.buyer_wants("WTB rivens [Akarius] [Torid]", book)] == ["Akarius riven"]
    mine = {"weapon": "Torid", "name": "Torid Visi-can", "price": None, "pos": [], "neg": []}
    book.own({}, {}, [{**mine, "equipped": True}])                          # in a build: not for sale
    assert names("WTB riven [Torid]") == [("Torid riven", False)]
    book.own({}, {}, [{**mine, "equipped": True, "price": 90}])             # unless you list it
    assert names("WTB riven [Torid]") == [("Torid riven", True)]


def test_buyers_filters_and_one_line_of_wants():
    want = lambda name, group, have=1, kind="item": {"name": name, "group": group, "have": have, "kind": kind}
    torid, flow = want("Torid riven", "rivens", kind="riven"), want("Primed Flow R10", "mods")
    ok = core.want_passes
    assert core.filter_words(" Rivens, primed  flow;,") == ["rivens", "primed flow"]
    assert ok(torid, "Bob") and not ok(torid, "Bob", off=["rivens"]) and ok(flow, "Bob", off=["rivens"])
    assert ok(torid, "Bob", only=["riven"]) and not ok(flow, "Bob", only=["riven"])
    assert not ok(flow, "Bob", hide=["primed flow"]) and ok(flow, "Bob", hide=["low"])     # words from their start
    assert not ok(flow, "Bob", hide=["bob"]) and ok(flow, "Bobby", hide=["bob"])           # a buyer's whole name
    sobek = want("Sobek riven", "rivens", kind="riven")
    assert core.wants_text([torid, flow, sobek]) == "Torid, Sobek rivens, Primed Flow R10"
    none = [want(f"{w} riven", "rivens", 0, "riven") for w in ("A", "B", "C", "D", "E", "F")]
    assert core.wants_text([torid] + none) == "Torid riven"                         # (the others: missing_text)
    assert core.wants_text(none) == "A, B, C, D rivens  (+2 more)"


def test_buyers_names_what_you_dont_have_as_far_as_it_fits():
    text = lambda room, *names: core.missing_text(names, lambda t: len(t) <= room)
    assert text(40, "Hammer Shot") == ", Hammer Shot x0"
    assert text(40, "Hammer Shot", "Bite") == ", Hammer Shot x0, Bite x0"
    assert text(25, "Hammer Shot", "Bite", "Maul", "Flow") == ", Hammer Shot x0 +3"
    assert text(14, "Hammer Shot", "Bite") == ", Hammer S… +1" and text(14, "Hammer Shot") == ", Hammer Shot…"
    assert text(5, "Hammer Shot", "Bite") == " +2"                           # no room for a name


@pytest.mark.parametrize("message, wants", [                                   # from three more screenshots
    ("wtb [Bite] [Flow] 55 p total", [("Bite", None, "55p for 2"), ("Flow", None, "55p for 2")]),
    ("wtb [Bite], [Flow] and [Primed Flow] 90p for all", [("Bite", None, "90p for 3"), ("Flow", None, "90p for 3")]),   # (the Primed Flow is in a build)
    ("wtb [Bite] [Flow] 10P each", [("Bite", 10, ""), ("Flow", 10, "")]),
    ("WTB [Khora Prime] Neuro/Bp 20P", [("Khora Prime Neuroptics Blueprint", 20, ""), ("Khora Prime Blueprint", 20, "")]),
    ("wtb[Rifle Riven Mod] 15P torid 150 WTB[Akarius] trash 110 wtb[Shotgun Riven Mod (Veiled) 6/20 Kitgun Riven Mod (Veiled)6/15p",
     [("Rifle Riven Mod (Veiled)", 15, ""), ("Akarius riven", 110, ""), ("Shotgun Riven Mod (Veiled)", None, "6 for 20p"),
      ("Kitgun Riven Mod (Veiled)", None, "6 for 15p")]),
    ("WTB-Veiled Rivens [Rifle Riven Mod]x6=35p [Shotgun Riven Mod]x6=30p",          # those two, not every veiled one
     [("Rifle Riven Mod (Veiled)", None, "6 for 35p"), ("Shotgun Riven Mod (Veiled)", None, "6 for 30p")]),
    ("WTB RIVENS FOR [Magistar] 31O {Dual Toxocyst }{Akarius} 16O", [("Dual Toxocyst riven", 160, ""), ("Akarius riven", 160, "")]),
    ("WTB prime WARFRAME junk (only warframe NOT WEAPONS) - 15/25 =2p each; 45 =3p each - 6 warframe parts per trade",
     [("Prime warframe parts (any)", None, "")]),
    ("WTS>>[Boar Pura-coritio]>>PMO>>WTB>[Bite]>PMO", [("Bite", None, "")]),
])
def test_buyer_wants_as_people_write_it(message, wants):
    book = _book()
    got = core.buyer_wants(message, book)
    assert [(w["name"], w["offer"], w["deal"]) for w in got] == wants
    if "WARFRAME" in message:
        assert got[0]["have"] == 2 + 1 + 12 + 1 and got[0]["group"] == "parts"      # Kullervo's and Khora's, no stocks


def test_a_warframe_means_its_prime_but_a_weapon_doesnt():
    mk = lambda slug, name, *tags: {"slug": slug, "tags": list(tags), "i18n": {"en": {"name": name}}}
    cat = [mk(f"{f}_prime_{p}", f"{f.title()} Prime {n}", "warframe", "prime", t) for f in ("titania", "ember", "ash")
           for p, n, t in (("set", "Set", "set"), ("blueprint", "Blueprint", "blueprint"),
                           ("systems_blueprint", "Systems Blueprint", "blueprint"))]
    cat += [mk("cernos_prime_set", "Cernos Prime Set", "weapon", "prime", "set"),
            mk("cernos_prime_blueprint", "Cernos Prime Blueprint", "weapon", "prime", "blueprint"),
            mk("cernos_prime_grip", "Cernos Prime Grip", "weapon", "prime", "component"),
            mk("spellbound_harvest", "Spellbound Harvest", "mod", "warframe", "augment", "titania")]
    book = core.BuyerBook(cat, {})
    book.own({i["slug"]: {"name": core.name_of(i), "tab": core._tab_of(i), "have": 2, "complete": 1, "ranks": {}}
              for i in cat}, {}, [])
    book.add_weapons(["Cernos"])
    wants = lambda text: [w["name"].replace(" Prime", "*") for w in core.buyer_wants(text, book, missing=True)]
    assert wants("wtb [Titania] bp 10p") == ["Titania* Blueprint"] and wants("WTB [Titania] systems") == ["Titania* Systems Blueprint"]
    assert wants("wtb [Titania] 60p") == wants("WTB titania pmo") == wants("wtb [Titania Prime]") == ["Titania* Set"]
    assert wants("wtb titania and ember") == wants("wtb titania+ember") == ["Titania* Set", "Ember* Set"]
    assert wants("wtb [Ash]") == ["Ash* Set"] and wants("wtb ash") == []                 # (three letters: only as a link)
    assert wants("wtb [Titania] skin") == wants("wtb [Titania] deluxe skin") == wants("wtb build tips for ember") == []
    assert wants("wtb [Titania] augment") == wants("wtb titania 4th aug") == ["Spellbound Harvest"]
    assert wants("WTB riven +ember -zoom") == []
    assert wants("wtb [Cernos] bp") == [] and wants("wtb [Cernos] riven") == ["Cernos riven"]
    assert wants("wtb [Cernos Prime] bp") == ["Cernos* Blueprint"] and wants("WTB CERNOS GRIP") == ["Cernos* Grip"]


def test_buyers_wanting_an_r5_match_arcanes_you_can_rank_up():
    book = _book()                                        # Energize: 43 at R0 and one R5 in a build, Grace: 3 at R0
    assert book.copies("arcane_energize", 5) == (0, 2, {0: 43}) and book.copies("arcane_energize", "max")[:2] == (0, 2)
    assert book.copies("arcane_energize", 0)[:2] == (43, 0)
    assert book.rank_note("arcane_energize", 5) == "none at R5 yet, rank one up first (43\u00d7 R0 make 2)"
    assert book.copies("arcane_grace", 5)[:2] == (0, 0) and book.copies("arcane_grace", 1)[:2] == (0, 1)
    assert book.rank_note("arcane_grace", "max") == "none at R5 yet, and 3\u00d7 R0 isn't enough to make one"
    assert book.rank_note("arcane_grace", 0) == book.rank_note("arcane_grace", None) == ""
    row = {"name": "Arcane Grace", "tab": "Arcanes", "equipped": 0, "max_rank": 5}
    for ranks, rank, want in (({4: 1, 0: 6}, 5, (0, 1)), ({4: 1, 0: 5}, 5, (0, 0)), ({4: 1, 0: 27}, 5, (0, 2)), ({0: 20}, 5, (0, 0)),
                              ({5: 1, 0: 21}, 5, (1, 1)), ({3: 2, 0: 12}, 5, (0, 1)), ({3: 1}, 3, (1, 0)), ({5: 3}, 3, (0, 0))):
        book.own({"arcane_grace": {**row, "ranks": ranks, "have": sum(ranks.values())}}, {}, [])
        assert book.copies("arcane_grace", rank)[:2] == want, (ranks, rank)
    assert book.copies("arcane_grace", None) == (3, 0, {})
    for ranks, rank, only in (({0: 1}, None, True), ({0: 2}, None, False), ({0: 30}, 5, False), ({5: 1, 0: 12}, 5, True),
                              ({5: 1, 0: 12}, 0, False), ({5: 1, 0: 12}, None, False), ({5: 1, 0: 21}, 5, False), ({5: 2}, 5, False),
                              ({3: 1, 5: 1}, 3, False)):
        book.own({"arcane_grace": {**row, "ranks": ranks, "have": sum(ranks.values())}}, {}, [])
        assert book.only_copy("arcane_grace", rank) is only, (ranks, rank)
    book.own({"bite": {"name": "Bite", "tab": "Mods", "equipped": 0, "max_rank": 10, "ranks": {0: 2, 3: 1}, "have": 3}}, {}, [])
    assert book.copies("bite", "max")[:2] == (0, 3)       # a mod only takes Endo
    assert book.rank_note("bite", "max") == "none at R10 yet, rank one up first (2\u00d7 R0, 1\u00d7 R3)"


def test_a_weapons_name_cut_short_before_riven():
    book = _book()
    book.add_weapons(["Magistar", "Magnus", "Okina", "Akarius", "Dual Toxocyst", "Dual Ichor"])
    wants = lambda text: [w["name"] for w in core.buyer_wants(text, book, missing=True)]
    assert wants("wtb magi riven pmo") == ["Magistar riven"] and wants("wtb okin riv") == ["Okina riven"]
    assert wants("wtb dual riven") == wants("wtb any good riven") == []


def test_a_price_with_something_over_it_is_no_price():
    text = lambda t: core.messages_in_chat([(10, f"[14:37] Someone\x01 : {t}", 600)])[0][2]
    assert text("WTB [Bite] 25\x03p; [Flow] 60p") == "WTB [Bite] ? p; [Flow] 60p"
    assert text("WTB [Bite] \x0350\x02 [Flow] 60\x02") == "WTB [Bite] ? p [Flow] 60p"
    assert text("WTB \x01 50p [Bite] \x01") == "WTB 50p [Bite]"
    assert [(w["name"], w["offer"]) for w in core.buyer_wants("WTB [Bite] ? p; [Flow] 60p", _book())] == [("Bite", None), ("Flow", 60)]


def test_a_link_split_over_two_rows():
    rows = [(10, "[14:37] Someone\x01 : WTS [Rage] >>PMO>>WTB>[Primed", 600), (30, "Flow]>PMO", 82),
            (50, "[14:37] Pictora\x01 : WTB [Bite]", 1200), (70, "[14:37] Third-One\x01 : WTB prime junk - 6", 1140),
            (90, "parts per trade", 175), (110, "\x01\x01", 1295)]                    # (something drawn beside chat)
    assert [text for _, _, text in core.messages_in_chat(rows)] == [
        "WTS [Rage] >>PMO>>WTB>[Primed Flow]>PMO", "WTB [Bite]", "WTB prime junk - 6 parts per trade"]


def test_a_name_with_no_in_front_isnt_wanted():
    book = core.BuyerBook([], {})
    book.own({}, {}, [{"weapon": w, "price": None} for w in ("Sobek", "Ocucor", "Torid")])
    wants = lambda text: [w["name"] for w in core.buyer_wants(text, book)]
    assert wants("WTB GOD rivens ! NO incarnons_NO Sobeks_NO Ocucors_NO Acceltra") == []
    assert wants("WTB [Torid] riven, not [Sobek]") == ["Torid riven"]
    for text in ("WTB Sobek riven no trash", "WTB [Sobek] riven NO Ocucor", "WTB casino [Sobek] riven",
                 "WTB riven no trash_[Sobek] 50p", "WTB [Sobek] rivens no rolls"):
        assert wants(text) == ["Sobek riven"], text


@pytest.mark.parametrize("message, wants", [
    ("[Kullervo Prime] no [Khora Prime][Akbolto Prime]", ["Kullervo Prime Set"]),
    ("[Kullervo Prime] not Khora Prime, Akbolto Prime or Boar Prime", ["Kullervo Prime Set"]),
    ("[Kullervo Prime] but no [Something Else][Khora Prime][What Is This][Akbolto Prime]", ["Kullervo Prime Set"]),
    ("[Kullervo Prime] no [Khora], also [Akbolto Prime]", ["Kullervo Prime Set", "Akbolto Prime Set"]),
    ("[Kullervo Prime] no [Khora], [Akbolto Prime] 60p", ["Kullervo Prime Set", "Akbolto Prime Set"]),
    ("[Kullervo Prime] no [Khora] WTB [Akbolto Prime]", ["Kullervo Prime Set", "Akbolto Prime Set"]),
    ("[Kullervo Prime] no lowballs, [Khora Prime] 60p", ["Kullervo Prime Set", "Khora Prime Set"]),
    ("[Kullervo Prime] dont need bp or neuro", ["Kullervo Prime Set"]),
    ("no [Axi A1 Relic][Axi A1 Relic]", [])])
def test_no_goes_for_the_whole_list(message, wants):
    assert [w["name"] for w in core.buyer_wants(f"WTB {message}", _book(), missing=True)] == wants


def test_a_message_full_of_brackets_doesnt_keep_it_busy():
    """It read '[]' two ways, so each one more took twice as long: with 40 the app stood still for good."""
    began = time.perf_counter()
    for text in ("[]" * 40 + "x [Bite] 10p", "[ ]" * 40 + "x [Bite] 10p", "(sets) and " * 40 + "x [Bite] 10p", "[" * 200 + "x [Bite] 10p"):
        core.buyer_wants("WTB rivens no [Bite]" + text, _book())
    assert time.perf_counter() - began < 5
    between = lambda t: bool(core._NO_ON.fullmatch(t))
    assert all(map(between, ("", " ", "][", "] [Something Else] [", ", ", " and ", " Prime, ", "] or [", "[]", " rivens (any), ")))
    assert not any(map(between, ("x", " also ", " 60p, ", "] WTB [", "[] x", "primed", " android ")))


def test_rev_is_revenant():
    mk = lambda name, *tags: {"slug": name.lower().replace(" ", "_"), "tags": list(tags), "i18n": {"en": {"name": name}}}
    book = core.BuyerBook([mk(f"{x} Prime {part}", "prime", "warframe", part.lower()) for x in ("Volt", "Revenant")
                           for part in ("Set", "Blueprint")] + [mk("Reverb", "mod")], {})
    wants = lambda text: [w["name"] for w in core.buyer_wants(text, book, missing=True)]
    assert wants("Wtb Volt BP, Rev BP") == ["Volt Prime Blueprint", "Revenant Prime Blueprint"]
    assert wants("Wtb [Volt Prime] + BP, Rev BP")[-1] == "Revenant Prime Blueprint"
    assert wants("WTB rev prime set") == ["Revenant Prime Set"] and wants("WTB [Reverb]") == ["Reverb"]
    assert wants("WTB stuff, rev your engines") == []


def test_no_in_a_message_about_relics():
    mk = lambda name, *tags: {"slug": name.lower().replace(" ", "_"), "tags": list(tags), "i18n": {"en": {"name": name}}}
    cat = [mk(f"{x} Prime Set", "prime", "set", "warframe") for x in ("Gauss", "Xaku", "Lavos")]
    cat += [{**mk(f"Axi {x}1 Relic", "relic"), "vaulted": x != "N"} for x in "GXKN"]
    held = {"G": "Gauss", "X": "Xaku", "K": "Khora", "N": "Nova"}
    book = core.BuyerBook(cat, {f"Axi {x}1": {"Intact": {f"{f} Prime Blueprint": 11}} for x, f in held.items()})
    wants = lambda text: [(w["name"], w["deal"], w["detail"]) for w in core.buyer_wants(f"WTB {text}", book, missing=True)]
    lines = ["VAULT relics 6:12 but no [Gauss][Xaku][Lavos] per rad +1p each", "vaulted relics 6:12 no Gauss, Xaku",
             "any vault relics except [Gauss Prime] and [Xaku Prime] 6:12"]
    assert all(wants(text) == [] for text in lines)                          # none of their relics: not the sets instead
    book.own({}, {f"Axi {x}1": 8 for x in held}, [])
    for text in lines:
        assert wants(text) == [("Any vaulted relics", "6 for 12p", "Axi K1 x8")], text
    assert wants("any relics no [Gauss], also [Khora] relics") == [("Relics with Khora", "", "Axi K1 x8")]


def test_offer_ranks():
    rank = core.offer_rank
    assert [rank(p, 24, 24) for p in (20, 24, 26, 27, 30)] == ["Bad", "OK", "OK", "Good", "Great"]
    assert rank(5, 3, 3) == "Good" and rank(5, 3, 3, 6) == "Great"           # 6 for 30p, worth 18p
    # it depends on which one they mean: ranked against the most, and bad only if it's under the least too
    assert rank(60, 40, 50) == "Good" and rank(60, 40, 90) == "" and rank(30, 40, 90) == "Bad"
    assert rank(60, 40, None) == rank(60, None, None) == "" and rank(30, 40, None) == "Bad"


def test_price_for_each_or_for_everything():
    for text in ("WTB [A] and [B] offering 60pl for each", "WTB [A][B] 60p each", "WTB [A][B] 60p/ea", "WTB [A] [B] 60 a piece",
                 "WTB [A][B] each 60p", "WTB [A][B] 60plat per"):
        assert core.price_each(text, 60) and not core.price_unclear(text, 60, 2), text
    for text in ("WTB [A][B] 60p", "WTB [A][B] 160p each", "WTB [A][B] 60p easy"):
        assert not core.price_each(text, 60), text
    unclear = core.price_unclear
    assert not unclear("WTB [Lavos Prime] set 60p", 60, 1)
    assert unclear("WTB [A][B] 60p", 60, 2) and not unclear("WTB [A][B] 60p each", 60, 2) and \
        not unclear("WTB [A] 60p [B] 60p", 60, 2)
    # one of two names not made out, or a part the reader takes for its set's: still a price for both
    for text in ("WTB Valkyr prime chasis and valkyr prime system 60p", "WTB [Kullervo Prime Systems] And BP 60p For Both!!!",
                 "WTB [A] r5 and [B] 60p", "WTB 10 R0 [A] 60p", "WTB [A] 60p both"):
        assert unclear(text, 60, 1), text
    for text in ("WTB [A] 10p and [B] 60p", "WTB [A] and [B] 60p ea", "WTB [Cobra & Crane Prime] 60p", "WTS [C] and [D] WTB [A] 60p",
                 "WTB [A] full set for 60Plat", "WTB CALIBAN PRIME SET FOR 60P", "WTB R5 [A]60p"):
        assert not unclear(text, 60, 1), text
    assert unclear("WTB [A] 3 60p", 60, 1) and not unclear("WTB [A] rank 3 60p", 60, 1) and not unclear("WTB [A] r 3 60p", 60, 1)
    assert unclear("WTB [A] x2 60p", 60, 1) and not unclear("WTB [A] x2 60p/each", 60, 1) and not unclear("WTB [AX-52] 60p", 60, 1)


def test_buyers_wanting_a_frames_augment_mods():
    mk = lambda slug, name, *tags: {"slug": slug, "tags": list(tags), "i18n": {"en": {"name": name}}}
    aug = lambda slug, name, frame: mk(slug, name, "mod", "warframe", "augment", frame, "rare")
    cat = [mk("hydroid_prime_set", "Hydroid Prime Set", "warframe", "prime", "set"),
           mk("hydroid_prime_systems_blueprint", "Hydroid Prime Systems Blueprint", "warframe", "prime", "blueprint"),
           aug("tidal_impunity", "Tidal Impunity", "hydroid"), aug("viral_tempest", "Viral Tempest", "hydroid"),
           aug("elemental_whip", "Elemental Whip", "loki"), aug("warriors_rest", "Warrior's Rest", "excalibur_umbra")]
    book = core.BuyerBook(cat, {})
    book.own({i["slug"]: {"name": core.name_of(i), "tab": core._tab_of(i), "have": 2, "complete": 1, "ranks": {}}
              for i in cat if i["slug"] != "viral_tempest"}, {}, [])
    book.add_weapons(["Zarr"])
    wants = lambda text, **k: [(w["name"], w["offer"]) for w in core.buyer_wants(text, book, **k)]
    assert wants("Wtb [Hydroid Prime] mods") == [("Tidal Impunity", None)]              # not the Prime set
    assert wants("Wtb [Hydroid Prime] mods 10p", missing=True) == [("Tidal Impunity", 10), ("Viral Tempest", 10)]
    assert wants("wtb augment mods for hydroid, loki prime") == [("Tidal Impunity", None), ("Elemental Whip", None)]
    assert wants("wtb excalibur umbra augments") == [("Warrior's Rest", None)]
    assert wants("WTB [Tidal Impunity] hydroid augment 8p", missing=True) == [("Tidal Impunity", 8)]
    assert wants("WTB [Hydroid Prime] 60p") == [("Hydroid Prime Set", 60)]
    assert wants("WTB hydroid prime systems, mods") == [("Hydroid Prime Systems Blueprint", None)]
    assert wants("WTB [Zarr]", missing=True) == [("Zarr riven", None)] and wants("WTB [Zarr] Lich", missing=True) == []


def test_names_under_the_mouse_or_a_menu_are_left_for_the_next_look():
    """\x01\x01: something wider than a picture there, \x03: something much narrower."""
    rows = [(10, "[14:04] Someone\x01 : WTB [Bite]", 590), (30, "[14:04] WhoE\x01\x01: WTB [Flow]", 200),
            (50, "[14:04] Lu\x01 cky77\x01 : WTB [Flow]", 220), (70, "omebody\x01 : WTB [Flow]", 220),
            (90, "[14:0\x01 Third-One\x01 : WTB [Flow]", 230), (110, "[14:04] Pict\x03     ora\x01 : WTB [Flow]", 230),
            (130, "[14:04] Pictora\x01\x01  WTB [Bite]", 230)]             # (a picture first, run into the colon)
    assert core.messages_in_chat(rows) == [("14:04", "Someone", "WTB [Bite]"), ("14:04", "Pictora", "WTB [Bite]")]


def test_the_mouse_at_the_left_edge_doesnt_join_two_messages():
    rows = [(10, "[14:28] Someone\x01 : WTB [Bite]", 590), (30, "3' .[14:28] Pictora\x01 : WTB [Flow]", 590),
            (50, "' '\"  [14:28] Third-One\x01 : WTB [Rage]", 590), (70, "3' .[14:2\x01 Fourth\x01 : WTB [Flow]", 590),
            (90, "          [14:29] Fifth\x01 : WTB [Flow]", 590)]               # an area that starts left of chat
    assert core.messages_in_chat(rows) == [
        ("14:28", "Someone", "WTB [Bite]"), ("14:28", "Pictora", "WTB [Flow]"), ("14:28", "Third-One", "WTB [Rage]"),
        ("14:29", "Fifth", "WTB [Flow]")]


def test_round_price():
    assert [core.round_price(54, n) for n in (0, 5, 10)] == [54, 55, 50]
    assert core.round_price(2, 5) == 5 and core.round_price(None, 5) is None and core.round_price(25, 10) == 30


def test_whisper_in_your_own_words():
    want = {"kind": "item", "key": "x", "name": "Akbolto Prime Set", "offer": None}
    assert core.whisper_line("Bob", want, 41.6, prices=False) == "/w Bob hi! wts [Akbolto Prime]"
    assert core.whisper_line("Bob", want, 41.6, text="got {items}, want it?") == "/w Bob got [Akbolto Prime] 42p, want it?"
    assert core.whisper_line("Bob", want, 41.6, text="still buying?") == "/w Bob still buying? [Akbolto Prime] 42p"


def test_whisper_line():
    want = {"kind": "item", "key": "x", "name": "Akbolto Prime Set", "offer": None}
    assert core.whisper_line("Bob", want, 41.6) == "/w Bob hi! wts [Akbolto Prime] 42p"
    assert core.whisper_line("Bob", {**want, "name": "Akbolto Prime Blueprint"}, 25) == "/w Bob hi! wts [Akbolto Prime] bp 25p"
    assert core.whisper_line("Bob", {**want, "kind": "relic", "key": "Axi A1", "name": "Axi A1 Relic", "offer": 8}) == \
        "/w Bob hi! wts [Axi A1 Relic] 8p"
    assert core.whisper_line("Bob", {**want, "kind": "riven", "name": "Akarius riven"}) == "/w Bob hi! wts akarius riven"


def test_whisper_quotes_a_name_with_a_space():
    want = {"kind": "item", "key": "x", "name": "Harrow Prime Set", "offer": None}
    assert core.whisper_line("Some Player12", want, 69, text="i have {items}") == \
        "/w 'Some Player12' i have [Harrow Prime] 69p"
    list_ = {"kind": "any", "key": "relics with", "name": "Relics with Limbo", "offer": None}
    assert core.whisper_line("Some Player12", list_) == "/w 'Some Player12' hi! still buying relics with limbo?"


def test_whisper_line_for_several_things_and_deals():
    item = lambda name, **k: ({"kind": "item", "key": name, "name": name, "offer": None, "rank": None, **k}, 12)
    assert core.whisper_line("Bob", [item("Arcane Grace R5", rank=5, offer=50), item("Bite")]) == \
        "/w Bob hi! wts [Arcane Grace] r5 50p, [Bite] 12p"
    assert core.whisper_line("Bob", [item("Bite", deal="6 for 30p")]) == "/w Bob hi! wts [Bite] 6 for 30p"
    assert core.whisper_line("Bob", [item("Bite", deal="55p for 2")]) == "/w Bob hi! wts [Bite] 28p"        # its share
    assert core.deal_each("6 for 30p") == 5 and core.deal_each("55p for 2") == 27.5 and core.deal_each("") is None
    many = core.whisper_line("Bob", [item(f"Some Long Mod Name {n}") for n in range(30)])
    assert core.chat_length(many) <= core.CHAT_MAX_LEN and many.endswith("p")
    list_ = ({"kind": "any", "key": "relics with", "name": "Relics with Limbo", "offer": None, "deal": "6 for 12p"}, None)
    assert core.whisper_line("Bob", [list_]) == "/w Bob hi! still buying relics with limbo?"
    assert core.whisper_line("Bob", [list_, item("Bite")]) == "/w Bob hi! wts [Bite] 12p"


def test_pixels_of_the_screen(monkeypatch):
    reader, said = core.ScreenReader(), []
    monkeypatch.setattr(reader, "_tell", lambda line: said.append(line) or {"w": 2, "h": 1, "px": "AQIDAAQFBgA="})
    assert reader.pixels(5, 6, 20, 10, 1080 / 1440) == (2, 1, bytes((1, 2, 3, 0, 4, 5, 6, 0))) and said == ["5 6 20 10 c0.7500"]
    for wrong in ({}, {"w": 3, "h": 1, "px": "AQIDAAQFBgA="}):
        monkeypatch.setattr(reader, "_tell", lambda line, wrong=wrong: wrong)
        with pytest.raises(core.OcrError):
            reader.pixels(0, 0, 9, 9)


def test_ocr_helper_fits_windows_command_line():
    import base64
    command, source = core._helper_parts()
    script = base64.b64decode(command).decode("utf-16-le")
    assert len(command) < 32_000 and "class RqPrep" not in script and "@'" not in script and "CopyFromScreen" in script
    assert base64.b64decode(source).decode().rstrip().endswith("}") and "\n" not in source


def test_whisper_file(data_dir):
    at = time.mktime((2026, 12, 22, 13, 5, 9, 0, 0, -1))
    core.save_whispers([(3, "/w Bob Hi!\nWTS\t[Bite]", at), (1, "/w Ann Hi!", at + 60)])
    assert open(core.WHISPER_FILE, encoding="utf-8").read() == \
        "3\t20261222130509\t/w Bob Hi! WTS [Bite]\n1\t20261222130609\t/w Ann Hi!\n"
    core.save_whispers([(3, "/w Bob Hi!", at, (7, at + 90))])   # Send right away: click 7
    assert open(core.WHISPER_FILE, encoding="utf-8").read() == "3\t20261222130509\t/w Bob Hi!\t7|20261222130639\n"
    core.save_whispers([])                                      # nobody on the list: the key must not post to trade chat
    assert os.path.getsize(core.WHISPER_FILE) == 0
    assert f"OLD_SEC := {core.BUY_OLD_SECS} " in core.AUTOPOST_AHK
    assert core.read_whispers_sent() == set()
    with open(core.WHISPER_SENT_FILE, "w", encoding="utf-8") as f:
        f.write("3\n-7\n")
    assert core.read_whispers_sent() == {3} and core.read_whispers_sent(failed=True) == {7}
    core.save_whispers(None)
    assert not os.path.exists(core.WHISPER_FILE) and core.read_whispers_sent() == set()


@pytest.mark.parametrize("message, wants", [       # part names people split or write their own way, 2026-12-22
    ("Wtb [Khora Prime Neuroptics] Kullervo prime blue print/ 15p each", [("Khora Prime Neuroptics Blueprint", 15),
                                                                         ("Kullervo Prime Blueprint", 15)]),
    ("wtb khora prime blue-prints 10p", [("Khora Prime Blueprint", 10)]),
    ("wtb [Khora Prime] blu print 10p", [("Khora Prime Blueprint", 10)]),
    ("wtb khora prime b.p. 10p", [("Khora Prime Blueprint", 10)]),
    ("wtb khora prime print", [("Khora Prime Blueprint", None)]),
    ("Wtb both [Khora Prime] Main bp and neuro 50p", [("Khora Prime Blueprint", None), ("Khora Prime Neuroptics Blueprint", 50)]),
    ("WTB [Khora Prime] Need BP, Neur", [("Khora Prime Blueprint", None), ("Khora Prime Neuroptics Blueprint", None)]),
    ("wtb khora prime nuero", [("Khora Prime Neuroptics Blueprint", None)]),
    ("wtb khora prime helmet", [("Khora Prime Neuroptics Blueprint", None)]),
    ("wtb [Khora] helmet", []),                                                    # a skin
    ("wtb burston prime stocks", [("Burston Prime Stock", None)]),
    ("wtb [Khora Prime] bp, neuro, [Limbo Prime] chassis", [("Khora Prime Blueprint", None), ("Khora Prime Neuroptics Blueprint", None),
                                                            ("Limbo Prime Chassis Blueprint", None)]),
    # still the set
    ("WTB Khora Prime", [("Khora Prime Set", None)]), ("WTB [Khora Prime] 50p", [("Khora Prime Set", 50)]),
    ("wtb [Khora Prime] set, need neuro too", [("Khora Prime Set", None), ("Khora Prime Neuroptics Blueprint", None)]),
    ("wtb [Khora Prime], [Khora Prime Neuroptics]", [("Khora Prime Set", None), ("Khora Prime Neuroptics Blueprint", None)]),
    # 'each' is for what's before it too, but not past another price
    ("wtb [Arcane Grace] x15 (rank 0) 10p each", [("Arcane Grace", 10)]),
    ("wtb khora prime neuro, burston prime stock 12p each", [("Khora Prime Neuroptics Blueprint", 12), ("Burston Prime Stock", 12)]),
    ("wtb khora prime neuro 7, burston prime stock 12p each", [("Khora Prime Neuroptics Blueprint", None), ("Burston Prime Stock", 12)]),
    ("wtb khora prime neuro, burston prime stock 12p", [("Khora Prime Neuroptics Blueprint", None), ("Burston Prime Stock", 12)]),
    ("wtb [Bite] (5/5) 20P?", [("Bite R10", 20)]), ("WTB- [Flow] 5 Plats", [("Flow", 5)]),
])
def test_buyer_wants_parts_written_apart_and_a_price_for_each(message, wants):
    book = _book()
    book.have["khora_prime_set"] = 1, {"name": "Khora Prime Set", "tab": "Sets", "have": 1, "complete": 1}
    assert [(w["name"], w["offer"]) for w in core.buyer_wants(message, book)] == wants


def test_buyer_wants_counts_what_you_could_sell_and_says_which_relics():
    want = lambda m: core.buyer_wants(m, _book())[0]
    assert want("wtb [Arcane Energize] r5")["have"] == 2                   # 43 R0 make two; the R5 is in a build
    assert want("wtb [Arcane Energize]")["have"] == 43
    assert want("wtb [Bite] r10")["have"] == 2                             # one spare R10, one R0 to rank up
    got = want("Wtb veiled Rivens (no zaw or kitgun)")
    assert (got["have"], got["detail"]) == (9, "rifle x4, shotgun x5")
    got = want("WTB relic Limbo chassis 6:40")
    assert (got["have"], got["deal"], got["detail"]) == (4, "6 for 40p", "Axi A1 x4")
    assert want("WTB any vaulted relic")["detail"] == "Axi A1 x4"
    assert want("WTB any relic not limbo")["detail"] == "Lith G1 x7"


def test_the_copy_in_a_build_is_the_one_that_counts_as_in_use():
    dat = {**INV_DAT, "Upgrades": INV_DAT["Upgrades"] + [
        {"ItemType": "/Mods/Serration", "UpgradeFingerprint": '{"lvl":3}', "ItemId": {"$oid": "c" * 24}}]}
    build = lambda *mods, coll="Melee": {**dat, coll: [{"ItemType": "/W/KronenPrime", "Configs": [{"Upgrades": list(mods)}]}] * 2}
    priced = {"serration": {"steady": 3, "n_steady": 9, "max": {"steady": 30, "n_steady": 9}}}

    def left(inv, *traded):
        core.save_my_items(core.inventory_items(inv, INV_CATALOGUE, INV_INFO), 100)
        items = core.load_my_items(INV_CATALOGUE)[0]
        core.add_trades_to_items(items, INV_CATALOGUE, traded)
        book = core.BuyerBook(INV_CATALOGUE, {})
        book.own(items, {}, [])
        row = items["serration"]
        v = core.item_values(row, priced)
        assert v["spare"] == sum(core.free_copies(row).values()) == book.have["serration"][0]
        return core.free_copies(row), book.copies_text("serration", None), core.wts_line(row, v)
    assert left(build("a" * 24)) == ({3: 1, 0: 300}, "301 R0-R3", "[Serration] 3p")
    assert left(build("c" * 24)) == ({10: 1, 0: 300}, "300 R0 / 1 max", "[Serration] r10 30p")          # the maxed one is free
    assert left(build("c" * 24, coll="SpecialItems"))[0] == {0: 300}                                    # (and the R10 on the Kronen)
    assert left(build("/Mods/Serration"))[0] == {10: 1, 3: 1, 0: 299}                                   # an unranked one has no id
    sold = left(build("c" * 24), (-1, "/Mods/Serration", 1, 10))
    assert sold == ({0: 300}, "300 R0", "[Serration] 3p")                                               # the R3 stays in the build
    # a list saved before this: not known which one, so nothing that might be in a build
    row = {"ranks": {10: 1, 3: 1, 0: 300}, "equipped": 1}
    assert core.free_copies(row) == {0: 299} and core.free_copies({**row, "in_use": {3: 1}}) == {10: 1, 0: 300}


def test_copies_you_can_sell_are_shown_with_their_rank():
    cat = [{"slug": "bite", "tags": ["mod"], "maxRank": 10, "i18n": {"en": {"name": "Bite"}}},
           {"slug": "anasa", "tags": ["ayatan_sculpture"], "i18n": {"en": {"name": "Ayatan Anasa Sculpture"}}}]
    book = core.BuyerBook(cat, {})

    def says(ranks, used, rank=None):
        book.own({"bite": {"tab": "Mods", "name": "Bite", "max_rank": 10, "have": 8 if ranks is None else sum(ranks.values()),
                           "equipped": used, "in_use": {max(ranks): used} if used else {}, "ranks": ranks or {}}}, {}, [])
        return book.copies_text("bite", rank)
    ranks = {10: 2, 3: 1, 0: 5}                                            # one of the maxed ones is in a build
    assert [says(ranks, 1, r) for r in (None, "max", 10, 0, 3)] == ["6 R0-R3 / 1 max", "1 max", "1 max", "5 R0", "1 R3"]
    assert says({10: 1, 0: 1}, 1) == "1 R0" and says({10: 1}, 0) == "1 max"
    assert says(None, 0) == 8                                              # which ranks isn't known: just how many
    book.own({"anasa": {"tab": "Misc", "name": "Ayatan Anasa Sculpture", "max_rank": None, "have": 3, "ranks": {0: 3}}}, {}, [])
    assert book.copies_text("anasa", None) == 3


def test_rows_of_a_narrow_chat_are_joined_where_the_game_broke_them():
    rows = ["B[Arcane Fury]R5 50p", "[04:42] One: WTB[Torid]riven mod60p.wt", "b[Arcane Grace] 20p",
            "[04:43] Two: WTS [Flow] W", "TB [Bite]", "[04:43] Third1: wtb relics of [Khora][Limbo", "][Wukong]6:12",
            "[04:43] Fourth: wtb it", "by now"]
    got = _messages(rows)                                 # (the first row's message started above the box)
    assert got == [
        ("04:42", "One", "WTB[Torid]riven mod60p.wtb[Arcane Grace] 20p"), ("04:43", "Two", "WTS [Flow] WTB [Bite]"),
        ("04:43", "Third1", "wtb relics of [Khora][Limbo][Wukong]6:12"), ("04:43", "Fourth", "wtb it by now")]
    assert [w["name"] for w in core.buyer_wants(got[0][2], _book())] == ["Arcane Grace"]


@pytest.mark.parametrize("message, deal", [
    ("WTB [Axi A1 Relic] 6 for 30plat Buying [Aya] 6:10", "6 for 30p"), ("WTB [Bite] Full 6x:30p", "6 for 30p"),
    ("wtb [Bite] x2 pmo", ""), ("WTB [Bite] 30p", "")])
def test_a_price_for_several_isnt_the_price_for_one(message, deal):
    want, = core.buyer_wants(message, _book())
    assert want["deal"] == deal and want["offer"] == (30 if message.endswith("] 30p") else None)


@pytest.mark.parametrize("message, deal, offer, says", [
    *((f"wtb [Rifle Riven Mod] {m}", "6 for 40p", None, "4 for 27p") for m in
      ("6x40p", "6x 40p", "x6 40p", "6 40p", "6 40", "6 for 40p", "6:40", "x6=40p")),
    ("wtb [Bite] r0 x3 5p total", "3 for 5p", None, "r0 3 for 5p"), ("wtb [Bite] 7 copies r0 for 20p", "7 for 20p", None, "4 for 11p"),
    ("wtb [Bite] 6x 7p each", "", 7, "7p"), ("wtb [Bite] x6 7p per", "", 7, "7p"),
    ("wtb [Arcane Energize] R5 40p", "", 40, "r5 40p"), ("wtb [Bite] 10/10 for 90p", "", 90, "r10 90p"),
    ("wtb [Bite] r0 6 100p", "6 for 100p", None, "r0 4 for 67p"), ("wtb [Bite] 6 40p each", "", 40, "40p"),
    ("wtb [Bite] 1 50p", "", 150, "150p"), ("wtb [Bite] 3 40p", "", 40, ""),
    ("wtb [Bite] x2 10p", "", 10, ""), ("wtb 18 [Bite] 50p", "", 50, "")])               # for one or for all? No price then
def test_an_amount_with_a_price_is_a_total(message, deal, offer, says):
    want, = core.buyer_wants(message, _book(), missing=True)
    assert (want["deal"], want["offer"]) == (deal, offer)
    assert core._whisper_item({**want, "can": 4}).partition("] ")[2] == says


def test_names_side_by_side_share_a_price_for_several():
    relics, = core.buyer_wants("wtb any axi relics 6 40p", _book())
    assert relics["deal"] == "6 for 40p"
    wants = core.buyer_wants("wtb [Rifle Riven Mod] [Shotgun Riven Mod] x6:42p", _book(), missing=True)
    assert [(w["deal"], w["offer"]) for w in wants] == [("6 for 42p", None)] * 2
    one, six = ({"key": "bite", "rank": None, "have": 9, "deal": d, "offer": o} for d, o in (("", 40), ("6 for 40p", None)))
    for reads in ([[six], [one], [one]], [[one], [six]]):                    # a pass that lost the 6
        assert [(w["deal"], w["offer"]) for w in core._merge_wants(reads)] == [("6 for 40p", None)]


@pytest.mark.parametrize("message, wants", [
    ("WTB R5 [Arcane Energize] 120p [Arcane Grace] 60p [Bite] r10 5p", [("Arcane Energize R5", 120), ("Bite R10", 5)]),
    ("WTB [Khora Prime] PARTS plz", [("Khora Prime Blueprint", None), ("Khora Prime Neuroptics Blueprint", None)]),
    ("wtb khora prime parts", [("Khora Prime Blueprint", None), ("Khora Prime Neuroptics Blueprint", None)]),
    ("wtb [Kuva Akarius] riven", [("Akarius riven", None)]),
    ("boar prime wtb 70p", []), ("akbolto prime wtb 70p", [("Akbolto Prime Set", 70)]),           # said before the WTB
    ("wtb [Limbo Prime] chasis 10p", [("Limbo Prime Chassis Blueprint", 10)]),
    ("wtb kull prime nuro bp for15p and burston recvr", [("Kullervo Prime Neuroptics Blueprint", 15),
                                                         ("Burston Prime Receiver", None)]),
    ("Wtb 2 Rifle veil Riven", [("Rifle Riven Mod (Veiled)", None)]),
    ("WTB Any Axi 6:8P", [("Any Axi relics", None)]),
    ("WTB Lith relics 5p per stack, Axi relics 10p per stack.", [("Any Lith/Axi relics", None)]),
    ("WTB ANY rivens for .Torid\\Akarius\\[Burston]50p", [("Akarius riven", 50)]),
])
def test_buyer_wants_a_rank_for_all_parts_of_a_set_and_variants(message, wants):
    assert [(w["name"], w["offer"]) for w in core.buyer_wants(message, _book())] == wants


def test_names_read_without_the_platform_icon():
    def line(n, text, named=None):                                         # 10 px a letter
        words = [(m[0], m.start() * 10, 100, len(m[0]) * 10, 16) for m in core.re.finditer(r"\S+", text)]
        return {"text": text, "pass": n, "named": named, "words": words}
    passes = [[line(0, "[04:42] B ShellO T: WTB [Bite]")], [line(1, "[04:42] B ShellO T: WTB [Bite]")],
              [line(2, "[04:42] B Shell T   WTB [Bite]", (75, 180, []))]]
    got = core.chat_buy_messages([core._chat_rows(p) for p in passes])
    assert [who for _, who, _ in got] == ["B Shell T"]                    # the one read without it wins
    assert core._chat_rows(passes[2])[0][3] == ("04:42", "B Shell T", "WTB [Bite]")
    bad_time = [line(0, "04/141 Mullin1   WTB [Bite]", (65, 150, []))]    # where the name is, is known without it
    assert core.chat_buy_messages([core._chat_rows(bad_time)]) == [("", "Mullin1", ["WTB [Bite]"])]
    for read, name in (("Basalt.-", "Basalt.-"), ("Brl ck", "Br1ck"), ("pl nl ta7", "p1n1ta7"), ("Mango", "Mango"),
                       ("_Dove_Rock_", "_Dove_Rock_"), ("Pebble l", "Pebble l"), ("Itz Muffin 26 \u2022", "Itz Muffin26")):
        assert core._shaped_name(read, []) == name
    # the letters' widths settle 1 or l, 0 or O, _ or -, spaces, and a letter too many
    for read, shape, name in (("Mullinl", ".olllo1", "Mullin1"), ("DueForO", "0oo.o10", "DueFor0"), ("KhtOmls", "0.10o1o", "Kht0m1s"),
                              ("DOOCS l8", "0OOO0~10", "DOOCS 18"), ("Mali-Go", ".oll_Oo", "Mali_Go"), ("Ilona", "llooo", "Ilona"),
                              ("B ShellingK", "0~0.ollloo~0", "B Shelling K"), ("LMullin1", ".olllo1", "Mullin1"),
                              ("Mullinll", ".olllo1", "Mullin1"), ("Danny", "0ooo", "Danny")):         # nn touch: left alone
        assert core._shaped_name(read, ["..", shape]) == name
    assert core._ocr_line({"text": "a", "named": "52 143 .l1 .1"}, 1000, 0)["named"] == (1052, 1143, [".l1", ".1"])
    assert core._ocr_line({"text": "a", "named": ""}, 1000, 0)["named"] is None
    assert _messages(["[04:57] _Dove_Rock_\u2122: wtb x"]) == [("04:57", "_Dove_Rock_", "wtb x")]


@pytest.mark.parametrize("message, wants", [
    ("W TB [Bite] 11 op", [("Bite", 110)]), ("WTBANY [Bitel 5 Op", [("Bite", 50)]), ("wtb (Bitel 25p", [("Bite", 25)]),
    ("wtb [Bite 1 5p", [("Bite", 15)]), ("wtb Khora prime neuro forl 5p", [("Khora Prime Neuroptics Blueprint", 15)]), ("V'/TB [Bite] 20p V'/TS [Primed Flow]", [("Bite", 20)]),
    ("WTB [Axi A 1 Relicl 6:12p", [("Axi A1 Relic", None)]),
])
def test_buyer_wants_through_misread_letters(message, wants):
    assert [(w["name"], w["offer"]) for w in core.buyer_wants(message, _book())] == wants


def test_offers_the_passes_disagree_on():
    assert core._likely([225, 225, 1225]) == 225 and core._likely([1225, 225]) == 225
    assert core._likely([40, 140]) == 140 and core._likely([]) is None


def test_the_pass_that_read_most_of_a_list_wins():
    reads = [core.buyer_wants(t, _book()) for t in ("WTB [Limbo] relics", "WTB [Khora][Limbo] relics", "WTB [Limbo] relics 6:12")]
    want, = core._merge_wants(reads)
    assert (want["name"], want["have"], want["deal"]) == ("Relics with Khora, Limbo", 11, "6 for 12p")


def test_a_misread_time_doesnt_join_two_messages():
    rows = ["[04:16] V1ntager-_-O: WTB [A] 5p", "[04 6] XShyHopperXO: Wtb 8 [B]", "Moa. 8] Remi @\u2122: WTB [C] set",
            "[04:18] Itz Muffin26\u00a9: Wtb [D]", "[04:19] Yoko 15750: wtb [E]", "[AX-52] 20p",
            "[04:20] Captain] 67\u2122: WTB [F]", "5) E3ffG \u2022 wtb g", "04-181 marbleO: WTB h"]
    assert _messages(rows) == [
        ("04:16", "V1ntager-_-", "WTB [A] 5p"), ("", "XShyHopperX", "Wtb 8 [B]"), ("", "Remi", "WTB [C] set"),
        ("04:18", "Itz Muffin26", "Wtb [D]"), ("04:19", "Yoko1575", "wtb [E] [AX-52] 20p"),
        ("04:20", "Captain167", "WTB [F]"), ("", "E3ff", "wtb g"), ("", "marble", "WTB h")]
    assert core._price_after("]1 50p") == 150


# ---------- rivens as a picture ----------

def _picture_rivens():
    rivens = core.inventory_rivens(RIVEN_DAT, RIVEN_INFO)
    for r in rivens:
        r["price"] = 1000 if r["weapon"] == "Sobek" else None
    return rivens


def _picture_parts(n, title="WTS\trivens\n/w me", prices=True):
    """A picture of n rivens: what's on the cards, the plan, and the instructions as lists."""
    rivens = [r for r in _picture_rivens() if "pos" in r]
    drawn = core.riven_picture_cards((rivens * n)[:n], prices)
    plan, words = cards.picture(drawn, letters, title, "Stats at rank 8.")
    return drawn, plan, [line.split("\t") for line in words.split("\n")]


@pytest.mark.parametrize("n, across", [(1, 1), (3, 3), (4, 4), (5, 3), (10, 4), (30, 6)])
def test_riven_picture_has_the_cards(n, across):
    # d, Dec 24: "I wanted this to show the actual riven cards you made"
    drawn, plan, lines = _picture_parts(n)
    width, height = plan["size"]
    assert len({x for _p, x, _y in plan["cards"]}) == across and len(plan["cards"]) == n
    for x in lines:                                                                # nothing outside the picture
        assert len(x) == {"box": 7, "text": 9}[x[0]]
        assert 0 <= int(x[1]) and int(x[1]) + int(x[3]) <= width and 0 <= int(x[2]) and int(x[2]) + int(x[4]) <= height
    spots = [(x, y, x + p["size"][0], y + p["size"][1]) for p, x, y in plan["cards"]]
    assert all(a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1] for k, a in enumerate(spots) for b in spots[k + 1:])
    said = [x[8] for x in lines if x[0] == "text"]
    assert "WTS rivens /w me" in said and said[-1] == "Stats at rank 8."
    assert said.count("1,000p") == sum(bool(c["price"]) for c in drawn) > 0 and "51" in said
    assert len([x for x in lines if x[0] == "box"]) == sum(len(c["body"]) for c in drawn)                  # a grade per stat


def test_riven_picture_under_the_cards():
    drawn, _plan, lines = _picture_parts(3, prices=False)
    said = [x[8] for x in lines if x[0] == "text"]
    assert not any(c["price"] for c in drawn) and "1,000p" not in said and any("Rank " in w for w in said)
    card, = core.riven_picture_cards([{**next(r for r in _picture_rivens() if "pos" in r), "rolls": 0, "rank": 3, "price": 20}])
    assert (card["price"], card["note"]) == ("20p", "Unrolled  \u00b7  Rank 3")


def test_riven_picture_without_its_words():
    _drawn, plan, _lines = _picture_parts(2)
    asked, kept = [], {}
    whole = cards.picture_sheet(plan, lambda scene, size: asked.append(size), kept)
    assert (whole.w, whole.h) == plan["size"] and len(asked) == 2 and kept
    file = whole.bmp()
    number = lambda at: int.from_bytes(file[at:at + 4], "little")
    assert file[:2] == b"BM" and number(2) == len(file) == 54 + whole.h * -(-whole.w * 3 // 4) * 4 and (number(18), number(22)) == plan["size"]
    pixel = lambda x, y: file[54 + (whole.h - 1 - y) * -(-whole.w * 3 // 4) * 4 + x * 3:][:3]
    assert pixel(0, 0) == bytes((0x1c, 0x15, 0x12))                                 # blue, green, red of the back
    card, x, y = plan["cards"][1]
    alone = cards.sheet(card, None, cards.PICTURE_BACK)
    assert [whole.planes[k][(y + 90) * whole.w + x + 100] for k in range(3)] == [alone.planes[k][90 * alone.w + 100] for k in range(3)]
    assert cards.picture_sheet(plan, lambda scene, size: None, kept).planes == whole.planes                       # with the kept frames too


def test_rivens_as_text():
    text = core.rivens_as_text([r for r in _picture_rivens() if r["weapon"] == "Sobek"])
    assert text.startswith("Sobek Crita-acrican - 1000p (51 rerolls, ")
    assert "Multishot (" in text
    assert "1000p" not in core.rivens_as_text(_picture_rivens(), prices=False)


def test_powershell_says_what_went_wrong(monkeypatch, tmp_path):
    import subprocess
    asked = {}

    def run(args, input, **k):
        asked.update(args=args, stdin=input)
        return subprocess.CompletedProcess(args, 0, stdout=asked["say"], stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    asked["say"] = "ok\n"
    core.save_picture(b"BM", "text", str(tmp_path / "x.png"), str(tmp_path / "y.png"), 770)
    assert len(asked["stdin"].splitlines()) == 5 and len(" ".join(asked["args"])) < 32000   # C#, words, cards, two files
    assert not list(tmp_path.iterdir())                                                     # the cards' own file is gone
    asked["say"] = "error: no font\n"
    with pytest.raises(RuntimeError, match="^no font$"):
        core.copy_picture("x.png")


def test_riven_prices_wait_when_asked_to_slow_down(data_dir, monkeypatch):
    """d, Dec 22: 20 weapons in, warframe.market said 429 for 50 s and the whole check stopped."""
    import urllib.error
    monkeypatch.setattr(core, "get", lambda *a: {"data": []})
    monkeypatch.setattr(core, "RIVEN_LOWS_DELAY", 0)
    clock = [0.0]
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    here = threading.get_ident()                       # a thread left over from another test doesn't move this clock
    monkeypatch.setattr(core.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s) if threading.get_ident() == here else None)
    blocked, asked, said = [2], [], []

    def urlopen(req, timeout=None):
        asked.append(req.full_url.rsplit("=", 1)[1])
        if len(asked) > 1 and blocked[0]:
            blocked[0] -= 1
            raise urllib.error.HTTPError(req.full_url, 429, "slow down", {"Retry-After": "60"}, None)
        return io.BytesIO(json.dumps({"payload": {"auctions": [_auction(9)]}}).encode())
    monkeypatch.setattr(core.urllib.request, "urlopen", urlopen)
    rivens = [{"weapon": w} for w in ("Hek", "Lex", "Boar")]
    assert core.fetch_riven_lows(rivens, "pc", status=said.append) == 3                # carried on by itself
    assert asked == ["hek", "lex", "lex", "lex", "boar"] and 120 <= clock[0] < 125        # waited as long as asked
    assert "in 60 s (1 of 3" in said[0]
    blocked[0] = 99                                                                 # it never lets up
    more = rivens + [{"weapon": w} for w in ("Gram", "Zarr")]
    asked.clear()
    with pytest.raises(RuntimeError, match="1 of 2 weapons are done"):
        core.fetch_riven_lows(more, "pc")
    assert core.load_riven_lows()["Gram"]["low"] == 9 and len(asked) == 4                # the rest: next time


def test_riven_searches_stay_under_ten_a_minute(data_dir, monkeypatch):
    monkeypatch.setattr(core, "get", lambda *a: {"data": []})
    clock, here = [100.0], threading.get_ident()
    monkeypatch.setattr(core.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(core.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s) if threading.get_ident() == here else None)
    asked, stop = [], threading.Event()

    def get_v1(path, platform, **k):
        asked.append((path.split("=")[-1], clock[0]))
        return {"payload": {"auctions": [_auction(9)]}}
    monkeypatch.setattr(core, "get_v1", get_v1)
    rivens = [{"weapon": w} for w in ("Hek", "Lex", "Boar")]
    core._write_json(core.RIVEN_LOWS_FILE, {"platform": "pc", "kind": core.RIVEN_LOWS_KIND, "weapons": {"Hek": {"low": 3, "offline": False, "ts": 5}}})
    with pytest.raises(core.Stopped):
        core.fetch_riven_lows(rivens, "pc", stop=stop, progress=lambda d, t: stop.set() if d == 2 else None)
    assert [w for w, t in asked] == ["lex", "boar"]                       # never checked goes before checked long ago
    assert core.load_riven_lows()["Boar"]["low"] == 9
    core.fetch_riven_lows(rivens, "pc")                                   # pressed again: carries on, still 6 s apart
    times = [t for w, t in asked]
    assert len(asked) == 3 and all(b - a >= 6 for a, b in zip(times, times[1:])) and times[0] == 100


def test_a_price_that_is_not_meant_is_no_trash_price():
    """d, Dec 23: Torid was "1p trash", so an offer of 200p looked great. Someone had two at 1p, "PMO"; the rest start at 280p."""
    seller = lambda price, who, status="ingame": _auction(price, owner={"status": status, "ingame_name": who})
    reply = lambda *a: {"payload": {"auctions": list(a)}}
    assert core.riven_asks(reply(seller(1, "a"), seller(1, "a"), seller(280, "b"), seller(299, "c"))) == ([280, 299], False)
    assert core.riven_asks(reply(*(seller(p, str(p), "offline") for p in (1, 280, 299)))) == ([280, 299], True)
    assert core.riven_real([1, 1, 280, 299]) == [280, 299] and core.riven_real([1, 2, 3, 4, 280, 299]) == [280, 299]
    for fine in [1, 9, 10], [5, 40, 50], [200, 300, 310], [1, 280], [30], []:       # cheap ones, and too few to tell
        assert core.riven_real(fine) == fine


def test_which_riven_buyers_take_any():
    for text in "WTB [Torid] riven 200p", "wtb ANY roll of these rivens [Torid]150p", "WTB unrolled good [Torid]", "wtb [Heat Sword] riven":
        assert core.riven_any(text, "Heat Sword"), text
    for text in "WTB [Torid] riven cc cd", "WTB good [Torid] riven", "wtb Torid riven w/ multishot", "wtb rolled [Torid]":
        assert not core.riven_any(text, "Torid"), text


def _riven_file(day, weapons, **more):
    """riven-history.json.gz with one day. weapons: {slug: its asks} or {slug: (asks, offline)}."""
    import gzip
    both = lambda v: v if isinstance(v, tuple) else (v, False)
    return gzip.compress(json.dumps({"format": 2, "day": day, "days": [day], "weeks": [day - 1], "weapons": {
        s: {"asks": both(v)[0], "offline": int(both(v)[1]), "trash": [core.riven_trash(both(v)[0])], "sold": [None]}
        for s, v in weapons.items()}, **more}).encode())


def test_riven_prices_come_from_the_daily_file(data_dir, monkeypatch):
    """d, Dec 23: 74 weapons one by one took 7 minutes. The app only downloads from d's GitHub."""
    monkeypatch.setattr(core, "RIVEN_URL", "https://example.test/riven-prices.json")
    monkeypatch.setattr(core, "RIVEN_LOWS_DELAY", 0)
    monkeypatch.setattr(core, "get", lambda *a: {"data": [
        {"slug": "hek_market", "gameRef": "/Hek", "i18n": {"en": {"name": "Hek"}}}, {"slug": "sobek", "i18n": {"en": {"name": "Sobek"}}}]})
    now = 20000 * core.DAY + 6 * 3600
    file, got, asked = {"data": _riven_file(19999, {"hek_market": [5, 9, 12], "sobek": [500, 700], "boar": ([30, 40], True)})}, [], []

    def http_bytes(url, timeout=30):
        got.append(url)
        return file["data"]

    def get_v1(path, platform, **k):
        asked.append(path.split("=")[-1])
        return {"payload": {"auctions": [_auction(3)]}}
    monkeypatch.setattr(core, "http_bytes", http_bytes)
    monkeypatch.setattr(core, "get_v1", get_v1)
    core._write_json(core.RIVENS_FILE, {"rivens": [{"weapon": "Sobek", "name": "Sobek Crita-acrican", "price": 500}]})
    core._write_json(core.RIVEN_LOWS_FILE, {"platform": "pc", "kind": core.RIVEN_LOWS_KIND, "weapons": {
        "Boar": {"low": 25, "offline": False, "ts": now - 3600, "asked": True},
        "Hek": {"low": 1, "offline": False, "ts": now - 3600}}})
    mine = [{"weapon": "Hek", "path": "/Hek"}, {"weapon": "Sobek"}, {"weapon": "Boar"}, {"weapon": "Lex"}]
    asks = []
    assert core.fetch_riven_lows(mine, "pc", "me", now=now, ask=asks.append) == 3
    lows = core.load_riven_lows()
    assert lows["Hek"]["low"] == 9 and lows["Hek"]["day"] == 19999            # (one look, by an earlier check)
    assert lows["Sobek"]["low"] == 700                                        # 500 is your own listing
    assert lows["Boar"]["low"] == 25                                          # you asked since: newer than the file
    assert lows["Lex"]["low"] == 3 and asked == ["lex"] and asks == [1]       # not in the file: looked up
    assert core.fetch_riven_lows(mine, "pc", "me", now=now + 60) == 0 and len(got) == 1 and len(asked) == 1
    core.fetch_riven_lows(mine, "pc", "me", now=now + 13 * 3600)
    assert core.load_riven_lows()["Boar"] == {"low": 30, "cheap": 30, "offline": True, "sold": None, "slug": "boar",
                                              "ts": 20000 * core.DAY, "day": 19999}
    os.remove(core.RIVEN_LOWS_FILE)
    asked.clear()
    assert core.fetch_riven_lows(mine, "pc", "me", now=now, look=False) == 3 and not asked           # only what the file has
    assert "Lex" not in core.load_riven_lows()
    assert core.fetch_riven_lows(mine[:1], "pc", "me", now=now + 60, live=True) == 1 and asked == ["hek_market"]
    assert core.load_riven_lows()["Hek"]["low"] == 3
    core.fetch_riven_lows(mine[:1], "pc", "me", now=now + 120)                # pressed Check prices: the lookup stays
    assert core.load_riven_lows()["Hek"]["low"] == 3 and len(asked) == 1
    core._write_json(core.RIVEN_LOWS_FILE, {"platform": "pc", "weapons": {"Hek": {"low": 1, "ts": now, "day": 19999}}})
    core.fetch_riven_lows(mine[:1], "pc", "me", now=now + 180)                # from an older version, the cheapest: not kept
    assert core.load_riven_lows()["Hek"]["low"] == 9


def test_riven_past_prices_and_sales(data_dir):
    import gzip
    raw = gzip.compress(json.dumps({"format": 2, "day": 20000, "days": [19998, 19999, 20000], "weeks": [19960, 19993, 20000], "weapons": {
        "hek": {"asks": [9, 12], "trash": [7, None, 9], "sold": [30, 14, None]}, "lex": {"asks": [], "trash": [None] * 3, "sold": [5, None, None]}}}).encode())
    assert core.riven_history("hek") == {"trash": [], "sold": []}                 # no file yet
    with open(core.RIVEN_DAY_FILE, "wb") as f:
        f.write(raw)
    assert core.riven_history("hek") == {"trash": [(19998, 7), (20000, 9)], "sold": [(19960, 30), (19993, 14)]}
    assert core.riven_trash_line("hek") == [(19960, 30), (19993, 14), (19998, 7), (20000, 9)] and core.riven_trash_line("lex") == [(19960, 5)] and core.riven_trash_line("boar") == []
    day, weapons = core.riven_saved_day()
    assert core.riven_sold(weapons["hek"], day) == 14 and core.riven_sold(weapons["lex"], day) is None      # too long ago
    assert core.riven_history("boar") == {"trash": [], "sold": []} and core.riven_sold(None, day) is None


def test_riven_file_missing_broken_or_old(data_dir, monkeypatch):
    monkeypatch.setattr(core, "RIVEN_URL", "https://example.test/riven-prices.json")
    now, got = 20000 * core.DAY + 6 * 3600, []
    reply = {"raw": b"not json"}

    def http_bytes(url, timeout=30):
        got.append(url)
        if isinstance(reply["raw"], Exception):
            raise reply["raw"]
        return reply["raw"]
    monkeypatch.setattr(core, "http_bytes", http_bytes)
    assert core.riven_day("pc", now) == (None, {}) and core.riven_day("pc", now + 60) == (None, {}) and len(got) == 1
    assert core.riven_day("ps4", now + 9999) == (None, {}) and len(got) == 1
    import gzip
    pack = lambda data: gzip.compress(json.dumps(data).encode())
    good = _riven_file(19997, {"hek": [9]})
    for n, bad in enumerate((pack({"format": 1}), _riven_file(1, {"hek": [0, 5]}), _riven_file(1, {"hek": ["9", 5]}), pack([]), good[:-9],
                             _riven_file(1, {"hek": [9]}, days=[1, 2]), pack({"format": 2, "day": 1, "days": [1], "weeks": [], "weapons": {"hek": 9}}), pack({"format": 2, "day": "x", "days": [1], "weeks": [], "weapons": {}}),
                             _riven_file(1, {}, weeks=None))):
        with pytest.raises(ValueError):
            core.riven_file_check(bad)
        reply["raw"] = bad
        assert core.riven_day("pc", now + (n + 1) * 2000) == (None, {})
    reply["raw"] = good                                                            # the job was late: good enough
    hek = {"hek": {"asks": [9], "offline": False, "trash": [(19997, 9)], "sold": []}}
    assert core.riven_day("pc", now + 20000) == (19997, hek)
    n = len(got)
    core.riven_day("pc", now + 20060)
    assert len(got) == n                                                          # asked for a newer one every half hour
    reply["raw"] = OSError("offline")
    assert core.riven_day("pc", now + 4 * core.DAY)[0] == 19997 and len(got) == n + 1
    assert core.riven_day("pc", now + 6 * core.DAY) == (None, {})                  # too old: one by one


def _load_tool(name):
    import importlib.util
    path = os.path.join(os.path.dirname(core.__file__), "tools", name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    return tool


def test_the_job_makes_the_riven_file(data_dir, monkeypatch, tmp_path):
    import datetime as dt
    import urllib.error
    tool = _load_tool("riven_prices")

    def row(price, look=1, owner="a", status="ingame", slug="hek", **more):
        return {"scraped_at": look, "platform": "pc", "source": "price_asc", "weapon_slug": slug, "buyout_price": price, "visible": True,
                "closed": False, "private": False, "owner_status": status, "owner_id": owner, "re_rolls": 0, **more}
    rows = [row(10), row(12, owner="b"), row(11), row(1, owner="c", status="offline"),        # the first look: 10, then 12
            row(14, 2), row(15, 2, "b"), row(90, 3), row(2, 3, closed=True), row(3, 3, source="price_desc"), row(None, 3),
            row(7, slug="lex", status="offline"), row(8, 2, slug="lex", status="offline", owner="b"), row(5, slug="../x")]
    assert tool.lowest(rows) == {"hek": [14, 12], "lex": [7, None, 1]}
    torid = [row(p, look, who, slug="torid") for look in (1, 2, 3) for who, p in (("a", 1), ("b", 300), ("c", 310))]
    assert tool.lowest(torid) == {"torid": [300, 310]}
    # what the app gets: per place the middle one of the looks that had one, and only unrolled ones
    assert tool.asks(rows) == {"hek": ([12, 14], False), "lex": ([7], True)}
    assert tool.asks(torid + [row(5, 1, "d", slug="torid", re_rolls=3)]) == {"torid": ([300, 310], False)}
    many = [row(p, look, str(p), slug="soma") for look in (1, 2) for p in (12, 17, 20, 25, 26, 30, 40, 50)]
    assert len(tool.asks(many)["soma"][0]) == core.RIVEN_ASKS + 1
    weekly = """[\n  {\n    itemType: 'Shotgun Riven Mod',\n    compatibility: 'HEK',\n    rerolled: false,\n    avg: 37.5,\n    pop: 4,\n    median: %s\n  },
  {\n    itemType: 'Melee Riven Mod',\n    compatibility: 'ACK & BRUNT',\n    rerolled: false,\n    median: 20\n  },
  {\n    itemType: 'Melee Riven Mod',\n    compatibility: null,\n    rerolled: false,\n    median: 7\n  },
  {\n    itemType: 'Shotgun Riven Mod',\n    compatibility: 'HEK',\n    rerolled: true,\n    median: 100,\n  }\n]"""
    monkeypatch.setattr(tool, "LEAST", 2)
    assert tool.weekly_sold((weekly % 10.5).encode()) == {"hek": 11, "ack_and_brunt": 20}
    with pytest.raises(ValueError):
        tool.weekly_sold(b"[]")
    monkeypatch.setattr(core, "setup_logging", lambda: None)
    monkeypatch.setattr(tool, "read_rows", lambda raw: rows)
    monkeypatch.setattr(tool, "FIRST_DAY", dt.date(2026, 12, 19))
    monkeypatch.setattr(tool, "FIRST_WEEK", dt.date(2026, 12, 7))
    there = {"2026-12-19", "2026-12-21"}
    weeks = {"W50": 8, "W51": OSError("down")}

    def http_bytes(url, timeout=30):
        if "/api/" in url:
            day = url[-10:]
            if day not in there:
                raise urllib.error.HTTPError(url, 404, "no", {}, None)
            return json.dumps([{"type": "file", "path": f"auctions/date={day}/a.parquet"}]).encode()
        if "eeklyRivens" in url:
            got = next((v for k, v in weeks.items() if k in url), 9)
            if isinstance(got, Exception):
                raise got
            return (weekly % got).encode()
        return b""
    monkeypatch.setattr(core, "http_bytes", http_bytes)
    path, old = str(tmp_path / "riven-history.json.gz"), str(tmp_path / "riven-prices.json")
    today, day = dt.date(2026, 12, 23), lambda d: tool.number(dt.date(2026, 12, d))
    saved = lambda: core.riven_file_check(open(path, "rb").read())
    old_day = lambda: json.load(open(old))["day"]
    assert tool.main(path, old, today) == 1                                          # yesterday isn't there yet, the rest is
    assert saved()[0] == day(21) and old_day() == "2026-12-21" and saved()[1]["hek"]["trash"] == [(day(19), 12), (day(21), 12)]
    assert saved()[1]["hek"]["sold"] == [(day(7), 8), (day(21), 9)]                   # one week's source was down
    assert tool.main(path, old, today) == 1
    there.update({"2026-12-20", "2026-12-22"})
    weeks["W51"] = 7
    assert tool.main(path, old, today) == 0 and tool.main(path, old, today) == 3
    assert [d for d, _ in saved()[1]["hek"]["trash"]] == [day(19), day(20), day(21), day(22)] and old_day() == "2026-12-22"
    assert saved()[1]["hek"]["sold"] == [(day(7), 8), (day(14), 7), (day(21), 9)] and saved()[1]["lex"]["offline"]
    monkeypatch.setattr(tool, "read_rows", lambda raw: rows[:1])
    there.add("2026-12-23")
    before = open(path, "rb").read()
    with pytest.raises(SystemExit):                                             # cut off: the old ones stay
        tool.main(path, old, dt.date(2026, 12, 24))
    assert open(path, "rb").read() == before and old_day() == "2026-12-22"


# ---------- prices from relics.run's file of the day ----------

NOW = 20000 * core.DAY + 12 * 3600            # noon UTC: 19999 is the newest day with figures


def _daily_web(monkeypatch, files, now=NOW):
    """relics.run with these files ({day: data or None = 404 or an error to raise}), at a set time. Returns the days asked for."""
    asked = []

    def http_bytes(url, timeout=30, packed=False):
        day = int(core._iso_ts(url[-15:-5] + "T00:00:00+00:00") // core.DAY)
        asked.append(day)
        got = files.get(day)
        if got is None:
            raise urllib.error.HTTPError(url, 404, "nope", {}, None)
        if isinstance(got, Exception):
            raise got
        return json.dumps(got).encode()
    monkeypatch.setattr(core, "http_bytes", http_bytes)
    monkeypatch.setattr(core, "DAILY_FILL", 14)
    monkeypatch.setattr(core, "DAILY_DAYS", 5)
    monkeypatch.setattr(core.time, "time", lambda: now)
    return asked


def _daily_day(day, soma=5, cont=(20, 80)):
    row = lambda i, price, **k: {**_stat_day(day, price, price, 10, **k), "item_id": i}
    return {"Soma Prime Barrel": [row("id-soma", soma, order_type="closed"), row("id-soma", 1, order_type="sell")],
            "Primed Continuity": [row("id-primed-cont", cont[0], order_type="closed", mod_rank=0),
                                  row("id-primed-cont", cont[1], order_type="closed", mod_rank=10)],
            "Ash Prime Set": [row("id-ash-set", 9, order_type="buy")]}                # nobody bought one


def _daily_items():
    return [i for i in CATALOGUE if i["slug"] in ("soma_prime_barrel", "primed_continuity", "ash_prime_set")]


def test_prices_come_from_the_file_of_the_day(data_dir, web, monkeypatch):
    files = {d: _daily_day(d) for d in range(19995, 20000)}
    files[19996] = None                                                   # a day relics.run never had
    asked, cache, seen = _daily_web(monkeypatch, files), {}, []
    items = _daily_items() + [i for i in CATALOGUE if i["slug"] == "akstiletto_prime_barrel"]
    assert core.live_checks(items, "pc") == 1                             # the file doesn't have the Akstiletto
    core.fetch_prices(items, "pc", cache, progress=lambda d, t: seen.append((d, t)), by="steady", split=True)
    assert web.price_calls() == ["akstiletto_prime_barrel"] and seen == [(3, 4), (4, 4)]
    assert cache["soma_prime_barrel"]["steady"] == 5 and cache["soma_prime_barrel"]["n_steady"] == 40
    assert cache["primed_continuity"]["steady"] == 20 and cache["primed_continuity"]["max"]["steady"] == 80
    assert cache["ash_prime_set"]["steady"] is None and cache["ash_prime_set"]["ts_steady"]
    assert core.load_cache("pc")["soma_prime_barrel"]["steady"] == 5
    assert len(core.price_history("pc", "soma_prime_barrel")) == 4
    assert asked == [19999, 19998, 19997, 19996, 19995]                   # newest first, each once
    core.fetch_prices(items[:3], "pc", {}, by="steady")
    core.fetch_trade_prices(items[:3], "pc")
    assert len(asked) == 5 and len(web.price_calls()) == 1                # saved: nothing asked again
    assert core.PastPrices("pc").at(items[1] if items[1].get("ducats") else items[0], NOW)[0] == 5
    files[20000] = _daily_day(20000, soma=9)                              # the next day: only the new file
    monkeypatch.setattr(core.time, "time", lambda: NOW + core.DAY)
    core.fetch_prices(items[:3], "pc", cache, by="steady")
    assert cache["soma_prime_barrel"]["steady"] == 9 and asked[5:] == [20000]
    db = core._daily_db()
    assert db.execute("SELECT MIN(day) FROM sales").fetchone()[0] == 19997  # the oldest days go
    db.close()


def test_an_older_day_thats_cut_off_doesnt_hold_up_the_prices(data_dir, monkeypatch):
    whole = lambda d: {**_daily_day(d), "More": [{**_stat_day(d, 1, 1, 1, order_type="closed"), "item_id": f"id-{i}"} for i in range(9)]}
    files = {d: whole(d) for d in range(19995, 20000)}
    files[19997] = {"Soma Prime Barrel": _daily_day(19997)["Soma Prime Barrel"]}      # 1 item instead of 12
    asked = _daily_web(monkeypatch, files)
    assert core.daily_ready("pc") and 19995 in asked
    db = core._daily_db()
    assert [d for d, in db.execute("SELECT day FROM days ORDER BY day")] == [19995, 19996, 19998, 19999]
    db.close()


def test_a_date_without_a_time_zone_is_utc():
    assert core._iso_ts("2026-11-20") == core._iso_ts("2026-11-20T00:00:00Z") == core._iso_ts("2026-11-20T02:00:00+02:00") == core._day_of("2026-11-20") * core.DAY
    assert core._iso_ts("soon") == 0.0


def test_without_the_file_prices_are_checked_one_by_one(data_dir, web, monkeypatch):
    files = {d: _daily_day(d) for d in range(19995, 19999)}               # yesterday's isn't out
    asked = _daily_web(monkeypatch, files)
    soma = [i for i in CATALOGUE if i["slug"] == "soma_prime_barrel"]
    core.fetch_prices(soma, "pc", {}, by="steady")
    assert web.price_calls() == ["soma_prime_barrel"] and asked == [19999]
    core.fetch_prices(soma, "pc", {}, by="steady")
    assert len(web.price_calls()) == 2 and len(asked) == 1                # not asked for with every check
    for d in range(19995, 20000):
        files[d] = {**_daily_day(d), "More": [{**_stat_day(d, 1, 1, 1, order_type="closed"), "item_id": f"id-{i}"}
                                              for i in range(9)]}
    monkeypatch.setattr(core.time, "time", lambda: NOW + 1801)            # half an hour later it's there
    assert core.daily_ready("pc") and core.live_checks(soma, "pc") == 0
    files[20000] = {"Soma Prime Barrel": _daily_day(20000)["Soma Prime Barrel"]}    # cut off: 1 item instead of 12
    monkeypatch.setattr(core.time, "time", lambda: NOW + core.DAY)
    assert not core.daily_ready("pc") and core.live_checks(soma, "pc") == 1
    assert not core.daily_ready("ps4")


def test_the_file_of_the_day_is_not_used_when_too_many_are_missing(data_dir, monkeypatch):
    asked = _daily_web(monkeypatch, {d: _daily_day(d) for d in range(19995, 20000)})
    monkeypatch.setattr(core, "DAILY_FILL", 3)
    assert not core.daily_ready("pc") and not asked
    os.makedirs(core.HISTORY_ARCHIVE_DIR)                                 # days kept by backfill_history count
    for d in (19995, 19996):
        with core.gzip.open(core.archive_file(core._day_name(d)), "wb") as f:
            f.write(json.dumps(_daily_day(d)).encode())
    monkeypatch.setattr(core, "_daily_failed", {"ts": 0.0})
    assert core.daily_ready("pc") and asked == [19999, 19998, 19997]
    assert os.path.exists(core.archive_file(core._day_name(19999)))       # and the new ones are kept with them


def test_odd_files_of_the_day_never_crash_a_check(data_dir, web, monkeypatch):
    soma = [i for i in CATALOGUE if i["slug"] == "soma_prime_barrel"]
    for bad in (OSError("offline"), [], {"x": 5}, {"x": [5, {"item_id": 3}]}, {}):
        _daily_web(monkeypatch, {19999: bad})
        monkeypatch.setattr(core, "_daily_failed", {"ts": 0.0})
        assert not core.daily_ready("pc")
    ids, rows = core._daily_rows({"x": [{**_stat_day(19999, "9; DROP", 5, True), "item_id": "a", "order_type": "closed",
                                         "subtype": ["x"]}]}, 19999)
    assert ids == {"a"} and rows == [("a", 19999, 0, None, None, None, None, None, 5, None, None, None, None)]
    stop = threading.Event()
    stop.set()
    _daily_web(monkeypatch, {19999: _daily_day(19999)})
    monkeypatch.setattr(core, "_daily_failed", {"ts": 0.0})
    with pytest.raises(core.Stopped):
        core.fetch_prices(soma, "pc", {}, by="steady", stop=stop)


def test_everyone_can_get_the_packed_file(data_dir, monkeypatch, tmp_path):
    asked = _daily_web(monkeypatch, {d: _daily_day(d) for d in range(19995, 20000)})
    items = _daily_items()
    want = core.daily_statistics(items, "pc")
    packed = core.daily_pack()
    assert len(want) == 3 and len(asked) == 5
    monkeypatch.setattr(core, "DAILY_DB", str(tmp_path / "someone_new.db"))      # nothing saved
    monkeypatch.setattr(core, "DAILY_URL", "https://example.test/prices.gz")
    got = {"file": b"not a file"}
    relics_run = core.http_bytes
    monkeypatch.setattr(core, "http_bytes", lambda url, timeout=30: got["file"] if url == core.DAILY_URL else relics_run(url))
    assert core.daily_statistics(items, "pc") == {} and len(asked) == 5          # broken: one by one
    monkeypatch.setattr(core, "_daily_failed", {"ts": 0.0})
    got["file"] = packed
    got_now = core.daily_statistics(items, "pc")
    assert {r.pop("file_day") for r in got_now.values()} == {19999} and {r.pop("file_day") for r in want.values()} == {None}
    assert got_now == want and len(asked) == 5                                   # the same as from relics.run
    assert core.daily_newest("pc") == 19999 and core.daily_newest("ps4") is None
    entry = {"ts_steady": NOW, "steady": 5, "file_day": 19998}
    assert not core.steady_fresh(entry, NOW) and core.steady_fresh({**entry, "file_day": 19999}, NOW)   # (checked today, from the day before's)
    for late, left in (1, 0), (2, 0), (3, 3):                                    # the job didn't run: a few days that's
        monkeypatch.setattr(core.time, "time", lambda: NOW + late * core.DAY)    # good enough, then one by one
        assert core.live_checks(items, "pc") == left and len(asked) == 5         # the app never asks relics.run


def test_nothing_is_skipped_or_asked_about_with_the_file(data_dir, web, monkeypatch):
    _daily_web(monkeypatch, {d: _daily_day(d) for d in range(19995, 20000)})
    core.save_cache("pc", {"soma_prime_barrel": {"steady": 1, "n_steady": 40, "ts_steady": NOW - 2 * core.DAY,
                                                 "fmt_steady": core.STEADY_FORMAT}})
    asks, low = [], []
    only = {core.norm("Soma Prime Barrel")}
    core.scan(40, "steady", catalogue=CATALOGUE, only_names=only, below=low, ask=asks.append)
    assert [r["steady"] for r in low] == [5] and not asks and not web.price_calls()   # (far too cheap: used to be skipped)


def test_trade_counts_come_from_the_file(data_dir, web, monkeypatch):
    _daily_web(monkeypatch, {d: _daily_day(d) for d in range(19995, 20000)})
    soma = [i for i in CATALOGUE if i["slug"] == "soma_prime_barrel"]
    assert core.daily_ready("pc")                                    # (Check prices got the file, counting never does)
    pop = core.fetch_popularity(["soma_prime_barrel", "axi_a1_relic"], "pc", trades=True, items=soma)
    assert pop["soma_prime_barrel"]["trades"] == 50 and pop["axi_a1_relic"]["trades"] == 300
    assert web.price_calls() == ["axi_a1_relic"]


# ---------- learning the letters of trade chat ----------

def _chat_row(text, font=None, smudge=(), read=None, off=()):
    """A new row as RqRead gives it with `more`: drawn in the built-in letters (or font), smudge = letters that look half
    like another one, read = what it was taken for, off = letters that fit badly without looking like another."""
    import base64
    font, drawn = dict(font or core._unpack_font(core.CHAT_FONT)), text.replace("\x01", " ")
    for i in smudge:
        if text[i].isalnum():
            adv, dots = font[text[i]]
            other = min((c for c in font if c.isalnum() and c != text[i]), key=lambda c: abs(font[c][0] - adv))
            both = {k: (dots.get(k, 0) + font[other][1].get(k, 0)) // 2 for k in {*dots, *font[other][1]}}
            font[chr(0xe000 + i)] = adv, both
            drawn = drawn[:i] + chr(0xe000 + i) + drawn[i + 1:]
    ink, pens = core._draw_letters(drawn, font)
    text = read or text
    return [10, text, pens[-1] // 4, text, pens, [500 if i in smudge else 215 if i in off else 20 for i in range(len(text))],
            base64.b64encode(ink).decode()]


NAMES = {"Arcane Grace", "Ash Prime", "Axi N1 Relic", "Axi N7 Relic", "Ambush Boltor"}
NOON = time.mktime((2026, 12, 22, 13, 6, 30, 0, 0, -1))


def test_chat_font_packs_and_unpacks():
    font = core._unpack_font(core.CHAT_FONT)
    assert len(font) > 90 and core._unpack_font(core._pack_font(font)) == font


def test_chat_learns_only_from_what_it_can_be_sure_of(data_dir):
    learner = core.ChatLearner(NAMES)
    learner.saw([_chat_row("[13:06] Some_One: WTB [Arcane Grace] 35p"),          # the clock says 13:06 too
                 _chat_row("[13:05] Some_One: WTB [Ambush Boltor]", read="[13:05] Some_One: WTB [Ambvsh Boltor]"),    # one letter off: can only be that one
                 _chat_row("[13:05] Some_One: WTB [Axi N1 Relic] [Unknown Thing]"),     # N1 or N7? and no item at all
                 _chat_row("[13:05] Some_One: WTB [Arcxxe Grace]")], NOON)
    assert [(p["read"], p["right"]) for p in learner.pieces] == [
        ("[Arcane Grace]", "[Arcane Grace]"), ("WT", "WT"), ("[13:06]", "[13:06]"), ("[Ambvsh Boltor]", "[Ambush Boltor]"),
        ("WT", "WT"), ("WT", "WT"), ("WT", "WT")]
    learner.save()
    assert "Some_One" not in open(core.CHAT_FONT_FILE, encoding="utf-8").read()  # only the piece, never the name
    assert not os.path.exists(core.CHAT_LINES_FILE)                              # nothing it wasn't sure about
    assert core.ChatLearner(NAMES).counts == learner.counts


def test_chat_other_tabs_are_left_alone(data_dir):
    learner = core.ChatLearner(NAMES)
    learner.saw([_chat_row("[13:06] Friend: see you at [Arcane Grace]", smudge=[12]), _chat_row("[13:06] Me: ok")], NOON)
    assert not learner.pieces and not learner.new_lines


def test_chat_lines_from_recruiting_are_kept_too(data_dir):
    learner, other = core.ChatLearner(NAMES), _chat_row("[13:05] Other\x01 : Lf icebind")
    row = lambda text: _chat_row(text, smudge=[text.index("0k")])
    learner.saw([row("[13:05] Bob\x01 : H [Arcane Grace] 0k 2/4"), other], NOON)
    assert not learner.new_lines and not learner.pieces                         # only while the Recruiting tab is open
    learner.saw([row("[13:05] Bob\x01 : H [Arcane Grace] 0k 2/4"), other], NOON, recruit=True)
    learner.saw([row("[13:06] Bob\x01 : H [Arcane Grace] 0k 3/4"), other], NOON, recruit=True)            # one more joined: no second look
    assert [core.chat_line_doubts(x) for x in learner.new_lines] == [["0k"]]
    assert "[Arcane Grace]" in [p["right"] for p in learner.pieces]
    learner = core.ChatLearner(NAMES)
    learner.saw([row("[13:05] Bob\x01 : you 0k there"), _chat_row("[13:05] Me\x01 : yes, sleepy")], NOON, recruit=True)      # (a DM, opened that very moment)
    assert not learner.new_lines


def test_reader_tells_the_learner_that_recruiting_is_open(monkeypatch):
    reader, got = core.ScreenReader(), []
    monkeypatch.setattr(reader, "_ask", lambda *a: {"chat": []})
    reader.learner = types.SimpleNamespace(saw=lambda rows, recruit: got.append(recruit))
    for tab, ago in (("recruit", 0), ("recruit", 5), ("trade", 0), ("private", 0)):
        reader.tab, reader.tab_at = tab, time.monotonic() - ago
        reader.read_chat(0, 0, 10, 10)
    assert got == [True, False, False, False]


def test_chat_lines_it_isnt_sure_about_are_kept_until_checked(data_dir):
    learner = core.ChatLearner(NAMES)
    other = _chat_row("[13:05] Other: WTS stuff")
    read = "[13:05] S0me_One\x01 : WTB [Arcane Grace]"
    for _ in range(2):                                                          # the same row again: once is enough
        learner.saw([_chat_row(read, smudge=[9]), other, _chat_row("[13:05] Covered: WTB this and that",
                                                                  smudge=range(8, 30)),
                     _chat_row("[13:05] Covered:          ore than that", smudge=[27])], NOON)
    learner.save()
    line, = core.chat_lines_to_check()
    assert core.chat_line_doubts(line) == ["S0me_One" + core.CHAT_PICTURE]
    assert core.chat_line_text(line) == read.replace("\x01", core.CHAT_PICTURE)
    assert core.chat_line_picture(line).startswith(b"P5 ")
    core.check_chat_line(line["id"], core.chat_line_text(line).replace("S0me", "Some"))
    assert core.chat_lines_to_check() == [] and len(learner.examples()[0]) >= 1
    assert core._load_chat_lines()[0]["right"] == read.replace("S0me", "Some")
    learner.new_lines = [{**line, "id": "2", "read": "x"}]
    learner.save()
    core.check_chat_line("2", None)                                             # can't tell: gone
    assert core.chat_lines_to_check() == [] and len(core._load_chat_lines()) == 1
    core.forget_chat_lines()
    core.forget_chat_lines()
    assert not os.path.exists(core.CHAT_LINES_FILE)


def test_chat_letters_that_cant_be_another_arent_doubted(data_dir):
    """Every W fits the built-in one badly (~210), but nothing else fits any better."""
    learner = core.ChatLearner()
    learner.saw([_chat_row("[13:05] Ann: WTB stuff", off=[13]), _chat_row("[13:05] Bob: WTB more")], NOON)
    assert not learner.new_lines and learner.pieces[0]["right"] == "WT"


def test_chat_rows_with_letters_blotted_out_arent_asked_about(data_dir):
    learner = core.ChatLearner(NAMES)
    other = _chat_row("[13:05] Other: WTS stuff")
    row = lambda text: _chat_row(text, smudge=[text.index("0k")])
    learner.saw([row("[13:05] Some_One\x01 : WTB [Arcane G\x01ace] 0k"), other], NOON)
    assert not learner.new_lines and [p["right"] for p in learner.pieces] == ["WT", "WT"]
    learner.saw([row("[13:05] Some_One\x01WTB>> [Arcane Grace] 0k"), other], NOON)
    assert len(learner.new_lines) == 1                                          # the name's own picture is no blot


def test_chat_box_edge_isnt_a_letter_to_ask_about(data_dir):
    learner = core.ChatLearner(NAMES)
    other = _chat_row("[13:05] Other: WTS stuff")
    learner.saw([_chat_row(" l[13:05] Some_One: WTB 0k", smudge=[1]), other], NOON)
    assert not learner.new_lines
    learner = core.ChatLearner(NAMES)
    learner.saw([_chat_row(" l[13:06] Some_One: WTB stuff"), _chat_row("' j[12:05] Other: WTS stuff")], NOON)
    assert [p["right"] for p in learner.pieces if ":" in p["right"]] == ["[13:06]"]     # nor in the way of the time
    for edge in (" l", "' j", ""):                                              # once is enough, whatever the edge looks like
        row = edge + "[13:05] Some_One\x01: WTB 0k"
        learner.saw([_chat_row(row, smudge=[row.index("0k")]), other], NOON)
    line, = learner.new_lines
    assert core.chat_line_doubts(line) == ["0k"]
    old = {**line, "id": "old", "odd": [1]}
    core._write_json(core.CHAT_LINES_FILE, {"lines": [old, line]})
    assert core.chat_lines_to_check() == [line]


def test_chat_lines_nobody_needs_to_check_arent_kept(data_dir):
    learner = core.ChatLearner(NAMES)
    other = _chat_row("[13:05] Other: WTS stuff")
    def keeps(text, doubt):
        learner.new_lines.clear()
        learner.saw([_chat_row(text, smudge=[text.index(doubt)]), other], NOON)
        return len(learner.new_lines)
    assert not keeps("[13:05] Some0", "0")                              # chat opening: only part of the name is there
    assert not keeps("[13:05] So\x01e0One\x01: WTB Bite", "0")          # something over the name
    assert not keeps("[13:05] Some_One\x01: WTB [Bi\x01] -> 80 0k", "0k")     # something bright behind a word
    assert not keeps("[13:05] Some_One\x01: WTB Bite", "05")            # only the time
    assert keeps("[13:05] Some_One\x01: WTB \x01 0k", "0k")              # a picture of its own is fine
    assert not keeps("[13:07] Some_One\x01: WTB \x01 0k", "0k")          # the same message again
    assert keeps("[13:07] Some_Two\x01: WTB \x01 0k", "0k")


def test_chat_message_partly_covered_later_is_kept_as_it_was():
    look = lambda text, best, when="16:25": core.messages_in_chat([(10, f"[{when}] Some_One\x01 : {text}", 300)], best)[0][2]
    best = {}
    assert look("wtb hydroid prime syst", best) == "wtb hydroid prime syst"
    assert look("wtb hydroid prime system 20\x02", best) == "wtb hydroid prime system 20p"     # more of it: better
    assert look("wtb hydroid prime syste\x01p", best) == "wtb hydroid prime system 20p"        # the mouse on the m
    assert look("wtb hyd", best) == "wtb hydroid prime system 20p"
    assert look("wtb hyd", best, "16:28") == "wtb hyd"                                          # another message
    assert look("WTS [Bite]", best) == "WTS [Bite]"                                             # nothing like it
    for n in range(300):
        look("wtb [Flow]", best, f"{n // 60:02}:{n % 60:02}")
    assert len(best) == 200
    rows = [(10, "[16:25] Some_One\x01 : wtb hyd", 300)]
    assert core.messages_in_chat(rows)[0][2] == "wtb hyd"                                       # nothing remembered: as it is


def test_chat_pieces_make_room_for_rare_letters(data_dir, monkeypatch):
    monkeypatch.setattr(core, "LEARN_MAX", 3)
    monkeypatch.setattr(core, "LEARN_PIECES", 5)
    learner = core.ChatLearner(NAMES)
    row = lambda n, name: _chat_row(f"[13:05] Buyer{'abcdefgh'[n]}: buying [{name}]")
    chat = [_chat_row("[13:05] Other: WTS stuff"), _chat_row("[13:05] Another: WTS stuff")]
    for x in chat:                                                              # (already read: only there to say it's trade chat)
        del x[3:]
    learner.pieces = [{"read": "[Arcane Grace]", "right": "[Arcane Grace]", "pens": [], "ink": "x"} for _ in range(5)]
    for p in learner.pieces:
        learner._count(p)
    learner.saw([row(0, "Arcane Grace"), *chat], NOON)
    assert learner.counts["G"] == 5                                             # plenty of those
    learner.saw([row(1, "Ambush Boltor"), *chat], NOON)
    assert len(learner.pieces) == 5 and learner.counts["B"] == 1 and learner.counts["G"] == 4


def test_chat_lines_kept_by_the_first_version_are_left_out(data_dir):
    line = {"id": "old", "read": "[13:05] Some_One\x01: 0k", "ink": "x"}
    core._write_json(core.CHAT_LINES_FILE, {"lines": [line, {**line, "id": "new", "odd": [18]}, {**line, "id": "ok", "right": "x"}]})
    assert [x["id"] for x in core._load_chat_lines()] == ["new", "ok"]


def test_chat_lines_kept_dont_pile_up(data_dir):
    learner = core.ChatLearner()
    learner.new_lines = [{"id": str(n), "read": f"[13:05] Some_One\x01: {n}", "ink": "x", "pens": [], "odd": [18]} for n in range(core.CHAT_LINES_MAX + 20)]
    learner.save()
    assert [x["id"] for x in core.chat_lines_to_check()][::core.CHAT_LINES_MAX - 1] == ["20", str(core.CHAT_LINES_MAX + 19)]


class LetterReader:
    """Stands in for ScreenReader.check: misfits by the font in use; a learned `breaks` is taken for an h."""
    def __init__(self, tests, breaks):
        self.font, self.tests, self.breaks = core.CHAT_FONT, tests, breaks
        self.base = core._unpack_font(core.CHAT_FONT)

    def use_font(self, packed):
        self.font = packed

    def check(self, inks):
        import base64
        font, out = core._unpack_font(self.font), []
        for ink in inks:
            text, pens = self.tests.get(ink) or ("?", [])
            said = text.replace(self.breaks, "h") if self.breaks and font[self.breaks] != self.base[self.breaks] else text
            out.append((said, sum(core._misfit(base64.b64decode(ink), p, font[c]) for p, c in zip(pens, text))))
        return out


@pytest.mark.parametrize("breaks, learned", [("", "Ab"), ("b", "A")])
def test_chat_font_keeps_only_letters_that_read_better(data_dir, breaks, learned):
    import base64
    base = core._unpack_font(core.CHAT_FONT)
    game = dict(base)                                                           # in the game A and b are fainter than built in
    for c in "Ab":
        game[c] = base[c][0], {k: v * 7 // 10 for k, v in base[c][1].items()}
    names = [f"Ambush {w}" for w in ("Boltor", "Braton", "Latron", "Lex", "Nikana", "Orthos", "Paris", "Soma", "Tigris", "Torid")]
    learner = core.ChatLearner(names)
    for n in range(4):
        for name in names:
            learner.saw([_chat_row(f"[13:0{n}] Some_One: WTB [{name}]", game), _chat_row("[13:05] Other: WTS stuff")], NOON)
    learner.pieces = [p for p in learner.pieces if p["right"] in {f"[{n}]" for n in names}]     # (without WTB, WTS)
    assert len(learner.pieces) == 40
    pad = bytes(6 * 20)
    reader = LetterReader({base64.b64encode(pad + core._unpack_ink(p["ink"])).decode(): (p["right"], [x + 24 for x in p["pens"]])
                           for p in learner.pieces}, breaks)
    assert learner.relearn(reader) and learner.learned == learned               # (the others fit well: left alone)
    new = core._unpack_font(reader.font)
    far = lambda font: sum(abs(game["A"][1].get(k, 0) - font["A"][1].get(k, 0)) for k in base["A"][1])
    assert far(new) < far(base) * 2 / 3                                         # each quarter-pixel place has seen ~7 of the 30
    assert (new["b"] == base["b"]) is bool(breaks) and new["8"] == base["8"]
    assert core.ChatLearner(names).font == reader.font                          # and it's there the next time


def test_chat_font_that_reads_no_better_isnt_used(data_dir):
    learner = core.ChatLearner()
    reader = LetterReader({}, "")
    learner.make_font = lambda examples: ({**learner.base, "b": learner.base["d"]}, "b")
    learner.examples = lambda: ([], [{"right": "[Bite]", "ink": core._pack_ink(bytes(200))}] * 10)
    assert learner.relearn(reader) is False and learner.font is None and reader.font == core.CHAT_FONT


def test_chat_font_learned_on_another_built_in_one_isnt_used(data_dir):
    core._write_json(core.CHAT_FONT_FILE, {"base": 1, "font": "old", "learned": "b", "pieces": []})
    assert core.ChatLearner().font is None
    for damaged in ("AAAA", "x", 5):
        core._write_json(core.CHAT_FONT_FILE, {"base": core.ChatLearner._base_id(), "font": damaged, "pieces": []})
        assert core.ChatLearner().font is None
    core._write_json(core.CHAT_FONT_FILE, ["odd"])
    assert core.ChatLearner().pieces == []


def test_chat_link_names():
    item = lambda name: {"slug": name.lower().replace(" ", "_"), "i18n": {"en": {"name": name}}}
    assert core.chat_link_names([item("Arcane Grace"), item("Ash Prime Set"), item("Ash Prime Systems Blueprint"),
                                 item("Ash Prime Blueprint")]) == {"Arcane Grace", "Ash Prime", "Ash Prime Systems"}


# ---------- ranking trades ----------

def test_rate_price_is_ok_at_the_market_price():
    rate = core.rate_price
    assert [rate(p, 50) for p in (49, 50, 54, 55, 62, 63, 200)] == ["Bad", "OK", "OK", "Good", "Good", "Great", "Great"]
    assert rate(52, 52.4) == "OK" and rate(51, 52.4) == "Bad"                  # whole plat: 52 isn't under 52.4
    assert rate(4, 3) == "OK" and rate(5, 3) == "Good" and rate(8, 3) == "Great"    # cheap things: 1p over is nothing
    assert [rate(p, 50, buying=True) for p in (51, 50, 46, 45, 40, 25, 0)] == \
        ["Bad", "OK", "OK", "Good", "Great", "Great", "Great"]
    assert rate(None, 50) is None and rate(50, None) is None and rate(50, 0) is None
    assert list(core.DEAL_COLORS) == core.DEAL_LEVELS


_item = lambda slug, name, tags, **more: {"slug": slug, "tags": tags, "i18n": {"en": {"name": name}}, **more}
TRADE_DAY = 20000                                                             # the trades below are on this day
_ref = "/Lotus/Trade/".__add__
RANK_CAT = [
    _item("sol_prime_set", "Sol Prime Set", ["prime", "set", "weapon"], setRoot=True, gameRef=_ref("Sol")),
    _item("sol_prime_blueprint", "Sol Prime Blueprint", ["prime", "weapon", "blueprint"], gameRef=_ref("SolBp")),
    _item("sol_prime_barrel", "Sol Prime Barrel", ["prime", "weapon", "component"], gameRef=_ref("SolBarrel")),
    _item("arcane_test", "Arcane Test", ["arcane_enhancement"], gameRef=_ref("Arcane"), maxRank=5),
    _item("big_mod", "Big Mod", ["mod"], gameRef=_ref("ModSPSubMod"), maxRank=10),
    _item("legendary_fusion_core", "Legendary Fusion Core", ["fusion core"], gameRef=""),
]


def _rank_trade(plat, gave=(), got=(), ranks=None, day=TRADE_DAY):
    gave, got = [(_ref(p) if "/" not in p else p, n) for p, n in gave], [(_ref(p) if "/" not in p else p, n) for p, n in got]
    t = {"ts": day * core.DAY + 3600, "user": "Someone", "plat_in": max(plat, 0), "plat_out": max(-plat, 0),
         "gave": gave, "got": got, "gave_ranks": ranks or [None] * len(gave), "got_ranks": [None] * len(got)}
    if plat:
        t["got" if plat > 0 else "gave"].append((core.PLAT_PATH, abs(plat)))
        t["got_ranks" if plat > 0 else "gave_ranks"].append(None)
    return t


@pytest.fixture
def rater(data_dir):
    days = lambda p, sales=9: {TRADE_DAY - n: (p, p, sales) for n in range(1, 8)}
    core.record_price_history("pc", {
        "sol_prime_set": {**days(50), TRADE_DAY: (500, 500, 9), TRADE_DAY - 40: (5, 5, 9)},
        "sol_prime_blueprint": days(10, 0), "sol_prime_barrel": days(12),
        "arcane_test#0": days(4), "arcane_test#5": days(60), "big_mod#10": days(70), "legendary_fusion_core#": days(80)})
    return core.TradeRater(RANK_CAT, core.PastPrices("pc"), {_ref("Sol"): {_ref("SolBarrel"): 2}})


def test_trades_are_ranked_by_the_price_on_their_day(rater):
    level = lambda *a, **k: (lambda d: (d["level"], d["steady"]))(rater.rate([_rank_trade(*a, **k)]))
    whole = [("SolBp", 1), ("SolBarrel", 2)]
    assert level(49, whole) == ("Bad", 50)                                    # the set's price, not its parts'; not
    assert level(50, whole) == ("OK", 50) and level(63, whole) == ("Great", 50)   # the day of the trade itself
    assert level(34, [("SolBp", 1), ("SolBarrel", 1)]) == ("Great", 22)       # a set takes 2 barrels
    assert level(62, whole + [("SolBarrel", 1)]) == ("OK", 62)                # a spare one on top
    assert level(-30, got=whole) == ("Great", 50) and level(-51, got=whole) == ("Bad", 50)
    assert level(80, [("ModSPMod", 1)], ranks=[10]) == ("Good", 70)           # warframe.market says ...SPSubMod
    assert level(80, [("/AF_Special/Legendary Fusion Core", 1)]) == ("OK", 80)
    assert rater.rate([_rank_trade(10, [("SolBp", 1)])])["thin"]              # no sales that week
    assert level(28, whole, [("SolBarrel", 2)]) == ("OK", 50)                 # what else you got counts: 28 + 24
    two = [_rank_trade(30, [("SolBp", 1)]), _rank_trade(33, [("SolBarrel", 2)])]
    assert rater.rate(two)["level"] == "Great" and rater.rate(two)["steady"] == 50        # a set in two trades


def test_arcane_ranks_come_from_what_was_paid(rater):
    ranks = lambda *a: [x[2] for x in rater.rate([_rank_trade(*a)])["things"]]
    assert ranks(75, [("Arcane", 1)]) == [5] and ranks(5, [("Arcane", 1)]) == [0]
    assert ranks(20, [("Arcane", 6)]) == [0] and ranks(110, [("Arcane", 2)]) == [5]
    assert ranks(72, [("Arcane", 1), ("Arcane", 3)]) == [5, 0]                # two lines: two different ranks


def test_trades_that_cant_be_ranked(rater):
    why = lambda *a, **k: (lambda d: (d["level"], d["why"]))(rater.rate([_rank_trade(*a, **k)]))
    assert why(90, [("/AF_Special/Riven/Lato/Sati-argi", 1)]) == (None, "riven")
    assert why(90, [("SolBp", 1), ("Unknown", 1)]) == (None, "other")
    assert why(90, [("ModSPMod", 1)], ranks=[4]) == (None, "price")
    assert why(90, [("SolBp", 1)], day=TRADE_DAY + 60) == (None, "price")     # nothing saved near that day
    assert rater.rate([_rank_trade(0, [("SolBp", 1)])]) is None               # a gift


def test_trade_prices_are_fetched_once(data_dir, monkeypatch):
    now = time.time()
    today = int(now // core.DAY)
    iso = lambda n: time.strftime("%Y-%m-%dT00:00:00.000+00:00", time.gmtime((today - n) * core.DAY))
    rows = [{"datetime": iso(n), "median": p, "moving_avg": p, "volume": 5, "mod_rank": r}
            for n in (9, 8) for r, p in ((0, 4), (10, 60))]
    monkeypatch.setattr(core, "get_v1", lambda path, platform: {"payload": {"statistics_closed": {"90days": rows}}})
    mod, old = RANK_CAT[4], now - 100 * core.DAY
    past = core.PastPrices("pc")
    assert past.missing(mod, now, 10) and past.missing(mod, now - 8 * core.DAY, 10)
    assert not past.missing(mod, old, 10)                                     # warframe.market only has 90 days
    core.fetch_trade_prices([mod], "pc")
    past = core.PastPrices("pc")
    assert past.at(mod, now - 7 * core.DAY, 10) == (60, False) and past.at(mod, now - 7 * core.DAY, 0) == (4, False)
    assert not past.missing(mod, now - 5 * core.DAY, 10)                      # no sales since, but it was asked
    assert core.price_history("pc", "big_mod") == []                          # its ranks aren't mixed up


def test_names_that_fit_counts_the_rest():
    names = ["Zephyr Prime Systems", "Oberon Prime Neuroptics", "Bite"]
    text = lambda room: core.names_that_fit(names, lambda t: len(t) <= room)
    assert text(99) == "Zephyr Prime Systems, Oberon Prime Neuroptics, Bite"
    assert text(50) == "Zephyr Prime Systems, Oberon Prime Neuroptics +1"
    assert text(23) == "Zephyr Prime Systems +2"
    assert text(15) == "Zephyr Prim… +2" and text(3) == ""
    assert core.names_that_fit([], len) == ""


def test_a_set_without_parts_has_nothing_to_sell_as():
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    cache = {"kronen_prime_set": {"steady": 50, "n_steady": 10},
             "kronen_prime_blade": {"steady": 10}, "kronen_prime_handle": {"steady": 20}}
    row = items["kronen_prime_set"]
    assert core.item_values(row, cache)["sell_as"] == "parts"
    none = {**row, "parts": [{**p, "have": 0} for p in row["parts"]]}
    assert not core.item_values(none, cache).get("sell_as")


def test_custom_messages_hide_and_show_prices():
    """d, Dec 23: sets sent to Custom messages had prices that couldn't be taken off."""
    items = [f"[Frame{i:02} Prime] {60 - i}p" for i in range(48)]
    names = [i.rsplit(" ", 1)[0] for i in items]
    priced = "\n".join(core.chat_messages(items, start="WTS"))
    text, hidden = core.hide_prices(priced)                              # also for a list sent before this existed
    assert text == "\n".join(core.chat_messages(names, start="WTS"))     # split again: fewer, fuller messages
    assert len(text.splitlines()) < len(priced.splitlines())
    assert core.custom_price_state(priced) == (True, False) and core.custom_price_state(text, hidden) == (False, True)
    assert core.show_prices(text, hidden) == priced
    # changed by hand in between: every item still gets its own price, and nothing gets too long
    first, rest = text.split("\n", 1)
    back = core.show_prices(first.replace(names[0] + " ", "") + "\n" + rest, hidden)
    assert items[0] not in back and all(i in back for i in items[1:])
    assert all(core.chat_length(m) <= core.CHAT_MAX_LEN for m in back.splitlines())
    # hiding twice keeps the first ones
    text2, hidden2 = core.hide_prices(text + " [New Prime] 5p", hidden)
    assert hidden2 == {**hidden, "[New Prime]": ["5p"]} and "5p" not in text2


def test_custom_messages_hide_prices_in_your_own_text():
    own = "WTS [Sobek Cronican] 200p, pm me\n\nWTS [Primed Flow] r10 46p | [Ash Prime] bp - 20p each\nWTB all relics 5p\n  hi 30p"
    text, hidden = core.hide_prices(own)
    assert text == "WTS [Sobek Cronican], pm me\n\nWTS [Primed Flow] r10 | [Ash Prime] bp\nWTB all relics 5p\n  hi 30p"
    assert hidden == {"[Sobek Cronican]": ["200p"], "[Primed Flow] r10": ["46p"], "[Ash Prime] bp": ["20p each"]}
    assert core.show_prices(text, hidden) == own.replace(" - 20p", " 20p")
    two = "WTS [A] 10p\nWTS [B] 20p"                                    # your own two messages stay two
    assert core.hide_prices(two)[0] == "WTS [A]\nWTS [B]"
    same, kept = core.hide_prices("[A] 10p [A] [A] 30p")                # the same item twice, one without a price
    assert core.show_prices(same, kept) == "[A] 10p [A] [A] 30p"


def test_custom_messages_rivens_stay_at_5_a_message():
    items = [f"[Lex Critacan{i}] 1{i}00p" for i in range(9)]
    for links in (core.RIVEN_MAX_LINKS, None):
        text, hidden = core.hide_prices("\n".join(core.chat_messages(items, "WTS", max_links=5)), links=links)
        assert [m.count("[") for m in text.splitlines()] == [5, 4]
        assert core.show_prices(text, hidden, links).count("p") == 9


def test_short_relic_messages():
    """d, Dec 23, with a chat line that names each era once: 'a good way to fit a lot of relics in a small space'."""
    link = lambda n: f"[{n} Relic]"
    some = [link(n) for n in ("Meso K4", "Lith C8", "Axi A10", "Lith C3", "Axi A2", "Meso C4")]
    assert core.short_relics(some) == "Lith C3,C8 Meso C4,K4 Axi A2,A10"
    assert core.short_relics(["[Lith C3 Relic] 12p", "[Neo Z1 Relic]", "[Lith C4 Relic] 8p"]) == "Lith C3 12p, C4 8p Neo Z1"
    many = [link(f"{era} {c}{n}") for n in range(1, 10) for c in "ABCDE" for era in ("Neo", "Lith", "Axi")]
    msgs = core.chat_messages(many, "WTB relics", "6:15p", join=core.short_relics)
    assert all(m.startswith("WTB relics Lith ") and m.endswith(" 6:15p") and core.chat_length(m) <= 180 for m in msgs)
    assert len(msgs) * 4 < len(core.chat_messages(many, "WTB relics", "6:15p"))
    found = [r for m in msgs for era, ns in re.findall(r"(Lith|Neo|Axi) (\S+)", m) for r in (f"{era} {n}" for n in ns.split(","))]
    assert sorted(found) == sorted(n[1:-len(" Relic]")] for n in many)     # nothing lost, nothing twice
    assert set(re.findall(r"[A-E]\d", msgs[0])) >= {"A1", "E2"}            # the first ones of the list go first


# ---------- the sheet of good rolls (made-up rows, not the real sheet's) ----------
def roll_sheet_text(rows, least=0):
    """A sheet in the public one's shape: the abbreviations on top, then a row per kind of roll."""
    out = [["ABBREVIATIONS", "", "", "", "", "", "By Someone", "", "", "", ""], ["Multishot", "MS"] + [""] * 9,
           ["Name", "Positives (P)", "", "", "", "", "Negatives", "", "NOTES", "", ""]]
    out += [[w, *pos, *[""] * (5 - len(pos)), neg, "", note, "", ""] for w, pos, neg, note in rows]
    out += [[f"[Filler {n}]", "MS", "CD", "DMG", "", "", "Z", "", "", "", ""] for n in range(least)]
    text = io.StringIO()
    csv.writer(text, quoting=csv.QUOTE_ALL).writerows(out)
    return text.getvalue()


ROLL_ROWS = [("[Sobek]", ["MS", "CD > FR", "NONE / DMG > TOX"], "Z > REC / AMMO(inc)", "first note"),
             ("", [], "", "goes on"), ("", ["TOX", "DMG", "MS*"], "", "* second"),
             ("[Hek]", ["AS", "RNG", "CD > ELEC(infl)"], "FIN / EFF", ""),
             ("[Vinquibus] (Rifle)", ["MS", "CD", "CC"], "Z", ""), ("[Vinquibus] (Melee)", ["CC", "CD", "DMG"], "EFF", ""),
             ("[Latron]", ["MS / CD / CC / DMG"], "Z", "any three"), ("[Penta]", ["ANY", "NONE", "MC"], "ANY", "")]


def roll_sheet():
    return {"weapons": core.parse_riven_sheet(roll_sheet_text(ROLL_ROWS, core.RIVEN_SHEET_LEAST))}


def second_sheet_tabs(least=200):
    """The second sheet's tabs by name, in its shape: a cell with every roll, "or" between them."""
    head = ["WEAPON", "POSITIVE STATS:", "", "", "NEGATIVE STATS:", "", "Notes:"]
    rows = {"INFO": [["good rolls", ""], ["put together by: Someone Else", ""]],
            "primary": [head, ["sobek", "CD/MS/DMG/ CORRO/WeakDMG or TOX DTC/DTG/DTO", "", "", "ZOOM/REC", "", "(NOTE: two\nlines)"],
                        ["vinquibus", "CC CD DMG", "", "", "ZOOM", "", ""], ["", "NOTE: something else", "", "", "", "", ""]]
            + [[f"filler {n}", "CD MS", "", "", "ZOOM", "", ""] for n in range(least)],
            "melee": [head, ["vinquibus", "CC/CD/IC", "", "", "EFF / SLIDE", "", ""], ["odd", "NEWSTAT", "", "", "", "", ""]]}
    out = {}
    for tab in ("INFO", *core.RIVEN_SHEET2_TABS):
        text = io.StringIO()
        csv.writer(text, quoting=csv.QUOTE_ALL).writerows(rows.get(tab, [head]))
        out[tab] = text.getvalue()
    return out


def sheets_on_google(tabs, first=None):
    """http_bytes for both sheets."""
    return lambda url, **k: (tabs[url.rpartition("=")[2]] if url.startswith(core.RIVEN_SHEET2_URL)
                             else first or roll_sheet_text(ROLL_ROWS, 200)).encode()


def test_the_second_riven_sheet_is_kept_beside_the_first(monkeypatch, tmp_path):
    # d, Dec 24: "Show both" (the ratings stay on the first)
    monkeypatch.setattr(core, "RIVEN_SHEET_FILE", str(tmp_path / "sheet.json"))
    rate = lambda: core.riven_rating({"weapon": "Sobek", "type": "Shotgun", "pos": [{"stat": "Toxin"}, {"stat": "Corpus"}],
                                      "neg": [{"stat": "Zoom"}]}, core.riven_rolls())["rank"]
    monkeypatch.setattr(core, "http_bytes", sheets_on_google({}))                            # (no second one: the first still comes)
    core.update_riven_sheet()
    before = rate()
    assert core.second_rolls("Sobek", core.load_riven_sheet()) == []
    monkeypatch.setattr(core, "http_bytes", sheets_on_google(second_sheet_tabs()))
    assert core.update_riven_sheet() == 206
    sheet = core.load_riven_sheet()
    assert sheet["second"]["by"] == "Someone Else" and sheet["second"]["ts"] == sheet["ts"] and rate() == before
    names = lambda roll: [[s for s, _extra in slot[0]] for slot in roll["pos"]]
    pool, toxin = core.second_rolls("Kuva Sobek", sheet)
    assert names(pool) == [["Crit Damage", "Multishot", "Damage"], ["Corrosive", "Weak Point Damage"]] and pool["two"] is None
    assert names(toxin) == [["Toxin"], ["Corpus", "Grineer", "Orokin"]] and toxin["two"] == 1
    assert pool["neg"] == toxin["neg"] and [s for s, _extra in toxin["neg"][0]] == ["Zoom", "Recoil"]        # one list for the weapon
    melee, = core.second_rolls("Vinquibus (Melee)", sheet)
    assert melee["any"] and [s for s, _extra in melee["neg"][0]] == ["Heavy Attack Efficiency", "Slide Crit Chance"]
    assert names(core.second_rolls("Vinquibus", sheet)[0]) == [["Crit Chance"], ["Crit Damage"], ["Damage"]]
    assert core.second_rolls("Torid", sheet) == [] == core.second_rolls("Sobek", {"second": {"weapons": {"sobek": 5}}})
    # the second one changed, or lost most of itself: what was saved of it stays
    for tabs in (second_sheet_tabs(5), {**second_sheet_tabs(), "melee": "<html>"}):
        monkeypatch.setattr(core, "http_bytes", sheets_on_google(tabs))
        core.update_riven_sheet()
        assert core.load_riven_sheet()["second"] == sheet["second"] and core.load_riven_sheet()["ts"] >= sheet["ts"]


def test_riven_sheet_is_read():
    w = roll_sheet()["weapons"]
    assert [r["neg"] for r in w["Sobek"]] == ["Z > REC / AMMO(inc)"] * 2              # empty: like the row above
    assert w["Sobek"][0]["note"] == "first note goes on" and w["Sobek"][1]["note"] == "* second"
    assert "Vinquibus" in w and "Vinquibus (Melee)" in w
    assert core.sheet_cell("CD > ELEC(infl) / EFF", melee=True) == [
        [("Crit Damage", "")], [("Electricity", "infl"), ("Heavy Attack Efficiency", "")]]
    assert core.sheet_cell("EFF") == [[("Ammo Efficiency", "")]]


@pytest.mark.parametrize("text", [
    "<!DOCTYPE html><html>sign in</html>", roll_sheet_text(ROLL_ROWS),                       # no table; far too few weapons
    roll_sheet_text(ROLL_ROWS, 200).replace("Positives (P)", "Stats"),
    roll_sheet_text(ROLL_ROWS + [("[X]", ["NEWSTAT"], "", "")] * 200, 200)])                # abbreviations nobody knows
def test_riven_sheet_that_changed_is_refused(text, monkeypatch, tmp_path):
    monkeypatch.setattr(core, "RIVEN_SHEET_FILE", str(tmp_path / "sheet.json"))
    core._write_json(core.RIVEN_SHEET_FILE, {"ts": 1, "weapons": {"Sobek": []}})
    monkeypatch.setattr(core, "http_bytes", lambda url, **k: text.encode())
    with pytest.raises(ValueError):
        core.update_riven_sheet()
    assert core.load_riven_sheet()["ts"] == 1                                                # the saved one stays


def test_riven_sheet_one_odd_row_is_left_out(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "RIVEN_SHEET_FILE", str(tmp_path / "sheet.json"))
    text = roll_sheet_text(ROLL_ROWS + [("[Odd]", ["NEWSTAT"], "", "")], 200)
    monkeypatch.setattr(core, "http_bytes", lambda url, **k: text.encode())
    assert core.update_riven_sheet() == 200 + 6
    saved = core.load_riven_sheet()
    assert "Odd" not in saved["weapons"] and saved["by"] == "By Someone"


@pytest.mark.parametrize("weapon, kind, pos, neg, rank", [
    ("Sobek", "Shotgun", "Multishot, Crit Damage, Damage", "Zoom", "God"),
    ("Sobek", "Shotgun", "Crit Damage, Multishot", "", "Top"),                               # the third may stay empty
    ("Sobek", "Shotgun", "Multishot, Toxin, Damage", "", "Top"),                             # the other row
    ("Kuva Sobek", "Shotgun", "Multishot, Crit Damage", "Zoom", "Top"),                      # a variant
    ("Sobek", "Shotgun", "Multishot, Crit Damage, Cold", "Zoom", "Good"),
    ("Sobek", "Shotgun", "Multishot, Crit Damage", "Corpus", "Good"),                        # not on the harmless list
    ("Hek", "Melee", "Attack Speed, Crit Damage", "Heavy Attack Efficiency", "Decent"),
    ("Hek", "Melee", "Attack Speed, Range", "", "Good"),
    ("Sobek", "Shotgun", "Cold, Heat, Punch Through", "Corpus", "Unclear"),                  # not on the sheet isn't bad
    ("Sobek", "Shotgun", "Multishot, Punch Through", "", "Unclear"),
    ("Sobek", "Shotgun", "Multishot, Zoom", "", "Trash?"),
    ("Sobek", "Shotgun", "Zoom, Status Duration, Cold", "", "Trash?"),
    ("Hek", "Melee", "Crit Chance, Cold", "Attack Speed", "Trash?"),                         # cuts what it's about
    ("Sobek", "Shotgun", "Toxin, Cold", "Multishot", "Unclear"),                             # ...but not in every roll
    ("Latron", "Rifle", "Crit Chance, Damage, Multishot", "Zoom", "Top"),
    ("Latron", "Rifle", "Crit Chance, Damage, Cold", "Zoom", "Good"),
    ("Penta", "Rifle", "Magazine, Cold", "", "Unclear"),                                     # 'anything' says nothing
    ("Vinquibus (Melee)", "Melee", "Crit Chance, Crit Damage, Damage", "", "Top"),
    ("Nobody's Gun", "Rifle", "Multishot, Crit Damage", "", "")])
def test_rate_riven(weapon, kind, pos, neg, rank):
    got = core.rate_riven(weapon, kind, pos.split(", "), neg.split(", ") if neg else [], roll_sheet())
    assert (got["rank"], bool(got["why"])) == (rank, True)


# ---------------------------------------------------------------- likely sales of single rivens

def _sales_file(day, weapons, stats=("Crit Damage", "Multishot", "Fire Rate", "Zoom", "Viral"), fmt=2):
    return gzip.compress(json.dumps({"format": fmt, "day": day, "stats": stats, "weapons": weapons}).encode())


@pytest.mark.parametrize("raw", [b"", b"no", gzip.compress(b"{"), gzip.compress(b"[]"), _sales_file(0, {}), _sales_file(5, {}, None),
                                 _sales_file(5, {"hek": [[5, 9, 0, "acritak"]]}, fmt=1), _sales_file(5, {"hek": [[5, 0, 0, [0], []]]}),
                                 _sales_file(5, {"hek": [[5, 9, 0, [0]]]}), _sales_file(5, {"hek": [[5, 9, 0, [0], None]]}),
                                 _sales_file(5, {"hek": [[5, 9, 0, [5], []]]}), _sales_file(5, {"hek": None})])
def test_broken_riven_sales_files_are_refused(raw):
    with pytest.raises(ValueError):
        core.riven_sales_check(raw)


def test_the_riven_sales_file_is_only_fetched_when_there_can_be_a_newer_one(data_dir, monkeypatch):
    got, now = [], 20810 * core.DAY + 9 * 3600
    monkeypatch.setattr(core, "RIVEN_SALES_URL", "https://example.test/riven-sales.json.gz")
    files = [_sales_file(20808, {"hek": [[20808, 9, 0, [0, 1], []]]}), b"broken", _sales_file(20809, {})]
    monkeypatch.setattr(core, "http_bytes", lambda url, timeout=30: got.append(url) or files[len(got) - 1])
    core.fetch_riven_sales("ps4", now)
    assert not got
    core.fetch_riven_sales("pc", now)
    core.fetch_riven_sales("pc", now + 60)                                                       # yesterday isn't in it yet: later
    assert len(got) == 1 and core.riven_sales_saved()[0] == 20808
    core.fetch_riven_sales("pc", now + core.DAILY_RETRY + 1)                                     # a broken one: the old one stays
    assert len(got) == 2 and core.riven_sales_saved()[0] == 20808
    core.fetch_riven_sales("pc", now + 2 * core.DAILY_RETRY + 2)
    core.fetch_riven_sales("pc", now + 4 * core.DAILY_RETRY)
    assert len(got) == 3 and core.riven_sales_saved()[0] == 20809


def test_what_counts_as_a_likely_riven_sale():
    import datetime as dt
    tool = _load_tool("riven_sales")
    at = lambda hours: dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc) + dt.timedelta(hours=hours)
    gone, seen, rolls = [], [], {}
    stats = ["Crit Damage", "Reload Speed"], ["Zoom"]

    def listing(i, riven, owner, listed, left, reason="verified", price=30, rolls_=0, known=True):
        seen.append({"auction_id": i, "riven_id": riven, "owner_name": owner, "re_rolls": rolls_,
                     "created": at(listed), "scraped_at": at(left - 1)})
        gone.append({"auction_id": i, "riven_id": riven, "weapon_slug": "hek", "reason": reason, "last_price": price,
                     "direct_sell": True, "owner_name": owner, "detected_at": at(left)})
        if known:
            rolls[i] = stats
    listing("sold", "r1", "a", 1, 10, rolls_=3)
    listing("out of sight", "r2", "b", 1, 10, reason="expired")
    listing("joke", "r3", "c", 1, 10, price=1)
    listing("odd stats", "r5", "g", 1, 10, known=False)
    listing("moved", "r4", "d", 1, 10)
    listing("moved again", "r4", "d", 11, 30, price=25)                     # the same riven later: only this one counts
    listing("resold", "r1", "e", 12, 40, price=90)                          # someone else has it now: both count
    for n in range(4):
        listing(f"clear{n}", f"c{n}", "f", 1, 10 + n)                       # four at once: taken down
    got = tool.likely(gone, seen, rolls)
    day = tool.number(dt.date(2026, 12, 1))
    assert got == {day: {"hek": [[day, 30, 3, *stats]]}, day + 1: {"hek": [[day + 1, 90, 0, *stats], [day + 1, 25, 0, *stats]]}}


def test_which_rivens_changed_hands(tmp_path, monkeypatch):
    """d, Dec 31, "yes" to the daily job keeping track of which rolls sell: only rolls, no prices and no players."""
    import datetime as dt
    tool = _load_tool("riven_hands")
    at = lambda days: dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc) + dt.timedelta(days=days)
    rows, n = [], iter(range(999))
    listing = lambda riven, owner, listed, left: rows.append({"auction_id": f"a{next(n)}", "riven_id": riven, "weapon_slug": "hek", "owner_name": owner, "created": at(listed), "last_seen": at(left)})
    listing("old", "x", -40, 0)
    listing("sold", "a", 1, 3)
    listing("sold", "b", 4, 6)
    listing("sold", "c", 8, 9)                                               # twice: once, on its last day
    listing("again", "a", 1, 3)
    listing("again", "a", 4, 6)                                              # the same seller
    listing("both", "a", 1, 9)
    listing("both", "d", 4, 6)                                               # the first one still had it
    for k in range(3):
        listing(f"alt{k}", "e", 1, 2)
        listing(f"alt{k}", "f", 3, 4)                                        # one player with two accounts
    listing("back", "g", 1, 2)
    listing("back", "h", 3, 4)
    listing("back2", "h", 1, 2)
    listing("back2", "g", 3, 4)
    listing("before", "i", -30, 1)
    listing("before", "j", -20, 2)                                           # both were there before it started
    day = tool.number(dt.date(2026, 12, 1))
    moved = tool.changed(rows + rows[:4])
    assert moved == {"sold": (day + 8, "hek")}
    # the file
    monkeypatch.setattr(tool, "LEAST", 1)
    path = str(tmp_path / "hands.json.gz")
    rolls = {"sold": (["Crit Damage", "Heat"], ["Zoom"]), "gone": (["Heat"], [])}
    tool.prices.write(path, tool.pack({**moved, "gone": (day - 60, "hek"), "unknown": (day, "hek")}, rolls, day + 9))
    assert tool.load(path) == (day + 9, {"sold": (["Crit Damage", "Heat"], ["Zoom"])}) and tool.load(path + "x") == (None, {})
    with gzip.open(path) as f:
        text = f.read().decode()
    assert "hek" in text and not any(f'"{name}"' in text for name in "abcdefgh")
    # a day later: only what's new is looked up
    listing("new", "k", 5, 6)
    listing("new", "l", 9, 10)
    asked, today = [], dt.date(2026, 12, 12)
    monkeypatch.setattr(tool, "listings_of", lambda dates: (rows, dates[-1]))
    monkeypatch.setattr(tool.sales, "rolls_of", lambda dates, wanted: asked.append((dates[0], sorted(wanted.values()))) or {i: (["Heat", "Cold"], []) for i in wanted})
    assert tool.main(path, today) == 0 and asked == [(dt.date(2026, 12, 10), ["new", "new"]), (dt.date(2026, 12, 11), ["new", "new"])]
    assert set(tool.load(path)[1]) == {"sold", "new"} and tool.main(path, today) == 3
    with open(path, "wb") as f:
        f.write(b"broken")
    with pytest.raises(ValueError):
        tool.load(path)


def test_a_likely_sale_cant_cost_more_than_the_dearest_real_one(monkeypatch):
    import datetime as dt
    tool = _load_tool("riven_sales")
    monday = tool.number(dt.date(2026, 12, 7))
    weeks = {monday: {("ack_and_brunt", True): 500, ("ack_and_brunt", False): 40}, monday + 7: {("ack_and_brunt", True): 900}}
    ok = lambda day, plat, rolls: tool.possible("ack_and_brunt", [day, plat, rolls, [], []], weeks)
    assert ok(monday - 1, 500, 2) and not ok(monday - 1, 501, 2) and not ok(monday - 7, 41, 0)
    assert ok(monday, 900, 1) and not ok(monday, 30, 0)                      # that week nobody bought an unrolled one
    assert ok(monday + 9, 900, 1) and not ok(monday + 9, 901, 1)             # that week's file isn't out: any week's
    assert tool.possible("x", [monday, 9999, 1, [], []], {})
    # the file: the days as they come, packed as the app reads them
    monkeypatch.setattr(tool, "LEAST", 1)
    raw = tool.pack({monday: {"ack_and_brunt": [[monday, 800, 3, ["Crit Damage", "Range"], ["Zoom"]], [monday, 950, 3, ["Range", "Heat"], []]]}}, monday, weeks)
    assert core.riven_sales_check(raw) == (monday, {"ack_and_brunt": [(monday, 800, 3, ("Crit Damage", "Range"), ("Zoom",))]})


def test_item_history_puts_the_saved_and_the_daily_days_together(data_dir):
    mod = {**_cat("serration", "Serration", "/Mods/Serration", ["mod"], maxRank=10), "id": "id-serr"}
    core.record_price_history("pc", {"serration#0": {19000: (3.0, 3, 5, 1, 9), 20000: (9.0, 9, 1, 9, 9)}, "serration": {19001: (99, 99, 9, 9, 9)}})
    db = core._daily_db()
    with db:
        for day, rank, avg, sold in ((20000, 0, 2.5, 7), (20001, 0, 2.6, 8), (20001, 10, 46, 2), (20001, 5, 20, 90)):
            db.execute("INSERT INTO sales (item, day, n, mod_rank, moving_avg, median, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                       ("id-serr", day, rank, rank, avg, avg, sold))
    db.close()
    d = core.DAY
    assert core.item_history("pc", mod) == [(19000 * d, 3.0, 3, 5), (20000 * d, 2.5, 2.5, 7), (20001 * d, 2.6, 2.6, 8)]
    assert core.item_history("pc", mod, 10) == [(20001 * d, 46, 46, 2)]
    assert core.item_history("ps4", mod) == []                                      # the daily file is PC only


def test_parts_history_adds_a_sets_parts_up(data_dir):
    a, b = (_cat(s, s, "/" + s, ["prime", "component"]) for s in ("x_prime_blade", "x_prime_handle"))
    core.record_price_history("pc", {"x_prime_blade": {100: (10, 10, 1, 1, 1), 102: (12, 12, 1, 1, 1), 140: (20, 20, 1, 1, 1)},
                                     "x_prime_handle": {101: (5, 5, 1, 1, 1)}})
    d = core.DAY                                                                    # day 140: the handle's price is too old by then
    assert core.parts_history("pc", [(a, 1), (b, 2)]) == [(101 * d, 20), (102 * d, 22)]
    assert core.parts_history("pc", [(a, 1), (_cat("y", "Y", "/y", ["prime", "component"]), 1)]) == [] == core.parts_history("pc", [])


def test_checking_sets_keeps_their_days(data_dir, web, monkeypatch):
    kept = {}
    monkeypatch.setattr(core, "record_price_history", lambda platform, days: kept.update(days))
    reply = {"payload": {"statistics_closed": {"90days": [_day(1, 50, 3, 3.0)]}}}
    monkeypatch.setattr(core, "_fetch_statistics", lambda items, platform, handle, save, *a: [handle(i, reply) for i in items])
    core.fetch_prices([_cat("ash_prime_set", "Ash Prime Set", "/P/AshPrime", ["set", "prime"]),
                       _cat("serration", "Serration", "/Mods/Serration", ["mod"], maxRank=10)], "pc", {}, by="steady", split=True)
    assert list(kept) == ["ash_prime_set"]                                          # (a mod's are saved per rank, not here)


def test_webp_pictures_are_saved_as_png(data_dir, monkeypatch):
    # many mods only have a WebP picture, which Tk can't show: their cards said "Mod" instead
    got = []
    monkeypatch.setattr(core, "http_bytes", lambda url, timeout=30: got.append(url) or b"RIFF1234WEBPVP8 ")
    monkeypatch.setattr(core, "webp_to_png", lambda path: core.png(1, 1, bytes(4)))
    monkeypatch.setitem(core._art, "no_webp", False)
    path = core.fetch_image("items/mod.webp")
    assert path == core.image_file("items/mod.webp") and path.endswith(".webp.png") and open(path, "rb").read()[:4] == b"\x89PNG"
    assert core.fetch_image("items/mod.webp") == path and len(got) == 1

    def broken(path):
        raise OSError("bad picture")
    monkeypatch.setattr(core, "webp_to_png", broken)
    assert core.fetch_image("items/bad.webp") is None and not core._art["no_webp"]
    assert not [f for f in os.listdir(core.IMAGE_DIR) if f.endswith(".tmp")]

    def bug(path):                                                                   # (d's PC: a missing import, found before d ran it)
        raise NameError("ctypes")
    monkeypatch.setattr(core, "webp_to_png", bug)
    assert core.fetch_image("items/bad.webp") is None and not core._art["no_webp"]
    assert bytes(core._guid("cacaf262-9370-4615-a13b-9f5539da4c0a"))[:4] == bytes.fromhex("62f2caca")

    def cannot(path):
        raise core.NoWebP("no codec")
    monkeypatch.setattr(core, "webp_to_png", cannot)
    assert core.fetch_image("items/a.webp") is None and len(got) == 4
    assert core.fetch_image("items/b.webp") is None and len(got) == 4                # not one download more


def test_a_joke_sale_doesnt_make_the_price_or_the_trend():
    # Ammo Drum R5 showed -99% (one at 99,999p two weeks before), Pressure Point 124p (its median is 2p)
    rows = [_day(20, 3, 2, 2.0), _day(12, 2, 2, 2.0), _day(9, 1, 3, 2.1), _day(2, 1, 500, 124.6)]
    s = core.summarize_stats({"statistics_closed": {"90days": rows}})
    assert s["steady"] < 10 and s["n_steady"] == 1 and core.price_trend(s) is None
    busy = [_day(d, 9, 60, 60.0) for d in range(20, 0, -1)]
    assert core.summarize_stats({"statistics_closed": {"90days": busy}})["steady"] == 60
    assert core.price_trend({"trend": -99, "n_steady": 50}) is None and core.price_trend({"trend": 12, "n_steady": 5}) == 12
    assert core.price_trend(None) is None


def test_rolls_of_your_own(monkeypatch, tmp_path):
    # d, Dec 23: "Could you add a way to add specific riven rolls to the rating"
    monkeypatch.setattr(core, "RIVEN_SHEET_FILE", str(tmp_path / "sheet.json"))
    monkeypatch.setattr(core, "RIVEN_MY_ROLLS_FILE", str(tmp_path / "mine.json"))
    assert core.riven_rolls() == {} and core.load_my_rolls() == {}
    rate = lambda weapon, pos, neg="": core.rate_riven(weapon, "Shotgun", pos.split(", "), neg.split(", ") if neg else [], core.riven_rolls())
    slot = {"pos": ["Heat", "Cold", "Zoom"], "neg": ["Recoil"], "rank": "God", "note": "odd but fun"}
    core.save_my_rolls("Boar", [slot])
    # without the sheet: only your roll says something
    assert rate("Boar", "Cold, Zoom, Heat", "Recoil")["rank"] == "God" and rate("Boar", "Cold, Zoom, Heat")["rank"] == "God"
    assert rate("Boar", "Cold, Zoom, Heat", "Impact")["rank"] == "Top"                       # a negative you didn't call harmless
    assert rate("Boar", "Heat, Cold, Damage")["rank"] == "Decent" and rate("Boar", "Damage, Slash")["rank"] == ""
    assert rate("Hek", "Heat, Cold, Zoom")["rank"] == ""
    # with it: yours comes first in the list and decides, also when it's lower; an update leaves it alone
    monkeypatch.setattr(core, "http_bytes", lambda url, **k: roll_sheet_text(ROLL_ROWS, 200).encode())
    core.save_my_rolls("Sobek", [{"pos": ["Multishot", "Crit Damage", "Damage"], "neg": ["Anything"], "rank": "Good", "note": ""},
                                 {"pos": ["Recoil", "Zoom"], "neg": [], "rank": "Top", "note": ""},
                                 {"pos": ["Slash", "Impact", "Anything"], "neg": [], "rank": "Top", "note": ""}])
    core.update_riven_sheet()
    assert core.load_my_rolls()["Boar"] == [slot] and len(core.load_my_rolls()["Sobek"]) == 3
    got = rate("Sobek", "Multishot, Crit Damage, Damage", "Zoom")
    assert got["rank"] == "Good" and got["roll"] == 0 and [r.get("mine") for r in got["rolls"]] == ["Good", "Top", "Top", None, None]
    assert rate("Sobek", "Zoom, Recoil")["rank"] == "Top" and rate("Sobek", "Slash, Impact, Heat")["roll"] == 2
    assert rate("Sobek", "Toxin, Damage, Multishot", "Zoom")["roll"] == 4                    # the sheet's second
    core.save_my_rolls("Sobek", [])
    assert "Sobek" not in core.load_my_rolls() and rate("Sobek", "Multishot, Crit Damage, Damage", "Zoom")["rank"] == "God"
    # a file that can't be read is never written over
    (tmp_path / "mine.json").write_text("{half")
    with pytest.raises(OSError):
        core.save_my_rolls("Boar", [])
    assert (tmp_path / "mine.json").read_text() == "{half" and core.load_my_rolls() == {}


def test_god_is_rare_and_needs_a_negative():
    rate = lambda *a: core.rate_riven(*a, roll_sheet())["rank"]
    assert rate("Sobek", "Shotgun", ["Multishot", "Crit Damage", "Damage"], []) == "Top"
    assert rate("Sobek", "Shotgun", ["Multishot", "Fire Rate", "Damage"], ["Zoom"]) == "Top"          # Crit Damage is better there
    assert rate("Latron", "Rifle", ["Multishot", "Crit Damage", "Damage"], ["Zoom"]) == "Top"         # any three of a list


def test_stats_a_riven_can_have():
    gun, melee = core.riven_stat_names("Rifle"), core.riven_stat_names("Melee")
    assert "Multishot" in gun and "Range" not in gun and "Corpus" in gun and "Damage" in gun
    assert "Range" in melee and "Multishot" not in melee and "Corpus" in melee and "Damage" in melee and "Fire Rate" not in melee


def test_harmless_negatives_when_the_sheet_has_none():
    slots = [[[(s, "")]] for s in ("Heat", "Cold", "Gas")]
    roll = {"pos": slots, "neg": [], "note": "", "any": False}
    rank = lambda rolls, neg: core._rate_by_sheet(rolls, ["Heat", "Cold", "Gas"], [neg])["rank"]
    assert rank([roll], "Puncture") == rank([roll], "Zoom") == "God" and rank([roll], "Recoil") == "Good"
    assert rank([roll, {**roll, "pos": [*slots[:2], [[("Puncture", "")]]]}], "Puncture") == "Good"          # a roll here wants it
    assert rank([{**roll, "neg": [[("Recoil", "")]]}], "Puncture") == "Good"                                # the sheet's list goes first


def test_rated_by_the_build_it_fits_best(monkeypatch, tmp_path):
    for const in ("RIVEN_SHEET_FILE", "RIVEN_MY_ROLLS_FILE", "RIVEN_BUILDS_FILE"):
        monkeypatch.setattr(core, const, str(tmp_path / const))
    roll = lambda pos, gain: {"pos": pos.split(", "), "gain": gain}                          # (made up)
    core._write_json(core.RIVEN_BUILDS_FILE, {"weapons": {"Sobek": [
        {"name": "one", "general": True, "rolls": [roll("Heat, Cold, Slash", 100), roll("Heat, Cold, Gas", 84), roll("Heat, Cold, Blast", 65), roll("Heat, Cold", 20)]},
        {"name": "two", "general": True, "rolls": [roll("Heat, Gas, Cold", 298), roll("Heat, Gas, Range", 300)]}]}})
    rate = lambda pos, neg="Zoom": core.rate_riven("Sobek", "Shotgun", pos.split(", "), [neg] if neg else [], core.riven_rolls())
    assert rate("Slash, Heat, Cold")["rank"] == "God" and rate("Slash, Heat, Cold", "")["rank"] == "Top"      # God takes a negative
    assert rate("Heat, Cold, Slash", "Blast")["rank"] == "Top"                                              # a negative on what it uses
    assert rate("Heat, Cold, Slash", "Puncture")["rank"] == "God" and rate("Heat, Cold, Slash", "Slash")["rank"] == "Top"
    assert rate("Heat, Cold, Slash", "Recoil")["rank"] == "Top"                                             # (depends on the weapon)
    assert core._rate_by_builds(core.riven_builds("Sobek", ["Heat", "Cold", "Slash"], core.riven_rolls()), ["Heat", "Cold", "Slash"],
                                ["Recoil"], {"Recoil"})[0] == "God"                                         # the sheet says it's harmless here
    got = rate("Heat, Cold, Gas")                                                                            # 92% in one, nearly all in two
    assert got["rank"] == "God" and got["builds"][0]["name"] == "two" and "the build two" in got["why"]
    assert rate("Heat, Cold, Blast")["rank"] == "Good" and rate("Heat, Cold", "")["rank"] == "Decent"
    assert rate("Zoom, Cold, Impact", "")["rank"] == "" and "for its builds" in rate("Zoom, Cold, Impact", "")["why"]
    core.save_my_rolls("Sobek", [{"pos": ["Heat", "Cold", "Slash"], "neg": ["Anything"], "rank": "Good", "note": ""}])
    assert rate("Heat, Cold, Slash")["rank"] == "Good"                                                       # yours decides
    assert core.rate_riven("Hek", "Shotgun", ["Heat", "Cold"], [], core.riven_rolls())["builds"] == []
    core._write_json(core.RIVEN_BUILDS_FILE, {"weapons": {"Sobek": [{"name": "x"}]}})
    assert core.load_riven_builds() == {}


def test_a_build_only_rates_a_riven_when_you_say_so(monkeypatch, tmp_path):
    """The makers' worry: people take the numbers as a fact and use them for another build."""
    for const in ("RIVEN_SHEET_FILE", "RIVEN_MY_ROLLS_FILE", "RIVEN_BUILDS_FILE"):
        monkeypatch.setattr(core, const, str(tmp_path / const))
    roll = lambda pos, gain: {"pos": pos.split(", "), "gain": gain}                          # (made up)
    odd = {"name": "slam", "rolls": [roll("Zoom, Impact, Recoil", 300), roll("Zoom, Impact, Cold", 20)]}
    plain = {"name": "one", "general": True, "rolls": [roll("Heat, Cold, Slash", 100)]}
    rate = lambda pos: core.rate_riven("Sobek", "Shotgun", pos.split(", "), [], core.riven_rolls())
    core._write_json(core.RIVEN_BUILDS_FILE, {"weapons": {"Sobek": [odd]}})
    got = rate("Zoom, Impact, Recoil")
    assert got["rank"] == "" and got["fits"] and "100% of the damage" in got["why"] and "In one build, slam, it" in got["why"]
    assert not rate("Zoom, Impact, Cold")["fits"] and "In one build" not in rate("Zoom, Impact, Cold")["why"]
    assert not core.can_rate_rivens(core.riven_rolls())
    assert "for its builds" not in rate("Heat, Cold, Slash")["why"]                                         # nothing general to compare with
    core._write_json(core.RIVEN_BUILDS_FILE, {"weapons": {"Sobek": [odd, plain]}})
    assert [b["name"] for b in rate("Zoom, Impact, Recoil")["builds"]] == ["one", "slam"]                    # general ones first, also when another fits
    assert rate("Heat, Cold, Slash")["rank"] == "Top" and not rate("Heat, Cold, Slash")["fits"]
    r = {"rate": "Trash?", "equipped": False, "rolls": 3}
    assert core.riven_reroll(r) and not core.riven_reroll({**r, "fits": True})
    core._write_json(core.RIVEN_BUILDS_FILE, {"weapons": {"Sobek": [{"name": "x"}]}})
    assert core.load_riven_builds() == {}


BUILD_CSV = """rank,positives,replaced_mod,dps_delta_percent,negative_stat,extra_swaps\r
1,Multishot + Fire Rate/Attack Speed + Status Damage,Mod A,"1,100.00%",Ammo Maximum,\r
2,Critical Chance + Cold Damage,Mod A,900.5%,Ammo Maximum,\r
3,Cold Damage + Critical Chance,Mod B,800%,Ammo Maximum,Mod A -> Mod C\r
4,Critical Damage + Weak Point Damage,Mod B,100%,Ammo Maximum,\r
5,Damage + Multishot,Mod B,-98%,Ammo Maximum,\r
"""


def test_a_build_file_says_its_weapon_in_its_name():
    whole = lambda path: core.build_file_name(path, ["Phantasma", "Dual Coda Torxica", "Nukor", "Lex", "Coda Bassocyst", "Soma"])
    name = lambda path: whole(path)[:2]
    assert name("C:\\x y\\phantasma_nonviral_splice (1).csv") == ("Phantasma", "Nonviral splice")
    assert name("/a/phantasma nonviral splice.csv") == ("Phantasma", "Nonviral splice")
    assert name("dual coda torxica viral 32m.csv") == ("Dual Coda Torxica", "Viral 32m") and name("Coda Bassocyst.csv") == ("Coda Bassocyst", "Unnamed build")
    assert name("kuva nukor soma.csv") == ("Nukor", "Kuva soma")                       # a version of it stays with the build, what it starts with goes first
    assert name("best phantasma.csv") == ("Phantasma", "Best") and name("lexicon.csv") == (None, "lexicon") and name(".csv")[0] is None
    for path in ("phantasma_nonviral_splice_v2.csv", "phantasma nonviral splice (updated).csv", "phantasma nonviral splice new (3).csv", "phantasma nonviral splice Ver 1.5.csv"):
        assert name(path) == ("Phantasma", "Nonviral splice") and whole(path)[2] > whole("phantasma nonviral splice.csv")[2]
    assert whole("soma x v3.csv")[2] > whole("soma x v2 updated.csv")[2] and name("soma viral.csv")[1] == "Viral" and name("soma v2.csv") == ("Soma", "Unnamed build")

    theirs = lambda path: core.build_file_name(path, ["Burston", "Dual Toxocyst", "Magistar", "Riot-848"])[:2]                       # as they write them
    assert theirs("burston-rolls-data.csv") == ("Burston", "Unnamed build") and theirs("Magistar-Tau-Rolls.csv") == ("Magistar", "Tau")
    assert theirs("dtox-crack-shot-Copy-rolls-data.csv") == theirs("dual tox crack shot.csv") == ("Dual Toxocyst", "Crack shot") and theirs("riot-848-viral.csv") == ("Riot-848", "Viral")
    assert core.build_file_name("dtox x.csv", ["Soma"])[0] is None


def test_a_melee_build_file_and_one_with_more_columns():
    text = "0,positives,replaced_mod,dps_delta_percent,negative_stat,extra_swaps\n" + "".join(
        f"{k},{pos},Mod,{gain}%,Additional Combo Count Chance,\n" for k, (pos, gain) in enumerate((("Melee Damage + Critical Chance", 900), ("Initial Combo + Slam Damage", 900), ("Heavy Attack Damage + Critical Damage", 800)), 1))
    got = core.parse_build_file(text, "Melee")
    assert got["neg"] == ["Chance to Gain Combo"] and [x["pos"] for x in got["rolls"]] == [["Crit Chance", "Damage"], ["Initial Combo", "Slam Damage"], ["Crit Damage", "Heavy Attack Damage"]]
    assert core.build_ties(got) == 2                                                                     # which of the two is on top means nothing
    text = "positives,replaced_mod,dps_delta_percent,negative_stat,tweak_refined\nCritical Chance + Damage,Mod,+123.40%,Zoom,true\n"
    assert core.parse_build_file(text, "Rifle")["rolls"] == [{"pos": ["Crit Chance", "Damage"], "gain": 123.4}]


def test_builds_you_named_and_files_that_do_not(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "RIVEN_BUILDS_FILE", str(tmp_path / "builds.json"))
    got = lambda gain: {"neg": [], "rolls": [{"pos": ["Heat", "Cold"], "gain": gain}]}
    names, key = lambda: [(b["name"], b["rolls"][0]["gain"]) for b in core.load_riven_builds()["Soma"]], ("Soma", core.NO_BUILD_NAME)
    core.add_builds({key: got(1)})
    assert core.builds_like(*key, core.load_riven_builds()) == [core.NO_BUILD_NAME]                      # another build maybe: it asks
    core.add_builds({key: got(2)}, {key: None})
    assert names() == [("Unnamed build", 1), ("Unnamed build 2", 2)]
    core.set_build("Soma", "Unnamed build", name="Incarnon")
    with pytest.raises(ValueError):
        core.set_build("Soma", "Unnamed build 2", name="incarnon")
    core.add_builds({key: got(3)}, {key: "Incarnon"})
    assert names() == [("Incarnon", 3), ("Unnamed build 2", 2)]                                          # your name stays
    core.add_builds({("Soma", "Viral"): got(4)})
    core.set_build("Soma", "Viral", name="Mine")
    core.add_builds({("Soma", "Viral"): got(5)})
    assert names()[2:] == [("Mine", 5)]


def test_a_builds_mods(data_dir, monkeypatch, tmp_path):
    monkeypatch.setattr(core, "RIVEN_BUILDS_FILE", str(tmp_path / "builds.json"))
    mod = lambda name, top, path="/Mods/": {"uniqueName": path + name, "name": name, "rarity": "RARE", "fusionLimit": top, "levelStats": [{"stats": [f"+{n}% Heat"]} for n in range(top + 1)]}
    data = {"ExportUpgrades": [mod("Vital Sense", 5), mod("Targeting Subsystem", 5), mod("Caustic Induction", 3), mod("Primed Pistol Gambit", 10, "/Mods/ModBeginnerExpert"), mod("Vital Sense", 3, "/Mods/Beginner/")],
            "ExportRelicArcane": [{**mod("Primary Deadhead", 5), "fusionLimit": None}],
            "Manifest": [{"uniqueName": "/Mods/Primary Deadhead", "textureLocation": "\\Lotus\\CosmeticEnhancers\\x.png"}]}
    data["ExportRelicArcane"][0].pop("fusionLimit")
    monkeypatch.setattr(core, "_de_index", lambda: "")
    monkeypatch.setattr(core, "_de_export", lambda kind, index: data)
    assert core.mod_look("Vital Sense") is None and core.load_item_effects()
    look = core.mod_look("vital sense")
    assert (look["name"], look["tier"], look["top"], look["does"]) == ("Vital Sense", "Rare", 5, "+5% Heat") and core.mod_look("primary deadhead")["top"] == 5 and core.mod_look("Luck") is None
    mods, odd = core.read_mods("vital sense r5, Riven mod, caustic trigger,, primed pistol gambit, Luck, exilus: targeting subsystem (R2), primary deadhead, evolutions ii.1  iii.3")
    assert mods == {"mods": ["Vital Sense", core.RIVEN_SPOT, "Caustic Induction", "Primed Pistol Gambit", "Luck"], "exilus": "Targeting Subsystem R2", "arcane": "Primary Deadhead",
                    "evolutions": "II.1 III.3"} and odd == ["Luck"]
    assert core.read_mods(core.mods_text(mods)) == (mods, ["Luck"]) and core.read_mods(" ") == (None, []) and core.mods_text(None) == ""
    got = lambda gain: {"neg": [], "rolls": [{"pos": ["Heat", "Cold"], "gain": gain}]}
    core.add_builds({("Soma", "Viral"): got(1)})
    assert core.load_riven_builds()["Soma"][0]["mods"] is None
    core.set_build("Soma", "Viral", mods=mods)
    assert core.add_builds({("Soma", "Viral"): got(2)}) == [("Soma", "Viral")] and core.load_riven_builds()["Soma"][0]["mods"] == mods     # a newer file: they stay, to be checked


def test_which_build_a_file_replaces():
    have = {"Soma": [{"name": n} for n in ("Nonviral splice", "Viral 32m", "Viral")]}
    like = lambda build: core.builds_like("Soma", build, have)
    assert like("nonviral splice") == [] and like("Splice nonviral") == ["Nonviral splice"] and like("Nonviral splice 2") == ["Nonviral splice"]
    assert like("Viral 40m") == ["Viral 32m", "Viral"] and like("Corrosive") == [] and core.builds_like("Hek", "Viral", have) == []


def test_builds_from_files(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "RIVEN_BUILDS_FILE", str(tmp_path / "builds.json"))
    got = core.parse_build_file(BUILD_CSV, "Shotgun")
    assert got["neg"] == ["Ammo Max"] and [(x["pos"], x["gain"]) for x in got["rolls"]] == [
        (["Fire Rate", "Multishot", "Status Damage"], 1100.0), (["Cold", "Crit Chance"], 900.5)]     # once each, the best mod to replace; the weak ones are out
    for text in ("a,b\n1,2\n", BUILD_CSV.replace("900.5", "nan"), BUILD_CSV.replace("Cold Damage", "Luck"), BUILD_CSV.split("1,Multi")[0]):
        with pytest.raises(ValueError):
            core.parse_build_file(text, "Shotgun")
    files = {"sobek_slam.csv": BUILD_CSV, "sobek heat.csv": BUILD_CSV, "nothing.csv": BUILD_CSV, "hek odd.csv": BUILD_CSV.replace("Cold Damage", "Luck")}
    for name, text in files.items():
        (tmp_path / name).write_text(text, newline="")
    kinds = {"Sobek": "Shotgun", "Hek": "Shotgun"}
    found, left, twice = core.read_build_files([str(tmp_path / n) for n in files], kinds)
    assert core.load_riven_builds() == {} and twice == [] and core.add_builds(found) == []
    assert list(found) == [("Sobek", "Slam"), ("Sobek", "Heat")] and [n for n, _why in left] == ["nothing.csv", "hek odd.csv"] and "Luck" in left[1][1]
    pick = {"pos": [["Multishot"], ["Cold", "Heat"]], "neg": ["Zoom"]}
    core.set_build("Sobek", "Slam", general=True, pick=pick, note="With Bane")
    assert core.add_builds({("Sobek", "Slam"): found["Sobek", "Slam"]}) == []                            # the same again: nothing to check
    newer = tmp_path / "sobek_slam_v2.csv"
    newer.write_text(BUILD_CSV.replace("900.5", "1000"), newline="")
    again, _left, twice = core.read_build_files([str(newer), str(tmp_path / "sobek_slam.csv")], kinds)    # both in one folder: v2 counts, whatever the order
    assert twice == [("Sobek", "Slam")] and core.add_builds(again) == [("Sobek", "Slam")]
    slam, heat = core.load_riven_builds()["Sobek"]                                                       # replaced, and what you said about it stays
    assert (slam["general"], slam["pick"], slam["note"], slam["rolls"][1]["gain"]) == (True, pick, "With Bane", 1000) and not heat["general"]
    core.add_builds({("Sobek", "Hot"): found["Sobek", "Heat"]}, {("Sobek", "Hot"): "Heat"})
    assert [b["name"] for b in core.load_riven_builds()["Sobek"]] == ["Slam", "Hot"]
    rate = lambda neg: core.rate_riven("Sobek", "Shotgun", ["Multishot", "Fire Rate", "Status Damage"], [neg], {"builds": core.load_riven_builds()})["rank"]
    assert rate("Ammo Max") == "God" and rate("Magazine") == "Top"                                       # what they worked it out with is harmless
    assert core.weapons_without_build([{"weapon": w, "pos": []} for w in ("Hek", "Sobek", "Hek", "Boar")], core.load_riven_builds()) == [("Hek", 2), ("Boar", 1)]
    core.set_build("Sobek", "Slam")
    core.set_build("Sobek", "Hot")
    assert core.load_riven_builds() == {}
    (tmp_path / "builds.json").write_text("broken")
    with pytest.raises(OSError):
        core.add_builds(found)
    assert (tmp_path / "builds.json").read_text() == "broken"


# ---------- signing in to warframe.market, and listing things there ----------

def signed_in(market, keep=False):
    return core.market_sign_in(market.EMAIL, market.PASSWORD, keep=keep)


def test_the_password_goes_to_warframe_market_once_and_nowhere_else(market, data_dir, caplog):
    import logging
    import pickle
    caplog.set_level(logging.DEBUG)
    with pytest.raises(core.MarketError, match="Wrong email or password"):
        core.market_sign_in(market.EMAIL, "not this one", keep=True)
    assert core._test_credentials == {}
    account = signed_in(market)
    sent = [b for _m, _p, b in market.asked if b]
    assert [b["password"] for b in sent] == ["not this one", market.PASSWORD] and len({b["device_id"] for b in sent}) == 1
    assert account.name == "tenno." and not account.saved and core._test_credentials == {} and core.market_saved_account() is None
    core.market_list_item(account, {"id": "id-soma"}, 5, 1, {})
    kept = "".join(f.read_text("utf-8", "replace") for f in data_dir.rglob("*") if f.is_file()) + caplog.text + repr(account) + str(vars(core).get("_cfg"))
    for secret in (market.PASSWORD, "not this one", market.TOKEN, market.EMAIL):
        assert secret not in kept
    with pytest.raises(TypeError):
        pickle.dumps(account)


def test_staying_signed_in_uses_credential_manager_and_signing_out_empties_it(market, data_dir, monkeypatch):
    import base64
    account = signed_in(market, keep=True)
    assert account.saved and core._test_credentials == {core.WFM_CREDENTIAL: ("tenno.", market.TOKEN.encode())}
    again = core.market_saved_account()
    assert (again.name, again.saved) == ("tenno.", True) and core.market_orders(again) == []
    assert core.market_sign_out(again) and market.ended and core.market_saved_account() is None and again._token == ""
    signed_in(market, keep=True)
    signed_in(market)                                            # without the tick: the one from before goes too
    assert core.market_saved_account() is None
    # one that has run out isn't used
    old = "h." + base64.urlsafe_b64encode(b'{"exp": 1000}').decode().rstrip("=") + ".s"
    core.credential_save(core.WFM_CREDENTIAL, "tenno.", old.encode())
    assert core.market_saved_account() is None and core._test_credentials == {}

    # Windows won't keep it: signed in all the same, until the app closes
    def no(*a):
        raise OSError("no")
    monkeypatch.setattr(core, "credential_save", no)
    assert not signed_in(market, keep=True).saved


def test_sign_out_says_when_warframe_market_did_not_hear_it(market):
    import urllib.error
    account = signed_in(market, keep=True)
    market.fail["POST", "/v2/auth/signout"] = urllib.error.URLError("offline")
    assert core.market_sign_out(account) is False and core.market_saved_account() is None


@pytest.mark.parametrize("heard", [True, False])
def test_sign_out_still_ends_it_there_when_windows_keeps_it(market, monkeypatch, heard):
    import urllib.error
    account = signed_in(market, keep=True)
    if not heard:
        market.fail["POST", "/v2/auth/signout"] = urllib.error.URLError("offline")

    def no(*a):
        raise OSError("Windows said no")
    monkeypatch.setattr(core, "market_forget", no)
    with pytest.raises(core.MarketError) as e:
        core.market_sign_out(account)
    assert "Windows said no" in str(e.value) and ("doesn't work anymore" in str(e.value)) is heard
    assert market.ended is heard and account._token == ""


def test_your_account_is_never_sent_along_to_another_address(monkeypatch):
    """A real server that points elsewhere: the request, with the sign-in in it, stops there."""
    import http.server
    import urllib.error
    import urllib.request
    import conftest
    got = []

    class Elsewhere(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))       # (left unread, Windows can cut the answer off)
            got.append((self.path, self.headers.get("Authorization")))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/other")
            self.end_headers()
        do_GET = do_POST

        def log_message(self, *a):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Elsewhere)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/first", data=b"{}", headers={"Authorization": "JWT made-up"})
        with pytest.raises(urllib.error.HTTPError) as e:
            conftest.OPEN_HERE(req, 5)
        assert e.value.code == 302 and got == [("/first", "JWT made-up")]
    finally:
        server.shutdown()
        server.server_close()
    for url in ("http://api.warframe.market/v2/me", "https://api.warframe.market.example.com/v2/me"):
        with pytest.raises(core.MarketError):
            core._market_send("GET", url, None, "JWT made-up", "pc")


def test_listing_an_item(market):
    account = signed_in(market)
    mod = {"id": "id-mod", "maxRank": 10, "bulkTradable": True}
    core.market_list_item(account, mod, "46", "2", {"rank": 10}, visible=False)
    assert market.bodies("POST", "/v2/order") == [
        {"itemId": "id-mod", "type": "sell", "platinum": 46, "quantity": 2, "visible": False, "rank": 10, "perTrade": 1}]
    for price, n, kind, says in ((0, 1, {"rank": 0}, "price needs to be from 1"), ("4.5", 1, {"rank": 0}, "whole number"), (5, 0, {"rank": 0}, "number needs"),
                                 (5, 1, {}, "which kind"), (5, 1, {"rank": 11}, "which kind"), (900_001, 1, {"rank": 0}, "price needs")):
        with pytest.raises(core.MarketError, match=says) as e:
            core.market_list_item(account, mod, price, n, kind)
        assert e.value.kind == "local"
    assert len(market.bodies("POST", "/v2/order")) == 1
    orders = core.market_orders(account)
    assert core.market_order_of(orders, mod, {"rank": 0}) is None
    order = core.market_order_of(orders, mod, {"rank": 10})
    core.market_change_order(account, order, 50, 1, True)
    assert market.orders == [{**order, "platinum": 50, "quantity": 1, "visible": True}]
    with pytest.raises(core.MarketError, match="6 at a time"):
        core.market_change_order(account, {**order, "perTrade": 6}, 50, 7, True)
    core.market_remove_order(account, order)
    assert market.orders == []
    assert core.market_kinds({"subtypes": ["blueprint", "crafted"], "maxCyanStars": 2}) == {"subtype": ["blueprint", "crafted"], "cyanStars": [0, 1, 2]}


def test_a_change_is_sent_once_whatever_happens(market):
    import urllib.error
    account = signed_in(market)
    item, path = {"id": "id-soma"}, ("POST", "/v2/order")
    for problem, kind, up in (("lost", "unsure", 1), (urllib.error.URLError("offline"), "offline", 1), (ConnectionResetError(), "unsure", 1),
                              (urllib.error.HTTPError("", 502, "", {}, io.BytesIO(b"")), "unsure", 1),
                              (urllib.error.HTTPError("", 429, "", {}, io.BytesIO(b"")), "refused", 1)):
        market.asked.clear()
        market.fail[path] = problem
        with pytest.raises(core.MarketError) as e:
            core.market_list_item(account, item, 5, 1, {})
        assert (e.value.kind, len(market.asked), len(market.orders)) == (kind, 1, up)
    market.ended = True
    with pytest.raises(core.MarketError) as e:
        core.market_list_item(account, item, 5, 1, {})
    assert e.value.kind == "login" and len(market.orders) == 1


RIVEN = {"weapon": "Dark Split-Sword (Dual Swords)", "path": "/Lotus/DarkSword", "name": "Dark Split-Sword (Dual Swords) Crita-hexatis", "type": "Melee", "rank": 8,
         "rolls": 4, "mr": 12, "polarity": "Madurai", "equipped": False,
         "pos": [{"stat": "Crit Chance", "text": "+151.2% Crit Chance", "grade": "A"}, {"stat": "Grineer", "text": "x1.45 Grineer", "grade": "B"}],
         "neg": [{"stat": "Attack Speed", "text": "-40.5% Attack Speed", "grade": "B"}]}
RIVEN_WEAPONS = [{"slug": "dark_split_sword_(dual_swords)", "gameRef": "/Lotus/DarkSword", "i18n": {"en": {"name": "Dark Split-Sword"}}},
                 {"slug": "sobek", "gameRef": "/Lotus/Sobek", "rivenType": "shotgun", "i18n": {"en": {"name": "Sobek"}}}]


def test_listing_a_riven_as_a_direct_sale(market, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    account = signed_in(market)
    riven = core.market_riven(RIVEN, RIVEN_WEAPONS)
    assert riven == {"type": "riven", "weapon_url_name": "dark_split_sword_(dual_swords)", "name": "crita-hexatis", "mastery_level": 12, "re_rolls": 4,
                     "polarity": "madurai", "mod_rank": 8, "attributes": [
                         {"url_name": "critical_chance", "positive": True, "value": 151.2}, {"url_name": "damage_vs_grineer", "positive": True, "value": 1.45},
                         {"url_name": "fire_rate_/_attack_speed", "positive": False, "value": -40.5}]}
    # an unranked one has a ninth of it, as the game shows it
    assert [a["value"] for a in core.market_riven({**RIVEN, "rank": 0}, RIVEN_WEAPONS)["attributes"]] == [16.8, 1.05, -4.5]
    assert [core.riven_at(x, 0) for x in RIVEN["pos"] + RIVEN["neg"]] == ["+16.8% Crit Chance", "x1.05 Grineer", "-4.5% Attack Speed"]
    assert core.market_riven_of(core.market_rivens(account), riven) is None
    listing, direct = core.market_list_riven(account, riven, 500)
    sent = market.bodies("POST", "/v1/auctions/create")[0]
    assert direct and sent["starting_price"] == sent["buyout_price"] == 500 and sent["item"] == riven and not sent["private"]
    assert core.market_riven_of(core.market_rivens(account), riven)["id"] == listing["id"]
    assert core.market_riven_of(core.market_rivens(account), {**riven, "re_rolls": 5}) is None
    assert "/profile/(you)/auctions" in caplog.text and account.name not in caplog.text
    market.direct = False
    assert core.market_list_riven(account, riven, 500)[1] is False


def test_your_rivens_are_looked_up_at_your_profiles_own_address(market, caplog):
    """d, 8:29 PM on Dec 23: "warframe.market said no (HTTP 301)". With the name, the site sends you on to name-1234, which isn't followed."""
    import logging
    caplog.set_level(logging.DEBUG)
    mine = lambda: [p for _m, p, _b in market.asked if "/profile/" in p]
    account = signed_in(market, keep=True)
    assert core.market_rivens(account) == core.market_rivens(account) == [] and account.slug == "tenno-1234"
    assert mine() == ["/v1/profile/tenno-1234/auctions"] * 2 and [p for _m, p, _b in market.asked].count("/v2/me") == 1       # asked once
    assert core.market_rivens(core.market_saved_account()) == []                           # signed in since before this
    # if it doesn't say the address, it's read from where the site points: your sign-in goes there itself, or nowhere
    market.asked.clear()
    market.says_slug = False
    account = signed_in(market)
    assert core.market_rivens(account) == [] and mine() == ["/v1/profile/tenno./auctions", "/v1/profile/tenno-1234/auctions"]
    assert "HTTP 301, moved to /v1/profile/(you)/auctions" in caplog.text and "tenno" not in caplog.text
    market.asked.clear()
    for elsewhere in ("https://example.com/v1/profile/tenno-1234/auctions", "http://api.warframe.market/v1/profile/tenno-1234/auctions", "/login"):
        market.fail["GET", "/v1/profile/tenno./auctions"] = urllib.error.HTTPError("", 301, "", {"Location": elsewhere}, io.BytesIO(b""))
        with pytest.raises(core.MarketError, match="moved the address Reliquary uses to show your riven listings"):
            core.market_rivens(signed_in(market))
    assert set(mine()) == {"/v1/profile/tenno./auctions"}


def contract(n, price, bid=False, **more):
    """A made-up riven listing as warframe.market has it."""
    return {"id": f"c{n}", "starting_price": price, "buyout_price": None if bid else price, "minimal_reputation": 3, "note": "", "note_raw": "hi", "private": False, "visible": True,
            "closed": False, "top_bid": None, "created": "2026-12-20T00:00:00Z", "item": {"type": "riven", "weapon_url_name": "sobek", "name": "crita-acrican", "mastery_level": 12,
                                                                                         "re_rolls": 7, "mod_rank": 8, "attributes": []}, **more}


def test_changing_a_contract(market, monkeypatch):
    """d, Jan 1: "alecaframe is able to"."""
    account = signed_in(market)
    market.auctions = [contract(0, 500), contract(1, 90, bid=True), contract(2, 300, starting_price=200), contract(3, 70, closed=True)]
    sent = lambda: [(m, p, b) for m, p, b in market.asked if m not in ("GET",) and "/auth/" not in p]
    assert [a["id"] for a in core.market_contracts(account)] == ["c0", "c1", "c2"]
    # a price: a normal sale stays one, and the rest goes back as it was
    mine = core.market_change_contract(account, "c0", "price", "450", 500)
    same = {"minimal_reputation": 3, "private": False, "note": "hi"}
    assert sent() == [("PUT", "/v1/auctions/entry/c0", {"starting_price": 450, "buyout_price": 450, **same})]
    assert core.contract_price(mine[0]) == 450 and len(mine) == 3
    core.market_change_contract(account, "c1", "price", 95, 90)
    core.market_change_contract(account, "c2", "price", 250, 300)
    core.market_change_contract(account, "c2", "price", 150, 250)
    assert [(b["starting_price"], b["buyout_price"]) for _m, _p, b in sent()[1:]] == [(95, None), (200, 250), (150, 150)]
    # not what you saw, a bid on it, gone, no price: nothing is sent
    n = len(sent())
    market.auctions[2]["top_bid"] = 20
    for args, why in ((("c0", "price", 400, 500), "450p there now"), (("c0", "down", None, 500), "450p there now"), (("c2", "down", None, 150), "already bid"),
                      (("c3", "down", None, 70), "isn't up"), (("zz", "show", False, 1), "isn't up"), (("c0", "price", "0", 450), "needs to be from"), (("c0", "price", "x", 450), "whole number")):
        with pytest.raises(core.MarketError, match=why) as e:
            core.market_change_contract(account, *args)
        assert e.value.kind == "local" and len(sent()) == n
    # hidden, and back
    mine = core.market_change_contract(account, "c0", "show", False, 450)
    assert sent()[-1][2] == {"starting_price": 450, "buyout_price": 450, **same, "private": True} and core.contract_hidden(mine[0])
    core.market_change_contract(account, "c0", "price", 460, 450)
    assert sent()[-1][2]["private"] is True                                          # (another price doesn't bring it back)
    assert not core.contract_hidden(core.market_change_contract(account, "c0", "show", True, 460)[0])
    # down
    mine = core.market_change_contract(account, "c0", "down", None, 460)
    assert sent()[-1] == ("PUT", "/v1/auctions/entry/c0/close", {}) and [a["id"] for a in mine] == ["c1", "c2"] and market.auctions[0]["closed"]


def test_hiding_a_contract_that_doesnt_work(market, monkeypatch):
    account = signed_in(market)
    monkeypatch.setattr(core.urllib.request, "urlopen", market)                      # (what others see goes without your sign-in)
    market.auctions, market.hides = [contract(0, 500)], False
    with pytest.raises(core.MarketError, match="didn't hide it") as e:               # others still see it: put back
        core.market_change_contract(account, "c0", "show", False, 500)
    assert e.value.kind == "refused" and [b["private"] for m, _p, b in market.asked if m == "PUT"] == [True, False]
    market.fail["PUT", "/v1/auctions/entry/c0"] = "lost"                             # no answer: it isn't sent again
    with pytest.raises(core.MarketError) as e:
        core.market_change_contract(account, "c0", "price", 400, 500)
    assert e.value.kind == "unsure" and market.auctions[0]["buyout_price"] == 400 and sum(m == "PUT" for m, _p, _b in market.asked) == 3


def test_hidden_contracts_are_kept(market, data_dir):
    weapons = [{"slug": "sobek", "rivenType": "shotgun", "i18n": {"en": {"name": "Sobek"}}}]
    both = [contract(0, 500), contract(1, 90, private=True, visible=False)]
    ids = lambda: [(r["id"], r["hidden"]) for r in core.my_contracts()]
    core.market_note_rivens(both, "tenno.", "pc", weapons, True)
    assert ids() == [("c0", False), ("c1", True)] and len(core.load_my_rivens()["rivens"]) == 1
    core.market_note_rivens(both[:1], "tenno.", "pc", weapons)                       # (a look that can't see hidden ones)
    assert ids() == [("c0", False), ("c1", True)]
    core.market_note_rivens([both[0], contract(1, 90)], "tenno.", "pc", weapons)
    assert ids() == [("c0", False), ("c1", False)]
    core.market_note_rivens(both, "tenno.", "pc", weapons, True)
    core.market_note_rivens(both[:1], "tenno.", "pc", weapons, True)
    assert ids() == [("c0", False)]


def test_a_listing_that_is_sent_elsewhere_stops_there(market, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    account, riven = signed_in(market), core.market_riven(RIVEN, RIVEN_WEAPONS)
    says = lambda code, reply=b"", headers=None: urllib.error.HTTPError("", code, "", headers or {}, io.BytesIO(reply))
    market.fail["POST", "/v1/auctions/create"] = says(301, headers={"Location": "https://api.warframe.market/v1/auctions/new?for=tenno."})
    with pytest.raises(core.MarketError, match="moved the address Reliquary uses to list this riven .HTTP 301.. Nothing was changed there") as e:
        core.market_list_riven(account, riven, 500)
    assert (e.value.kind, e.value.code) == ("refused", 301) and len(market.bodies("POST", "/v1/auctions/create")) == 1 and market.auctions == []
    assert "moved to /v1/auctions/new" in caplog.text and "tenno" not in caplog.text
    # what's wrong is in the log by field, but nothing you typed
    market.fail["POST", "/v1/auctions/create"] = says(400, b'{"error": {"item": {"name": ["app.form.invalid"]}, "note": ["a b@example.com"]}}')
    with pytest.raises(core.MarketError, match="wouldn't list this riven: invalid"):
        core.market_list_riven(account, riven, 500)
    assert "POST /v1/auctions/create -> HTTP 400 (item.name app.form.invalid)" in caplog.text and "example.com" not in caplog.text


def test_a_sign_in_page_that_is_gone_is_not_your_passwords_fault(market):
    for code, says in ((301, "moved the address Reliquary uses to sign you in"), (403, "wouldn't sign you in .HTTP 403."), (404, "wouldn't sign you in"),
                       (429, "too many requests"), (401, "Wrong email or password")):
        market.fail["POST", "/v1/auth/signin"] = urllib.error.HTTPError("", code, "", {}, io.BytesIO(b""))
        with pytest.raises(core.MarketError, match=says):
            signed_in(market)


def test_a_riven_that_is_not_fully_known_is_not_listed():
    for change, lacks in (({"polarity": ""}, "polarity"), ({"mr": None}, "mastery"), ({"name": "Dark Split-Sword (Dual Swords)"}, "its name"),
                          ({"weapon": "Made Up", "path": "x", "name": "Made Up Crita-hexatis"}, "its weapon"),
                          ({"neg": [{"stat": "New Stat", "text": "New Stat", "grade": "B"}]}, "the stat New Stat"),
                          ({"neg": [{"stat": "Zoom", "text": "Zoom", "grade": "B"}]}, "the stat Zoom")):
        with pytest.raises(core.MarketError, match=lacks) as e:
            core.market_riven({**RIVEN, **change}, RIVEN_WEAPONS)
        assert e.value.kind == "local"


def test_every_riven_stat_has_warframe_markets_name():
    names = {x[2].partition(" ")[2] for x in core._RIVEN_STATS.values()}
    assert names - set(core._WFM_STATS) == set() and "Attack Speed" in core._WFM_STATS
    assert set(core._WFM_STATS) - names == {"Attack Speed"}


def test_what_warframe_market_says_is_wrong():
    assert core._market_why({"error": {"request": ["app.errors.unauthorized"]}}) == "you're not signed in anymore"
    assert core._market_why({"error": {"platinum": ["app.order.exceededOrderLimit"], "x": "too_small"}}) == "exceeded order limit, too small"
    assert core._market_why(None) == core._market_why({"error": None}) == core._market_why([1]) == ""


def test_a_release_without_the_file_shows_no_sign_in(data_dir):
    assert not core.listing_on()
    (data_dir / "reliquary_listing_on.txt").write_text("")
    assert core.listing_on()
    ignored = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".gitignore"), encoding="utf-8").read().split()
    assert "reliquary_listing_on.txt" in ignored


@pytest.mark.skipif(sys.platform != "win32", reason="Windows' Credential Manager")
def test_credential_manager_for_real():
    """With a name of its own, gone again afterwards: the app's sign-in isn't touched."""
    import conftest
    save, load, delete = conftest.CREDENTIALS
    name = f"Reliquary test {os.getpid()}"
    try:
        assert load(name) is None
        save(name, "tenno.", b"made-up." * 100)
        assert load(name) == ("tenno.", b"made-up." * 100)
        save(name, "tenno 2", b"x")
        assert load(name) == ("tenno 2", b"x")
        with pytest.raises(OSError):
            save(name, "tenno.", b"x" * 5000)                    # more than Windows keeps
    finally:
        delete(name)
    assert load(name) is None
    delete(name)


# ---------- trades from Warframe's own log ----------

def _log_trade(at, gave, got, user="Somebody\ue000", done=True):
    """A trade the way the game writes it, at so many seconds after its start."""
    side = lambda things: "".join(f"\r{x}\r\n" for x in things)
    text = (f"{at:.3f} Script [Info]: Dialog.lua: Dialog::CreateOkCancel(description=Are you sure you want to accept this trade? "
            f"You are offering:\r\n{side(gave)}\r\r\n\r\r\nand will receive from {user} the following:\r\n"
            f"{side(got)[:-2]}, title= leftItem=/Menu/Confirm_Item_Ok, rightItem=/Menu/Confirm_Item_Cancel)\r\n"
            f"{at + 3:.3f} Script [Info]: Dialog.lua: Dialog::SendResult(4)\r\n")
    return text + (f"{at + 4:.3f} Script [Info]: Dialog.lua: Dialog::CreateOk(description=The trade was successful!, title= "
                   "leftItem=/Menu/Confirm_Item_Ok)\r\n" if done else "")


LOG_BEGAN = 1798000000                                              # 2026-12-23 04:26:40 UTC


def _log_head(utc="Wed Dec 23 04:26:40 2026", me="Tenno"):
    return (f"0.000 Sys [Diag]: Build Label\r\n0.000 Sys [Diag]: Current time: Tue Dec 22 23:26:40 2026 [UTC: {utc}]\r\n"
            f"5.000 Sys [Info]: Logged in {me}.\r\n")


def _write_log(text, mode="wb"):
    os.makedirs(os.path.dirname(core.GAME_LOG), exist_ok=True)
    with open(core.GAME_LOG, mode) as f:
        f.write(text.encode("utf-8"))


def _aleca(at, plat, gave, user="Som*****", ranks=None):
    return {"ts": LOG_BEGAN + at, "user": user, "plat_in": plat, "plat_out": 0, "gave": gave, "gave_ranks": ranks or [None] * len(gave),
            "got": [[core.PLAT_PATH, plat]], "got_ranks": [None]}


def test_game_log_reads_trades_as_they_are_written(data_dir):
    log = core.GameLog()
    with pytest.raises(FileNotFoundError):
        log.read()
    first = _log_trade(100, ["Axi A1 Relic [RADIANT] x 3", "Ash Prime Systems Blueprint"], ["Platinum x 1,250"])
    text = _log_head() + first
    _write_log(text[:-60])                                          # the game writes it in pieces: the last line isn't whole yet
    assert log.read() == [] and log.read() == []
    _write_log(text[-60:], "ab")
    assert log.read() == [{"ts": LOG_BEGAN + 100, "user": "Som*****", "account": "Tenno",
                           "gave": [("Axi A1 Relic [RADIANT]", 3), ("Ash Prime Systems Blueprint", 1)], "got": [("Platinum", 1250)]}]
    assert log.read() == []
    _write_log(_log_trade(200, ["Lith G1 Relic"], ["Platinum x 5"], done=False), "ab")                 # called off
    _write_log(_log_trade(300, ["Platinum x 20"], ["Lith G1 Relic", "Lith G1 Relic"]), "ab")
    _write_log(_log_trade(400, ["Lith G1 Relic"], []), "ab")                                        # a present
    got = log.read()
    assert [(t["ts"] - LOG_BEGAN, t["gave"], t["got"]) for t in got] == [
        (300, [("Platinum", 20)], [("Lith G1 Relic", 1)] * 2), (400, [("Lith G1 Relic", 1)], [])]
    assert log.unread == 0
    _write_log(_log_head("Wed Dec 23 06:26:40 2026") + _log_trade(50, ["Lith G1 Relic"], ["Platinum x 7"]))     # the game was started again
    assert [t["ts"] for t in log.read()] == [LOG_BEGAN + 7200 + 50]


def test_game_log_says_when_a_trade_cant_be_read(data_dir):
    done = "9.000 Script [Info]: Dialog.lua: Dialog::CreateOk(description=The trade was successful!, title= x)\r\n"
    _write_log(_log_head() + _log_trade(3, ["A"], ["Platinum x 5"]).replace("and will receive from", "and gets from") + done)
    log = core.GameLog()
    assert log.read() == [] and log.unread == 2
    broken = _log_trade(20, ["A", "B"], ["Platinum x 5"]).replace("\rB", "20.100 Net [Info]: something else\r\n\rB")
    _write_log(broken, "ab")
    assert log.read() == [] and log.unread == 3                     # another line in the middle: rather nothing than half of it
    _write_log("3.000 Sys [Info]: no clock\r\n" + _log_trade(20, ["A"], ["Platinum x 5"]))
    log = core.GameLog()
    assert log.read() == [] and log.unread == 1


def _log_mission(picked="", level="/Lotus/Levels/Proc/Grineer/GrineerOceanDefense/ANrA.lp"):
    return (f'10.000 Net [Info]: Set squad mission: {{{picked}"name":"SolNode122_ActiveMission"}}\r\n' if picked is not None else "") + (
        f"12.000 Sys [Info]: ===[ Game successfully connected to: {level} ]===\r\n")


SHIP = _log_mission(None, "/Lotus/Levels/Proc/PlayerShip/AeAr.lp")


def test_mission_log_says_when_youre_in_a_mission_that_isnt_a_fissure(data_dir):
    log = core.MissionLog()
    assert not log.resting()                                        # no log
    _write_log(_log_head() + SHIP)
    assert not log.resting()
    _write_log(_log_mission(), "ab")
    assert log.resting() and log.resting()
    _write_log(SHIP[:-20], "ab")
    assert log.resting()                                            # the line isn't whole yet
    _write_log(SHIP[-20:], "ab")
    assert not log.resting()
    _write_log(_log_mission('"voidTier":"VoidT3",'), "ab")
    assert not log.resting()                                        # a fissure
    _write_log(SHIP + _log_mission(), "ab")
    assert log.resting() and core.MissionLog().resting()            # also when Reliquary starts in the middle of one
    _write_log("13.000 Script [Info]: ProceduralLevel.lua: Got Mission: Neo Fissure difficulty: 0.6\r\n", "ab")
    assert not log.resting()                                        # somebody else picked it
    _write_log(SHIP + _log_mission() + _log_mission(None, "/Lotus/Levels/Hub/SomeRelay.level"), "ab")
    assert not log.resting()
    _write_log(_log_mission(), "ab")
    assert log.resting()
    _write_log(_log_head())                                         # the game was started again
    assert not log.resting()


def test_find_tabs_looks_further_up(monkeypatch):
    reader, asked = core.ScreenReader(), []
    monkeypatch.setattr(reader, "_ask", lambda *a: asked.append(a) or ({"tab": "other", "icon": "33 210"} if len(asked) == 3 else {"tab": "", "icon": "1 1"}))
    assert reader.find_tabs(50, 800, 400, 200) and reader.helper.icon_at == (33, 210)
    assert asked == [(10, 580, 480, 180, "b"), (10, 420, 480, 180, "b"), (10, 260, 480, 180, "b")]
    assert not reader.find_tabs(50, 20, 400, 200)
    reader.close()


def test_log_trade_names_things_like_alecaframe():
    cat = CATALOGUE + [mk_item("arcane_energize", "Arcane Energize", ["arcane_enhancement"], maxRank=5, gameRef="/Lotus/Upgrades/CosmeticEnhancers/Energize"),
                       mk_item("rifle_riven_mod_veiled", "Rifle Riven Mod (Veiled)", ["mod"], gameRef="/Lotus/x")]
    dots = "Arcane Energize " + "\ue08f" * 5
    t = core.log_trade({"ts": 1.0, "user": "Som*****", "account": "Tenno", "got": [("Platinum", 90)], "gave": [
        ("Axi A1 Relic [RADIANT]", 2), ("Axi A1 Relic", 1), (dots, 1), (dots, 1), ("Arcane Energize " + "\ue090" * 5, 1),
        ("Kuva Bramma Conci-deciton (RIVEN RANK 8)", 1), ("Kohm Satinok", 1), ("Rifle Riven Mod (RIVEN RANK 0)", 1),
        ("Something New", 1)]}, cat)
    relic = "/Lotus/Types/Game/Projections/T4VoidProjectionE"
    assert list(zip(t["gave"], t["gave_ranks"])) == [
        ([relic + "Platinum", 2], None), ([relic + "Bronze", 1], None), (["/Lotus/Upgrades/CosmeticEnhancers/Energize", 2], 5),
        (["/Lotus/Upgrades/CosmeticEnhancers/Energize", 1], 0), (["/AF_Special/Riven/Kuva Bramma/Conci-deciton", 1], 8),
        (["/AF_Special/Riven/Kohm/Satinok", 1], None), (["/Lotus/Upgrades/Mods/Randomized/RawRifleRandomMod", 1], 0),
        (["/AF_Special/Other/Something New", 1], None)]
    assert (t["plat_in"], t["plat_out"], t["got"]) == (90, 0, [[core.PLAT_PATH, 90]])
    assert core.trade_relic(cat, relic + "Platinum") == ("Axi A1", "Radiant")


def test_a_trade_in_the_log_and_from_alecaframe_counts_once(data_dir):
    arcane, part = "/Lotus/Upgrades/CosmeticEnhancers/Energize", "/part"
    logged = [{**_aleca(at, plat, gave, ranks=ranks), "account": who} for at, plat, gave, ranks, who in (
        (100, 40, [[part, 1]], None, "Tenno"), (130, 40, [[part, 1]], None, "Tenno"), (500, 90, [[arcane, 1]], [5], "Tenno"),
        (900, 12, [[part, 1]], None, "Tenno"), (950, 15, [[part, 1]], None, "Other"))]
    assert core.save_log_trades(logged) == logged and core.save_log_trades(logged) == []
    assert len(core.load_stats()["trades"]) == 5                    # no AlecaFrame: all of them
    aleca = [_aleca(100.14, 40, [["/partComponent", 1]]), _aleca(500.14, 90, [[arcane, 1]]), _aleca(700, 12, [["/x", 1]], user="Els*****")]
    got = core.with_log_trades(aleca, logged)
    assert [(t["ts"] - LOG_BEGAN, t["plat_in"]) for t in got] == [(100, 40), (130, 40), (500, 90), (700, 12), (900, 12)]
    assert got[0]["gave"] == [["/partComponent", 1]]                 # AlecaFrame's own path where it has the trade
    assert got[2]["gave_ranks"] == [5]                               # with the rank it left out
    assert all(t.get("account") != "Other" for t in got)             # AlecaFrame's are one account's, so not the other one's
    late = core.with_log_trades(aleca + [_aleca(130.2, 40, [["/partComponent", 1]]), _aleca(4500, 12, [[part, 1]])], logged)
    assert [t["ts"] - LOG_BEGAN for t in late] == [100, 130, 500, 700, 900]      # (4500: the same deal by a clock that's off)


def test_alecaframes_own_trades_are_saved_without_the_logs(web, data_dir, monkeypatch):
    core.save_log_trades([{**_aleca(100, 40, [["/part", 1]]), "account": "Tenno"}])
    got = core.fetch_aleca_stats("tok")
    assert len(got["trades"]) == len(core.load_stats()["trades"]) == len(core._saved_stats()["trades"]) + 1


def test_a_trade_only_in_the_log_uses_up_todays_and_lowers_the_stock(data_dir):
    core.save_log_trades([{**_aleca(100, 40, [["/part", 2]]), "account": "Tenno"}])
    stats = core.load_stats()
    assert core.trades_left({**stats, "mr": 10}, now=LOG_BEGAN + 200)["left"] == 9
    assert core.traded_since(LOG_BEGAN) == [(-1, "/part", 2, None)] and core.traded_since(LOG_BEGAN + 101) == []


def test_log_missed_counts_trades_the_log_should_have_had(data_dir):
    _write_log(_log_head() + _log_trade(100, ["A"], ["Platinum x 40"]) + "5000.000 Sys [Info]: x\r\n")
    log = core.GameLog()
    core.save_log_trades([core.log_trade(t, CATALOGUE) for t in log.read()])
    save = lambda *trades: core._write_json(core.STATS_FILE, {"points": [], "trades": list(trades)})
    save(_aleca(-50, 9, [["/x", 1]]), _aleca(100.1, 40, [["/x", 1]]), _aleca(4990, 9, [["/x", 1]]))
    assert core.log_missed(log) == 0                                # before it, in it, and too new to be sure
    save(_aleca(100.1, 40, [["/x", 1]]), _aleca(2000, 9, [["/x", 1]]))
    assert core.log_missed(log) == 1


# ---------- what the app says it is ----------

def test_the_sites_see_the_name_and_contact_of_your_own_file(data_dir, market, monkeypatch):
    usual, file, sites = f"reliquary/{core.__version__}", data_dir / "reliquary_sends_as.txt", ("https://api.warframe.market/v2/items", "https://warframe.market/static/x.png")
    ours = ("https://api.github.com/repos/a/b/releases/latest", "https://github.com/a/b/releases/download/prices/x.gz",
            "https://release-assets.githubusercontent.com/x")
    says = lambda: {core.user_agent(u) for u in sites}
    assert says() == {usual}                                             # no file: as always
    file.write_text("# a note: with a colon\nName: Made Up Tool\nContact:\n", "utf-8-sig")
    assert says() == {f"Made-Up-Tool/{core.__version__}"}
    file.write_text("name: MadeUp\r\ncontact: made.up@example.com\r\n", "utf-8")
    mine = f"MadeUp/{core.__version__} (made.up@example.com)"
    assert says() == {mine}
    others = (core.DROPTABLES_URL, core.DE_EXPORT_FILE, "https://docs.google.com/x", "https://stats.alecaframe.com/x", "http://api.warframe.market/v2/items",
              "https://warframe.market.example.com/x", "https://notwarframe.market/x")
    assert {core.user_agent(u) for u in others} == {f"MadeUp/{core.__version__}"}                # only warframe.market asks for a contact, and only over https
    assert {core.user_agent(u) for u in ours} == {usual}                 # GitHub never gets the other name
    file.write_text("Name: \nContact: made.up@example.com\n", "utf-8")
    assert says() == {usual}                                             # no contact with the usual name
    file.write_text("Name: Mäde\x00Up\nContact: a (b)\\ c\u2028X-Odd: 1\n", "utf-8")
    assert says() == {f"M-de-Up/{core.__version__} (a b cX-Odd: 1)"}       # nothing that breaks a header

    file.write_text("Name: MadeUp\nContact: made.up@example.com\n", "utf-8")
    signing_in, real = [], core._open_here
    monkeypatch.setattr(core, "_open_here", lambda req, *a, **k: signing_in.append(req.get_header("User-agent")) or real(req, *a, **k))
    signed_in(market)
    assert signing_in == [mine]                                          # with your account too
    sent = []

    def answer(req, timeout, follow=True):
        sent.append((urllib.parse.urlsplit(req.full_url).hostname, req.get_header("User-agent")))
        return io.BytesIO(b"{}")
    monkeypatch.setattr(core, "open_url", answer)
    core.http_json(sites[0])
    core.http_bytes(core.DROPTABLES_URL)
    core.http_json(ours[0])
    assert sent == [("api.warframe.market", mine), ("www.warframe.com", f"MadeUp/{core.__version__}"), ("api.github.com", usual)]


def test_your_own_name_for_the_app_stays_off_github():
    ignored = open(os.path.join(os.path.dirname(core.__file__), ".gitignore"), encoding="utf-8").read().split()
    assert "reliquary_sends_as.txt" in ignored


def test_spares_say_their_rank():
    # d, Dec 23: "when I'm sorting my max rank price and it says I have 3 spare I thought that meant 3 max rank"
    row = {**core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)["serration"], "equipped": 0, "in_use": {}}
    say = lambda ranks, **k: core.spare_text(core.item_values({**row, "ranks": ranks, "have": sum(ranks.values()), **k}, {}))
    assert say({0: 3, 3: 1}) == "3 R0" and say({0: 3}) == "2 R0"                    # the best one is yours to keep
    assert say({0: 30, 10: 1}, equipped=1, in_use={10: 1}) == "30 R0"
    assert say({0: 2, 10: 2}) == "2 R0 + 1 R10" and say({5: 1, 10: 1}) == "1 R5"
    v = core.item_values({**row, "ranks": {0: 2, 10: 2}, "have": 4}, {"serration": {"steady": 3, "max": {"steady": 30}}})
    assert v["spare"] == 3 and v["spare_worth"] == 36


def test_arcanes_have_no_spares_before_a_maxed_one(data_dir):
    # d, Dec 23: "I dont have a max rank 5 arcane reaper, so the 3 I have aren't spares yet"
    row = {**core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)["arcane_energize"], "equipped": 0, "in_use": {}}
    cache = {"arcane_energize": {"steady": 10, "max": {"steady": 200}}}

    def look(ranks, **k):
        r = {**row, "ranks": ranks, "have": sum(ranks.values()), **k}
        v = core.item_values(r, cache)
        return v["spare"], v["spare_worth"] or 0, core.spare_text(v) if v["spare"] else core.to_max_text(r, v)
    assert row["max_rank"] == 5
    assert look({0: 3, 3: 1}) == (0, 0, "8 more for R5")                            # an R3 is made of 10
    assert look({0: 30}) == (0, 0, "enough to make an R5") and look({0: 1}) == (0, 0, "20 more for R5")
    assert look({0: 4}, equipped=1, in_use={0: 1}) == (0, 0, "17 more for R5")
    assert look({0: 3, 5: 1}) == (3, 30, "3 R0") and look({0: 3, 5: 1}, equipped=1, in_use={5: 1}) == (3, 30, "3 R0")
    assert look({5: 2}) == (1, 200, "1 R5") and look({}) == (0, 0, "")
    mod = core.item_values({**row, "tab": "Mods", "ranks": {0: 3}, "have": 3}, cache)
    assert mod["spare"] == 2 and mod["to_max"] is None                              # mods take endo, not copies


# ---------- good to sell now ----------

def _weekly(price, weeks=52):
    """A past that never moved: {weeks ago: price}."""
    return {k: price for k in range(2, weeks + 2)}


def test_a_price_is_compared_with_the_items_own_past():
    # d, Dec 23: "I'd also like to know what's good to sell now"
    s = core.sell_signal(_weekly(20), 30)
    assert (s["kind"], s["good"], s["over"], s["usual"], s["pct"], s["why"]) == ("high", True, 10, 20, 50, "highest in a year")
    assert core.sell_signal(_weekly(20), 30, first=400)["why"] == "all-time high"           # it's younger than what's saved
    s = core.sell_signal({**_weekly(20, 200), 150: 40}, 30, first=1500)
    assert s["why"] == "highest in 2 years"                                                 # it was higher 150 weeks ago
    s = core.sell_signal({**_weekly(20), 5: 31, 6: 31, 7: 31}, 30)
    assert s["good"] and s["why"] == "near its 1-year high"                                 # it was 31p a month ago
    s = core.sell_signal({**_weekly(20), 5: 60, 6: 60, 7: 60}, 30)
    assert not s["good"] and s["kind"] == "" and s["why"] == "50% over usual"               # half of what it went for: wait
    assert core.sell_signal({**_weekly(20), 5: 900}, 30)["good"]                            # one joke week doesn't count
    s = core.sell_signal(_weekly(20), 15)
    assert (s["kind"], s["good"], s["why"]) == ("low", False, "25% under usual")
    assert core.sell_signal(_weekly(20), 20)["why"] == "its usual price"
    assert core.sell_signal(_weekly(20, 5), 30) is None and core.sell_signal(_weekly(20), None) is None


def test_a_reason_never_says_highest_when_it_was_dearer_since():
    # d's Auger Strike, Dec 23: "highest in a year" at 27p, 12 days after it went for 34p. The last two weeks weren't looked at
    old = [(ago, 20) for ago in range(31, 800)]
    say = lambda price, recent, **k: core.sell_signal(_weekly(20), price, seen=old + recent, **k)
    s = say(27.2, [(12, 34.3), (1, 27.9), (30, 19)])
    assert s["good"] and not s["top"] and (s["why"], s["peak"]) == ("still 7p over usual, was 34p", 34) and core.sell_text(s) == s["why"]
    s = say(27.2, [(12, 28.4), (1, 27)])
    assert not s["top"] and s["why"] == "near its 2-year high" and say(27.2, [(12, 28.4)], first=799)["why"] == "near its all-time high"
    s = say(27.2, [(12, 27.4), (1, 26)])                                                    # 27p is 27p: what the card and the graph show
    assert s["top"] and s["why"] == "highest in 2 years" and say(27.2, [(12, 27)], first=799)["why"] == "all-time high"
    s = core.sell_signal(_weekly(20), 27.2, seen=old + [(45, 40), (12, 26)])
    assert s["top"] and s["why"] == "36% over usual"                                        # 40p, but not in the last weeks
    # a set that has come down from its top got cheaper no more often than any other thing
    assert not say(27.2, [(12, 34)], a_set=True)["good"] and say(27.2, [(12, 27)], a_set=True)["good"]


def test_the_days_of_the_last_two_weeks_count_for_the_reason(data_dir):
    items, last = _sell_items(), _tuesday()
    core._save_weeks({"hornet#0": {last - 7 * k: (20, 20, 50) for k in range(2, 200)}})
    _sell_file([("id-hornet", last - d, p, 40, {"mod_rank": 0}) for d, p in ((0, 30), (1, 31), (5, 38), (9, 30))], last)
    s = core.sell_signals("pc", [("x", items["hornet"], 0, 30, 1)])["x"]
    assert s["good"] and s["why"] == "still 10p over usual, was 38p"


def test_why_something_is_good_to_sell_says_what_it_usually_goes_for():
    # d, Dec 25: "it's saying good to sell now, but price is down from 34p. make better explanations"
    old = [(ago, 20) for ago in range(31, 800)]
    lines = lambda price, recent=(): core.sell_lines(core.sell_signal(_weekly(20), price, seen=old + list(recent)))
    assert lines(27.2, [(12, 34.3)]) == ["still 7p over its usual 20p, already down from 34p", "still 7p over usual, already down from 34p", "still 7p over usual, was 34p"]
    assert lines(30) == ["highest in 2 years, usually 20p", "highest in 2 years"] and lines(27.2, [(12, 28.4)])[0] == "near its 2-year high, usually 20p"
    assert lines(27.2, [(45, 40), (12, 26)]) == ["36% over its usual 20p"]
    soon = core.soon_signal(core.sell_signal(_weekly(20), 20), {"from": 0}, True)
    assert core.sell_lines(soon) == [soon["why"] + ", so it'll likely drop", soon["why"]]
    assert all(line for sig in (core.sell_signal(_weekly(20), 15), core.sell_signal(_weekly(20), 20)) for line in core.sell_lines(sig))


def test_how_a_sell_reason_reads():
    high = core.sell_signal(_weekly(20), 29.6)
    assert core.sell_text(high) == "highest in a year (+10p)" and core.sell_text({**high, "rank": 10}, 10) == "R10: highest in a year (+10p)"
    assert core.sell_text({**high, "price": 30}) == "30p, highest in a year (+10p)"         # a relic: what it goes for
    low = core.sell_signal(_weekly(20), 15)
    assert core.sell_text(low) == "" and core.sell_text(low, always=True) == "25% under usual" and core.sell_text(None) == ""
    assert [core.span_text(d) for d in (40, 90, 364, 365, 800)] == ["40 days", "3 months", "12 months", "a year", "2 years"]


def _sell_file(rows, last):
    """The daily file with rows of (item id, day, price, sales, {column: value}), and `last` as its newest day."""
    db = core._daily_db()
    with db:
        for n, (item, day, price, sold, more) in enumerate(rows):
            row = {"moving_avg": price, "median": price, "volume": sold, **more}
            db.execute(f"INSERT INTO sales (item, day, n, {', '.join(row)}) VALUES (?, ?, ?{', ?' * len(row)})", (item, day, n, *row.values()))
        db.execute("INSERT OR REPLACE INTO days (day, items) VALUES (?, ?)", (last, 1))
    db.close()


def _tuesday():
    """The newest Tuesday but one, so what's saved is never too old."""
    today = int(time.time() // core.DAY) - 1
    return today - (today - core.WEEK_DAY) % 7


def _sell_items():
    return {s: {**_cat(s, n, "/" + s, tags, **more), "id": "id-" + s} for s, n, tags, more in (
        ("hornet", "Hornet Strike", ["mod"], {"maxRank": 10}), ("ash_set", "Ash Prime Set", ["prime", "set"], {}),
        ("lith_a1_relic", "Lith A1 Relic", ["relic"], {}))}


def test_good_to_sell_reads_the_rank_you_can_sell(data_dir):
    items, last = _sell_items(), _tuesday()
    core._save_weeks({"hornet#0": {last - 7 * k: (20, 20, 50) for k in range(200)},
                      "hornet#10": {last - 7 * k: (90, 90, 50) for k in range(200)}})
    now = [("id-hornet", last - d, 30, 40, {"mod_rank": 0}) for d in range(7)] + [("id-hornet", last - d, 90, 1, {"mod_rank": 10}) for d in range(7)]
    _sell_file(now, last)
    ask = lambda rank, price: core.sell_signals("pc", [("x", items["hornet"], rank, price, 1)]).get("x")
    assert ask(0, 30)["good"] and ask(0, 30)["why"] == "highest in 3 years"
    assert ask(10, 120) is None                                                             # 7 sales a week: too few to say
    assert ask(0, 9) is None                                                                # not worth a trade
    assert core.sell_signals("ps4", [("x", items["hornet"], 0, 30, 1)]) == {}               # this file is PC only
    both = {("hornet", 0): ask(0, 30), ("hornet", 10): {**ask(0, 30), "over": 25}, ("b", 0): {"good": False, "top": False, "over": 99}, ("b", 10): {"good": True, "top": False, "over": 1}}
    assert {k: s["rank"] for k, s in core.best_sells(both).items()} == {"hornet": 10, "b": 10}


def test_only_spares_are_good_to_sell(data_dir):
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    now = {"steady": 20, "n_steady": 9, "ts_steady": time.time(), "split": True}
    cache = {"serration": {**now, "max": {"steady": 90, "n_steady": 9}, "max_rank": 10}, "aeolak_set": now, "kronen_prime_set": now,
             "arcane_energize": {**now, "steady": 9, "max": {"steady": 90, "n_steady": 9}, "max_rank": 5}}
    got = {key: (rank, price, n) for key, _it, rank, price, n in core.sell_wanted(items.values(), cache)}
    # the one Serration at R10 is in a build, the Aeolak isn't a full set, the arcanes go for under 10p
    assert got == {("serration", 0): (0, 20, 300), ("kronen_prime_set", 0): (0, 20, 2)}


def test_something_new_thats_getting_cheaper_is_good_to_sell(data_dir):
    items, last = _sell_items(), _tuesday()
    core._save_weeks({"other#0": {last - 7 * k: (5, 5, 5) for k in range(100)}})            # so what's saved goes back further
    _sell_file([("id-ash_set", last - d, 60 + 2 * d, 30, {}) for d in range(20)], last)
    ask = lambda price: core.sell_signals("pc", [("x", items["ash_set"], 0, price, 1)]).get("x")
    assert (ask(60)["kind"], ask(60)["good"], ask(60)["why"]) == ("new", True, "new and getting cheaper")
    assert core.sell_lines(ask(60))[0] == "it's new, and those keep getting cheaper"
    assert ask(90) is None                                                                  # not falling, and too new for a usual price


def test_relics_go_by_what_intact_ones_sold_for(data_dir):
    items, last = _sell_items(), _tuesday()
    core.record_price_history("pc", {"lith_a1_relic": {last - d: (8, 8, 9, 1, 9) for d in range(14, 700)}})
    intact = [("id-lith_a1_relic", last - d, 16, 5, {"subtype": "intact"}) for d in range(10)]
    ask = lambda copies=6: core.sell_signals("pc", [(("Lith A1",), items["lith_a1_relic"], 0, None, copies)]).get(("Lith A1",))
    # (one Radiant at 179p used to make every Intact one look dear)
    _sell_file(intact + [("id-lith_a1_relic", last, 179, 30, {"subtype": "radiant"})], last)
    assert ask()["good"] and ask()["price"] == 16 and ask()["over"] == 8 and core.sell_text(ask()).startswith("16p, highest in ")
    db = core._daily_db()
    with db:
        db.execute("DELETE FROM sales WHERE day < ?", (last - 1,))                          # all on two days: one person buying a pile
    db.close()
    assert ask() is None


def test_one_day_a_week_is_kept_for_good(data_dir):
    items, last = _sell_items(), _tuesday()
    rows = [("id-hornet", last - d, 30, 4, {"mod_rank": 0}) for d in range(15)] + \
           [("id-lith_a1_relic", last - d, 7, 4, {"subtype": "intact"}) for d in range(15)]
    _sell_file(rows, last)
    core.keep_weeks(items.values())
    assert sorted(core.price_weeks("hornet#0")) == [last - 14, last - 7, last]
    assert core.price_weeks("lith_a1_relic") == {} and len(core.price_history("pc", "lith_a1_relic")) == 15      # relics: every day
    # once per file: nothing is read again until there's a newer one
    _sell_file([("id-hornet", last - 21, 99, 4, {"mod_rank": 0})], last)
    core.keep_weeks(items.values())
    assert last - 21 not in core.price_weeks("hornet#0")


def test_mods_have_a_graph_further_back_than_90_days(data_dir):
    items, last = _sell_items(), _tuesday()
    core._save_weeks({"hornet#0": {last - 700: (11, 12, 5), last: (99, 99, 1)}})
    _sell_file([("id-hornet", last, 30, 4, {"mod_rank": 0})], last)
    assert core.item_history("pc", items["hornet"]) == [((last - 700) * core.DAY, 11, 12, 5), (last * core.DAY, 30, 30, 4)]


def test_the_archive_also_has_mods_and_sets_that_arent_prime(data_dir):
    items = {**_sell_items(), "braton": {**_cat("braton_vandal_set", "Braton Vandal Set", "/b", ["set"]), "id": "id-b"}}
    others = core.archive_others(items.values())
    assert {it["slug"] for it in others.values()} == {"hornet", "braton_vandal_set"}        # prime sets and relics are kept day by day
    row = lambda price, **k: {**_stat_day(19004, price, price, 10, **k)}
    core.import_archive_week({"Hornet Strike": [row(20, mod_rank=0), row(50, mod_rank=10), row(1, mod_rank=0, order_type="sell")],
                              "Braton Vandal Set": [row(70)], "Ash Prime Set": [row(5)]}, others)
    assert {k: [p[0] for p in core.price_weeks(k).values()] for k in ("hornet#0", "hornet#10", "braton_vandal_set", "ash_set")} == \
        {"hornet#0": [20], "hornet#10": [50], "braton_vandal_set": [70], "ash_set": []}


def test_a_riven_is_good_to_sell_when_its_weapon_really_sells_for_more():
    sold = [(20000 + 7 * k, 20) for k in range(30)]
    dear = sold + [(20210, 40), (20217, 44)]
    s = core.riven_sell({"sold": dear}, 45, today=20220)
    assert s["good"] and s["over"] == 22 and "highest in" in s["why"]
    assert not core.riven_sell({"sold": dear}, 20, today=20220)["good"]                     # the trash price didn't follow
    assert core.riven_sell({"sold": dear}, 45, today=20300) is None                         # old figures
    assert core.riven_sell({"sold": dear}, 45, today=20220.7)["why"] == s["why"]             # (it said 'highest in 7.0 months')
    assert core.riven_sell({"sold": dear[-9:]}, 45, today=20220) is None and core.riven_sell({"sold": dear}, None, today=20220) is None


# ---------- what a mod or arcane does (d, Dec 23: "I should be able to click on the picture of a mod/arcane to see what it does") ----------

EFFECTS = {"ExportUpgrades": [
    {"uniqueName": "/Mods/Overkill", "name": "Overkill", "levelStats": [
        {"stats": [f"+{30 * n}% Weak Point Damage", f"+{10 * n}% <DT_POISON_COLOR>Toxin"]} for n in range(1, 7)]},
    {"uniqueName": "/Mods/Beginner/Maglev", "name": "Maglev", "levelStats": [{"stats": ["+1% Slide"]}, {"stats": ["+2% Slide"]}]},
    {"uniqueName": "/Mods/MaglevTwo", "name": "Maglev", "levelStats": [{"stats": ["+5% Slide"]}, {"stats": ["+10% Slide"]}, {"stats": ["+15% Slide"]}]},
    {"uniqueName": "/Mods/Stance", "name": "Stance", "description": "Powerful arcing strikes."},
    {"uniqueName": "/Mods/Nothing", "name": "Nothing"}],
    "ExportAvionics": [{"uniqueName": "/Railjack/Warhead", "name": "Warhead", "levelStats": [{"stats": ["+5% Ordnance Damage"]}, {"stats": ["+9% Ordnance Damage"]}]}],
    "ExportRelicArcane": [
    {"uniqueName": "/Arcanes/Reaper", "name": "Arcane Reaper", "levelStats": [
        {"stats": ["On Melee Kill:\r\n+4 Health Regen/s and +110 Armor for 10s."]},
        {"stats": ["On Melee Kill:\r\n+8 Health Regen/s and +220 Armor for 10s.\r\n+1 Arcane Revive", "+1 Arcane Revive"]}]},
    {"uniqueName": "/Projections/LithA1", "name": "Lith A1 Relic", "description": "Relic"}]}


def market_mod(name, ref, top):
    return {"slug": name.lower().replace(" ", "_"), "gameRef": ref, "maxRank": top, "i18n": {"en": {"name": name, "icon": "big.webp"}}}


def test_what_mods_and_arcanes_do_at_every_rank(data_dir, monkeypatch):
    asked = []
    monkeypatch.setattr(core, "_de_index", lambda: "")
    monkeypatch.setattr(core, "_de_export", lambda kind, index: asked.append(kind) or EFFECTS)
    overkill = market_mod("Overkill", "/Mods/Overkill", 5)
    assert core.item_effect(overkill) == []                                              # not there yet
    assert core.load_item_effects() and asked == ["ExportUpgrades", "ExportManifest", "ExportRelicArcane"]
    assert not core.load_item_effects() and len(asked) == 3                              # kept for a week
    texts = core.item_effect(overkill)
    assert len(texts) == 6 and texts[0] == "+30% Weak Point Damage\n+10% Toxin"
    assert core.effect_table(texts) == {"moving": [0, 1], "rows": [[f"+{30 * n}%", f"+{10 * n}%"] for n in range(1, 7)]}
    reaper = core.item_effect(market_mod("Arcane Reaper", "/Arcanes/Reaper", 1))
    assert reaper[1] == "On Melee Kill:\n+8 Health Regen/s and +220 Armor for 10s.\n+1 Arcane Revive"
    assert core.effect_table(reaper) == {"moving": [0, 1], "rows": [["+4 Health", "+110 Armor"], ["+8 Health", "+220 Armor", "+1 Arcane Revive"]]}
    # another path on warframe.market: by its name, but not the beginner's copy. No more ranks than there are
    assert core.item_effect(market_mod("Maglev", "/Mods/Maglev", 1)) == ["+5% Slide", "+10% Slide"]
    assert core.item_effect(market_mod("Stance", "/Mods/Stance", 3)) == ["Powerful arcing strikes."]
    assert core.item_effect(market_mod("Warhead", "/Railjack/Warhead", 1)) == ["+5% Ordnance Damage", "+9% Ordnance Damage"]
    assert core.item_effect(market_mod("Nothing", "/Mods/Nothing", 3)) == []
    # Warframe's site is down: the ones here stay
    monkeypatch.setattr(core, "_de_index", lambda: 1 / 0)
    assert not core.load_item_effects(max_age=0) and core.item_effect(overkill) == texts


@pytest.mark.parametrize("stats, text", [
    (["Costs <LOWER_IS_BETTER>6.5 <ENERGY> Energy/s"], "Costs 6.5 Energy/s"),
    (["Grants 50<ENERGY>. The next one"], "Grants 50 Energy. The next one"),
    (["restore 50 <SHIELD>Shields within <AFFINITY_SHARE>Affinity Range"], "restore 50 Shields within Affinity Range"),
    (["Tap <ACTIVATE_ABILITY_1> again, or <SECONDARY_FIRE> to launch"], "Tap [Ability 2] again, or [Secondary Fire] to launch"),
    (["+30 for each <UNAIRU_CLEAN>Unairu Mod"], "+30 for each Unairu Mod"),
    (["increased by |PERCENT|%."], "increased by ?%."),
    (["<LINE_SEPARATOR>\\n60% chance", "+100% Gore Chance"], "60% chance\n+100% Gore Chance")])
def test_effect_text_without_the_games_tags(stats, text):
    assert core.effect_text(stats) == text


def test_no_table_when_the_words_change_with_the_rank():
    assert core.effect_table(["Slows by 5%", "Freezes for 5s"]) is None and core.effect_table(["Once"]) is None and core.effect_table([]) is None


def test_a_part_without_a_picture_gets_its_sets():
    """warframe.market has a "?" for the parts of Nautilus, Sevagoth and Epitaph Prime, but not for their sets."""
    def item(name, thumb, *tags):
        return {"tags": ["prime", *tags], "i18n": {"en": {"name": name, "thumb": thumb, "subIcon": "sub/part.png"}}}
    none = f"thumbs/x.{core.NO_PICTURE}.128x128.webp"
    parts = core.build_art_index([item("Nautilus Prime Cerebrum", none, "component"), item("Nautilus Prime Set", "naut.webp", "set"),
                                  item("Ash Prime Blueprint", "ash.png", "blueprint"), item("Ash Prime Set", "ashes.png", "set"),
                                  item("Bo Prime Ornament", none, "component"), item("Bo Prime Set", none, "set")])["parts"]
    assert parts[core.norm("Nautilus Prime Cerebrum")] == ["naut.webp", "sub/part.png"]
    assert parts[core.norm("Ash Prime Blueprint")][0] == "ash.png"
    assert parts[core.norm("Bo Prime Ornament")][0] == "" == parts[core.norm("Bo Prime Set")][0]        # no "?" either


# ---------------------------------------------------------------- mods and rivens drawn as cards

def upgrade(path, name, top=5, **more):
    return {"uniqueName": path, "name": name, "rarity": "RARE", "polarity": "AP_ATTACK", "baseDrain": 4, "fusionLimit": top, "compatName": "Rifle",
            "levelStats": [{"stats": [f"+{10 * n}% Damage"]} for n in range(1, top + 2)], **more}


CARD_EXPORTS = {
    "ExportUpgrades": [upgrade("/Mods/Hit", "Hit"), upgrade("/Mods/Glow", "Glow", baseDrain=-2, compatName="AURA", polarity="AP_WARD"),
                       upgrade("/Mods/Zen", "Zen", baseDrain=0, fusionLimit=0), upgrade("/Mods/Augur", "Augur Pact", modSet="/Sets/Augur"),
                       upgrade("/Mods/Galv", "Galvanized Hit"), upgrade("/Mods/Immortal/One", "Fass"), upgrade("/Mods/Norare", "Plain", rarity=None)],
    "ExportModSet": [{"uniqueName": "/Sets/Augur", "numUpgradesInSet": 6, "stats": ["40% of <ENERGY>Energy", "80% of <ENERGY>Energy"]}],
    "Manifest": [{"uniqueName": "/Mods/Hit", "textureLocation": "\\Lotus\\Hit.jpg!00_abc"},
                 {"uniqueName": next(iter(core._UNVEILED_TYPES)), "textureLocation": "/Lotus/OmegaMod.png!00_def"}]}


def test_what_is_on_a_mods_card(data_dir, monkeypatch):
    monkeypatch.setattr(core, "_de_index", lambda: "")
    monkeypatch.setattr(core, "_de_export", lambda kind, index: CARD_EXPORTS)
    hit = market_mod("Hit", "/Mods/Hit", 5)
    assert core.mod_card(hit) is None                                                    # not there yet
    assert core.load_item_effects()
    assert core.mod_card(hit) == {"tier": "Rare", "name": "Hit", "body": ["+60% Damage"], "for": "RIFLE", "polarity": "Madurai", "rank": 5,
                                  "top": 5, "drain": "9", "art": "/Lotus/Hit.jpg!00_abc", "set": None}
    glow, zen = core.mod_card(market_mod("Glow", "/Mods/Glow", 5)), core.mod_card(market_mod("Zen", "/Mods/Zen", 0))
    assert (glow["drain"], glow["polarity"], glow["for"], zen["drain"]) == ("+7", "Unairu", "AURA", "")
    assert core.mod_card(market_mod("Augur Pact", "/Mods/Augur", 5))["set"] == [6, "40% of Energy"]
    # frames of their own: warframe.market's picture stays
    assert [core.mod_card(market_mod(n, p, 5)) for n, p in (("Galvanized Hit", "/Mods/Galv"), ("Fass", "/Mods/Immortal/One"), ("Plain", "/Mods/Norare"),
                                                            ("Unknown", "/Mods/Unknown"))] == [None] * 4


def test_effects_saved_before_the_cards_are_got_again(data_dir, monkeypatch):
    core._write_json(core.EFFECTS_FILE, {"ts": time.time(), "items": {"/Mods/Hit": ["Hit", ["+1%"]]}})
    monkeypatch.setattr(core, "_de_index", lambda: "")
    monkeypatch.setattr(core, "_de_export", lambda kind, index: CARD_EXPORTS)
    assert core.item_effect(market_mod("Hit", "/Mods/Hit", 5)) == ["+1%"] and core.mod_card(market_mod("Hit", "/Mods/Hit", 5)) is None
    assert core.load_item_effects() and core.mod_card(market_mod("Hit", "/Mods/Hit", 5))["body"] == ["+60% Damage"]


def test_what_is_on_a_rivens_card(data_dir):
    stat = lambda number, name: {"text": f"{number} {name}", "stat": name, "grade": "A"}
    card = core.riven_card({"name": "Torid Visi-critatis", "pos": [stat("+164.3%", "Crit Chance"), stat("+90%", "Damage")],
                            "neg": [stat("-40%", "Slide Crit Chance")], "mr": 14, "rolls": 24, "polarity": "Naramon"})
    assert card["body"] == ["+164.3% Critical Chance", "+90% Damage", "-40% Critical Chance for Slide Attack"]
    assert (card["tier"], card["left"], card["rolls"], card["drain"], card["art"]) == ("Riven", "MR 14", 24, "18", "")


def test_a_rivens_card_has_the_games_artwork(data_dir):
    art = {"Serration": "/S.jpg", "Gunslinger": "/G.jpg", "Hornet Strike": "/H.jpg"}
    core._write_json(core.EFFECTS_FILE, {"ts": time.time(), "items": {f"/{n}": [n, ["+1%"]] for n in art},
                                         "cards": {core.RIVEN_ART: "/mark.png", **{f"/{n}": ["", "", 0, 0, "", a] for n, a in art.items()}}})
    stat = lambda name: {"text": f"+1% {name}", "stat": name, "grade": "A"}
    riven = {"weapon": "Furis", "type": "Pistol", "name": "Furis Croni-armamag", "pos": [stat("Magazine"), stat("Fire Rate")], "neg": []}
    card = core.riven_card(riven)
    assert (card["art"], card["scene"]) == ("/G.jpg", True)                         # by the first stat in its name, not in the list
    assert core.riven_card({**riven, "pos": [stat("Zoom")]})["art"] == "/H.jpg"      # that mod isn't known: the damage mod's
    assert core.riven_card({**riven, "type": "Rifle", "pos": []})["art"] == "/S.jpg"
    small = core.riven_card(riven, scene=False)
    assert (small["art"], small["scene"]) == ("/mark.png", False)
    plan = cards.layout(card, letters)
    assert plan["scene"] == "/G.jpg" and cards.art_size(plan) > cards.art_size(cards.layout(small, letters))


def test_a_rivens_artwork_has_blocks_moved():
    size = 100
    art = b"".join(bytes((x, y, 90, 255)) for y in range(size) for x in range(size))
    broken = cards._broken(art, size, "/G.jpg")
    assert len(broken) == len(art) and broken != art and set(broken[3::4]) == {255}
    assert broken == cards._broken(art, size, "/G.jpg") != cards._broken(art, size, "/H.jpg")


def test_a_cards_artwork_is_downloaded_once(data_dir, monkeypatch):
    asked, sizes = [], []
    monkeypatch.setattr(core, "http_bytes", lambda url, **k: asked.append(url) or (b"\xff\xd8\xffjpg" if "Hit" in url else b"<html>"))
    monkeypatch.setattr(core, "picture_pixels", lambda path, size=None: sizes.append(size) or (size, size, b"rgba"))
    assert core.card_art("/Lotus/Hit.jpg!00_abc", 298) == b"rgba" == core.card_art("/Lotus/Hit.jpg!00_abc", 142)
    assert asked == ["https://content.warframe.com/PublicExport/Lotus/Hit.jpg!00_abc"] and sizes == [298, 142]
    assert core.card_art("/Lotus/Gone.jpg!00_abc", 298) is None and core.card_art("", 298) is None and len(asked) == 2


def card_words(plan):
    """Every text on a card with the pixels it takes: (left, top, right, bottom, text)."""
    for x, y, anchor, size, bold, _color, text in plan["words"]:
        w = letters(text, size, bold)
        left = x - w / 2 if anchor == "center" else x - w if anchor == "e" else x
        yield left, y - size * 0.6, left + w, y + size * 0.6, text


def letters(text, size, bold):
    """Wider than Windows' own letters are, on average."""
    return sum(0.3 if c in " .,'il-" else 0.95 if c in "mwMW%" else 0.62 for c in text) * size * (1.06 if bold else 1)


LONG_STATS = ["+189.9% Magazine Reloaded/s when Holstered", "+123.4% Critical Chance for Slide Attack", "+112.3% Heavy Attack Wind Up Speed",
              "-122.2% Chance to Gain Combo Count"]


@pytest.mark.parametrize("scale", [cards.SCALE, 0.9])
@pytest.mark.parametrize("name, body, rolls", [
    ("Torid Visi-critatis", ["+164.3% Critical Chance", "+124.9% Critical Damage"], 0), ("Deth Machine Rifle Prime Magna-tempinent", LONG_STATS, 99999),
    ("Balefire Charger Prime Hexa-saticron", LONG_STATS[:3], 7), ("Prisma Dual Cleavers Vexi-insitox", LONG_STATS[::-1], 1234)])
@pytest.mark.parametrize("grades", [False, True])
def test_everything_on_a_riven_fits_inside(name, body, rolls, scale, grades):
    # d, Dec 23: "make sure to test rivens and make sure all the text fits inside nicely"
    plan = cards.layout({"tier": "Riven", "name": name, "body": body, "left": "MR 16", "rolls": rolls, "polarity": "Naramon", "drain": "18",
                         "rank": 8, "top": 8, "art": "", "grades": ["B-"] * len(body) if grades else None}, letters, scale)
    wide, high = plan["size"]
    over, words = cards.OVER["Riven"], sorted(card_words(plan), key=lambda w: w[1])
    inside = lambda units, k: (units + over[k]) * scale
    for left, top, right, bottom, text in words:
        assert inside(14, 0) <= left and right <= inside(cards.WIDE - 14, 0) and top >= inside(4, 1) and bottom <= inside(plan["high"] - 36, 1), text
    middle = [w for w in words if w[4] not in ("18", "MR 16", f"{rolls:,}")]
    assert all(a[3] <= b[1] + 3 for a, b in zip(middle, middle[1:]))               # no line over another
    assert " ".join(w[4] for w in middle).replace("- ", "-") == " ".join([name, *body])                          # and none left out
    assert inside(plan["art"], 1) < middle[0][1] + 3 and plan["art"] >= cards.ART_LEAST
    bar = [w for w in words if w[4] in ("MR 16", f"{rolls:,}")]
    assert max(w[3] for w in middle) < min(w[1] for w in bar)
    if rolls:
        assert next(w for w in bar if w[4] == "MR 16")[2] + 25 * scale < next(w for w in bar if w[4] != "MR 16")[0]
    assert len(plan["grades"]) == len(body) * grades
    for (x, y, w, h, _grade), after in zip(plan["grades"], [*plan["grades"][1:], None]):  # (each in front of its stat, clear of the next)
        beside = [q for q in middle if q[1] < y + h and q[3] > y and q[4] not in name]
        assert inside(14, 0) <= x and beside and all(x + w < q[0] for q in beside) and (not after or y + h < after[1])
    left, symbol = plan["drain"]
    drain = next(w for w in words if w[4] == "18")
    assert inside(left + 6, 0) < drain[0] and drain[2] <= inside(symbol, 0)


def test_a_mods_longest_text_fits_too():
    text = ("Every 15s spits out a maggot that latches onto the nearest enemy, drawing fire from those within 40m. On death, the maggot bursts, "
            "dealing 100% of accumulated damage Viral Damage (+40% damage if the enemy dies while latched) to those within 10m.")
    card = {"tier": "Rare", "name": "Primed Shotgun Ammo Mutation", "body": [text], "for": "THROWN MELEE WEAPON", "polarity": "Unairu", "drain": "+7",
            "rank": 3, "top": 3, "art": "", "set": [6, "40% of Energy spent on Abilities is converted to Shields."]}
    plan = cards.layout(card, letters)
    words = list(card_words(plan))
    assert all(cards.SCALE * 14 <= w[0] and w[2] <= cards.SCALE * (cards.WIDE - 5 + 3) and w[3] <= plan["size"][1] - 40 for w in words)
    assert plan["high"] > cards.LEAST and plan["set"][1] == 6                             # it got higher for them
    assert plan["drain"][0] < 205 and next(w for w in words if w[4] == "+7")[0] > cards.SCALE * (plan["drain"][0] + 6)
    short = cards.layout({**card, "body": ["+60% Damage"], "set": None}, letters)
    assert short["high"] == cards.LEAST and short["art"] >= cards.ART_LEAST + 60 and plan["art"] < cards.ART_LEAST + 1


@pytest.mark.parametrize("tier", list(cards.TIERS))
def test_drawing_each_kind_of_card(tier):
    more = {"left": "MR 8", "rolls": 3} if tier == "Riven" else {"for": "RIFLE", "set": [4, "+5% Damage"]}
    plan = cards.layout({"tier": tier, "name": "Hit", "body": ["+60% Damage"], "polarity": "Madurai", "drain": "9", "rank": 5, "top": 10, **more},
                        letters, 0.6)
    n = cards.art_size(plan)
    w, h, pixels = cards.paint(plan, bytes([200, 40, 40, 255]) * n * n, "#123456")
    at = lambda x, y: tuple(pixels[(y * w + x) * 4:][:4])
    assert (w, h) == plan["size"] and len(pixels) == w * h * 4 and at(0, h - 1) == (0x12, 0x34, 0x56, 255)
    red = at(w // 2, h // 3 if tier == "Riven" else h // 8)                               # its artwork
    assert red[0] > 100 > red[1]
    assert cards.paint(plan)[:2] == (w, h)                                                # without any artwork


# ---------- prices in 3 and 6 months ----------

def _long(slug, price, vaulted, day, dates=None):
    return core.long_term(slug, price, vaulted, dates or core.load_prime_dates(), core._day_of(day) * core.DAY + 3600)


def test_long_term_follows_a_primes_life(data_dir, monkeypatch):
    monkeypatch.setattr(core, "_resurgence", {"refs": [], "until": core._day_of("2027-01-07") * core.DAY + 60000})
    lavos = _long("lavos_prime_set", 100, True, "2026-12-24")                      # vaulted 15 days ago
    cell = core.LONG_TERM[True, "vaulted", 90][1]
    assert lavos["ahead"][90] == {"price": round(100 * cell[2]), "low": round(100 * cell[1]), "high": round(100 * cell[3]), "when": "late March"}
    assert lavos["why"] == "vaulted Dec 9" and lavos["ahead"][180]["price"] > lavos["ahead"][90]["price"]
    assert core.long_lines(lavos)[0].startswith("About 133p by late March (")
    kullervo = _long("kullervo_prime_set", 100, False, "2026-12-24")
    assert kullervo["ahead"][180]["price"] < kullervo["ahead"][90]["price"] < 100 and kullervo["why"] == "released Dec 9"
    yareli = _long("yareli_prime_set", 100, False, "2026-12-24")                   # its turn to be vaulted: only 6 months can be told
    assert yareli["ahead"][90] is None and yareli["ahead"][180]["price"] > 100 and "May 21 2025" in yareli["why"]
    assert core.long_lines(yareli)[0] == "In 3 months: can't tell"
    varzia = _long("sevagoth_prime_set", 100, core.RESURGENCE, "2026-12-24")
    assert varzia["why"] == "Varzia stops selling it Jan 7" and varzia["ahead"][90]["price"] > 100
    assert _long("protea_prime_set", 100, True, "2026-12-24")["why"] == "Varzia stopped selling it Oct 29"


def test_long_term_says_when_it_cant_tell(data_dir, monkeypatch):
    monkeypatch.setattr(core, "_resurgence", {"refs": [], "until": core._day_of("2027-02-04") * core.DAY + 60000})
    for slug, vaulted in (("garuda_prime_set", True), ("saryn_prime_set", True), ("caliban_prime_set", False), ("braton_prime_set", False),
                          ("lavos_prime_set", None), ("ivara_prime_set", False), ("sevagoth_prime_set", core.RESURGENCE)):  # (more than 3 weeks to go)
        g = _long(slug, 100, vaulted, "2026-12-24")
        assert not any(g["ahead"].values()) and core.long_lines(g) == ["In 3 and 6 months: can't tell"], slug
        assert core.long_cell(g, 100) == ("can't tell", float("-inf"))
    assert "Too cheap" in _long("lavos_prime_blueprint", 3, True, "2026-12-24")["more"]
    assert _long("lavos_prime_systems_blueprint", 10, True, "2026-12-24")["ahead"][180] is None        # a part: only 3 months were sure enough
    assert _long("serration", 100, None, "2026-12-24") is None and _long("lavos_prime_set", None, True, "2026-12-24") is None
    assert core.long_cell(None, None) == ("", float("-inf"))
    assert core.long_cell(_long("lavos_prime_set", 100, True, "2026-12-24"), 100) == ("145p (+45%)", 45)


def test_long_term_table_is_in_order():
    for (_set, stage, ahead), cells in core.LONG_TERM.items():
        assert ahead in core.LONG_AHEAD and [c[0] for c in cells] == sorted(c[0] for c in cells)
        for _until, low, middle, high in cells:
            assert low is None or low < middle < high and (middle < 1) == (stage == "new")
    names = [k for _r, _v, names in core.PRIME_WAVES for k in names.split()]
    assert len(names) == len(set(names)) and set(core.VARZIA_LEFT) <= set(names)


def test_primes_vaulted_or_out_later_are_noticed(data_dir, monkeypatch):
    at = lambda d: core._day_of(d) * core.DAY + 3600
    monkeypatch.setattr(core, "_resurgence", {"refs": [], "until": None})
    core.track_primes({"yareli_prime_set": False, "caliban_prime_set": False, "yareli_prime_barrel": False}, {}, at("2027-02-20"))
    new = {"nova2_prime_set": {"released": at("2027-02-25")}}
    core.track_primes({"yareli_prime_set": True, "caliban_prime_set": False, "nova2_prime_set": False}, new, at("2027-02-25"))
    dates = core.load_prime_dates()
    assert dates["vaulted"]["yareli"] == core._day_of("2027-02-25") and "caliban" not in dates["vaulted"]
    assert dates["released"]["nova2"] == core._day_of("2027-02-25")
    assert dates["vaulted"]["lavos"] == core._day_of("2026-12-09")                     # what's in the list stays
    # Varzia sells it for the first time, then no longer
    core._resurgence["until"] = at("2027-07-20")
    core.track_primes({"yareli_prime_set": core.RESURGENCE}, {}, at("2027-07-01"))
    core._resurgence["until"] = None                                                   # (her list couldn't be read for a day)
    assert "yareli" not in core.track_primes({"yareli_prime_set": True}, {}, at("2027-07-02"))["left"]
    dates = core.track_primes({"yareli_prime_set": True}, {}, at("2027-07-25"))
    assert dates["left"]["yareli"] == core._day_of("2027-07-20")
    assert core.prime_stage("yareli", True, dates, core._day_of("2027-07-25")) == ("varzia", 5)


def test_a_prime_vaulted_while_reliquary_was_closed_has_no_date(data_dir):
    at = lambda d: core._day_of(d) * core.DAY
    core.track_primes({"yareli_prime_set": False}, {}, at("2027-02-01"))
    dates = core.track_primes({"yareli_prime_set": True}, {}, at("2027-03-01"))
    assert "yareli" not in dates["vaulted"] and core.prime_stage("yareli", True, dates, core._day_of("2027-03-01")) is None


def test_what_is_in_a_relic_goes_by_rarity_and_then_price(data_dir):
    # d's Meso G1: a common part was over the uncommon ones, because it was dearer
    chances = {"Venka Prime Blades": 25.33, "Silva & Aegis Prime Blade": 11, "Ballistica Prime String": 11, "Braton Prime Barrel": 25.33,
               "Galatine Prime Blueprint": 2, "Forma Blueprint": 25.33}
    prices = {"Venka Prime Blades": 40, "Silva & Aegis Prime Blade": 6, "Ballistica Prime String": 8, "Braton Prime Barrel": 2, "Galatine Prime Blueprint": 5}
    cat = [{"slug": core.norm(n).replace(" ", "_"), "tags": ["prime", "blueprint"], "i18n": {"en": {"name": n}}} for n in prices]
    cache = {it["slug"]: {"steady": prices[it["i18n"]["en"]["name"]], "ts_steady": time.time()} for it in cat}
    row = core.relic_report({"Meso G1": 2}, {"Meso G1": {"Intact": chances}}, cat, "pc", "steady", 20, cache=cache)[0]
    assert [p["name"] for p in row["parts"]] == ["Galatine Prime Blueprint", "Ballistica Prime String", "Silva & Aegis Prime Blade", "Venka Prime Blades",
                                                 "Braton Prime Barrel", "Forma Blueprint"]
    assert (row["best"], row["price"], row["rarity"], row["qualifies"]) == ("Venka Prime Blades", 40, "Common", True)


def test_whats_projected_to_go_up_is_to_hold_not_to_sell():
    # d, Dec 24: "if xaku is projected to go up, it's probably not the best time to sell and I should hold"
    sig = {"kind": "high", "good": True, "top": True, "over": 4.0, "usual": 25.0, "pct": 16, "why": "highest in 2 months"}
    ahead = lambda three, six: {"ahead": {90: three and {"price": three, "when": "late March"}, 180: six and {"price": six, "when": "late June"}}}
    got = core.hold_signal(sig, ahead(None, 33))
    assert (got["kind"], got["good"], got["why"], got["was"]) == ("hold", False, "hold, about 33p by late June", "highest in 2 months")
    assert core.sell_text(got) == "" and core.sell_text(got, always=True) == "hold, about 33p by late June"
    assert core.hold_signal(sig, ahead(35, 31))["why"] == "hold, about 35p by late March"                       # the best of the two
    for guess in (None, ahead(None, None), ahead(20, 15), ahead(None, 29)):                                     # can't tell, or going down
        assert core.hold_signal(sig, guess) is sig
    low = core.hold_signal({**sig, "kind": "low", "good": False, "over": -8.0}, ahead(None, 33))
    assert low["kind"] == "hold" and low["was"] == ""
    new = {**sig, "kind": "new", "usual": None}
    # a part that can't be told goes by its set; one that's getting cheaper itself doesn't
    assert core.hold_signal(sig, ahead(None, None), True)["why"] == "hold, its set is projected to go up" and core.hold_signal(sig, ahead(20, 15), True) is sig
    assert core.hold_signal(sig, ahead(None, 33), True)["why"] == "hold, about 33p by late June"
    assert core.hold_signal(new, ahead(None, 99), True) is new and core.hold_signal(None, ahead(None, 33)) is None


# ---------- Insights: the market, set flips, Varzia ----------

JAN_7 = core._day_of("2027-01-07") * core.DAY + 19 * 3600
DEC_24 = core._day_of("2026-12-24") * core.DAY + 3600


def test_what_varzia_sells_next(monkeypatch):
    assert core._pack_frames("/Lotus/Types/StoreItems/Packages/MegaPrimeVault/MPVNidusSarynPrimeDualPack") == ["nidus", "saryn"]
    assert core._pack_frames("M P V Atlas Vauban Prime Dual Pack") == ["atlas", "vauban"] and core._pack_frames("LastChanceItemC") == []
    monkeypatch.setattr(core, "_resurgence", {"refs": [], "until": JAN_7, "later": [[JAN_7 + 28 * core.DAY, []]]})
    soon = core.varzia_next(DEC_24)                                                  # the New Year round has no names in her list: core.VARZIA_PLAN
    assert soon["from"] == JAN_7 and core.short_day(soon["until"]) == "Feb 4" and soon["frames"][:2] == ["limbo", "trinity"]
    assert {"zephyr", "kronen", "gauss", "akarius"} <= soon["primes"] and "sevagoth" not in soon["primes"]
    assert core.varzia_soon("kronen_prime_blade", True, DEC_24) == soon
    for slug, vaulted in (("kronen_prime_blade", False), ("kronen_prime_blade", core.RESURGENCE), ("lavos_prime_set", True), ("serration", True)):
        assert core.varzia_soon(slug, vaulted, DEC_24) is None                       # farmable, sold already, not hers next, not a prime
    # a round she names herself, once the plan is over
    march = JAN_7 + 56 * core.DAY
    monkeypatch.setattr(core, "_resurgence", {"refs": [], "until": JAN_7 + 28 * core.DAY, "later": [[march, ["saryn"]]]})
    soon = core.varzia_next(JAN_7 + 5 * core.DAY)
    assert (soon["from"], soon["until"], soon["primes"]) == (JAN_7 + 28 * core.DAY, march, {"saryn", "nikana", "spira"})
    monkeypatch.setattr(core, "_resurgence", {"refs": [], "until": None})
    assert core.varzia_next(JAN_7 + 60 * core.DAY) is None and core.frames_text(["limbo", "silva_and_aegis", "ash"]) == "Limbo, Silva & Aegis and Ash"


def test_varzias_list_of_later_rounds_is_saved(web, data_dir, monkeypatch):
    web.varzia = ["/Lotus/Types/Game/Projections/T4VoidProjectionE"]
    real, day = web.http_json, lambda n: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(web.varzia_until + n * 86400))

    def reply(url, *a, **k):
        got = real(url, *a, **k)
        if "vaultTrader" in url:
            got["schedule"] = [{"expiry": day(56), "uniqueName": "/L/MPVNidusSarynPrimeDualPack"}, {"expiry": day(0), "item": "M P V Mag Nova Prime Dual Pack"},
                               {"expiry": day(28), "item": "LastChanceItemC"}, {"item": "no date"}]
        return got
    monkeypatch.setattr(core, "http_json", reply)
    assert [names for _end, names in core.load_resurgence()["later"]] == [[], ["nidus", "saryn"]]


def test_what_varzia_sells_next_is_good_to_sell_now(monkeypatch):
    monkeypatch.setattr(core, "_resurgence", {"refs": [], "until": JAN_7})
    soon = core.varzia_soon("vauban_prime_set", True, DEC_24)
    sig = {"kind": "low", "good": False, "top": False, "over": -10.0, "usual": 110.0, "pct": -9, "why": "low"}
    got = core.soon_signal(sig, soon, True)
    assert got["good"] and got["kind"] == "soon" and got["over"] == 17.0 and got["why"] == "Varzia sells it from Jan 7"
    assert core.soon_signal(sig, None, True) is sig and core.soon_signal(None, soon, True) is None
    text, tip, kind = core.outlook({"steady": 36}, True, soon)
    assert (text, kind) == ("↓ Varzia from Jan 7", "soon") and "27% cheaper" in tip
    later = _long("vauban_prime_set", 100, True, "2026-12-24")
    assert later["ahead"] == {90: None, 180: None} and later["why"] == "Varzia sells it from Jan 7" and "17% cheaper" in later["more"]


def _market_items(kinds):
    return [mk_item(f"thing{i}{end}", f"Thing{i}", tags) for end, tags in kinds.items() for i in range(core.MARKET_FEW)]


def test_how_the_market_is_doing(data_dir):
    last = core._day_of("2026-12-23")
    cat = _market_items({"_prime_set": ["prime", "set"], "_prime_barrel": ["prime", "component"], "_mod": ["mod"]})
    cat += [mk_item(f"{w}_prime_set", w, ["prime", "set"]) for w in core.MARKET_NEWS[0][3].split()[:20]]
    news = core._day_of("2026-12-09")
    days = {}
    for it in cat:
        s = it["slug"]
        if s.endswith("_prime_set"):
            fell = not s.startswith("thing")
            days[s] = {last - d: (80 if fell and last - d >= news else 100, 100, 9) for d in range(500)}
            for back in range(1, 6):                                                 # 10% dearer a month later, every year
                then = last - round(365.25 * back)
                days[s].update({then - 3 + d: (110 if d > 10 else 100, 100, 9) for d in range(34)})
        elif s.endswith("_barrel"):
            days[s] = {last - d: (90 if d < 10 else 100, 100, 9) for d in range(100)}
        else:
            days[s] = {last - d: (1 if d < 10 else 2, 1, 9) for d in range(100)}     # under 3p: doesn't count
    core.record_price_history("pc", days)
    got = core.market(cat, (last + 1) * core.DAY)
    assert got["day"] == last and got["kinds"]["Prime parts"]["change"] == {7: 0.0, 30: -10.0, 90: -10.0}
    assert got["kinds"]["Prime sets"]["change"][30] == -10.0                         # half fell by 20%, half stayed
    assert got["kinds"]["Mods"]["change"][30] is None and len(got["kinds"]["Mods"]["line"]) == 1 and got["kinds"]["Arcanes"]["change"][30] is None
    line = got["kinds"]["Prime parts"]["line"]
    assert line[-1] == (last * core.DAY, 100.0) and round(line[0][1]) == 111 and line[0][0] < line[-1][0]
    assert got["news"][0][1:] == (news, -20.0, 0.0) and [pct for _y, pct in got["season"]] == [10.0] * 5
    lead, why = core.market_says(got)
    assert lead == "Prices are down. The typical prime set costs 10% less than a month ago, the typical part 10% less."
    assert why[0].endswith("(since Dec 9). Those sets are down 20% since then, the rest about the same.")
    assert why[1] == "In each of the last 5 years, the typical prime set cost more a month after this date, by about 10%."
    assert core.market(cat, (last + 40) * core.DAY) is None                          # too old to say anything about now


def test_no_market_without_prices(data_dir):
    assert core.market(CATALOGUE) is None
    few = {"kinds": {k: {"change": {7: None, 30: None, 90: None}, "line": []} for k in core.MARKET_KINDS}, "news": [], "season": []}
    assert core.market_says(few) == ("Not enough saved prices yet to tell how the market is doing.", [])


def test_sets_that_go_for_more_than_their_parts(data_dir):
    core._write_json(core.DE_ITEMS_FILE, {"qty": INV_INFO["qty"]})
    price = lambda p, n: {"steady": p, "n_steady": n, "ts_steady": time.time()}
    cache = {"kronen_prime_set": price(100, 50), "kronen_prime_blade": price(20, 30), "kronen_prime_handle": price(10, 30)}
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    (flip,) = core.set_flips(INV_CATALOGUE, cache, items)
    assert (flip["slug"], flip["cost"], flip["gain"], flip["pct"]) == ("kronen_prime_set", 60, 40, 67)              # it takes 2 of each
    assert (flip["have"], flip["kinds"]) == (2, 2) and core.set_flips(INV_CATALOGUE, cache)[0]["have"] == 0
    for slug, other in (("kronen_prime_set", price(100, 5)), ("kronen_prime_blade", price(20, 2)), ("kronen_prime_blade", {}), ("kronen_prime_set", price(64, 50))):
        assert core.set_flips(INV_CATALOGUE, {**cache, slug: other}) == []           # hardly sells, no price, or not worth it


def test_varzias_relics_by_plat_per_aya(web, data_dir):
    web.varzia = ["/Lotus/Types/Game/Projections/T4VoidProjectionE"]                 # Axi A1
    cat = core.fetch_catalogue("pc")
    cache = {s: {"steady": p, "n_steady": 9, "ts_steady": time.time()} for s, p in (("akstiletto_prime_barrel", 40), ("ash_prime_systems_blueprint", 100))}
    rows = core.varzia_stock(core.relic_contents(DROP_TABLES["relics"]), cat, "pc", cache, {"Axi A1": 3})
    assert [r["relic"] for r in rows] == ["Axi A1"] and rows[0]["qty"] == 3 and rows[0]["ev_intact"] == pytest.approx(6.4, abs=0.1)


def test_projected_prices_are_saved_and_checked_later(data_dir, monkeypatch):
    # d, Dec 24, on saving each projection so the app can later show how close it was: "yes"
    cat, day0 = [{"slug": s} for s in ("lavos_prime_set", "vauban_prime_set")], core._day_of("2026-12-24")
    monkeypatch.setattr(core, "inv_vaulted", lambda *a: {"lavos_prime_set": True, "vauban_prime_set": True})
    at = lambda day: (day0 + day) * core.DAY + 3600
    price = lambda p, day: {s["slug"]: {"steady": p, "ts_steady": at(day)} for s in cat}
    assert core.load_projections() == [] and "Press Check prices" in core.projections_say([])
    assert core.save_projections(cat, {}, price(100, -9), at(0)) == 0                 # old prices say nothing about today
    assert core.save_projections(cat, {}, price(100, 0), at(0)) == 2                  # Lavos in 3 and 6 months; Vauban can't be told
    rows = core.load_projections()
    assert [(r["slug"], r["days"], r["price"], r["real"]) for r in rows] == [("lavos_prime_set", 90, 100, None), ("lavos_prime_set", 180, 100, None)]
    assert core.projections_say(rows) == "No results yet. The first ones come due on Mar 24." and core.projection_went(rows[0]) is None
    assert core.save_projections(cat, {}, price(100, 5), at(5)) == 0                  # the same again: once a month is enough
    assert core.save_projections(cat, {}, price(105, 30), at(30)) == 2
    # the day comes: without a price nothing is said, with one it's looked up
    assert core.save_projections(cat, {}, {}, at(92)) == 0
    guess = rows[0]["guess"]
    core.record_price_history("pc", {"lavos_prime_set": {day0 + 88: (50, 50, 9), day0 + 91: (guess * 1.1, 50, 9), day0 + 99: (1, 1, 1)}})
    assert core.save_projections(cat, {}, {}, at(91)) == 0                            # (that day's prices may not be in yet)
    assert core.save_projections(cat, {}, {}, at(92)) == 1
    first = core.load_projections()[0]
    assert first["real"] == pytest.approx(guess * 1.1) and core.projection_went(first) == (10, True, first["low"] <= round(guess * 1.1) <= first["high"])
    assert core.projections_say(core.load_projections()).startswith("1 projected price came due, usually about 10% off. 1 went the way it said")
    assert core.projection_went({**first, "real": 80.0})[1:] == (False, False)        # it went down instead


def test_projected_prices_arent_lost_when_the_file_cant_be_read(data_dir, monkeypatch):
    with open(core.PROJECTIONS_FILE, "w", encoding="utf-8") as f:
        f.write("{ half a file")
    monkeypatch.setattr(core, "inv_vaulted", lambda *a: {"lavos_prime_set": True})
    assert core.load_projections() is None
    assert core.save_projections([], {}, {"lavos_prime_set": {"steady": 100, "ts_steady": DEC_24}}, DEC_24) == 0
    assert open(core.PROJECTIONS_FILE, encoding="utf-8").read() == "{ half a file"


# ---------------------------------------------------------------- d, Dec 24: "expand on the ideas i've given and see where you can add"

def test_what_sells_for_more_once_its_maxed(data_dir):
    cat = [_cat("serration", "Serration", "/Mods/Serration", ["mod", "uncommon"], maxRank=10), _cat("hush", "Hush", "/Mods/Hush", ["mod", "common"], maxRank=3),
           _cat("arcane_energize", "Arcane Energize", "/Arc/Energize", ["arcane_enhancement", "legendary"], maxRank=5),
           _cat("arcane_agility", "Arcane Agility", "/Arc/Agility", ["arcane_enhancement", "rare"], maxRank=5),
           _cat("kronen_prime_blade", "Kronen Prime Blade", "/R/KronenPrimeBlade", ["component", "prime"])]
    price = lambda low, top, sold=40: {"steady": low, "n_steady": 9, "max": {"steady": top, "n_steady": sold}, "max_rank": 5}
    cache = {"serration": price(5, 60), "hush": price(2, 11), "arcane_energize": price(10, 250), "arcane_agility": price(4, 40), "kronen_prime_blade": {"steady": 9}}
    assert [core.rank_endo(cat[0], n) for n in (0, 8, 10)] == [20460, 15360, 0]
    assert core.rank_endo(cat[2]) is None and core.rank_endo(cat[4]) is None
    items = {"serration": {"slug": "serration", "tab": "Mods", "have": 7, "ranks": {0: 4, 3: 2, 10: 1}, "equipped": 0, "max_rank": 10},
             "arcane_agility": {"slug": "arcane_agility", "tab": "Arcanes", "have": 5, "ranks": {0: 3, 1: 1, 5: 1}, "equipped": 0, "max_rank": 5}}
    mods, arcanes = core.rank_ups(cat, cache, items)
    assert [(r["slug"], r["gain"], r["endo"], r["per"]) for r in mods] == [("serration", 55, 20460, 26.9)]              # Hush: 9p more isn't worth it
    assert set(mods[0]["ranks"]) <= {0, 3} and sum(mods[0]["ranks"].values()) >= 5
    assert [(r["slug"], r["copies"], r["gain"], r["have"]) for r in arcanes] == [("arcane_energize", 21, 40, 0), ("arcane_agility", 21, -44, 6)]
    assert core.rank_ups(cat, {"serration": price(5, 60, 3)}) == ([], [])                                                # hardly anyone buys it


@pytest.mark.parametrize("said, kind, want", [
    ("cd 100.1 ms 140 fr 87.7 -zoom 68", "Pistol", [("Crit Damage", 100.1), ("Multishot", 140), ("Fire Rate", 87.7), ("Zoom", -68)]),
    ("+100.1% Critical Damage\n+140% Multishot\n\u221268% Zoom", "Rifle", [("Crit Damage", 100.1), ("Multishot", 140), ("Zoom", -68)]),
    ("ms140 cc 98,5 -imp152", "Rifle", [("Multishot", 140), ("Crit Chance", 98.5), ("Impact", -152)]),
    ("Damage to Grineer x1.42, range 2.1, x0.6 corpus", "Melee", [("Grineer", 1.42), ("Range", 2.1)]),
    ("x1.42 Damage to Grineer x0.6 corpus 50 fr", "Melee", [("Grineer", 1.42), ("Corpus", -0.6), ("Attack Speed", 50)]),
    ("42 grineer 90 cd", "Shotgun", [("Grineer", 1.42), ("Crit Damage", 90)]),
    ("100 cd -80 recoil", "Rifle", [("Crit Damage", 100), ("Recoil", 80)]),                                            # less recoil is a good one
    ("100 cd +80 recoil", "Rifle", [("Crit Damage", 100), ("Recoil", -80)]),
    ("cd 100 -rec 80", "Rifle", [("Crit Damage", 100), ("Recoil", -80)]),
    ("hello there", "Rifle", []), ("", "Rifle", []), ("140", "Rifle", []), ("cd", "Rifle", [])])
def test_stats_someone_typed(said, kind, want):
    assert core.riven_said(said, kind) == want


def test_a_riven_someone_shows_you(data_dir):
    """Its numbers, back into the same riven: grades, name and all."""
    core._write_json(core.DE_ITEMS_FILE, RIVEN_INFO)
    mine = next(r for r in core.inventory_rivens(RIVEN_DAT, RIVEN_INFO) if r["weapon"] == "Sobek")
    core._write_json(core.RIVEN_LOWS_FILE, {"platform": "pc", "weapons": {"Sobek": {"low": 40, "ts": 1}}})
    for rank in (8, 0):
        shows = lambda stats: [(x["stat"], core.riven_number(x, rank)) for x in stats]
        got = core.check_riven("Sobek", "Shotgun", shows(mine["pos"]), shows(mine["neg"]), rank, 51)
        assert (got["weapon"], got["rolls"], got["rank"], got["theirs"], got["price"], got["low"]["low"]) == ("Sobek", 51, rank, True, None, 40)
        if rank:
            assert all(low <= x["how"] <= high for x in got["pos"] + got["neg"] for g, low, high in core.riven_zones() if g == x["grade"])      # where it is on its scale
            assert got["name"] == mine["name"] and [x["grade"] for x in got["pos"] + got["neg"]] == [x["grade"] for x in mine["pos"] + mine["neg"]]
    top = [(x["stat"], core.riven_number(x, 8)) for x in mine["pos"]]
    bad = lambda *a: pytest.raises(ValueError, core.check_riven, "Sobek", "Shotgun", *a).value.args[0]
    assert "2 or 3 positives" in bad(top[:1], []) and "twice" in bad(top[:2] + top[:1], [])
    neg = [(x["stat"], core.riven_number(x, 8)) for x in mine["neg"]]
    assert bad(top, neg, 5) == "Those numbers fit a rank 8 riven, not rank 5. Set Rank to 8."
    wrong = bad([(top[0][0], 900)] + top[1:], neg)
    assert wrong.startswith(f"{top[0][0]} can't be 900 here. With 3 positives and a negative it's ") and "at rank 8" in wrong


def test_past_sales_of_the_same_roll(data_dir):
    # d, Dec 26: "Show past sales but only for similar rolls. A harmless neg can equate to any other harmless but the positives should match. If the neg
    # isn't harmless it shouldn't match"
    past = lambda pos, neg=(), mine=(), kind="Shotgun": core.riven_past("Hek", kind, pos, neg, {}, mine)
    row = {"weapon": "Hek", "low": {"low": 40}}
    assert past(["Multishot", "Viral"]) == [] and core.riven_says({"weapon": "Hek", "low": None}, []) == []            # no file yet: nothing to say
    sale = lambda day, plat, pos, neg=(): [day, plat, 5, list(pos), list(neg)]                                        # 0 CD, 1 MS, 2 FR, 3 Zoom, 4 Viral, 5 Impact, 6 Recoil
    with open(core.RIVEN_SALES_FILE, "wb") as f:
        f.write(_sales_file(20809, {"hek": [sale(20800, 900, (0, 1, 4), (3,)), sale(20805, 400, (0, 1, 2)), sale(20801, 700, (4, 0, 1)), sale(20802, 650, (1, 0, 4), (5,)),
                                            sale(20803, 90, (0, 1, 4), (6,)), sale(20807, 50, (2, 3)), sale(20808, 300, (1, 4))]},
                            ("Crit Damage", "Multishot", "Fire Rate", "Zoom", "Viral", "Impact", "Recoil")))
    prices, cdmsviral = lambda got: [x["price"] for x in got], ["Crit Damage", "Multishot", "Viral"]
    assert prices(past(cdmsviral, ["Zoom"])) == prices(past(cdmsviral, ["Slash"])) == [650, 900]                        # any harmless one is as good, the newest first
    assert prices(past(cdmsviral)) == [700]                                                                            # none only goes with none
    assert past(cdmsviral, ["Recoil"]) == past(cdmsviral, ["Fire Rate"]) == []                                         # not harmless: nothing is the same
    assert past(["Crit Damage", "Viral"]) == past(["Crit Damage", "Multishot", "Slash"]) == [] and prices(past(["Viral", "Multishot"])) == [300]
    assert prices(past(["Crit Damage", "Multishot", "Attack Speed"], kind="Melee")) == [400]                            # the file says Fire Rate for both
    # what you call harmless in a roll of your own is harmless too
    core.save_my_rolls("Hek", [{"pos": ["Multishot", "Viral"], "neg": ["Recoil"], "rank": "Good", "note": ""}])
    sheet = core.riven_rolls()
    assert "Recoil" in core.riven_harmless("Hek", "Shotgun", sheet) and prices(core.riven_past("Hek", "Shotgun", cdmsviral, ["Recoil"], sheet)) == [90, 650, 900]
    # your own sales, when their negative is known. One that was on warframe.market too counts once
    own = {"ts": 20804.5 * core.DAY, "weapon": "Hek", "pos": tuple(cdmsviral), "neg": ("Zoom",), "rolls": 7, "price": 500, "with": 0}
    assert [(x["price"], x["yours"]) for x in past(cdmsviral, ["Zoom"], [own])] == [(500, True), (650, False), (900, False)]
    assert prices(past(cdmsviral, ["Zoom"], [{**own, "neg": None}, {**own, "with": 1}, {**own, "weapon": "Lex"}])) == [650, 900]
    assert prices(past(cdmsviral, ["Zoom"], [{**own, "ts": 20801 * core.DAY, "rolls": 5, "price": 880}])) == [650, 880]
    # in words
    got = past(cdmsviral, ["Zoom"], [own])
    assert core.riven_past_text(got) == "likely sold for 500p to 900p" and core.riven_past_text(got[:1]) == "likely sold for 500p" and core.riven_past_text([]) == ""
    last = lambda asked, past=got: core.riven_says(row, past, asked)[-1]
    # d, Dec 26: "don't say "same roll" unless identical", so the ones with another harmless negative are "similar"
    assert [x["same"] for x in got] == [True, False, True]
    assert core.riven_says(row, got)[:2] == ["Unrolled Hek rivens go for about 40p.", "Same roll likely sold for 500p to 900p, a similar one for 650p."]
    assert core.riven_past_says(got, short=True) == "Likely sold for 500p to 900p, similar 650p" and core.riven_past_says([]) == ""
    assert core.riven_says(row, got[:1])[-1] == "Same roll likely sold for 500p." and core.riven_says(row, got[1:2])[-1] == "A similar one likely sold for 650p."
    assert core.riven_past_says([got[1]] * 2) == core.riven_past_says([got[1]] * 2, short=True) == "Similar ones likely sold for 650p"
    assert core.riven_says(row, [])[-1] == "No past sales of this roll or a similar one."
    assert last(35) == "35p is no more than an unrolled one goes for." and last(600) == "600p is less than 2 of those 3."
    assert last(200) == "200p is less than all of those." and last(1000) == "1,000p is more than all of those."
    assert last(900) == "900p is as much as the most expensive of those." and last(100, []) == "100p is 2.5\u00d7 an unrolled one."
    assert (last(200, got[:1]), last(500, got[:1]), last(501, got[:1])) == ("200p is less than that.", "500p is the same.", "501p is more than that.")


def test_negatives_you_call_harmless(data_dir):
    # d, Dec 26: "Can you add a way to add a neg to the harmless list (for that weapon only)"
    assert core.riven_rolls() == {} and core.load_my_negs() == {}
    core.save_my_neg("Hek", "Recoil", True)
    core.save_my_neg("hek", "Crit Damage", True)
    core.save_my_neg("Boar", "Recoil", True)
    assert core.load_my_negs() == {"hek": ["Crit Damage", "Recoil"], "Boar": ["Recoil"]} and core.RIVEN_MY_NEGS_FILE in core.backup_files()
    only = core.riven_rolls()
    assert core.my_negs("Hek", only) == {"Recoil", "Crit Damage"} and core.my_negs("Sobek", only) == frozenset() and not core.can_rate_rivens(only)
    assert "Recoil" in core.riven_harmless("Hek", "Shotgun", only) and "Recoil" not in core.riven_harmless("Sobek", "Shotgun", only)
    assert "Recoil" not in core.riven_harmless("Hek", "Shotgun", only, yours=False)
    # the rating: by the sheet, by your rolls and by builds, on that weapon only
    with_ = lambda sheet: {**sheet, "fine": core.load_my_negs()}
    rate = lambda weapon, sheet, pos, neg: core.rate_riven(weapon, "Shotgun", pos, neg, sheet)["rank"]
    mine = {"mine": {w: [{"pos": ["Multishot", "Viral"], "neg": ["Zoom"], "rank": "Good", "note": ""}] for w in ("Hek", "Sobek")}}
    assert [rate(w, with_(mine), ["Multishot", "Viral"], ["Recoil"]) for w in ("Hek", "Sobek")] == ["Good", "Decent"]
    builds = {"builds": {w: [{"name": "one", "general": True, "rolls": [{"pos": ["Multishot", "Viral"], "gain": 50.0}, {"pos": ["Crit Damage", "Viral"], "gain": 10.0}]}] for w in ("Hek", "Sobek")}}
    assert [rate(w, with_(builds), ["Multishot", "Viral"], ["Recoil"]) for w in ("Hek", "Sobek")] == ["Top", "Good"]
    assert [rate(w, with_(builds), ["Multishot", "Viral"], ["Crit Damage"]) for w in ("Hek", "Sobek")] == ["Top", "Good"]      # (even one the build uses)
    sheet = {"weapons": {w: [{"pos": ["MS", "CD", "VIR"], "neg": "Z", "note": ""}] for w in ("Hek", "Sobek")}}
    assert [rate(w, with_(sheet), ["Multishot", "Crit Damage", "Viral"], ["Recoil"]) for w in ("Hek", "Sobek")] == ["God", "Good"]
    assert [rate(w, with_(sheet), ["Multishot", "Viral", "Toxin"], ["Crit Damage"]) for w in ("Hek", "Sobek")] == ["Decent", "Trash?"]
    # and taken back
    core.save_my_neg("Hek", "Recoil", False)
    core.save_my_neg("Boar", "Recoil", False)
    assert core.load_my_negs() == {"Hek": ["Crit Damage"]}
    with open(core.RIVEN_MY_NEGS_FILE, "w") as f:
        f.write("{broken")
    pytest.raises(OSError, core.save_my_neg, "Hek", "Recoil", True)                                                  # never over a file it can't read
    assert not {"Heat", "Viral"} & set(core.riven_neg_names("Shotgun")) and "Zoom" in core.riven_neg_names("Shotgun") and "Range" in core.riven_neg_names("Melee")


def test_which_rivens_to_reroll():
    # d, Dec 26: "I plan to keep 10-15 rivens for several weapons. But this can still show me which rivens to roll instead of keeping as is"
    r = {"rate": "Trash?", "equipped": False, "price": None, "low": {"low": 40}, "rolls": 12, "past": []}
    assert core.riven_reroll(r) and core.riven_reroll({**r, "rate": "Unclear", "low": None}) and "as is" not in core.riven_reroll(r)
    assert not any(core.riven_reroll({**r, **x}) for x in ({"rate": "Decent"}, {"rate": ""}, {"equipped": True}, {"price": 100}, {"listed": True}))
    assert core.riven_reroll({**r, "past": [{"price": 59}]}) and not core.riven_reroll({**r, "past": [{"price": 30}, {"price": 60}]})
    assert "sell it as is for about 40p" in core.riven_reroll({**r, "rolls": 0})


def test_how_many_rivens_fit():
    slots = lambda n, extra, mr: core.aleca_dat_riven_slots({"RandomModBin": {"Slots": n, "Extra": extra}, "PlayerLevel": mr})
    assert slots(180, 165, 32) == 210 and slots(180, 165, 29) == 180 and slots(15, 0, 8) == 15
    assert slots(3, 165, 32) is None                                                                                  # (not the number it looks like)
    assert core.aleca_dat_riven_slots({}) is None and core.aleca_dat_riven_slots({"RandomModBin": None}) is None and core.aleca_dat_riven_slots({"RandomModBin": {}}) is None


def test_the_rivens_you_sold(data_dir):
    core._write_json(core.DE_ITEMS_FILE, RIVEN_INFO)
    sobek, hek, gram = core.inventory_rivens(RIVEN_DAT, RIVEN_INFO)
    now = time.time()
    core.save_my_items({}, now - 5 * core.DAY, [sobek, hek, gram], slots=61)
    assert core.riven_slots() == 61 and not os.path.exists(core.RIVENS_GONE_FILE)
    core.save_my_items({}, now - 4 * core.DAY, [])                                                                     # it couldn't read them: they aren't gone
    assert not os.path.exists(core.RIVENS_GONE_FILE)
    core.save_my_items({}, now - 4 * core.DAY, [sobek, hek, gram])
    core.save_my_items({}, now - 2 * core.DAY, [hek, gram])
    core.save_my_items({}, now - 1 * core.DAY, [hek, gram])
    assert [r["name"] for r in core._read_json(core.RIVENS_GONE_FILE, {})["rivens"]] == [sobek["name"]] and core.RIVENS_GONE_FILE in core.backup_files()
    trade = lambda days, plat, *gave, got=(): {"ts": now - days * core.DAY, "plat_in": plat, "plat_out": 0, "gave": [(p, 1) for p in gave], "got": [(core.PLAT_PATH, plat), *got]}
    riven = lambda word: core.AF_RIVEN + word
    got = core.my_riven_sales([trade(40, 50, riven("Strun/Crita-satitis")), trade(3, 300, riven("Sobek/Crita-acrican")),
                               trade(1.5, 100, riven("Lex/Satido"), "/R/Part"), trade(1.2, 0, riven("Lex/Satido")), trade(1.1, 90, "/R/Part"),
                               trade(1, 70, riven("Lex/Satido"), "/Lotus/Types/Items/FusionTreasures/OroFusexC")])
    assert [(r["name"], r["price"], r["with"]) for r in got] == [("Lex Satido", 70, 0), ("Lex Satido", 50, 1), ("Sobek Crita-acrican", 300, 0), ("Strun Crita-satitis", 50, 0)]
    assert (got[0]["pos"], got[0]["neg"], got[0]["rolls"]) == (("Multishot", "Cold"), None, None)                     # (only what its name says)
    assert (got[2]["pos"], got[2]["neg"], got[2]["rolls"], got[2]["type"]) == (tuple(x["stat"] for x in sobek["pos"]), ("Zoom",), 51, "Shotgun")
    assert got[3]["pos"] == ("Crit Chance", "Multishot", "Crit Damage") and len(core.my_riven_sales([trade(40, 50, riven("Strun/Crita-satitis"))], now - 9 * core.DAY)) == 0
    # rivens saved by an old version, without their stats
    bare = {k: v for k, v in hek.items() if k not in ("pos", "neg")}
    core._update_json(core.MY_ITEMS_FILE, lambda saved: saved.update(rivens=[bare, gram]))
    assert core.my_riven_sales([trade(0, 70, riven(hek["name"].replace(" ", "/", 1)))])[0]["neg"] is None
    core.save_my_items({}, now, [gram])
    assert [r["name"] for r in core._read_json(core.RIVENS_GONE_FILE, {})["rivens"]] == [sobek["name"]]


def test_sales_by_roll_are_there_all_at_once(monkeypatch):
    """Roll grades' thread and the window both ask for them: neither gets half of them."""
    seen, sales = [], [(1, 50, 0, ("Heat", "Cold"), ()), (2, 60, 0, ("Zoom",), ())]

    class Slow(list):
        def __iter__(self):
            for row in list.__iter__(self):
                seen.append("Sobek" in core._riven_sales_read["rolls"])
                yield row
    monkeypatch.setattr(core, "_riven_sales_read", {"got": (0, object())})
    monkeypatch.setattr(core, "_sales_of", lambda weapon: Slow(sales))
    assert len(core._sales_by_roll("Sobek")) == 2 and seen == [False, False]


def test_a_rivens_name_says_its_positives():
    assert core.riven_name_stats("Crita-acrican") == ("Crit Chance", "Crit Damage", "Multishot") and core.riven_name_stats("Satitis") == ("Multishot", "Crit Damage")
    assert core.riven_name_stats("hello") == core.riven_name_stats("") == ()
    assert core.riven_name_stats("Cronican", True) == ("Attack Speed", "Multishot") and core.riven_name_stats("Cronican") == ("Fire Rate", "Multishot")


def test_what_a_trash_price_did_in_30_days(data_dir):
    row = lambda *trash: {"asks": [trash[-1]] * 3, "trash": list(zip((19970, 20000), trash)), "sold": []}
    assert core.riven_moved(row(20, 30), 20000) == (10, 50) and core.riven_moved(row(None, 90), 20000) == (None, None)


def test_every_riven_weapons_type_is_saved(data_dir, monkeypatch):
    asked, weapon = [], lambda name, group, kind: {"group": group, "rivenType": kind, "i18n": {"en": {"name": name}}}
    data = {"data": [weapon("Boar", "primary", "shotgun"), weapon("Brakk", "secondary", "shotgun"), weapon("Cyngas", "archgun", "rifle"),
                     weapon("Bubonico", "primary", "rifle"), weapon("Balla", "zaw", "zaw")]}
    monkeypatch.setattr(core, "get", lambda path, platform, **k: asked.append(path) or data)
    want = {"Boar": "Shotgun", "Brakk": "Pistol", "Cyngas": "Archgun", "Bubonico": "Shotgun", "Balla": "Zaw"}
    assert core.load_riven_kinds() == want and core.load_riven_kinds() == want and asked == ["/riven/weapons"]
    monkeypatch.setattr(core, "get", lambda *a, **k: 1 / 0)
    assert core.load_riven_kinds(max_age=0) == want                                                                   # offline: the saved ones
    os.remove(core.RIVEN_KINDS_FILE)
    assert core.load_riven_kinds() == {}


def test_what_everything_is_worth(data_dir):
    now = time.time()
    price = lambda p, sold=50, **k: {"steady": p, "n_steady": sold, "ts_steady": now, **k}
    cache = {"serration": price(5, max={"steady": 60, "n_steady": 50}, max_rank=10), "hush": price(100, 2), "ash_prime_set": price(200), "ash_prime_systems": price(20)}
    row = lambda slug, tab, have, ranks=None, prime=False: {"slug": slug, "name": slug, "tab": tab, "have": have, "ranks": ranks or {}, "equipped": 0,
                                                            "prime": prime, "max_rank": 10 if ranks else None}
    items = {r["slug"]: r for r in (row("serration", "Mods", 4, {0: 3, 10: 1}), row("hush", "Mods", 900, {0: 900}), row("ash_prime_set", "Sets", 1, prime=True),
                                    row("ash_prime_systems", "Misc", 2, prime=True), row("unknown", "Misc", 5))}
    relic = lambda name, qty, detail=None: {"relic": name, "qty": qty, "ev_intact": 4, "ev_by": {"Intact": 4, "Radiant": 10}, "detail": detail}
    rivens = [{"weapon": "Hek", "low": {"low": 30}}] * 2 + [{"weapon": "Hek", "low": {"low": 30}, "equipped": True}, {"weapon": "Lex", "low": None}]
    got = core.worth_now(items, [relic("Axi A1", 3, {"Intact": 1, "Radiant": 2}), relic("Lith B2", 5)], rivens, cache)
    # 900 Hush, and people buy 2 a week: 8 of them count. A set counts as its parts
    assert {k["kind"]: k["plat"] for k in got["kinds"]} == {"Mods": 75 + 800, "Prime parts": 40, "Relics": 24 + 20, "Rivens": 60}
    assert got["total"] == 1019 and got["top"][0]["name"] == "hush" and got["top"][0]["n"] == 8 and got["priced"] == pytest.approx(now)
    empty = core.worth_now({}, [], [], cache)
    assert empty["total"] == 0 and not core.note_worth(empty)


def test_worth_is_saved_once_a_day(data_dir):
    got, now = {"total": 500, "kinds": [{"kind": "Mods", "plat": 500}], "priced": DEC_24}, DEC_24
    assert core.load_worth() == [] and core.note_worth(got, 90, now) and core.note_worth({**got, "total": 510}, None, now + 60)
    assert core.note_worth(got, 95, now + core.DAY) and not core.note_worth(got, 95, now + 9 * core.DAY)                # those prices are too old
    assert [(p["total"], p["plat"]) for p in core.load_worth()] == [(510, None), (500, 95)]
    with open(core.WORTH_FILE, "w", encoding="utf-8") as f:
        f.write("{ half a file")
    assert not core.note_worth(got, 95, now + core.DAY) and open(core.WORTH_FILE, encoding="utf-8").read() == "{ half a file"


def test_when_the_plat_goal_comes():
    now, day = DEC_24, core.DAY
    points = [{"ts": now - n * day, "plat": 1000 - 10 * n} for n in range(40, -1, -1)]
    got = core.plat_goal(points, 1200, now)
    assert (got["have"], round(got["per_day"]), got["done"], round((got["day"] - now) / day)) == (1000, 10, False, 20)
    assert core.plat_goal(points, 900, now)["done"] and core.plat_goal([], 900, now) is None
    assert core.plat_goal(points[-2:], 1200, now)["day"] is None                                                      # a day says nothing yet
    assert core.plat_goal([{"ts": now - 20 * day, "plat": 900}, {"ts": now, "plat": 800}], 1200, now)["day"] is None        # it's going down


# ---------------------------------------------------------------- d, Dec 24: "lets do 1, 2, 5, 6", "this too actually" (3)

FURIS_INFO = {"weapons": {"/W/Furis": ["Furis", 1.2], "/W/Vulcax": ["Vulcax", 1.2]}, "rivens": {}}
FURIS_KINDS = {"Furis": "Pistol", "Vulcax": "Rifle", "Dorrclave": "Melee", "Ack & Brunt": "Melee"}


def _looks(*looks):
    """What the reader makes of a picture, a list of lines for each look at it."""
    return [{"pass": n, "text": t} for n, look in enumerate(looks) for t in look]


def test_a_riven_out_of_a_picture(data_dir):
    core._write_json(core.DE_ITEMS_FILE, FURIS_INFO)
    good = ["Furis", "Croni-armamag", "+69.8% Fire Rate", "+42.8% Magazine Capacity", "-74.3% Weapon Recoil", "MR 10 @ 23"]
    got = core.riven_in_picture(_looks(good), FURIS_KINDS)
    assert (got["weapon"], got["kind"], got["mr"], got["rolls"], got["rank"], got["neg"]) == ("Furis", "Pistol", 10, 23, 8, [])
    assert got["pos"] == [("Fire Rate", 69.8), ("Magazine", 42.8), ("Recoil", 74.3)] and got["fits"]
    core.check_riven("Furis", "Pistol", got["pos"], got["neg"], got["rank"], 23)                                       # it takes them as they are
    # a lost point, a minus read as something else, a letter for a digit, a name over two lines and one bad look: the others win
    lost = ["Furis Croni-", "armamag", "+698% Fire Rate", "+42 8% Magazine", "Capacity", "~74.3% Weapon Recoil", "MR10"]
    junk = ["Furls Croni-armamag", "+69.9% Fire Rate", "+42.% Magazine Capacity", "-74.3% Weapon Recoil"]
    for looks in ((lost,), (lost, junk, good), (junk, good, good)):
        got = core.riven_in_picture(_looks(*looks), FURIS_KINDS)
        assert got["weapon"] == "Furis" and got["pos"] == [("Fire Rate", 69.8), ("Magazine", 42.8), ("Recoil", 74.3)], looks
    # x1.41 of a faction without its point, and a stat's name torn apart
    got = core.riven_in_picture(_looks(["Vulcax Pura-armallo", "x141 Damage to Infested", "x13 6 Damage to Scakira", "+40.8% Magazine Ca pacity"]), FURIS_KINDS)
    assert got["weapon"] == "Vulcax" and [s for s, _n in got["pos"]] == ["Infested", "Scaldra", "Magazine"] and got["pos"][:2] == [("Infested", 1.41), ("Scaldra", 1.36)]
    got = core.riven_in_picture(_looks(["Dorrdave Gelillo", "x1.49 Damage to Scaldra", "+103.9% Cold"]), FURIS_KINDS)
    assert got["weapon"] == "Dorrclave"                                                                                # (its riven name says it's one)
    # no weapon in it: the stats still help. Nothing like a riven: None
    got = core.riven_in_picture(_looks(["+69.8% Fire Rate", "+42.8% Magazine Capacity"]), FURIS_KINDS)
    assert (got["weapon"], got["fits"]) == ("", False) and [s for s, _n in got["pos"]] == ["Fire Rate", "Magazine"]
    for lines in ([], ["WTS [Furis Croni-armamag] 50p"], ["Furis", "+69.8% Fire Rate"], ["12:30", "100% health"]):
        assert core.riven_in_picture(_looks(lines), FURIS_KINDS) is None, lines


@pytest.mark.parametrize("lines, weapon, pos, neg", [                                 # what Windows' reader made of pictures (d's PC, Dec 24)
    (["Boltace Lacius", "+187.4% Melee Damage on", "H eavy Attack", "+100.0% Heavy Attack", "Efficiency", "xO.75 Damage to Grineer", "MR 12"],
     "Boltace", [("Heavy Attack Damage", 187.4), ("Heavy Attack Efficiency", 100.0)], [("Grineer", 0.75)]),
    (["Hirudo Acri-", "plagaus", "+105.1% Critical Damage", "+75.3% H eavy Attack", "Efficiency", "+100.7% Statis Damage", "-84.1 % Viral", "MR 12"],
     "Hirudo", [("Crit Damage", 105.1), ("Heavy Attack Efficiency", 75.3), ("Status Damage", 100.7)], [("Viral", 84.1)]),
    (["TonkkattCari-", "argigia", "x1.49 Damage to Grineer", "x1.48 Damage to Techrot", "+101.0% Viral", "-21.8 Initial Combo", "MR 12"],
     "Tonkkatt", [("Grineer", 1.49), ("Techrot", 1.48), ("Viral", 101.0)], [("Initial Combo", 21.8)]),
    (["Oolfra Cali-", "gelipha", "+93.3% Heat", "+111.3% Gas", "+109.5% cold", "-99.2% Critical Chance", "for Si de Attack", "MR 12"],
     "", [("Heat", 93.3), ("Gas", 111.3), ("Cold", 109.5)], [("Slide Crit Chance", 99.2)])])                 # (only a melee riven has that one)
def test_what_windows_reader_gets_wrong(data_dir, lines, weapon, pos, neg):
    names = ("Boltace", "Hirudo", "Tonkkatt", "Ooltha")
    core._write_json(core.DE_ITEMS_FILE, {"weapons": {f"/W/{n}": [n, 1.2] for n in names}, "rivens": {}})
    got = core.riven_in_picture(_looks(lines), {**FURIS_KINDS, **dict.fromkeys(names, "Melee")})
    assert (got["weapon"], got["pos"], [(s, abs(n)) for s, n in got["neg"]], got["rank"]) == (weapon, pos, neg, 8)


@pytest.mark.parametrize("stat, sign, whole, part, want", [
    ("Heat", "+", "75", "5", [75.5]), ("Heat", "+", "755", None, [755, 75.5]), ("Heat", "+", "79", "", [79]), ("Range", "+", "21", None, [21, 2.1]),
    ("Parry Angle", "+", "911", None, [911, 91.1]), ("Grineer", "x", "142", None, [142, 1.42]), ("Grineer", "x", "13", "6", [13.6, 1.36]),
    ("Heat", "", "475", "5", [475.5, 75.5])])                                                                          # a + that became a 4
def test_what_a_rivens_digits_can_stand_for(stat, sign, whole, part, want):
    assert [n for _cost, n in core._riven_numbers(stat, sign, whole, part)] == want


def test_a_picture_goes_to_the_reader_as_a_file(monkeypatch, tmp_path):
    import base64
    r, told, ran = core.ScreenReader(), [], []
    monkeypatch.setattr(r, "_tell", lambda said: told.append(said) or {"lines": [{"pass": 2, "words": [["Furis", 5, 6, 30, 10]]}]})
    path = str(tmp_path / "a b ü.bmp")
    lines = r.read_picture(path, core.RIVEN_PASSES)
    word, passes, where = told[0].split(" ")
    assert (word, passes, base64.b64decode(where).decode()) == ("file", core.RIVEN_PASSES, path)
    assert lines == [{"text": "Furis", "words": [("Furis", 5, 6, 30, 10)], "pass": 2, "named": None}]
    monkeypatch.setattr(core, "_powershell", lambda script, *given: ran.append((script, given)))
    core.paste_picture(path)
    assert "GetImage" in ran[0][0] and "Next" in ran[0][0] and ran[0][1] == (path,)                                   # (the path isn't in the script)


def test_what_to_dissolve_for_vosfor(data_dir):
    names = [n for *_, text in core.VOSFOR for n in core._vosfor_names(text)]
    assert len(names) == len(set(names)) and "magus vigor" in names and "akimbo slip shot" in names
    for collection in {c for c, *_ in core.VOSFOR if c}:
        assert sum({chance for c, chance, *_ in core.VOSFOR if c == collection}) == pytest.approx(1)                   # (two rows can share a chance)
    arc = lambda slug, name: _cat(slug, name, "/A/" + slug, ["arcane_enhancement"], maxRank=5)
    cat = [arc("arcane_barrier", "Arcane Barrier"), arc("arcane_ice", "Arcane Ice"), arc("arcane_new", "Arcane Brand New"), arc("arcane_steadfast", "Arcane Steadfast"),
           _cat("serration", "Serration", "/M", ["mod"], maxRank=10)]
    price = lambda low, top, sold=50: {"steady": low, "n_steady": sold, "ts_steady": time.time(), "max_rank": 5, "max": {"steady": top, "n_steady": 9}}
    cache = {"arcane_barrier": price(3, 100), "arcane_ice": price(1, 10), "arcane_new": price(1, 10), "arcane_steadfast": price(10, 300)}
    row = lambda it, ranks, worn=0: {"slug": it["slug"], "name": core.name_of(it), "tab": "Arcanes", "have": sum(ranks.values()), "ranks": ranks, "equipped": worn,
                                     "in_use": {}, "max_rank": 5, "item": it, "prime": False, "mastered": None, "built": 0, "vaulted": None, "ducats": None}
    items = {it["slug"]: row(it, ranks) for it, ranks in zip(cat, ({0: 12, 2: 1, 5: 2}, {0: 5}, {0: 9, 5: 1}, {0: 3, 5: 1}))}
    rows = core.vosfor_rows(cat, cache, items)
    # Barrier: an R2 has 6 copies in it, the maxed ones aren't for this. Ice: no maxed one yet, so nothing's spare. A new arcane isn't in the list
    assert [r["slug"] for r in rows] == ["arcane_barrier", "arcane_steadfast"]
    b = rows[0]
    assert (b["vosfor"], b["spare"], b["ranks"], b["gets"]) == (98, 18, {0: 12, 2: 1}, 18 * 98)
    assert b["each"] == pytest.approx(100 / 21) and b["per"] == round(100 / 21 / 98 * 100, 1)                          # 21 of them as an R5 get more
    every = {r["slug"]: r for r in core.vosfor_rows(cat, cache, items, every=True)}
    assert every["arcane_ice"]["spare"] == 4 and set(every) == {"arcane_barrier", "arcane_ice", "arcane_steadfast"}    # (one stays)
    pools = {c["name"]: c for c in core.vosfor_collections(cat, cache)}
    assert pools["Necralisk"]["plat"] == 30 and pools["Necralisk"]["per"] == 15 and pools["Necralisk"]["best"][0][0] == "Arcane Steadfast"
    assert pools["Eidolon"]["plat"] == pytest.approx(3 * (.05 * 3 + .4 * 1), abs=0.06)
    cache["arcane_steadfast"]["n_steady"] = 1                                                                          # nobody would buy it
    assert "Necralisk" not in {c["name"] for c in core.vosfor_collections(cat, cache)}
    assert core.vosfor_rows(cat, {}, items)[0]["per"] is None and core.vosfor_rows([], {}, None) == [] == core.vosfor_collections([], {})


def test_which_fissures_are_open(data_dir, monkeypatch):
    now, asked = float(int(DEC_24)), []
    f = lambda tier, node, mission="MT_SURVIVAL", start=-60, end=3600, **k: world_fissure(tier, node, mission, now + start, now + end, **k)
    said = [f(4, "SolNode409"), f(4, "SolNode409", hard=True), f(6, "SolNode999", "MT_VOID_CASCADE"), f(1, "CrewBattleNode555", None), f(2, "CrewBattleNode1", None),
            f(5, "SolNode744", "MT_TERRITORY"), f(3, "SolNode69", end=-5), f(2, "SolNode121", start=60), "junk", {"Node": "SolNode1"}]
    world = world_state(said)

    def regions(kind, index=None):
        asked.append(kind)
        return {kind: [{"uniqueName": "SolNode409", "name": "Mot ", "systemName": "Void"}, {"uniqueName": "SolNode744", "name": "TAVEUNI", "systemName": "Eris Mortem"}]}
    monkeypatch.setattr(core, "http_bytes", lambda url, **k: asked.append((url, k["packed"])) or world)
    monkeypatch.setattr(core, "_de_export", regions)
    assert core.last_world() == (None, 0)
    got = core.open_fissures(core.load_world(), now)
    assert core.last_world()[0]["ActiveMissions"] and time.time() - core.last_world()[1] < 60
    assert asked == [(core.WORLD_URL, True), "ExportRegions"] and len({g["id"] for g in got}) == 6                     # not the closed one, nor what isn't open yet
    assert [(g["era"], g["mission"], g["where"], g["kind"]) for g in got] == [
        ("Axi", "Survival", "Mot (Void)", "Normal"), ("Axi", "Survival", "Mot (Void)", "Steel Path"), ("Omnia", "Void Cascade", "", "Normal"),
        ("Requiem", "Interception", "Taveuni (Eris)", "Normal"), ("Lith", "Skirmish", "R-9 Cloud (Veil)", "Railjack"), ("Meso", "", "", "Railjack")]
    assert got[0]["until"] == now + 3600 and "node" not in got[0]
    core.open_fissures(core.load_world(), now)
    assert asked.count("ExportRegions") == 1                                                                            # SolNode999 isn't in it: not asked again right away
    core._fissure_nodes["tried"] = 0
    monkeypatch.setattr(core, "_de_export", lambda kind, index=None: 1 / 0)
    assert core.open_fissures(core.load_world(), now)[0]["where"] == "Mot (Void)"                                                          # no answer: the names it has
    for world in (b"<html>", b"[]", b"{}"):
        assert core.load_world() is None and core.last_world()[0]["ActiveMissions"]                                     # (the last good one stays)
    world = world_state([])
    assert core.open_fissures(core.load_world(), now) == []


def test_fissures_by_speed_and_which_ones_you_want():
    usual = core.speed_order()
    assert usual == list(core.FISSURE_SPEED) and usual[:2] == ["Extermination", "Capture"]
    mine = core.speed_order(["Survival", "Capture", "Survival", "Gone"])                                                # (one that's new goes after the one it's usually behind)
    assert mine[:2] == ["Extermination", "Survival"] and mine.index("Rescue") == mine.index("Capture") + 1 and sorted(mine) == sorted(usual)
    f = lambda era, mission, kind="Normal": {"id": mission, "era": era, "mission": mission, "kind": kind, "until": 1}
    assert [core.fissure_speed(x, usual) for x in (f("Axi", "Capture"), f("Axi", "Extermination", "Railjack"), f("Axi", "New Thing"))] == [2, len(usual), len(usual) + 1]
    rows = [{"relic": "Axi K1", "avg": 9}, {"relic": "Lith K2", "avg": 2}]
    open_now = [f("Axi", "Survival"), f("Lith", "Capture"), f("Axi", "Rescue")]
    assert [x["id"] for x, _r in core.fissures_with_best(open_now, rows)] == ["Capture", "Rescue", "Survival"]
    assert [x["id"] for x, _r in core.fissures_with_best(open_now, rows, mine)] == ["Survival", "Capture", "Rescue"]
    # of the same mission: normal before Steel Path, then the fastest map. A Sabotage on a long map is slower than a Spy
    at = lambda mission, place, kind="Normal": {**f("Axi", mission, kind), "id": place, "where": f"{place} (Somewhere)"}
    some = [at("Sabotage", "Stribog"), at("Spy", "Pago"), at("Sabotage", "Ares"), at("Capture", "Ukko", "Steel Path"), at("Capture", "Ariel"), at("Capture", "New Place"),
            at("Capture", "Lex"), at("Extermination", "Puck"), at("Extermination", "Hellas"), at("Extermination", "Hellas", "Railjack")]
    assert [x["id"] for x in sorted(some, key=lambda x: core.fissure_rank(x, usual))] == ["Hellas", "Puck", "Lex", "New Place", "Ariel", "Ukko", "Ares", "Pago", "Stribog", "Hellas"]
    assert set(core.FISSURE_PLACES) <= set(usual) and core.fissure_place(at("Defense", "Io")) is None
    rules = [{"era": "Axi", "mission": "Capture", "kind": "Normal"}, {"kind": "Steel Path", "mission": ""}]
    wanted = [f("Axi", "Capture"), f("Lith", "Spy", "Steel Path")]
    assert [x for x in [*wanted, f("Axi", "Capture", "Railjack"), f("Omnia", "Capture"), f("Axi", "Spy")] if core.fissure_wanted(x, rules)] == wanted
    assert core.fissure_wanted(f("Axi", "Spy"), [{}]) and not core.fissure_wanted(f("Axi", "Spy"), [])


def test_a_time_for_discord():
    assert core.discord_time(1798160400, 1798150000) == "at <t:1798160400:t>" and core.discord_time(1798160400.9, 1798160500) == "at <t:1798160400:t>"
    assert core.discord_time(1798160400, 1798000000) == "on <t:1798160400:f>"                                           # (another day: with the date)


def test_the_fast_fissures():
    f = lambda mission, where, kind="Normal", era="Axi": {"id": f"{mission} {where} {kind}", "era": era, "mission": mission, "where": where, "kind": kind, "until": 9}
    hellas, puck, lex, elion = f("Extermination", "Hellas (Mars)"), f("Extermination", "Puck (Uranus)"), f("Capture", "Lex (Ceres)"), f("Capture", "Elion (Mercury)")
    orias, storm = f("Rescue", "Orias (Europa)"), f("Extermination", "Seven Sirens (Pluto)", "Railjack")
    assert [core.fissure_fast(x) for x in (hellas, puck, lex, elion, orias, storm, f("Capture", ""), f("Capture", "Ara (Mars)", "Steel Path"))] == [
        True, False, True, False, False, False, False, True]                                                                                          # 15 seconds or less
    # your own go before that, on every kind of the same place
    mine = {"Capture, Elion (Mercury)": True, "Extermination, Hellas (Mars)": False, "Rescue, Orias (Europa)": "?"}
    assert [core.fissure_fast(x, mine) for x in (hellas, elion, f("Capture", "Elion (Mercury)", "Steel Path"), orias, lex)] == [False, True, True, False, True]
    assert core.fissure_fast(hellas, "broken") and core.fissure_mark(elion) == "Capture, Elion (Mercury)" and core.fissure_mark(f("Capture", "")) == ""
    # they come first among the same mission, and never before a faster kind of mission
    order = lambda mine=None: [x["where"].split(" ")[0] for x in sorted((lex, elion, puck, orias, hellas), key=lambda x: core.fissure_rank(x, core.speed_order(), mine))]
    assert order() == ["Hellas", "Puck", "Lex", "Elion", "Orias"]
    assert order({**mine, "Capture, Lex (Ceres)": False, "Extermination, Puck (Uranus)": True}) == ["Puck", "Hellas", "Elion", "Lex", "Orias"]
    assert [x["where"][:3] for x, _r in core.fissures_with_best([lex, elion], [], core.speed_order(), {"Capture, Lex (Ceres)": False, **mine})] == ["Eli", "Lex"]
    # a notification for only those
    rules = [{"mission": "Capture", "fast": True}]
    assert [core.fissure_wanted(x, rules) for x in (lex, elion, hellas)] == [True, False, False]
    assert [core.fissure_wanted(x, rules, mine) for x in (lex, elion)] == [True, True] and core.fissure_wanted(hellas, [{"fast": True}])


def test_the_vaulted_relic_communitys_best_fissures():
    f = lambda where, mission="Extermination", kind="Normal": {"id": f"{where} {kind}", "era": "Axi", "mission": mission, "where": where, "kind": kind, "until": 9}
    saxis, isos, oxomoco, ukko = f("Saxis (Eris)"), f("Isos (Eris)", "Capture"), f("Oxomoco (Void)"), f("Ukko (Void)", "Capture")
    hard, baal, puck = f("Saxis (Eris)", kind="Steel Path"), f("Baal (Europa)"), f("Puck (Uranus)")
    order = lambda mine=None, speeds=None: [x["id"].replace(" Normal", "") for x in sorted((ukko, puck, hard, oxomoco, isos, saxis), key=lambda x: core.fissure_rank(
        x, core.speed_order(speeds), mine))]
    # their top tier, their second best (Isos is a Capture), and then as before: the fastest Exterminations, Steel Path after the normal ones, Captures
    usual = ["Saxis (Eris)", "Isos (Eris)", "Oxomoco (Void)", "Puck (Uranus)", "Saxis (Eris) Steel Path", "Ukko (Void)"]
    assert order() == usual and all(core.fissure_fast(x) for x in (saxis, isos, hard, baal)) and not core.fissure_fast(puck)
    # what you say yourself goes before that: the runner off, or another order of missions
    assert order({"Extermination, Saxis (Eris)": False, "Capture, Isos (Eris)": False}) == [
        "Oxomoco (Void)", "Saxis (Eris)", "Puck (Uranus)", "Saxis (Eris) Steel Path", "Ukko (Void)", "Isos (Eris)"]
    assert order(None, ["Capture", "Extermination"]) == ["Isos (Eris)", "Ukko (Void)", "Saxis (Eris)", "Oxomoco (Void)", "Puck (Uranus)", "Saxis (Eris) Steel Path"]
    assert order(None, ["Extermination", "Spy", "Capture"])[-2:] == ["Isos (Eris)", "Ukko (Void)"]
    # and the relic you get for finishing one
    assert [core.fissure_where(x) for x in (ukko, saxis, f("Hepit (Void)", "Capture"), f("Hepit (Void)", kind="Railjack"), f(""))] == [
        "Ukko (Void) + Meso/Neo relic", "Saxis (Eris)", "Hepit (Void) + Lith relic", "Hepit (Void)", ""]
    assert core.fissure_mark(ukko) == "Capture, Ukko (Void)" and not {p for places in core.FISSURE_BEST for p in places} & set(core.FISSURE_EXTRA)


def test_tau_fissures_say_so(monkeypatch):
    monkeypatch.setattr(core, "fissure_nodes", lambda needed=(): {"TauNode156": "Basalt (Perita)", "TauNode124": "Survival (Fornax)"})
    now = float(int(DEC_24))
    said = [world_fissure(6, node, "MT_SURVIVAL", now - 60, now + 60) for node in ("TauNode156", "TauNode124", "TauNode999")]
    assert [(g["era"], g["where"]) for g in core.open_fissures({"ActiveMissions": said}, now)] == [("Omnia", "Basalt (Perita, Tau)"), ("Omnia", "Fornax (Tau)"), ("Omnia", "Tau")]


def test_what_to_crack(data_dir):
    cat = [_cat("kronen_prime_blade", "Kronen Prime Blade", "/b", ["prime", "component"]), _cat("kronen_prime_handle", "Kronen Prime Handle", "/h", ["prime", "component"])]
    now = time.time()
    cache = {s: {"steady": p, "n_steady": 70, "ts_steady": now} for s, p in (("kronen_prime_blade", 100), ("kronen_prime_handle", 10))}
    chances = lambda blade, handle: {"Kronen Prime Blade": blade, "Kronen Prime Handle": handle, "Forma Blueprint": 5}
    rare = {"Intact": chances(2, 25), "Exceptional": chances(4, 23), "Radiant": chances(10, 17)}
    contents = {"Axi K1": rare, "Lith K2": rare, "Neo K3": {"Intact": chances(0, 76), "Radiant": chances(0, 50)}, "Meso K4": rare, "Requiem I": rare, "Vanguard C1": rare,
                "Axi F1": {"Intact": {"Forma Blueprint": 100}}}
    owned = {"Axi K1": 3, "Lith K2": 4, "Neo K3": 1, "Meso K4": 0, "Requiem I": 9, "Vanguard C1": 1, "Axi F1": 2, "Axi Z9": 1}
    rows = core.crack_rows(owned, {"Axi K1": {"Intact": 1, "Radiant": 2}, "Lith K2": {"Exceptional": 4}}, contents, cat, "pc", "steady", cache)
    assert [(r["relic"], r["at"], r["avg"]) for r in rows] == [("Axi K1", "Radiant", 11.7), ("Neo K3", "Intact", 7.6), ("Lith K2", "Exceptional", 6.3)]
    assert core.crack_rows({"Axi K1": 2}, None, contents, cat, "pc", "steady", cache)[0]["refs"] == {"Intact": 2}        # a typed list has no refinements
    # the quick missions first, then the best relic, then the ones open the longest; Omnia takes any of them
    f = lambda era, mission, until: {"id": f"{era} {mission}", "era": era, "mission": mission, "where": "", "kind": "Normal", "until": until}
    got = core.fissures_with_best([f("Meso", "Capture", 9), f("Lith", "Capture", 9), f("Axi", "Survival", 5), f("Axi", "Defense", 7), f("Axi", "Rescue", 1), f("Omnia", "Capture", 2)], rows)
    assert [(x["id"], r and r["relic"]) for x, r in got] == [("Omnia Capture", "Axi K1"), ("Lith Capture", "Lith K2"), ("Meso Capture", None), ("Axi Rescue", "Axi K1"),
                                                             ("Axi Defense", "Axi K1"), ("Axi Survival", "Axi K1")]


def test_when_baro_comes_and_what_he_has(data_dir, monkeypatch):
    iso, asked, now = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t)), [], float(int(DEC_24))
    reply = {"activation": iso(now + 9000), "expiry": iso(now + 9000 + core.BARO_STAYS), "location": "Kronia Relay (Saturn)", "inventory": []}
    monkeypatch.setattr(core, "http_json", lambda url, **k: asked.append(url) or (reply if isinstance(reply, dict) else 1 / 0))
    got = core.load_baro(now)
    assert (got["from"], got["until"], got["where"], got["stock"]) == (now + 9000, now + 9000 + core.BARO_STAYS, "Kronia Relay (Saturn)", [])
    core.load_baro(now + 3600)
    assert asked == [core.BARO_URL]                                                                                    # (from the saved one)
    # he's here: asks until his list is up, then not anymore
    here = now + 9100
    core.load_baro(here)
    reply = {**reply, "inventory": [{"uniqueName": "/Lotus/StoreItems/Mods/Serration", "item": "Serration Mod", "ducats": 300, "credits": 100_000},
                                    {"uniqueName": "/Lotus/StoreItems/Sigil", "item": "Some Sigil", "ducats": 50, "credits": 5}]}
    baro = core.load_baro(here + core.BARO_RETRY + 1)
    assert [s["ref"] for s in baro["stock"]] == ["/Lotus/Mods/Serration", "/Lotus/Sigil"] and len(asked) == 3
    assert core.load_baro(here + core.DAY) == baro and len(asked) == 3
    cat = [_cat("serration", "Serration", "/Lotus/Mods/Serration", ["mod"], maxRank=10)]
    cache = {"serration": {"steady": 30, "n_steady": 70, "ts_steady": now}}
    first, last = core.baro_rows(baro, cat, cache, {"serration": {"have": 2}})
    assert (first["name"], first["price"], first["per"], first["sold"], first["have"]) == ("Serration", 30, 10, 70, 2)
    assert (last["name"], last["slug"], last["price"]) == ("Some Sigil", None, None) and core.baro_rows({}, cat, cache) == []
    # the site is down: his next visit is 14 days after the last one
    reply = None
    after = core.load_baro(baro["until"] + core.DAY)
    assert (after["from"], after["until"], after["where"], after["stock"]) == (baro["from"] + 14 * core.DAY, baro["until"] + 14 * core.DAY, "", [])
    os.remove(core.BARO_FILE)
    assert core.load_baro(now) == {}
    reply = {"activation": "soon"}
    assert core.load_baro(now) == {}


def test_which_parts_go_to_baro(data_dir):
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)                                                      # 4 blades and 5 handles, 2 of each in a set
    cache = {"kronen_prime_blade": {"steady": 9, "n_steady": 9, "ts_steady": time.time()}}
    rows = core.ducat_rows(items, cache)
    assert [(r["slug"], r["spare"], r["ducats"], r["all"]) for r in rows] == [("kronen_prime_handle", 1, 45, 45)]          # both sets stay whole
    items["kronen_prime_blade"]["have"] = 10
    rows = core.ducat_rows(items, cache)
    assert [(r["slug"], r["spare"], r["per"], r["worth"]) for r in rows] == [("kronen_prime_blade", 6, 20, 54), ("kronen_prime_handle", 1, None, None)]
    assert core.ducat_rows(None, cache) == core.ducat_rows({}, {}) == []
    # d, Dec 26: "cutoff should be earlier for 15 ducat items and later for 100/65 ducat items. go based on plat per ducat"
    at = lambda price, ducats: core.better_as_ducats({"per": round(price / ducats * 100, 1)}, 11)
    assert [at(1.5, 15), at(2, 15), at(4.5, 45), at(5, 45), at(7, 65), at(7.5, 65), at(10.5, 100), at(11, 100)] == [True, False] * 4
    assert core.better_as_ducats({"per": None}, None) and not core.better_as_ducats({"per": None}, 11)


def test_chances_of_getting_enough():
    assert core._at_least(1, [(0.1, 1)]) == pytest.approx(0.1) and core._at_least(1, [(0.1, 2)]) == pytest.approx(0.19)
    assert core._at_least(2, [(0.5, 2)]) == pytest.approx(0.25) and core._at_least(2, [(0.5, 1), (0.2, 1)]) == pytest.approx(0.1)
    assert core._at_least(1, [(0.25, 50_000)]) == 1 and core._at_least(1, []) == 0 == core._at_least(2, [(0.5, 1)])


def test_which_relics_finish_a_set(data_dir):
    core._write_json(core.DE_ITEMS_FILE, {"qty": INV_INFO["qty"]})
    dat = {**INV_DAT, "Recipes": [{"ItemType": "/R/KronenPrimeBlade", "ItemCount": 1}]}                                  # needs another blade and 2 handles
    items = core.inventory_items(dat, INV_CATALOGUE, INV_INFO)
    drops = lambda blade, handle: {"Kronen Prime Blade": blade, **({"Kronen Prime Handle": handle} if handle else {})}
    contents = {"Axi K1": {"Intact": drops(2, 25.33), "Radiant": drops(10, 16.67)}, "Lith K2": {"Intact": drops(11, None), "Radiant": drops(20, None)}}
    cache = {s: {"steady": p, "n_steady": 9, "ts_steady": time.time()} for s, p in (("kronen_prime_set", 90), ("kronen_prime_blade", 20), ("kronen_prime_handle", 10))}
    plan, = core.set_plans(INV_CATALOGUE, contents, cache, items, {"Axi K1": 3}, {"Axi K1": {"Intact": 1, "Radiant": 2}})
    assert (plan["slug"], plan["price"], plan["cost"], plan["have"], plan["kinds"], plan["relics"]) == ("kronen_prime_set", 90, 40, 0, 2, 3)
    blade, handle = plan["missing"]
    assert (blade["lack"], blade["rarity"], [(x["relic"], x["own"]) for x in blade["relics"]]) == (1, "Rare", [("Axi K1", 3), ("Lith K2", 0)])
    assert blade["chance"] == pytest.approx(1 - 0.98 * 0.9 ** 2) and blade["relics"][0]["chances"]["Radiant"] == 10
    a, b = 0.2533, 0.1667
    assert (handle["lack"], handle["rarity"]) == (2, "Common")
    assert handle["chance"] == pytest.approx(a * (1 - (1 - b) ** 2) + (1 - a) * b ** 2) and plan["chance"] == pytest.approx(blade["chance"] * handle["chance"])
    assert core.set_plans(INV_CATALOGUE, contents, cache, items, {}, {})[0]["chance"] == 0
    whole = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    assert core.set_plans(INV_CATALOGUE, contents, cache, whole, {}, {}) == []                                           # those are finished


@pytest.mark.parametrize("text, want", [("+10", (10, False)), ("10", (10, False)), (" -1p ", (-1, False)), ("\u22125", (-5, False)), ("+5%", (5, True)), ("same", (0, False)),
                                        ("", (0, False)), ("+10 plat", (10, False)), ("lots", None), ("+", None), ("1.5", None), ("10%p", None)])
def test_how_much_over_the_cheapest_seller(text, want):
    assert core.listing_amount(text) == want


def test_your_price_next_to_the_cheapest_seller():
    price = lambda low, text: core.listing_price(low, core.listing_amount(text))
    assert [price(45, t) for t in ("+10", "same", "-1", "+5%")] == [55, 45, 44, 47] and price(3, "-10") == 1 and price(None, "+10") is None is price(5, "x")
    assert core.cheapest_seller([[1, 1], [40, 1], [45, 2]], 50) == (40, 1) and core.cheapest_seller([[1, 1]], 50) == (1, 0)     # (the only one there is)
    assert core.cheapest_seller([[1, 1], [40, 1]]) == (1, 0) and core.cheapest_seller([]) == (None, 0) == core.cheapest_seller(None, 5)
    user = lambda name: {"ingameName": name, "slug": name.lower()}
    reply = {"data": {"buy": [{"platinum": 90}], "sell": [{"platinum": 50, "quantity": 1, "user": user("Someone")}, {"platinum": 20, "quantity": 9, "user": user("Me")},
                                                          {"platinum": 42, "perTrade": 6, "quantity": 12, "user": user("Other")}, {"platinum": 0}]}}
    assert core.listing_sellers(reply, ["ME", None]) == [[7, 12], [50, 1]] and core.listing_sellers(None) == [] == core.listing_sellers({"data": None})


def test_other_sellers_are_looked_up_once_each(data_dir, monkeypatch):
    asked = []
    monkeypatch.setattr(core, "get", lambda path, platform, **k: asked.append(path) or {"data": {"sell": [{"platinum": 9, "quantity": 1, "user": {}}]}})
    wanted = [("serration", {"rank": 10}), ("serration", {"rank": 0}), ("serration", {"rank": 10}), ("ayatan_anasa", {"cyanStars": 2, "amberStars": 2}), ("ash_prime_set", {})]
    got = core.fetch_listing_sellers(wanted, "pc", ["me"])
    assert sorted(asked) == ["/orders/item/ash_prime_set/top", "/orders/item/ayatan_anasa/top?cyanStars=2&amberStars=2", "/orders/item/serration/top?rank=0",
                             "/orders/item/serration/top?rank=10"]
    assert got == core.load_listing_sellers("pc") and got["serration rank=10"]["asks"] == [[9, 1]] and "ayatan_anasa amberStars=2 cyanStars=2" in got
    assert core.load_listing_sellers("xbox") == {}


def _listed(slug, price, of=None, **k):
    return {"slug": slug, "name": slug.title(), "price": price, "qty": 1, "rank": (of or {}).get("rank"), "of": of or {}, "per": 1, **k}


def test_your_listings_next_to_the_others(data_dir):
    entry = lambda p, **k: {"steady": p, "n_steady": 30, "ts_steady": time.time(), **k}
    cache = {"nova": entry(50), "arc": entry(2, max_rank=5, max={"steady": 60, "n_steady": 7}), "cheap": entry(2), "joke": entry(100)}
    asks = lambda *low: {"ts": 5, "asks": [[p, 1] for p in low]}
    sellers = {"nova": asks(45, 46), "arc rank=5": asks(50), "arc rank=0": asks(2), "cheap": asks(2), "joke": asks(3, 90), "fair": asks(35), "pack": asks(6), "none": asks()}
    mine = [_listed("nova", 75), _listed("arc", 90, {"rank": 5}), _listed("arc", 12, {"rank": 0}), _listed("cheap", 3), _listed("joke", 100), _listed("fair", 45),
            _listed("pack", 60, per=6), _listed("none", 9), _listed("unchecked", 9), {k: v for k, v in _listed("old", 5).items() if k not in ("of", "per")}]
    rows = {core.listing_key(r["slug"], r["of"]): r for r in core.compare_listings(mine, sellers, cache)}
    pick = lambda key, *names: tuple(rows[key][n] for n in names)
    assert pick("nova", "low", "over", "usual", "sold") == (45, 30, 50, 30)
    assert pick("arc rank=5", "low", "usual", "sold") == (50, 60, 7)                                                   # a maxed one next to maxed ones
    assert pick("joke", "low", "jokes") == (90, 1) and pick("pack", "each", "over") == (10, 4)
    assert pick("none", "low", "ts", "over") == (None, 5, None) and pick("unchecked", "low", "ts") == (None, None)
    assert [r["slug"] for r in core.compare_listings(mine, sellers, cache)][:2] == ["arc", "nova"]
    # d, Dec 24: "there should just be an "adjust prices" button where you can adjust by any plat or percent you want"
    low = lambda key, text="+10": core.adjust_price(rows[key], "low", core.listing_amount(text))
    assert low("nova") == (55, "") and low("arc rank=5") == (60, "") and low("arc rank=0") == (12, "same") and low("fair") == (45, "same") == (low("joke")[0] - 55, "same")
    assert low("cheap") == (12, "high") and low("pack") == (None, "pack") and low("none") == (None, "nobody") and low("nova", "lots") == (None, "")
    own = lambda key, text: core.adjust_price(rows[key], "mine", core.listing_amount(text))
    assert [own("nova", t) for t in ("-5", "-10%", "+10%", "+30", "same")] == [(70, ""), (68, ""), (83, ""), (105, "high"), (75, "same")]
    assert own("nova", "-60") == (15, "low") and own("none", "-5") == (4, "") and own("none", "-20") == (1, "low") and own("cheap", "-5") == (1, "low")
    assert own("joke", "-10%") == (90, "") and own("pack", "+1") == (None, "pack")
    # closer to what it goes for is fine, also when that's still a lot more or less
    row = lambda price, usual: {**rows["nova"], "price": price, "usual": usual}
    assert core.adjust_price(row(60, 15), "mine", (-10, False)) == (50, "") and core.adjust_price(row(10, 90), "mine", (10, False)) == (20, "")


def test_changing_the_prices_you_picked(market):
    import urllib.error
    account = signed_in(market)
    items = {s: {"id": "id-" + s, "slug": s} for s in ("a", "b", "c", "d")}
    order = lambda n, s, p, **k: {"id": f"o{n}", "itemId": "id-" + s, "type": "sell", "platinum": p, "quantity": 3, "visible": n != 1, **k}
    market.orders = [order(0, "a", 60, rank=5), order(1, "a", 9, rank=0), order(2, "b", 30), order(3, "c", 70)]
    change = lambda s, was, price, **of: {"slug": s, "of": of, "what": "price", "was": was, "to": price}
    told = []
    changes = [change("a", 60, 55, rank=5), change("b", 40, 35), change("d", 5, 6), change("c", 70, 65)]
    got = core.market_change_listings(account, changes, items, "pc", lambda *n: told.append(n))
    assert got["done"] == [changes[0], changes[3]] and got["problem"] is None and told[-1] == (4, 4)
    assert [(c["slug"], why) for c, why in got["left"]] == [("b", "it's 30p there now, not 40p"), ("d", "it isn't listed anymore")]
    assert [(o["platinum"], o["quantity"], o["visible"]) for o in market.orders] == [(55, 3, True), (9, 3, False), (30, 3, True), (65, 3, True)]     # nothing else about them
    # it says no to one: the rest goes on. Too fast, or no answer: it stops there
    market.fail[("PATCH", "/v2/order/o0")] = urllib.error.HTTPError("", 400, "", {}, io.BytesIO(b""))
    got = core.market_change_listings(account, [change("a", 55, 50, rank=5), change("b", 30, 28)], items)
    assert [c["slug"] for c in got["done"]] == ["b"] and [c["slug"] for c, _why in got["left"]] == ["a"] and got["problem"] is None
    for problem, kind in ((urllib.error.HTTPError("", 429, "", {}, io.BytesIO(b"")), "refused"), ("lost", "unsure")):
        market.fail[("PATCH", "/v2/order/o0")] = problem
        got = core.market_change_listings(account, [change("a", 55, 50, rank=5), change("b", 28, 20)], items)
        assert (got["done"], got["left"], got["problem"].kind) == ([], [], kind) and market.orders[2]["platinum"] == 28
    market.ended = True
    assert core.market_change_listings(account, changes, items)["problem"].kind == "login"


def test_how_many_you_own_of_what_you_list(data_dir):
    # d, Dec 24: "can this show how many I own too, so I know how many I can list?", "also have a check for more things listed than I own"
    thing = lambda slug, *tags, **k: {"slug": slug, "i18n": {"en": {"name": k.pop("name", slug.replace("_", " ").title())}}, "tags": list(tags), **k}
    row = lambda have, tab="Mods", **k: {"have": have, "ranks": {}, "tab": tab, **k}
    items = {"arc": row(149, "Arcanes", ranks={5: 1, 0: 148}), "nova_prime_set": row(3, "Sets", complete=2, built=1), "nova_prime_chassis": row(4, "Misc", ranks={0: 4})}
    own = lambda item, of, relics=None: core.listing_own(item, of, items, relics)
    arc = thing("arc", "arcane_enhancement", maxRank=5)
    assert [own(arc, {"rank": n}) for n in (5, 0, 3)] == [1, 148, 0]                                                  # only the ones at that rank
    assert own(thing("nova_prime_set", "set", "prime"), {}) == 2                                                     # the built one can't be traded
    assert own(thing("nova_prime_chassis", "prime"), {}) == 4 and own(thing("ash_prime_set", "set", "prime"), {}) == 0
    assert own(arc, {"rank": 5, "subtype": "regular"}) == 1
    # what AlecaFrame doesn't save, and a kind it can't tell apart: not known, so never too many
    assert own(thing("some_scene"), {}) is None and own(thing("nova_prime_chassis", "prime"), {"subtype": "crafted"}) is None and core.listing_own(arc, {"rank": 5}, {}) is None
    relic = thing("axi_a1_relic", "relic", name="Axi A1 Relic")
    assert own(relic, {"subtype": "radiant"}, {"Axi A1": {"Radiant": 3, "Intact": 9}}) == 3 and own(relic, {}, {"Axi A1": {"Intact": 9}}) == 9
    assert own(relic, {"subtype": "radiant"}, {"Lith G1": {}}) == 0 and own(relic, {"subtype": "radiant"}) is None


def test_more_listed_than_you_own(data_dir):
    have = {"few": 2, "none": 0, "six": 8, "gone": 3}
    mine = [_listed("few", 5, qty=7), _listed("none", 5), _listed("six", 60, qty=12, per=6), _listed("gone", 5, qty=9, hidden=True), _listed("fine", 5), _listed("six2", 6, qty=6, per=6)]
    stock = lambda slug, rows: [{"own": {**have, "fine": 1, "six2": 4}[slug], "rank_up": 0, "buy": None} for _ in rows]
    rows = core.compare_listings(mine, {}, {}, stock)
    assert {r["slug"]: (r["own"], r["extra"]) for r in rows} == {"few": (2, 5), "none": (0, 1), "six": (8, 4), "gone": (3, 0), "fine": (1, 0), "six2": (4, 2)}
    assert rows[-1]["slug"] == "gone"                                                                                # the hidden ones come last
    todo = {r["slug"]: core.lower_listing(r) for r in rows}
    assert {s: c and (c["what"], c["was"], c["to"]) for s, c in todo.items()} == {
        "few": ("qty", 7, 2), "none": ("show", True, False), "six": ("qty", 12, 6), "gone": None, "fine": None, "six2": ("show", True, False)}
    for unknown in (None, lambda slug, rows: None):                                                                  # not known: not too many
        assert all((r["own"], r["extra"], r["later"]) == (None, 0, 0) for r in core.compare_listings(mine, {}, {}, unknown))


def test_what_you_can_still_rank_up_counts(data_dir):
    # d, Dec 24: "can you make this smart enough to know when I have enough to rank up an arcane to max rank", "for the galvanized mods, I can buy them
    # with vitus essence, and I always have enough endo and credits"
    arc, low = ({"slug": "arc", "tags": ["arcane_enhancement"], "maxRank": n} for n in (5, 3))
    mod, galv = {"slug": "mod", "tags": ["mod"], "maxRank": 10}, {"slug": "galvanized_hell", "tags": ["mod"], "maxRank": 10}
    up = lambda rank, qty, **k: {"slug": "", "name": "", "price": 5, "of": {"rank": rank}, "qty": qty, **k}

    def stock(item, ranks, *rows, vitus=None, **k):
        items = {item["slug"]: {"tab": "Mods", "have": sum(ranks.values()), "ranks": ranks, **k}}
        return [(r["own"], r["rank_up"]) + (() if r["buy"] is None else (r["buy"],)) for r in core.listing_stock(item, rows, items, None, vitus)]
    assert stock(arc, {5: 1, 0: 148}, up(5, 99)) == [(1, 7)] and stock(arc, {0: 20}, up(5, 1)) == [(0, 0)] and stock(arc, {0: 21}, up(5, 1)) == [(0, 1)]
    assert stock(low, {0: 20}, up(3, 1)) == [(0, 2)]                                                                 # 10 for an R3
    assert stock(arc, {4: 1, 3: 1, 0: 17}, up(5, 1)) == [(0, 2)] and stock(arc, {4: 2, 0: 11}, up(5, 1)) == [(0, 1)]  # 6 more for an R4, 11 for an R3
    # the unranked ones you have listed are gone from it, unless buyers can't see that listing
    assert stock(arc, {5: 1, 0: 148}, up(5, 99), up(0, 50)) == [(1, 4), (148, 0)] and stock(arc, {5: 1, 0: 148}, up(5, 99), up(0, 50, hidden=True)) == [(1, 7), (148, 0)]
    assert stock(arc, {0: 41}, up(5, 2), up(3, 2)) == [(0, 1), (0, 4)]                                               # two R3 eat 20 of them
    # a mod only takes Endo; one in a build stays there
    assert stock(mod, {10: 1, 8: 1, 0: 5}, up(10, 7), up(0, 2)) == [(1, 4), (5, 0)] and stock(mod, {10: 1, 8: 1}, up(10, 7), equipped=1, in_use={8: 1}) == [(1, 0)]
    assert stock(galv, {10: 1, 0: 3}, up(10, 7), vitus=2293) == [(1, 3, 114)] and stock(galv, {10: 1}, up(10, 7)) == [(1, 0, 0)]
    # too many, not ready yet, and what to lower it to
    for item, ranks, qty, want in ((arc, {5: 1, 0: 148}, 99, (91, 7, 8)), (arc, {5: 1, 0: 148}, 8, (0, 7, None)), (arc, {5: 1, 0: 148}, 1, (0, 0, None)),
                                   (arc, {0: 5}, 2, (2, 0, False)), (galv, {10: 1}, 7, (0, 6, None))):
        items = {item["slug"]: {"tab": "Mods", "have": 1, "ranks": ranks}}
        r = core.compare_listings([{**up(5 if item is arc else 10, qty), "slug": item["slug"]}], {}, {}, lambda _s, rows: core.listing_stock(item, rows, items))[0]
        assert (r["extra"], r["later"], (core.lower_listing(r) or {"to": None})["to"]) == want
    assert core.stat_now({"points": [{"ts": 5, "vitus": 90}, {"ts": 9, "vitus": None}], "own_points": [{"ts": 7, "vitus": 80}]}, "vitus") == 80
    assert core.stat_now({"points": [{"ts": 5}]}, "vitus") is None


def test_numbers_hiding_and_taking_down(market):
    account, items = signed_in(market), {s: {"id": "id-" + s, "slug": s} for s in "abcde"}
    market.orders = [{"id": f"o{n}", "itemId": "id-" + s, "type": "sell", "platinum": 10, "quantity": 7, "visible": s != "c"} for n, s in enumerate("abcd")]
    change = lambda s, what, to=None, **k: core.listing_change(_listed(s, 10, qty=7, **k), what, to)
    changes = [change("a", "qty", 2), change("b", "show", False), change("c", "show", True, hidden=True), change("d", "down"), change("e", "down")]
    assert [c["was"] for c in changes] == [7, True, False, None, None]
    got = core.market_change_listings(account, changes, items)
    assert got["done"] == changes[:4] and [(c["slug"], why) for c, why in got["left"]] == [("e", "it isn't listed anymore")] and got["problem"] is None
    assert [(o["platinum"], o["quantity"], o["visible"]) for o in market.orders] == [(10, 2, True), (10, 7, False), (10, 7, True)]     # only that, nothing else
    # sold some meanwhile: left alone. Hidden already: fine as it is, nothing goes out
    market.orders[0]["quantity"] = 1
    market.asked.clear()
    got = core.market_change_listings(account, [change("a", "qty", 3), change("b", "show", False)], items)
    assert [why for _c, why in got["left"]] == ["you have 1 listed there now, not 7"] and [c["slug"] for c in got["done"]] == ["b"]
    assert [m for m, *_ in market.asked] == ["GET"]


def test_hidden_listings_are_remembered(market, monkeypatch, data_dir):
    catalogue = [{"id": "id-" + s, "slug": s, "i18n": {"en": {"name": s}}, "tags": ["mod"]} for s in "ab"]
    order = lambda n, s, visible: {"id": f"o{n}", "itemId": "id-" + s, "type": "sell", "platinum": 5, "quantity": 1, "visible": visible, "rank": 0}
    slugs = lambda key: [r["slug"] for r in core.load_my_listings()[key]]
    core.market_note_orders([order(0, "a", True), order(1, "b", False)], "tenno.", "pc", catalogue)
    assert (slugs("items"), slugs("hidden")) == (["a"], ["b"])
    # the public list doesn't have them: they stay until one is back on it, or it's somebody else's
    up = [order(0, "a", True)]
    monkeypatch.setattr(core, "wfm_user_slug", lambda user, platform: "tenno-1234")
    monkeypatch.setattr(core, "get", lambda path, platform, **k: {"data": up})
    core.fetch_my_listings("tenno.", "pc", catalogue)
    assert (slugs("items"), slugs("hidden")) == (["a"], ["b"])
    up.append(order(1, "b", True))
    core.fetch_my_listings("tenno.", "pc", catalogue)
    assert (slugs("items"), slugs("hidden")) == (["a", "b"], [])
    core.market_note_orders([order(1, "b", False)], "tenno.", "pc", catalogue)
    core.fetch_my_listings("other", "pc", catalogue)
    assert slugs("hidden") == []


KNOWN_RUNS = {"Axi A1", "Axi K14", "Meso V13", "Meso V18", "Lith R6", "Neo W2"}


@pytest.mark.parametrize("text, kind, slots, relics", [
    ("H [Meso V18 Relic] int need 3", "host", "1/4", {"Meso V18": ["Intact"]}),
    ("H[Lith R6 Relic] rad 3/4", "host", "3/4", {"Lith R6": ["Radiant"]}),
    ("H [Meso V13 Relic] [Meso V18 Relic] rad 2/4", "host", "2/4", {"Meso V13": ["Radiant"], "Meso V18": ["Radiant"]}),
    ("h lith r6 rad / axi a1 k14 int", "host", None, {"Lith R6": ["Radiant"], "Axi A1": ["Intact"], "Axi K14": ["Intact"]}),
    ("lf [Axi K14 Relic]", "looks", None, {"Axi K14": None}),
    ("Lf axi k14 and neo w2 raad", "looks", None, {"Axi K14": ["Radiant"], "Neo W2": ["Radiant"]}),
    ("LF 2 more [Axi A1 Relic]", "host", "2/4", {"Axi A1": None}),
    ("lf1m axi a1 radshare", "host", "3/4", {"Axi A1": ["Radiant"]}),
    ("h axi a1 rad last spot", "host", "3/4", {"Axi A1": ["Radiant"]}),
    ("can someone open axi a1", "looks", None, {"Axi A1": None}),
    ("H axi rad 2/4", "host", "2/4", {"any Axi": ["Radiant"]}),
    ("H Icebind 1/6", "host", "1/6", {}),
    ("5\\6 icebind", "host", "5/6", {}),
    ("H axi z99", "host", None, {}),
    ("lf/h [Axi K14 Relic] rad", "either", None, {"Axi K14": ["Radiant"]}),
    ("LF/H icebind", "either", None, {}),
    ("lf omnia fissure", "looks", None, {}),
    ("[Axi K14 Relic] int", "host", None, {"Axi K14": ["Intact"]}),
    ("[Axi K14 Relic] rad share", "host", None, {"Axi K14": ["Radiant"]}),
    ("int share [Axi K14 Relic]", "host", None, {"Axi K14": ["Intact"]}),
    ("intshare axi k14 1/4", "host", "1/4", {"Axi K14": ["Intact"]}),
    ("h [Axi K14 Relic] 2/4 int", "host", "2/4", {"Axi K14": ["Intact"]}),
    ("Lf/h [Axi K14 Relic] rad.", "either", None, {"Axi K14": ["Radiant"]}),
    ("H [Axi Q77 Relic] int", "host", None, {"Axi Q77": ["Intact"]}),
    ("lf doing bounties on fornax", "looks", None, {}),
    ("i need the zone 2 more times. anyone want to help", "looks", None, {}),
])
def test_group_message(text, kind, slots, relics):
    g = core.group_message(text, KNOWN_RUNS)
    assert (g["kind"], g["slots"]) == (kind, slots)
    assert {r["relic"] or f"any {r['traces']}": r["refinements"] for r in g["runs"]} == relics


def test_group_message_leaves_out_the_rest():
    for text in ("wts [Axi A1 Relic] 10p", "how do i get axi a1", "wth is icebind", "H", "w/ dragonah", "[Ren Hypercore]", "looking for a clan",
                 "any good normal missions?", ""):
        assert core.group_message(text, KNOWN_RUNS) is None, text
    assert [(g["kind"], g["slots"], g["full"]) for g in (core.group_message(t, KNOWN_RUNS) for t in ("full", "3/6", "4/4", "3\\6"))] == \
        [(None, None, True), (None, "3/6", False), (None, "4/4", True), (None, "3/6", False)]
    t0 = time.monotonic()
    core.group_message("h " + "[Axi A1 Relic] " * 200 + "x" * 5000, KNOWN_RUNS)
    assert time.monotonic() - t0 < 1                                                  # nothing in it freezes on a long one


def test_other_groups_by_word():
    assert core.has_word("LF ice bind", "kuva, Icebind") and core.has_word("anything", " ") and not core.has_word("LF icebind", "bounty")


def test_recruiting_chat_only_on_its_tab(monkeypatch):
    class Reader:
        says, tab = "recruit", ""

        def read_tab(self, *area):
            return self.says

        def read_chat(self, *area):
            return [(20, "[13:00] Ann\x01 : H [Axi A1 Relic] rad 2/4", 300)]
    r = Reader()
    assert core.look_at_recruiting(r, (0, 0, 500, 300)) == [("13:00", "Ann", "H [Axi A1 Relic] rad 2/4")]
    r.says = "trade"
    assert core.look_at_recruiting(r, (0, 0, 500, 300)) is None
    r.says = "recruit"
    book = core.BuyerBook([], {"Axi A1": {}})
    assert core.look_at_chat(r, (0, 0, 500, 300), book) == ([], [], []) and r.recruit == [("13:00", "Ann", "H [Axi A1 Relic] rad 2/4")]
    r.says = "trade"
    core.look_at_chat(r, (0, 0, 500, 300), book)
    assert r.recruit is None


def test_recruiting_chat_of_another_size(monkeypatch):
    """Windows' reader: the box you type in says which tab it is."""
    class Reader:
        lines = ["[13:00] Ann : H [Axi A1 Relic] rad 2/4", "SEND MESSAGE TO RECRUITING"]

        def read_tab(self, *area):
            return ""

        def read(self, *area, passes=None):
            return self.lines
    r = Reader()
    got = core.look_at_recruiting(r, (0, 0, 500, 300))
    assert got and got[0][:2] == ("13:00", "Ann") and "Axi A1" in got[0][2]
    r.lines = r.lines[:1] + ["SEND MESSAGE TO TRADING"]
    assert core.look_at_recruiting(r, (0, 0, 500, 300)) is None


# ---------- what Varzia sells next, in WTB lists ----------

def test_relics_count_less_when_varzia_sells_whats_in_them_next(monkeypatch):
    # d, Dec 24: "i dont want the upcoming varzia to tank the destreza, atlas, and limbo too much"
    cat, index, contents, cache = _chat_setup()
    now = time.time()
    rows = lambda: core.chat_rows(core.chat_candidates("Relics with a part worth", cat, index, contents), cache, "sell", 40)
    assert [(r["name"], r["price"], r["soon"]) for r in rows()] == [("Axi A1 Relic", 50, False), ("Lith G1 Relic", 42, False)]
    monkeypatch.setattr(core, "_resurgence", {"refs": [], "until": now + 14 * core.DAY, "later": [[now + 42 * core.DAY, ["ash"]]]})
    got = rows()
    assert [(r["name"], r["price"], r["soon"], round(r["counts"], 1)) for r in got] == [("Axi A1 Relic", 50, True, 45.0), ("Lith G1 Relic", 42, False, 42.0)]
    cache["ash_prime_systems_blueprint"]["sell"] = 44                                # 10% less is under the 42p one: later in the list, but still in it
    assert [(r["name"], r["price"]) for r in rows()] == [("Lith G1 Relic", 42), ("Axi A1 Relic", 44)]
    # what to pay for one goes along, by the same 10%
    r = {"price": 50, "ev_intact": 5.0, "ev_radiant": 9.0}
    assert core.relic_pay(r) == core.max_pay(50, 5.0, 9.0) and core.relic_pay({**r, "buy": (45, 4.5, 8.1)}) == core.max_pay(45, 4.5, 8.1) < core.relic_pay(r)


# ---------- Search everything ----------

def test_search_everything_finds_any_name():
    cat = [mk_item(s, n, t) for s, n, t in (("wisp_prime_set", "Wisp Prime Set", ["prime", "set", "warframe"]), ("wisp_prime_neuroptics_blueprint",
           "Wisp Prime Neuroptics Blueprint", ["prime", "warframe", "component"]), ("primed_flow", "Primed Flow", ["mod"]), ("flow", "Flow", ["mod"]),
           ("energy_overflow", "Energy Overflow", ["mod"]), ("axi_c6_relic", "Axi C6 Relic", ["relic"]), ("hunters_command", "Hunter's Command", ["mod"]))]
    things = core.everything(cat, {"Axi C6": {}, "Neo C6": {}, "Axi C16": {}})
    assert ("Axi C6", "Relics", None) in things and not any("Relic" in n for n, _page, slug in things if slug)
    find = lambda text, have=(): [n for n, *_ in core.find_everything(text, things, have)]
    assert find("wisp") == ["Wisp Prime Set", "Wisp Prime Neuroptics Blueprint"] and find("NEURO wisp") == ["Wisp Prime Neuroptics Blueprint"]
    assert find("flow") == ["Flow", "Primed Flow", "Energy Overflow"]                # the exact one, then where a word starts with it
    assert find("axi c6") == ["Axi C6"] and find("c6") == ["Axi C6", "Neo C6"] and find("c6", {"Neo C6"}) == ["Neo C6", "Axi C6"]
    assert find("hunters") == ["Hunter's Command"] == find("hunter's") and find("") == find("  ") == find("zzz") == []
    assert len(core.find_everything("i", things, limit=2)) == 2
    assert {n: page for n, page, _s in things if "Wisp" in n} == {"Wisp Prime Set": "Sets", "Wisp Prime Neuroptics Blueprint": "Prime Parts"}


def test_search_everything_finds_the_relics_with_a_part():
    contents = {"Neo A17": {"Intact": {"Kullervo Prime Blueprint": 25.33, "Afentis Prime Blueprint": 11}}, "Lith A14": {"Intact": {"Kullervo Prime Chassis Blueprint": 11}},
                "Axi K14": {"Intact": {"Kullervo Prime Neuroptics Blueprint": 2}}, "Axi C6": {"Intact": {"Ash Prime Blueprint": 11}}, "Axi E1": {}}
    find = lambda text, have=(): [relic for relic, _parts in core.relics_with(text, contents, have)]
    assert find("kullervo") == find("Kullervo Prime set") == ["Lith A14", "Neo A17", "Axi K14"]
    assert find("kullervo", {"Axi K14"}) == ["Axi K14", "Lith A14", "Neo A17"]       # yours first
    assert core.relics_with("neuro kullervo", contents) == [("Axi K14", ["Kullervo Prime Neuroptics Blueprint"])]
    assert find("axi kullervo") == ["Axi K14"] and find("axi c6") == find("set") == find("ku") == find("") == []


def test_search_everything_knows_words_like_varzia():
    # d, Dec 26: "Support searches like “varzia” and other things"
    ask = lambda text: (g := core.find_group(text)) and (g["group"], g["kinds"], g["when"], g["mine"], g["words"])
    assert ask("varzia") == ask("Varz") == ask("aya") == ask("regal aya") == ask("prime resurgence") == ask("what does varzia sell") == ("varzia", set(), "", False, [])
    assert ask("varzia next") == ("varzia", set(), "next", False, []) and ask("varzia relics now") == ("varzia", {"Relics"}, "now", False, [])
    assert ask("my vaulted sets") == ("vaulted", {"Sets"}, "", True, []) and ask("not vaulted parts") == ask("unvaulted part") == ("unvaulted", {"Prime Parts"}, "", False, [])
    assert ask("axi varzia sevagoth") == ("varzia", set(), "", False, ["axi", "sevagoth"]) and ask("void trader")[0] == ask("baro")[0] == "baro"
    assert ask("ducats")[0] == ask("ducanator")[0] == "ducats" and ask("loid")[0] == "vosfor" and ask("next baro") == ("baro", set(), "", False, ["next"])
    for text in ("", "var", "wisp neuro", "axi c6", "regal", "void", "prime", "not"):              # an item's name, or too short to tell
        assert core.find_group(text) is None, text


def test_search_everything_finds_what_varzia_sells_and_whats_vaulted(monkeypatch):
    now = time.time()
    monkeypatch.setattr(core, "_resurgence", {"refs": ["/x"], "until": now + 14 * core.DAY, "later": [[now + 42 * core.DAY, ["ash"]]]})
    thing = lambda name, page: (name, page, None if page == "Relics" else name.lower().replace(" ", "_"))
    things = [thing(*t) for t in (("Axi H1", "Relics"), ("Lith H2", "Relics"), ("Lith W1", "Relics"), ("Hydroid Prime Set", "Sets"), ("Hydroid Prime Systems", "Prime Parts"),
                                  ("Ash Prime Set", "Sets"), ("Ash Prime Systems", "Prime Parts"), ("Wisp Prime Set", "Sets"), ("Gauss Prime Set", "Sets"), ("Flow", "Mods"))]
    vaulted = {"axi h1": core.RESURGENCE, "lith h2": core.RESURGENCE, "lith w1": False, "hydroid_prime_set": core.RESURGENCE, "hydroid_prime_systems": core.RESURGENCE,
               "ash_prime_set": True, "ash_prime_systems": True, "wisp_prime_set": False, "gauss_prime_set": True}
    contents = {"Axi H1": {"Intact": {"Hydroid Prime Systems": 2}}, "Lith H2": {"Intact": {"Forma Blueprint": 11}}, "Lith W1": {"Intact": {"Wisp Prime Blueprint": 2}}}
    rows = core.varzia_things(things, vaulted, ["Lith H2", "Axi H1"])
    until, start = core.resurgence_until_text(), core.short_day(core.varzia_next()["from"])
    assert [(r["thing"][0], r["when"]) for r in rows] == [("Lith H2", "now"), ("Axi H1", "now"), ("Hydroid Prime Set", "now"), ("Hydroid Prime Systems", "now"),
                                                          ("Ash Prime Set", "next"), ("Ash Prime Systems", "next")]
    assert rows[0]["why"] == f"Varzia has it until {until}" and rows[-1]["why"] == f"Varzia sells it from {start}"
    find = lambda text, rows, have=(): [r["thing"][0] for r, _parts in core.in_group(core.find_group(text), rows, contents, have)]
    assert find("varzia", rows) == ["Lith H2", "Axi H1", "Hydroid Prime Set", "Ash Prime Set"]                    # parts only when you ask for them
    assert find("varzia parts", rows) == ["Hydroid Prime Systems", "Ash Prime Systems"] and find("varzia next", rows) == ["Ash Prime Set"]
    assert find("varzia hydroid", rows) == ["Axi H1", "Hydroid Prime Set", "Hydroid Prime Systems"] and find("varzia wisp", rows) == []
    assert core.in_group(core.find_group("varzia hydroid"), rows, contents)[0][1] == ["Hydroid Prime Systems"]
    assert find("my varzia sets", rows, {"ash_prime_set"}) == ["Ash Prime Set"]
    # vaulted: what Varzia sells is too (d, Dec 26), yours first
    rows = core.vaulted_things(things, vaulted, True, {"gauss_prime_set"})
    assert find("vaulted", rows) == ["Gauss Prime Set", "Ash Prime Set", "Hydroid Prime Set", "Lith H2", "Axi H1"] and find("vaulted flow", rows) == []
    assert {r["thing"][0]: r["why"] for r in rows}["Hydroid Prime Set"] == f"Varzia has it until {until}" and rows[0]["why"] == ""
    assert find("unvaulted", core.vaulted_things(things, vaulted, False)) == ["Wisp Prime Set", "Lith W1"]


# ---------- listing several, and sales that never came off ----------

def test_what_could_be_listed_too(data_dir):
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    price = lambda p, n=50, **k: {"steady": p, "n_steady": n, "ts_steady": time.time(), "split": True, **k}
    cache = {"kronen_prime_set": price(100), "kronen_prime_blade": price(20), "kronen_prime_handle": price(10), "aeolak_barrel_blueprint": price(12),
             "serration": price(20, max={"steady": 46, "n_steady": 30}, max_rank=10), "ayatan_anasa_sculpture": price(30)}
    names = lambda up=(), least=0: [(r["slug"], r["of"], r["own"]) for r in core.not_listed(items, cache, up, INV_CATALOGUE, least)]
    assert names() == [("kronen_prime_set", {}, 2), ("serration", {"rank": 0}, 300)]                   # (its R10 one is in a build, the set's parts are in the set)
    assert names(least=50) == [("kronen_prime_set", {}, 2)]
    assert names([{"slug": "serration"}]) == [("kronen_prime_set", {}, 2)]                             # up already, at whatever rank
    assert names([{"slug": "kronen_prime_set"}]) == [("serration", {"rank": 0}, 300)]                  # (nor its parts)
    cache["kronen_prime_set"]["n_steady"] = core.MANY_SOLD - 1                                         # hardly ever sells: its price says little
    assert "kronen_prime_set" not in [s for s, *_ in names()]


def test_listing_several_at_once(market):
    account = signed_in(market)
    items = {s: {"id": "id-" + s, "slug": s} for s in "abcd"}
    want = lambda s, to=9: {"slug": s, "of": {}, "what": "new", "to": to, "qty": 1}
    market.orders = [{"id": "o0", "itemId": "id-b", "type": "sell", "platinum": 5, "quantity": 1, "visible": False}]
    seen = []
    got = core.market_list_several(account, [want("a"), want("b"), want("x"), want("c")], items, progress=lambda d, n: seen.append((d, n)))
    assert [c["slug"] for c in got["done"]] == ["a", "c"] and [(c["slug"], why) for c, why in got["left"]] == [
        ("b", "it's listed already"), ("x", "warframe.market doesn't have it")] and got["problem"] is None and seen[-1] == (4, 4)
    assert [b["platinum"] for b in market.bodies("POST", "/v2/order")] == [9, 9] and market.orders[0]["platinum"] == 5
    # no more room for listings: it stops there instead of trying every other one
    market.orders, refused = [], []

    def full(*a):
        refused.append(1)
        raise core.MarketError("refused", "warframe.market wouldn't list this: exceeded order limit.", 400)
    real, core.market_list_item = core.market_list_item, full
    try:
        got = core.market_list_several(account, [want("a"), want("b")], items)
    finally:
        core.market_list_item = real
    assert got["done"] == [] and "limit" in str(got["problem"]) and len(refused) == 1


def test_listing_what_you_picked(data_dir):
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    price = lambda p, n=50, **k: {"steady": p, "n_steady": n, "ts_steady": time.time(), "split": True, **k}
    cache = {"kronen_prime_set": price(100), "serration": price(20, max={"steady": 46, "n_steady": 30}, max_rank=10)}
    up = [{"slug": "serration", "rank": 0, "price": 18, "qty": 5, "hidden": True}]
    relic = {"slug": "axi_a1_relic", "tags": ["relic"], "i18n": {"en": {"name": "Axi A1 Relic"}}, "subtypes": ["intact", "exceptional", "flawless", "radiant"]}
    rows, no = core.picked_to_list([items[s] for s in ("kronen_prime_set", "serration", "kronen_prime_handle", "ayatan_anasa_sculpture", "aeolak_set")],
                                   [(relic, {"Intact": 9, "Radiant": 2})], cache, up,
                                   {"axi_a1_relic subtype=intact": (11, 900), "ayatan_anasa_sculpture amberStars=2": (30, 80)})
    got = {(r["name"], *(r["of"] or {}).values()): (r["own"], r["usual"], r["tick"], bool(r["listed"])) for r in rows}
    assert got["Kronen Prime Set",] == (2, 100, True, False) and got["Kronen Prime Handle",][1] is None      # no steady price: still in there
    assert got["Serration", 0] == (300, 20, True, True)                              # hidden, but it's up
    assert got["Axi A1", "intact"] == (9, 11, True, False) and got["Axi A1", "radiant"] == (2, None, False, False)
    assert no == ["Aeolak Set"]
    # which stars are in the Ayatans? you pick it, each with its own price (d, Dec 25, about listing them one at a time: "isn't that similar to a mod's rank?")
    ayatan = next(r for r in rows if r["slug"] == "ayatan_anasa_sculpture")
    assert ayatan["of"] is None and ayatan["usual"] is None and ayatan["own"] == 2
    assert [(c["of"], c["usual"]) for c in ayatan["choices"]] == [({"amberStars": 2}, 30), ({"amberStars": 0}, None), ({"amberStars": 1}, None)]
    # only Radiant ones: those are ticked
    rows, no = core.picked_to_list([], [(relic, {"Radiant": 2})], cache, [])
    assert [(r["of"], r["tick"]) for r in rows] == [({"subtype": "radiant"}, True)] and no == []
    # rivens start at the trash price, and a good one isn't ticked by itself
    riven = lambda **k: {"name": "Sobek Crita", "weapon": "Sobek", "low": {"low": 29}, "equipped": False, **k}
    rows = core.picked_rivens_to_list([riven(rate="Trash"), riven(rate="God"), riven(equipped=True), riven(price=500), riven(low=None)])
    assert [(r["usual"], r["tick"], bool(r["listed"])) for r in rows] == [(29, True, False), (29, False, False), (29, False, False), (29, True, True), (None, True, False)]
    assert len({r["slug"] for r in rows}) == 5


def test_a_part_isnt_listed_by_itself_and_in_a_set(data_dir):
    items = {"ash_set": {"parts": [{"slug": "ash_bp", "need": 1}, {"slug": "ash_blade", "need": 2}]}, "ash_bp": {"have": 3}, "ash_blade": {"have": 4}, "serration": {"have": 9}}
    row = lambda slug, spare, up=None: {"slug": slug, "spare": spare, "listed": up and {"qty": up}}
    left = lambda rows, up=(): [(r["slug"], r["spare"]) for r in core.leave_for_sets(rows, items, up)]
    parts = [row("ash_bp", 3), row("ash_blade", 4), row("serration", 5)]
    assert left(parts) == [("ash_bp", 3), ("ash_blade", 4), ("serration", 5)]                                          # no set in there: all of them
    assert left([row("ash_set", 2), *parts]) == [("ash_set", 2), ("ash_bp", 1), ("serration", 5)]
    assert left(parts, [{"slug": "ash_set", "qty": 1}]) == [("ash_bp", 2), ("ash_blade", 2), ("serration", 5)]          # the set is up already
    # up as 1 set, whatever you could spare; a part that's up itself stays as it is
    assert left([row("ash_set", 2, up=1), row("ash_bp", 3), row("ash_blade", 4, up=4)], [{"slug": "ash_set", "qty": 1}, {"slug": "ash_blade", "qty": 4}]) == [
        ("ash_set", 2), ("ash_bp", 2), ("ash_blade", 4)]


def test_the_small_graph_on_today():
    points = [(1000 - d, 10 + d % 3, 5) for d in range(500, 0, -1)]
    line = core._year_line(points, 40, 1000)
    assert line[-1] == (0, 40) and line[0][0] == 52 * 7 + 3 and len(line) == 54 and {p for _d, p in line[:-1]} == {11}
    assert core._year_line([(999, 12, 1)], 13, 1000) == [(3, 12), (0, 13)]


def test_what_relics_go_for_by_refinement(data_dir, monkeypatch):
    now = core._day_of("2026-12-24") * core.DAY + 5000
    monkeypatch.setattr(core.time, "time", lambda: now)
    axi, lith, meso = ({"id": i, "slug": f"{i}_relic", "subtypes": ["intact", "radiant"]} for i in ("axi", "lith", "meso"))
    orta = {"id": "orta", "slug": "orta", "maxAmberStars": 1, "maxCyanStars": 3}
    assert core.kind_steady([axi]) == {}                                             # no daily file yet
    open(core.DAILY_DB, "w").close()
    sales = {"axi": [("2026-12-2" + str(d), "intact", 10 + d, 50) for d in range(4)] + [("2026-12-23", "radiant", 40, 1)],
             "lith": [("2026-12-01", "intact", 5, 3), ("2026-12-10", "intact", 7, 3)], "meso": [("2026-12-01", "intact", 5, 1)],
             "orta": [("2026-12-2" + str(d), stars, p, 60) for d in range(4) for stars, p in (((1, 3), 5), ((None, None), 2))]}

    class Db:
        def execute(self, *a):
            return self

        def fetchone(self):
            return (core._day_of("2026-12-23"),)

        def close(self):
            pass
    monkeypatch.setattr(core.sqlite3, "connect", lambda *a, **k: Db())
    monkeypatch.setattr(core, "_daily_sales", lambda db, item, since: [
        {"datetime": day + "T00:00:00.000+00:00", "median": p, "volume": n, **({"subtype": ref} if isinstance(ref, str) else dict(zip(("amber_stars", "cyan_stars"), ref)))}
        for day, ref, p, n in sales[item]])
    got = core.kind_steady([axi, lith, meso, orta])
    axi_i, lith_i, full, empty = "axi_relic subtype=intact", "lith_relic subtype=intact", "orta amberStars=1 cyanStars=3", "orta amberStars=0 cyanStars=0"
    assert set(got) == {axi_i, lith_i, full, empty}                                  # (one sale says nothing)
    assert 11 <= got[axi_i][0] <= 12 and got[axi_i][1] == 200 and got[lith_i][1] == 0 and (got[full][0], got[empty][0]) == (5, 2)
    now += 30 * core.DAY
    assert core.kind_steady([axi]) == {}                                             # a file that old


def test_which_kinds_you_have(data_dir):
    # d, Dec 25: sizes and stars are "similar to a mod's rank"
    fish = "/Lotus/Types/Items/Fish/"
    item = lambda slug, ref, **k: {**_cat(slug, slug.title(), ref, []), **k}
    cat = [item("khut", fish + "Eidolon/DayCommonFishBItem", subtypes=["small", "medium", "large"]),
           item("tink", fish + "Solaris/CoolFishAItem", subtypes=["basic", "adorned", "magnificent"]),
           item("orta", "/F/Orta", maxAmberStars=1, maxCyanStars=3), item("ayr", "/F/Ayr", maxCyanStars=3),
           item("cinta", "/R/CintaGripBlueprint", subtypes=["crafted", "blueprint"]),
           item("rifle_riven_mod_veiled", "/Lotus/Upgrades/Mods/Randomized/LotusRifleRandomModRare", subtypes=["unrevealed", "revealed"])]
    assert core.listing_kinds(cat[2])[:3] == [{"amberStars": 1, "cyanStars": 3}, {"amberStars": 0, "cyanStars": 0}, {"amberStars": 0, "cyanStars": 3}]
    assert core.listing_kinds({"subtypes": ["regular", "atragraph"]}) == core.listing_kinds({"subtypes": ["small"]}) == core.listing_kinds({}) == []
    inv = {"MiscItems": [{"ItemType": fish + p, "ItemCount": n} for p, n in (("Eidolon/DayCommonFishBItem", 6), ("Eidolon/DayCommonFishBItemLarge", 2),
                                                                           ("Solaris/CoolFishAMediumItem", 3), ("Solaris/CoolFishALargeItem", 1))],
           "Recipes": [{"ItemType": "/R/CintaGripBlueprint", "ItemCount": 1}],
           "FusionTreasures": [{"ItemType": "/F/Orta", "ItemCount": 380}, {"ItemType": "/F/Orta", "ItemCount": 5, "Sockets": 15},
                               {"ItemType": "/F/Orta", "ItemCount": 1, "Sockets": 6}, {"ItemType": "/F/Ayr", "ItemCount": 4, "Sockets": 3}],
           "RawUpgrades": [{"ItemType": "/Lotus/Upgrades/Mods/Randomized/RawRifleRandomMod", "ItemCount": 29}],
           "Upgrades": [{"ItemType": "/Lotus/Upgrades/Mods/Randomized/LotusRifleRandomModRare", "UpgradeFingerprint": '{"challenge":{}}'}]}
    core.save_my_items(core.inventory_items(inv, cat), 1)
    got = core.load_my_items(cat)[0]
    kinds = {slug: {tuple(of.values()): n for of, n in r["kinds"]} for slug, r in got.items()}
    assert kinds == {"khut": {("small",): 6, ("large",): 2}, "tink": {("adorned",): 3, ("magnificent",): 1}, "cinta": {("blueprint",): 1}, "ayr": {(2,): 4},
                     "orta": {(0, 0): 380, (1, 3): 5}, "rifle_riven_mod_veiled": {("unrevealed",): 29, ("revealed",): 1}}
    assert got["khut"]["have"] == 8 and got["orta"]["have"] == 386                   # (one is half full: its colors aren't known)
    rows, _none = core.picked_to_list([got["orta"], got["khut"]], [], {}, [{"slug": "orta", "of": {"amberStars": 1, "cyanStars": 3}}])
    assert [(r["of"] and tuple(r["of"].values()), r["own"], bool(r["listed"])) for r in rows] == [
        ((0, 0), 380, False), ((1, 3), 5, True), (None, 1, False), (("small",), 6, False), (("large",), 2, False)]
    assert {tuple(c["of"].values()) for c in rows[2]["choices"]} == {(a, c) for a in (0, 1) for c in range(4)} - {(0, 0), (1, 3)}
    # an inventory without the stars in it
    for m in inv["FusionTreasures"]:
        m.pop("Sockets", None)
    assert "kinds" not in core.inventory_items(inv, cat)["orta"]


def test_listing_several_rivens(market, monkeypatch):
    account = signed_in(market)
    weapons, up, sent = [{"slug": "sobek"}], [], []
    monkeypatch.setattr(core, "market_riven_weapons", lambda platform="pc": weapons)
    monkeypatch.setattr(core, "market_rivens", lambda account, platform="pc": up)
    monkeypatch.setattr(core, "market_riven", lambda r, w: r["name"])
    monkeypatch.setattr(core, "market_riven_of", lambda up, r: r if r == "two" else None)
    monkeypatch.setattr(core, "market_list_riven", lambda account, r, price, platform="pc": sent.append((r, price)) or ({}, r != "three"))
    want = [{"slug": n, "of": {}, "what": "new", "to": 30, "qty": 1, "riven": {"name": n}} for n in ("one", "two", "three")]
    got = core.market_list_rivens(account, want)
    assert sent == [("one", 30), ("three", 30)] and [c["slug"] for c in got["done"]] == ["one"] and got["problem"] is None
    assert [why[:14] for _c, why in got["left"]] == ["it's listed al", "it's up alread"]

    def down(*a):
        raise core.MarketError("offline", "Couldn't reach warframe.market.")
    monkeypatch.setattr(core, "market_rivens", down)
    assert core.market_list_rivens(account, want)["problem"] is not None and len(sent) == 2


def test_what_was_up_from_one_look_to_the_next(monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(core.time, "time", lambda: now)
    row = lambda qty, updated=now - 5000: [{"id": "o1", "qty": qty, "updated": updated}, {"qty": 1}]
    seen = core._seen_orders({}, row(5))
    assert seen == {"o1": {"qty": 5, "since": now - 5000, "down": 0, "drop": 0}}
    assert core._seen_orders({"seen": seen}, row(5, now - 100)) == seen                                # (only its price changed)
    less = core._seen_orders({"seen": seen}, row(3, now - 100))
    assert less == {"o1": {"qty": 3, "since": now - 5000, "down": 2, "drop": now - 100}}
    assert core._seen_orders({"seen": less}, row(4, now - 50))["o1"] == {"qty": 4, "since": now - 50, "down": 0, "drop": 0}
    assert core._seen_orders({"seen": less}, []) == {}


def test_sales_that_never_came_off_your_listings(data_dir, monkeypatch):
    # d, Dec 24: "alecaframe already does this automatically. sometimes I don't have it open though and it misses it, it would be nice for reliquary
    # to go through and make sure it was all accounted for"
    now = time.time()
    hour = lambda n: now - n * 3600

    class Rater:
        sets = {"kronen_prime_set": ("Kronen Prime Set", {"kronen_prime_blade": 2, "kronen_prime_handle": 2})}
    monkeypatch.setattr(core, "sold_in", lambda t, rater: t["sold"])
    sale = lambda when, slug, n=1, rank=None: {"ts": when, "user": "Buyer", "sold": [(slug, rank, n)]}
    row = lambda n, slug, qty, **of: {"id": f"o{n}", "slug": slug, "name": slug, "price": 10, "qty": qty, "rank": of.get("rank"), "of": of, "per": 1}
    saved = {"ts": now, "items": [row(1, "serration", 5, rank=0), row(2, "arcane", 1, rank=5)], "hidden": [row(3, "kronen_prime_blade", 6)],
             "seen": {f"o{n}": {"qty": q, "since": hour(100), "down": 0, "drop": 0} for n, q in ((1, 5), (2, 1), (3, 6))}}
    def sales(*trades, **k):
        rows = {r["id"]: r["slug"] for r in [*k.get("items", saved["items"]), *saved["hidden"]]}
        got = core.listing_sales({**saved, **k}, trades, Rater())
        return [(rows[i], s["gone"]) for i, s in got.items() if s["gone"]]
    assert sales() == [] and sales(sale(hour(2), "serration", 2, 0)) == [("serration", 2)]
    assert sales(sale(hour(2), "serration", 1, 10)) == []                                              # another rank than the one you list
    assert sales(sale(hour(2), "arcane", 1)) == [("arcane", 1)]                                        # (nobody said which rank)
    assert sales(sale(hour(101), "serration", 1, 0)) == [] == sales(sale(now - 5, "serration", 1, 0))      # before you listed it, after the last look
    assert core.listing_sales(saved, [sale(now - 5, "serration", 2, 0)], Rater())["o1"] == {"sold": [], "gone": 0, "late": 2, "fine": None}
    assert sales(sale(hour(2), "kronen_prime_set")) == [("kronen_prime_blade", 2)]                     # the whole set sold, and you list a part of it
    # AlecaFrame took some off: only the rest is missing
    took = {"seen": {**saved["seen"], "o1": {"qty": 5, "since": hour(100), "down": 1, "drop": hour(3)}}}
    assert sales(sale(hour(4), "serration", 1, 0), **took) == [] and sales(sale(hour(4), "serration", 1, 0), sale(hour(2), "serration", 1, 0), **took) == [
        ("serration", 1)]
    assert sales(sale(hour(3), "kronen_prime_blade", 9)) == [("kronen_prime_blade", 6)]                 # no more than what's listed


def test_missed_sales_are_what_you_have_more_up_of_than_you_own(data_dir):
    # d, Dec 25: "for the missed sales, this should only show things that are listed more than I own. Highlight the things that i have 0 of that are
    # still listed. galvanized mods should not be included since I can easily buy these"
    now = time.time()

    def row(slug, qty, own, rank_up=0, **more):
        short = 0 if own is None or more.get("hidden") else max(0, qty - own)
        buy = 0 if slug.startswith("galvanized_") and own is not None else None
        return {"id": f"o_{slug}", "slug": slug, "name": slug, "price": 10, "qty": qty, "of": {}, "per": 1, "own": own, "rank_up": rank_up, "buy": buy,
                "extra": 0 if buy is not None else max(0, short - rank_up), **more}
    sold = lambda gone=1, late=0, fine=None, when=now - 5000: {"sold": [(when, "Buyer", gone)] if gone else [], "gone": gone, "late": late, "fine": fine}
    missed = lambda rows, sales={}: [(r["slug"], r["gone"], r["to"], r["none"]) for r in core.missed_sales(rows, {f"o_{k}": v for k, v in sales.items()})]
    assert missed([row("a", 3, 3), row("b", 2, 9)], {"a": sold(2), "b": sold()}) == []                 # sold some, but there's enough left
    assert missed([row("a", 3, 1), row("b", 2, 0), row("c", 5, 0, 2)], {"a": sold(1)}) == [("b", 0, 0, True), ("a", 1, 1, False), ("c", 0, 2, False)]
    assert missed([row("a", 3, 1), row("b", 3, 1), row("c", 1, 0), row("d", 1, 0)], {"b": sold(), "d": sold()}) == [
        ("d", 1, 0, True), ("c", 0, 0, True), ("b", 1, 1, False), ("a", 0, 1, False)]                  # none left first, then the last ones sold
    assert missed([row("galvanized_hell", 7, 1), row("c", 5, 0, hidden=True)], {"galvanized_hell": sold(3), "c": sold(3)}) == []
    assert missed([row("a", 12, 8, per=6)]) == [("a", 0, 6, False)] and missed([row("a", 12, 3, per=6)]) == [("a", 0, 0, False)]       # sold 6 at a time
    # it sold after your listings were loaded: AlecaFrame lowers it, or it's a missed one the next time they're loaded
    assert missed([row("a", 3, 2)], {"a": sold(0, late=1)}) == [] and missed([row("a", 3, 1)], {"a": sold(0, late=1)}) == [("a", 0, 1, False)]
    # it isn't known what you own: what sold and never came off
    assert missed([row("a", 3, None), row("b", 2, None), row("galvanized_hell", 7, None)], {"a": sold(2), "galvanized_hell": sold(3)}) == [("a", 2, 1, False)]
    got = core.missed_sales([row("a", 3, 1), row("b", 2, 0)], {})
    down, less = core.sold_change(got[0]), core.sold_change(got[1])
    assert (down["what"], down["to"], down["was"]) == ("down", None, 2) and (less["what"], less["to"], less["was"]) == ("qty", 1, 3)
    # "Leave them listed": they're fine until you have fewer, or put more up
    seen = {f"o_{k}": {"qty": q, "since": now - 9000, "down": 0, "drop": 0} for k, q in (("a", 3), ("b", 2))}
    core._write_json(core.LISTINGS_FILE, {"ts": now, "items": [], "seen": seen})
    core.settle_sales([row("a", 3, 1)])
    kept = core.load_my_listings()["seen"]
    assert kept["o_a"]["fine"] == 1 and kept["o_a"]["since"] >= now and kept["o_b"] == seen["o_b"]
    assert missed([row("a", 3, 1)], {"a": sold(0, fine=1)}) == [] == missed([row("a", 3, 2)], {"a": sold(0, fine=1)})
    assert missed([row("a", 3, 0)], {"a": sold(0, fine=1)}) == [("a", 0, 0, True)]
    up = lambda qty: core._seen_orders({"seen": kept}, [{"id": "o_a", "qty": qty, "updated": now}])["o_a"].get("fine")
    assert (up(3), up(2), up(4)) == (1, 1, None)


def test_a_listing_that_changed_isnt_taken_down(market):
    account = signed_in(market)
    market.orders = [{"id": "o0", "itemId": "id-a", "type": "sell", "platinum": 5, "quantity": 4, "visible": True}]
    change = {"slug": "a", "of": {}, "what": "down", "to": None, "was": 1}
    got = core.market_change_listings(account, [change], {"a": {"id": "id-a", "slug": "a"}})
    assert got["done"] == [] and got["left"] == [(change, "you have 4 listed there now, not 1")] and len(market.orders) == 1
    assert core.market_change_listings(account, [{**change, "was": 4}], {"a": {"id": "id-a", "slug": "a"}})["done"] and market.orders == []


def test_marking_as_sold(market):
    """d, Jan 1: "add a + and - button to mark as sold"."""
    account, items = signed_in(market), {"a": {"id": "id-a", "slug": "a"}}
    market.orders = [{"id": "o0", "itemId": "id-a", "type": "sell", "platinum": 5, "quantity": 3, "visible": True}]
    row = lambda qty: {"slug": "a", "of": {}, "price": 5, "qty": qty}
    change = lambda qty, n: core.market_change_listings(account, [core.listing_change(row(qty), "sold", n)], items)
    assert change(3, 1)["done"] and market.orders[0]["quantity"] == 2 and market.asked[-1] == ("POST", "/v2/order/o0/close", {"quantity": 1})
    n = len(market.asked)
    got = change(3, 1)                                                               # somebody else, like AlecaFrame, lowered it already
    assert not got["done"] and "could be marked already" in got["left"][0][1] and len(market.asked) == n + 1
    assert change(2, 3)["left"] and market.orders[0]["quantity"] == 2                # (more than there are)
    market.fail["POST", "/v2/order/o0/close"] = "lost"                               # no answer: never sent again
    got = change(2, 1)
    assert got["problem"].kind == "unsure" and market.orders[0]["quantity"] == 1
    assert change(1, 1)["done"] and market.orders == []


# ---------- deals ----------

def deals_market(monkeypatch, tmp_path):
    """A made-up warframe.market with a set that goes for 100p and a mod at 10p (R0) and 50p (R5) -> (the item list, its orders, what was asked, the sellers of each)."""
    monkeypatch.setattr(core, "DAILY_DB", str(tmp_path / "daily.db"))
    monkeypatch.setattr(core, "daily_ready", lambda platform, stop=None: platform == "pc")
    catalogue = [mk_item("ash_prime_set", "Ash Prime Set", ["prime", "set"], id="id-ash"), mk_item("fury", "Fury", ["mod"], id="id-fury", maxRank=5),
                 mk_item("rare_thing", "Rare Thing", ["prime"], id="id-rare")]
    today, db = int(time.time() // core.DAY), core._daily_db()
    with db:
        for day in range(today - 30, today):
            for n, (item, rank, plat, sold) in enumerate((("id-ash", None, 100, 9), ("id-fury", 0, 10, 9), ("id-fury", 5, 50, 9), ("id-rare", None, 100, day % 7 == 0))):
                if sold:
                    db.execute("INSERT INTO sales (item, day, n, mod_rank, moving_avg, median, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (item, day, n, rank, plat, plat, sold))
    db.close()
    recent, asked, sellers = [], [], {}

    def get(path, platform):
        asked.append(path)
        if path == "/orders/recent":
            return {"data": list(recent)}
        got = sellers.get(path.split("/item/")[1].replace("/top", ""), [])
        return got if got is None else {"data": {"sell": got, "buy": []}}
    monkeypatch.setattr(core, "get", get)
    monkeypatch.setattr(core, "DELAY", 0)
    ids = {i["slug"]: i["id"] for i in catalogue}

    def order(n, slug, plat, who="Someone", status="ingame", ago=60, **more):
        when = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - ago))
        return {"id": f"o{n}", "itemId": ids[slug], "type": "sell", "platinum": plat, "quantity": 1, "perTrade": 1, "visible": True, "updatedAt": when,
                "user": {"ingameName": who, "slug": who.lower(), "status": status}, **more}
    return catalogue, recent, asked, sellers, order


def test_deals_are_well_under_the_usual_price_and_under_the_other_sellers(monkeypatch, tmp_path):
    catalogue, recent, asked, sellers, order = deals_market(monkeypatch, tmp_path)
    recent += [order(0, "ash_prime_set", 70), order(1, "ash_prime_set", 95), order(2, "fury", 30, rank=5, who="Max Er", ago=30), order(3, "fury", 4, rank=0), order(4, "fury", 4, rank=3),
               order(5, "rare_thing", 10), {**order(6, "ash_prime_set", 50), "type": "buy"}, order(7, "ash_prime_set", 40, who="tenno."), order(8, "ash_prime_set", 60, perTrade=6)]
    sellers["ash_prime_set"] = [recent[0], order(20, "ash_prime_set", 98, "Other"), order(21, "ash_prime_set", 99, "Another")]
    sellers["fury?rank=5"] = [recent[2], order(22, "fury", 49, "Other", rank=5)]
    sellers["fury?rank=0"] = [recent[3], *(order(30 + n, "fury", 4, f"Cheap{n}", rank=0) for n in range(4))]          # everybody asks 4p now: no deal
    finder = core.DealFinder()
    deals, new = finder.look(catalogue, "pc", ["tenno."])
    assert [(d["name"], d["of"], d["price"], d["usual"], d["next"], d["saves"], d["sold"], d["in_game"]) for d in deals] == [
        ("Fury", {"rank": 5}, 30, 50, 49, 19, 54, True), ("Ash Prime Set", {}, 70, 100, 98, 28, 54, True)]                # (the newest first)
    assert new == 7 and sorted(asked) == ["/orders/item/ash_prime_set/top", "/orders/item/fury/top?rank=0", "/orders/item/fury/top?rank=5", "/orders/recent"]
    assert core.deal_whisper(deals[0]) == "/w 'Max Er' Hi! I want to buy: \"Fury (rank 5)\" for 30 platinum. (warframe.market)"
    assert core.deal_whisper(deals[1]) == '/w Someone Hi! I want to buy: "Ash Prime Set" for 70 platinum. (warframe.market)'
    # a minute later: one is sold, the other's seller left the game. What was no deal isn't asked about again
    asked.clear()
    sellers["fury?rank=5"], sellers["ash_prime_set"][0] = sellers["fury?rank=5"][1:], order(0, "ash_prime_set", 70, status="online")
    deals, _new = finder.look(catalogue, "pc", ["tenno."])
    assert [(d["name"], d["in_game"]) for d in deals] == [("Ash Prime Set", False)] and len(asked) == 3
    # no answer: it stays. Then its price goes up, so it's gone
    kept, sellers["ash_prime_set"] = sellers["ash_prime_set"], None
    assert [d["id"] for d in finder.look(catalogue, "pc", ["tenno."])[0]] == ["o0"]
    sellers["ash_prime_set"] = [order(0, "ash_prime_set", 97), *kept[1:]]
    assert "o0" not in [d["id"] for d in finder.look(catalogue, "pc", ["tenno."])[0]]


def test_a_deal_goes_after_half_an_hour_and_two_at_once_are_both_deals(monkeypatch, tmp_path):
    catalogue, recent, _asked, sellers, order = deals_market(monkeypatch, tmp_path)
    recent += [order(0, "ash_prime_set", 60, "One"), order(1, "ash_prime_set", 65, "Two")]
    sellers["ash_prime_set"] = [*recent, *(order(20 + n, "ash_prime_set", 100, f"Other{n}") for n in range(3))]
    finder = core.DealFinder()
    assert [(d["seller"], d["next"], d["saves"]) for d in finder.look(catalogue, "pc")[0]] == [("One", 65, 40), ("Two", 60, 35)]
    recent.clear()
    assert len(finder.look(catalogue, "pc")[0]) == 2                                                                 # (not new anymore, but still up)
    for d in finder.deals.values():
        d["ts"] -= core.DEAL_KEEP
    assert finder.look(catalogue, "pc") == ([], 0)
    with pytest.raises(RuntimeError, match="only works on PC"):
        finder.look(catalogue, "xbox")
    monkeypatch.setattr(core, "get", lambda path, platform: None)
    with pytest.raises(RuntimeError, match="Couldn't get the new listings"):
        finder.look(catalogue, "pc")


def test_wanted_things_are_found_at_your_price(monkeypatch, tmp_path, data_dir):
    catalogue, recent, asked, sellers, order = deals_market(monkeypatch, tmp_path)
    by = {i["slug"]: i for i in catalogue}
    assert core.wanted_kinds(by["fury"]) == [{"rank": 0}, {"rank": 5}, {}] and core.wanted_kinds(by["ash_prime_set"]) == [{}]
    assert core.wanted_kinds(mk_item("axi_a1_relic", "Axi A1 Relic", ["relic"], subtypes=["intact", "radiant"])) == [{"subtype": "intact"}, {"subtype": "radiant"}, {}]
    assert core.wanted_usual(by["fury"], {"rank": 5}) == (50, 54) and core.wanted_usual(by["fury"], {})[0] == 10 and core.wanted_most(50) == 42 and core.wanted_most(None) is None
    wanted = core.add_wanted([], [{"slug": "ash_prime_set", "of": {}, "most": 80}, {"slug": "fury", "of": {"rank": 5}, "most": 40}])
    core.save_wanted(wanted)
    assert core.load_wanted() == wanted and [w["most"] for w in core.add_wanted(wanted, [{"slug": "fury", "of": {"rank": 5}, "most": 45}])] == [80, 45]
    # the first look asks about each of them. Your own listing, a buyer and a pack of six don't count
    sellers["ash_prime_set"] = [order(1, "ash_prime_set", 75, "Away", "online"), order(2, "ash_prime_set", 78, "Here"), order(3, "ash_prime_set", 60, "tenno."), order(4, "ash_prime_set", 70, perTrade=6),
                                order(5, "ash_prime_set", 90, "Other")]
    sellers["fury?rank=5"] = [order(6, "fury", 49, "Other", rank=5)]
    finder = core.WantedFinder()
    state = finder.look(wanted, catalogue, "pc", ["tenno."])
    assert sorted(asked) == ["/orders/item/ash_prime_set/top", "/orders/item/fury/top?rank=5", "/orders/recent"]
    hits = finder.hits(wanted[0], state["ash_prime_set"])
    assert [(h["seller"], h["price"], h["in_game"]) for h in hits] == [("Here", 78, True), ("Away", 75, False)]                      # who's in game comes first
    assert state["fury rank=5"]["low"] == 49 and finder.hits(wanted[1], state["fury rank=5"]) == []
    # only about who's in game, once. Cheaper, or in game now: again
    found, wanted = core.wanted_news(wanted, state)
    assert [(w["slug"], a["seller"]) for w, a in found] == [("ash_prime_set", "Here")] and core.wanted_news(wanted, state)[0] == []
    asked.clear()
    sellers["ash_prime_set"] = [order(1, "ash_prime_set", 75, "Away"), order(2, "ash_prime_set", 74, "Here")]
    state = finder.look(wanted, catalogue, "pc", ["tenno."])
    assert sorted(asked) == ["/orders/item/ash_prime_set/top", "/orders/recent"]                   # (the other one was looked up a minute ago)
    found, wanted = core.wanted_news(wanted, state)
    assert [a["price"] for _w, a in found] == [74] and wanted[0]["told"] == {"o1": 75, "o2": 74}
    # somebody lists the other one: seen right away. Another rank isn't it
    recent.append(order(7, "fury", 3, rank=0))
    asked.clear()
    finder.look(wanted, catalogue, "pc")
    assert "/orders/item/fury/top?rank=5" not in asked
    recent.append(order(8, "fury", 39, rank=5))
    sellers["fury?rank=5"].insert(0, recent[-1])
    assert finder.hits(wanted[1], finder.look(wanted, catalogue, "pc")["fury rank=5"])[0]["id"] == "o8"
    # no answer: what's known stays. Half an hour later everything is looked up again. Off the list: forgotten
    sellers["fury?rank=5"] = sellers["ash_prime_set"] = None
    assert finder.look(wanted, catalogue, "pc")["fury rank=5"]["low"] == 39
    for st in finder.state.values():
        st.update(ts=st["ts"] - core.WANTED_AGAIN, asks=[])
    asked.clear()
    recent.clear()
    assert len(finder.look(wanted, catalogue, "pc")) == 2 and len(asked) == 3
    assert list(finder.look(wanted[1:], catalogue, "pc")) == ["fury rank=5"]
    with pytest.raises(RuntimeError, match="only works on PC"):
        finder.look(wanted, catalogue, "xbox")


def test_deals_and_the_wanted_list_share_a_request(monkeypatch, tmp_path):
    catalogue, _recent, asked, _sellers, _order = deals_market(monkeypatch, tmp_path)
    both = core.RecentOrders()
    core.DealFinder(both).look(catalogue, "pc")
    core.WantedFinder(both).look([], catalogue, "pc")
    assert asked == ["/orders/recent"]
    both.forget()
    both.get("pc")
    both.ts -= 51
    both.get("pc")
    assert len(asked) == 3
    monkeypatch.setattr(core, "get", lambda path, platform: None)
    both.forget()
    with pytest.raises(RuntimeError, match="Couldn't get the new listings"):
        both.get("pc")


# ---------- the weekly backup ----------

def test_the_weekly_backup(data_dir):
    noon = lambda day: time.mktime((2026, 12, day, 12, 0, 0, 0, 0, -1))
    core._write_json(core.WORTH_FILE, {"days": [1, 2]})
    core._write_json(core.LOG_TRADES_FILE, {"trades": []})
    core.save_settings(aleca_token="SECRET-TOKEN", gui={"theme": "dark"}, wfm_user="someone")
    with open(core.STATS_FILE, "w", encoding="utf-8") as f:
        f.write('{"cut off')                                         # a broken file never looks like a good backup
    assert core.backup_due(now=noon(1)) and core.backups() == []
    path, names = core.make_backup(now=noon(1))
    assert os.path.basename(path) == "reliquary-backup-2026-12-01.zip" and sorted(names) == ["gui.json", "reliquary_log_trades.json", "reliquary_my_worth.json"]
    with zipfile.ZipFile(path) as z:
        assert b"SECRET" not in b"".join(z.read(n) for n in z.namelist()) and json.loads(z.read("gui.json")) == {"theme": "dark"}
    assert not core.backup_due(now=noon(7)) and core.backup_due(now=noon(8))
    # put it back: at the next start, and what you have now is backed up first
    core._write_json(core.WORTH_FILE, {"days": [9]})
    core.save_settings(gui={"theme": "light"})
    assert core.finish_restore() is None
    core.restore_later(path)
    assert core._read_json(core.WORTH_FILE, 0) == {"days": [9]}
    assert core.finish_restore() == (True, "2026-12-01") and core.finish_restore() is None
    assert core._read_json(core.WORTH_FILE, 0) == {"days": [1, 2]}
    assert core.load_settings() == {"aleca_token": "SECRET-TOKEN", "gui": {"theme": "dark"}, "wfm_user": "someone"}
    before = next(b for b in core.backups() if b["before"])
    assert json.loads(core.read_backup(before["path"])["reliquary_my_worth.json"]) == {"days": [9]}
    assert core.backup_due(now=noon(30))                             # (that one doesn't count as the weekly one)


def test_a_backup_that_is_not_one(data_dir, tmp_path):
    bad, other = tmp_path / "reliquary-backup-2026-12-02.zip", tmp_path / "reliquary-backup-2026-12-03.zip"
    bad.write_bytes(b"not a zip")
    with zipfile.ZipFile(other, "w") as z:
        z.writestr("../reliquary_settings.json", '{"aleca_token": "x"}')
        z.writestr("reliquary_settings.json", '{"aleca_token": "x"}')
    for path in (bad, other):
        with pytest.raises(ValueError):
            core.restore_later(str(path))
    core._write_json(core.WORTH_FILE, {"days": [9]})
    core._write_json(core.RESTORE_FILE, {"path": str(bad)})          # it broke after it was picked
    assert core.finish_restore() == (False, "2026-12-02") and core._read_json(core.WORTH_FILE, 0) == {"days": [9]}
    with open(tmp_path / "file", "w"):
        pass
    with pytest.raises(OSError):
        core.make_backup(str(tmp_path / "file"))


def test_old_backups_go(data_dir):
    core._write_json(core.WORTH_FILE, {"days": []})
    start = time.mktime((2025, 6, 2, 12, 0, 0, 0, 0, -1))
    for week in range(80):
        core.make_backup(now=start + week * 7 * core.DAY + 3600)
    left = [time.localtime(b["ts"])[:3] for b in core.backups()]
    assert len(left) == core.BACKUP_KEEP + core.BACKUP_MONTHS and len({d[:2] for d in left[core.BACKUP_KEEP:]}) == core.BACKUP_MONTHS
    assert left[0][0] == 2026 and all(8 >= (time.mktime((*a, 12, 0, 0, 0, 0, -1)) - time.mktime((*b, 12, 0, 0, 0, 0, -1))) / core.DAY > 6 for a, b in zip(left, left[1:core.BACKUP_KEEP]))


# ---------- your status on warframe.market ----------

class SocketServer(threading.Thread):
    """The other end of a websocket: warframe.market's, as far as it's known. Keeps what it gets."""

    def __init__(self, monkeypatch, says=None, code="101 Switching Protocols", accept=True):
        super().__init__(daemon=True)
        ours, self.end = socket.socketpair()
        self.says, self.code, self.accept, self.got, self.head, self.at = says or {}, code, accept, [], "", []
        monkeypatch.setattr(core, "_Socket", REAL_SOCKET)
        monkeypatch.setattr(socket, "create_connection", lambda at, timeout: (self.at.append(at), ours.settimeout(5), ours)[2])

        class Plain:                                                                 # (stands in for the certificate check)
            wrap_socket = staticmethod(lambda raw, server_hostname: raw)
        monkeypatch.setattr(core.ssl, "create_default_context", Plain)
        self.start()

    def frame(self, text, first=0x81):
        data = text.encode()
        return bytes([first]) + (bytes([len(data)]) if len(data) < 126 else b"\x7e" + len(data).to_bytes(2, "big")) + data

    def run(self):
        import base64
        f = self.end.makefile("rb")
        while (line := f.readline().decode()).strip():
            self.head += line
        key = re.search(r"Sec-WebSocket-Key: (\S+)", self.head)[1]
        right = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.end.sendall(f"HTTP/1.1 {self.code}\r\nSec-WebSocket-Accept: {right if self.accept else 'no'}\r\nSec-WebSocket-Protocol: wfm\r\n\r\n".encode())
        while (head := f.read(2)):
            assert head[1] & 128                                                     # masked, or a server hangs up
            size = head[1] & 127
            size = int.from_bytes(f.read(2), "big") if size == 126 else size
            mask, data = f.read(4), f.read(size)
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            kind = head[0] & 15
            self.got.append((kind, json.loads(data) if kind == 1 else data))
            if kind == 1:
                route = self.got[-1][1]["route"]
                self.end.sendall(self.frame("hi", 0x89) + self.frame(json.dumps({"route": "@wfm|event/reports/online", "payload": {"x": "y" * 200}})))
                answer = self.says.get(route, ("ok", None))
                if answer is None:                                                   # it hangs up
                    return self.end.close()
                text = json.dumps({"route": f"{route}:{answer[0]}", "payload": answer[1], "refId": self.got[-1][1]["id"]})
                self.end.sendall(self.frame(text[:9], 0x01) + self.frame(text[9:], 0x80))                      # (in two pieces)


REAL_SOCKET = core._Socket


def test_your_status_goes_over_their_websocket(monkeypatch, data_dir, caplog):
    caplog.set_level("DEBUG")
    account = core.MarketAccount("tenno.", "secret.token")
    server = SocketServer(monkeypatch)
    core.market_set_status(account, "ingame", 5)
    server.join(5)
    assert server.at == [("ws.warframe.market", 443)] and server.head.startswith("GET /socket HTTP/1.1") and "Sec-WebSocket-Protocol: wfm" in server.head
    assert "secret.token" not in server.head + caplog.text + repr(account)
    text = [m for kind, m in server.got if kind == 1]
    assert [(m["route"], m["payload"]) for m in text] == [("@wfm|cmd/auth/signIn", {"token": "secret.token"}),
                                                          ("@wfm|cmd/status/set", {"status": "ingame", "duration": 60})]                 # (a minute at least)
    assert [m for kind, m in server.got if kind == 10] == [b"hi", b"hi"] and server.got[-1][0] == 8                                      # answers a ping, says bye


def test_invisible_ends_the_timer_from_before(monkeypatch, data_dir):
    server = SocketServer(monkeypatch)
    core.market_set_status(core.MarketAccount("tenno.", "secret.token"), "invisible")
    server.join(5)
    text = [m for kind, m in server.got if kind == 1]
    assert text[-1]["payload"] == {"status": "invisible", "duration": 60}            # (without a time the site keeps the old one's)


@pytest.mark.parametrize("how, kind, text", [
    ({"says": {"@wfm|cmd/auth/signIn": ("error", {"reason": "app.errors.unauthorized"})}}, "login", "sign in again"),
    ({"says": {"@wfm|cmd/status/set": ("error", "app.errors.userNotVerified")}}, "refused", "user not verified"),
    ({"says": {"@wfm|cmd/status/set": None}}, "offline", "didn't answer"),
    ({"code": "403 Forbidden"}, "refused", "HTTP 403"), ({"code": "503 Down"}, "offline", "HTTP 503"), ({"accept": False}, "refused", "let Reliquary connect")])
def test_a_status_that_doesnt_go_through(monkeypatch, data_dir, how, kind, text):
    SocketServer(monkeypatch, **how)
    with pytest.raises(core.MarketError, match=text) as e:
        core.market_set_status(core.MarketAccount("tenno.", "secret.token"), "invisible")
    assert e.value.kind == kind and "secret" not in str(e.value)


def test_a_status_is_only_sent_to_warframe_market(monkeypatch):
    monkeypatch.setattr(core, "_Socket", REAL_SOCKET)
    monkeypatch.setattr(socket, "create_connection", lambda *a: pytest.fail("not there"))
    for url in ("wss://example.com/socket", "ws://ws.warframe.market/socket", "wss://ws.warframe.market.example.com/socket"):
        with pytest.raises(core.MarketError):
            core._Socket(url)
    for account, status, kind in ((None, "ingame", "login"), (core.MarketAccount("x", "t"), "away", "local")):
        with pytest.raises(core.MarketError) as e:
            core.market_set_status(account, status)
        assert e.value.kind == kind


def test_your_status_as_others_see_it(web, data_dir):
    web.status = "ingame"
    assert core.market_status("tenno.") == "ingame"
    web.status = "something new"
    assert core.market_status("tenno.") is None and core.market_status("nobody") is None


def test_staying_in_game_while_warframe_is_open():
    # d, Dec 24: "alecaframe does this too but it'd be nice to have to check or if i don't have aleca open"
    keeper, now, there, sent = core.StatusKeeper(), 1000, ["ingame"], []
    step = lambda at, running=True: keeper.step(running, at, lambda: there[0], lambda *a: (sent.append(a), there.__setitem__(0, a[0])))
    assert step(now, False) is None and sent == []
    assert step(now) == "ingame" and sent == []                                      # AlecaFrame did it: nothing to do
    assert step(now + 60) is None                                                    # not every minute
    there[0] = "offline"
    assert step(now + 300) == "ingame" and sent == [("ingame", 600)]                 # AlecaFrame's gone
    assert step(now + 400) is None and step(now + 600) == "ingame" and len(sent) == 2     # before it runs out
    step(now + 660, False)
    assert sent[2:] == [("ingame", 60)]                                              # the game's closed: over in a minute
    step(now + 720, False)
    assert len(sent) == 3
    # you pick something else somewhere: it stays that way until the game starts again
    there[0] = "offline"
    step(now + 1000)
    there[0] = "offline"
    assert step(now + 1300) == "offline" and step(now + 1700) is None and step(now + 9000) is None and len(sent) == 4
    step(now + 9060, False)
    assert step(now + 9120) == "ingame" and len(sent) == 5
    # picked here
    keeper.picked("invisible", None, now + 9200)
    assert step(now + 9500) is None
    keeper.picked("ingame", 3600, now + 9600)
    assert step(now + 9900) is None and step(now + 13201) == "ingame"
    # it doesn't work: tried again later and later
    keeper, there[0] = core.StatusKeeper(), None
    with pytest.raises(core.MarketError):
        step(20_000)
    assert step(20_300) is None and keeper.fails == 1 and keeper.next == 20_600


# ---------------------------------------------------------------- what's going on in Warframe (reliquary_world)

SEEN = 1798153181        # Dec 24 2026, 22:59:41 UTC: what another tool showed that second
AT = lambda t: {"$date": {"$numberLong": str(int(t * 1000))}}


def world_now():
    """A world state with a bit of everything, the way Warframe's server has it."""
    on = {"Activation": AT(SEEN - 3600), "Expiry": AT(SEEN + 3600)}
    fieldron = {"countedItems": [{"ItemType": "/Lotus/Types/Items/Research/EnergyComponent", "ItemCount": 3}]}
    return {
        "SyndicateMissions": [{"Tag": "CetusSyndicate", "Activation": AT(1798147865.086), "Expiry": AT(1798156863.96)}],
        "Sorties": [{**on, "Boss": "SORTIE_BOSS_NEF", "Variants": [
            {"missionType": "MT_RESCUE", "modifierType": "SORTIE_MODIFIER_SNIPER_ONLY", "node": "SolNode49"},
            {"missionType": "MT_ARTIFACT", "modifierType": "SORTIE_MODIFIER_MAGNETIC", "node": "TauNode124"}]}],
        "LiteSorties": [{**on, "Boss": "SORTIE_BOSS_AMAR", "Missions": [{"missionType": "MT_DEFENSE", "node": "SolNode11"}]}],
        "VoidTraders": [{"Activation": AT(1798207200), "Expiry": AT(1798380000), "Node": "SaturnHUB"}],
        "PrimeVaultTraders": [{"Manifest": [{"ItemType": "/Lotus/StoreItems/Powersuits/Trapper/TrapperPrime"}, {"ItemType": "/Lotus/Weapons/LexPrime"}],
                               "ScheduleInfo": [{"Expiry": AT(SEEN - 5)}, {"Expiry": AT(1799349600)}, {"Expiry": AT(1801767600)}]}],
        "EndlessXpSchedule": [{**on, "CategoryChoices": [{"Category": "EXC_NORMAL", "Choices": ["Saryn", "Nova"]}, {"Category": "EXC_HARD", "Choices": ["NamiSolo"]}]}],
        "Alerts": [{**on, "MissionInfo": {"location": "SolNode30", "missionType": "MT_ARTIFACT", "missionReward": {
            "credits": 1, "countedItems": [{"ItemType": "/Lotus/Types/Items/MiscItems/FormaUmbra", "ItemCount": 1}]}}}],
        "Invasions": [
            {"Completed": True, "Node": "SolNode10", "Count": 5, "Goal": 5, "AttackerReward": [], "DefenderReward": fieldron},
            {"Node": "SolNode53", "Count": -10907, "Goal": 30000, "AttackerReward": [], "DefenderReward": fieldron},
            {"Node": "SolNode131", "Count": 6648, "Goal": 42000, "DefenderReward": fieldron, "AttackerReward": {
                "countedItems": [{"ItemType": "/Lotus/Types/Recipes/Weapons/WeaponParts/SnipetronVandalReceiver", "ItemCount": 1}]}}]}


def test_tenet_and_coda_weapons_that_are_in():
    at = lambda *d: calendar.timegm((*d, 0, 0, 0))
    coda, tenet = world.weapons("coda", at(2026, 12, 30)), world.weapons("tenet", at(2026, 12, 30))
    assert (coda["from"], coda["until"], tenet["from"], tenet["until"]) == (at(2026, 12, 30), at(2027, 1, 3), at(2026, 12, 29), at(2027, 1, 2))
    names = lambda got: [w["name"] for w in got["weapons"]]
    assert "Coda Bubonico" in names(coda) and "Coda Hema" in coda["next"] and names(world.weapons("coda", at(2027, 1, 3))) == list(coda["next"])
    assert names(world.weapons("coda", at(2027, 1, 3) - 1)) == names(coda) and len(names(tenet)) == 5 and tenet["next"] == ()
    assert {w["element"] for w in coda["weapons"] + tenet["weapons"]} == {None}                                      # nobody said so yet
    stock = {"coda": {"from": coda["from"], "weapons": {"Coda Bubonico": ("Heat", 54.0)}}, "tenet": {"from": tenet["from"] - world.ROTATION, "weapons": {"Tenet Exec": ("Cold", 30)}}}
    got = {w["name"]: (w["element"], w["bonus"]) for w in world.weapons("coda", at(2026, 12, 31), stock)["weapons"]}
    assert got["Coda Bubonico"] == ("Heat", 54.0) and got["Coda Tysis"] == (None, None)
    assert {w["element"] for w in world.weapons("tenet", at(2026, 12, 31), stock)["weapons"]} == {None}              # (that's the rotation before)
    # which ones you want
    known, unknown = {"name": "Coda Bubonico", "element": "Heat", "bonus": 54.0}, {"name": "Coda Tysis", "element": None, "bonus": None}
    assert all(world.wants(rule, known) for rule in ({"weapon": "Coda Bubonico"}, {"element": "Heat"}, {"bonus": 50}, {"weapon": "Coda Bubonico", "element": "Heat", "bonus": 54}))
    assert not any(world.wants(rule, known) for rule in ({"weapon": "Coda Tysis"}, {"element": "Cold"}, {"bonus": 55}, {"weapon": "Coda Bubonico", "element": "Cold"}))
    assert world.wants({"weapon": "Coda Tysis"}, unknown) and not world.wants({"weapon": "Coda Tysis", "bonus": 30}, unknown)
    assert world.short_weapon("Dual Coda Torxica") == "Dual Torxica"
    assert all(world.art(world.art_key(name)) for about in world.WEAPONS.values() for batch in about["batches"] for name in batch)


CIRCUIT_INFO = {"frames": {"/P/Necro/Necro": "Nekros", "/P/Berserker/Berserker": "Valkyr"},
                "weapons": {"/W/PrimeVectisRifle": ["Vectis Prime", 1.0], "/W/PrimeBoar": ["Boar Prime", 1.0], "/W/TennoCutlass": ["Nami Solo", 1.0], "/W/Stug": ["Stug", 1.0]}}


def test_what_you_have_from_the_circuit(data_dir):
    adapters = "/Lotus/Types/Items/MiscItems/IncarnonAdapters/"
    inv = {"InfestedFoundry": {"ConsumedSuits": [{"s": "/P/Necro/Necro"}, {"s": "/P/Brand/New"}]},
           "LongGuns": [{"ItemType": "/W/PrimeVectisRifle", "Features": 547}, {"ItemType": "/W/PrimeBoar", "Features": 35}], "Pistols": [{"ItemType": "/W/Stug"}],
           "Melee": [{"ItemType": "/W/TennoCutlass", "Features": 512}],
           "MiscItems": [{"ItemType": adapters + "Melee/CeramicDaggerIncarnonUnlocker", "ItemCount": 1}, {"ItemType": adapters + "Melee/ObexIncarnonUnlocker", "ItemCount": 0}],
           "Recipes": [{"ItemType": "/Lotus/Types/Recipes/Weapons/EntFistIncarnonBlueprint", "ItemCount": 3}]}
    got = core.aleca_dat_circuit(inv, CIRCUIT_INFO)
    assert got == {"subsumed": ["Nekros"], "incarnons": ["Ceramic Dagger", "Nami Solo", "Vectis Prime"]}
    # not known isn't the same as none
    assert core.aleca_dat_circuit(inv) == core.aleca_dat_circuit({"MiscItems": []}, CIRCUIT_INFO) == {"subsumed": None, "incarnons": None}
    assert core.load_circuit() == {}
    core.save_my_items({}, 1.0, circuit=got)
    assert core.load_circuit() == got


def test_what_you_still_need_from_the_circuit():
    import reliquary_world as world
    now = world.WEEKS_FROM + 60
    week = {"frames": ["Nekros", "Valkyr", "Oberon"], "weapons": ["Vectis", "Stug", "Ballistica", "Destreza", "Obex"]}
    mine = {"subsumed": ["Nekros", "Valkyr", "Oberon", "Mesa", "Chroma"], "incarnons": ["Vectis Prime", "Rakta Ballistica", "Boltor Prime", "Ack & Brunt"]}
    assert world.circuit_needed(week, mine) == {"frames": [], "weapons": ["Stug", "Destreza", "Obex"]}
    assert world.circuit_needed(week, {}) == world.circuit_needed(None, mine) == {}
    assert world.circuit_needed(week, {"subsumed": None, "incarnons": []}) == {"weapons": week["weapons"]}
    assert world.circuit_needed({"weapons": ["Bo", "Ack And Brunt", "Boltor"]}, mine) == {"weapons": ["Bo"]}
    later = world.circuit_later(week, mine, now)
    assert later["frames"][0] == ("Hydroid", world.WEEKS_FROM + world.WEEK) and ("Atlas", world.WEEKS_FROM + 2 * world.WEEK) in later["frames"]
    assert not {"Mesa", "Nekros"} & {n for n, _when in later["frames"]} and len(later["frames"]) == 28
    # it doesn't go around like that anymore
    assert "frames" not in world.circuit_later({**week, "frames": ["Nekros", "Valkyr", "Uriel"]}, mine, now)


def test_weekly_vendors():
    at = lambda *d: calendar.timegm((*d, 0, 0, 0))
    has = lambda who, now, stock=None: next(v for v in world.vendors(now, stock) if v["id"] == who)
    assert time.gmtime(world.WEEKS_FROM).tm_wday == 0
    teshin = has("teshin", at(2026, 12, 30))
    assert (teshin["items"][0][0], teshin["each"], teshin["next"]) == ("Shotgun Riven Mod", "75 Steel Essence", "Umbra Forma")
    assert [has("teshin", at(*d))["items"][0][0] for d in ((2024, 11, 4), (2026, 11, 23), (2026, 12, 7), (2026, 12, 27), (2027, 1, 4))] == [
        "Shotgun Riven Mod", "Kitgun Riven Mod", "Zaw Riven Mod", "Rifle Riven Mod", "Umbra Forma"]
    assert [has("bird3", at(*d))["items"][0][0] for d in ((2024, 11, 4), (2026, 12, 7), (2026, 12, 28), (2027, 1, 4), (2027, 1, 11))] == [
        f"{shard} Archon Shard" for shard in ("Amber", "Crimson", "Crimson", "Azure", "Amber")]
    # Acrithis and Natahgasa: only what's reported about this week
    assert has("acrithis", at(2026, 12, 30))["items"] == [] and "Forma" in has("acrithis", at(2026, 12, 30))["maybe"] and has("natahgasa", at(2026, 12, 30))["maybe"] == ()
    stock = {"acrithis": {"from": at(2026, 12, 28), "items": [("Forma", "")]}}
    assert has("acrithis", at(2027, 1, 3), stock)["items"] == [("Forma", "")] and has("acrithis", at(2027, 1, 4), stock)["items"] == []
    assert world.stock_missing(stock, at(2026, 12, 30))
    # everything has a picture
    things = [name for name, _price in world.TESHIN] + [f"{s} Archon Shard" for s in world.SHARD_ORDER] + [what for v in world.vendors(at(2026, 12, 30)) for what, _price in v["items"]]
    assert all(world.art(world.item_art(what)) for what in [*things, "Exilus Weapon Adapter", "Melee Arcane Adapter", "Omni Forma", "Orokin Reactor", "3 Day Credit Booster"])
    assert world.item_art("Omni Forma") == "formaaura" and world.item_art("Something new") == ""


def test_what_the_vendors_have_comes_from_one_file(data_dir, monkeypatch):
    now, asked, there = SEEN, [], {}

    def http_bytes(url, timeout=30, packed=False):
        asked.append(url)
        if not there:
            raise urllib.error.HTTPError(url, 404, "nope", {}, None)
        return json.dumps(there).encode()
    monkeypatch.setattr(core, "http_bytes", http_bytes)
    assert core.vendor_stock() == {} and not core.vendors_due(True, now)                                             # (tests have no address)
    monkeypatch.setattr(core, "VENDORS_URL", "https://example.com/game-vendors.json")
    assert core.vendors_due(True, now) and core.get_vendors(now) is None and not core.vendors_due(True, now + 60)     # not there: once per half hour
    assert core.vendors_due(True, now + core.DAILY_RETRY)
    there.update(made=now, about="...", before={"Coda Hema": ["Heat", 30]}, coda={"from": 5, "weapons": {"Coda Hema": ["Heat", 49.4], "Coda Pox": ["Cold", "a lot"], "Coda Mire": [1]}},
                 tenet={"weapons": {}}, acrithis={"from": 7, "items": [["Forma", ""], ["Kuva"], "?"]}, natahgasa=[])
    want = {"coda": {"from": 5, "weapons": {"Coda Hema": ("Heat", 49.4)}}, "acrithis": {"from": 7, "items": [("Forma", "")]}}
    assert core.get_vendors(now) == want == core.vendor_stock()                                                      # what doesn't look right is left out
    later = now + core.DAILY_RETRY
    assert core.vendors_due(True, later) and not core.vendors_due(False, later) and core.vendors_due(False, now + core.VENDORS_AGAIN)
    there.clear()
    there["made"] = now
    assert core.get_vendors(later) is None and core.vendor_stock() == want


def test_the_job_that_reads_what_the_vendors_have(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
    import vendor_stock as job
    at, file = lambda *d: calendar.timegm((*d, *[0] * (6 - len(d)))), str(tmp_path / "game-vendors.json")
    element = lambda e: f'<span class="tooltip" data-param-name="{e}"><a href="/w/D"><img src="x"></a>&#160;<a href="/w/D"><span style="color:red;">{e}</span></a></span>'
    row = lambda name, e, n: f'<tr><td><span><a title="{name}"><img></a>&#160;{name.replace(" ", "&#160;")}</span></td><td>{element(e)}</td><td><span>{n}%</span></td></tr>'
    bonuses = {"Tenet Ferrox": ("Magnetic", "36.4"), "Tenet Exec": ("Impact", "30.1"), "Coda Bubonico": ("Electricity", "54.0"), "Coda Hema": ("Heat", "99"), "Lex": ("Heat", "50")}
    price = lambda n, what: f'<div class="offeringsBoxPrice"><span data-param-name="{what}"><img></span><a><span class="">{n}</span></a></div>'
    box = lambda name, *prices: f'<div class="offeringsBox" style=""><div class="offeringsBoxIconPrice">{"<br />".join(prices)}</div><a><span class="offeringsBoxName">{name}</span></a></div>'
    pages, said = {}, {"acrithis": "December 28, 2026", "natahgasa": "December, 28th", "items": "Primary Arcane Adapter, 10,000 Kuva, Forma"}

    def get(page):
        if pages.get(page) == "down":
            raise OSError("down")
        return {"Reset": '<table class="wikitable"><tr><th>Weapon</th><th>Element</th><th>Bonus&#160;%</th></tr>' + "".join(row(n, *two) for n, two in bonuses.items()) + "</table>",
                "Acrithis/Current_Offerings": f"<p><b>Currently reported (as of {said['acrithis']}):</b> {said['items']}\n</p>",
                "Natahgasa": f"<dt>Weekly Rotation - Updated {said['natahgasa']}</dt><style>.offeringsBox{{}}</style>" + box("Veiled Riven Cipher", price(10000, "Chips"), price(40, "Hydraulystic Fluid"))
                             + box("5 X 20000 Kuva", price(550, "Sentient Vitalizer")) + box("Omni Forma", price(70, "Universal Amniotika")) + "<h2>Previously-Offered Wares</h2>" + box("Old")}[page]
    monkeypatch.setattr(job, "get", get)
    now = at(2026, 12, 30, 14)
    assert job.main([file], now) == 0
    got = core.vendor_stock(json.load(open(file, encoding="utf-8")))
    assert got["coda"] == {"from": at(2026, 12, 30), "weapons": {"Coda Bubonico": ("Electricity", 54.0)}} and got["tenet"]["weapons"]["Tenet Exec"] == ("Impact", 30.1)
    assert got["acrithis"] == {"from": at(2026, 12, 28), "items": [("Primary Arcane Adapter", ""), ("10,000 Kuva", ""), ("Forma", "")]}
    assert got["natahgasa"]["items"] == [("Omni Forma", "70 Universal Amniotika"), ("Veiled Riven Cipher", "10,000 Chips, 40 Hydraulystic Fluid"), ("5x 20,000 Kuva", "550 Sentient Vitalizer")]
    assert job.main([file], now + 3600) == 3                                                                         # the same again
    # a new rotation: the wiki has the old ones for a while, then one after the other
    now = at(2027, 1, 2, 0, 20)
    assert job.main([file], now) == 0 and core.vendor_stock(json.load(open(file)))["tenet"] == {"from": at(2027, 1, 2), "weapons": {}}
    bonuses["Tenet Exec"] = ("Cold", "41")
    assert job.main([file], now + 3600) == 0 and core.vendor_stock(json.load(open(file)))["tenet"]["weapons"] == {"Tenet Exec": ("Cold", 41.0)}
    assert job.main([file], now + 30 * 3600) == 0 and list(json.load(open(file))["tenet"]["weapons"]) == ["Tenet Exec"]      # (the Coda ones are new now)
    # Monday: not before somebody said what they have. Sunday evening in America is this week when it's something else
    now = at(2027, 1, 4, 0, 20)
    assert not world.stock_missing({}, now) is False and job.main([file], now) in (0, 3) and json.load(open(file))["acrithis"]["from"] == at(2026, 12, 28)
    said.update(acrithis="January 3, 2027", items="Forma, 10,000 Kuva, Orokin Catalyst", natahgasa="January, 4th")
    assert job.main([file], now) == 0
    new = json.load(open(file))
    assert new["acrithis"]["from"] == new["natahgasa"]["from"] == at(2027, 1, 4) and new["acrithis"]["items"][2] == ["Orokin Catalyst", ""]
    # a page that's gone or says nothing: what was known stays
    pages["Reset"], said["items"] = "down", ""
    assert job.main([file], now + 60) == 3 and "Can't read Acrithis" in capsys.readouterr().out
    pages.update(dict.fromkeys(job.PAGES.values(), "down"))
    assert job.main([file], now + 120) == 1
    # without the file from before, right after a new rotation, nobody can tell if those are the new ones
    pages.clear()
    os.remove(file)
    assert job.main([file], at(2027, 1, 7, 0, 20)) == 0 and json.load(open(file))["coda"]["weapons"] == {}
    job.main([file], at(2027, 1, 7, 1))
    assert json.load(open(file))["coda"]["weapons"] == {}
    assert job.main([file], at(2027, 1, 7, 13)) == 0 and json.load(open(file))["coda"] == {"from": at(2027, 1, 7), "weapons": {"Coda Bubonico": ["Electricity", 54.0]}}


def test_day_and_night_match_the_game():
    bounty = world.read(world_now(), SEEN)["bounty"]
    said = lambda now, b: {c["name"]: (c["state"], world.left_text(c["until"] - now), c["next"]) for c in world.cycles(now, b)}
    assert said(SEEN, bounty) == {"Cetus": ("Day", "11m 22s", "Night"), "Orb Vallis": ("Warm", "47s", "Cold"), "Cambion Drift": ("Fass", "11m 22s", "Vome"),
                                  "Zariman": ("Grineer", "1h 1m", "Corpus"), "Duviri": ("Anger", "1h 0m", "Envy")}
    for c, d in zip(world.cycles(SEEN, bounty), world.cycles(SEEN)):                     # without the world state: a minute off at most
        assert c["state"] == d["state"] and abs(c["until"] - d["until"]) < 90
    later = said(SEEN + 3 * 3600, bounty)                                              # (an old one still works, the Zariman changed hands once)
    assert later["Zariman"][0] == "Corpus" and later["Cetus"][0] == "Night" and later["Duviri"][0] == "Envy"
    day, week = world.resets(SEEN)
    assert time.gmtime(day)[:5] == (2026, 12, 25, 0, 0) and time.gmtime(week)[:5] == (2026, 12, 28, 0, 0) and time.gmtime(week)[6] == 0
    assert [world.left_text(s) for s in (-3, 59, 60, 3599, 3600, 90_000)] == ["0s", "59s", "1m 0s", "59m 59s", "1h 0m", "1d 1h"]


def test_the_arbitration_schedule_and_its_tiers():
    got = world.arbitrations(SEEN, 3)
    assert [(a["tier"], a["mission"], a["name"], a["planet"]) for a in got] == [
        ("F", "Defection", "Yursa", "Neptune"), ("SP", "Survival", "Titan", "Saturn"), ("D", "Defense", "Sangeru", "Sedna")]
    assert got[0]["start"] <= SEEN < got[1]["start"] == got[0]["start"] + 3600 and got[0]["bonus"] == 30
    every = {node: (world.places()[node]["mission"], world.tier(node)) for node in world.ARBY_NODES.split()}
    assert all((t == "SP") == ("Survival" in m or m == "Disruption") for m, t in every.values()) and {t for _m, t in every.values()} == set(world.TIERS)
    assert {a["tier"] for a in world.arbitrations(SEEN, 500, ("S", "A"))} == {"S", "A"}
    assert {a["name"] for a in world.arbitrations(SEEN, 2000, find="ceres INTER")} == {"Cinxia"}
    assert world.arbitrations(world.last_arbitration() + 5) == [] and len(world.arbitrations(world.last_arbitration() - 5)) == 1
    assert len(world.arbitrations(world.ARBY_FROM - 7200, 3)) == 1                       # (a PC whose clock is wrong)


def test_reading_the_world_state():
    w = world.read(world_now(), SEEN)
    assert w["sortie"] == {"until": SEEN + 3600, "boss": "Nef Anyo", "missions": [
        {"mission": "Rescue", "where": "Larissa (Neptune)", "rule": "Snipers only"}, {"mission": "Disruption", "where": "Tau", "rule": "More magnetic damage"}]}
    assert w["archon"]["boss"] == "Amar" and w["baro"] == {"from": 1798207200, "until": 1798380000, "where": "Kronia Relay (Saturn)"}
    assert w["varzia"] == {"until": 1799349600, "art": ["trapperprime"]} and (w["circuit"]["frames"], w["circuit"]["weapons"]) == (["Saryn", "Nova"], ["Nami Solo"])
    assert w["alerts"] == [{"until": SEEN + 3600, "mission": "Disruption", "where": "Olympus (Mars)", "rewards": ["Umbra Forma"], "art": ["formaumbra"]}]
    assert w["invasions"] == [{"where": "Pallas (Ceres)", "done": 16, "rewards": ["Snipetron Vandal Receiver", "3x Fieldron"], "good": True},
                              {"where": "Themisto (Jupiter)", "done": 36, "rewards": ["3x Fieldron"], "good": False}]
    assert world.next_change(w, SEEN) == SEEN + 3600 and world.next_change({}, SEEN) is None
    # something in it changed: only that part is missing
    odd = world.read({**world_now(), "Sorties": "soon", "Invasions": [{"Node": "SolNode53", "Goal": 0}], "Alerts": None}, SEEN)
    assert odd["sortie"] is None and odd["invasions"] == [] and odd["alerts"] == [] and odd["baro"] == w["baro"]
    assert world.read("no", SEEN)["bounty"] is None


def test_where_the_strips_pictures_are():
    assert world.art("saryn").startswith("/Lotus/Interface/Icons/StoreIcons/Warframes/Saryn.png!") and world.art("nobody") == ""
    assert world.art("vaubanprime") == world.art(world.art_key("/Lotus/Powersuits/Trapper/TrapperPrime")) != ""            # (its name in the game's files)
    assert world.art_key("Nami Solo") == "namisolo" and world.art("namisolo") and world.art("baro")
    assert all(world.art(f"enemy:{world.places()[node]['enemy'].lower()}") for node in world.ARBY_NODES.split())


def test_a_box_with_round_corners():
    w, h = 40, 20
    px = cards.tile(w, h, 6, "#303030", "#101010", "#ffffff", glow="#ff0000", strong=0.5)
    at = lambda x, y: tuple(px[(y * w + x) * 4:(y * w + x) * 4 + 4])
    assert len(px) == w * h * 4 and at(0, 0)[3] == 0 and at(w - 1, h - 1)[3] == 0 and at(20, 0) == at(0, 10) == (255, 255, 255, 255)
    assert at(2, 10)[0] > at(38, 10)[0] and at(32, 2)[0] > at(32, 17)[0]                                               # the glow at the left, lighter at the top
    assert len(cards.tile(3, 2, 10, "#303030", "#101010")) == 3 * 2 * 4                                                # (smaller than its corners)
    white = b"\xff" * (50 * 50 * 4)
    assert set(cards.ghost(white, 0.2)[3::4]) == {51}
    part = cards.corner(white, 50, 30, 8)
    assert len(part) == 50 * 30 * 4 and part[20 * 200 + 3] == 0 and part[20 * 200 + 49 * 4 + 3] == 255 and part[49 * 4 + 3] < 40


def test_the_worlds_file_stays_off_github():
    ignored = open(os.path.join(os.path.dirname(core.__file__), ".gitignore"), encoding="utf-8").read().split()
    assert "reliquary_world_now.json" in ignored


# ---------- the relic reward screen (reliquary_rewards) ----------

GOT_REWARDS = "{:.3f} Script [Info]: ProjectionRewardChoice.lua: Got rewards\r\n"
REWARDS_SHUT = "{:.3f} Script [Info]: ProjectionRewardChoice.lua: Relic reward screen shut down\r\n"


def test_reward_log_says_when_the_screen_opens_and_how_late_the_log_was(data_dir):
    _write_log(_log_head() + GOT_REWARDS.format(50) + REWARDS_SHUT.format(60))
    log, at = rewards.RewardLog(), lambda t: LOG_BEGAN + t
    assert log.look(at(70)) is None and log.look(at(71)) is None    # what was in it before is over
    _write_log(GOT_REWARDS.format(100)[:-20], "ab")
    assert log.look(at(100.2)) is None                              # half a line
    _write_log(GOT_REWARDS.format(100)[-20:], "ab")
    assert log.look(at(101.5)) == "open" and log.late == pytest.approx(1.5)
    assert log.look(at(102)) is None
    _write_log(REWARDS_SHUT.format(110), "ab")
    assert log.look(at(110)) == "closed"
    _write_log(GOT_REWARDS.format(200) + "209.000 Sys [Info]: x\r\n", "ab")
    assert log.look(at(209)) == "open" and log.late == pytest.approx(9)
    _write_log(GOT_REWARDS.format(300), "ab")
    assert log.look(at(314)) is None                                # nothing left to pick
    _write_log(GOT_REWARDS.format(400) + REWARDS_SHUT.format(410), "ab")
    assert log.look(at(411)) == "closed"                            # both at once: too late


def test_reward_log_doesnt_believe_a_clock_thats_off_and_follows_a_restart(data_dir):
    _write_log(_log_head())
    log = rewards.RewardLog()
    log.look(LOG_BEGAN)
    _write_log(GOT_REWARDS.format(100) + "102.000 Sys [Info]: x\r\n", "ab")
    assert log.look(LOG_BEGAN + 5000) == "open" and log.late == pytest.approx(2)            # the PC's clock was changed: only the log's own times count
    _write_log(_log_head("Wed Dec 23 06:26:40 2026") + GOT_REWARDS.format(8))                # the game was started again
    assert log.look(LOG_BEGAN + 7200 + 9) == "open" and log.late == pytest.approx(1)
    os.remove(core.GAME_LOG)
    with pytest.raises(FileNotFoundError):
        log.look()


def test_where_the_reward_names_are():
    assert rewards.names_area(0, 0, 1920, 1080) == (400, 300, 1120, 250)
    assert rewards.names_area(100, 50, 2560, 1440) == (633, 450, 1493, 333)
    assert rewards.names_area(0, 0, 3440, 1440)[2:] == (1493, 333)              # ultrawide: as big as in 16:9, in the middle
    assert rewards.card_places((400, 300, 1120, 250), [{"name_box": (544, 429, 178, 33)}]) == [(633, 552)]


def _reward(slug, price, ducats=15, **more):
    return {"slug": slug, "name": slug, "price": price, "thin": False, "sales": 50, "ducats": ducats, "outlook": ("", "", ""), "set": None,
            "later": None, "past": None, **more}


def _its_set(price=50, done=False, left=2, need=False, extra=0):
    return {"name": "X Prime", "price": price, "done": done, "left": left, "need": need, "extra": extra, "parts": [], "built": None, "mastered": None}


def test_which_reward_to_take():
    pick = lambda *rows: rewards.choose(list(rows))
    assert pick(_reward("a", 5), _reward("b", 20), None) == (1, "most plat")
    assert pick(_reward("a", 20), _reward("b", 21)) == (1, "a bit more")
    assert pick(_reward("a", 15), _reward("b", 9, set=_its_set(done=True, left=0, extra=20))) == (1, "finishes a set")
    assert pick(_reward("a", 60), _reward("b", 9, set=_its_set(done=True, left=0, extra=20)))[0] == 0              # not when that's worth less
    assert pick(_reward("a", 3), _reward("b", 2, ducats=100)) == (1, "most ducats")
    # d, Dec 26: "Make it 10p", and it shouldn't say anything's better for ducats
    assert pick(_reward("a", 8), _reward("b", 2, ducats=100)) == (1, "most ducats") and pick(_reward("a", 12), _reward("b", 2, ducats=100))[0] == 0
    assert pick(_reward("a", 3, ducats=100), _reward("b", 2, ducats=100)) == (0, "a bit more")
    assert pick(_reward("a", 20), _reward("b", 2, ducats=100))[0] == 0
    assert pick(_reward("a", 20), _reward("b", 18, later={"price": 40, "when": "June"})) == (1, "going up")
    assert pick(_reward("a", 20, thin=True), _reward("b", 19)) == (1, "safer price")
    assert pick(_reward("a", 10), _reward("b", 10, set=_its_set(need=True)))[0] in (0, 1)
    assert pick(_reward("a", 7), _reward("a", 7)) == (0, "")                     # all the same
    assert pick(None, None) == (None, "") and pick() == (None, "")
    assert pick(_reward("a", None, ducats=0)) == (None, "")
    soon = ("↓ Varzia from Jan 7", "", "soon")
    assert pick(_reward("a", 20, outlook=soon, later={"price": 90, "when": "June"}), _reward("b", 21))[0] == 1


def test_what_a_reward_card_says():
    says = lambda **more: rewards.says(_reward("a", more.pop("price", 20), **more))
    assert says() == []
    assert says(outlook=("↓ Varzia from Jan 7", "", "soon"), sales=3) == [("Varzia from Jan 7", "down"), ("3 sold a week", "")]
    assert says(outlook=("▼20% Dec 12", "", "drop")) == [("down 20% since Dec 12", "down")]
    assert says(outlook=("↓ falling (-12%)", "", "falling")) == [("down 12% lately", "down")]
    assert says(outlook=("▲80% Dec 20", "", "jump"), price=2) == []             # cheap ones go up and down for no reason
    assert says(later={"price": 33, "when": "late June"}) == [("about 33p by late June", "up")]
    assert says(past={"kind": "low", "usual": 26.2, "why": ""}) == [("usually 26p", "")]


def test_knows_what_a_part_does_for_its_set(data_dir, web):
    cat = CATALOGUE + [mk_item("ash_prime_blueprint", "Ash Prime Blueprint", ["prime", "warframe", "blueprint"], ducats=15, id="id-ash-bp")]
    core.save_cache("pc", {"ash_prime_set": {"steady": 90, "n_steady": 40}, "ash_prime_systems_blueprint": {"steady": 50, "n_steady": 30},
                           "ash_prime_blueprint": {"steady": 10, "n_steady": 30}, "akstiletto_prime_barrel": {"steady": 40, "n_steady": 1}})
    assert rewards.Knows(cat, core.load_relic_data()).rows(["ash_prime_blueprint"])[0]["set"]["parts"] == []              # it isn't known what you have
    core.save_my_items({"ash_prime_blueprint": {"have": 1}, "ash_prime_set": {"have": 0, "built": 0, "mastered": True}}, time.time())
    knows = rewards.Knows(cat, core.load_relic_data())
    systems, bp, barrel, nothing = knows.rows(["ash_prime_systems_blueprint", "ash_prime_blueprint", "akstiletto_prime_barrel", "forma"])
    assert systems["price"] == 50 and systems["ducats"] == 100 and nothing is None
    parts = [{"name": "Ash Prime Systems Blueprint", "have": 0, "need": 1, "this": True}, {"name": "Ash Prime Blueprint", "have": 1, "need": 1, "this": False}]
    assert systems["set"] == {"name": "Ash Prime", "price": 90, "parts": parts, "built": False, "mastered": True, "done": True, "left": 0, "need": False, "extra": 30}
    assert not bp["set"]["done"] and bp["set"]["left"] == 1 and not bp["set"]["need"]      # you have one already
    assert barrel["thin"] and barrel["set"] is None
    assert knows.names["Akstiletto Prime Barrel"] == "akstiletto_prime_barrel"
    assert rewards.choose([systems, bp, barrel, nothing]) == (0, "finishes a set")
    assert knows.rows([]) == []


def test_forma_has_how_many_you_own_and_no_price(data_dir, web):
    inv = {"MiscItems": [{"ItemType": "/Lotus/Types/Items/MiscItems/Forma", "ItemCount": 31}, {"ItemType": "/Lotus/Types/Items/MiscItems/FormaUmbra", "ItemCount": 2}],
           "Recipes": [{"ItemType": "/Lotus/Types/Recipes/Components/FormaBlueprint", "ItemCount": 81}]}
    have = core.aleca_dat_forma(inv)
    assert have == {"built": 31, "blueprints": 81} and core.aleca_dat_forma({}) == {"built": 0, "blueprints": 0}
    core.save_my_items({}, 1.0)
    assert core.load_forma() is None
    assert rewards.Knows(CATALOGUE, core.load_relic_data()).rows([rewards.FORMA]) == [None]         # not known: no card
    core.save_my_items({}, 1.0, (), have)
    core.save_cache("pc", {"soma_prime_barrel": {"steady": 5, "n_steady": 30}})
    knows = rewards.Knows(CATALOGUE, core.load_relic_data())
    assert knows.names["Forma Blueprint"] == rewards.FORMA
    forma, soma = knows.rows([rewards.FORMA, "soma_prime_barrel"])
    assert forma["forma"] == have and forma["price"] is None
    assert rewards.choose([forma, soma])[0] == 1 and rewards.choose([forma]) == (None, "")


def test_read_names_finds_forma_when_asked_to():
    r = core.ScreenReader()
    r._tell = lambda line: {"ok": True} if line.startswith("names ") else {"names": [["Forma Blueprint", 10, 90, 129, 14, 139, ""]]}
    found, = r.read_names(100, 200, 500, 300, (), {"Forma Blueprint": "forma"})
    assert (found["slug"], found["name_box"]) == ("forma", (110, 290, 129, 14))


def test_made_up_rewards_come_out_of_the_relics():
    names = {"Akstiletto Prime Barrel": "akstiletto_prime_barrel"}
    contents = {"Axi A1": {"Radiant": {"Akstiletto Prime Barrel": 20, "Forma Blueprint": 80}}}
    assert rewards.made_up(["Axi A1"], contents, names) == ["akstiletto_prime_barrel"] * 4


def test_saved_prices_are_kept_until_they_change(data_dir, monkeypatch):
    assert core.saved_prices("pc") == {}                            # nothing saved yet
    core.save_cache("pc", {"soma_prime_barrel": {"steady": 5}})
    first = core.saved_prices("pc")
    assert first == core.load_cache("pc") and core.saved_prices("pc") is first
    core.save_cache("pc", {"soma_prime_barrel": {"steady": 6}, "ash_prime_set": {"steady": 90}})
    assert core.saved_prices("pc")["soma_prime_barrel"]["steady"] == 6
    assert core.saved_prices("xbox") == {} and core.saved_prices("pc")
    monkeypatch.setattr(core, "load_cache", lambda platform: {})     # the file was in use: that isn't kept
    core._prices_read.update(key=None)
    assert core.saved_prices("pc") == {}
    monkeypatch.undo()


def test_past_prices_read_at_once_are_the_same(data_dir):
    items = [i for i in CATALOGUE if core.is_prime_part(i, False)][:2]
    day = int(NOW // core.DAY)
    core.record_price_history("pc", {i["slug"]: {day - k: (10 + n, 10 + n, 9) for k in range(1, 9)} for n, i in enumerate(items)})
    one, many = core.PastPrices("pc"), core.PastPrices("pc")
    many.load([(i, 0) for i in items])
    assert set(many._days) == {i["slug"] for i in items}
    assert [many.at(i, NOW) for i in items] == [one.at(i, NOW) for i in items] == [(10, False), (11, False)]


def test_past_prices_know_whats_checked_before_the_days_are_there(data_dir, monkeypatch):
    item = next(i for i in CATALOGUE if core.is_prime_part(i, False))
    day = int(NOW // core.DAY)
    core.record_price_history("pc", {item["slug"]: {day - 1: (10, 10, 9)}})
    db = core.sqlite3.connect(core.PRICE_HISTORY_DB)
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS checked (platform TEXT, slug TEXT, ts REAL, PRIMARY KEY (platform, slug))")
        db.execute("INSERT INTO checked VALUES ('pc', ?, ?)", (item["slug"], NOW))
    db.close()
    past, had = core.PastPrices("pc"), []

    class Days(dict):                                                    # (the window asks missing() while a thread reads them)
        def __setitem__(self, key, value):
            had.append(item["slug"] in past._checked)
            super().__setitem__(key, value)
    past._days = Days()
    past.load([(item, 0)])
    assert had and all(had)


# ---------- Roll grades and Roll odds (reliquary_rolls). d, Dec 26: "Let's build our own"

SOBEK_INFO = {"weapons": {"/W/Sobek": ["Sobek", 1.0], "/W/Furis": ["Furis", 1.2]}, "rivens": {}}
SOBEK_KINDS = {"Sobek": "Shotgun", "Furis": "Pistol"}


def shown_at(stat, roll, kind="Shotgun", weapon="Sobek", shape=(3, 1), neg=False):
    """What a riven's card says for a stat that rolled that well (0 to 1)."""
    _path, disposition, bases = core._riven_base(weapon, kind)
    return core._riven_stat({"Tag": core._riven_tag(stat, kind), "Value": roll * core._RIVEN_ROLL}, core._RIVEN_FACTOR[shape][neg], kind, disposition, bases)["text"].split(" ")[0]


def riven_card(mid, name, pos, neg=(), foot=("MR 12", "0215"), big=True, roll=0.5, weapon="Sobek", kind="Shotgun"):
    """The lines of one riven on the reroll screen, 1920x1080, where the game has them: [(text, middle, top, how high)]."""
    size, step, last, shape = (21, 22.75, 844) if big else (17, 18, 820), None, None, (len(pos), len(neg))
    size, step, last = size
    words = {"Magazine": "Magazine Capacity", "Crit Damage": "Critical Damage", "Crit Chance": "Critical Chance"}
    stats = [f"{shown_at(s, roll, kind, weapon, shape)} {words.get(s, s)}" for s in pos] + [f"{shown_at(s, roll, kind, weapon, shape, True)} {words.get(s, s)}" for s in neg]
    rows = [(t, mid, last - step * (len(stats) - 1 - k), size) for k, t in enumerate(stats)]
    rows += [(t, mid, rows[0][2] - step * (1.2 * (len(name) - k)), size + 3) for k, t in enumerate(name)]
    return rows + [(t, mid + side * size * 5, last + step * 1.6, size) for t, side in zip(foot, (-1, 1)) if t]


class ScreenOf:
    """core.ScreenReader, for lines made by riven_card. asked: the areas and passes it was asked for."""

    def __init__(self, *rows):
        self.rows, self.asked = [r for more in rows for r in more], []

    def read(self, x, y, w, h, passes):
        self.asked.append(((x, y, w, h), passes))
        out = []
        for look, _pass in enumerate(passes.split(",")):
            for text, mid, top, high in self.rows:
                wide = len(text) * high * 0.5
                if x <= mid - wide / 2 and mid + wide / 2 <= x + w and y <= top and top + high <= y + h:
                    out.append({"text": text, "pass": look, "words": [(text, mid - wide / 2, top, wide, high)]})
        return out


CONFIRM, CYCLE, FULL_HD = [("CONFIRM", 960, 990, 24)], [("CYCLE FOR 3,500", 960, 990, 24)], (0, 0, 1920, 1080)
OLD_ROLL = dict(name=["Sobek Igni-", "hexalis"], pos=["Status Chance", "Heat", "Zoom"], neg=["Reload Speed"], foot=("MR 12", "041"))
NEW_ROLL = dict(name=["Sobek Sati-toxitis"], pos=["Multishot", "Crit Damage", "Toxin"], neg=["Zoom"], foot=("MR 12", "C 42"))
named = lambda stats: [s for s, _n in stats]


def test_both_rolls_on_the_reroll_screen(data_dir):
    core._write_json(core.DE_ITEMS_FILE, SOBEK_INFO)
    screen = ScreenOf(riven_card(617, big=False, **OLD_ROLL), riven_card(960, **NEW_ROLL), CONFIRM, [("Sobek 3,500 Kuva", 200, 60, 20)])
    what, cards, near = rolls.look_at(screen, FULL_HD, SOBEK_KINDS)
    assert what == "two" and [(c["weapon"], c["side"], c["mr"], c["rolls"], c["fits"]) for c in cards] == [("Sobek", -1, 12, 41, True), ("Sobek", 0, 12, 42, True)]
    assert named(cards[0]["pos"]) == OLD_ROLL["pos"] and named(cards[0]["neg"]) == ["Reload Speed"]
    assert named(cards[1]["pos"]) == NEW_ROLL["pos"] and named(cards[1]["neg"]) == ["Zoom"]
    assert [round(rolls.top_of(c)) for c in cards] == [559, 514]                                   # (over the pictures of the cards, not over their names)
    assert [area[2] * area[3] < limit * 1920 * 1080 for (area, _passes), limit in zip(screen.asked, (0.12, 0.35, 0.05, 0.05))] == [True] * 4        # the button, the cards, each card closer
    assert len(screen.asked) == 4                                                                   # (all of it was clear: no more looks)
    screen.asked.clear()
    assert len(rolls.look_at(screen, FULL_HD, SOBEK_KINDS, near, known=cards)[1]) == 2
    assert screen.asked == [(near, "1m")]                                                           # then only that part of the screen, once: it knows both already
    # you clicked the old one: it's in the middle now, and still on the left
    screen = ScreenOf(riven_card(960, **OLD_ROLL), riven_card(1302, big=False, **NEW_ROLL), CONFIRM)
    assert [(c["side"], c["rolls"]) for c in rolls.look_at(screen, FULL_HD, SOBEK_KINDS)[1]] == [(0, 41), (1, 42)]
    one = ScreenOf(riven_card(960, **OLD_ROLL), CYCLE)
    assert [(rolls.look_at(one, FULL_HD, SOBEK_KINDS)[0], c["side"]) for c in rolls.look_at(one, FULL_HD, SOBEK_KINDS)[1]] == [("one", 0)]
    # d, Dec 26: "it doesn't show the new roll": the riven was there before its button, and then it only looked at that riven
    what, cards, near = rolls.look_at(ScreenOf(riven_card(960, **OLD_ROLL)), FULL_HD, SOBEK_KINDS)
    near = *near[:3], 980 - near[1]                                                                # (so far down in the game)
    assert what == "" and len(cards) == 1 and rolls.which_screen(rolls.boxed(screen.read(*near, "1m"))) == ("", None)
    what, cards, around = rolls.look_at(screen, FULL_HD, SOBEK_KINDS, near, known=cards)
    assert what == "two" and [c["rolls"] for c in cards] == [41, 42] and around == rolls.look_at(screen, FULL_HD, SOBEK_KINDS)[2]
    sure = ScreenOf([("CYCLE THIS RIVEN?", 960, 400, 24), ("YES", 800, 600, 24), ("NO", 1100, 600, 24)], CYCLE)
    assert rolls.which_screen(rolls.boxed(sure.read(*FULL_HD, "1m"))) == ("wait", None)


def test_your_kuva_on_the_reroll_screen():
    """d, Jan 1, on the Kuva budget: "can this use the actual on screen kuva count? that way it works for the first 10 rolls too"."""
    x, y, w, h = rolls.kuva_part(FULL_HD)
    assert (x, x + w) == (1251, 1866) and y < 45 and y + h > 80 and rolls.kuva_part((0, 0, 2560, 1440))[3] == 64       # (where they are on d's screenshots)

    def picture(*numbers, color=(196, 108, 60), bar=(84, 44, 52)):
        """Those numbers the way the game writes them, a small picture in front of each."""
        px, at = bytearray(bytes((*bar, 0)) * (w * h)), 127
        put = lambda x, y, part: px.__setitem__(slice(4 * (y * w + x), 4 * (y * w + x) + 3), bytes(round(b + (c - b) * part) for b, c in zip(bar, color)))
        for number in numbers:
            for k, c in enumerate(number):
                if c == ",":
                    for dy in range(5):
                        put(at, 29 + dy, 1), put(at + 1, 29 + dy, 1)
                    at += 5
                    continue
                for dy in range(14):
                    for dx in range(10):
                        ink = int(rolls.KUVA_DIGITS[int(c) * 70 + dy * 10 // 14 * 7 + dx * 7 // 10])
                        put(at + dx, 17 + dy, min(1, max(0, ink - 2) / 4))
                at += 12
            at += 36
        return w, h, bytes(px)
    four = "320,980,974", "6,454", "15,062,137", "716,335"
    assert rolls.kuva_in(*picture(*four)) == (15_062_137, (196, 108, 60))
    gold = rolls.kuva_in(*picture("12,000", "45", "8,900", "0", color=(100, 172, 188), bar=(20, 20, 20)), known=(196, 108, 60))           # another theme
    assert gold == (8900, (100, 172, 188))
    assert rolls.kuva_in(*picture(*four[:3])) is None and rolls.kuva_in(*picture()) is None and rolls.kuva_in(*picture(*four[:2], "15,06,137", four[3])) is None

    def spent(*steps):
        wallet, out = rolls.Wallet(), [0]
        for step in steps:
            out.append(out[-1] + (wallet.roll(-step) if isinstance(step, int) and step < 0 else wallet.see(*step) if isinstance(step, tuple) else wallet.see(step)))
        return out[1:]
    assert spent(50_000, -3500, 49_100, -3500, 48_100) == [0, 3500, 900, 4400, 1900]                  # the first rolls are cheaper, whatever it thought
    assert spent(50_000, 49_100, -3500, 48_100, -3500) == [0, 900, 900, 1900, 1900]                   # it went down before the new roll could be read
    assert spent(50_000, -3500, -3500, 36_000) == [0, 3500, 7000, 14_000]                             # both with a lock
    assert spent(50_000, -3500, 39_500) == [0, 3500, 10_500]                                          # two that went too fast
    assert spent(-3500, -3500) == [3500, 7000]                                                        # it can't read the number
    assert spent(50_000, -3500, 16_500, 46_500, -3500, 43_000) == [0, 3500, 3500, 3500, 7000, 7000]   # a digit read wrong
    assert spent(50_000, -3500, 43_500, 46_500, -3500, 43_000) == [0, 3500, 6500, 3500, 7000, 7000]   # ...to one that could be right
    assert spent(50_000, -3500, 46_500, (90_000, True), -900, 89_100) == [0, 3500, 3500, 3500, 4400, 4400]              # back from getting more
    assert spent(60_000, -3500, 20_500, 17_000) == [0, 3500, 3500, 3500]                              # the first one was wrong: on from the next


def test_two_rivens_without_a_button_are_the_reroll_screen(data_dir):
    core._write_json(core.DE_ITEMS_FILE, SOBEK_INFO)
    old, new, clicked = riven_card(638, big=False, **OLD_ROLL), riven_card(960, **NEW_ROLL), riven_card(1282, big=False, **NEW_ROLL)
    look = lambda screen, **kw: rolls.look_at(screen, FULL_HD, SOBEK_KINDS, **kw)
    sides = lambda got: (got[0], [(c["side"], c["rolls"]) for c in got[1]])
    assert sides(look(ScreenOf(old, new))) == ("two", [(-1, 41), (0, 42)])
    assert sides(look(ScreenOf(riven_card(960, **OLD_ROLL), clicked))) == ("two", [(0, 41), (1, 42)])
    assert sides(look(ScreenOf(old, new, CYCLE))) == ("two", [(-1, 41), (0, 42)])                  # (that button is from the screen before)
    for one, there in ((old, 638), (new, 960)):                                                     # it only looked at one of them
        near = there - 250, 560, 500, 420
        assert sides(look(ScreenOf(old, new), near=near)) == ("two", [(-1, 41), (0, 42)])
        assert look(ScreenOf(one), near=near)[0] == "" and len(look(ScreenOf(one), near=near)[1]) == 1
    assert look(ScreenOf(riven_card(500, **OLD_ROLL), riven_card(960, **NEW_ROLL)))[0] == ""        # somewhere else: not that screen
    assert look(ScreenOf(old, new, [("YES", 800, 700, 24), ("NO", 1100, 700, 24)]))[0] == "wait"


@pytest.mark.parametrize("stat, read, number", [
    ("Heat", ("+", "104", "14"), 104.4), ("Heat", ("+", "77", "14"), 77.4), ("Heat", ("+", "714", "4"), 74.4), ("Heat", ("+", "1014", "4"), 104.4),
    ("Grineer", ("x", "1", "514"), 1.54), ("Grineer", ("x", "1", "143"), 1.43)])
def test_a_4_read_as_14(stat, read, number):
    said = dict((n, cost) for cost, n in reversed(sorted(core._riven_numbers(stat, *read))))
    plain = float(f"{read[1]}.{read[2]}"[:len(read[1]) + (3 if stat == "Grineer" else 2)])
    assert number in said and (len(read[2]) < 2 or said[number] < said[plain])


def test_a_point_and_a_4_read_as_an_l(data_dir):
    core._write_json(core.DE_ITEMS_FILE, SOBEK_INFO)
    assert core._riven_lines(["O x1L6 Damage to Grineer", "x1.L3 Damage to Corpus"], "Shotgun")[0] == [("Grineer", "x", "1", "46"), ("Corpus", "x", "1", "43")]


def test_what_the_reader_makes_of_a_riven_card(data_dir):
    core._write_json(core.DE_ITEMS_FILE, SOBEK_INFO)
    odd = [(t.replace("-", "O -", 1) if "Zoom" in t else t.replace("%", "0/0") if "Toxin" in t else t, *where) for t, *where in riven_card(960, **NEW_ROLL)]
    assert any("0/0" in t for t, *_ in odd) and any("O -" in t for t, *_ in odd)                    # a locked stat's padlock, and a % gone wrong
    _what, cards, _near = rolls.look_at(ScreenOf(odd, CONFIRM), FULL_HD, SOBEK_KINDS)
    assert cards[0]["fits"] and named(cards[0]["pos"]) == NEW_ROLL["pos"] and named(cards[0]["neg"]) == ["Zoom"]
    # one from a chat link: no button, and only when the numbers are a riven's
    linked = ScreenOf(riven_card(500, **NEW_ROLL))
    assert [(what, cards[0]["side"]) for what, cards, _near in [rolls.look_at(linked, FULL_HD, SOBEK_KINDS)]] == [("", None)]
    wrong = ScreenOf([(re.sub(r"[\d.]+(?=%)", "999.9", t), *where) for t, *where in riven_card(500, **NEW_ROLL)])
    assert rolls.look_at(wrong, FULL_HD, SOBEK_KINDS) == ("", [], None) and len(wrong.asked) == 5                  # (with every closer look too)
    chat = ScreenOf([("[12:30] Ann: WTB [Sobek] riven 100p", 300, 700, 16), ("+15% off", 1500, 300, 20)])
    assert rolls.look_at(chat, FULL_HD, SOBEK_KINDS) == ("", [], None) and len(chat.asked) == 2
    assert rolls.look_at(chat, FULL_HD, SOBEK_KINDS, whole=False) == ("", [], None) and len(chat.asked) == 3 and chat.asked[2] == chat.asked[0]        # only for the button


ZAW_INFO = {"weapons": {"/W/Balla": ["Balla", 1.2]}, "rivens": {}}


def zaw_card(mid, big, *swap):
    """A made-up riven like d's on Dec 26: Gas and Slash have a small picture in front, Gas is locked. swap: {a line: what the reader made of it}."""
    lines = [("Balla Cali-", "+133.6% Finisher Damage"), ("decicta", "+107.2% Gas"), ("", "+113.8% Status Duration"), ("", "-159.1% Slash")]
    swap = dict(pair for more in swap for pair in more.items())
    rows = riven_card(mid, [a for a, _b in lines if a], ["Gas", "Heat", "Cold"], ["Slash"], ("MR 11", "0152"), big, weapon="Balla", kind="Zaw")
    texts = [b for _a, b in lines]
    rows[:4] = [(swap.get(t, t), *where) for t, (_t, *where) in zip(texts, rows)]
    return [(swap.get(t, t), *where) for t, *where in rows if swap.get(t, t)]


def test_a_stat_whose_name_the_reader_lost(data_dir):
    core._write_json(core.DE_ITEMS_FILE, ZAW_INFO)
    want = [("Finisher Damage", 133.6), ("Gas", 107.2), ("Status Duration", 113.8)], [("Slash", 159.1)]
    both = lambda *swap: rolls.look_at(ScreenOf(zaw_card(638, False, *swap), zaw_card(960, True, *swap), CONFIRM), FULL_HD, {"Balla": "Zaw", "Sobek": "Shotgun"})[1]
    for lost in ({}, {"+107.2% Gas": "0+107.2%"}, {"+107.2% Gas": "O +107.20/0 OGas"}, {"+107.2% Gas": "0+107.20/00Gas"}, {"+107.2% Gas": "0+107.270"},              # the picture, or no name at all
                 {"-159.1% Slash": "-159.10/A SIash"}, {"+113.8% Status Duration": "+113.8%"}, {"Balla Cali-": "Balla Call-", "+107.2% Gas": "+107.2%"}):               # l and I look the same
        cards = both(lost)
        assert [(c["weapon"], c["pos"], c["neg"], c["fits"], c["named"], c["mr"], c["rolls"]) for c in cards] == [("Balla", *want, True, True, 11, 152)] * 2, lost
    clear, blurry = zaw_card(960, True), zaw_card(638, False, {"Balla Cali-": "8aIIa Cali-"})      # (the weapon is on the other card)
    assert [(c["weapon"], c["pos"], c["fits"]) for c in rolls.look_at(ScreenOf(blurry, clear, CONFIRM), FULL_HD, {"Balla": "Zaw"})[1]] == [("Balla", want[0], True)] * 2
    # the name of the negative can't be told from the riven's name: it says so, and never a riven without it
    assert [(c["fits"], c["pos"]) for c in both({"-159.1% Slash": "-159.1%"})] == [(False, want[0])] * 2
    assert [c["fits"] for c in both({"-159.1% Slash": ""})] == [False] * 2


def test_looks_that_each_missed_another_name(data_dir):
    core._write_json(core.DE_ITEMS_FILE, ZAW_INFO)
    card = lambda gas, slash: ["Balla Cali-", "decicta", "+133.6% Finisher Damage", gas, "+113.8% Status Duration", slash, "MR 11   152"]
    read = lambda *looks: core.riven_in_picture(_looks(*looks), {"Balla": "Zaw"})
    got = read(card("0+107.2% Gas", "-159.1%"), card("0+107.2%", "-159.1% v Slash"))
    assert got["fits"] and got["named"] and got["looks"] == 2 and got["neg"] == [("Slash", 159.1)] and ("Gas", 107.2) in got["pos"]
    # one stat read as another, with the right one in the riven's name
    got = read(card("+107.2% Gas", "-159.1% Slash")[:4] + ["+113.8% Status Chance", "-159.1% Slash", "MR 11   152"])
    assert got["named"] and ("Status Duration", 113.8) in got["pos"]
    # two names gone: the higher roll is first in the riven's name
    got = read(["Balla Toxi-", "calinus", "+80.4% Gas", "+98.0% Heavy Attack Damage", "+84.3% Toxin"])
    lost = read(["Balla Toxi-", "calinus", "+80.4%", "+98.0% Heavy Attack Damage", "+84.3%"])
    assert got["pos"] == lost["pos"] and lost["fits"] and lost["named"]
    # a name for three positives and only two were seen: not a riven with two, whatever their numbers
    assert not read(["Balla Cali-", "decicta", "+107.2% Gas", "+113.8% Status Duration"])["fits"]
    assert read(["decicta", "+133.6% Finisher Damage", "+107.2% Gas", "+113.8% Status Duration", "-159.1% Slash", "Balla"])["named"] is not False      # (half a name says nothing)
    assert core.riven_in_picture(_looks(card("+107.2% Gas", "-159.1% Slash")[1:]), {"Balla": "Zaw"}, "Balla")["weapon"] == "Balla"


def _seen(pos, neg=(), side=0, fits=True, roll=50.0, rolls_=1, mr=12):
    return {"weapon": "Sobek", "kind": "Shotgun", "pos": [(s, roll) for s in pos], "neg": [(s, roll) for s in neg], "side": side, "fits": fits, "rolls": rolls_, "mr": mr, "rank": 8}


def test_following_a_riven_through_its_rerolls():
    f, a, b, c = rolls.Follow(), _seen(["Heat", "Zoom"]), _seen(["Multishot", "Toxin"], rolls_=2), _seen(["Multishot", "Heat"], rolls_=3)
    at = lambda card, side: {**card, "side": side}
    f.see("one", [a], 0)
    assert f.old is None                                                                           # once isn't enough, it could be misread
    assert f.see("one", [a], 0.2) and rolls.same_riven(f.old, a) and f.new is None
    f.see("wait", [], 1)                                                                           # "Are you sure?"
    f.see("two", [at(a, -1), at(b, 0)], 2)
    assert f.new is None and not f.warn
    assert f.see("two", [at(a, -1), at(b, 0)], 2.2) and rolls.same_riven(f.new, b) and [r["rolls"] for r in f.rolls] == [2]
    assert not f.see("two", [at(a, 0), at(b, 1)], 3)                                                # the other one clicked: nothing's new
    f.see("two", [at(b, 0)], 4)                                                                    # the mouse is over the old one
    f.see("two", [], 5)
    assert rolls.same_riven(f.old, a) and rolls.same_riven(f.new, b) and not f.warn
    # you took the new one and rolled again, before it looked: that's the old one now
    for t in (6, 6.2):
        f.see("two", [at(b, -1), at(c, 0)], t)
    assert rolls.same_riven(f.old, b) and rolls.same_riven(f.new, c) and len(f.rolls) == 2
    f.see("two", [at(b, -1), at(c, 0)], 7)
    assert len(f.rolls) == 2                                                                       # every roll counts once
    f.see("", [], 7.5)
    assert f.screen == "two"                                                                       # one look that missed it
    f.see("", [], 9)
    assert f.screen == "" and f.old and f.new                                                      # gone, but still there to look at


def test_a_riven_without_a_button_waits_a_moment():
    f, a, b = rolls.Follow(), {**_seen(["Heat", "Zoom"], side=None), "named": True}, {**_seen(["Multishot", "Toxin"], side=None), "named": True}
    assert not f.see("", [a], 0) and f.old is None and f.seen_at is None                           # the reroll screen's button could be on its way
    assert f.see("one", [{**a, "side": 0}], 0.3) and rolls.same_riven(f.old, a)
    f.see("", [b, a], 1)                                                                           # the rivens are moving
    assert f.screen == "one" and rolls.same_riven(f.old, a) and f.new is None and f.seen_at == 1
    f.see("two", [{**a, "side": -1}, {**b, "side": 0}], 1.5)
    assert rolls.same_riven(f.new, b)
    f.see("", [], 5)
    f.see("", [b], 6)                                                                              # one from a chat link, a while after
    assert f.screen == "" and rolls.same_riven(f.old, a) and f.seen_at == 1.5
    f.see("", [b], 6.7)
    assert f.screen == "" and rolls.same_riven(f.old, b) and f.seen_at == 6.7


def test_a_new_roll_that_cant_be_read_is_said():
    f, a, b, junk = rolls.Follow(), _seen(["Heat", "Zoom"], side=-1), _seen(["Multishot", "Toxin"]), _seen(["Multishot", "Heat"], fits=False)
    for t in (0, 0.2):
        f.see("two", [a, junk], t)
    assert not f.warn                                                                              # it gets a moment
    f.see("two", [a, junk], 1)
    assert f.see("two", [a, junk], 1.8) and f.warn and f.new is None and rolls.same_riven(f.old, a)
    f.see("two", [a, b], 2)
    assert f.warn and f.see("two", [a, b], 2.2) and not f.warn and rolls.same_riven(f.new, b)
    f.see("two", [a, _seen(["Cold", "Heat"])], 3)
    assert f.new is None and not f.warn                                                            # never the grades of the roll before it
    f = rolls.Follow()                                                                             # the old one can be the one it can't read
    for t in (0, 1, 1.8):
        f.see("two", [{**junk, "side": -1}, b], t)
    assert f.warn == ("old",) and f.old is None and rolls.same_riven(f.new, b)
    f.see("two", [a, b], 2)
    f.see("two", [a, b], 2.1)
    assert not f.warn and rolls.same_riven(f.old, a)
    f.see("two", [{**junk, "side": -1}, b], 3)
    assert f.old is None                                                                           # another riven, and not known which


def test_the_last_new_roll_goes_when_only_one_riven_is_there():
    f, a, b, c, junk = rolls.Follow(), _seen(["Heat", "Zoom"], side=-1), _seen(["Multishot", "Toxin"]), _seen(["Cold", "Heat"]), _seen(["Multishot", "Heat"], fits=False)
    for t in (0, 0.2):
        f.see("two", [a, b], t)
    assert rolls.same_riven(f.new, b)
    f.see("one", [junk], 1)                                                                        # you picked one, and it can't read it there
    assert f.new is None and len(f.rolls) == 1
    f.see("two", [a, junk], 2)
    assert f.new is None                                                                           # not the grades of the roll before it
    for t in (3, 3.2):
        f.see("two", [a, c], t)
    f.see("one", [], 4)
    assert f.new is None and rolls.same_riven(f.old, a) and len(f.rolls) == 2


def test_one_look_is_enough_when_the_name_says_the_same():
    f, a, b = rolls.Follow(), {**_seen(["Heat", "Zoom"], side=-1), "named": True}, {**_seen(["Multishot", "Toxin"]), "named": True}
    f.see("two", [a, b], 0)
    assert rolls.same_riven(f.old, a) and rolls.same_riven(f.new, b) and not f.rolls
    misread = {**b, "pos": [("Multishot", 50.0), ("Toxin", 50.4)]}
    f.see("two", [a, misread], 0.1)
    assert rolls.same_riven(f.new, b)                                                              # one digit: only when it's read that way twice
    f.see("two", [a, misread], 0.2)
    assert rolls.same_riven(f.new, misread) and len(f.rolls) == 1
    c = {**_seen(["Cold", "Magazine"]), "named": True}
    f.see("two", [a, c], 1)
    assert rolls.same_riven(f.new, c) and len(f.rolls) == 1
    f.see("one", [{**a, "side": 0}], 1.1)                                                          # picked right after one look: it still counts
    assert f.new is None and rolls.same_riven(f.rolls[0], c) and len(f.rolls) == 2


def test_rivens_for_sale_like_yours():
    """d, Dec 26: "can show similar (different harmless neg) and identical", about listings "that aren't that similar"."""
    now, stats = 1000 * core.DAY, lambda names: [{"stat": s} for s in names]
    ad = lambda id_, price, pos, neg=(), days=1: {"id": id_, "price": price, "pos": stats(pos), "neg": stats(neg), "ts": now - days * core.DAY}
    msv = ["Multishot", "Viral"]
    found = [ad("near", 50, msv, ["Impact"]), ad("same", 90, ["Viral", "Multishot"], ["Zoom"]), ad("bad", 10, msv, ["Damage"]), ad("other", 5, ["Multishot", "Heat"], ["Zoom"]),
             ad("three", 5, [*msv, "Heat"], ["Zoom"]), ad("none", 20, msv), ad("old", 1, msv, ["Zoom"], days=200), ad("cheap", 40, msv, ["Impact"])]
    like = lambda neg, fine=("Zoom", "Impact"): [(x["id"], x["same"]) for x in core.rivens_listed_like(found, msv, neg, set(fine), now)]
    assert like(["Zoom"]) == [("same", True), ("cheap", False), ("near", False)]                   # identical first, then the cheapest
    assert like([]) == [("none", True)] and like(["Damage"]) == [("bad", True)]                    # none only goes with none, and a harmful one only with itself
    assert like(["Zoom"], ("Anything",)) == [("same", True), ("bad", False), ("cheap", False), ("near", False)]


def test_which_of_two_rolls_is_better():
    r = lambda rate, *prices, same=True: {"rate": rate, "past": [{"price": p, "same": same} for p in prices]}
    assert rolls.better(r("Unclear"), r("Good")) == ("new", "Good instead of Unclear")
    assert rolls.better(r("Top"), r("Decent", 900)) == ("old", "Top instead of Decent")             # the rating goes first
    assert rolls.better(r("Good", 100), r("Good", 80, 300)) == ("new", "the same roll sold for 300p")
    assert rolls.better(r("Good", 100), r("Good", 80, 300, same=False)) == ("new", "a similar roll sold for 300p")         # d: "don't say "same roll" unless identical"
    assert rolls.better(r("Good"), r("Good")) == rolls.better(r(""), r("Trash?")) == ("", "")


def test_the_odds_of_a_good_roll(data_dir, monkeypatch):
    sheet = {**roll_sheet(), "mine": {}, "builds": {}, "fine": {"Sobek": ["Magazine"]}}
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    odds = rolls.Odds("Sobek", "Shotgun", sheet)
    assert len(odds.good) == 24 and len(odds.bad) == 19 and not {"Heat", "Punch Through"} & set(odds.bad)
    # the same as rating every single roll there is
    for shape in ((2, 0), (2, 1), (3, 0)):
        n, hit = 0, 0
        for pos in itertools.combinations(odds.good, shape[0]):
            bads = [[b] for b in odds.bad if b not in pos] if shape[1] else [[]]
            hit += sum(core.rate_riven("Sobek", "Shotgun", list(pos), bad, sheet)["rank"] in core.RIVEN_RANKS[:3] for bad in bads) / len(bads)
            n += 1
        assert odds.chance("Good", shape) == pytest.approx(hit / n) and hit, shape
    assert all(sum(odds.table(shape).values()) == pytest.approx(1) for shape in rolls.SHAPES)
    assert odds.chance("Good") == pytest.approx(sum(odds.chance("Good", s) for s in rolls.SHAPES) / 4)
    rows = odds.locks("Good")
    free, best = next(x for x in rows if not x["lock"]), rows[0]
    assert best["lock"] in (("Multishot", True), ("Toxin", True)) and best["chance"] > 3 * free["chance"] and best["kuva"] < free["kuva"]
    assert best["kuva"] == pytest.approx(7000 / best["chance"]) and free["kuva"] == pytest.approx(3500 / free["chance"])
    mine = odds.locks("Good", (3, 1), [("Multishot", True), ("Heat", False), ("Zoom", False), ("Slam Damage", True)])
    assert {x["lock"] for x in mine} == {None, ("Multishot", True), ("Zoom", False)}                 # (Heat can't be a negative)
    assert odds.table((3, 0), ("Zoom", False)) == {}                                                # no negative to lock on that one
    nothing = rolls.Odds("Furis", "Pistol", sheet).locks("Good")
    # only a stat that rolled good enough gets locked on the way: as many rolls as rolling it takes
    picky, rnd, spent, tries = odds.locks("Good", least=0.6), random.Random(4), 0, 1500
    way, cost = next(x for x in picky if not x["lock"])["way"], {(x["lock"], x["shape"]): x["kuva"] for x in picky if x["worth"]}
    for _ in range(tries):
        while True:
            spent, shape = spent + 3500, rnd.choice(rolls.SHAPES)
            pos = rnd.sample(odds.good, shape[0])
            neg = rnd.choice([s for s in odds.bad if s not in pos]) if shape[1] else None
            if odds.rank(pos, neg) <= core.RIVEN_RANKS.index("Good"):
                break
            can = [cost[k, shape] for k in [(s, True) for s in pos if rnd.random() >= 0.6] + [(neg, False)] if (k, shape) in cost]
            if can:
                spent += min(can)
                break
    assert free["way"] < way < free["kuva"] and spent / tries == pytest.approx(way, rel=0.08)
    assert all(x["chance"] == 0 and x["rolls"] is x["kuva"] is None and not x["worth"] for x in nothing) and nothing[0].get("way") is None
    assert [rolls.kuva_of(n) for n in (0, 8, 9, 200)] == [900, 3150, 3500, 3500] and rolls.kuva_of(50, True) == 7000


def test_the_odds_of_a_roll_you_pick(data_dir, monkeypatch):
    """d, Dec 26: "someone might want ms,fr,x,-harmless / x would equal either sc, sd, cd / harmless can be any harmless neg"."""
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    W, odds = rolls.Wish, rolls.Odds("Sobek", "Shotgun", {})
    wish = W([["Multishot"], ["Fire Rate"], ["Status Chance", "Status Duration", "Crit Damage"]], [W.HARMLESS], {"Zoom", "Impact", "Status Chance"})
    assert wish.fit(("Crit Damage", "Fire Rate", "Multishot"), "Zoom") and wish.fit(("Status Chance", "Multishot", "Fire Rate"), "Impact")
    assert not wish.fit(("Crit Damage", "Fire Rate", "Multishot"), "Damage") and not wish.fit(("Crit Damage", "Fire Rate", "Multishot"), None)
    assert not wish.fit(("Crit Damage", "Status Chance", "Multishot"), "Zoom") and not wish.fit(("Fire Rate", "Multishot"), "Zoom")           # x is one of them, and it needs all three
    two = W([["Toxin", "Heat"], ["Toxin", "Heat"], []])
    assert two.fit(("Heat", "Toxin"), None) and two.fit(("Heat", "Cold", "Toxin"), "Zoom") and not two.fit(("Heat", "Cold"), None)            # one stat can't fill two places
    assert W([["Heat"]], [W.NO_NEG, "Zoom"]).neg_fit(None) and not W([["Heat"]], [W.NO_NEG]).neg_fit("Zoom") and W([], [W.HARMLESS], {"Anything"}).neg_fit("Damage")
    assert wish == W([["Fire Rate"], ["Crit Damage", "Status Chance", "Status Duration"], ["Multishot"]], [W.HARMLESS], ["Impact", "Zoom", "Status Chance"]) and len({wish, two, wish}) == 2
    for w in (wish, two, W([["Multishot"]], [W.NO_NEG, W.HARMLESS], {"Zoom"})):                     # the same as looking at every single roll there is
        for shape in rolls.SHAPES:
            for lock in (None, ("Multishot", True), ("Heat", True), ("Zoom", False)):
                hit = n = 0
                for pos in itertools.combinations(odds.good, shape[0]):
                    if lock and lock[1] and lock[0] not in pos or lock and not lock[1] and (lock[0] in pos or not shape[1]):
                        continue
                    bads = [None] if not shape[1] else [lock[0]] if lock and not lock[1] else [b for b in odds.bad if b not in pos]
                    n, hit = n + 1, hit + sum(w.fit(pos, b) for b in bads) / len(bads)
                assert odds.chance(w, shape, lock) == pytest.approx(hit / n if n else 0), (shape, lock)
    rows = odds.locks(wish)
    free = next(x for x in rows if not x["lock"])
    assert [(x["lock"], x["shape"]) for x in rows if x["worth"]] == [(("Multishot", True), (3, 1)), (("Fire Rate", True), (3, 1))]
    assert rows[0]["kuva"] < free["way"] < free["kuva"] / 5                                         # locking one on the way is a lot cheaper
    gas = odds.locks(W([["Gas"], ["Heat"]]), splice=("Gas", (3, 1)))                                # a spliced stat never rolls, but it stays by itself: that's no lock
    free = next(x for x in gas if not x["lock"])
    assert ("Gas", True) not in {x["lock"] for x in gas} and {x["shape"] for x in gas} == {(3, 1)} and free["kuva"] == pytest.approx(3500 / free["chance"])
    assert free["chance"] == pytest.approx(2 / len(odds.good)) and next(x for x in gas if x["lock"] == ("Heat", True))["chance"] == pytest.approx(1)
    assert next(x for x in odds.locks(W([["Gas"], ["Heat"]])) if not x["lock"])["way"] is None      # without a splice it never gets there


def test_a_lock_that_only_keeps_the_shape(data_dir, monkeypatch):
    """d, Dec 28: "It should tell me to lock something to keep it a 3p1n". What it says that takes, played out."""
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    odds, wish, rng = rolls.Odds("Sobek", "Shotgun", {}), rolls.Wish([["Multishot"], ["Crit Damage"]], shape=(3, 1)), random.Random(5)
    assert not wish.fit(("Multishot", "Crit Damage", "Heat"), None) and not wish.fit(("Multishot", "Crit Damage"), "Zoom") and wish.fit(("Multishot", "Crit Damage", "Heat"), "Zoom")
    assert odds.chance(wish, (3, 0)) == 0 and odds.chance(wish) == pytest.approx(odds.chance(wish, (3, 1)) / 4)
    rows = odds.locks(wish)
    free, cost = next(x for x in rows if not x["lock"]), {x["lock"]: x["kuva"] for x in rows if x["worth"]}
    hold = free["hold"][("Corpus", False), (3, 1)]
    assert set(cost) == {("Multishot", True), ("Crit Damage", True)} and hold < free["way"] and not set(cost) & {lock for lock, _shape in free["hold"]}
    spent, tries = 0, 20000
    for _ in range(tries):
        while True:                                      # -Corpus locked: the three positives are new every time
            spent, pos = spent + 7000, rng.sample([s for s in odds.good if s != "Corpus"], 3)
            if wish.fit(pos, "Corpus"):
                break
            if {"Multishot", "Crit Damage"} & set(pos):
                spent += cost["Multishot", True]
                break
    assert spent / tries == pytest.approx(hold, rel=0.03)
    good, other = rolls.Rated("Good", (3, 1)), rolls.Rated("Good", None)
    assert good == other == "Good" and rolls.only_shape(good) == (3, 1) and rolls.only_shape(other) is None
    assert rolls.only_shape(rolls.Wish([["Heat"], ["Cold"], ["Toxin"]], ["Zoom"])) == (3, 1) and rolls.only_shape(rolls.Wish([["Heat"]])) is None


def test_a_plan_for_a_splice_takes_what_it_says(data_dir, monkeypatch):
    """d, Dec 26: "add 1, 2, 3", 2 being which two stats to get, what to lock, and the rolls and Kuva for each step. Rolls like that a few thousand times."""
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    stat = lambda s, how: {"stat": s, "how": how, "text": s, "grade": core.riven_grade(how * core._RIVEN_ROLL)}
    for weapon, kind, pos, neg, least in (("Sobek", "Shotgun", [["Corrosive"], ["Multishot", "Damage"]], (), 0), ("Sobek", "Shotgun", [["Weak Point Crit Chance"]], ("Zoom",), 0.5),
                                          ("Nikana", "Melee", [["Slam Damage"], ["Crit Damage"]], (), 0)):
        rng, odds, wish = random.Random(3), rolls.Odds(weapon, kind, {}), rolls.Wish(pos, neg)
        plan, spent, tries = rolls.Plan(odds, wish, least), 0, 2500

        def roll(shape, pos=(), neg=None):
            pos = list(pos) + [stat(s, rng.random()) for s in rng.sample([s for s in odds.good if s not in {x["stat"] for x in (*pos, *([neg] if neg else ()))}], shape[0] - len(pos))]
            on = {x["stat"] for x in pos}
            return {"pos": pos, "neg": [neg or stat(rng.choice([s for s in odds.bad if s not in on]), rng.random())] if shape[1] else []}
        for _ in range(tries):
            r = roll(rng.choice(rolls.SHAPES))
            spent += 3500
            while not wish.fit([x["stat"] for x in r["pos"]], r["neg"][0]["stat"] if r["neg"] else None):
                here, shape, every = plan.on(r), (len(r["pos"]), len(r["neg"])), r["pos"] + r["neg"]
                if here["do"] == "splice":
                    on = {x["stat"]: x for x in every}
                    pair = next(p for p in plan.pairs if set(p) <= set(on))
                    neg = next((x for x in r["neg"] if x["stat"] not in pair), None)
                    r = roll(shape, [x for x in r["pos"] if x["stat"] not in pair] + [stat(plan.stat, 1)], neg)
                    continue
                keep = [x for x in r["pos"] if x["stat"] == plan.stat]
                if here["do"] == "roll":
                    r = roll(rng.choice(rolls.SHAPES))
                else:
                    held = [x for x in every if here["lock"] and x["stat"] == here["lock"][0]]
                    r = roll(shape, keep + [x for x in held if here["lock"][1]], next((x for x in held if not here["lock"][1]), None))
                spent += 7000 if here["lock"] else 3500
        assert spent / tries == pytest.approx(plan.all, rel=0.06), plan.stat
        steps = plan.steps()
        assert sum(x["kuva"] or 0 for x in steps) == pytest.approx(plan.all) and [x["do"] for x in steps].index(f"Splice them into {plan.stat}") >= 1


def test_rolls_for_a_god_roll_with_a_splice(data_dir, monkeypatch):
    """d, Jan 1: "for spliced rivens, the spliced stat is auto locked, and you can lock 1 more stat". What to roll counts those too, with the splice that takes the least."""
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    monkeypatch.setattr(core, "riven_harmless", lambda *a: ["Zoom", "Recoil"])
    assert rolls.one_splice([["Multishot"], ["Heat", "Viral"], ["Gas"]]) == [[["Multishot"], ["Heat"], ["Gas"]]]            # (one splice a riven, so not Viral with Gas)
    assert rolls.one_splice([["Viral"], ["Gas"], ["Heat"]]) == []
    odds, key = rolls.Odds("Sobek", "Shotgun", {}), rolls.costs_key("Sobek", "Shotgun", {})
    monkeypatch.setattr(rolls, "god_roll", lambda *a: ([["Multishot"], ["Crit Damage"], ["Viral", "Corrosive"]], True))
    got = rolls.roll_costs("Sobek", "Shotgun", {})
    plans = [rolls.Plan(odds, rolls.Wish([["Multishot"], ["Crit Damage"], [s]], [rolls.Wish.HARMLESS], ["Zoom", "Recoil"], (3, 1))) for s in ("Viral", "Corrosive")]
    best = min(plans, key=lambda plan: plan.all)
    assert got["splice"] and got["god_kuva"] == round(best.all) and got["god_rolls"] == round(sum(best.rolls.values())) and rolls.costs_key("Sobek", "Shotgun", {}) != key
    monkeypatch.setattr(rolls, "god_roll", lambda *a: ([["Gas"], ["Crit Damage"], ["Viral"]], True))
    assert rolls.roll_costs("Sobek", "Shotgun", {})["god_rolls"] is None


def test_what_to_do_with_a_riven_for_a_splice(data_dir, monkeypatch):
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    odds = rolls.Odds("Sobek", "Shotgun", {})
    goal = rolls.Goal(odds, rolls.Wish([["Gas"], ["Multishot"]], ["Zoom"]))
    plan, r = goal.plan, lambda pos, neg=("Impact",), grade="B": {"pos": [{"stat": s, "text": s, "grade": grade} for s in pos], "neg": [{"stat": s, "text": s, "grade": grade} for s in neg]}
    do = lambda *a, **k: (goal.on(r(*a, **k))["do"], goal.on(r(*a, **k))["lock"])
    assert do(("Heat", "Toxin", "Damage")) == ("splice", None) and do(("Heat", "Damage", "Cold")) == ("lock", ("Heat", True))
    assert do(("Damage", "Cold", "Magazine")) == ("lock", ("Impact", False)) and do(("Damage", "Cold"), ()) == ("roll", None)            # (locked so it stays a 3p1n)
    assert do(("Gas", "Multishot", "Damage")) == ("last", ("Multishot", True)) and goal.done(r(("Gas", "Multishot", "Damage"), ("Zoom",)))
    assert do(("Viral", "Heat", "Toxin"))[0] == "lock"                                               # another splice is on it: that one has to go first
    said = [x["do"] for x in plan.steps()]
    assert said[1:] == ["Lock the negative, roll until it has Heat or Toxin", "Lock that one instead, roll until it has the other half too", "Splice them into Gas",
                        "Roll until it has Multishot + Zoom as the negative"] and said[0] == "Roll until it's a 3p1n"
    assert [x["do"] for x in plan.steps(r(("Heat", "Damage", "Cold")))][0] == "Lock Heat, roll until it has Toxin too"
    kuva = [goal.on(r(pos))["kuva"] for pos in (("Gas", "Multishot", "Damage"), ("Heat", "Toxin", "Damage"), ("Heat", "Damage", "Cold"), ("Damage", "Cold", "Magazine"))]
    assert kuva == sorted(kuva) and kuva[-1] < goal.all                                              # the further it is, the less Kuva is left
    picky = rolls.Goal(odds, rolls.Wish([["Gas"], ["Multishot"]], ["Zoom"]), least=next(low for g, low, _high in core.riven_zones() if g == "A"))
    assert picky.all > goal.all and picky.on(r(("Heat", "Toxin", "Damage")))["do"] == "lock" and picky.on(r(("Heat", "Toxin", "Damage"), grade="A"))["do"] == "splice"
    assert "A or better" in picky.plan.steps()[1]["do"] and goal.searches() == [(("Gas",), ()), (("Heat", "Toxin"), ()), (("Heat",), ()), (("Toxin",), ())]
    ms = rolls.Goal(odds, rolls.Wish([["Multishot"], ["Crit Damage"]]))
    assert ms.plan is None and ms.searches() == [(("Multishot",), ()), (("Crit Damage",), ())] and ms.on(r(("Multishot", "Cold", "Heat")))["lock"] == ("Multishot", True)
    names = lambda kind: set(rolls.splices(kind))
    assert "Parry Angle" in names("Melee") & names("Zaw") and "Ammo Efficiency" in names("Rifle") and not names("Rifle") & {"Slam Damage"} and rolls.SPLICED >= names("Melee") | names("Rifle")
    known = {s for kind in ("Rifle", "Melee") for s in core.riven_stat_names(kind)}
    assert rolls.SPLICED <= known and {s for kind in ("Rifle", "Melee") for pairs in rolls.splices(kind).values() for pair in pairs for s in pair} <= known


def test_rivens_for_sale_to_start_from(data_dir, monkeypatch):
    """d, Dec 26: "add 1, 2, 3", 1 being "Find a riven to start from"."""
    stat = lambda name, value, positive=True: {"url_name": core._WFM_STATS[name], "value": value, "positive": positive}
    r8 = core.check_riven("Sobek", "Shotgun", [("Multishot", 130.0), ("Toxin", 100.0), ("Damage", 180.0)], [("Zoom", 40.0)])

    def ad(n, price=100, seller="Tenno", attributes=None, **more):
        attributes = attributes or [stat("Multishot", 130.0), stat("Toxin", 100.0), stat("Damage", 180.0), stat("Zoom", -40.0, False)]
        return {"id": n, "buyout_price": price, "visible": True, "updated": "2026-12-20T10:00:00.000+00:00", "owner": {"ingame_name": seller, "status": "ingame"},
                "item": {"name": "sati-toxitis", "mod_rank": 8, "re_rolls": 12, "mastery_level": 10, "polarity": "madurai", "attributes": attributes}, **more}
    reply = lambda *ads: {"payload": {"auctions": list(ads)}}
    got = core.riven_finds(reply(ad("a"), ad("b", None), ad("c", closed=True), ad("d", private=True), ad("e", seller="MeMyself"), ad("f", attributes=[stat("Multishot", 130.0)])),
                           "Sobek", "Shotgun", ["memyself"])
    assert [r["id"] for r in got] == ["a"] and got[0]["pos"] == r8["pos"] and (got[0]["price"], got[0]["seller"], got[0]["status"], got[0]["rolls"]) == (100, "Tenno", "ingame", 12)
    assert core.riven_short(got[0]["neg"][0]["stat"]) == "Z" and got[0]["ts"] == core._iso_ts("2026-12-20T10:00:00Z")
    old = core.riven_finds(reply(ad("a", attributes=[stat("Multishot", 250.0), stat("Toxin", 100.0)])), "Sobek", "Shotgun")[0]                # from before Update 44, say
    assert old["old"] and [x["stat"] for x in old["pos"]] == ["Multishot", "Toxin"] and not old["pos"][0]["grade"] and old["name"] == "Sobek Sati-toxitis"
    asked, went = [], []
    monkeypatch.setattr(core.time, "sleep", lambda s: went.append(s))
    monkeypatch.setattr(core, "get_v1", lambda path, platform: asked.append(path) or reply(ad("a", 90), ad(f"b{len(asked)}", 80 + len(asked))))
    got = core.fetch_riven_finds("Sobek", "Shotgun", [(("Multishot", "Toxin"), ()), ((), ("Zoom",))], "pc", progress=lambda n, many: went.append((n, many)))
    assert [r["id"] for r in got] == ["b1", "b2", "a"] and went == [(0, 2), core.RIVEN_FIND_GAP, (1, 2)]
    assert "weapon_url_name=sobek" in asked[0] and f"positive_stats={core._WFM_STATS['Multishot']}%2C{core._WFM_STATS['Toxin']}" in asked[0] and "negative_stats=zoom" in asked[1]
    monkeypatch.setattr(core, "get_v1", lambda path, platform: None)
    with pytest.raises(RuntimeError, match="didn't answer"):
        core.fetch_riven_finds("Sobek", "Shotgun", [(("Multishot",), ())], "pc")


def test_a_roll_you_type(data_dir, monkeypatch):
    """d, Dec 26: "I like both b and c for the odds": b is a line like "ms, fr, sc/sd/cd, -harmless"."""
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    W, read = rolls.Wish, lambda text, *more: rolls.read_wish(text, "Sobek", "Shotgun", *more)
    # d, Jan 1: "-h = -harmless". Only behind a minus: h alone could be heat
    assert read("sd, sc, heat, -h") == read("sd, sc, heat, -harmless") and read("ms, -imp/h")[0]["neg"] == ["Impact", W.HARMLESS] and read("ms, h") == (None, "Don't know \u201ch\u201d.")
    assert read("crit dmg, status dur, wp cc, -mag")[0] == {"pos": [["Crit Damage"], ["Status Duration"], ["Weak Point Crit Chance"]], "neg": ["Magazine"]}
    want = {"pos": [["Multishot"], ["Fire Rate"], ["Status Chance", "Status Duration", "Crit Damage"]], "neg": [W.HARMLESS]}
    for text in ("ms, fr, sc/sd/cd, -harmless", "MS FR SC>SD>CD \u2212harmless", "multishot + fire rate + status chance or status duration or crit damage without any harmless", "ms,fr,sc/sd/cd,harmless", "ms, fr, sc/sd/cd", "ms fr sc/sd/cd -"):
        assert read(text) == (want, ""), text
    assert rolls.wish_text(want) == "ms, fr, sc/sd/cd, -harmless" and rolls.wish_text({"pos": [[], [], []], "neg": []}) == ""
    assert read("") == ({"pos": [[], [], []], "neg": []}, "")
    assert read("ms, x, -z/imp")[0] == {"pos": [["Multishot"], [], []], "neg": ["Zoom", "Impact"]}               # x = anything
    assert read("ms, cd, -any")[0]["neg"] == [] and read("ms, cd", ())[0]["neg"] == [] and rolls.wish_text({"pos": [["Multishot"], [], []], "neg": []}) == "ms, -any"
    assert read("ms/x cd, -x")[0] == {"pos": [["Crit Damage"], [], []], "neg": []} and read("cd no neg")[0]["neg"] == [W.NO_NEG]
    for text, wrong in (("ms, foo", "foo"), ("ms fr cc cd", "3 positives"), ("ms x x cd", "3 positives"), ("ms ms", "twice"), ("ms, slam", "slam"), ("ms -tox", "Toxin can't be the negative"),
                        ("gas, viral", "one spliced stat"), ("ms, gas/tox", "its own spot")):
        assert read(text)[0] is None and wrong in read(text)[1], text
    assert read("ms, gas")[0]["pos"][1] == ["Gas"] and read("corro, ammo efficiency")[1] and read("corro ms")[0]["pos"][0] == ["Corrosive"]
    for weapon, kind in (("Sobek", "Shotgun"), ("Dokrahm", "Zaw")):                                  # every stat, short and in full
        good, bad = rolls.pool(weapon, kind)
        for stats, minus, part in ((good, "", "pos"), (bad, "-", "neg"), (rolls.can_splice(weapon, kind), "", "pos")):
            for stat in stats:
                for word in (core.riven_short(stat), stat):
                    got = rolls.read_wish(minus + word, weapon, kind)[0][part]
                    assert (got[0] if part == "pos" else got) == [stat], (weapon, minus + word)


def test_stats_the_way_the_sheet_writes_them():
    assert [core.riven_short(s) for s in ("Multishot", "Crit Damage", "Fire Rate", "Attack Speed", "Heavy Attack Efficiency", "Viral", "Zoom")] == ["MS", "CD", "FR", "AS", "EFF", "VIR", "Z"]
    assert core.riven_short("Something New") == "Something New"
    for stat, short in core._SHORT_STATS.items():                                                    # and it reads its own words
        if stat not in ("Any element", "Orokin", "Scaldra", "Techrot"):
            assert core.sheet_cell(short, melee=stat == "Heavy Attack Efficiency")[0][0][0] == stat, (stat, short)


def test_the_cheapest_way_is_what_it_takes_when_you_roll_like_that(monkeypatch):
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    odds, wish, rng = rolls.Odds("Sobek", "Shotgun", {}), rolls.Wish([["Multishot", "Crit Damage", "Damage"], ["Toxin", "Heat", "Cold"]]), random.Random(4)
    rows = odds.locks(wish)
    cost, free = {(x["lock"][0], x["shape"]): x["kuva"] for x in rows if x["worth"]}, next(x for x in rows if not x["lock"])
    assert cost and all(x["lock"][1] for x in rows if x["worth"])
    spent, tries = 0, 6000
    for _ in range(tries):
        lock = shape = None
        while True:
            shape = shape if lock else rng.choice(rolls.SHAPES)
            pos = ([lock] if lock else []) + rng.sample([s for s in odds.good if s != lock], shape[0] - bool(lock))
            spent += rolls.KUVA_MOST * (rolls.LOCKED if lock else 1)
            if wish.pos_fit(pos):
                break
            lock = lock or min((s for s in pos if (s, shape) in cost), key=lambda s: cost[s, shape], default=None)
    assert spent / tries == pytest.approx(free["way"], rel=0.05)


def test_stats_a_weapon_never_has_are_left_out_of_the_odds(monkeypatch):
    every = [s for s in rolls._ALWAYS["melee"] if s != "Slash"]
    sales = [(1, 50, 0, tuple("Fire Rate" if s == "Attack Speed" else s for s in every[k:k + 3]), ()) for k in range(0, 21, 3)] * 20
    monkeypatch.setattr(core, "_sales_of", lambda weapon: sales)
    good, bad = rolls.pool("Magistar", "Melee")
    assert "Slash" not in good and "Attack Speed" in good and "Slash" not in bad and "Chance to Gain Combo" in bad and "Damage" not in bad
    monkeypatch.setattr(core, "_sales_of", lambda weapon: sales[:10])                                # too few to tell
    assert "Slash" in rolls.pool("Magistar", "Melee")[0]


def test_parry_angle_is_a_percentage_without_its_sign(data_dir):
    """The game shows '+91.1 Parry Angle' for 91.1%. On a melee riven it's called defi or so, on a Zaw's like the extra combo chance."""
    core._write_json(core.DE_ITEMS_FILE, {"weapons": {"/W/Hirudo": ["Hirudo", 1.2], "/W/Plague Kripath": ["Plague Kripath", 1.2]}, "rivens": {"Melee": {"WeaponMeleeParryAngleMod": 0.009}}})
    pos = [("Parry Angle", 97.5), ("Crit Damage", 101.2), ("Heat", 95)]
    got = core.check_riven("Hirudo", "Melee", pos, [("Slash", 150)])
    assert got["pos"][0]["text"] == "+97.5 Parry Angle" and got["pos"][0]["grade"] == "A" and got["name"] == "Hirudo Defi-acripha"
    assert core.riven_number(got["pos"][0], 8) == 97.5
    assert core.check_riven("Plague Kripath", "Zaw", pos, [("Slash", 150)])["name"] == "Plague Kripath Laci-acripha"
    says = core._riven_name_says(["Hirudo Acri-", "defipha"], "Melee")
    assert says == [{"Crit Damage"}, {"Parry Angle"}, {"Heat"}] and "Parry Angle" in core._riven_name_says(["Acri-lacipha"], "Zaw")[1]
    assert core._riven_name_says(["Acri-lacipha"], "Melee")[1] == {"Extra Combo Chance"} and core.riven_name_stats("Acri-defipha", True) == ("Crit Damage", "Parry Angle", "Heat")
    lines = ["Hirudo Defi-", "acripha", "+97.5 Parry Angle", "+101.2% Critical Damage", "+95% Heat", "-150% Slash", "MR 12"]
    read = core.riven_in_picture(_looks(lines), {"Hirudo": "Melee"})
    assert sorted(read["pos"]) == sorted(pos) and read["rank"] == 8


def test_the_scale_goes_through_every_grade():
    """d, Dec 26: "have a scale. So I know if the A+ is closer to S or A"."""
    zones = core.riven_zones()
    assert [z[0] for z in zones] == ["F", "C-", "C", "C+", "B-", "B", "B+", "A-", "A", "A+", "S"] and zones[0][1] == 0 and zones[-1][2] == 1
    assert all(a[2] == b[1] for a, b in zip(zones, zones[1:]))                                       # no gaps
    for k in range(0, 1001):                                                                         # it always fits the grade itself
        how = k / 1000 + (0.0001 if k < 1000 else 0)
        assert core.riven_grade(how * core._RIVEN_ROLL) == next(g for g, low, high in zones if low <= how <= high)


# ---------- one helper for every reader of the screen

class HelperPipe:
    """Stands in for the program that reads the screen: answers every line."""
    made = []

    def __init__(self, *a, **k):
        HelperPipe.made.append(self)
        self.said, self.gone, self.stdin, self.stdout = [], False, self, self
        self.out = ['{"ready": true}\n']

    def write(self, line):
        self.said.append(line.strip())
        if len(self.said) > 1:
            self.out.append('{"there": 7, "lines": [], "tab": "", "names": []}\n')

    def flush(self):
        pass

    def readline(self):
        return self.out.pop(0)

    def poll(self):
        return 0 if self.gone else None

    def wait(self, timeout=None):
        self.gone = True

    kill = wait


def test_all_readers_share_one_program(monkeypatch):
    import subprocess
    HelperPipe.made = []
    monkeypatch.setattr(subprocess, "Popen", HelperPipe)
    chat, rolls, slow = core.ScreenReader(), core.ScreenReader(), core.ScreenReader(alone=True)
    chat.read(0, 0, 5, 5)
    assert rolls.glance(1, 2, 3.6, 4, "u") == 7 and HelperPipe.made[0].said[-1] == "1 2 3 4 u"
    assert len(HelperPipe.made) == 1
    slow.read(0, 0, 5, 5)                                       # (seconds a look: the others don't wait for it)
    assert len(HelperPipe.made) == 2
    chat.close()
    assert not HelperPipe.made[0].gone and rolls.read(0, 0, 5, 5) == []
    with pytest.raises(core.OcrError):
        chat.read(0, 0, 5, 5)
    rolls.close()
    assert HelperPipe.made[0].gone and HelperPipe.made[0].said[-1] == "quit" and not HelperPipe.made[1].gone
    again = core.ScreenReader()
    again.read(0, 0, 5, 5)                                      # a new one, the first is gone
    assert len(HelperPipe.made) == 3


def test_the_names_and_letters_are_told_to_the_shared_program_again(monkeypatch):
    import subprocess
    HelperPipe.made = []
    monkeypatch.setattr(subprocess, "Popen", HelperPipe)
    one, two = core.ScreenReader(), core.ScreenReader()
    count = lambda what: sum(x.startswith(what) for x in HelperPipe.made[0].said)
    one.read_names(0, 0, 5, 5, ["Axi A1"])
    one.read_names(0, 0, 5, 5, ["Axi A1"])
    assert count("names ") == 1
    two.read_names(0, 0, 5, 5, ["Lith B1"])                     # another reader's names
    one.read_names(0, 0, 5, 5, ["Axi A1"])
    assert count("names ") == 3


def test_where_chat_was_is_looked_at_only_when_known(monkeypatch, data_dir):
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", HelperPipe)
    HelperPipe.made = []
    reader = core.ScreenReader()
    assert core.chat_box_at() is None and reader.chat_there() is None and not HelperPipe.made
    core.save_chat_box("52 870 12.4 trading")
    assert core.chat_box_at() == (52, 870) and reader.chat_there() is False
    assert HelperPipe.made[0].said[-1] == "50 868 240 23 b"


# ---------- when stuff sells (tools/hourly_sales.py makes the file) ----------
def hours_file(made, **more):
    sold = [100.0] * 168
    for day in range(5):
        for h in range(13, 18):
            sold[day * 24 + h] = 200.0
    return {"made": made, "days": 14, "sold": sold, "price": [1.0] * 23 + [1.02], **more}


@pytest.mark.skipif(not hasattr(core.time, "tzset"), reason="no way to pick the time zone here")
def test_busy_hours_are_on_this_pcs_clock(monkeypatch):
    try:
        monkeypatch.setenv("TZ", "America/New_York")
        core.time.tzset()
        wed, sat = 1798642800, 1798902000                            # 10 AM in New York: Dec 30 and Jan 2
        got = core.busy_hours(hours_file(wed - 3600), wed)
        assert (got["from"], got["until"], got["hour"], got["weekend"]) == (8, 13, 10, False) and core.busy_word(got["level"]) == "Busy"
        assert got["price"][18] == 1.02
        got = core.busy_hours(hours_file(wed), sat)
        assert got["weekend"] and core.busy_word(got["level"]) == "Quiet"
    finally:
        monkeypatch.undo()
        core.time.tzset()
    assert core.busy_hours({}, wed) is None and core.busy_hours(hours_file(wed - core.HOURS_LATE - 1), wed) is None
    assert core.busy_hours(hours_file(wed, days=3), wed) is None


def test_busy_hours_come_from_one_file(data_dir, monkeypatch):
    now, asked, reply = 1798642800, [], [hours_file(1798640000)]
    monkeypatch.setattr(core, "http_bytes", lambda url, **k: asked.append(url) or json.dumps(reply[0]).encode())
    assert not core.hours_ready("pc", now) and not asked              # no address
    monkeypatch.setattr(core, "HOURS_URL", "https://example.com/busy-hours.json")
    assert core.hours_ready("pc", now) and core.load_hours()["days"] == 14
    assert not core.hours_ready("pc", now + 3600) and not core.hours_ready("xbox", now + 2 * core.DAY) and len(asked) == 1       # once a day, only PC
    reply[0] = {"made": 1798640000, "sold": [1]}
    assert not core.hours_ready("pc", now + 2 * core.DAY) and core.load_hours()["days"] == 14          # a broken one changes nothing
    assert not core.hours_ready("pc", now + 2 * core.DAY + 60) and len(asked) == 2


def test_the_hourly_job(tmp_path, monkeypatch):
    import gzip as gz
    import hashlib
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
    try:
        import hourly_sales as job
    finally:
        sys.path.pop(0)
    cols = ["item_id", "domain", "order_type", "mod_rank", "subtype", "amber_stars", "cyan_stars", "datetime", "volume", "wa_price"]
    web, days = {}, []

    def add(day, busy=14, whole=24, **more):
        rows = [[f"item{n}", "48hours", "closed", 0, None, None, None, f"{day}T{h:02}:00:00.000+00:00", 3 if h == busy else 1, 20.0]
                for n in range(600) for h in (1, 2, 3, 4, 5, busy)]
        rows.append(["item0", "90days", "closed", 0, None, None, None, f"{day}T00:00:00.000+00:00", 999, 20.0])
        raw = gz.compress(json.dumps({"schema": 1, "day": day, "columns": cols, "rows": rows}).encode())
        url = f"{job.FILES}hourly/{day}.json.gz"
        web[url] = raw
        days.insert(0, {"day": day, "coverage_hours": whole, "files": {"closed": {"url": url, "sha256": hashlib.sha256(raw).hexdigest(), **more}}})
    monkeypatch.setattr(core, "http_bytes", lambda url, **k: json.dumps({"schema": 1, "days": days}).encode() if url == job.INDEX else web[url])
    monkeypatch.setattr(core, "setup_logging", lambda: None)
    small = lambda: json.loads((tmp_path / "busy-hours.json").read_text())
    month = lambda m: json.loads(gz.decompress((tmp_path / f"hourly-sales-{m}.json.gz").read_bytes()))
    add("2026-12-30")
    add("2026-12-31")
    add("2027-01-01", whole=2)                                       # only partly seen: left out
    assert job.main([str(tmp_path)]) == 0 and job.main([str(tmp_path)]) == 3
    assert list(month("2026-12")["days"]) == ["2026-12-30", "2026-12-31"] and small()["days"] == 2 and "WarStonks" in small()["credit"]
    assert small()["sold"][2 * 24 + 14] == 1800 and small()["sold"][2 * 24 + 10] == 0 and small()["sold"][0] is None                   # (Wednesday; no Monday yet)
    assert month("2026-12")["days"]["2026-12-30"]["item0|0|||"][-1] == [14, 3, 20.0]
    add("2027-01-02")
    assert job.main([str(tmp_path)]) == 0 and small()["days"] == 3 and list(month("2027-01")["days"]) == ["2027-01-02"]              # both months count

    was = {f.name: f.read_bytes() for f in tmp_path.iterdir()}
    add("2027-01-03", sha256="0")
    assert job.main([str(tmp_path)]) == 1
    days[0]["files"]["closed"].update(url="https://example.com/2027-01-03.json.gz")
    assert job.main([str(tmp_path)]) == 1
    (tmp_path / "hourly-sales-2027-01.json.gz").write_bytes(b"broken")
    assert job.main([str(tmp_path)]) == 1 and (tmp_path / "hourly-sales-2027-01.json.gz").read_bytes() == b"broken"                    # never replaced by an empty one
    assert all((tmp_path / n).read_bytes() == raw for n, raw in was.items() if n != "hourly-sales-2027-01.json.gz")


def test_the_daily_job_has_a_second_source(data_dir, monkeypatch):
    import gzip as gz
    import hashlib
    files = {d: _daily_day(d) for d in range(19995, 20000)}
    files[19999] = OSError("down")
    asked = _daily_web(monkeypatch, files)
    relics_run, copy = core.http_bytes, {}
    monkeypatch.setattr(core, "DAILY_BACKUP", "https://example.com/copy/")

    def http_bytes(url, **k):
        if not url.startswith(core.DAILY_BACKUP):
            return relics_run(url, **k)
        if url not in copy:
            raise urllib.error.HTTPError(url, 404, "nope", {}, None)
        return copy[url]
    monkeypatch.setattr(core, "http_bytes", http_bytes)
    assert not core.daily_ready("pc")                                    # neither has it
    name, cols = core._day_name(19999), ["item_id", "order_type", *core._DAILY_COLS]
    rows = [["id-soma", "closed", None, None, None, None, 7.0, 7.0, 7.0, 3, 7.0, 7.0], ["id-soma", "buy", None, None, None, None, 1, 1, 1, 9, 1, 1],
            ["id-primed-cont", "closed", 10, None, None, None, 88, 88, 88, 2, 88, 88], *([f"id-{n}", "buy", *[None] * 10] for n in range(1000))]
    raw = gz.compress(json.dumps({"schema": 1, "day": name, "columns": cols, "rows": rows}).encode())
    copy[f"https://example.com/copy/data-{name[:7]}/wsh_{name}.json.gz"] = raw
    index = lambda sha: json.dumps({"schema": 1, "days": [{"day": name, "sha256": sha}]}).encode()
    copy["https://example.com/copy/manifest/manifest.json"] = index("0" * 64)
    core._daily_failed["ts"] = 0
    assert not core.daily_ready("pc")                                    # a broken copy isn't used
    copy["https://example.com/copy/manifest/manifest.json"] = index(hashlib.sha256(raw).hexdigest())
    core._daily_failed["ts"] = 0
    assert core.daily_ready("pc") and asked.count(19999) == 3            # relics.run is asked first every time
    db = core._daily_db()
    got = [(d["median"], d.get("mod_rank")) for i in ("id-soma", "id-primed-cont") for d in core._daily_sales(db, i, 19999)]
    db.close()
    assert got == [(7.0, None), (88, 10)]


def _rolled_file(weapons, weeks=(20808, 20815), fmt=2):
    return gzip.compress(json.dumps({"format": fmt, "weeks": weeks, "weapons": weapons}).encode())


@pytest.mark.parametrize("raw", [b"", b"no", gzip.compress(b"[]"), _rolled_file({}, fmt=1), _rolled_file({}, ()), _rolled_file({}, (5, 4)), _rolled_file({}, (5, "x")), _rolled_file({"hek": None}),
                                 _rolled_file({"hek": [[1, 2, 0, 3, 4]]}), _rolled_file({"hek": [[1, 2, 3, 4], None]}), _rolled_file({"hek": [[1, 0, 2, 3, 4], None]}),
                                 _rolled_file({"hek": [[1, 2, 0, "9", 4], None]})])
def test_broken_files_with_rolled_rivens_are_refused(raw):
    with pytest.raises(ValueError):
        core.riven_rolled_check(raw)


def _figures(prices, pop=1):
    """What the report says about these trades."""
    return [statistics.median(prices), round(statistics.mean(prices), 2), round(statistics.pstdev(prices), 2), max(prices), pop]


def test_what_good_and_god_rolls_go_for():
    """d, Dec 31: "base the god roll price off of the highest price sold (filtering for absurdly high priced things, more of an average of the top prices sold)", then "these look a bit high"."""
    days, bell = [20815 - 7 * n for n in range(23, -1, -1)], statistics.NormalDist(math.log(500), 0.8)
    sold = [round(math.exp(bell.inv_cdf((n + 0.5) / 990))) for n in range(990)]                   # a week of a popular weapon
    sold_odd = sold[:-1] + [40000]                                                               # somebody paid something absurd
    few = [None] * 24
    few[-20], few[-13], few[-9], few[-2], few[-1] = _figures([20] * 13 + [21]), _figures([9000]), _figures([40, 60, 200, 30, 900, 45, 70]), _figures([30, 35, 80, 1403, 55]), _figures([50, 600, 10, 95, 131])
    file = {"magistar": [[1, 1, 0, 99999, 45]] * 12 + [_figures(sold, 45)] * 5 + [_figures(sold_odd, 45)] + [_figures(sold, 45)] * 6, "sheev": few, "tonbo": [None] * 23 + [_figures([5, 900])]}
    day, by = core.riven_rolled_check(_rolled_file(file, days))
    assert day == 20815 and by["sheev"][0] == (20815 - 7 * 19, 20, 20.07, 0.26, 21, core.RIVEN_TRADES)
    middle, spread, trades = core.riven_trades(by["magistar"][-12:])
    assert round(math.exp(middle)) == 500 and 0.7 < spread < 0.85 and trades == 990
    got = core.riven_roll_prices(by["magistar"], day)                                             # (what sold longer ago than 12 weeks doesn't count, and the absurd one neither)
    real = lambda share: statistics.mean(sorted(sold)[-round(990 * share):])
    assert 0.9 < got["god"]["plat"] / real(core.RIVEN_TOP) < 1.1 and 0.85 < got["god"]["best"] / real(core.RIVEN_TOP_BEST) < 1.15 and got["god"]["most"] == max(sold) and got["usual"] == 500
    assert 0.9 < got["god"]["from"] / sorted(sold)[-round(990 * core.RIVEN_TOP)] < 1.1
    assert got["good"][0] < got["middle"] < got["good"][1] < got["god"]["plat"]
    got = core.riven_roll_prices(by["sheev"], day)                                                # a few trades: 24 weeks of them, 31 in all without the absurd one
    assert 700 < got["god"]["plat"] < 1400 and got["god"]["most"] == 600
    got = core.riven_roll_prices(by["tonbo"], day)
    assert got["god"] is None and got["good"] is None and got["usual"] == 450                      # 2 of them: nobody can tell
    assert core.riven_roll_prices(by["sheev"][:1], day) is None                                   # nobody sold one for months
    assert [core.riven_count(*x) for x in ((112.5, 22), (100, 22), (33.33, 22), (676.45, 902))] == [2, 1, 3, 902]
    assert core.riven_trades([]) is None and core.riven_roll_prices(None) is None and core.riven_top_price([], 5) is None
    assert [core.riven_nice(n) for n in (2, 61, 213, 1591, 5433)] == [5, 60, 210, 1600, 5400]


def test_the_file_with_rolled_rivens_is_only_fetched_once_a_week(data_dir, monkeypatch):
    got, now = [], 20817 * core.DAY + 9 * 3600                                                    # Wednesday, Dec 30: the last one came out on Monday, day 20815
    monkeypatch.setattr(core, "RIVEN_ROLLED_URL", "https://example.test/riven-rolled.json.gz")
    files = [_rolled_file({}, (20808,)), b"broken", _rolled_file({}, (20815,)), _rolled_file({}, (20822,))]
    monkeypatch.setattr(core, "http_bytes", lambda url, timeout=30: got.append(url) or files[len(got) - 1])
    core.fetch_riven_rolled("ps4", now)
    assert not got
    core.fetch_riven_rolled("pc", now)
    core.fetch_riven_rolled("pc", now + 60)
    assert len(got) == 1 and core.riven_rolled_saved()[0] == 20808
    core.fetch_riven_rolled("pc", now + core.DAILY_RETRY + 1)                                     # a broken one: the old one stays
    assert len(got) == 2 and core.riven_rolled_saved()[0] == 20808
    core.fetch_riven_rolled("pc", now + 2 * core.DAILY_RETRY + 2)
    core.fetch_riven_rolled("pc", now + 4 * core.DAY)                                             # Sunday: nothing new until Monday
    assert len(got) == 3 and core.riven_rolled_saved()[0] == 20815
    core.fetch_riven_rolled("pc", now + 5 * core.DAY)
    assert len(got) == 4 and core.riven_rolled_saved()[0] == 20822


def _best(*slots, neg=("Zoom", "Impact"), kind="gun"):
    return [{"pos": [[[(s, "") for s in step] for step in slot] for slot in slots], "neg": [[(s, "") for s in neg]], "note": "", "any": False}]


def test_a_god_roll_is_the_very_best_one(monkeypatch):
    """d, Dec 31: "the likely sold prices look like good rolls, not god rolls"."""
    import reliquary_rolls as rolls
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    sheet = {}
    use = lambda *all_of_it: monkeypatch.setattr(core, "sheet_rolls", lambda weapon, kind, sheet: list(all_of_it))
    first = _best([["Multishot"], ["Damage"]], [["Crit Damage"]], [["Nothing", "Heat"], ["Toxin"]])[0]
    use(first, _best([["Fire Rate"]], [["Damage"]], [["Toxin"]])[0])
    assert rolls.god_roll("Hek", "Shotgun", sheet) == ([["Multishot"], ["Crit Damage"], ["Heat"]], False)
    use(_best([["Multishot"]], [["Damage"]], [["Nothing"]])[0], first)                            # 2 stats are no god roll: the next one
    assert rolls.god_roll("Hek", "Shotgun", sheet)[0][1] == ["Crit Damage"]
    use(_best([["Multishot"]], [["Viral", "Damage"]], [["Heat"]])[0])
    assert rolls.god_roll("Hek", "Shotgun", sheet) == ([["Multishot"], ["Damage"], ["Heat"]], False)       # Viral takes a splice, Damage doesn't
    use(_best([["Multishot"]], [["Viral"]], [["Heat"]])[0])
    assert rolls.god_roll("Hek", "Shotgun", sheet) == ([["Multishot"], ["Viral"], ["Heat"]], True)
    use()
    assert rolls.god_roll("Hek", "Shotgun", sheet) is None
    use(first)
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [(20801, 900, 5, ("Heat", "Crit Damage", "Multishot"), ("Zoom",)), (20800, 80, 5, ("Heat", "Crit Damage", "Damage"), ("Zoom",)),
                                                           (20799, 70, 5, ("Heat", "Crit Damage", "Multishot"), ("Magazine",)), (20798, 60, 0, ("Heat", "Crit Damage", "Multishot"), ("Zoom",)),
                                                           (20797, 50, 5, ("Heat", "Crit Damage", "Multishot"), ())])
    assert core.riven_god_sales("Hek", "Shotgun", [["Multishot"], ["Crit Damage"], ["Heat"]], sheet) == [(20801, 900)]


def test_what_rolls_like_yours_go_for(data_dir, monkeypatch):
    """d, Dec 31: "warframe report should be the main source", "price range is good but I dont think it needs a separate tab"."""
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    with open(core.RIVEN_ROLLED_FILE, "wb") as f:
        f.write(_rolled_file({"magistar": [[500, 667, 550, 5666, 45]] * 9, "hek": [[60, 100, 90, 900, 1]] * 9}, [20815 - 7 * n for n in range(8, -1, -1)]))
    rate, harmless = {"rank": "Good"}, frozenset(["Zoom"])
    monkeypatch.setattr(core, "rate_riven", lambda weapon, kind, pos, neg, sheet: dict(rate) if not sheet["builds"] and not sheet["mine"] else 1 / 0)
    monkeypatch.setattr(core, "riven_harmless", lambda *a: harmless)
    god, sheet = [["Crit Chance"], ["Crit Damage"], ["Damage", "Range"]], {"weapons": {}, "builds": {"x": 1}, "mine": {"x": 1}}
    of = lambda pos=("Crit Chance", "Range", "Toxin"), neg=("Zoom",), rolls=9, weapon="Magistar", s=sheet: core.riven_range(weapon, "Melee", pos, neg, rolls, s, god)
    good = of()
    assert good["low"] < good["middle"] < good["high"] and not good["god"] and all(n == core.riven_nice(n) for k, n in good.items() if k != "god")
    assert of(rolls=0) is None and of(s={}) is None and of(weapon="Boar") is None                 # not rolled, no sheet, or nobody bought one
    past = {}
    monkeypatch.setattr(core, "riven_history", lambda slug: {"trash": past.get(slug, []), "sold": []})
    for past["magistar"] in ([], [(1, 460)]):                                                     # (an expensive weapon too: there a God one came out cheaper than a Good one)
        middle = []
        for rate["rank"] in core.RIVEN_RANKS:
            middle.append(of()["middle"])
        assert middle == sorted(middle, reverse=True) and middle[1] > middle[3] > middle[5]
    rate["rank"] = "Good"
    good = of()
    assert of(neg=("Damage",))["middle"] < good["middle"] and of(weapon="Hek")["middle"] < good["middle"]
    wide = lambda x: x["high"] / x["low"]
    assert wide(of(weapon="Hek")) > wide(good)                                                    # hardly anybody buys those: nobody can tell that well
    best = of(("Range", "Crit Damage", "Crit Chance"))                                            # the very best roll, in any order: what the top 1 in 20 go for
    top = core.riven_top_price(core.riven_rolled_saved()[1]["magistar"], 20815)
    assert best == {"low": top["from"], "middle": top["plat"], "high": top["best"], "god": True} and best["middle"] > good["high"]
    assert not of(("Range", "Crit Damage", "Crit Chance"), ("Damage",))["god"] and not of(("Range", "Damage", "Crit Chance"))["god"]
    rate["rank"] = ""
    assert of() is None


def test_which_weapons_to_roll(data_dir, monkeypatch):
    monkeypatch.setattr(core, "_sales_of", lambda weapon: [])
    with open(core.RIVEN_ROLLED_FILE, "wb") as f:
        f.write(_rolled_file({"magistar": [None, [500, 667, 550, 5666, 45]], "hek": [None, [60, 100, 90, 900, 1]], "boar": [None, [200, 340, 450, 3000, 50]]}, (20808, 20815)))
    costs = {"Magistar": {"rolls": 15, "god_roll": [["Crit Chance"], ["Damage"], ["Crit Damage"]], "god_rolls": 872}, "Hek": {"rolls": 9, "god_roll": [["Multishot"], ["Viral"], ["Heat"]],
             "splice": True}}
    got = core.riven_what_to_roll({"Magistar": "Melee", "Hek": "Shotgun", "Boar": "Shotgun", "Lex": "Pistol"}, costs, [{"weapon": "Hek"}, {"weapon": "Hek"}])
    got.sort(key=lambda r: ["Magistar", "Hek", "Boar"].index(r["weapon"]))
    assert [r["have"] for r in got] == [0, 2, 0]                                                 # nobody sold a Lex, too few a Hek, and Boar's rolls aren't there yet
    assert got[0]["per"] == got[0]["middle"] / 15 and 2000 < got[0]["god"]["plat"] < 2500 and got[0]["good"][1] < 2000 and not got[0]["splice"]
    assert got[1]["splice"] and got[1]["god_rolls"] is None and got[1]["god"] is None and got[1]["per"] is None and got[2]["per"] is None and not got[2]["known"]
