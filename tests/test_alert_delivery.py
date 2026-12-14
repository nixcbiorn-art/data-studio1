# -*- coding: utf-8 -*-
"""Доставка сработавших правил: журнал, стрим, Telegram и тишина.

Планировщик hub крутится каждые 20 секунд. Правило «строк меньше 5» останется
правдой и через минуту, и через шесть часов — без накопителя сообщений чат
утонул бы в повторах. Здесь проверяется ровно это: сообщение уходит один раз,
состояние в журнале пишется каждый прогон, а канал «none» не шумит вообще.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

from redcat.data import studio_store as store
from redcat.quality import alerts
from redcat.web import web_alerts

sent: list = []
published: list = []


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "studio.db"
    store.init(path)
    return path


@pytest.fixture()
def data(tmp_path):
    """3 строки, price заполнен в одной — 33 % при пороге 80 % ⇒ горит."""
    path = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE Apart (id INTEGER PRIMARY KEY, price REAL)")
    conn.executemany("INSERT INTO Apart (id, price) VALUES (?,?)",
                     [(1, None), (2, None), (3, 10.0)])
    conn.commit()
    conn.close()
    return path


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Ни рабочего alert_state.json, ни настоящего Telegram."""
    monkeypatch.setattr(web_alerts, "STATE_FILE", tmp_path / "alert_state.json")
    sent.clear()
    published.clear()

    def fake_telegram(text):
        sent.append(text)
        return {"ok": True, "error": None}

    def fake_publish(event_type, data=None):
        published.append((event_type, data))

    monkeypatch.setattr(web_alerts, "telegram_send", fake_telegram)
    monkeypatch.setattr(web_alerts, "publish", fake_publish)


def _rule(db, **kw):
    base = {"name": "Прайс пустой", "kind": "filled", "source": "Apart",
            "field": "price", "op": "lt", "value": 80,
            "channels": "stream,telegram", "enabled": 1}
    base.update(kw)
    saved = alerts.save_rule(db, base)
    return alerts.get_rule(db, saved["id"])


def test_run_rule_records_event_and_delivers(db, data):
    rule = _rule(db)
    res = web_alerts.run_rule(db, rule, data_db=data)
    assert res["state"] == "fired"
    events = alerts.list_events(db)
    assert len(events) == 1
    assert "stream" in events[0]["delivered"]
    assert "telegram" in events[0]["delivered"]
    assert published and published[0][0] == "alert:fired"
    assert "Прайс пустой" in sent[0]


def test_telegram_fires_once_then_holds_silence(db, data):
    rule = _rule(db)
    now = datetime(2026, 10, 19, 8, 0)
    web_alerts.run_rule(db, rule, data_db=data, now=now)
    web_alerts.run_rule(db, rule, data_db=data, now=now + timedelta(minutes=5))
    assert len(sent) == 1                     # не спамим
    assert len(alerts.list_events(db)) == 2   # но состояние пишем честно


def test_quiet_window_expires_and_tells_again(db, data):
    rule = _rule(db)
    first = datetime(2026, 10, 19, 8, 0)
    web_alerts.run_rule(db, rule, data_db=data, now=first)
    late = first + timedelta(minutes=web_alerts.QUIET_MINUTES + 1)
    web_alerts.run_rule(db, rule, data_db=data, now=late)
    assert len(sent) == 2


def test_recovery_is_announced_once(db, data):
    """Первое «всё наладилось» надо показать, повторять — незачем."""
    rule = _rule(db, value=10)                # порог ниже реальных 33 % ⇒ ok
    now = datetime(2026, 10, 19, 8, 0)
    web_alerts.run_rule(db, rule, data_db=data, now=now)
    web_alerts.run_rule(db, rule, data_db=data, now=now + timedelta(minutes=1))
    assert [p[0] for p in published] == ["alert:ok"]


def test_channel_none_is_silent(db, data):
    rule = _rule(db, channels="none")
    res = web_alerts.run_rule(db, rule, data_db=data)
    assert res["state"] == "fired"
    assert sent == []
    assert published == []
    assert alerts.list_events(db)[0]["delivered"] == "none"


def test_failed_delivery_is_recorded_not_hidden(db, data, monkeypatch):
    monkeypatch.setattr(web_alerts, "telegram_send",
                        lambda text: {"ok": False, "error": "нет сети"})
    rule = _rule(db, channels="telegram")
    res = web_alerts.run_rule(db, rule, data_db=data)
    assert "telegram_failed" in res["delivered"]
    assert res["delivery_error"] == "нет сети"


def test_run_all_summarises_states(db, data):
    _rule(db, name="горит")
    _rule(db, name="хорошо", value=10)
    res = web_alerts.run_all(db, data_db=data)
    assert res["counts"] == {"fired": 1, "ok": 1, "empty": 0, "broken": 0}
    assert res["checked"] == 2


def test_run_all_only_due_after_full_run_skips_everything(db, data):
    _rule(db, name="частое", interval_minutes=60)
    _rule(db, name="редкое", interval_minutes=10080)
    assert web_alerts.run_all(db, data_db=data, only_due=False)["checked"] == 2
    assert web_alerts.run_all(db, data_db=data, only_due=True)["checked"] == 0


def test_disabled_rules_are_never_run(db, data):
    _rule(db, name="спит", enabled=0)
    assert web_alerts.run_all(db, data_db=data)["checked"] == 0


def test_due_follows_interval_and_cron(db):
    rule = _rule(db, interval_minutes=60)
    assert web_alerts.is_due({**rule, "last_run": None},
                             datetime(2026, 10, 19, 8, 0)) is True
    assert web_alerts.is_due({**rule, "last_run": "2026-10-19T07:30:00"},
                             datetime(2026, 10, 19, 8, 0)) is False
    assert web_alerts.is_due({**rule, "last_run": "2026-10-19T06:30:00"},
                             datetime(2026, 10, 19, 8, 0)) is True
    cron = {**rule, "cron": "0 8 * * *", "last_run": "2026-10-19T07:59:00"}
    assert web_alerts.is_due(cron, datetime(2026, 10, 19, 8, 10)) is True
    broken = {**rule, "cron": "99 99 * * *", "last_run": None}
    assert web_alerts.is_due(broken, datetime(2026, 10, 19, 8, 0)) is False


def test_resolve_db_chooses_between_two_paths(tmp_path):
    data = tmp_path / "redcat_data.db"
    external = tmp_path / "external_data.db"
    assert web_alerts.resolve_db({"kind": "rows", "source": "Apart"},
                                 data, external) == data
    assert web_alerts.resolve_db({"kind": "rows", "source": "HC"},
                                 data, external, ("HC",)) == external
    assert web_alerts.resolve_db({"kind": "sql", "source": "external"},
                                 data, external) == external
    assert web_alerts.resolve_db({"kind": "sql"}, data, external) == data


def test_status_is_readable_for_ui(db, data):
    _rule(db)
    st = web_alerts.status(db)
    assert st["counts"]["rules"] == 1
    assert st["quiet_minutes"] == web_alerts.QUIET_MINUTES
    assert st["rules"][0]["what"]
    assert st["rules"][0]["channels_list"] == ["stream", "telegram"]
    assert st["rules"][0]["state_text"]


def test_state_file_survives_garbage(tmp_path, monkeypatch):
    """Битый JSON накопителя не должен уронить проверку — он просто сбрасывается."""
    path = tmp_path / "alert_state.json"
    path.write_text("{обрезано", encoding="utf-8")
    monkeypatch.setattr(web_alerts, "STATE_FILE", path)
    assert web_alerts.read_state() == {"rules": {}}
