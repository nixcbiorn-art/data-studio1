"""Инвариант «только чтение» на уровне транспорта `http.client`.

До этого guard стоял только на `requests`/`aiohttp`, и прямые вызовы
`http.client` / `urllib.request.urlopen` (а это путь почты в Telegram и любой
будущий «сырой» код) оставались вне блокировки — инвариант держался «по совести».
Тесты проверяют это механически: локальный сервер считает, что до него дошло.

Про правила на локальный адрес
------------------------------
`127.0.0.1` — это своя машина, а не «сторонний API», поэтому POST туда
разрешён (так стенд контент-менеджера принимает правки из браузера). PUT/PATCH/
DELETE блокируются и здесь. Чтобы «не дошло до сервера» по-прежнему проверялось
на настоящем внешнем адресе, для блокируемых случаев берётся TEST-NET-1
(192.0.2.1 — зарезервирован, никуда не маршрутизируется; guard и не пустит).
"""
import http.client
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from redcat.core import api_guard

FAR = "192.0.2.1"          # не loopback: обычная цель для проверок блокировки

RECORDED = []


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        RECORDED.append(("GET", self.path))
        self._end()

    def do_POST(self):
        RECORDED.append(("POST", self.path))
        self._end()

    def do_PUT(self):
        RECORDED.append(("PUT", self.path))
        self._end()

    def do_DELETE(self):
        RECORDED.append(("DELETE", self.path))
        self._end()

    def _end(self):
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # тишина в консоли прогона
        pass


@pytest.fixture()
def server():
    RECORDED.clear()
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd.server_address[1]
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture()
def audit():
    events = []
    api_guard.install()
    old = api_guard._audit_hook
    api_guard.set_audit_hook(lambda m, u, s, ms, note="": events.append((m, u, note)))
    try:
        yield events
    finally:
        api_guard.set_audit_hook(old)
        RECORDED.clear()


def _far_post(port=1):
    """POST на внешний адрес: сокет открыться не должен — блокировка раньше."""
    conn = http.client.HTTPConnection(FAR, port, timeout=2)
    try:
        conn.request("POST", "/", body=b"x")
    finally:
        conn.close()


def _post(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", "/", body=b"x")
        return conn.getresponse().read()
    finally:
        conn.close()


def test_install_patches_http_client():
    api_guard.install()
    assert getattr(http.client.HTTPConnection.request, "_redcat_guarded", False), (
        "http.client не патчится — urllib3/urllib вне guard'а")


@pytest.mark.parametrize("method,host", [
    ("POST", FAR),                      # наружу — блокируется
    ("PUT", "127.0.0.1"),               # своя машина не оправдание для PUT
    ("PATCH", "127.0.0.1"),
    ("DELETE", "127.0.0.1"),
])
def test_write_methods_blocked_and_never_reach_server(server, method, host):
    """Запрос блокируется ДО сокета: сервер не должен ничего увидеть.

    POST на `127.0.0.1` в этом списке не случайно: запрос своей же машины —
    не «наружу», и именно так стенд контент-менеджера принимает правки из
    браузера. Для POST поэтому берётся внешний адрес, а на локальный проверяются
    PUT/PATCH/DELETE — они блокируются где угодно.
    """
    conn = http.client.HTTPConnection(host, server, timeout=5)
    try:
        with pytest.raises(api_guard.WriteRequestBlocked) as exc:
            conn.request(method, "/write", body=b"x")
        assert method in str(exc.value)
        assert host in str(exc.value), "в тексте должен быть адрес назначения"
    finally:
        conn.close()
    assert RECORDED == [], "запрос ушёл в сеть — guard обходится"


def test_post_to_own_machine_is_allowed_and_audited(server, audit):
    """POST на loopback проходит и помечен в журнале — его видно постфактум."""
    assert _post(server) == b"ok"
    assert RECORDED == [("POST", "/")]
    local = [e for e in audit if e[2] == "ЛОКАЛЬНО"]
    assert len(local) == 1 and local[0][0] == "POST" and "127.0.0.1" in local[0][1]


def test_https_tunnel_destination_is_judged_not_the_proxy_address():
    """HTTPS через прокси: `conn.host` = 127.0.0.1, назначение — чужой хост.

    Без `_tunnel_host` в `_conn_url` loopback-исключение выглядело бы как
    «запрос своей машине» для ВСЕГО, что идёт через прокси на `127.0.0.1` (а на
    Windows с Clash/v2rayN так ходит почти весь urllib), — то есть выпустило бы
    наружу любой POST. Сокет здесь не открывается: блокировка обязана случиться
    раньше, поэтому порт заведомо пустышка.
    """
    conn = http.client.HTTPSConnection("127.0.0.1", 1, timeout=2)
    conn.set_tunnel("api.redcat.ai", 443)
    try:
        with pytest.raises(api_guard.WriteRequestBlocked) as exc:
            conn.request("POST", "/x", body=b"y")
        assert "api.redcat.ai" in str(exc.value)
    finally:
        conn.close()


def test_plain_proxy_uri_destination_is_judged_not_the_proxy_address():
    """Обычный HTTP через прокси шлёт абсолютный URI — хост виден в самом path."""
    conn = http.client.HTTPConnection("127.0.0.1", 1, timeout=2)
    try:
        with pytest.raises(api_guard.WriteRequestBlocked) as exc:
            conn.request("POST", "http://api.redcat.ai/x", body=b"y")
        assert "api.redcat.ai" in str(exc.value)
    finally:
        conn.close()


def test_keyword_arguments_are_checked(server):
    """urllib3 зовёт request(method=..., url=...) — именованно, как и http.client."""
    conn = http.client.HTTPConnection("127.0.0.1", server, timeout=5)
    try:
        with pytest.raises(api_guard.WriteRequestBlocked):
            conn.request(method="DELETE", url="/write", body=b"")
    finally:
        conn.close()
    assert RECORDED == []


def test_get_still_works_through_patched_client(server):
    conn = http.client.HTTPConnection("127.0.0.1", server, timeout=5)
    try:
        conn.request("GET", "/read")
        assert conn.getresponse().read() == b"ok"
    finally:
        conn.close()
    assert RECORDED == [("GET", "/read")]


def test_urllib_urlopen_post_is_blocked(server):
    """Главный обходной путь проекта: urllib.request.urlopen с data= (почта).

    Цель — внешний адрес: POST в свою машину guard пропускает намеренно.
    """
    req = urllib.request.Request("http://%s/" % FAR,
                                 data=b"token=x", method="POST")
    with pytest.raises(api_guard.WriteRequestBlocked):
        urllib.request.urlopen(req, timeout=5)
    assert RECORDED == []


def test_urllib_urlopen_get_still_works(server):
    with urllib.request.urlopen("http://127.0.0.1:%d/read" % server, timeout=5) as r:
        assert r.read() == b"ok"
    assert RECORDED == [("GET", "/read")]


def test_trusted_host_exception_works_at_transport(server, monkeypatch):
    """Доверенному хосту POST разрешён — и на транспорте тоже, иначе бот встанет."""
    monkeypatch.setattr(api_guard, "TRUSTED_HOSTS", ("127.0.0.1",))
    # локальный адрес сам по себе больше не аргумент: проверяем именно путь
    # «доверенный хост», иначе этот тест проходил бы и без TRUSTED_HOSTS.
    monkeypatch.setattr(api_guard, "LOOPBACK_HOSTS", frozenset())
    api_guard.install()
    assert _post(server) == b"ok"
    assert RECORDED == [("POST", "/")]


def test_blocked_attempt_is_audited_once(audit):
    before = api_guard.blocked_count()
    with pytest.raises(api_guard.WriteRequestBlocked):
        _far_post()
    blocked = [e for e in audit if e[2] == "ЗАБЛОКИРОВАНО"]
    assert len(blocked) == 1, "попытка записи должна попасть в журнал ровно один раз"
    assert blocked[0][0] == "POST" and FAR in blocked[0][1]
    assert api_guard.blocked_count() == before + 1


def test_status_text_mentions_http_client():
    api_guard.install()
    text = api_guard.status_text()
    assert "http.client" in text and "http.client(!)" not in text


def test_install_is_idempotent_for_http_client():
    api_guard.install()
    first = http.client.HTTPConnection.request
    api_guard.install()
    assert http.client.HTTPConnection.request is first
