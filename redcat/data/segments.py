"""Сегменты: названные наборы условий, которые можно сохранить и пересечь.

Чем это не являются
-------------------
Сохранённый запрос (`saved_queries`) хранит текст SQL: он точен, но живёт до
первого изменения схемы и не пересобирается под новую. «🔎 Поиск везде» ищет по
всем таблицам сразу, но ответ одноразовый. Сегмент хранит не SQL, а сами
условия по настоящей схеме таблицы, пользуясь тем же словарём операторов, что и
фильтры данных (`do_core.OPERATORS`). Поэтому сегмент можно пересчитать завтра,
посмотреть, какое именно условие режет выборку, и пересечь его с другим
сегментом.

Договор честности
-----------------
* Имена таблиц и колонок никогда не склеиваются вслепую: условия сверяются с
  `PRAGMA`, значения уходят параметрами (весь путь — через `do_query`).
* Если поле исчезло после пересбора, ответ — `broken` с именем поля, а не
  «ноль строк»: пустой счёт выглядит как порядок, и это худший из возможных
  ответов.
* Доль считается от всей таблицы, лестница условий — только при связке `AND`.
* Примеры строк обрезаны лимитом, и обрезка названа.
* Базы данных читаются только на чтение: сегмент — про счёт, а не про правку.
"""

from __future__ import annotations

import json
from datetime import datetime

from redcat.data import do_query
from redcat.data import snapshots
from redcat.data import studio_store as store
from redcat.data.do_core import OPERATORS, OPERATOR_LABELS, DataError

MAX_CONDITIONS = 8
SAMPLE_DEFAULT = 20
SAMPLE_MAX = 200

#: операторы, которые задаются одним значением (или не значением вовсе)
SINGLE = {op: arity for op, (_, arity) in OPERATORS.items() if arity in (0, 1)}
#: сравнения, которым нужно число, а не написание
NUM_OPS = ("gt", "gte", "lt", "lte")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def parse(line) -> list:
    """Строка «поле:оп[:значение]; …» → список условий.

    Два значения у одного оператора (`between`, `in`) здесь не задаются: им
    нужно два аргумента, а разделитель — тот же двоеточие. Оператор называется
    в тексте ошибки, чтобы человек понял, куда идти вместо этого.
    """
    out: list = []
    for piece in str(line or "").split(";"):
        piece = piece.strip()
        if not piece:
            continue
        parts = piece.split(":", 2)
        field = parts[0].strip()
        if not field:
            raise ValueError(f"условие «{piece}» начинается не с поля: "
                             f"нужно «поле:оп:значение»")
        if len(parts) < 2:
            raise ValueError(f"в условии «{field}» нет оператора: нужно "
                             f"«{field}:eq:значение», операторы: "
                             f"{', '.join(sorted(SINGLE))}")
        op = parts[1].strip()
        if op not in SINGLE:
            raise ValueError(f"оператор «{op}» условия «{field}» в строке "
                             f"сегмента не задаётся: нужны два значения, а "
                             f"разделитель тот же. Доступны: "
                             f"{', '.join(sorted(SINGLE))}")
        value = parts[2].strip() if len(parts) > 2 else None
        if SINGLE[op] == 1 and not value:
            raise ValueError(f"условие «{field}:{op}» осталось без значения: "
                             f"оператору нужно одно значение")
        out.append({"field": field, "op": op,
                    "value": None if SINGLE[op] == 0 else value})
    if len(out) > MAX_CONDITIONS:
        raise ValueError(f"условий {len(out)}, а сегмент держит не больше "
                         f"{MAX_CONDITIONS}: часть условий всегда можно вынести "
                         f"в второй сегмент и пересечь")
    return out


def _normalize(value) -> list:
    """Условия принимаются строкой или готовым списком — список проверяется."""
    if isinstance(value, str):
        return parse(value)
    items = value or []
    if not isinstance(items, list):
        raise ValueError("условия сегмента — строка или список, а не "
                         f"{type(value).__name__}")
    out: list = []
    for f in items:
        field = str((f or {}).get("field") or "").strip()
        op = str((f or {}).get("op") or "eq").strip()
        if not field:
            raise ValueError("в условиях сегмента есть условие без поля")
        if op not in SINGLE:
            raise ValueError(f"оператор «{op}» условия «{field}» неизвестен "
                             f"или требует двух значений")
        raw = (f or {}).get("value")
        if SINGLE[op] == 1 and not str(raw or "").strip():
            raise ValueError(f"условие «{field}:{op}» осталось без значения")
        out.append({"field": field, "op": op,
                    "value": None if SINGLE[op] == 0 else str(raw)})
    if len(out) > MAX_CONDITIONS:
        raise ValueError(f"условий {len(out)}, а сегмент держит не больше "
                         f"{MAX_CONDITIONS}")
    return out


def describe(filters, match="AND") -> str:
    """Условия по-русски — тем же словом, которым их назовёт фильтр таблицы."""
    joiner = " или " if str(match).upper() == "OR" else " и "
    parts = []
    for f in filters:
        label = OPERATOR_LABELS.get(f["op"], f["op"])
        parts.append(f["field"] + " " + label
                     + (f" «{f['value']}»" if f.get("value") else ""))
    return joiner.join(parts)


def add(db_path, name, db_name, table, filters, match="AND", note="") -> dict:
    """Сохраняет (или перезаписывает) сегмент под именем.

    Повторное имя — перезапись, как в снимках: плодить `имя (2)` значит
    заставлять человека угадывать, какой сегмент свежий.
    """
    clean = str(name or "").strip()
    if not clean:
        raise ValueError("Название сегмента не может быть пустым")
    table = str(table or "").strip()
    if not table:
        raise ValueError("Сегмент должен быть привязан к таблице")
    items = _normalize(filters)
    match = "OR" if str(match).upper() == "OR" else "AND"
    created = _now()
    with store.connect(db_path) as conn:
        old = conn.execute("SELECT id FROM segments WHERE name = ?",
                           (clean,)).fetchone()
        if old is None:
            cur = conn.execute(
                "INSERT INTO segments (name, db, source, filters, match,"
                " note, created_at) VALUES (?,?,?,?,?,?,?)",
                (clean, str(db_name or "redcat"), table,
                 json.dumps(items, ensure_ascii=False), match,
                 str(note or ""), created))
            seg_id = int(cur.lastrowid)
        else:
            seg_id = int(old["id"])
            conn.execute(
                "UPDATE segments SET db = ?, source = ?, filters = ?,"
                " match = ?, note = ? WHERE id = ?",
                (str(db_name or "redcat"), table,
                 json.dumps(items, ensure_ascii=False), match,
                 str(note or ""), seg_id))
        conn.commit()
    return {"id": seg_id, "name": clean, "table": table,
            "db": str(db_name or "redcat"), "match": match,
            "conditions": len(items), "describe": describe(items, match),
            "replaced": old is not None, "created_at": created}


def _decode(row) -> dict:
    got = dict(row)
    try:
        got["filters"] = json.loads(got.get("filters") or "[]")
    except json.JSONDecodeError:
        got["filters"] = []
    got["table"] = got.get("source")
    got["conditions"] = len(got["filters"])
    got["describe"] = describe(got["filters"], got.get("match") or "AND")
    return got


def list_segments(db_path) -> list:
    with store.connect(db_path) as conn:
        return [_decode(r) for r in conn.execute(
            "SELECT * FROM segments ORDER BY created_at DESC, id DESC")]


def get(db_path, seg_id) -> dict | None:
    with store.connect(db_path) as conn:
        row = conn.execute("SELECT * FROM segments WHERE id = ?",
                           (int(seg_id or 0),)).fetchone()
    return _decode(row) if row is not None else None


def delete(db_path, seg_id) -> dict:
    with store.connect(db_path) as conn:
        row = conn.execute("SELECT name FROM segments WHERE id = ?",
                           (int(seg_id or 0),)).fetchone()
        if row is None:
            return {"deleted": False, "name": None}
        conn.execute("DELETE FROM segments WHERE id = ?", (int(seg_id or 0),))
        conn.commit()
        return {"deleted": True, "name": row["name"]}


def _open(data_path):
    if not data_path:
        return None
    return snapshots.open_data_ro(data_path)


def _refuse(out, reason, kind) -> dict:
    out.update({"ok": False, "reason": reason, "reason_kind": kind})
    return out


def _count(conn, table, where, args) -> tuple:
    sql = f'SELECT COUNT(*) FROM "{table}" {where}'
    return int(conn.execute(sql, args).fetchone()[0] or 0), sql


def _typed(filters, args) -> list:
    """Значения числовых операторов уходят в SQLite числами.

    Иначе «price больше 500» сравнивает число со строкой, а строка в SQLite
    всегда больше любого числа: ответ — ноль строк, и выглядит он как «в
    данных этого нет». Нечисловое значение здесь же отказ, а не тихий ноль.
    """
    it = iter(args)
    out: list = []
    for f in filters:
        if SINGLE[f["op"]] == 0:
            continue
        value = next(it)
        if f["op"] in NUM_OPS:
            clean = str(value).replace("\u00a0", "").replace(" ", "")
            try:
                out.append(float(clean.replace(",", ".")))
            except ValueError:
                raise ValueError(
                    f"условие «{f['field']} "
                    f"{OPERATOR_LABELS[f['op']]} «{value}»» — не сравнение:"
                    f" «{value}» не число, и сравнивать по нему нечего")
        else:
            out.append(value)
    return out


def _notes(filters, match, rows, matched, sample, truncated) -> list:
    notes = []
    if not filters:
        notes.append("сегмент без условий: считается вся таблица, и это"
                     " не проверка, а отсчёт")
    if match == "OR" and len(filters) > 1:
        notes.append("условия связаны «или»: лестница по одному условию не"
                     " считается, каждое условие только добавляет строк")
    if any(f["op"] in ("gt", "gte", "lt", "lte") for f in filters):
        notes.append("сравнение числа идёт по числовому смыслу поля: написания"
                     " вроде «договорная» числом не являются и в сравнение не"
                     " попадают")
    if any(f["op"] in ("contains", "notcontains", "starts", "ends")
           for f in filters):
        notes.append("поиск по подстроке — это LIKE: латиницу он не различает"
                     " по регистру, кириллицу — различает")
    if rows == 0:
        notes.append("в таблице сейчас ноль строк: счёт ничего не проверяет")
    elif matched == 0:
        notes.append("ни одна строка не подошла: проверьте, что значение"
                     " написано ровно так, как лежит в поле")
    if truncated:
        notes.append(f"примеров показано {sample} из {matched}: это выборка"
                     f" строк, а не весь сегмент")
    return notes


def measure(db_path, seg_id, data_path, sample=SAMPLE_DEFAULT) -> dict:
    """Сколько строк table попадает в сегмент и что режет выборку."""
    out = {"ok": True, "id": int(seg_id or 0), "sql": "", "params": [],
           "columns": [], "samples": [], "ladder": [], "notes": [],
           "rows": 0, "matched": 0, "share": None,
           "samples_truncated": False}
    seg = get(db_path, seg_id)
    if seg is None:
        return _refuse(out, f"сегмента с id={seg_id} в базе лаборатории нет: "
                            f"сначала соберите его из условий", "no_segment")
    out.update({"name": seg["name"], "table": seg["table"], "db": seg["db"],
                "match": seg["match"], "filters": seg["filters"],
                "describe": seg["describe"], "conditions": seg["conditions"],
                "note": seg.get("note") or ""})
    sample = max(1, min(int(sample or SAMPLE_DEFAULT), SAMPLE_MAX))
    out["sample_limit"] = sample
    conn = _open(data_path)
    if conn is None:
        return _refuse(out, f"базы данных ({data_path}) ещё нет — сбор"
                            f" не запускался", "empty")
    try:
        columns = snapshots.table_columns(conn, seg["table"])
        if not columns:
            return _refuse(out, f"таблицы «{seg['table']}» в базе больше нет:"
                                f" сегмент сохранён под прежнюю схему",
                           "broken")
        gone = [f["field"] for f in seg["filters"] if f["field"] not in columns]
        if gone:
            return _refuse(out, f"полей {', '.join('«' + g + '»' for g in gone)}"
                                f" в таблице «{seg['table']}» теперь нет:"
                                f" сегмент сохранён под прежнюю схему, и"
                                f" молча считать его нулём нельзя", "broken")
        out["rows"] = _count(conn, seg["table"], "", [])[0]
        where, raw = do_query.build_where(conn, seg["table"], seg["filters"],
                                          seg["match"])
        args = _typed(seg["filters"], raw)
        out["matched"], count_sql = _count(conn, seg["table"], where, args)
        out["sql"] = count_sql
        out["params"] = list(args)
        if out["rows"]:
            out["share"] = round(out["matched"] * 100.0 / out["rows"], 2)
        if seg["match"] == "AND":
            prev = out["rows"]
            for i in range(1, len(seg["filters"]) + 1):
                part, part_raw = do_query.build_where(
                    conn, seg["table"], seg["filters"][:i], "AND")
                part_args = _typed(seg["filters"][:i], part_raw)
                n = _count(conn, seg["table"], part, part_args)[0]
                out["ladder"].append({
                    "n": i,
                    "text": describe(seg["filters"][i - 1:i], "AND"),
                    "matched": n, "drop": prev - n, "cuts": n == 0})
                prev = n
        marks = ", ".join(f'"{c}"' for c in columns)
        cur = conn.execute(f'SELECT {marks} FROM "{seg["table"]}" {where} '
                           f"LIMIT ?", list(args) + [sample])
        rows = cur.fetchall()
        out["columns"] = columns
        out["samples"] = [{c: r[c] for c in columns} for r in rows]
        out["samples_truncated"] = out["matched"] > len(rows)
    except ValueError as e:
        return _refuse(out, str(e), "thin")
    except DataError as e:
        return _refuse(out, str(e), "broken")
    finally:
        conn.close()
    out["notes"] = _notes(seg["filters"], seg["match"], out["rows"],
                          out["matched"], sample, out["samples_truncated"])
    return out


def overlap(db_path, a_id, b_id, data_path, sample=SAMPLE_DEFAULT) -> dict:
    """Пересечение двух сегментов одной таблицы: сколько строк в обоих."""
    out = {"ok": True, "a_id": int(a_id or 0), "b_id": int(b_id or 0),
           "sql": "", "params": [], "columns": [], "samples": [],
           "samples_truncated": False, "rows": 0, "a_n": 0, "b_n": 0,
           "both": 0, "only_a": 0, "only_b": 0, "union": 0, "neither": 0,
           "jaccard": None, "notes": []}
    a = get(db_path, a_id)
    b = get(db_path, b_id)
    for seg, sid in ((a, a_id), (b, b_id)):
        if seg is None:
            return _refuse(out, f"сегмента с id={sid} в базе лаборатории нет:"
                                f" пересечение строится на двух сегментах,"
                                f" одного не хватает", "no_segment")
    out.update({"a": {"id": a["id"], "name": a["name"],
                      "describe": a["describe"], "conditions": a["conditions"]},
                "b": {"id": b["id"], "name": b["name"],
                      "describe": b["describe"], "conditions": b["conditions"]}})
    if a["table"] != b["table"] or a["db"] != b["db"]:
        return _refuse(out, f"«{a['name']}» снят с таблицы «{a['table']}»"
                            f" (база {a['db']}), а «{b['name']}» — с"
                            f" «{b['table']}» (база {b['db']}): у строк"
                            f" разных таблиц нет общего смысла, и пересекать"
                            f" их нельзя", "no_table")
    sample = max(1, min(int(sample or SAMPLE_DEFAULT), SAMPLE_MAX))
    out["sample_limit"] = sample
    out["table"] = a["table"]
    out["db"] = a["db"]
    conn = _open(data_path)
    if conn is None:
        return _refuse(out, f"базы данных ({data_path}) ещё нет — сбор"
                            f" не запускался", "empty")
    try:
        columns = snapshots.table_columns(conn, a["table"])
        if not columns:
            return _refuse(out, f"таблицы «{a['table']}» в базе больше нет:"
                                f" оба сегмента сохранены под прежнюю схему",
                           "broken")
        for seg in (a, b):
            gone = [f["field"] for f in seg["filters"]
                    if f["field"] not in columns]
            if gone:
                return _refuse(out, f"«{seg['name']}» ждёт поля"
                                    f" {', '.join('«' + g + '»' for g in gone)},"
                                    f" которых в таблице теперь нет", "broken")
        wa, raw_a = do_query.build_where(conn, a["table"], a["filters"],
                                         a["match"])
        wb, raw_b = do_query.build_where(conn, b["table"], b["filters"],
                                         b["match"])
        aa = _typed(a["filters"], raw_a)
        ab = _typed(b["filters"], raw_b)
        out["rows"] = _count(conn, a["table"], "", [])[0]
        out["a_n"] = _count(conn, a["table"], wa, aa)[0]
        out["b_n"] = _count(conn, b["table"], wb, ab)[0]
        both_where = ""
        if wa and wb:
            both_where = f"{wa} AND ({wb[6:]})"
            both_args = list(aa) + list(ab)
        else:
            both_where, both_args = (wa or wb), (aa if wa else ab)
        out["both"], both_sql = _count(conn, a["table"], both_where, both_args)
        out["sql"] = both_sql
        out["params"] = both_args
        out["only_a"] = out["a_n"] - out["both"]
        out["only_b"] = out["b_n"] - out["both"]
        out["union"] = out["a_n"] + out["b_n"] - out["both"]
        out["neither"] = out["rows"] - out["union"]
        if out["union"]:
            out["jaccard"] = round(out["both"] * 100.0 / out["union"], 2)
        marks = ", ".join(f'"{c}"' for c in columns)
        cur = conn.execute(f'SELECT {marks} FROM "{a["table"]}" {both_where} '
                           f"LIMIT ?", list(both_args) + [sample])
        rows = cur.fetchall()
        out["columns"] = columns
        out["samples"] = [{c: r[c] for c in columns} for r in rows]
        out["samples_truncated"] = out["both"] > len(rows)
    except ValueError as e:
        return _refuse(out, str(e), "thin")
    except DataError as e:
        return _refuse(out, str(e), "broken")
    finally:
        conn.close()
    notes = _notes(a["filters"], a["match"], out["rows"], out["a_n"], sample,
                   out["samples_truncated"])
    if out["both"] == 0:
        notes.append("сегменты не пересекаются: общих строк нет — это может"
                     " быть и порядок (условия противоречат друг другу),"
                     " и дыра в данных")
    else:
        notes.append(f"в пересечении {out['both']} строк: доля от объединения"
                     f" — {out['jaccard']}%")
    if a["filters"] == b["filters"] and a["match"] == b["match"]:
        notes.append("условия сегментов одинаковы: пересечение повторяет"
                     " каждый из них, сравнивать нечего")
    out["notes"] = notes
    return out
