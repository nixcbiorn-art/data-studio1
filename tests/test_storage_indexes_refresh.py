"""Индексы storage должны переписываться вместе с таблицей.

20.10.2026 на живом снимке `idx_apartments_developer_name` разошёлся с
таблицей (прерванный прогон оставил недостроенный индекс):
`PRAGMA integrity_check` сыпал «row N missing from index», покрывающий
`SELECT COUNT(*) ... WHERE developer_name != ''` прочитал старый индекс и
рапортовал 255 797 заполненных застройщика при полностью пустой колонке, а
первый же UPDATE умер с «database disk image is malformed». Правая панель
студии читала именно эти счётчики.

`CREATE INDEX IF NOT EXISTS` такой индекс оставляет навсегда — он же «уже
есть». Теперь перед построением индекс снимается, поэтому каждое сохранение
перестраивает его по свежему содержимому таблицы.
"""
import contextlib
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.data import storage


def _apartments(n, developer=None):
    return [{"housing_complex_id": f"hc-{i}", "developer_name": developer}
            for i in range(n)]


@pytest.fixture
def db(tmp_path):
    return tmp_path / "indexes.db"


def test_indexes_are_dropped_and_rebuilt_on_every_write(db):
    """Счётчик по индексу и по таблице обязан совпадать после любого прогона."""
    storage.write_sqlite(db, {"apartments": _apartments(40, "Точно")})
    # второй прогон: шлюзовые лоты приходят без застройщика — колонка пустая
    storage.write_sqlite(db, {"apartments": _apartments(12)})

    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("PRAGMA busy_timeout=30000")
        by_index = conn.execute(
            "SELECT COUNT(*) FROM apartments"
            " WHERE developer_name IS NOT NULL").fetchone()[0]
        by_scan = conn.execute(
            "SELECT COUNT(*) FROM apartments NOT INDEXED"
            " WHERE developer_name IS NOT NULL").fetchone()[0]
        assert by_index == by_scan == 0, (
            f"индексы расходятся с таблицей: по индексу {by_index}, "
            f"сканом {by_scan} — читатель видит данные прошлого прогона")
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_index_survives_replaced_column_and_covers_new_rows(db):
    """Индекс не только не врёт — он остаётся и работает на новой таблице."""
    storage.write_sqlite(db, {"apartments": _apartments(5)})
    storage.write_sqlite(db, {"apartments": _apartments(500, "Неометрия")})
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        names = {r[1] for r in conn.execute("PRAGMA index_list('apartments')")}
        assert {"idx_apartments_developer_name",
                "idx_apartments_housing_complex_id"} <= names
        assert conn.execute(
            "SELECT COUNT(*) FROM apartments"
            " WHERE developer_name = 'Неометрия'").fetchone()[0] == 500


def test_missing_column_does_not_break_the_run(db):
    """Колонки может не быть (лента шлюза богаче/беднее портала) — индекс просто не создаётся."""
    storage.write_sqlite(db, {"apartments": [{"id": "1"}, {"id": "2"}]})
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM apartments").fetchone()[0] == 2
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
