"""do_sql — безопасное выполнение SELECT-запросов пользователя."""
from __future__ import annotations

import re
import sqlite3
from redcat.data.do_core import DataError, SQL_ROW_LIMIT, connect_ro


# ──────────────────────────────────────────────────────────────
#  SQL-КОНСОЛЬ (строго SELECT)
# ──────────────────────────────────────────────────────────────
# Изменяющие / служебные команды. Раньше они искались только в начале
# утверждения (после ; или (), из-за чего «WITH x AS (SELECT 1) DELETE
# FROM t» проходило: главному запросу предшествовало CTE. Теперь каждое
# слово проверяется КАК ТОКЕН в любом месте запроса — вне строковых
# литералов и кавычек идентификаторов (их вырезает _mask_literals).
# Слова ищутся по границам: sales_delete или create_date не задевает.
_FORBIDDEN_WORDS = frozenset({
    "insert", "update", "delete", "drop", "alter", "create",
    "attach", "detach", "vacuum", "reindex", "pragma",
    "begin", "commit", "rollback", "savepoint", "release",
    "grant", "revoke", "replace", "truncate",
})

# Глагол, которым обязан заканчиваться CTE-префикс главного запроса.
_STATEMENT_VERBS = ("select", "insert", "update", "delete")

# Токены для однопроходного сканера: идентификаторные слова и скобки.
_TOKEN_RE = re.compile(r"[()]|[A-Za-z_][A-Za-z_0-9]*")

# Комментарии отсекаются первыми: SQLite их не исполняет, поэтому слово
# внутри комментария — не нарушение (семантика зафиксирована тестами).
# Незакрытый /* ... */ трактуется как комментарий до конца текста.
_COMMENT_RE = re.compile(r"/\*.*?(?:\*/|\Z)|--[^\n]*", re.S)


def _strip_comments(text: str) -> str:
    """Убирает /* ... */ и -- ... до конца строки (заменяя пробелами)."""
    return _COMMENT_RE.sub(" ", text or "")


def _mask_literals(text: str) -> str:
    """Вырезает содержимое 'строковых литералов', \"кавычек\", [идентификаторов]
    и `идентификаторов`, заменяя весь кусок одним пробелом.

    Двойная кавычка внутри ('it''s') считается эскейпом, а не концом
    литерала. Незакрытый литерал маскируется до конца строки — консервативно.
    """
    out = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            j = i + 1
            closed = False
            while j < n:
                if text[j] == ch:
                    if j + 1 < n and text[j + 1] == ch:
                        j += 2  # удвоенная кавычка — внутри литерала
                        continue
                    closed = True
                    j += 1
                    break
                j += 1
            if not closed:
                j = n
            out.append(" ")
            i = j
        elif ch == "[":
            j = text.find("]", i)
            i = n if j == -1 else j + 1
            out.append(" ")
        elif ch == "`":
            j = text.find("`", i + 1)
            i = n if j == -1 else j + 1
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _top_level_verb(masked: str):
    """Глагол главного утверждения — первое глагольное слово на глубине 0.

    Для «WITH x AS (SELECT 1) DELETE FROM t» это delete (CTE-тельца в
    скобках — на глубине 1 и не учитывается). None, если глагола нет.
    """
    depth = 0
    for m in _TOKEN_RE.finditer(masked):
        tok = m.group(0)
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and tok.lower() in _STATEMENT_VERBS:
            return tok.lower()
    return None


def _is_safe_sql(text: str) -> bool:
    """True — запрос безопасен (чтение). False — есть запрещённое.

    Три проверки по замаскированному тексту:
      1. ни одного DML/DDL-слова как токена (в любом месте, на любой глубине);
      2. главный глагол на верхнем уровне — только SELECT;
      3. запрос обязан начинаться с SELECT (WITH допускается только как
         CTE-префикс перед главным SELECT — он проверяется в п.2).

    `REPLACE` запрещён и как функция: тест test_sql_guard.py фиксирует это
    сознательным усложнением — слово одновременно является и DML-ключевым
    (INSERT OR REPLACE), и именем строковой функции; различать их по следующему
    символу значит оставить в правилах дыру, которую легко сформулировать иначе.
    """
    masked = _mask_literals(_strip_comments(text))
    words = [m.group(0).lower() for m in re.finditer(r"[A-Za-z_][A-Za-z_0-9]*", masked)]
    if any(w in _FORBIDDEN_WORDS for w in words):
        return False
    if _top_level_verb(masked) != "select":
        return False
    # первое слово запроса — SELECT или WITH (CTE), другого тут быть не может
    return bool(words) and words[0] in ("select", "with")


def sql_reject_reason(sql: str) -> str | None:
    """Почему запрос нельзя выполнить (None — можно).

    Это тот же guard, что внутри `run_sql`, вынесенный отдельно: сохранение
    запроса должно отклонять то же, что отклоняет выполнение. Иначе список
    сохранённых начал бы врать — «сохранено 5, а выполнить можно 3».
    """
    text = (sql or "").strip().rstrip(";").strip()
    if not text:
        return "Пустой запрос."
    if ";" in text:
        return ("Можно выполнить только один запрос за раз "
                "(точка с запятой внутри не допускается).")
    if not re.match(r"^(select|with)\b", text, re.IGNORECASE):
        return ("Разрешены только запросы SELECT / WITH — "
                "приложение не изменяет собранные данные.")
    if not _is_safe_sql(text):
        return ("В запросе есть изменяющая команда. "
                "Доступно только чтение.")
    return None


def run_sql(db_path, sql, limit=SQL_ROW_LIMIT) -> dict:
    """Выполняет пользовательский SELECT. Всё остальное отклоняется.

    Защит три, и они независимы: соединение открыто только на чтение,
    разрешено единственное выражение, и оно обязано начинаться с SELECT
    или WITH. Даже при обходе одной проверки остальные держат.
    """
    limit = max(1, int(limit or SQL_ROW_LIMIT))
    reason = sql_reject_reason(sql)
    if reason:
        raise DataError(reason)
    text = (sql or "").strip().rstrip(";").strip()

    with connect_ro(db_path) as conn:
        try:
            cur = conn.execute(text)
            # читаем на одну строку больше: «обрезано» должно означать, что
            # в базе остались строки, а не то что выборка совпала с лимитом
            fetched = cur.fetchmany(limit + 1)
            rows = fetched[:limit]
            truncated = len(fetched) > limit
            cols = [d[0] for d in cur.description] if cur.description else []
        except sqlite3.Error as e:
            raise DataError(f"SQLite: {e}") from e
    return {"columns": cols, "rows": [dict(r) for r in rows],
            "truncated": truncated, "limit": limit}
