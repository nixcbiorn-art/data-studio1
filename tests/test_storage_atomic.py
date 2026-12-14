"""Атомарность перезаписи и уникальность истории в storage (п.3b, 6b).

write_sqlite с if_exists="replace" обязан быть одной транзакцией: сбой на
второй таблице не должен оставлять базу в половинчатом состоянии.
record_history обязан иметь уникальный ключ (source, record_id, run_id,
field): без него дозапись того же run_id множит строки и ломает анализ
«застывших значений» в anomalies.py.
"""
import contextlib
import gc
import os
import sqlite3
import sys
import warnings

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.data import storage


def _rows(db, table):
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        return conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()


def test_write_sqlite_replaces_content(tmp_path):
    db = tmp_path / "data.db"
    storage.write_sqlite(db, {"a": [{"x": 1}], "b": [{"y": 2}]})
    assert _rows(db, "a") == [(1,)]
    storage.write_sqlite(db, {"a": [{"x": 5}], "b": [{"y": 6}]})
    assert _rows(db, "a") == [(5,)]
    assert _rows(db, "b") == [(6,)]


def test_write_sqlite_atomic_on_failure(tmp_path, monkeypatch):
    db = tmp_path / "data.db"
    storage.write_sqlite(db, {"a": [{"x": 1}], "b": [{"y": 2}]})

    orig = pd.DataFrame.to_sql

    def boom(self, name, con, **kw):
        if name == "b":
            raise RuntimeError("имитация сбоя после первой таблицы")
        return orig(self, name, con, **kw)

    monkeypatch.setattr(pd.DataFrame, "to_sql", boom)
    with pytest.raises(RuntimeError):
        storage.write_sqlite(db, {"a": [{"x": 99}], "b": [{"y": 98}]})

    # откат: ни «a» не переписана новыми данными, ни «b» не потеряна
    assert _rows(db, "a") == [(1,)], "частично переписанная база — транзакция не атомарна"
    assert _rows(db, "b") == [(2,)]


def test_write_sqlite_survives_concurrent_reader(tmp_path):
    """COMMIT не падает с «database is locked», пока живой читатель держит транзакцию.

    Имитация studio.py, открытого во время прогона: читающее соединение
    начало транзакцию и держит снапшот. В rollback-журнале такой читатель
    блокирует EXCLUSIVE, нужный нашему COMMIT, — и весь прогон сбора
    терялся на этапе сохранения. WAL убирает конфликт читатель/писатель.
    """
    db = tmp_path / "data.db"
    storage.write_sqlite(db, {"a": [{"x": 1}]})

    reader = sqlite3.connect(str(db), timeout=60)
    try:
        reader.execute("BEGIN")
        assert reader.execute("SELECT x FROM a").fetchall() == [(1,)]

        storage.write_sqlite(db, {"a": [{"x": 2}], "b": [{"y": 3}]})
    finally:
        reader.execute("ROLLBACK")
        reader.close()

    assert _rows(db, "a") == [(2,)]
    assert _rows(db, "b") == [(3,)]
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal", f"ожидали WAL, а стоит {mode!r}"


def test_record_history_idempotent_per_run(tmp_path):
    db = tmp_path / "stats.db"
    rows = [{"id": "1", "price": 100}, {"id": "2", "price": 200}]
    storage.append_record_history(db, "apartments", 7, rows,
                                  "id", ["price"], "2026-10-01T00:00:00")
    # повторная дозапись того же run_id: строки обновляются, а не множатся
    again = [{"id": "1", "price": 111}, {"id": "2", "price": 200}]
    storage.append_record_history(db, "apartments", 7, again,
                                  "id", ["price"], "2026-10-01T00:05:00")
    got = {(r[1], r[2], r[4], r[5]) for r in _rows(db, "record_history")}
    assert got == {("1", 7, "price", 111.0), ("2", 7, "price", 200.0)}


def test_record_history_migrates_old_duplicates(tmp_path):
    db = tmp_path / "stats.db"
    # «старая» база: таблица без уникального индекса и с дублями одного run
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("""
            CREATE TABLE record_history (
                source TEXT, record_id TEXT, run_id INTEGER, ts TEXT,
                field TEXT, value REAL
            )""")
        conn.executemany(
            "INSERT INTO record_history VALUES (?,?,?,?,?,?)",
            [("apartments", "1", 7, "t", "price", v) for v in (100.0, 101.0)])
        conn.commit()
    storage.append_record_history(db, "apartments", 8,
                                  [{"id": "1", "price": 120}],
                                  "id", ["price"], "t2")
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        run7 = conn.execute(
            "SELECT value FROM record_history WHERE run_id = 7").fetchall()
        uq = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = 'uq_rh'").fetchone()[0]
    assert len(run7) == 1, "миграция не схлопнула старые дубли"
    assert run7[0][0] == 101.0      # оставлена самая свежая строка
    assert uq == 1, "уникальный индекс не создан"


@pytest.mark.parametrize("call", [
    lambda db: storage.write_sqlite(db, {"a": [{"x": 1}]}),
    lambda db: storage.init_anomalies(db),
    lambda db: storage.save_anomalies(db, 1, [{"source": "s", "kind": "k",
                                               "severity": "info"}], "t"),
    lambda db: storage.load_anomaly_counts(db),
    lambda db: storage.append_record_history(db, "s", 1, [{"id": "1", "v": 2}],
                                             "id", ["v"], "t"),
    lambda db: storage.prune_record_history(db),
])
def test_connections_are_closed(tmp_path, call):
    """п.3a: with sqlite3.connect(...) не закрывает соединение — теперь closing.

    ResourceWarning при сборке мусора — единственный способ поймать утечку
    без монокейсов: поднимаем её из предупреждения в ошибку.
    """
    db = tmp_path / "conn.db"
    with warnings.catch_warnings():
        warnings.simplefilter("error", ResourceWarning)
        call(db)
        gc.collect()
