"""Просмотр «как было на дату»: ряд, состояние на момент, разница между датами."""
from __future__ import annotations

import sqlite3

import pytest

from redcat.data import timetravel as tt


@pytest.fixture
def data_db(tmp_path):
    path = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE record_history (source TEXT, record_id TEXT,"
                 " run_id INTEGER, ts TEXT, field TEXT, value REAL)")
    points = [
        ("apartments", "500001", 1, "2026-09-01T10:00:00", "price", 9_000_000),
        ("apartments", "500001", 2, "2026-09-15T10:00:00", "price", 9_500_000),
        ("apartments", "500001", 2, "2026-09-15T10:00:00", "rooms", 2.0),
        ("apartments", "500001", 3, "2026-10-05T10:00:00", "price", 9_400_000),
        ("apartments", "500002", 1, "2026-09-01T10:00:00", "price", 7_000_000),
    ]
    conn.executemany("INSERT INTO record_history VALUES (?,?,?,?,?,?)", points)
    conn.commit()
    conn.close()
    return path


def test_availability_counts_points_and_span(tmp_path):
    empty = tmp_path / "no_hist.db"
    sqlite3.connect(empty).close()
    res = tt.availability(empty)
    assert res["ok"] is False and res["reason_kind"] == "empty"
    assert "истории" in res["reason"]

    got = tt.availability(tmp_path / "missing.db")
    assert got["reason_kind"] == "empty" and "сбор не запускался" in got["reason"]


def test_availability_on_real_data(tmp_path):
    src = tmp_path / "fresh.db"
    conn = sqlite3.connect(src)
    conn.execute("CREATE TABLE record_history (source TEXT, record_id TEXT,"
                 " run_id INTEGER, ts TEXT, field TEXT, value REAL)")
    conn.execute("INSERT INTO record_history VALUES ('a','1',1,"
                 "'2026-10-01T10:00:00','price',1.0)")
    conn.commit()
    conn.close()
    res = tt.availability(src)
    assert res["ok"] is True and res["points"] == 1
    assert res["sources"] == ["a"] and res["from"] and res["to"]


def test_timeline_groups_points_by_run(data_db):
    res = tt.record_timeline(data_db, "apartments", "500001")
    assert res["ok"] is True
    assert [p["run_id"] for p in res["points"]] == [1, 2, 3]
    assert res["points"][1]["fields"] == {"price": 9_500_000.0, "rooms": 2.0}
    assert res["changes"] == 4


def test_timeline_of_unknown_record_is_not_an_error(data_db):
    res = tt.record_timeline(data_db, "apartments", "нет")
    assert res["ok"] is True and res["points"] == []


def test_as_of_picks_last_value_before_moment(data_db):
    res = tt.as_of(data_db, "apartments", "500001", "2026-09-20")
    assert res["ok"] is True
    assert res["values"]["price"] == 9_500_000.0
    assert res["last_change_ts"] == "2026-09-15T10:00:00"


def test_as_of_before_any_history_has_no_values(data_db):
    res = tt.as_of(data_db, "apartments", "500001", "2026-08-01")
    assert res["values"] == {} and res["last_change_ts"] is None


def test_as_of_marks_inherited_and_unknown_fields(data_db):
    """Два разных «в истории этого поля нет до даты» — и две разные пометки.

    На 2026-09-10: `rooms` меняется только 15.09 (позже момента) — значит её
    значение на момент неизвестно, текущее врать не должно. `district` не
    менялась никогда — ряд о ней молчит, и берём живое значение, но помечаем.
    """
    current = {"price": 9_400_000.0, "rooms": 2.0, "district": "центр"}
    res = tt.as_of(data_db, "apartments", "500001", "2026-09-10",
                   current_row=current)
    notes = {i["field"]: i["note"] for i in res["inferred"]}
    assert "district" in notes and "не менялось" in notes["district"]
    assert "rooms" in notes and "неизвестно" in notes["rooms"]
    assert res["values"]["district"] == "центр"
    assert res["values"]["rooms"] is None
    assert res["values"]["price"] == 9_000_000.0


def test_as_of_rejects_unparsable_moment(data_db):
    res = tt.as_of(data_db, "apartments", "500001", "вчера")
    assert res["ok"] is False and res["reason_kind"] == "broken"


def test_changed_between_reports_before_and_after(data_db):
    res = tt.changed_between(data_db, "apartments", "500001",
                             "2026-09-10", "2026-10-10")
    assert res["ok"] is True
    price = next(c for c in res["changes"] if c["field"] == "price")
    # «до» — значение на левую границу окна (09-15 ещё не наступило),
    # «после» — последняя точка внутри окна
    assert price["before"] == 9_000_000.0 and price["after"] == 9_400_000.0
    assert price["at"] == "2026-10-05T10:00:00"
    assert price["steps"] == 2      # 15.09 и 05.10 — внутри окна две точки
    # rooms впервые появилась 15.09 — это внутри окна: изменение с пустоты
    rooms = next(c for c in res["changes"] if c["field"] == "rooms")
    assert rooms["before"] is None and rooms["after"] == 2.0
    assert res["touches"] == 3


def test_window_without_points_reports_nothing(data_db):
    res = tt.changed_between(data_db, "apartments", "500001",
                             "2026-09-02", "2026-09-14")
    assert res["ok"] is True and res["changes"] == [] and res["touches"] == 0


def test_changed_between_accepts_flipped_dates(data_db):
    one = tt.changed_between(data_db, "apartments", "500001",
                             "2026-09-10", "2026-10-10")
    two = tt.changed_between(data_db, "apartments", "500001",
                             "2026-10-10", "2026-09-10")
    assert [c["field"] for c in one["changes"]] == \
        [c["field"] for c in two["changes"]]
