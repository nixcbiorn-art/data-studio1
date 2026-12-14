"""Профиль одного поля: перепись настоящих значений по всей таблице.

Зачем отдельный блок, если есть «📖 Словарь»
--------------------------------------------
Словарь даёт число разных значений и примеры, но считает их по выборке в 600
строк — для описания колонки эта экономия оправдана. На живой таблице из 71 806
квартир выборка врёт про редкие значения ровно так же, как врёт процент
заполненности, а редкие значения и есть грязь: два десятка написаний одного
застройщика, восемнадцать из них встречаются по одному разу. Профиль поля
считает всю таблицу целиком и отвечает на другой вопрос: из чего поле состоит,
когда отбросить пустоту и заглушки.

Что блок обещает и держит
-------------------------
* настоящие значения: пустота и заглушки (`IS_PLACEHOLDER`) в перепись не
  попадают — поле «заполнено на 100 %» из «По запросу» даёт пустой хвост, а не
  иллюзию разнообразия;
* `0` остаётся значением: нулевая цена — настоящий ответ, он в `top`;
* длинный хвост посчитан: `singletons` — сколько разных значений встречается
  ровно один раз; по нему видно, что поле надо чистить;
* худшее сверху: `top` отсортирован по убыванию доли, доли в сумме дают 1;
* числовое поле несёт разброс (`stats` из того же запроса, что и гистограмма
  аналитики); у текстового `stats` равен `None`, а не нулям;
* срез честно признан: когда разных значений больше, чем просили показать,
  `others` и примечание говорят, что остальные посчитаны, но не выданы;
* пустая таблица отличается от поля без значений: «строк нет» и «все значения
  заглушки» — разное, и чинят его по-разному.

Граница переписи
----------------
Значения группируются по `TRIM(CAST(col AS TEXT))`: ведущие и хвостовые пробелы
сворачиваются (их разница — техническая), а написания внутри — регистр, пунктуация,
опечатки — остаются разными. Именно поэтому видно 240 вариантов одного имени.
"""

from __future__ import annotations

import sqlite3

from redcat.data import analytics_kit, field_semantics
from redcat.data.do_core import DataError, _columns, connect_ro
from redcat.data.empty_fields import THIN_PERCENT, _blank, _q, _stub

TOP_DEFAULT = 30
TOP_MAX = 200
NUM_SAMPLE = 500
# то же распознавание числа, что и в гистограмме аналитики: чтобы поле, которое
# профиль назвал числовым, и аналитика посчитала числовым, а не разошлась
_NUM_RE = r"^[+-]?([0-9]+([.][0-9]*)?|[.][0-9]+)([eE][+-]?[0-9]+)?$"


def _real(col: str) -> str:
    """Настоящее значение: не пусто и не заглушка."""
    return f"NOT ({_blank(col)}) AND IS_PLACEHOLDER({col}) = 0"


def _group(col: str) -> str:
    return f"TRIM(CAST({col} AS TEXT))"


def _percent(part: int, whole: int) -> float:
    return round(part * 100.0 / whole, 1) if whole else 0.0


def profile(db_path, table: str, field: str, top: int = TOP_DEFAULT) -> dict:
    out = {"ok": False, "table": (table or "").strip(),
           "field": (field or "").strip(), "rows": 0,
           "fill": {"empty": 0, "stub": 0, "real": 0, "percent": 0.0,
                    "kind": None},
           "distinct": 0, "singletons": 0, "top": [], "shown": 0,
           "others": 0, "numeric": False, "stats": None, "sql": "",
           "notes": [], "reason": None, "reason_kind": None}
    if not out["table"] or not out["field"]:
        out["reason"] = "Нужны таблица и поле"
        out["reason_kind"] = "broken"
        return out
    cap = max(1, min(int(top or TOP_DEFAULT), TOP_MAX))
    try:
        conn = connect_ro(db_path)
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    col = _q(out["field"])
    # один `with conn:` на все чтения: `_ClosingConnection` закрывает базу на
    # выходе из блока, а не только коммитит — повторный вход был бы «closed database»
    with conn:
        try:
            cols = {c["name"] for c in _columns(conn, out["table"])}
        except (sqlite3.Error, DataError) as e:
            out["reason"] = str(getattr(e, "message", None) or e)
            out["reason_kind"] = "broken"
            return out
        if out["field"] not in cols:
            out["reason"] = (f"В таблице «{out['table']}» нет поля "
                             f"«{out['field']}»")
            out["reason_kind"] = "broken"
            return out

        # 1) заполненность одного поля
        fill_sql = (f"SELECT COUNT(*),\n"
                    f"       SUM(CASE WHEN {_blank(col)} THEN 1 ELSE 0 END),\n"
                    f"       SUM(CASE WHEN {_stub(col)} THEN 1 ELSE 0 END)\n"
                    f"  FROM {_q(out['table'])}")
        try:
            row = conn.execute(fill_sql).fetchone()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out
        rows = int(row[0] or 0)
        out["rows"] = rows
        if rows == 0:
            out["reason"] = (f"В таблице «{out['table']}» нет ни одной строки:"
                             " профилировать поле не по чему")
            out["reason_kind"] = "empty"
            return out

        empty = int(row[1] or 0)
        stub = int(row[2] or 0)
        real = rows - empty - stub
        percent = _percent(real, rows)
        kind = ("never" if real == 0 and stub == 0 else
                "stub" if real == 0 else
                "thin" if percent < THIN_PERCENT else "full")
        out["fill"] = {"empty": empty, "stub": stub, "real": real,
                       "percent": percent, "kind": kind}

        # 2) перепись настоящих значений: distinct + одиночки одним запросом
        census = (f"SELECT COUNT(*), SUM(CASE WHEN c = 1 THEN 1 ELSE 0 END)\n"
                  f"  FROM (SELECT {_group(col)} AS v, COUNT(*) AS c\n"
                  f"          FROM {_q(out['table'])}\n"
                  f"         WHERE {_real(col)}\n"
                  f"         GROUP BY v)")
        out["sql"] = census
        try:
            agg = conn.execute(census).fetchone()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out
        out["distinct"] = int(agg[0] or 0)
        out["singletons"] = int(agg[1] or 0)

        if out["distinct"]:
            topsql = (f"SELECT {_group(col)} AS v, COUNT(*) AS c\n"
                      f"  FROM {_q(out['table'])}\n"
                      f" WHERE {_real(col)}\n"
                      f" GROUP BY v\n"
                      f" ORDER BY c DESC, v\n LIMIT {cap}")
            try:
                listed = conn.execute(topsql).fetchall()
            except (sqlite3.Error, DataError) as e:
                out["reason"] = analytics_kit.human_reason(
                    getattr(e, "message", None) or str(e))
                out["reason_kind"] = "broken"
                return out
            out["top"] = [{"value": v, "count": int(c),
                           "share": (int(c) / real) if real else 0.0}
                          for v, c in listed]
            out["shown"] = len(out["top"])
            out["others"] = max(out["distinct"] - out["shown"], 0)

        # 3) числовость определяется по значениям, а не по объявленному типу:
        # в живых выгрузках `price_m2` объявлен TEXT, а хранит «109022.56».
        # Проба по первым строкам настоящих значений: поле считается числовым,
        # только если в пробе нет ни одного не-числа — иначе разброс по смешанной
        # колонне («цена» рядом со «договорной») соврал бы про медиану.
        sample = (f"SELECT COUNT(*),\n"
                  f"       SUM(CASE WHEN {col} IS NOT NULL\n"
                  f"                 AND (typeof({col}) IN ('integer','real')\n"
                  f"                      OR (typeof({col}) = 'text'\n"
                  f"                          AND TRIM({col}) <> ''\n"
                  f"                          AND REGEXP('{_NUM_RE}', TRIM({col}))))"
                  f"            THEN 1 ELSE 0 END)\n"
                  f"  FROM (SELECT {col} FROM {_q(out['table'])}\n"
                  f"         WHERE {_real(col)} LIMIT {NUM_SAMPLE})")
        try:
            seen = conn.execute(sample).fetchone()
        except (sqlite3.Error, DataError):
            seen = (0, 0)
        numeric = int(seen[0] or 0) > 0 and int(seen[1] or 0) == int(seen[0] or 0)
    if numeric and real:
        out["numeric"] = True
        try:
            got = analytics_kit.distribution(str(db_path), out["table"],
                                             out["field"], bins=8)
            out["stats"] = got.get("stats")
        except (sqlite3.Error, DataError, ValueError, OSError):
            out["stats"] = None

    out["ok"] = True
    out["notes"] = _notes(out, field_semantics.roles_of(out["field"]))
    return out


def _notes(out, roles) -> list:
    notes = [f"посчитана вся таблица, а не выборка: строк: {out['rows']},"
             f" настоящих значений: {out['fill']['real']}"]
    if out["fill"]["real"] == 0:
        notes.append("в поле нет настоящих значений: перепись пуста, потому что"
                     " все строки — пустота или заглушки, а не разнообразие")
    else:
        tail = (f"разных настоящих значений: {out['distinct']}, из них"
                f" встречается ровно один раз: {out['singletons']}")
        if out["singletons"]:
            tail += (" — длинный хвост одиночек обычно означает разное"
                     " написание одного и того же, а не настоящие различия")
        notes.append(tail)
    if out["others"]:
        notes.append(f"список обрезан: показаны {out['shown']} из"
                     f" {out['distinct']} разных значений — остальные посчитаны,"
                     " но не выданы")
    if out["numeric"] and out["stats"]:
        notes.append("поле числовое: разброс посчитан по тем же строкам, что и"
                     " гистограмма аналитики")
    if roles:
        notes.append("роль поля по классификатору: " + ", ".join(sorted(roles)))
    notes.append("профиль — цифры, а не приговор: поле может иметь много"
                 " одиночек по делу (например, адреса) или оставаться пустым"
                 " по договору")
    return notes
