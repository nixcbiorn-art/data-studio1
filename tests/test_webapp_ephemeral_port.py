"""Эфемерный порт = мёртвый сервер (дефект п.7).

`find_free_port` перебирает 8765…8789 и, если всё занято, возвращает 0 — «пусть
система сама выберет». `serve` после этого bind'ал ephemeral-порт, но
`allowed_hosts` и адрес в консоль собирал по переменной `port`, в которой лежал
ноль: печатался `http://127.0.0.1:0/`, а guard резал каждый запрос 403 — сервер
стоял живой, но недоступный. Тест воспроизводит ровно это: диапазон занят, порт
выбирает ядро.
"""
import os
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.web import webapp

CREATED = []


class _CapturingServer(webapp.ThreadingHTTPServer):
    """Тот же сервер, но экземпляр остаётся тесту: serve_forever не вернуть его не даёт."""

    def __init__(self, addr, handler):
        super().__init__(addr, handler)
        CREATED.append(self)


@pytest.fixture()
def served(monkeypatch, capsys):
    """Поднимаем serve() на занятом диапазоне, заглушив всё лишнее.

    Не трогаем: студию-на-диске (store.init/prune), планировщик почты и
    SSE-воркеры — они не относятся к выбору порта, а в тесте открыли бы
    настоящий файл и фоновые потоки.
    """
    CREATED.clear()
    monkeypatch.setattr(webapp, "ThreadingHTTPServer", _CapturingServer)
    monkeypatch.setattr(webapp, "find_free_port", lambda preferred=8765: 0)
    monkeypatch.setattr(webapp.store, "init", lambda *a, **k: None)
    monkeypatch.setattr(webapp.store, "prune_api_log", lambda *a, **k: None)
    monkeypatch.setattr(webapp, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(webapp, "stop_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(webapp.web_stream_mail, "start", lambda *a, **k: None)
    monkeypatch.setattr(webapp.web_stream_mail, "stop", lambda *a, **k: None)
    monkeypatch.setattr(webapp.web_stream_feed, "start", lambda *a, **k: None)
    monkeypatch.setattr(webapp.web_stream_feed, "stop", lambda *a, **k: None)

    thread = threading.Thread(target=webapp.serve, kwargs={"open_browser": False},
                              daemon=True)
    thread.start()
    server = _wait_server()
    printed = capsys.readouterr().out   # адрес пользователю печатает сам serve
    try:
        yield server, printed
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        thread.join(timeout=5)


def _wait_server(timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if CREATED:
            return CREATED[0]
        time.sleep(0.05)
    return None


def _get(port, path="/"):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_bound_port_is_not_zero(served):
    """Сервер слушает настоящий порт, а не «0» из find_free_port."""
    server, _ = served
    assert server is not None, "serve() не поднял сервер за 5 секунд"
    assert server.server_address[1] > 0, "порт обязан быть выбран ядром"


def test_allowed_hosts_use_the_real_port(served):
    server, _ = served
    port = server.server_address[1]
    assert f"127.0.0.1:{port}" in server.allowed_hosts
    assert f"localhost:{port}" in server.allowed_hosts
    # и никакой записи про порт 0: с ней guard резал бы всё подряд
    assert not any(h.endswith(":0") for h in server.allowed_hosts), \
        server.allowed_hosts


def test_request_with_correct_host_succeeds(served):
    """GET с правильным Host проходит: 403 на пустом месте больше нет."""
    server, _ = served
    status, body = _get(server.server_address[1])
    assert status == 200, f"ожидали 200, получили {status}: {body[:120]!r}"


def test_printed_url_points_to_the_running_port(served):
    """Адрес, который показывают пользователю, открывается."""
    server, printed = served
    port = server.server_address[1]
    assert f"127.0.0.1:{port}/" in printed, printed
    assert "127.0.0.1:0/" not in printed, printed
    assert _get(port)[0] == 200


def test_foreign_host_is_still_rejected(served):
    """Порт починили, а защита локального сервера осталась защитой."""
    server, _ = served
    port = server.server_address[1]
    req = urllib.request.Request(f"http://127.0.0.1:{port}/")
    req.add_header("Host", "evil.example")
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        urllib.request.urlopen(req, timeout=5)
    assert excinfo.value.code == 403
