"""Сравнение двух выборок: чем одна часть таблицы отличается от другой.

Группировка отвечает на «сколько в каждом статусе», разрез — на «кто где».
Оба молчат на вопрос, который задают последним: «чем лоты со скидкой
отличаются от остальных по всем показателям сразу?». Руками это N запросов
`AVG(CASE WHEN …)` — то есть рукописный SQL, которого аналитика и стыдится.

Блок считает все числовые поля одним запросом и проверяет:

* разница считается от той же величины, что показана, а не «на глаз»: `delta`
     и `change_pct` идут из одних и тех же `a`/`b`;
* делить на ноль нельзя: если в выборке B значения нет, процент не выдумывается,
     а остаётся пустым — экран покажет «—», а не 0%;
* текст в числовой колонке не становится нулём: используется тот же
     `_dist_num`, что и у распределения, поэтому у двух блоков один и тот же
     ответ на «что тут вообще число»;
* пересечение выборок называется. «Все лоты против лотов со скидкой» — это
     сравнение множества с его же частью, и без счётчика пересечений такой
     ответ читается как «две независимые группы»;
* пустая выборка и сломанная база — разные ответы, и пустая названа стороной.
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
    """Шесть лотов: три со «скидкой», три без; в цене один текст-мусор.

    `discount` у скидочных равен 5, у остальных 0 — на этом видно разницу и
    процент. `price` в строке 6 записан текстом: средний по выборке B обязан
    считаться по двум числам, а не по «нулю за текст».
    """
    db = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE Lot (id TEXT, status TEXT, price REAL,"
                 " area REAL, discount REAL)")
    conn.executemany("INSERT INTO Lot VALUES (?,?,?,?,?)", [
        ("1", "скидка", 8_000_000, 40, 5),
        ("2", "скидка", 9_000_000, 50, 5),
        ("3", "скидка", 10_000_000, 60, 5),
        ("4", "обычный", 4_000_000, 45, 0),
        ("5", "обычный", 6_000_000, 55, 0),
        ("6", "обычный", "по запросу", 70, 0),
    ])
    conn.commit()
    conn.close()
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: db)
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_db_id",
                        lambda self, table: "redcat")
    for mod in (web_data, web_routes_lab):
        monkeypatch.setattr(mod, "DATA_DB", db)
        monkeypatch.setattr(mod, "EXTERNAL_DB", tmp_path / "нет.db")
        monkeypatch.setattr(mod, "STATS_DB", tmp_path / "нет2.db")
    monkeypatch.setattr(web_data, "STUDIO_DB", tmp_path / "studio.db")
    monkeypatch.setattr(web_data, "EXTERNAL_DB", tmp_path / "нет.db")
    return db


A = [{"field": "status", "op": "eq", "value": "скидка"}]
B = [{"field": "status", "op": "ne", "value": "скидка"}]


def cells(got):
    return {c["field"]: c for c in got["columns"]}


def test_compare_averages_both_samples_in_one_answer(data):
    got = kit.compare(data, "Lot", a=A, b=B, agg="avg")
    assert got["ok"] is True
    assert got["a_rows"] == 3 and got["b_rows"] == 3
    price = cells(got)["price"]
    assert price["a"] == pytest.approx(9_000_000)
    assert price["delta"] == pytest.approx(price["a"] - price["b"])
    assert price["change_pct"] == pytest.approx(
        (price["a"] - price["b"]) / price["b"] * 100)


def test_compare_ignores_text_junk_in_a_numeric_column(data):
    """«по запросу» — не ноль: в выборке B среднее по двум ценам."""
    got = kit.compare(data, "Lot", a=A, b=B, agg="avg")
    price = cells(got)["price"]
    assert price["b"] == pytest.approx(5_000_000)
    assert got["b_skipped"] == 1 and got["a_skipped"] == 0


def test_compare_counts_rows_used_by_each_side(data):
    got = kit.compare(data, "Lot", a=A, b=B, agg="avg")
    area = cells(got)["area"]
    assert area["a_count"] == 3 and area["b_count"] == 3
    assert area["a"] == pytest.approx(50) and area["b"] == pytest.approx(170 / 3)


def test_compare_does_not_invent_a_percentage_on_zero(data):
    """Разница с нулём: сама разница есть, процента нет."""
    got = kit.compare(data, "Lot", a=A, b=B, agg="avg")
    disc = cells(got)["discount"]
    assert disc["a"] == pytest.approx(5) and disc["b"] == 0
    assert disc["delta"] == pytest.approx(5)
    assert disc["change_pct"] is None


def test_compare_says_how_much_the_samples_overlap(data):
    """«всё» против «части» — не два независимых среза: это видно в ответе."""
    got = kit.compare(data, "Lot", a=[], b=A, agg="avg")
    assert got["a_rows"] == 6
    assert got["overlap"] == 3
    assert got["independent"] is False
    assert "перес" in got["reason"]


def test_compare_of_the_same_sample_diff_by_zero(data):
    got = kit.compare(data, "Lot", a=A, b=A, agg="avg")
    assert got["overlap"] == 3 and got["independent"] is False
    for c in got["columns"]:
        if c["a"] is not None and c["b"] is not None:
            assert c["delta"] == pytest.approx(0)


def test_compare_limited_to_the_chosen_fields(data):
    got = kit.compare(data, "Lot", a=A, b=B, agg="avg",
                      fields=["price", "area"])
    assert [c["field"] for c in got["columns"]] == ["price", "area"]


def test_compare_refuses_a_field_that_is_not_there(data):
    with pytest.raises(ValueError) as e:
        kit.compare(data, "Lot", a=A, b=B, fields=["kawerty"])
    assert "kawerty" in str(e.value)


def test_compare_sql_runs_and_reproduces_the_numbers(data):
    got = kit.compare(data, "Lot", a=A, b=B, agg="avg")
    assert "CASE" in got["sql"].upper()
    row = do_sql.run_sql(data, got["sql"], limit=5)["rows"][0]
    assert int(row["a_rows"]) == got["a_rows"]
    assert row["avg_price_a"] == pytest.approx(cells(got)["price"]["a"])


def test_compare_empty_sample_is_named_by_side(data):
    got = kit.compare(data, "Lot",
                      a=[{"field": "status", "op": "eq", "value": "луна"}],
                      b=B, agg="avg")
    assert got["ok"] is True and got["a_rows"] == 0
    assert got["reason_kind"] == "empty"
    assert "первой" in got["reason"]


def test_compare_of_a_broken_database_is_named(tmp_path):
    got = kit.compare(tmp_path / "нет_базы.db", "Lot", a=A, b=B)
    assert got["ok"] is False and got["reason_kind"] == "broken"
    assert got["reason"]


# ── маршрут ─────────────────────────────────────────────────────────────────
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


def post(route, payload):
    r = _Route()
    r._api_post(route, payload)
    return r


def test_compare_route_serves_the_card(studio, data):
    r = get("analytics_compare", table="Lot", agg="avg",
            a_field="status", a_op="eq", a_value="скидка",
            b_field="status", b_op="ne", b_value="скидка")
    assert r.error is None, r.error
    assert r.payload["db"] == "redcat"
    assert r.payload["a_rows"] == 3 and r.payload["b_rows"] == 3
    assert r.payload["sql"]


def test_compare_route_answers_400_for_a_broken_filter(studio, data):
    r = get("analytics_compare", table="Lot", agg="avg",
            a_field="status", a_op="eq", a_value="скидка",
            b_op="ne", b_value="скидка")
    assert r.status == 400 and r.error


def test_compare_result_becomes_a_saved_query_and_a_report_section(studio, data):
    got = get("analytics_compare", table="Lot", agg="avg",
              a_field="status", a_op="eq", a_value="скидка",
              b_field="status", b_op="ne", b_value="скидка")
    assert got.error is None, got.error
    sql = got.payload["sql"]
    saved = post("saved_query_save", {"name": "скидка против остальных",
                                      "db": got.payload["db"], "sql": sql,
                                      "note": "сравнение выборок"})
    assert saved.error is None, saved.error
    assert any(i["name"] == "скидка против остальных"
               for i in saved.payload["items"])
    report = post("report_save", {"name": "выборки", "title": "сравнение",
                                  "blocks": [{"db": "redcat", "sql": sql,
                                              "title": "лоты: скидка и все остальные"}]})
    assert report.error is None, report.error
    page = get("report_page", report_id=report.payload["saved"]["id"])
    assert "price_a" in str(page.payload)


def test_compare_prefers_meaningful_fields_over_identifiers(tmp_path):
    """Служебные поля не занимают место в пределённом списке.

    Порядок колонок в собранной базе сырой: первым почти всегда идёт `id`, а
    следом внешний ключ. Оставить предел за ними — значит показать человеку
    «среднее по id» вместо площадей и цен, то есть верный ответ на
    бессмысленный вопрос.
    """
    db = tmp_path / "ident.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (id INTEGER, estate_id INTEGER,"
                 " floor REAL, price REAL)")
    conn.executemany("INSERT INTO t VALUES (?,?,?,?)", [
        (1, 500, 3, 8_000_000),
        (2, 501, 7, 9_000_000),
        (3, 502, 12, 10_000_000),
    ])
    conn.commit()
    conn.close()
    got = kit.compare(db, "t",
                      a=[{"field": "id", "op": "eq", "value": "1"}],
                      b=[{"field": "id", "op": "gt", "value": "1"}], limit=2)
    assert [c["field"] for c in got["columns"]] == ["floor", "price"]
    assert got["fields_total"] == 4
    assert got["fields_shown"] == 2
