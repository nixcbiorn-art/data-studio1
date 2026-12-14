"""Дедупликация должна оставлять САМУЮ СВЕЖУЮ запись, а не «самую длинную строку».

Поле `last_update_date` в живых фидах бывает и ISO (`2026-02-01`), и
`ДД.ММ.ГГГГ` (`05.12.2025`). Лексикографическое сравнение таких значений
переворачивает смысл: "05.12.2025" > "01.02.2026", поэтому из дублей оставалась
самая старая версия, а свежие изменения поля терялись и в SQLite, и в
record_history (в дневном логе — сотни таких срабатываний за прогон).
"""
from redcat.collection.scrape_dedup import dedup_rows, _best_idx


class _Spec:
    id_field = "external_id"


def _rows(*pairs):
    return [{"external_id": k, "last_update_date": d, "v": d} for k, d in pairs]


def test_dotted_dates_keep_the_newer():
    rows = _rows(("77", "05.12.2025"), ("77", "01.02.2026"))
    kept, removed, _ = dedup_rows(rows, _Spec())
    assert removed == 1
    assert len(kept) == 1 and kept[0]["v"] == "01.02.2026", kept


def test_dotted_dates_with_time_and_day_order():
    rows = _rows(("1", "31.01.2026 18:40"), ("1", "01.02.2026 09:00"))
    kept, _, _ = dedup_rows(rows, _Spec())
    assert kept[0]["v"] == "01.02.2026 09:00"


def test_iso_order_survives():
    rows = _rows(("2", "2025-12-05"), ("2", "2026-01-02"))
    kept, _, _ = dedup_rows(rows, _Spec())
    assert kept[0]["v"] == "2026-01-02"


def test_mixed_formats_compare_as_dates_not_strings():
    """ISO «2026-…» строкой меньше «ДД.ММ.ГГГГ», но по времени — новее."""
    rows = _rows(("3", "05.12.2025"), ("3", "2026-01-02T10:20:30Z"))
    kept, _, _ = dedup_rows(rows, _Spec())
    assert kept[0]["v"] == "2026-01-02T10:20:30Z"


def test_epoch_seconds_and_milliseconds():
    rows = [{"external_id": "4", "updated_at": 1700000000},
            {"external_id": "4", "updated_at": 1760000000000}]
    kept, _, _ = dedup_rows(rows, _Spec())
    assert kept[0]["updated_at"] == 1760000000000


def test_unparseable_values_do_not_crash_and_keep_last():
    rows = _rows(("5", "не дата"), ("5", "тоже не дата"))
    kept, removed, _ = dedup_rows(rows, _Spec())
    assert removed == 1 and len(kept) == 1
    assert _best_idx(_rows(("6", ""), ("6", "x")), (0, 1)) == 1


def test_empty_date_loses_to_real_date():
    rows = _rows(("8", ""), ("8", "01.02.2026"))
    kept, _, _ = dedup_rows(rows, _Spec())
    assert kept[0]["v"] == "01.02.2026"


def test_no_ts_field_falls_back_to_last_in_feed():
    rows = [{"external_id": "9", "v": "первая"}, {"external_id": "9", "v": "вторая"}]
    kept, removed, _ = dedup_rows(rows, _Spec())
    assert removed == 1 and kept[0]["v"] == "вторая"
