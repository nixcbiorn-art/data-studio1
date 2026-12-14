"""Каждый маршрут, который зовёт экран «Лаборатория», должен существовать.

JS и Python живут в разных файлах, и опечатка в имени маршрута (`api("link_chek")`)
видна только в браузере: панель молча показывает ошибку. Здесь она видна в
тесте — берём все вызовы из `lab.html` и просим общий диспетчер их обслужить.

Отдельно проверяется, что у каждой вкладки есть свой блок `RENDER.<вкладка>`:
место-заглушку в разметке легко оставить недописанным.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from redcat.data import studio_store as store
from redcat.web import web_alerts, web_data, web_handler, web_routes_lab

PAGE = (Path(web_handler.__file__).parent / "static" / "lab.html")


class _Route(web_handler.Handler):
    """Заглушка HTTP-слоя: ловим payload или текст ошибки и статус."""

    def __init__(self):
        self.payload = None
        self.error = None
        self.status = None

    def _send(self, obj, status=200, *a, **kw):
        self.payload = obj
        self.status = status

    def _error(self, message, status=400):
        self.error = message
        self.status = status


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Никто из вызовов не должен задевать настоящие базы репозитория."""
    studio = tmp_path / "studio.db"
    store.init(studio)
    data = tmp_path / "redcat_data.db"
    data.write_bytes(b"")
    stats = tmp_path / "run_stats.db"
    for module in (web_routes_lab, web_data):
        for attr, value in (("STUDIO_DB", studio), ("DATA_DB", data),
                            ("EXTERNAL_DB", tmp_path / "external.db"),
                            ("STATS_DB", stats)):
            if hasattr(module, attr):
                monkeypatch.setattr(module, attr, value)
    monkeypatch.setattr(web_routes_lab, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(web_routes_lab, "BACKUP_TARGETS",
                        {"redcat_data": data, "studio": studio})
    monkeypatch.setattr(web_alerts, "STATE_FILE", tmp_path / "alert_state.json")
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: data)
    return studio


def _calls(text: str):
    """(verb, route) для каждого `api("…")` / `post("…")` на экране."""
    seen, out = set(), []
    for verb, route in re.findall(r'\b(api|post)\("([a-z_][a-z0-9_]*)"', text):
        if (verb, route) not in seen:
            seen.add((verb, route))
            out.append((verb, route))
    return out


def test_page_exists_and_is_served_from_static(tmp_path, sandbox):
    assert PAGE.is_file(), "экран лаборатории должен лежать в static/"
    text = PAGE.read_text(encoding="utf-8")
    assert "RENDER.queries" in text


def test_every_called_route_is_served(sandbox):
    text = PAGE.read_text(encoding="utf-8")
    calls = _calls(text)
    # пустой разбор = тест ничего не проверяет; пусть падает сразу
    assert len(calls) >= 20, calls
    unknown = []
    for verb, route in calls:
        r = _Route()
        if verb == "api":
            r._api_get(route, {})
        else:
            r._api_post(route, {})
        # «маршрут существует» = диспетчер не ответил «Неизвестный маршрут».
        # Валидационное 400 на пустом теле — это тоже обслуженный маршрут.
        if r.error and "Неизвестный маршрут" in r.error:
            unknown.append(f"{verb}(\"{route}\") → {r.error}")
    assert not unknown, "экран зовёт маршруты, которых нет:\n" + "\n".join(unknown)


def test_page_does_not_call_the_api_it_renders_nothing_for(sandbox):
    """Пусть список останется читаемым: ни одного вызова с опечаткой в суффиксе."""
    text = PAGE.read_text(encoding="utf-8")
    routes = {route for _, route in _calls(text)}
    for wrong in ("link_checkw", "saved_queris", "backup_list2", "alerts_status2"):
        assert wrong not in routes


def test_every_tab_has_a_render_block():
    text = PAGE.read_text(encoding="utf-8")
    tabs_block = re.search(r"const TABS = \[(.*?)\];", text, re.S)
    assert tabs_block, "список вкладок не найден"
    keys = re.findall(r'\["([a-z]+)",', tabs_block.group(1))
    assert keys, "вкладки не распознаны"
    missing = [k for k in keys
               if not re.search(r"RENDER\.%s\s*=\s*async function" % k, text)]
    assert not missing, f"у вкладок нет блока: {missing}"
    # заглушка «дописать потом» не должна остаться в файле
    assert "@@" not in text


def test_the_handler_calls_only_methods_it_still_has():
    """Комментарий секции, поставленный на одну строку с `def`, съедает метод.

    Это не выдумка: за прогон так терялись `_find` и `_analytics` — файл
    оставался валидным Python, а маршрут исчезал. Проверка дешёвая: собрать
    все `self._…()` обращения маршрутизатора и спросить у настоящего класса,
    живы ли они.
    """
    src = Path(web_routes_lab.__file__).read_text(encoding="utf-8")
    called = set(re.findall(r"self\.(_[a-z][a-z0-9_]*)\(", src))
    assert len(called) >= 10, called
    missing = sorted(name for name in called
                     if not hasattr(web_handler.Handler, name))
    assert not missing, f"методы исчезли из класса: {missing}"


def test_nav_links_to_the_page_and_page_loads_nav():
    static = PAGE.parent
    nav = (static / "_nav.js").read_text(encoding="utf-8")
    assert "/lab.html" in nav, "общая навигация не знает про экран лаборатории"
    text = PAGE.read_text(encoding="utf-8")
    assert '<script src="/_nav.js">' in text, "страница не подключает общую навигацию"
