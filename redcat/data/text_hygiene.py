"""Гигиена текста: мусор вокруг букв в текстовых полях таблицы.

Пустоту считают «🕳 Провалы», форму написания — «🅵 Формы». Между ними лежит
то, что ни один из них не видит: «Самолёт  » с двумя пробелами на конце,
перенос строки из выгрузки, `&nbsp;` вместо пробела, `<br>` внутри названия,
неразрывный пробел, от которого `TRIM` не спасает, и латинская «c» внутри
кириллического слова — глазами её не заметить, а поиск по такой строке не
находит ничего. Значение при этом остаётся «приличным»: форма та же, поле не
пустое, уникальность не нарушена — но группировка, поиск и сравнение двух
выборок по такому полю расходятся.

Как это считается
-----------------
Один проход по таблице: для каждого текстового поля каждая проверка даёт счёт
строк и один пример найденного написания. Признак вычисляется на строку один раз
во внутреннем запросе, наружные столбцы только складывают готовые флаги — иначе
то же условие переписывалось бы двадцать два раза на поле, и большая таблица
ждала бы ответа вдвое дольше. Грязью считаются только настоящие значения —
пустота и заглушки («По запросу», «-») остаются «🕳 Провалам»: у них свой
вопрос. Числовые колонки не проверяются: быть «грязной по краям» число не может,
а `CAST` цены к тексту породил бы находки, которых нет.
"""

from __future__ import annotations

import sqlite3

from redcat.data import analytics_kit
from redcat.data.do_core import DataError, _columns, connect_ro
from redcat.data.empty_fields import _q
from redcat.data.field_profile import _real

MAX_FIELDS = 40            # 40 полей × 10 проверок × 2 столбца — уже 800
                           # выражений на строку: шире — только медленнее

# чем именно «по краям» может быть испорчено значение: обычный TRIM знает
# только пробел, а в выгрузке по краям живёт и неразрывный пробел, и табуляция
_EDGE = "char(9) || char(10) || char(13) || char(32) || char(160)"

# (ключ, метка, условие) — условие пишется по тексту значения `v`
DEFECTS = (
    ("edge_spaces", "пробел или перенос по краям",
     lambda v: f"TRIM({v}, {_EDGE}) <> {v}"),
    ("double_space", "два пробела подряд внутри",
     lambda v: f"INSTR(TRIM({v}, {_EDGE}), '  ') > 0"),
    ("nbsp", "неразрывный пробел",
     lambda v: f"INSTR({v}, char(160)) > 0"),
    ("newline", "перенос строки",
     lambda v: f"(INSTR({v}, char(10)) > 0 OR INSTR({v}, char(13)) > 0)"),
    ("tab", "табуляция",
     lambda v: f"INSTR({v}, char(9)) > 0"),
    ("html_tag", "HTML-тег",
     lambda v: f"{v} GLOB '*<[a-zA-Z/!]*'"),
    ("entity", "сущность вида &nbsp;",
     lambda v: f"{v} GLOB '*&[a-zA-Z#]*;*'"),
    ("zero_width", "невидимый символ",
     lambda v: "(" + " OR ".join(f"INSTR({v}, char({code})) > 0"
                                 for code in (8203, 8204, 8205, 65279)) + ")"),
    ("repeat_punct", "повтор знака препинания",
     lambda v: "(" + " OR ".join(f"INSTR({v}, '{ch}') > 0"
                                 for ch in ("!!", "??", ",,", "..")) + ")"),
    ("mixed_script", "латиница и кириллица слитно",
     lambda v: f"REGEXP('[A-Za-z][А-Яа-яЁё]|[А-Яа-яЁё][A-Za-z]', {v}) = 1"),
)

VERDICT_LABELS = {"dirty": "есть замечания", "clean": "чисто",
                  "empty": "нет настоящих значений"}


def _shown(value) -> str | None:
    """Как показать найденное написание: переносы видимы, длина ограничена."""
    if value is None:
        return None
    text = str(value).replace("\r", "").replace("\n", "↵").replace("\t", "⇥")
    return text if len(text) <= 60 else text[:60] + "…"


def _is_text_type(declared: str) -> bool:
    """Текстовая ли колонка — по тому же правилу, что у `do_core._is_numeric`."""
    return not any(t in (declared or "") for t in ("INT", "REAL", "NUM",
                                                   "FLOA", "DOUB"))


def scan(db_path, table: str, fields=None,
         max_fields: int = MAX_FIELDS) -> dict:
    out = {"ok": False, "table": (table or "").strip(), "rows": 0,
           "fields": [], "fields_n": 0, "skipped_fields": 0,
           "numeric_n": 0, "clean_n": 0, "dirty_n": 0, "totals": {},
           "sql": "", "notes": [], "reason": None, "reason_kind": None}
    if not out["table"]:
        out["reason"] = "Нужно выбрать таблицу: мусор в написании ищется" \
                        " в полях конкретной таблицы"
        out["reason_kind"] = "no_table"
        return out

    with connect_ro(db_path) as conn:
        try:
            cols = _columns(conn, out["table"])
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out

        types = {c["name"]: c["type"] for c in cols}
        wanted = [f.strip() for f in (fields or []) if f and f.strip()]
        text_cols = [c["name"] for c in cols if _is_text_type(c["type"])]
        out["numeric_n"] = len(cols) - len(text_cols)
        if wanted:
            known = set(text_cols)
            text_cols = [n for n in wanted if n in known]
            missing = [n for n in wanted if n not in known]
            if missing:
                out["notes"].append(
                    "полей нет среди текстовых таблицы: "
                    + ", ".join(missing) + " — они в ответе не участвуют")
        if not text_cols:
            out["reason"] = ("в таблице нет ни одного текстового поля:"
                             " искать мусор в написании негде")
            out["reason_kind"] = "no_text"
            return out
        if len(text_cols) > max_fields:
            out["skipped_fields"] = len(text_cols) - max_fields
            text_cols = text_cols[:max_fields]

        try:
            out["rows"] = int(conn.execute(
                f"SELECT COUNT(*) FROM {_q(out['table'])}").fetchone()[0])
        except sqlite3.Error as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out
        if out["rows"] == 0:
            out["reason"] = (f"В таблице «{out['table']}» нет ни одной строки:"
                             " проверять написание не на чем")
            out["reason_kind"] = "empty"
            return out

        # ── один проход: флаг по каждой проверке считается во внутреннем
        #    запросе один раз на строку, внешний только складывает готовые
        #    столбцы. Плоский вариант (то же условие в счётчике и в примере)
        #    переписывает поле двадцать два раза на строку: на 71 806 строках
        #    и двенадцати полях это 43 с против 6,3 с здесь. `LIMIT -1` держит
        #    внутренний запрос отдельным: без него планировщик разворачивает
        #    подзапрос обратно и дубликаты возвращаются.
        inner, outer = [], []
        for i, name in enumerate(text_cols):
            col = _q(name)
            v = f"CAST({col} AS TEXT)"
            inner.append(f"{_real(col)} AS \"g{i}\"")
            inner.append(f"{v} AS \"t{i}\"")
            for key, _, cond in DEFECTS:
                inner.append(f"({cond(v)}) AS \"f{i}_{key}\"")
            outer.append(f"SUM(CASE WHEN \"g{i}\" THEN 1 ELSE 0 END)"
                         f" AS \"r{i}\"")
            dirty = " OR ".join(f"\"f{i}_{key}\"" for key, _, _ in DEFECTS)
            outer.append(f"SUM(CASE WHEN \"g{i}\" AND ({dirty}) THEN 1"
                         f" ELSE 0 END) AS \"d{i}\"")
            for key, _, _ in DEFECTS:
                flag = f"\"g{i}\" AND \"f{i}_{key}\""
                outer.append(f"SUM(CASE WHEN {flag} THEN 1 ELSE 0 END)"
                             f" AS \"{i}_{key}\"")
                outer.append(f"MIN(CASE WHEN {flag} THEN \"t{i}\" END)"
                             f" AS \"{i}_{key}e\"")
        sql = (f"SELECT {', '.join(outer)}\n"
               f"  FROM (SELECT {', '.join(inner)}\n"
               f"        FROM {_q(out['table'])} LIMIT -1)")
        out["sql"] = sql
        try:
            census = conn.execute(sql).fetchone()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out

        fields_out = []
        totals = {key: 0 for key, _, _ in DEFECTS}
        for i, name in enumerate(text_cols):
            real = int(census[f"r{i}"] or 0)
            dirty = int(census[f"d{i}"] or 0)
            defects = []
            for key, label, _ in DEFECTS:
                rows = int(census[f"{i}_{key}"] or 0)
                totals[key] += rows
                defects.append({"defect": key, "label": label, "rows": rows,
                                "share": round(rows * 100.0 / real, 1)
                                if real else 0.0,
                                "example": _shown(census[f"{i}_{key}e"])})
            verdict = ("empty" if real == 0 else
                       "dirty" if dirty else "clean")
            if verdict == "dirty":
                out["dirty_n"] += 1
            elif verdict == "clean":
                out["clean_n"] += 1
            fields_out.append({
                "field": name, "type": types.get(name, ""), "real": real,
                "dirty_rows": dirty,
                "share": round(dirty * 100.0 / real, 1) if real else 0.0,
                "verdict": verdict, "label": VERDICT_LABELS[verdict],
                "defects": defects})

        rank = {"dirty": 0, "clean": 1, "empty": 2}
        fields_out.sort(key=lambda f: (rank[f["verdict"]], -f["dirty_rows"],
                                       -f["share"], f["field"]))
        out["fields"] = fields_out
        out["fields_n"] = len(fields_out)
        out["totals"] = {k: v for k, v in totals.items() if v}

    notes = [f"посчитана вся таблица, а не выборка: строк: {out['rows']},"
             f" текстовых полей переписано: {out['fields_n']}"]
    if out["skipped_fields"]:
        notes.append(f"текстовых полей больше, чем переписано: ещё"
                     f" {out['skipped_fields']} обрезаны по пределу —"
                     " поднимите «полей», если нужны все")
    if out["numeric_n"]:
        notes.append(f"числовых полей не касались: {out['numeric_n']} — число"
                     " не может быть «грязным по краям», а приводить его к"
                     " тексту значило бы искать то, чего там нет")
    notes.append("грязью считаются только настоящие значения: пустота и"
                 " заглушки («По запросу», «-») — вопрос «🕳 Провалов»,"
                 " а не этого экрана")
    notes.append("пробел по краям считается вместе с неразрывным пробелом,"
                 " табуляцией и переносом: обычный TRIM от неразрывного"
                 " не спасает")
    notes.append("HTML ищется по «<» с буквой, слэшем или «!» после:"
                 " «a < b» тегом не станет; сущность — знак «&» с «;»"
                 " дальше, и редкий текст вида «Иван & Пётр;» попадёт"
                 " вместе с &nbsp; — это подсказка, а не приговор")
    notes.append("смешение алфавитов — подсказка, а не приговор: бренд"
                 " «Eurodom» нормален, «caмолёт» с латинской «c» — нет")
    notes.append("строка с двумя замечаниями попала в оба счётчика и один"
                 " раз в общий счёт строк поля: складывать счётчики между"
                 " собой нельзя")
    out["notes"] = out["notes"] + notes
    out["ok"] = True
    return out
