import gzip
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import zlib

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
    assert got["Ash Prime Chassis", 0] == (3, "List with other parts") and got["Strun", None] == (0, "You are out of these")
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
    assert "BACKGROUND   := true" in text and "script version 13" in text
    text = text[text.index("\nAutoTick() {"):]
    # brings Warframe forward to send, then puts your window back; still waits for you to stop typing
    i_idle, i_bring, i_send, i_back = (text.index(x) for x in (
        "A_TimeIdlePhysical < 2000", "WinActivate GAME", "SendNext()", "WinActivate back"))
    assert i_idle < i_bring < i_send < i_back


def test_autopost_never_types_into_another_window():
    text = core.AUTOPOST_AHK
    assert f"NOW_SEC := {core.WHISPER_NOW_SECS} " in text and "SetTimer SendClicked, 200" in text
    send = text[text.index("\nSendChat(msg) {"):text.index("\nToggleAuto() {")]
    for keys in ('SendInput "{End}{BS 200}"', "if PASTE {", 'Send "{Enter}"'):       # looked just before each of them
        assert " ".join(send[:send.index(keys)].split()).endswith("if Lost(saved) return false")
    assert re.search(r'if WinActive\(GAME\)\n +SendEvent "v"', send)


def test_autopost_selects_the_text_box_and_checks_the_text_got_there():
    text = core.AUTOPOST_AHK
    assert 'BOX_FILE := A_ScriptDir "\\reliquary_chat_box.txt"' in text and os.path.basename(core.CHAT_BOX_FILE) == "reliquary_chat_box.txt"
    send = text[text.index("\nSendChat(msg) {"):text.index("\nToggleAuto() {")]
    order = [send.index(x) for x in ("ClickBox(x, y)", 'SendInput "{End}{BS 200}"', 'SendEvent "v"', "missed := BoxEmpty()",
                                     "if missed {", 'Send "{Enter}"')]
    assert order == sorted(order)
    click = text[text.index("\nClickBox(x, y) {"):text.index("\nSendChat(msg) {")]
    assert click.index("WinActive(GAME) && BoxEmpty()") < click.index("{Click Down}")        # never into the game itself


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
    fresh = {"ts_steady": now, "steady": 5, "steady_day": now}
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


def test_item_values_count_at_most_a_week_of_sales():
    items = core.inventory_items(INV_DAT, INV_CATALOGUE, INV_INFO)
    cache = {"serration": {"steady": 3, "n_steady": 1, "max": {"steady": 30, "n_steady": 60}},
             "kronen_prime_set": {"steady": 50, "n_steady": 10},
             "kronen_prime_blade": {"steady": 10}, "kronen_prime_handle": {"steady": 20}}
    v = core.item_values(items["serration"], cache)
    assert v["spare"] == 300 and v["worth"] == 33 and v["spare_worth"] == 3       # the R10 in use is kept
    k = core.item_values(items["kronen_prime_set"], cache, listed={"kronen_prime_set"})
    assert k["parts_total"] == 60 and k["sell_as"] == "parts" and k["missing"] == 0
    assert k["spare"] == 2 and k["spare_worth"] == 100 and k["listed"] and k["ppd"] == 0.25
    assert core.wts_line(items["serration"], v) == "[Serration] 3p"               # the R10 is in use: R0 spares
    two = dict(items["serration"], equipped=0, ranks={10: 2}, have=2)
    assert core.wts_line(two, core.item_values(two, cache)) == "[Serration] r10 30p"
    assert core.rank_text({0: 300, 10: 1}, 10) == "300× R0, R10"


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


def test_riven_trash_price(data_dir, monkeypatch):
    reply = lambda *a: {"payload": {"auctions": list(a)}}
    assert core.riven_low(reply(_auction(1, "offline"), _auction(None), _auction(9), _auction(12))) == (9, False)
    assert core.riven_low(reply(_auction(5, "offline"), _auction(3, closed=True))) == (5, True)
    assert core.riven_low(reply(_auction(2, owner={"status": "ingame", "ingame_name": "Me"}), _auction(9)), "me") == (9, False)
    assert core.riven_low(reply()) == (None, False)
    asked = []
    monkeypatch.setattr(core, "RIVEN_LOWS_DELAY", 0)
    monkeypatch.setattr(core, "get", lambda path, platform: {"data": [{"slug": "hek_market", "gameRef": "/W/QuadShotgunBase"}]})
    monkeypatch.setattr(core, "get_v1", lambda path, platform, **k: asked.append(path.split("=")[-1]) or reply(_auction(11)))
    mine = core.inventory_rivens(RIVEN_DAT, RIVEN_INFO)
    assert core.fetch_riven_lows(mine, "pc") == 3 and asked == ["sobek", "hek_market", "gram"]
    assert core.load_riven_lows()["Sobek"]["low"] == 11
    assert core.fetch_riven_lows(mine, "pc") == 0 and len(asked) == 3              # fresh: not asked again
    assert core.riven_market_url("Cobra & Crane").split("weapon_url_name=")[1].startswith("cobra_and_crane&")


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
                                   "weapons": {}, "rivens": {}}
    core.de_item_info()
    assert len(calls) == 1                                                         # not again for an hour


def test_read_trade_chat_has_no_cap_and_drops_half_read_names():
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
    _, found = core.read_trade(Reader(), (0, 0, 800, 300), known, memory, chat=True)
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
    _, found = core.read_trade(Reader(), (0, 0, 800, 300), known, [], chat=True)
    assert [f["relic"] for f in found] == ["Neo L2"]
    Reader.close = [line(0, "L2")]                                     # ...or the close look reads it cleanly
    _, found = core.read_trade(Reader(), (0, 0, 800, 300), known, [], chat=True)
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
    _, found = core.read_buyers(r, (0, 0, 800, 300), _book())
    assert [(f["who"], f["name"], f["offer"]) for f in found] == [
        ("Buyer", "Arcane Grace", 45), ("Lost", "Arcane Energize", None), ("Third", "Bite", 90)]
    core.read_buyers(r, (0, 0, 800, 300), _book())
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
    lines, found = core.read_buyers(r, (0, 0, 600, 200), _book())
    assert lines[0] == "[13:06] a2.somebody: WTB [Arcane Grace] 35p"
    mine = [(f["who"], f["name"], f["offer"]) for f in found if f["have"]]
    assert ("-Some_One-", "Akarius riven", 150) in mine and ("XxNobodyxX_", "Flow", None) in mine
    assert not any(who == "XxNobodyxX_" and "riven" in name for who, name, _ in mine)      # that's the one above's
    assert core.read_buyers(r, (0, 0, 600, 200), _book()) == ([], [])      # another tab: nobody, and no slow second try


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
    look = lambda: bool(core.read_buyers(r, (0, 0, 600, 200), _book())[0])
    assert look()
    r.says = "other"                                       # clan chat: not even looked at
    looks = r.looks
    assert not look() and r.looks == looks and r.tab == "other"
    assert core.read_trade(r, (0, 0, 600, 200), ["Axi A1"], [], chat=True) == ([], []) and r.looks == looks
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
    r = TabReader("")                                      # it never said: read what's there
    assert look()


def test_chat_tab_at_another_size_from_windows_reader():
    class Reader:
        lines = []

        def read(self, *area, passes):
            return self.lines
    r = Reader()

    def look(*lines):
        r.lines = list(lines)
        return bool(core.read_buyers(r, (0, 0, 600, 200), _book())[0])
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
    assert book.rank_note("arcane_grace", "max") == "none at R5 yet, and 3\u00d7 R0 is too few to make one"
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
    assert book.rank_note("bite", "max") == "none at R10 yet, rank one up first (2\u00d7 R0, R3)"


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


def test_riven_picture_drawing():
    rivens = [r for r in _picture_rivens() if "pos" in r]
    lines = [x.split("\t") for x in core.riven_picture(rivens, "WTS\trivens\n/w me").split("\n")]
    size, width, height, _back = lines[0]
    assert size == "size" and int(width) == 2 * 24 + 3 * 400 + 2 * 16                  # 3 across
    words = [x[8] for x in lines if x[0] == "text"]
    assert "WTS rivens /w me" in words and "Sobek" in words and words.count("1000p") == 1
    assert "Multishot" in words and any("51 rerolls" in w for w in words)
    for x in lines[1:]:                                                            # nothing outside the picture
        assert len(x) == {"box": 7, "text": 9}[x[0]]
        assert int(x[1]) + int(x[3]) <= int(width) and int(x[2]) + int(x[4]) <= int(height)
    grades = sum(len(r["pos"]) + len(r["neg"]) for r in rivens)
    assert len([x for x in lines if x[0] == "box" and x[3] == "42"]) == grades         # a grade behind every stat
    assert "1000p" not in core.riven_picture(rivens, prices=False)
    assert core.riven_picture(rivens[:1]).startswith("size\t448\t")                    # one riven: one card wide


def test_rivens_as_text():
    text = core.rivens_as_text([r for r in _picture_rivens() if r["weapon"] == "Sobek"])
    assert text.startswith("Sobek Crita-acrican - 1000p (51 rerolls, ")
    assert "Multishot (" in text
    assert "1000p" not in core.rivens_as_text(_picture_rivens(), prices=False)


def test_powershell_says_what_went_wrong(monkeypatch):
    import subprocess
    asked = {}

    def run(args, input, **k):
        asked.update(args=args, stdin=input)
        return subprocess.CompletedProcess(args, 0, stdout=asked["say"], stderr="")
    monkeypatch.setattr(subprocess, "run", run)
    asked["say"] = "ok\n"
    core.save_riven_picture([r for r in _picture_rivens() if "pos" in r], "x.png", preview="y.png")
    assert len(asked["stdin"].splitlines()) == 4 and len(" ".join(asked["args"])) < 32000   # C#, drawing, two files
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
    core._write_json(core.RIVEN_LOWS_FILE, {"platform": "pc", "weapons": {"Hek": {"low": 3, "offline": False, "ts": 5}}})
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
    assert core.riven_low(reply(seller(1, "a"), seller(1, "a"), seller(280, "b"), seller(299, "c"))) == (280, False)
    assert core.riven_low(reply(*(seller(p, str(p), "offline") for p in (1, 280, 299)))) == (280, True)
    assert core.riven_real([1, 1, 280, 299]) == [280, 299] and core.riven_real([1, 2, 3, 4, 280, 299]) == [280, 299]
    for fine in [1, 9, 10], [5, 40, 50], [200, 300, 310], [1, 280], [30], []:       # cheap ones, and too few to tell
        assert core.riven_real(fine) == fine


def test_which_riven_buyers_take_any():
    for text in "WTB [Torid] riven 200p", "wtb ANY roll of these rivens [Torid]150p", "WTB unrolled good [Torid]", "wtb [Heat Sword] riven":
        assert core.riven_any(text, "Heat Sword"), text
    for text in "WTB [Torid] riven cc cd", "WTB good [Torid] riven", "wtb Torid riven w/ multishot", "wtb rolled [Torid]":
        assert not core.riven_any(text, "Torid"), text


def _riven_file(day, weapons):
    return {"format": 1, "day": core._day_name(day), "weapons": weapons}


def test_riven_prices_come_from_the_daily_file(data_dir, monkeypatch):
    """d, Dec 23: 74 weapons one by one took 7 minutes. The app only downloads from d's GitHub."""
    monkeypatch.setattr(core, "RIVEN_URL", "https://example.test/riven-prices.json")
    monkeypatch.setattr(core, "RIVEN_LOWS_DELAY", 0)
    monkeypatch.setattr(core, "get", lambda *a: {"data": [
        {"slug": "hek_market", "gameRef": "/Hek", "i18n": {"en": {"name": "Hek"}}}, {"slug": "sobek", "i18n": {"en": {"name": "Sobek"}}}]})
    now = 20000 * core.DAY + 6 * 3600
    file, got, asked = {"data": _riven_file(19999, {"hek_market": [9, 12], "sobek": [500, 700], "boar": [30, 40, 1]})}, [], []

    def http_bytes(url, timeout=30):
        got.append(url)
        return json.dumps(file["data"]).encode()

    def get_v1(path, platform, **k):
        asked.append(path.split("=")[-1])
        return {"payload": {"auctions": [_auction(3)]}}
    monkeypatch.setattr(core, "http_bytes", http_bytes)
    monkeypatch.setattr(core, "get_v1", get_v1)
    core._write_json(core.RIVENS_FILE, {"rivens": [{"weapon": "Sobek", "name": "Sobek Crita-acrican", "price": 500}]})
    core._write_json(core.RIVEN_LOWS_FILE, {"platform": "pc", "weapons": {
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
    assert core.load_riven_lows()["Boar"] == {"low": 30, "offline": True, "ts": 20000 * core.DAY, "day": 19999}
    os.remove(core.RIVEN_LOWS_FILE)
    asked.clear()
    assert core.fetch_riven_lows(mine, "pc", "me", now=now, look=False) == 3 and not asked           # only what the file has
    assert "Lex" not in core.load_riven_lows()
    assert core.fetch_riven_lows(mine[:1], "pc", "me", now=now + 60, live=True) == 1 and asked == ["hek_market"]
    assert core.load_riven_lows()["Hek"]["low"] == 3
    core.fetch_riven_lows(mine[:1], "pc", "me", now=now + 120)                # pressed Check prices: the lookup stays
    assert core.load_riven_lows()["Hek"]["low"] == 3 and len(asked) == 1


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
    for n, bad in enumerate(({"format": 2}, _riven_file(1, {"hek": [0, 5]}), _riven_file(1, {"hek": ["9", 5]}), [],
                             _riven_file(1, {"hek": 9}), {"format": 1, "weapons": {}}, {"format": 1, "day": "x", "weapons": {}})):
        with pytest.raises(ValueError):
            core.riven_day_check(bad)
        reply["raw"] = json.dumps(bad).encode()
        assert core.riven_day("pc", now + (n + 1) * 2000) == (None, {})
    reply["raw"] = json.dumps(_riven_file(19997, {"hek": [9, None]})).encode()     # the job was late: good enough
    assert core.riven_day("pc", now + 20000) == (19997, {"hek": (9, None, False)})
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


def _sales_file(day, weapons, stats=("Crit Damage", "Multishot", "Fire Rate", "Zoom", "Viral"), fmt=2):
    return gzip.compress(json.dumps({"format": fmt, "day": day, "stats": stats, "weapons": weapons}).encode())


@pytest.mark.parametrize("raw", [b"", b"no", gzip.compress(b"{"), gzip.compress(b"[]"), _sales_file(0, {}), _sales_file(5, {}, None),
                                 _sales_file(5, {"hek": [[5, 9, 0, "acritak"]]}, fmt=1), _sales_file(5, {"hek": [[5, 0, 0, [0], []]]}),
                                 _sales_file(5, {"hek": [[5, 9, 0, [0]]]}), _sales_file(5, {"hek": [[5, 9, 0, [0], None]]}),
                                 _sales_file(5, {"hek": [[5, 9, 0, [5], []]]}), _sales_file(5, {"hek": None})])
def test_broken_riven_sales_files_are_refused(raw):
    with pytest.raises(ValueError):
        core.riven_sales_check(raw)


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


def test_broken_riven_history_files_are_refused():
    pack = lambda data: gzip.compress(json.dumps(data).encode())
    good = {"format": 2, "day": 2, "days": [1, 2], "weeks": [1], "weapons": {"hek": {"asks": [9], "trash": [None, 9], "sold": [7]}}}
    assert core.riven_file_check(pack(good)) == (2, {"hek": {"asks": [9], "offline": False, "trash": [(2, 9)], "sold": [(1, 7)]}})
    for bad in ({"format": 1}, {"day": "x"}, {"days": None}, {"weapons": {"hek": 9}}, {"weapons": {"hek": {"asks": [9], "trash": [9], "sold": [7]}}},
                {"weapons": {"hek": {"asks": [0], "trash": [9, 9], "sold": [7]}}}):
        with pytest.raises(ValueError):
            core.riven_file_check(pack({**good, **bad}))
    with pytest.raises(ValueError):
        core.riven_file_check(b"no")
    assert core.riven_trash([9, 12, 14, 90]) == 12 and core.riven_trash([9, 12]) == 9 and core.riven_trash([]) is None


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
    assert core.daily_statistics(items, "pc") == want and len(asked) == 5        # the same as from relics.run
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
