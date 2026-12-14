"""
СЛОВАРЬ ПОЛЕЙ
=============
В рабочей таблице шестьдесят колонок: `attr_114`, `UF_CRM_1628`, `price_m2`.
Spec подсказывает английское имя, а чем именно поле является в работе и кому
ему верить — нет. Словарь хранит человеческое описание колонки (что это,
откуда, на что похоже) и рядом кладёт фактический профиль: заполненность,
число разных значений, примеры. Так видно, что «описание говорит „цена за
м²“, а поле на 12 % заполнено и лежит в разбросе 300…900 000» — то есть
описание устарело.

Что здесь чистое, а что стучится в базу
---------------------------------------
* `profile_columns`, `merge`, `coverage`, `gaps` — чистые функции по строкам:
  их можно проверить без единой базы.
* `notes`, `set_note`, `counts` — только studio.db, слой пользователя.
  Собранные базы словарь не трогает никогда.

Пустое по-честному
------------------
`None`, `""` и строка из пробелов — всё «пусто». Иначе заполненность
начинает врать: колонка из пустых строк выглядела бы на 100 % живой.
"""

from __future__ import annotations

from datetime import datetime

from redcat.data import field_labels
from redcat.data import field_semantics
from redcat.data import studio_store as store

SAMPLE_LIMIT = 3
SAMPLE_MAX_LEN = 80
UNKNOWN_KIND = "текст"


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _trim(text) -> str:
    s = "" if text is None else str(text)
    s = " ".join(s.split())
    return s if len(s) <= SAMPLE_MAX_LEN else s[:SAMPLE_MAX_LEN - 1] + "…"


# ── чистая часть: профиль колонок ───────────────────────────────────────────
def profile_columns(rows: list, columns: list, rows_total=None,
                    sample_limit: int = SAMPLE_LIMIT) -> list:
    """Профиль каждой колонки по переданным строкам (обычно — выборке).

    `rows_total` передаётся отдельно и значит «строк во всей таблице»:
    процент заполнения считается по профильным строкам, а масштаб — по
    таблице целиком. Смешивать их в одном числе значит врать о размере.
    """
    profiled = len(rows or [])
    total = int(rows_total) if rows_total is not None else profiled
    out: list = []
    for field in (columns or []):
        values = [r.get(field) for r in (rows or []) if isinstance(r, dict)]
        non_blank = [v for v in values if not _is_blank(v)]
        distinct: list = []
        seen: set = set()
        for value in non_blank:
            key = str(value)
            if key in seen:
                continue
            seen.add(key)
            distinct.append(key)
        out.append({
            "field": field,
            "label": field_labels.label_for(field) or field,
            "kind": field_semantics.classify(field) or UNKNOWN_KIND,
            "profiled": profiled,
            "rows_total": total,
            "rows_filled": len(non_blank),
            "filled": round(100.0 * len(non_blank) / profiled, 1)
                      if profiled else 0.0,
            "distinct": len(distinct),
            "samples": [_trim(v) for v in distinct[:max(0, int(sample_limit))]],
        })
    return out


def merge(profile: list, notes: dict) -> list:
    """Кладёт описания поверх профиля, не портя исходный список."""
    merged: list = []
    for item in (profile or []):
        note = (notes or {}).get(item.get("field")) or {}
        row = dict(item)
        row["title"] = note.get("title") or ""
        row["description"] = note.get("description") or ""
        row["owner"] = note.get("owner") or ""
        row["note_updated"] = note.get("updated") or ""
        merged.append(row)
    return merged


def is_described(item: dict) -> bool:
    return bool((item or {}).get("description")
                or (item or {}).get("title"))


def coverage(profile: list) -> dict:
    """Сколько колонок описаны — «цифра забитости» самого словаря."""
    total = len(profile or [])
    described = sum(1 for item in (profile or []) if is_described(item))
    return {
        "total": total,
        "described": described,
        "missing": total - described,
        "percent": round(100.0 * described / total, 1) if total else 0.0,
    }


def gaps(profile: list) -> list:
    """Колонки без описания — то, с чего стоит начинать заполнение словаря."""
    return [item for item in (profile or []) if not is_described(item)]


# ── хранение описаний (studio.db) ───────────────────────────────────────────
def notes(db_path, source: str) -> dict:
    """{имя поля: описание} для одного источника."""
    with store.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT field, title, description, owner, updated"
            " FROM field_dictionary WHERE source = ?",
            (str(source or "").strip(),)).fetchall()
    return {r["field"]: {"title": r["title"] or "",
                         "description": r["description"] or "",
                         "owner": r["owner"] or "",
                         "updated": r["updated"] or ""} for r in rows}


def set_note(db_path, source, field, title=None, description=None,
             owner=None) -> dict:
    """Upsert описания колонки.

    `None` — не трогать значение, `""` — очистить. Когда после правки от
    записи не осталось ничего, строка уходит: словарь должен честно
    показывать «описания нет», а не пустую карточку.
    """
    src = str(source or "").strip()
    fld = str(field or "").strip()
    if not src:
        raise ValueError("Не указан источник (таблица)")
    if not fld:
        raise ValueError("Не указано поле")
    current = notes(db_path, src).get(fld, {})
    new_title = current.get("title", "") if title is None else str(title).strip()
    new_desc = (current.get("description", "") if description is None
                else str(description).strip())
    new_owner = current.get("owner", "") if owner is None else str(owner).strip()
    with store.connect(db_path) as conn:
        if not (new_title or new_desc or new_owner):
            conn.execute("DELETE FROM field_dictionary"
                         " WHERE source = ? AND field = ?", (src, fld))
            conn.commit()
            return {"source": src, "field": fld, "removed": True}
        conn.execute(
            "INSERT INTO field_dictionary (source, field, title, description,"
            " owner, updated) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(source, field) DO UPDATE SET title = excluded.title,"
            " description = excluded.description, owner = excluded.owner,"
            " updated = excluded.updated",
            (src, fld, new_title, new_desc, new_owner, _now()))
        conn.commit()
    return {"source": src, "field": fld, "title": new_title,
            "description": new_desc, "owner": new_owner, "removed": False}


def counts(db_path) -> dict:
    """Сколько источников и колонок уже описаны — плашка в Обзор."""
    with store.connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COUNT(DISTINCT source) AS s"
            " FROM field_dictionary").fetchone()
        return {"sources": int(row["s"] or 0), "notes": int(row["n"] or 0)}


def described_sources(db_path) -> list:
    with store.connect(db_path) as conn:
        return [r["source"] for r in conn.execute(
            "SELECT source, COUNT(*) AS n FROM field_dictionary"
            " GROUP BY source ORDER BY n DESC, source")]
