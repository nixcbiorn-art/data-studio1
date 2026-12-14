"""Порядок величин в числовых полях: где число записано в других единицах.

Чем это не «🔑 Уникальность» и не «🅵 Формы»
-------------------------------------------
Уникальность отвечает, повторяются ли написания. Формы отвечают, как значение
записано. Здесь вопрос третий: «одного ли порядка эти числа». Цена в тысячах
рядом с ценой в миллионах, площадь в сантиметрах рядом с метрами, срок в днях
рядом со сроками в месяцах — написания у всех одинаковые (обычное число), и ни
один из прежних блоков такую подмену не замечает.

Что блок обещает и держит
-------------------------
* reference — медиана, а не среднее: среднее само тянет к выбросу, и на поле из
  «90 миллионов и один ноль» оно показало бы ноль вместо порядка;
* числовое выражение берётся у `do_core._col_sql` — то есть то же, что у
  SQL-читалки и статистики: «12 500 000» строкой и «12,5» с запятой считаются
  числами, «По запросу» и «-» не считаются;
* поле судится только если настоящие значения и правда числа, и их достаточно:
  смешанная колонка («цена» рядом с «договорной») получает вердикт «не число»,
  а не медиану по уцелевшей части;
* ноль в медиане не делится: порядок величин по такому полю не считается, и это
  названо отдельно;
* «две популяции» отличается от «крайний редкий случай»: решает доля строк на
  порядок ниже или выше медианы;
* посчитана вся таблица; время — измеренное, а не обещанное.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import number_scale as ns


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "scale.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE offers (id INTEGER, price REAL, area TEXT,"
                     " mixed TEXT, zero INTEGER, note TEXT)")
        for i in range(90):
            conn.execute("INSERT INTO offers VALUES (?,?,?,?,?,?)",
                         (i, 10_000_000 + i, "40,5", str(5_000_000 + i),
                          0, "обычное"))
        for i in range(10):
            conn.execute("INSERT INTO offers VALUES (?,?,?,?,?,?)",
                         (100 + i, 10_000 + i, "41,0", str(6_000_000 + i),
                          0, "обычное"))
        conn.execute("INSERT INTO offers VALUES (999, 12, '40,5',"
                     " 'договорная', 0, '')")
        # площадь в восьми строках записана сантиметрами: то же написание,
        # другой порядок величины
        conn.execute("UPDATE offers SET area = '405000' WHERE id < 8")
    return str(path)


def _by(got):
    return {f["field"]: f for f in got["fields"]}


def test_whole_table_is_counted(db):
    got = ns.scan(db, "offers")
    assert got["ok"] is True
    assert got["rows"] == 101
    assert got["fields_n"] == 6
    assert set(_by(got)) == {"id", "price", "area", "mixed", "zero", "note"}


def test_two_populations_of_price_are_flagged(db):
    """Десять цен в тысячах среди девяти десятков миллионов — это не «мелкие
    квартиры», а другой порядок: ниже медианы в десять раз."""
    got = ns.scan(db, "offers", ["price"])
    p = _by(got)["price"]
    assert p["numeric"] is True
    assert p["median"] > 1_000_000
    assert p["below"] == 11
    assert p["above"] == 0
    assert p["verdict"] == "split"
    assert got["splits"] == 1


def test_text_numbers_are_measured_not_skipped(db):
    """`area` объявлен TEXT и хранит «40,5»: по форме это число, и восемь строк
    в нём записаны сантиметрами — блок обязан это увидеть."""
    got = ns.scan(db, "offers", ["area"])
    a = _by(got)["area"]
    assert a["numeric"] is True
    assert a["above"] == 8
    assert a["verdict"] == "split"


def test_a_mixed_writing_field_is_not_called_numeric(db):
    """«договорная» в колонке цены: считать порядок по смешанной колонке
    нельзя, и блок говорит «не число», а не выдаёт медиану по уцелевшей части."""
    got = ns.scan(db, "offers", ["mixed"])
    m = _by(got)["mixed"]
    assert m["numeric"] is False
    assert m["verdict"] == "not_number"
    assert m["values"] < m["real"]      # один написание не число, и это видно
    assert any("не числов" in n for n in got["notes"])


def test_zero_median_is_named_not_divided(db):
    got = ns.scan(db, "offers", ["zero"])
    z = _by(got)["zero"]
    assert z["numeric"] is True
    assert z["median"] == 0
    assert z["verdict"] == "undef"
    assert any("медиан" in n for n in got["notes"])


def test_a_tidy_field_is_declared_even(tmp_path):
    path = tmp_path / "even.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v INTEGER)")
        for i in range(80):
            conn.execute("INSERT INTO t VALUES (?)", (1_000_000 + i * 500,))
    got = ns.scan(str(path), "t", ["v"])
    assert _by(got)["v"]["verdict"] == "even"
    assert got["splits"] == 0
    assert got["edges"] == 0


def test_an_edge_case_is_called_edge_not_split(tmp_path):
    """Одно значение на порядок ниже из двухсот — это не «две популяции», но и
    не «тихо»: вердикт обязан различать."""
    path = tmp_path / "edge.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v INTEGER)")
        for i in range(200):
            conn.execute("INSERT INTO t VALUES (?)", (2_000_000 + i,))
        conn.execute("INSERT INTO t VALUES (7)")
    got = ns.scan(str(path), "t", ["v"])
    assert _by(got)["v"]["verdict"] == "edge"
    assert _by(got)["v"]["below"] == 1


def test_too_few_values_is_not_a_verdict(tmp_path):
    """Восьми значений мало, чтобы судить о порядке: вердикт — «мало», а не
    «тихо» и не «две популяции»."""
    path = tmp_path / "thin.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v INTEGER)")
        for i in range(8):
            conn.execute("INSERT INTO t VALUES (?)", (10 ** i,))
    got = ns.scan(str(path), "t", ["v"])
    assert _by(got)["v"]["verdict"] == "thin"


def test_suspicious_fields_come_first(db):
    """Человек открывает экран за тем, чтобы найти подмену единиц: список
    отсортирован по подозрительности, а не по алфавиту."""
    got = ns.scan(db, "offers")
    kinds = [f["verdict"] for f in got["fields"]]
    assert kinds.index("split") < kinds.index("not_number")
    assert kinds[0] == "split"


def test_empty_and_broken_are_different_answers(tmp_path):
    path = tmp_path / "e.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (a INTEGER)")
    assert ns.scan(str(path), "t", ["a"])["reason_kind"] == "empty"
    assert ns.scan(str(path), "nope", ["a"])["reason_kind"] == "broken"
    assert ns.scan(str(path), "t", ["nope"])["reason_kind"] == "broken"
    assert "nope" in (ns.scan(str(path), "t", ["nope"])["reason"] or "")


def test_a_chosen_field_list_is_respected(db):
    got = ns.scan(db, "offers", ["price", "price", " ", None])
    assert [f["field"] for f in got["fields"]] == ["price"]


def test_the_census_is_limited_and_confesses_it(tmp_path):
    path = tmp_path / "wide.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE wide (id INTEGER)")
        for i in range(ns.MAX_FIELDS + 5):
            conn.execute(f"ALTER TABLE wide ADD COLUMN v{i} INTEGER")
        conn.execute("INSERT INTO wide (id) VALUES (1)")
    got = ns.scan(str(path), "wide")
    assert got["fields_n"] == ns.MAX_FIELDS
    # шесть колонок не посчитаны: пять заведенных плюс служебная `id`
    assert got["skipped_fields"] == 6
    assert any("обрезан" in n or "осталь" in n for n in got["notes"])


def test_a_dotted_date_is_not_a_number(tmp_path):
    """`CAST('30.12.2026' AS REAL)` — это 30.12: даты точками проходили бы по
    числовому выражению и колонка срока получила бы «порядок» вместо «не число».
    Форма с двумя разделителями отсекается до счёта."""
    path = tmp_path / "dates.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        for i in range(40):
            conn.execute("INSERT INTO t VALUES (?)", (f"3{i%2}.{i}.2026",))
    got = ns.scan(str(path), "t", ["v"])
    v = _by(got)["v"]
    assert v["numeric"] is False
    assert v["verdict"] == "not_number"
    assert v["values"] == 0


def test_a_dashed_date_is_not_a_number(tmp_path):
    """«2026-12-30» переживает чистку do_core: дефисы он не выкидывает, а
    CAST по первой цифре даёт 2026. Колонка срока с числами порядка тысячи
    годов — не порядок величин, а дата."""
    path = tmp_path / "iso.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        for i in range(40):
            conn.execute("INSERT INTO t VALUES (?)",
                         (f"2026-12-{i + 1:02d}",))
    got = ns.scan(str(path), "t", ["v"])
    v = _by(got)["v"]
    assert v["numeric"] is False
    assert v["verdict"] == "not_number"
    assert v["values"] == 0
    # правило названо в ответе: читатель должен понимать, почему у даты нет числа
    assert any("дата" in n and "не число" in n for n in got["notes"])


def test_a_negative_number_is_still_a_number(tmp_path):
    """Этаж −2 и −4 — настоящие числа: знак в начале закрывает форму, и
    отсечь его было бы значит потерять половину смысла поля."""
    path = tmp_path / "floor.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v TEXT)")
        for i in range(24):
            conn.execute("INSERT INTO t VALUES (?)", (str(-(i % 12)),))
    got = ns.scan(str(path), "t", ["v"])
    v = _by(got)["v"]
    assert v["numeric"] is True
    assert v["values"] == 24
    assert v["min"] == -11


def test_a_huge_real_is_still_a_number(tmp_path):
    """`CAST(1.0e+16 AS TEXT)` — «1.0e+16»: проверка текстовой формы съела бы
    настоящие числа колонки REAL, где приводить ничего не надо. Для числовой
    колонки форма не применяется."""
    path = tmp_path / "big.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (v REAL)")
        for i in range(30):
            conn.execute("INSERT INTO t VALUES (?)", (1e16 + i * 1e14,))
        for i in range(6):
            conn.execute("INSERT INTO t VALUES (?)", (1e15 + i,))
    got = ns.scan(str(path), "t", ["v"])
    v = _by(got)["v"]
    assert v["numeric"] is True
    assert v["values"] == 36
    assert v["verdict"] in ("split", "edge", "even")


def test_an_identifier_is_not_a_magnitude(tmp_path):
    """Номера строк и внешние ключи — не величины: их разброс ничего не говорит
    о единицах измерения, и судить о порядке по ним нельзя."""
    path = tmp_path / "ids.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE t (id INTEGER, estate_id INTEGER, "
                     "price INTEGER)")
        for i in range(40):
            conn.execute("INSERT INTO t VALUES (?,?,?)",
                         (i + 1, 10_000_000 + i, 1_000_000 + i))
        conn.execute("INSERT INTO t VALUES (999999, 999999, 999999)")
    got = ns.scan(str(path), "t")
    assert _by(got)["id"]["verdict"] == "not_measure"
    assert _by(got)["estate_id"]["verdict"] == "not_measure"
    assert _by(got)["price"]["verdict"] != "not_measure"
    assert any("идентификатор" in n for n in got["notes"])


def test_the_sql_it_prints_ran_against_the_whole_table(db):
    """Текст запроса — тот самый, которым считали: одна строка результата, и
    в ней по пять агрегатов на поле."""
    from redcat.data.do_core import connect_ro
    got = ns.scan(db, "offers", ["price", "area"])
    with connect_ro(db) as conn:
        rows = conn.execute(got["sql"]).fetchall()
    assert len(rows) == 1
    assert len(rows[0]) == 5 * len(got["fields"]) == 10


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
        conn.execute("CREATE TABLE offers (id INTEGER, price REAL)")
        rows = [(i, 10_000_000 + i) for i in range(40)]
        rows += [(100 + i, 1_000 + i) for i in range(5)]
        conn.executemany("INSERT INTO offers VALUES (?,?)", rows)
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
    r = _get("number_scale", {"table": "offers"})
    assert r.error is None, r.error
    assert r.payload["ok"] is True
    price = {f["field"]: f for f in r.payload["fields"]}["price"]
    assert price["verdict"] == "split"
    assert isinstance(r.payload["took_ms"], int)
    assert r.payload["db"] == "redcat"


def test_the_route_passes_the_field_list(served):
    r = _get("number_scale", {"table": "offers", "fields": "price"})
    assert [f["field"] for f in r.payload["fields"]] == ["price"]


def test_the_route_refuses_a_table_it_was_not_given(served):
    r = _get("number_scale", {})
    assert r.error and "таблиц" in r.error.lower()


def test_the_route_bounds_the_field_list(served):
    r = _get("number_scale", {"table": "offers", "limit": "abc"})
    assert r.error and "limit" in r.error
