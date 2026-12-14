"""
ИМЕНОВАННЫЕ СНИМКИ ДАННЫХ
==========================
Сборщик пересоздаёт свои таблицы при каждом запуске (`if_exists="replace"`),
поэтому «как выглядели данные в пятницу» через неделю никто не ответит:
 ряда построчных снимков в приложении не было — были только профили
 колонок (`drift`) и служебные `.bak` последнего запуска.

Здесь снимок — это пользователь: назвал, заморозил строки в studio.db,
и через месяц сравнил живую таблицу с ним. Правки ячеек в снимок не
попадают: снимает именно собранные данные, иначе «изменилось после сбора»
и «мои правки» перестали бы различаться.

Ограничения, которые не прячем
-------------------------------
* Снимок ограничен `MAX_ROWS`: срезанный снимок помечен `capped=1`, и
  `diff` честно говорит, что сравнивал только снятую часть.
* Сравнение возможно только по ключу. Без ключевого поля снимок можно
  пересмотреть, но не сравнить — `diff` вернёт причину, а не пустоту.
* Дубликаты ключа делают сравнение неточным: они считаются и называются
  отдельно (`duplicate_keys`), а не сливаются в общую цифру.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from redcat.data import studio_store as store

MAX_ROWS = 20000
DIFF_SAMPLE_LIMIT = 300


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _quote(ident: str) -> str:
    return '"' + str(ident).replace('"', '""') + '"'


def open_data_ro(db_path):
    """Только-чтение соединение с базой данных. None — файла базы ещё нет."""
    from pathlib import Path
    path = Path(str(db_path))
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def table_columns(conn, table) -> list:
    """Имена колонок таблицы по настоящей схеме (PRAGMA), None — таблицы нет."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (str(table),)).fetchone()
    if not exists:
        return []
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({_quote(table)})")]


def _read_rows(conn, table, columns, limit):
    marks = ", ".join(_quote(c) for c in columns)
    cur = conn.execute(f"SELECT {marks} FROM {_quote(table)}")
    out: list = []
    while True:
        chunk = cur.fetchmany(2000)
        if not chunk:
            break
        for r in chunk:
            out.append({c: r[c] for c in columns})
            if len(out) >= limit:
                return out, True
    return out, False


def _text(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v)


def capture(db_path, name, data_db, table, key_field=None, note="",
            limit=MAX_ROWS) -> dict:
    """Замораживает таблицу (или её срез) под именем.

    Повторное имя — перезапись снимка: «обновить снимок» честнее, чем
    плодить `имя (2)` и заставлять человека гадать, какой свежий.
    """
    clean = (name or "").strip()
    if not clean:
        raise ValueError("Название снимка не может быть пустым")
    conn = open_data_ro(data_db)
    if conn is None:
        raise ValueError(
            f"базы данных ещё нет ({data_db}) — сбор ещё не запускался")
    try:
        columns = table_columns(conn, table)
        if not columns:
            raise ValueError(
                f"таблицы «{table}» в базе нет — источник ещё не собран")
        if key_field and key_field not in columns:
            raise ValueError(
                f"ключевого поля «{key_field}» в таблице «{table}» нет")
        rows, capped = _read_rows(conn, table, columns,
                                  max(1, min(int(limit or MAX_ROWS), MAX_ROWS)))
    finally:
        conn.close()
    return _write(db_path, clean, "table", table, str(data_db), key_field,
                  note, rows, columns, capped)


def capture_query(db_path, name, data_db, sql, key_field=None, note="",
                  limit=MAX_ROWS) -> dict:
    """Снимок результата SELECT — так замороживают выгрузку, а не таблицу."""
    clean = (name or "").strip()
    if not clean:
        raise ValueError("Название снимка не может быть пустым")
    from redcat.data import do_sql
    result = do_sql.run_sql(data_db, sql, limit=max(1, min(int(limit or MAX_ROWS), MAX_ROWS)))
    rows = result["rows"]
    columns = result["columns"]
    if key_field and key_field not in columns:
        raise ValueError(
            f"ключевого поля «{key_field}» в результате запроса нет")
    return _write(db_path, clean, "query", None, str(data_db), key_field,
                  note, rows, columns, bool(result.get("truncated")))


def _write(db_path, name, kind, table, data_db, key_field, note, rows,
           columns, capped) -> dict:
    ts = _now()
    row_args = (kind, table, data_db, key_field, len(rows), 1 if capped else 0,
                ts, note or "")
    with store.connect(db_path) as sc:
        old = sc.execute("SELECT id FROM snapshots WHERE name = ?",
                         (name,)).fetchone()
        if old:
            sid = int(old["id"])
            # Старые строки уходит первыми: иначе осиротевшие snapshot_rows
            # остались бы в базе навсегда и раздували её.
            sc.execute("DELETE FROM snapshot_rows WHERE snapshot_id = ?",
                       (sid,))
            sc.execute(
                "UPDATE snapshots SET kind=?, source=?, db=?, key_field=?,"
                " rows_total=?, capped=?, captured_at=?, note=? WHERE id=?",
                row_args + (sid,))
            replaced = True
        else:
            sid = int(sc.execute(
                "INSERT INTO snapshots (name, kind, source, db, key_field,"
                " rows_total, capped, captured_at, note)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (name,) + row_args).lastrowid)
            replaced = False
        sc.executemany(
            "INSERT INTO snapshot_rows (snapshot_id, idx, key, data)"
            " VALUES (?,?,?,?)",
            [(sid, i, (_text(r.get(key_field)) if key_field else None),
              json.dumps(r, ensure_ascii=False, default=str))
             for i, r in enumerate(rows)])
        sc.commit()
    return {"id": sid, "name": name, "rows": len(rows), "capped": bool(capped),
            "replaced": replaced, "captured_at": ts, "columns": columns}


def list_snapshots(db_path) -> list:
    with store.connect(db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, name, kind, source, db, key_field, rows_total,"
            " capped, captured_at, note FROM snapshots"
            " ORDER BY captured_at DESC, id DESC")]


def get_snapshot(db_path, snapshot_id) -> dict | None:
    with store.connect(db_path) as conn:
        row = conn.execute(
            "SELECT id, name, kind, source, db, key_field, rows_total,"
            " capped, captured_at, note FROM snapshots WHERE id = ?",
            (int(snapshot_id),)).fetchone()
        return dict(row) if row else None


def rows(db_path, snapshot_id, limit=200, offset=0) -> list:
    limit = max(1, min(int(limit or 200), 2000))
    offset = max(0, int(offset or 0))
    with store.connect(db_path) as conn:
        found = [json.loads(r["data"]) for r in conn.execute(
            "SELECT data FROM snapshot_rows WHERE snapshot_id = ?"
            " ORDER BY idx LIMIT ? OFFSET ?", (int(snapshot_id), limit, offset))]
    return found


def delete(db_path, snapshot_id) -> dict:
    with store.connect(db_path) as conn:
        row = conn.execute("SELECT name FROM snapshots WHERE id = ?",
                           (int(snapshot_id),)).fetchone()
        if row is None:
            return {"deleted": False, "rows_removed": 0}
        cur = conn.execute("DELETE FROM snapshot_rows WHERE snapshot_id = ?",
                           (int(snapshot_id),))
        conn.execute("DELETE FROM snapshots WHERE id = ?", (int(snapshot_id),))
        conn.commit()
        return {"deleted": True, "name": row["name"],
                "rows_removed": cur.rowcount}


def _load_pairs(conn, table, key_field, limit):
    columns = table_columns(conn, table)
    if key_field not in columns:
        return None, columns
    rows, _ = _read_rows(conn, table, columns, limit)
    return rows, columns


def diff(db_path, snapshot_id, data_db=None) -> dict:
    """Снимок против живой таблицы: добавлено / удалено / изменено.

    Изменения считаются по полям, общая часть которых есть и там и там:
    снимок мог быть сделан до того, как сборщик добавил колонку. Новые
    колонки не считаются изменением каждой строки — они попадают в
    `columns_added`.
    """
    meta = get_snapshot(db_path, snapshot_id)
    if meta is None:
        return {"ok": False, "reason": "снимок не найден",
                "reason_kind": "broken"}
    key_field = meta.get("key_field")
    if not key_field:
        return {"ok": False, "name": meta["name"],
                "reason": "у снимка не указано ключевое поле — сравнивать"
                          " строки не по чему",
                "reason_kind": "empty"}
    if meta["kind"] != "table":
        return {"ok": False, "name": meta["name"],
                "reason": "снимок сделан из SQL-запроса: сравнение возможно"
                          " только с таблицей, выберите снимок таблицы",
                "reason_kind": "empty"}
    target = data_db or meta.get("db")
    conn = open_data_ro(target)
    if conn is None:
        return {"ok": False, "name": meta["name"],
                "reason": f"базы данных ({target}) ещё нет — сбор не запускался",
                "reason_kind": "empty"}
    try:
        live, live_cols = _load_pairs(conn, meta["source"], key_field, MAX_ROWS)
        if live is None:
            return {"ok": False, "name": meta["name"],
                    "reason": f"поля «{key_field}» или таблицы «{meta['source']}»"
                              f" в базе теперь нет",
                    "reason_kind": "broken"}
    finally:
        conn.close()

    with store.connect(db_path) as sc:
        snap_rows = [json.loads(r["data"]) for r in sc.execute(
            "SELECT data FROM snapshot_rows WHERE snapshot_id = ?"
            " ORDER BY idx", (int(snapshot_id),))]

    def index(items):
        out: dict = {}
        dupes = 0
        for row in items:
            k = _text(row.get(key_field))
            if k is None:
                dupes += 1
                continue
            if k in out:
                dupes += 1
            out[k] = row
        return out, dupes

    snap_index, snap_dupes = index(snap_rows)
    live_index, live_dupes = index(live)
    snap_cols = set()
    for row in snap_rows[:200]:
        snap_cols.update(row.keys())
    common = sorted((snap_cols & set(live_cols)) - {key_field})
    columns_added = sorted(set(live_cols) - snap_cols)
    columns_gone = sorted(snap_cols - set(live_cols))

    removed = sorted(k for k in snap_index if k not in live_index)
    added = sorted(k for k in live_index if k not in snap_index)
    changed: list = []
    unchanged = 0
    for key in sorted(set(snap_index) & set(live_index)):
        a, b = snap_index[key], live_index[key]
        fields = [{"field": f, "old": _text(a.get(f)), "new": _text(b.get(f))}
                  for f in common if _text(a.get(f)) != _text(b.get(f))]
        if fields:
            changed.append({"key": key, "fields": fields})
        else:
            unchanged += 1
    changed_out = changed[:DIFF_SAMPLE_LIMIT]
    truncated = bool(meta.get("capped"))
    return {
        "ok": True, "name": meta["name"], "key_field": key_field,
        "source": meta["source"], "captured_at": meta.get("captured_at"),
        "snapshot_rows": len(snap_index), "live_rows": len(live_index),
        "added": len(added), "removed": len(removed),
        "changed": len(changed), "unchanged": unchanged,
        "added_keys": added[:100], "removed_keys": removed[:100],
        "changes": changed_out, "changes_total": len(changed),
        "changes_truncated": len(changed) > len(changed_out),
        "columns_added": columns_added, "columns_gone": columns_gone,
        "duplicate_keys": snap_dupes + live_dupes,
        "capped_snapshot": truncated,
        "notes": ([f"снимок был срезан лимитом в {MAX_ROWS} строк —"
                   f" сравнивались только снятые строки"] if truncated else [])
        + ([f"ключей-дубликатов: {snap_dupes + live_dupes} — сравнение по"
            f" дубликатам неточное"] if snap_dupes + live_dupes else []),
    }


def stats(db_path) -> dict:
    with store.connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(rows_total),0) AS r,"
            " MAX(captured_at) AS latest FROM snapshots").fetchone()
        return {"snapshots": int(row["n"] or 0),
                "snapshot_rows": int(row["r"] or 0),
                "latest_capture": row["latest"]}
