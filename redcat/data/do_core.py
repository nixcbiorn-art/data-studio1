"""do_core — константы, DataError, подключение только для чтения, схема таблиц и безопасные идентификаторы."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path


# Операторы фильтра: код → (шаблон SQL, сколько значений нужно)
OPERATORS = {
    "eq":         ("{col} = ?", 1),
    "ne":         ("{col} <> ?", 1),
    "gt":         ("{num} > ?", 1),
    "gte":        ("{num} >= ?", 1),
    "lt":         ("{num} < ?", 1),
    "lte":        ("{num} <= ?", 1),
    "between":    ("{num} BETWEEN ? AND ?", 2),
    "contains":   ("{col} LIKE '%' || ? || '%'", 1),
    "notcontains": ("({col} IS NULL OR {col} NOT LIKE '%' || ? || '%')", 1),
    "starts":     ("{col} LIKE ? || '%'", 1),
    "ends":       ("{col} LIKE '%' || ?", 1),
    "empty":      ("({col} IS NULL OR TRIM(CAST({col} AS TEXT)) = '')", 0),
    "notempty":   ("({col} IS NOT NULL AND TRIM(CAST({col} AS TEXT)) <> '')", 0),
    "in":         ("{col} IN ({marks})", -1),
    "notin":      ("{col} NOT IN ({marks})", -1),
    "regex":      ("{col} REGEXP ?", 1),
}


OPERATOR_LABELS = {
    "eq": "равно", "ne": "не равно", "gt": "больше", "gte": "больше или равно",
    "lt": "меньше", "lte": "меньше или равно", "between": "в диапазоне",
    "contains": "содержит", "notcontains": "не содержит", "starts": "начинается с",
    "ends": "заканчивается на", "empty": "пусто", "notempty": "не пусто",
    "in": "один из", "notin": "ни один из", "regex": "рег. выражение",
}


AGGREGATIONS = {
    "count": "COUNT({col})", "count_distinct": "COUNT(DISTINCT {col})",
    "sum": "SUM({num})", "avg": "AVG({num})", "min": "MIN({num})",
    "max": "MAX({num})", "median": "MEDIAN({num})",
    "p25": "PCT25({num})", "p75": "PCT75({num})",
}


AGGREGATION_LABELS = {
    "count": "количество", "count_distinct": "уникальных", "sum": "сумма",
    "avg": "среднее", "min": "минимум", "max": "максимум",
    "median": "медиана", "p25": "25-й перцентиль", "p75": "75-й перцентиль",
}


MAX_PAGE_SIZE = 500


SQL_ROW_LIMIT = 5000


# Таблицы, которые созданы сборщиком для себя, а не для просмотра
INTERNAL_TABLES = {"sqlite_sequence"}


class DataError(Exception):
    """Понятная пользователю ошибка запроса."""


# ──────────────────────────────────────────────────────────────
#  ПОДКЛЮЧЕНИЕ
# ──────────────────────────────────────────────────────────────
class _Percentile:
    """Агрегат-перцентиль: SQLite его не умеет, добавляем сами."""
    q = 0.5

    def __init__(self):
        self.values = []

    def step(self, value):
        if value is None:
            return
        try:
            self.values.append(float(value))
        except (TypeError, ValueError):
            pass

    def finalize(self):
        if not self.values:
            return None
        self.values.sort()
        k = (len(self.values) - 1) * self.q
        lo, hi = int(k), min(int(k) + 1, len(self.values) - 1)
        return self.values[lo] + (self.values[hi] - self.values[lo]) * (k - lo)


class _Median(_Percentile):
    q = 0.5


class _P25(_Percentile):
    q = 0.25


class _P75(_Percentile):
    q = 0.75


def _regexp(pattern, value):
    if value is None:
        return False
    try:
        return re.search(pattern, str(value), re.IGNORECASE) is not None
    except re.error:
        return False


def _is_placeholder(value) -> int:
    """1 — в ячейке текстовая заглушка («По запросу», «Н/Д», «-», пусто).

    Реализована на Python, а не в SQL, потому что LOWER() в SQLite знает только
    латиницу: «По Запросу» никогда не совпало бы со списком, а регистр в реальных
    выгрузках гуляет. Пробелы и NBSP тоже не важны.

    Числа и NULL возвращают 0: NULL и так остаётся NULL, а настоящий 0 — это
    настоящая цена (её выбрасывать нельзя), и только слово «бесплатно» —
    заглушка.
    """
    if value is None or isinstance(value, (bool, int, float)):
        return 0
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    text = re.sub(r"\s+", "", str(value).strip().lower().replace("\xa0", " "))
    return 1 if text in _placeholders() else 0


# Дата «ГГГГ-ММ-ДД» (ISO, иногда с временем в хвосте) и «ДД.ММ.ГГГГ» — два
# формата, которые реально приходят из выгрузок. Терминатор после дня нужен,
# чтобы «2026-01-021» не считалось датой.
_DATE_ISO_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
_DATE_DMY_RE = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})(?!\d)")


def _date_key(value):
    """Каноническая дата «ГГГГ-ММ-ДД» из того, что принёс источник, или None.

    Источники отдают одну и ту же дату по-разному: «2026-01-02», «2026-01-02T
    14:03», «02.01.2026», «3.1.2026». Голый substr по такой колонке режет
    период на куски: один день попадает в два разных бакета, и динамика
    становится выдумкой. День и месяц здесь всегда ДЕНЬ-ПЕРВЫМ (русская
    выгрузка): «01.02» — это 1 февраля, а не 2 января.

    None возвращается и для текста, и для невозможной даты (13.13.2026):
    ряд остаётся видимым в бакете «не дата», вместо того чтобы молча
    исчезнуть из ряда или встать в чужой период.
    """
    if value is None or isinstance(value, (bool, int, float)):
        # числа сюда не относим: 20260102 и unix-timestamp — разные договорённости
        return None
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    text = str(value).strip().replace("\xa0", " ")
    m = _DATE_ISO_RE.match(text)
    if m:
        year, month, day = m.group(1), m.group(2), m.group(3)
    else:
        m = _DATE_DMY_RE.match(text)
        if not m:
            return None
        day, month, year = m.group(1), m.group(2), m.group(3)
    try:
        y, mo, d = int(year), int(month), int(day)
    except (TypeError, ValueError):
        return None
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


class _ClosingConnection(sqlite3.Connection):
    """`with conn:` как обычно фиксирует транзакцию и ЗАКРЫВАЕТ соединение.

    обычный контекст sqlite3.Connection только коммитит/откатывает — сам
    дескриптор остаётся открытым, и каждый вызов оставлял течь (а тесты
    шумели ResourceWarning). Вызов connect_ro без `with` при этом продолжает
    работать: на выходе тот же самый объект соединения.
    """

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def connect_ro(db_path) -> sqlite3.Connection:
    """Соединение ТОЛЬКО ДЛЯ ЧТЕНИЯ. Запись отвергает сам SQLite."""
    path = Path(db_path)
    if not path.exists():
        raise DataError(
            f"База данных не найдена: {path.name}. Сначала соберите данные "
            f"(вкладка «Сбор» → «Запустить сбор») или запустите "
            f"`python -m redcat.tools.demo_data`, чтобы посмотреть интерфейс на примере.")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15,
                           factory=_ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.create_function("REGEXP", 2, _regexp)
    # детерминированная: SQLite может вызывать её один раз на значение, а не
    # на каждую фазу сортировки/агрегации
    conn.create_function("IS_PLACEHOLDER", 1, _is_placeholder, deterministic=True)
    # нормализация даты тоже на Python: в SQL «ГГГГ-ММ-ДД» и «ДД.ММ.ГГГГ»
    # расходятся разделителями и шириной дня/месяца, а strftime их не понимает
    conn.create_function("DATEKEY", 1, _date_key, deterministic=True)
    register_percentiles(conn)
    return conn


def register_percentiles(conn) -> None:
    """Медиана и квартили на конкретном соединении.

    SQLite их не умеет, а пользуются ими не только читаемые базы аналитики:
    правило оповещения тоже хочет следить за медианой. Вынесено из
    `connect_ro`, чтобы второе место подключения не повторяло список функций.
    """
    conn.create_aggregate("MEDIAN", 1, _Median)
    conn.create_aggregate("PCT25", 1, _P25)
    conn.create_aggregate("PCT75", 1, _P75)


# ──────────────────────────────────────────────────────────────
#  СХЕМА
# ──────────────────────────────────────────────────────────────
def list_tables(db_path) -> list:
    with connect_ro(db_path) as conn:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            if r[0] not in INTERNAL_TABLES and not r[0].startswith("sqlite_")]
        out = []
        for name in names:
            try:
                count = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            except sqlite3.Error:
                count = 0
            out.append({"name": name, "rows": count,
                        "columns": len(_columns(conn, name))})
        return out


def _columns(conn, table) -> list:
    rows = conn.execute(f'PRAGMA table_info("{_safe_ident(table)}")').fetchall()
    if not rows:
        raise DataError(f"Таблицы «{table}» нет в базе.")
    return [{"name": r["name"], "type": (r["type"] or "").upper()} for r in rows]


def columns(db_path, table) -> list:
    with connect_ro(db_path) as conn:
        return _columns(conn, table)


def _safe_ident(name) -> str:
    """Пропускает только настоящие идентификаторы. Кавычки внутри запрещены."""
    if not isinstance(name, str) or not name or '"' in name or "\x00" in name:
        raise DataError(f"Недопустимое имя: {name!r}")
    return name


def _check_columns(conn, table, names) -> None:
    known = {c["name"] for c in _columns(conn, table)}
    for n in names:
        if n not in known:
            raise DataError(
                f"В таблице «{table}» нет колонки «{n}». "
                f"Возможно, структура данных изменилась после пересбора.")


def _is_numeric(conn, table, column) -> bool:
    for c in _columns(conn, table):
        if c["name"] == column:
            return any(t in c["type"] for t in ("INT", "REAL", "NUM", "FLOA", "DOUB"))
    return False


def _col_sql(conn, table, column) -> tuple:
    """Возвращает (обычное_выражение, числовое_выражение) для колонки.

    Числовой вариант нужен потому, что API часто отдаёт числа строками
    («12 500 000»): без приведения сравнение «больше» работало бы
    лексикографически и врало.

    Нечисловым это выражение отдаёт NULL, а не 0.0, в двух случаях:
      • текст вообще не похож на число («договорная», «По запросу», «12 м²»);
      • текстовая заглушка, которая по форме ещё проходит как число, но значит
        «данных нет» («-», пустая строка). Список заглушек держит
        quality.completeness — иначе один и тот же текст считался бы пустым в
        заполненности и полным в статистике.
    CAST('По запросу' AS REAL) — это 0.0, поэтому раньше несколько таких строк
    в колонке цены давали min = 0, стянутую медиану и фальшивый ноль-бин в
    гистограмме. То же выражение использует ORDER BY (см. _order_sql), чтобы
    фильтр и сортировка не расходились.

    Всё выражение — чистый SQL, без наших SQL-функций: `_col_sql` вызывают и
    соединения, созданные мимо connect_ro. Проверка формы («в значении есть
    буква») заодно решает вопрос с регистром: LOWER() в SQLite знает только
    латиницу, и «По Запросу» не совпало бы со списком заглушек, а с формой
    регистр не важен.
    """
    ident = f'"{_safe_ident(column)}"'
    if _is_numeric(conn, table, column):
        return ident, ident
    clean = _numeric_text(ident)
    # дополнение класса в SQLite пишется «[^…]»: форма «[!…]» ищет символ «!»,
    # и при ней любая цифра считалась бы не-числом
    return ident, (
        f"CASE WHEN TRIM({clean}) = '' OR {clean} IN ({_marker_literals()}) "
        f"OR {clean} GLOB '*[^0-9.+-]*' THEN NULL "
        f"ELSE CAST({clean} AS REAL) END")


# ──────────────────────────────────────────────────────────────
#  ТЕКСТОВЫЕ ЗАГЛУШКИ КАК ПРОПУСК
# ──────────────────────────────────────────────────────────────
# Дополнение к _EMPTY_MARKERS: в ценах и площадях эти формулировки встречаются
# чаще всего и значат «данных нет», но в списке заполненности их нет.
_EXTRA_PLACEHOLDERS = frozenset({
    "н/д", "нд", "нет цены", "нет стоимости", "нет данных",
    "бесплатно", "по договоренности", "по договорённости",
})

_PLACEHOLDERS = None

# «по форме число»: после чистки в значении только цифры, точка/запятая и знак.
# Нужна, чтобы из всего списка заглушек в SQL-литералы попали только те, которые
# проверка формы сама не отсекает («-»), а не весь список разом.
_NUM_SHAPE_RE = re.compile(r"^[0-9.,+-]+$")


def _placeholders() -> frozenset:
    """Заглушки без пробелов и в нижнем регистре — так же, как значение."""
    global _PLACEHOLDERS
    if _PLACEHOLDERS is None:
        # лениво: quality.completeness сам зовёт dataops, прямой импорт в шапке
        # дал бы цикл; без него статистика не обязана падать
        try:
            from redcat.quality.completeness import _EMPTY_MARKERS
            base = set(_EMPTY_MARKERS)
        except Exception:  # noqa: BLE001
            base = set()
        _PLACEHOLDERS = frozenset(re.sub(r"\s+", "", str(m).strip().lower())
                                  for m in (base | _EXTRA_PLACEHOLDERS))
    return _PLACEHOLDERS


def _numeric_text(ident: str) -> str:
    """Текст значения, приведённый к числу: без пробелов и NBSP, запятая → точка."""
    return (f"REPLACE(REPLACE(REPLACE(CAST({ident} AS TEXT),"
            f" char(160), ''), ' ', ''), ',', '.')")


def _marker_literals() -> str:
    """SQL-список заглушек, которые по форме ещё выглядят числами («-», «»).

    Всё остальное («по запросу», «н/д», «бесплатно») отсекает проверка формы в
    `_col_sql`, поэтому список короткий и не зависит от регистра.
    """
    marks = sorted(m for m in _placeholders() if _NUM_SHAPE_RE.search(m))
    return ",".join("'" + m.replace("'", "''") + "'" for m in marks)


def _missing_sql(conn, table, column):
    """Условие «в ячейке именно заглушка» (None для объявленной числовой колонки).

    Нужен статистике, чтобы сказать, сколько значений пришлось выбросить.
    Здесь без SQL-функции не обойтись: сравнение с русскими заглушками должно
    быть независимым от регистра, а LOWER() в SQLite знает только латиницу.
    Поэтому условие работает только на соединениях из connect_ro — их и
    использует do_stats.
    """
    if _is_numeric(conn, table, column):
        return None
    return f'IS_PLACEHOLDER("{_safe_ident(column)}") = 1'


def _order_sql(conn, table, column, desc=False) -> str:
    """Выражение для ORDER BY — ТО ЖЕ числовое, что и у фильтров gt/lt.

    раньше сортировка смотрела на объявленный тип колонки и для TEXT ordering
    вела себя лексикографически: «9 000 000» оказывалось выше «10 000 000»,
    хотя фильтр «больше» по этой же колонке уже считал числами. Пользователь
    видел это как «отфильтровал дорогое — получил дешёвое сверху», а экспорт
    (iter_all) наследовал тот же неверный порядок.

    Пропуски и заглушки уходят в конец при обоих направлениях: иначе строка
    «По запросу» вставала бы между настоящими ценами, и её позиция зависела
    бы от знака сортировки. Внутри хвоста порядок — по исходному тексту, так
    выдача детерминирована и не меняется от перезапуска.
    """
    col, num = _col_sql(conn, table, column)
    direction = "DESC" if desc else "ASC"
    if _is_numeric(conn, table, column):
        # объявленное число ведётся как раньше: порядок задаёт сам SQLite
        return f"{col} {direction}"
    return (f"CASE WHEN {num} IS NULL THEN 1 ELSE 0 END ASC, "
            f"{num} {direction}, {col} {direction}")


def _flat(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return v


def _chunks(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]
