"""web_mail_task_rules — применяет правила к письмам.

Логика: письма окна группируются в переписки (нормализованная тема +
окно 14 дней). Если в переписке уже есть задача — новые письма
дописываются комментариями. Если задачи нет, правило создаёт одну
задачу по самому раннему подходящему письму; все последующие письма
становятся комментариями.

Матч по подстроке в from/subject. Body в правилах не проверяем —
тела писем не собираются на этапе сбора (только заголовки).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from redcat.web.web_mail_task_keys import clean_subject
from redcat.web.web_mail_task_threads import (
    cluster_messages, find_task_for_cluster, load_messages,
    sync_task_comments,
)


def _first_match(messages, rule: dict) -> dict | None:
    """Самое раннее письмо переписки, подходящее правилу."""
    mf = (rule.get("match_from") or "").lower()
    ms = (rule.get("match_subject") or "").lower()
    if not mf and not ms:
        return None
    for msg in messages:  # messages отсортированы старые → новые
        from_addr = (msg.get("from_addr") or "").lower()
        subject = (msg.get("subject") or "").lower()
        if mf and mf not in from_addr:
            continue
        if ms and ms not in subject:
            continue
        return msg
    return None


def apply_rules(days: int = 30, limit: int = 500) -> dict:
    """Применяет правила и синхронизирует комментарии переписок.

    Возвращает {created, commented, scanned, threads, rules, per_rule}.
    Идемпотентно: задача на переписку создаётся один раз, комментарии
    дедуплицируются по message_id. Даже если включённых правил нет,
    ответы в уже существующих задачах дописываются комментариями.
    """
    from redcat.web.web_mail_tasks import (
        create_task, get_task, list_all_tasks, list_rules,
    )

    rules = [r for r in list_rules() if r.get("enabled")]
    messages = load_messages(days=days, limit=limit)
    clusters = cluster_messages(messages)

    all_tasks = list_all_tasks()
    tasks_by_msg = {t["message_id"]: t for t in all_tasks
                    if t.get("message_id")}

    created_total = 0
    comments_total = 0
    per_rule: dict = {}

    for cluster in clusters:
        task = find_task_for_cluster(cluster, tasks_by_msg)

        if task is None and rules:
            for rule in rules:
                src = _first_match(cluster["messages"], rule)
                if not src:
                    continue
                due = ""
                dd = rule.get("due_days")
                if dd:
                    try:
                        due = (datetime.now() + timedelta(days=int(dd))
                               ).date().isoformat()
                    except (TypeError, ValueError):
                        due = ""
                res = create_task(
                    message_id=src.get("message_id") or "",
                    subject=src.get("subject") or "",
                    from_addr=src.get("from_addr") or "",
                    title=clean_subject(src.get("subject")) or "(без темы)",
                    priority=rule.get("priority") or "normal",
                    due_date=due,
                    assignee=rule.get("assignee") or "",
                    note=("авто-задача по правилу "
                          f"«{rule.get('name') or rule['id']}»"),
                    thread_key=cluster["key"],
                    thread_date=src.get("date") or "",
                    to_addr=src.get("to") or "",
                )
                if res.get("ok"):
                    task_id = res.get("id")
                    if not res.get("existing"):
                        created_total += 1
                        per_rule[rule["id"]] = (
                            per_rule.get(rule["id"], 0) + 1)
                    if task_id:
                        task = get_task(task_id)
                        if task:
                            tasks_by_msg[src.get("message_id")] = task
                # Одно правило на переписку: дальше не перебираем.
                break

        if task:
            sync = sync_task_comments(task, cluster["messages"])
            comments_total += sync.get("added") or 0

    return {
        "created": created_total,
        "commented": comments_total,
        "scanned": len(messages),
        "threads": len(clusters),
        "rules": len(rules),
        "per_rule": per_rule,
    }
