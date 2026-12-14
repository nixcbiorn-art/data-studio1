"""Синхронный браузерный обход: `max_pages` — это страницы, а не смещение.

В `_collect_source_browser_sync` шаг для offset-источников идёт на
`spec.page_size` (samolet: 36), а условие остановки сравнивает само смещение с
`max_pages=1000`. В результате обход останавливался на offset≈1000 — тысяча
записей из 5897, — и возвращал `incomplete=False`: прогон выглядел полным.
Тот же `return` ставит False и после ошибки браузера, и после «нет items» по
пути data_path.

Async-обход: таймаут `page.goto` на прогреве первой страницы (Qrator держит
ответ) раньше вылетал из `_fetch_pages_browser_async` наружу, и прогон
обнулялся — тысячи собранных записей выбрасывались. Теперь прогрев повторяется.
"""
import asyncio
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from redcat.collection import scrape_browser as B


def _spec(page_size=36, page_param="offset"):
    return SimpleNamespace(key="тест", page_number_param=page_param,
                           page_size_param="limit", page_size=page_size,
                           data_path=["data", "items"], id_field="id",
                           total_path=["data", "meta", "total"],
                           browser_headless=True, browser_wait_for=None,
                           browser_wait_ms=0)


class _FakeFetcher:
    """Кормит пагинируемый фид: страница = срез от total по offset или page."""

    def __init__(self, total, fail_after=None, no_items_after=None):
        self.total = total
        self.fail_after = fail_after
        self.no_items_after = no_items_after
        self.calls = []

    def fetch_json(self, url, wait_for=None, wait_ms=0):
        q = parse_qs(urlsplit(url).query)
        limit = int((q.get("limit") or ["36"])[0])
        if "offset" in q:
            start = int(q["offset"][0])
        else:
            start = (int((q.get("page") or ["1"])[0]) - 1) * limit
        self.calls.append(start)
        if self.fail_after is not None and start >= self.fail_after:
            raise RuntimeError("челлендж Qrator")
        if self.no_items_after is not None and start > self.no_items_after:
            return {"data": {}}
        end = None if self.total is None else min(start + limit, self.total)
        items = [{"id": i} for i in range(start, end if end is not None
                                          else start + limit)]
        return {"data": {"items": items, "meta": {"total": self.total}}}


class _FakeBrowserFetch:
    def __init__(self, fetcher):
        self.fetcher = fetcher

    def BrowserFetcher(self, key, headless=True):
        fetcher = self.fetcher

        class _Ctx:
            def __enter__(self):
                return fetcher

            def __exit__(self, *exc):
                return False

        return _Ctx()


@pytest.fixture()
def fake_browser(monkeypatch):
    def install(fetcher):
        monkeypatch.setattr(B, "browser_fetch", _FakeBrowserFetch(fetcher))
        return fetcher
    return install


URL = "https://samolet.ru/api/apartments?limit=36&offset="


def test_offset_source_is_not_cut_at_a_thousand_rows(fake_browser):
    """1500 записей при page_size 36 = 42 страницы; раньше бралось ~1000."""
    total = 1500
    fake = fake_browser(_FakeFetcher(total))
    rows, incomplete, got_total = B._collect_source_browser_sync(_spec(), URL)
    assert got_total == total
    assert len(rows) == total, (
        "обход оборван: max_pages сравнивается со смещением, а не с числом "
        "страниц — потеряно %d записей из %d" % (total - len(rows), total))
    assert incomplete is False
    assert len(fake.calls) < 1000, "страницы должны считаться, а не смещения"


def test_error_midway_is_reported_incomplete(fake_browser):
    """Ошиблась страница — прогон не может называться полным."""
    fake_browser(_FakeFetcher(10_000, fail_after=360))
    rows, incomplete, _ = B._collect_source_browser_sync(_spec(), URL)
    assert incomplete is True, "ошибка браузера скрыта за «полным» прогоном"
    assert rows, "накопленное нельзя выбрасывать"


def test_missing_items_marks_incomplete(fake_browser):
    fake_browser(_FakeFetcher(10_000, no_items_after=72))
    rows, incomplete, _ = B._collect_source_browser_sync(_spec(), URL)
    assert incomplete is True


def test_page_cap_reached_reports_incomplete(fake_browser):
    """Без total обход обязан остановиться по потолку страниц и сказать об этом."""
    fake_browser(_FakeFetcher(None))
    rows, incomplete, _ = B._collect_source_browser_sync(
        _spec(10), "https://samolet.ru/api/apartments?limit=10&offset=")
    assert incomplete is True, "упёрлись в потолок страниц, а прогон «полный»"
    assert len(rows) >= 100


def test_index_pages_source_still_walks_by_one(fake_browser):
    """Классика page=1,2,3 — шаг на 1, total собирается целиком."""
    total = 250
    fake = fake_browser(_FakeFetcher(total))
    rows, incomplete, _ = B._collect_source_browser_sync(
        _spec(50, page_param="page"), "https://api.example/objects?page=1&limit=50")
    assert incomplete is False
    assert len(rows) == total
    assert fake.calls[:3] == [0, 50, 100]


def test_two_empty_pages_end_the_feed_honestly(fake_browser):
    """Фид кончился: пустые страницы подряд — это полнота, а не потеря."""
    total = 40
    fake_browser(_FakeFetcher(total))
    rows, incomplete, _ = B._collect_source_browser_sync(_spec(36), URL)
    assert incomplete is False and len(rows) == total


# ──────────────────────────────────────────────────────────────
#  ASYNC-ОБХОД: прогрев первой страницы не должен топить прогон
# ──────────────────────────────────────────────────────────────
class _FakeAsyncFetcher:
    """Тот же пагинируемый фид, но async; умеет падать первые N вызовов."""

    def __init__(self, total, fail_first=0, fail_always=False):
        self.total = total
        self.fail_first = fail_first
        self.fail_always = fail_always
        self.calls = []

    async def fetch_json(self, url, wait_ms=0):
        if self.fail_always or self.fail_first > 0:
            self.fail_first -= 1
            raise TimeoutError("Page.goto: Timeout 30000ms exceeded")
        q = parse_qs(urlsplit(url).query)
        limit = int((q.get("limit") or ["36"])[0])
        start = int((q.get("offset") or ["0"])[0])
        self.calls.append(start)
        end = None if self.total is None else min(start + limit, self.total)
        items = [{"id": i} for i in range(start, end if end is not None
                                          else start + limit)]
        return {"data": {"items": items, "meta": {"total": self.total}}}


class _FakeAsyncBrowserFetch:
    """Замена модуля browser_fetch для async-пути (см. _FakeBrowserFetch)."""

    _PW_ASYNC_AVAILABLE = True

    def __init__(self, fetcher):
        self._fetcher = fetcher

    def AsyncBrowserFetcher(self, key, headless=True):
        fetcher = self._fetcher

        class _Ctx:
            async def __aenter__(self):
                return fetcher

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


@pytest.fixture()
def fake_async_browser(monkeypatch):
    def install(fetcher):
        monkeypatch.setattr(B, "browser_fetch",
                            _FakeAsyncBrowserFetch(fetcher))
        return fetcher
    return install


def test_async_warmup_timeout_does_not_discard_run(fake_async_browser):
    """Таймаут goto на прогреве раньше вылетал наружу и обнулял весь прогон."""
    total = 200
    fake_async_browser(_FakeAsyncFetcher(total, fail_first=1))
    rows, incomplete, got_total = asyncio.run(
        B._fetch_pages_browser_async(_spec(), URL, concurrency=2))
    assert got_total == total
    assert len(rows) == total, "повтор прогрева не сработал — записи потеряны"
    assert incomplete is False


def test_async_warmup_persistent_failure_is_honest(fake_async_browser):
    """Стойкий отказ прогрева = честный неполный прогон, а исключение."""
    fake = fake_async_browser(_FakeAsyncFetcher(200, fail_always=True))
    rows, incomplete, got_total = asyncio.run(
        B._fetch_pages_browser_async(_spec(), URL, concurrency=2))
    assert rows == []
    assert incomplete is True
    assert got_total is None
    assert len(fake.calls) == 0, "ни одна страница не должна быть запрошена"
