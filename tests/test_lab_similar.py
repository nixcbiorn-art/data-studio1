"""Похожие написания одного и того же значения.

В собранных базах поле «застройщик» — это «ООО Ромашка», «ромашка ООО» и
`ООО "Ромашка"` как три разных значения: группировка по нему даёт три строки
вместо одной, а «сколько у нас застройщиков» звучит как «тринадцать».
Править базу бездумной нормализацией нельзя (значения приходят заново при каждом
сборе), а словарь чинит только то, что уже заметили.

Блок отвечает на вопрос «какие значения, судя по всему, одно и то же» — и делает
это честно:

* нормализация (регистр, `ё`→`е`, пунктуация, порядок слов) склеивает написания
  и называется `exact`: это не догадка, это одно и то же по смыслу;
* близкие написания склеиваются только по мере схожести, и группа помнит, на
  каком пороге она склеилась (`similar` + `ratio`);
* пустые значения и заглушки («—», «нет») считаются отдельно и в группы не
  попадают: иначе «три пустых написания одного и того же» — ответ без смысла;
* сравниваются только значения из одного блока по началу нормализованной строки,
  и ответ это говорит вслух: два похожих значения с разным началом не сойдутся;
* арифметика не расходится: строки группы равны сумме строк её написаний.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import do_core
from redcat.data import similar_values as sv
from redcat.web import web_data, web_handler

#: три написания, из которых каждое правится одной буквой: первое похоже на
#: второе и на третье на 0,91, а второе на третье — только на 0,82. При пороге
#: 0,85 все трое сойдутся через общее начало, и группа обязана сказать, что
#: склеилась она по цепочке, а не тем, что крайние написания похожи.
CHAIN = ["абвгдежзийк", "абвыдежзийк", "абвгдежзыйк"]
CHAIN_ROWS = [(i + 1, value) for i, value in enumerate(CHAIN)]

ROWS = [
    (1, "ООО Ромашка", "a"),
    (2, "ромашка   ООО", "a"),
    (3, 'ООО "Ромашка"', "a"),
    (4, "Тюльпан Строй", "a"),
    (5, "тюльпан строй", "a"),
    (6, "Улица Мира 5", "b"),
    (7, "улица мира  5", "b"),
    (8, "ул. Мира 5", "b"),
    (9, "Инвест-М", "b"),
    (10, "М-Инвест", "b"),
    (11, "", "b"),
    (12, "   ", "b"),
    (13, None, "b"),
    (14, "Н/Д", "b"),
    (15, "Разное", "a"),
    (16, "Казань Девелопмент", "a"),
    (17, "Dev Казань Девелопмент", "a"),
]


@pytest.fixture
def data_db(tmp_path):
    path = tmp_path / "redcat.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE contracts (id INTEGER, developer TEXT, kind TEXT)")
    conn.execute("CREATE TABLE clean (id INTEGER, only TEXT)")
    conn.execute("CREATE TABLE chain (id INTEGER, value TEXT)")
    conn.executemany("INSERT INTO contracts VALUES (?,?,?)", ROWS)
    conn.executemany("INSERT INTO clean VALUES (?,?)",
                     [(1, "Совершенно другое"), (2, "Вовсе не похоже")])
    conn.executemany("INSERT INTO chain VALUES (?,?)", CHAIN_ROWS)
    conn.commit()
    conn.close()
    return path


def _find(got, needle):
    for group in got["groups"]:
        for variant in group["variants"]:
            if needle in variant["value"]:
                return group
    return None


def test_spellings_that_mean_the_same_become_one_group(data_db):
    got = sv.scan(data_db, "contracts", "developer")
    group = _find(got, "ООО Ромашка")
    assert group is not None
    assert group["kind"] == "exact"
    assert {v["value"] for v in group["variants"]} == {
        "ООО Ромашка", "ромашка   ООО", 'ООО "Ромашка"'}
    assert group["rows"] == 3


def test_order_of_words_is_not_a_difference(data_db):
    got = sv.scan(data_db, "contracts", "developer")
    group = _find(got, "Инвест-М")
    assert group is not None and group["kind"] == "exact"
    assert {v["value"] for v in group["variants"]} == {"Инвест-М", "М-Инвест"}


def test_case_and_extra_spaces_are_not_a_difference(data_db):
    got = sv.scan(data_db, "contracts", "developer")
    group = _find(got, "Тюльпан Строй")
    assert group["kind"] == "exact" and group["rows"] == 2
    assert {v["value"] for v in group["variants"]} == {
        "Тюльпан Строй", "тюльпан строй"}


def test_the_threshold_changes_the_answer(data_db):
    """Порог — рукоятка человека, а не тайна движка.

    «ул. Мира 5» и «улица Мира 5» различаются по буквам: при 0,84 они в
    одной кучке, при 0,9 — каждая сама по себе. Ответ обязан меняться
    вместе с ручкой, иначе порог на экране — декорация.
    """
    loose = sv.scan(data_db, "contracts", "developer")
    group = _find(loose, "ул. Мира 5")
    assert group is not None and group["kind"] == "similar"
    assert {v["value"] for v in group["variants"]} == {
        "Улица Мира 5", "улица мира  5", "ул. Мира 5"}
    assert 0.84 <= group["ratio"] < 0.9
    tight = sv.scan(data_db, "contracts", "developer", threshold=0.9)
    assert _find(tight, "ул. Мира 5") is None
    assert _find(tight, "Тюльпан Строй")["kind"] == "exact"


def test_a_group_glued_through_a_third_spelling_says_so(data_db):
    """Цепочка обязана быть названа: цифры иначе противоречат друг другу.

    Крайние написания похожи на 0,82 — меньше порога 0,85, — но каждое из них
    похоже на исходник на 0,91, и группа всё равно собирается из трёх. Рядом
    с надписью «порог 0,85» цифра 0,82 читается как обман движка, тогда это
    честное «склеила цепочка»: группа помнит, что она цепочка, и ответ говорит
    об этом вслух.
    """
    got = sv.scan(data_db, "chain", "value", threshold=0.85)
    group = got["groups"][0]
    assert group["kind"] == "similar" and group["keys_n"] == 3
    assert group["chained"] is True
    assert group["ratio"] < 0.85
    assert any("цепочк" in note for note in got["notes"])
    whole = sv.scan(data_db, "chain", "value", threshold=0.95)
    assert whole["groups"] == []
    assert _find(sv.scan(data_db, "contracts", "developer"),
                 "ул. Мира 5")["chained"] is False


def test_rows_of_a_group_equal_the_sum_of_its_variants(data_db):
    got = sv.scan(data_db, "contracts", "developer")
    for group in got["groups"]:
        assert group["rows"] == sum(v["rows"] for v in group["variants"])


def test_blanks_and_placeholders_are_counted_and_never_grouped(data_db):
    got = sv.scan(data_db, "contracts", "developer")
    assert got["totals"]["blank"] == 3
    assert got["totals"]["placeholders"] == 1
    for group in got["groups"]:
        for variant in group["variants"]:
            assert variant["value"] not in ("", "   ", "Н/Д")
    assert got["totals"]["rows"] == len(ROWS)


def test_blocking_is_named_instead_of_selling_a_full_sweep(data_db):
    got = sv.scan(data_db, "contracts", "developer")
    assert _find(got, "Dev Казань") is None
    assert any("начал" in note.lower() for note in got["notes"])


def test_a_field_without_duplicates_says_so_without_crying(data_db):
    got = sv.scan(data_db, "clean", "only")
    assert got["ok"] is True and got["groups"] == []
    assert any("похож" in note.lower() for note in got["notes"])


def test_nothing_left_after_the_filter_is_empty_not_broken(data_db):
    got = sv.scan(data_db, "contracts", "developer",
                  filters=[{"field": "kind", "op": "eq", "value": "z"}])
    assert got["ok"] is False and got["reason_kind"] == "empty"


def test_filter_narrows_the_rows_it_counts(data_db):
    got = sv.scan(data_db, "contracts", "developer",
                  filters=[{"field": "kind", "op": "eq", "value": "a"}])
    assert got["totals"]["rows"] == 8
    assert _find(got, "Тюльпан Строй")["rows"] == 2


def test_absent_field_is_broken_and_named(data_db):
    got = sv.scan(data_db, "contracts", "nope")
    assert got["ok"] is False and got["reason_kind"] == "broken"
    assert "nope" in got["reason"]


def test_absent_table_is_broken_and_named(data_db):
    got = sv.scan(data_db, "ghosts", "developer")
    assert got["ok"] is False and got["reason_kind"] == "broken"
    assert "ghosts" in got["reason"]


def test_empty_field_name_is_a_question_not_a_crash(data_db):
    with pytest.raises(ValueError):
        sv.scan(data_db, "contracts", "")


def test_distinct_limit_is_confessed(data_db):
    got = sv.scan(data_db, "contracts", "developer", distinct_limit=4)
    assert got["partial"] is True
    assert any("4" in note for note in got["notes"])


def test_the_returned_query_counts_the_same_values(data_db):
    got = sv.scan(data_db, "contracts", "developer")
    assert "GROUP BY" in got["sql"].upper()
    conn = do_core.connect_ro(data_db)
    try:
        counted = len(conn.execute(got["sql"]).fetchall())
    finally:
        conn.close()
    assert counted == got["totals"]["distinct"]


# ── маршрут ────────────────────────────────────────────────────────────────
class _Route(web_handler.Handler):
    """Тот же маршрутизатор, что и в браузере, только без сокета."""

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


def test_route_serves_similar_values(tmp_path, monkeypatch):
    from redcat.web import web_routes_lab
    db = tmp_path / "redcat.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)",
                     [("ООО А",), ("ооо а",), ("что-то третье",)])
    conn.commit()
    conn.close()
    for mod in (web_data, web_routes_lab):
        monkeypatch.setattr(mod, "DATA_DB", db)
        monkeypatch.setattr(mod, "EXTERNAL_DB", tmp_path / "нет.db")
        monkeypatch.setattr(mod, "STATS_DB", tmp_path / "нет2.db")
    got = get("analytics_similar", table="t", dimension="v")
    assert got.error is None, got.error
    assert got.payload["ok"] is True
    assert got.payload["groups"][0]["rows"] == 2
    assert got.payload["db"] == "redcat"
