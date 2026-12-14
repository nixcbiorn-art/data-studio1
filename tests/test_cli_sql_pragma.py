"""Клик SQL-консоли не разрешает PRAGMA (дефект п.5).

Инвариант «только чтение» должен описываться ОДНАЖДЫ. Web-консоль
(`redcat/data/do_sql.py`) считает `pragma` запрещённым словом, а CLI
(`redcat/tools/sql.py`) разрешал его как отдельное утверждение: одна и та же
команда в одном месте studio работала, в другом — нет, и по текстовке было
непонятно, какое из двух и есть правило. Записи CLI всё равно не дает режим
mode=ro, но путающееся наполовину разрешённое слово убрано: обоим путям
разрешены только SELECT / WITH.
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.tools import sql as cli


@pytest.fixture()
def conn(tmp_path):
    path = tmp_path / "t.db"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE offers (price TEXT)")
    c.execute("INSERT INTO offers VALUES ('12 000 000')")
    c.commit()
    c.row_factory = sqlite3.Row
    yield c
    c.close()


def test_cli_refuses_pragma(conn, capsys):
    """PRAGMA в CLI отклоняется с внятным текстом, а не выполняется."""
    cli.run_one(conn, "PRAGMA table_info(offers)")
    out = capsys.readouterr().out
    assert "Разрешены только" in out, out
    assert "PRAGMA" not in out.replace("Разрешены только SELECT / WITH", ""), \
        f"PRAGMA не должен упоминаться как разрешённый: {out}"
    # и действительно ничего не вернулось: таблица schema_info не напечатана
    assert "строк" not in out, out


@pytest.mark.parametrize("statement", [
    "pragma journal_mode",
    "PRAGMA user_version = 7",
    "  pragma foreign_keys",
])
def test_pragma_in_any_case_or_indent_is_refused(conn, capsys, statement):
    cli.run_one(conn, statement)
    out = capsys.readouterr().out
    assert "Разрешены только SELECT / WITH" in out, out


def test_select_and_with_still_work(conn, capsys):
    """Чтение не пострадало: SELECT и WITH остаются рабочими."""
    cli.run_one(conn, "SELECT price FROM offers")
    out = capsys.readouterr().out
    assert "12 000 000" in out and "1 строк" in out, out
    cli.run_one(conn, "WITH x AS (SELECT 1 AS n) SELECT n FROM x")
    out = capsys.readouterr().out
    assert "Разрешены только" not in out, out


@pytest.mark.parametrize("statement", [
    "DELETE FROM offers", "UPDATE offers SET price = '0'",
    "DROP TABLE offers", "VACUUM",
])
def test_write_commands_still_refused(conn, capsys, statement):
    cli.run_one(conn, statement)
    assert "Разрешены только SELECT / WITH" in capsys.readouterr().out
    assert conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0] == 1


def test_cli_and_web_console_agree_on_pragma():
    """Оба пути описывают инвариант одинаково — pragma запрещён везде."""
    from redcat.data.do_sql import _is_safe_sql
    assert not _is_safe_sql("PRAGMA table_info(offers)")
