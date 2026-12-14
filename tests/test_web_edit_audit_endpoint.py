"""Ревизия правок обязана быть доступна из web, а не только из консоли.

Модуль `redcat.data.edit_audit` умеет отвечать, сколько локальных правок после
пересбора никуда не ложатся и почему. До этой правки ответ можно было получить
только запустив `python -m redcat.tools.audit_edits` — то есть тем, кто работает
в консоли. У пользователя web-студии, который правки и делает, способа проверить
их живость не было: «список правок» (/api/edits) показывает все, в том числе
мёртвые, и не объясняет, что их накладывать не на что.

Маршрут `/api/edit_audit[?source=<таблица>]` отдаёт то же самое, что консоль:
счётчики, плоские строки проблем и готовый человеческий текст.
"""
import sqlite3

import pytest

from redcat.data import studio_store as store
from redcat.web import web_routes_get
from redcat.web.web_routes_get import GetRoutes

TABLES_SQL = """
CREATE TABLE apartments (id INTEGER PRIMARY KEY, name TEXT, price TEXT);
CREATE TABLE offices (id INTEGER PRIMARY KEY, name TEXT);
INSERT INTO apartments (id, name, price) VALUES (1, 'А101', '100'), (2, 'А102', '200');
INSERT INTO offices (id, name) VALUES (7, 'О1');
"""


class _Harness(GetRoutes):
    """Тот же код маршрута, только вывод перехвачен вместо HTTP-ответа."""

    def __init__(self):
        self.payload = None
        self.error = None

    def _send(self, body, *args, **kwargs):
        self.payload = body
        return body

    def _error(self, exc, *args, **kwargs):
        self.error = str(exc)
        return None


@pytest.fixture()
def app(tmp_path, monkeypatch):
    studio = tmp_path / "studio.db"
    store.init(studio)
    data = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(data)
    conn.executescript(TABLES_SQL)
    conn.commit()
    conn.close()
    monkeypatch.setattr(web_routes_get, "STUDIO_DB", str(studio))
    monkeypatch.setattr(web_routes_get, "DATA_DB", str(data))
    return _Harness(), studio, data


def test_endpoint_reports_stale_edit(app):
    h, studio, _data = app
    store.set_edit(studio, "apartments", 999, "price", "500")   # такой записи нет
    h._api_get("edit_audit", {})
    assert h.payload is not None, (
        f"маршрут /api/edit_audit не зарегистрирован: {h.error}")
    assert h.payload["problem_edits"] == 1, h.payload
    assert "нет такой записи" in h.payload["report"], h.payload


def test_endpoint_counts_live_edits_as_ok(app):
    h, studio, _data = app
    store.set_edit(studio, "apartments", 1, "price", "99")
    h._api_get("edit_audit", {})
    assert h.payload["total"] == 1
    assert h.payload["ok"] == 1, h.payload
    assert h.payload["problems"] == []


def test_endpoint_filters_by_source(app):
    """?source= ограничивает ревизию одной таблицей — как /api/edits."""
    h, studio, _data = app
    store.set_edit(studio, "apartments", 1, "price", "99")
    store.set_edit(studio, "offices", 404, "name", "нет такой")
    h._api_get("edit_audit", {"source": ["apartments"]})
    assert h.payload["total"] == 1, h.payload
    assert h.payload["ok"] == 1, h.payload


def test_endpoint_gives_plain_rows_for_a_table(app):
    h, studio, _data = app
    store.set_edit(studio, "offices", 404, "name", "Х")
    h._api_get("edit_audit", {})
    rows = h.payload["rows"]
    assert len(rows) == 1, rows
    assert rows[0]["источник"] == "offices", rows
    assert "нет такой записи" in rows[0]["причина"], rows


def test_endpoint_names_the_reason_when_data_is_missing(app, tmp_path,
                                                       monkeypatch):
    """Пустой ответ без причины — это обман: путь к базе могут не найти."""
    h, _studio, _data = app
    monkeypatch.setattr(web_routes_get, "DATA_DB", str(tmp_path / "нет.db"))
    store.set_edit(_studio, "apartments", 1, "price", "99")
    h._api_get("edit_audit", {})
    assert h.payload is not None
    assert "не найден" in h.payload["reason"], h.payload
    assert "не выполнена" in h.payload["report"], h.payload
