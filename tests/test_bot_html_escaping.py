"""Экранирование HTML в текстах Telegram-бота (parse_mode="HTML").

Дефекты, которые тут проверяются:
  • tg_fill._fill_table_detailed вставляет имя таблицы и текст исключения в
    сообщение без _html_escape — ровно тогда, когда что-то уже сломалось.
    Сообщение с ««<b»» Telegram отвергает (400 Can't parse entities), и
    пользователь не получает вообще ничего вместо объяснения ошибки;
  • tg_commands отдаёт наружу служебные сообщения bot_users, в которых
    повторяется пользовательский аргумент (/revoke, /add_user, /set_role,
    /remove_user) и поля файла приглашений (/invites) — тот же исход:
    ответ пропадает молча, в логе только предупреждение от _api_call.
"""
import json

import pytest

from redcat.bot import bot_users, tg_api, tg_commands, tg_fill


@pytest.fixture
def api_capture(monkeypatch):
    """Перехватывает сетевой слой: собирает text из sendMessage/editMessageText."""
    sent = []

    def fake_api_call(method, token, **payload):
        if method in ("sendMessage", "editMessageText"):
            sent.append(payload.get("text") or "")
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(tg_api, "_api_call", fake_api_call)
    return sent


@pytest.fixture
def admin_chat(tmp_path, monkeypatch):
    """Админ-чат с изолированными файлами bot_users (проектный каталог не трогаем)."""
    monkeypatch.setattr(bot_users, "USERS_FILE", tmp_path / "bot_users.json")
    monkeypatch.setattr(bot_users, "PENDING_FILE", tmp_path / "bot_pending.json")
    monkeypatch.setattr(bot_users, "INVITES_FILE", tmp_path / "bot_invites.json")
    (tmp_path / "bot_users.json").write_text(
        json.dumps({"users": {"777": {"role": "admin", "name": "",
                                      "added_at": "2026-10-16T00:00:00"}}}),
        encoding="utf-8")
    return "777"


def test_fill_error_message_escapes_table_name(tmp_path, monkeypatch):
    # Баз нет → _fill_table_detailed возвращает текст ошибки с именем таблицы.
    monkeypatch.setattr(tg_fill, "REPORTS", tmp_path)
    body = tg_fill._fill_table_detailed("<b", {})
    assert "Не смог прочитать" in body
    # имя таблицы не должно утекать в разметку как открытый тег
    assert "<b>" not in body and "<b " not in body
    assert "&lt;b" in body


def test_fill_error_message_escapes_exception_text(tmp_path, monkeypatch):
    monkeypatch.setattr(tg_fill, "REPORTS", tmp_path)

    def boom(db, table):
        raise RuntimeError("плодой <i>модуль&вот")

    import redcat.quality.completeness as cm
    monkeypatch.setattr(cm, "completeness_by_field", boom)
    body = tg_fill._fill_table_detailed("apartments", {})
    assert "Не смог прочитать" in body
    assert "<i>" not in body
    assert "&lt;i&gt;" in body


def test_revoke_echoes_argument_escaped(api_capture, admin_chat):
    # аргумент пользовательский → в тексте ошибки повторяется как есть
    tg_commands.handle_command("TOKEN", admin_chat, "/revoke <b>")
    assert api_capture, "бот вообще ничего не отправил"
    text = "\n".join(api_capture)
    assert "не найден" in text
    assert "<b>" not in text, "открытый тег из аргумента ушёл в HTML"
    assert "&lt;b&gt;" in text


def test_set_role_echoes_argument_escaped(api_capture, admin_chat):
    tg_commands.handle_command("TOKEN", admin_chat, "/set_role <i> admin")
    assert api_capture
    text = "\n".join(api_capture)
    assert "<i>" not in text
    assert "&lt;i&gt;" in text


def test_add_user_bad_role_echoed_escaped(api_capture, admin_chat):
    tg_commands.handle_command("TOKEN", admin_chat, "/add_user 123 <script>")
    assert api_capture
    text = "\n".join(api_capture)
    assert "<script>" not in text
    assert "&lt;script&gt;" in text


def test_invites_list_escapes_fields(api_capture, admin_chat):
    # used_by — chat_id, пришедший из Telegram; в /invites он вставлялся прямо
    inv = {"invites": {"abcd": {
        "role": "viewer", "created_by": "777",
        "created_at": "2026-10-16T00:00:00",
        "expires_at": "2099-01-01T00:00:00",
        "used_by": "<b>123", "used_at": "2026-10-16T00:00:00"}}}
    bot_users.INVITES_FILE.write_text(json.dumps(inv), encoding="utf-8")
    tg_commands.handle_command("TOKEN", admin_chat, "/invites")
    assert api_capture
    text = "\n".join(api_capture)
    assert "(&lt;b&gt;123)" in text
    assert "(<b>123)" not in text
