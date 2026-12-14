"""
Быстрый запуск SQL-запросов из командной строки.
================================================
Читает базу только на чтение (mode=ro), так что данные изменить нельзя.

Использование:
    python -m redcat.tools.sql "SELECT COUNT(*) FROM apartments"
    python -m redcat.tools.sql "SELECT crmObjectType, COUNT(*) FROM apartments GROUP BY 1"
    python -m redcat.tools.sql                                  — интерактивный режим
    python -m redcat.tools.sql --db reports/external_data.db "SELECT ..."
    python -m redcat.tools.sql --max-rows 1000 "SELECT * FROM developers"

В интерактивном режиме:
    • введите запрос и нажмите Enter
    • Ctrl+C или пустая строка — выход
"""

from __future__ import annotations

from redcat.core import paths
import argparse
import re
import sqlite3
import sys
from pathlib import Path

BASE_DIR = paths.ROOT
DEFAULT_DB = BASE_DIR / "reports" / "redcat_data.db"
# Сколько строк показывать по умолчанию. Раньше это число было зашито в
# параметр функции и из командной строки не поднималось: «покажи всех
# подрядчиков» молча давало 200 строк, подписанных как весь ответ.
DEFAULT_MAX_ROWS = 200


def open_ro(path: Path) -> sqlite3.Connection:
    if not path.exists():
        print(f"❌ База не найдена: {path}")
        sys.exit(1)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def print_rows(rows, max_cols=20, max_width=40):
    """Печатает результат в виде таблицы. Обрезает широкие ячейки."""
    if not rows:
        print("(пусто)")
        return
    cols = list(rows[0].keys())

    # Считаем ширины колонок
    widths = []
    for c in cols:
        w = len(str(c))
        for r in rows:
            v = r[c]
            if v is None:
                v = "—"
            else:
                v = str(v)
                if len(v) > max_width:
                    v = v[:max_width - 1] + "…"
            w = max(w, len(v))
        widths.append(min(w, max_width))

    # Заголовок
    header = "  ".join(f"{c:<{widths[i]}}" for i, c in enumerate(cols))
    print(header)
    print("-" * len(header))

    # Данные
    for r in rows:
        parts = []
        for i, c in enumerate(cols):
            v = r[c]
            if v is None:
                v = "—"
            else:
                v = str(v)
                if len(v) > widths[i]:
                    v = v[:widths[i] - 1] + "…"
            parts.append(f"{v:<{widths[i]}}")
        print("  ".join(parts))
    print(f"\n({len(rows)} строк)")


def run_one(conn, sql: str, max_rows=DEFAULT_MAX_ROWS):
    sql = sql.strip().rstrip(";")
    if not sql:
        return
    # Защита: только SELECT / WITH. PRAGMA здесь раньше был разрешён «для
    # convenience», хотя web-консоль (data/do_sql.py) считает его запрещённым
    # словом: один инвариант «только чтение» не должен описываться двумя
    # способами. mode=ro всё равно не дал бы ничего изменить, но «наполовину
    # разрешённое» слово — это ловушка: PRAGMA user_version = 7, journal_mode,
    # foreign_keys на соединении, открытом не в ro, пишут по месту.
    # Префикс проверяется по СЛОВУ: «selection …» — не SELECT, и раньше он
    # проходил в execute и возвращал сырую ошибку SQLite вместо понятного
    # отказа.
    low = sql.lstrip().lower()
    if not re.match(r"^(select|with)\b", low):
        print("❌ Разрешены только SELECT / WITH")
        return
    try:
        cur = conn.execute(sql)
        # +1 строка — единственный способ узнать, что результата больше, чем
        # показываем. Без неё «(200 строк)» читалось как размер ответа, и
        # выборка из 200 строк выглядела всей таблицей.
        fetched = cur.fetchmany(max_rows + 1)
    except sqlite3.Error as e:
        print(f"❌ SQLite: {e}")
        return
    truncated = len(fetched) > max_rows
    rows = fetched[:max_rows]
    print_rows(rows)
    if truncated:
        print(f"⚠️ Результат ОБРЕЗАН: показаны первые {max_rows} строк, "
              f"в ответе их больше. Число строк этим запросом не получить — "
              f"используйте COUNT(*)/агрегат, поднимите лимит "
              f"(--max-rows N) либо добавьте LIMIT/OFFSET.")


def main(argv=None):
    ap = argparse.ArgumentParser(description="SQL-консоль для RedCat")
    ap.add_argument("query", nargs="*", help="SQL-запрос (если пусто — интерактивно)")
    ap.add_argument("--db", default=str(DEFAULT_DB), help="путь к базе")
    ap.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS,
                    help=f"сколько строк показать (по умолчанию {DEFAULT_MAX_ROWS})")
    args = ap.parse_args(argv)
    max_rows = max(1, args.max_rows)

    conn = open_ro(Path(args.db))
    print(f"📁 {args.db}  (read-only)")

    if args.query:
        run_one(conn, " ".join(args.query), max_rows=max_rows)
        return 0

    print(f"Введите SQL-запрос. Пустая строка — выход. Показ не более "
          f"{max_rows} строк.\n")
    try:
        while True:
            sql = input("sql> ").strip()
            if not sql:
                break
            run_one(conn, sql, max_rows=max_rows)
            print()
    except (KeyboardInterrupt, EOFError):
        print()
    return 0


if __name__ == "__main__":
    from redcat.core import safe_stdout
    safe_stdout.enable()
    sys.exit(main())