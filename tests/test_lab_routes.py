"""Маршруты «лаборатории»: они должны быть доступны из общего диспетчера.

Отдельный файл-миксин (`web_routes_lab`) живёт по договору: возвращает True,
когда маршрут его. Пока хук не вставлен в `_api_get`/`_api_post`, любой
запрос нового блока упирается в «Неизвестный маршрут», и весь интерфейс
лаборатории — мёртвая разметка. Поэтому здесь проверяются ровно две вещи:
что маршрут доходит до блока и что чужой маршрут по-прежнему 404.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import studio_store as store
from redcat.quality import alerts
from redcat.web import web_alerts, web_data, web_handler, web_routes_lab


class _Route(web_handler.Handler):
    """Заглушка HTTP-слоя: ловим payload или текст ошибки и статус."""

    def __init__(self):
        self.payload = None
        self.error = None
        self.status = None

    def _send(self, obj, status=200, *a, **kw):
        self.payload = obj
        self.status = status

    def _error(self, message, status=400):
        self.error = message
        self.status = status


@pytest.fixture
def studio(tmp_path, monkeypatch):
    db = tmp_path / "studio.db"
    store.init(db)
    monkeypatch.setattr(web_routes_lab, "STUDIO_DB", db)
    monkeypatch.setattr(web_routes_lab, "BACKUP_DIR", tmp_path / "backups")
    # состояние оповещений — тоже временное: тест не должен греть настоящий
    # журнал в history/ и «помнить» срабатывания между прогонами
    monkeypatch.setattr(web_alerts, "STATE_FILE", tmp_path / "alert_state.json")
    return db


@pytest.fixture
def data(tmp_path, monkeypatch):
    """Собранная база с одной таблицей: Apart(id, price, title)."""
    db = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE Apart (id TEXT PRIMARY KEY, price REAL,"
                 " title TEXT)")
    for i in range(1, 6):
        conn.execute("INSERT INTO Apart VALUES (?,?,?)",
                     (str(i), float(i) * 100, f"квартира {i}"))
    conn.commit()
    conn.close()
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: db)
    monkeypatch.setattr(web_data, "DATA_DB", db)
    return db


def get(route, **params):
    r = _Route()
    r._api_get(route, {k: [str(v)] for k, v in params.items()})
    return r


def post(route, body):
    r = _Route()
    r._api_post(route, body)
    return r


# ── сам договор диспетчеризации ─────────────────────────────────────────────
def test_lab_route_is_served_and_stranger_still_404s(studio):
    r = get("saved_queries")
    assert r.error is None, r.error
    assert r.payload["items"] == []

    nope = get("zveryu_v_garahe")
    assert "Неизвестный маршрут" in nope.error
    assert nope.status == 404


def test_lab_post_route_is_served(studio):
    r = post("cron_check", {"spec": "0 9 * * 1-5"})
    assert r.error is None, r.error
    assert r.payload["ok"] is True
    assert "9" in r.payload["describe"]

    bad = post("cron_check", {"spec": "9:30 every monday"})
    assert bad.payload["ok"] is False and bad.payload["reason"]


# ── сохранённые запросы ─────────────────────────────────────────────────────
def test_saved_query_survives_save_run_and_counts(studio, data):
    saved = post("saved_query_save", {"name": "Цены", "db": "redcat",
                                      "sql": "SELECT price FROM Apart"})
    assert saved.error is None, saved.error
    assert saved.payload["saved"]["created"] is True

    run = post("saved_query_run", {"name": "Цены"})
    assert run.error is None, run.error
    assert run.payload["columns"] == ["price"]
    assert len(run.payload["rows"]) == 5

    listed = get("saved_queries")
    assert listed.payload["items"][0]["runs"] == 1


def test_write_sql_is_not_savable(studio):
    r = post("saved_query_save", {"name": "Гадость", "db": "redcat",
                                 "sql": "DELETE FROM Apart"})
    assert r.status == 400 and r.payload is None
    assert "SELECT" in r.error or "разреш" in r.error.lower()


# ── снимки ───────────────────────────────────────────────────────────────────
def test_snapshot_capture_then_diff_sees_the_removal(studio, data):
    cap = post("snapshot_capture", {"name": "Пятница", "table": "Apart",
                                    "key_field": "id"})
    assert cap.error is None, cap.error
    sid = cap.payload["saved"]["id"]

    conn = sqlite3.connect(data)
    conn.execute("DELETE FROM Apart WHERE id = '3'")
    conn.execute("UPDATE Apart SET price = 999 WHERE id = '1'")
    conn.commit()
    conn.close()

    diff = get("snapshot_diff", id=sid).payload
    assert diff["removed"] == 1 and diff["removed_keys"] == ["3"]
    assert diff["changed"] == 1
    assert diff["changes"][0]["fields"][0]["field"] == "price"

    rows = get("snapshot_rows", id=sid)
    assert len(rows.payload["rows"]) == 5


def test_snapshot_requires_a_name_or_sql(studio):
    r = post("snapshot_capture", {})
    assert r.status == 400 and "таблиц" in r.error


# ── связи между таблицами ───────────────────────────────────────────────────
def test_link_is_declared_and_checked(studio, data):
    saved = post("link_save", {"name": "Квартиры ↔ цены",
                               "left_source": "Apart", "left_field": "title",
                               "right_source": "Apart", "right_field": "id"})
    assert saved.error is None, saved.error
    lid = saved.payload["saved"]["id"]

    listed = get("link_list").payload["items"]
    assert [i["name"] for i in listed] == ["Квартиры ↔ цены"]

    check = get("link_check", id=lid)
    assert check.error is None, check.error
    assert check.payload["ok"] is True


# ── обработка записей ────────────────────────────────────────────────────────
def test_workflow_state_is_written_and_shown(studio, data):
    r = post("workflow_set", {"table": "Apart", "id": "3",
                              "status": "в работе", "assignee": "Николай",
                              "due": "2026-10-20"})
    assert r.error is None, r.error
    assert r.payload["state"]["status"] == "в работе"

    board = get("workflow_board").payload
    assert board["total"] == 1
    assert {"status": "в работе", "count": 1} in board["statuses"]
    assert board["assignees"] == {"Николай": 1}
    single = get("workflow_get", table="Apart", id="3")
    assert single.payload["state"]["assignee"] == "Николай"


def test_workflow_needs_table_and_id(studio):
    r = post("workflow_set", {"status": "готово"})
    assert r.status == 400 and "id" in r.error


# ── словарь полей ────────────────────────────────────────────────────────────
def test_dictionary_profiles_columns_and_accepts_notes(studio, data):
    view = get("dictionary_view", table="Apart")
    assert view.error is None, view.error
    fields = [c["field"] for c in view.payload["columns"]]
    assert fields == ["id", "price", "title"]
    assert view.payload["coverage"]["described"] == 0

    note = post("dict_note", {"table": "Apart", "field": "price",
                              "description": "рублей за объект"})
    assert note.error is None, note.error

    again = get("dictionary_view", table="Apart")
    assert again.payload["coverage"]["described"] == 1
    price = [c for c in again.payload["columns"] if c["field"] == "price"][0]
    assert price["description"] == "рублей за объект"


def test_dictionary_is_honest_when_base_missing(studio, tmp_path, monkeypatch):
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: tmp_path / "net-bazy.db")
    r = get("dictionary_view", table="Apart")
    assert r.payload["reason_kind"] == "empty"
    assert "не запускался" in r.payload["reason"]


# ── бэкапы ───────────────────────────────────────────────────────────────────
@pytest.fixture
def targets(tmp_path, monkeypatch, data, studio):
    """Разрешённые базы — только временные файлы этого теста.

    Иначе «backup_create» скопировал бы настоящие базы проекта, а
    восстановление с confirm затёрло бы рабочую redcat_data.db.
    """
    got = {"redcat_data": data, "studio": studio}
    monkeypatch.setattr(web_routes_lab, "BACKUP_TARGETS", got)
    return got


def test_backup_set_is_created_verifiable_and_prunable(targets):
    made = post("backup_create", {"label": "перед разборкой"})
    assert made.error is None, made.error
    assert made.payload["copied"] == 2
    stamp = made.payload["stamp"]

    listed = get("backup_list")
    assert [s["stamp"] for s in listed.payload["sets"]] == [stamp]
    assert sorted(listed.payload["targets"]) == ["redcat_data", "studio"]

    verify = get("backup_verify", stamp=stamp)
    assert verify.error is None, verify.error
    assert verify.payload["ok"] is True, verify.payload

    plan = post("backup_prune", {"keep": 0})
    assert plan.status == 400 and "keep" in plan.error


def test_restore_refuses_a_database_that_is_not_on_the_list(targets):
    made = post("backup_create", {"label": ""})
    stamp = made.payload["stamp"]
    r = post("backup_restore", {"stamp": stamp,
                                "target": "../../windows/win.ini"})
    assert r.status == 400
    assert "Можно вернуть" in r.error


def test_restore_without_confirm_only_plans(targets):
    made = post("backup_create", {"label": ""})
    size_before = targets["redcat_data"].stat().st_size
    r = post("backup_restore", {"stamp": made.payload["stamp"],
                                "target": "redcat_data"})
    assert r.error is None, r.error
    assert r.payload["planned"] is True and r.payload["written"] is False
    assert "confirm" in r.payload["reason"]
    assert targets["redcat_data"].stat().st_size == size_before


def test_restore_with_confirm_writes_and_keeps_a_safety_copy(targets, tmp_path):
    made = post("backup_create", {"label": ""})
    conn = sqlite3.connect(targets["redcat_data"])
    conn.execute("DELETE FROM Apart")
    conn.commit()
    conn.close()

    r = post("backup_restore", {"stamp": made.payload["stamp"],
                                 "target": "redcat_data", "confirm": True})
    assert r.error is None, r.error
    assert r.payload["written"] is True, r.payload

    back = sqlite3.connect(targets["redcat_data"])
    assert back.execute("SELECT COUNT(*) FROM Apart").fetchone()[0] == 5
    back.close()
    folder = tmp_path / "backups"
    assert list(folder.glob("pre_restore_*.db")), "живая база не скопирована"


# ── машина времени ──────────────────────────────────────────────────────────
def test_timetravel_reports_availability_without_a_history_table(studio, data):
    r = get("timetravel_availability", table="Apart")
    assert r.error is None, r.error
    assert r.payload["ok"] is False
    assert r.payload["reason_kind"] == "empty"
    assert "истории" in r.payload["reason"]


def test_timetravel_requires_table_and_id(studio):
    r = get("timetravel_asof", table="Apart")
    assert r.status == 400 and "id" in r.error


# ── оповещения ───────────────────────────────────────────────────────────────
def test_alert_rule_saves_and_appears_in_status(studio, data):
    saved = post("alert_save", {"name": "Пустой прайс", "kind": "filled",
                                "source": "Apart", "field": "price",
                                "op": "lt", "value": 90})
    assert saved.error is None, saved.error
    status = saved.payload["status"]
    assert [r["name"] for r in status["rules"]] == ["Пустой прайс"]
    assert status["counts"]["enabled"] == 1

    bad = post("alert_save", {"name": "Мимо", "kind": "чудо"})
    assert bad.status == 400 and "вид правила" in bad.error

    run = post("alert_run", {"id": saved.payload["saved"]["id"],
                             "notify": False})
    assert run.error is None, run.error
    assert run.payload["result"]["state"] in alerts.STATES

    gone = post("alert_delete", {"id": saved.payload["saved"]["id"]})
    assert gone.payload["deleted"] == 1


def test_alert_test_route_uses_the_delivery_channel(studio, monkeypatch):
    """Настоящий Telegram из теста не трогается: подменяется канал доставки."""
    sent = []

    def sink(text):
        sent.append(text)
        return {"ok": True}

    monkeypatch.setattr(web_alerts, "telegram_send", sink)
    r = post("alert_test", {})
    assert r.error is None, r.error
    assert r.payload["ok"] is True
    assert "проверка каналов" in sent[0]


# ── Обзор: плашка по всем блокам ─────────────────────────────────────────────
def test_lab_summary_counts_every_block(studio, data):
    post("saved_query_save", {"name": "Просто", "db": "redcat",
                              "sql": "SELECT 1 AS a"})
    r = get("lab_summary")
    assert r.error is None, r.error
    assert r.payload["saved_queries"]["saved_queries"] == 1
    assert r.payload["alerts"]["rules"] == 0
    assert r.payload["dictionary"]["notes"] == 0
    for key, value in r.payload.items():
        assert value.get("reason_kind") != "broken", (key, value)


def test_junk_numbers_are_400_not_500(studio):
    r = get("snapshot_rows", id="не-число")
    assert r.status == 400 and "id" in r.error
