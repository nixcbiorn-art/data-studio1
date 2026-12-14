"""Молча проигнорированный фильтр — это неверные цифры, а не «пусто».

`_apply_virtual_filters` строит EXISTS-подзапрос для `developer_name`, когда
такой колонки в таблице нет. Если таблицу связи не прочитать или в ней нет
нужных колонок, фильтр раньше просто исчезал: пользователь видел строки,
которые просил не показывать, и никто ему об этом не говорил. Теперь причина
ложится в `web_filters.filter_notes()` и попадает в `/api/health`.
"""
import sqlite3

import pytest

from redcat.web import web_filters


@pytest.fixture(autouse=True)
def _clear_notes():
    web_filters._FILTER_NOTES.clear()
    yield
    web_filters._FILTER_NOTES.clear()


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "data.db"
    with sqlite3.connect(str(path)) as conn:
        conn.execute("CREATE TABLE apartments (id INTEGER, housing_complex_id INTEGER)")
        conn.execute("CREATE TABLE housing_complexes (id INTEGER, developer_name TEXT)")
        conn.commit()
    return str(path)


def _virtual(db_path, table="apartments"):
    res = web_filters._apply_virtual_filters(
        db_path, table, [{"field": "developer_name", "value": "ГК"}])
    return res[0], res[1]


def test_working_filter_builds_sql_and_leaves_no_note(db):
    sql, args = _virtual(db)
    assert "EXISTS" in sql.upper()
    assert args == ["ГК"]
    assert web_filters.filter_notes() == {}


def test_unreadable_join_table_names_the_reason(db, monkeypatch):
    real = web_filters.dataops.columns

    def boom(db_path, table, *a, **k):
        if table == "housing_complexes":
            raise sqlite3.OperationalError("database is locked")
        return real(db_path, table, *a, **k)
    monkeypatch.setattr(web_filters.dataops, "columns", boom)
    sql, args = _virtual(db)
    assert (sql, args) == ("", [])
    notes = web_filters.filter_notes()
    assert len(notes) == 1, notes
    assert "не читается" in list(notes.values())[0], notes


def test_missing_join_columns_name_the_reason(tmp_path):
    path = tmp_path / "bare.db"
    with sqlite3.connect(str(path)) as conn:
        conn.execute("CREATE TABLE apartments (id INTEGER)")
        conn.commit()
    sql, args = _virtual(str(path), "apartments")
    assert (sql, args) == ("", [])
    notes = web_filters.filter_notes()
    assert notes, "фильтр отброшен — причина обязана быть названа"
    assert any("housing_complexes" in v for v in notes.values()), notes


def test_notes_survive_the_next_successful_call(db, monkeypatch):
    real = web_filters.dataops.columns

    def boom(db_path, table, *a, **k):
        if table == "housing_complexes":
            raise sqlite3.OperationalError("database is locked")
        return real(db_path, table, *a, **k)
    monkeypatch.setattr(web_filters.dataops, "columns", boom)
    _virtual(db)
    assert len(web_filters.filter_notes()) == 1
    monkeypatch.undo()
    _virtual(db)
    assert web_filters.filter_notes() == {}, "успех обязан снять прежнюю причину"


def test_unverified_filters_are_announced(db, monkeypatch):
    """Колонки не прочитать → фильтры проходят непроверенными, и это надо
    сказать вслух: молча принять чужое имя колонки «валидным» нельзя."""
    def boom(db_path, table, *a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(web_filters.dataops, "columns", boom)
    safe, dropped, virtual = web_filters._sanitize_filters(
        db, "apartments", [{"field": "нет_такой_колонки", "op": "eq", "value": "x"}])
    assert len(safe) == 1, "фильтр не выбрасываем: это расширило бы выдачу"
    assert dropped == []
    notes = web_filters.filter_notes()
    assert any("columns:apartments" in k for k in notes), notes
    assert "не проверены" in list(notes.values())[0], notes


def test_verified_filters_leave_no_columns_note(db):
    web_filters._sanitize_filters(db, "apartments",
                                  [{"field": "price", "op": "eq", "value": 1}])
    assert web_filters.filter_notes() == {}


def test_filter_notes_returns_a_copy(db, monkeypatch):
    real = web_filters.dataops.columns

    def boom(db_path, table, *a, **k):
        if table == "housing_complexes":
            raise sqlite3.OperationalError("database is locked")
        return real(db_path, table, *a, **k)
    monkeypatch.setattr(web_filters.dataops, "columns", boom)
    _virtual(db)
    notes = web_filters.filter_notes()
    notes.clear()
    assert web_filters.filter_notes(), "копия не должна чистить оригинал"
