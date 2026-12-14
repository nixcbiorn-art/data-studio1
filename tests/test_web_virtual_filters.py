"""Виртуальный фильтр developer_name: точное значение, а не шаблон LIKE.

`developer_name` есть у застройщика, но не в таблице ЖК-связки, поэтому фильтр
по нему накладывается EXISTS-подзапросом (`_apply_virtual_filters`). Значение
подставлялось в LIKE как есть: `_` и `%` —wildcard-символы SQL, и фильтр по
застройщику «GK_Osnova» находил ещё и «GKxOsnova», а «100%» ломал шаблон
вместо поиска по тексту. Пользователь видел строки, которые его фильтру
не удовлетворяют, и не понимал, почему выдача шире запроса.

Второй пробел: операторы `in`/`notin`/`empty`/`notempty` для этого поля просто
отбрасывались — то есть условие исчезало, и список становился ещё шире.
"""
import sqlite3

import pytest

from redcat.web.web_filters import _apply_virtual_filters

HC = [
    (1, "GK_Osnova"),
    (2, "GKxOsnova"),      # совпадает с незамаскированным «GK_Osnova» как с шаблоном
    (3, "Set Group"),
    (4, "Эталон"),
]
BUILDINGS = [
    (1, 1, "А101"), (2, 2, "А102"), (3, 3, "А103"), (4, 4, "А104"),
    (5, None, "А105"),
]


@pytest.fixture()
def db(tmp_path):
    p = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE housing_complexes (id INTEGER, developer_name TEXT)")
    conn.execute("CREATE TABLE buildings (id INTEGER, housing_complex_id INTEGER, name TEXT)")
    conn.executemany("INSERT INTO housing_complexes VALUES (?, ?)", HC)
    conn.executemany("INSERT INTO buildings VALUES (?, ?, ?)", BUILDINGS)
    conn.commit()
    conn.close()
    return p


def _names(db, virtual):
    where, args = _apply_virtual_filters(db, "buildings", virtual)
    if not where:
        return None
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            f'SELECT name FROM "buildings" WHERE {where}', args).fetchall()
    finally:
        conn.close()
    return sorted(r[0] for r in rows)


def test_eq_matches_exactly(db):
    assert _names(db, [{"field": "developer_name", "op": "eq",
                        "value": "Set Group"}]) == ["А103"]


def test_like_wildcards_in_the_value_are_escaped(db):
    """Значение «GK_Osnova» — это текст, а не шаблон из шести символов."""
    assert _names(db, [{"field": "developer_name", "op": "eq",
                        "value": "GK_Osnova"}]) == ["А101"]
    got = _names(db, [{"field": "developer_name", "op": "contains",
                       "value": "GK_Osnova"}])
    assert got == ["А101"], f"LIKE съел underscore как wildcard: {got}"


def test_percent_in_the_value_is_escaped(db):
    virtual = [{"field": "developer_name", "op": "contains", "value": "%"}]
    assert _names(db, virtual) == [], "поиск по «%» не должен находить всё"


def test_in_operator_is_applied(db):
    got = _names(db, [{"field": "developer_name", "op": "in",
                       "values": ["Set Group", "Эталон"]}])
    assert got == ["А103", "А104"], got


def test_notin_operator_is_applied(db):
    got = _names(db, [{"field": "developer_name", "op": "notin",
                       "values": ["Set Group", "Эталон"]}])
    # А105 без связки: NOT IN по NULL в подзапросе — не «истина», строка
    # уходит из выдачи (совпадает с семантикой build_where для обычной колонки)
    assert got == ["А101", "А102"], got


def test_empty_and_notempty(db):
    assert _names(db, [{"field": "developer_name", "op": "empty"}]) == ["А105"]
    assert _names(db, [{"field": "developer_name", "op": "notempty"}]) == \
        ["А101", "А102", "А103", "А104"]


def test_unknown_operator_does_not_widen_the_list(db):
    """Оператор, которого нет, не должен превращаться в «без фильтра»."""
    where, args = _apply_virtual_filters(
        db, "buildings", [{"field": "developer_name", "op": "gt", "value": "5"}])
    assert where == "", (where, args)
