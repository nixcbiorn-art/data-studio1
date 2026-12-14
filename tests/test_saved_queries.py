"""Сохранённые SQL-запросы: upsert по имени, guard при сохранении, счётчик."""
from __future__ import annotations

import pytest

from redcat.data import do_sql
from redcat.data import saved_queries as sq
from redcat.data import studio_store as store


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "studio.db"
    store.init(path)
    return path


def test_save_and_list(db):
    saved = sq.save(db, "Цены за м²", "data",
                    "SELECT id, price FROM apartments")
    assert saved["created"] is True
    items = sq.list_queries(db)
    assert [x["name"] for x in items] == ["Цены за м²"]
    assert items[0]["db"] == "data"


def test_same_name_updates_instead_of_duplicating(db):
    sq.save(db, "Отчёт", "data", "SELECT 1")
    again = sq.save(db, "Отчёт", "external", "SELECT 2")
    assert again["created"] is False
    items = sq.list_queries(db)
    assert len(items) == 1
    assert items[0]["sql"] == "SELECT 2"
    assert items[0]["db"] == "external"


def test_write_sql_is_rejected_at_save(db):
    """Нельзя сохранить то, что нельзя выполнить: список не должен врать."""
    with pytest.raises(ValueError):
        sq.save(db, "злой", "data", "UPDATE apartments SET price = 0")
    assert sq.list_queries(db) == []


def test_empty_query_and_empty_name_are_named(db):
    with pytest.raises(ValueError, match="Пустой запрос"):
        sq.save(db, "x", "data", "   ")
    with pytest.raises(ValueError, match="Название"):
        sq.save(db, "  ", "data", "SELECT 1")


def test_mark_run_counts_and_stamps(db):
    saved = sq.save(db, "Сводка", "data", "SELECT 1")
    sq.mark_run(db, saved["id"])
    sq.mark_run(db, saved["id"])
    row = sq.get(db, saved["id"])
    assert row["runs"] == 2
    assert row["last_run"]


def test_rename_refuses_clash_but_allows_free_name(db):
    a = sq.save(db, "А", "data", "SELECT 1")
    b = sq.save(db, "Б", "data", "SELECT 1")
    with pytest.raises(ValueError, match="уже есть"):
        sq.rename(db, b["id"], "А")
    assert sq.rename(db, b["id"], "В")["name"] == "В"
    assert sq.delete(db, a["id"]) == 1
    assert sq.get(db, a["id"]) is None


def test_reject_reason_is_shared_with_run_sql(db, tmp_path):
    """Guard один на сохранение и выполнение — одна функция на оба пути."""
    assert do_sql.sql_reject_reason("DROP TABLE x") is not None
    assert do_sql.sql_reject_reason("SELECT 1") is None
    assert sq.save(db, "ок", "data", "SELECT 1")["created"] is True
