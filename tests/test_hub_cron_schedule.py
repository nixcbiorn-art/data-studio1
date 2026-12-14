# -*- coding: utf-8 -*-
"""Hub по cron-расписанию: «в 8:30 по будням», а не «каждые 1440 минут».

Интервальный планировщик запускает задачу через N минут от момента, когда
её впервые включили. Реальный график другой: сбор нужен утром, по будням и
в указанную минуту, а перезапуск машины не должен сдвигать время на часы.
Здесь hub получает поле `cron`, планировщик — проверку по расписанию, а
статус — ближайший запуск текстом.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

import pytest

from redcat.web import web_hub


@pytest.fixture()
def hub(tmp_path, monkeypatch):
    """Расписание hub в временном файле: тесты не должны трогать рабочий
    hub_schedule.json."""
    path = tmp_path / "hub_schedule.json"
    monkeypatch.setattr(web_hub, "HUB_FILE", path)
    return path


@pytest.fixture(autouse=True)
def _clean_scan_slot():
    """Слот проверки источников — модульный; тест не должен оставлять его
    занятым для следующего."""
    from redcat.web import web_hub_scheduler as s
    with s._internal_lock:
        s._internal_running.clear()
    yield
    with s._internal_lock:
        s._internal_running.clear()


def test_cron_field_is_saved_when_valid(hub):
    res = web_hub.save_job("mail_inbox", {"cron": "30 8 * * 1-5"})
    assert res["ok"] is True
    assert res["job"]["cron"] == "30 8 * * 1-5"


def test_cron_field_is_rejected_with_reason(hub):
    res = web_hub.save_job("mail_inbox", {"cron": "каждое утро"})
    assert res["ok"] is False
    assert "расписание" in res["error"] or "5 полей" in res["error"]
    assert web_hub.read_schedule()["mail_inbox"].get("cron") in (None, "")


def test_cron_can_be_cleared(hub):
    web_hub.save_job("mail_inbox", {"cron": "30 8 * * *"})
    web_hub.save_job("mail_inbox", {"cron": ""})
    assert not web_hub.read_schedule()["mail_inbox"].get("cron")


def test_due_follows_cron_window(hub, monkeypatch):
    from redcat.web import web_hub_scheduler as s
    job = {"enabled": True, "cron": "0 8 * * *",
           "last_run": "2026-10-19T07:00:00"}
    assert s._due(job, datetime(2026, 10, 19, 8, 10)) is True
    # уже отработали в 08:05 — до завтрашнего окна не трогаем
    job2 = {"enabled": True, "cron": "0 8 * * *",
            "last_run": "2026-10-19T08:05:00"}
    assert s._due(job2, datetime(2026, 10, 19, 8, 10)) is False
    # выключенная задача не due никогда
    assert s._due({**job, "enabled": False},
                  datetime(2026, 10, 19, 8, 10)) is False


def test_broken_cron_does_not_fire_forever(hub):
    """Битое расписание не должно превращаться в «запускать каждые 20 сек»."""
    from redcat.web import web_hub_scheduler as s
    job = {"enabled": True, "cron": "99 99 * * *", "interval": 60,
           "last_run": None}
    assert s._due(job, datetime(2026, 10, 19, 8, 10)) is False


def test_due_without_cron_keeps_interval():
    from redcat.web import web_hub_scheduler as s
    job = {"enabled": True, "interval": 60, "last_run": "2026-10-19T07:00:00"}
    assert s._due(job, datetime(2026, 10, 19, 8, 10)) is True
    assert s._due(job, datetime(2026, 10, 19, 7, 30)) is False


def test_status_shows_next_run_for_cron_job(hub):
    web_hub.save_job("mail_inbox", {"cron": "30 8 * * *", "enabled": True})
    st = web_hub.status(now=datetime(2026, 10, 19, 7, 0))
    job = next(j for j in st["jobs"] if j["key"] == "mail_inbox")
    assert job["cron_text"]
    assert job["next_run"].startswith("2026-10-19T08:30")


def test_status_marks_broken_cron(hub):
    """Поле могло остаться от старой записи; интерфейс обязан это показать."""
    data = web_hub.read_schedule()
    data["mail_inbox"]["cron"] = "мусор"
    web_hub.write_schedule(data)
    job = next(j for j in web_hub.status()["jobs"]
               if j["key"] == "mail_inbox")
    assert job["cron_error"]


# ────────────────────────────────────────────────────────────────
#  задача «Сканер источников» (только чтение)
# ────────────────────────────────────────────────────────────────
def _stub_scanner(monkeypatch, running=False, result=None, gate=None):
    from redcat.web import web_scan_sources as wss
    calls = []

    monkeypatch.setattr(wss, "current", lambda: {"running": running})

    def run_scheduled(preview=10, workers=4, timeout=None):
        calls.append({"preview": preview, "workers": workers})
        if gate is not None:
            gate.wait(5)
        return result if result is not None else {
            "ok": True, "state": "done", "counts": {"sources": 1, "done": 1}}

    monkeypatch.setattr(wss, "run_scheduled", run_scheduled)
    return calls


def _wait_result(path, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        job = web_hub.read_schedule().get("scan_sources") or {}
        if job.get("last_result"):
            return job
        time.sleep(0.01)
    raise AssertionError("проверка не отметилась в расписании")


def test_scan_job_exists_and_is_off_by_default(hub):
    job = web_hub.read_schedule()["scan_sources"]
    assert job["type"] == "scan"
    assert job["enabled"] is False
    assert job["cron"] == "0 8 * * *"


def test_scan_job_not_due_while_disabled(hub):
    from redcat.web import web_hub_scheduler as s
    job = web_hub.read_schedule()["scan_sources"]
    assert s._due(job, datetime(2026, 10, 30, 8, 0)) is False


def test_scheduled_scan_runs_and_marks_result(hub, monkeypatch):
    from redcat.web import web_hub_scheduler as s
    calls = _stub_scanner(monkeypatch, result={
        "ok": True, "state": "done",
        "counts": {"sources": 3, "done": 2, "failed": 1, "rows": 42}})

    res = s._start_scan_job("scan_sources", {"preview": 5, "workers": 2})
    assert res["ok"] is True
    job = _wait_result(hub)
    assert job["last_result"]["counts"]["rows"] == 42
    assert job["last_run"]
    assert calls == [{"preview": 5, "workers": 2}]


def test_second_scan_is_not_started_twice(hub, monkeypatch):
    from redcat.web import web_hub_scheduler as s
    gate = threading.Event()
    _stub_scanner(monkeypatch, gate=gate)

    first = s._start_scan_job("scan_sources", {})
    assert first["ok"] is True
    try:
        second = s._start_scan_job("scan_sources", {})
        assert second["ok"] is False and second["skipped"] is True
    finally:
        gate.set()
        _wait_result(hub)


def test_scheduled_scan_waits_for_manual_run(hub, monkeypatch):
    """Ручной скан из раздела занимает тот же слот: ждём, не отмечаем
    проверку сделанной и не запускаем второй прогон."""
    from redcat.web import web_hub_scheduler as s
    calls = _stub_scanner(monkeypatch, running=True)

    res = s._start_scan_job("scan_sources", {})
    assert res["ok"] is False and res["skipped"] is True
    assert calls == []
    assert web_hub.read_schedule()["scan_sources"].get("last_result") is None


def test_run_now_starts_scheduled_scan(hub, monkeypatch):
    from redcat.web import web_hub_scheduler as s
    calls = _stub_scanner(monkeypatch)

    res = s.run_now("scan_sources")
    assert res["ok"] is True and res["started"] is True
    _wait_result(hub)
    assert calls == [{"preview": 10, "workers": 4}]
