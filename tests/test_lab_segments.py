"""Движок «🧩 Сегменты»: названный фильтр, который можно сохранить и пересечь.

SQL-консоль и «🔎 Поиск везде» отвечают на вопрос «что сейчас по этому
тексту». Сохранённые запросы держат текст запроса — и теряют смысл, когда
схема меняется. Сегмент держит не SQL, а набор условий по настоящей схеме
таблицы (словарь операторов общий с фильтрами данных), поэтому его можно
пересчитать завтра, пересечь с другим сегментом и увидеть, какое именно
условие режет выборку до нуля.

Проверки держат то, на чём такой счёт обычно врут: условие на поле, которого
больше нет, пустота вместо числа, пересечение сегментов с разных таблиц,
обрезанная выборка примеров и доль, посчитанная не от тех строк.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from redcat.data import segments
from redcat.data import studio_store as store

ROWS = [
    {"id": 1, "name": "Студия", "city": "Москва", "price": 100},
    {"id": 2, "name": "Однушка", "city": "Москва", "price": 200},
    {"id": 3, "name": "Двушка", "city": "Казань", "price": 300},
    {"id": 4, "name": "Трешка", "city": "Казань", "price": 900},
    {"id": 5, "name": "Студия у моря", "city": "", "price": None},
    {"id": 6, "name": "Пентхаус", "city": "Сочи", "price": 5000},
]
COLUMNS = ["id", "name", "city", "price"]


def _write_data(path: Path, rows=ROWS, columns=COLUMNS, table="offers") -> Path:
    with sqlite3.connect(path) as conn:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
        marks = ", ".join(f'"{c}"' for c in columns)
        conn.execute(f"CREATE TABLE {table} ({marks})")
        holes = ", ".join(["?"] * len(columns))
        conn.executemany(f"INSERT INTO {table} VALUES ({holes})",
                         [tuple(r.get(c) for c in columns) for r in rows])
    return path


class _Studio:
    """Лабораторная база с одним и тем же содержимым данных на диске."""

    def __init__(self, studio: Path):
        self.studio = studio
        self.data = studio.parent / "redcat_data.db"
        _write_data(self.data)

    def seg(self, name, line, table="offers", match="AND"):
        return segments.add(self.studio, name, "redcat", table, line,
                            match=match)["id"]

    def measure(self, seg_id, **kw):
        return segments.measure(self.studio, seg_id, self.data, **kw)

    def overlap(self, a, b, **kw):
        return segments.overlap(self.studio, a, b, self.data, **kw)


@pytest.fixture
def st(tmp_path):
    studio = tmp_path / "studio.db"
    store.init(studio)
    return _Studio(studio)


# ── разбор строки условий ───────────────────────────────────────────────────

def test_a_line_parses_into_conditions():
    got = segments.parse("city:eq:Москва; price:gt:150")
    assert got == [{"field": "city", "op": "eq", "value": "Москва"},
                   {"field": "price", "op": "gt", "value": "150"}]


def test_a_zero_value_condition_needs_no_value():
    got = segments.parse("price:notempty")
    assert got == [{"field": "price", "op": "notempty", "value": None}]


def test_an_unknown_operator_is_named():
    with pytest.raises(ValueError) as e:
        segments.parse("city:has:Москва")
    assert "has" in str(e.value)
    assert "city" in str(e.value), "ошибка не называет условие, которое сломалось"


def test_a_condition_without_an_operator_is_named():
    with pytest.raises(ValueError) as e:
        segments.parse("city")
    assert "city" in str(e.value)


def test_a_value_may_contain_a_colon():
    got = segments.parse("name:eq:Город: Грезд")
    assert got[0]["value"] == "Город: Грезд"


# ── хранение ────────────────────────────────────────────────────────────────

def test_a_saved_segment_is_listed_and_described(st):
    st.seg("москва дороже 150", "city:eq:Москва; price:gt:150")
    items = segments.list_segments(st.studio)
    assert len(items) == 1
    assert items[0]["name"] == "москва дороже 150"
    assert items[0]["conditions"] == 2
    assert "city" in items[0]["describe"]
    assert "равно" in items[0]["describe"], "условия должны читаться по-русски"


def test_a_repeat_name_replaces_the_old_segment(st):
    first = st.seg("москва", "city:eq:Москва")
    again = segments.add(st.studio, "москва", "redcat", "offers",
                        "city:eq:Казань")
    assert again["replaced"] is True
    assert again["id"] == first
    assert len(segments.list_segments(st.studio)) == 1


def test_a_segment_is_deleted_by_id(st):
    a = st.seg("москва", "city:eq:Москва")
    assert segments.delete(st.studio, a)["deleted"] is True
    assert segments.delete(st.studio, a)["deleted"] is False


def test_an_empty_line_is_a_whole_table_with_a_note(st):
    got = st.measure(st.seg("все", ""))
    assert got["ok"] is True
    assert got["matched"] == got["rows"] == 6
    assert any("без условий" in n for n in got["notes"])


# ── счёт одного сегмента ────────────────────────────────────────────────────

def test_the_count_is_told_against_the_whole_table(st):
    got = st.measure(st.seg("москва", "city:eq:Москва"))
    assert got["matched"] == 2
    assert got["rows"] == 6
    assert got["share"] == pytest.approx(33.33)


def test_the_ladder_names_the_condition_that_cuts(st):
    got = st.measure(st.seg("срезка", "city:eq:Казань; price:gt:500;"
                                       "price:gt:5000"))
    assert [step["matched"] for step in got["ladder"]] == [2, 1, 0]
    assert got["ladder"][1]["drop"] == 1
    assert got["ladder"][2]["cuts"] is True, "нулевой шаг обязан быть назван"


def test_a_blank_cell_is_not_a_number(st):
    got = st.measure(st.seg("пустой город", "city:empty"))
    assert got["matched"] == 1
    assert got["samples"][0]["id"] == 5


def test_the_printed_sql_recounts_the_same_rows(st):
    got = st.measure(st.seg("москва", "city:eq:Москва; price:gte:200"))
    assert got["sql"].startswith("SELECT COUNT(*)")
    assert got["params"] == ["Москва", 200.0]
    with sqlite3.connect(st.data) as conn:
        again = conn.execute(got["sql"], got["params"]).fetchone()[0]
    assert again == got["matched"] == 1


def test_samples_are_capped_and_the_cut_is_named(st):
    got = st.measure(st.seg("все", "name:notempty"), sample=2)
    assert len(got["samples"]) == 2
    assert got["samples_truncated"] is True
    assert got["columns"][:2] == ["id", "name"]


def test_a_vanished_field_is_reported_as_broken(st):
    a = st.seg("город", "city:eq:Москва")
    _write_data(st.data, ROWS, ["id", "name", "price"])
    got = st.measure(a)
    assert got["ok"] is False
    assert got["reason_kind"] == "broken"
    assert "city" in got["reason"]


def test_a_missing_segment_is_named(st):
    got = st.measure(999)
    assert got["ok"] is False
    assert got["reason_kind"] == "no_segment"
    assert "999" in got["reason"]


def test_a_missing_database_says_the_collection_never_ran(tmp_path):
    studio = tmp_path / "studio.db"
    store.init(studio)
    segments.add(studio, "город", "redcat", "offers", "city:eq:Москва")
    got = segments.measure(studio, 1, tmp_path / "нет-такой.db")
    assert got["ok"] is False
    assert got["reason_kind"] == "empty"


# ── пересечение двух сегментов ───────────────────────────────────────────────

def test_the_overlap_counts_both_only_and_neither(st):
    a = st.seg("москва", "city:eq:Москва")
    b = st.seg("дорого", "price:gt:150")
    got = st.overlap(a, b)
    assert got["a_n"] == 2 and got["b_n"] == 4
    assert got["both"] == 1 and got["only_a"] == 1 and got["only_b"] == 3
    assert got["union"] == 5 and got["neither"] == 1
    assert got["jaccard"] == pytest.approx(20.0)
    assert got["samples"][0]["id"] == 2


def test_two_disjoint_segments_say_zero_and_do_not_look_broken(st):
    a = st.seg("москва", "city:eq:Москва")
    b = st.seg("казань", "city:eq:Казань")
    got = st.overlap(a, b)
    assert got["ok"] is True
    assert got["both"] == 0
    assert got["jaccard"] == 0.0
    assert any("не пересекаются" in n for n in got["notes"])


def test_segments_of_two_tables_are_not_intersected(st):
    _write_data(st.data, ROWS, COLUMNS, table="other")
    a = st.seg("москва", "city:eq:Москва")
    b = st.seg("другая", "city:eq:Казань", table="other")
    got = st.overlap(a, b)
    assert got["ok"] is False
    assert got["reason_kind"] == "no_table"
    assert "offers" in got["reason"] and "other" in got["reason"]


def test_an_overlap_needs_both_segments(st):
    a = st.seg("москва", "city:eq:Москва")
    got = st.overlap(a, 42)
    assert got["ok"] is False
    assert got["reason_kind"] == "no_segment"


def test_a_number_is_bound_as_a_number_not_a_text(st):
    """«price больше 150» обязан сравнивать числа.

    В SQLite строка больше любого числа, поэтому значение-строка в простом
    сравнении даёт ноль строк — и выглядит это как «в данных такого нет».
    """
    got = st.measure(st.seg("город+цена", "city:notempty; price:gt:150"))
    assert got["params"] == [150.0]
    assert got["matched"] == 4


def test_a_non_number_for_a_numeric_operator_is_refused(st):
    got = st.measure(st.seg(" договорная", "price:gt:договорная"))
    assert got["ok"] is False
    assert got["reason_kind"] == "thin"
    assert "договорная" in got["reason"]


# ── маршрут ─────────────────────────────────────────────────────────────────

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
    from redcat.web import web_data
    studio = tmp_path / "studio.db"
    store.init(studio)
    data = studio.parent / "redcat_data.db"
    _write_data(data)
    for module in (web_data, web_routes_lab):
        for attr, value in (("DATA_DB", data), ("STUDIO_DB", studio),
                            ("EXTERNAL_DB", tmp_path / "external.db"),
                            ("STATS_DB", tmp_path / "run_stats.db")):
            if hasattr(module, attr):
                monkeypatch.setattr(module, attr, value)
    return _Studio(studio)


def _get(route, params):
    r = _Route()
    r._api_lab_get(route, lambda name, default="": params.get(name, default))
    return r


def _post(route, body):
    r = _Route()
    r._api_lab_post(route, body)
    return r


def test_the_route_saves_a_segment_by_a_name(served):
    r = _post("segment_save", {"name": "москва", "table": "offers",
                               "line": "city:eq:Москва"})
    assert r.error is None, r.error
    assert r.payload["saved"]["conditions"] == 1
    assert len(r.payload["items"]) == 1


def test_the_route_refuses_an_unreadable_line(served):
    r = _post("segment_save", {"name": "слом", "table": "offers",
                               "line": "city:has:Москва"})
    assert r.payload is None
    assert "has" in r.error


def test_the_route_lists_saved_segments(served):
    served.seg("москва", "city:eq:Москва")
    served.seg("дорого", "price:gt:150")
    r = _get("segment_list", {})
    assert r.error is None, r.error
    assert [i["name"] for i in r.payload["items"]] == ["дорого", "москва"]


def test_the_route_measures_a_saved_segment(served):
    a = served.seg("москва", "city:eq:Москва")
    r = _get("segment_measure", {"id": str(a)})
    assert r.error is None, r.error
    got = r.payload
    assert got["ok"] is True, got.get("reason")
    assert got["matched"] == 2
    assert got["db"] == "redcat"
    assert got["took_ms"] >= 0


def test_the_route_overlaps_two_segments(served):
    a = served.seg("москва", "city:eq:Москва")
    b = served.seg("дорого", "price:gt:150")
    r = _get("segment_overlap", {"a": str(a), "b": str(b)})
    assert r.error is None, r.error
    assert r.payload["both"] == 1


def test_the_route_needs_both_ids_for_an_overlap(served):
    a = served.seg("москва", "city:eq:Москва")
    r = _get("segment_overlap", {"a": str(a)})
    assert r.payload is None
    assert "сегмент" in r.error
