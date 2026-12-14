"""Cron-расписание: разбор, ближайшие запуски, семантика «день/день недели»."""
from __future__ import annotations

from datetime import datetime

import pytest

from redcat.collection import cron_spec as c


def test_valid_specs_parse():
    assert c.validate("*/15 8-11 * * 1-5") is None
    assert c.validate("0 8 * * 1") is None
    assert c.validate("30 8 1,15 * *") is None
    assert c.validate("* * * * *") is None


def test_bad_specs_name_the_field():
    assert "5 полей" in c.validate("0 8 * *")
    assert "минута" in c.validate("70 * * * *")
    assert "перевёрнут" in c.validate("0 8 * * 5-1")
    assert "не разбирается" in c.validate("0 8 * * monday")
    assert "расписание пустое" in c.validate("   ")
    assert "шаг" in c.validate("0/0 * * * *")


def test_matches_only_the_right_minute():
    monday_830 = datetime(2026, 10, 19, 8, 30)
    assert c.matches("30 8 * * 1-5", monday_830) is True
    assert c.matches("30 8 * * 1-5", datetime(2026, 10, 19, 8, 31)) is False
    assert c.matches("30 8 * * 1-5", datetime(2026, 10, 18, 8, 30)) is False  # вс
    assert c.matches("30 8 * * 1-5", datetime(2026, 10, 19, 9, 30)) is False


def test_weekday_zero_is_sunday_like_seven():
    sunday = datetime(2026, 10, 18, 8, 30)
    assert c.matches("30 8 * * 0", sunday) is True
    assert c.matches("30 8 * * 7", sunday) is True
    assert c.matches("30 8 * * 0", datetime(2026, 10, 19, 8, 30)) is False


def test_dom_and_dow_are_or_when_both_limited():
    """Классическое поведение cron: «1-го числа ИЛИ в понедельник»."""
    first_of_month_monday_away = datetime(2026, 11, 1, 3, 0)   # вс, 1 ноября
    assert c.matches("0 3 1 * 3", first_of_month_monday_away) is True
    wednesday_not_first = datetime(2026, 11, 4, 3, 0)          # ср
    assert c.matches("0 3 1 * 3", wednesday_not_first) is True
    assert c.matches("0 3 1 * 3", datetime(2026, 11, 5, 3, 0)) is False  # чт, 5-е


def test_next_after_is_strictly_later_and_stable():
    base = datetime(2026, 10, 19, 8, 30)
    nxt = c.next_after("30 8 * * 1-5", base)
    assert nxt > base
    assert nxt == datetime(2026, 10, 20, 8, 30)   # следующий будний день
    # високосный случай: секунды не должны оставить «тот же запуск»
    assert c.next_after("* * * * *", base.replace(second=45)) == \
        datetime(2026, 10, 19, 8, 31)


def test_next_after_bails_out_on_impossible_date():
    assert c.next_after("0 0 30 2 *", datetime(2026, 10, 19),
                        horizon_minutes=60 * 24 * 400) is None


def test_describe_is_readable():
    text = c.describe("30 8 * * 1-5")
    assert "08:30" in text and "пн" in text and "пт" in text
    assert "не распознано" in c.describe("мусор")


def test_preview_returns_next_runs():
    res = c.preview("0 */6 * * *", datetime(2026, 10, 19, 7, 0), count=3)
    assert res["ok"] is True
    assert res["next"] == ["2026-10-19T12:00", "2026-10-19T18:00",
                           "2026-10-20T00:00"]


def test_preview_reports_broken_spec():
    res = c.preview("99 * * * *", datetime(2026, 10, 19))
    assert res["ok"] is False and res["reason_kind"] == "broken"


def test_is_due_catches_missed_window():
    """После рестарта пропущенное окно надо догнать, а не ждать сутки."""
    spec = "0 8 * * *"
    assert c.is_due(spec, datetime(2026, 10, 19, 7, 59),
                    datetime(2026, 10, 19, 8, 10)) is True
    assert c.is_due(spec, datetime(2026, 10, 19, 8, 5),
                    datetime(2026, 10, 19, 8, 10)) is False


def test_is_due_without_last_run_fires():
    assert c.is_due("0 8 * * *", None, datetime(2026, 10, 19, 9, 0)) is True


def test_matches_rejects_bad_spec_instead_of_guessing():
    with pytest.raises(ValueError):
        c.matches("не cron", datetime(2026, 10, 19))
