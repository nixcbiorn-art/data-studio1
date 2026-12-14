"""scrape_browser — сбор через виртуальный браузер (HTML и XHR)."""
from __future__ import annotations

import asyncio
import json
import logging
from redcat.sources import registry as src
from redcat.collection.scrape_config import concurrency_slots
from redcat.collection.scrape_env import browser_fetch
from redcat.collection.scrape_pages import _set_query_param, find_total


# Потолок СТРАНИЦ за один синхронный обход. Числом страниц, а не смещением:
# раньше `while page - first_page < max_pages` сравнивало с лимитом само
# смещение, и offset-источник (шаг = page_size) обрезался примерно на
# тысяче записей из нескольких тысяч — при этом прогон помечался полным.
MAX_BROWSER_PAGES = 5000


# ──────────────────────────────────────────────────────────────
#  РЕЖИМ БРАУЗЕРА (для источников с fetch_mode="browser")
# ──────────────────────────────────────────────────────────────
def _extract_items_from_html(html, spec):
    """Ищет записи в HTML. Возвращает список dict-ов или None."""
    import re as _re
    m = _re.search(
        r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.+?)</script>', html, _re.S)
    if m:
        try:
            data = json.loads(m.group(1))
            found = src.dig(data, spec.data_path) if spec.data_path else None
            if isinstance(found, list):
                return found
        except (ValueError, KeyError):
            pass
    for m in _re.finditer(
            r'<script[^>]+type="application/json"[^>]*>(.+?)</script>',
            html, _re.S):
        try:
            data = json.loads(m.group(1))
            found = src.dig(data, spec.data_path) if spec.data_path else None
            if isinstance(found, list):
                return found
        except (ValueError, KeyError):
            continue
    try:
        data = json.loads(html)
        found = src.dig(data, spec.data_path) if spec.data_path else data
        if isinstance(found, list):
            return found
    except ValueError:
        pass
    return None


def _collect_source_browser_sync(spec, base_url):
    """Sync-обход одной вкладкой. Возвращает (rows, incomplete, total)."""
    is_offset = "offset" in (spec.page_number_param or "").lower()
    first_page = 0 if is_offset else 1
    all_rows: list = []
    seen_ids: set = set()
    page = first_page
    total = None
    empty_streak = 0
    max_pages = MAX_BROWSER_PAGES
    stopped_reason = "?"
    pages_done = 0
    # «Полным» прогон считается только когда конец фида ДОКАЗАН: собран total
    # или шли две пустые страницы подряд. Ошибка браузера, не-JSON и «нет items»
    # — это обрыв, и он обязан помечать неполноту.
    complete = False

    try:
        with browser_fetch.BrowserFetcher(
                spec.key, headless=spec.browser_headless) as fetcher:
            while pages_done < max_pages:
                pages_done += 1
                url = _set_query_param(
                    _set_query_param(base_url, spec.page_size_param, spec.page_size),
                    spec.page_number_param, page)
                label = f"{spec.key}:p{page}"
                try:
                    data = fetcher.fetch_json(
                        url, wait_for=spec.browser_wait_for,
                        wait_ms=spec.browser_wait_ms)
                except Exception as e:  # noqa: BLE001
                    print(f"\n  ❌ [{label}] ошибка браузера: "
                          f"{type(e).__name__}: {e}")
                    stopped_reason = f"ошибка браузера на p{page}"
                    break

                if not isinstance(data, dict):
                    print(f"\n  ⚠️ [{label}] страница вернула не JSON "
                          f"(вероятно, Qrator-челлендж снова). Останавливаюсь.")
                    stopped_reason = f"не-JSON на p{page} (Qrator?)"
                    break

                if total is None:
                    total = find_total(data, spec)

                items = src.dig(data, spec.data_path)
                if not isinstance(items, list):
                    print(f"\n  ⚠️ [{label}] по пути {spec.data_path} нет списка")
                    stopped_reason = f"нет items на p{page}"
                    break

                fresh = 0
                for r in items:
                    rid = r.get(spec.id_field) if isinstance(r, dict) else None
                    if rid is None or str(rid) not in seen_ids:
                        all_rows.append(r)
                        fresh += 1
                        if rid is not None:
                            seen_ids.add(str(rid))

                print(f"  📡 [{label}] +{fresh} (всего: {len(all_rows)}"
                      + (f" из {total}" if total else "") + ")")

                if not items:
                    empty_streak += 1
                    if empty_streak >= 2:
                        stopped_reason = f"две пустых страницы подряд (p{page})"
                        complete = True          # фид честно закончился
                        break
                    page += spec.page_size if is_offset else 1
                    continue
                empty_streak = 0

                if total and len(all_rows) >= total:
                    stopped_reason = f"собрано всё ({len(all_rows)} из {total})"
                    complete = True
                    break

                # Шаг всегда на spec.page_size, а не на len(items) — так мы
                # не пропустим куски, если API отдаёт страницы короче.
                page += spec.page_size if is_offset else 1

        if not complete and stopped_reason == "?":
            stopped_reason = (f"потолок страниц: {pages_done} из {max_pages}, "
                              f"собрано {len(all_rows)}")
        print(f"  ℹ️ [{spec.key}] остановлено: {stopped_reason}")
    except Exception as e:  # noqa: BLE001
        print(f"\n  ❌ [{spec.key}] браузер упал: {type(e).__name__}: {e}")
        logging.exception("[%s] browser error", spec.key)
        return all_rows, True, total

    if complete and total and len(all_rows) < total:
        print(f"  ⚠️ [{spec.key}] собрано {len(all_rows)} из {total} — "
              f"запуск помечен неполным.")
        complete = False
    if not complete:
        print(f"  ⚠️ [{spec.key}] ОБРЫВ: записей {len(all_rows)}"
              + (f", API обещал {total}" if total else "")
              + " — прогон неполный.")
    return all_rows, not complete, total


async def _fetch_pages_browser_async(spec, base_url, concurrency: int = 4):
    """Параллельный обход страниц через async-Playwright.

    Простая параллель по фиксированным offset работает только если
    сервер отдаёт страницы одного размера. У samolet.ru размер плавает
    (36, 30, 20...), поэтому здесь сделано иначе: диапазон [0, total]
    разбивается на `concurrency` сегментов, и внутри каждого обход идёт
    ПОСЛЕДОВАТЕЛЬНО, с offset += фактически полученное число записей.
    Сегменты обрабатываются параллельно, потерь на границах нет.
    """
    if not (getattr(browser_fetch, "_PW_ASYNC_AVAILABLE", False)
            and hasattr(browser_fetch, "AsyncBrowserFetcher")):
        return [], True, None

    is_offset = "offset" in (spec.page_number_param or "").lower()
    first_page = 0 if is_offset else 1

    async with browser_fetch.AsyncBrowserFetcher(
            spec.key, headless=spec.browser_headless) as fetcher:

        # 1. Первая страница — прогрев Qrator + узнаём total.
        # Это самый хрупкий момент обхода: защита держит/рвёт первый ответ,
        # и раньше исключение из fetch_json (таймаут goto) вылетало наружу —
        # collect_source_browser ловил его и выбрасывал весь прогон.
        # Поэтому прогрев повторяем; стойкий отказ — честный неполный прогон.
        first_url = _set_query_param(
            _set_query_param(base_url, spec.page_size_param, spec.page_size),
            spec.page_number_param, first_page)
        first_data = None
        last_err = None
        for attempt in range(1, 4):
            try:
                first_data = await fetcher.fetch_json(
                    first_url, wait_ms=spec.browser_wait_ms)
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                print(f"\n  ⚠️ [{spec.key}] прогрев: попытка {attempt}/3 упала "
                      f"({type(e).__name__}: {e}) — повторяю")
                logging.warning("[%s] warm-up attempt %d/3 failed: %s: %s",
                                spec.key, attempt, type(e).__name__, e)
                await asyncio.sleep(attempt)
        if first_data is None:
            print(f"  ⚠️ [{spec.key}] первая страница не отдала JSON"
                  + (f" ({type(last_err).__name__}: {last_err})"
                     if last_err else ""))
            return [], True, None

        first_items = src.dig(first_data, spec.data_path)
        if not isinstance(first_items, list):
            return [], True, None

        total = find_total(first_data, spec)
        all_rows: list = list(first_items)
        seen_ids = {str(r.get(spec.id_field)) for r in first_items
                    if isinstance(r, dict) and r.get(spec.id_field) is not None}
        print(f"  📡 [{spec.key}:p{first_page}] +{len(first_items)} "
              f"(всего: {len(all_rows)}"
              + (f" из {total}" if total else "") + ")")

        if not total or not is_offset:
            # Без total или без offset — откатываемся на обычный параллельный
            # обход по фиксированному шагу (для источников со стабильной
            # пагинацией он работает нормально).
            print(f"  ℹ️ [{spec.key}] total неизвестен — параллельный обход "
                  f"без гарантий полноты")
            return all_rows, True, total

        # 2. Разбиваем на сегменты и обходим каждый последовательно
        starts = [first_page + i * (total // concurrency)
                  for i in range(concurrency)]
        # первый сегмент стартует СЛЕДУЮЩИМ offset после прогревающей страницы:
        # иначе она запрашивается дважды и зря нагружает защищённый источник
        starts[0] = first_page + len(first_items)

        sem = asyncio.Semaphore(concurrency)
        lock = asyncio.Lock()
        lost = []                     # offset'ы страниц, которые не удалось прочесть

        async def _page(fetcher, url):
            """Одна страница с одной повторной попыткой.

            Без повтора исключение из Playwright (челлендж Qrator, таймаут)
            вылетало через as_completed наружу, collect_source_browser ловил
            его и возвращал [], True, None — то есть тысячи уже собранных
            записей просто выбрасывались.
            """
            last = None
            for _ in range(2):
                try:
                    return await fetcher.fetch_json(
                        url, wait_ms=spec.browser_wait_ms), None
                except Exception as e:  # noqa: BLE001
                    last = e
                    await asyncio.sleep(0.2)
            return None, last

        async def _segment(start: int, end: int):
            offset = start
            while offset < end:
                url = _set_query_param(
                    _set_query_param(base_url, spec.page_size_param,
                                     spec.page_size),
                    spec.page_number_param, offset)
                data, err = await _page(fetcher, url)
                if err is not None:
                    print(f"\n  ⚠️ [{spec.key}] offset {offset}: страница упала "
                          f"после повтора ({type(err).__name__}: {err}) — "
                          f"прогон будет помечен неполным")
                    async with lock:
                        lost.append(offset)
                    offset += spec.page_size
                    continue
                if data is None:
                    # пропуск страницы — Qrator или временный сбой
                    async with lock:
                        lost.append(offset)
                    offset += spec.page_size
                    continue
                items = src.dig(data, spec.data_path)
                if not isinstance(items, list) or not items:
                    break
                async with lock:
                    for r in items:
                        rid = r.get(spec.id_field) if isinstance(r, dict) else None
                        if rid is not None:
                            k = str(rid)
                            if k in seen_ids:
                                continue
                            seen_ids.add(k)
                        all_rows.append(r)
                # шагаем по фактическому размеру страницы — это главное
                offset += len(items) if is_offset else 1

        async def _one(start, end):
            async with sem:
                await _segment(start, end)

        tasks = []
        for i in range(concurrency):
            s = starts[i]
            e = starts[i + 1] if i + 1 < concurrency else total
            tasks.append(asyncio.create_task(_one(s, e)))

        done = 0
        for fut in asyncio.as_completed(tasks):
            try:
                await fut
            except Exception as e:  # noqa: BLE001
                # Любая неожиданность внутри сегмента (не только сети — ещё и
                # кривой JSON, таймаут локера) не имеет права топить прогон:
                # записки уже в all_rows, терять их из-за одного сегмента глупо.
                print(f"\n  ⚠️ [{spec.key}] сегмент упал: "
                      f"{type(e).__name__}: {e}")
                logging.exception("[%s] segment crash", spec.key)
                lost.append(-1)
            done += 1
            print(f"\r  📡 [{spec.key}] сегмент {done}/{concurrency} готов, "
                  f"записей: {len(all_rows)}", end="", flush=True)
        print()

    incomplete = bool(total and len(all_rows) < total * 0.99) or bool(lost)
    if lost:
        print(f"  ⚠️ [{spec.key}] пропущено страниц: {len(lost)} — "
              f"в выгрузке есть дыры")
    return all_rows, incomplete, total


def _collect_source_browser_xhr(spec, params):
    """Сбор источника через перехват XHR.

    Открывает страницу, слушает XHR/fetch, берёт первый JSON-ответ,
    подходящий под spec.browser_xhr_pattern, парсит его стратегией
    spec.parse_strategy и возвращает записи. Постраничный обход тут
    не делается: если источник пагинируется, обычно все данные приходят
    одним XHR-ответом (или несколькими — тогда нужна отдельная стратегия
    обхода, которая добавится позже).
    """
    try:
        base_url = spec.resolved_url(params)
    except ValueError as e:
        print(f"  ❌ [{spec.key}] {e}")
        return [], True, None

    if browser_fetch is None:
        print(f"  ❌ [{spec.key}] fetch_mode=browser, но browser_fetch.py "
              f"не найден или Playwright не установлен.")
        return [], True, None

    mode = "видимое окно" if not spec.browser_headless else "headless"
    print(f"  🌐 [{spec.key}] browser_xhr ({mode}); "
          f"паттерн: {spec.browser_xhr_pattern or '(любой JSON)'}")

    raw = src.fetch_raw(base_url, spec)   # fetcher открывается/закрывается сам
    if raw.get("error"):
        print(f"  ❌ [{spec.key}] XHR: {src.mask_url_secrets(str(raw['error']))}")
        return [], True, None

    try:
        parsed = src.parse_payload(raw.get("body"), spec)
    except ValueError as e:
        print(f"  ❌ [{spec.key}] ответ XHR не разобран: {e}")
        return [], True, None

    items = parsed.get("items") or []
    total = parsed.get("total")
    print(f"  ✅ [{spec.key}] XHR: записей {len(items)}"
          + (f" из {total}" if total else ""))
    incomplete = bool(total and len(items) < total)
    return items, incomplete, total


def collect_source_browser(spec, session, token, params, collected):
    """Сбор источника через Playwright.

    Если concurrency > 1 — параллельный async-обход; Qrator-челлендж
    проходится один раз, cookie общая. При concurrency == 1 — sync-обход
    одной вкладкой.
    """
    if browser_fetch is None:
        print(f"  ❌ [{spec.key}] fetch_mode=browser, но browser_fetch.py "
              f"не найден или Playwright не установлен.")
        return [], True, None

    try:
        base_url = spec.resolved_url(params)
    except ValueError as e:
        print(f"  ❌ [{spec.key}] {e}")
        return [], True, None

    concurrency = concurrency_slots(spec)
    mode = "видимое окно" if not spec.browser_headless else "headless"
    print(f"  🌐 [{spec.key}] браузер ({mode}), параллельность {concurrency}")
    logging.info("[%s] browser mode: %s, concurrency=%d",
                 spec.key, src.mask_url_secrets(base_url), concurrency)

    has_async = bool(getattr(browser_fetch, "_PW_ASYNC_AVAILABLE", False))
    has_async_fetcher = hasattr(browser_fetch, "AsyncBrowserFetcher")

    if concurrency <= 1 or not (has_async and has_async_fetcher):
        if not (has_async and has_async_fetcher):
            print(f"  ℹ️ [{spec.key}] async Playwright недоступен — "
                  f"обход пойдёт по одной странице (sync). Для параллельного "
                  f"обхода добавьте AsyncBrowserFetcher в browser_fetch.py.")
        return _collect_source_browser_sync(spec, base_url)

    try:
        rows, incomplete, total = asyncio.run(
            _fetch_pages_browser_async(spec, base_url, concurrency=concurrency))
    except Exception as e:  # noqa: BLE001
        print(f"  ❌ [{spec.key}] async-обход упал: {type(e).__name__}: {e}")
        logging.exception("[%s] async browser error", spec.key)
        return [], True, None

    print(f"  ✅ [{spec.key}] всего собрано: {len(rows)}"
          + (f" из {total}" if total else ""))
    return rows, incomplete, total
