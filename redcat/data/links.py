"""
ОБЪЯВЛЕННЫЕ СВЯЗИ МЕЖДУ ТАБЛИЦАМИ
==================================
Сборщик складывает источники в отдельные таблицы, и до этого модуля
соединить «квартиры» с «ЖК» можно было только руками в SQL-консоли:
`crosschecks.detect_relations` угадывал похожие поля, но угаданное нельзя
ни сохранить, ни переиспользовать.

Связь здесь — это имя + левая таблица/поле + правая таблица/поле. Дальше
модуль делает то, что человек сделал бы сам: проверяет, насколько связь
держится на данных (какая доля левых значений находится справа), каким
она получается по кардинальности, и какие значения остались сиротами.

Чего тут намеренно нет
----------------------
* Никаких FOREIGN KEY в базе сборщика — её пересоздают при каждом запуске,
  и объявленная связь жила бы до первого сбора.
* Никаких «умных» автодогадов: список связей — только то, что подтвердил
  пользователь.
* Правая сторона читается целиком с лимитом; если distinct-значений
  больше лимита, ответ честно помечен `partial=True`, а не выдаёт
  заниженный процент.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from redcat.data import studio_store as store

DISTINCT_LIMIT = 200_000
ORPHAN_SAMPLE = 50


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _quote(ident: str) -> str:
    return '"' + str(ident).replace('"', '""') + '"'


def save(db_path, name, left_source, left_field, right_source, right_field,
         note="") -> dict:
    """Создаёт или перезаписывает связь по имени (upsert)."""
    clean = (name or "").strip()
    if not clean:
        raise ValueError("Название связи не может быть пустым")
    sides = [(left_source, left_field), (right_source, right_field)]
    for source, field in sides:
        if not (source or "").strip() or not (field or "").strip():
            raise ValueError("Нужны обе стороны связи: таблица и поле")
    if (str(left_source).strip(), str(left_field).strip()) == \
            (str(right_source).strip(), str(right_field).strip()):
        raise ValueError("Связь не может указывать на саму себя")
    with store.connect(db_path) as conn:
        row = conn.execute("SELECT id FROM links WHERE name = ?",
                           (clean,)).fetchone()
        if row:
            conn.execute(
                "UPDATE links SET left_source=?, left_field=?, right_source=?,"
                " right_field=?, note=?, ts=? WHERE id=?",
                (str(left_source).strip(), str(left_field).strip(),
                 str(right_source).strip(), str(right_field).strip(),
                 note or "", _now(), row["id"]))
            lid, created = int(row["id"]), False
        else:
            lid = int(conn.execute(
                "INSERT INTO links (name, left_source, left_field,"
                " right_source, right_field, note, ts) VALUES (?,?,?,?,?,?,?)",
                (clean, str(left_source).strip(), str(left_field).strip(),
                 str(right_source).strip(), str(right_field).strip(),
                 note or "", _now())).lastrowid)
            created = True
        conn.commit()
    return {"id": lid, "name": clean, "created": created}


def list_links(db_path, source=None) -> list:
    sql = ("SELECT id, name, left_source, left_field, right_source,"
           " right_field, note, ts FROM links")
    args: tuple = ()
    if source:
        sql += " WHERE left_source = ? OR right_source = ?"
        args = (source, source)
    sql += " ORDER BY name COLLATE NOCASE"
    with store.connect(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def get(db_path, link_id) -> dict | None:
    with store.connect(db_path) as conn:
        row = conn.execute(
            "SELECT id, name, left_source, left_field, right_source,"
            " right_field, note, ts FROM links WHERE id = ?",
            (int(link_id),)).fetchone()
        return dict(row) if row else None


def delete(db_path, link_id) -> int:
    with store.connect(db_path) as conn:
        cur = conn.execute("DELETE FROM links WHERE id = ?", (int(link_id),))
        conn.commit()
        return cur.rowcount


def _ro(db_path):
    from pathlib import Path
    if not Path(str(db_path)).exists():
        return None
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn, table) -> bool:
    if conn is None:
        return False
    return bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (str(table),)).fetchone())


def _has_field(conn, table, field) -> bool:
    if not _table_exists(conn, table):
        return False
    return any(r["name"] == str(field) for r in
               conn.execute(f"PRAGMA table_info({_quote(table)})"))


def _has(conn, table, field) -> bool:
    """И таблица, и поле на месте — для путей, где различать нечего."""
    return _table_exists(conn, table) and _has_field(conn, table, field)


def _distinct(conn, table, field, limit) -> tuple:
    """(множество значений, было ли обрезано). NULL и пустые строки не входят.

    Про обрезку спрашиваем длиной списка, а не `fetchone()` после цикла:
    курсор после обхода уже пуст, и «обрезано» никогда не стало бы истиной.
    """
    rows = conn.execute(
        f"SELECT DISTINCT {_quote(field)} AS v FROM {_quote(table)}"
        f" WHERE {_quote(field)} IS NOT NULL"
        f" AND TRIM(CAST({_quote(field)} AS TEXT)) <> ''"
        f" LIMIT ?", (limit + 1,)).fetchall()
    values = {str(r["v"]) for r in rows[:limit]}
    return values, len(rows) > limit


def _value_counts(conn, table, field, limit) -> tuple:
    """({значение: сколько раз}, обрезано ли) — для кардинальности."""
    rows = conn.execute(
        f"SELECT CAST({_quote(field)} AS TEXT) AS v, COUNT(*) AS c"
        f" FROM {_quote(table)} WHERE {_quote(field)} IS NOT NULL"
        f" GROUP BY v ORDER BY c DESC LIMIT ?", (limit + 1,)).fetchall()
    return {r["v"]: int(r["c"]) for r in rows[:limit]}, len(rows) > limit


def measure(left_db, left_table, left_field, right_db, right_table,
            right_field, distinct_limit=DISTINCT_LIMIT) -> dict:
    """Насколько пара «поле слева — поле справа» держится на данных.

    Те же числа, что отдаёт `check`, только без ссылки на объявленную связь:
    кандидатам в связи ещё нечем быть объявленными, а считать их надо ровно
    так же, и вторая копия арифметики разъехалась бы раньше, чем её кто-нибудь
    заметил.

    Процент считается по строкам левой таблицы, а не по distinct-значениям:
    «в 40% квартир ЖК не найден в справочнике» — это про строки, и именно
    столько строк придётся чинить.
    """
    left_conn = _ro(left_db)
    right_conn = _ro(right_db)
    if left_conn is None or right_conn is None:
        missing = left_table if left_conn is None else right_table
        return {"ok": False,
                "reason": f"базы с таблицей «{missing}» ещё нет —"
                          f" источник не собран",
                "reason_kind": "empty"}
    try:
        for db_conn, table, field in ((left_conn, left_table, left_field),
                                      (right_conn, right_table, right_field)):
            if not _table_exists(db_conn, table):
                return {"ok": False,
                        "reason": f"таблицы «{table}» в базе нет — источник"
                                  f" ещё не собран",
                        "reason_kind": "empty"}
            if not _has_field(db_conn, table, field):
                return {"ok": False,
                        "reason": f"поля «{field}» в таблице «{table}» нет",
                        "reason_kind": "broken"}
        total_left = int(next(left_conn.execute(
            f"SELECT COUNT(*) FROM {_quote(left_table)}"))[0] or 0)
        empty_left = int(next(left_conn.execute(
            f"SELECT COUNT(*) FROM {_quote(left_table)}"
            f" WHERE {_quote(left_field)} IS NULL"
            f" OR TRIM(CAST({_quote(left_field)} AS TEXT)) = ''"))[0] or 0)
        right_values, right_partial = _distinct(
            right_conn, right_table, right_field, distinct_limit)
        total_right = int(next(right_conn.execute(
            f"SELECT COUNT(*) FROM {_quote(right_table)}"))[0] or 0)
        right_counts, _ = _value_counts(
            right_conn, right_table, right_field, distinct_limit)
        left_counts, left_partial = _value_counts(
            left_conn, left_table, left_field, distinct_limit)
    finally:
        left_conn.close()
        right_conn.close()

    matched_rows = sum(c for v, c in left_counts.items() if v in right_values)
    filled = max(0, total_left - empty_left)
    orphans = sorted((v for v in left_counts if v not in right_values),
                     key=lambda v: -left_counts[v])
    # Кардинальность считается по тому, что человек увидит на экране:
    # сколько строк правой таблицы приносит ОДНО левое значение
    # (max_matches) и сколько раз одно значение повторяется слева (left_dup).
    # Считать её по «есть ли дубликаты справа» — частая ошибка: дубликаты
    # справа означают «многие слева», а не «многие справа».
    max_matches = max((right_counts.get(v, 0) for v in left_counts), default=0)
    left_dup = max(left_counts.values(), default=0)
    if filled == 0:
        cardinality = "нет_данных"
    elif max_matches > 1 and left_dup > 1:
        cardinality = "многие-ко-многим"
    elif max_matches > 1:
        cardinality = "один-ко-многим"
    elif left_dup > 1:
        cardinality = "многие-к-одному"
    else:
        cardinality = "один-к-одному"
    notes = []
    if right_partial:
        notes.append(f"правая сторона обрезана лимитом {distinct_limit}"
                     f" distinct-значений — процент занижен")
    if left_partial:
        notes.append(f"левых distinct-значений больше {distinct_limit} —"
                     f" считались самые частые, сироты недопоказаны")
    if empty_left:
        notes.append(f"в {empty_left} строках левое поле пустое — они не"
                     f" считаются сиротами, их надо заполнять")
    return {
        "ok": True,
        "left": {"source": left_table, "field": left_field,
                 "rows": total_left, "distinct": len(left_counts)},
        "right": {"source": right_table, "field": right_field,
                  "rows": total_right, "distinct": len(right_values)},
        "rows_total": total_left, "rows_filled": filled, "rows_empty": empty_left,
        "rows_matched": matched_rows, "rows_orphan": filled - matched_rows,
        "match_rate": round(100.0 * matched_rows / filled, 1) if filled else None,
        "orphan_samples": orphans[:ORPHAN_SAMPLE],
        "orphans_truncated": len(orphans) > ORPHAN_SAMPLE,
        "cardinality": cardinality,
        "max_matches_per_left": max_matches,
        "left_repeats": left_dup,
        "partial": bool(right_partial or left_partial),
        "notes": notes,
    }


def check(db_path, link_id, left_db, right_db, distinct_limit=DISTINCT_LIMIT) -> dict:
    """Насколько объявленная связь держится на данных прямо сейчас."""
    link = get(db_path, link_id)
    if link is None:
        return {"ok": False, "reason": "связь не найдена",
                "reason_kind": "broken"}
    got = measure(left_db, link["left_source"], link["left_field"],
                  right_db, link["right_source"], link["right_field"],
                  distinct_limit=distinct_limit)
    got["name"] = link["name"]
    return got


def linked_rows(db_path, link_id, value, left_db, right_db,
                page_size=100) -> dict:
    """Записи правой таблицы по значению левого ключа (переход «в одну сторону»)."""
    link = get(db_path, link_id)
    if link is None:
        return {"ok": False, "reason": "связь не найдена",
                "reason_kind": "broken"}
    conn = _ro(right_db)
    if conn is None:
        return {"ok": False, "name": link["name"],
                "reason": f"базы с таблицей «{link['right_source']}» ещё нет",
                "reason_kind": "empty"}
    try:
        if not _has(conn, link["right_source"], link["right_field"]):
            return {"ok": False, "name": link["name"],
                    "reason": f"поля «{link['right_field']}» в таблице"
                              f" «{link['right_source']}» нет",
                    "reason_kind": "broken"}
        limit = max(1, min(int(page_size or 100), 1000))
        cols = [r["name"] for r in conn.execute(
            f"PRAGMA table_info({_quote(link['right_source'])})")]
        marks = ", ".join(_quote(c) for c in cols)
        found = [dict(r) for r in conn.execute(
            f"SELECT {marks} FROM {_quote(link['right_source'])}"
            f" WHERE CAST({_quote(link['right_field'])} AS TEXT) = ?"
            f" LIMIT ?", (str(value), limit + 1))]
        truncated = len(found) > limit
    finally:
        conn.close()
    return {"ok": True, "name": link["name"], "value": str(value),
            "columns": cols, "rows": found[:limit],
            "truncated": truncated, "total_at_least": len(found)}
