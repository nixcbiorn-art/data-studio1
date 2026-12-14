"""web_scan — фоновые джобы сканирования сайтов и хранилище последних результатов.

Скан живёт минуты (wall-budget 120 с), а HTTP-обработчик держать соединение
и.sleep'ить нельзя — поэтому async-режим уходит в отдельный поток, а фронт
опрашивает GET /api/scan_result. Слот один (паттерн _manual_lock/_manual_running
из web_mail_scheduler): параллельные сканы разных сайтов будут драться за
бюджет запросов на один и тот же исходящий канал и вежливость к хостам,
так что второй запуск честно получает busy=true.

Джобы живут только в памяти процесса: это промежуточный результат разового
действия, персистить их незачем, а на диск писать чужие URL с токенами
в путях — лихая идея. Храним последние MAX_JOBS, старые вытесняем, но
никогда не вытесняем незавершённый джоб.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import OrderedDict

_log = logging.getLogger(__name__)

MAX_JOBS = 5

_lock = threading.Lock()
_jobs: "OrderedDict[str, dict]" = OrderedDict()
_running = False          # слот сканирования: он один


def _params(b: dict) -> dict:
    """Приводит тело запроса к аргументам discover c валидной математикой.

    Максимумы режем по верхней границе: «max_probes: 100500» от клиента —
    это уже не разведка, а DDoS-инструкция.
    """
    try:
        max_probes = int(b.get("max_probes") or 25)
    except (TypeError, ValueError):
        max_probes = 25
    allowed = [str(h).strip() for h in (b.get("allowed_hosts") or [])
               if str(h).strip()]
    return {
        "site_url": (b.get("url") or "").strip(),
        "mode": "browser" if b.get("mode") == "browser" else "http",
        "max_probes": max(1, min(max_probes, 50)),
        "allowed_hosts": tuple(allowed),
    }


def _finish(job: dict, result) -> None:
    with _lock:
        job["state"] = "done"
        job["result"] = result
        job["progress"] = {
            "collected": result.get("collected", 0),
            "probed": result.get("probed", 0),
            "accepted": len(result.get("accepted") or []),
        }
        job["finished_at"] = time.time()


def _job_thread(job_id: str, params: dict) -> None:
    global _running
    try:
        from redcat.discovery import discover
        def _cb(p):
            with _lock:
                job = _jobs.get(job_id)
                if job and job["state"] == "running":
                    job["progress"] = {
                        "collected": int(p.get("collected") or 0),
                        "probed": int(p.get("probed") or 0),
                        "accepted": int(p.get("accepted") or 0),
                        "stage": p.get("stage", ""),
                        "current": p.get("current", ""),
                    }
        result = discover(on_progress=_cb, **params)
        _finish(_jobs[job_id], result)
    except Exception as e:  # noqa: BLE001 — джоб не должен ронять поток молча
        _log.exception("сканирование %s упало", job_id)
        with _lock:
            job = _jobs.get(job_id)
            if job:
                job["state"] = "error"
                job["error"] = f"{type(e).__name__}: {e}"
                job["finished_at"] = time.time()
    finally:
        with _lock:
            _running = False


def _register(params: dict) -> str:
    """Занять слот и создать джоб. Бросает BusyError, если слот занят."""
    global _running
    with _lock:
        if _running:
            raise _Busy()
        _running = True
        job_id = uuid.uuid4().hex[:12]
        _jobs[job_id] = {
            "id": job_id, "state": "running", "params_url": params["site_url"],
            "progress": {"collected": 0, "probed": 0, "accepted": 0},
            "result": None, "error": None,
            "started_at": time.time(), "finished_at": None,
        }
        # Вытесняем самые старые ЗАВЕРШЁННЫЕ джобы: running выкинуть —
        # это потерять результат скана, который фронт ещё не забрал.
        while len(_jobs) > MAX_JOBS:
            for old_id, old in _jobs.items():
                if old["state"] != "running":
                    _jobs.pop(old_id)
                    break
            else:
                break
        return job_id


class _Busy(Exception):
    pass


def start_job(b: dict) -> dict:
    """POST /api/scan_site c async:true — поток + немедленный ответ."""
    params = _params(b)
    try:
        job_id = _register(params)
    except _Busy:
        return {"ok": False, "busy": True, "error": "сканирование уже идёт"}
    try:
        threading.Thread(target=_job_thread, args=(job_id, params),
                         name=f"site-scan-{job_id}", daemon=True).start()
    except RuntimeError as e:      # потоков не хватило — отпускаем слот
        with _lock:
            global _running
            _running = False
            _jobs.pop(job_id, None)
        return {"ok": False, "error": f"не удалось запустить скан: {e}"}
    return {"ok": True, "job_id": job_id, "started": True}


def run_blocking(b: dict) -> dict:
    """POST /api/scan_site без async — синхронно, тем же слотом.

    Занятый слот отвечает той же структурой busy, что и async-режим: фронтам
    не надо различать «скан идёт вон в том потоке» и «скан идёт вон в том
    соединении».
    """
    params = _params(b)
    try:
        job_id = _register(params)
    except _Busy:
        return {"ok": False, "busy": True, "error": "сканирование уже идёт"}
    from redcat.discovery import discover
    try:
        result = discover(**params)
    except Exception as e:  # noqa: BLE001
        with _lock:
            _jobs[job_id]["state"] = "error"
            _jobs[job_id]["error"] = f"{type(e).__name__}: {e}"
            global _running
            _running = False
        raise
    _finish(_jobs[job_id], result)
    return result


def job_result(job_id: str) -> dict:
    """GET /api/scan_result?job=ID — контракт для опроса прогресса."""
    with _lock:
        job = _jobs.get(job_id or "")
        if job is None:
            return {"state": "error", "error": "джоб не найден "
                    "(в памяти держат только 5 последних сканов)",
                    "progress": {}, "result": None}
        return {"state": job["state"], "progress": dict(job["progress"]),
                "result": job["result"], "error": job["error"],
                "site": job["params_url"]}
