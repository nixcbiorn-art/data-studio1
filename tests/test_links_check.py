"""Объявленные связи: проверка покрытия, кардинальность, переход к строкам."""
from __future__ import annotations

import sqlite3

import pytest

from redcat.data import links as L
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
    conn.execute("CREATE TABLE apartments (id INTEGER, complex_id INTEGER)")
    conn.execute("CREATE TABLE housing_complexes (id INTEGER, name TEXT)")
    conn.executemany("INSERT INTO apartments VALUES (?,?)",
                     [(1, 10), (2, 10), (3, 20), (4, 30), (5, None),
                      (6, 999), (7, 999)])
    conn.executemany("INSERT INTO housing_complexes VALUES (?,?)",
                     [(10, "Аврора"), (20, "Бриз"), (30, "Вектор")])
    conn.commit()
    conn.close()
    return path


def test_save_and_list(db):
    saved = L.save(db, "квартиры → ЖК", "apartments", "complex_id",
                   "housing_complexes", "id")
    assert saved["created"] is True
    assert L.list_links(db)[0]["right_field"] == "id"


def test_same_name_upserts(db):
    L.save(db, "связь", "a", "x", "b", "y")
    again = L.save(db, "связь", "a", "x", "c", "z")
    assert again["created"] is False
    assert len(L.list_links(db)) == 1
    assert L.list_links(db)[0]["right_source"] == "c"


def test_self_link_is_refused(db):
    with pytest.raises(ValueError, match="саму себя"):
        L.save(db, "криво", "a", "x", "a", "x")


def test_missing_side_field_is_named(db):
    with pytest.raises(ValueError, match="таблица и поле"):
        L.save(db, "неполная", "a", "", "b", "y")


def test_check_counts_match_rate_by_rows_not_distinct(db, data_db):
    link = L.save(db, "кв → жк", "apartments", "complex_id",
                  "housing_complexes", "id")
    res = L.check(db, link["id"], data_db, data_db)
    assert res["ok"] is True
    assert res["rows_total"] == 7
    # строка с NULL — «не заполнено», не «сирота»
    assert res["rows_empty"] == 1
    assert res["rows_filled"] == 6
    # совпали строки 1,2 (10), 3 (20), 4 (30); обе 999 — сироты
    assert res["rows_matched"] == 4
    assert res["rows_orphan"] == 2
    assert res["match_rate"] == round(100.0 * 4 / 6, 1)
    assert res["orphan_samples"] == ["999"]


def test_check_guesses_one_to_many(db, data_db):
    link = L.save(db, "жк ← квартиры", "housing_complexes", "id",
                  "apartments", "complex_id")
    assert L.check(db, link["id"], data_db, data_db)["cardinality"] == \
        "один-ко-многим"


def test_check_on_missing_table_says_not_collected(db, data_db):
    link = L.save(db, "призраки", "ghosts", "x", "apartments", "id")
    res = L.check(db, link["id"], data_db, data_db)
    assert res["ok"] is False
    assert res["reason_kind"] == "empty"
    assert "не собран" in res["reason"]


def test_check_on_missing_db_is_empty_not_broken(db, tmp_path):
    link = L.save(db, "нет базы", "a", "x", "b", "y")
    res = L.check(db, link["id"], tmp_path / "nope.db", tmp_path / "nope.db")
    assert res["ok"] is False and res["reason_kind"] == "empty"


def test_check_respects_distinct_limit_and_says_so(db, data_db):
    link = L.save(db, "кв → жк", "apartments", "complex_id",
                  "housing_complexes", "id")
    res = L.check(db, link["id"], data_db, data_db, distinct_limit=1)
    assert res["partial"] is True
    assert any("обрезана" in n or "больше 1" in n for n in res["notes"])


def test_linked_rows_goes_to_the_right_side(db, data_db):
    link = L.save(db, "кв → жк", "apartments", "complex_id",
                  "housing_complexes", "id")
    out = L.linked_rows(db, link["id"], 10, data_db, data_db)
    assert out["ok"] is True
    assert [r["name"] for r in out["rows"]] == ["Аврора"]


def test_delete_removes_link(db):
    link = L.save(db, "временная", "a", "x", "b", "y")
    assert L.delete(db, link["id"]) == 1
    assert L.get(db, link["id"]) is None
