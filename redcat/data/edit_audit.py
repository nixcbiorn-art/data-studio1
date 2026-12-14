"""edit_audit — ревизия локальных правок против актуальных данных.

Правки (studio.db) накладываются на данные при чтении и никогда не уезжают в
API. После пересбора часть записей исчезает из источников, а часть полей
меняет имя вместе со схемой. Такие правки не видны в выдаче — они никуда не
ложатся, — но продолжают попадать в выгрузку «списка правок», которую отдают
тому, кто поправляет первоисточник. Итог: в списке висят пожелания к записям,
которых больше нет.

Модуль отвечает поимённо и честно: три причины («нет таблицы», «нет такой
записи», «нет такого поля»), сколько правок здоровых, а если базу данных не
открыть — называется причина, а не пустой список.

    from redcat.data.edit_audit import audit_edits, format_report
    res = audit_edits(studio_db, data_db)
    print(format_report(res))
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from redcat.data.do_core import INTERNAL_TABLES, DataError, _columns, _safe_ident, connect_ro
from redcat.data import studio_store as store

KIND_NO_TABLE = "no_table"
KIND_NO_RECORD = "no_record"
KIND_NO_FIELD = "no_field"

_LABELS = {
    KIND_NO_TABLE: "нет таблицы источника",
    KIND_NO_RECORD: "нет такой записи",
    KIND_NO_FIELD: "нет такого поля",
}


def _norm_id(value) -> str:
    """Идентификатор строки так же, как его видит сборщик: 535 / '535' / '535.0'."""
    s = str(value).strip()
    return s[:-2] if s.endswith(".0") and s[:-2].isdigit() else s


def _empty(reason="") -> dict:
    return {"total": 0, "ok": 0, "problem_edits": 0, "problems": [],
            "by_kind": {}, "reason": reason, "checked_tables": []}


def inventory(data_db_path, specs=None) -> dict:
    """{таблица: {"ids": set, "columns": set, "id_field": str}} по базe данных.

    specs (ключ источника → {"id_field":…, "columns": […]}) позволяет проверить
    правки против известной схемы, не считывая каждую таблицу; id всё равно
    берутся из таблицы, потому что «есть ли запись» — вопрос содержимого.
    """
    specs = specs or {}
    out: dict = {}
    with connect_ro(data_db_path) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")
            if r[0] not in INTERNAL_TABLES and not r[0].startswith("sqlite_")]
        for table in tables:
            cols = [c["name"] for c in _columns(conn, table)]
            spec = specs.get(table) or {}
            id_field = spec.get("id_field") or ("id" if "id" in cols else cols[0])
            declared = spec.get("columns")
            col_set = set(declared) if declared else set(cols)
            if id_field not in cols:
                # таблица есть, но идентификатора нет — записи не с чем сверить
                out[table] = {"ids": set(), "columns": col_set, "id_field": id_field}
                continue
            ids = {_norm_id(r[0]) for r in conn.execute(
                f'SELECT "{_safe_ident(id_field)}" FROM "{_safe_ident(table)}"')}
            out[table] = {"ids": ids, "columns": col_set, "id_field": id_field}
    return out


def audit_edits(studio_path, data_db_path, specs=None, source=None) -> dict:
    """Сколько активных правок уже не на что накладывать и почему."""
    # Проверяем существование сами: sqlite3 на несуществующем пути молча
    # СОЗДАЁТ файл, и проверка «по ошибочной ссылке» оставила бы пустую базу
    # рядом с настоящей.
    for label, p in (("файл правок", studio_path), ("база собранных данных", data_db_path)):
        if not Path(p).exists():
            return _empty(f"{label} не найден: {Path(str(p)).name}")

    try:
        edits = store.list_edits(studio_path, source=source, limit=10 ** 9)
    except (DataError, sqlite3.Error) as e:
        return _empty(f"Не открыть журнал правок: {e}")
    if not edits:
        empty = _empty()
        empty["reason"] = ""
        return empty

    try:
        inv = inventory(data_db_path, specs=specs)
    except (DataError, sqlite3.Error) as e:
        return _empty(f"Не открыть базу собранных данных: {e}")

    by_source: dict = {}
    for row in edits:
        by_source.setdefault(str(row["source"]), []).append(row)

    problems: list = []
    bad_ids: set = set()
    for src_key, rows in sorted(by_source.items()):
        info = inv.get(src_key)
        if info is None:
            # таблица целиком пропала после пересбора: виноват не каждая запись
            problems.append({"kind": KIND_NO_TABLE, "source": src_key,
                             "count": len(rows),
                             "record_ids": sorted({str(r["record_id"]) for r in rows})})
            bad_ids.update(r["id"] for r in rows)
            continue
        ids, cols = info["ids"], info["columns"]
        missing: dict = {}
        dead_fields: dict = {}
        for r in rows:
            rid = _norm_id(r["record_id"])
            if rid not in ids:
                missing.setdefault(rid, set()).add(str(r["field"]))
                bad_ids.add(r["id"])
                continue          # причина уже названа, поле не считаем
            if cols and str(r["field"]) not in cols:
                dead_fields.setdefault(str(r["field"]), set()).add(rid)
                bad_ids.add(r["id"])
        for rid, fields in sorted(missing.items()):
            problems.append({"kind": KIND_NO_RECORD, "source": src_key,
                             "record_id": rid, "fields": sorted(fields),
                             "count": len(fields)})
        for fld, rids in sorted(dead_fields.items()):
            problems.append({"kind": KIND_NO_FIELD, "source": src_key,
                             "field": fld, "record_ids": sorted(rids),
                             "count": len(rids)})

    by_kind: dict = {}
    for p in problems:
        by_kind[p["kind"]] = by_kind.get(p["kind"], 0) + p["count"]
    return {
        "total": len(edits),
        "ok": len(edits) - len(bad_ids),
        "problem_edits": len(bad_ids),
        "problems": problems,
        "by_kind": by_kind,
        "reason": "",
        "checked_tables": sorted(inv),
    }


def format_report(res: dict, limit: int = 25) -> str:
    """Человеческий текст ревизии — для консоли и для вкладки «Диагностика»."""
    if res.get("reason"):
        return f"Ревизия правок не выполнена: {res['reason']}"
    if not res.get("total"):
        return "Активных правок нет — проверять нечего."
    lines = [f"Ревизия правок: всего {res['total']}, "
             f"Здоровых правок {res['ok']}, с проблемой {res['problem_edits']}."]
    if not res["problems"]:
        lines.append("Все правки накладываются на актуальные данные.")
        return "\n".join(lines)
    order = {KIND_NO_TABLE: 0, KIND_NO_RECORD: 1, KIND_NO_FIELD: 2}
    problems = sorted(res["problems"], key=lambda p: (order.get(p["kind"], 9),
                                                      p.get("source", ""),
                                                      str(p.get("record_id", ""))))
    for p in problems[:limit]:
        label = _LABELS[p["kind"]]
        if p["kind"] == KIND_NO_TABLE:
            lines.append(f"  • {p['source']}: {label} в собранных данных — "
                         f"{p['count']} правка(ок)")
        elif p["kind"] == KIND_NO_RECORD:
            lines.append(f"  • {p['source']} / id {p['record_id']}: {label} "
                         f"(поля: {', '.join(p['fields'])})")
        else:
            rids = ", ".join(p["record_ids"][:5])
            more = "…" if len(p["record_ids"]) > 5 else ""
            lines.append(f"  • {p['source']}: {label} «{p['field']}» — "
                         f"записи {rids}{more}")
    if len(problems) > limit:
        lines.append(f"  … и ещё {len(problems) - limit} проблем(ы); "
                     f"полный список — --json")
    return "\n".join(lines)


def to_csv_rows(res: dict) -> list:
    """Проблемы плоскими строками — чтобы отдать их в CSV/JSON на разбор."""
    rows = []
    for p in res.get("problems", []):
        rows.append({
            "источник": p.get("source", ""),
            "причина": _LABELS.get(p["kind"], p["kind"]),
            "запись": p.get("record_id", "") or ", ".join(p.get("record_ids", [])[:20]),
            "поля": ", ".join(p.get("fields", [])) or p.get("field", ""),
            "правок": p.get("count", 0),
        })
    return rows
