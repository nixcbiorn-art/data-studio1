"""Дубликаты строк по набору ключевых полей — по всей таблице.

Сборочный `scrape_dedup` чистит повтор на входе, пока данные ползут из Bitrix;
в уже собранной базе он не смотрит. `find_everywhere` ищет одно значение по
таблицам. Есть и старый `do_stats.duplicates` (маршрут `/api/duplicates`): он
группирует сырые значения под фильтрами аналитики. Здесь другой вопрос и другие
правила — без фильтров, по всей таблице, зато ключ нормализуется `TRIM`, пустой
ключ не считается повтором, у каждой группы есть номера строк, и ответ объясняет,
чего он не видел. Вопрос: «какие строки в этой таблице повторяют друг
друга по выбранным полям» — одна и та же квартира, заведённая дважды, один ЖК с
двумя карточками. Ответ — группы, а не пары: человек чистит скопление, а не
одну пару.

Что блок обещает и держит
-------------------------
* только группы size ≥ 2: одиночка дубликатом не бывает, в ответ он не попадает;
* пустое ключевое поле — не ключ: строка без значения в ключевой колонке не
  может быть уверенным дубликатом, она пропускается, и число пропущенных названо
  (`skipped_blank`) — иначе «повторов нет» скрывало бы гору пустых колонок;
* сортировка по размеру группы: самые крупные засоры сверху;
* «дубликатов нет», «таблица пуста» и «нет такого поля» — три разных ответа, и
  чинят их по-разному;
* сравнение по `TRIM` и с учётом регистра: `LOWER()` в SQLite сворачивает только
  латиницу, поэтому «Самолёт» и «самолёт» здесь — разные ключи, и это сказано в
  примечании, а не спрятано за ложным «повторов нет».
"""

from __future__ import annotations

import sqlite3

from redcat.data import analytics_kit
from redcat.data.do_core import DataError, _columns, connect_ro
from redcat.data.empty_fields import _blank, _q

LIMIT_DEFAULT = 100
LIMIT_MAX = 1000
# номера строк группы нужны, чтобы к повтору можно было пойти; длинная группа
# целиком в экран не влазит, поэтому срез, а `ids_more` честно его называет
ID_MAX = 30


def _norm(col: str) -> str:
    """Ключ сравнения: текст без краевых пробелов (регистр сохраняется)."""
    return f"TRIM(CAST({col} AS TEXT))"


def _ids(text, cap: int = ID_MAX):
    """(номера, сколько не влезло) из GROUP_CONCAT: числа по возрастанию."""
    parts = [p for p in str(text or "").split(",") if p != ""]
    try:
        parts = sorted(parts, key=lambda p: (0, int(p)) if p.isdigit()
                       else (1, 0))
    except ValueError:                          # не чиним: порядок только лучше
        pass
    return parts[:cap], max(len(parts) - cap, 0)


def find(db_path, table: str, keys, limit: int = LIMIT_DEFAULT) -> dict:
    out = {"ok": False, "table": (table or "").strip(), "keys": [],
           "rows": 0, "skipped_blank": 0, "dupe_groups": 0, "dupe_rows": 0,
           "extra_rows": 0,
           "shown": 0, "groups": [], "has_id": False, "sql": "", "notes": [],
           "reason": None, "reason_kind": None}

    clean = []
    for k in (keys or []):
        name = str(k).strip()
        if name and name not in clean:
            clean.append(name)
    out["keys"] = clean
    if not out["table"]:
        out["reason"] = "Нужно выбрать таблицу"
        out["reason_kind"] = "broken"
        return out
    if not clean:
        out["reason"] = ("Нужно выбрать хотя бы одно ключевое поле: искать"
                         " дубликаты «по ничему» нельзя")
        out["reason_kind"] = "broken"
        return out
    cap = max(1, min(int(limit or LIMIT_DEFAULT), LIMIT_MAX))
    try:
        conn = connect_ro(db_path)
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    with conn:
        try:
            col_list = [c["name"] for c in _columns(conn, out["table"])]
        except (sqlite3.Error, DataError) as e:
            out["reason"] = str(getattr(e, "message", None) or e)
            out["reason_kind"] = "broken"
            return out
        cols = set(col_list)
        missing = [k for k in clean if k not in cols]
        if missing:
            out["reason"] = (f"В таблице «{out['table']}» нет поля"
                             f" «{missing[0]}»")
            out["reason_kind"] = "broken"
            return out

        kcols = [_q(k) for k in clean]
        kexprs = [_norm(c) for c in kcols]
        # каждое ключевое поле — со своим алиасом: один общий «__k» на несколько
        # колонок SQLite схлопнул бы, и второй ключ стал бы нечитаемым
        ksel = ", ".join(f"{expr} AS \"__k{i}\""
                         for i, expr in enumerate(kexprs))
        kgrp = ", ".join(str(i + 1) for i in range(len(kexprs)))
        not_blank = " AND ".join(f"NOT ({_blank(c)})" for c in kcols)
        any_blank = " OR ".join(_blank(c) for c in kcols)
        # номера строк просим только когда колонка `id` есть: выдумывать
        # идентификатор по первому столбцу было бы удобно и неверно
        out["has_id"] = "id" in cols
        idsel = ""
        if out["has_id"]:
            idsel = ",\n       GROUP_CONCAT(CAST(\"id\" AS TEXT), ',') AS ids"

        try:
            base = conn.execute(
                f"SELECT COUNT(*),\n"
                f"       SUM(CASE WHEN {any_blank} THEN 1 ELSE 0 END)\n"
                f"  FROM {_q(out['table'])}").fetchone()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out
        rows = int(base[0] or 0)
        out["rows"] = rows
        if rows == 0:
            out["reason"] = (f"В таблице «{out['table']}» нет ни одной строки:"
                             " искать дубликаты не где")
            out["reason_kind"] = "empty"
            return out
        out["skipped_blank"] = int(base[1] or 0)

        grouped = (f"SELECT {ksel},\n"
                   f"       COUNT(*) AS c{idsel}\n"
                   f"  FROM {_q(out['table'])}\n"
                   f" WHERE {not_blank}\n"
                   f" GROUP BY {kgrp}\n"
                   f"HAVING c > 1")
        # distinct-число групп и строк — по всей переписи, а не по срезу
        try:
            tot = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(c), 0) FROM ({grouped})"
            ).fetchone()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out
        out["dupe_groups"] = int(tot[0] or 0)
        out["dupe_rows"] = int(tot[1] or 0)
        # в каждой группе оставить одну строку: лишние — это размер уборки
        out["extra_rows"] = out["dupe_rows"] - out["dupe_groups"]

        sql = (f"{grouped}\n ORDER BY c DESC\n LIMIT {cap}")
        out["sql"] = sql
        try:
            listed = conn.execute(sql).fetchall()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out

    groups = []
    for r in listed:
        if out["has_id"]:
            ids, more = _ids(r["ids"], ID_MAX)
        else:
            ids, more = [], 0
        groups.append({"key": {k: {"value": r[f"__k{i}"]}
                               for i, k in enumerate(clean)},
                       "count": int(r["c"]), "ids": ids, "ids_more": more})
    out["groups"] = groups
    out["shown"] = len(groups)
    out["ok"] = True
    out["notes"] = _notes(out)
    return out


def _notes(out) -> list:
    notes = [f"посчитана вся таблица, а не выборка: строк: {out['rows']},"
             f" ключ: {', '.join(out['keys'])}"]
    if out["skipped_blank"]:
        notes.append(f"строк с пустым ключом пропущено: {out['skipped_blank']}"
                     " — строка без значения в ключевом поле не считается"
                     " дубликатом")
    if out["dupe_groups"] == 0:
        notes.append("дубликатов нет: ни одна группа по выбранным полям не"
                     " повторяется дважды и более")
    else:
        notes.append(f"групп дубликатов: {out['dupe_groups']},"
                     f" строк в них: {out['dupe_rows']}, строк сверх первой"
                     f" в группе: {out['extra_rows']} — это кандидаты на"
                     " слияние, а не приговор")
    if out["shown"] < out["dupe_groups"]:
        notes.append(f"список обрезан: показаны {out['shown']} из"
                     f" {out['dupe_groups']} групп — остальные посчитаны, но не"
                     " выданы")
    if out["groups"]:
        if not out["has_id"]:
            notes.append("в таблице нет колонки `id`: у групп нет номеров"
                         " строк — сверяться по самим ключам")
        else:
            more = max(g["ids_more"] for g in out["groups"])
            if more:
                notes.append(f"номера строк показаны не все: самое большое"
                             f" сокращение — {more}, показано не больше"
                             f" {ID_MAX} на группу")
    notes.append("сравнение по TRIM и с учётом регистра: «Самолёт» и «самолёт»"
                 " — разные ключи, потому что LOWER() в SQLite не знает"
                 " кириллицы")
    return notes
