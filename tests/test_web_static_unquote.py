"""Статика: %xx в пути обязан раскодироваться (дефект п.6), обход — нет.

`_static` брал `parsed.path` как есть и никогда не делал URL-декод, поэтому
файл с пробелом в имени (`/mail%20x.html`, а браузер всегда шлёт его
закодированным) давал 404, хотя файл лежит в static/. Одновременно надо
доказать, что раскодировка не ослабила защиту от «..»: «%2e%2e» распаковывается
в «.», и guard обязан по-прежнему не выпускать за пределы каталога статики.
"""
import os
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import redcat.web.web_handler as WH


@pytest.fixture()
def server(tmp_path, monkeypatch):
    """Тот же Handler, что у приложения, но над временным каталогом статики."""
    static = tmp_path / "static"
    (static).mkdir()
    (static / "mail x.html").write_text("<h1>почта</h1>", encoding="utf-8")
    (static / "index.html").write_text("<h1>студия</h1>", encoding="utf-8")
    # «секрет» лежит ВНЕ каталога статики — до него нельзя достать
    secret = tmp_path / "secret.txt"
    secret.write_text("токен", encoding="utf-8")

    monkeypatch.setattr(WH, "WEB_DIR", static)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), WH.Handler)
    port = httpd.server_address[1]
    httpd.allowed_hosts = {f"127.0.0.1:{port}"}
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, secret
    finally:
        httpd.shutdown()
        httpd.server_close()


def _get(port, raw_path):
    """Запрос с сырым путём (без нашей кодировки) и правильным Host."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}{raw_path}")
    req.add_header("Host", f"127.0.0.1:{port}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def test_encoded_space_is_served(server):
    port, _ = server
    status, body = _get(port, "/mail%20x.html")
    assert status == 200, (status, body)
    assert "почта" in body


def test_plain_index_still_works(server):
    port, _ = server
    assert _get(port, "/")[0] == 200
    assert _get(port, "/index.html")[0] == 200


def test_missing_file_is_404_not_500(server):
    port, _ = server
    assert _get(port, "/nope%20x.html")[0] == 404


@pytest.mark.parametrize("raw_path", [
    "/%2e%2e/secret.txt",
    "/%2e%2e/%2e%2e/secret.txt",
    "/../secret.txt",
    "/%2E%2E%2Fsecret.txt",
    "/./%2e%2e/secret.txt",
    "/sub/%2e%2e/%2e%2e/secret.txt",
    "/..%2fsecret.txt",
    "/%252e%252e/secret.txt",
    "/%2e%2e%20secret.txt",
    "/mail%20x.html/../../secret.txt",
])
def test_traversal_still_cannot_escape_static(server, raw_path):
    """Раскодировка не должна ослабить guard: за пределы static/ выхода нет."""
    port, secret = server
    status, body = _get(port, raw_path)
    assert status == 404, (status, body)
    assert "токен" not in body
    assert secret.exists()


def test_null_byte_in_path_is_404_not_500(server):
    """%00 после раскодировки не должен уронить обработчик (ValueError на Windows)."""
    port, _ = server
    assert _get(port, "/index%00.html")[0] == 404


def test_query_string_does_not_break_static(server):
    port, _ = server
    assert _get(port, "/mail%20x.html?v=2")[0] == 200
