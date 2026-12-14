"""Формы значений поля: в каких написаниях приходит одно и то же.

Дата в пяти форматах, цена то числом, то строкой с «₽», «да» то «Да», то «+» —
это не разные значения, а разные написания одного. Именно они ломают сортировку
и двойной счёт. Профиль поля считает, какие написания есть; уникальность —
повторяются ли они; этот блок — к какой форме каждый написание относится.

Как это считается
-----------------
Форма определяется по написанию, а не по объявленному типу колонки: «12» в TEXT
— число по форме, и блок так и пишет. Перепись берётся по всей таблице, пустота
и заглушки вынуты теми же функциями, что у «🕳 Провалов» и «🔑 Уникальности»,
поэтому форма посчитана по строкам, а не по написаниям. Нераспознанное — это
форма «обычный текст», а не ошибка: выдумывать тип, которого в написании нет,
нельзя.
"""

from __future__ import annotations

import re
import sqlite3

from redcat.data import analytics_kit
from redcat.data.do_core import DataError, _columns, connect_ro
from redcat.data.empty_fields import _blank, _q
from redcat.data.field_profile import _group, _real

EXAMPLES_MAX = 3

# порядок важен: «2026-03-01 07:15» проверяется раньше date_iso, «150 000 ₽» —
# раньше числовых форм, «0.00» — раньше даты точками, а цена с тысячными
# интервалами «10 666 190.00» обязана остаться числом, а не телефоном
DETECTORS = [
    ("url", "ссылка", re.compile(r"^https?://\S+$", re.I)),
    ("email", "почтовый адрес", re.compile(r"^\S+@\S+\.\S+$")),
    ("datetime", "дата со временем",
     re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?$")),
    ("date_iso", "дата через дефисы", re.compile(r"^\d{4}-\d{2}-\d{2}$")),
    ("date_text", "дата словом",
     re.compile(r"^\d{1,2}[ -]?[а-яёa-z]{3,9}[ -]?\d{4}$", re.I)),
    ("period", "квартал или период",
     re.compile(r"^([qk]\s?[1-4]|[ivx]{1,3})\s?[ .]?\s?\d{4}$", re.I)),
    ("year", "год четырьмя цифрами", re.compile(r"^(19|20)\d{2}$")),
    ("money", "денежная строка",
     re.compile(r"^[\d\s.,-]+\s?(руб|₽|у\.?\s?е|\$|€|грн|тг)\.?$", re.I)),
    ("num_grouped", "число с разделителем тысяч",
     re.compile(r"^[+-]?\d{1,3}([ ._]\d{3})+([,.]\d+)?$")),
    # разделитель обязателен: иначе «12» забиралось десятичным числом
    ("decimal", "десятичное число", re.compile(r"^[+-]?\d+[.,]\d+$")),
    ("int", "целое число", re.compile(r"^[+-]?\d+$")),
    ("date_dmy", "дата точками или дробями",
     re.compile(r"^\d{1,2}[./-]\d{1,2}([./-]\d{2,4})?$")),
    ("bool", "да или нет",
     re.compile(r"^(да|нет|yes|no|true|false|истина|ложь|\+|-)$", re.I)),
]

# телефон проверяется не одним regex'ом: форма «много цифр и пробелов»
# совпадает с ценой, и отличает её только начало номера и отсутствие дробей
PHONE_SHAPE = re.compile(r"^\+?[\d\s().-]{9,19}$")
PHONE_TAIL = re.compile(r"[.,]\d{2}$")


def _is_phone(value: str) -> bool:
    if not PHONE_SHAPE.match(value) or PHONE_TAIL.search(value):
        return False
    digits = sum(c.isdigit() for c in value)
    if not 10 <= digits <= 15:
        return False
    return value.startswith("+") or value.startswith("8") or value.startswith("(")

FAMILY = {
    "url": "адрес", "email": "адрес",
    "datetime": "дата", "date_iso": "дата", "date_dmy": "дата",
    "date_text": "дата", "period": "дата", "year": "дата",
    "num_grouped": "число", "decimal": "число", "money": "число",
    "int": "число",
    "phone": "адрес", "bool": "флаг", "text": "текст",
}

LABELS = {name: label for name, label, _ in DETECTORS}
LABELS["phone"] = "телефон"
LABELS["text"] = "обычный текст"

# форма «да или нет» слишком короткая, чтобы спорить с телефонными символами
_ORDER_NOTE = ("формы определяются по написанию и по порядку проверки: первое"
               " совпадение выигрывает, поэтому «12.5» здесь — число, а не"
               " день и месяц")


def _fold(text: str) -> str:
    """Неразрывные и тонкие пробелы становятся обычными: «150\xa0000 ₽» —
    та же денежная строка, что «150 000 ₽»."""
    return str(text).replace("\u00a0", " ").replace("\u2009", " ").strip()


def _detect(text: str) -> str:
    value = _fold(text)
    for name, _label, rx in DETECTORS:
        if name == "date_dmy" and _is_phone(value):
            # телефон стоит в списке сразу после даты точками: до «\d{1,2}[./-]»
            # он дошёл бы только как дата, поэтому решение принимается здесь
            return "phone"
        if rx.match(value):
            return name
    return "text"


# формы, столкновение которых в одном поле ломает разбор: даты нельзя
# сортировать, числа нельзя суммировать, пока написания не сведены к одному
DATE_MIX = ("date_iso", "date_dmy", "datetime", "date_text")
NUM_MIX = ("int", "num_grouped", "decimal", "money")


def _colliding(formats, names) -> list:
    """Метки столкновившихся форм — в том порядке, в котором они в ответе."""
    return [b["label"] for b in formats if b["format"] in names]


def scan(db_path, table: str, field: str, examples: int = EXAMPLES_MAX) -> dict:
    out = {"ok": False, "table": (table or "").strip(),
           "field": (field or "").strip(), "rows": 0, "rows_in": 0,
           "values_n": 0, "formats": [], "dominant": None,
           "mixed_dates": False, "mixed_numbers": False,
           "date_forms": [], "number_forms": [], "sql": "",
           "notes": [], "reason": None, "reason_kind": None}
    if not out["table"] or not out["field"]:
        out["reason"] = "Нужны таблица и поле: форму значения без поля не назвать"
        out["reason_kind"] = "broken"
        return out
    try:
        conn = connect_ro(db_path)
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    with conn:
        try:
            names = [c["name"] for c in _columns(conn, out["table"])]
        except (sqlite3.Error, DataError) as e:
            msg = str(getattr(e, "message", None) or e)
            out["reason"] = msg if out["table"] in msg else (
                f"{msg} (таблица: {out['table']})")
            out["reason_kind"] = "broken"
            return out
        if out["field"] not in names:
            out["reason"] = (f"В таблице «{out['table']}» нет поля"
                             f" «{out['field']}»")
            out["reason_kind"] = "broken"
            return out
        col = _q(out["field"])
        try:
            out["rows"] = int(conn.execute(
                f"SELECT COUNT(*) FROM {_q(out['table'])}").fetchone()[0])
            sql = (f"SELECT {_group(col)} AS v, COUNT(*) AS c\n"
                   f"  FROM {_q(out['table'])}\n"
                   f" WHERE {_real(col)}\n  GROUP BY v\n"
                   f" ORDER BY c DESC, v")
            out["sql"] = sql
            listed = conn.execute(sql).fetchall()
        except (sqlite3.Error, DataError) as e:
            out["reason"] = analytics_kit.human_reason(
                getattr(e, "message", None) or str(e))
            out["reason_kind"] = "broken"
            return out

    rows_in = sum(int(r["c"]) for r in listed)
    out["rows_in"] = rows_in
    out["values_n"] = len(listed)
    if not listed:
        # «форм нет» было бы похоже на «поле чистое»: на деле считать не по чему
        out["reason"] = (f"В поле «{out['field']}» таблицы «{out['table']}»"
                         " нет настоящих значений: называть формы не по чему")
        out["reason_kind"] = "empty"
        return out

    bucket: dict = {}
    for r in listed:
        name = _detect(r["v"])
        b = bucket.setdefault(name, {"format": name,
                                     "label": LABELS.get(name, name),
                                     "values": 0, "rows": 0, "examples": []})
        b["values"] += 1
        b["rows"] += int(r["c"])
        if len(b["examples"]) < examples:
            b["examples"].append(str(r["v"]))
    formats = sorted(bucket.values(),
                     key=lambda b: (-b["rows"], -b["values"], b["format"]))
    for b in formats:
        b["share"] = b["rows"] / rows_in
        b["family"] = FAMILY.get(b["format"], "текст")
        b["examples_more"] = max(b["values"] - len(b["examples"]), 0)
    out["formats"] = formats
    out["dominant"] = formats[0]["format"]
    out["date_forms"] = _colliding(formats, DATE_MIX)
    out["number_forms"] = _colliding(formats, NUM_MIX)
    out["mixed_dates"] = len(out["date_forms"]) > 1
    out["mixed_numbers"] = len(out["number_forms"]) > 1
    out["ok"] = True
    out["notes"] = _notes(out)
    return out


def _notes(out) -> list:
    names = [b["format"] for b in out["formats"]]
    notes = [f"просмотрена вся таблица, а не выборка: строк: {out['rows']},"
             f" настоящих строк поля: {out['rows_in']}, разных написаний:"
             f" {out['values_n']}"]
    if out["mixed_dates"]:
        notes.append(f"в поле несколько форм даты: {' / '.join(out['date_forms'])}"
                     " — сортировка и сравнение по такому полю работают"
                     " неправильно, пока написания не сведены к одной форме")
    if out["mixed_numbers"]:
        notes.append(f"в поле несколько форм числа:"
                     f" {' / '.join(out['number_forms'])} — одна величина в"
                     " разных написаниях, и сумма по такому полю разойдётся")
    if names == ["text"]:
        notes.append("все написания — обычный текст: либо поле и правда"
                     " текстовое, либо проверка слишком узкая; форма это"
                     " наблюдение, а не приговор")
    if out["dominant"]:
        top = out["formats"][0]
        notes.append(f"главная форма: {top['label']},"
                     f" строк: {top['rows']} из {out['rows_in']}")
    if len(out["formats"]) > 1:
        notes.append(f"форм в поле: {len(out['formats'])} — редкие написания"
                     " обычно и есть ошибка сбора или ручной правки")
    notes.append(_ORDER_NOTE)
    notes.append("форма определена по написанию, а не по типу колонки:"
                 " «12» в TEXT — число по форме")
    return notes
