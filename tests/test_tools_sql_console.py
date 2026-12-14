"""Консоль `python -m redcat.tools.sql` не имеет права обрезать молча.

Запрос выполняется через fetchmany(max_rows) — по умолчанию 200 строк, — а
печаталось под таблицей «(200 строк)», как будто это и есть размер ответа.
Первый же «SELECT * FROM apartments WHERE ...» на collection больше 200
выглядел как «в базе ровно 200 квартир», и по этой цифре строили отчёты.
Ни флага, ни лимита из командной строки не было: результат нельзя было ни
досмотреть, ни попросить целиком.

Проверяемое поведение: обрезка названа словами, целый результат не помечается
обрезанным, а лимит поднимается флагом `--max-rows`.
"""
import sqlite3

import pytest

from redcat.tools import sql as toolsql


@pytest.fixture()
def db(tmp_path):
    p = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE apartments (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO apartments (id, name) VALUES (?, ?)",
                     [(i, f"А{i}") for i in range(1, 251)])
    conn.commit()
    conn.close()
    return p


def _run_ro(db):
    return toolsql.open_ro(db)


def test_truncation_is_named(capsys, db):
    conn = _run_ro(db)
    toolsql.run_one(conn, "SELECT * FROM apartments", max_rows=200)
    out = capsys.readouterr().out
    assert "обрез" in out.lower(), out[-400:]
    assert "200" in out, out[-400:]


def test_whole_result_is_not_marked_truncated(capsys, db):
    conn = _run_ro(db)
    toolsql.run_one(conn, "SELECT * FROM apartments LIMIT 5", max_rows=200)
    out = capsys.readouterr().out
    assert "обрез" not in out.lower(), out
    assert "(5 строк)" in out, out


def test_max_rows_flag_from_cli(capsys, db):
    """Лимит должен подниматься из командной строки, а не только в коде."""
    rc = toolsql.main(["--db", str(db), "--max-rows", "300",
                       "SELECT * FROM apartments"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "обрез" not in out.lower(), out[-300:]
    assert "(250 строк)" in out, out[-300:]


def test_write_attempt_is_refused_by_the_ro_connection(capsys, db):
    """Инвариант «только чтение»: UPDATE из консоли не проходит."""
    conn = _run_ro(db)
    toolsql.run_one(conn, "UPDATE apartments SET name = 'х' WHERE id = 1")
    out = capsys.readouterr().out
    assert "SELECT" in out, out
    conn.close()
    check = sqlite3.connect(db)
    assert check.execute(
        "SELECT name FROM apartments WHERE id = 1").fetchone()[0] == "А1"
    check.close()


def test_statement_prefix_uses_word_boundary(capsys, db):
    """«selection FROM t» — не SELECT: префикс проверяется по слову."""
    conn = _run_ro(db)
    toolsql.run_one(conn, "selection 1")
    out = capsys.readouterr().out
    assert "Разрешены только" in out, out
