"""Порядок величин в числовых полях: где число записано в других единицах.

Цена в тысячах рядом с ценой в миллионах, площадь в сантиметрах рядом с метрами,
срок в днях рядом со сроками в месяцах — написания у всех одинаковые (обычное
число), и ни «🔑 Уникальность», ни «🅵 Формы» такую подмену не видят: написание-то
одно и то же. Здесь поле смотрит на величину: за основу берётся медиана, и
считаются строки, у которых значение на порядок (в десять раз) ниже или выше неё.

Как это считается
-----------------
Числовое выражение берётся у `do_core._col_sql` — то же, чем пользуются
SQL-читалка и статистика: «12 500 000» строкой и «12,5» с запятой считаются
числами, «По запросу» и «-» — не считаются. Поле судится только когда настоящие
значения (по определениям «🕳 Провалов») и правда все как числа, и таких не
меньше `MIN_VALUES`: смешанная колонка получает вердикт «не число», а не медиану
по уцелевшей части. Таблица считается целиком; второй проход по таблице делается
только если нашлись подозрительные поля — там, где порядок ровно один, программа
ограничивается одним проходом.
"""

from __future__ import annotations

import sqlite3

from redcat.data import analytics_kit
from redcat.data.do_core import (DataError, _col_sql, _columns, _numeric_text,
                                 connect_ro)
from redcat.data.empty_fields import _q
from redcat.data.field_profile import _real

MAX_FIELDS = 60            # предельная ширина переписи: 60 полей — это уже
                           # два прохода по таблице, а не «сколько влезет»
MIN_VALUES = 20            # ниже этого о порядке судить нечем
RATIO = 10.0               # «на порядок» = в десять раз
SPLIT_PERCENT = 1.0        # доля строк, при которой это уже «две популяции»

VERDICT_RANK = {"split": 0, "edge": 1, "even": 2, "undef": 3, "thin": 4,
                "not_number": 5, "not_measure": 6}
LABELS = {"split": "две популяции", "edge": "крайний случай",
          "even": "один порядок", "undef": "медиана ноль",
          "thin": "мало значений", "not_number": "не число",
          "not_measure": "идентификатор, не величина"}

# «в значении одно число»: после чистки do_core остаётся знак, цифры и одна
# точка. «30.12.2026» после чистки — «30.12.2026»: CAST даёт 30.12, и колонка
# срока получила бы «порядок величин» там, где чисел нет вовсе. То же и с
# «2026-12-30»: дефисы чистка не трогает, а CAST по первой цифре даёт 2026.
# Проверка собрана на GLOB, а не на REGEXP: регистронезависимый вызов Python
# на каждую строку удвоил бы время переписи большой таблицы, а GLOB считает
# SQLite сам.
_SHAPE_OK = ("{c} GLOB '*[0-9]*'"                    # хоть одна цифра есть
             " AND SUBSTR({c}, 1, 1) GLOB '[0-9.+-]'"  # начинается с числа
             " AND SUBSTR({c}, 2) NOT GLOB '*[-+]*'"   # знак только в начале
             " AND {c} NOT GLOB '*.*.*'")              # точка не вторая
_ID_SUFFIXES = ("_id", "_ids")


def _lit(value) -> str:
    """Число в текст запроса: ровно то, чем оно участвовало в сравнении."""
    return repr(float(value))


def _is_identifier(name: str) -> bool:
    low = str(name).lower()
    return low in ("id", "uuid", "uid") or low.endswith(_ID_SUFFIXES)


def _num(conn, table, name) -> tuple:
    """(обычное выражение, числовое) — число do_core, но только по одной форме.

    Берётся `_col_sql` (то же выражение, что у SQL-читалки и статистики), и к
    нему добавляется проверка формы: с двумя разделителями значение не число,
    каким бы `CAST` для него ни был. Колонке, которая и так числовая (`_col_sql`
    отдаёт её без приведения), проверка не нужна: `CAST(1e+16 AS TEXT)` —
    «1.0e+16», и текстовая форма съела бы настоящие числа.
    """
    plain, num = _col_sql(conn, table, name)
    if num == plain:
        return plain, num
    clean = _numeric_text(plain)
    return plain, (f"CASE WHEN {_SHAPE_OK.format(c=clean)} THEN {num} END")


def scan(db_path, table: str, fields=None, max_fields: int = MAX_FIELDS) -> dict:
    out = {"ok": False, "table": (table or "").strip(), "rows": 0,
           "fields": [], "fields_n": 0, "skipped_fields": 0, "numeric_n": 0,
           "ids_n": 0,
           "splits": 0, "edges": 0, "sql": "", "pass2_sql": "",
           "notes": [], "reason": None, "reason_kind": None}
    if not out["table"]:
        out["reason"] = "Нужно выбрать таблицу"
        out["reason_kind"] = "broken"
        return out
    wanted = []
    for f in (fields or []):
        name = str(f).strip() if f is not None else ""
        if name and name not in wanted:
            wanted.append(name)
    cap = max(1, min(int(max_fields or MAX_FIELDS), MAX_FIELDS))
    try:
        conn = connect_ro(db_path)
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    with conn:
        try:
            colinfo = _columns(conn, out["table"])
        except (sqlite3.Error, DataError) as e:
            out["reason"] = str(getattr(e, "message", None) or e)
            out["reason_kind"] = "broken"
            return out
        cols = [c["name"] for c in colinfo]
        types = {c["name"]: (c["type"] or "") for c in colinfo}
        if wanted:
            missing = [w for w in wanted if w not in cols]
            if missing:
                out["reason"] = (f"В таблице «{out['table']}» нет поля"
                                 f" «{missing[0]}»")
                out["reason_kind"] = "broken"
                return out
            chosen = wanted
        else:
            chosen = cols
        if len(chosen) > cap:
            out["skipped_fields"] = len(chosen) - cap
            chosen = chosen[:cap]
        try:
            rows = int(conn.execute(
                f"SELECT COUNT(*) FROM {_q(out['table'])}").fetchone()[0])
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out
        out["rows"] = rows
        if rows == 0:
            out["reason"] = (f"В таблице «{out['table']}» нет ни одной строки:"
                             " порядок величин считать не по чему")
            out["reason_kind"] = "empty"
            return out

        # ── проход 1: минимум, медиана, максимум и счёт по каждому полю ──
        exprs = []
        parts = []
        for i, name in enumerate(chosen):
            plain, num = _num(conn, out["table"], name)
            exprs.append(num)
            parts.append(f"SUM(CASE WHEN {_real(plain)} THEN 1 ELSE 0 END)"
                         f" AS \"r{i}\"")
            parts.append(f"COUNT({num}) AS \"n{i}\"")
            parts.append(f"MIN({num}) AS \"mn{i}\"")
            parts.append(f"MAX({num}) AS \"mx{i}\"")
            parts.append(f"MEDIAN({num}) AS \"md{i}\"")
        sql = (f"SELECT {', '.join(parts)}\n  FROM {_q(out['table'])}")
        out["sql"] = sql
        try:
            census = conn.execute(sql).fetchone()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out

        fields_out = []
        flagged = []
        for i, name in enumerate(chosen):
            real = int(census[f"r{i}"] or 0)
            vals = int(census[f"n{i}"] or 0)
            low = census[f"mn{i}"]
            high = census[f"mx{i}"]
            med = census[f"md{i}"]
            item = {"field": name, "type": types.get(name, ""),
                    "real": real, "values": vals,
                    "min": None if low is None else float(low),
                    "max": None if high is None else float(high),
                    "median": None if med is None else float(med),
                    "below": None, "above": None,
                    "share_below": None, "share_above": None,
                    "numeric": vals >= MIN_VALUES and vals == real,
                    "verdict": None}
            if _is_identifier(name):
                # номера строк и внешние ключи — не величина: их разброс
                # говорит о том, как росла база, а не о подмене единиц
                item["verdict"] = "not_measure"
                out["ids_n"] += 1
                fields_out.append(item)
                continue
            if not item["numeric"]:
                item["verdict"] = ("thin" if 0 < vals < MIN_VALUES and
                                   vals == real else "not_number")
                if item["verdict"] == "not_number":
                    # медиана по уцелевшей части смешанной колонки была бы
                    # полу-правдой: показывать её нельзя, её нет в ответе
                    item["min"] = item["max"] = item["median"] = None
                fields_out.append(item)
                continue
            out["numeric_n"] += 1
            if item["median"] is None or item["median"] <= 0:
                # ноль и отрицательная медиана: делить на порядок нельзя,
                # и врать про «тихо» тоже нельзя
                item["verdict"] = "undef"
                fields_out.append(item)
                continue
            flagged.append((i, item))
            fields_out.append(item)
            item["_lo"] = item["median"] / RATIO
            item["_hi"] = item["median"] * RATIO
            item["verdict"] = "even"      # решит проход 2

        # ── проход 2: только по полям, где extremes выходят за порядок ──
        watch = [(i, it) for i, it in flagged
                 if (it["min"] is not None and it["min"] <= it["_lo"])
                 or (it["max"] is not None and it["max"] >= it["_hi"])]
        if watch:
            sel = []
            inner = []
            for i, it in watch:
                sel.append(
                    f"SUM(CASE WHEN \"v{i}\" <= {_lit(it['_lo'])}"
                    f" THEN 1 ELSE 0 END) AS \"below{i}\",\n"
                    f"       SUM(CASE WHEN \"v{i}\" >= {_lit(it['_hi'])}"
                    f" THEN 1 ELSE 0 END) AS \"above{i}\"")
                inner.append(f"{exprs[i]} AS \"v{i}\"")
            pass2 = (f"SELECT {', '.join(sel)}\n"
                     f"  FROM (SELECT {', '.join(inner)}\n"
                     f"          FROM {_q(out['table'])})")
            out["pass2_sql"] = pass2
            try:
                got = conn.execute(pass2).fetchone()
            except (sqlite3.Error, DataError) as e:
                out["reason"] = analytics_kit.human_reason(
                    getattr(e, "message", None) or str(e))
                out["reason_kind"] = "broken"
                return out
            for i, it in watch:
                below = int(got[f"below{i}"] or 0)
                above = int(got[f"above{i}"] or 0)
                it["below"] = below
                it["above"] = above
                it["share_below"] = below / it["values"]
                it["share_above"] = above / it["values"]
                share = (below + above) * 100.0 / it["values"]
                if below + above == 0:
                    it["verdict"] = "even"
                elif share >= SPLIT_PERCENT:
                    it["verdict"] = "split"
                else:
                    it["verdict"] = "edge"
        for i, it in flagged:
            if it["below"] is None:
                it["below"] = 0
                it["above"] = 0
                it["share_below"] = 0.0
                it["share_above"] = 0.0
            it.pop("_lo", None)
            it.pop("_hi", None)
            if it["verdict"] == "split":
                out["splits"] += 1
            elif it["verdict"] == "edge":
                out["edges"] += 1

    for it in fields_out:
        it["label"] = LABELS.get(it["verdict"], it["verdict"])
    fields_out.sort(key=lambda it: (VERDICT_RANK.get(it["verdict"], 9),
                                    -(it["below"] or 0) - (it["above"] or 0),
                                    -int(it["median"] or 0), it["field"]))
    out["fields"] = fields_out
    out["fields_n"] = len(fields_out)
    out["ok"] = True
    out["notes"] = _notes(out)
    return out


def _notes(out) -> list:
    notes = [f"посчитана вся таблица, а не выборка: строк: {out['rows']},"
             f" полей переписано: {out['fields_n']}"]
    if out["splits"]:
        notes.append(f"полей с двумя порядками величин: {out['splits']} — это"
                     " кандидаты на ошибку единиц, а не приговор: разный порядок"
                     " бывает и у разных типов объектов")
    else:
        notes.append("ни в одном числовом поле значений на порядок ниже или"
                     " выше медианы не нашлось")
    if out["edges"]:
        notes.append(f"полей с единичным крайним случаем: {out['edges']} —"
                     " обычно это одна строка, а не системная подмена единиц")
    not_num = [it for it in out["fields"] if it["verdict"] == "not_number"]
    if not_num:
        notes.append(f"полей не числовых в смысле порядка: {len(not_num)} —"
                     " среди настоящих значений есть написание, которое числом"
                     " не является, и смешанную колонку программа не судит")
    if out["ids_n"]:
        notes.append(f"полей, которые не величины, а идентификаторы:"
                     f" {out['ids_n']} — разброс номеров строк и внешних"
                     " ключей говорит о том, как росла база, а не о подмене"
                     " единиц")
    undef = [it for it in out["fields"] if it["verdict"] == "undef"]
    if undef:
        notes.append(f"полей с нулевой медианой: {len(undef)} — порядок величин"
                     " относительно нуля не считается, там нужен разбор"
                     " значений, а не масштаб")
    if out["skipped_fields"]:
        notes.append(f"перепись обрезана: посчитано полей: {out['fields_n']},"
                     f" не посчитано: {out['skipped_fields']}")
    notes.append("за основу принята медиана, а не среднее: среднее на поле"
                 " из «90 миллионов и один ноль» утянулось бы к нулю")
    notes.append(f"порог — в {RATIO:g} раз от медианы: значение ровно в десять"
                 " раз ниже или выше неё попадает в счёт")
    notes.append("число берётся тем же выражением, что у SQL-читалки: строка"
                 " «12 500 000» и «12,5» — числа, «По запросу» и «-» — не числа;"
                 " дата («30.12.2026», «2026-12-30») — тоже не число, каким бы"
                 " CAST для неё ни был")
    return notes
