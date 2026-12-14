"""Порог для оповещения, посчитанный по данным, а не угаданный с потолка.

Правило оповещения в проекте уже есть: вид (строки / заполненность / агрегат),
таблица, поле, знак, число. Число человек каждый раз ставит на глаз — и ставит
не туда: «средняя цена упала на 10%» при разбросе между строками в 50% будет
срабатывать на обычный перекос выборки, а «заполненность ниже 90%» для поля,
которое и так заполнено на 33%, молчит навсегда.

Здесь блок считает текущую величину, отмеряет от неё порог выбранной
чувствительности и честно говорит, где этот порог тонет в разбросе. На выходе —
готовый проект правила, который принимает слой `alerts`, то есть находка
становится следящим правилом одним нажатием.

Что проверяется по-настоящему:

* для строк и агрегата порог — относительный (% от текущего), для
  заполненности — в пунктах: 10% от 33,3% — это 30,3%, а человек ждёт 23,3%;
* направление зависит от величины: за максимумом следят сверху, за средним —
  снизу, и «lt» для max — ошибка, а не мелочь;
* если разброс поля больше порога, ответ обязан это сказать, а не молча
  продать правило-шум;
* проект правила проходит валидацию слоя оповещений и реально запускается.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import alert_plan as ap
from redcat.data import studio_store as store
from redcat.quality import alerts
from redcat.web import web_alerts, web_data, web_handler, web_routes_lab


@pytest.fixture
def studio(tmp_path, monkeypatch):
    db = tmp_path / "studio.db"
    store.init(db)
    monkeypatch.setattr(web_routes_lab, "STUDIO_DB", db)
    return db


@pytest.fixture
def data(tmp_path, monkeypatch):
    """Apart — шумная цена и пустое поле note; Holds — спокойное fixed.

    Разброс цен в `Apart` (4…11 млн) заведомо больше выбранного порога в 10%,
    поэтому на нём видно предупреждение. `fixed` одинаков во всех строках —
    на нём видно, что предупреждение не выдаётся на пустом месте.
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
    conn.execute("CREATE TABLE Holds (owner TEXT, amount REAL, fixed REAL)")
    conn.executemany("INSERT INTO Holds VALUES (?,?,?)",
                     [("один", 100.0, 5.0), ("другой", 1.0, 5.0),
                      ("третий", 1.0, 5.0)])
    conn.commit()
    conn.close()
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: db)
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_db_id",
                        lambda self, table: "redcat")
    for mod in (web_data, web_routes_lab, web_alerts):
        monkeypatch.setattr(mod, "DATA_DB", db)
        monkeypatch.setattr(mod, "EXTERNAL_DB", tmp_path / "нет.db")
    for mod in (web_data, web_routes_lab):
        monkeypatch.setattr(mod, "STATS_DB", tmp_path / "нет2.db")
    monkeypatch.setattr(web_data, "STUDIO_DB", tmp_path / "studio.db")
    return db


def test_alert_engine_measures_against_the_configured_main_db(data, tmp_path,
                                                              monkeypatch):
    """Правило считается в той базе, которая настроена сейчас.

    Значение по умолчанию в сигнатуре функции вычисляется один раз при
    импорте модуля: путь, подменённый позже (конфигурацией, тестом, другой
    папкой сборки), такие функции уже не видят и меряют по старой базе.
    Проверка обязана идти за текущей настройкой, иначе пороги, посчитанные
    по этим же данным, сравнивались бы с другой таблицей.
    """
    monkeypatch.setattr(web_alerts, "DATA_DB", data)
    assert web_alerts.resolve_db({"kind": "rows", "source": "Apart"}) == data


# ── движок ──────────────────────────────────────────────────────────────────
def test_plan_for_rows_counts_real_rows_and_floors_the_threshold(data):
    got = ap.plan(data, "Apart", kind="rows", pct=10)
    assert got["measured"] == 6
    assert got["rule"]["kind"] == "rows"
    assert got["rule"]["op"] == "lt"
    assert got["rule"]["value"] == 5          # 6 минус 10% — это 5,4 → 5 строк
    assert got["rule"]["source"] == "Apart"
    assert "6" in got["basis"]


def test_plan_for_filled_thinks_in_points_not_in_percent_of_the_level(data):
    """Заполненность — уже проценты: «−10%» от 33,3% это 30,3%, а ждут 23,3%."""
    got = ap.plan(data, "Apart", kind="filled", field="note", pct=10)
    assert got["measured"] == pytest.approx(33.3)
    assert got["rule"]["unit"] == "%"
    assert got["rule"]["value"] == pytest.approx(23.3)
    assert "2" in got["basis"] and "6" in got["basis"]


def test_plan_for_an_average_watches_it_from_below(data):
    got = ap.plan(data, "Apart", kind="value", field="price", agg="avg", pct=10)
    assert got["measured"] == pytest.approx(42_500_000 / 6)
    assert got["rule"]["op"] == "lt"
    assert got["rule"]["value"] == pytest.approx(42_500_000 / 6 * 0.9)


def test_plan_for_a_maximum_watches_it_from_above(data):
    """`max` не падает вниз: следят за тем, чтобы он не вырос сверх меры."""
    got = ap.plan(data, "Apart", kind="value", field="price", agg="max", pct=10)
    assert got["measured"] == 11_000_000
    assert got["rule"]["op"] == "gt"
    assert got["rule"]["value"] == pytest.approx(12_100_000)


def test_plan_says_when_the_threshold_is_smaller_than_the_spread(data):
    got = ap.plan(data, "Apart", kind="value", field="price", agg="avg", pct=10)
    assert got["caution"]
    assert "разброс" in got["caution"].lower()


def test_plan_stays_quiet_when_the_field_is_steady(data):
    got = ap.plan(data, "Holds", kind="value", field="fixed", agg="avg", pct=10)
    assert got["caution"] == ""
    assert got["measured"] == 5.0


def test_plan_draft_is_a_rule_the_alerts_layer_accepts(studio, data):
    got = ap.plan(data, "Apart", kind="value", field="price", agg="avg", pct=10)
    assert alerts.validate_rule(got["rule"]) is None
    saved = alerts.save_rule(studio, got["rule"])
    assert saved["id"]
    names = [r["name"] for r in alerts.list_rules(studio)]
    assert got["rule"]["name"] in names


def test_plan_refuses_a_sensitivity_that_cannot_mean_anything(data):
    for bad in (0, -5, 95):
        with pytest.raises(ValueError) as e:
            ap.plan(data, "Apart", kind="rows", pct=bad)
        assert "чувствительн" in str(e.value).lower()


def test_plan_refuses_a_text_field_for_a_number_rule(data):
    with pytest.raises(ValueError) as e:
        ap.plan(data, "Apart", kind="value", field="district", agg="avg")
    assert "district" in str(e.value)


def test_plan_refuses_a_field_that_is_not_there(data):
    with pytest.raises(ValueError) as e:
        ap.plan(data, "Apart", kind="filled", field="нет_такого")
    assert "нет_такого" in str(e.value)


def test_plan_names_an_unknown_kind(data):
    with pytest.raises(ValueError) as e:
        ap.plan(data, "Apart", kind="случайно")
    assert "случайно" in str(e.value)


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


def test_alert_plan_route_serves_a_rule_draft(studio, data):
    r = get("alert_plan", table="Apart", kind="value", field="price",
            agg="avg", pct="10")
    assert r.error is None, r.error
    assert r.payload["db"] == "redcat"
    assert r.payload["rule"]["source"] == "Apart"
    assert r.payload["kinds"]


def test_alert_plan_route_defaults_to_counting_rows(studio, data):
    r = get("alert_plan", table="Apart")
    assert r.error is None, r.error
    assert r.payload["rule"]["kind"] == "rows"


def test_alert_plan_route_without_a_table_is_named(studio):
    r = get("alert_plan")
    assert r.status == 400 and "таблиц" in r.error


def test_plan_then_save_then_run_is_a_working_rule(studio, data):
    """Связка блоков: порог из данных → правило → проверка, и она живая."""
    plan = get("alert_plan", table="Apart", kind="rows", pct="10")
    rule = dict(plan.payload["rule"], name="строки Apart")
    saved = post("alert_save", rule)
    assert saved.error is None, saved.error
    run = post("alert_run", {"id": saved.payload["saved"]["id"],
                             "notify": False})
    assert run.error is None, run.error
    states = [r["last_state"] for r in run.payload["status"]["rules"]]
    assert "ok" in states          # 6 строк против порога 5 — спокойно
