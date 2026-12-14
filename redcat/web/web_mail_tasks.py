"""web_mail_tasks — задачи из писем.

Таблицы в studio.db:
  mail_tasks       — задачи (id, message_id, thread_key, thread_date,
                     title, status, priority, due_date, assignee, note,
                     created_at, updated_at)
  mail_task_comments — ответы в переписке (task_id, message_id, msg_date,
                     from_addr, from_name, subject, created_at)
  mail_task_rules  — правила (id, name, match_from, match_subject,
                     match_body, priority, due_days, enabled, created_at)

Задача привязана к исходному письму, а thread_key/thread_date позволяют
найти её для ответов в той же переписке. Ответы не создают новую задачу,
а дописываются в mail_task_comments. Тела писем в комментарии не
копируются — только метаданные и ссылка на письмо.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

from redcat.data.do_core import _ClosingConnection
from redcat.web.web_config import STUDIO_DB
from redcat.web.web_http_util import clamp_limit
from redcat.web.web_mail_task_keys import (
    WINDOW_DAYS, parse_dt, thread_key_for,
)

STATUSES = ("open", "in_progress", "done", "cancelled")
PRIORITIES = ("low", "normal", "high", "urgent")


def _conn() -> sqlite3.Connection:
    """Соединение со студийной базой для записи.

    `with` по такому соединению не только фиксирует транзакцию, но и
    ЗАКРЫВАЕТ его (фабрика из do_core): обычный контекст sqlite3.Connection
    только коммитит/откатывает, а дескриптор оставался открытым на каждый
    запрос списка задач.
    """
    return sqlite3.connect(str(STUDIO_DB), timeout=10,
                           factory=_ClosingConnection)


def _ro_conn() -> sqlite3.Connection:
    """То же, но только для чтения: SQLite сам отвергнет любую запись."""
    return sqlite3.connect(f"file:{STUDIO_DB}?mode=ro", uri=True,
                           timeout=10, factory=_ClosingConnection)


def _ensure_schema() -> None:
    with _conn() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS mail_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id TEXT,
            subject TEXT,
            from_addr TEXT,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            priority TEXT NOT NULL DEFAULT 'normal',
            due_date TEXT,
            assignee TEXT,
            note TEXT,
            thread_key TEXT,
            thread_date TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(message_id))""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_tasks_status
            ON mail_tasks(status)""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_tasks_due
            ON mail_tasks(due_date)""")
        # Миграция уже существующей таблицы: колонок thread_* раньше не было.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(mail_tasks)")}
        if "thread_key" not in cols:
            conn.execute("ALTER TABLE mail_tasks ADD COLUMN thread_key TEXT")
        if "thread_date" not in cols:
            conn.execute("ALTER TABLE mail_tasks ADD COLUMN thread_date TEXT")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_tasks_thread
            ON mail_tasks(thread_key)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS mail_task_comments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            message_id TEXT NOT NULL,
            thread_key TEXT,
            msg_date TEXT,
            from_addr TEXT,
            from_name TEXT,
            subject TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(message_id))""")
        conn.execute("""CREATE INDEX IF NOT EXISTS idx_task_comments_task
            ON mail_task_comments(task_id)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS mail_task_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            match_from TEXT,
            match_subject TEXT,
            match_body TEXT,
            priority TEXT NOT NULL DEFAULT 'normal',
            due_days INTEGER,
            assignee TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL)""")
        conn.commit()


# ──────────────────────────────────────────────────────────────
#  Задачи
# ──────────────────────────────────────────────────────────────
def create_task(message_id: str, subject: str, from_addr: str,
                title: str = "", priority: str = "normal",
                due_date: str = "", assignee: str = "",
                note: str = "", thread_key: str = "",
                thread_date: str = "", to_addr: str = "") -> dict:
    _ensure_schema()
    if not title:
        title = subject or "(без темы)"
    if priority not in PRIORITIES:
        priority = "normal"
    if not thread_key:
        thread_key = thread_key_for(subject, from_addr, to_addr)
    now = datetime.now().isoformat(timespec="seconds")

    with _conn() as conn:
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.execute(
                "INSERT INTO mail_tasks "
                "(message_id, subject, from_addr, title, status, priority, "
                " due_date, assignee, note, thread_key, thread_date, "
                " created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (message_id or None, subject, from_addr, title,
                 "open", priority, due_date, assignee, note,
                 thread_key or None, thread_date or None, now, now))
            conn.commit()
            return {"ok": True, "id": cur.lastrowid,
                    "thread_key": thread_key}
        except sqlite3.IntegrityError:
            # Уже есть задача по этому письму. Если у неё пустой
            # thread_key (задача создана до появления переписок) —
            # дозаполняем, чтобы ответы находили её.
            row = conn.execute(
                "SELECT id, thread_key, thread_date FROM mail_tasks "
                "WHERE message_id=?", (message_id,)).fetchone()
            if row and (not row["thread_key"] or not row["thread_date"]):
                conn.execute(
                    "UPDATE mail_tasks SET "
                    "thread_key=CASE WHEN thread_key IS NULL OR thread_key='' "
                    "THEN ? ELSE thread_key END, "
                    "thread_date=CASE WHEN thread_date IS NULL "
                    "OR thread_date='' THEN ? ELSE thread_date END, "
                    "updated_at=? WHERE id=?",
                    (thread_key or None, thread_date or None,
                     now, row["id"]))
                conn.commit()
            return {"ok": True, "id": row["id"] if row else None,
                    "existing": True, "thread_key": thread_key}


def update_task(task_id: int, **fields) -> dict:
    _ensure_schema()
    allowed = {"title", "status", "priority", "due_date",
               "assignee", "note"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return {"ok": False, "error": "нет полей для обновления"}
    if "status" in updates and updates["status"] not in STATUSES:
        return {"ok": False, "error": f"неверный статус: {updates['status']}"}
    if "priority" in updates and updates["priority"] not in PRIORITIES:
        return {"ok": False, "error": f"неверный приоритет: {updates['priority']}"}

    updates["updated_at"] = datetime.now().isoformat(timespec="seconds")
    sets = ", ".join(f"{k}=?" for k in updates)
    vals = list(updates.values()) + [task_id]
    with _conn() as conn:
        conn.execute(f"UPDATE mail_tasks SET {sets} WHERE id=?", vals)
        conn.commit()
    return {"ok": True}


def delete_task(task_id: int) -> dict:
    _ensure_schema()
    with _conn() as conn:
        conn.execute("DELETE FROM mail_task_comments WHERE task_id=?",
                     (task_id,))
        conn.execute("DELETE FROM mail_tasks WHERE id=?", (task_id,))
        conn.commit()
    return {"ok": True}


def get_task(task_id: int) -> dict | None:
    _ensure_schema()
    with _ro_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM mail_tasks WHERE id=?",
                           (task_id,)).fetchone()
    if not row:
        return None
    task = dict(row)
    task["comments"] = list_task_comments(task_id)
    task["comment_count"] = len(task["comments"])
    return task


def list_tasks(status: str = "", assignee: str = "",
               priority: str = "", due_before: str = "",
               query: str = "", limit: int = 500) -> list:
    _ensure_schema()
    # limit приходит из query (?limit=), а LIMIT -1 в SQLite означает «вся
    # таблица» — поэтому границы фиксированы здесь, а не в вызывающем коде.
    limit = clamp_limit(limit)
    where, args = ["1=1"], []
    if status:
        if status == "active":
            where.append("status IN ('open','in_progress')")
        else:
            where.append("status = ?"); args.append(status)
    if assignee:
        where.append("assignee = ?"); args.append(assignee)
    if priority:
        where.append("priority = ?"); args.append(priority)
    if due_before:
        where.append("due_date <= ? AND due_date <> ''")
        args.append(due_before)
    if query:
        where.append("(title LIKE ? OR subject LIKE ? OR from_addr LIKE ? "
                     "OR note LIKE ?)")
        args += [f"%{query}%"] * 4
    sql = (f"SELECT * FROM mail_tasks WHERE {' AND '.join(where)} "
           f"ORDER BY CASE status WHEN 'open' THEN 0 "
           f"WHEN 'in_progress' THEN 1 WHEN 'done' THEN 2 ELSE 3 END, "
           f"CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 "
           f"WHEN 'normal' THEN 2 ELSE 3 END, "
           f"due_date, id DESC LIMIT ?")
    args.append(limit)
    with _ro_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(sql, args).fetchall()
    tasks = [dict(r) for r in rows]
    by_task = comments_for_tasks([t["id"] for t in tasks])
    for t in tasks:
        cs = by_task.get(t["id"], [])
        t["comments"] = cs
        t["comment_count"] = len(cs)
    return tasks


def list_all_tasks(include_cancelled: bool = False) -> list:
    """Все задачи (для движка правил), без пагинации."""
    _ensure_schema()
    sql = "SELECT * FROM mail_tasks"
    if not include_cancelled:
        sql += " WHERE status <> 'cancelled'"
    sql += " ORDER BY id"
    with _ro_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(sql).fetchall()
    return [dict(r) for r in rows]


def find_task_for_message(message_id: str) -> dict | None:
    """Задача, у которой это письмо — исходное."""
    if not message_id:
        return None
    _ensure_schema()
    with _ro_conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM mail_tasks WHERE message_id=? "
            "AND status <> 'cancelled'", (message_id,)).fetchone()
    return dict(row) if row else None


def find_task_for_thread(thread_key: str, msg_date: str = "",
                         window_days: int = WINDOW_DAYS) -> dict | None:
    """Задача той же переписки в окне дат.

    Если задач несколько (наследие старых дублей), берём ближайшую
    по дате исходного письма; при равенстве — самую раннюю по id.
    """
    if not thread_key:
        return None
    _ensure_schema()
    with _ro_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM mail_tasks WHERE thread_key=? "
            "AND status <> 'cancelled' ORDER BY id",
            (thread_key,)).fetchall()
    if not rows:
        return None

    dt_msg = parse_dt(msg_date)
    ranked = []
    for row in rows:
        task = dict(row)
        dt_task = (parse_dt(task.get("thread_date"))
                   or parse_dt(task.get("created_at")))
        if dt_msg is not None and dt_task is not None:
            delta = abs((dt_msg - dt_task).total_seconds())
            if delta > window_days * 86400:
                continue
        else:
            delta = 0.0
        # Исходное письмо не должно быть позже ответа: такая задача
        # могла появиться из более позднего письма той же темы.
        is_later = 0
        if dt_msg is not None and dt_task is not None:
            is_later = 1 if dt_task > dt_msg else 0
        ranked.append((is_later, delta, task["id"], task))
    if not ranked:
        return None
    ranked.sort(key=lambda x: (x[0], x[1], x[2]))
    return ranked[0][3]


def update_task_thread(task_id: int, thread_key: str,
                       thread_date: str = "") -> dict:
    """Дозаполняет thread_* у существующей задачи, не перезаписывая их."""
    if not task_id or not thread_key:
        return {"ok": False, "error": "нет task_id/thread_key"}
    _ensure_schema()
    now = datetime.now().isoformat(timespec="seconds")
    with _conn() as conn:
        conn.execute(
            "UPDATE mail_tasks SET "
            "thread_key=CASE WHEN thread_key IS NULL OR thread_key='' "
            "THEN ? ELSE thread_key END, "
            "thread_date=CASE WHEN thread_date IS NULL OR thread_date='' "
            "THEN ? ELSE thread_date END, "
            "updated_at=? WHERE id=?",
            (thread_key, thread_date or None, now, task_id))
        conn.commit()
    return {"ok": True}


def add_task_comment(task_id: int, message_id: str, msg_date: str = "",
                     from_addr: str = "", from_name: str = "",
                     subject: str = "", thread_key: str = "") -> dict:
    """Добавляет письмо-ответ комментарием к задаче.

    Идемпотентно: UNIQUE(message_id). Тело письма сюда не попадает —
    только метаданные; текст открывается по ссылке/запросу.
    """
    if not task_id or not message_id:
        return {"ok": False, "inserted": False,
                "reason": "нет task_id/message_id"}
    _ensure_schema()
    now = datetime.now().isoformat(timespec="seconds")
    with _conn() as conn:
        task_row = conn.execute(
            "SELECT id FROM mail_tasks WHERE id=?", (task_id,)).fetchone()
        if not task_row:
            return {"ok": False, "inserted": False,
                    "reason": "задача не найдена"}
        cur = conn.execute(
            "INSERT OR IGNORE INTO mail_task_comments "
            "(task_id, message_id, thread_key, msg_date, from_addr, "
            " from_name, subject, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (task_id, message_id, thread_key or None, msg_date or None,
             from_addr or "", from_name or "", subject or "", now))
        inserted = cur.rowcount > 0
        if inserted:
            conn.execute(
                "UPDATE mail_tasks SET updated_at=? WHERE id=?",
                (now, task_id))
        conn.commit()

    if inserted:
        try:
            from redcat.web.web_stream import publish
            publish("task:comment_added", {
                "task_id": task_id,
                "message_id": message_id,
            })
        except Exception:  # noqa: BLE001 — SSE не должен ломать запись
            pass
    return {"ok": True, "inserted": inserted, "task_id": task_id,
            "message_id": message_id}


def list_task_comments(task_id: int) -> list:
    if not task_id:
        return []
    _ensure_schema()
    with _ro_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM mail_task_comments WHERE task_id=? "
            "ORDER BY COALESCE(msg_date,''), id", (task_id,)).fetchall()
    return [dict(r) for r in rows]


def comments_for_tasks(task_ids) -> dict:
    """{task_id: [comments]} одним запросом (без N+1)."""
    ids = []
    for tid in task_ids or []:
        try:
            ids.append(int(tid))
        except (TypeError, ValueError):
            continue
    if not ids:
        return {}
    _ensure_schema()
    out: dict = {}
    # SQLite по умолчанию держит до 999 переменных в запросе.
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        marks = ",".join("?" * len(chunk))
        with _ro_conn() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"SELECT * FROM mail_task_comments WHERE task_id IN ({marks}) "
                f"ORDER BY COALESCE(msg_date,''), id", chunk).fetchall()
        for row in rows:
            item = dict(row)
            out.setdefault(item["task_id"], []).append(item)
    return out


def counts() -> dict:
    _ensure_schema()
    with _ro_conn() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) FROM mail_tasks GROUP BY status"
        ).fetchall()
        overdue = conn.execute(
            "SELECT COUNT(*) FROM mail_tasks "
            "WHERE status IN ('open','in_progress') "
            "AND due_date <> '' AND due_date < ?",
            (datetime.now().date().isoformat(),)).fetchone()[0]
    out = {s: 0 for s in STATUSES}
    for s, n in rows:
        out[s] = n
    out["overdue"] = overdue
    out["total"] = sum(n for _, n in rows)
    return out


# ──────────────────────────────────────────────────────────────
#  Правила
# ──────────────────────────────────────────────────────────────
def create_rule(name: str, match_from: str = "", match_subject: str = "",
                match_body: str = "", priority: str = "normal",
                due_days: int | None = None, assignee: str = "",
                enabled: bool = True) -> dict:
    _ensure_schema()
    if priority not in PRIORITIES:
        priority = "normal"
    now = datetime.now().isoformat(timespec="seconds")
    with _conn() as conn:
        cur = conn.execute(
            "INSERT INTO mail_task_rules "
            "(name, match_from, match_subject, match_body, priority, "
            " due_days, assignee, enabled, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (name or "правило", match_from, match_subject, match_body,
             priority, due_days, assignee, 1 if enabled else 0, now))
        conn.commit()
    return {"ok": True, "id": cur.lastrowid}


def update_rule(rule_id: int, **fields) -> dict:
    _ensure_schema()
    allowed = {"name", "match_from", "match_subject", "match_body",
               "priority", "due_days", "assignee", "enabled"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return {"ok": False, "error": "нет полей"}
    sets = ", ".join(f"{k}=?" for k in updates)
    vals = list(updates.values()) + [rule_id]
    with _conn() as conn:
        conn.execute(f"UPDATE mail_task_rules SET {sets} WHERE id=?", vals)
        conn.commit()
    return {"ok": True}


def delete_rule(rule_id: int) -> dict:
    _ensure_schema()
    with _conn() as conn:
        conn.execute("DELETE FROM mail_task_rules WHERE id=?", (rule_id,))
        conn.commit()
    return {"ok": True}


def list_rules() -> list:
    _ensure_schema()
    with _ro_conn() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM mail_task_rules ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


# ──────────────────────────────────────────────────────────────
#  Триггер: отправлен ответ → задача в работе (patch_reply_triggers_task.py)
# ──────────────────────────────────────────────────────────────
def task_in_progress_from_reply(message_id: str,
                                 to: str = "") -> dict:
    """Переводит задачу по message_id в статус in_progress.

    Вызывается после успешной отправки письма. Возвращает:
      {ok: bool, task_id, prev_status, new_status}
    Если задачи нет — ok=False, reason='no_task'.
    Если уже in_progress / done / cancelled — не трогаем.
    """
    if not message_id:
        return {"ok": False, "reason": "нет message_id"}

    _ensure_schema()
    now = datetime.now().isoformat(timespec="seconds")
    with _conn() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, status, note FROM mail_tasks WHERE message_id = ?",
            (message_id,)).fetchone()
        if not row:
            # Ответили не на исходное письмо, а на один из ответов в
            # переписке — ищем задачу по thread_key.
            try:
                from redcat.web.web_mail_task_threads import (
                    find_task_for_in_reply,
                )
                found = find_task_for_in_reply(message_id)
            except Exception:  # noqa: BLE001 — fallback не обязателен
                found = None
            if found:
                row = {"id": found["id"], "status": found.get("status"),
                       "note": found.get("note") or ""}
        if not row:
            return {"ok": False, "reason": "no_task"}

        prev = row["status"]
        if prev not in ("open",):
            return {"ok": False, "reason": f"already_{prev}",
                    "task_id": row["id"], "prev_status": prev}

        # Обновляем статус и дописываем заметку
        extra = f"\n[{now[:16].replace('T', ' ')}] → в работе: "
        extra += f"отправлен ответ" + (f" на {to}" if to else "")
        new_note = (row["note"] or "") + extra

        conn.execute(
            "UPDATE mail_tasks SET status='in_progress', "
            "note=?, updated_at=? WHERE id=?",
            (new_note, now, row["id"]))
        conn.commit()
        task_id = row["id"]

    # Публикуем в SSE
    try:
        from redcat.web.web_stream import publish
        publish("task:status_changed", {
            "task_id": task_id,
            "message_id": message_id,
            "from": prev, "to": "in_progress",
        })
    except Exception:
        pass

    return {"ok": True, "task_id": task_id,
            "prev_status": prev, "new_status": "in_progress"}

