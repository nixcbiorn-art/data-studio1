"""Кандидаты связей между таблицами, подтверждённые цифрами.

Собранные базы лежат кусками: квартиры из одного источника, ЖК из другого,
заявки из третьего. Слой `links` умеет проверять *объявленную* связь, но
объявить её можно только тогда, когда уже помнишь, по каким полям соединять, —
то есть по памяти о схеме. `crosschecks.detect_relations` угадывал похожие
поля, но угаданное нельзя было ни сохранить, ни переиспользовать.

Здесь середина: программа перебирает формы имён (одинаковое поле с обеих
сторон, `estate_id` слева против `id` справа, наоборот) и каждую пару считает
движком `links.measure` — теми же числами, чем пользуется проверка объявленной
связи. Кандидат с 90% покрытия и списком сирот — это уже не догадка, а
предложение, которое можно принять одним нажатием: `link_save`, и дальше
обычный `link_check`.

Чего тут намеренно нет
----------------------
* Своей арифметики покрытия, кардинальности и сирот: всё это уже считается в
  `links.measure`, и вторая копия разошлась бы с первой незаметно.
* Автообъявления связей: список связей остаётся тем, что подтвердил человек.
* `FOREIGN KEY` в базе сборщика — её пересоздают при каждом запуске.
"""

from __future__ import annotations

import sqlite3

from redcat.data import analytics_kit, do_core, links

MAX_CANDIDATES = 12
KIND_LABELS = {
    "same_name": "одинаковое имя поля",
    "foreign_key": "внешний ключ слева",
    "reverse_foreign_key": "ключ справа, ссылка у справочника",
}


def _quote(name) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _stem(field: str) -> str:
    """`estate_id` → `estate`, `provider.id` → `provider`."""
    low = str(field).lower()
    for cut in ("_id", ".id"):
        if low.endswith(cut):
            return low[:-len(cut)]
    return low


def _is_reference(field: str) -> bool:
    low = str(field).lower()
    return low.endswith("_id") or ".id" in low


def _table_matches(table: str, stem: str) -> bool:
    """Имя таблицы стоит во множественном числе: `estates` против `estate`."""
    low = str(table).lower().replace("-", "_").replace(" ", "_")
    if low == stem or low == stem + "s" or low == stem + "es":
        return True
    return low.endswith("ies") and low[:-3] == stem


def _fields(conn, table) -> list:
    return [c["name"] for c in do_core._columns(conn, table)]


def _rows(conn, table) -> int:
    return int(next(conn.execute(
        f"SELECT COUNT(*) FROM {_quote(table)}"))[0] or 0)


def propose(left_fields, right_fields, left_table, right_table) -> list:
    """Пары полей, которые стоит проверить, по форме имён.

    Только формы: права кандидата решает не имя, а `measure`, поэтому здесь
    ничего не отбрасывается «по похожестью».
    """
    out = []
    seen = set()

    def add(left_field, right_field, kind):
        if left_field == right_field and left_table == right_table:
            return
        key = (left_field, right_field)
        if key in seen:
            return
        seen.add(key)
        out.append({"left_field": left_field, "right_field": right_field,
                    "kind": kind})

    rset = set(right_fields)
    lset = set(left_fields)
    for field in left_fields:
        if field in rset:
            add(field, field, "same_name")
    for field in left_fields:
        if not _is_reference(field):
            continue
        stem = _stem(field)
        if _table_matches(right_table, stem) and "id" in rset:
            add(field, "id", "foreign_key")
    for field in right_fields:
        if not _is_reference(field):
            continue
        stem = _stem(field)
        if _table_matches(left_table, stem) and "id" in lset:
            add("id", field, "reverse_foreign_key")
    return out


def _join_preview(left_db, right_db, left_table, left_field,
                  right_table, right_field) -> str:
    """Сколько строк даст левое соединение — только если таблицы в одном файле.

    Разные файлы SQLite не соединит без ATTACH, поэтому запрос наружу не
    отдаётся: враньё «вот ваш JOIN» хуже, чем его отсутствие.
    """
    if str(left_db) != str(right_db):
        return ""
    return ('SELECT COUNT(*) AS "rows" FROM '
            f'{_quote(left_table)} AS a LEFT JOIN {_quote(right_table)} AS b'
            f' ON b.{_quote(right_field)} = a.{_quote(left_field)}')


def _declared_pairs(db_path, left_table, right_table) -> dict:
    """Уже объявленные связи: {пара полей: человекочитаемое имя}."""
    out = {}
    for link in links.list_links(db_path):
        if link.get("left_source") != left_table or \
                link.get("right_source") != right_table:
            continue
        out[(link["left_field"], link["right_field"])] = link["name"]
    return out


def _open(db_path):
    """Читаемое соединение или уже названная причина, по которой его нет."""
    try:
        return do_core.connect_ro(db_path), None
    except (do_core.DataError, sqlite3.Error, OSError) as e:
        return None, analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))


def suggest(db_path, left_db, left_table, right_db, right_table,
            limit: int = MAX_CANDIDATES,
            distinct_limit: int = links.DISTINCT_LIMIT) -> dict:
    """Перебрать формы имён и посчитать каждую цифрами `links.measure`."""
    out = {"ok": False,
           "a": {"table": left_table}, "b": {"table": right_table},
           "candidates": [], "declared": [], "checked": 0, "skipped": [],
           "limit": limit, "kind_labels": KIND_LABELS,
           "reason": None, "reason_kind": None}
    if not left_table or not right_table:
        out["reason"] = "Нужны обе таблицы: левая и правая сторона связи"
        out["reason_kind"] = "broken"
        return out
    left_conn, failure = _open(left_db)
    if left_conn is None:
        out["reason"] = f"левая база не открывается: {failure}"
        out["reason_kind"] = "broken"
        return out
    right_conn, failure = _open(right_db)
    if right_conn is None:
        left_conn.close()
        out["reason"] = f"правая база не открывается: {failure}"
        out["reason_kind"] = "broken"
        return out
    try:
        for conn, table in ((left_conn, left_table), (right_conn, right_table)):
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if table not in names:
                out["reason"] = (f"таблицы «{table}» в базе нет — источник"
                                 f" ещё не собран")
                out["reason_kind"] = "empty"
                return out
        left_fields = _fields(left_conn, left_table)
        right_fields = _fields(right_conn, right_table)
        left_rows = _rows(left_conn, left_table)
        right_rows = _rows(right_conn, right_table)
    except (do_core.DataError, sqlite3.Error, OSError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    finally:
        left_conn.close()
        right_conn.close()

    for side, table, rows in (("левой", left_table, left_rows),
                              ("правой", right_table, right_rows)):
        if rows == 0:
            out["reason"] = (f"в таблице «{table}» ({side} сторона) нет ни"
                             f" одной строки: сравнивать нечего")
            out["reason_kind"] = "empty"
            return out
    out["a"].update({"rows": left_rows, "fields": len(left_fields)})
    out["b"].update({"rows": right_rows, "fields": len(right_fields)})

    declared = _declared_pairs(db_path, left_table, right_table)
    out["declared"] = [f"{left_table}.{lf} → {right_table}.{rf}: уже объявлена"
                       f" как «{name}»"
                       for (lf, rf), name in declared.items()]

    wanted = max(1, int(limit or MAX_CANDIDATES))
    scored = []
    for pair in propose(left_fields, right_fields, left_table, right_table):
        lf, rf = pair["left_field"], pair["right_field"]
        if (lf, rf) in declared:
            continue
        out["checked"] += 1
        got = links.measure(left_db, left_table, lf, right_db, right_table, rf,
                            distinct_limit=distinct_limit)
        if not got.get("ok"):
            out["skipped"].append({"left_field": lf, "right_field": rf,
                                   "reason": got.get("reason"),
                                   "reason_kind": got.get("reason_kind")})
            continue
        rate = got.get("match_rate")
        scored.append({
            "left_table": left_table, "right_table": right_table,
            "left_field": lf, "right_field": rf, "kind": pair["kind"],
            "kind_label": KIND_LABELS.get(pair["kind"], pair["kind"]),
            "match_rate": rate,
            "rows_total": got["rows_total"], "rows_filled": got["rows_filled"],
            "rows_matched": got["rows_matched"],
            "rows_orphan": got["rows_orphan"],
            "rows_empty": got["rows_empty"],
            "distinct_left": got["left"]["distinct"],
            "distinct_right": got["right"]["distinct"],
            "orphan_samples": got["orphan_samples"],
            "orphans_truncated": got["orphans_truncated"],
            "cardinality": got["cardinality"],
            "max_matches_per_left": got["max_matches_per_left"],
            "partial": got["partial"],
            "notes": got["notes"],
            "sql": _join_preview(left_db, right_db, left_table, lf,
                                 right_table, rf),
        })
    scored.sort(key=lambda c: (-(c["match_rate"] if c["match_rate"]
                                 is not None else -1.0),
                               0 if c["kind"] == "foreign_key" else 1,
                               c["left_field"]))
    out["candidates"] = scored[:wanted]
    out["candidates_total"] = len(scored)
    if not out["candidates"]:
        out["reason"] = (f"между «{left_table}» и «{right_table}» нет ни одной"
                         f" пары полей, которую стоило бы проверить")
        out["reason_kind"] = "empty"
    out["ok"] = True
    return out
