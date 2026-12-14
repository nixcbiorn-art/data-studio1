"""Распределение числа: не «средняя цена», а как она разложена.

`groups` и `pivot` считают агрегат. На вопрос «почему средняя цена 8,4 млн»
они не отвечают: за одним числом может стоять узкий ровный рынок и рынок,
где 90% лотов по 3 млн и один на 60 млн. Человек в этом месте либо пишет
рукописный `CASE WHEN price < …`, либо верит среднему.

Блок отдаёт гистограмму вместе с проверкой арифметики:

* каждый числовой ряд попадает ровно в один столбец, и сумма столбцов равна
  числу строк — иначе «распределение» рисуется по части данных;
* текст в числовой колонке не превращается в ноль. В собранных базах в
  `price` лежит «по запросу» и «—», и `AVG` честно приводит их к нулю. Здесь
  такие rows считаются отдельно и показаны как `text_junk`, а не спрятаны;
* границы столбцов — «удобные» числа (100, 250, 500, а не 137,4), потому что
  человек читает подпись, а не восстанавливает ширину;
* квартили и выбросы посчитаны по тем же строкам, что и столбцы, и отданы
  вместе с SQL — запрос проверяется повторным прогоном через SQL-читалку;
* пустое под фильтр значение и сломанная база — разные ответы (`reason_kind`).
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
    """Двенадцать числовых значений, мусор вперемешку и две пустые строки.

    `price` намеренно без типа: в собранных базах SQLite приходит и `12.5`,
    и «по запросу», и пустая строка — на этом видно, что блок не путает их
    между собой.
    """
    db = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE Nums (id TEXT, price, note TEXT)")
    conn.executemany("INSERT INTO Nums VALUES (?,?,?)", [
        ("1", 100, "ok"), ("2", 200, "ok"), ("3", 300, "ok"),
        ("4", 400, "ok"), ("5", 500, "ok"), ("6", 600, "ok"),
        ("7", 700, "ok"), ("8", 800, "ok"), ("9", 900, "ok"),
        ("10", 1000, "ok"),
        ("11", " 150 ", "текстом"),          # число, записанное строкой
        ("12", 1050.5, "дробное"),
        ("13", "по запросу", "мусор"),
        ("14", "—", "заглушка"),
        ("15", None, "пусто"),
        ("16", "   ", "пробелы"),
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


# ── арифметика столбцов ─────────────────────────────────────────────────────
def test_distribution_counts_every_numeric_row_exactly_once(data):
    got = kit.distribution(data, "Nums", "price")
    assert got["ok"] is True
    assert got["stats"]["n"] == 12
    assert sum(b["count"] for b in got["bins"]) == got["stats"]["n"]
    assert got["stats"]["min"] == 100 and got["stats"]["max"] == 1050.5


def test_distribution_separates_text_junk_from_zeros(data):
    """«по запросу» и «—» — не ноль: они видны отдельным счётчиком."""
    got = kit.distribution(data, "Nums", "price")
    st = got["stats"]
    assert st["text_junk"] == 2 and st["blanks"] == 2
    assert st["rows"] == st["n"] + st["text_junk"] + st["blanks"] == 16
    # «по запросу» не стал нулём: минимум остался 100, а не уехал вниз
    assert got["stats"]["min"] == 100
    assert got["binned"] == got["stats"]["n"]


def test_distribution_reads_a_number_written_as_text(data):
    got = kit.distribution(data, "Nums", "price")
    assert any(b["low"] <= 150 < b["high"] or b["high"] == 150
               for b in got["bins"])
    assert got["stats"]["n"] == 12                    # 150 посчитан числом


def test_distribution_uses_readable_bin_edges(data):
    """Границы — круглые числа: человек читает подпись, а не считает ширину."""
    got = kit.distribution(data, "Nums", "price", bins=5)
    width = got["bin_width"]
    assert width == int(width) and str(int(width))[0] in "1225"
    assert all(float(b["low"]) % width == 0 or b["low"] == got["stats"]["min"]
               for b in got["bins"])


def test_distribution_keeps_the_last_bin_closed(data):
    """Максимум обязан попасть в столбец, а не остаться «за пределом»."""
    got = kit.distribution(data, "Nums", "price", bins=4)
    assert got["bins"][-1]["high"] >= got["stats"]["max"]
    assert sum(b["count"] for b in got["bins"]) == 12


def test_distribution_of_one_single_value_makes_one_bin(data):
    got = kit.distribution(data, "Nums", "price",
                           filters=[{"field": "id", "op": "eq", "value": "5"}])
    assert got["stats"]["n"] == 1
    assert len(got["bins"]) == 1
    assert got["bins"][0]["count"] == 1
    assert got["stats"]["min"] == got["stats"]["max"] == 500


def test_distribution_reports_quartiles_and_outliers(data):
    got = kit.distribution(data, "Nums", "price")
    st = got["stats"]
    assert st["median"] == pytest.approx(550)     # (500 + 600) / 2
    assert st["p25"] <= st["median"] <= st["p75"]
    assert st["iqr"] == pytest.approx(st["p75"] - st["p25"])
    assert st["outliers"] == st["outliers_low"] + st["outliers_high"]


# ── запрос и честный ответ ──────────────────────────────────────────────────
def test_distribution_sql_runs_and_reproduces_the_bins(data):
    got = kit.distribution(data, "Nums", "price", bins=5)
    assert "GROUP BY" in got["sql"].upper()
    rows = do_sql.run_sql(data, got["sql"], limit=200)["rows"]
    by_index = {int(r["bin"]): r["count"] for r in rows}
    assert sum(by_index.values()) == got["stats"]["n"]
    for b in got["bins"]:
        assert by_index.get(b["index"], 0) == b["count"]


def test_distribution_empty_under_a_filter_is_empty_not_broken(data):
    got = kit.distribution(data, "Nums", "price",
                           filters=[{"field": "id", "op": "eq", "value": "999"}])
    assert got["ok"] is True and got["bins"] == []
    assert got["reason_kind"] == "empty" and got["reason"]


def test_distribution_needs_a_number_field(data):
    with pytest.raises(ValueError) as e:
        kit.distribution(data, "Nums", "note")
    assert "note" in str(e.value)


def test_distribution_of_a_broken_database_is_named(tmp_path):
    got = kit.distribution(tmp_path / "нет_базы.db", "Nums", "price")
    assert got["ok"] is False
    assert got["reason_kind"] == "broken" and got["reason"]


def test_distribution_missing_field_is_a_user_error_not_a_broken_table(data):
    """Поле «kawerty» — ошибка выбора, а не сломанные данные."""
    with pytest.raises(ValueError) as e:
        kit.distribution(data, "Nums", "kawerty")
    assert "kawerty" in str(e.value)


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


def test_distribution_route_serves_the_card(studio, data):
    r = get("analytics_distribution", table="Nums", dimension="price")
    assert r.error is None, r.error
    assert r.payload["db"] == "redcat"
    assert r.payload["stats"]["n"] == 12
    assert r.payload["bins"] and r.payload["sql"]


def test_distribution_route_answers_400_without_a_field(studio, data):
    r = get("analytics_distribution", table="Nums")
    assert r.status == 400 and r.error


def test_distribution_route_answers_400_for_a_field_that_is_not_there(
        studio, data):
    r = get("analytics_distribution", table="Nums", dimension="kawerty")
    assert r.status == 400 and "kawerty" in (r.error or "")


def test_distribution_result_becomes_a_saved_query_and_a_report_section(
        studio, data):
    got = get("analytics_distribution", table="Nums", dimension="price",
              limit=6)
    assert got.error is None, got.error
    sql = got.payload["sql"]
    saved = post("saved_query_save", {"name": "распределение цен", "db":
                                      got.payload["db"], "sql": sql,
                                      "note": "гистограмма"})
    assert saved.error is None, saved.error
    assert any(i["name"] == "распределение цен" for i in saved.payload["items"])
    report = post("report_save", {"name": "цены", "title": "распределение",
                                  "blocks": [{"db": "redcat", "sql": sql,
                                              "title": "столбцы цен"}]})
    assert report.error is None, report.error
    page = get("report_page", report_id=report.payload["saved"]["id"])
    assert "bin" in page.payload
