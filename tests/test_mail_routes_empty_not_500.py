# -*- coding: utf-8 -*-
"""Почтовые маршруты не имеют права падать 500, пока писем ещё не собирали.

Поймано живым обходом собранной студии на E: (чистая база, демо-данные по
Bitrix24, почта не собиралась): `/api/mail_overview`, `/api/mail_list`,
`/api/mail_threads`, `/api/mail_contacts_tree` отвечали

    500 {"error": "OperationalError: no such table: mail_inbox"}

Внутри почтовых модулей стоит голый `sqlite3.connect(...).execute(...)`, и
«таблицы ещё нет» превращается в исключение, которое маршрут не ловит. По
домашнему правилу (web_data: «нет такой таблицы» — честная пустота, сбой —
назвать) это обязан быть пустой ответ с подписью, а не падение: на чистой
установке человек видит красный сбой вместо «письма ещё не собирали», а
вкладка «Почта» — единственное место, где такой установки бывает довольно
много.
"""
import sqlite3

import pytest

from redcat.web import web_mail_contacts_tree, web_mail_threads, web_routes_mail


@pytest.fixture
def mail_db(tmp_path, monkeypatch):
    """Пусть external_data.db существует, но почтовой таблицы в нём нет."""
    path = tmp_path / "external_data.db"
    with sqlite3.connect(str(path)) as conn:
        conn.execute("CREATE TABLE apartments (id INTEGER)")
    for mod in (web_routes_mail, web_mail_threads, web_mail_contacts_tree):
        monkeypatch.setattr(mod, "db_for_table", lambda table, _p=path: str(_p))
    return str(path)


def _routes():
    class _R(web_routes_mail.MailRoutes):
        def _one(self, p, key, default=None):
            v = p.get(key)
            return (v[0] if v else default) if isinstance(v, list) else (
                v if v is not None else default)
    return _R()


def _params(**kw):
    return {k: [str(v)] for k, v in kw.items()}


def test_mail_overview_empty_not_500(mail_db):
    r = _routes()
    out = r._mail_overview(_params())
    assert out["total"] == 0
    assert out["reason_kind"] == "empty", out
    assert "почт" in out["reason"], out


def test_mail_list_empty_not_500(mail_db):
    r = _routes()
    out = r._mail_list(_params())
    assert out["rows"] == [] and out["total"] == 0
    assert out["reason_kind"] == "empty", out


def test_mail_threads_empty_not_500(mail_db):
    out = web_mail_threads.build_threads(days=30)
    assert out["threads"] == [] and out["total_messages"] == 0
    assert out["reason_kind"] == "empty", out


def test_mail_contacts_tree_empty_not_500(mail_db):
    out = web_mail_contacts_tree.build_contacts_tree(days=30)
    assert out["contacts"] == [] and out["total_messages"] == 0
    assert out["reason_kind"] == "empty", out


def test_missing_file_is_honest_empty(tmp_path, monkeypatch):
    """Файла базы вообще нет — то же «писем не было», а не «диск пропал»."""
    absent = str(tmp_path / "нет-такого-файла.db")
    for mod in (web_routes_mail, web_mail_threads, web_mail_contacts_tree):
        monkeypatch.setattr(mod, "db_for_table", lambda table, _p=absent: _p)
    out = _routes()._mail_overview(_params())
    assert out["total"] == 0
    assert out["reason_kind"] == "empty", out


def test_corrupt_db_is_broken_not_empty(tmp_path, monkeypatch):
    """Настоящий сбой обязан остаться сбоем: пустой ответ не прятает поломку."""
    junk = tmp_path / "external_data.db"
    junk.write_text("это не база данных", encoding="utf-8")
    for mod in (web_routes_mail, web_mail_threads, web_mail_contacts_tree):
        monkeypatch.setattr(mod, "db_for_table", lambda table, _p=junk: str(_p))
    out = _routes()._mail_overview(_params())
    assert out["reason_kind"] == "broken", out
    assert out["total"] == 0


def test_letters_present_answers_without_note(mail_db):
    """Собранная почта — обычный ответ, никаких подписей о пустоте."""
    with sqlite3.connect(mail_db) as conn:
        conn.execute("CREATE TABLE mail_inbox (message_id TEXT, uid INTEGER, "
                     "folder TEXT, date TEXT, from_addr TEXT, from_name TEXT, "
                     '"to" TEXT, subject TEXT, size INTEGER, attachments '
                     "INTEGER, seen INTEGER)")
        from datetime import datetime
        conn.execute("INSERT INTO mail_inbox VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     ("m1", 1, "INBOX", datetime.now().isoformat(),
                      "a@b.ru", "А", "me@x.ru", "Тема", 100, 0, 0))
    out = _routes()._mail_overview(_params())
    assert out["total"] == 1 and "reason" not in out, out
    assert web_mail_threads.build_threads(days=30)["total_threads"] == 1
    assert web_mail_contacts_tree.build_contacts_tree(days=30)["total_contacts"] == 1
