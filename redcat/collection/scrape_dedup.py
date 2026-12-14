"""
Дедупликация записей по id_field
================================
Бывают фиды, где один и тот же external_id приходит дважды в одном
прогоне (например, а101 — 10 дублей в сутки). Такие повторы:
  • раздувают объём фида и занижают покрытие сверки;
  • затирают друг друга в snapshot-сравнении (кто последний — тот и
    «истина»), из-за чего изменения полей не видны;
  • ломают record_history (одной записи приписываются два значения).

Правило: среди строк с одинаковым id оставляем одну — «самую свежую» по
первому попавшемуся временнóму полю (last_update_date и т.п.), иначе
последнюю по порядку фида. «Свежесть» мерим по моменту времени, потому что
форматы дат в фидах разные (ISO, ДД.ММ.ГГГГ, unix-секунды). Строки без id не
трогаем.

    from redcat.collection.scrape_dedup import dedup_rows
    rows, removed, examples = dedup_rows(rows, spec)
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

# Поля-кандидаты «даты изменения» в порядке предпочтения.
# Сравнивать их строкой НЕЛЬЗЯ: в живых фидах встречаются и ISO
# (`2026-01-02T10:20:30Z`), и `ДД.ММ.ГГГГ` (`05.12.2025`), и unix-время.
# Лексикографически "05.12.2025" больше, чем "01.02.2026", поэтому самая старая
# запись побеждала и свежие правки полей терялись. Значения приводим к
# числу-моменту, а строкой сравниваем только то, что не удалось распарсить.
TS_FIELDS = ("last_update_date", "last_update", "updated_at", "updatedAt",
             "modification_date", "modificationts", "change_date",
             "creation_date", "created_at", "published_at", "date", "timestamp")

_NULLISH = ("", "nan", "none", "null")

# Порядок важен: сначала самые длинные/точные форматы.
_DATE_FORMATS = ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S",
                 "%Y-%m-%d %H:%M", "%Y-%m-%d", "%d.%m.%Y %H:%M:%S",
                 "%d.%m.%Y %H:%M", "%d.%m.%Y", "%Y/%m/%d %H:%M", "%Y/%m/%d")


def as_moment(value):
    """Значение временнóго поля → секунды эпохи, или None если не дата.

    Числа трактуют как unix-время (секунды или миллисекунды). Даты — по
    перечисленным форматам, суффикс `Z` в ISO-строке не мешает: на него
    завязан только хвост `%S`, который strptime съедает вместе с `Z`-строкой
    лишь через обрезку, поэтому `Z` отрезается заранее.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        x = float(value)
        if x > 1e11:          # миллисекунды
            x /= 1000.0
        return x if 0 < x < 4e9 else None
    s = str(value).strip()
    if not s or s.lower() in _NULLISH:
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def row_id(row, id_field):
    """Идентификатор строки или None. 535 / '535' / '535.0' — одно и то же."""
    v = row.get(id_field)
    if v is None:
        return None
    s = str(v).strip()
    if not s or s.lower() in _NULLISH:
        return None
    return s[:-2] if re.fullmatch(r"\d+\.0", s) else s


def _best_idx(rows, idxs):
    """Из индексов-дублей выбрать «самую свежую» запись.

    Первое попавшееся временнóе поле, в котором хоть что-то заполнено, решает
    исход: значения сравниваются как моменты времени (см. `as_moment`), а не как
    строки. Если ни одно значение не читается как дата — возвращаемся к прежнему
    поведению «кто строкой больше» (для однородных ISO-строк оно корректно).
    """
    for tf in TS_FIELDS:
        vals = [(i, str(rows[i].get(tf) or "")) for i in idxs]
        if not any(v for _, v in vals):
            continue
        timed = [(as_moment(rows[i].get(tf)), i) for i, _ in vals]
        timed = [t for t in timed if t[0] is not None]
        if timed:
            return max(timed)[1]
        return max(vals, key=lambda kv: kv[1])[0]
    return idxs[-1]  # нет времени — берём последнего в фиде (как было и раньше)


def row_key(row, spec):
    """Ключ строки с учётом spec.unique_key (или прежний row_id).

    Составной ключ нужен фидам, где один id описывает несколько разных
    записей (regulations: регламент × ЖК). Если хоть одна колонка ключа
    пуста — строка считается безключевой: её не с чем схлопывать, и она
    уходит как есть (так же, как раньше вели себя строки без id).
    """
    uk = tuple(getattr(spec, "unique_key", ()) or ())
    if not uk:
        return row_id(row, getattr(spec, "id_field", "") or "")
    parts = []
    for col in uk:
        v = row_id(row, col)
        if v is None:
            return None
        parts.append(v)
    return "|".join(parts)


def dedup_rows(rows, spec):
    """Возвращает (дедуплированные строки, сколько убрали, примеры id).

    Порядок сохранения: позиция первого вхождения id в исходном списке.
    """
    id_field = getattr(spec, "id_field", "") or ""
    unique_key = tuple(getattr(spec, "unique_key", ()) or ())
    if (not id_field and not unique_key) or not rows:
        return rows, 0, []

    buckets: dict[str, list[int]] = {}
    order: list = []          # ("k", key) | ("r", row) — без id хвостом как есть
    for i, r in enumerate(rows):
        k = row_key(r, spec)
        if k is None:
            order.append(("r", r))
            continue
        if k not in buckets:
            order.append(("k", k))
        buckets.setdefault(k, []).append(i)

    if all(len(v) == 1 for v in buckets.values()):
        return rows, 0, []

    removed, dup_examples = 0, []
    kept = []
    for kind, val in order:
        if kind == "r":
            kept.append(val)
            continue
        idxs = buckets[val]
        keep_idx = _best_idx(rows, idxs)
        kept.append(rows[keep_idx])
        if len(idxs) > 1:
            removed += len(idxs) - 1
            if len(dup_examples) < 5:
                dup_examples.append(val)
    return kept, removed, dup_examples
