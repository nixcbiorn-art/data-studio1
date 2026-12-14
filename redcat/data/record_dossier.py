"""Досье на одну запись: что с ней связано по объявленным связям.

`links.linked_rows` переходит по одной связи, которую человек выбрал сам. Это
половина ответа: чтобы разобраться в записи, нужно знать, куда она вообще
ссылается, — а это список, который человек помнить не обязан.

Блок собирает список из того, что уже есть: объявленные связи (`links`) и тот же
способ перехода. Никакой магии угадывания здесь не нужно — её делает экран
«🔗 Связи» (`link_candidates`), где кандидат подтверждается цифрами.

Что ответ обещает и держит
--------------------------
* только объявленное: если связи нет, записей в ответе нет, и оговорка говорит,
  что это «никто не объявил», а не «связей не бывает»;
* одно поле — один проход: связи этой же таблицы по другим полям не подмешиваются
  (их значение живёт в другой колонке), но посчитаны и названы;
* обе стороны одинаковы: связь «справочник → строки» ведёт и от строки к
  справочнику;
* битая сторона не роняет ответ: у неё своя строка со своей причиной;
* пустой ответ отличается от сломанного: «нет такой связки» и «нет такой
  таблицы» — разное, и человек чинит их по-разному.
"""

from __future__ import annotations

import sqlite3

from redcat.data import analytics_kit, links
from redcat.data.do_core import DataError, connect_ro

PAGE_DEFAULT = 8
PAGE_MAX = 200
MAX_HOPS = 12


def _q(ident: str) -> str:
    return '"' + str(ident).replace('"', '""') + '"'


def _ends(link, table: str, field: str) -> list:
    """Куда ведёт объявленная связь, если стоять на этой паре таблица+поле."""
    if link["left_source"] == table and link["left_field"] == field:
        return [("forward", link["right_source"], link["right_field"])]
    if link["right_source"] == table and link["right_field"] == field:
        return [("back", link["left_source"], link["left_field"])]
    return []


def _rows(db, table: str, field: str, value: str, limit: int) -> dict:
    """Строки таблицы по значению поля — одна и та же работа для якоря и hopа."""
    out = {"ok": False, "table": table, "field": field, "columns": [],
           "rows": [], "count": 0, "truncated": False, "sql": "",
           "reason": None, "reason_kind": None}
    query = (f'SELECT * FROM {_q(table)} WHERE CAST({_q(field)} AS TEXT) = ?')
    out["sql"] = query
    try:
        conn = connect_ro(db)
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    try:
        names = [r["name"] for r in conn.execute(
            f"PRAGMA table_info({_q(table)})")]
        if field not in names:
            out["reason"] = f"В таблице «{table}» нет поля «{field}»"
            out["reason_kind"] = "broken"
            return out
        out["count"] = int(conn.execute(
            f"SELECT COUNT(*) FROM {_q(table)}"
            f" WHERE CAST({_q(field)} AS TEXT) = ?", (value,)).fetchone()[0])
        found = [dict(r) for r in conn.execute(
            query + " LIMIT ?", (value, limit + 1)).fetchall()]
        out["truncated"] = len(found) > limit
        out["rows"] = found[:limit]
        out["columns"] = names
        out["ok"] = True
    except sqlite3.Error as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
    finally:
        conn.close()
    return out


def build(studio_db, table: str, field: str, value, db_of,
          page_size: int = PAGE_DEFAULT) -> dict:
    """Всё, что связано с одной записью, по объявленным связям.

    `db_of` — та же функция, что выбирает базу сборки по имени таблицы: досье
    идёт через границы файлов, иначе «что связано с этим ЖК» на двух базах
    осталось бы вопросом без ответа.
    """
    if not table:
        raise ValueError("Нужно указать таблицу, из которой смотрят на запись")
    if not (field or "").strip():
        raise ValueError("Нужно указать поле, по которому ищут запись")
    text = "" if value is None else str(value).strip()
    if not text:
        raise ValueError("Нужно значение поля: досье собирается по одной записи")
    size = max(1, min(int(page_size or PAGE_DEFAULT), PAGE_MAX))
    out = {"ok": False, "table": table, "field": field.strip(), "value": text,
           "page_size": size, "anchor": {}, "hops": [], "notes": [],
           "links_total": 0, "links_used": 0, "links_other_field": 0,
           "max_hops": MAX_HOPS, "sql": "", "reason": None,
           "reason_kind": None}
    all_links = links.list_links(studio_db)
    out["links_total"] = len(all_links)
    used, other_field = [], 0
    for link in all_links:
        ends = _ends(link, table, out["field"])
        if ends:
            used.append((link, ends[0]))
        elif link["left_source"] == table or link["right_source"] == table:
            other_field += 1
    out["links_used"] = len(used)
    out["links_other_field"] = other_field
    if not used:
        out["reason"] = (f"Для «{table}.{out['field']}» не объявлено ни одной"
                         f" связи: кандидатов считает экран «🔗 Связи»")
        out["reason_kind"] = "empty"
        return out

    db = db_of(table)
    if db is None:
        out["reason"] = f"Базы с таблицей «{table}» ещё не собрано"
        out["reason_kind"] = "broken"
        return out
    anchor = _rows(db, table, out["field"], text, size)
    out["anchor"] = anchor
    out["sql"] = anchor["sql"]
    if anchor["ok"] is False:
        out["reason"] = anchor["reason"]
        out["reason_kind"] = anchor["reason_kind"]
        return out
    if anchor["count"] == 0:
        out["reason"] = (f"В таблице «{table}» нет строк, где"
                         f" «{out['field']}» = «{text}»: досье собирать не по"
                         f" чему")
        out["reason_kind"] = "empty"
        return out

    for link, (direction, other_table, other_field_name) in used[:MAX_HOPS]:
        hop = {"link_id": link["id"], "name": link["name"],
               "direction": direction, "note": link.get("note") or ""}
        other_db = db_of(other_table)
        if other_db is None:
            # путь не подставляют вместо базы: «ghosts» как имя файла открылся
            # бы ошибкой чтения, и её нельзя отличить от несобранного источника
            hop.update({"ok": False, "table": other_table, "columns": [],
                        "rows": [], "count": 0, "truncated": False,
                        "reason": f"Базы с таблицей «{other_table}» нет",
                        "reason_kind": "broken"})
        else:
            hop.update(_rows(other_db, other_table, other_field_name,
                             text, size))
        out["hops"].append(hop)
    if len(used) > MAX_HOPS:
        out["notes"].append(
            f"связей у этой пары больше, чем показывает экран: использованы"
            f" первые {MAX_HOPS} из {len(used)}")
    out["notes"].append(
        "досье знает только объявленные связи: то, что не объявлено, в ответ"
        " не попало — кандидатов посчитает экран «🔗 Связи»")
    if other_field:
        names = sorted({(l["left_field"] if l["left_source"] == table
                         else l["right_field"]) for l in all_links
                        if (l["left_source"] == table
                            or l["right_source"] == table)
                        and not _ends(l, table, out["field"])})
        out["notes"].append(
            f"связей этой таблицы по другим полям: {other_field}"
            f" ({', '.join(names)}) — они не использованы: значение ищут"
            " по чужой колонке")
    cut = [h for h in out["hops"] if h.get("truncated")]
    if cut:
        out["notes"].append(
            f"списков обрезано страницей в {size} строк: обрезано {len(cut)}"
            " связей, посчитанное число строк указано у каждой, и обрезанные"
            " не выданы за все")
    out["ok"] = True
    return out
