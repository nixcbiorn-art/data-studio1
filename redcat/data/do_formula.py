"""do_formula — проверка и вычисление формул над строками."""
from __future__ import annotations

import re
from redcat.data.do_core import DataError


# ──────────────────────────────────────────────────────────────
#  ВЫЧИСЛЯЕМЫЕ КОЛОНКИ (безопасная формула)
# ──────────────────────────────────────────────────────────────
_SAFE_EXPR = re.compile(r"^[\w\s.+\-*/()%<>=!]+$")


_DOUBLE_STAR = re.compile(r"\*\s*\*")

# Красные флаги: «__» открывает dunder-атрибуты (().__class__, price.__class__).
# Массовая правка из web проходила только через _SAFE_EXPR, где ( . _
# разрешены, — этого хватало для цепочки dunder'ов до произвольного кода.
# Теперь проверка обязательна и внутри eval_formula. Скобки при этом РАЗРЕШЕНЫ:
# с запретом «__» они не дают ни вызовов (неимена колонок отсекает белый
# список имён), ни конструирования объектов — запятые, двоеточия, [] и {}
# вне алфавита формулы. Раньше скобки тоже запрещались, и это ломало
# сохранённые пользователем формулы вида (a+b)/c — регрессия правок 2026-10.
_DANGER = re.compile(r"__")


def _check_expr_shape(expr: str) -> None:
    """Обязательная форма формулы — общий страж для validate и eval."""
    text = expr or ""
    if _DOUBLE_STAR.search(text):
        raise DataError(
            "Оператор ** запрещён — вычисление слишком дорогое.")
    if _DANGER.search(text):
        raise DataError("В формуле запрещены «__»: они открывают доступ "
                        "к служебным атрибутам Python. Разрешены только "
                        "имена колонок, числа, скобки и знаки + - * / % > < =")
    if not _SAFE_EXPR.match(text):
        raise DataError("В формуле есть недопустимые символы. Разрешены имена "
                        "колонок, числа, скобки и знаки + - * / % > < =")


def _known_names(expr: str, allowed: set) -> tuple:
    """Имена колонок в формуле: нормализуем a.b и сверяем с белым списком."""
    normalized = re.sub(r"\b([A-Za-z_]\w*)\.(\w+)", r"\1_\2", expr)
    used = {m.group(0) for m in re.finditer(r"(?<![\w.])[A-Za-z_]\w*", normalized)}
    return used, sorted(used - allowed)


def validate_formula(expr: str, column_names) -> list:
    """Проверяет формулу до сохранения: символы, синтаксис, знакомые имена.

    Отдельно от eval_formula, потому что там проверить нельзя: на пустой
    строке любая формула честно падает на «нет такого имени», хотя сама
    формула правильная. Форма формулы проверяется тем же _check_expr_shape,
    что и перед eval, — правила у них не могут разойтись.
    """
    _check_expr_shape(expr)
    used, unknown = _known_names(expr, {re.sub(r"\W", "_", c) for c in column_names})
    if unknown:
        raise DataError(f"В формуле нет таких колонок: {', '.join(unknown)}")
    return sorted(used)


def eval_formula(expr: str, row: dict):
    """Считает формулу вида `price / total_area` по значениям строки.

    Разрешены только имена колонок, числа и арифметика: никаких вызовов
    функций, импортов и доступа к атрибутам. Проверка обязательна здесь,
    а не только в validate_formula: массовые правки из web звали eval
    напрямую, минуя валидацию, и charset-регекс пропускал «().__class__».
    """
    _check_expr_shape(expr)
    try:
        scope = {}
        for key, value in row.items():
            name = re.sub(r"\W", "_", key)
            try:
                scope[name] = float(str(value).replace("\xa0", "").replace(" ", "")
                                    .replace(",", ".")) if value not in (None, "") else None
            except (TypeError, ValueError):
                scope[name] = None
        safe = re.sub(r"[^\w\s.+\-*/()%<>=!]", "", expr)
        safe = re.sub(r"\b([A-Za-z_]\w*)\.(\w+)", r"\1_\2", safe)
        # Белый список имён: в eval не должно попасть ничего, кроме колонок
        # строки (например, «().__class__» или «open» — сюда не доходят:
        # скобки и dunder отсекает _check_expr_shape, а неизвестное имя — здесь).
        used, unknown = _known_names(safe, set(scope))
        if unknown:
            raise DataError("В формуле нет таких колонок: "
                            f"{', '.join(unknown)}")
        return eval(safe, {"__builtins__": {}}, scope)  # noqa: S307 — выражение отфильтровано выше
    except DataError:
        raise
    except ZeroDivisionError:
        return None
    except (NameError, TypeError, SyntaxError) as e:
        raise DataError(f"Формула не посчиталась: {e}") from e
    except Exception as e:  # noqa: BLE001
        # Всё остальное (AttributeError у None из пустой ячейки, ValueError,
        # OverflowError, исключение из самого значения строки) раньше уходило
        # наружу: web-маршрут превращает в понятный ответ только DataError, а
        # сырое исключение становилось HTTP 500 с трейсбеком на экране.
        # Текст исходной ошибки сохраняем — пользователю надо понять, что
        # именно не посчиталось, а не получить «что-то пошло не так».
        raise DataError(f"Формула не посчиталась ({type(e).__name__}): {e}") from e
