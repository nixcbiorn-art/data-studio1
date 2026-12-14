"""Цикл long-polling (tg_bot.poll_loop): устойчивость и offset.

Дефекты, которые тут проверяются:
  • обновление без update_id (или с битым полем) роняло KeyError наружу:
    тело `while True` не защищено, и один такой апдейт убивал бота
    навсегда — никаких ошибок пользователю, просто тишина;
  • исключение внутри обработки апдейта (кроме handle_command/handle_callback,
    они обёрнуты) тоже вешало цикл;
  • tg_bot_state.json писался через write_text: обрыв посреди дампа →
    _load_state возвращает {"offset": 0} → после рестарта бот заново
    прогоняет ВСЁ накопившееся за сутки (повторные /run, /report, приглашения);
  • строковый/мусорный offset в состоянии = ValueError до входа в цикл.
"""
import json

import pytest
import requests

from redcat.bot import tg_bot, tg_common


class _Stop(Exception):
    """Сигнал fake-транспорту: батчи кончились, выходи из while True."""


class _Resp:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def json(self):
        return self._payload


class _FakeGetUpdates:
    """Замена requests.get: только закэшированные батчи, сети нет."""

    def __init__(self, batches):
        self.batches = list(batches)
        self.requests = []

    def __call__(self, url, params=None, timeout=None):
        self.requests.append(params or {})
        if not self.batches:
            raise _Stop("батчи кончились")
        item = self.batches.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, _Resp):
            return item          # нестандартный (не-словарный) ответ API
        return _Resp({"ok": True, "result": item})


@pytest.fixture
def loop(tmp_path, monkeypatch):
    monkeypatch.setattr(tg_common, "STATE", tmp_path / "tg_bot_state.json")
    monkeypatch.setattr(tg_bot, "STATE", tmp_path / "tg_bot_state.json")
    monkeypatch.setattr(tg_bot, "bot_users", None)
    monkeypatch.setattr(tg_bot, "log_startup_environment", lambda: None)
    monkeypatch.setattr(tg_bot.time, "sleep", lambda s: None)

    def fake_api_call(method, token, **payload):
        if method == "getMe":
            return {"ok": True, "result": {"username": "stub_bot"}}
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(tg_bot, "_api_call", fake_api_call)
    monkeypatch.setattr(tg_bot, "send_message",
                        lambda token, cid, text, **kw: True)
    handled = []
    monkeypatch.setattr(tg_bot, "handle_command",
                        lambda token, chat_id, text, role="viewer":
                        handled.append((chat_id, text)))
    callbacks = []
    monkeypatch.setattr(tg_bot, "handle_callback",
                        lambda token, cb: callbacks.append(cb))
    # сам transport-слой tg_api тоже не должен уйти в сеть
    monkeypatch.setattr("redcat.bot.tg_api._api_call", fake_api_call)
    return {"state": tmp_path / "tg_bot_state.json",
            "handled": handled, "callbacks": callbacks, "tmp": tmp_path}


def _run(monkeypatch, batches):
    fake = _FakeGetUpdates(batches)
    monkeypatch.setattr(requests, "get", fake)
    with pytest.raises(_Stop):
        tg_bot.poll_loop("TOKEN", {"777"})
    return fake


def test_update_without_id_does_not_kill_loop(loop, monkeypatch):
    good = {"update_id": 6,
            "message": {"chat": {"id": 777}, "text": "/ping"}}
    broken = {"message": {"chat": {"id": 777}, "text": "/status"}}  # нет id
    _run(monkeypatch, [[broken, good]])
    assert [t for _c, t in loop["handled"]] == ["/ping"], \
        "битый апдейт оборвал цикл — дальше сообщения не обрабатывались"


def test_handler_crash_does_not_kill_loop(loop, monkeypatch):
    def boom(token, chat_id, text, role="viewer"):
        if text == "/run":
            raise RuntimeError("упал обработчик")
        loop["handled"].append((chat_id, text))

    monkeypatch.setattr(tg_bot, "handle_command", boom)
    _run(monkeypatch, [[
        {"update_id": 10, "message": {"chat": {"id": 777}, "text": "/run"}},
        {"update_id": 11, "message": {"chat": {"id": 777}, "text": "/ping"}},
    ]])
    assert [t for _c, t in loop["handled"]] == ["/ping"]


def test_offset_saved_after_each_update(loop, monkeypatch):
    _run(monkeypatch, [[
        {"update_id": 41, "message": {"chat": {"id": 777}, "text": "/ping"}},
        {"update_id": 42, "message": {"chat": {"id": 777}, "text": "/ping"}},
    ]])
    assert json.loads(loop["state"].read_text(encoding="utf-8")) == {"offset": 43}
    assert tg_bot._load_state()["offset"] == 43
    left = sorted(p.name for p in loop["tmp"].iterdir()
                  if p.name.endswith(".tmp"))
    assert left == [], left


def test_torn_state_restores_offset_from_backup(loop, monkeypatch):
    assert tg_bot._save_state({"offset": 100}) is True
    assert tg_bot._save_state({"offset": 200}) is True
    loop["state"].write_text('{"offset": 2', encoding="utf-8")  # обрыв записи
    assert tg_bot._load_state()["offset"] == 100, \
        "offset потерян — бот начнёт с нуля и повторит все апдейты"
    fake = _FakeGetUpdates([])
    monkeypatch.setattr(requests, "get", fake)
    with pytest.raises(_Stop):
        tg_bot.poll_loop("TOKEN", {"777"})
    assert fake.requests[0]["offset"] == 100


def test_garbage_offset_does_not_crash_startup(loop, monkeypatch):
    loop["state"].write_text(json.dumps({"offset": "не число"}),
                             encoding="utf-8")
    fake = _FakeGetUpdates([[{"update_id": 3,
                              "message": {"chat": {"id": 777},
                                          "text": "/ping"}}]])
    monkeypatch.setattr(requests, "get", fake)
    with pytest.raises(_Stop):
        tg_bot.poll_loop("TOKEN", {"777"})
    assert [t for _c, t in loop["handled"]] == ["/ping"]


def test_transient_network_error_keeps_loop_running(loop, monkeypatch):
    _run(monkeypatch, [requests.RequestException("connection aborted"),
                       [{"update_id": 7,
                         "message": {"chat": {"id": 777}, "text": "/ping"}}]])
    assert [t for _c, t in loop["handled"]] == ["/ping"]


def test_non_dict_answer_does_not_kill_loop(loop, monkeypatch):
    # прокси/битый ответ: .get на списке падал с AttributeError
    fake = _FakeGetUpdates([_Resp(["не словарь"]),
                            [{"update_id": 8,
                              "message": {"chat": {"id": 777},
                                          "text": "/ping"}}]])
    monkeypatch.setattr(requests, "get", fake)
    with pytest.raises(_Stop):
        tg_bot.poll_loop("TOKEN", {"777"})
    assert [t for _c, t in loop["handled"]] == ["/ping"]
