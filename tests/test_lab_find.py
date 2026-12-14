"""«Где это?» — поиск значения по всем таблицам собранной базы.

Зачем блок: в базе 20+ таблиц и в каждой десятки полей, и на вопрос «где вообще
живёт этот объект / телефон / метка» сейчас отвечает только человек, который
помнит схему, или рукописный SQL по каждой таблице. Движок `do_sql` умеет
выполнить запрос, `analytics_kit` умеет перечислить таблицы и поля, но никто
не перебирает их сам. Здесь он перебирает — одним проходом по таблице, а не
запросом на колонку.

Что проверяется по-настоящему:

* знак `%` в строке поиска — это текст, а не джокер: иначе «100%» находит
  «скидка 1000» и человек получает ответ, которого не существует;
* пустой результат и несущаяся база различаются: «не найдено» и «базу не
  открыть» — это разные ответы;
* ответ идёт с текстом запроса, который реально выполняется через SQL-читалку,
  то есть находка превращается в сохранённый запрос и секцию печатного отчёта;
* лимит режет строки, но не счётчик по колонке: «2 совпадения, показана 1» —
  честнее, чем «1 совпадение»;
* имя таблицы с пробелом остаётся именем, а не синтаксической ошибкой.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import do_sql
from redcat.data import find_everywhere as finder
from redcat.data import studio_store as store
from redcat.web import web_data, web_handler, web_routes_lab


@pytest.fixture
def studio(tmp_path, monkeypatch):
    db = tmp_path / "studio.db"
    store.init(db)
    monkeypatch.setattr(web_routes_lab, "STUDIO_DB", db)
    return db


@pytest.fixture
def data(tmp_path, monkeypatch):
    """Три нормальные таблицы и одна с пробелом в имени.

    `Codes` заведена специально под режим «равно»: в ней есть «100», «1000» и
    «x100y», поэтому подстрока и целое значение дают разный ответ. `note`
    содержит и «100% ремонт», и «скидка 1000» — на них видно, что `%` не
    превращается в джокер.
    """
    db = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE Apart (id TEXT, district TEXT, price REAL, note TEXT)")
    conn.execute("CREATE TABLE Contacts (name TEXT, phone TEXT)")
    conn.execute("CREATE TABLE Codes (code TEXT)")
    conn.execute('CREATE TABLE "odd name" (tag TEXT)')
    conn.executemany("INSERT INTO Apart VALUES (?,?,?,?)", [
        ("1", "центр", 9_000_000, "100% ремонт"),
        ("2", "центр", 11_000_000, "торг"),
        ("3", "спальный", 6_000_000, "скидка 1000"),
    ])
    conn.executemany("INSERT INTO Contacts VALUES (?,?)", [
        ("Иван Петров", "+7 900 000-11-22"),
        ("Мария", None),
    ])
    conn.executemany("INSERT INTO Codes VALUES (?)", [("100",), ("1000",), ("x100y",)])
    conn.execute('INSERT INTO "odd name" VALUES (?)', ("найди меня",))
    conn.commit()
    conn.close()
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: db)
    monkeypatch.setattr(web_data, "DATA_DB", db)
    monkeypatch.setattr(web_data, "STUDIO_DB", tmp_path / "studio.db")
    monkeypatch.setattr(web_data, "EXTERNAL_DB", tmp_path / "нет.db")
    monkeypatch.setattr(web_data, "STATS_DB", tmp_path / "нет2.db")
    monkeypatch.setattr(web_routes_lab, "DATA_DB", db)
    monkeypatch.setattr(web_routes_lab, "EXTERNAL_DB", tmp_path / "нет.db")
    monkeypatch.setattr(web_routes_lab, "STATS_DB", tmp_path / "нет2.db")
    return db


# ── движок ──────────────────────────────────────────────────────────────────
def test_find_names_the_table_and_column_where_the_value_lives(data):
    got = finder.search(data, "центр")
    assert got["ok"] is True, got["reason"]
    hit = next(h for h in got["hits"] if h["table"] == "Apart")
    assert [c["field"] for c in hit["columns"]] == ["district"]
    assert hit["columns"][0]["count"] == 2
    # перебираем таблицы, а не колонки: на четыре таблицы — четыре прохода
    assert got["scanned"]["tables"] == 4


def test_find_treats_a_percent_as_plain_text_not_a_wildcard(data):
    got = finder.search(data, "100%")
    where = {(h["table"], c["field"]) for h in got["hits"] for c in h["columns"]}
    assert where == {("Apart", "note")}
    assert got["hits"][0]["columns"][0]["count"] == 1


def test_find_reports_nothing_as_empty_not_broken(data):
    got = finder.search(data, "такого-нет")
    assert got["ok"] is True
    assert got["hits"] == []
    assert got["reason_kind"] == "empty"
    assert got["scanned"]["tables"] == 4


def test_find_exact_mode_matches_the_whole_value(data):
    whole = finder.search(data, "100", mode="exact")
    codes = next(h for h in whole["hits"] if h["table"] == "Codes")
    assert codes["columns"][0]["count"] == 1
    part = finder.search(data, "100", mode="contains")
    pc = next(h for h in part["hits"] if h["table"] == "Codes")
    assert pc["columns"][0]["count"] == 3


def test_find_can_be_narrowed_to_one_table(data):
    got = finder.search(data, "центр", tables=["Contacts"])
    assert got["hits"] == []
    assert got["scanned"]["tables"] == 1


def test_find_rows_stop_at_the_limit_but_the_count_stays_true(data):
    got = finder.search(data, "центр", limit=1)
    hit = next(h for h in got["hits"] if h["table"] == "Apart")
    assert len(hit["rows"]) == 1
    assert hit["truncated"] is True
    assert hit["columns"][0]["count"] == 2


def test_find_quotes_a_table_name_with_a_space(data):
    got = finder.search(data, "найди меня")
    assert [h["table"] for h in got["hits"]] == ["odd name"]
    assert '"odd name"' in got["hits"][0]["sql"]


def test_hit_sql_is_a_real_query_the_sql_reader_can_run(data):
    hit = next(h for h in finder.search(data, "центр")["hits"]
               if h["table"] == "Apart")
    got = do_sql.run_sql(data, hit["sql"], limit=10)
    assert got["rows"]
    assert all("центр" in (r["district"] or "") for r in got["rows"])


def test_find_reports_an_unopenable_database_as_broken(tmp_path):
    got = finder.search(tmp_path / "не_база.db", "что-то")
    assert got["ok"] is False
    assert got["reason_kind"] == "broken"
    assert got["reason"]                      # названа причина, а не пустой список


def test_find_refuses_a_term_that_is_too_short(data):
    with pytest.raises(ValueError) as e:
        finder.search(data, "а")
    assert "символ" in str(e.value)


def test_find_refuses_an_unknown_mode_by_name(data):
    with pytest.raises(ValueError) as e:
        finder.search(data, "центр", mode="похоже")
    assert "похоже" in str(e.value)


def test_find_offers_its_modes_to_the_screen(data):
    ids = [m["id"] for m in finder.MODE_OPTIONS]
    assert ids == ["contains", "exact", "startswith"]


# ── маршруты: экран зовёт их по имени ────────────────────────────────────────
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


def get(route, **params):
    r = _Route()
    r._api_get(route, {k: [str(v)] for k, v in params.items()})
    return r


def test_find_route_answers_with_hits_and_the_database_name(studio, data):
    r = get("find", q="центр")
    assert r.error is None, r.error
    assert r.payload["db"] == "redcat"
    assert any(h["table"] == "Apart" for h in r.payload["hits"])
    assert [m["id"] for m in r.payload["modes"]] == ["contains", "exact", "startswith"]


def test_find_route_narrows_by_table(studio, data):
    r = get("find", q="100", table="Codes")
    assert [h["table"] for h in r.payload["hits"]] == ["Codes"]
    assert r.payload["scanned"]["tables"] == 1


def test_find_route_without_a_term_is_refused(studio):
    r = get("find")
    assert r.status == 400
    assert "символ" in r.error


def test_find_route_rejects_a_garbage_limit(studio, data):
    r = get("find", q="центр", limit="abc")
    assert r.status == 400 and "limit" in r.error


def test_found_sql_can_be_saved_as_a_report_section(studio, data):
    """Связка блоков: находка → печатный отчёт без ручного набора SQL."""
    r = get("find", q="центр")
    sql = next(h for h in r.payload["hits"] if h["table"] == "Apart")["sql"]
    saved = _Route()
    saved._api_post("report_save", {"name": "где центр", "title": "находка",
                                    "blocks": [{"db": "redcat", "sql": sql,
                                                "title": "центр"}]})
    assert saved.error is None, saved.error
    page = get("report_page", report_id=saved.payload["saved"]["id"])
    assert "центр" in page.payload
