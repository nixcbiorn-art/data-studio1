"""Реестр инструментов не должен ссылаться на несуществующие скрипты.

Правило: кнопка либо рабочая, либо честно помечена как «нет в поставке» с
причиной. Мёртвые кнопки, найденные этим тестом, удалены из реестра, а не
оставлены «на авось»; если скрипт вернётся в поставку — тест его пропустит.
"""
from redcat.web import web_runners


def test_every_registry_script_exists_or_is_marked_unavailable():
    unavailable = [t["key"] for t in web_runners.tools_list()
                   if t["available"] is False]
    assert unavailable == [], f"кнопки без файла скрипта: {unavailable}"


def test_history_backfill_tool_is_registered_and_live():
    backfill = [t for t in web_runners.TOOLS if t["key"] == "history_backfill"]
    assert backfill, "историю заполненности нужно уметь начинать из интерфейса"
    item = next(t for t in web_runners.tools_list() if t["key"] == "history_backfill")
    assert item["available"] is True
