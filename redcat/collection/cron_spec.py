"""
CRON-РАСПИСАНИЕ ДЛЯ HUB
========================
Планировщик hub умел только «каждые N минут». Это ломается на реальном
графике: сбор нужен «в 8:30 по будням», а не «каждые 1440 минут с того
момента, как ты впервые нажал кнопку вчера в 14:07». Здесь появляется
разбор стандартной пятипольной cron-строки — на чистом stdlib, без
сторонних библиотек.

Формат
------
`минута час день-месяца месяц день-недели`, пробелы-разделители.
Поддержка: `*`, списки (`1,5`), диапазоны (`8-11`), шаги (`*/15`, `1-30/5`).
В днях недели `0` и `7` — оба воскресенье (приводим к `7`), `1` — понедельник:
так шкала совпадает с `datetime.isoweekday()` и не требует перевода.

Почему без «магии»
------------------
* Никаких `@daily`-алиасов: человек напишет `0 8 * * 1-5` и увидит
  расшифровку текстом.
* `next_after` никогда не возвращает время, равное исходному: иначе
  планировщик зациклился бы на одной минуте.
* Неверная строка даёт причину по полю, а не общий «некорректный cron».
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

FIELD_NAMES = ("минута", "час", "день месяца", "месяц", "день недели")
RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
# В cron день недели считается от воскресенья: 0 и 7 — оба воскресенье.
# Смешать эту шкалу с python-овой (0=понедельник) — самый частый способ
# получить «сбор по будням», который по будням и не запускается.
WEEKDAYS = {0: "вс", 1: "пн", 2: "вт", 3: "ср", 4: "чт", 5: "пт", 6: "сб",
            7: "вс"}
_TOKEN_RE = re.compile(r"^\d+(-\d+)?(/\d+)?$|^\*(/\d+)?$")


def _parse_part(part: str, lo: int, hi: int, label: str) -> tuple:
    """Один элемент списка → (множество значений, ошибка или None)."""
    text = part.strip()
    if not text:
        return set(), f"{label}: пустое значение"
    if not _TOKEN_RE.match(text):
        return set(), f"{label}: не разбирается «{text}»"
    step = 1
    base = text
    if "/" in text:
        base, _, raw_step = text.partition("/")
        if not raw_step.isdigit() or int(raw_step) < 1:
            return set(), f"{label}: шаг должен быть целым больше нуля"
        step = int(raw_step)
    if base == "*":
        start, end = lo, hi
    elif "-" in base:
        a, _, b = base.partition("-")
        if not (a.isdigit() and b.isdigit()):
            return set(), f"{label}: границы диапазона должны быть числами"
        start, end = int(a), int(b)
    else:
        if not base.isdigit():
            return set(), f"{label}: ожидалось число, получено «{base}»"
        start = end = int(base)
    if start < lo or end > hi:
        return set(), (f"{label}: значения должны быть в пределах"
                       f" {lo}–{hi}")
    if start > end:
        return set(), f"{label}: диапазон «{base}» перевёрнут"
    return {v for v in range(start, end + 1) if (v - start) % step == 0}, None


def parse(spec: str) -> tuple:
    """(словарь полей, None) или (None, причина). Никогда не бросает."""
    text = " ".join((spec or "").split())
    if not text:
        return None, "расписание пустое"
    parts = text.split(" ")
    if len(parts) != 5:
        return None, (f"нужно 5 полей (минута час день месяц день_недели),"
                      f" найдено {len(parts)}")
    out: dict = {}
    for index, (part, label) in enumerate(zip(parts, FIELD_NAMES)):
        lo, hi = RANGES[index]
        values = set()
        for element in part.split(","):
            got, error = _parse_part(element, lo, hi, label)
            if error:
                return None, error
            values |= got
        if index == 4:
            # 0 == воскресенье по распространённой традиции; приводим к 7,
            # чтобы «0» и «7» не были двумя именами одного дня.
            if 0 in values:
                values.discard(0)
                values.add(7)
        if not values:
            return None, f"{label}: не осталось ни одного значения"
        out[FIELD_NAMES[index]] = sorted(values)
    return out, None


def validate(spec: str) -> str | None:
    """Причина, по которой строка не является расписанием. None — годна."""
    _fields, error = parse(spec)
    return error


def _is_full(token: str, lo: int, hi: int) -> bool:
    values, error = _parse_part(token, lo, hi, "")
    return error is None and values == set(range(lo, hi + 1))


def _compiled(spec: str) -> dict:
    """Строка → готовые множества + признаки «поле ограничено человеком».

    Открытость поля нельзя выводить из множества значений: `*` в днях недели
    после нормализации даёт ровно те же семь цифр, что и явный список «1-7»,
    а смысл у них разный — ИЛИ по дням против жёсткого условия.
    """
    fields, error = parse(spec)
    if error:
        raise ValueError(error)
    parts = " ".join((spec or "").split()).split(" ")
    return {
        "minutes": set(fields[FIELD_NAMES[0]]),
        "hours": set(fields[FIELD_NAMES[1]]),
        "dom": set(fields[FIELD_NAMES[2]]),
        "months": set(fields[FIELD_NAMES[3]]),
        "dow": set(fields[FIELD_NAMES[4]]),
        "dom_limited": not _is_full(parts[2], 1, 31),
        "dow_limited": not _is_full(parts[4], 0, 7),
    }


def _day_hit(fields: dict, moment: datetime) -> bool:
    """День месяца и день недели в cron — ИЛИ, если ограничено хотя бы одно.

    Иначе «0 3 1 * 3» (первое число ИЛИ среда) не сработало бы ни в первое
    число, попавшее не в среду, ни в среду, попавшую не на первое число.
    """
    dom_hit = moment.day in fields["dom"]
    dow_hit = moment.isoweekday() in fields["dow"]   # 1=пн … 7=вс
    if fields["dom_limited"] and fields["dow_limited"]:
        return dom_hit or dow_hit
    if fields["dom_limited"]:
        return dom_hit
    if fields["dow_limited"]:
        return dow_hit
    return True


def matches(spec: str, moment: datetime) -> bool:
    """Пропадает ли данная минута под расписание (секунды отбрасываются)."""
    fields = _compiled(spec)
    if moment.month not in fields["months"]:
        return False
    if not _day_hit(fields, moment):
        return False
    return moment.minute in fields["minutes"] and moment.hour in fields["hours"]


def _next_month(moment: datetime) -> datetime:
    if moment.month == 12:
        return datetime(moment.year + 1, 1, 1)
    return datetime(moment.year, moment.month + 1, 1)


def _next_day(moment: datetime) -> datetime:
    return datetime(moment.year, moment.month, moment.day) + timedelta(days=1)


def next_after(spec: str, moment: datetime,
               horizon_minutes: int = 60 * 24 * 400) -> datetime | None:
    """Ближайший запуск строго после `moment` (секунды отбрасываются).

    Прыгаем блоками — месяц, сутки, — а не минута за минутой: «30 февраля»
    при переборе минут думал бы 576 000 раз и всё равно ответил «никогда».
    """
    fields = _compiled(spec)
    start = moment.replace(second=0, microsecond=0)
    cursor = start + timedelta(minutes=1)
    limit = start + timedelta(minutes=horizon_minutes)
    hours = sorted(fields["hours"])
    minutes = sorted(fields["minutes"])
    while cursor <= limit:
        if cursor.month not in fields["months"]:
            cursor = _next_month(cursor)
            continue
        if not _day_hit(fields, cursor):
            cursor = _next_day(cursor)
            continue
        for hour in hours:
            for minute in minutes:
                candidate = cursor.replace(hour=hour, minute=minute)
                if cursor <= candidate <= limit:
                    return candidate
        cursor = _next_day(cursor)
    return None


def is_due(spec: str, last_run: datetime | None, now: datetime,
           look_back_minutes: int = 60 * 24 * 8) -> bool:
    """Надо ли запускать задачу сейчас: был ли «окошко» расписания после last_run.

    Планировщик опрашивает не каждую минуту, а раз в 30 секунд, и после
    перезапуска машины пропущенные окна надо догнать. Поэтому «просрочено»
    здесь — это «между прошлым запуском и сейчас есть подходящая минута».
    Без last_run считаем, что задача никогда не запускалась: окно — вся
    история в пределах look_back.
    """
    start = (last_run if isinstance(last_run, datetime)
             else now - timedelta(minutes=look_back_minutes))
    nxt = next_after(spec, start, horizon_minutes=look_back_minutes)
    return bool(nxt and nxt <= now.replace(second=0, microsecond=0))


def describe(spec: str) -> str:
    """Человеческая расшифровка: «в 8:30 по будням» вместо `30 8 * * 1-5`."""
    fields, error = parse(spec)
    if error:
        return f"не распознано: {error}"
    parts = " ".join((spec or "").split()).split(" ")
    minutes = fields[FIELD_NAMES[0]]
    hours = fields[FIELD_NAMES[1]]
    days = fields[FIELD_NAMES[4]]
    months = fields[FIELD_NAMES[3]]
    doms = fields[FIELD_NAMES[2]]
    when = []
    if hours == list(range(0, 24)) and minutes != list(range(0, 60)):
        when.append("в " + ", ".join(f"{m:02d} мин" for m in minutes[:6])
                    + ("…" if len(minutes) > 6 else ""))
    elif len(hours) <= 6 and len(minutes) <= 4:
        when.append("в " + ", ".join(f"{h:02d}:{m:02d}" for h in hours[:6]
                                     for m in minutes[:4]))
    else:
        when.append(f"в {len(hours)} часовых значений на {len(minutes)}"
                    f" минутах")
    # Открытость смотрим по исходному токену, а не по множеству: `*` после
    # нормализации выглядит как «все семь дней» и печатался бы лишним «по …».
    if not _is_full(parts[4], 0, 7):
        names = [WEEKDAYS.get(d, "?") for d in sorted(days)]
        phrase = ", ".join(names)
        if sorted(days) == [1, 2, 3, 4, 5]:
            phrase += " (будни)"
        elif sorted(days) in ([0, 6], [6, 7], [6]):
            phrase += " (выходные)"
        when.append("по " + phrase)
    if not _is_full(parts[2], 1, 31):
        when.append("числа месяца: " + ", ".join(str(d) for d in doms[:6])
                    + ("…" if len(doms) > 6 else ""))
    if not _is_full(parts[3], 1, 12):
        when.append(f"месяцев: {len(months)}")
    return "; ".join(dict.fromkeys(when))


def preview(spec: str, now: datetime, count: int = 3) -> dict:
    """Расшифровка + ближайшие запуски — то, что показывает интерфейс."""
    fields, error = parse(spec)
    if error:
        return {"ok": False, "reason": error, "reason_kind": "broken"}
    out: list = []
    cursor = now
    for _ in range(max(1, min(int(count or 3), 10))):
        nxt = next_after(spec, cursor)
        if nxt is None:
            break
        out.append(nxt.isoformat(timespec="minutes"))
        cursor = nxt
    return {"ok": True, "spec": " ".join((spec or "").split()),
            "describe": describe(spec), "next": out,
            "fields": fields,
            "note": None if out else ("за 400 суток ни одного запуска —"
                                      f" проверьте даты ({error or ''})")}
