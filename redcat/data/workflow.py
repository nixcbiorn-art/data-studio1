"""
ОБРАБОТКА ЗАПИСЕЙ (статус, ответственный, срок)
================================================
Теги, заметки и звезда отвечают на «что это такое», но не на «кто и когда
это доделывает». В почте такой контур уже есть (mail_tasks), а по данным
— нет: сотрудник, который разбирает 300 ЖК с нулевой ценой, не может
показать ни себе, ни руководителю, на какой он стадии.

Здесь появляется рабочий процесс поверх любой таблицы: статус из набора
(можно свой), ответственный, срок и примечание. Никаких правок в
собранные данные — это слой пользователя в studio.db, как и правки ячеек.

Одно правило честности
----------------------
«Просрочено» считается по дате, а не по настроению: срок в формате
ГГГГ-ММ-ДД и статус не «готова». Пустой срок — не просрочка, а отсутствие
договорённости, и в доске он попадает в отдельную графу «без срока».
"""

from __future__ import annotations

import re
from datetime import date, datetime

from redcat.data import studio_store as store

DEFAULT_STATUSES = ("новая", "в работе", "на проверке", "готова", "отложена")
DONE_STATUS = "готова"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def normalize_due(value):
    """Дата срока или None. Пустое значение — «срока нет», а не ошибка.

    Принимает и ISO-дату, и дату с временем (снимает время), и «-» /
    «None» из таблицы. Всё остальное — ValueError: молча сохранить
    «завтра» означало бы потерять срок.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text or text in ("-", "None"):
        return None
    head = text[:10]
    if not _DATE_RE.match(head):
        raise ValueError(
            f"Срок должен быть датой в формате ГГГГ-ММ-ДД, получено «{text}»")
    try:
        datetime.strptime(head, "%Y-%m-%d")
    except ValueError as e:
        raise ValueError(
            f"Срок должен быть датой в формате ГГГГ-ММ-ДД, получено «{text}»") from e
    return head


def set_state(db_path, source, record_id, status=None, assignee=None,
              due=None, note=None) -> dict:
    """Частичное обновление карточки обработки.

    None = не менять поле, пустая строка = очистить. Без этого правила
    любая правка одного поля стирала бы ответственного.
    """
    rid = str(record_id)
    new_due = normalize_due(due) if due is not None else None
    with store.connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, assignee, due, note FROM record_workflow"
            " WHERE source = ? AND record_id = ?", (source, rid)).fetchone()
        cur_state = dict(row) if row else {"status": None, "assignee": None,
                                           "due": None, "note": None}
        merged = {
            "status": (status if status is not None else cur_state["status"]),
            "assignee": (assignee.strip() if isinstance(assignee, str)
                         else (assignee if assignee is not None
                               else cur_state["assignee"])),
            "due": new_due if due is not None else cur_state["due"],
            "note": (note if note is not None else cur_state["note"]),
        }
        if merged["status"] is None:
            merged["status"] = DEFAULT_STATUSES[0]
        conn.execute(
            "INSERT INTO record_workflow (source, record_id, status,"
            " assignee, due, note, ts) VALUES (?,?,?,?,?,?,?)"
            " ON CONFLICT(source, record_id) DO UPDATE SET"
            " status = excluded.status, assignee = excluded.assignee,"
            " due = excluded.due, note = excluded.note, ts = excluded.ts",
            (source, rid, merged["status"], merged["assignee"],
             merged["due"], merged["note"], _now()))
        conn.commit()
    merged["source"] = source
    merged["record_id"] = rid
    return merged


def get_state(db_path, source, record_id) -> dict | None:
    with store.connect(db_path) as conn:
        row = conn.execute(
            "SELECT status, assignee, due, note, ts FROM record_workflow"
            " WHERE source = ? AND record_id = ?",
            (source, str(record_id))).fetchone()
        return dict(row) if row else None


def states_for(db_path, source, record_ids) -> dict:
    """{record_id: {status, assignee, due, note}} — для сетки данных."""
    ids = [str(r) for r in record_ids if r is not None]
    if not ids:
        return {}
    out: dict = {}
    with store.connect(db_path) as conn:
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            marks = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"SELECT record_id, status, assignee, due, note"
                f" FROM record_workflow WHERE source = ?"
                f" AND record_id IN ({marks})", [source] + chunk):
                out[r["record_id"]] = {k: r[k] for k in
                                       ("status", "assignee", "due", "note")}
    return out


def forget(db_path, source, record_id) -> int:
    with store.connect(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM record_workflow WHERE source = ? AND record_id = ?",
            (source, str(record_id)))
        conn.commit()
        return cur.rowcount


def list_states(db_path, source=None, status=None, assignee=None,
                limit=1000) -> list:
    sql = ("SELECT source, record_id, status, assignee, due, note, ts"
           " FROM record_workflow WHERE 1=1")
    args: list = []
    if source:
        sql += " AND source = ?"
        args.append(source)
    if status:
        sql += " AND status = ?"
        args.append(status)
    if assignee:
        sql += " AND assignee = ?"
        args.append(assignee)
    sql += " ORDER BY due IS NULL, due, ts DESC LIMIT ?"
    args.append(max(1, min(int(limit or 1000), 5000)))
    with store.connect(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def board(db_path, source=None, today=None) -> dict:
    """Доска: сколько в каких статусах, кто просрочил, сколько без срока.

    Возвращает и список просроченных — «сколько-то» без перечня бесполезно:
    руководителю нужны конкретные записи.
    """
    day = today or date.today().isoformat()
    base: list = []
    base_args: list = []
    if source:
        base.append("source = ?")
        base_args.append(source)
    where = (" WHERE " + " AND ".join(base)) if base else ""
    overdue_where = where + (" AND " if base else " WHERE ") + (
        "due IS NOT NULL AND due <> '' AND due < ?"
        " AND (status IS NULL OR status <> ?)")
    no_due_where = where + (" AND " if base else " WHERE ") + \
        "(due IS NULL OR due = '')"
    with store.connect(db_path) as conn:
        by_status = {r["status"] or "без статуса": int(r["n"])
                     for r in conn.execute(
                         f"SELECT status, COUNT(*) AS n FROM record_workflow"
                         f"{where} GROUP BY status", base_args)}
        people = {r["assignee"] or "не назначен": int(r["n"])
                  for r in conn.execute(
                      f"SELECT assignee, COUNT(*) AS n FROM record_workflow"
                      f"{where} GROUP BY assignee", base_args)}
        overdue = [dict(r) for r in conn.execute(
            f"SELECT source, record_id, status, assignee, due"
            f" FROM record_workflow{overdue_where}"
            f" ORDER BY due LIMIT 200", base_args + [day, DONE_STATUS])]
        total = int(next(conn.execute(
            f"SELECT COUNT(*) FROM record_workflow{where}",
            base_args))[0] or 0)
        no_due = int(next(conn.execute(
            f"SELECT COUNT(*) FROM record_workflow{no_due_where}",
            base_args))[0] or 0)
    ordered = [{"status": s, "count": by_status.pop(s, 0)}
               for s in DEFAULT_STATUSES]
    ordered += [{"status": k, "count": v} for k, v in sorted(by_status.items())]
    return {"statuses": ordered, "overdue": overdue,
            "overdue_count": len(overdue), "assignees": people,
            "no_due": no_due, "total": total, "today": day}


def statuses_present(db_path) -> list:
    """Статусы, которые реально встречаются (дефолтные + придуманные)."""
    with store.connect(db_path) as conn:
        found = [r["status"] for r in conn.execute(
            "SELECT DISTINCT status FROM record_workflow WHERE status IS NOT NULL")]
    out = list(DEFAULT_STATUSES)
    out += [s for s in sorted(x for x in found if x and x not in out)]
    return out
