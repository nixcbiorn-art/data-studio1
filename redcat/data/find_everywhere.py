"""find_everywhere — «Где это?»: поиск значения по всем таблицам базы.

В базе десятки таблиц, и на вопрос «где вообще встречается этот объект,
телефон, метка» человек отвечает либо по памяти о схеме, либо рукописным SQL
по каждой таблице. Здесь перебор делает программа: один проход по таблице, в
котором сразу считаются все поля, а не один запрос на колонку.

Два правила, без которых ответ врёт:

* `%` и `_` в строке поиска — это текст, а не джокеры. Иначе «100%» находит
  «скидка 1000», и человек уходит чинить то, чего нет;
* «не найдено» и «базу не открыть» — разные ответы. Второе обязано быть
  названо, а не выглядеть пустым списком.

Каждая находка отдаёт ещё и текст запроса: его можно выполнить в SQL-читалке,
сохранить как запрос и положить секцией в печатный отчёт — то есть находка
превращается в проверяемый артефакт, а не в конец разговора.
"""
from __future__ import annotations

import sqlite3

from redcat.data import analytics_kit
from redcat.data.do_core import DataError, _columns, _safe_ident, connect_ro

# Потолки нужны, чтобы экран с одним нажатием не превращался в часовую задачу:
# база на сотни таблиц — это уже не вопрос «где», а вопрос «зачем».
MAX_TABLES = 60
MAX_COLUMNS = 80
MIN_TERM = 2
DEFAULT_LIMIT = 20
MAX_CELL = 240

MODES = {"contains": "содержит", "exact": "равно", "startswith": "начинается с"}
MODE_OPTIONS = [{"id": k, "label": v} for k, v in MODES.items()]
MODE_HELP = {"contains": "в значении есть такая подстрока",
             "exact": "значение целиком равно строке поиска",
             "startswith": "значение начинается со строки поиска"}

# LIKE по умолчанию считает % и _ джокерами; обратный слэш назначен символом
# выхода, поэтому он прописан в каждом условии.
_ESCAPE = " ESCAPE '\\'"


def _escape_like(term: str) -> str:
    return (term.replace("\\", "\\\\").replace("%", "\\%")
                .replace("_", "\\_"))


def _pattern(term: str, mode: str) -> str:
    e = _escape_like(term)
    if mode == "exact":
        return e
    if mode == "startswith":
        return e + "%"
    return "%" + e + "%"


def _literal(term: str, mode: str) -> str:
    """Тот же шаблон, но текстом: его кладём в возвращаемый SQL."""
    return "'" + _pattern(term, mode).replace("'", "''") + "'"


def _like(col) -> str:
    return f'CAST("{_safe_ident(col)}" AS TEXT) LIKE ?{_ESCAPE}'


def _cell(value):
    """Значение ячейки в виде, который можно отдать экрану."""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str) and len(value) > MAX_CELL:
        return value[:MAX_CELL] + "…"
    return value


def _hit_sql(table: str, fields, term: str, mode: str) -> str:
    cond = " OR ".join(f'CAST("{_safe_ident(f)}" AS TEXT) LIKE '
                       f'{_literal(term, mode)}{_ESCAPE}' for f in fields)
    return f'SELECT * FROM "{_safe_ident(table)}" WHERE {cond}'


def search(db_path, term, mode="contains", tables=None, limit=DEFAULT_LIMIT) -> dict:
    """Где в базе встречается `term`: таблицы, поля, счётчики и пример строк.

    `tables` сужает перебор до выбранных таблиц — без него идут все, кроме
    служебных `sqlite_*`. `limit` режет показанные строки в каждой таблице, но
    не счётчик совпадений: «2 совпадения, показана 1» честнее, чем «1».
    """
    term = (term or "").strip()
    if len(term) < MIN_TERM:
        raise ValueError(f"Нужно минимум {MIN_TERM} символа: иначе поиск "
                         f"находит полбазы, и этот список ничего не значит.")
    if mode not in MODES:
        raise ValueError(f"Неизвестный режим поиска «{mode}». "
                         f"Есть: {', '.join(MODES)}.")
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise ValueError(
            f"Предел строк должен быть числом, а не «{limit}».") from None
    limit = max(1, min(limit, 200))

    out = {"ok": False, "term": term, "mode": mode, "mode_label": MODES[mode],
           "hint": MODE_HELP[mode], "limit": limit, "hits": [], "skipped": [],
           "scanned": {"tables": 0, "columns": 0, "rows": 0},
           "truncated": False, "reason": None, "reason_kind": None}
    pattern = _pattern(term, mode)
    try:
        names = analytics_kit.table_names(db_path)
        wanted = {t for t in (tables or []) if t}
        if wanted:
            names = [n for n in names if n in wanted]
        if len(names) > MAX_TABLES:
            out["truncated"] = True
            names = names[:MAX_TABLES]
        with connect_ro(db_path) as conn:
            for table in names:
                try:
                    _scan_one(conn, table, term, mode, pattern, limit, out)
                except (sqlite3.Error, DataError, UnicodeError) as e:
                    # таблица есть, но прочитать её нельзя: это сбой, и он
                    # обязан быть назван, а не потеряться в общем счётчике
                    out["skipped"].append({
                        "table": table,
                        "reason": analytics_kit.human_reason(
                            getattr(e, "message", None) or str(e)),
                        "reason_kind": "broken"})
    except (sqlite3.Error, DataError, OSError, UnicodeError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out

    # кто даёт больше совпадений — тот и выше: экран показывает главное первым
    out["hits"].sort(key=lambda h: (-sum(c["count"] for c in h["columns"]),
                                    h["table"]))
    out["ok"] = True
    if not out["hits"]:
        out["reason_kind"] = "empty"
        sc = out["scanned"]
        out["reason"] = (f"«{term}» не найдено: просмотрено {sc['tables']} "
                         f"таблиц, {sc['columns']} полей, {sc['rows']} строк")
        if out["skipped"]:
            out["reason"] += f"; не прочитано таблиц: {len(out['skipped'])}"
    return out


def _scan_one(conn, table, term, mode, pattern, limit, out) -> None:
    known = [c["name"] for c in _columns(conn, table)]
    cols = known[:MAX_COLUMNS]
    sel = ", ".join(f'SUM(CASE WHEN {_like(c)} THEN 1 ELSE 0 END) AS "_c{i}"'
                    for i, c in enumerate(cols))
    row = conn.execute(
        f'SELECT COUNT(*) AS _rows{", " if sel else ""}{sel} '
        f'FROM "{_safe_ident(table)}"', [pattern] * len(cols)).fetchone()

    out["scanned"]["tables"] += 1
    out["scanned"]["columns"] += len(cols)
    out["scanned"]["rows"] += row["_rows"] or 0

    matched = [(c, row[f"_c{i}"]) for i, c in enumerate(cols) if row[f"_c{i}"]]
    if not matched:
        return

    cond = " OR ".join(_like(c) for c, _ in matched)
    args = [pattern] * len(matched)
    total = conn.execute(
        f'SELECT COUNT(*) AS n FROM "{_safe_ident(table)}" '
        f'WHERE {cond}', args).fetchone()["n"]
    rows = conn.execute(
        f'SELECT * FROM "{_safe_ident(table)}" WHERE {cond} LIMIT ?',
        args + [limit]).fetchall()
    keys = (rows[0].keys() if len(rows)
            else [c["name"] for c in _columns(conn, table)])
    out["hits"].append({
        "table": table,
        "rows_total": row["_rows"],
        "columns": [{"field": c, "count": n} for c, n in matched],
        "columns_truncated": len(known) > len(cols),
        "matches": total,
        "rows": [{k: _cell(r[k]) for k in keys} for r in rows],
        "truncated": len(rows) < total,
        "sql": _hit_sql(table, [c for c, _ in matched], term, mode)})
