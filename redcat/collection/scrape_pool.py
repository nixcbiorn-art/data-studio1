"""scrape_pool — сбор нескольких источников одновременно вместо очереди.

Что меняется
------------
Раньше шаг «Сбор данных» был `for spec in specs: collect_source(...)`, и
источники ждали друг друга в строгом порядке: 20 страниц CRM-справочника,
потом 47 регионов шлюза, потом 1367 ЖК. Каждый запрос при этом — ожидание
ответа, а не работа процессора, так что машина большую часть прогона просто
смотрела в сеть. Теперь прогон идёт волнами (scrape_plan), а внутри волны
источники едут в тредах.

Почему треды, а не процессы или ещё один asyncio
------------------------------------------------
Один источник уже собран на asyncio (дробление ходит `concurrency` запросами
параллельно), и второй event loop ничего бы не добавил. Между источниками
общего нет, кроме сессиий, журнала и `print` — а у `collect_source` внутри
`asyncio.run()`, который нельзя вложить в чужой loop: отдельный тред даёт
каждому источнику свой loop ровно без переписывания движка. Заодно это
естественная изоляция: асинхронный обход дробления и синхронный постраничный
ход живут в разных потоках и друг другу не мешают.

Главное правило пула: отказ одного источника не роняет прогон
-------------------------------------------------------------
21.10.2026 исключение в одном источнике убило процесс целиком — вместе с
1986 уже собранными ЖК, потому что сохранение происходит шагом позже. В пуле
это не опция, а обязательное свойство: `_run_one` ловит вообще всё, помечает
источник незавершённым и несёт ошибку наверх текстом. Соседи доделываются.

Что здесь НЕ делается
---------------------
Нормализация, дедупликация и обогащение остаются в вызывающем коде и
выполняются в исходном порядке спеков. Пул отвечает только за сеть: ему
передают `collect_fn(spec, collected) -> (rows, incomplete, total)`, где
`collected` — строки уже собранных волн.

Ctrl+C — единственное исключение из правила «не роняем прогон»: это просьба
остановить сбор, а не отказ источника, и она уходит наверх, а пул при этом
не ждёт зависшие запросы.
"""
from __future__ import annotations

import logging
import traceback
from concurrent.futures import ThreadPoolExecutor

from redcat.collection import scrape_log, scrape_plan


def _run_one(spec, collect_fn, collected):
    """Собрать один источник и вернуть результат, а не исключение."""
    scrape_log.set_prefix("")
    try:
        rows, incomplete, total = collect_fn(spec, collected)
        return {"key": spec.key, "rows": rows or [], "incomplete": bool(incomplete),
                "total": total, "error": None, "skipped": False}
    except ValueError as e:
        # Поломанная спека: текст уже понятный, трейс только шум.
        logging.error("[%s] %s", spec.key, e)
        return {"key": spec.key, "rows": [], "incomplete": True, "total": None,
                "error": ("spec", str(e)), "skipped": True}
    except KeyboardInterrupt:
        # Ctrl+C — просьба остановить прогон, а не отказ источника. Если её
        # проглотить вместе с остальными BaseException, сбор послушно дойдёт
        # до следующих двадцати источников вместо выхода.
        raise
    except BaseException as e:  # noqa: BLE001
        # Любая неожиданность (в т.ч. SystemExit из-за севшего токена,
        # KeyError из парсера, TypeError из препроцессора) — это потеря одного
        # источника, а не всего прогона.
        logging.error("[%s] сбор упал: %s", spec.key, e)
        return {"key": spec.key, "rows": [], "incomplete": True, "total": None,
                "error": ("fatal", f"{type(e).__name__}: {e}"),
                "trace": traceback.format_exc(), "skipped": True}
    finally:
        scrape_log.clear_thread()


def _serial_lane(browser, collect_fn, results, collected):
    """Browser-источники волны — по очереди, в одном и том же треде.

    Playwright привязан к потоку, в котором его запустили, поэтому «один тред
    на всех» — не скудость, а требование.
    """
    for spec in browser:
        results[spec.key] = _run_one(spec, collect_fn, collected)


def _collect_wave(wave, collect_fn, pool, browser_pool, results, collected,
                  sequential):
    """Одну волну: HTTP-источники в пул, browser — в выделенный тред.

    И те, и другие стартуют до того, как мы начали хоть чего-то ждать: иначе
    выделенная дорожка превратилась бы в затычку перед всей волной.
    """
    http = [s for s in wave if not scrape_plan.is_isolated(s)]
    browser = [s for s in wave if scrape_plan.is_isolated(s)]

    if sequential:
        _serial_lane(browser, collect_fn, results, collected)
        for spec in http:
            results[spec.key] = _run_one(spec, collect_fn, collected)
        return

    browser_future = None
    if browser:
        if browser_pool is None:
            _serial_lane(browser, collect_fn, results, collected)
        else:
            browser_future = browser_pool.submit(
                _serial_lane, browser, collect_fn, results, collected)

    # Один HTTP-источник в волне — незачем поднимать тред: результат тот же,
    # а вывод остаётся «как при очереди».
    if len(http) == 1 and browser_future is None:
        results[http[0].key] = _run_one(http[0], collect_fn, collected)
    else:
        futures = {pool.submit(_run_one, spec, collect_fn, collected): spec
                   for spec in http}
        for future, spec in futures.items():
            results[spec.key] = future.result()

    if browser_future is not None:
        browser_future.result()


def _publish(wave, results, collected):
    """Отдать собранное волне-ниже: дочерний читает родителя из `collected`.

    Без этого шага параллельный прогон потерял бы смысл дробления: `apartments`
    берёт 1367 идентификаторов ЖК из `housing_complexes`, и если оба стартовали
    в один момент, дочерний увидел бы пустого родителя и ушёл в
    `split_values_extra` (47 регионов вместо всех комплексов).
    """
    for spec in wave:
        res = results.get(spec.key)
        if res and not res["error"] and res["rows"]:
            collected[spec.key] = res["rows"]


def _shutdown(pool, browser_pool, *, wait):
    """Закрыть пулы. При остановке по Ctrl+C не ждём и снимаем очередь."""
    pool.shutdown(wait=wait, cancel_futures=not wait)
    if browser_pool is not None:
        browser_pool.shutdown(wait=wait, cancel_futures=not wait)


def gather(specs, collect_fn, *, workers=None):
    """Собрать источники по волнам. Возвращает {key: результат}.

    `collect_fn(spec, collected)` возвращает (rows, incomplete, total) и
    получает уже собранные строки ПРЕДЫДУЩИХ волн — так же, как это делала
    строгая очередь через аргумент `collected`.

    `workers=None` — сколько получится из самой широкой волны (до
    scrape_plan.DEFAULT_SOURCE_WORKERS); 1 — ровно старое последовательное
    поведение, без единого лишнего треда.
    """
    specs = list(specs)
    plan = scrape_plan.build_waves(specs)
    n = scrape_plan.worker_count(specs, plan["waves"], workers)
    for w in plan["warnings"]:
        print(f"  ⚠️ План сбора: {w}")
        logging.warning("scrape_plan: %s", w)

    sequential = n <= 1
    scrape_log.configure(not sequential)
    results: dict = {}
    # Пишется только между волнами (главным тредом), читается внутри волны
    # из тредов → гонок нет по построению, копия не нужна.
    collected: dict = {}

    if sequential:
        for wave in plan["waves"]:
            _collect_wave(wave, collect_fn, None, None, results, collected, True)
            _publish(wave, results, collected)
        scrape_log.configure(False)
        return {"results": results, "workers": 1, "plan": plan,
                "collected": collected}

    print(f"  ⚙️ Параллельный сбор: {n} источник(ов) одновременно, "
          f"волн: {len(plan['waves'])}")
    browser_needed = bool([s for s in specs if scrape_plan.is_isolated(s)])
    pool = ThreadPoolExecutor(max_workers=n, thread_name_prefix="collect")
    browser_pool = (ThreadPoolExecutor(max_workers=1, thread_name_prefix="browser")
                    if browser_needed else None)
    stopping = False
    try:
        for wave in plan["waves"]:
            _collect_wave(wave, collect_fn, pool, browser_pool, results,
                          collected, False)
            _publish(wave, results, collected)
    except KeyboardInterrupt:
        stopping = True
        print("  ⏹️ Сбор остановлен пользователем: уже собранные источники "
              "остаются в результате, остальные не запускаются.")
        raise
    finally:
        # `finally` выполняется после тела except — флаг уже поднят, и ждать
        # зависшие запросы при Ctrl+C смысла нет.
        _shutdown(pool, browser_pool, wait=not stopping)
        scrape_log.configure(False)
    return {"results": results, "workers": n, "plan": plan,
            "collected": collected}
