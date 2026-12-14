"""Инструменты без файла скрипта не должны выглядеть живыми.

В реестре `TOOLS` семь кнопок ссылались на скрипты, которых в поставке нет
(они остались в исходном репозитории до раскладки по пакетам). Запуск такой
кнопки давал «Нет файла …», но список инструментов этого не показывал:
кнопка выглядела обычной, а причина появлялась только после нажатия. Здесь
проверяется, что `tools_list()` честно помечает такую кнопку и что запуск
называет причину.
"""
from redcat.web import web_runners


def _tool(script, key="t"):
    return {"key": key, "group": "Г", "title": "Название", "desc": "описание",
            "script": script, "args": [], "timeout": 5, "icon": "🔧"}


def test_missing_script_is_flagged_unavailable(monkeypatch):
    monkeypatch.setattr(web_runners, "TOOLS", [_tool("no_such_script.py")])
    item = web_runners.tools_list()[0]
    assert item["available"] is False
    assert "no_such_script.py" in item["reason"]


def test_existing_script_is_marked_available(monkeypatch):
    monkeypatch.setattr(web_runners, "TOOLS", [_tool("history_backfill.py")])
    item = web_runners.tools_list()[0]
    assert item["available"] is True


def test_start_of_missing_tool_names_the_reason(monkeypatch):
    monkeypatch.setattr(web_runners, "TOOLS", [_tool("no_such_script.py")])
    res = web_runners.TOOLS_RUNNER.start(web_runners.tools_list()[0])
    assert res["ok"] is False
    assert "no_such_script.py" in res["error"]
