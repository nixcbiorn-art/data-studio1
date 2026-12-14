"""SQL-консоль: честный флаг «обрезано» и обычные функции не ловят отказ.

Дефект, который видел пользователь: `truncated` ставился по
`len(rows) >= limit`, поэтому выборка ровно из `limit` строк выдавалась как
обрезанная — человек искал «остальное», которого в базе нет.
Второй сюжет зафиксирован снизу наоборот: REPLACE остаётся запрещённым словом
(усиление правил из test_sql_guard.py), а upper/substr/round — обычные читающие
функции, и отказывать им консоль не имеет права.
"""
import sqlite3

import pytest

from redcat.data.do_core import DataError
from redcat.data.do_sql import run_sql


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "data.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE objects (id INTEGER PRIMARY KEY,"
                 " name TEXT, create_date TEXT, price REAL)")
    conn.executemany("INSERT INTO objects (name, create_date, price) VALUES (?,?,?)",
                     [("Объект", "2026-01-01", 1.0),
                      ("Объект", "2026-02-01", 2.0),
                      ("Кваpтал", "2026-03-01", 3.0)])
    conn.commit()
    conn.close()
    return str(path)


def test_ordinary_sql_functions_are_readable(db):
    """Функции, не входящие в список команд, обязаны проходить."""
    out = run_sql(db, "SELECT length(name) AS n, substr(name, 1, 2) AS s,"
                      " round(price * 2, 1) AS p FROM objects")
    assert out["rows"][0]["n"] == 6
    assert out["rows"][0]["s"] == "Об"
    assert out["rows"][0]["p"] == 2.0


def test_replace_keyword_stays_blocked(db):
    """Сознательное усложнение (см. test_sql_guard.py): REPLACE запрещён и как
    функция — здесь проверяем, что консоль отказывает вежливой ошибкой, а не
    пропускает запрос."""
    with pytest.raises(DataError):
        run_sql(db, "SELECT replace(name, 'б', 'Б') AS n FROM objects")


def test_truncated_false_when_result_is_exactly_limit(db):
    out = run_sql(db, "SELECT id FROM objects", limit=3)
    assert len(out["rows"]) == 3
    assert out["truncated"] is False, ("выборка влезла целиком — «обрезано» "
                                       "вводит в заблуждение")


def test_truncated_true_when_rows_remain(db):
    out = run_sql(db, "SELECT id FROM objects ORDER BY id", limit=2)
    assert len(out["rows"]) == 2
    assert out["truncated"] is True


def test_limit_is_still_a_hard_cap(db):
    out = run_sql(db, "SELECT id FROM objects", limit=1)
    assert len(out["rows"]) == 1 and out["limit"] == 1


# ── регрессии: ничего из прежних запретов не должно «отмякнуть» ──
@pytest.mark.parametrize("sql", [
    "WITH x AS (SELECT 1) DELETE FROM objects",
    "SELECT 1 UNION SELECT 2; DELETE FROM objects",
    "PRAGMA table_info(objects)",
    "ATTACH 'other.db' AS o",
])
def test_write_and_meta_commands_stay_blocked(db, sql):
    with pytest.raises(DataError):
        run_sql(db, sql)


def test_words_containing_forbidden_stems_are_fine(db):
    # create_date содержит «create», но это имя колонки, а не команда
    out = run_sql(db, "SELECT create_date FROM objects ORDER BY id")
    assert [r["create_date"] for r in out["rows"]][0] == "2026-01-01"
