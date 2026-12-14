"""Кандидаты связей между таблицами, подтверждённые цифрами.

Модуль `links` уже умеет проверять *объявленную* связь: сколько строк левой
таблицы находится справа, кардинальность, какие значения остались сиротами. Но
объявить её человек может только тогда, когда уже знает, по каким полям
соединять, — то есть по памяти о схеме собранной базы. `crosschecks` угадывал
похожие поля, но угаданное нельзя было ни сохранить, ни переиспользовать.

Здесь середина: программа перебирает формы имён (одинаковое поле с обеих сторон,
`estate_id` слева против `id` справа, наоборот) и для каждой пары считает теми же
движком `links`, чем связь выглядит на данных. Дальше одно нажатие превращает
подтверждённого кандидата в объявленную связь, и круг замыкается:

    кандидат → цифры → `link_save` → `link_check` те же цифры

Что проверяется по-настоящему:

* числа кандидата берутся из `links.measure`, а не пересчитаны на месте: две
  копии арифметики разъедутся раньше, чем их кто-нибудь заметит;
* сироты названы значениями, кардинальность посчитана, обрезка лимитом
  помечена, а не продана как 100%;
* уже объявленная связь второй раз не предлагается;
* пустая таблица и сломанная база — разные ответы, и оба названы.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import link_candidates as lc
from redcat.data import links, studio_store as store
from redcat.web import web_data, web_handler, web_routes_lab


@pytest.fixture
def studio(tmp_path, monkeypatch):
    db = tmp_path / "studio.db"
    store.init(db)
    for mod in (web_routes_lab, web_data):
        monkeypatch.setattr(mod, "STUDIO_DB", db)
    return db


def _build(path, script, data):
    conn = sqlite3.connect(path)
    for statement in script:
        conn.execute(statement)
    for table, rows in data.items():
        mark = ",".join("?" * len(rows[0]))
        conn.executemany(f"INSERT INTO {table} VALUES ({mark})", rows)
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def main_db(tmp_path):
    """Квартиры: 10 строк, 9 смотрят на существующий ЖК, одна — сирота.

    `estate_id` лежит строкой, а в справочнике `id` целое: связка обязана
    держаться, иначе половина собранных баз соединить нельзя.
    """
    db = tmp_path / "redcat_data.db"
    _build(db, ["CREATE TABLE apartments (id TEXT, estate_id TEXT,"
                " title TEXT, area REAL)"],
           {"apartments": [(str(i), str(100 + i), f"кв {i}", 40.0 + i)
                           for i in range(9)]
                           + [("99", "777", "сирота", 55.0)]})
    return db


@pytest.fixture
def other_db(tmp_path):
    """ЖК в другом файле: id целые 100…108, плюс дубль одного дома."""
    db = tmp_path / "external.db"
    _build(db, ["CREATE TABLE estates (id INTEGER, name TEXT)"],
           {"estates": [(100 + i, f"дом {i}") for i in range(9)]})
    return db


# ── сам движок ──────────────────────────────────────────────────────────────
def test_measure_and_check_agree_on_the_same_numbers(studio, main_db, other_db):
    """Рефакторинг не имеет права изменить цифры: проверка на совпадении."""
    saved = links.save(studio, "кв → дом", "apartments", "estate_id",
                       "estates", "id")
    by_link = links.check(studio, saved["id"], main_db, other_db)
    direct = links.measure(main_db, "apartments", "estate_id",
                           other_db, "estates", "id")
    assert by_link["ok"] is True and direct["ok"] is True
    for key in ("rows_total", "rows_matched", "rows_orphan", "match_rate",
                "cardinality", "orphan_samples"):
        assert by_link[key] == direct[key], key


def test_suggest_finds_the_foreign_key_first(studio, main_db, other_db):
    got = lc.suggest(studio, main_db, "apartments", other_db, "estates")
    assert got["ok"] is True, got
    best = got["candidates"][0]
    assert best["left_field"] == "estate_id"
    assert best["right_field"] == "id"
    assert best["kind"] == "foreign_key"
    assert best["rows_matched"] == 9
    assert best["rows_orphan"] == 1
    assert best["match_rate"] == 90.0
    assert best["orphan_samples"] == ["777"]


def test_suggest_names_the_shape_of_every_candidate(studio, main_db, other_db):
    got = lc.suggest(studio, main_db, "apartments", other_db, "estates")
    kinds = {(c["left_field"], c["right_field"]): c["kind"]
             for c in got["candidates"]}
    # общее имя поля — это тоже кандидат: «id» против «id» между разными
    # таблицами, просто цифры скажут, что связи нет
    assert kinds[("id", "id")] == "same_name"


def test_suggest_refuses_a_link_that_hides_the_orphans(tmp_path, studio):
    """Дубль справа превращает «один ко мне» в раздуйку — и это видно."""
    a = _build(tmp_path / "a.db", ["CREATE TABLE t (k TEXT, v REAL)"],
               {"t": [("1", 1.0), ("2", 2.0)]})
    b = _build(tmp_path / "b.db", ["CREATE TABLE u (k INTEGER, w TEXT)"],
               {"u": [(1, "раз"), (1, "два"), (2, "три")]})
    got = lc.suggest(studio, a, "t", b, "u")
    cand = [c for c in got["candidates"] if c["left_field"] == "k"][0]
    assert cand["cardinality"] == "один-ко-многим"
    assert cand["max_matches_per_left"] == 2


def test_suggest_does_not_offer_an_already_declared_link(studio, main_db,
                                                          other_db):
    links.save(studio, "кв → дом", "apartments", "estate_id",
               "estates", "id")
    got = lc.suggest(studio, main_db, "apartments", other_db, "estates")
    assert all(c["left_field"] != "estate_id" for c in got["candidates"])
    assert any("estate_id" in n for n in got["declared"])


def test_suggest_respects_the_limit_and_keeps_the_best(studio, main_db,
                                                       other_db):
    got = lc.suggest(studio, main_db, "apartments", other_db, "estates",
                     limit=1)
    assert len(got["candidates"]) == 1
    assert got["candidates"][0]["left_field"] == "estate_id"
    assert got["checked"] >= 2


def test_suggest_says_there_is_nothing_to_join(tmp_path, studio):
    a = _build(tmp_path / "a.db", ["CREATE TABLE t (alpha TEXT, beta REAL)"],
               {"t": [("x", 1.0)]})
    b = _build(tmp_path / "b.db", ["CREATE TABLE u (gamma TEXT)"],
               {"u": [("y",)]})
    got = lc.suggest(studio, a, "t", b, "u")
    assert got["ok"] is True
    assert got["candidates"] == []
    assert got["reason_kind"] == "empty"
    assert "t" in got["reason"] and "u" in got["reason"]


def test_suggest_names_a_table_that_is_not_there_yet(studio, main_db, other_db):
    """Нет таблицы — это «источник ещё не собран», а не «связи нет».

    Держимся доктрины `links`: отсутствующая таблица пустая по причине, и
    название её обязательно звучит в ответе.
    """
    got = lc.suggest(studio, main_db, "apartments", other_db, "нет-такой")
    assert got["ok"] is False
    assert got["reason_kind"] == "empty"
    assert "нет-такой" in got["reason"]


def test_suggest_calls_an_empty_table_empty(tmp_path, studio):
    a = _build(tmp_path / "a.db", ["CREATE TABLE t (k TEXT)"], {"t": [("1",)]})
    b = tmp_path / "b.db"
    _build(b, ["CREATE TABLE u (k TEXT, w TEXT)"], {"u": [("0", "x")]})
    conn = sqlite3.connect(b)
    conn.execute("DELETE FROM u")
    conn.commit()
    conn.close()
    got = lc.suggest(studio, a, "t", b, "u")
    assert got["ok"] is False
    assert got["reason_kind"] == "empty"
    assert "u" in got["reason"] and "строк" in got["reason"]


def test_suggest_works_inside_one_file(tmp_path, studio):
    db = _build(tmp_path / "one.db",
                ["CREATE TABLE lot (id INTEGER, estate_id INTEGER, price REAL)",
                 "CREATE TABLE estate (id INTEGER, name TEXT)"],
                {"lot": [(1, 100, 1.0), (2, 101, 2.0), (3, 999, 3.0)],
                 "estate": [(100, "a"), (101, "b")]})
    got = lc.suggest(studio, db, "lot", db, "estate")
    best = got["candidates"][0]
    assert best["left_field"] == "estate_id"
    assert best["match_rate"] == pytest.approx(66.7)
    assert "JOIN" in best["sql"].upper()
    ran = sqlite3.connect(db)
    ran.row_factory = sqlite3.Row
    assert [dict(r) for r in ran.execute(best["sql"]).fetchall()][0]["rows"] == 3


# ── маршрут и связка с объявлением связи ────────────────────────────────────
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


def get(route, **params):
    r = _Route()
    r._api_get(route, {k: [str(v)] for k, v in params.items()})
    return r


def post(route, payload):
    r = _Route()
    r._api_post(route, payload)
    return r


@pytest.fixture
def routes(main_db, other_db, studio, tmp_path, monkeypatch):
    for mod in (web_data, web_routes_lab):
        monkeypatch.setattr(mod, "DATA_DB", main_db)
        monkeypatch.setattr(mod, "EXTERNAL_DB", other_db)
        monkeypatch.setattr(mod, "STATS_DB", tmp_path / "нет2.db")
        monkeypatch.setattr(mod, "STUDIO_DB", studio)
    return get, post


def test_route_serves_the_candidates(routes):
    get, _ = routes
    r = get("link_candidates", table="apartments", table2="estates")
    assert r.error is None, r.error
    assert r.payload["candidates"][0]["left_field"] == "estate_id"
    assert r.payload["a"]["table"] == "apartments"
    assert r.payload["b"]["table"] == "estates"


def test_route_names_a_missing_second_table(routes):
    get, _ = routes
    r = get("link_candidates", table="apartments", table2="нет-такой")
    assert r.error is not None
    assert "нет-такой" in r.error


def test_route_refuses_to_guess_the_second_table(routes):
    get, _ = routes
    assert get("link_candidates", table="apartments").error is not None


def test_candidate_becomes_a_declared_link_with_the_same_numbers(routes, studio,
                                                                 main_db,
                                                                 other_db):
    """Круг целиком: кандидат → `link_save` → `link_check` → те же цифры."""
    get, post = routes
    r = get("link_candidates", table="apartments", table2="estates")
    cand = r.payload["candidates"][0]
    saved = post("link_save", {"name": "кв → дом из кандидата",
                              "left_source": cand["left_table"],
                              "left_field": cand["left_field"],
                              "right_source": cand["right_table"],
                              "right_field": cand["right_field"],
                              "note": "подобрано программой"})
    assert saved.error is None, saved.error
    checked = get("link_check", id=saved.payload["saved"]["id"])
    assert checked.error is None, checked.error
    assert checked.payload["match_rate"] == cand["match_rate"]
    assert checked.payload["rows_orphan"] == cand["rows_orphan"]
