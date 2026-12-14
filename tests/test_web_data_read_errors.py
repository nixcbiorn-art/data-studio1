"""Пустой список ≠ «прочитать не удалось».

web_data отдаёт три списка из run_stats.db: историю запусков, список
аномалий и ряд значений одной записи. Все три раньше ловили
`except sqlite3.Error` и возвращали [] — то есть битый файл базы и
несуществующая история выглядели для интерфейса одинаково («данных нет»),
а пользователь спокойно продолжал думать, что прогонов не было.

Разделяем: «нет такой таблицы» — честная пустота; всё остальное (файл не
база, база залочена, диск отвалился) — сбой, который надо назвать через
read_errors() и показать в ответе API.
"""
from __future__ import annotations

import sqlite3

import pytest

from redcat.web import web_data


@pytest.fixture()
def stats_db(tmp_path, monkeypatch):
    """Подсовывает web_data свою базу статистики вместо настоящей."""
    path = tmp_path / "run_stats.db"
    monkeypatch.setattr(web_data, "STATS_DB", path)
    web_data._READ_ERRORS.clear()
    yield path
    web_data._READ_ERRORS.clear()


def _broken(path):
    """Файл есть, но это не база — sqlite откроет его и упадёт на чтении."""
    path.write_text("это не база данных, а текст", encoding="utf-8")
    return path


def test_missing_db_file_is_an_honest_empty(stats_db):
    assert web_data.runs_history() == []
    assert web_data.read_errors() == {}


def test_missing_table_is_an_honest_empty(stats_db):
    with sqlite3.connect(stats_db) as conn:
        conn.execute("CREATE TABLE other (x INTEGER)")
    assert web_data.runs_history() == []
    assert web_data.read_errors() == {}          # истории правда нет


def test_broken_db_file_is_named_not_presented_as_empty(stats_db):
    _broken(stats_db)
    assert web_data.runs_history() == []
    errors = web_data.read_errors()
    assert "runs_history" in errors, "сбой обязан быть назван"
    assert errors["runs_history"]


def test_anomalies_and_series_also_report_their_failure(stats_db):
    _broken(stats_db)
    assert web_data.anomalies_list() == []
    assert web_data.record_series("apartments", 1, "price") == []
    errors = web_data.read_errors()
    assert {"anomalies_list", "record_series"} <= set(errors)


def test_successful_read_clears_the_previous_reason(stats_db):
    _broken(stats_db)
    web_data.runs_history()
    assert "runs_history" in web_data.read_errors()
    stats_db.unlink()
    with sqlite3.connect(stats_db) as conn:
        conn.execute("CREATE TABLE runs (run_id INTEGER, ts TEXT)")
        conn.execute("INSERT INTO runs VALUES (1, '2026-10-16')")
    rows = web_data.runs_history()
    assert [r["run_id"] for r in rows] == [1]
    assert web_data.read_errors() == {}


def test_read_errors_returns_a_copy(stats_db):
    _broken(stats_db)
    web_data.runs_history()
    snap = web_data.read_errors()
    snap["runs_history"] = "подделка"
    snap["новая"] = "нет"
    assert web_data.read_errors()["runs_history"] != "подделка"
    assert "новая" not in web_data.read_errors()


def test_runs_endpoint_carries_the_reason(stats_db, monkeypatch):
    from redcat.web.web_routes_get import GetRoutes

    class _Harness(GetRoutes):
        def __init__(self):
            self.sent = None
            self.status = None

        def _send(self, payload, *a, **kw):
            self.sent = payload
            return payload

        def _error(self, code, message, *a, **kw):
            self.status = code
            raise AssertionError(f"ошибка {code}: {message}")

    _broken(stats_db)
    route = _Harness()
    route._api_get("runs", {})
    assert route.sent["runs"] == []
    assert route.sent.get("reason"), "API обязан передать причину сбоя"


def test_runs_meta_names_the_failure(stats_db):
    """Счётчик запусков в meta — тот же класс лжи: «0 запусков» при битой
    базе читается как «сбор не запускался»."""
    from redcat.web import web_routes_data

    _broken(stats_db)
    meta = web_routes_data._runs_meta()
    assert meta["runs"] == 0
    assert meta.get("runs_reason"), "meta обязан передать причину сбоя"


def test_runs_meta_has_no_reason_when_history_is_really_empty(stats_db):
    from redcat.web import web_routes_data

    with sqlite3.connect(stats_db) as conn:
        conn.execute("CREATE TABLE runs (run_id INTEGER, ts TEXT)")
        conn.execute("INSERT INTO runs VALUES (7, '2026-10-16')")
    meta = web_routes_data._runs_meta()
    assert meta["runs"] == 1
    assert "runs_reason" not in meta


def test_load_specs_failure_is_named(tmp_path, monkeypatch):
    """Каталог источников не разобрался — это сбой, а не «источников нет»."""
    from redcat.sources import registry

    def boom(_dir):
        raise RuntimeError("битый файл источника")

    monkeypatch.setattr(registry, "load_from_dir", boom)
    web_data._READ_ERRORS.clear()
    assert web_data.load_specs() == {}
    errors = web_data.read_errors()
    assert "load_specs" in errors
    assert "битый файл источника" in errors["load_specs"]
    web_data._READ_ERRORS.clear()


def test_load_specs_success_clears_the_reason(monkeypatch):
    from redcat.sources import registry

    web_data._READ_ERRORS["load_specs"] = "старая причина"
    monkeypatch.setattr(registry, "load_from_dir", lambda _dir: None)
    monkeypatch.setattr(registry, "all_sources", lambda: [])
    assert web_data.load_specs() == {}
    assert "load_specs" not in web_data.read_errors()


def test_record_series_endpoint_carries_the_reason(stats_db, monkeypatch):
    from redcat.web.web_routes_get import GetRoutes

    class _Harness(GetRoutes):
        def __init__(self):
            self.sent = None

        def _send(self, payload, *a, **kw):
            self.sent = payload
            return payload

    _broken(stats_db)
    route = _Harness()
    route._api_get("record_series",
                   {"source": ["apartments"], "id": ["1"], "field": ["price"]})
    assert route.sent["series"] == []
    assert route.sent.get("reason")
