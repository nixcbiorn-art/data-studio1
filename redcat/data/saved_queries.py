"""
СОХРАНЁННЫЕ SQL-ЗАПРОСЫ
========================
SQL-консоль в студии всегда была «одноразовой»: текст запроса жил в поле
ввода и пропадал при перезагрузке. Повторять каждый понедельник один и тот
же запрос про цену за м² — значит либо держать его в блокноте, либо
забыть. Здесь запросы становятся объектом: имя, база, текст, счётчик
запусков.

Границы
-------
* Хранение — только studio.db (слой пользователя), сами собранные базы не
  трогаются никогда.
* Текст запроса проверяется тем же guard-ом, что и выполнение
  (`do_sql.sql_reject_reason`), — сохранить нельзя то, что нельзя
  выполнить. Иначе список начал бы врать: «запрошено 5, выполнить можно
  3».
* Удаление запроса недакстроктивно для данных: уходит только запись
  пользователя.
"""

from __future__ import annotations

from datetime import datetime

from redcat.data import studio_store as store


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def save(db_path, name, db_key, sql, note="") -> dict:
    """Создаёт или перезаписывает запрос по имени (upsert).

    Имя уникально: `list_queries` отдаёт их в ссылки вида
    `#/sql/<id>`, и два одинаковых имени сделали бы ссылку неоднозначной.
    Перезапись по тому же имени — осознанный «обновить запрос», а не
    дубликат.
    """
    clean = (name or "").strip()
    if not clean:
        raise ValueError("Название запроса не может быть пустым")
    from redcat.data import do_sql
    reason = do_sql.sql_reject_reason(sql)
    if reason:
        raise ValueError(reason)
    text = (sql or "").strip().rstrip(";").strip()
    with store.connect(db_path) as conn:
        row = conn.execute(
            "SELECT id FROM saved_queries WHERE name = ?", (clean,)).fetchone()
        if row:
            conn.execute(
                "UPDATE saved_queries SET db = ?, sql = ?, note = ?, ts = ?"
                " WHERE id = ?",
                (db_key, text, note or "", _now(), row["id"]))
            qid = int(row["id"])
            created = False
        else:
            cur = conn.execute(
                "INSERT INTO saved_queries (name, db, sql, note, ts)"
                " VALUES (?,?,?,?,?)",
                (clean, db_key, text, note or "", _now()))
            qid = int(cur.lastrowid)
            created = True
        conn.commit()
    return {"id": qid, "name": clean, "created": created}


def list_queries(db_path, db_key=None) -> list:
    sql = ("SELECT id, name, db, sql, note, ts, last_run, runs"
           " FROM saved_queries")
    args: tuple = ()
    if db_key:
        sql += " WHERE db = ?"
        args = (db_key,)
    sql += " ORDER BY name COLLATE NOCASE"
    with store.connect(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def get(db_path, query_id) -> dict | None:
    with store.connect(db_path) as conn:
        row = conn.execute(
            "SELECT id, name, db, sql, note, ts, last_run, runs"
            " FROM saved_queries WHERE id = ?", (int(query_id),)).fetchone()
        return dict(row) if row else None


def rename(db_path, query_id, new_name) -> dict:
    clean = (new_name or "").strip()
    if not clean:
        raise ValueError("Название запроса не может быть пустым")
    with store.connect(db_path) as conn:
        row = conn.execute("SELECT id FROM saved_queries WHERE id = ?",
                           (int(query_id),)).fetchone()
        if row is None:
            raise ValueError("Запрос не найден")
        clash = conn.execute(
            "SELECT id FROM saved_queries WHERE name = ? AND id <> ?",
            (clean, int(query_id))).fetchone()
        if clash:
            raise ValueError(f"Запрос с именем «{clean}» уже есть")
        conn.execute("UPDATE saved_queries SET name = ? WHERE id = ?",
                     (clean, int(query_id)))
        conn.commit()
    return {"id": int(query_id), "name": clean}


def delete(db_path, query_id) -> int:
    with store.connect(db_path) as conn:
        cur = conn.execute("DELETE FROM saved_queries WHERE id = ?",
                           (int(query_id),))
        conn.commit()
        return cur.rowcount


def mark_run(db_path, query_id) -> None:
    """Счётчик запусков: видно, запрос живой или забытый."""
    with store.connect(db_path) as conn:
        conn.execute(
            "UPDATE saved_queries SET runs = runs + 1, last_run = ?"
            " WHERE id = ?", (_now(), int(query_id)))
        conn.commit()


def counts(db_path) -> dict:
    """Сколько запросов сохранено — для плашки в Обзорe."""
    with store.connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM saved_queries").fetchone()
        return {"saved_queries": int(row["n"] or 0)}
