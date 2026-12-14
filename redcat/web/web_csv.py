"""web_csv — разбор и конвертация CSV при загрузке."""
from __future__ import annotations

import re


_CSV_UPLOAD_STATE: dict = {}


def _csv_dedupe_idents(names: list) -> list:
    """Превращает произвольные заголовки CSV в безопасные и уникальные
    имена колонок SQLite: только буквы/цифры/подчёркивание, не с цифры,
    без повторов (второй «Цена» станет «Цена_2»)."""
    used = set()
    out = []
    for i, raw in enumerate(names):
        name = re.sub(r"[^0-9A-Za-zА-Яа-яЁё_]+", "_", str(raw or "").strip())
        name = name.strip("_") or f"col_{i + 1}"
        if name[0].isdigit():
            name = f"c_{name}"
        base, n = name, 2
        while name in used:
            name = f"{base}_{n}"
            n += 1
        used.add(name)
        out.append(name)
    return out


# Разрешённые записи числа. int()/float() от Python принимают куда больше:
# «12_345» (подчёркивание как разделитель) и «nan»/«inf». Из-за этого колонка
# идентификаторов вида 12_345 получала тип INTEGER и при записи теряла
# подчёркивание — в базу ложилось число, которого в файле не было, а «nan»
# становился REAL-колонкой, SQLite же хранит NULL вместо NaN: значение
# исчезало. Тип выбирается только по полностью числовой записи.
_INT_RE = re.compile(r"[+-]?\d+")
_REAL_RE = re.compile(r"[+-]?(\d+(\.\d*)?|\.\d+)")


def _is_int_text(value) -> bool:
    return bool(_INT_RE.fullmatch(str(value).strip()))


def _is_real_text(value) -> bool:
    """Число с точкой или запятой. Целое тоже проходит — REAL колонка её примет."""
    return bool(_REAL_RE.fullmatch(str(value).strip().replace(",", ".")))


def _csv_sniff_type(sample: list) -> str:
    """INTEGER/REAL/TEXT по образцу значений — чтобы загруженная колонка
    вела себя как собранная через API: сортировалась как число, попадала
    в распределения и выбросы, а не оставалась непрозрачным текстом."""
    if not sample:
        return "TEXT"
    if all(_is_int_text(v) for v in sample):
        return "INTEGER"
    if all(_is_real_text(v) for v in sample):
        return "REAL"
    return "TEXT"


def _csv_convert(value, sql_type):
    if value is None or value == "":
        return None
    if sql_type == "INTEGER":
        # то, что не является числом целиком, НЕ приводится: «12_345» должен
        # остаться текстом, а не тихо превратиться в 12345
        return int(str(value).strip()) if _is_int_text(value) else None
    if sql_type == "REAL":
        text = str(value).strip().replace(",", ".")
        return float(text) if _is_real_text(value) else None
    return value


def _csv_pad_row(row: list, n: int) -> tuple:
    """Достраивает/обрезает строку до числа колонок — реальные CSV не
    всегда идеально прямоугольны (лишняя или недостающая ячейка в конце)."""
    row = list(row) + [None] * (n - len(row))
    return tuple(row[:n])
