# -*- coding: utf-8 -*-
"""web_mail_open — открыть почтовую базу так, чтобы «писем нет» не было поломкой.

Домашнее правило студии (см. web_data: «Честная пустота»): пустой ответ без
причины означает «данных ещё нет», сбой обязан быть назван. Почтовые маршруты
это правило проходили мимо голым `sqlite3.connect().execute()`, из-за чего на
чистой установке `/api/mail_overview` и сосед давали HTTP 500 с
`no such table: mail_inbox` — то есть кричали «сломано» там, где ничего не
успели собрать. Обратная ошибка не лучше: прятать настоящий сбой под
«письма ещё не были». Поэтому различие возвращает helper, а не догадка
интерфейса.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

# Подпись честной пустоты: её видит человек, у которого почтовый сбор ещё не
# запускался. Формулировка обязана говорить, что делать дальше, а не только
# констатировать ноль.
EMPTY_NOTE = ("писем в базе ещё нет — сбор почты (кнопка «Собрать письма» или "
              "run_mail_collect) ещё не запускался; это не сбой чтения")

MISSING_FILE_NOTE = ("файла базы почты ещё нет — сбор писем не запускался; "
                     "это не сбой чтения")


def open_mail_ro(db_path, table: str):
    """Только-для-чтения соединение с почтовой таблицей.

    Возвращает `(conn, reason, kind)`:
      • `(conn, None, None)` — таблица на месте, можно читать;
      • `(None, причина, "empty")` — читать нечего: файла базы нет или в живой
        базе нет таблицы (первый сбор её создаст);
      • `(None, причина, "broken")` — файл есть, но не читается: это не база,
        залочена, диск пропал. Такую беду прятать под «пусто» нельзя.

    Вызывающая сторона обязана закрыть conn, когда получила его.
    """
    path = Path(str(db_path))
    if not path.exists():
        return None, MISSING_FILE_NOTE, "empty"
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1')
    except sqlite3.Error as e:
        if conn is not None:
            conn.close()
        if "no such table" in str(e).lower():
            return None, EMPTY_NOTE, "empty"
        return None, (f"базу почты не прочитать: "
                      f"{type(e).__name__}: {e} ({db_path})"), "broken"
    return conn, None, None


def empty_payload(base: dict, reason: str | None, kind: str | None) -> dict:
    """Доклеивает подписанную пустоту к обычному пустому ответу маршрута."""
    out = dict(base)
    if reason:
        out["reason"] = reason
        out["reason_kind"] = kind or "empty"
    return out
