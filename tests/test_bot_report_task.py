"""Фоновая задача /report:.partialно отправленный результат обязан называть причину.

Дефект: `_report_task` вызывал `send_document(...)` и выбрасывал результат.
Если Telegram не принял файл (размер, 429, сеть, файл успели пересоздать),
пользователь получал текст статуса без единого вложения и без слова о
потере — «чистый» результат вместо названной неполноты. То же, когда экспорт
отработал с кодом 0, но файлов в reports/ не оставил.
"""
import pytest

from redcat.bot import tg_api, tg_commands


@pytest.fixture
def api_capture(monkeypatch):
    sent = []

    def fake_api_call(method, token, **payload):
        if method in ("sendMessage", "editMessageText"):
            sent.append(payload.get("text") or "")
        return {"ok": True, "result": {"message_id": 1}}

    monkeypatch.setattr(tg_api, "_api_call", fake_api_call)
    return sent


@pytest.fixture
def export(tmp_path, monkeypatch):
    md = tmp_path / "problem_jc_2026-10-16.md"
    md.write_text("# отчёт\n", encoding="utf-8")
    csv = tmp_path / "problem_jc_2026-10-16.csv"
    csv.write_text("a,b\n", encoding="utf-8")
    monkeypatch.setattr(tg_commands, "run_export", lambda: (True, md, csv, None))
    monkeypatch.setattr(tg_commands, "build_report_caption",
                        lambda path: f"caption {path.name}")
    monkeypatch.setattr(tg_commands, "build_status_text",
                        lambda: "<b>Последний отчёт</b>")
    monkeypatch.setattr(tg_commands, "main_keyboard", lambda role: {})
    return md, csv


def test_report_task_reports_undelivered_file(export, api_capture, monkeypatch):
    md, csv = export
    tried = []

    def fake_send(token, chat_id, path, caption=""):
        tried.append(path.name)
        return path != md          # md Telegram не принял

    monkeypatch.setattr(tg_commands, "send_document", fake_send)
    tg_commands._report_task("TOKEN", "777", "admin")
    assert sorted(tried) == sorted([md.name, csv.name])
    text = "\n".join(api_capture)
    assert md.name in text
    assert "не отправлен" in text.lower(), \
        "неполная выдача выглядит как чистый результат"


def test_report_task_stays_quiet_when_all_files_sent(export, api_capture,
                                                     monkeypatch):
    monkeypatch.setattr(tg_commands, "send_document",
                        lambda token, chat_id, path, caption="": True)
    tg_commands._report_task("TOKEN", "777", "admin")
    text = "\n".join(api_capture)
    assert "Последний отчёт" in text
    assert "не отправлен" not in text.lower()


def test_report_task_names_missing_files(export, api_capture, monkeypatch,
                                         tmp_path):
    # экспорт без ошибки, но и без файлов — тоже неполный результат
    monkeypatch.setattr(tg_commands, "run_export",
                        lambda: (True, None, None, None))
    called = []
    monkeypatch.setattr(tg_commands, "send_document",
                        lambda *a, **kw: called.append(a))
    tg_commands._report_task("TOKEN", "777", "admin")
    text = "\n".join(api_capture)
    assert "не нашёл" in text or "нет файлов" in text.lower(), text
    assert called == []
