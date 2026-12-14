"""Ревизию правок нужно выгружать, а не только читать в браузере.

Смысл ревизии (redcat.data.edit_audit) — отдать тому, кто правит
первоисточник, список пожеланий, которые повисли в пустоту: запись сняли,
поле переименовали. Из web такой выгрузки не было: /api/export?what=edits
выдаёт ВСЕ правки подряд без причин, а разбираться с JSON в браузере
неудобно — правки отдают в таблицу.

Маршрут `/api/export?what=edit_audit` отдаёт CSV/XLSX-готовые строки:
источник, причина, запись, поля, сколько правок.
"""
import sqlite3

import pytest

from redcat.data import studio_store as store
from redcat.web import web_routes_export
from redcat.web.web_routes_export import ExportRoutes

TABLES_SQL = """
CREATE TABLE apartments (id INTEGER PRIMARY KEY, name TEXT, price TEXT);
CREATE TABLE offices (id INTEGER PRIMARY KEY, name TEXT);
INSERT INTO apartments (id, name, price) VALUES (1, 'А101', '100');
INSERT INTO offices (id, name) VALUES (7, 'О1');
"""


class _Harness(ExportRoutes):
    """Тот же код маршрута, только тело ответа перехватывается."""

    def __init__(self):
        self.body = None
        self.status = None
        self.ctype = None
        self.headers = None
        self.error = None

    def _send(self, payload, status=200, content_type="application/json",
              headers=None):
        self.body, self.status = payload, status
        self.ctype, self.headers = content_type, headers
        return payload

    def _error(self, exc, *args, **kwargs):
        self.error = str(exc)
        return None


def _one(params):
    def one(key, default=None):
        return params.get(key, [default])[0]
    return one


@pytest.fixture()
def app(tmp_path, monkeypatch):
    studio = tmp_path / "studio.db"
    store.init(studio)
    data = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(data)
    conn.executescript(TABLES_SQL)
    conn.commit()
    conn.close()
    monkeypatch.setattr(web_routes_export, "STUDIO_DB", str(studio))
    monkeypatch.setattr(web_routes_export, "DATA_DB", str(data))
    return _Harness(), studio


def test_edit_audit_exports_as_csv(app):
    h, studio = app
    store.set_edit(studio, "offices", 404, "name", "нет такой записи")
    store.set_edit(studio, "apartments", 1, "price", "99")      # живая
    h._export(_one({"what": ["edit_audit"], "format": ["csv"]}), {})
    assert h.body is not None, f"что-то edit_audit не выгружается: {h.error}"
    text = h.body.decode("utf-8-sig")
    assert "нет такой записи" in text, text
    assert "источник" in text.splitlines()[0], text
    # живая правка в список на разбор не попадает
    assert "А101" not in text, text


def test_edit_audit_export_respects_source_filter(app):
    h, studio = app
    store.set_edit(studio, "offices", 404, "name", "X")
    h._export(_one({"what": ["edit_audit"], "format": ["csv"],
                    "source": ["apartments"]}), {})
    text = h.body.decode("utf-8-sig")
    assert "offices" not in text, text


def test_edit_audit_export_as_json(app):
    import json
    h, studio = app
    store.set_edit(studio, "offices", 404, "name", "X")
    h._export(_one({"what": ["edit_audit"], "format": ["json"]}), {})
    rows = json.loads(h.body.decode("utf-8"))
    assert len(rows) == 1 and rows[0]["источник"] == "offices", rows


def test_export_filename_is_safe_for_the_header(app):
    """Имя файла уходит в Content-Disposition — его нельзя брать без фильтра."""
    h, _studio = app
    h._export(_one({"what": ["edit_audit"], "format": ["csv"],
                    "source": ['z"/evil.txt']}), {})
    disposition = (h.headers or {}).get("Content-Disposition", "")
    # кавычки вокруг имени легальны — проверять надо само имя
    assert "\r" not in disposition and "\n" not in disposition, disposition
    assert disposition.startswith("attachment; filename="), disposition
    inner = disposition.split('filename="', 1)[1].rsplit('"', 1)[0]
    assert '"' not in inner, inner
    assert "/" not in inner and "\\" not in inner, inner
