"""reg_preprocessors — препроцессоры ответов API (регистрируются в PREPROCESSORS)."""
from __future__ import annotations

import json



# ──────────────────────────────────────────────────────────────
#  ПРЕПРОЦЕССОРЫ ОТВЕТОВ
# ──────────────────────────────────────────────────────────────
PREPROCESSORS = {}


def register_preprocessor(name):
    def deco(fn):
        PREPROCESSORS[name] = fn
        return fn
    return deco


def _has_content(value):
    """Есть ли в поле медиа содержимое, а не только пустые вложенные объекты."""
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(_has_content(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_content(v) for v in value)
    return True


@register_preprocessor("hc_content_metrics")
def _hc_content_metrics(payload, split_value=None):
    """Добавляет ЖК `renders_count` — число изображений именно в `images[]`.

    Постраничный сбор передаёт `{"items": [...]}`, ветка дробления — сырой ответ
    с `data`, а карточка одного ЖК может прийти как `{"data": {...}}`. Во всех
    формах исходная запись копируется и ничего не теряет. Если `images` присутствует,
    пустой массив означает ноль рендеров даже при заполненной обложке `image`.
    В списке ЖК галереи нет: там метрика неизвестна (`None`, `known=0`). Обложка
    не является доказательством того, что во всей галерее ровно один рендер.
    """
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict) and isinstance(payload.get("items"), list):
        items = payload["items"]
    elif isinstance(payload, dict) and "data" in payload:
        data = payload.get("data")
        items = data if isinstance(data, list) else [data]
    elif isinstance(payload, dict):
        items = [payload]
    else:
        items = []
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        if "images" in item:
            images = item.get("images")
            row["renders_count"] = sum(
                1 for image in images if _has_content(image)
            ) if isinstance(images, (list, tuple)) else 0
            row["renders_count_known"] = 1
        else:
            row["renders_count"] = None
            row["renders_count_known"] = 0
        rows.append(row)
    return rows


@register_preprocessor("hc_apartments")
def _flatten_hc_apartments(payload, hc_id=None):
    """Разбирает ответ /housing_complexes/show-apartments-data/{hc_id}."""
    rows = []
    for estate in (payload or {}).get("estates") or []:
        common = {
            "hc_id": hc_id,
            "estate_id": estate.get("estate_id"),
            "dom_number": estate.get("dom_number"),
            "korpus_number": estate.get("korpus_number"),
            "stroenie_number": estate.get("stroenie_number"),
            "total_apartments_estate": estate.get("total_apartments"),
        }
        for apt in estate.get("apartments") or []:
            row = dict(common)
            row.update(apt)
            rows.append(row)
    return rows


@register_preprocessor("fsk_unique_projects")
def _fsk_unique_projects(payload, split_value=None):
    """Из ответа /api/v3/flats достаёт уникальные ЖК (по project.slug).

    /flats отдаёт поток лотов, в каждом — вложенный объект project.
    Нам нужен не поток лотов, а справочник ЖК: одна запись на slug.
    """
    seen = {}
    for item in (payload or {}).get("items") or []:
        proj = item.get("project") or {}
        slug = proj.get("slug")
        if slug and slug not in seen:
            seen[slug] = {
                "_id": proj.get("_id"),
                "slug": slug,
                "title": proj.get("title"),
                "complex_class": proj.get("complexClass"),
                "city": proj.get("city"),
            }
    return list(seen.values())


@register_preprocessor("a101_unique_projects")
def _a101_unique_projects(payload, split_value=None):
    """Из ответа a101 /api/flats/ достаёт уникальные ЖК по project_slug.

    Поле называется `results` (не `items`, как у ФСК), project_slug
    лежит на верхнем уровне каждой записи.
    """
    seen = {}
    items = (payload or {}).get("results") or (payload or {}).get("items") or []
    for item in items:
        slug = item.get("project_slug")
        if slug and slug not in seen:
            seen[slug] = {
                "slug": slug,
                "title": item.get("project") or slug,
                "commercial": item.get("project_commercial") or "",
            }
    return list(seen.values())


@register_preprocessor("osnova_flats")
def _osnova_flats(payload, project_id=None):
    """Разворачивает data.flats[] и обогащает именем ЖК."""
    # Ленивый кэш {id: name}, один раз за процесс
    if _osnova_flats._cache is None:
        try:
            import requests as _rq
            r = _rq.get(
                "https://gk-osnova.ru/api/building-objects/projects",
                headers={
                    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; "
                                   "x64) AppleWebKit/537.36 (KHTML, like "
                                   "Gecko) Chrome/122.0.0.0 Safari/537.36"),
                    "Accept": "application/json",
                    "Referer": "https://gk-osnova.ru/",
                },
                timeout=20)
            items = r.json().get("data") or []
            _osnova_flats._cache = {str(it.get("id")): it.get("name")
                                     for it in items if it.get("id") is not None}
        except Exception as _e:
            import logging as _log
            _log.warning("osnova_flats: не удалось загрузить справочник: %s", _e)
            _osnova_flats._cache = {}
    cache = _osnova_flats._cache

    pid = str(project_id) if project_id is not None else None
    pname = cache.get(pid)

    rows = []
    skipped_non_res = 0
    for f in ((payload or {}).get("data", {}) or {}).get("flats") or []:
        layout = f.get("layout") or {}
        # Пропускаем нежилые помещения (коммерция, кладовки и т.п.):
        # они не сопоставимы с Квартира/Апартамент/Таунхаус в Redcat
        # и только портят медиану площади.
        if layout.get("type") == "non-residential":
            skipped_non_res += 1
            continue
        row = dict(f)
        row["project_id"] = pid
        row["project_name"] = pname
        rows.append(row)
    if skipped_non_res:
        import logging as _log
        _log.info("osnova_flats: пропущено %d нежилых помещений", skipped_non_res)
    return rows


_osnova_flats._cache = None


@register_preprocessor("mr_flats")
def _mr_flats(payload, split_value=None):
    """item.price → item.discount.price, если скидка есть."""
    rows = []
    for item in (payload or {}).get("items") or []:
        row = dict(item)
        d = item.get("discount") or {}
        if d.get("price"):
            row["price"] = d["price"]
            row["price_base"] = item.get("price")
        if d.get("meter_price"):
            row["meter_price"] = d["meter_price"]
            row["meter_price_base"] = item.get("meter_price")
        rows.append(row)
    return rows


@register_preprocessor("extract_estates")
def _extract_estates(payload, hc_id=None):
    """show-apartments-data/{hc_id} → список корпусов ЖК."""
    rows = []
    for est in (payload or {}).get("estates") or []:
        rows.append({
            "estate_id": est.get("estate_id"),
            "housing_complex_id": hc_id,
            "dom_number": est.get("dom_number"),
            "korpus_number": est.get("korpus_number"),
            "stroenie_number": est.get("stroenie_number"),
            "address": est.get("address"),
            "total_apartments": est.get("total_apartments"),
            "floor_min": est.get("floor_number_min"),
            "floor_max": est.get("floor_number_max"),
            "delivery_date": est.get("delivery_date"),
            "delivery_date_formatted": est.get("delivery_date_formatted"),
        })
    return rows


@register_preprocessor("mr_object_card")
def _mr_object_card(payload, split_value=None):
    """Карточка лота MR Group: {"product": {...}} → [product].

    Эндпоинт /api/realty/objects/{code} отдаёт ОДИН объект по ключу
    product, а не список — без разворота в список парсер по data_path
    («product») не даст ни одной строки.
    """
    product = (payload or {}).get("product")
    return [product] if isinstance(product, dict) else []


@register_preprocessor("fast_apartments")
def _fast_apartments(payload, estate_id=None):
    """apartments/fast → список лотов + поле estate_id."""
    rows = []
    for it in (payload or {}).get("data") or []:
        row = dict(it)
        row["estate_id"] = estate_id
        rows.append(row)
    return rows


@register_preprocessor("fast_apartments_by_hc")
def _fast_apartments_by_hc(payload, split_value=None, hc_id=None):
    """apartments/fast шлюза кабинета → лоты + колонка-родитель housing_complex_id.

    Портал дробил ленту по `filter[estate_id]` (корпус), и `fast_apartments`
    клеймил строку этим `estate_id`. Шлюз в этом спеке дробится по ЖК:
    значением дробления стал UUID комплекса, и без отдельного preprocess он
    записался бы в `estate_id`, то есть колонка поменяла бы смысл молча. Здесь
    она остаётся пустой, а родитель ложится в `housing_complex_id`.

    Про корпус отдельно (проверено 20.10.2026 живым запросом): шлюз фильтр по
    корпусу понимает — `filter[estate_id]=<uuid>` отдаёт лоты корпуса, а
    выдуманный uuid даёт `total=0`, то есть фильтр не игнорируется. Дробить по
    корпусу смысла нет пока не нужен `estate_id` в данных: это ~4925 значений
    вместо 1367 при том же числе лотов.
    """
    value = hc_id if hc_id is not None else split_value
    rows = []
    for it in (payload or {}).get("data") or []:
        if not isinstance(it, dict):
            continue
        row = dict(it)
        row["housing_complex_id"] = value
        rows.append(row)
    return rows


@register_preprocessor("crm_counters_row")
def _crm_counters_row(payload, split_value=None):
    """CRM `/api/tasks/counters` → одна строка с первичным ключом.

    Ответ — словарь счётчиков (`{"mineOpen": 1, "role": 37, …}`), у него нет
    ни `id`, ни названия. Парсер `json_object` разворачивает его в одну
    запись, а здесь появляется константная колонка `id`: по `id_field`
    дедуплицируются строки и сравниваются снимки, так что без неё таблица
    осталась бы без ключа. Значение постоянное — в таблице всегда одна
    строка, а меняются только числа по ней.

    Вызывается из постраничного сбора, где `payload` — это
    `{"items": <уже извлечённые записи>}`, а не сырой ответ API.
    """
    rows = []
    for item in (payload or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        row.setdefault("id", "tasks_counters")
        rows.append(row)
    return rows


# ──────────────────────────────────────────────────────────────
#  ОБЗОР ЛЕНТЫ ПАРСИНГА CRM
# ──────────────────────────────────────────────────────────────
# Три массива отчёта /api/parsing/overview. Имя массива попадает в колонку
# overview_group, чтобы модули, комплексы и застройщики не смешивались в
# группировках отчётов.
OVERVIEW_GROUPS = ("modules", "complexes", "developers")
# Поля-массивы: SQLite не хранит списки, а потерять адреса фидов и текст
# падения нельзя.
OVERVIEW_LIST_FIELDS = ("sources", "tenants", "errors")


def _overview_text(value):
    """Список или объект ответа → одна текстовая колонка."""
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get("name") or item.get("message")
                               or item.get("title") or item.get("id")
                               or json.dumps(item, ensure_ascii=False)))
            elif item is not None:
                parts.append(str(item))
        return "; ".join(parts)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _overview_body(payload):
    """Достаёт словарь-отчёт из любой из двух форм payload.

    Препроцессор вызывают из двух мест с РАЗНЫМИ аргументами: постраничный
    сбор (scrape_pages) передаёт {"items": <то, что нашёл data_path>}, ветка
    дробления (scrape_split) — сырой ответ целиком. Понимаем обе, иначе на
    одном из путей источник молча собирал бы ноль строк.
    """
    def is_body(obj):
        return isinstance(obj, dict) and any(k in obj for k in OVERVIEW_GROUPS)

    if is_body(payload):
        return payload
    if isinstance(payload, dict):
        for obj in (payload.get("data"), payload):
            if is_body(obj):
                return obj
        items = payload.get("items")
        if isinstance(items, dict):
            items = [items]
        for item in items or []:
            if is_body(item):
                return item
    elif isinstance(payload, list):
        for item in payload:
            if is_body(item):
                return item
    return None


@register_preprocessor("crm_parsing_overview_rows")
def _crm_parsing_overview_rows(payload, split_value=None):
    """CRM /api/parsing/overview → плоские строки из трёх массивов отчёта.

    Ответ — не список, а отчёт: в data лежат modules (184), complexes (1 316)
    и developers (380) на срезе 21.10.2026 с одинаковым набором из 21 поля,
    рядом at и staleDays. Любой одиночный data_path утащил бы треть данных, и
    выглядело бы это как «модулей парсинга мало», а не как недособранный
    источник. Поэтому разбор здесь, а не в спеке.

    Три сущности едут в одну таблицу: различает их колонка level, и она уже
    есть в ответе (мы её не выдумываем).

    Первичного ключа в ответе нет — ставим level:key. Просто key не годится: у
    модуля это имя (a101), у комплекса и застройщика uuid; дедуп по одному key
    схлопнул бы одноимённые строки из разных групп.

    Метку времени отчёта (at) и порог устаревания (staleDays) кладём в каждую
    строку: без них таблица не отвечает на вопрос «свежее ли это», а заводить
    отдельную таблицу ради двух полей не нужно.
    """
    body = _overview_body(payload)
    if body is None:
        # Форма ответа изменилась (ручка однажды вернёт готовый список) —
        # отдаём записи как есть, добавив ключ, чтобы сбор не стал пустым.
        rows = []
        items = payload.get("items") if isinstance(payload, dict) else payload
        if isinstance(items, dict):
            items = [items]
        for item in items or []:
            if isinstance(item, dict):
                row = dict(item)
                row.setdefault("id", "%s:%s" % (
                    row.get("level") or row.get("overview_group") or "unknown",
                    row.get("key") or row.get("name") or ""))
                rows.append(row)
        return rows

    stamp = body.get("at")
    stale_days = body.get("staleDays")
    rows = []
    for group in OVERVIEW_GROUPS:
        for item in body.get(group) or []:
            if not isinstance(item, dict):
                continue
            row = dict(item)
            for field in OVERVIEW_LIST_FIELDS:
                if field in row:
                    row[field] = _overview_text(row[field])
            row["overview_group"] = group
            row["overviewAt"] = stamp
            row["staleDays"] = stale_days
            row["id"] = "%s:%s" % (row.get("level") or group[:-1],
                                   row.get("key") or row.get("name") or "")
            rows.append(row)
    return rows


# ──────────────────────────────────────────────────────────────
#  ССЫЛКИ-ИСТОЧНИКИ ИЗ ОТЧЁТА ПАРСИНГА
# ──────────────────────────────────────────────────────────────
def _overview_link_kind(url):
    """Формат ссылки по пути и запросу URL.

    Нужен, чтобы не гадать потом при разборе: 918 ссылок отчёта — корень
    сайта застройщика, 521 — страница объекта у агентства (HTML), и только
    ~535 машиночитаемые (фид Яндекса, XML-экспорт, JSON). Смешивать их в
    одной колонке «источник» нельзя: первые две группы невозможно собрать
    автоматом.
    """
    import urllib.parse
    try:
        parsed = urllib.parse.urlparse(str(url))
        path = (parsed.path or "").lower()
    except Exception:
        return "битый URL"
    text = (path + " " + (parsed.query or "")).lower()
    if "yandex" in text:
        return "фид Яндекса"
    if ".xml" in text or "xml" in path:
        return "XML-экспорт"
    if ".json" in text or "json" in path:
        return "JSON"
    if path in ("", "/"):
        return "корень сайта"
    if "/object/" in path or "/complex/" in path or "/project" in path:
        return "страница объекта"
    return "прочий путь"


def _overview_link_host(url):
    import urllib.parse
    try:
        return urllib.parse.urlparse(str(url)).netloc.lower()
    except Exception:
        return ""


@register_preprocessor("crm_parsing_overview_link_rows")
def _crm_parsing_overview_link_rows(payload, split_value=None):
    """CRM /api/parsing/overview → одна строка на одну ссылку из `sources`.

    В отчёте 2 914 ссылок (1 041 уникальных, 547 хостов на срезе
    21.10.2026), и лежат они внутри записей трёх массивов. В таблице-отчёте
    (`crm_parsing_overview`) они свёрнуты в одну текстовую колонку — из неё
    нельзя ни сгруппировать по хосту, ни понять, какой формат у конкретного
    источника. Здесь каждая ссылка едет отдельной строкой.

    Ключ — md5 от (группа, объект, ссылка), а не порядковый номер: порядок
    ссылок в ответе ничем не гарантирован, и номерной ключ превращал бы
    перестановку в «запись удалена + запись создана» при каждом прогоне.
    """
    import hashlib
    body = _overview_body(payload)
    if body is None:
        return []
    stamp = body.get("at")
    stale_days = body.get("staleDays")
    rows = []
    for group in OVERVIEW_GROUPS:
        for item in body.get(group) or []:
            if not isinstance(item, dict):
                continue
            links = item.get("sources") or []
            if isinstance(links, str):
                links = [links]
            level = str(item.get("level") or group[:-1])
            key = str(item.get("key") or "")
            for url in links:
                url = str(url or "").strip()
                if not url:
                    continue
                kind = _overview_link_kind(url)
                ident = "%s:%s:%s" % (group, key, url)
                rows.append({
                    "id": "%s:%s" % (level,
                                     hashlib.md5(ident.encode("utf-8")).hexdigest()[:16]),
                    "level": level,
                    "overview_group": group,
                    "key": key,
                    "name": item.get("name"),
                    "module": item.get("module"),
                    "developer": item.get("developer"),
                    "state": item.get("state"),
                    "stale": item.get("stale"),
                    "problems": item.get("problems"),
                    "errors": item.get("errors") if isinstance(item.get("errors"), str)
                              else _overview_text(item.get("errors")),
                    "lastRunAt": item.get("lastRunAt"),
                    "siteUrl": item.get("siteUrl"),
                    "link": url,
                    "link_host": _overview_link_host(url),
                    "link_kind": _overview_link_kind(url),
                    # Колонки-фильтры для дробления: механизм scrape_collect
                    # берёт из родителя ОДНО поле и молча пропускает пустые
                    # значения, поэтому «только фиды Яндекса» и « только
                    # XML-экспорты» задаются здесь, а не новой спекой на
                    # каждый формат.
                    "yandex_feed_url": (url if kind == "фид Яндекса" else ""),
                    "xml_export_url": (url if kind == "XML-экспорт" else ""),
                    "overviewAt": stamp,
                    "staleDays": stale_days,
                })
    return rows
