"""web_hub — единый хаб задач: почта + парсер.

Хранит список задач в hub_schedule.json. Каждая задача — словарь:
    key        — идентификатор
    title      — название для UI
    type       — "scraper" | "internal"
    args       — аргументы scraper'а (только для type="scraper")
    func       — имя функции (только для type="internal")
    enabled    — включена ли
    interval   — период в минутах
    last_run   — ISO когда последний раз запускалась
    last_result— результат последнего запуска
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from redcat.web.web_config import BASE_DIR


HUB_FILE = BASE_DIR / "hub_schedule.json"

# hub_schedule.json — read-modify-write: планировщик пишет last_run после
# каждой задачи, интерфейс — enabled/interval. Без блокировки потоки
# затирали бы записи друг друга (и файл мог остаться наполовину записанным).
# RLock — потому что mark_run/save_job читают расписание, а read_schedule
# сам может его перезаписать (дополнение из DEFAULTS).
_LOCK = threading.RLock()


# Значения по умолчанию. При первом запуске создаём hub_schedule.json
# с этими задачами, подтянув настройки почты из старого mail_scheduler.json.
DEFAULTS = {
    "mail_inbox": {
        "title": "📬 Почта (входящие)",
        "desc": "Собирается автоматически через стриминг-воркер",
        "type": "scraper",
        "args": ["--only", "mail_inbox"],
        "enabled": False,
        "interval": 60,
        "last_run": None,
        "last_result": None,
    },
    "redcat_full": {
        "title": "📊 Данные RedCat",
        "desc": "Полный сбор по всем источникам",
        "type": "scraper",
        "args": [],
        "enabled": False,
        "interval": 720,
        "last_run": None,
        "last_result": None,
    },
    # Проверка, а не сбор: читает все источники и не пишет базы. Время по
    # умолчанию — 08:00 каждый день; выключено, чтобы включение расписания
    # было осознанным действием, а не «оно само пошло в сеть».
    "scan_sources": {
        "title": "🌊 Сканер источников",
        "desc": "Проверка всех источников без записи в базы",
        "type": "scan",
        "enabled": False,
        "interval": 1440,
        "cron": "0 8 * * *",
        "last_run": None,
        "last_result": None,
    },
    "tasks_rules": {
        "title": "📋 Правила задач",
        "desc": "Применение правил авто-задач к новым письмам",
        "type": "internal",
        "func": "tasks_rules",
        "enabled": True,
        "interval": 60,
        "last_run": None,
        "last_result": None,
    },
    "alerts": {
        "title": "🔔 Правила оповещений",
        "desc": "Проверка правил «сообщите, если» из раздела «Оповещения»",
        "type": "internal",
        "func": "alerts",
        "enabled": True,
        "interval": 15,
        "last_run": None,
        "last_result": None,
    },
}


def _migrate_from_mail_scheduler() -> None:
    """Если раньше был mail_scheduler.json — переносим его настройки."""
    old = BASE_DIR / "history" / "mail_scheduler.json"
    if not old.exists():
        return
    try:
        d = json.loads(old.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    ml = DEFAULTS["mail_inbox"]
    if "enabled" in d:
        ml["enabled"] = bool(d["enabled"])
    if "interval_minutes" in d:
        try:
            ml["interval"] = int(d["interval_minutes"])
        except (TypeError, ValueError):
            pass
    if d.get("last_run"):
        ml["last_run"] = d["last_run"]


def read_schedule() -> dict:
    with _LOCK:
        if not HUB_FILE.exists():
            _migrate_from_mail_scheduler()
            write_schedule({k: dict(v) for k, v in DEFAULTS.items()})
            return {k: dict(v) for k, v in DEFAULTS.items()}
        try:
            data = json.loads(HUB_FILE.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, json.JSONDecodeError):
            data = {}
        # Подстраховка: добиваем отсутствующие задачи из DEFAULTS
        changed = False
        for key, default in DEFAULTS.items():
            if key not in data:
                data[key] = dict(default)
                changed = True
        if changed:
            write_schedule(data)
        return data


def write_schedule(data: dict) -> None:
    """Атомарная запись: временный файл в той же папке + os.replace.

    Так читатель никогда не увидит оборванный JSON, даже если запись
    совпала с его чтением (или процесс упал посередине).
    """
    with _LOCK:
        HUB_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = HUB_FILE.with_name(HUB_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, HUB_FILE)


def save_job(job_key: str, fields: dict) -> dict:
    with _LOCK:
        data = read_schedule()
        if job_key not in data:
            return {"ok": False, "error": f"неизвестная задача: {job_key}"}
        allowed = {"enabled", "interval", "title", "desc", "cron"}
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k == "enabled":
                data[job_key]["enabled"] = bool(v)
            elif k == "interval":
                try:
                    data[job_key]["interval"] = max(5, min(1440 * 7, int(v)))
                except (TypeError, ValueError):
                    pass
            elif k == "cron":
                # Расписание проверяем до записи: сохранённая мусор-строка
                # потом молча не запускала бы ничего (см. _due).
                text = " ".join(str(v or "").split())
                if text:
                    from redcat.collection import cron_spec
                    reason = cron_spec.validate(text)
                    if reason:
                        return {"ok": False,
                                "error": f"расписание не принято: {reason}"}
                    data[job_key]["cron"] = text
                else:
                    data[job_key].pop("cron", None)
            else:
                data[job_key][k] = str(v)
        write_schedule(data)
        return {"ok": True, "job": data[job_key]}


def mark_run(job_key: str, result: dict | None) -> None:
    """Отмечает запуск задачи. Только под блокировкой — иначе параллельный
    save_job потерял бы last_run (и наоборот)."""
    with _LOCK:
        data = read_schedule()
        if job_key not in data:
            return
        data[job_key]["last_run"] = datetime.now().isoformat(timespec="seconds")
        data[job_key]["last_result"] = result
        write_schedule(data)


def status(now: datetime | None = None) -> dict:
    """Статус всех задач + состояние каждого runner'а.

    Для задач с cron показываем не «через N минут», а настоящую дату
    ближайшего запуска и расшифровку расписания — «интервал» для них ничего
    не значит, и одно только число вводило бы в заблуждение.
    """
    from redcat.collection import cron_spec
    from redcat.web.web_hub_scheduler import get_all_runners_status
    data = read_schedule()
    moment = now or datetime.now()
    runners = get_all_runners_status()

    jobs = []
    for key, j in data.items():
        j2 = dict(j)
        j2["key"] = key
        j2["cron_text"] = ""
        j2["cron_error"] = None
        j2["next_run"] = None
        spec = str(j.get("cron") or "").strip()
        if spec:
            reason = cron_spec.validate(spec)
            if reason:
                j2["cron_error"] = reason
                j2["cron_text"] = "расписание не читается"
                j2["next_in_minutes"] = None
            else:
                j2["cron_text"] = cron_spec.describe(spec)
                nxt = cron_spec.next_after(spec, moment)
                j2["next_run"] = (nxt.isoformat(timespec="minutes")
                                  if nxt else None)
                j2["next_in_minutes"] = None
                if nxt is None:
                    j2["cron_error"] = ("за 400 суток ни одного запуска —"
                                        " проверьте день и месяц")
        elif j.get("last_run"):
            try:
                last = datetime.fromisoformat(j["last_run"])
                next_in = max(0, int(j.get("interval", 60)
                                     - (moment - last).total_seconds() / 60))
                j2["next_in_minutes"] = next_in
            except (ValueError, TypeError):
                j2["next_in_minutes"] = None
        else:
            j2["next_in_minutes"] = 0
        # Индивидуальный runner. Сканер живёт в процессе и своего
        # ScraperRunner не имеет — спрашиваем его напрямую, иначе во время
        # проверки по расписанию хаб показывал бы «простой».
        if j.get("type") == "scan":
            try:
                from redcat.web import web_scan_sources
                j2["runner"] = web_scan_sources.current()
            except Exception:  # noqa: BLE001 — статус не должен падать
                j2["runner"] = {"running": False}
        else:
            j2["runner"] = runners.get(key, {"running": False})
        jobs.append(j2)

    jobs.sort(key=lambda j: (not j.get("enabled"), j.get("title", "")))

    return {
        "jobs": jobs,
        "runners_count": len(runners),
        "server_time": moment.isoformat(timespec="seconds"),
    }
