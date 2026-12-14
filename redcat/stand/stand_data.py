"""stand_data — доступ стенда к собранным данным. Только чтение.

Почему не переиспользуем слой чтения студии
-------------------------------------------
`redcat.web.web_data` тянет за собой `web_config`: окружение, SSE-воркеров,
планировщик почты и прочее. Стенду нужен ровно один инвариант — «взымать
данные нельзя», — и держать его проще всего отдельно и явно.

Как держится инвариант
----------------------
Базы открываются строкой вида `file:///…/redcat_data.db?mode=ro`. В режиме
read-only SQLite не выполнит ни INSERT, ни UPDATE, ни PRAGMA write — какой бы
баг в нашем коде ни случился, файл сборки останется нетронутым. Отдельный
тест проверяет, что байт в этих базах стенд не меняет.

Слой правок студии при этом читается и накладывается: стенд показывает те же
значения, что пользователь видит в студии, — включая правки, сделанные там.
"""
from __future__ import annotations

import contextlib
import logging
import sqlite3

from redcat.core import paths

DATA_DB = paths.REPORTS_DIR / "redcat_data.db"
EXTERNAL_DB = paths.REPORTS_DIR / "external_data.db"

# Ключ базы → (путь, заголовок для интерфейса).
DATABASES = {
    "redcat": (DATA_DB, "Собранные данные RedCat"),
    "external": (EXTERNAL_DB, "Партнёрские фиды"),
}

# Больше страницы не отдаём никогда: 255 797 квартир одним запросом — это
# зависший браузер, а не полезный ответ.
MAX_PAGE = 500
DEFAULT_PAGE = 100

# Поля, которые стоит показать первыми в карточке, если они есть.
PREFERRED_ID_FIELDS = ("id", "estate_id", "external_id", "uid")
PREFERRED_NAME_FIELDS = ("name", "title", "complex_name", "developer")

# Дочерние таблицы для карточки: от родителя по этому полю идут дети.
CHILD_RELATIONS = {
    "housing_complexes": (
        ("apartments_estates", "housing_complex_id", "Корпуса"),
        ("housing_complex_object_types", "housing_complex_id", "Типы объектов"),
        ("apartments", "housing_complex_id", "Лоты"),
    ),
}
# И обратная связь: у детей спрашиваем родителя.
PARENT_RELATIONS = {
    "apartments_estates": ("housing_complexes", "housing_complex_id"),
    "housing_complex_object_types": ("housing_complexes", "housing_complex_id"),
    "apartments": ("housing_complexes", "housing_complex_id"),
}
# Как называть родителя на экране: «ЖК», а не «housing_complexes».
PARENT_TITLES = {"housing_complexes": "ЖК"}


class UnknownTable(Exception):
    """Такой таблицы в этой базе нет (клиент не должен диктовать SQL)."""


def db_path(db: str):
    try:
        return DATABASES[db][0]
    except KeyError:
        raise UnknownTable(f"неизвестная база «{db}»") from None


def ro_conn(db: str) -> sqlite3.Connection:
    """Соединение только на чтение. Писать в него невозможно средствами SQLite.

    Рядом регистрируется `ci_contains` — поиск без учёта регистра для любых
    письменностей. LIKE в SQLite игнорирует регистр только у ASCII, поэтому
    «некрасова» в выдаче с «Некрасовой» ничего не находит, а для контент-
    менеджера это выглядит как «в базе нет такого ЖК». Функция нужна только
    для редкого второго захода (см. `fetch`), поэтому на скорости обычного
    поиска она не сказывается.
    """
    path = db_path(db)
    if not path.exists():
        raise FileNotFoundError(f"нет файла данных: {path}")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.create_function("ci_contains", 2, _ci_contains)
    return conn


def _ci_contains(value, term) -> int:
    """Регистронезависимое «содержит» для любых букв (включая кириллицу)."""
    if value is None or term is None:
        return 0
    return 1 if str(term).casefold() in str(value).casefold() else 0


@contextlib.contextmanager
def opened(db: str):
    conn = ro_conn(db)
    try:
        yield conn
    finally:
        conn.close()


def quote(ident: str) -> str:
    """Идентификатор в кавычках. Имя колонки приходит из нашей же схемы, но
    среди них есть `class.name` и `image.links.large` — без экранирования
    такие имена ломают SQL."""
    return '"' + str(ident).replace('"', '""') + '"'


def table_names(db: str) -> list:
    with opened(db) as conn:
        return [r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def columns(db: str, table: str) -> list:
    """Колонки таблицы: [{name, type}]. Таблица обязана существовать."""
    check_table(db, table)
    with opened(db) as conn:
        return [{"name": r["name"], "type": r["type"] or ""}
                for r in conn.execute(f"PRAGMA table_info({quote(table)})")]


def check_table(db: str, table: str) -> str:
    names = table_names(db)
    if table not in names:
        raise UnknownTable(f"таблицы «{table}» нет в базе «{db}»")
    return table


def id_field(cols: list) -> str:
    """По-настоящему уникальный столбец строки — по нему ключуются правки."""
    names = [c["name"] for c in cols]
    for cand in PREFERRED_ID_FIELDS:
        if cand in names:
            return cand
    for n in names:
        if n.endswith("_id"):
            return n
    return names[0] if names else "rowid"


def name_field(cols: list, id_field_value: str = "") -> str:
    names = [c["name"] for c in cols]
    for cand in PREFERRED_NAME_FIELDS:
        if cand in names:
            return cand
    for n in names:
        low = n.lower()
        if "name" in low or "title" in low or "назв" in low:
            return n
    return id_field_value or (names[0] if names else "rowid")


def row_count(db: str, table: str) -> int:
    with opened(db) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {quote(table)}").fetchone()[0]


def overview() -> list:
    """Всё, что стенд умеет показывать: таблицы обеих баз со счётчиками."""
    out = []
    for db, (_, title) in DATABASES.items():
        if not db_path(db).exists():
            continue
        for t in table_names(db):
            try:
                cols = columns(db, t)
                out.append({
                    "db": db, "db_title": title, "table": t,
                    "rows": row_count(db, t),
                    "id_field": id_field(cols),
                    "name_field": name_field(cols, id_field(cols)),
                    "cols": cols,
                })
            except sqlite3.Error as e:      # кривая таблица не роняет список
                logging.warning("stand: таблица %s.%s пропущена: %s", db, t, e)
    return out


# ──────────────────────────────────────────────────────────────
#  ВЫБОРКА
# ──────────────────────────────────────────────────────────────
OPS = {"eq", "ne", "contains", "starts", "empty", "not_empty", "gt", "lt"}

# Операторы, где значение — подстрока: именно они чувствительны к регистру.
_SUBSTRING_OPS = {"contains", "starts"}


def _escape_like(term) -> str:
    """% и _ в LIKE — шаблоны, а человек вводит их как текст (например,
    «площадь 54_2»). Как и в `find_everywhere`, обратный слэш назначаем
    символом выхода и экранируем джокеры."""
    return (str(term).replace("\\", "\\\\").replace("%", "\\%")
            .replace("_", "\\_"))


def _needs_casefold(q, filters) -> bool:
    """Есть ли в запросе буква не из ASCII: только тогда второй заход имеет
    смысл. Для чисто латиницы поиска LIKE уже регистронезависимый."""
    terms = [q] + [f.get("value") for f in (filters or ())
                   if f.get("op") in _SUBSTRING_OPS]
    return any(ch.isalpha() and ord(ch) > 127
               for term in terms if term for ch in str(term))


def _where(cols: list, q: str = None, filters=(), ids=None, ci: bool = False):
    """Собирает WHERE из белых списков: имена колонок — только из схемы,
    значения — только параметрами. Отсюда не проходит ни один SQL-хвост.

    `ci=True` меняет «содержит» с LIKE на `ci_contains` — этот вариант
    `fetch` использует вторым заходом, когда обычный поиск ничего не дал.
    """
    known = {c["name"] for c in cols}
    parts, params = [], []
    like = " ESCAPE '\\'"
    if q:
        # Ищем по текстовому представлению первых колонок: CAST нужен, чтобы
        # LIKE не падал на числах и датах.
        text_cols = cols[:15]
        if ci:
            ors = " OR ".join(f"ci_contains(CAST({quote(c['name'])} AS TEXT), ?)"
                              for c in text_cols)
        else:
            ors = " OR ".join(f"CAST({quote(c['name'])} AS TEXT) LIKE ?{like}"
                              for c in text_cols)
        parts.append(f"({ors})")
        params += [str(q)] * len(text_cols) if ci else \
                  [f"%{_escape_like(q)}%"] * len(text_cols)
    for f in filters or ():
        field, op = f.get("field"), f.get("op")
        if field not in known or op not in OPS:
            raise UnknownTable(f"непонятный фильтр {field!r}/{op!r}")
        value = f.get("value")
        col = quote(field)
        if op == "eq":
            parts.append(f"{col} = ?"); params.append(value)
        elif op == "ne":
            parts.append(f"{col} <> ?"); params.append(value)
        elif op == "contains":
            if ci:
                parts.append(f"ci_contains(CAST({col} AS TEXT), ?)"); params.append(value)
            else:
                parts.append(f"CAST({col} AS TEXT) LIKE ?{like}")
                params.append(f"%{_escape_like(value)}%")
        elif op == "starts":
            if ci:
                # Во втором заходе «начинается с» превращается в «содержит»:
                # лишняя UDF ради префикса не окупается, а промах по-прежнему
                # лучше, чем пустой экран.
                parts.append(f"ci_contains(CAST({col} AS TEXT), ?)")
                params.append(value)
            else:
                parts.append(f"CAST({col} AS TEXT) LIKE ?{like}")
                params.append(f"{_escape_like(value)}%")
        elif op == "empty":
            parts.append(f"({col} IS NULL OR CAST({col} AS TEXT) = '')")
        elif op == "not_empty":
            parts.append(f"({col} IS NOT NULL AND CAST({col} AS TEXT) <> '')")
        elif op == "gt":
            parts.append(f"CAST({col} AS REAL) > ?"); params.append(float(value or 0))
        elif op == "lt":
            parts.append(f"CAST({col} AS REAL) < ?"); params.append(float(value or 0))
    if ids is not None:
        ids = [str(i) for i in ids]
        if not ids:
            parts.append("0 = 1")           # пустое выделение — пустой ответ
        else:
            key = id_field(cols)
            marks = ",".join("?" * len(ids))
            parts.append(f"CAST({quote(key)} AS TEXT) IN ({marks})")
            params += ids
    sql = (" WHERE " + " AND ".join(parts)) if parts else ""
    return sql, params


def fetch(db: str, table: str, q: str = None, filters=(), ids=None,
          sort: str = None, order: str = "asc", offset: int = 0,
          limit: int = DEFAULT_PAGE) -> dict:
    """Страница строк + общее число подходящих. Правки накладывают вызывающий код."""
    cols = columns(db, check_table(db, table))
    where, params = _where(cols, q=q, filters=filters, ids=ids)
    order_sql = ""
    if sort and sort in {c["name"] for c in cols}:
        order_sql = f" ORDER BY {quote(sort)} {'DESC' if str(order).lower() == 'desc' else 'ASC'}"
    limit = max(1, min(int(limit or DEFAULT_PAGE), MAX_PAGE))
    offset = max(0, int(offset or 0))
    with opened(db) as conn:
        total, rows = _page(conn, table, cols, where, params, order_sql,
                            limit, offset)
        if total == 0 and _needs_casefold(q, filters):
            # Обычный LIKE не нашёл, а в запросе кириллица: вероятно, человек
            # набрал название не в том регистре. Перезапрос с ci_contains —
            # он медленнее (Python на каждую строку), поэтому только как
            # второй заход, когда иначе было бы пусто.
            where, params = _where(cols, q=q, filters=filters, ids=ids, ci=True)
            total, rows = _page(conn, table, cols, where, params, order_sql,
                                limit, offset)
    key = id_field(cols)
    return {"table": table, "db": db, "cols": cols, "id_field": key,
            "name_field": name_field(cols, key), "rows": rows, "total": total,
            "offset": offset, "limit": limit}


def _page(conn, table, cols, where, params, order_sql, limit, offset):
    total = conn.execute(
        f"SELECT COUNT(*) FROM {quote(table)}{where}", params).fetchone()[0]
    rows = [dict(r) for r in conn.execute(
        f"SELECT * FROM {quote(table)}{where}{order_sql} LIMIT ? OFFSET ?",
        params + [limit, offset])]
    return total, rows


def find_one(db: str, table: str, record_id) -> dict | None:
    cols = columns(db, check_table(db, table))
    key = id_field(cols)
    with opened(db) as conn:
        row = conn.execute(
            f"SELECT * FROM {quote(table)} WHERE CAST({quote(key)} AS TEXT) = ? LIMIT 1",
            (str(record_id),)).fetchone()
    return dict(row) if row else None


def children(db: str, table: str, record_id, limit: int = 50) -> list:
    """Дочерние таблицы для карточки: корпуса, типы объектов, лоты."""
    out = []
    for child_table, child_field, title in CHILD_RELATIONS.get(table, ()):
        try:
            child_db = child_table_db(child_table)
            cols = columns(child_db, child_table)
        except (UnknownTable, FileNotFoundError):
            continue
        if child_field not in {c["name"] for c in cols}:
            continue
        with opened(child_db) as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM {quote(child_table)} "
                f"WHERE CAST({quote(child_field)} AS TEXT) = ?",
                (str(record_id),)).fetchone()[0]
            rows = [dict(r) for r in conn.execute(
                f"SELECT * FROM {quote(child_table)} "
                f"WHERE CAST({quote(child_field)} AS TEXT) = ? LIMIT ?",
                (str(record_id), max(1, min(limit, MAX_PAGE))))]
        out.append({"table": child_table, "db": child_db, "title": title,
                    "field": child_field, "total": total,
                    "id_field": id_field(cols), "cols": cols, "rows": rows})
    return out


def parent(db: str, table: str, row: dict) -> dict | None:
    """Родительский ЖК для строки ребёнка (чтобы из лота попасть в карточку).

    Возвращает `{db, table, title, id_field, name_field, row}` — саму строку
    мало чем открыть, экрану нужны имя таблицы и поля, чтобы сделать ссылку
    на карточку родителя.
    """
    rel = PARENT_RELATIONS.get(table)
    if not rel or not row:
        return None
    parent_table, field = rel
    value = row.get(field)
    if value in (None, ""):
        return None
    try:
        parent_db = child_table_db(parent_table)
        found = find_one(parent_db, parent_table, value)
        cols = columns(parent_db, parent_table)
    except (UnknownTable, FileNotFoundError):
        return None
    if not found:
        return None
    key = id_field(cols)
    return {"db": parent_db, "table": parent_table,
            "title": PARENT_TITLES.get(parent_table, parent_table),
            "id_field": key, "name_field": name_field(cols, key), "row": found}


def child_table_db(table: str) -> str:
    """В какой из двух баз лежит таблица."""
    for db in DATABASES:
        try:
            if table in table_names(db):
                return db
        except FileNotFoundError:
            continue
    raise UnknownTable(f"таблицы «{table}» нет ни в одной базе")
