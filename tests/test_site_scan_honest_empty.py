"""site_scan — честная причина пустого скана.

Продукт обещает «натравил сайт → получил список API». Если список пуст,
пользователь обязан понять, почему: сайт лежал, главная закрыта robots.txt
или адресов просто нет. `ok=True` при `collected=0` и пустом stopped_reason
выглядит как «всё хорошо», поэтому проверяем три офлайн-сценария на
инжектированном транспорте.
"""
import json

from redcat.discovery import discover


class _Resp:
    def __init__(self, status=404, content=b"", ctype="text/plain"):
        self.status_code = status
        self.content = content if isinstance(content, bytes) else \
            json.dumps(content, ensure_ascii=False).encode("utf-8")
        self.headers = {"Content-Type": ctype}


def test_dead_site_names_the_transport_error():
    def fetch(url, headers=None, timeout=None):
        raise TimeoutError("read timed out")

    res = discover("https://down.example", delay=0, wall_budget=30, fetch=fetch)
    assert res["ok"] is True
    assert res["collected"] == 0
    reason = res["stopped_reason"]
    assert reason, "пустой скан обязан назвать причину"
    assert "не ответил" in reason
    assert "TimeoutError" in reason, reason
    assert "через браузер" in reason        # подсказка, а не только констатация


def test_robots_only_site_explains_the_block():
    robots = b"User-agent: *\nDisallow: /\n"

    def fetch(url, headers=None, timeout=None):
        if url.endswith("/robots.txt"):
            return _Resp(200, robots, "text/plain")
        return _Resp(200, "<html><body>привет</body></html>".encode(), "text/html")

    res = discover("https://closed.example", delay=0, wall_budget=30, fetch=fetch)
    assert res["collected"] == 0
    assert "robots.txt" in res["stopped_reason"], res["stopped_reason"]


def test_empty_markup_without_errors_says_so():
    def fetch(url, headers=None, timeout=None):
        if url.endswith("/robots.txt"):
            return _Resp(404, b"no robots")
        return _Resp(200, "<html><body><p>только текст</p></body></html>".encode(),
                     "text/html")

    res = discover("https://quiet.example", delay=0, wall_budget=30, fetch=fetch)
    assert res["collected"] == 0
    assert res["stopped_reason"]
    assert "не обнаружено" in res["stopped_reason"], res["stopped_reason"]


def test_real_candidates_leave_reason_empty():
    feed = _Resp(200, {"data": [{"id": i, "title": f"t{i}", "price_rub": 1000 + i,
                                 "area_rub_m2": 40 + i, "rooms": 2}
                                for i in range(1, 7)]}, "application/json")

    def fetch(url, headers=None, timeout=None):
        if url.endswith("/robots.txt"):
            return _Resp(404, b"")
        if url.rstrip("/") == "https://live.example":
            return _Resp(200, '<html><a href="/api/feed">f</a></html>'.encode(), "text/html")
        if url.startswith("https://live.example/api"):
            return feed
        return _Resp(404, b"")

    res = discover("https://live.example", delay=0, wall_budget=60, fetch=fetch)
    assert res["collected"] > 0
    assert res["stopped_reason"] == ""
    assert res["criteria"]["accept_threshold"] > 0
    assert res["criteria"]["min_homogeneity"] > 0


def _mixed_page_feed(n=99):
    """Разноформенный список: меню + метки + справочник, а не однородная выдача."""
    out = []
    for i in range(n):
        if i % 3 == 1:
            out.append({"label": "Пункт", "value": i})
        elif i % 3 == 2:
            out.append({"meta_tags": {}, "slug": f"/s{i}", "name": f"с {i}"})
        else:
            out.append({"id": i, "name": f"меню {i}", "image": "/i.png",
                        "content": "…"})
    return out


def test_all_rejected_scan_sums_up_the_verdict():
    """«Ничего не принято» обязано объясняться одной строкой, а не 9 карточками."""
    def fetch(url, headers=None, timeout=None):
        if url.endswith("/robots.txt"):
            return _Resp(404, b"")
        if url.rstrip("/") == "https://spa.example":
            return _Resp(200, '<html><a href="/api/menu">m</a></html>'.encode(),
                         "text/html")
        if url.startswith("https://spa.example/api"):
            return _Resp(200, {"data": _mixed_page_feed()}, "application/json")
        return _Resp(404, b"")

    res = discover("https://spa.example", delay=0, wall_budget=60, fetch=fetch)
    assert res["collected"] > 0, res
    assert not res["accepted"]
    reason = res["stopped_reason"]
    assert "просмотрено 1 адрес," in reason, reason      # и числительное верно
    assert "разноформенные списки" in reason, reason
    assert "через браузер" in reason, reason
    assert res["rejected"][0]["homogeneity"] < 60, res["rejected"][0]


