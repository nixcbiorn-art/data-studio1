"""Зависимость полей: по одному полю достать другое однозначно или нет.

Что это за вопрос и чем он не «🔑 Уникальность»
------------------------------------------------
«Уникальность» отвечает, чем опознавать строку. Следующий вопрос, который человек
задаёт сразу после: «а что по этому полю вообще достается?» Если `uuid` не
определяет `city`, то два объекта с одним `uuid` — это уже не дубль, а
противоречие, и `JOIN` по такому полю разошлётся веером. Блок
(`redcat/data/field_deps.py`, маршрут `/api/field_deps`, вкладка «🧲 Зависимости»)
группирует таблицу по настоящему значению выбранного поля и для каждого
остального поля считает, в скольких группах значений больше одного.

Что блок обещает и держит
-------------------------
* считается вся таблица одним групповым проходом: внутренний запрос даёт по
  одному счётчику на поле, наружные столбцы только складывают группы;
* пустые строки ключа и заглушки («По запросу», «-») в группы не попадают:
  «пусто определяет всё» — не проверка, а шум, их число названо в заметке;
* пустота в самом проверяемом поле — не второе значение: группа с «Сочи» и
  `NULL` считается однозначной, у пустоты свой экран;
* сравнение идёт по написанию (`TRIM(CAST(…))`), как в «🔑 Уникальности»: «1» и
  «1.0» — два значения, и это сказано прямо;
* нарушенные поля показывают конкретные группы и оба написания, а не только
  счётчик;
* одна группа у ключа — проверка ничего не различает, и блок об этом говорит
  вместо зелёного «всё зависит»;
* время — измеренное, обрезка полей признана в заметке.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import field_deps as fd

ROWS = [
    (1, "A-1", "Москва", 100.0, "первый", None, "1"),
    (2, "A-1", "Москва", 100.0, "второй", None, "1"),
    (3, "A-2", "Тверь", 200.0, "третий", None, "2"),
    (4, "A-2", "Тверь", 200.0, None, None, "2"),
    (5, "A-3", "Псков", 300.0, "пятый", None, "3"),
    (6, "B-1", "Сочи", 400.0, "шестой", None, "4"),
    (7, "B-1", "Краснодар", 400.0, "седьмой", None, "4"),
    (8, "C-1", "Сочи", 500.0, "восьмой", None, "1"),
    (9, "C-1", "Сочи", 500.0, None, None, "1.0"),
    (10, "", "Мусора", 0.0, "десятая", None, "0"),
    (11, "По запросу", "Мусора", 0.0, "одиннадцатая", None, "0"),
]

COLUMNS = ("id INTEGER", "code TEXT", "city TEXT", "price REAL", "note TEXT",
           "junk TEXT", "sum_text TEXT")


def _make(path, rows=ROWS, columns=COLUMNS, table="t"):
    with sqlite3.connect(path) as conn:
        conn.execute(f"CREATE TABLE {table} ({', '.join(columns)})")
        conn.executemany(f"INSERT INTO {table} VALUES "
                         f"({','.join('?' * len(columns))})", rows)
    return str(path)


@pytest.fixture
def db(tmp_path):
    return _make(tmp_path / "deps.db")


def _by(got):
    return {t["field"]: t for t in got["targets"]}


# ── сам замер ───────────────────────────────────────────────────────────────

def test_the_key_is_counted_over_the_whole_table(db):
    got = fd.scan(db, "t", "code")
    assert got["ok"] is True
    assert got["table"] == "t"
    assert got["field"] == "code"
    assert got["rows"] == 11
    assert got["rows_in"] == 9, "в группы вошли только строки с настоящим ключом"
    assert got["groups"] == 5, "A-1, A-2, A-3, B-1, C-1"


def test_a_field_the_key_determines_is_called_a_dependency(db):
    got = fd.scan(db, "t", "code")
    price = _by(got)["price"]
    assert price["violating"] == 0
    assert price["verdict"] == "holds"
    assert "зависит" in price["label"]


def test_a_field_that_varies_is_counted_by_groups(db):
    got = fd.scan(db, "t", "code")
    city = _by(got)["city"]
    assert city["verdict"] == "broken"
    assert city["violating"] == 1, "только группа B-1 живёт в двух городах"
    assert city["max_values"] == 2


def test_a_broken_field_shows_which_group_and_both_writings(db):
    got = fd.scan(db, "t", "code")
    city = _by(got)["city"]
    assert len(city["examples"]) == 1
    one = city["examples"][0]
    assert one["key"] == "B-1"
    assert one["n"] == 2
    assert "Сочи" in one["values"] and "Краснодар" in one["values"]


def test_a_field_that_is_entirely_empty_is_not_a_dependency(db):
    got = fd.scan(db, "t", "code")
    junk = _by(got)["junk"]
    assert junk["verdict"] == "empty"
    assert junk["groups_with_value"] == 0


def test_a_blank_in_the_target_is_not_a_second_value(db):
    """«Сочи» и `NULL` в одной группе — одно значение, а не два.

    У пустоты свой экран («🕳 Провалы»), иначе каждый второй текст с
    незаполненными строками выглядел бы как нарушенная зависимость. В A-2 и C-1
    вторая строка как раз пустая: считай они написания — было бы четыре
    нарушенных поля вместо двух.
    """
    got = fd.scan(db, "t", "code")
    note = _by(got)["note"]
    assert note["violating"] == 2, "нарушают только A-1 и B-1"


def test_numbers_are_compared_as_written(db):
    """«1» и «1.0» в одной группе — два написания, и блок это называет."""
    got = fd.scan(db, "t", "code")
    assert _by(got)["sum_text"]["violating"] == 1
    assert any("написан" in n for n in got["notes"])


def test_identifier_like_targets_vary_by_definition(db):
    """`id` по полю `code` не достаётся: в каждой группе свои номера."""
    got = fd.scan(db, "t", "code")
    assert _by(got)["id"]["violating"] == 4


def test_the_worst_fields_are_shown_first(db):
    got = fd.scan(db, "t", "code")
    order = [t["verdict"] for t in got["targets"]]
    assert order == sorted(order, key=lambda v: {"broken": 0, "holds": 1,
                                                 "empty": 2}[v])
    assert got["targets"][0]["field"] == "id", "четыре группы — худший результат"
    counts = got["counts"]
    assert counts == {"broken": 4, "holds": 1, "empty": 1}


# ── что человек просит посчитать ────────────────────────────────────────────

def test_only_named_targets_are_measured(db):
    got = fd.scan(db, "t", "code", targets=["city", "price"])
    assert [t["field"] for t in got["targets"]] == ["city", "price"]
    assert got["targets_n"] == 2


def test_a_named_field_that_is_not_in_the_table_is_admitted(db):
    got = fd.scan(db, "t", "code", targets=["city", "no_such"])
    assert [t["field"] for t in got["targets"]] == ["city"]
    assert any("no_such" in n for n in got["notes"])


def test_targets_are_cut_at_the_limit(tmp_path):
    wide = ("a TEXT",) + tuple(f"c{i} TEXT" for i in range(30))
    db = _make(tmp_path / "wide.db", rows=[("x",) * 31], columns=wide,
               table="wide")
    got = fd.scan(db, "wide", "a", max_targets=fd.MAX_TARGETS)
    assert got["ok"] is True, got["reason"]
    assert got["targets_n"] == fd.MAX_TARGETS
    assert got["skipped_targets"] == 30 - fd.MAX_TARGETS
    assert any("обрезаны" in n for n in got["notes"])


# ── честность запроса и границы ─────────────────────────────────────────────

def test_the_printed_sql_is_the_one_that_ran(db):
    from redcat.data.do_core import connect_ro
    got = fd.scan(db, "t", "code")
    with connect_ro(db) as conn:
        row = conn.execute(got["sql"]).fetchone()
    assert int(row["groups"]) == got["groups"]
    assert len(row) == got["targets_n"] * 3 + 1


def test_the_table_is_walked_once(db):
    """Один групповой проход: за повторные проходы платит человек ожиданием."""
    got = fd.scan(db, "t", "code")
    assert got["sql"].count(" FROM ") == 2, "внутренний и наружный уровни"
    assert got["sql"].count("COUNT(DISTINCT") == got["targets_n"]


def test_a_unique_key_is_named_as_a_trivial_answer(db):
    """Групп столько же, сколько строк: ключ уникален, «зависит» выходит само собой.

    Это не ложь, но и не ответ: проверка нужна на повторяющемся поле, и экран
    обязан сказать, что выбрал ключ, по которому достаётся всё подряд.
    """
    got = fd.scan(db, "t", "id")
    assert got["groups"] == got["rows_in"] == 11
    assert got["unique_key"] is True
    assert any("уникален" in n for n in got["notes"])
    assert fd.scan(db, "t", "code")["unique_key"] is False


def test_one_group_proves_nothing(tmp_path):
    """Ключ с одним значением: «всё зависит» было бы обещанием на пустом месте."""
    db = _make(tmp_path / "one.db",
               rows=[("x", "Москва", "одинаково"), ("x", "Москва", "одинаково")],
               columns=("code TEXT", "city TEXT", "note TEXT"), table="t")
    got = fd.scan(db, "t", "code")
    assert got["groups"] == 1
    assert got["caveat"] is True
    assert all(t["verdict"] != "broken" for t in got["targets"])
    assert any("одна группа" in n or "одну группу" in n for n in got["notes"])


def test_an_unknown_key_field_is_named(db):
    got = fd.scan(db, "t", "nope")
    assert got["ok"] is False
    assert got["reason_kind"] == "no_field"
    assert "nope" in got["reason"]


def test_a_missing_table_is_broken_not_empty(db):
    got = fd.scan(db, "nope", "code")
    assert got["ok"] is False
    assert got["reason_kind"] == "broken"


def test_an_empty_table_says_so(tmp_path):
    db = _make(tmp_path / "e.db", rows=[])
    got = fd.scan(db, "t", "code")
    assert got["ok"] is False
    assert got["reason_kind"] == "empty"


def test_a_key_without_real_values_says_so(db):
    """Ключ, где настоящих значений нет, — не «пустая таблица», а другой ответ."""
    got = fd.scan(db, "t", "junk")
    assert got["ok"] is False
    assert got["reason_kind"] == "thin"
    assert got["rows"] == 11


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
    _make(data, table="offers")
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


def test_the_route_answers_for_a_field(served):
    r = _get("field_deps", {"table": "offers", "field": "code"})
    assert r.error is None, r.error
    got = r.payload
    assert got["ok"] is True
    assert got["groups"] == 5
    assert got["db"]
    assert got["took_ms"] >= 0


def test_the_route_needs_a_table_and_a_field(served):
    assert "таблиц" in _get("field_deps", {"field": "code"}).error
    assert "пол" in _get("field_deps", {"table": "offers"}).error


def test_the_route_hands_the_reason_over(served):
    r = _get("field_deps", {"table": "offers", "field": "nope"})
    assert r.payload["ok"] is False
    assert r.payload["reason_kind"] == "no_field"


def test_the_route_refuses_a_broken_limit(served):
    r = _get("field_deps", {"table": "offers", "field": "code", "limit": "abc"})
    assert "limit" in r.error
