"""Регрессии web-стражей из аудита 2026-10-15 (P0 по probe и заголовкам).

Эти функции решают, уйдёт ли секрет в чужой URL, пройдёт ли запрос в
локальную сеть и не протащит ли имя файла перевод строки в заголовок
ответа. Всё это чистые функции — их надо фиксировать тестами, а не
ручными проверками: при следующей правке web-слоя легко незаметно
ослабить условие.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.data import dataops
from redcat.web import web_http_util as U

BLOCKED_IPS = [
    "127.0.0.1",          # loopback: сама Студия на 8765
    "127.9.9.9",          # весь loopback-диапазон, не только .0
    "10.10.0.7",          # RFC1918
    "172.16.5.4",         # RFC1918 (не путать с 172.x публичным)
    "192.168.1.1",        # RFC1918
    "169.254.169.254",    # метаданные облака
    "::1",                # IPv6 loopback
    "fe80::1",            # IPv6 link-local
    "224.0.0.1",          # multicast
    "0.0.0.0",            # unspecified
]

PUBLIC_IPS = ["93.184.216.34", "8.8.8.8", "2001:4860:4860::8888"]


@pytest.mark.parametrize("ip", BLOCKED_IPS)
def test_local_and_service_ranges_are_blocked(ip):
    assert U._blocked_ip(ip), f"{ip} обязан быть закрыт"


@pytest.mark.parametrize("ip", PUBLIC_IPS)
def test_public_ips_pass(ip):
    assert U._blocked_ip(ip) is None


def test_garbage_ip_is_rejected_not_passed():
    # «не разобрано» = закрыто, а не «просто пропустить»
    assert U._blocked_ip("1.2.3.4.5") is not None


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8765/api/meta",
    "http://localhost:8765/",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.5/internal",
])
def test_probe_refuses_local_urls(url, monkeypatch):
    monkeypatch.setattr(U, "_private_probe_allowed", lambda: False)
    with pytest.raises(dataops.DataError):
        U._assert_public_url(url)


@pytest.mark.parametrize("url", [
    "ftp://example.com/file",
    "file:///etc/passwd",
    "http://",
    "not a url at all",
])
def test_probe_refuses_non_http_or_hostless(url, monkeypatch):
    monkeypatch.setattr(U, "_private_probe_allowed", lambda: False)
    with pytest.raises(dataops.DataError):
        U._assert_public_url(url)


def test_bad_port_is_a_clear_error(monkeypatch):
    monkeypatch.setattr(U, "_private_probe_allowed", lambda: False)
    with pytest.raises(dataops.DataError):
        U._assert_public_url("http://example.com:abc/x")


def test_local_access_can_be_consciously_enabled(monkeypatch):
    # блокировка — политика, а не приговор: явный флаг в .env разрешает
    # локальный probe, и тест это фиксирует
    monkeypatch.setattr(U, "_private_probe_allowed", lambda: True)
    assert U._assert_public_url("http://127.0.0.1:8765/x") == \
        "http://127.0.0.1:8765/x"


def test_secret_params_never_reach_user_url():
    params = {"REDCAT_TOKEN": "secret", "api_key": "k", "password": "p",
              "auth": "a", "city": "77", "page": "1"}
    kept = U.non_secret_params(params)
    assert kept == {"city": "77", "page": "1"}
    for name in ("REDCAT_TOKEN", "apikey", "passwd", "credential",
                 "REDCAT_IMAP_PASSWORD"):
        assert U.is_secret_param(name)
    assert not U.is_secret_param("complexes")


def test_empty_or_missing_params_are_fine():
    assert U.non_secret_params(None) == {}
    assert U.non_secret_params({}) == {}


def test_filename_cannot_forge_headers():
    # имя файла идёт в Content-Disposition: перевод строки = второй заголовок
    assert "\r" not in U.sanitize_filename('a\r\nX-Evil: 1.csv')
    assert "\n" not in U.sanitize_filename("a\nb.csv")
    assert '"' not in U.sanitize_filename('a"; evil=1.csv')
    assert U.sanitize_filename("../../etc/passwd") == "etcpasswd"
    assert U.sanitize_filename("") == "export"
    assert U.sanitize_filename(None) == "export"
    assert U.sanitize_filename("отчёт 2026.csv") == "2026.csv"


def test_limit_from_query_is_clamped():
    # LIMIT -1 в SQLite означает «все строки» — наружу оно уйти не должно
    assert U.clamp_limit("-1") == 1
    assert U.clamp_limit("999999") == 1000
    assert U.clamp_limit("0") == 1
    assert U.clamp_limit("abc") == 500
    assert U.clamp_limit(None) == 500
    assert U.clamp_limit(" 42 ") == 42


def test_redcat_token_only_for_redcat_hosts():
    assert U._is_redcat_host("https://api.redcat.ai/x")
    assert U._is_redcat_host("https://redcat.ai")
    # чужой хост с суффиксом redcat.ai токен получить не должен
    assert not U._is_redcat_host("https://redcat.ai.evil.example/x")
    assert not U._is_redcat_host("https://notredcat.ai/x")
    assert not U._is_redcat_host("http://127.0.0.1:8765")
