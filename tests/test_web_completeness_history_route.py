"""GET /api/completeness_history — динамика заполненности по запускам.

Ряд лежал в таблице, но ни один писатель его не наполнял и ни один читатель
не показывал. Здесь закреплено чтение: точки ряда, просевшие за последние
запуски поля, и честная причина, если базу истории открыть не удалось
(пустой график без причины выглядит как «всё стабильно»).
"""

from __future__ import annotations

import pytest

from redcat.quality import drift
from redcat.web import web_routes_get


class _Route(web_routes_get.GetRoutes):
    """Заглушка HTTP-слоя: ловим отправленный payload или текст ошибки."""

    def __init__(self):
        self.payload = None
        self.error = None

    def _send(self, obj, *a, **kw):
        self.payload = obj

    def _error(self, message, *a, **kw):
        self.error = message


@pytest.fixture(autouse=True)
def _clean_drift_errors():
    drift._READ_ERRORS.clear()
    yield
    drift._READ_ERRORS.clear()


def _get(monkeypatch, stats_db, table, **params):
    monkeypatch.setattr(web_routes_get, "STATS_DB", stats_db)
    route = _Route()
    query = {"table": [table]}
    query.update({k: [v] for k, v in params.items()})
    route._api_get("completeness_history", query)
    return route


def _prof(fill):
    return {"row_count": 10, "sampled": 10,
            "columns": {"price": {"fill_rate": fill, "unique": 5,
                                  "dominant_type": "number",
                                  "types": {"number": 5}}}}


def test_history_points_and_trend(monkeypatch, tmp_path):
    db = tmp_path / "run_stats.db"
    drift.save_completeness_history(db, "complexes", 1, "2026-10-16T10:00:00", _prof(95.0))
    drift.save_completeness_history(db, "complexes", 2, "2026-10-16T11:00:00", _prof(60.0))

    route = _get(monkeypatch, db, "complexes")
    assert route.error is None
    body = route.payload
    assert [p["run_id"] for p in body["points"]] == [1, 2]
    assert [t["field"] for t in body["trend"]["trend"]] == ["price"]
    assert body["source"] == "complexes"
    assert "reason" not in body


def test_empty_history_is_honest_emptiness(monkeypatch, tmp_path):
    db = tmp_path / "run_stats.db"
    drift.init_completeness_history(db)

    route = _get(monkeypatch, db, "complexes")
    assert route.payload["points"] == []
    # пустота называется словами: «ни одной точки» отличает «ещё не собирали»
    # от «нет такого источника» и от «не прочитали»
    assert "ни одной точки" in route.payload["reason"], route.payload


def test_broken_history_names_the_reason(monkeypatch, tmp_path):
    bad = tmp_path / "run_stats.db"
    bad.write_text("это не база данных", encoding="utf-8")

    route = _get(monkeypatch, bad, "complexes")
    assert route.payload["points"] == []
    assert "не читается" in route.payload["reason"]


def test_missing_source_is_a_clear_error(monkeypatch, tmp_path):
    route = _Route()
    monkeypatch.setattr(web_routes_get, "STATS_DB", tmp_path / "run_stats.db")
    route._api_get("completeness_history", {})
    assert "источник" in route.error.lower()


def test_limit_and_runs_are_validated(monkeypatch, tmp_path):
    db = tmp_path / "run_stats.db"
    for run_id in range(1, 6):
        drift.save_completeness_history(db, "complexes", run_id,
                                        f"2026-10-16T10:00:{run_id:02d}", _prof(70.0))

    route = _get(monkeypatch, db, "complexes", limit="3")
    assert [p["run_id"] for p in route.payload["points"]] == [3, 4, 5]

    junk = _get(monkeypatch, db, "complexes", limit="пол-лимита")
    assert "limit" in junk.error and junk.payload is None
