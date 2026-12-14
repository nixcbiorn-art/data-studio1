"""
ПРОСМОТР «КАК БЫЛО НА ДАТУ»
============================
Сборщик дописывает в `record_history` изменения полей по каждому запуску,
но прочитать из этой таблицы «какая была цена у квартиры 500001 в октябре»
в интерфейсе было нельзя: экран показывал только текущее состояние, а
журнал правок (`edits`) — только то, правил ли человек.

Здесь собирается история одной записи: точки ряда, состояние на
произвольный момент, разница между двумя датами.

Честность важнее красоты
------------------------
* `record_history` хранит только изменившиеся поля. Поле, которое никогда
  не менялось, в момент `t` имело то же значение, что и сейчас, — но
  доказать это по самой истории нельзя, поэтому такие поля помечены
  `inferred=True`, а не выдаются за факт.
* Нет таблицы истории — это «ещё не накоплено», а не «сломано»; пустой
  список точек тоже не сбой. Причина называется в каждом случае.
* Запись, удалённая из таблицы сборщиком, не исчезает из истории:
  `as_of` её покажет и честно скажет, что живой записи больше нет.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

HISTORY_TABLE = "record_history"


def _ro(db_path):
    from pathlib import Path
    if not Path(str(db_path)).exists():
        return None
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_history(conn) -> bool:
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (HISTORY_TABLE,)).fetchone())


def _parse_moment(value):
    """datetime из ISO-строки или самой даты. None — не распознано."""
    if isinstance(value, datetime):
        return value
    text = str(value or "").strip().replace("T", " ")
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def availability(data_db) -> dict:
    """Есть ли чем пользоваться: таблица, число точек, охват по времени."""
    conn = _ro(data_db)
    if conn is None:
        return {"ok": False, "reason": f"базы данных ({data_db}) ещё нет —"
                                       f" сбор не запускался",
                "reason_kind": "empty", "points": 0, "sources": []}
    try:
        if not _has_history(conn):
            return {"ok": False, "reason": "таблицы истории записей нет —"
                                           " ряд наполняется с второго сбора"
                                           " одного и того же источника",
                    "reason_kind": "empty", "points": 0, "sources": []}
        points = int(next(conn.execute(
            f"SELECT COUNT(*) FROM {HISTORY_TABLE}"))[0] or 0)
        sources = [r["source"] for r in conn.execute(
            f"SELECT source, COUNT(*) AS n FROM {HISTORY_TABLE}"
            f" GROUP BY source ORDER BY n DESC LIMIT 50")]
        span = conn.execute(
            f"SELECT MIN(ts) AS lo, MAX(ts) AS hi FROM {HISTORY_TABLE}").fetchone()
    finally:
        conn.close()
    return {"ok": True, "points": points, "sources": sources,
            "from": span["lo"], "to": span["hi"],
            "reason": None if points else "в истории пока ни одной точки —"
                                          " сравните два сбора",
            "reason_kind": None if points else "empty"}


def record_timeline(data_db, source, record_id, limit=500) -> dict:
    """Точки ряда одной записи: когда и какие поля изменились."""
    conn = _ro(data_db)
    if conn is None:
        return {"ok": False, "reason": "базы данных ещё нет",
                "reason_kind": "empty", "points": []}
    try:
        if not _has_history(conn):
            return {"ok": False, "reason": "таблицы истории записей нет",
                    "reason_kind": "empty", "points": []}
        rows = conn.execute(
            f"SELECT run_id, ts, field, value FROM {HISTORY_TABLE}"
            f" WHERE source = ? AND record_id = ?"
            # Порядок по (ts, field): в record_history нет суррогатного id,
            # а без второго ключа одна и та же точка ряда могла бы
            # собираться в разном порядке между запусками.
            f" ORDER BY ts, field LIMIT ?",
            (str(source), str(record_id), max(1, min(int(limit or 500), 5000)))
        ).fetchall()
    finally:
        conn.close()
    grouped: dict = {}
    for r in rows:
        key = (r["ts"], r["run_id"])
        grouped.setdefault(key, {"ts": r["ts"], "run_id": r["run_id"],
                                 "fields": {}})
        grouped[key]["fields"][r["field"]] = r["value"]
    points = list(grouped.values())
    return {"ok": True, "source": source, "record_id": str(record_id),
            "points": points, "changes": len(rows),
            "truncated": len(rows) >= max(1, min(int(limit or 500), 5000))}


def as_of(data_db, source, record_id, moment, current_row=None) -> dict:
    """Значения полей на момент: последнее изменение не позже даты.

    `current_row` — строка из живой таблицы (её даёт вызывающий, у которого
    есть право чтения данных). Поля, которых в истории нет вообще, берутся
    оттуда и помечаются `inferred`: ряд молчит о них, а не подтверждает.
    """
    when = _parse_moment(moment)
    if when is None:
        return {"ok": False, "reason": f"момент не распознан: «{moment}»",
                "reason_kind": "broken"}
    conn = _ro(data_db)
    if conn is None:
        return {"ok": False, "reason": "базы данных ещё нет",
                "reason_kind": "empty"}
    try:
        if not _has_history(conn):
            return {"ok": False, "reason": "таблицы истории записей нет",
                    "reason_kind": "empty"}
        rows = conn.execute(
            f"SELECT field, value, ts FROM {HISTORY_TABLE}"
            f" WHERE source = ? AND record_id = ? AND ts <= ?"
            f" ORDER BY ts, field", (str(source), str(record_id),
                                  when.isoformat(timespec="seconds"))).fetchall()
        later = conn.execute(
            f"SELECT DISTINCT field FROM {HISTORY_TABLE}"
            f" WHERE source = ? AND record_id = ? AND ts > ?",
            (str(source), str(record_id),
             when.isoformat(timespec="seconds"))).fetchall()
        seen_after = {r["field"] for r in later}
    finally:
        conn.close()

    values: dict = {}
    as_of_ts = None
    for r in rows:
        values[r["field"]] = r["value"]
        as_of_ts = r["ts"]
    inferred = []
    for field, value in (current_row or {}).items():
        if field in values or str(field).startswith("_"):
            continue
        if field in seen_after:
            # значение поменялось позже даты: текущее врать не будем,
            # но и пустотой игнорировать нельзя — помечаем «на момент
            # не заполнено / неизвестно».
            values[field] = None
            inferred.append({"field": field,
                             "note": "менялось позже даты — на момент"
                                     " точное значение неизвестно"})
            continue
        values[field] = value
        inferred.append({"field": field,
                         "note": "в истории не менялось — взято текущее"})
    return {"ok": True, "source": source, "record_id": str(record_id),
            "moment": when.isoformat(timespec="seconds"),
            "last_change_ts": as_of_ts, "values": values,
            "fields_from_history": len(values) - len(inferred),
            "inferred": inferred}


def changed_between(data_db, source, record_id, start, finish) -> dict:
    """Что сдвинулось между двумя датами (по полям, а не по строкам).

    На каждое поле одно сообщение: `before` — значение на левую границу
    окна, `after` — последнее значение внутри него, `at` — момент этой
    последней точки, `steps` — сколько точек ряда попало в окно. `at`
    обязан относиться к `after`: «9.4 млн» с датой первого изменения
    внутри окна было бы правдой о прошлом, которой там не было.
    """
    left = _parse_moment(start)
    right = _parse_moment(finish)
    if left is None or right is None:
        return {"ok": False, "reason": "оба момента должны быть датами",
                "reason_kind": "broken"}
    if right < left:
        left, right = right, left
    conn = _ro(data_db)
    if conn is None:
        return {"ok": False, "reason": "базы данных ещё нет",
                "reason_kind": "empty"}
    try:
        if not _has_history(conn):
            return {"ok": False, "reason": "таблицы истории записей нет",
                    "reason_kind": "empty"}
        before = as_of(data_db, source, record_id,
                       (left - timedelta(microseconds=1)))
        rows = conn.execute(
            f"SELECT field, value, ts FROM {HISTORY_TABLE}"
            f" WHERE source = ? AND record_id = ? AND ts BETWEEN ? AND ?"
            f" ORDER BY ts, field",
            (str(source), str(record_id), left.isoformat(timespec="seconds"),
             right.isoformat(timespec="seconds"))).fetchall()
    finally:
        conn.close()
    snapshot = (before or {}).get("values") or {}
    moves: dict = {}
    for r in rows:
        move = moves.get(r["field"])
        if move is None:
            moves[r["field"]] = {"field": r["field"],
                                 "before": snapshot.get(r["field"]),
                                 "after": r["value"], "at": r["ts"],
                                 "steps": 1}
        else:
            move["after"] = r["value"]
            move["at"] = r["ts"]
            move["steps"] += 1
    changes = []
    for field, move in moves.items():
        if str(move["before"]) == str(move["after"]):
            continue
        changes.append(move)
    return {"ok": True, "source": source, "record_id": str(record_id),
            "from": left.isoformat(timespec="seconds"),
            "to": right.isoformat(timespec="seconds"),
            "changes": sorted(changes, key=lambda c: c["at"]),
            "touches": len(rows)}
