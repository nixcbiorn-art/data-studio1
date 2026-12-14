"""web_scan_sources — потоковый сканер выбранных источников (только чтение).

Чем отличается от сборщика
--------------------------
`redcat_scraper.py` собирает ВСЁ, потом нормализует, потом пишет базы — до
конца прогона в интерфейсе нет ни одной строки данных. Сканер берёт уже
готовый парсер (`scrape_collect.collect_source`) и отдаёт результат каждого
источника сразу, как только тот закончил: счётчики, ошибку и первые строки
нормализованных данных. Это и есть стриминг: не ждём конца прогона, чтобы
увидеть, что пришло.

Только чтение
-------------
Сканер ничего не пишет: ни в reports/*.db, ни в файлы источников, ни в
снимки. Сеть — тот же код, что у сборщика (наружу только GET через
api_guard); нормализация и дедупликация считаются в памяти, чтобы цифры
совпадали с тем, что сохранил бы полный прогон.

Один слот
---------
Одновременный полный сбор исключается: два прогона по одним и тем же
хостам — это удвоенная нагрузка и шум в журнале API. Второй запуск честно
получает busy=true, а не копится в очереди.

Остановка
---------
Останавливаем между источниками: у `collect_source` нет крючка отмены, и
рвать сетевой запрос на середине — значит оставить непонятное состояние.
Поэтому «остановлено» всегда означает «текущий источник доработал, новые
не начинались», и это написано в событии завершения.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from redcat.collection import scrape_plan
from redcat.web.web_stream import publish

_log = logging.getLogger(__name__)

MAX_JOBS = 5
MAX_EVENTS = 600          # хватает на 200 источников с запасом
MAX_PREVIEW = 100         # строк на источник в предпросмотре
MAX_WORKERS = 8
DEFAULT_WORKERS = scrape_plan.DEFAULT_SOURCE_WORKERS
MAX_SOURCES = 300

_lock = threading.Lock()
_jobs: "OrderedDict[str, dict]" = OrderedDict()
_running = False
_stop = threading.Event()


# ──────────────────────────────────────────────────────────────
#  мелкие помощники
# ──────────────────────────────────────────────────────────────
def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _clamp(value, low: int, high: int, default: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _realm(spec) -> str:
    """Контур доступа источника: external | portal | cabinet | crm."""
    if getattr(spec, "external", False):
        return "external"
    return getattr(spec, "auth_realm", "") or "portal"


def _short(value, limit: int = 300):
    """Значение для превью: JSON-безопасное и не длиннее разумного."""
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "…"
    return str(value)[:limit]


def _make_preview(rows, preview: int) -> list:
    out = []
    for row in list(rows or [])[:max(0, preview)]:
        if isinstance(row, dict):
            out.append({str(k): _short(v) for k, v in row.items()})
        else:
            out.append({"value": _short(row)})
    return out


def _counts(sources: dict) -> dict:
    out = {"sources": len(sources), "done": 0, "empty": 0, "incomplete": 0,
           "failed": 0, "skipped": 0, "rows": 0}
    for item in sources.values():
        state = item.get("state")
        if state in out:
            out[state] += 1
        try:
            out["rows"] += int(item.get("collected") or 0)
        except (TypeError, ValueError):
            pass
    return out


# ──────────────────────────────────────────────────────────────
#  шина: событие = запись в журнале джоба + SSE
# ──────────────────────────────────────────────────────────────
def _emit(job_id: str, event_type: str, data: dict) -> None:
    """Кладём событие в журнал джоба и публикуем в SSE.

    Журнал нужен для опроса без SSE и для переподключения: клиент просит
    `since=<seq>` и получает ровно пропущенное, а не весь прогон заново.
    """
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        job["seq"] += 1
        ev = {"seq": job["seq"], "type": event_type, "ts": _now(),
              "data": data}
        job["events"].append(ev)
        if len(job["events"]) > MAX_EVENTS:
            del job["events"][:len(job["events"]) - MAX_EVENTS]
        seq = ev["seq"]
    try:
        publish(event_type, {"job": job_id, "seq": seq, "ts": ev["ts"],
                             "data": data})
    except Exception:  # noqa: BLE001 — лента не должна ронять скан
        _log.exception("scan-sources: не удалось опубликовать событие")


def _record_source(job_id: str, spec, data: dict, raw_rows=None) -> dict:
    """Записать итог источника в джоб, опубликовать и вернуть для волны."""
    key = getattr(spec, "key", data.get("key") or "?")
    payload = {
        "key": key,
        "title": getattr(spec, "title", "") or key,
        "external": bool(getattr(spec, "external", False)),
        "realm": _realm(spec),
    }
    payload.update(data)
    payload.setdefault("state", "done")
    payload["ts"] = _now()
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job["sources"][key] = {k: v for k, v in payload.items()
                                   if k != "preview"}
            job["counts"] = _counts(job["sources"])
    _emit(job_id, "scan:source", payload)
    return {"key": key, "state": payload["state"], "rows": raw_rows or []}


# ──────────────────────────────────────────────────────────────
#  доступ: сессии по контурам
# ──────────────────────────────────────────────────────────────
def _build_access(specs) -> dict:
    """Готовит сессии так же, как сборщик, но без sys.exit.

    Любая недоступность контура — не исключение, а строка причины: сканер
    обязан показать «источник не проверен, потому что нет токена», а не
    уронить весь прогон из-за одного контура.
    """
    access = {"external": None, "portal": None, "cabinet": None, "crm": None,
              "token": "", "crm_token": "", "errors": {}}
    # Импорт scrape_env заодно подгружает .env в os.environ — без него
    # плейсхолдеры {region_id} и токен в этом процессе не увидят файла.
    from redcat.collection import scrape_env  # noqa: F401
    from redcat.collection.scrape_env import clean_token
    from redcat.web.web_telegram import token_status

    import requests

    ext = requests.Session()
    ext.trust_env = False
    ext.headers.update({"Accept": "application/json"})
    access["external"] = ext

    token = clean_token(os.environ.get("REDCAT_TOKEN", ""))
    st = token_status()
    if token and st.get("state") != "expired":
        red = requests.Session()
        red.trust_env = False
        red.headers.update({"Authorization": f"Bearer {token}",
                            "Accept": "application/json"})
        access["portal"] = red
        access["token"] = token
    else:
        access["errors"]["portal"] = (
            f"токен истёк ({st.get('text', '')})" if st.get("state") == "expired"
            else "токен не задан (REDCAT_TOKEN)")

    realms = {_realm(s) for s in specs}
    if "cabinet" in realms:
        try:
            from redcat.collection import cabinet_auth
            access["cabinet"] = cabinet_auth.session()
        except Exception as e:  # noqa: BLE001
            access["errors"]["cabinet"] = f"{type(e).__name__}: {e}"
    if "crm" in realms:
        try:
            from redcat.collection import crm_auth
            payload = crm_auth.login()
            access["crm"] = crm_auth.session_from(payload)
            access["crm_token"] = payload.get("token") or ""
        except Exception as e:  # noqa: BLE001
            access["errors"]["crm"] = f"{type(e).__name__}: {e}"
    return access


def _access_for(spec, access: dict):
    """(сессия, токен, причина недоступности)."""
    realm = _realm(spec)
    if realm == "external":
        return access["external"], "", None
    if realm == "crm":
        if access["crm"] is None:
            return None, "", "CRM: " + access["errors"].get(
                "crm", "вход не выполнен")
        return access["crm"], access.get("crm_token", ""), None
    if realm == "cabinet":
        if access["cabinet"] is None:
            return None, "", "шлюз кабинета: " + access["errors"].get(
                "cabinet", "сессия не создана")
        return access["cabinet"], access.get("token", ""), None
    if access["portal"] is None:
        return None, "", access["errors"].get("portal", "нет токена портала")
    return access["portal"], access["token"], None


# ──────────────────────────────────────────────────────────────
#  точки, которые подменяются в тестах
# ──────────────────────────────────────────────────────────────
def _load_specs() -> dict:
    from redcat.web.web_data import load_specs
    return load_specs()


def _load_all_specs() -> dict:
    """Каталог вместе с припаркованными (enabled: false) описаниями.

    Нужен только чтобы честно назвать причину: «выключен» — это не «файл
    удалили». Сканировать выключенные не будем — они не входят и в сбор.
    """
    from redcat.web.web_data import load_specs
    load_specs()
    from redcat.sources import registry as src
    return {s.key: s for s in src.all_sources(include_disabled=True)}


def _env_params() -> dict:
    from redcat.sources import registry as src
    return src.env_params()


def _normalize(rows, spec):
    from redcat.sources import registry as src
    return src.normalize(rows, spec)


def _dedup(rows, spec):
    from redcat.collection.scrape_dedup import dedup_rows
    return dedup_rows(rows, spec)


def _collect_source(spec, session, token, params, collected):
    from redcat.collection.scrape_collect import collect_source
    return collect_source(spec, session, token, params, collected)


# ──────────────────────────────────────────────────────────────
#  один источник
# ──────────────────────────────────────────────────────────────
def _one(job_id: str, spec, access: dict, params: dict, collected: dict,
         preview: int) -> dict:
    if _stop.is_set():
        return _record_source(job_id, spec, {
            "state": "skipped",
            "note": "остановлено пользователем до начала сбора"})

    session, token, why = _access_for(spec, access)
    if why:
        return _record_source(job_id, spec, {
            "state": "failed", "error": f"источник не проверен: {why}"})

    started = time.monotonic()
    try:
        rows, incomplete, total = _collect_source(
            spec, session, token, params, collected)
    except BaseException as e:  # noqa: BLE001 — отказ источника не роняет скан
        _log.exception("scan-sources: источник %s упал", spec.key)
        return _record_source(job_id, spec, {
            "state": "failed",
            "error": f"{type(e).__name__}: {e}",
            "duration_sec": round(time.monotonic() - started, 2)})

    raw_rows = list(rows or [])
    raw_count = len(raw_rows)
    kept = raw_rows
    dedup_removed = 0
    preview_error = ""
    try:
        normalized = _normalize(raw_rows, spec)
        kept, dedup_removed, _ids = _dedup(normalized, spec)
        preview_rows = _make_preview(kept, preview)
    except Exception as e:  # noqa: BLE001 — цифры остаются, превью честно падает
        preview_error = f"предпросмотр не собран: {type(e).__name__}: {e}"
        normalized = None
        preview_rows = _make_preview(raw_rows, preview)

    collected_count = len(kept) if normalized is not None else raw_count
    if not collected_count:
        # Ноль строк у неполного источника — это не «пусто», если общее
        # число даже не известно: так выглядит дочерний источник, чей
        # родитель не собрался (например, истёк токен) — проверять было
        # нечем. Известный total=0 — наоборот, честно пустой источник.
        state = "incomplete" if (incomplete and total is None) else "empty"
    elif incomplete:
        state = "incomplete"
    else:
        state = "done"

    note = ""
    if preview > 0 and collected_count > preview:
        note = f"первые {preview} из {collected_count} строк"

    # Парсер сам решает про неполноту (у части API «total» приблизительный),
    # но разницу показываем всегда: 5969 из заявленных 5974 — это факт,
    # который иначе прячется за словом «собрано».
    gap = None
    try:
        if total is not None and int(total) > raw_count:
            gap = int(total) - raw_count
    except (TypeError, ValueError):
        gap = None

    data = {
        "state": state,
        "collected": collected_count,
        "raw": raw_count,
        "total": total,
        "gap": gap,
        "incomplete": bool(incomplete),
        "dedup_removed": dedup_removed,
        "preview": preview_rows,
        "preview_note": note,
        "duration_sec": round(time.monotonic() - started, 2),
    }
    if state == "incomplete" and not raw_count and total is None:
        data["note"] = ("строк нет: родительский источник не собран — "
                        "дочерний проверить нечем")
    if preview_error:
        data["preview_error"] = preview_error
    return _record_source(job_id, spec, data, raw_rows=raw_rows)


def _publish_wave(wave, results: dict, collected: dict) -> None:
    """Отдать сырые строки волны дочерним источникам (дробление).

    Именно сырые: `collect_source` достаёт из родителя значения по путям
    спека, а нормализованные строки уже переложены в колонки таблицы.
    """
    for spec in wave:
        res = results.get(spec.key)
        if res and res.get("state") not in ("failed", "skipped") and res.get("rows"):
            collected[spec.key] = res["rows"]


# ──────────────────────────────────────────────────────────────
#  прогон
# ──────────────────────────────────────────────────────────────
def _scan_thread(job_id: str) -> None:
    global _running
    final_state = "done"
    try:
        with _lock:
            job = _jobs.get(job_id)
            keys = list(job["params"]["sources"]) if job else []
            preview = int(job["params"]["preview"]) if job else 0
            workers = int(job["params"]["workers"]) if job else 1

        all_specs = _load_specs()
        # Каталог с выключенными нужен только для формулировки причины:
        # `all_specs` содержит лишь активные, и «не найден» у выключенного
        # источника — враньё: файл на месте, его просто не собирают.
        try:
            parked = _load_all_specs()
        except BaseException as e:  # noqa: BLE001 — без него скан работает
            _log.warning("scan-sources: каталог выключенных не прочитан: %s", e)
            parked = {}

        chosen, missing, disabled = [], [], []
        for key in keys:
            spec = all_specs.get(key)
            if spec is not None:
                chosen.append(spec)
                continue
            parked_spec = parked.get(key)
            if parked_spec is not None and not getattr(parked_spec, "enabled",
                                                      True):
                disabled.append(parked_spec)
            else:
                missing.append(key)

        for spec in disabled:
            _record_source(job_id, spec, {
                "state": "skipped",
                "note": "источник выключен (enabled: false) — "
                        "в сбор не входит"})

        for key in missing:
            from types import SimpleNamespace
            _record_source(job_id, SimpleNamespace(key=key, title=key,
                                                   external=False),
                           {"state": "failed",
                            "error": "источник не найден в каталоге — "
                                     "возможно, файл спека переименовали "
                                     "или удалили"})

        if chosen:
            access = _build_access(chosen)
            params = _env_params()
            plan = scrape_plan.build_waves(chosen)
        else:
            access, params = {}, {}
            plan = {"waves": [], "warnings": [], "deps": {}}
        with _lock:
            job = _jobs.get(job_id)
            if job is not None:
                job["plan"] = {"waves": len(plan["waves"]),
                               "warnings": list(plan["warnings"]),
                               "deps": dict(plan["deps"])}
        _emit(job_id, "scan:start", {
            # requested — всё, что просили проверить, включая выключенные и
            # неизвестные: без него сумма по состояниям не сходится с тем,
            # что человек отметил в интерфейсе.
            "requested": len(keys),
            "sources": [s.key for s in chosen],
            "disabled": [s.key for s in disabled],
            "missing": missing,
            "preview": preview,
            "workers": workers,
            "waves": len(plan["waves"]),
            "plan_warnings": list(plan["warnings"]),
        })

        if not chosen:
            final_state = "done"
            return

        collected: dict = {}
        pool = ThreadPoolExecutor(max_workers=max(1, workers),
                                  thread_name_prefix="scan")
        try:
            for wave in plan["waves"]:
                if _stop.is_set():
                    break
                http = [s for s in wave if not scrape_plan.is_isolated(s)]
                browser = [s for s in wave if scrape_plan.is_isolated(s)]
                results: dict = {}

                futures = {pool.submit(_one, job_id, spec, access, params,
                                       collected, preview): spec
                           for spec in http}
                for future in as_completed(futures):
                    spec = futures[future]
                    try:
                        results[spec.key] = future.result()
                    except BaseException as e:  # noqa: BLE001
                        _log.exception("scan-sources: %s упал в пуле", spec.key)
                        results[spec.key] = _record_source(job_id, spec, {
                            "state": "failed",
                            "error": f"{type(e).__name__}: {e}"})

                # Playwright привязан к треду: браузерные источники — по
                # очереди в этом же треде, как в scrape_pool.
                for spec in browser:
                    results[spec.key] = _one(job_id, spec, access, params,
                                             collected, preview)

                _publish_wave(wave, results, collected)
        finally:
            pool.shutdown(wait=True)

        if _stop.is_set():
            final_state = "stopped"
    except BaseException as e:  # noqa: BLE001
        final_state = "error"
        _log.exception("scan-sources: прогон %s упал", job_id)
        with _lock:
            job = _jobs.get(job_id)
            if job is not None:
                job["state"] = "error"
                job["error"] = f"{type(e).__name__}: {e}"
        _emit(job_id, "scan:error", {"error": f"{type(e).__name__}: {e}"})
    finally:
        _finish_job(job_id, final_state)
        with _lock:
            _running = False
            _stop.clear()


def _finish_job(job_id: str, final_state: str) -> None:
    """Зафиксировать итог, ничего не выдумывая.

    Источники, до которых очередь не дошла при остановке, помечаются
    `skipped` — иначе в списке остались бы «висящие» источники, про которые
    непонятно, проверяли их или нет.
    """
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            return
        if final_state == "stopped":
            for key in job["params"]["sources"]:
                if key not in job["sources"]:
                    job["sources"][key] = {
                        "key": key, "title": key, "state": "skipped",
                        "note": "до источника не дошли — прогон остановлен"}
        if job["state"] == "running":
            job["state"] = final_state
        job["finished_at"] = _now()
        job["counts"] = _counts(job["sources"])
        state = job["state"]
        counts = dict(job["counts"])
        error = job.get("error")
    event = ("scan:done" if state == "done" else
             "scan:stopped" if state == "stopped" else "scan:error")
    payload = {"state": state, "counts": counts}
    if error:
        payload["error"] = error
    if state == "stopped":
        payload["note"] = ("остановлено между источниками: текущий запрос "
                           "дождались, новые не начинали")
    _emit(job_id, event, payload)


# ──────────────────────────────────────────────────────────────
#  публичные операции
# ──────────────────────────────────────────────────────────────
def start_job(b: dict) -> dict:
    """POST /api/scan_sources_start — запуск и немедленный ответ."""
    global _running
    raw = b.get("sources") or []
    if not isinstance(raw, (list, tuple)):
        return {"ok": False, "error": "поле sources должно быть списком ключей"}
    keys = []
    for item in raw:
        key = str(item).strip()
        if key and key not in keys:
            keys.append(key)
    if not keys:
        return {"ok": False, "error": "Не выбран ни один источник."}
    if len(keys) > MAX_SOURCES:
        return {"ok": False,
                "error": f"Слишком много источников: {len(keys)} (максимум "
                         f"{MAX_SOURCES})"}

    preview = _clamp(b.get("preview"), 0, MAX_PREVIEW, 20)
    workers = _clamp(b.get("workers"), 1, MAX_WORKERS, DEFAULT_WORKERS)

    # Полный сбор и сканер одновременно — двойная нагрузка на те же хосты.
    # Сбор бывает двумя путями: ручной runner и задача хаба (свой subprocess).
    try:
        from redcat.web.web_runners import RUNNER
        if RUNNER.running:
            return {"ok": False, "busy": True,
                    "error": "Идёт полный сбор — дождитесь его окончания."}
    except Exception:  # noqa: BLE001
        pass
    try:
        from redcat.web.web_hub_scheduler import is_any_running
        if is_any_running():
            return {"ok": False, "busy": True,
                    "error": "Идёт сбор из хаба — дождитесь его окончания."}
    except Exception:  # noqa: BLE001
        pass

    with _lock:
        if _running:
            return {"ok": False, "busy": True,
                    "error": "Сканер уже идёт — дождитесь окончания."}
        _running = True
        _stop.clear()
        job_id = uuid.uuid4().hex[:12]
        _jobs[job_id] = {
            "id": job_id, "state": "running", "error": None,
            "started_at": _now(), "finished_at": None,
            "params": {"sources": keys, "preview": preview,
                       "workers": workers},
            "sources": {}, "counts": {"sources": 0, "done": 0, "empty": 0,
                                      "incomplete": 0, "failed": 0,
                                      "skipped": 0, "rows": 0},
            "events": [], "seq": 0, "plan": None,
        }
        while len(_jobs) > MAX_JOBS:
            for old_id, old in _jobs.items():
                if old["state"] != "running":
                    _jobs.pop(old_id)
                    break
            else:
                break

    try:
        threading.Thread(target=_scan_thread, args=(job_id,),
                         name=f"scan-sources-{job_id}", daemon=True).start()
    except RuntimeError as e:
        with _lock:
            _running = False
            _jobs.pop(job_id, None)
        return {"ok": False, "error": f"не удалось запустить сканер: {e}"}
    return {"ok": True, "job": job_id, "sources": len(keys),
            "preview": preview, "workers": workers}


def start_all(b: dict | None = None) -> dict:
    """Проверка ВСЕХ источников каталога — вход для расписания.

    Каталог читается здесь же, а не в UI: к моменту срабатывания cron
    список мог измениться (добавили спек), и расписание должно взять
    актуальный, а не сохранённый вчера.
    """
    body = dict(b or {})
    try:
        keys = list(_load_specs().keys())
    except BaseException as e:  # noqa: BLE001
        return {"ok": False,
                "error": f"каталог источников не прочитан: "
                         f"{type(e).__name__}: {e}"}
    if not keys:
        return {"ok": False, "error": "В каталоге нет ни одного источника."}
    body["sources"] = keys
    body.setdefault("preview", 10)
    return start_job(body)


def current() -> dict:
    """Текущий прогон в формате runner'а — для карточки «Хаб».

    Сканер не subprocess, поэтому `get_all_runners_status` его не видит;
    хаб спрашивает состояние здесь, чтобы во время проверки по расписанию
    было видно, что она действительно идёт.
    """
    with _lock:
        job = None
        for item in reversed(_jobs.values()):
            if item.get("state") == "running":
                job = item
                break
        if job is None:
            return {"running": False}
        return {"running": True, "job": job["id"],
                "started_at": job["started_at"],
                "counts": dict(job["counts"]),
                "command": ["scan_sources",
                            f"{len(job['params']['sources'])} ист."]}


def run_scheduled(preview: int = 10, workers: int = DEFAULT_WORKERS,
                  timeout: float = 4 * 3600) -> dict:
    """Запустить полную проверку и дождаться конца — для планировщика хаба.

    Блокирующая: вызывать только из отдельного потока, иначе цикл хаба
    перестанет замечать остальные задачи. Возвращает компактный итог,
    который хаб кладёт в `last_result` (его видно в интерфейсе и после
    перезапуска, в отличие от in-memory джобов сканера).
    """
    started = time.monotonic()
    res = start_all({"preview": preview, "workers": workers})
    if not res.get("ok"):
        return {"ok": False,
                "state": "busy" if res.get("busy") else "error",
                "error": res.get("error") or "сканер не запустился"}
    job_id = res["job"]
    while True:
        with _lock:
            job = _jobs.get(job_id)
            if job is None:
                return {"ok": False, "state": "lost", "job": job_id,
                        "error": "джоб вытеснен из памяти сканера"}
            state = job["state"]
            if state != "running":
                counts = dict(job["counts"])
                failed = int(counts.get("failed") or 0)
                return {
                    "ok": state == "done",
                    "state": state,
                    "job": job_id,
                    "sources": len(job["params"]["sources"]),
                    "counts": counts,
                    "started_at": job["started_at"],
                    "finished_at": job["finished_at"],
                    "error": job.get("error") or (
                        f"источников с ошибкой: {failed}" if failed else None),
                    "duration_sec": round(time.monotonic() - started, 1),
                }
        if time.monotonic() - started >= timeout:
            stop_job()
            return {"ok": False, "state": "timeout", "job": job_id,
                    "error": f"проверка не уложилась в {int(timeout)} с — "
                             f"остановлена между источниками"}
        time.sleep(1)


def stop_job() -> dict:
    """POST /api/scan_sources_stop — попросить остановиться между источниками."""
    if not _running:
        return {"ok": False, "error": "Сканер не запущен."}
    _stop.set()
    return {"ok": True, "stopping": True,
            "note": "остановка после текущего источника"}


def job_result(job_id: str = "", since: int = 0) -> dict:
    """GET /api/scan_sources_result — состояние и события после `since`."""
    try:
        since = int(since or 0)
    except (TypeError, ValueError):
        since = 0
    with _lock:
        if not job_id:
            job_id = next(reversed(_jobs), "")
        job = _jobs.get(job_id or "")
        if job is None:
            return {"job": "", "state": "empty", "events": [], "next": 0,
                    "error": "джоб не найден — сканер держит только "
                             f"{MAX_JOBS} последних запусков"}
        events = [dict(ev) for ev in job["events"] if ev["seq"] > since]
        return {
            "job": job["id"],
            "state": job["state"],
            "error": job.get("error"),
            "started_at": job["started_at"],
            "finished_at": job["finished_at"],
            "params": dict(job["params"]),
            "counts": dict(job["counts"]),
            "sources": {k: dict(v) for k, v in job["sources"].items()},
            "plan": job.get("plan"),
            "events": events,
            "next": job["seq"],
        }
