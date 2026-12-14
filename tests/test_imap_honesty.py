"""IMAP-коллектор обязан честно сообщать о сбое, а не притворяться пустым.

Дефект: при `UID SEARCH` с typ != "OK" и при отбрасывании всех писем на
FETCH/MATCH функция возвращала {"status": 200, "items": [], "total": 0} —
отказ IMAP или неверная папка были неотличимы от пустого ящика, и прогон
помечался COMPLETE. Тесты полностью офлайн: monkeypatch точки входа в
imaplib (_open_readonly) — реальных соединений нет.
"""
import imaplib

import pytest

from redcat.collection import scrape_imap


class FakeImap:
    """Подменяет imaplib-соединение: управляемые ответы SEARCH/FETCH."""

    def __init__(self, search_typ="OK", search_data=(b"1 2 3",),
                 fetch_mode="ok_empty"):
        self.search_typ = search_typ
        self.search_data = search_data
        self.fetch_mode = fetch_mode   # ok_empty | raise
        self.logout_calls = 0

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return (self.search_typ, self.search_data)
        if cmd == "FETCH":
            if self.fetch_mode == "raise":
                raise Exception("обрыв соединения на письме")
            if self.fetch_mode == "ok_data":
                # тело есть; разбирает его _parse_header (в тесте монкейпатчится)
                return ("OK", [(b"1 (RFC822.SIZE 10)", b"Subject: x")])
            # typ=OK, но тело пустое → разбора нет
            return ("OK", [b""])
        raise AssertionError(f"неожиданная команда {cmd!r}")

    def logout(self):
        self.logout_calls += 1


@pytest.fixture()
def patch_open(monkeypatch):
    def _install(conn):
        monkeypatch.setattr(scrape_imap, "_open_readonly",
                            lambda folder: conn)
        return conn
    return _install


def test_search_not_ok_is_not_clean_empty(patch_open):
    patch_open(FakeImap(search_typ="NO", search_data=[None]))
    res = scrape_imap._fetch_imap("imap://x:993/INBOX", None)
    assert res["status"] is None, res
    assert res.get("error"), "отказ SEARCH обязан возвращать ошибку"


def test_all_fetches_raised_returns_failure(patch_open):
    patch_open(FakeImap(fetch_mode="raise"))
    res = scrape_imap._fetch_imap("imap://x:993/INBOX", None)
    assert res["status"] is None, res
    assert res.get("error"), "все письма отброшены — это не пустой ящик"
    assert res.get("imap_dropped") == 3, res


def test_parse_failures_counter_exposed(patch_open, monkeypatch):
    patch_open(FakeImap(fetch_mode="ok_data"))
    # Разбор падает на каждом письме — это parse_failures, не dropped.
    def _boom(uid, folder, data):
        raise ValueError("битое письмо")
    monkeypatch.setattr(scrape_imap, "_parse_header", _boom)
    res = scrape_imap._fetch_imap("imap://x:993/INBOX", None)
    assert res["status"] is None, res
    assert res.get("imap_parse_failures") == 3, res
    assert res.get("imap_dropped") == 0, res


def test_truly_empty_mailbox_stays_clean(patch_open):
    # Пустой (но рабочий) ящик: SEARCH OK и ноль UID — честная пустота.
    patch_open(FakeImap(search_typ="OK", search_data=[b""]))
    res = scrape_imap._fetch_imap("imap://x:993/INBOX", None)
    assert res["status"] == 200, res
    assert res.get("error") is None, res
