"""Досье на запись: всё, что с ней связано по объявленным связям.

`link_rows` умеет переходить по одной выбранной связи — человек должен знать,
какие связи у этой таблицы есть, и переключаться между ними вручную. На практике
вопрос звучит иначе: «что вообще связано с этой квартирой». Ответ — список
таблиц и строк, а не одна строка таблицы.

`record_dossier` собирает его из того, что в проекте уже есть: объявленные связи
(`links`) и тот же движок перехода. Проверяется по-настоящему:

* досье идёт только по объявленным связям и говорит об этом вслух: если связи
  нет, записи в ответе нет — это не «связей нет в природе», а «их никто не
  объявил»;
* значение ищется по одному полю, поэтому связи по другим полям этой же таблицы
  не подмешиваются, но и не молчат: они посчитаны и названы;
* переход работает в обе стороны: связь, объявленная «справочник → строки»,
  так же ведёт от строки к справочнику;
* битая сторона (нет таблицы или поля) не роняет весь ответ: она названа в своей
  строке, остальные считаются;
* обрезка страницей помечена, а не продана как всё, что есть.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import links, record_dossier, studio_store as store
from redcat.web import web_data, web_handler, web_routes_lab


@pytest.fixture
def studio(tmp_path, monkeypatch):
    db = tmp_path / "studio.db"
    store.init(db)
    for mod in (web_routes_lab, web_data):
        monkeypatch.setattr(mod, "STUDIO_DB", db)
    return db


@pytest.fixture
def main_db(tmp_path):
    path = tmp_path / "redcat.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE apartments (id INTEGER, estate_id TEXT,"
                 " price REAL)")
    conn.executemany("INSERT INTO apartments VALUES (?,?,?)",
                     [(1, "7", 200.0), (2, "7", 300.0), (3, "8", 400.0),
                      (4, "7", 500.0), (5, "7", 600.0), (6, None, 700.0)])
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def other_db(tmp_path):
    path = tmp_path / "external.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE estates (id INTEGER, title TEXT)")
    conn.execute("CREATE TABLE providers (id INTEGER, estate_id TEXT,"
                 " name TEXT)")
    conn.executemany("INSERT INTO estates VALUES (?,?)",
                     [(7, "ЖК Романов"), (8, "ЖК Квадрат")])
    conn.executemany("INSERT INTO providers VALUES (?,?,?)",
                     [(1, "7", "ООО Ромашка"), (2, "9", "ООО Тюльпан")])
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def db_of(main_db, other_db):
    def resolve(table):
        if table in ("apartments",):
            return main_db
        if table in ("estates", "providers"):
            return other_db
        return None
    return resolve


def declare(studio, name, left, lf, right, rf):
    return links.save(studio, name, left, lf, right, rf)["id"]


def test_a_declared_link_gives_the_other_side(studio, db_of):
    declare(studio, "квартиры → ЖК", "apartments", "estate_id",
            "estates", "id")
    got = record_dossier.build(studio, "apartments", "estate_id", "7", db_of)
    assert got["ok"] is True, got["reason"]
    hop = got["hops"][0]
    assert hop["table"] == "estates" and hop["direction"] == "forward"
    assert [r["title"] for r in hop["rows"]] == ["ЖК Романов"]


def test_the_record_itself_is_in_the_answer(studio, db_of):
    declare(studio, "квартиры → ЖК", "apartments", "estate_id",
            "estates", "id")
    got = record_dossier.build(studio, "apartments", "estate_id", "7", db_of)
    assert got["anchor"]["count"] == 4
    assert got["anchor"]["columns"] == ["id", "estate_id", "price"]
    assert len(got["anchor"]["rows"]) == got["anchor"]["count"]


def test_the_link_works_in_both_directions(studio, db_of):
    """Одна объявленная связь, а идут от неё в обе стороны.

    Связь объявлена «квартиры → ЖК». Стоя на квартире, переход зовётся
    `forward`, стоя на ЖК — `back`: направление описывает не воля автора
    связи, а то, с какой записи человек смотрит.
    """
    declare(studio, "квартиры → ЖК", "apartments", "estate_id",
            "estates", "id")
    there = record_dossier.build(studio, "apartments", "estate_id", "7", db_of)
    assert there["hops"][0]["direction"] == "forward"
    back = record_dossier.build(studio, "estates", "id", "7", db_of)
    hop = back["hops"][0]
    assert hop["direction"] == "back" and hop["table"] == "apartments"
    assert hop["count"] == 4


def test_several_links_of_one_record_are_all_answered(studio, db_of):
    declare(studio, "квартиры → ЖК", "apartments", "estate_id",
            "estates", "id")
    declare(studio, "ЖК → подрядчики", "providers", "estate_id",
            "estates", "id")
    got = record_dossier.build(studio, "estates", "id", "7", db_of)
    assert {h["table"] for h in got["hops"]} == {"apartments", "providers"}
    assert got["links_used"] == 2


def test_a_field_without_declared_links_is_empty_and_points_further(
        studio, db_of):
    declare(studio, "квартиры → ЖК", "apartments", "estate_id",
            "estates", "id")
    got = record_dossier.build(studio, "apartments", "price", "200", db_of)
    assert got["ok"] is False and got["reason_kind"] == "empty"
    assert "price" in got["reason"]
    assert "кандидат" in got["reason"]


def test_links_on_other_fields_are_counted_and_named(studio, db_of):
    declare(studio, "квартиры по цене", "apartments", "price",
            "estates", "id")
    declare(studio, "квартиры → ЖК", "apartments", "estate_id",
            "estates", "id")
    got = record_dossier.build(studio, "apartments", "estate_id", "7", db_of)
    assert got["links_other_field"] == 1
    assert any("price" in note for note in got["notes"])


def test_a_broken_side_is_named_and_the_rest_survives(studio, db_of):
    declare(studio, "квартиры → призраки", "apartments", "estate_id",
            "ghosts", "id")
    declare(studio, "квартиры → ЖК", "apartments", "estate_id",
            "estates", "id")
    got = record_dossier.build(studio, "apartments", "estate_id", "7", db_of)
    assert got["ok"] is True
    broken = [h for h in got["hops"] if h["ok"] is False]
    assert len(broken) == 1 and broken[0]["reason_kind"] == "broken"
    assert any(h["table"] == "estates" and h["rows"] for h in got["hops"])


def test_a_value_that_is_not_there_is_empty_not_an_error(studio, db_of):
    declare(studio, "квартиры → ЖК", "apartments", "estate_id",
            "estates", "id")
    got = record_dossier.build(studio, "apartments", "estate_id", "999", db_of)
    assert got["ok"] is False and got["reason_kind"] == "empty"
    assert "999" in got["reason"]


def test_the_page_limit_is_confessed(studio, db_of):
    declare(studio, "ЖК → квартиры", "estates", "id",
            "apartments", "estate_id")
    got = record_dossier.build(studio, "estates", "id", "7", db_of,
                               page_size=2)
    hop = got["hops"][0]
    assert len(hop["rows"]) == 2 and hop["truncated"] is True
    assert hop["count"] == 4
    assert any("2" in note for note in got["notes"])


def test_the_anchor_query_is_the_one_that_was_run(studio, db_of, main_db):
    declare(studio, "квартиры → ЖК", "apartments", "estate_id",
            "estates", "id")
    got = record_dossier.build(studio, "apartments", "estate_id", "7", db_of)
    assert 'CAST("estate_id" AS TEXT)' in got["sql"]
    conn = sqlite3.connect(main_db)
    try:
        assert len(conn.execute(got["sql"], ("7",)).fetchall()) == 4
    finally:
        conn.close()


def test_no_field_or_no_value_is_a_question_not_a_crash(studio, db_of):
    with pytest.raises(ValueError):
        record_dossier.build(studio, "apartments", "", "7", db_of)
    with pytest.raises(ValueError):
        record_dossier.build(studio, "apartments", "estate_id", "  ", db_of)


class _Route(web_handler.Handler):
    """Тот же маршрутизатор, что и в браузере, только без сокета."""

    def __init__(self):
        self.payload = None
        self.error = None
        self.status = None

    def _send(self, obj, status=200, *a, **kw):
        self.payload = obj
        self.status = status

    def _error(self, message, status=400):
        self.error = message
        self.status = status


@pytest.fixture
def routes(main_db, other_db, studio, tmp_path, monkeypatch):
    for mod in (web_data, web_routes_lab):
        monkeypatch.setattr(mod, "DATA_DB", main_db)
        monkeypatch.setattr(mod, "EXTERNAL_DB", other_db)
        monkeypatch.setattr(mod, "STATS_DB", tmp_path / "нет2.db")
        monkeypatch.setattr(mod, "STUDIO_DB", studio)

    def one(name, default=""):
        return values.get(name, [default])[0]

    values = {}

    def call(**params):
        values.clear()
        values.update({k: [str(v)] for k, v in params.items()})
        r = _Route()
        r._api_lab_get("record_dossier", one)
        return r
    return call


def test_the_route_answers_on_two_databases(routes):
    r = routes(table="apartments", field="estate_id", value="7")
    assert r.error is None, r.error
    assert r.payload is not None, "маршрут не распознан"
    assert r.payload["reason_kind"] == "empty"
    assert "кандидат" in r.payload["reason"]


def test_the_route_declares_the_link_it_used(routes, studio):
    declare(studio, "квартиры → ЖК", "apartments", "estate_id",
            "estates", "id")
    r = routes(table="apartments", field="estate_id", value="7")
    assert r.payload["hops"][0]["table"] == "estates"


def test_the_route_asks_for_the_value_it_was_not_given(routes):
    assert routes(table="apartments", field="estate_id").error is not None
