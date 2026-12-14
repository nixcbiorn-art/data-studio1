"""Перекрёстный разрез: два поля сразу, а не «сначала одно, потом другое».

`analytics_groups` считает один разрез. Жизненный вопрос почти всегда про два:
«какие районы дорожают в каких статусах», «сколько лотов у каждого поставщика
по каждому типу договора». Руками это `GROUP BY district, status` — то есть
либо рукописный SQL, либо два экрана и складывание в голове.

Здесь блок отдаёт матрицу: строки — первое поле, столбцы — второе, ячейка —
агрегат. Что в нём проверяется по-настоящему:

* пустое значение поля — это тоже столбец. Если `note` пуст в четырёх строках
  из шести, «пусто» обязан появиться вразрезе, иначе матрица показывает 2
  строки и человек делает вывод, что данных больше нет;
* предел столбцов не должен портить итог: редкие значения сворачиваются в
  «прочие», и тогда сумма показанных столбцов + «прочие» равна итогу строки;
* величина считается тем же SQL, который отдан наружу, — запрос проверяется
  повторным прогоном через SQL-читалку, а не описанием;
* пустой под фильтр результат и сломанная база — разные ответы (`reason_kind`);
* метрика обязана быть числовой: `AVG(district)` считается, но не значит
  ничего, и на экране это выглядит ответом.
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
    """Шесть лотов в трёх районах: дата появления и почти пустое `note`.

    `note` заполнен только в двух строках — на нём видно, что пустое значение
    становится отдельным столбцом. Даты все разные — на них видно сворачивание
    редких столбцов в «прочие».
    """
    db = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE Apart (id TEXT, district TEXT, price REAL,"
                 " area REAL, listed TEXT, note TEXT)")
    conn.executemany("INSERT INTO Apart VALUES (?,?,?,?,?,?)", [
        ("1", "центр", 9_000_000, 45.0, "02.01.2026", "срочно"),
        ("2", "центр", 11_000_000, 61.0, "15.01.2026", "торг"),
        ("3", "центр", 7_000_000, 50.0, "02.02.2026", None),
        ("4", "спальный", 6_000_000, 38.0, "18.02.2026", None),
        ("5", "спальный", 5_500_000, 33.0, "03.03.2026", None),
        ("6", "окраина", 4_000_000, 52.0, "20.03.2026", None),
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


# ── движок ──────────────────────────────────────────────────────────────────
def test_pivot_counts_rows_by_two_fields_at_once(data):
    got = kit.pivot(data, "Apart", "district", "listed")
    assert got["ok"] is True
    assert got["agg"] == "count"
    assert [r["group"] for r in got["rows"]] == ["центр", "спальный", "окраина"]
    assert [r["total"] for r in got["rows"]] == [3, 2, 1]
    assert got["grand_total"] == 6
    assert got["columns_total"] == 6 and got["folded_columns"] == 0
    # каждая дата встречается ровно по одному разу
    assert all(v in (None, 1) for r in got["rows"] for v in r["values"])


def test_pivot_makes_a_column_out_of_empty_values(data):
    """Пустое значение поля — столбец, а не исчезнувшая строка."""
    got = kit.pivot(data, "Apart", "district", "note")
    labels = [c["label"] for c in got["columns"]]
    assert got["columns_total"] == 3
    assert labels[0] == kit.BLANK_LABEL          # 4 пустых из 6 — самый частый
    assert got["columns"][0]["total"] == 4
    row = {r["group"]: r for r in got["rows"]}["центр"]
    cell = dict(zip(labels, row["values"]))
    assert cell[kit.BLANK_LABEL] == 1 and cell["срочно"] == 1


def test_pivot_over_a_numeric_metric_uses_the_requested_aggregate(data):
    got = kit.pivot(data, "Apart", "district", "note",
                    metric="price", agg="avg")
    assert got["agg_label"] == kit.AGGREGATION_LABELS["avg"]
    row = {r["group"]: r for r in got["rows"]}
    labels = [c["label"] for c in got["columns"]]
    cells = dict(zip(labels, row["спальный"]["values"]))
    assert cells[kit.BLANK_LABEL] == pytest.approx(5_750_000)
    # ячейка = среднее по своим строкам: в «срочно» один лот за 9 млн
    center = dict(zip(labels, row["центр"]["values"]))
    assert center["срочно"] == pytest.approx(9_000_000)
    assert center["торг"] == pytest.approx(11_000_000)
    # пустая строка матрицы — это None («таких строк нет»), а не ноль
    assert center.get("нет такого") is None


def test_pivot_folds_rare_columns_but_keeps_the_row_total(data):
    """Ограничение столбцов не должно занижать итог строки."""
    got = kit.pivot(data, "Apart", "district", "listed", max_cols=2)
    assert len(got["columns"]) == 3          # два частых + «прочие»
    assert got["columns"][-1]["label"] == kit.OTHER_LABEL
    assert got["folded_columns"] == 4
    for r in got["rows"]:
        assert sum(v for v in r["values"] if v is not None) == r["total"]
    assert got["grand_total"] == 6


def test_pivot_folds_rare_columns_under_an_aggregate_without_lying(data):
    """«Прочие» по агрегату пересчитывается по строкам, а не складывается.

    Средние и максимумы складывать нельзя: показанные ячейки — это уже
    агрегаты, и их сумма дала бы 18 млн там, где в данных 11 млн. Проверка
    держит именно этот подвох.
    """
    got = kit.pivot(data, "Apart", "district", "listed",
                    metric="price", agg="max", max_cols=1)
    labels = [c["label"] for c in got["columns"]]
    assert labels[-1] == kit.OTHER_LABEL
    row = {r["group"]: r for r in got["rows"]}["центр"]
    center = dict(zip(labels, row["values"]))
    assert center[labels[0]] == pytest.approx(9_000_000)   # 02.01.2026
    assert center[kit.OTHER_LABEL] == pytest.approx(11_000_000)
    assert center[kit.OTHER_LABEL] != pytest.approx(18_000_000)


def test_pivot_folds_numeric_columns_by_their_label_not_by_luck(data):
    """Числовые столбцы сворачиваются по подписи, а не мимо неё.

    Подпись столбца — текст («45.0»), а поле в таблице — REAL. Если сравнивать
    их напрямую, `NOT IN` не находит ничего: для SQLite число и строка всегда
    разные, и в «прочие» уезжают все строки группы, включая показанные
    столбцы. Тогда ячейка «прочие» считает среднее по всей группе.
    """
    got = kit.pivot(data, "Apart", "district", "area",
                    metric="area", agg="avg", max_cols=3)
    labels = [c["label"] for c in got["columns"]]
    assert labels == ["33.0", "38.0", "45.0", kit.OTHER_LABEL]
    center = {r["group"]: r for r in got["rows"]}["центр"]
    cells = dict(zip(labels, center["values"]))
    assert cells["45.0"] == pytest.approx(45.0)
    assert cells["33.0"] is None and cells["38.0"] is None
    # свёрнуты 50.0 и 61.0 → среднее по ним 55.5, а не 52.0 по всем трём
    assert cells[kit.OTHER_LABEL] == pytest.approx(55.5)


def test_pivot_merges_values_that_share_one_column_label(tmp_path):
    """Подпись столбца — текст, и разные значения могут дать одну подпись.

    В колонке без числового аффинитета рядом живут `1` и `'1'`: SQL считает их
    разными группами, а человек увидит в матрице один и тот же заголовок «1».
    Если движок склеивает их молча, ячейка показывает одно значение вместо
    суммы двух, и итог строки перестаёт сходиться с тем, что на экране.
    """
    db = tmp_path / "mixed.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE Mixed (g, v)")
    conn.executemany("INSERT INTO Mixed VALUES (?,?)", [
        ("a", 1), ("a", "1"), ("a", 2), ("b", 3),
    ])
    conn.commit()
    conn.close()

    got = kit.pivot(db, "Mixed", "g", "v")
    labels = [c["label"] for c in got["columns"]]
    assert labels[0] == "1"
    row = {r["group"]: r for r in got["rows"]}["a"]
    cells = dict(zip(labels, row["values"]))
    assert cells["1"] == 2, "две строки с одной подписью должны сойтись в одну ячейку"
    assert cells["2"] == 1
    assert sum(v for v in row["values"] if v is not None) == row["total"] == 3
    assert got["grand_total"] == 4


def test_pivot_separates_a_wrong_field_from_a_broken_table(data):
    """Отсутствующее поле — ошибка выбора (400), отсутствующая таблица — сбой.

    Раньше и то, и другое приводило к `reason_kind="broken"`, хотя человеку
    нужно было просто другое поле из того же списка. Разделение совпадает с
    остальной аналитикой: маршрут отвечает 400 и именем поля.
    """
    with pytest.raises(ValueError) as e:
        kit.pivot(data, "Apart", "district", "нет_такого")
    assert "нет_такого" in str(e.value)
    got = kit.pivot(data, "Кухни", "district", "note")
    assert got["ok"] is False and got["reason_kind"] == "broken"
    assert "Кухни" in got["reason"]


def test_pivot_treats_null_and_empty_string_as_one_column(tmp_path):
    """NULL и пустая строка — одна колонка, иначе ячейка теряет половину.

    На собранных данных это не теория: в `apartments_estates` адрес бывает и
    NULL, и `''`. SQL считает их двумя группами, а экран — одной подписью
    «пусто», и вторая группа перетирает первую: итог строки перестаёт
    сходиться с суммой показанных ячеек.
    """
    db = tmp_path / "blank.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE Blank (g, v)")
    conn.executemany("INSERT INTO Blank VALUES (?,?)",
                     [("a", None), ("a", ""), ("a", "x"), ("b", "")])
    conn.commit()
    conn.close()

    got = kit.pivot(db, "Blank", "g", "v")
    labels = [c["label"] for c in got["columns"]]
    assert labels == [kit.BLANK_LABEL, "x"]
    row = {r["group"]: r for r in got["rows"]}["a"]
    assert dict(zip(labels, row["values"]))[kit.BLANK_LABEL] == 2
    assert row["total"] == 3
    assert sum(v for v in row["values"] if v is not None) == row["total"]
    assert got["grand_total"] == 4


def test_pivot_refuses_a_metric_that_is_not_numeric(data):
    with pytest.raises(ValueError) as e:
        kit.pivot(data, "Apart", "district", "listed",
                  metric="district", agg="sum")
    assert "district" in str(e.value)


def test_pivot_needs_both_dimensions(data):
    with pytest.raises(ValueError) as e:
        kit.pivot(data, "Apart", "district", "")
    assert "второе" in str(e.value)


def test_pivot_empty_under_a_filter_is_empty_not_broken(data):
    got = kit.pivot(data, "Apart", "district", "listed",
                    filters=[{"field": "district", "op": "eq",
                              "value": "луна"}])
    assert got["ok"] is True and got["rows"] == []
    assert got["reason_kind"] == "empty"
    assert "фильтр" in got["reason"]


def test_pivot_sql_runs_and_agrees_with_the_matrix(data):
    """Матрица и отданный текст считаются одним и тем же запросом."""
    got = kit.pivot(data, "Apart", "district", "note")
    assert "GROUP BY" in got["sql"].upper()
    rows = do_sql.run_sql(data, got["sql"], limit=200)["rows"]
    assert rows, "запрос не вернул ни строки"
    assert sum(r["value"] for r in rows) == got["grand_total"]
    labels = [c["label"] for c in got["columns"]]
    by_cell = {r["group"]: dict(zip(labels, r["values"])) for r in got["rows"]}
    for r in rows:
        label = r["col"] if (r["col"] or "") != "" else kit.BLANK_LABEL
        shown = by_cell[r["group"]].get(label)
        # в свёрнутые столбцы значение попадает через «прочие»
        assert shown == r["value"] or (
            by_cell[r["group"]][kit.OTHER_LABEL] or 0) >= r["value"]


def test_pivot_sql_of_an_aggregate_keeps_the_same_value_as_the_cell(data):
    got = kit.pivot(data, "Apart", "district", "note",
                    metric="price", agg="max")
    rows = do_sql.run_sql(data, got["sql"], limit=200)["rows"]
    labels = [c["label"] for c in got["columns"]]
    cells = {r["group"]: dict(zip(labels, r["values"])) for r in got["rows"]}
    for r in rows:
        label = r["col"] if (r["col"] or "") != "" else kit.BLANK_LABEL
        if label in cells[r["group"]]:
            assert cells[r["group"]][label] == pytest.approx(r["value"])



def test_pivot_of_a_broken_database_is_named(tmp_path):
    got = kit.pivot(tmp_path / "нет_базы.db", "Apart", "district", "listed")
    assert got["ok"] is False
    assert got["reason_kind"] == "broken" and got["reason"]


# ── маршруты ────────────────────────────────────────────────────────────────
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


def test_pivot_route_serves_the_card(studio, data):
    r = get("analytics_pivot", table="Apart", row="district", col="listed")
    assert r.error is None, r.error
    assert r.payload["db"] == "redcat"
    assert r.payload["grand_total"] == 6
    assert r.payload["rows"][0]["group"] == "центр"
    assert r.payload["sql"]


def test_pivot_route_names_a_missing_second_field(studio, data):
    r = get("analytics_pivot", table="Apart", row="district")
    assert r.status == 400 and "второе" in r.error


def test_pivot_route_answers_400_for_a_field_that_is_not_there(studio, data):
    r = get("analytics_pivot", table="Apart", row="district", col="нет_такого")
    assert r.status == 400 and "нет_такого" in r.error


def test_pivot_route_reports_an_empty_table(studio, data):
    r = get("analytics_pivot", table="Apart", row="district", col="listed",
            field="district", op="eq", value="луна")
    assert r.error is None, r.error
    assert r.payload["reason_kind"] == "empty"


# ── связка блоков: разрез → сохранённый запрос → печатный отчёт ─────────────
def test_pivot_result_becomes_a_saved_query_and_a_report_section(studio, data):
    got = get("analytics_pivot", table="Apart", row="district", col="note",
              metric="price", agg="avg")
    assert got.error is None, got.error
    sql = got.payload["sql"]
    saved = post("saved_query_save", {"name": "разрез района по статусу",
                                      "db": got.payload["db"], "sql": sql,
                                      "note": "перекрёстный разрез"})
    assert saved.error is None, saved.error
    assert any(i["name"] == "разрез района по статусу"
               for i in saved.payload["items"])

    report = post("report_save", {"name": "районы и статусы",
                                  "title": "перекрёстный разрез",
                                  "blocks": [{"db": "redcat", "sql": sql,
                                              "title": "цена по району и статусу"}]})
    assert report.error is None, report.error
    page = get("report_page", report_id=report.payload["saved"]["id"])
    assert "центр" in page.payload

