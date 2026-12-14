"""Зависимость полей: что по одному полю достаётся однозначно.

«🔑 Уникальность» отвечает, чем опознавать строку. Следом человек спрашивает
другое: «а что по этому полю вообще достаётся?» Если `uuid` не определяет
`city`, два объекта с одним `uuid` — не дубль, а противоречие, и `JOIN` по
такому полю разошлётся веером. Блок группирует таблицу по настоящему значению
выбранного поля и для каждого остального поля считает, в скольких группах
значений больше одного.

Как это считается
-----------------
Один групповой проход: внутренний запрос даёт по одному счётчику разных
написаний на поле, наружные столбцы только складывают группы — «нарушено»,
«сколько групп с значениями» и «максимум написаний в группе». В группы попадают
только строки с настоящим значением ключа: «пусто определяет всё» — не
проверка. Пустота в самом проверяемом поле вторым значением не считается: у
неё свой экран («🕳 Провалы»). Примеры нарушенных групп вскрываются отдельными
маленькими запросами и только у нарушенных полей — на всей таблице их никто не
просит. Если групп ровно столько же, сколько строк с значением, ключ уникален:
об этом говорит отдельный признак `unique_key`, потому что по уникальному полю
«зависит» верно для всех полей сразу и ничего не проверяет.
"""

from __future__ import annotations

import sqlite3

from redcat.data import analytics_kit
from redcat.data.do_core import DataError, _columns, connect_ro
from redcat.data.empty_fields import _q
from redcat.data.field_profile import _real

MAX_TARGETS = 20        # по одному COUNT(DISTINCT …) на колонку в групповом
                        # проходе: шире — только медленнее
EXAMPLE_TARGETS = 4     # примеры нужны человеку на худших полях, а не на всех
EXAMPLE_GROUPS = 3
VALUES_WIDTH = 90


def _grp(col: str) -> str:
    """Написание значения — то же, что считает «🔑 Уникальность»."""
    return f"TRIM(CAST({col} AS TEXT))"


def _distinct(col: str) -> str:
    """Сколько настоящих написаний у поля: пустота и заглушка не считаются."""
    return f"COUNT(DISTINCT CASE WHEN {_real(col)} THEN {_grp(col)} END)"


def _shown(value, width: int = VALUES_WIDTH) -> str:
    """Список написаний одной группы: разделитель виден, длина ограничена."""
    text = " | ".join(p for p in str(value or "").split(",") if p)
    return text if len(text) <= width else text[:width] + "…"


def _cut(value, width: int) -> str:
    text = str(value if value is not None else "")
    return text if len(text) <= width else text[:width] + "…"


def _examples(conn, table: str, key: str, col: str) -> list:
    """Несколько нарушенных групп: само значение ключа и все его написания."""
    grp_key, grp_col = _grp(_q(key)), _grp(_q(col))
    sql = (f"SELECT {grp_key} AS k, COUNT(DISTINCT {grp_col}) AS n,"
           f" GROUP_CONCAT(DISTINCT {grp_col}) AS vals"
           f"\n  FROM {_q(table)}"
           f"\n  WHERE {_real(_q(key))} AND {_real(_q(col))}"
           f"\n  GROUP BY k HAVING COUNT(DISTINCT {grp_col}) > 1"
           f"\n  ORDER BY n DESC, k LIMIT {EXAMPLE_GROUPS}")
    try:
        return [{"key": _cut(r["k"], 40), "n": int(r["n"] or 0),
                 "values": _shown(r["vals"])}
                for r in conn.execute(sql)]
    except (sqlite3.Error, DataError):
        return []


def scan(db_path, table: str, field: str, targets=None,
         max_targets: int = MAX_TARGETS) -> dict:
    out = {"ok": False, "table": (table or "").strip(),
           "field": (field or "").strip(), "rows": 0, "rows_in": 0,
           "groups": 0, "targets_n": 0, "skipped_targets": 0,
           "counts": {"holds": 0, "broken": 0, "empty": 0}, "targets": [],
           "caveat": False, "unique_key": False, "sql": "", "notes": [],
           "reason": None, "reason_kind": None}
    if not out["table"]:
        out["reason"] = ("Нужно выбрать таблицу: зависимость считается внутри"
                         " одной таблицы")
        out["reason_kind"] = "no_table"
        return out
    if not out["field"]:
        out["reason"] = ("Нужно назвать поле: блок отвечает, что достаётся"
                         " по выбранному полю, а не по таблице вообще")
        out["reason_kind"] = "no_field"
        return out

    with connect_ro(db_path) as conn:
        try:
            cols = _columns(conn, out["table"])
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out

        names = [c["name"] for c in cols]
        types = {c["name"]: c["type"] for c in cols}
        if out["field"] not in names:
            out["reason"] = (f"поля «{out['field']}» в таблице «{out['table']}»"
                             " нет: зависимость считается по настоящему полю")
            out["reason_kind"] = "no_field"
            return out

        cand = [n for n in names if n != out["field"]]
        wanted = [t.strip() for t in (targets or []) if t and t.strip()]
        if wanted:
            known = set(cand)
            picked = [n for n in wanted if n in known]
            missing = [n for n in wanted if n not in known]
            if missing:
                out["notes"].append(
                    "полей нет в таблице (или это сам ключ): "
                    + ", ".join(missing) + " — они в ответе не участвуют")
            cand = picked
        if len(cand) > max_targets:
            out["skipped_targets"] = len(cand) - max_targets
            cand = cand[:max_targets]
        if not cand:
            out["reason"] = (f"в таблице «{out['table']}» не осталось полей,"
                             " зависимость от которых можно проверить: кроме"
                             " ключа пересчитывать нечего")
            out["reason_kind"] = "no_text"
            return out

        key = _q(out["field"])
        try:
            seen = conn.execute(
                f"SELECT COUNT(*) AS total,"
                f" SUM(CASE WHEN {_real(key)} THEN 1 ELSE 0 END) AS real"
                f" FROM {_q(out['table'])}").fetchone()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out
        out["rows"] = int(seen["total"] or 0)
        out["rows_in"] = int(seen["real"] or 0)
        if out["rows"] == 0:
            out["reason"] = (f"В таблице «{out['table']}» нет ни одной строки:"
                             " группировать нечего")
            out["reason_kind"] = "empty"
            return out
        if out["rows_in"] == 0:
            out["reason"] = (f"в поле «{out['field']}» нет ни одного настоящего"
                             " значения: пустота и заглушки группой не считаются,"
                             " проверять зависимость не по чему")
            out["reason_kind"] = "thin"
            return out

        inner = [f"{_grp(key)} AS k"]
        outer = ["COUNT(*) AS groups"]
        for i, name in enumerate(cand):
            inner.append(f"{_distinct(_q(name))} AS \"n{i}\"")
            outer.append(f"SUM(CASE WHEN \"n{i}\" > 1 THEN 1 ELSE 0 END)"
                         f" AS \"v{i}\"")
            outer.append(f"SUM(CASE WHEN \"n{i}\" > 0 THEN 1 ELSE 0 END)"
                         f" AS \"w{i}\"")
            outer.append(f"MAX(\"n{i}\") AS \"m{i}\"")
        sql = (f"SELECT {', '.join(outer)}\n"
               f"  FROM (SELECT {', '.join(inner)}\n"
               f"        FROM {_q(out['table'])}\n"
               f"        WHERE {_real(key)}\n"
               f"        GROUP BY k)")
        out["sql"] = sql
        try:
            census = conn.execute(sql).fetchone()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out

        out["groups"] = int(census["groups"] or 0)
        out["unique_key"] = out["groups"] == out["rows_in"]
        targets_out = []
        for i, name in enumerate(cand):
            violating = int(census[f"v{i}"] or 0)
            with_value = int(census[f"w{i}"] or 0)
            widest = int(census[f"m{i}"] or 0)
            verdict = ("empty" if with_value == 0 else
                       "broken" if violating else "holds")
            label = {"holds": "зависит: одно написание на группу",
                     "empty": "нет настоящих значений",
                     "broken": f"нарушено: в {violating}"
                               f" {'группе' if violating == 1 else 'группах'}"
                               f" больше одного значения"}[verdict]
            targets_out.append({"field": name, "type": types.get(name, ""),
                                "verdict": verdict, "label": label,
                                "violating": violating,
                                "groups_with_value": with_value,
                                "groups_blank": out["groups"] - with_value,
                                "max_values": widest, "examples": []})

        rank = {"broken": 0, "holds": 1, "empty": 2}
        targets_out.sort(key=lambda t: (rank[t["verdict"]], -t["violating"],
                                       -t["max_values"], t["field"]))
        for t in [x for x in targets_out
                  if x["verdict"] == "broken"][:EXAMPLE_TARGETS]:
            t["examples"] = _examples(conn, out["table"], out["field"],
                                      t["field"])
        out["targets"] = targets_out
        out["targets_n"] = len(targets_out)
        out["counts"] = {
            "holds": sum(1 for t in targets_out if t["verdict"] == "holds"),
            "broken": sum(1 for t in targets_out if t["verdict"] == "broken"),
            "empty": sum(1 for t in targets_out if t["verdict"] == "empty")}
        out["caveat"] = out["groups"] == 1

    notes = [f"посчитана вся таблица одним групповым проходом: строк:"
             f" {out['rows']}, строк с настоящим значением поля «"
             f"{out['field']}»: {out['rows_in']}, групп: {out['groups']}"]
    if out["rows"] - out["rows_in"]:
        notes.append(f"строк без настоящего значения ключа: "
                     f"{out['rows'] - out['rows_in']} — они в группы не вошли:"
                     " «пусто определяет всё» ничего не проверяет")
    notes.append("значения сравниваются по написанию, как в «🔑 Уникальности»:"
                 " «1» и «1.0» в одной группе — это два значения, а не одно"
                 " число")
    notes.append("пустое значение в проверяемом поле вторым значением не"
                 " считается: группа с «Сочи» и пустотой — однозначная, у"
                 " пустоты свой экран («🕳 Провалы»)")
    if out["unique_key"]:
        notes.append("ключ уникален: групп столько же, сколько строк с значением"
                     " — «зависит» выходит само собой, на любом поле; проверка"
                     " интересна на повторяющемся ключе")
    if out["skipped_targets"]:
        notes.append(f"полей в таблице больше, чем переписано: ещё"
                     f" {out['skipped_targets']} обрезаны по пределу —"
                     " назовите поля списком, если нужны именно они")
    if any(t["groups_blank"] for t in out["targets"]):
        notes.append("у части полей группы без значений: столбец «групп без"
                     " значения» показывает, насколько поле пустое —"
                     " «зависит» при нуле настоящих значений не ставится")
    broken_n = out["counts"]["broken"]
    if broken_n > EXAMPLE_TARGETS:
        notes.append(f"примеры групп раскрыты только у первых"
                     f" {EXAMPLE_TARGETS} нарушенных полей из {broken_n}:"
                     " остальные названы числом, их можно посмотреть по имени"
                     " поля")
    if out["caveat"]:
        notes.append("у ключа одна группа: «зависит» здесь ничего не"
                     " доказывает — либо поле постоянно по всей таблице,"
                     " либо ключ выбран неудачно")
    out["notes"] = out["notes"] + notes
    out["ok"] = True
    return out
