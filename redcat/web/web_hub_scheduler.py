"""web_hub_scheduler — единый поток + отдельный runner на задачу.

Каждая задача (job) получает свой ScraperRunner. Это позволяет двум
задачам работать одновременно: например, пока идёт долгий сбор RedCat,
быстро отрабатывает правило задач.

Внутренние задачи (tasks_rules) работают в самом scheduler-потоке —
они лёгкие. Внешние (scraper) — в отдельном subprocess через
свой ScraperRunner.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

from redcat.web import web_hub
from redcat.web.web_runners import ScraperRunner

_log = logging.getLogger(__name__)

_thread: threading.Thread | None = None
_stop_flag = threading.Event()
CHECK_INTERVAL = 20
JOB_TIMEOUT = 3600 * 4

# По одному runner'у на job_key
_runners: dict[str, ScraperRunner] = {}
_runners_lock = threading.Lock()
# Занятые внутренние задачи (по key) — чтобы не запустить дважды
_internal_running: set[str] = set()
_internal_lock = threading.Lock()


def _get_runner(key: str) -> ScraperRunner:
    with _runners_lock:
        if key not in _runners:
            _runners[key] = ScraperRunner()
        return _runners[key]


def get_all_runners_status() -> dict:
    """{job_key: {running, started_at, ...}}."""
    with _runners_lock:
        return {
            k: {
                "running": r.running,
                "started_at": r.started_at,
                "finished_at": r.finished_at,
                "exit_code": r.exit_code,
                "command": list(r.command or []),
            }
            for k, r in _runners.items()
        }


def is_any_running() -> bool:
    with _runners_lock:
        return any(r.running for r in _runners.values())


def _due(job: dict, now: datetime | None = None) -> bool:
    """Пора ли запускать задачу.

    Два способа считать «пора»: интервал (каждые N минут от прошлого
    запуска) и cron-расписание (в конкретную минуту конкретного дня).
    Второй побеждает, если поле `cron` заполнено, — иначе «сбор в 8:30 по
    будням» снова превращался бы в «через 1440 минут после вчерашних 14:07».

    Битое расписание не даёт запуск: ошибка поля должна быть видна в
    статусе, а не превращаться в цикл «каждые 20 секунд».
    """
    if not job.get("enabled"):
        return False
    moment = now or datetime.now()
    spec = str(job.get("cron") or "").strip()
    if spec:
        from redcat.collection import cron_spec
        if cron_spec.validate(spec):
            return False
        last = None
        if job.get("last_run"):
            try:
                last = datetime.fromisoformat(job["last_run"])
            except (ValueError, TypeError):
                last = None
        return cron_spec.is_due(spec, last, moment)
    last = job.get("last_run")
    if not last:
        return True
    try:
        last_dt = datetime.fromisoformat(last)
    except (ValueError, TypeError):
        return True
    interval = int(job.get("interval") or 60)
    return (moment - last_dt).total_seconds() >= interval * 60


# ── Внутренние задачи ──
def _run_internal(func_name: str) -> dict:
    if func_name == "tasks_rules":
        from redcat.web.web_mail_task_rules import apply_rules
        return apply_rules(days=90, limit=2000)
    if func_name == "alerts":
        # Правила считываются по своим собственным графикам (cron или
        # интервал у правила), поэтому задача hub — только будильник:
        # проснулся, проверил, что созрело, уложил спать дальше.
        from redcat.web.web_alerts import run_all
        return run_all(only_due=True)
    return {"error": f"неизвестная функция: {func_name}"}


def _run_internal_job(key: str, func_name: str) -> dict:
    with _internal_lock:
        if key in _internal_running:
            return {"skipped": True, "reason": "уже идёт"}
        _internal_running.add(key)
    try:
        return _run_internal(func_name)
    finally:
        with _internal_lock:
            _internal_running.discard(key)


# ── Проверка источников (в процессе, без записи) ──
def _start_scan_job(key: str, job: dict) -> dict:
    """Запустить проверку всех источников в отдельном потоке.

    Скан идёт минуты, поэтому в цикле планировщика его ждать нельзя:
    опоздали бы оповещения и почта. Слот `_internal_running` держим до
    конца проверки — иначе цикл, проснувшись через 20 секунд, запустил бы
    второй прогон по тому же расписанию.
    """
    from redcat.web import web_scan_sources
    # Сканер один на процесс: ручной запуск из раздела «Сканер источников»
    # тоже занимает слот. Это не отказ задачи — просто ждём: last_run не
    # трогаем, чтобы проверка не «считалась сделанной».
    if web_scan_sources.current().get("running"):
        return {"ok": False, "skipped": True, "reason": "сканер уже идёт"}
    with _internal_lock:
        if key in _internal_running:
            return {"ok": False, "skipped": True, "reason": "проверка уже идёт"}
        _internal_running.add(key)

    def _work() -> None:
        try:
            result = web_scan_sources.run_scheduled(
                preview=int(job.get("preview") or 10),
                workers=int(job.get("workers") or 4))
            if str(result.get("state")) == "busy":
                # Сканер занят полным сбором — не наш прогон и не наш итог.
                _log.info("Hub: проверка источников %s отложена: %s", key,
                          result.get("error"))
                return
            web_hub.mark_run(key, result)
            _log.info("Hub: проверка источников %s — %s", key,
                      result.get("state"))
        except Exception as e:  # noqa: BLE001 — задача не должна умирать молча
            _log.exception("Hub: проверка источников %s упала: %s", key, e)
            web_hub.mark_run(key, {"ok": False, "state": "error",
                                   "error": f"{type(e).__name__}: {e}"})
        finally:
            with _internal_lock:
                _internal_running.discard(key)

    try:
        threading.Thread(target=_work, name=f"hub-scan-{key}",
                         daemon=True).start()
    except RuntimeError as e:
        with _internal_lock:
            _internal_running.discard(key)
        return {"ok": False, "error": f"не удалось запустить проверку: {e}"}
    return {"ok": True, "started": True}


# ── Внешние задачи (subprocess) ──
def _run_scraper_job(key: str, args: list) -> dict:
    runner = _get_runner(key)
    if runner.running:
        return {"skipped": True, "reason": "уже идёт"}
    started = runner.start(list(args or []))
    if not started.get("ok"):
        return {"skipped": True,
                "reason": started.get("error", "не удалось запустить")}
    deadline = time.time() + JOB_TIMEOUT
    while runner.running and time.time() < deadline:
        time.sleep(3)
    if runner.running:
        runner.stop()
        return {"exit_code": None, "stopped": True,
                "reason": "таймаут"}
    return {"exit_code": runner.exit_code}


def _run_job(key: str, job: dict) -> dict:
    jtype = job.get("type")
    if jtype == "scraper":
        return _run_scraper_job(key, job.get("args") or [])
    if jtype == "internal":
        return _run_internal_job(key, job.get("func") or "")
    return {"error": f"неизвестный тип: {jtype}"}


def _loop() -> None:
    _log.info("Hub: scheduler запущен (parallel runners)")
    while not _stop_flag.is_set():
        try:
            data = web_hub.read_schedule()
            # Каждый job обрабатываем в отдельном потоке-обёртке —
            # чтобы долгая задача не блокировала следующие
            for key, job in data.items():
                if _stop_flag.is_set(): break
                if not _due(job): continue
                # Проверка источников — свой поток: она длится минуты.
                if job.get("type") == "scan":
                    res = _start_scan_job(key, job)
                    # «Уже идёт» — это тот же прогон, а не пропуск: last_run
                    # не трогаем, иначе итог живой проверки затрётся
                    # служебной записью. Настоящий отказ (нет потоков)
                    # оставляем в last_result, чтобы его было видно.
                    if not res.get("ok") and not res.get("skipped"):
                        web_hub.mark_run(key, {
                            "ok": False, "state": "error",
                            "error": res.get("error") or "не удалось запустить"})
                    continue
                # Внутренние задачи — синхронно (они быстрые)
                if job.get("type") == "internal":
                    _log.info("Hub: старт внутренней задачи %s", key)
                    result = _run_job(key, job)
                    web_hub.mark_run(key, result)
                    continue
                # Внешние — в отдельном потоке, чтобы не блокировать цикл
                t = threading.Thread(
                    target=_run_job_bg, args=(key, job),
                    name=f"hub-job-{key}", daemon=True)
                t.start()
        except Exception as e:
            _log.exception("Hub: ошибка цикла: %s", e)
        for _ in range(CHECK_INTERVAL):
            if _stop_flag.is_set(): break
            time.sleep(1)
    _log.info("Hub: scheduler остановлен")


def _run_job_bg(key: str, job: dict) -> None:
    try:
        _log.info("Hub: старт задачи %s (%s)", key, job.get("title"))
        result = _run_job(key, job)
        web_hub.mark_run(key, result)
        _log.info("Hub: %s завершена — %s", key, result)
    except Exception as e:
        _log.exception("Hub: ошибка задачи %s: %s", key, e)


def start_scheduler() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop_flag.clear()
    _thread = threading.Thread(target=_loop, name="hub-scheduler",
                               daemon=True)
    _thread.start()


def stop_scheduler() -> None:
    _stop_flag.set()
    if _thread:
        _thread.join(timeout=5)
    # Гасим все runners
    with _runners_lock:
        for r in _runners.values():
            try: r.stop()
            except Exception: pass


def _run_internal_bg_release(key: str, func_name: str) -> None:
    """Внутренняя задача в фоне; слот _internal_running занят заранее,
    поэтому его освобождает именно эта функция."""
    try:
        result = _run_internal(func_name)
        web_hub.mark_run(key, result)
        _log.info("Hub: ручная внутренняя задача %s — %s", key, result)
    except Exception as e:
        _log.exception("Hub: ошибка ручной внутренней задачи %s: %s", key, e)
    finally:
        with _internal_lock:
            _internal_running.discard(key)


def run_now(job_key: str) -> dict:
    """Принудительный запуск одной задачи прямо сейчас.

    Никаких долгих задач в обработчике: и внутренние, и внешние стартуют
    в отдельном потоке, ответ приходит сразу, статус — по runner'у /
    last_result в hub_schedule.json (см. /api/hub).
    """
    data = web_hub.read_schedule()
    if job_key not in data:
        return {"ok": False, "error": f"нет задачи {job_key}"}
    job = data[job_key]

    if job.get("type") == "scan":
        res = _start_scan_job(job_key, job)
        if res.get("ok"):
            return {"ok": True, "started": True,
                    "message": f"проверка {job_key} запущена"}
        return {"ok": False,
                "error": res.get("reason") or res.get("error")
                or "не удалось запустить проверку"}

    if job.get("type") == "internal":
        # Проверка на дубль. Слот занимаем сразу — иначе второй клик до
        # старта потока запустил бы задачу дважды; освобождает его
        # _run_internal_bg_release в finally.
        with _internal_lock:
            if job_key in _internal_running:
                return {"ok": False, "error": "эта задача уже идёт"}
            _internal_running.add(job_key)
        t = threading.Thread(
            target=_run_internal_bg_release, args=(job_key, job.get("func") or ""),
            name=f"hub-run-now-{job_key}", daemon=True)
        try:
            t.start()
        except RuntimeError as e:              # потоков не хватает — отпускаем слот
            with _internal_lock:
                _internal_running.discard(job_key)
            return {"ok": False, "error": f"не удалось запустить задачу: {e}"}
        return {"ok": True, "started": True,
                "message": f"задача {job_key} запущена"}

    # Внешняя задача
    runner = _get_runner(job_key)
    if runner.running:
        return {"ok": False, "error": f"задача {job_key} уже идёт"}
    # Запускаем асинхронно — не блокируем HTTP-запрос
    t = threading.Thread(target=_run_job_bg, args=(job_key, job),
                         name=f"hub-run-now-{job_key}", daemon=True)
    t.start()
    return {"ok": True, "started": True,
            "message": f"задача {job_key} запущена"}


def stop_job(job_key: str) -> dict:
    """Остановить конкретную задачу."""
    # Сканер не имеет ScraperRunner — просим остановиться его самого.
    job_type = (web_hub.read_schedule().get(job_key) or {}).get("type")
    if job_type == "scan":
        from redcat.web import web_scan_sources
        return web_scan_sources.stop_job()
    with _runners_lock:
        r = _runners.get(job_key)
    if not r or not r.running:
        return {"ok": False, "error": f"задача {job_key} не выполняется"}
    r.stop()
    return {"ok": True}
