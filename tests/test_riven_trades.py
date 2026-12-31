"""The job that keeps Warframe's weekly report of what rivens were traded for (tools/riven_trades.py)."""
import datetime as dt
import gzip
import importlib.util
import json
import os

import pytest

TOOL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "riven_trades.py")
TODAY, MONDAY = dt.date(2026, 12, 30), dt.date(2026, 12, 28)


@pytest.fixture
def tool(monkeypatch):
    spec = importlib.util.spec_from_file_location("riven_trades", TOOL)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    monkeypatch.setattr(tool, "WHOLE", dict.fromkeys(tool.PLATFORMS, 1))
    monkeypatch.setattr(tool.core, "setup_logging", lambda *a, **k: None)
    return tool


def report(plat, name="ACK & BRUNT"):
    row = lambda who, rolled, plat: {"itemType": "Melee Riven Mod", "compatibility": who, "rerolled": rolled, "avg": plat * 1.5, "stddev": 3.14159, "min": 1, "max": plat * 9, "pop": 4, "median": plat}
    return json.dumps([row(name, True, plat), row(name, False, 9), row(None, False, 8), row("HEK", True, 0)]).encode()


def read(path):
    with open(path, "rb") as f:
        return json.loads(gzip.decompress(f.read()))


def test_it_keeps_every_week_with_everything_in_it(tool, monkeypatch, tmp_path):
    asked, there, last = [], {}, dt.date(2026, 12, 21)
    weeks = [last - dt.timedelta(weeks=n) for n in range(60)]
    for n, date in enumerate(weeks):
        there[tool.ARCHIVE.format(platform="PC", week=tool.week_of(date))] = report(100 + n)
    empty, again = dt.date(2023, 12, 25), dt.date(2024, 6, 17)                                    # what's odd in the archive: nothing in it, and the same as the one before
    there[tool.ARCHIVE.format(platform="PC", week=tool.week_of(empty))] = b"[]"
    for date in (again, again + dt.timedelta(weeks=8)):
        there[tool.ARCHIVE.format(platform="PC", week=tool.week_of(date))] = report(77)
    names = sorted(tool.week_of(d) for d in (*weeks, empty, again, again + dt.timedelta(weeks=8)))
    there[tool.DATES] = json.dumps({"PC": names}).encode()
    there[tool.WEEKLY.format(platform="PC")] = report(100)                                       # still last week's
    monkeypatch.setattr(tool.prices, "there", lambda url, timeout=60: asked.append(url) or there.get(url))
    folder = str(tmp_path)
    assert tool.main(folder, TODAY) == 1
    path, small = os.path.join(folder, "riven-trades-pc.json.gz"), os.path.join(folder, "riven-rolled.json.gz")
    got = read(path)
    assert len(got["weeks"]) == 61 and got["skipped"] == [tool.number(empty), tool.number(again) + 56] and got["fields"] == list(tool.FIELDS)
    assert got["rolled"]["ack_and_brunt"][-1] == [100, 150, 3.14, 1, 900, 4] and got["unrolled"]["ack_and_brunt"][-1][0] == 9 and got["veiled"]["Melee Riven Mod"][-1][0] == 8
    assert got["names"]["ack_and_brunt"] == ["ACK & BRUNT", "Melee Riven Mod"]
    app = read(small)
    assert len(app["weeks"]) == tool.KEEP and set(app["weapons"]) == {"ack_and_brunt"} and app["weapons"]["ack_and_brunt"][-1] == [100, 150, 3.14, 900, 4]
    asked.clear()
    there[tool.WEEKLY.format(platform="PC")] = report(120)                                       # the new one: only that one is asked for, and kept beside the rest
    assert tool.main(folder, TODAY) == 0
    assert [u for u in asked if "PC" in u] == [tool.WEEKLY.format(platform="PC")] and len(read(path)["weeks"]) == 62 and read(small)["weeks"][-1] == tool.number(MONDAY)
    assert tool.main(folder, TODAY) == 3
    with open(small, "wb") as f:                                                                 # from an older version: made again
        f.write(gzip.compress(b"{}"))
    assert tool.main(folder, TODAY) == 0 and read(small)["format"] == 2 and tool.main(folder, TODAY) == 3
    assert not os.path.exists(os.path.join(folder, "riven-trades-ps4.json.gz"))                  # nothing there for it: only PC counts
    there[tool.WEEKLY.format(platform="PS4")] = report(5)
    assert tool.main(folder, TODAY) == 3 and len(read(os.path.join(folder, "riven-trades-ps4.json.gz"))["weeks"]) == 1


def test_a_cut_off_report_or_a_broken_file_changes_nothing(tool, monkeypatch, tmp_path):
    monkeypatch.setattr(tool, "WHOLE", dict.fromkeys(tool.PLATFORMS, 300))
    monkeypatch.setattr(tool.prices, "there", lambda url, timeout=60: report(100) if "weeklyRivens" in url else None)
    assert tool.main(str(tmp_path), TODAY) == 1 and not os.listdir(tmp_path)
    (tmp_path / "riven-trades-pc.json.gz").write_bytes(gzip.compress(b"{}"))
    with pytest.raises(ValueError):
        tool.main(str(tmp_path), TODAY)
    assert os.listdir(tmp_path) == ["riven-trades-pc.json.gz"]
