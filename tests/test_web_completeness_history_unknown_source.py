"""Пустой ряд заполненности обязан различать «истории нет» и «источника нет».

Нуль точек по опечатке в ключе источника выглядит ровно так же, как «запусков
ещё не было», — и человек год смотрит на пустой график, вместо того чтобы
увидеть «источник X в истории не найден». Поэтому у пустого результата две
честные подписи, а третья — «прочитать не удалось».
"""
import sqlite3

import pytest

from redcat.quality import drift
from redcat.web import web_routes_get


@pytest.fixture(autouse=True)
def _clear():
    drift._READ_ERRORS.clear()
    yield
    drift._READ_ERRORS.clear()


def _db(tmp_path, sources=()):
    path = tmp_path / "run_stats.db"
    drift.init_completeness_history(path)
    with sqlite3.connect(str(path)) as conn:
        for s in sources:
            conn.execute("INSERT INTO completeness_history "
                         "(source, run_id, ts, overall_pct, fields_total) "
                         "VALUES (?,?,?,?,?)", (s, 1, "2026-10-16T00:00:00", 50.0, 10))
        conn.commit()
    return str(path)


def _route(tmp_path, capsys, table):
    class _R(web_routes_get.GetRoutes):
        def __init__(self):
            self.cap = None

        def _send(self, payload, *a, **kw):
            self.cap = ("ok", payload)
            return payload

        def _error(self, message, code=400, *a, **kw):
            self.cap = ("err", message)
            return message
    r = _R()
    r._api_get("completeness_history", {"table": [table]})
    return r.cap


def test_history_row_count_zero_on_empty_history(tmp_path):
    assert drift.history_row_count(_db(tmp_path)) == 0


def test_history_row_count_counts_other_sources(tmp_path):
    assert drift.history_row_count(_db(tmp_path, ["apartments", "buildings"])) == 2


def test_history_row_count_names_unreadable(tmp_path):
    path = tmp_path / "junk.db"
    path.write_text("это не база данных", encoding="utf-8")
    assert drift.history_row_count(str(path)) is None
    assert "не читается" in drift.read_errors()["history_size"]


def test_unknown_source_is_named_not_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(web_routes_get, "STATS_DB", _db(tmp_path, ["apartments"]))
    kind, payload = _route(tmp_path, None, "opечатka")
    assert kind == "ok"
    assert payload["points"] == []
    assert "не найден" in payload["reason"], payload


def test_empty_history_says_no_runs_yet(monkeypatch, tmp_path):
    monkeypatch.setattr(web_routes_get, "STATS_DB", _db(tmp_path))
    kind, payload = _route(tmp_path, None, "apartments")
    assert kind == "ok"
    assert "ни одной точки" in payload["reason"], payload


def test_known_source_has_no_reason(monkeypatch, tmp_path):
    monkeypatch.setattr(web_routes_get, "STATS_DB", _db(tmp_path, ["apartments"]))
    kind, payload = _route(tmp_path, None, "apartments")
    assert kind == "ok"
    assert len(payload["points"]) == 1
    assert "reason" not in payload, payload
