"""Сколько в поле настоящих значений: пусто, заглушка или по делу.

Почему одного процента заполнения не хватает
---------------------------------------------
«Поле заполнено на 100 %» — врёт на живых выгрузках: застройщик, у которого
нет цены, получает в цену «По запросу», и такой столбец полностью заполнен
текстом, который ничего не значит. Человек, который читает этот процент как
«данные есть», принимает решение по пустоте. Поэтому здесь три числа, и они
никогда не сворачиваются в одно:

* `empty` — в ячейке буквально ничего: NULL, пустая строка, одни пробелы;
* `stub` — текст из списка заглушек программы («По запросу», «—», «нет»,
  «н/д»); это не значение, но и не пустота — его кто-то поставил;
* `real` — всё остальное: настоящий ответ.

`0` — значение, а не пропуск: ноль в цене остаётся в `real`. Проверено тестом,
потому что соблазн отнести его к пустоте в таком отчёте первый.

Чего тут сознательно нет
------------------------
* Выборки: считается вся таблица одним запросом, поэтому цифра не зависит от
  того, какие строки попали в первые 600 (экономия «Словаря» там оправдана,
  в отчёте о пропусках — нет).
* Приговор «поле надо чинить». Пустое поле может быть нормой: графа не
  относится к этому типу записей или её не заполняют по договору. Здесь только
  цифры и источник классификации — решает человек.
* Угадывания связей и смыслов: соседний экран «📖 Словарь» показывает, описано
  ли поле и кто за него отвечает.
"""

from __future__ import annotations

import sqlite3

from redcat.data import analytics_kit
from redcat.data.do_core import DataError, _columns, connect_ro

MAX_FIELDS = 300
THIN_PERCENT = 25.0


def _q(ident: str) -> str:
    return '"' + str(ident).replace('"', '""') + '"'


def _blank(col: str) -> str:
    """Ячейка пуста по факту: NULL или только пробелы.

    NBSP сюда не входит намеренно: `TRIM()` в SQLite его не знает, а попытка
    вырезать (`REPLACE(..., char(160), '')`) стоила ещё секунды на таблице
    квартир. Ячейка из одних неразрывных пробелов поэтому попадает не в `empty`,
    а в `stub`: `IS_PLACEHOLDER` пробельные символы сворачивает, и поле с такой
    ячейкой остаётся полем без настоящих значений — на итог это не влияет.
    """
    return f"{col} IS NULL OR TRIM(CAST({col} AS TEXT)) = ''"


def _stub(col: str) -> str:
    """Ячейка не пуста, но в ней заглушка: «По запросу», «—», «нет».

    Список ведает `do_core._is_placeholder` (он же `IS_PLACEHOLDER` в SQL):
    регистр и пробелы там свёрнуты на Python, потому что `LOWER()` в SQLite не
    знает кириллицы и «По Запросу» никогда не совпало бы со списком.

    Это самый дорогой кусок ответа и он же самый нужный: вызов Python на каждую
    ячейку даёт почти всё время запроса — 7,9 с на 71 806 строках и 52 полях
    (замерено живым маршрутом, `took_ms`). Пробовали отсекать числа через
    `typeof()` до вызова функции: на этих выгрузках поля `REAL` хранят текст,
    поэтому срез не убрал ни вызова, ни секунды — только добавил их.
    """
    return f"NOT ({_blank(col)}) AND IS_PLACEHOLDER({col}) = 1"


def scan(db_path, table, max_fields: int = MAX_FIELDS) -> dict:
    out = {"ok": False, "table": (table or "").strip(), "rows": 0,
           "fields": [], "fields_n": 0, "shown": 0, "sql": "",
           "counts": {"never": 0, "stub": 0, "thin": 0, "full": 0},
           "notes": [], "reason": None, "reason_kind": None}
    if not out["table"]:
        out["reason"] = "Нужно выбрать таблицу"
        out["reason_kind"] = "broken"
        return out
    max_fields = max(1, min(int(max_fields or MAX_FIELDS), MAX_FIELDS))
    try:
        conn = connect_ro(db_path)
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    with conn:
        try:
            cols = _columns(conn, out["table"])
        except (sqlite3.Error, DataError) as e:
            out["reason"] = str(getattr(e, "message", None) or e)
            out["reason_kind"] = "broken"
            return out

        parts = ["COUNT(*)"]
        for c in cols:
            col = _q(c["name"])
            parts.append(f"SUM(CASE WHEN {_blank(col)} THEN 1 ELSE 0 END)")
            parts.append(f"SUM(CASE WHEN {_stub(col)} THEN 1 ELSE 0 END)")
        sql = (f"SELECT {', '.join(parts)}\n  FROM {_q(out['table'])}")
        out["sql"] = sql
        try:
            row = conn.execute(sql).fetchone()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out

    rows = int(row[0] or 0)
    out["rows"] = rows
    out["fields_n"] = len(cols)
    if rows == 0:
        # «в таблице нет строк» — это не «во всех полях пусто»: чинят их по-разному
        out["reason"] = (f"В таблице «{out['table']}» нет ни одной строки:"
                         " считать заполненность не по чему")
        out["reason_kind"] = "empty"
        return out

    fields = []
    for index, c in enumerate(cols):
        empty = int(row[1 + index * 2] or 0)
        stub = int(row[2 + index * 2] or 0)
        real = rows - empty - stub
        percent = round(real * 100.0 / rows, 1)
        if real == 0 and stub == 0:
            kind = "never"
        elif real == 0:
            kind = "stub"
        elif percent < THIN_PERCENT:
            kind = "thin"
        else:
            kind = "full"
        out["counts"][kind] += 1
        fields.append({"field": c["name"], "type": c["type"], "rows": rows,
                       "empty": empty, "stub": stub, "real": real,
                       "percent": percent, "kind": kind})
    # худшие сверху: отчёт читают с того места, где данных нет
    fields.sort(key=lambda f: (f["percent"], f["field"]))
    out["shown"] = min(len(fields), max_fields)
    out["fields"] = fields[:out["shown"]]
    out["ok"] = True
    out["notes"] = [f"посчитана вся таблица, а не выборка: строк: {rows},"
                    f" полей: {len(cols)}"]
    counts = out["counts"]
    gone = counts["never"] + counts["stub"]
    if gone:
        # порядок «существительное: число» держит фразу грамотной при любом
        # значении, а разбивка по сортам — при нулевом
        seg = [f"полей без настоящих значений: {gone}"]
        if counts["never"]:
            seg.append(f"пустых во всех строках: {counts['never']}")
        if counts["stub"]:
            seg.append(f"одни заглушки: {counts['stub']}")
        out["notes"].append(", ".join(seg) + " — проценты заполнения по таким"
                             " полям выглядят стоково, а данных под ними нет")
    else:
        out["notes"].append("провалов нет: в каждом поле есть настоящие"
                            " значения")
    if len(fields) > out["shown"]:
        out["notes"].append(f"список обрезан: полей показано {out['shown']}"
                            f" из {len(fields)} — худшие сверху, остальные"
                            " посчитаны, но не выданы")
    out["notes"].append("пустое поле — не всегда ошибка: графа может не"
                        " заполняться по договору или не относиться к этим"
                        " строкам; здесь только цифры")
    if counts["stub"]:
        # оговорка про список уместна там, где заглушки в ответе есть:
        # иначе человек идёт искать «По запросу» в таблице, где их нет
        out["notes"].append("заглушкой считается написание из списка проверки"
                            " качества (`quality.completeness`): «По запросу»,"
                            " «—», «нет», «н/д» — поэтому здесь и на проверке"
                            " качества эти поля считаются одинаково")
    return out
