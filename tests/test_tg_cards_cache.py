"""Кнопки inline-списков: клик обязан показывать ту ЖК, под которой он стоит.

Дефект: `_build_inline_from_cards` перезаписывал один глобальный
`_CARDS_CACHE`, а в callback_data клал только индекс. После любой следующей
команды (/jc, /find, /filter) кнопки прежнего сообщения /top вели в чужие
карточки: клик по первой позиции топа показывал ЖК из последнего /jc —
молча и правдоподобно.

Транспорт подменён целиком (tg_api.requests): тесты обязаны быть офлайн.
"""
import pytest

from redcat.bot import tg_api, tg_callbacks, tg_ui


def _card(jc: str, dev: str) -> dict:
    return {"jc": jc, "dev": dev, "cls": "crit", "rows_rc": 10,
            "rows_src": 3, "dpct": "-12%", "diag": ["нет цен"],
            "metrics": []}


class _FakeResponse:
    status_code = 200
    text = '{"ok": true}'

    def json(self):
        return {"ok": True, "result": {"message_id": 1}}


class _NoNetwork:
    """Единственная точка выхода «в Telegram» для тестов: пишет вызовы в sink."""

    def __init__(self, sink):
        self._sink = sink

    def post(self, url, data=None, **kwargs):
        method = str(url).rsplit("/", 1)[-1]
        self._sink.append((method, dict(data or {})))
        return _FakeResponse()

    def get(self, url, **kwargs):
        raise AssertionError(f"тест не должен дёргать GET {url}")


@pytest.fixture
def sink(monkeypatch):
    calls = []
    monkeypatch.setattr(tg_api, "requests", _NoNetwork(calls))
    return calls


@pytest.fixture(autouse=True)
def clean_cache(monkeypatch):
    monkeypatch.setattr(tg_ui, "_CARDS_CACHE", [])
    monkeypatch.setattr(tg_ui, "_CARD_BATCHES", {}, raising=False)
    monkeypatch.setattr(tg_ui, "_CARD_BATCH_SEQ", 0, raising=False)


def _edits(calls):
    return [d.get("text") or "" for m, d in calls if m == "editMessageText"]


def _toasts(calls):
    return [d.get("text") or "" for m, d in calls if m == "answerCallbackQuery"]


def _click(data: str, calls):
    tg_callbacks.handle_callback("TOKEN", {
        "id": "cb-1", "data": data,
        "message": {"message_id": 9, "chat": {"id": 777}}})


def test_button_of_first_list_still_opens_its_own_card(sink):
    top = [_card("ЖК ПЕРВЫЙ", "Девелопер А"), _card("ЖК ВТОРОЙ", "Девелопер Б")]
    similar = [_card("ЖК ПОХОЖИЙ", "Девелопер В")]
    kb_top = tg_ui._build_inline_from_cards(top, max_buttons=5)
    tg_ui._build_inline_from_cards(similar, max_buttons=3)  # следующая команда

    _click(kb_top["inline_keyboard"][0][0]["callback_data"], sink)
    text = "\n".join(_edits(sink))
    assert text, "клик не открыл карточку"
    assert "ЖК ПЕРВЫЙ" in text
    assert "ЖК ПОХОЖИЙ" not in text, "кнопка топа показала чужой ЖК"


def test_each_list_keeps_its_own_buttons(sink):
    kb1 = tg_ui._build_inline_from_cards([_card("ЖК ОДИН", "Девелопер А")])
    kb2 = tg_ui._build_inline_from_cards([_card("ЖК ДВА", "Девелопер Б")])
    _click(kb1["inline_keyboard"][0][0]["callback_data"], sink)
    _click(kb2["inline_keyboard"][0][0]["callback_data"], sink)
    text = "\n".join(_edits(sink))
    assert "ЖК ОДИН" in text and "ЖК ДВА" in text


def test_callback_data_fits_telegram_limit(sink):
    cards = [_card(f"ЖК {i}", "Девелопер") for i in range(8)]
    kb = tg_ui._build_inline_from_cards(cards)
    for row in kb["inline_keyboard"]:
        assert len(row[0]["callback_data"].encode("utf-8")) <= 64


def test_button_from_lost_batch_says_stale(sink, monkeypatch):
    cards = [_card("ЖК ЖИВОЙ", "Девелопер А")]
    kb = tg_ui._build_inline_from_cards(cards)
    data = kb["inline_keyboard"][0][0]["callback_data"]
    # «перезапуск бота»: кэш карточек пуст
    monkeypatch.setattr(tg_ui, "_CARD_BATCHES", {})
    monkeypatch.setattr(tg_ui, "_CARDS_CACHE", [])
    _click(data, sink)
    assert _edits(sink) == []
    assert any("устарел" in t.lower() for t in _toasts(sink)), _toasts(sink)


def test_garbage_index_is_ignored(sink):
    tg_ui._build_inline_from_cards([_card("ЖК ОК", "Девелопер")])
    _click("jc:99:99", sink)
    _click("jc:abc", sink)
    assert _edits(sink) == []
