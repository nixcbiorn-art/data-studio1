"""Главный источник прогона не должен притворяться «квартирами».

run_stats.compute_generic_metrics писала в колонку apartments_count объём
ЛЮБОГО самого большого источника (primary = max(normalized, ...)). Прогон
`--only regulations` поднимал в «квартиры» договоры: график динамики,
дашборд и feed_health читали это как реальные лоты, и метрика врачала
несколько прогонов подряд.

Теперь apartments_count — только про таблицу apartments (или NULL, если её
в прогоне не собирали), а сам главный источник описан честными
primary_source/primary_count.
"""
import contextlib
import os
import sqlite3
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from redcat.data import run_stats
from redcat.quality import feed_health


class _Spec:
    """Минимальный порт источника: только те поля, что читает run_stats."""

    def __init__(self, key, numeric=(), groups=()):
        self.key = key
        self.numeric_fields = list(numeric)
        self.group_fields = list(groups)


def _compute(normalized, totals=None, primary=None):
    specs = {k: _Spec(k) for k in normalized}
    if primary is None:
        # ровно та же формула, что в redcat_scraper.main()
        primary = max(normalized, key=lambda k: len(normalized[k]))
    return run_stats.compute_generic_metrics(
        normalized=normalized, totals=totals or {}, changes=[],
        incomplete=False, primary=primary, primary_spec=specs[primary],
        all_specs=specs,
        started_at=datetime(2026, 10, 15, 10, 0),
        finished_at=datetime(2026, 10, 15, 10, 5),
    )


def test_regulations_only_run_does_not_report_apartments():
    """Договоры не должны становиться «квартирами» на графике."""
    m = _compute({"regulations": [{"id": i} for i in range(200)],
                  "housing_complexes": [{"id": i} for i in range(5)]})
    assert m.get("apartments_count") in (None, 0), (
        f"apartments_count={m.get('apartments_count')!r} — это договоры, а не квартиры")
    assert m["regulations_count"] == 200
    assert m["primary_source"] == "regulations"
    assert m["primary_count"] == 200


def test_apartments_run_reports_real_number():
    """Квартиры на месте — метрика обязана показать настоящее число."""
    m = _compute({"apartments": [{"id": i} for i in range(30)],
                  "housing_complexes": [{"id": i} for i in range(5)]})
    assert m["apartments_count"] == 30
    assert m["primary_source"] == "apartments"
    assert m["primary_count"] == 30


def test_apartments_count_survives_a_bigger_other_source():
    """Ловушка прежней реализации: apartments собран, но главный — другой."""
    m = _compute({"apartments": [{"id": i} for i in range(30)],
                  "regulations": [{"id": i} for i in range(100)]})
    assert m["apartments_count"] == 30, "объём договоров затёр квартиры"
    assert m["primary_source"] == "regulations"
    assert m["primary_count"] == 100


def test_absence_reason_is_recorded():
    """Пустая колонка должна быть объяснима самим рядом истории."""
    absent = _compute({"regulations": [{"id": i} for i in range(3)]})
    assert absent["run_has_apartments"] == 0
    assert absent["primary_source"] == "regulations"
    present = _compute({"apartments": [{"id": i} for i in range(2)]})
    assert present["run_has_apartments"] == 1


def test_new_columns_are_declared():
    """Мягкая миграция: новые метрики обязаны быть в схеме runs."""
    for col, ctype in (("primary_source", "TEXT"), ("primary_count", "INTEGER"),
                       ("run_has_apartments", "INTEGER")):
        assert run_stats.RUN_COLUMNS.get(col) == ctype


def test_history_roundtrip_keeps_old_readers_alive(tmp_path):
    """Старый читатель (feed_health, дашборд) обязан пережить новые ключи."""
    db = tmp_path / "run_stats.db"
    m1 = _compute({"apartments": [{"id": i} for i in range(7)]})
    run_stats.save_run(db, m1)
    m2 = _compute({"regulations": [{"id": i} for i in range(40)]})
    run_stats.save_run(db, m2)

    history = run_stats.load_history(db)
    assert [r["apartments_count"] for r in history] == [7, None]
    assert [r["primary_source"] for r in history] == ["apartments", "regulations"]

    # feed_health берёт источники из колонок *_count: проверка не падает и
    # не выдаёт состояния вне известного алфавита.
    states = feed_health.check(history, specs={})
    assert {s["state"] for s in states} <= {"ok", "missing", "frozen"}
    # дашборд рисует дельту по apartments_count: на пустом значении он обязан
    # молчать, а не показывать «−7».
    assert run_stats.format_delta(history, "apartments_count") == ""

    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
    assert {"primary_source", "primary_count", "run_has_apartments"} <= cols


def test_dashboard_survives_run_without_apartments(tmp_path):
    """HTML-дашборд — прежний читатель apartments_count: пустое место, не падение."""
    from redcat.reporting import report_html

    history = [dict(run_id=1, started_at="2026-10-15T10:00:00", apartments_count=7,
                    hc_count=3, changes_total=0, coverage_pct=100.0,
                    primary_source="apartments", primary_count=7),
               dict(run_id=2, started_at="2026-10-16T10:00:00", apartments_count=None,
                    hc_count=3, changes_total=0, coverage_pct=None,
                    primary_source="regulations", primary_count=40)]
    out = tmp_path / "dashboard.html"
    assert report_html.build_dashboard(history, out, [], {"total": 0, "counts": {},
                                                          "items": []}, {})
    text = out.read_text(encoding="utf-8")
    # KPI «Квартир собрано» обязан показать прочерк, а не 40 договоров
    assert '>Квартир собрано</span><span class="kv">—</span>' in text
    assert '>Квартир собрано</span><span class="kv">40</span>' not in text


def test_dotted_numeric_fields_do_not_break_history(tmp_path):
    """Фидовые поля `area.value` / `house.floors-total` — не SQL-имена.

    Боевой прогон 20 фидов падал в save_run: ALTER TABLE получал
    `feed_x_area.value_avg` и SQLite отвечал «near \".\": syntax error».
    Имя колонки обязано обезвреживаться, а значение — попадать под ним же.
    """
    spec = _Spec("feed_x",
                 numeric=("area.value", "house.floors-total"),
                 groups=("price.currency", "special-offers.discount-type"))
    rows = [{"area.value": 50.5, "house.floors-total": 10,
             "price.currency": "RUB",
             "special-offers.discount-type": "percent"}] * 3
    m = run_stats.compute_generic_metrics(
        normalized={"feed_x": rows}, totals={}, changes=[],
        incomplete=False, primary="feed_x", primary_spec=spec,
        all_specs={"feed_x": spec},
        started_at=datetime(2026, 10, 22, 10, 0),
        finished_at=datetime(2026, 10, 22, 10, 5),
    )
    produced = [c for c in m if c.startswith("feed_x_")]
    assert produced, "метрики источника потеряны"
    assert all("." not in c and "-" not in c for c in produced), produced
    assert run_stats.metric_name("area.value") == "area_value"
    assert run_stats.metric_name("house.floors-total") == "house_floors_total"

    db = tmp_path / "run_stats.db"
    run_id = run_stats.save_run(db, m)
    assert run_id
    history = run_stats.load_history(db)
    assert history and history[-1]["feed_x_count"] == 3
    assert history[-1]["feed_x_area_value_avg"] == 50.5


def test_schema_limit_skips_new_metrics_without_crash(tmp_path, monkeypatch):
    """Бюджет колонок: за пределом SQLite метрика пропускается, история жива."""
    monkeypatch.setattr(run_stats, "MAX_RUN_COLUMNS", 5)
    db = tmp_path / "run_stats.db"
    run_id = run_stats.save_run(db, {
        "started_at": "2026-10-22T10:00:00",
        "feed_x_count": 3,
        "feed_x_area_value_avg": 50.5,
    })
    assert run_id
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(runs)")]
    assert len(cols) <= 5, cols
    history = run_stats.load_history(db)
    assert history[-1]["started_at"] == "2026-10-22T10:00:00"
    assert "feed_x_count" not in history[-1]
