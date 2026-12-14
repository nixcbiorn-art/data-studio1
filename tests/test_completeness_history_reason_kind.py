# -*- coding: utf-8 -*-
"""`reason` в ряду заполненности обязан говорить, сбой это или честная пустота.

Маршрут подписывает пустой ряд тремя текстами: «не удалось прочитать»,
«ни одной точки ещё нет» и «источник не найден». Первый — сбой, два других —
норма. Если подписи лежат в одном поле без различия, интерфейс обязан придумать
тон сам: он выбрал «Историю заполненности не удалось прочитать: …» и врал
человеку с только что установленной студией, у которой запусков просто ещё не
было. Это ровно тот грех, который запрещает домкструд кода: «пусто» и
«сломано» не имеют права выглядеть одинаково — ни в обратную сторону, ни в эту.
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


class _R(web_routes_get.GetRoutes):
    def __init__(self):
        self.cap = None

    def _send(self, payload, *a, **kw):
        self.cap = ("ok", payload)
        return payload

    def _error(self, message, code=400, *a, **kw):
        self.cap = ("err", message)
        return message


def _call(monkeypatch, tmp_path, table, sources=()):
    monkeypatch.setattr(web_routes_get, "STATS_DB", _db(tmp_path, sources))
    r = _R()
    r._api_get("completeness_history", {"table": [table]})
    assert r.cap[0] == "ok", r.cap
    return r.cap[1]


def test_honest_empty_note_is_marked_not_broken(monkeypatch, tmp_path):
    """«Ни одной точки ещё нет» — это не сбой чтения и не имеет права им притворяться."""
    payload = _call(monkeypatch, tmp_path, "apartments")
    assert "ни одной точки" in payload["reason"]
    assert payload["reason_kind"] == "empty", payload


def test_unknown_source_is_marked_not_broken(monkeypatch, tmp_path):
    payload = _call(monkeypatch, tmp_path, "опечатка", sources=["apartments"])
    assert "не найден" in payload["reason"]
    assert payload["reason_kind"] == "empty", payload


def test_read_failure_is_marked_broken(monkeypatch, tmp_path):
    """Настоящий сбой обязан остаться подписан как сбой — иначе его не отличить.

    Битый файл, а не подставная функция: проверка на настоящем поведении
    `_read`, который и записывает причину в read_errors().
    """
    path = tmp_path / "run_stats.db"
    path.write_text("это не база данных", encoding="utf-8")
    monkeypatch.setattr(web_routes_get, "STATS_DB", str(path))
    r = _R()
    r._api_get("completeness_history", {"table": ["apartments"]})
    assert r.cap[0] == "ok", r.cap
    payload = r.cap[1]
    assert payload["reason_kind"] == "broken", payload
    assert "не читается" in payload["reason"], payload


def test_row_without_reason_needs_no_kind(monkeypatch, tmp_path):
    """Ряд с точками молчит совсем: поле reason_kind появляется только вместе с reason."""
    payload = _call(monkeypatch, tmp_path, "apartments", sources=["apartments"])
    assert "reason" not in payload and "reason_kind" not in payload
