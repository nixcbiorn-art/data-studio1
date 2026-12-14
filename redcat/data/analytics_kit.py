"""analytics_kit — аналитика, которую человек выбирает мышкой, а не пишет SQL.

Зачем ещё один модуль, если `do_analytics.py` уже всё считает
-------------------------------------------------------------
Считать он действительно умеет: группировки, корреляцию Пирсона, временной
ряд и ABC-анализ. Не умел он двух вещей, без которых эти расчёты в программе
никогда не были видны экрану:

1. **Что можно считать.** `AVG(district)` SQLite не запрещает — он честно
   приведёт текст к числу и вернёт нули. На экране такой «ответ» выглядит как
   результат, а не как ошибка. Поэтому классификация колонок живёт здесь:
   числовые поля, текстовые и поля-даты определяются до расчёта.
2. **Как это показать ещё раз.** Все расчёты возвращают `sql` — тот самый
   запрос, которым посчитано. Раз текст запроса есть, результат одним
   нажатием уезжает в сохранённые запросы и в печатный отчёт, а не живёт
   одна загрузка страницы.

Ограничения, которые здесь сознательные
---------------------------------------
* Только чтение: базы открываются через `connect_ro`, записи в них не бывает.
* Ошибку пользователя поднимаем `ValueError` с именем поля — маршрут отдаёт
  400 и человек видит, что именно не так.
* Пустой ответ не прячем: `reason_kind` различает «ничего не попало под
  фильтр» (empty) и «посчитать нельзя» (broken).
"""
from __future__ import annotations

import math
import sqlite3

from redcat.data.do_analytics import (AGGREGATION_LABELS, GRANULARITY,
                                      correlation, group_summary, pareto,
                                      timeseries)
from redcat.data.do_core import (AGGREGATIONS, DataError, _check_columns,
                                 _columns, _is_numeric, connect_ro)
from redcat.data.do_query import build_where

# Порядок обхода полей для поиска дат: строка должна быть датой, а не числом,
# которое случайно похоже на «2026».
_DATE_FORMATS_OK = ("iso", "dmy", "mixed")

MAX_GROUPS = 500


def human_reason(message: str) -> str:
    """Подстрочник самых частых сообщений SQLite на человеческий.

    «no such table» в интерфейсе лаборатория читается как «данные сломались»,
    хотя таблицы просто нет в этой базе.
    """
    text = str(message)
    low = text.lower()
    if "no such table" in low:
        name = text.split(":")[-1].strip().strip('"')
        return f"В базе нет таблицы «{name}»"
    if "no such column" in low:
        name = text.split(":")[-1].strip().strip('"')
        return f"В таблице нет поля «{name}»"
    return text


def table_names(db_path) -> list:
    """Таблицы базы по алфавиту; служебные sqlite_*. не показываются."""
    try:
        with connect_ro(db_path) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        return [r[0] for r in rows]
    except (sqlite3.Error, DataError, OSError):
        return []


def _date_like(conn, table, field) -> bool:
    """Похожа ли колонка на дату: формат определяется по её же значениям.

    Тот же `_detect_date_format`, что у временного ряда: экран и расчёт
    обязаны отвечать на вопрос «где тут даты» одинаково.
    """
    from redcat.data.do_analytics import _detect_date_format
    col = field.replace('"', '""')
    try:
        rows = conn.execute(
            f'SELECT DISTINCT "{col}" FROM "{table}" '
            f'WHERE "{col}" IS NOT NULL LIMIT 60').fetchall()
    except sqlite3.Error:
        return False
    return _detect_date_format([r[0] for r in rows]) in _DATE_FORMATS_OK


def schema(db_path, table: str, sample: int = 60) -> dict:
    """Что в таблице можно считать: числа, тексты и поля-даты."""
    out = {"ok": False, "table": table, "rows": 0, "columns": [],
           "numeric": [], "text": [], "dates": [],
           "reason": None, "reason_kind": None}
    try:
        with connect_ro(db_path) as conn:
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if table not in names:
                out["reason"] = f"В базе нет таблицы «{table}»"
                out["reason_kind"] = "broken"
                return out
            for col in _columns(conn, table):
                field = col["name"]
                numeric = _is_numeric(conn, table, field)
                out["columns"].append({"field": field, "type": col["type"] or "",
                                       "numeric": bool(numeric),
                                       "is_date": bool(
                                           not numeric
                                           and _date_like(conn, table, field))})
            out["rows"] = conn.execute(
                f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    except (sqlite3.Error, DataError, OSError) as e:
        # открыть не удалось или таблицы нет: это сбой, а не «пустая таблица»
        out["reason"] = human_reason(getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    out["ok"] = True
    out["numeric"] = [c["field"] for c in out["columns"] if c["numeric"]]
    out["text"] = [c["field"] for c in out["columns"]
                   if not c["numeric"] and not c["is_date"]]
    out["dates"] = [c["field"] for c in out["columns"] if c["is_date"]]
    return out


def _require_numeric(conn, table, field, agg) -> None:
    if not _is_numeric(conn, table, field):
        raise ValueError(
            f"Поле «{field}» не числовое: «{AGGREGATION_LABELS.get(agg, agg)}»"
            f" считают по числовой колонке.")


def inline_where(conn, table, filters, match="AND") -> str:
    """WHERE с подставленными значениями — чтобы запрос можно было прочитать.

    `build_where` отдаёт параметры отдельно; для текста нужен один кусок.
    Кавычки удваиваются, поэтому «'» в значении не ломает запрос и не
    превращает его в два.
    """
    where, args = build_where(conn, table, filters or [], match)
    if not where:
        return ""
    parts = where.split("?")
    if len(parts) - 1 != len(args):
        raise ValueError("фильтр собрал запрос с несовпавшими значениями")
    filled = parts[0]
    for i, value in enumerate(args):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            mark = str(value)
        else:
            mark = "'" + str(value).replace("'", "''") + "'"
        filled += mark + parts[i + 1]
    return filled


def group_sql(table: str, dimension: str, metric: str, agg: str = "avg",
              where: str = "", limit: int = 60) -> str:
    """Тот самый SELECT, которым считается группировка.

    Набор столбцов совпадает с `group_summary`: иначе текст, который видит
    человек, и число, которое он получил, считались бы по-разному. `where`
    приходит уже собранным из фильтров — порядок значений в тексте обязан
    совпадать с порядком в расчёте.
    """
    def q(name: str) -> str:
        return '"' + str(name).replace('"', '""') + '"'

    dim, tbl, num = q(dimension), q(table), q(metric)
    if agg not in AGGREGATIONS:
        raise ValueError(f"Неизвестная агрегация: {agg}")
    value = ("COUNT(*)" if agg == "count"
             else AGGREGATIONS[agg].format(col=num, num=num))
    cols = [f'{dim} AS "group"', 'COUNT(*) AS "rows_count"',
            f"COUNT({num}) AS \"filled\"",
            f"AVG({num}) AS \"avg\"", f"MEDIAN({num}) AS \"median\"",
            f"MIN({num}) AS \"min\"", f"MAX({num}) AS \"max\"",
            f"PCT25({num}) AS \"p25\"", f"PCT75({num}) AS \"p75\"",
            f"SUM({num}) AS \"sum\"", f"{value} AS \"value\""]
    top = max(1, min(int(limit), MAX_GROUPS))
    tail = f" {where}" if where else ""
    return ("SELECT " + ", ".join(cols) + f" FROM {tbl}{tail}"
            f" GROUP BY {dim} ORDER BY \"rows_count\" DESC LIMIT {top}")


def groups(db_path, table: str, dimension: str, metric: str,
           agg: str = "avg", filters=None, match="AND",
           limit: int = 60) -> dict:
    """Группировка + текст запроса. Пустой результат называется пустым."""
    if not str(dimension or "").strip():
        raise ValueError("Нужно выбрать поле, по которому группировать.")
    if not str(metric or "").strip():
        raise ValueError("Нужно выбрать числовое поле: по нему считают "
                         f"«{AGGREGATION_LABELS.get(agg, agg)}».")
    with connect_ro(db_path) as conn:
        _check_columns(conn, table, [dimension, metric])
        _require_numeric(conn, table, metric, agg)
        where = inline_where(conn, table, filters or [], match)
    sql = group_sql(table, dimension, metric, agg=agg, where=where, limit=limit)
    got = group_summary(db_path, table, dimension, metric,
                        filters=filters, match=match, limit=limit)
    rows = got["groups"]
    out = {"ok": True, "table": table, "dimension": dimension,
           "metric": metric, "agg": agg,
           "agg_label": AGGREGATION_LABELS.get(agg, agg),
           "groups": rows, "sql": sql, "where": where,
           "reason": None, "reason_kind": None}
    if not rows:
        out["reason"] = ("под фильтр не попало ни одной строки" if filters
                         else "в таблице нет ни одной строки")
        out["reason_kind"] = "empty"
    return out


def scatter(db_path, table: str, x_field: str, y_field: str,
            filters=None, match="AND", sample: int = 20000) -> dict:
    """Связь двух числовых полей. Оба обязаны быть числами — иначе «связь»
    считается по нулям, в которые SQLite привёл текст."""
    if not str(x_field or "").strip() or not str(y_field or "").strip():
        raise ValueError("Нужно выбрать оба поля: по оси X и по оси Y.")
    with connect_ro(db_path) as conn:
        _check_columns(conn, table, [x_field, y_field])
        for field, agg in ((x_field, "avg"), (y_field, "avg")):
            _require_numeric(conn, table, field, agg)
    got = correlation(db_path, table, x_field, y_field, filters=filters,
                      match=match, sample=sample)
    out = {"ok": got.get("r") is not None, "table": table, "scatter": got,
           "reason": None, "reason_kind": None}
    if not out["ok"]:
        out["reason"] = got.get("message") or "связь не измерена"
        out["reason_kind"] = "empty"
    return out


def series(db_path, table: str, date_field: str, granularity: str = "month",
           metric: str = None, agg: str = "count", filters=None,
           match="AND", limit: int = 400) -> dict:
    """Динамика по собственной дате записей (не по запускам сборщика)."""
    if not str(date_field or "").strip():
        raise ValueError("Нужно выбрать поле с датой.")
    if granularity not in GRANULARITY:
        raise ValueError(f"Неизвестная детализация: {granularity}")
    with connect_ro(db_path) as conn:
        _check_columns(conn, table, [date_field])
        if metric:
            _check_columns(conn, table, [metric])
            if agg != "count":
                _require_numeric(conn, table, metric, agg)
    got = timeseries(db_path, table, date_field, granularity=granularity,
                     metric=metric, agg=agg, filters=filters, match=match,
                     limit=limit)
    rows = got["data"]
    out = {"ok": True, "table": table, "series": got,
           "reason": None, "reason_kind": None}
    if not rows:
        out["reason"] = "по этой дате нет ни одного периода"
        out["reason_kind"] = "empty"
    return out


def ranking(db_path, table: str, dimension: str, metric: str = None,
            agg: str = "count", filters=None, match="AND",
            limit: int = 200) -> dict:
    """ABC-анализ: сколько групп дают 80% объёма."""
    if not str(dimension or "").strip():
        raise ValueError("Нужно выбрать поле-группу.")
    with connect_ro(db_path) as conn:
        _check_columns(conn, table, [dimension])
        if metric:
            _check_columns(conn, table, [metric])
            if agg != "count":
                _require_numeric(conn, table, metric, agg)
    got = pareto(db_path, table, dimension, metric=metric, agg=agg,
                 filters=filters, match=match, limit=limit)
    out = {"ok": bool(got.get("data")), "table": table, "pareto": got,
           "reason": None, "reason_kind": None}
    if not out["ok"]:
        out["reason"] = got.get("message") or "разбирать нечего"
        out["reason_kind"] = "empty"
    return out


BLANK_LABEL = "пусто"
OTHER_LABEL = "прочие"

# Перекрёстный разрез режет таблицу по двум полям сразу. Пределы нужны, потому
# что экран у матрицы один: 300 столбцов никто не прочтёт, а 300 строк
# превращают вкладку в простыню. Редкое сворачивается в «прочие» так, чтобы
# итог строки остался на месте.
MAX_PIVOT_COLUMNS = 10
MAX_PIVOT_ROWS = 60


def _q(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _pivot_label(value):
    """Значение поля как подпись строки/столбца. Пустое — не исчезает.

    `NULL`, `''` и один пробел — на экране это одна колонка «пусто», и запрос
    обязан группировать их так же (см. `_pivot_text`): иначе две группы SQL
    получат одну подпись, и вторая перетрёт первую молча.
    """
    if value is None or str(value).strip() == "":
        return BLANK_LABEL
    return str(value).strip()


def _pivot_value(agg: str, metric) -> str:
    """SQL-выражение одной ячейки.

    «count» без метрики считает строки ячейки; «count» с метрикой — сколько из
    них непустые (`COUNT(col)`), поэтому выбор «количество по полю» не врёт про
    пропуски.
    """
    if not metric:
        return "COUNT(*)"
    if agg == "count":
        return AGGREGATIONS["count"].format(col=_q(metric))
    return AGGREGATIONS[agg].format(col=_q(metric), num=_q(metric))


def _pivot_text(col: str) -> str:
    """Значение поля в том виде, каким оно становится подписью строки/столбца.

    Матрица ключуется подписями (текстом): `1` и `'1'` в колонке без аффинитета
    — одна колонка на экране, `NULL` и `''` — тоже одна. Если группировать
    запросом по сырому значению, такие строки останутся разными ячейками, одна
    из которых перетрёт другую, и итог строки перестанет сходиться с тем, что
    показано. Сравнение свёрнутых столбцов идёт по этому же выражению.
    """
    return (f"CASE WHEN {_q(col)} IS NULL THEN ''"
            f" ELSE TRIM(CAST({_q(col)} AS TEXT)) END")


def pivot_sql(table: str, dim_row: str, dim_col: str, metric=None,
              agg: str = "count", where: str = "") -> str:
    """SELECT, которым считается разрез: одна строка результата = одна ячейка.

    Столбцы названы `group` / `col` / `value` / `rows_count` — ровно тот набор,
    который разбирает матрица. Иначе текст запроса, который видит человек (и
    который уезжает в сохранённый запрос и печатный отчёт), считал бы не то же
    самое, что показывает экран.
    """
    if agg not in AGGREGATIONS:
        raise ValueError(f"Неизвестная агрегация: {agg}")
    tbl = _q(table)
    tail = f" {where}" if where else ""
    cols = [f'{_pivot_text(dim_row)} AS "group"', f'{_pivot_text(dim_col)} AS "col"',
            f'{_pivot_value(agg, metric)} AS "value"',
            'COUNT(*) AS "rows_count"']
    return ("SELECT " + ", ".join(cols) + f" FROM {tbl}{tail}"
            ' GROUP BY 1, 2 ORDER BY "group", "value" DESC')


def _pivot_fold_cond(dim_col: str, shown: list) -> str:
    """Условие «этот столбец свёрнут в прочие» — для точного пересчёта.

    Среднее по свёрнутым столбцам нельзя получить сложением уже посчитанных
    средних, поэтому движок поднимает второй запрос по этому условию. Ключ —
    тот же `_pivot_text`, что и в основном запросе: «пусто» уже собрано в `''`,
    и попадать оно должно в ту же ветку, что и на экране.
    """
    t = _pivot_text(dim_col)
    blank = BLANK_LABEL in shown
    names = [v for v in shown if v != BLANK_LABEL]
    marks = ", ".join("'" + str(v).replace("'", "''") + "'" for v in names)
    if blank:
        return f"({t} <> '')" + (f" AND {t} NOT IN ({marks})" if names else "")
    return f"{t} NOT IN ({marks})" if names else "1"


def pivot(db_path, table: str, dim_row: str, dim_col: str, metric=None,
          agg: str = "count", filters=None, match="AND",
          max_cols: int = MAX_PIVOT_COLUMNS,
          max_rows: int = MAX_PIVOT_ROWS) -> dict:
    """Матрица «строки — первое поле, столбцы — второе, ячейка — агрегат».

    Почему это отдельный блок, а не два вызова `groups`: вопрос почти всегда
    про два поля сразу («какие районы дорожают в каких статусах»). Два экрана с
    складыванием в голове — это место, где человек ошибается молча.
    """
    if not str(dim_row or "").strip():
        raise ValueError("Нужно выбрать первое поле — по нему идут строки.")
    if not str(dim_col or "").strip():
        raise ValueError("Нужно выбрать второе поле — по нему идут столбцы. "
                         "По одному полю это обычная группировка.")
    if agg not in AGGREGATIONS:
        raise ValueError(f"Неизвестная агрегация: {agg}")
    metric = str(metric or "").strip() or None
    is_count = not metric or agg == "count"

    out = {"ok": False, "table": table, "row_field": dim_row,
           "col_field": dim_col, "metric": metric or "", "agg": agg,
           "agg_label": AGGREGATION_LABELS.get(agg, agg), "sql": "",
           "where": "", "columns": [], "rows": [], "grand_total": None,
           "data_rows": 0, "rows_total": 0, "columns_total": 0,
           "folded_columns": 0, "truncated_rows": 0,
           "blank_label": BLANK_LABEL, "other_label": OTHER_LABEL,
           "reason": None, "reason_kind": None}
    try:
        conn = connect_ro(db_path)
    except (sqlite3.Error, DataError, OSError) as e:
        # базу не открыть — это сбой, а не «в таблице нет строк»
        out["reason"] = human_reason(getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if table not in names:
            # таблицы нет — это не «разрез пустой», это нечего разбирать
            out["reason"] = f"В базе нет таблицы «{table}»"
            out["reason_kind"] = "broken"
            return out
        known = {c["name"] for c in _columns(conn, table)}
        absent = [f for f in (dim_row, dim_col, metric)
                  if f and f not in known]
        if absent:
            # имя поля человек мог взять из другой таблицы: это ошибка выбора,
            # а не сбой базы, и отвечается она так же, как остальная аналитика
            raise ValueError("В таблице нет " +
                             " и ".join(f"поля «{f}»" for f in absent))
        if metric and agg != "count":
            _require_numeric(conn, table, metric, agg)
        where = inline_where(conn, table, filters or [], match)
        sql = pivot_sql(table, dim_row, dim_col, metric=metric, agg=agg,
                        where=where)
        out["sql"] = sql
        raw = conn.execute(sql).fetchall()
    except (sqlite3.Error, OSError) as e:
        out["reason"] = human_reason(getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    finally:
        conn.close()

    cells, row_rows, col_rows = {}, {}, {}
    row_total, col_total = {}, {}
    grand = 0
    for r in raw:
        g, c = _pivot_label(r["group"]), _pivot_label(r["col"])
        value = r["value"]
        n = int(r["rows_count"] or 0)
        cells[(g, c)] = value
        row_rows[g] = row_rows.get(g, 0) + n
        col_rows[c] = col_rows.get(c, 0) + n
        out["data_rows"] += n
        if is_count:
            k = float(value or 0)
            row_total[g] = row_total.get(g, 0) + k
            col_total[c] = col_total.get(c, 0) + k
            grand += k

    out["where"] = where
    out["rows_total"] = len(row_rows)
    out["columns_total"] = len(col_rows)
    if not raw:
        out["ok"] = True
        out["reason"] = ("под фильтр не попало ни одной строки" if filters
                         else "в таблице нет ни одной строки")
        out["reason_kind"] = "empty"
        return out

    max_cols = max(1, min(int(max_cols), MAX_GROUPS))
    max_rows = max(1, min(int(max_rows), MAX_GROUPS))
    # столбцы покрываемостью: часто встречающееся значение поля интереснее
    # редкого, а «прочие» обязан быть последним, чтобы не путать чтение
    col_order = sorted(col_rows, key=lambda k: (-col_rows[k], str(k)))
    keep_cols = col_order[:max_cols] if len(col_order) > max_cols else list(col_order)
    folded = col_order[max_cols:] if len(col_order) > max_cols else []
    columns = [{"label": c, "rows": col_rows[c],
                "total": col_total.get(c) if is_count else None}
               for c in keep_cols]
    if folded:
        columns.append({
            "label": OTHER_LABEL,
            "rows": sum(col_rows[c] for c in folded),
            "total": (sum(col_total.get(c) or 0 for c in folded)
                      if is_count else None)})
    fold_values = {}
    if folded and not is_count:
        # точный агрегат по свёрнутым: второй запрос, а не сумма средних
        cond = _pivot_fold_cond(dim_col, keep_cols)
        base = f'FROM "{table}"'
        tail = f" WHERE ({cond})"
        if where:
            tail = f" {where} AND ({cond})"
        fold_sql = (f'SELECT {_pivot_text(dim_row)} AS "group", '
                    f'{_pivot_value(agg, metric)} AS "value" '
                    f"{base}{tail} GROUP BY 1")
        try:
            with connect_ro(db_path) as conn:
                for r in conn.execute(fold_sql).fetchall():
                    fold_values[_pivot_label(r["group"])] = r["value"]
        except (sqlite3.Error, DataError, OSError) as e:
            out["reason"] = human_reason(getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out

    row_order = sorted(row_rows, key=lambda k: (-row_rows[k], str(k)))
    shown_rows = row_order[:max_rows]
    rows = []
    for g in shown_rows:
        values = [cells.get((g, c)) for c in keep_cols]
        if folded:
            if is_count:
                got = [cells[(g, c)] for c in folded if (g, c) in cells]
                values.append(sum(float(v or 0) for v in got) if got else None)
            else:
                values.append(fold_values.get(g))
        rows.append({"group": g, "values": values, "rows": row_rows[g],
                     "total": row_total.get(g) if is_count else None})

    out.update({"ok": True, "columns": columns, "rows": rows,
                "grand_total": (float(grand) if is_count else None),
                "folded_columns": len(folded),
                "truncated_rows": len(row_order) - len(shown_rows)})
    return out


# ── распределение числа ─────────────────────────────────────────────────────
MAX_DIST_BINS = 40
DEFAULT_DIST_BINS = 12

# Число, записанное строкой: « 150 » станет 150, «12,5» и «по запросу» — нет.
_NUMERIC_TEXT = r"^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]+)?$"


def _dist_num(col: str) -> str:
    """Выражение «это число, иначе NULL» — и только по нему считается гистограмма.

    В собранных базах колонка `price` приходит вперемешку: SQLite хранит в
    REAL-колонке и 12.5, и «по запросу», и пустую строку. Обычный
    `AVG(price)` молча приводит текст к нулю и делит на всё число строк —
    экран показывает «средняя цена 0,4 млн» как результат. Здесь нечисловое
    значение становится NULL и попадает в отдельный счётчик `text_junk`, а
    строка, которая числом только записана, считается числом.
    """
    c = _q(col)
    return (f"CASE WHEN typeof({c}) IN ('integer', 'real')"
            f" THEN CAST({c} AS REAL)"
            f" WHEN typeof({c}) = 'text' AND TRIM({c}) <> ''"
            f" AND REGEXP('{_NUMERIC_TEXT}', TRIM({c}))"
            f" THEN CAST(TRIM({c}) AS REAL) ELSE NULL END")


def _dist_blank(col: str) -> str:
    c = _q(col)
    return f"({c} IS NULL OR TRIM(CAST({c} AS TEXT)) = '')"


def _nice_width(span: float, bins: int) -> float:
    """Ширина столбца «круглым числом»: 100, 250, 500 — а не 137,4.

    Человек читает подпись столбца и сравнивает её с ценами в таблице;
    границы, восстановленные делением диапазона на 12, для этого непригодны.
    """
    raw = float(span) / max(1, int(bins))
    if raw <= 0:
        return 0.0
    exp = math.floor(math.log10(raw))
    for mantissa in (1, 2, 2.5, 5, 10):
        candidate = mantissa * (10 ** exp)
        if candidate >= raw:
            return candidate
    return 10.0 ** (exp + 1)


def _dist_label(low: float, high: float) -> str:
    def fmt(x):
        v = round(float(x), 2)
        return f"{v:.0f}" if v == int(v) else f"{v:g}"
    return f"{fmt(low)}—{fmt(high)}"


def distribution(db_path, table: str, field: str, bins: int = DEFAULT_DIST_BINS,
                 filters=None, match: str = "AND") -> dict:
    """Столбцы частот по числовому полю плюс квартили и выбросы.

    Отвечает на вопрос, который агрегат задать не может: «средняя цена 8,4
    млн» — это ровный рынок или девять дешёвых лотов на один дорогой. Делает
    три вещи одним ответом:

    * границы столбцов короткие и круглые, каждый числовой ряд ровно в одном
      столбце, сумма столбцов равна `stats.n`;
    * мусор и пустые значения посчитаны отдельно и названы, а не приведены к
      нулю: `text_junk`, `placeholders`, `blanks`;
    * квартили (Tukey) дают забор, за которым считаются выбросы, — то есть
      ответ на «среднее тут врать будет?» лежит рядом с гистограммой.
    """
    out = {"ok": False, "table": table, "field": field, "bins": [], "stats": {},
           "sql": "", "reason": None, "reason_kind": None}
    if not field:
        raise ValueError("Нужно выбрать поле, по которому строят столбцы")
    nbins = max(2, min(MAX_DIST_BINS, int(bins or DEFAULT_DIST_BINS)))
    try:
        conn = connect_ro(db_path)
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = human_reason(getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    v = _dist_num(field)
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if table not in names:
            out["reason"] = f"В базе нет таблицы «{table}»"
            out["reason_kind"] = "broken"
            return out
        known = {c["name"] for c in _columns(conn, table)}
        if field not in known:
            raise ValueError(f"В таблице нет поля «{field}»")
        base = inline_where(conn, table, filters or [], match)
        tail = f" {base}" if base else ""
        blank = _dist_blank(field)
        stats_sql = (
            "SELECT COUNT(*) AS rows_all,"
            f" SUM(CASE WHEN ({v}) IS NOT NULL THEN 1 ELSE 0 END) AS n,"
            f" SUM(CASE WHEN {blank} THEN 1 ELSE 0 END) AS blanks,"
            f" SUM(CASE WHEN NOT ({blank}) AND ({v}) IS NULL"
            "     THEN 1 ELSE 0 END) AS text_junk,"
            f" SUM(CASE WHEN IS_PLACEHOLDER(CAST({_q(field)} AS TEXT)) = 1"
            "     THEN 1 ELSE 0 END) AS placeholders,"
            f" MIN({v}) AS lo, MAX({v}) AS hi, AVG({v}) AS mean,"
            f" MEDIAN({v}) AS med, PCT25({v}) AS p25, PCT75({v}) AS p75"
            f" FROM {_q(table)}{tail}")
        row = conn.execute(stats_sql).fetchone()
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = human_reason(getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    finally:
        conn.close()

    rows_all = int(row["rows_all"] or 0)
    n = int(row["n"] or 0)
    stats = {"rows": rows_all, "n": n, "blanks": int(row["blanks"] or 0),
             "text_junk": int(row["text_junk"] or 0),
             "placeholders": int(row["placeholders"] or 0),
             "min": row["lo"], "max": row["hi"], "mean": row["mean"],
             "median": row["med"], "p25": row["p25"], "p75": row["p75"]}
    stats["iqr"] = (float(row["p75"]) - float(row["p25"])
                    if row["p25"] is not None and row["p75"] is not None else None)
    stats["fence_low"] = (float(row["p25"]) - 1.5 * stats["iqr"]
                          if stats["iqr"] is not None else None)
    stats["fence_high"] = (float(row["p75"]) + 1.5 * stats["iqr"]
                           if stats["iqr"] is not None else None)
    out["stats"] = stats
    out["data_rows"] = rows_all

    if rows_all == 0:
        out["ok"] = True
        out["reason"] = ("В таблице нет ни одной строки" if not base else
                         "под фильтр не попало ни одной строки")
        out["reason_kind"] = "empty"
        return out
    if n == 0:
        raise ValueError(
            f"Поле «{field}» не содержит чисел: {rows_all} строк, "
            f"и все они текст или пусто. Гистограмму строят по числовому полю.")

    lo, hi = float(stats["min"]), float(stats["max"])
    width = _nice_width(hi - lo, nbins)
    if width <= 0:
        start, edges = lo, [lo, lo + 1.0]
    else:
        start = math.floor(lo / width) * width
        count = max(1, math.ceil((hi - start) / width))
        edges = [start + i * width for i in range(count + 1)]
    conn = connect_ro(db_path)
    try:
        where_num = f"({v}) IS NOT NULL"
        comb = (f"{base} AND {where_num}" if base else f"WHERE {where_num}")
        if len(edges) == 2:
            bin_expr = "0"
        else:
            arms = " ".join(f"WHEN ({v}) < {edges[i + 1]!r} THEN {i}"
                            for i in range(len(edges) - 2))
            bin_expr = f"CASE WHEN ({v}) < {edges[0]!r} THEN -1 {arms} ELSE {len(edges) - 2} END"
        sql = (f"SELECT {bin_expr} AS \"bin\", COUNT(*) AS \"count\" "
               f"FROM {_q(table)} {comb} GROUP BY 1 ORDER BY 1")
        out["sql"] = sql
        out["where"] = comb
        got = conn.execute(sql).fetchall()
        counts = {int(r["bin"]): int(r["count"]) for r in got}
        total_binned = sum(counts.values())
        out["stats"]["outside"] = counts.get(-1, 0)
        stats["spread"] = (float(stats["max"]) - float(stats["min"]))
        if stats["fence_low"] is not None:
            o = conn.execute(
                f"SELECT SUM(CASE WHEN ({v}) < {stats['fence_low']!r} THEN 1"
                f" ELSE 0 END) AS lo_out,"
                f" SUM(CASE WHEN ({v}) > {stats['fence_high']!r} THEN 1"
                " ELSE 0 END) AS hi_out "
                f"FROM {_q(table)} {comb}").fetchone()
            stats["outliers_low"] = int(o["lo_out"] or 0)
            stats["outliers_high"] = int(o["hi_out"] or 0)
            stats["outliers"] = stats["outliers_low"] + stats["outliers_high"]
        else:
            stats["outliers_low"] = stats["outliers_high"] = stats["outliers"] = 0
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = human_reason(getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    finally:
        conn.close()

    shown = []
    for i in range(len(edges) - 1):
        c = counts.get(i, 0)
        shown.append({"index": i, "low": edges[i], "high": edges[i + 1],
                      "label": _dist_label(edges[i], edges[i + 1]),
                      "count": c, "share": (c / n) if n else None})
    out.update({"ok": True, "bins": shown, "bin_width": width,
                "bins_requested": nbins, "start": start,
                "binned": total_binned,
                "numeric_text": f"числовых строк: {n} из {rows_all}"})
    if width <= 0 or hi == lo:
        out["reason"] = "все числа одинаковые — столбец один"
        out["reason_kind"] = "single"
    elif stats["outliers"]:
        out["reason"] = (f"{nf_int(stats['outliers'])} из {nf_int(n)} строк "
                         "за границами квартилей — среднему по этому полю "
                         "доверять нельзя, смотрите медиану")
        out["reason_kind"] = "skewed"
    return out


def nf_int(value: int) -> str:
    return f"{int(value):,}".replace(",", " ")


MAX_COMPARE_FIELDS = 12


def _bare_condition(conn, table, filters, match: str, side: str) -> str:
    """Условие выборки без слова WHERE — то, что вставляется в `CASE WHEN`.

    `inline_where` отдаёт готовый кусок `WHERE …`; здесь он нужен внутри
    выражения, поэтому префикс срезается. Пустой фильтр — это «вся таблица»,
    и условие для неё `1 = 1`: сравнение «все лоты против лотов со скидкой»
    законно, а не ошибка человека.
    """
    if not filters:
        return "1 = 1"
    one = next((f for f in filters if not (f.get("field") or "").strip()), None)
    if one is not None:
        raise ValueError(
            f"У {side} выборки не указано поле: фильтр собран из условия "
            f"«{(one.get('op') or 'eq')}» без поля.")
    where = inline_where(conn, table, filters, match)
    if not where:
        return "1 = 1"
    return where[len("WHERE "):].strip() if where.upper().startswith("WHERE ") else where


def compare_sql(table: str, fields, agg: str, cond_a: str, cond_b: str) -> str:
    """Один проход по таблице считает обе выборки по всем полям сразу."""
    if agg not in AGGREGATIONS:
        raise ValueError(f"Неизвестная агрегация: {agg}")
    cols = [f"SUM(CASE WHEN {cond_a} THEN 1 ELSE 0 END) AS \"a_rows\"",
            f"SUM(CASE WHEN {cond_b} THEN 1 ELSE 0 END) AS \"b_rows\"",
            f"SUM(CASE WHEN ({cond_a}) AND ({cond_b}) THEN 1 ELSE 0 END) AS \"overlap\""]
    for f in fields:
        n = _dist_num(f)
        cell = f"CASE WHEN ({cond_a}) THEN ({n}) END"
        cell_b = f"CASE WHEN ({cond_b}) THEN ({n}) END"
        cols.append(f'{AGGREGATIONS[agg].format(col=cell, num=cell)} AS "{agg}_{f}_a"')
        cols.append(f'{AGGREGATIONS[agg].format(col=cell_b, num=cell_b)} AS "{agg}_{f}_b"')
        cols.append(f'COUNT({cell}) AS "n_{f}_a"')
        cols.append(f'COUNT({cell_b}) AS "n_{f}_b"')
        junk = (f"({n} IS NULL AND NOT {_dist_blank(f)})")
        cols.append(f'SUM(CASE WHEN ({cond_a}) AND {junk} THEN 1 ELSE 0 END)'
                    f' AS "junk_{f}_a"')
        cols.append(f'SUM(CASE WHEN ({cond_b}) AND {junk} THEN 1 ELSE 0 END)'
                    f' AS "junk_{f}_b"')
    return "SELECT " + ", ".join(cols) + f" FROM {_q(table)}"


def _is_technical_field(field: str) -> bool:
    """Идентификатор — не величина.

    Покрыто и связанное поле (`provider.id`, `estate.uuid`): в собранной базе
    они приходят именно такими именами.
    """
    last = (field or "").strip().lower().rsplit(".", 1)[-1]
    return (last in ("id", "uuid") or last.endswith("_id")
            or last.endswith("_uuid"))


def compare(db_path, table: str, a=None, b=None, agg: str = "avg",
            fields=None, match: str = "AND",
            limit: int = MAX_COMPARE_FIELDS) -> dict:
    """Две выборки одной таблицы плечом к плечу — по всем числовым полям.

    Группировка отвечает «сколько в каждом статусе», разрез — «кто где». Этот
    блок отвечает на «чем одна часть таблицы отличается от другой»: для каждого
    числового поля считается одна и та же агрегатная величина в выборке A и в
    выборке B, рядом кладётся разница и, если на что делить, — процент.

    Отдельно и специально:

    * `overlap` — сколько строк попало сразу в обе выборки. Без этого счётчика
      «все лоты против лотов со скидкой» выглядит как сравнение двух
      независимых групп, хотя одна лежит внутри другой;
    * `junk_*` — сколько строк выборки держат текст вместо числа в этом поле.
      Среднее по такому полю считается по числам, а не по нулям;
    * процента нет там, где делить на ноль: `change_pct` остаётся `None`, и
      экран показывает прочерк, а не выдуманное «0%» или «∞».
    """
    out = {"ok": False, "table": table, "agg": agg,
           "agg_label": AGGREGATION_LABELS.get(agg, agg), "columns": [],
           "sql": "", "reason": None, "reason_kind": None}
    if agg not in AGGREGATIONS:
        raise ValueError(f"Неизвестная агрегация: {agg}")
    try:
        conn = connect_ro(db_path)
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = human_reason(getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if table not in names:
            out["reason"] = f"В базе нет таблицы «{table}»"
            out["reason_kind"] = "broken"
            return out
        known = {c["name"] for c in _columns(conn, table)}
        wanted = [str(f).strip() for f in (fields or []) if str(f).strip()]
        absent = [f for f in wanted if f not in known]
        if absent:
            raise ValueError("В таблице нет " + " и ".join(
                f"поля «{f}»" for f in absent))
        numeric = [c["name"] for c in _columns(conn, table)
                   if _is_numeric(conn, table, c["name"])]
        if wanted:
            not_num = [f for f in wanted if f not in numeric]
            if not_num:
                raise ValueError("Сравнивают числовые поля, а " +
                                 " и ".join(f"«{f}»" for f in not_num) +
                                 " — не число")
            chosen = wanted
        else:
            # Служебные поля не съедают предел: пока в таблице есть настоящие
            # величины, в сравнение идут они, а идентификаторы добираются в
            # остаток — иначе «среднее по id» вытесняет площади и цены.
            useful = [f for f in numeric if not _is_technical_field(f)]
            rest = [f for f in numeric if _is_technical_field(f)]
            chosen = (useful + rest)[:max(1, int(limit or MAX_COMPARE_FIELDS))]
        cond_a = _bare_condition(conn, table, a, match, "первой")
        cond_b = _bare_condition(conn, table, b, match, "второй")
        sql = compare_sql(table, chosen, agg, cond_a, cond_b)
        out["sql"] = sql
        out["filters"] = {"a": list(a or []), "b": list(b or [])}
        out["fields_total"] = len(numeric)
        out["fields_shown"] = len(chosen)
        row = conn.execute(sql).fetchone()
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = human_reason(getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    finally:
        conn.close()

    a_rows = int(row["a_rows"] or 0)
    b_rows = int(row["b_rows"] or 0)
    overlap = int(row["overlap"] or 0)
    columns = []
    for f in chosen:
        va, vb = row[f"{agg}_{f}_a"], row[f"{agg}_{f}_b"]
        delta = (float(va) - float(vb)) if (va is not None and vb is not None) else None
        pct = None
        if delta is not None and float(vb) != 0:
            pct = delta / float(vb) * 100.0
        columns.append({"field": f, "a": va, "b": vb, "delta": delta,
                        "change_pct": pct,
                        "a_count": int(row[f"n_{f}_a"] or 0),
                        "b_count": int(row[f"n_{f}_b"] or 0),
                        "a_skipped": int(row[f"junk_{f}_a"] or 0),
                        "b_skipped": int(row[f"junk_{f}_b"] or 0)})
    out.update({"ok": True, "columns": columns, "a_rows": a_rows,
                "b_rows": b_rows, "overlap": overlap,
                "independent": overlap == 0,
                "a_skipped": sum(c["a_skipped"] for c in columns
                                 if c["a_skipped"]),
                "b_skipped": sum(c["b_skipped"] for c in columns
                                 if c["b_skipped"])})
    if a_rows == 0 or b_rows == 0:
        side = ("первой" if a_rows == 0 else "второй")
        out["reason_kind"] = "empty"
        out["reason"] = (f"Под фильтр {side} выборки не попало ни одной строки"
                        " — сравнивать не с чем.")
        return out
    if overlap:
        out["reason_kind"] = "overlap"
        out["reason"] = (f"выборки пересекаются: {overlap} строк попадают "
                        "и туда, и туда — это не два независимых среза")
    return out


OPTION_LABELS = {
    "aggregations": [{"id": k, "label": v} for k, v in AGGREGATION_LABELS.items()],
    "granularities": [{"id": k, "label": v[1]} for k, v in GRANULARITY.items()],
}
