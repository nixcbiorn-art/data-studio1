"""Уникальность полей таблицы: по какой колонне её можно опознавать.

Вопрос ставится до выбора ключа. «🕳 Провалы» считают заполненность, «👯
Дубликаты» ищут повтор по уже выбранному ключу, «📖 Словарь» описывает поле по
выборке в 600 строк. Здесь за один проход по всей таблице у каждого поля три
числа: сколько настоящих значений, сколько разных написаний и какая доля
написаний от значений. Из них следует практический ответ: годится ли поле в
ключ, годится ли оно в разрез, и не пустое ли оно вовсе.

Что блок обещает и держит
-------------------------
* считается вся таблица, а не выборка: «разных значений много» по 600 строкам
  ничего не значит на десятках тысяч;
* пустота и заглушки из зачёта вынуты тем же определением, что у «🕳 Провалов»:
  поле из «По запросу» во всех строках технически не повторяется, но ключом быть
  не может;
* `share` — доля разных написаний от настоящих строк; `share == 1` значит только
  «повторов нет», и в ключ поле идёт, когда оно ещё и полно;
* сравнение по `TRIM` и с учётом регистра: «Самолёт» и «самолёт» — два написания,
  потому что `LOWER()` в SQLite знает только латиницу;
* служебные колонки не прячутся, но и не выдаются за находку: `id` уникален по
  построению, и это сказано в примечании.
"""

from __future__ import annotations

import sqlite3

from redcat.data import analytics_kit
from redcat.data.do_core import DataError, _columns, connect_ro
from redcat.data.empty_fields import MAX_FIELDS, THIN_PERCENT, _blank, _q, _stub
from redcat.data.field_profile import _real

# ниже этого числа вариантов поле читают как словарь или разрез, а не как ключ
FEW_DISTINCT = 25

# порядок чтения списка: сверху то, чем таблицу можно опознать, снизу то, о чём
# нечего говорить
KIND_RANK = {"key": 0, "no_repeat": 1, "spread": 2, "few": 3, "dead": 4}

KIND_LABEL = {
    "key": "годится в ключ: полно и без повторов",
    "no_repeat": "повторов нет, но поле пустует местами",
    "few": "мало вариантов: разрез, не ключ",
    "spread": "вариантов много, повторы есть",
    "dead": "настоящих значений почти нет",
}


def _variants(col: str) -> str:
    """Сколько разных настоящих написаний в колонке (пустота не считается)."""
    return (f"COUNT(DISTINCT CASE WHEN {_real(col)} THEN TRIM(CAST({col}"
            f" AS TEXT)) END)")


def scan(db_path, table: str, max_fields: int = MAX_FIELDS) -> dict:
    out = {"ok": False, "table": (table or "").strip(), "rows": 0,
           "fields": [], "fields_n": 0, "shown": 0, "sql": "",
           "counts": {"key": 0, "no_repeat": 0, "few": 0, "spread": 0,
                      "dead": 0},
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
            msg = str(getattr(e, "message", None) or e)
            # имя таблицы в причине важнее красивого текста: без него непонятно,
            # какую из двадцати таблиц программа не смогла прочесть
            out["reason"] = msg if out["table"] in msg else (
                f"{msg} (таблица: {out['table']})")
            out["reason_kind"] = "broken"
            return out

        parts = ["COUNT(*)"]
        for c in cols:
            col = _q(c["name"])
            parts.append(f"SUM(CASE WHEN {_blank(col)} THEN 1 ELSE 0 END)")
            parts.append(f"SUM(CASE WHEN {_stub(col)} THEN 1 ELSE 0 END)")
            parts.append(_variants(col))
        sql = f"SELECT {', '.join(parts)}\n  FROM {_q(out['table'])}"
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
        # «уникальных полей нет» было бы неправдой: считать нечего, а не нечего
        out["reason"] = (f"В таблице «{out['table']}» нет ни одной строки:"
                         " уникальность поля по ней не проверить")
        out["reason_kind"] = "empty"
        return out

    fields = []
    for index, c in enumerate(cols):
        empty = int(row[1 + index * 3] or 0)
        stub = int(row[2 + index * 3] or 0)
        distinct = int(row[3 + index * 3] or 0)
        real = rows - empty - stub
        share = (distinct / real) if real else 0.0
        if real == 0 or real * 100.0 / rows < THIN_PERCENT:
            kind = "dead"
        elif distinct == real and real == rows:
            kind = "key"
        elif distinct == real:
            kind = "no_repeat"
        elif distinct <= FEW_DISTINCT:
            kind = "few"
        else:
            kind = "spread"
        out["counts"][kind] += 1
        fields.append({"field": c["name"], "type": c["type"], "rows": rows,
                       "empty": empty, "stub": stub, "real": real,
                       "distinct": distinct, "share": share,
                       "no_repeats": distinct == real, "kind": kind,
                       "label": KIND_LABEL[kind]})
    # читать начинают сверху: там те поля, за которые таблица держится
    fields.sort(key=lambda f: (KIND_RANK[f["kind"]], -f["share"], f["field"]))
    out["shown"] = min(len(fields), max_fields)
    out["fields"] = fields[:out["shown"]]
    out["ok"] = True
    out["notes"] = _notes(out)
    return out


def _notes(out) -> list:
    notes = [f"посчитана вся таблица, а не выборка: строк: {out['rows']},"
             f" полей: {out['fields_n']}"]
    keys = [f["field"] for f in out["fields"] if f["kind"] == "key"]
    if keys:
        shown = ", ".join(keys[:8]) + (" …" if len(keys) > 8 else "")
        notes.append(f"полей без единого повтора и полных: {len(keys)} —"
                     f" {shown}; именно они годятся в ключ и в связи")
    else:
        notes.append("полных полей без повторов нет: ключ по этой таблице"
                     " придётся собирать из нескольких полей")
    if "id" in [f["field"] for f in out["fields"]]:
        notes.append("`id` уникален по построению и находкой не является:"
                     " сравнивать строки по нему — то же самое, что сравнивать"
                     " их по порядку в файле")
    if out["counts"]["dead"]:
        notes.append(f"полей без настоящих значений: {out['counts']['dead']}"
                     " — у них разность написаний нулевая, и в таблицу они"
                     " попали, чтобы провал был виден")
    if out["shown"] < out["fields_n"]:
        notes.append(f"список обрезан: полей показано {out['shown']} из"
                     f" {out['fields_n']} — лучшие сверху, остальные посчитаны,"
                     " но не выданы")
    notes.append("«повторов нет» и «годится в ключ» — разные вещи: поле без"
                 " повторов, где половина строк пустая, в ключе теряет эти"
                 " строки молча")
    notes.append("сравнение по TRIM и с учётом регистра: «Самолёт» и «самолёт»"
                 " — два написания, потому что LOWER() в SQLite не знает"
                 " кириллицы; из-за этого написаний получается больше")
    return notes
