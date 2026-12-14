# -*- coding: utf-8 -*-
"""test_block_handoff — передача данных между блоками конвейера.

Стыки, на которых проект уже терял прогон:

  collect/normalize → write_sqlite → dataops (читатель веб-студии)
      • пустой источник обязан убрать таблицу, иначе студия показывает
        строки там, где фид высох, а сравнение/crosscheck считают по старому;
      • COMMIT не должен падать «database is locked», пока веб-читатель держит
        транзакцию: в rollback-журнале читатель блокирует EXCLUSIVE, и целый
        прогон терялся на сохранении (реальный инцидент 2026-10-19);
      • если читатель не отпускает базу — транзакция сохранения повторяется,
        пока собранные данные ещё живут в памяти процесса;
      • list/dict-колонки после нормализации проходят через pandas — их
        приведение к тексту должно выживать в roundtrip.

  compare ↔ снапшоты: атомарная запись и спасение из .bak.
  scraper → run_stats → feed_health: форма метрик, которые читает планировщик
  и телеграм-дайджест.
  record_history → anomalies → счётчики: уникальный ключ (дозапись того же
  run_id не множит строки), усечение истории, доступность истории аномалий.

Тесты герметичны: только tmp_path, живые базы не читаются и не пишутся.
"""
from __future__ import annotations

import contextlib
import sqlite3
import threading
import time

from redcat.collection import scrape_snapshot
from redcat.data import dataops, run_stats, storage
from redcat.quality import anomalies as al, feed_health


def _spec(**kw):
    class S:
        key = "apt"
        title = "Apt"
        id_field = "id"
        name_field = "id"
        track_fields = ["price"]
        numeric_fields = ["price"]
    for k, v in kw.items():
        setattr(S, k, v)
    return S()


# ── collect/normalize → write_sqlite → dataops ─────────────────────────
def test_dry_source_table_is_dropped(tmp_path):
    """Высохший источник не должен оставлять призрачные строки в базе."""
    db = tmp_path / "data.db"
    storage.write_sqlite(db, {"a": [{"x": 1}], "b": [{"y": 2}]})
    storage.write_sqlite(db, {"a": [], "b": [{"y": 5}]})

    names = {t["name"] for t in dataops.list_tables(db)}
    assert "a" not in names, "пустой источник остался таблицей — веб врёт"
    with dataops.connect_ro(db) as conn:
        assert conn.execute("SELECT y FROM b").fetchone()[0] == 5


def test_tables_absent_from_payload_are_untouched(tmp_path):
    """--only не должен сносить таблицы, которых нет в текущем прогоне."""
    db = tmp_path / "data.db"
    storage.write_sqlite(db, {"a": [{"x": 1}], "keep_me": [{"z": 9}]})
    storage.write_sqlite(db, {"a": [{"x": 2}]})
    names = {t["name"] for t in dataops.list_tables(db)}
    assert "keep_me" in names


def test_commit_survives_live_reader(tmp_path):
    """COMMIT под активным читателем: WAL-прагма ретраится и побеждает.

    Ровно тот сценарий, что ронял прогон: студия открыта и читает базу, а
    сборщик пишет. Без переключения в WAL COMMIT ждёт 60 с и падает.
    """
    db = tmp_path / "data.db"
    with sqlite3.connect(db) as c:                      # стартуем в DELETE
        c.execute("CREATE TABLE t (x INTEGER)")
        c.execute("INSERT INTO t VALUES (1)")
        c.commit()
    with contextlib.closing(sqlite3.connect(str(db))) as probe:
        assert probe.execute("PRAGMA journal_mode").fetchone()[0] == "delete"

    reader = sqlite3.connect(str(db), timeout=60)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM t").fetchone()   # читатель внутри

    box = {"exc": None, "done": False}

    def writer():
        try:
            storage.write_sqlite(db, {"t": [{"x": 2}]})
        except BaseException as e:                        # noqa: BLE001
            box["exc"] = e
        box["done"] = True

    # sqlite-объект живёт в одном потоке: пишет отдельный поток, читателя из
    # основного отпускаем через ~2 с — как короткий веб-отчёт
    th = threading.Thread(target=writer, daemon=True)
    th.start()
    t0 = time.monotonic()
    deadline = t0 + 2.0
    while not box["done"] and time.monotonic() < deadline:
        time.sleep(0.05)
    reader.execute("COMMIT")
    reader.close()
    th.join(120)

    assert box["exc"] is None, f"запись под читателем упала: {box['exc']!r}"
    assert time.monotonic() - t0 < 30, "COMMIT ждал слишком долго"
    with contextlib.closing(sqlite3.connect(str(db))) as c:
        assert c.execute("SELECT x FROM t").fetchone()[0] == 2
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_list_dict_columns_survive_roundtrip(tmp_path):
    """Нормализация приносит list/dict — после pandas они читаются текстом."""
    db = tmp_path / "data.db"
    storage.write_sqlite(db, {"t": [{"x": [1, 2], "y": {"a": 1}, "z": 3},
                                    {"x": None, "y": "s", "z": 4}]})
    with dataops.connect_ro(db) as conn:
        rows = conn.execute("SELECT x, y, z FROM t ORDER BY z").fetchall()
    assert rows[0]["x"] == "[1, 2]" and rows[0]["y"] == "{'a': 1}"
    assert rows[1]["z"] == 4


# ── повтор сохранения, если базу держит читатель ────────────────────────
def _under_reader(tmp_path, monkeypatch, hold_s):
    """Пишет в отдельном потоке, пока основной держит read-транзакцию.

    journal_mode остаётся DELETE (прагме не дают окна), поэтому восстановление
    обязано быть именно ретраем транзакции, а не WAL.
    """
    db = tmp_path / "data.db"
    with contextlib.closing(sqlite3.connect(str(db))) as c:
        c.execute("CREATE TABLE t (x INTEGER)")
        c.execute("INSERT INTO t VALUES (1)")
        c.commit()
    monkeypatch.setattr(storage, "JOURNAL_SWITCH_ATTEMPTS", 1, raising=False)
    monkeypatch.setattr(storage, "JOURNAL_SWITCH_BUSY_MS", 50, raising=False)
    monkeypatch.setattr(storage, "LOCK_BUSY_MS", 300, raising=False)
    monkeypatch.setattr(storage, "SAVE_ATTEMPTS", 3, raising=False)
    monkeypatch.setattr(storage, "SAVE_RETRY_SLEEP", 0.2, raising=False)

    box = {"exc": None, "done": False, "spent": 0.0}

    def writer():
        t0 = time.monotonic()
        try:
            storage.write_sqlite(db, {"t": [{"x": 2}]})
        except BaseException as e:                        # noqa: BLE001
            box["exc"] = e
        box["spent"] = time.monotonic() - t0
        box["done"] = True

    reader = sqlite3.connect(str(db), timeout=30)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM t").fetchone()

    th = threading.Thread(target=writer, daemon=True)
    th.start()
    t0 = time.monotonic()
    while not box["done"] and (hold_s is None or time.monotonic() - t0 < hold_s):
        time.sleep(0.02)
    reader.execute("COMMIT")
    reader.close()
    th.join(60)
    return db, box


def test_save_retries_until_reader_releases(tmp_path, monkeypatch):
    """Читатель держит базу ~1 с, а окно ожидания — 0.3 с.

    Значит первая попытка (и вторая) обязаны сорваться, а прогон спастись
    на третьей: ровно то, чего не хватало, когда на сохранении умирал
    весь сбор.
    """
    db, box = _under_reader(tmp_path, monkeypatch, hold_s=1.0)
    assert box["exc"] is None, f"прогон потерян из-за занятой базы: {box['exc']!r}"
    assert box["spent"] >= 1.0, "COMMIT не ждал читателя — ретрай не проверялся"
    with contextlib.closing(sqlite3.connect(str(db))) as c:
        assert c.execute("SELECT x FROM t").fetchone()[0] == 2
        # восстановление не благодаря WAL: база так и осталась в DELETE
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_save_gives_up_loudly_and_keeps_old_data(tmp_path, monkeypatch):
    """Вечный читатель: после SAVE_ATTEMPTS ошибка наружу, база — прежняя."""
    db, box = _under_reader(tmp_path, monkeypatch, hold_s=None)
    assert isinstance(box["exc"], sqlite3.OperationalError), box["exc"]
    assert "locked" in str(box["exc"]).lower()
    with contextlib.closing(sqlite3.connect(str(db))) as c:
        assert c.execute("SELECT x FROM t").fetchone()[0] == 1, \
            "неудачное сохранение испортило прошлый снимок"


# ── compare ↔ снапшоты ─────────────────────────────────────────────────
def test_snapshot_roundtrip_and_bak_rescue(tmp_path, monkeypatch):
    monkeypatch.setattr(scrape_snapshot, "HISTORY_DIR", tmp_path)
    snap = {"1": {"id": "1", "price": 100}}
    snap2 = {"1": {"id": "1", "price": 110}}
    assert scrape_snapshot.save_snapshot("apt", snap) is True
    assert scrape_snapshot.save_snapshot("apt", snap2) is True   # snap → .bak
    assert scrape_snapshot.load_snapshot("apt") == snap2

    (tmp_path / "apt.json").write_text("{обрыв", encoding="utf-8")
    assert scrape_snapshot.load_snapshot("apt") == snap, \
        "битый основной файл не откатился на .bak"


def test_compare_reports_id_less_rows(tmp_path):
    """Строка без id не «новая запись», но видима: id_less обязан вернуться."""
    changes, snap, id_less = scrape_snapshot.compare_snapshots(
        {"1": {"id": "1", "price": 100}},
        [{"id": "1", "price": 120}, {"price": 1}], _spec())
    assert len(changes) == 1 and changes[0]["Поле"] == "price"
    assert id_less == 1 and set(snap) == {"1"}


# ── scraper → run_stats → feed_health ──────────────────────────────────
def test_run_history_feeds_feed_health(tmp_path):
    db = tmp_path / "run_stats.db"
    for i, n in enumerate([100, 90, 95], start=1):
        run_stats.save_run(db, {"rows_total": n, "apt_changes": 5,
                                "started_at": f"2026-10-1{i}T09:00:00",
                                "finished_at": f"2026-10-1{i}T10:00:00"})
    history = run_stats.load_history(db, limit=100)
    assert len(history) == 3
    states = feed_health.check(history)          # форма метрик пригодна фиду
    assert isinstance(states, (list, dict))


# ── record_history → anomalies → счётчики ──────────────────────────────
def test_record_history_unique_key_prune_and_counts(tmp_path):
    db = tmp_path / "stats.db"
    with contextlib.closing(sqlite3.connect(str(db))) as c:
        c.execute("CREATE TABLE record_history (source TEXT, record_id TEXT,"
                  " run_id INTEGER, ts TEXT, field TEXT, value REAL)")
    rows = [{"id": "1", "price": 100}, {"id": "2", "price": 200}]
    for run in (1, 2, 3):
        storage.append_record_history(db, "apt", run, rows, "id", ["price"],
                                      f"2026-10-1{run}T09:00:00")
    # повторная дозапись того же run_id не множит строки (уникальный ключ)
    storage.append_record_history(db, "apt", 3, rows, "id", ["price"], "x")
    with contextlib.closing(sqlite3.connect(str(db))) as c:
        assert c.execute("SELECT COUNT(*) FROM record_history").fetchone()[0] == 6

    storage.prune_record_history(db, keep_runs=2)
    with contextlib.closing(sqlite3.connect(str(db))) as c:
        left = [r[0] for r in c.execute(
            "SELECT DISTINCT run_id FROM record_history ORDER BY run_id")]
    assert left == [2, 3]

    assert al.detect_frozen_records(db, "apt", rows, _spec(),
                                    min_runs=2) == []

    storage.save_anomalies(db, 3, [{"source": "apt", "kind": "k",
                                    "severity": "info", "entity": "1",
                                    "metric": "m", "value": 1, "expected": 2,
                                    "deviation": 1, "message": "тест"}],
                           "2026-10-19T09:00:00")
    counts = storage.load_anomaly_counts(db)
    assert counts.get(3, {}).get("info") == 1
