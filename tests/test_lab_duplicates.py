"""Дубликаты строк по набору ключевых полей — по всей таблице.

Чем это не «🔎 Где это?» и не сборочный дедуп
---------------------------------------------
`scrape_dedup` чистит повтор на входе, пока данные собираются; в уже собранной
базе он не смотрит. `find_everywhere` ищет одно значение по таблицам. Здесь
другой вопрос: «какие строки в этой таблице повторяют друг друга по выбранным
полям» — одна и та же квартира, заведённая дважды, или один ЖК с двумя карточками.

Что блок обещает и держит
-------------------------
* группы, а не пары: `count` — сколько строк в группе, и в ответ идут только
  группы size ≥ 2 (одиночка дубликатом не бывает);
* пустое ключевое поле — не ключ: строка, где ключ пуст, не может быть
  уверенным дубликатом, её не считаем и говорим, сколько таких пропущено;
* сортировка по размеру группы: сначала самые крупные засоры;
* «дубликатов нет» отличается от «таблица пуста» и от «нет такого поля»: чинят
  их по-разному, и экран обязан показать разницу;
* сравнение по `TRIM` и с учётом регистра: регистр кириллицы в SQLite не
  сворачивается (LOWER знает только латиницу), и это сказано прямо, а не
  скрыто за ложным «повторов нет».
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import duplicates as dup


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "dup.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE rows2 (id INTEGER, title TEXT, dev TEXT)")
        conn.executemany("INSERT INTO rows2 VALUES (?,?,?)",
                         [(1, "А", "Самолёт"),
                          (2, "А", "Самолёт"),   # дубль по title+dev
                          (3, "Б", "Самолёт"),
                          (4, "В", None),        # пустой ключ dev
                          (5, "В", None),        # тоже пустой — не считаем
                          (6, "Г", "Гк"),
                          (7, "Г", "Гк"),
                          (8, "Г", "Гк")])       # группа из трёх
    return str(path)


def _by(got):
    return {tuple(sorted((k, v["value"]) for k, v in g["key"].items())): g
            for g in got["groups"]}


def test_groups_are_sizes_at_least_two(db):
    got = dup.find(db, "rows2", ["title", "dev"])
    assert got["ok"] is True
    assert all(g["count"] >= 2 for g in got["groups"])
    assert got["rows"] == 8


def test_the_biggest_cluster_is_first(db):
    got = dup.find(db, "rows2", ["title", "dev"])
    counts = [g["count"] for g in got["groups"]]
    assert counts == sorted(counts, reverse=True)
    assert counts[0] == 3  # три «Г/Гк»


def test_blank_key_rows_are_skipped_and_named(db):
    got = dup.find(db, "rows2", ["title", "dev"])
    # строки 4 и 5 пусты по dev: они не дубликаты, и это сказано числом
    assert got["skipped_blank"] == 2
    # «В/''» не должно быть в группах
    assert not any(g["key"]["dev"]["value"] in (None, "")
                   for g in got["groups"])


def test_counts_total_matches_group_sizes(db):
    got = dup.find(db, "rows2", ["title", "dev"])
    assert got["dupe_rows"] == sum(g["count"] for g in got["groups"])
    assert got["dupe_groups"] == len(got["groups"])
    assert got["dupe_groups"] == 2  # {А,Самолёт}=2 и {Г,Гк}=3


def test_a_table_without_repeats_says_so_cleanly(tmp_path):
    path = tmp_path / "uniq.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (a TEXT)")
        conn.executemany("INSERT INTO t VALUES (?)", [("x",), ("y",), ("z",)])
    got = dup.find(str(path), "t", ["a"])
    assert got["ok"] is True
    assert got["groups"] == []
    assert got["dupe_groups"] == 0
    assert any("дубл" in n.lower() for n in got["notes"])


def test_no_keys_is_refused_not_guessed(db):
    got = dup.find(db, "rows2", [])
    assert got["ok"] is False
    assert got["reason_kind"] == "broken"


def test_unknown_column_is_broken_with_the_engine_text(db):
    got = dup.find(db, "rows2", ["nope"])
    assert got["ok"] is False
    assert got["reason_kind"] == "broken"
    assert "nope" in (got["reason"] or "")


def test_empty_table_is_empty_not_no_duplicates(tmp_path):
    path = tmp_path / "e.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (a TEXT)")
    got = dup.find(str(path), "t", ["a"])
    assert got["ok"] is False
    assert got["reason_kind"] == "empty"


def test_truncation_is_confessed(tmp_path):
    path = tmp_path / "many.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (a TEXT)")
        for i in range(40):
            conn.executemany("INSERT INTO t VALUES (?)", [(f"ключ {i}",)] * 2)
    got = dup.find(str(path), "t", ["a"], limit=10)
    assert got["shown"] == 10
    assert got["dupe_groups"] == 40
    assert any("обрезан" in n or "осталь" in n for n in got["notes"])


def test_the_sql_it_prints_ran_against_the_same_rows(db):
    from redcat.data.do_core import connect_ro
    got = dup.find(db, "rows2", ["title", "dev"])
    with connect_ro(db) as conn:
        n = len(conn.execute(got["sql"]).fetchall())
    assert n == got["shown"]


# ── какие именно строки повторяются: без номеров группой не попользуешься ────


def test_extra_rows_is_the_size_of_the_cleanup(db):
    """Оставить в группе нужно одну строку: «что убрать» — это не число строк
    в группах, и человек считает именно лишние."""
    got = dup.find(db, "rows2", ["title", "dev"])
    assert got["dupe_rows"] == 5 and got["dupe_groups"] == 2
    assert got["extra_rows"] == 3
    assert any("сверх первой" in n for n in got["notes"])


def test_a_group_names_the_rows_inside_it(db):
    """Список групп без id бесполезен: слить карточки можно только зная, какие
    строки держать в руках."""
    got = dup.find(db, "rows2", ["title", "dev"])
    big = got["groups"][0]                      # три «Г/Гк»
    assert big["count"] == 3
    assert sorted(big["ids"]) == ["6", "7", "8"]
    assert got["has_id"] is True


def test_ids_never_lie_about_the_group_size(db):
    """Номеров может быть меньше, чем строк в группе (обрезка, NULL в id), —
    и это должно быть видно, а не спрятано."""
    got = dup.find(db, "rows2", ["title", "dev"])
    for g in got["groups"]:
        assert len(g["ids"]) <= g["count"]
        assert g["ids_more"] == g["count"] - len(g["ids"])


def test_a_long_group_is_cut_but_says_by_how_much(tmp_path):
    path = tmp_path / "big.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER, a TEXT)")
        for i in range(40):
            conn.execute("INSERT INTO t VALUES (?,?)", (i + 1, "ключ"))
    got = dup.find(str(path), "t", ["a"], limit=5)
    g = got["groups"][0]
    assert g["count"] == 40
    assert len(g["ids"]) == dup.ID_MAX
    assert g["ids_more"] == 40 - dup.ID_MAX


def test_a_table_without_id_column_says_so(tmp_path):
    path = tmp_path / "noid.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (a TEXT)")
        conn.executemany("INSERT INTO t VALUES (?)", [("x",), ("x",)])
    got = dup.find(str(path), "t", ["a"])
    assert got["ok"] is True
    assert got["has_id"] is False
    assert got["groups"][0]["ids"] == []
    assert any("id" in n for n in got["notes"])



# ── маршрут: человек выбирает таблицу и поля, а не пишет ключи вручную ──────

from redcat.web import web_handler, web_routes_lab  # noqa: E402


class _Route(web_handler.Handler):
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
def served(tmp_path, monkeypatch):
    """Настоящий маршрут поверх базы с дублями: ключи приходят строкой через
    запятую, как их передаёт экран."""
    from redcat.data import studio_store as store
    from redcat.web import web_data
    studio = tmp_path / "studio.db"
    store.init(studio)
    data = tmp_path / "redcat_data.db"
    with sqlite3.connect(data) as conn:
        conn.execute("CREATE TABLE rows2 (id INTEGER, title TEXT, dev TEXT)")
        conn.executemany("INSERT INTO rows2 VALUES (?,?,?)",
                         [(1, "А", "Самолёт"), (2, "А", "Самолёт"),
                          (3, "Б", "Самолёт"), (4, "В", None), (5, "В", None),
                          (6, "Г", "Гк"), (7, "Г", "Гк"), (8, "Г", "Гк")])
    for module in (web_data, web_routes_lab):
        for attr, value in (("DATA_DB", data), ("STUDIO_DB", studio),
                            ("EXTERNAL_DB", tmp_path / "external.db"),
                            ("STATS_DB", tmp_path / "run_stats.db")):
            if hasattr(module, attr):
                monkeypatch.setattr(module, attr, value)
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: data)
    return data


def _get(route, params):
    r = _Route()
    r._api_lab_get(route, lambda name, default="": params.get(name, default))
    return r


def test_the_route_counts_groups_by_several_keys(served):
    r = _get("dupe_groups", {"table": "rows2", "keys": "title,dev"})
    assert r.error is None, r.error
    assert r.payload["ok"] is True
    assert r.payload["dupe_groups"] == 2
    assert r.payload["dupe_rows"] == 5
    assert [g["count"] for g in r.payload["groups"]][0] == 3
    assert isinstance(r.payload["took_ms"], int)
    assert r.payload["db"] == "redcat"


def test_the_route_refuses_a_key_list_of_one_empty_string(served):
    """«Поиск дубликатов по ничему» — не пустой ответ, а отказ: иначе экран
    показал бы «дубликатов нет» там, где поля просто не выбрали."""
    r = _get("dupe_groups", {"table": "rows2", "keys": " , "})
    assert r.error and "ключ" in r.error.lower()
    assert r.payload is None


def test_the_route_caps_the_limit_and_says_so(served):
    r = _get("dupe_groups", {"table": "rows2", "keys": "title", "limit": "1"})
    assert r.error is None, r.error
    assert r.payload["shown"] == 1
    assert r.payload["dupe_groups"] >= 2
    assert any("обрезан" in n for n in r.payload["notes"])


def test_the_route_mangles_rubbish_in_limit_into_a_reason(served):
    r = _get("dupe_groups", {"table": "rows2", "keys": "title",
                            "limit": "abc"})
    assert r.error and "limit" in r.error

