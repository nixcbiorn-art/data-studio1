"""Регрессии SQL-стража консоли (дефект из ревью).

Главный кейс: «WITH x AS (SELECT 1) DELETE FROM t» раньше проходил —
запрещённые слова искались только в начале утверждения. Теперь валидация
переписана: комментарии отсекаются, литералы и кавычки идентификаторов
маскируются, DML/DDL-слова ищутся как токены в любом месте, а главный
глагол запроса (на глубине 0) обязан быть SELECT.
"""
import contextlib
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.data.do_core import DataError
from redcat.data.do_sql import _is_safe_sql, run_sql


# ── чистая проверка guard'а ────────────────────────────────────
def test_with_select_allowed():
    assert _is_safe_sql("WITH x AS (SELECT 1) SELECT c FROM x")


def test_with_delete_rejected():
    # тот самый дефект из ревью
    assert not _is_safe_sql("WITH x AS (SELECT 1) DELETE FROM t")


def test_delete_in_string_literal_allowed():
    # DELETE внутри строкового литерала / кавычек идентификатора — не команда
    assert _is_safe_sql("SELECT 'delete from t' AS note")
    assert _is_safe_sql('SELECT "delete" AS note')
    assert _is_safe_sql("SELECT [delete] FROM t")
    # удвоенная кавычка — эскейп внутри литерала, а не его конец
    assert _is_safe_sql("SELECT 'it''s delete, obviously' AS note")


def test_keyword_in_comment_semantics():
    # Зафиксированная семантика: комментарии отсекаются ДО разбора, SQLite
    # их не исполняет — значит, запрещённое слово в комментарии не мешает.
    assert _is_safe_sql("SELECT 1 -- DELETE FROM t")
    assert _is_safe_sql("SELECT 1 /* delete from t */")
    # а если DELETE реальный код на следующей строке — комментарий выше
    # его не спрячет
    assert not _is_safe_sql("SELECT 1 -- невинный комментарий\nDELETE FROM t")
    # незакрытый комментарий-блок маскирует всё до конца текста
    assert _is_safe_sql("SELECT 1 /* delete from t")


def test_word_boundaries():
    # sales_delete / update_time — обычные имена, не токены команд
    assert _is_safe_sql("SELECT sales_delete, update_time FROM t")
    # а отдельное слово — нарушение, где бы оно ни стояло
    assert not _is_safe_sql("SELECT delete FROM t")
    assert not _is_safe_sql("SELECT * FROM t WHERE id IN (SELECT id FROM (DROP TABLE x))")


def test_replace_is_forbidden_token_now():
    # Семантика усилена: REPLACE — DML-ключевое слово (INSERT OR REPLACE),
    # как функция-замена оно тоже запрещено — зафиксировать в тесте.
    assert not _is_safe_sql("SELECT REPLACE(name, 'a', 'b') FROM t")


def test_dangerous_statements_rejected():
    for q in ("DELETE FROM t", "DROP TABLE t", "UPDATE t SET a = 1",
              "INSERT INTO t VALUES (1)", "PRAGMA journal_mode = wal",
              "CREATE TABLE x (a)", "ATTACH 'other.db' AS o"):
        assert not _is_safe_sql(q), q


# ── сквозная проверка через run_sql ────────────────────────────
@pytest.fixture
def db(tmp_path):
    path = tmp_path / "t.db"
    with contextlib.closing(sqlite3.connect(str(path))) as conn:
        conn.execute("CREATE TABLE t (id INTEGER, name TEXT)")
        conn.execute("INSERT INTO t VALUES (1, 'a'), (2, 'b')")
        conn.commit()
    return path


def test_run_sql_with_select_ok(db):
    r = run_sql(str(db), "WITH x AS (SELECT id FROM t) SELECT id FROM x")
    assert r["rows"] == [{"id": 1}, {"id": 2}]


def test_run_sql_with_delete_rejected_data_intact(db):
    with pytest.raises(DataError):
        run_sql(str(db), "WITH x AS (SELECT 1) DELETE FROM t")
    assert run_sql(str(db), "SELECT COUNT(*) AS n FROM t")["rows"][0]["n"] == 2


def test_run_sql_rewrites_rejected(db):
    for q in ("DELETE FROM t", "DROP TABLE t", "UPDATE t SET name = 'x'",
              "INSERT INTO t VALUES (3, 'c')", "PRAGMA table_info(t)"):
        with pytest.raises(DataError):
            run_sql(str(db), q)


def test_run_sql_select_with_delete_literal(db):
    r = run_sql(str(db), "SELECT 'delete from t' AS note")
    assert r["rows"] == [{"note": "delete from t"}]
