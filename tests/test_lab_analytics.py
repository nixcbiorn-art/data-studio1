"""Аналитика по собранным данным: группы, связь, ряд по времени, Парето.

Движок `do_analytics.py` в проекте уже был — сводки, корреляция Пирсона,
временной ряд и ABC-анализ. Но в веб-слое его не вызывали ниоткуда, то есть
человек эти четыре вещи мог получить только рукописным SQL. Задача блока —
отдать их экраном: выбрать таблицу, поле-разрез и поле-метрику и увидеть
результат, а не придумывать `GROUP BY`.

Что здесь проверяется по-настоящему:

* классификация колонок — экран обязан предлагать числовые поля для метрики
  и дату для ряда, иначе первый же выбор даёт ошибку SQLite;
* сгруппированный ответ идёт вместе с текстом запроса, и этот текст реально
  выполняется через SQL-читалку — так аналитика становится сохранённым
  запросом и секцией печатного отчёта без ручного набора;
* метрика обязана быть числовым полем: `AVG(district)` SQLite не запрещает,
  но на экране это выглядит как ответ, а не как ошибка;
* пустой результат и сломанный различаются: «групп нет» и «базу не открыть»
  — это разные ответы, а не один пустой список.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import analytics_kit as kit
from redcat.data import do_sql, studio_store as store
from redcat.web import web_data, web_handler, web_routes_lab


@pytest.fixture
def studio(tmp_path, monkeypatch):
    db = tmp_path / "studio.db"
    store.init(db)
    monkeypatch.setattr(web_routes_lab, "STUDIO_DB", db)
    return db


@pytest.fixture
def data(tmp_path, monkeypatch):
    """Таблица Apart: три района, цена, площадь, дата появления лота.

    Дата намеренно в русском формате «ДД.ММ.ГГГГ»: временной ряд обязан
    крошить её по тем же правилам, что и остальная программа, а не по первым
    символам строки. Число строк в районах разное (3/2/1), чтобы порядок
    групп в ответе был определён, а не выпал как попало.
    """
    db = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE Apart (id TEXT, district TEXT, price REAL,"
                 " area REAL, listed TEXT, note TEXT, floor REAL)")
    rows = [
        ("1", "центр", 9_000_000, 45.0, "02.01.2026", "срочно", 3.0),
        ("2", "центр", 11_000_000, 61.0, "15.01.2026", "торг", 7.0),
        ("3", "центр", 7_000_000, 50.0, "02.02.2026", None, None),
        ("4", "спальный", 6_000_000, 38.0, "18.02.2026", None, None),
        ("5", "спальный", 5_500_000, 33.0, "03.03.2026", None, None),
        ("6", "окраина", 4_000_000, 52.0, "20.03.2026", None, None),
    ]
    conn.executemany("INSERT INTO Apart VALUES (?,?,?,?,?,?,?)", rows)
    # вторая таблица — под Парето: одна группа перекрывает 80% сразу, и
    # «0 групп дают 80% объёма» было бы неправдой
    conn.execute("CREATE TABLE Holds (owner TEXT, amount REAL)")
    conn.executemany("INSERT INTO Holds VALUES (?,?)",
                     [("один", 100.0), ("другой", 1.0), ("третий", 1.0)])
    conn.commit()
    conn.close()
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: db)
    monkeypatch.setattr(web_data, "DATA_DB", db)
    monkeypatch.setattr(web_data, "STUDIO_DB", tmp_path / "studio.db")
    monkeypatch.setattr(web_data, "EXTERNAL_DB", tmp_path / "нет.db")
    monkeypatch.setattr(web_data, "STATS_DB", tmp_path / "нет2.db")
    # обзор считает таблицы по путям самого миксина — их тоже надо увести в
    # песочницу, иначе тест начнёт видеть настоящий redcat_data.db
    monkeypatch.setattr(web_routes_lab, "DATA_DB", db)
    monkeypatch.setattr(web_routes_lab, "EXTERNAL_DB", tmp_path / "нет.db")
    monkeypatch.setattr(web_routes_lab, "STATS_DB", tmp_path / "нет2.db")
    return db


# ── классификация колонок ───────────────────────────────────────────────────
def test_schema_splits_numeric_text_and_date_fields(data):
    got = kit.schema(data, "Apart")
    assert got["ok"] is True
    assert got["rows"] == 6
    assert got["numeric"] == ["price", "area", "floor"]
    assert "district" in got["text"] and "note" in got["text"]
    # «02.01.2026» — это дата, и экран должен предложить её для ряда
    assert got["dates"] == ["listed"]
    by_name = {c["field"]: c for c in got["columns"]}
    assert by_name["price"]["numeric"] is True
    assert by_name["district"]["is_date"] is False


def test_schema_of_a_missing_database_is_broken_not_empty(tmp_path):
    got = kit.schema(tmp_path / "нет_базы.db", "Apart")
    assert got["ok"] is False
    assert got["reason_kind"] == "broken"
    assert got["columns"] == []


def test_schema_names_a_table_that_is_not_there(data):
    got = kit.schema(data, "Zver")
    assert got["ok"] is False
    assert got["reason_kind"] == "broken"
    assert "Zver" in got["reason"]


# ── текст запроса как часть ответа ──────────────────────────────────────────
def test_group_sql_is_a_query_the_reader_can_run(data):
    sql = kit.group_sql("Apart", "district", "price", agg="avg")
    got = do_sql.run_sql(data, sql, limit=50)
    assert [c["name"] if isinstance(c, dict) else c
            for c in got["columns"]][:2] == ["group", "rows_count"]
    assert got["rows"][0]["group"] == "центр"
    assert got["rows"][0]["rows_count"] == 3
    assert round(got["rows"][0]["avg"]) == 9_000_000
    assert "GROUP BY" in sql and "ORDER BY" in sql


def test_groups_answer_matches_the_sql_it_shows(data):
    got = kit.groups(data, "Apart", "district", "price", agg="avg")
    assert got["ok"] is True
    assert got["groups"][0]["group"] == "центр"
    assert got["groups"][0]["rows_count"] == 3
    again = do_sql.run_sql(data, got["sql"], limit=50)
    assert [r["group"] for r in again["rows"]] == \
           [g["group"] for g in got["groups"]]


def test_groups_with_a_filter_that_selects_nothing_say_so(data):
    filters = [{"field": "district", "op": "eq", "value": "атоллон"}]
    got = kit.groups(data, "Apart", "district", "price", agg="avg",
                     filters=filters)
    assert got["ok"] is True
    assert got["groups"] == []
    assert got["reason_kind"] == "empty"
    # фильтр живёт и в тексте: человек видит, почему строк нет
    assert "WHERE" in got["sql"]


def test_a_text_metric_is_refused_by_name(data):
    with pytest.raises(ValueError) as e:
        kit.groups(data, "Apart", "district", "district", agg="avg")
    assert "district" in str(e.value)
    assert "числ" in str(e.value).lower()


# ── маршруты: экран зовёт их по имени ───────────────────────────────────────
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


def test_analytics_routes_are_served(studio, data):
    for route, params in (
        ("analytics_schema", {"table": "Apart"}),
        ("analytics_groups", {"table": "Apart", "dimension": "district",
                              "metric": "price", "agg": "avg"}),
        ("analytics_scatter", {"table": "Apart", "x": "area", "y": "price"}),
        ("analytics_series", {"table": "Apart", "date": "listed",
                              "granularity": "month"}),
        ("analytics_pareto", {"table": "Apart", "dimension": "district"}),
    ):
        r = get(route, **params)
        assert r.error is None, f"{route}: {r.error}"
        assert r.payload.get("ok") is not False, f"{route}: {r.payload}"


def test_analytics_schema_names_the_table_it_picked(studio, data):
    r = get("analytics_schema", table="Apart")
    assert r.payload["numeric"] == ["price", "area", "floor"]
    assert r.payload["dates"] == ["listed"]
    assert r.payload["db"] == "redcat"
    assert any(a["id"] == "median" for a in r.payload["aggregations"])
    assert any(g["id"] == "month" for g in r.payload["granularities"])


def test_analytics_without_a_table_is_named_not_empty(studio):
    r = get("analytics_groups", dimension="district")
    assert r.status == 400
    assert "таблиц" in r.error.lower()


def test_analytics_names_an_unknown_column(studio, data):
    r = get("analytics_groups", table="Apart", dimension="noSuchField",
            metric="price")
    assert r.status == 400
    assert "noSuchField" in r.error


def test_analytics_scatter_reports_when_the_link_is_unmeasurable(studio, data):
    # floor заполнен в двух строках из шести: Пирсона по трём точкам нет
    r = get("analytics_scatter", table="Apart", x="area", y="floor")
    assert r.error is None, r.error
    assert r.payload["ok"] is False
    assert r.payload["reason_kind"] == "empty"
    assert "мало" in r.payload["reason"].lower()


def test_analytics_scatter_refuses_a_text_field_by_name(studio, data):
    r = get("analytics_scatter", table="Apart", x="area", y="note")
    assert r.status == 400
    assert "note" in r.error and "числ" in r.error


def test_analytics_series_crushes_russian_dates_by_month(studio, data):
    r = get("analytics_series", table="Apart", date="listed",
            granularity="month")
    periods = [d["period"] for d in r.payload["series"]["data"]]
    assert periods == ["2026-01", "2026-02", "2026-03"]


def test_analytics_pareto_says_who_gives_the_volume(studio, data):
    r = get("analytics_pareto", table="Apart", dimension="district",
            metric="price", agg="sum")
    assert r.payload["pareto"]["a_count"] == 1
    assert "63.5% объёма" in r.payload["pareto"]["summary"]


def test_pareto_reports_the_share_class_a_actually_covers(data):
    """Класс A — это «группы, уложившиеся в 80%», а не «группы, давшие 80%».

    Центр даёт 63,5% объёма, и прежняя фраза «1 из 3 групп дают 80% объёма»
    приписывала группе то, чего она не даёт: человек, прочитав её, решит, что
    за районом уже можно не следить. Число в подписи обязано быть pokryтым
    классом A, а не порогом.
    """
    p = kit.ranking(data, "Apart", "district", metric="price", agg="sum")["pareto"]
    assert p["a_count"] == 1
    assert p["a_share"] == 63.5
    assert "63.5% объёма" in p["summary"] and "80%" not in p["summary"]


def test_pareto_without_class_a_names_the_group_that_holds_everything(data):
    p = kit.ranking(data, "Holds", "owner", metric="amount", agg="sum")["pareto"]
    assert p["a_count"] == 0
    assert "один" in p["summary"] and "98%" in p["summary"]
    assert "0 из 3 групп дают 80%" not in p["summary"]


def test_analytics_garbage_limit_is_refused(studio, data):
    r = get("analytics_groups", table="Apart", dimension="district",
            metric="price", agg="avg", limit="полтораста")
    assert r.status == 400
    assert "limit" in r.error


def test_lab_summary_says_what_analytics_can_see(studio, data):
    r = get("lab_summary")
    assert r.payload["analytics"]["tables"] >= 1
    assert r.payload["analytics"]["databases"] == ["redcat"]


def test_analytics_query_text_can_be_saved_as_a_report_section(studio, data):
    """Связка блоков: аналитика → печатный отчёт без ручного набора SQL."""
    r = get("analytics_groups", table="Apart", dimension="district",
            metric="price", agg="avg")
    sql = r.payload["sql"]
    saved = _Route()
    saved._api_post("report_save", {"name": "по районам", "title": "цены",
                                    "blocks": [{"db": "redcat", "sql": sql,
                                                "title": "средняя по районам"}]})
    assert saved.error is None, saved.error
    page = get("report_page", report_id=saved.payload["saved"]["id"])
    assert "центр" in page.payload
