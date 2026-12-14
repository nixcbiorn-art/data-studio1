"""Проверка полноты обязана сверять ОБЪЁМ ПРОГОНА, а не только квартиры.

История запусков хранит честные колонки `primary_source` / `primary_count`
(главный источник прогона и сколько его записей собралось) и
`region_total_reported` — total, который объявил API этого же источника.
`apartments_count` теперь заполняется ТОЛЬКО когда квартиры в прогоне были.

Из-за этого прогон без квартир (например `--only regulations`) молча
проходил мимо проверки полноты: `collected = apartments_count` — None,
ветки `if`/`elif` не срабатывали, и в отчёте не было ни строчки про полноту.
Пользователь видел «проблем нет» там, где недобор мог быть в два раза.
"""
import pytest

from redcat.quality.crosschecks import _check_completeness


def _run(**kw):
    base = {"incomplete": 0, "region_total_reported": None,
            "apartments_count": None, "primary_source": None,
            "primary_count": None}
    base.update(kw)
    return base


def _issues(last_run):
    out = []
    _check_completeness(None, out, {}, {}, last_run)
    return [i for i in out if i["area"] == "полнота"]


def test_run_without_apartments_is_still_measured():
    """Прогон не про квартиры, а полнота обязана считаться по его источнику."""
    issues = _issues(_run(primary_source="regulations", primary_count=100,
                          region_total_reported=500))
    assert issues, "прогон с недобором не имеет права молчать"
    text = " ".join(f"{i['title']} {i['detail']}" for i in issues)
    assert "regulations" in text, f"не назван источник сверки: {text}"
    assert any(i["level"] == "critical" for i in issues)


def test_full_primary_run_reports_ok():
    issues = _issues(_run(primary_source="apartments", primary_count=500,
                          region_total_reported=500, apartments_count=500))
    assert issues and issues[0]["level"] == "info"
    assert "100" in issues[0]["title"]


def test_legacy_row_without_primary_columns_still_works():
    """Строки истории, записанные до новых колонок: apartment-сверка жива."""
    issues = _issues(_run(apartments_count=300, region_total_reported=500))
    assert any(i["level"] == "critical" for i in issues), issues


def test_unknown_reported_total_names_the_reason():
    issues = _issues(_run(primary_source="regulations", primary_count=100,
                          region_total_reported=None))
    assert any("неизвестно" in i["title"].lower() or "не с чем" in i["detail"].lower()
               for i in issues), issues


def test_empty_history_is_explained_not_silent():
    out = []
    _check_completeness(None, out, {}, {}, None)
    assert out and out[0]["level"] == "info", "пустая история — это причина, а не «всё чисто»"
