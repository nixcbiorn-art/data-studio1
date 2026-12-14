"""Здоровье фидов не имеет права выдумывать источники и молчать «всё чисто».

`redcat.quality.feed_health` считает источник по любой колонке истории вида
`<ключ>_count`. В истории запусков есть и СЛУЖЕБНЫЕ колонки с тем же
окончанием: `primary_count` (объём главного источника прогона) и
`sources_count` (сколько источников участвовало). Детектор превращал их в
источники «primary» и «sources» и потом честно выдавал по ним вердикт —
«ЗАМОРОЖЕН»/«ПРОПАЛ» там, где источника нет вовсе. Ложная тревога в инструменте,
по которому идут разбираться с поставщиком фида, стоит дороже, чем пропуск.

Второй дефект: `format_report([])` отвечал «замечаний нет». Пустой список —
это «проверять было нечего» (нет источников в конфигурации, история пуста,
фильтр ничего не оставил), а не «все фиды здоровы».
"""
from types import SimpleNamespace

from redcat.quality.feed_health import (STATE_FROZEN, STATE_MISSING,
                                        STATE_OK, check, format_report)


def _run(**kw):
    base = {"run_id": 1, "changes_total": 5, "sources_count": 1,
            "primary_source": "apartments", "primary_count": 100,
            "apartments_count": 100}
    base.update(kw)
    return base


SPECS = {"apartments": SimpleNamespace(key="apartments", external=True)}


def test_service_columns_are_not_sources():
    """primary_count / sources_count — метрики прогона, не фиды."""
    states = check([_run(), _run(), _run()], external_only=True, specs=SPECS,
                   missing_runs=2, frozen_runs=2)
    found = {s["source"] for s in states}
    assert "primary" not in found, f"выдуманный источник: {sorted(found)}"
    assert "sources" not in found, f"выдуманный источник: {sorted(found)}"
    assert found == {"apartments"}, sorted(found)


def test_real_source_still_detected_as_missing():
    """Черный список служебных колонок не должен лечить и настоящие фиды."""
    hist = [_run(apartments_count=100), _run(apartments_count=120),
            _run(apartments_count=None), _run(apartments_count=None)]
    states = check(hist, external_only=True, specs=SPECS,
                   missing_runs=2, frozen_runs=3)
    by = {s["source"]: s for s in states}
    assert by["apartments"]["state"] == STATE_MISSING, states


def test_unknown_feed_is_still_reported():
    """Источник без спеки — тоже источник: его отсутствие видно отчётливо."""
    hist = [_run(etalon_count=50), _run(etalon_count=60),
            _run(etalon_count=None), _run(etalon_count=None)]
    states = check(hist, external_only=True, specs=SPECS,
                   missing_runs=2, frozen_runs=3)
    by = {s["source"]: s for s in states}
    assert by.get("etalon", {}).get("state") == STATE_MISSING, states


def test_empty_check_names_the_reason():
    """Ни одного источника — это не «замечаний нет»."""
    text = format_report([])
    assert "нечего" in text.lower() or "не провер" in text.lower(), text
    assert "замечаний нет" not in text, text


def test_clean_report_still_says_no_complaints():
    states = [{"source": "apartments", "state": STATE_OK, "detail": "",
               "last_count": 10, "tail_missing": 0}]
    assert "замечаний нет" in format_report(states)
