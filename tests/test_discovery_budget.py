"""site_scan.discover — бюджеты и вежливость, офлайн на фейковом транспорте.

Фейковый fetch считает каждый запрос. Проверяем три обещания продукта:
не больше max_probes запросов за данными, robots.txt Disallow не пробивается
вообще (ни одного запроса на запрещённый путь), чужой хост отклонён без
запроса. Плюс — что остановка по бюджету аккуратная: результат есть и
stopped_reason непустой.
"""
import json

from redcat.discovery import discover


class _Resp:
    def __init__(self, status=404, content=b"", ctype="text/plain"):
        self.status_code = status
        self.content = content if isinstance(content, bytes) else \
            json.dumps(content, ensure_ascii=False).encode("utf-8")
        self.headers = {"Content-Type": ctype}


def _flats(n=6, tag="a"):
    return [{"id": i, "name": f"{tag} {i}", "price_rub": 7_000_000 + i,
             "total_area": 40 + i, "rooms_count": 2,
             "housing_complex_name": "ЖК"} for i in range(1, n + 1)]


def _make_transport(links, feed_url="/api/ep0", disallow="/api/secret"):
    calls = []
    feed = _Resp(200, {"data": _flats(), "meta": {"total": 6}},
                 "application/json")
    robots = ("User-agent: *\n"
              f"Disallow: {disallow}\n").encode()
    html_items = "".join(f'<a href="{u}">u</a>' for u in links)
    page = _Resp(200, f"<html><body>{html_items}</body></html>".encode(),
                 "text/html")

    def fetch(url, headers=None, timeout=None):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return _Resp(200, robots)
        if url.rstrip("/") == "https://dev.example":
            return page
        if url.startswith("https://dev.example/api"):
            path = url.split("?")[0]
            if path.endswith(feed_url):
                return feed
            return _Resp(404, b"nope")
        return _Resp(404, b"not found")
    return fetch, calls


def test_max_probes_limit():
    links = [f"/api/ep{i}?x=1" for i in range(10)]
    links[0] = "/api/secret"
    fetch, calls = _make_transport(links, feed_url="/api/ep0")
    res = discover("https://dev.example", max_probes=3, delay=0, fetch=fetch,
                   wall_budget=60)
    endpoint_calls = [c for c in calls
                      if "/api/" in c and "robots" not in c]
    assert len(endpoint_calls) <= 3, endpoint_calls
    assert res["probed"] <= 3
    budget_rejects = [r for r in res["rejected"]
                      if any("бюджет" in x for x in r["reasons"])]
    assert budget_rejects, "кандидаты за лимитом обязаны получить причину"
    assert res["stopped_reason"]


def test_robots_disallow_never_fetched():
    links = ["/api/secret", "/api/ep0"]
    fetch, calls = _make_transport(links)
    res = discover("https://dev.example", delay=0, fetch=fetch, wall_budget=60)
    assert not [c for c in calls if "/api/secret" in c], \
        "запрещённый путь не должен получать ни одного запроса"
    entry = next(r for r in res["rejected"] if "/api/secret" in r["url"])
    assert any("robots" in x for x in entry["reasons"])
    # нормальный фид при этом принят — фильтр не сломан вместе с robots
    assert any(a["url"].startswith("https://dev.example/api/ep0")
               for a in res["accepted"])


def test_robots_wildcard_rules_respected():
    """Живые robots.txt пишут по Google/Яндекс-стилю: `/*?`, `/*.pdf`.
    Буквальный префикс такой запрет не ловит — значит, GET ушёл бы туда,
    где сайт просил не ходить."""
    links = ["/api/ep0?x=1", "/api/ep0", "/api/ep0.pdf"]
    fetch, calls = _make_transport(links, feed_url="/api/ep0", disallow="/*?")
    res = discover("https://dev.example", delay=0, fetch=fetch, wall_budget=60)
    assert not [c for c in calls if "?" in c], \
        "URL с query под wildcard-запретом не должен запрашиваться"
    assert any(any("robots" in x for x in r["reasons"])
               for r in res["rejected"] if "?" in r["url"])
    assert any(a["url"] == "https://dev.example/api/ep0" for a in res["accepted"])


def test_js_garbage_string_is_not_a_url():
    """Минифицированный JS выдаёт за «путь» кусок шаблонного выражения
    (на живом fsk.ru такая строка дошла до GET и получила 404). В URL таких
    символов не бывает — кандидат обязан отвалиться на сборе."""
    from redcat.discovery.site_scan import _looks_like_url

    junk = ("/),!(t.isPageOfComplex&&t.links.length>0)||t.isCommerce"
            "||t.isOnlyCommerce||t.isPromoPage||t.hideMenu?t._e():")
    assert not _looks_like_url(junk)
    assert not _looks_like_url("/api/flats\nnext line")   # перенос — не URL
    assert _looks_like_url("/api/flats/?limit=100&city=msk")
    assert _looks_like_url("/backend/api/v3/flats")
    assert _looks_like_url("/")


def test_js_garbage_string_is_not_probed():
    links = ["/api/ep0", "/),!(t.isCommerce&&t.links.length>0)||x"]
    fetch, calls = _make_transport(links)
    res = discover("https://dev.example", delay=0, fetch=fetch, wall_budget=60)
    assert not [c for c in calls if "isCommerce" in c or "%26%26" in c]
    assert not [r for r in res["rejected"] if "isCommerce" in r["url"]]


def test_embedded_page_json_is_judged_without_probe():
    """Встроенный в страницу __NEXT_DATA__ — это уже СКАЗАНО сайтом: его тело
    на руках с первого GET главной. Такой кандидат обязан получить вердикт
    по содержимому, а не отказ «бюджет исчерпан», и повторного запроса к
    главному URL быть не должно."""
    payload = {"props": {"pageProps": {"flats": _flats(8)}}}
    page = ('<html><head></head><body><script id="__NEXT_DATA__" type='
            '"application/json">' + json.dumps(payload, ensure_ascii=False) +
            '</script></body></html>')

    def fetch(url, headers=None, timeout=None):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return _Resp(200, b"User-agent: *\n")
        if url.rstrip("/") == "https://dev.example":
            return _Resp(200, page.encode(), "text/html")
        return _Resp(404, b"")

    calls = []
    res = discover("https://dev.example", delay=0, fetch=fetch, wall_budget=60)
    assert calls.count("https://dev.example/") <= 1
    embedded = [e for e in res["accepted"] + res["rejected"]
                if e["source"] == "embedded"]
    assert embedded, "embedded-кандидат должен дойти до вердикта"
    assert not any("бюджет" in r for r in embedded[0]["reasons"]), \
        embedded[0]["reasons"]
    assert embedded[0]["status"] == 200
    calls = []

    def fetch(url, headers=None, timeout=None):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return _Resp(200, b"User-agent: *\n")
        if url == "https://dev.example/":
            # content отдаём байтами, как настоящий requests: иначе _Resp
            # зацикливает строку через json.dumps и HTML превращается в JSON-
            # строку с экранированными кавычками.
            return _Resp(200, '<html><body><a href="https://evil.example'
                              '/api/data">x</a></body></html>'.encode(),
                         "text/html")
        return _Resp(404, b"")

    res = discover("https://dev.example/", delay=0, fetch=fetch,
                   wall_budget=60)
    assert not [c for c in calls if "evil.example" in c]
    entry = next(r for r in res["rejected"] if "evil.example" in r["url"])
    assert any("чужой хост" in x for x in entry["reasons"])


def test_api_subdomain_is_probed_not_rejected_as_foreign():
    """API на api.site.ru — тот же сайт. Раньше такой кандидат отсеивался
    ДО запроса как чужой, и правильный API не проверялся."""
    calls = []

    def fetch(url, headers=None, timeout=None):
        calls.append(url)
        if url.endswith("/robots.txt"):
            return _Resp(200, b"User-agent: *\n")
        if url.rstrip("/") == "https://dev.example":
            return _Resp(200, '<html><body><a href="https://api.dev.example'
                              '/api/ep0">x</a></body></html>'.encode(),
                         "text/html")
        if url.startswith("https://api.dev.example/api/ep0"):
            return _Resp(200, {"data": _flats(), "meta": {"total": 6}},
                         "application/json")
        return _Resp(404, b"")

    res = discover("https://dev.example/", delay=0, fetch=fetch,
                   wall_budget=60)
    assert any(c.startswith("https://api.dev.example/api/ep0") for c in calls), \
        calls
    assert any(a["url"].startswith("https://api.dev.example") for a in
               res["accepted"]), res["stopped_reason"]


def test_modern_api_paths_are_discovered():
    """ajax, graphql, wp-json и /v1 — такие же адреса API, как /api."""
    links = ["/ajax/flats.php?city=1", "/graphql", "/v1/flats",
             "/wp-json/wc/store/products", "/local/ajax/list.php",
             "/bitrix/services/main/ajax.php"]
    fetch, calls = _make_transport(links)
    discover("https://dev.example", delay=0, fetch=fetch, wall_budget=60)
    for needle in ("/ajax/flats.php", "/graphql", "/v1/flats",
                   "/wp-json/wc/store/products", "/local/ajax/list.php",
                   "/bitrix/services/main/ajax.php"):
        assert any(needle in c for c in calls), (needle, calls)


def test_probe_timeout_is_longer_than_page_timeout():
    """Большой фид не должен выглядеть мёртвым из-за таймаута главной."""
    from redcat.discovery.site_scan import _Budget, PROBE_TIMEOUT

    seen = []

    def fetch(url, headers=None, timeout=None):
        seen.append((url, timeout))
        return _Resp(200, {"data": _flats()})

    budget = _Budget(fetch, timeout=5, delay=0)
    budget.collect_get("https://dev.example/")
    budget.probe("https://dev.example/api/flats")
    assert seen[0][1] == 5
    assert seen[1][1] == PROBE_TIMEOUT > 5
