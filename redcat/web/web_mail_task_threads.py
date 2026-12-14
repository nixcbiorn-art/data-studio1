"""web_mail_task_threads — переписка письма ↔ задача.

Задача создаётся по исходному письму, а все последующие письма той же
переписки (Re:/Fwd: снимаются, окно 14 дней) становятся комментариями
mail_task_comments. Новая задача по ответу не создаётся.

В mail_inbox нет References/In-Reply-To, поэтому ключ — нормализованная
тема + окно; для писем без темы — отправитель и получатели.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from redcat.web import web_mail_tasks as tasks
from redcat.web.web_data import db_for_table, load_specs
from redcat.web.web_mail_task_keys import (
    WINDOW_DAYS, clean_subject, parse_dt, thread_key_for,
)

MAIL_TABLE_DEFAULT = "mail_inbox"


def _mail_table() -> str:
    keys = [k for k in load_specs() if k.startswith("mail_")]
    if MAIL_TABLE_DEFAULT in keys:
        return MAIL_TABLE_DEFAULT
    return keys[0] if keys else MAIL_TABLE_DEFAULT


def _open_read():
    table = _mail_table()
    db = db_for_table(table)
    from redcat.web.web_mail_open import open_mail_ro
    conn, _reason, _kind = open_mail_ro(db, table)
    return conn, table


def load_messages(days: int = 90, limit: int = 2000) -> list:
    """Письма окна, старые → новые (для кластеризации по тредам)."""
    since = (datetime.now() - timedelta(days=days)).isoformat()
    conn, table = _open_read()
    if conn is None:
        return []
    try:
        conn.row_factory = sqlite3.Row
        # Лимит отсекает САМЫЕ СТАРЫЕ письма, а не новые: при переполненном
        # ящике ответы последних дней должны попасть в выборку обязательно.
        rows = conn.execute(
            f'SELECT message_id, date, from_addr, from_name, "to", subject '
            f'FROM (SELECT message_id, date, from_addr, from_name, "to", '
            f'             subject FROM "{table}" WHERE date >= ? '
            f'      ORDER BY date DESC, message_id DESC LIMIT ?) '
            f'ORDER BY date ASC, message_id ASC',
            (since, limit)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def message_meta(message_id: str) -> dict | None:
    """Метаданные одного письма (без тела)."""
    if not message_id:
        return None
    conn, table = _open_read()
    if conn is None:
        return None
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            f'SELECT * FROM "{table}" WHERE message_id = ? LIMIT 1',
            (message_id,)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def cluster_messages(messages, window_days: int = WINDOW_DAYS) -> list:
    """Группирует письма в треды: ключ темы + разрыв не больше окна."""
    groups: dict = {}
    for msg in sorted(messages,
                      key=lambda m: (m.get("date") or "",
                                     m.get("message_id") or "")):
        key = thread_key_for(msg.get("subject"), msg.get("from_addr"),
                             msg.get("to"))
        groups.setdefault(key, []).append(msg)

    clusters = []
    for key, msgs in groups.items():
        current = []
        prev_dt = None
        for msg in msgs:
            dt = parse_dt(msg.get("date"))
            if current and prev_dt is not None and dt is not None:
                if (dt - prev_dt).total_seconds() > window_days * 86400:
                    clusters.append({"key": key, "messages": current})
                    current = []
            current.append(msg)
            if dt is not None:
                prev_dt = dt
        if current:
            clusters.append({"key": key, "messages": current})

    clusters.sort(key=lambda c: (c["messages"][0].get("date") or "",
                                 c["key"]))
    return clusters


def load_thread_cluster(thread_key: str, around_date: str = "",
                        window_days: int = WINDOW_DAYS,
                        message_id: str = "") -> dict | None:
    """Возвращает кластер переписки вокруг даты/письма.

    Диапазон ±window_days от around_date, затем точная проверка ключа.
    Если письмо с message_id найдено в одном из кластеров — он и
    возвращается (это важно для ответа, у которого дата чуть в стороне).
    """
    if not thread_key:
        return None
    dt = parse_dt(around_date) or datetime.now()
    # Берём с запасом в сутки: даты в выгрузке бывают с точностью до минут.
    start = (dt - timedelta(days=window_days + 1)).date().isoformat()
    end = ((dt + timedelta(days=window_days + 1)).date().isoformat()
           + "T23:59:59")
    conn, table = _open_read()
    if conn is None:
        return None
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            f'SELECT message_id, date, from_addr, from_name, "to", subject '
            f'FROM (SELECT message_id, date, from_addr, from_name, "to", '
            f'             subject FROM "{table}" '
            f'      WHERE date >= ? AND date <= ? '
            f'      ORDER BY date DESC, message_id DESC LIMIT 2000) '
            f'ORDER BY date ASC, message_id ASC',
            (start, end)).fetchall()
    finally:
        conn.close()

    msgs = [dict(r) for r in rows]
    msgs = [m for m in msgs
            if thread_key_for(m.get("subject"), m.get("from_addr"),
                              m.get("to")) == thread_key]
    clusters = cluster_messages(msgs, window_days)
    if not clusters:
        return None
    if message_id:
        for cluster in clusters:
            if any(m.get("message_id") == message_id
                   for m in cluster["messages"]):
                return cluster

    # Ближайший кластер по первой дате.
    def _distance(cluster):
        first = parse_dt(cluster["messages"][0].get("date"))
        return abs((first - dt).total_seconds()) if first else 0.0

    return min(clusters, key=_distance)


def _ensure_thread_fields(task: dict, key: str, source: dict | None) -> None:
    if not task:
        return
    tdate = (task.get("thread_date")
             or (source or {}).get("date") or "")
    key = key or task.get("thread_key") or ""
    if not key:
        return
    if not task.get("thread_key") or not task.get("thread_date"):
        tasks.update_task_thread(task["id"], key, tdate)
        task["thread_key"] = task.get("thread_key") or key
        task["thread_date"] = task.get("thread_date") or tdate


def find_task_for_cluster(cluster: dict,
                          tasks_by_msg: dict | None = None) -> dict | None:
    """Ищет задачу переписки: сначала по message_id писем, потом по ключу."""
    if not cluster:
        return None
    msgs = cluster.get("messages") or []
    for msg in msgs:
        mid = msg.get("message_id")
        task = (tasks_by_msg or {}).get(mid)
        if task and task.get("status") != "cancelled":
            _ensure_thread_fields(task, cluster.get("key") or "", msg)
            return task

    if not msgs:
        return None
    task = tasks.find_task_for_thread(cluster.get("key") or "",
                                      msgs[0].get("date") or "")
    if task:
        source = None
        for msg in msgs:
            if msg.get("message_id") == task.get("message_id"):
                source = msg
                break
        _ensure_thread_fields(task, cluster.get("key") or "",
                              source or msgs[0])
    return task


def sync_task_comments(task: dict, messages) -> dict:
    """Дописывает письма после исходного как комментарии задачи."""
    if not task or not task.get("id") or not messages:
        return {"added": 0, "task_id": (task or {}).get("id")}

    source_mid = task.get("message_id") or ""
    source_idx = None
    if source_mid:
        for idx, msg in enumerate(messages):
            if msg.get("message_id") == source_mid:
                source_idx = idx
                break

    if source_idx is not None:
        replies = list(messages[source_idx + 1:])
    else:
        # Исходное письмо вне окна: сравниваем по дате. Письма без даты
        # не трогаем — нельзя доказать, что они позже исходного.
        source_dt = parse_dt(task.get("thread_date"))
        replies = []
        if source_dt is not None:
            for msg in messages:
                dt = parse_dt(msg.get("date"))
                if dt is not None and dt > source_dt:
                    replies.append(msg)

    added = 0
    for msg in replies:
        mid = msg.get("message_id")
        if not mid or mid == source_mid:
            continue
        res = tasks.add_task_comment(
            task_id=task["id"],
            message_id=mid,
            msg_date=msg.get("date") or "",
            from_addr=msg.get("from_addr") or "",
            from_name=msg.get("from_name") or "",
            subject=msg.get("subject") or "",
            thread_key=task.get("thread_key") or "",
        )
        if res.get("inserted"):
            added += 1
    return {"added": added, "task_id": task["id"]}


def find_task_for_in_reply(message_id: str) -> dict | None:
    """Задача для письма, на которое ответили (в т.ч. ответ на ответ)."""
    meta = message_meta(message_id)
    if not meta:
        return None
    key = thread_key_for(meta.get("subject"), meta.get("from_addr"),
                         meta.get("to"))
    return tasks.find_task_for_thread(key, meta.get("date") or "")


def create_task_from_message(message_id: str = "", subject: str = "",
                             from_addr: str = "", title: str = "",
                             priority: str = "normal", due_date: str = "",
                             assignee: str = "", note: str = "",
                             prefer_original: bool = False,
                             title_prefix: str = "") -> dict:
    """Создаёт задачу из письма или дописывает письмо комментарием.

    prefer_original=True (метки): задача создаётся по самому раннему
    письму переписки, а помеченное письмо становится комментарием.
    prefer_original=False (ручное «В задачи»): задача создаётся по
    выбранному письму, но если задача переписки уже есть — письмо
    дописывается в неё комментарием.
    """
    meta = message_meta(message_id) if message_id else None
    if meta:
        subject = subject or meta.get("subject") or ""
        from_addr = from_addr or meta.get("from_addr") or ""
        msg_date = meta.get("date") or ""
        to_addr = meta.get("to") or ""
    else:
        msg_date = ""
        to_addr = ""

    key = thread_key_for(subject, from_addr, to_addr)

    # Ручная задача без письма: переписки нет, обычное создание.
    if not message_id:
        return tasks.create_task(
            message_id="", subject=subject, from_addr=from_addr,
            title=title, priority=priority, due_date=due_date,
            assignee=assignee, note=note, thread_key=key,
            to_addr=to_addr,
        )

    existing = tasks.find_task_for_thread(key, msg_date)
    if existing:
        cluster = load_thread_cluster(key, msg_date, message_id=message_id)
        comments_added = 0
        if cluster:
            _ensure_thread_fields(existing, key, cluster["messages"][0])
            sync = sync_task_comments(existing, cluster["messages"])
            comments_added = sync.get("added") or 0
        elif existing.get("message_id") != message_id:
            res = tasks.add_task_comment(
                existing["id"], message_id, msg_date=msg_date,
                from_addr=from_addr,
                from_name=(meta or {}).get("from_name") or "",
                subject=subject, thread_key=key)
            comments_added = 1 if res.get("inserted") else 0
        return {
            "ok": True, "id": existing["id"], "existing": True,
            "comment_added": comments_added > 0,
            "comments_added": comments_added, "thread_key": key,
        }

    cluster = load_thread_cluster(key, msg_date, message_id=message_id)
    source = None
    if prefer_original and cluster and cluster.get("messages"):
        source = cluster["messages"][0]
    if source is None:
        source = {
            "message_id": message_id,
            "subject": subject,
            "from_addr": from_addr,
            "to": to_addr,
            "date": msg_date,
            "from_name": (meta or {}).get("from_name") or "",
        }

    src_subject = source.get("subject") or subject or "(без темы)"
    src_from = source.get("from_addr") or from_addr
    src_mid = source.get("message_id") or message_id
    src_date = source.get("date") or msg_date
    src_to = source.get("to") or to_addr

    if not title:
        title = clean_subject(src_subject) or "(без темы)"
        if title_prefix:
            title = f"{title_prefix} {title}".strip()

    res = tasks.create_task(
        message_id=src_mid, subject=src_subject, from_addr=src_from,
        title=title, priority=priority, due_date=due_date,
        assignee=assignee, note=note, thread_key=key,
        thread_date=src_date, to_addr=src_to,
    )
    task_id = res.get("id")
    comments_added = 0
    if task_id:
        task = tasks.get_task(task_id)
        if task and cluster and cluster.get("messages"):
            sync = sync_task_comments(task, cluster["messages"])
            comments_added = sync.get("added") or 0

    return {
        "ok": bool(res.get("ok")), "id": task_id,
        "existing": bool(res.get("existing")),
        "comment_added": comments_added > 0,
        "comments_added": comments_added,
        "thread_key": key, "source_message_id": src_mid,
    }
