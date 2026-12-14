"""Async-обход браузера: сбой одной страницы не имеет права топить весь прогон.

В `_fetch_pages_browser_async` у `_segment` нет попытки на страницу: исключение
от Playwright/Qrator вылетает через `asyncio.as_completed` наружу, и вызывающий
`collect_source_browser` возвращает `[], True, None` — то есть тысячи уже
накопленных записей выбрасываются. Второй дефект: страница, ответившая `None`,
молча пропускается (`offset += spec.page_size`), и прогон при этом может быть
помечен полным, потому что `incomplete` считается только по доле записей.
"""
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import asyncio
import pytest

from redcat.collection import scrape_browser as B


def _spec(page_size=10):
    return SimpleNamespace(key="тест", page_number_param="offset",
                           page_size_param="limit", page_size=page_size,
                           data_path=["data", "items"], id_field="id",
                           total_path=["data", "meta", "total"],
                           browser_headless=True, browser_wait_for=None,
                           browser_wait_ms=0)


class _Fetcher:
    """Фид с управляемыми сбоями: raise на одних offset, None на других."""

    def __init__(self, total, raise_at=(), none_at=()):
        self.total = total
        self.raise_at = set(raise_at)
        self.none_at = set(none_at)
        self.calls = []

    async def fetch_json(self, url, wait_for=None, wait_ms=0):
        q = parse_qs(urlsplit(url).query)
        offset = int((q.get("offset") or ["0"])[0])
        limit = int((q.get("limit") or ["10"])[0])
        self.calls.append(offset)
        if offset in self.raise_at:
            raise RuntimeError("челлендж Qrator")
        if offset in self.none_at:
            return None
        end = min(offset + limit, self.total)
        return {"data": {"items": [{"id": i} for i in range(offset, end)],
                         "meta": {"total": self.total}}}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture()
def fake_async_browser(monkeypatch):
    def install(fetcher):
        monkeypatch.setattr(B, "browser_fetch", SimpleNamespace(
            _PW_ASYNC_AVAILABLE=True,
            AsyncBrowserFetcher=lambda key, headless=True: fetcher))
        return fetcher
    return install


def test_clean_run_is_complete(fake_async_browser):
    fake = fake_async_browser(_Fetcher(100))
    rows, incomplete, total = asyncio.run(B._fetch_pages_browser_async(
        _spec(), "https://x/api?limit=10&offset=", concurrency=2))
    assert total == 100 and len(rows) == 100
    assert incomplete is False
    assert len(fake.calls) == 10


def test_page_exception_keeps_collected_rows(fake_async_browser):
    """Исключение на одной странице: накопленное остаётся, прогон помечен неполным."""
    fake_async_browser(_Fetcher(100, raise_at={60}))
    rows, incomplete, total = asyncio.run(B._fetch_pages_browser_async(
        _spec(), "https://x/api?limit=10&offset=", concurrency=2))
    assert len(rows) >= 80, (
        "сбой страницы выбросил все собранные записи — потеря данных")
    assert incomplete is True


def test_none_page_marks_run_incomplete(fake_async_browser):
    """Пропущенная страница = дыра в данных, а не «полный прогон»."""
    fake_async_browser(_Fetcher(100, none_at={20}))
    rows, incomplete, total = asyncio.run(B._fetch_pages_browser_async(
        _spec(), "https://x/api?limit=10&offset=", concurrency=2))
    assert incomplete is True
    assert len(rows) < 100
