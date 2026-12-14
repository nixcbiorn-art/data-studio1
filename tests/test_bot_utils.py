"""Тесты helper'ов Telegram-бота, добавленных в цикле правок 2026-10:

- tg_common.sanitize_exc_text — токен бота не должен попадать в логи;
- tg_api._split_text — разбивка длинного HTML не режет теги/сущности и
  не теряет содержимое (регрессия «хвост сообщения отклонялся Telegram»).
"""
from redcat.bot.tg_common import sanitize_exc_text
from redcat.bot.tg_api import _split_text

TOKEN = "123456789:AAExampleTokensexampleTokenseq12345"


def test_sanitize_exc_text_masks_bot_token():
    raw = (f"Max retries exceeded with url: /bot{TOKEN}/getUpdates "
           f"(Caused by NewConnectionError('api.telegram.org:443'))")
    out = sanitize_exc_text(raw)
    assert TOKEN not in out
    assert "bot***/" in out
    assert "getUpdates" in out  # текст для диагностики остаётся читаемым


def test_sanitize_exc_text_leaves_plain_text():
    assert sanitize_exc_text("Connection timeout") == "Connection timeout"


def test_split_short_text_single_chunk():
    assert _split_text("<b>привет</b>", 4096) == ["<b>привет</b>"]


def test_split_never_breaks_tags_or_content():
    body = "".join(f"<b>блок{i}</b> текст {i} &amp; дальше; " for i in range(600))
    chunks = _split_text(body, 1000)
    assert all(len(c) <= 1000 for c in chunks)
    # содержимое целиком сохранено (после снятия разметки сравниваем текст)
    import re
    joined = "".join(chunks)
    strip = lambda s: re.sub(r"<[^>]+>", "", s).replace("&amp;", "&")
    assert strip(joined) == strip(body)
    # каждый чанк — сбалансированный по b/pre HTML (ни один тег не разрезан)
    for c in chunks:
        for tag in ("b", "pre", "i", "code"):
            assert c.count(f"<{tag}>") == c.count(f"</{tag}>"), (tag, c[:80])


def test_split_survives_limit_boundary_entity():
    text = ("x" * 999) + "&amp;" + "y" * 100
    chunks = _split_text(text, 1000)
    assert "&amp;" in "".join(chunks)
    assert all("&am" not in c or "&amp;" in c for c in chunks)
