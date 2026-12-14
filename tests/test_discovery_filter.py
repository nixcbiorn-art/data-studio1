"""api_filter — фильтрация кандидатов по логике приложения, офлайн.

Сети нет: ответы кандидатов подставляем структурой data = {status,
content_type, bytes, json, text}, ровно той, что отдаёт site_scan._Budget.
Проверяем смысл фильтра: фид квартир принимается, мусор отклоняется с
непустой русской причиной, дубль формы ответа не плодит второй источник,
скор монотонно растёт с объёмом выборки и числом core-полей.
"""
import json

from redcat.discovery import api_filter


def _flats(n=6):
    return [{"id": i, "name": f"квартира {i}", "price_rub": 7_000_000 + i * 50_000,
             "total_area": 42.1 + i, "rooms_count": 2,
             "housing_complex_name": "ЖК Тестовый"} for i in range(1, n + 1)]


def _data(payload, status=200, ctype="application/json"):
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") \
        if not isinstance(payload, (bytes, bytearray)) else payload
    text = raw.decode("utf-8", errors="replace")
    parsed = payload if isinstance(payload, (dict, list)) else None
    return {"status": status, "content_type": ctype, "bytes": raw,
            "json": parsed, "text": text}


def _inspect(url, payload, **kw):
    cand = {"url": url, "source": "html_link"}
    return api_filter.inspect_candidate(cand, _data(payload), **kw)


_HAS_CYR = __import__("re").compile(r"[а-яёА-ЯЁ]")


# ──────────────────────────────────────────────────────────────
def test_flat_feed_accepted():
    entry = _inspect("https://dev.example/api/flats",
                     {"data": _flats(6), "meta": {"total": 6}})
    assert entry["verdict"] == "accept"
    assert entry["score"] >= api_filter.ACCEPT_THRESHOLD
    assert set(entry["core"]) & {"price", "area", "rooms", "complex"}


def test_filters_before_data_do_not_hide_listing():
    """У API фильтры и фасеты — тоже списки dict; «первый список» указывал
    на них, и рабочий эндпоинт выглядел источником без полей недвижимости."""
    payload = {
        "filters": [{"id": 1, "name": "Москва", "slug": "msk"},
                    {"id": 2, "name": "Санкт-Петербург", "slug": "spb"}],
        "meta": {"total": 20},
        "data": {"items": _flats(20),
                 "facets": [{"id": 9, "name": "ЖК Тестовый", "count": 20}]},
    }
    entry = _inspect("https://dev.example/api/flats", payload)
    assert entry["verdict"] == "accept", entry["reasons"]
    assert entry["records"] == 20
    assert entry["_ctx"]["draft"]["data_path"] == ["data", "items"]


def test_analytics_and_telemetry_rejected_without_data():
    # mc.yandex — чужой хост и метрика одновременно; data вообще не нужен:
    # отсев происходит ДО запроса, поэтому передаём None.
    entry = api_filter.inspect_candidate(
        {"url": "https://mc.yandex.ru/watch/12345", "source": "html_path"},
        None, host_ok=False)
    assert entry["verdict"] == "reject"
    assert any("аналитика" in r or "чужой" in r for r in entry["reasons"])

    entry2 = _inspect("https://dev.example/api/v1/metrics",
                      {"data": _flats(6)})
    assert entry2["verdict"] == "reject"
    assert any("телеметрия" in r or "служебн" in r for r in entry2["reasons"])


def test_auth_and_static_rejected():
    for url in ("https://dev.example/api/login",
                "https://dev.example/api/profile"):
        entry = api_filter.inspect_candidate({"url": url, "source": "x"}, None)
        assert entry["verdict"] == "reject"
        assert any("auth" in r or "личный" in r for r in entry["reasons"])
    entry = api_filter.inspect_candidate(
        {"url": "https://dev.example/api/pixel.png", "source": "x"}, None)
    assert any("статика" in r for r in entry["reasons"])


def test_json_without_list_rejected():
    entry = _inspect("https://dev.example/api/config",
                     {"meta": {"app": "singleton", "version": 3}})
    assert entry["verdict"] == "reject"
    assert any("не извлекается" in r for r in entry["reasons"])


def test_records_without_identity_and_core_rejected():
    # записи есть, но ни id, ни name, ни core-полей — сопоставлять нечем
    entry = _inspect("https://dev.example/api/x",
                     {"data": [{"qwerty1": 1, "qwerty2": "aa"}] * 5})
    assert entry["verdict"] == "reject"
    assert entry["reasons"]


def test_reasons_are_russian_and_nonempty():
    cases = [
        _inspect("https://dev.example/api/config", {"meta": {}}),
        _inspect("https://dev.example/api/ping", {"data": []}),
        api_filter.inspect_candidate(
            {"url": "https://other.example/api/flats", "source": "x"},
            None, host_ok=False),
    ]
    for entry in cases:
        assert entry["reasons"], entry
        assert any(_HAS_CYR.search(r) for r in entry["reasons"]), entry["reasons"]


def test_duplicate_same_shape_rejected():
    payload = {"data": _flats(6)}
    e1 = _inspect("https://dev.example/api/flats?page=1", payload)
    e2 = _inspect("https://dev.example/api/flats?page=2", payload)
    assert e1["verdict"] == e2["verdict"] == "accept"
    winners, dups = api_filter.dedupe([e1, e2])
    assert len(winners) == 1
    assert len(dups) == 1
    assert any("дубль формы ответа" in r for r in dups[0]["reasons"])
    api_filter.strip_ctx(winners + dups)
    assert all("_ctx" not in e for e in winners + dups)


def test_score_grows_with_records_and_core_fields():
    few = _inspect("https://dev.example/api/flats", {"data": _flats(4)})
    many = _inspect("https://dev.example/api/flats2", {"data": _flats(40)})
    assert many["score"] > few["score"]

    only_price = _inspect("https://dev.example/api/a", {"data": [
        {"id": i, "name": f"лот {i}", "price_rub": 5_000_000 + i}
        for i in range(1, 9)]})
    rich = _inspect("https://dev.example/api/b", {"data": _flats(8)})
    assert rich["score"] > only_price["score"]
    assert len(rich["core"]) > len(only_price["core"])


def test_rare_core_field_does_not_kill_rich_feed():
    """Один редкий необязательный признак — не повод штрафовать живой фид.

    Как у паркингов: цена/площадь/ЖК заполнены, срок сдачи есть у 2 % строк.
    Категория закрыта другим полем — источника это не портит.
    """
    flats = _flats(20)
    for f in flats[2:]:
        f["commission_date"] = ""       # date — core, но редкий
    entry = _inspect("https://dev.example/api/parking", {"data": flats})
    assert entry["verdict"] == "accept", entry["reasons"]
    assert not any("штраф" in r for r in entry["reasons"]), entry["reasons"]
    assert any("не считаем источник пустым" in r for r in entry["reasons"])


def test_thin_core_fill_penalized_when_nothing_replaces_it():
    flats = _flats(8)
    for f in flats[3:]:
        f["price_rub"] = ""            # цена есть меньше чем в половине строк
        f["total_area"] = ""
        f["rooms_count"] = ""
        f["housing_complex_name"] = ""
    entry = _inspect("https://dev.example/api/liquid", {"data": flats})
    assert any("штраф" in r for r in entry["reasons"]), entry["reasons"]


# ──────────────────────────── однородность формы ───────────────────────────
def test_heterogeneous_page_payload_rejected():
    """Служебный payload страницы (Nuxt/Next) — не выдача API.

    Там «записи» — меню, станции метро и пары label/value: их много, они
    разные, и ни один парсер по ним не работает.
    """
    payload = []
    for i in range(300):
        payload.append({"id": i, "name": f"пункт {i}", "image": "/i.png",
                        "content": "…"})
    for i in range(300):
        payload.append({"meta_tags": {}, "name": f"страница {i}",
                        "slug": f"/s{i}"})
    for i in range(200):
        payload.append({"label": "Всего", "value": i})
    body = ("<html><script type=\"application/json\" id=\"__NUXT_DATA__\">"
            + json.dumps(payload, ensure_ascii=False) + "</script></html>")
    entry = api_filter.inspect_candidate(
        {"url": "https://dev.example/parking?type=parking",
         "source": "html_embedded", "content": payload},
        _data(body.encode("utf-8"), ctype="text/html"))
    assert entry["verdict"] == "reject"
    assert any("разноформенные" in r for r in entry["reasons"]), entry["reasons"]
    assert any("payload страницы" in r for r in entry["reasons"])
    assert entry["homogeneity"] < 60
    # отказ обязан показывать, что записи БЫЛИ: иначе «0 записей» врёт
    assert entry["records"] == 800


def test_homogeneity_ignores_optional_fields():
    flats = _flats(20)
    for f in flats[10:]:
        f.pop("rooms_count", None)     # у части объектов признака просто нет
    entry = _inspect("https://dev.example/api/optional", {"data": flats})
    assert entry["verdict"] == "accept", entry["reasons"]
    assert entry["homogeneity"] == 100


def test_shape_homogeneity_measure():
    assert api_filter.shape_homogeneity(
        [{"a": 1, "b": 2}] * 5) == 1.0
    assert api_filter.shape_homogeneity(
        [{"a": 1, "b": 2}, {"a": 1}]) == 1.0        # подмножество — та же форма
    mixed = [{"a": 1}] * 40 + [{"z": i} for i in range(40)]
    assert api_filter.shape_homogeneity(mixed) < api_filter.MIN_HOMOGENEITY
    assert api_filter.shape_homogeneity([]) == 0.0


def test_optional_fields_do_not_make_feed_heterogeneous():
    """Живые Яндекс-фиды: точные наборы полей расходятся, ядро — общее.

    У a101/macrocrm/macroserver строгая мера давала 33–46 % (у каждой
    квартиры свой набор необязательных полей), и сканер отбраковывал фид,
    который собирается годами. Общее ядро при этом заполнено у всех.
    """
    families = ({"balcony": 1, "building-section": 2},
                {"studio": True, "renovation": "чистовая"},
                {"floor": 5, "window-view": "двор"})
    flats = []
    for i in range(120):
        rec = {"id": i, "price.value": 5_000_000 + i,
               "area.value": 40 + i, "rooms": 2, "building-name": "ЖК",
               "category": "квартира"}
        rec.update(families[i % 3])       # три несовместимых набора опций
        flats.append(rec)
    assert api_filter.shape_homogeneity(flats) == 1.0


def test_disjoint_clusters_not_rescued_by_core():
    """Меню + справочник + метки: у каждого кластера своя форма, общего ядра
    из нескольких полей нет — мягкая мера не должна их «примирить»."""
    payload = ([{"id": i, "name": f"пункт {i}", "image": "/i.png",
                 "content": "…"} for i in range(40)]
               + [{"meta_tags": {}, "name": f"страница {i}", "slug": f"/s{i}"}
                  for i in range(40)]
               + [{"label": "Всего", "value": i} for i in range(20)])
    assert api_filter.shape_homogeneity(payload) < api_filter.MIN_HOMOGENEITY


def test_yandex_xml_with_optional_tags_accepted():
    """Полный путь XML-фида: тег offer выбран верно, необязательные теги
    разные — это не повод отказывать источнику."""
    offers = []
    for i in range(1, 13):
        extra = ("<balcony>1</balcony><building-section>2</building-section>"
                 if i % 2 else
                 "<studio>true</studio><renovation>чистовая</renovation>")
        offers.append(
            f'<offer internal-id="o{i}"><category>квартира</category>'
            f'<price><value>{7_000_000 + i * 100_000}</value>'
            f'<currency>RUB</currency></price>'
            f'<area><value>{40 + i}</value><unit>кв.м</unit></area>'
            f'<rooms>2</rooms><building-name>ЖК Тест</building-name>'
            f'<floors-total>17</floors-total><floor>{i}</floor>'
            f'{extra}</offer>')
    xml = ('<?xml version="1.0" encoding="utf-8"?><realty-feed>'
           + "".join(offers) + '</realty-feed>')
    raw = xml.encode("utf-8")
    entry = api_filter.inspect_candidate(
        {"url": "https://dev.example/feed.xml", "source": "html_link"},
        _data(raw, ctype="application/xml"))
    assert entry["verdict"] == "accept", entry["reasons"]
    assert entry["homogeneity"] >= 60
    assert "price" in entry["core"] and "area" in entry["core"]


def test_same_site_and_allow_list():
    assert api_filter.same_site("https://www.mr-group.ru/api/x", "mr-group.ru")
    assert not api_filter.same_site("https://evil.ru/api/x", "mr-group.ru")
    assert api_filter.same_site("https://api.mr-group.ru/x", "mr-group.ru",
                                ("api.mr-group.ru",))
    # API на своём поддомене — свой хост, а не чужой; обратное неверно,
    # и «домен, кончающийся на site.ru», тоже не свой.
    assert api_filter.same_site("https://api.mr-group.ru/x", "mr-group.ru")
    assert not api_filter.same_site("https://mr-group.ru/x", "api.mr-group.ru")
    assert not api_filter.same_site("https://mr-group.ru.evil.com/x",
                                    "mr-group.ru")
    assert not api_filter.same_site("https://example.ru/x", "ru")


def test_challenge_detected():
    data = _data(b"<html><head><title>Just a moment...</title></head>"
                 b"<body>cf-chl</body></html>", status=200,
                 ctype="text/html")
    entry = api_filter.inspect_candidate(
        {"url": "https://dev.example/api/flats", "source": "x"}, data)
    assert entry["verdict"] == "reject"
    assert any("челлендж" in r for r in entry["reasons"])
