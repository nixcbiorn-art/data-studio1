"""Уникальность полей: по каким колоннам таблицу можно опознавать, а по каким — нет.

Чем это не «🕳 Провалы» и не «👯 Дубликаты»
-------------------------------------------
Провалы считают, сколько в поле настоящих значений. Дубликаты ищут повтор по
выбранному ключу. Здесь вопрос другой и он задаётся до выбора ключа: «есть ли в
этой таблице колонна, которая не повторяется». Без ответа на него человек либо
джойнит по полю с дублями, либо считает `id` находкой, хотя это просто служебный
столбец.

Что блок обещает и держит
-------------------------
* считается вся таблица одним проходом, а не выборка: уникальность по 600
  строкам — это не уникальность;
* заглушки и пустота из зачёта вынуты: поле из «По запросу» во всех строках
  выглядит уникальным (один вариант!), но ключом быть не может;
* `distinct` — число разных настоящих написаний, `share` — их доля от настоящих
  строк; `share == 1` значит «повторов нет», и только;
* поле, полное и без повторов, помечено как годное в ключ: это единственный
  случай, когда `share == 1` достаточно;
* служебные колонки не скрываются и не выдаются за находку: `notes` говорит,
  что `id` уникален по построению.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import uniqueness as un


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "uniq.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE offers (id INTEGER, uuid TEXT, title TEXT,"
                     " dev TEXT, city TEXT, note TEXT)")
        rows = [
            (1, "u-1", "Самолёт", "Самолёт", "Москва", ""),
            (2, "u-2", "Самолёт", "самолёт", "Москва", "По запросу"),
            (3, "u-3", "Гк Рублёв", None, "Москва", "По запросу"),
            (4, "u-4", None, "Самолёт", "Химки", None),
            (5, "u-5", "Гк Рублёв ", "Самолёт", None, "заметка"),
        ]
        conn.executemany("INSERT INTO offers VALUES (?,?,?,?,?,?)", rows)
    return str(path)


def _by(got):
    return {f["field"]: f for f in got["fields"]}


def test_the_whole_table_is_counted(db):
    got = un.scan(db, "offers")
    assert got["ok"] is True
    assert got["rows"] == 5
    assert got["fields_n"] == 6
    assert set(_by(got)) == {"id", "uuid", "title", "dev", "city", "note"}


def test_a_column_without_repeats_is_no_repeat(db):
    got = un.scan(db, "offers")
    u = _by(got)["uuid"]
    # 5 разных настоящих написаний из 5 настоящих строк
    assert u["real"] == 5 and u["distinct"] == 5
    assert u["share"] == 1.0
    assert u["no_repeats"] is True
    assert u["kind"] == "key"        # полно и без повторов — годится в ключ


def test_blanks_and_stubs_are_not_counted_as_variants(db):
    """Поле из одних заглушек технически «не повторяется», но ключом быть не
    может: пустоту и «По запросу» в зачёт не берём."""
    got = un.scan(db, "offers")
    n = _by(got)["note"]
    assert n["empty"] == 2 and n["stub"] == 2 and n["real"] == 1
    assert n["distinct"] == 1
    assert n["kind"] == "dead"       # настоящих значений почти нет


def test_trailing_space_is_the_same_writing(db):
    got = un.scan(db, "offers")
    t = _by(got)["title"]
    # «Гк Рублёв» и «Гк Рублёв » — одно написание: TRIM общий с дубликатами
    assert t["real"] == 4 and t["distinct"] == 2


def test_case_matters_and_says_so(db):
    got = un.scan(db, "offers")
    d = _by(got)["dev"]
    # «Самолёт» и «самолёт» — два написания: LOWER() в SQLite не знает кириллицы.
    # Без учёта регистра было бы одно: разница в том и состоит тест
    assert d["real"] == 4 and d["distinct"] == 2
    assert any("регистр" in n for n in got["notes"])


def test_a_low_cardinality_column_is_a_dictionary(db):
    got = un.scan(db, "offers")
    c = _by(got)["city"]
    assert c["real"] == 4 and c["distinct"] == 2
    assert c["kind"] == "few"        # годится в разрез, не в ключ
    assert c["share"] < 1.0


def test_fields_are_sorted_by_verdict_then_by_share(db):
    """Сортировка только по доле подняла бы поле из 38 строк над ключом всей
    таблицы: читать начинают сверху, и сверху должен быть ответ на вопрос
    «чем опознавать строки»."""
    got = un.scan(db, "offers")
    order = {"key": 0, "no_repeat": 1, "spread": 2, "few": 3, "dead": 4}
    ranks = [order[f["kind"]] for f in got["fields"]]
    assert ranks == sorted(ranks)
    assert got["fields"][0]["kind"] == "key"
    assert got["fields"][-1]["kind"] == "dead"


def test_an_empty_table_is_empty_not_all_unique(tmp_path):
    path = tmp_path / "e.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (a TEXT)")
    got = un.scan(str(path), "t")
    assert got["ok"] is False and got["reason_kind"] == "empty"


def test_a_missing_table_is_broken_with_the_engine_text(db):
    got = un.scan(db, "nope")
    assert got["ok"] is False and got["reason_kind"] == "broken"
    assert "nope" in (got["reason"] or "")


def test_a_table_without_a_name_is_refused(db):
    got = un.scan(db, "")
    assert got["ok"] is False and got["reason_kind"] == "broken"


def test_the_printed_sql_is_the_sql_that_ran(db):
    """Экран обещает, что человек может пересчитать то же самое сам, — значит
    запрос из ответа обязан быть тем самым и содержать те же функции."""
    from redcat.data.do_core import connect_ro
    got = un.scan(db, "offers")
    assert "COUNT(DISTINCT" in got["sql"]
    with connect_ro(db) as conn:
        row = conn.execute(got["sql"]).fetchone()
    assert int(row[0]) == 5


def test_truncation_is_confessed(tmp_path):
    path = tmp_path / "wide.db"
    with sqlite3.connect(path) as conn:
        cols = ", ".join(f"c{i} TEXT" for i in range(40))
        conn.execute(f"CREATE TABLE wide ({cols})")
        conn.execute("INSERT INTO wide VALUES (" + ", ".join(
            ["'в'"] * 30 + ["NULL"] * 10) + ")")
    got = un.scan(str(path), "wide", max_fields=10)
    assert got["shown"] == 10 and got["fields_n"] == 40
    assert any("обрезан" in n for n in got["notes"])


# ── маршрут ─────────────────────────────────────────────────────────────────

from redcat.web import web_handler, web_routes_lab  # noqa: E402


class _Route(web_handler.Handler):
    def __init__(self):
        self.payload = None
        self.error = None

    def _send(self, obj, status=200, *a, **kw):
        self.payload = obj
        self.status = status

    def _error(self, message, status=400):
        self.error = message
        self.status = status


@pytest.fixture
def served(tmp_path, monkeypatch):
    from redcat.data import studio_store as store
    from redcat.web import web_data
    studio = tmp_path / "studio.db"
    store.init(studio)
    data = tmp_path / "redcat_data.db"
    with sqlite3.connect(data) as conn:
        conn.execute("CREATE TABLE offers (id INTEGER, uuid TEXT, dev TEXT)")
        conn.executemany("INSERT INTO offers VALUES (?,?,?)",
                         [(1, "u-1", "Самолёт"), (2, "u-2", "Самолёт"),
                          (3, "u-3", None)])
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


def test_the_route_answers_for_a_table(served):
    r = _get("uniqueness", {"table": "offers"})
    assert r.error is None, r.error
    assert r.payload["ok"] is True
    fields = {f["field"]: f for f in r.payload["fields"]}
    assert fields["uuid"]["kind"] == "key"
    assert fields["dev"]["kind"] == "few"
    assert isinstance(r.payload["took_ms"], int)
    assert r.payload["db"] == "redcat"


def test_the_route_refuses_a_table_it_was_not_given(served):
    r = _get("uniqueness", {})
    assert r.error and "таблиц" in r.error.lower()


def test_the_route_bounds_the_field_list(served):
    r = _get("uniqueness", {"table": "offers", "limit": "abc"})
    assert r.error and "limit" in r.error
