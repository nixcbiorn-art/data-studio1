"""web_stream_feed — фидовый воркер: следит за изменениями таблиц RedCat.

Раз в FEED_POLL_SECONDS считает COUNT(*) по каждой таблице внешних
источников. Если число изменилось — событие feed:update.

Молчать воркеру нельзя: пропущенный или непрочитанный источник — это
отдельная часть события (removed / unreadable), а не «изменений нет».
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from datetime import datetime

from redcat.web.web_stream import publish

_log = logging.getLogger(__name__)

_stop = threading.Event()
_thread: threading.Thread | None = None

FEED_POLL_SECONDS = 120

_stats = {
    "last_poll": None,
    "last_new": None,
    "total_new": 0,
    "last_error": None,
    "sources": 0,
    # что воркер НЕ увидел — чтобы «изменений нет» не означало «не проверял»
    "unreadable": {},
    "removed": [],
    # отслеживаемые источники, чьих баз ещё нет: свежая установка, где сбор
    # не запускался, — это честная пустота, а не 22 сбоя чтения
    "not_collected": [],
}
_lock = threading.Lock()


def get_stats() -> dict:
    with _lock:
        return dict(_stats)


def _upd(**kw) -> None:
    with _lock:
        _stats.update(kw)


def _snapshot() -> tuple[dict, dict]:
    """Считает (снимок, ошибки) по всем источникам из specs.

    Источник, который не удалось прочитать, возвращается во втором
    словаре с причиной — молча выбросить его нельзя, иначе воркер
    объявит «изменений нет» там, где ничего не проверил.
    """
    from redcat.web.web_data import db_for_table, load_specs
    out, errors, missing = {}, {}, []
    for key in load_specs():
        try:
            db = db_for_table(key)
            if not db.exists():
                # Файла базы нет — источник ещё не собран. Сбоем чтения это
                # быть не может: «не читается» значит, что данные есть и их
                # не достать, а здесь данных ещё просто нет.
                missing.append(key)
                continue
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
                n = conn.execute(
                    f'SELECT COUNT(*) FROM "{key}"').fetchone()[0]
                last = conn.execute(
                    f'SELECT MAX(rowid) FROM "{key}"').fetchone()[0]
            out[key] = {"count": n, "last_id": last}
        except Exception as e:  # noqa: BLE001 — называем причину, не глотаем
            msg = str(e).lower()
            if "no such table" in msg or "unable to open database file" in msg:
                # Тот же случай, что отсутствующий файл базы: таблицы источника
                # создаёт первый сбор, поэтому «не собрано» — не сбой чтения.
                # Без этой ветки свежая установка давала ~15 «проблем» в
                # /api/health и красный обзор вместо честной заметки.
                missing.append(key)
                continue
            errors[key] = f"{type(e).__name__}: {e}"
    _upd(unreadable=dict(errors), not_collected=sorted(missing))
    return out, errors


def _diff(prev: dict, cur: dict, errors: dict,
          missing=()) -> tuple[list, list, dict]:
    """Сравнивает два снимка. Возвращает (changes, removed, новый prev).

    removed — источники, которых больше нет ни в снимке, ни в ошибках:
    значит, их убрали из списка, и это надо показать, а не стереть
    незаметно.

    Источник, который в этом опросе НЕ удалось прочитать, остаётся в prev
    со старым числом. Иначе базис потерялся бы: после сбоя на 500 строках
    следующий удачный опрос увидел бы 50 000 «из ниоткуда» и не сообщил бы
    про сам прогон.

    `missing` — базы, которых ещё нет. В `removed` их записывать нельзя:
    источник не исчезал, он никогда и не появлялся (свежая установка).
    """
    missing = set(missing or ())
    changes, removed = [], []
    for key, info in cur.items():
        p = prev.get(key)
        if not p:
            continue                       # впервые — сравнивать не с чем
        if info["count"] != p["count"]:
            changes.append({
                "source": key,
                "before": p["count"],
                "after": info["count"],
                "delta": info["count"] - p["count"],
            })
    new_prev = dict(cur)
    for key, p in prev.items():
        if key in cur:
            continue
        if key in errors or key in missing:
            new_prev[key] = p              # не прочитали — базис храним дальше
        else:
            removed.append(key)
    return changes, removed, new_prev


def _publish_state(changes: list, removed: list,
                   unreadable: dict, not_collected=()) -> None:
    """Одно событие на опрос: изменения плюс всё, о чём нельзя молчать."""
    publish("feed:update", {
        "changes": changes,
        "removed": list(removed),
        "unreadable": [f"{k}: {v}" for k, v in sorted((unreadable or {}).items())],
        "not_collected": sorted(set(not_collected or ())),
    })


def _count_sources(readable: int) -> int:
    """Отслеживаемых = прочитанные + те, чьих баз ещё нет."""
    return readable + len(get_stats().get("not_collected") or ())


def _prime() -> tuple:
    """Первый снимок при старте воркера — он же засчитанный опрос.

    Без этой отметки студия сразу после запуска держит в `/api/health`
    проблему «источников N, но опрос не отработал ни разу» целый интервал
    FEED_POLL_SECONDS, хотя базис уже снят и посчитан. Отмечать стартовый
    снимок временем надо здесь, а не в `_feed_problems`: слабость здоровья в
    том, чтобы молчать о том, чего не проверяли, а не в том, чтобы врать про
    ещё не наступивший второй опрос.
    """
    prev, errors = _snapshot()
    _upd(sources=_count_sources(len(prev)),
         last_poll=datetime.now().isoformat(timespec="seconds"))
    return prev, errors


def _loop() -> None:
    _log.info("stream-feed: воркер запущен")
    prev, errors = _prime()
    while not _stop.is_set():
        for _ in range(FEED_POLL_SECONDS):
            if _stop.is_set(): break
            time.sleep(1)
        if _stop.is_set(): break
        try:
            cur, errors = _snapshot()
            missing = get_stats().get("not_collected") or []
            changes, removed, prev = _diff(prev, cur, errors, missing)
            now = datetime.now().isoformat(timespec="seconds")
            if changes or removed or errors:
                _upd(last_poll=now, sources=_count_sources(len(prev)),
                     removed=list(removed), unreadable=dict(errors))
                if changes:
                    with _lock:
                        _stats["last_new"] = now
                        _stats["total_new"] = _stats["total_new"] + len(changes)
                _publish_state(changes, removed, errors, missing)
                _log.info("stream-feed: изменений: %d, пропало: %d, "
                          "не прочитано: %d",
                          len(changes), len(removed), len(errors))
            else:
                _upd(last_poll=now, sources=_count_sources(len(prev)),
                     removed=[], unreadable={})
        except Exception as e:
            _upd(last_error=f"{type(e).__name__}: {e}")
    _log.info("stream-feed: воркер остановлен")


def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="stream-feed", daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    if _thread:
        _thread.join(timeout=5)
