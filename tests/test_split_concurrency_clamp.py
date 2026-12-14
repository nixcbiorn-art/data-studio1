"""Параллельность из конфига источника обязана быть безопасным числом.

`asyncio.Semaphore(0)` не падает при создании — он навсегда блокирует каждый
`async with`. Источник с `"concurrency": 0` в JSON вешал весь прогон без единого
сообщения: ни таймаута, ни прогресса. Отрицательное значение бросало ValueError
посреди asyncio.run. Правое значение тоже стоит ограничить: 64 потока на один
хост = гарантированный бан, а не ускорение.
"""
import asyncio

import pytest
from types import SimpleNamespace

from redcat.collection.scrape_config import MAX_CONCURRENCY, concurrency_slots


@pytest.mark.parametrize("value,expected", [
    (0, 1), (-5, 1), (None, 1), ("", 1), ("4", 4), (3, 3),
    (1.0, 1), (2.7, 2), ("abc", 1), (10_000, MAX_CONCURRENCY),
])
def test_concurrency_slots_is_always_usable(value, expected):
    assert concurrency_slots(SimpleNamespace(concurrency=value)) == expected


def test_spec_without_concurrency_at_all_defaults_to_one():
    assert concurrency_slots(SimpleNamespace()) == 1


def test_zero_concurrency_does_not_hang_the_run():
    """Главное свойство: семафор от живёт, а не блокирует навсегда."""
    async def probe():
        sem = asyncio.Semaphore(concurrency_slots(SimpleNamespace(concurrency=0)))
        async with sem:
            return "прошли"
    assert asyncio.run(asyncio.wait_for(probe(), timeout=2)) == "прошли"


def test_negative_concurrency_does_not_raise():
    async def probe():
        sem = asyncio.Semaphore(concurrency_slots(SimpleNamespace(concurrency=-1)))
        async with sem:
            return "ок"
    assert asyncio.run(asyncio.wait_for(probe(), timeout=2)) == "ок"
