"""Снимки данных: заморозка, сравнение со живым, честные причины отказа."""
from __future__ import annotations

import json
import sqlite3

import pytest

from redcat.data import snapshots as sn
from redcat.data import studio_store as store


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "studio.db"
    store.init(path)
    return path


@pytest.fixture
def data_db(tmp_path):
    path = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE apartments (id INTEGER PRIMARY KEY,"
                 " price REAL, district TEXT)")
    conn.executemany("INSERT INTO apartments (id, price, district)"
                     " VALUES (?,?,?)",
                     [(1, 1000.0, "центр"), (2, 2000.0, "север"),
                      (3, 3000.0, "юг")])
    conn.commit()
    conn.close()
    return path


def _mutate(data_db, sql, args=()):
    conn = sqlite3.connect(data_db)
    conn.execute(sql, args)
    conn.commit()
    conn.close()


def test_capture_stores_rows_and_meta(db, data_db):
    res = sn.capture(db, "пятница", data_db, "apartments", key_field="id")
    assert res["rows"] == 3
    assert res["capped"] is False
    rows = sn.rows(db, res["id"])
    assert rows[0]["district"] == "центр"
    assert sn.list_snapshots(db)[0]["key_field"] == "id"


def test_diff_reports_added_removed_changed(db, data_db):
    made = sn.capture(db, "база", data_db, "apartments", key_field="id")
    _mutate(data_db, "UPDATE apartments SET price = 2500 WHERE id = 2")
    _mutate(data_db, "DELETE FROM apartments WHERE id = 3")
    _mutate(data_db, "INSERT INTO apartments (id, price, district)"
                     " VALUES (4, 4000, 'восток')")
    d = sn.diff(db, made["id"])
    assert d["ok"] is True
    assert (d["added"], d["removed"], d["changed"], d["unchanged"]) == (1, 1, 1, 1)
    change = d["changes"][0]
    assert change["key"] == "2"
    assert change["fields"][0] == {"field": "price", "old": "2000.0",
                                   "new": "2500.0"}
    assert d["added_keys"] == ["4"] and d["removed_keys"] == ["3"]


def test_diff_names_new_column_without_calling_it_a_change(db, data_db):
    made = sn.capture(db, "база", data_db, "apartments", key_field="id")
    _mutate(data_db, "ALTER TABLE apartments ADD COLUMN note TEXT")
    d = sn.diff(db, made["id"])
    assert d["columns_added"] == ["note"]
    assert d["changed"] == 0


def test_diff_without_key_field_is_an_empty_reason_not_a_crash(db, data_db):
    made = sn.capture(db, "без ключа", data_db, "apartments")
    d = sn.diff(db, made["id"])
    assert d["ok"] is False
    assert d["reason_kind"] == "empty"
    assert "ключевое поле" in d["reason"]


def test_missing_source_table_says_it_is_not_collected(db, data_db):
    with pytest.raises(ValueError, match="ещё не собран"):
        sn.capture(db, "нет", data_db, "ghosts", key_field="id")


def test_missing_db_file_is_named(db, tmp_path):
    with pytest.raises(ValueError, match="сбор ещё не запускался"):
        sn.capture(db, "нет", tmp_path / "nope.db", "apartments")


def test_capture_limit_marks_capped_and_diff_warns(db, data_db):
    made = sn.capture(db, "срез", data_db, "apartments", key_field="id",
                      limit=2)
    assert made["capped"] is True
    d = sn.diff(db, made["id"])
    assert d["capped_snapshot"] is True
    assert any("лимитом" in n for n in d["notes"])


def test_recapture_replaces_and_leaves_no_orphan_rows(db, data_db):
    first = sn.capture(db, "одно и то же", data_db, "apartments",
                       key_field="id")
    _mutate(data_db, "DELETE FROM apartments WHERE id = 1")
    second = sn.capture(db, "одно и то же", data_db, "apartments",
                        key_field="id")
    assert second["replaced"] is True
    assert second["id"] == first["id"]
    assert sn.list_snapshots(db).__len__() == 1
    assert len(sn.rows(db, second["id"])) == 2


def test_delete_removes_rows_too(db, data_db):
    made = sn.capture(db, "мусор", data_db, "apartments", key_field="id")
    out = sn.delete(db, made["id"])
    assert out == {"deleted": True, "name": "мусор", "rows_removed": 3}
    with store.connect(db) as conn:
        left = conn.execute("SELECT COUNT(*) FROM snapshot_rows").fetchone()[0]
    assert left == 0
    assert sn.stats(db)["snapshots"] == 0


def test_capture_query_freezes_a_select(db, data_db):
    made = sn.capture_query(db, "дорогие", data_db,
                            "SELECT id, price FROM apartments WHERE price > 1500",
                            key_field="id")
    assert made["rows"] == 2
    assert json.loads("[]") == []
    assert sn.get_snapshot(db, made["id"])["kind"] == "query"
