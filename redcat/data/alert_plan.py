"""alert_plan — порог оповещения, посчитанный от текущих данных.

Правило оповещения в проекте уже умеет следить за числом строк,
заполненностью поля и агрегатом по полю. Не хватает одного: откуда взять число.
Обычно его ставят на глаз, и ошибка стоит либо молчания («ниже 90%», хотя поле
и так заполнено на 33%), либо шума («средняя цена упала на 10%», хотя разброс
между строками 50% и средний скачет сам по себе).

Здесь порог считается от того, что в таблице есть сейчас:

* для строк и агрегата — относительно текущего значения (выбранная
  чувствительность в %);
* для заполненности — в пунктах, потому что заполненность уже проценты:
  «−10%» от 33,3% даёт 30,3%, а человек ждёт 23,3%;
* направление зависит от величины: максимум ждут сверху, среднее — снизу.

Ответ всегда несёт числовое доказательство (медиана, квартили, сколько непустых
и сколько заглушек) и предупреждение, если выбранного порога не хватает на
наблюдаемый разброс. Порог остаётся решением человека: блок делает его
посчитанным, а не угаданным.
"""
from __future__ import annotations

import math
import sqlite3

from redcat.data import analytics_kit
from redcat.data.do_core import (DataError, _columns, _col_sql, _is_numeric,
                                 _safe_ident, connect_ro)

KINDS = {"rows": "число строк в таблице",
         "filled": "заполненность поля, %",
         "value": "агрегат по полю"}
KIND_OPTIONS = [{"id": k, "label": v} for k, v in KINDS.items()]
AGGS = ("min", "max", "sum", "avg", "count", "distinct",
        "median", "p25", "p75")
AGG_LABELS = {"min": "минимум", "max": "максимум", "sum": "сумма",
              "avg": "среднее", "count": "непустых значений",
              "distinct": "разных значений", "median": "медиана",
              "p25": "нижний квартиль (25%)",
              "p75": "верхний квартиль (75%)"}
# Имена функций в SQL не совпадают с ключами: PCT25 — это не «P25».
AGG_FUNCTIONS = {"min": "MIN", "max": "MAX", "sum": "SUM", "avg": "AVG",
                 "count": "COUNT", "median": "MEDIAN", "p25": "PCT25",
                 "p75": "PCT75"}
# За максимумом и верхним квартилем следят сверху: они «плохие», когда выросли.
# Остальное — снизу.
UPWARD = {"max", "p75"}
PCT_MIN, PCT_MAX = 1, 90
DEFAULT_INTERVAL = 1440          # сутки: сбор рынка ходит раз в день


def _ident(name) -> str:
    return f'"{_safe_ident(name)}"'


def _clean_pct(pct) -> int:
    try:
        value = int(round(float(pct)))
    except (TypeError, ValueError):
        raise ValueError(
            f"Чувствительность порога должна быть числом, а не «{pct}».") from None
    if not PCT_MIN <= value <= PCT_MAX:
        raise ValueError(
            f"Чувствительность порога должна быть от {PCT_MIN} до {PCT_MAX}, "
            f"а не «{pct}»: за этим пределом порог либо шум, либо молчание.")
    return value


def _agg_expr(num, agg) -> str:
    if agg == "distinct":
        return f"COUNT(DISTINCT {num})"
    return f"{AGG_FUNCTIONS[agg]}({num})"


def _rule(table, kind, field, agg, op, value, unit, note) -> dict:
    if kind == "rows":
        name = f"{table} · строк"
    elif kind == "filled":
        name = f"{table} · заполненность {field}"
    else:
        name = f"{table} · {AGG_LABELS[agg]} {field}"
    return {"name": name, "kind": kind, "source": table,
            "field": field or "", "agg": agg if kind == "value" else "",
            "op": op, "value": value, "unit": unit, "cron": "",
            "interval_minutes": DEFAULT_INTERVAL, "channels": "stream",
            "enabled": 1, "note": note}


def plan(db_path, table, kind="rows", field=None, agg="avg", pct=10) -> dict:
    """Текущая величина + порог от неё + доказательство, на чём он стоит.

    `kind` — rows (считаем строки), filled (доля непустых в поле), value
    (агрегат над числовым полем). `pct` — насколько величина должна уйти, чтобы
    это перестало быть обычным шумом: для строк и агрегата это проценты от
    текущего значения, для заполненности — пункты.
    """
    pct = _clean_pct(pct)
    kind = (kind or "rows").strip()
    if kind not in KINDS:
        raise ValueError(f"Неизвестный вид наблюдения «{kind}». "
                         f"Бывает: {', '.join(KINDS)}.")
    field = (field or "").strip()
    if kind in ("filled", "value") and not field:
        raise ValueError(f"Виду «{KINDS[kind]}» нужно поле: без него порогу "
                         f"считаться не с чего.")
    if kind == "value" and agg not in AGGS:
        raise ValueError(f"Неизвестная агрегатная функция «{agg}». "
                         f"Бывает: {', '.join(AGGS)}.")

    out = {"ok": False, "table": table, "kind": kind,
           "kind_label": KINDS[kind], "field": field, "agg": agg, "pct": pct,
           "measured": None, "suggested": None, "op": "lt", "unit": "",
           "basis": "", "caution": "", "evidence": {}, "rule": None,
           "reason": None, "reason_kind": None}
    try:
        with connect_ro(db_path) as conn:
            known = [c["name"] for c in _columns(conn, table)]
            if field and field not in known:
                raise ValueError(f"В таблице «{table}» нет поля «{field}».")
            total = conn.execute(
                f'SELECT COUNT(*) AS n FROM {_ident(table)}').fetchone()["n"]

            if kind == "rows":
                suggested = int(round(total * (1 - pct / 100.0)))
                out.update(
                    measured=total, suggested=suggested, op="lt", unit="шт",
                    evidence={"rows": total},
                    basis=f"сейчас {total} строк; минус {pct}% — {suggested}. "
                          f"Правило смолчит, пока строк не станет меньше "
                          f"{suggested}.")
                out["rule"] = _rule(table, kind, "", "", "lt", suggested,
                                    "шт", out["basis"])

            elif kind == "filled":
                col = _ident(field)
                row = conn.execute(
                    f"SELECT COUNT(*) AS n, "
                    f"SUM(CASE WHEN {col} IS NULL OR "
                    f"TRIM(CAST({col} AS TEXT)) = '' THEN 0 ELSE 1 END) AS filled, "
                    f"SUM(CASE WHEN IS_PLACEHOLDER({col}) = 1 THEN 1 ELSE 0 END) "
                    f"AS junk FROM {_ident(table)}").fetchone()
                if not row["n"]:
                    raise ValueError(f"Таблица «{table}» пуста: заполненность "
                                     f"поля мерить не на чем.")
                measured = round(100.0 * row["filled"] / row["n"], 1)
                suggested = round(max(0.0, measured - pct), 1)
                out.update(
                    measured=measured, suggested=suggested, op="lt", unit="%",
                    evidence={"rows": row["n"], "filled": row["filled"],
                              "placeholders": row["junk"]},
                    basis=f"{row['filled']} непустых из {row['n']} строк — это "
                          f"{measured}%; минус {pct} п.п. — {suggested}%. "
                          f"Заглушек («—», «нет» и подобное) сейчас "
                          f"{row['junk']}.")
                out["rule"] = _rule(table, kind, field, "", "lt", suggested,
                                    "%", out["basis"])

            else:
                col, num = _col_sql(conn, table, field)
                if not _is_numeric(conn, table, field):
                    raise ValueError(f"Поле «{field}» не числовое: агрегат по "
                                     f"нему посчитается, но означать будет "
                                     f"ничего.")
                row = conn.execute(
                    f'SELECT {_agg_expr(num, agg)} AS v, '
                    f'MEDIAN({num}) AS med, PCT25({num}) AS p25, '
                    f'PCT75({num}) AS p75, COUNT({num}) AS filled '
                    f'FROM {_ident(table)}').fetchone()
                if row["v"] is None:
                    raise ValueError(f"В поле «{field}» нет ни одного числа: "
                                     f"порогу неоткуда взяться.")
                measured = round(float(row["v"]), 2)
                op = "gt" if agg in UPWARD else "lt"
                factor = (1 + pct / 100.0) if op == "gt" else (1 - pct / 100.0)
                suggested = round(measured * factor, 2)
                med = float(row["med"]) if row["med"] is not None else None
                p25 = float(row["p25"]) if row["p25"] is not None else None
                p75 = float(row["p75"]) if row["p75"] is not None else None
                spread = None
                if med and p25 is not None and p75 is not None:
                    spread = round(100.0 * (p75 - p25) / abs(med), 1)
                out.update(
                    measured=measured, suggested=suggested, op=op, unit="",
                    evidence={"rows": total, "filled": row["filled"],
                              "median": med, "p25": p25, "p75": p75,
                              "spread_pct": spread},
                    basis=f"{AGG_LABELS[agg]} по «{field}» = {measured} на "
                          f"{row['filled']} числовых значениях; порог "
                          f"{'выше' if op == 'gt' else 'ниже'} на {pct}% — "
                          f"{suggested}.")
                if spread is not None and spread > pct:
                    out["caution"] = (
                        f"разброс между строками {spread}% (квартили "
                        f"{p25}…{p75} при медиане {med}) — больше выбранного "
                        f"порога в {pct}%: агрегат по всей таблице будет "
                        f"прыгать сам по себе. Возьмите чувствительность от "
                        f"{int(math.ceil(spread))}% или следите за полем по "
                        f"группам, а не по таблице целиком.")
                out["rule"] = _rule(table, kind, field, agg, op, suggested,
                                    "", out["basis"])
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out

    out["ok"] = True
    return out
