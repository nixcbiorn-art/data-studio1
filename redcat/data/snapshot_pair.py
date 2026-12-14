"""Два снимка одной таблицы: что сдвинулось между заморозками.

`⏳ Машина времени` сравнивает снимок с живой таблицей. Если сборщик за неделю
пересобрал таблицу дважды, живой срез не помнит ни понедельника, ни пятницы — а
вопрос «что уехало за неделю» остаётся. Здесь сравниваются два заморозка между
собой, и счёт ведётся по полям: в каком поле сколько ключей изменилось и как
именно. По строкам считает `snapshots.diff`, здесь человеку нужно увидеть,
какие колонны живут и шевелятся.

Как это считается
-----------------
Оба снимка читаются целиком (`snapshot_rows` упорядочен по `idx`), строки
индексируются по написанию ключа. В пересчёт попадают только поля, которые были
в обоих заморозках: колонка, добавленная сборщиком между снимками, не является
изменением каждой строки — она называется отдельно. Значения сравниваются как
написания (`str`), поэтому `100` и `100.0` — два написания, а пустота против
числа — изменение. Строки без значения ключа в сравнение не входят и считаются
отдельно: «без ключа» строку нельзя ни найти, ни признать изменённой.
"""

from __future__ import annotations

import json

from redcat.data import snapshots
from redcat.data import studio_store as store

FIELD_EXAMPLES = 3      # old/new на поле: примеры для глаз, а не полный список
FIELD_LIMIT = 60        # пересчёт полей стоит память и время, а не место на экране
KEY_SAMPLE = 100        # список ключей: показывается начало, а не вся разница


def _meta(snap: dict) -> dict:
    return {"id": snap["id"], "name": snap["name"], "kind": snap.get("kind"),
            "source": snap.get("source"), "db": snap.get("db"),
            "key_field": snap.get("key_field"),
            "captured_at": snap.get("captured_at"),
            "rows": int(snap.get("rows_total") or 0),
            "capped": bool(snap.get("capped"))}


def _columns_of(rows: dict) -> set:
    """Поля заморозка: ключи всех строк, а не только первой."""
    seen = set()
    for data in rows.values():
        seen.update(data.keys())
    return seen


def compare(db_path, a_id, b_id, fields=None,
            key_sample: int = KEY_SAMPLE) -> dict:
    """Сравнение двух снимков по ключу: поля, строки, честные оговорки."""
    out = {"ok": False, "a": None, "b": None, "key_field": None,
           "keys_a": 0, "keys_b": 0, "common": 0, "only_a": 0, "only_b": 0,
           "changed_keys": 0, "unchanged": 0, "fields_n": 0,
           "skipped_fields": 0, "fields": [], "fields_only_a": [],
           "fields_only_b": [], "only_a_keys": [], "only_b_keys": [],
           "no_key_a": 0, "no_key_b": 0, "dup_a": 0, "dup_b": 0,
           "key_sample": max(1, int(key_sample or KEY_SAMPLE)), "sql": "",
           "notes": [], "reason": None, "reason_kind": None}

    with store.connect(db_path) as conn:
        meta = {}
        for side, sid in (("a", int(a_id)), ("b", int(b_id))):
            meta[side] = conn.execute(
                "SELECT id, name, kind, source, db, key_field, rows_total,"
                " capped, captured_at FROM snapshots WHERE id = ?",
                (sid,)).fetchone()
        missing = [sid for side, sid in (("a", int(a_id)), ("b", int(b_id)))
                   if meta[side] is None]
        if missing:
            out["reason"] = (f"снимка с id={missing[0]} в базе лаборатории нет:"
                             " сравнение строится на двух заморозках, одного"
                             " не хватает")
            out["reason_kind"] = "no_snapshot"
            return out
        out["a"], out["b"] = _meta(dict(meta["a"])), _meta(dict(meta["b"]))
        key_a, key_b = out["a"]["key_field"], out["b"]["key_field"]
        if not key_a or not key_b:
            which = out["a"] if not key_a else out["b"]
            out["reason"] = (f"у снимка «{which['name']}» не указано ключевое"
                             " поле: сравнивать строки не по чему, такой снимок"
                             " можно пересмотреть, но не сопоставить")
            out["reason_kind"] = "no_field"
            return out
        if key_a != key_b:
            out["reason"] = (f"у снимков разные ключевые поля:"
                             f" «{out['a']['name']}» по «{key_a}»,"
                             f" «{out['b']['name']}» по «{key_b}» — строки не"
                             " сойдутся, даже если данные те же")
            out["reason_kind"] = "no_field"
            return out
        out["key_field"] = key_a

        def index(snapshot_id):
            rows, dupes, no_key = {}, 0, 0
            for row in conn.execute("SELECT data FROM snapshot_rows"
                                    " WHERE snapshot_id = ? ORDER BY idx",
                                    (snapshot_id,)):
                data = json.loads(row["data"])
                key = snapshots._text(data.get(key_a))
                if not key:
                    no_key += 1
                    continue
                if key in rows:
                    dupes += 1
                rows[key] = data
            return rows, dupes, no_key

        a_rows, out["dup_a"], out["no_key_a"] = index(out["a"]["id"])
        b_rows, out["dup_b"], out["no_key_b"] = index(out["b"]["id"])

    out["keys_a"], out["keys_b"] = len(a_rows), len(b_rows)
    common_keys = sorted(set(a_rows) & set(b_rows))
    out["common"] = len(common_keys)
    only_a = sorted(k for k in a_rows if k not in b_rows)
    only_b = sorted(k for k in b_rows if k not in a_rows)
    out["only_a"], out["only_b"] = len(only_a), len(only_b)
    out["only_a_keys"] = only_a[:out["key_sample"]]
    out["only_b_keys"] = only_b[:out["key_sample"]]
    out["sql"] = ("SELECT data FROM snapshot_rows WHERE snapshot_id ="
                  f" {out['a']['id']} ORDER BY idx;\n"
                  "SELECT data FROM snapshot_rows WHERE snapshot_id ="
                  f" {out['b']['id']} ORDER BY idx")

    if out["common"] == 0:
        out["reason"] = (f"у снимков нет ни одного общего значения ключа «"
                         f"{key_a}»: сравнивать строки не с чем — либо ключи"
                         " разошлись, либо заморозки про разные выборки")
        out["reason_kind"] = "thin"
        return out

    cols_a, cols_b = _columns_of(a_rows), _columns_of(b_rows)
    both = sorted((cols_a & cols_b) - {key_a})
    out["fields_only_a"] = sorted(cols_a - cols_b - {key_a})
    out["fields_only_b"] = sorted(cols_b - cols_a - {key_a})

    wanted = [f.strip() for f in (fields or []) if f and f.strip()]
    counted = both
    if wanted:
        absent = [f for f in wanted if f not in both]
        if absent:
            out["notes"].append(
                f"полей нет в обоих снимках (или это ключ «{key_a}»): "
                + ", ".join(absent) + " — они не пересчитаны")
        counted = [f for f in both if f in wanted]
    if len(counted) > FIELD_LIMIT:
        out["notes"].append(f"полей в снимках больше, чем пересчитано:"
                            f" показаны первые {FIELD_LIMIT}, ещё"
                            f" {len(counted) - FIELD_LIMIT} обрезаны")
        counted = counted[:FIELD_LIMIT]
    if not counted:
        out["reason"] = ("кроме ключа в обоих снимках нет полей: пересчитывать"
                         " изменение нечего — сравнение строк есть у «⏳ Машины"
                         " времени»")
        out["reason_kind"] = "no_text"
        return out

    moved = set()
    fields_out = []
    for name in counted:
        hits = []
        for key in common_keys:
            old = snapshots._text(a_rows[key].get(name))
            new = snapshots._text(b_rows[key].get(name))
            if old != new:
                hits.append({"key": key, "old": old, "new": new})
                moved.add(key)
        fields_out.append({"field": name, "changed": len(hits),
                           "share": round(len(hits) * 100.0 / out["common"], 2),
                           "examples": hits[:FIELD_EXAMPLES],
                           "examples_more": max(0, len(hits) - FIELD_EXAMPLES)})

    fields_out.sort(key=lambda f: (-f["changed"], f["field"]))
    out["fields"] = fields_out
    out["fields_n"] = len(fields_out)
    out["skipped_fields"] = len(both) - len(fields_out)
    out["changed_keys"] = len(moved)
    out["unchanged"] = out["common"] - len(moved)
    out["notes"] = out["notes"] + _notes(out, key_a)
    out["ok"] = True
    return out


def _notes(out: dict, key_field: str) -> list:
    notes = [f"сравниваются два заморозка по написанию ключа «{key_field}»:"
             f" в первом строк с ключом {out['keys_a']}, во втором"
             f" {out['keys_b']}, общих {out['common']}"]
    notes.append("значения сравниваются как написания: 100 и 100.0 — это два"
                 " написания одного числа, пустота против числа — тоже изменение")
    if out["no_key_a"] or out["no_key_b"]:
        notes.append(f"строк без значения ключа: в первом снимке"
                     f" {out['no_key_a']}, во втором {out['no_key_b']} — они не"
                     " вошли в сравнение: строку без ключа нельзя ни найти, ни"
                     " признать изменённой")
    if out["fields_only_a"] or out["fields_only_b"]:
        parts = []
        if out["fields_only_b"]:
            parts.append("добавлены во втором снимке: "
                         + ", ".join(out["fields_only_b"]))
        if out["fields_only_a"]:
            parts.append("были только в первом: "
                         + ", ".join(out["fields_only_a"]))
        notes.append("набор полей между снимками разный (" + "; ".join(parts)
                     + "): новое поле не считается изменением каждой строки")
    if out["dup_a"] or out["dup_b"]:
        notes.append(f"ключей-дубликатов: в первом снимке {out['dup_a']},"
                     f" во втором {out['dup_b']} — при повторе ключа взята"
                     " последняя строка, сравнение по таким ключам неточное")
    capped = [out[side]["name"] for side in ("a", "b") if out[side]["capped"]]
    if capped:
        notes.append("снимок был срезан лимитом строк: «" + "», «".join(capped)
                     + "» — сравнивалась только снятая часть, и «новых строк»"
                       " на срезанном снимке могло просто не помещаться")
    if out["only_a"] > out["key_sample"] or out["only_b"] > out["key_sample"]:
        notes.append(f"списки ключей показаны частично: не больше"
                     f" {out['key_sample']} имён, остальные названы числом")
    if any(f["examples_more"] for f in out["fields"]):
        notes.append(f"примеров old/new на поле показывается не больше"
                     f" {FIELD_EXAMPLES}: поле названо числом изменённых строк,"
                     " а не всеми своими изменениями")
    if (out["a"]["source"] != out["b"]["source"]
            or out["a"]["db"] != out["b"]["db"]
            or out["a"]["kind"] != out["b"]["kind"]):
        notes.append("заморозки сделаны из разных источников (разные таблицы,"
                     " базы или способ снятия): совпадение ключей здесь не"
                     " гарантия, что это одни и те же строки")
    if out["skipped_fields"]:
        notes.append(f"полей в обоих снимках больше, чем пересчитано:"
                     f" ещё {out['skipped_fields']} не показаны — назовите их"
                     " списком, если нужны именно они")
    return notes
