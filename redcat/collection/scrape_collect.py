"""scrape_collect — сбор одного источника (выбор способа и обработка)."""
from __future__ import annotations

import asyncio
import logging
# Регистрируют fetch-стратегии "http" (sync+async) и "imap". Раньше их
# импортировал только redcat_scraper.py — сборщик-скрипт. Веб-сканер
# собирает в процессе студии, и без этих импортов любой http-источник
# падал «неизвестная стратегия скачивания «http»»: в реестре были только
# браузерные фетчеры. Импорт здесь, а не у вызывающего: collect_source не
# должен зависеть от того, какой скрипт его позвал.
from redcat.collection import scrape_http  # noqa: F401
from redcat.collection import scrape_imap  # noqa: F401
from redcat.collection.scrape_browser import _collect_source_browser_xhr, collect_source_browser
from redcat.collection.scrape_pages import fetch_pages
from redcat.collection.scrape_probe import probe_live_values
from redcat.collection.scrape_split import _get_field, fetch_split_async, preflight_check_split


def collect_source(spec, session, token, params, collected):
    """Собирает один источник целиком. Возвращает (сырые_записи, incomplete, total).

    Диспетчер:
      • fetch_mode="browser" — уходит в collect_source_browser (Playwright);
      • есть split_param и split_values_from — обходит по дроблению;
      • иначе — обычный HTTP GET с пагинацией.
    """
    if getattr(spec, "fetch_mode", "http") == "browser":
        if getattr(spec, "fetch_strategy", "") == "browser_xhr":
            return _collect_source_browser_xhr(spec, params)
        return collect_source_browser(spec, session, token, params, collected)

    # У источника, дробящегося по шаблону (mr_object: …/objects/{value}),
    # базовый url без значения не разрешается: resolved_url подставляет
    # только env-параметры и падает на {value}. Адрес собирается заново
    # на каждое значение из split_url_template (scrape_split), поэтому
    # здесь пустая строка, а не исключение на весь источник.
    split_by_template = (bool(spec.split_url_template)
                         and bool(spec.split_values_from))
    url = "" if split_by_template else spec.resolved_url(params)

    # Дробление запроса по значениям поля (обход лимита окна пагинации).
    if (spec.split_param or spec.split_url_template) and spec.split_values_from:
        parent = collected.get(spec.split_values_from) or []
        if not parent and not spec.split_values_extra:
            logging.error("[%s] источник-родитель '%s' пуст — пропуск.",
                          spec.key, spec.split_values_from)
            print(f"  ⚠️ [{spec.key}] нет данных родителя "
                  f"'{spec.split_values_from}' — пропускаем.")
            return [], True, None
        if not parent:
            # Родитель не собрался (упавший справочник регионов), но в
            # спеке есть статический список — идём по нему. Без этого
            # временный сбой справочника обнулял бы весь источник.
            logging.warning("[%s] родитель '%s' пуст — работаю по "
                            "split_values_extra (%d знач.)", spec.key,
                            spec.split_values_from,
                            len(spec.split_values_extra))
            print(f"  ⚠️ [{spec.key}] родителя '{spec.split_values_from}' "
                  f"нет — беру {len(spec.split_values_extra)} значений "
                  f"из статического списка спека.")

        values = {_get_field(r, spec.split_values_field) for r in parent
                  if _get_field(r, spec.split_values_field) is not None}
        # split_values_extra по конвенции проекта — строки (это требует
        # spec_validator.shape_errors), а значения из родителя приходят
        # числами. Без нормализации 20003956 и "20003956" дали бы ДВА
        # прохода по одному региону: лишние запросы и удвоенный total.
        # Первый встретившийся объект (значение родителя) и сохраняем.
        uniq = {}
        for v in list(values) + list(spec.split_values_extra or ()):
            uniq.setdefault(str(v), v)
        values = sorted(uniq.values(), key=str)
        # value -> строка родителя: из неё подставляются именованные
        # плейсхолдеры в split_url_template (см. scrape_split).
        value_rows = {}
        for r in parent:
            v = _get_field(r, spec.split_values_field)
            if v is not None:
                value_rows.setdefault(str(v), r)

        # Если URL для каждого значения собирается из шаблона
        # (split_url_template), то стандартные проверки неприменимы:
        # базовый spec.url у таких источников невалиден без id в path,
        # а split_param пустой. Пропускаем probe_total, probe_live_values
        # и preflight_check_split, идём сразу на сбор.
        if spec.split_url_template:
            print(f"  ℹ️ [{spec.key}] используется split_url_template — "
                  f"пробные запросы пропущены")
        else:
            # probe_total без фильтров для split-источника
            # даёт total по всей стране — вводит в заблуждение.
            # Настоящая сумма собирается в fetch_split_async.
            live = probe_live_values(url, session, spec, parent)
            sample = live[:3] or values[:min(5, len(values))]
            if live:
                print(f"  ℹ️ [{spec.key}] Проверочные значения: "
                      f"{', '.join(str(v) for v in live[:3])}")
            print(f"  🔎 [{spec.key}] Проверяю параметр дробления '{spec.split_param}' "
                  f"(несколько быстрых запросов)...")
            ok, diag = asyncio.run(preflight_check_split(url, sample, token, spec))
            if not ok:
                print(f"  ❌ [{spec.key}] Предпроверка '{spec.split_param}' не пройдена:")
                print(f"     {diag}")
                if spec.max_records:
                    print(f"  ↩️ [{spec.key}] Дробление недоступно — перехожу на срез: "
                          f"первые {spec.max_records} записей.")
                    logging.warning("[%s] дробление недоступно, собираю срез "
                                    "max_records=%s", spec.key, spec.max_records)
                    spec.collected_as_slice = True
                    return fetch_pages(url, session, spec, spec.key,
                                       treat_as_complete=False)
                print(f"  ⛔ Сбор источника '{spec.key}' остановлен.")
                logging.error("[%s] preflight провален:\n%s", spec.key, diag)
                return [], True, None
            if diag:
                print(f"  ✅ [{spec.key}] предпроверка пройдена — {diag}")

        # total — агрегированный заявленный total API (сумма по чанкам),
        # raw_sum — сумма СЫРЫХ записей (до препроцессора/дедупа).
        rows, inc, suspect, total, raw_sum = asyncio.run(
            fetch_split_async(url, values, token, spec, value_rows))

        # Дедуп по id_field здесь НЕ делаем: единый слой дедупликации —
        # scrape_dedup.dedup_rows после нормализации в redcat_scraper
        # (он работает на post-mapping колонках и выбирает «самую свежую»
        # строку). Ранний сырой дедуп на id_field часто попадал в
        # несуществующий ключ (no-op) и выбрасывал свежие строки.

        # Подозрительные значения (HTTP 5xx без данных): если агрегированный
        # total собран — пустые значения это реальные пустые ЖК, иначе
        # запуск помечаем неполным.
        if suspect:
            if total is not None and raw_sum >= total:
                pass
            else:
                inc = True

        # Контроль полноты для дробящихся источников — тем же механизмом,
        # что и для обычных (fetch_pages): сравниваем СЫРОЕ количество
        # с агрегированным заявленным total по чанкам. Как и в fetch_pages,
        # сравниваем сырое до препроцессора: препроцессор мог законно
        # отбросить часть записей (нежилые помещения), а API-total
        # считает именно сырые (включая копии по каналам).
        if total is not None and raw_sum < total:
            share = 100.0 * raw_sum / total
            print(f"  [{spec.key}] собрано {raw_sum} сырых из {total} "
                  f"по данным API ({share:.1f}%)")
            if share < 80:
                inc = True

        return rows, inc, total

    # Обычный HTTP GET с пагинацией.
    return fetch_pages(url, session, spec, spec.key)
