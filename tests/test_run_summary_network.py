"""Сводка по сети в конце прогона (redcat_scraper.network_summary).

Прогон мог упереться в 429, залить breaker'ы и притормозить по лимиту
частоты — и молча закончить «всё хорошо»: счётчики guard'а, breaker'ов и
хостовых бакетов существовали, но нигде не показывались. Теперь в конце есть
честный блок, собранный чистой функцией network_summary(guard_stats,
limiter_stats), и три метрики в истории запусков (network_metrics).

Тест офлайновый: никакие запросы не идут, состояния подставляются готовыми
снимками ровно той формы, которую отдают api_guard.blocked_count(),
scrape_guard.circuit_breaker_snapshot() и HostRateLimiters.snapshot().
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from redcat.collection import rate_limit
from redcat.collection.redcat_scraper import network_metrics, network_summary

CLEAN = {"blocked": 0, "breakers": {}}
CLEAN_LIMITS = {"api.rct24.ru": {"rate": 2.0, "burst": 2.0, "tokens": 2.0}}


def test_clean_run_is_not_alarmist():
    text = network_summary(CLEAN, CLEAN_LIMITS)
    assert "чисто" in text
    assert len(text.strip().splitlines()) == 1, "чистый прогон — одна короткая строка"
    for icon in ("🔴", "⛔", "🔌", "🚦"):
        assert icon not in text


def test_names_blocked_count_and_cooled_hosts():
    text = network_summary(
        {"blocked": 3,
         "breakers": {
             "etalon_apartments": {"state": "open", "open_remaining_sec": 120.0,
                                   "last_reason": "HTTP 429", "total_opens": 1,
                                   "consecutive_failures": 8, "cooldown_sec": 300,
                                   "failures_limit": 8, "half_open_probe_taken": False,
                                   "last_open_at": "2026-10-16T12:00:00"},
             "apartments": {"state": "closed", "open_remaining_sec": 0.0,
                           "last_reason": "", "total_opens": 0,
                           "consecutive_failures": 0, "cooldown_sec": 300,
                           "failures_limit": 8, "half_open_probe_taken": False,
                           "last_open_at": None},
         }},
        {"api.etalon-example.ru": {"rate": 0.5, "burst": 0.5, "tokens": 0.0},
         "api.rct24.ru": {"rate": 2.0, "burst": 2.0, "tokens": 2.0}},
    )
    assert "заблокировано: 3" in text
    assert "etalon_apartments" in text and "120" in text, "cooldown источника не назван"
    assert "api.etalon-example.ru" in text, "хост, упёршийся в лимит, не назван"
    assert "api.rct24.ru" not in text, "хост без ожидания врать не должен"
    # закрытый breaker без истории в отчёт не попадает
    assert text.count("apartments") == text.count("etalon_apartments"), \
        "чистый источник не должен выглядеть пострадавшим"


def test_matches_real_snapshot_shapes():
    """Формы снимков берём у настоящих механизмов — контракт не «на глаз»."""
    limiters = rate_limit.HostRateLimiters(default_rps=5.0)
    limiters.try_consume("https://api.example.ru/x", 5.0)
    limiters.on_rate_limit("https://api.example.ru/x", 7.0, 5.0)
    cb = rate_limit.CircuitBreaker(failures=1, cooldown_sec=300)
    cb.record_failure("HTTP 500")
    text = network_summary({"blocked": 1, "breakers": {"example": cb.state()}},
                           limiters.snapshot())
    assert "api.example.ru" in text and "example" in text and "заблокировано: 1" in text


def test_history_metrics_are_integers_without_count_suffix():
    m = network_metrics(
        {"blocked": 2, "breakers": {"etalon": {"state": "half_open",
                                               "open_remaining_sec": 0.0,
                                               "last_reason": "HTTP 429",
                                               "total_opens": 2}}},
        {"h1": {"rate": 1.0, "burst": 1.0, "tokens": 0.4},
         "h2": {"rate": 1.0, "burst": 1.0, "tokens": 1.0}})
    assert m == {"network_blocked": 2, "network_cooldown_sources": 1,
                 "network_breaker_opens": 2, "network_limited_hosts": 1}
    # feed_health принимает всякую колонку *_count за источник — не назовём так
    assert not any(k.endswith("_count") for k in m)
    assert all(isinstance(v, int) for v in m.values())


def test_metrics_clean_run_is_honest_zeroes():
    assert network_metrics(CLEAN, CLEAN_LIMITS) == {
        "network_blocked": 0, "network_cooldown_sources": 0,
        "network_breaker_opens": 0, "network_limited_hosts": 0}


def test_broken_snapshot_does_not_raise():
    """Поломанный/отсутствующий снимок не имеет права ронять итог прогона."""
    assert "чисто" in network_summary(None, None)
    assert "чисто" in network_summary({}, {})
    assert "заблокировано: 1" in network_summary(1, {})
