"""`GET /api/health` — одна сводка «что сегодня не читается».

Пользователю не нужно открывать пять вкладок, чтобы обнаружить, что
история запусков не читается, лента молчит из-за залокированной базы, а
воркер фида упал с исключением. Каждый этот факт уже где-то живёт
(`web_data.read_errors()`, `web_stream_feed.get_stats()`, `api_guard`), но
нигде не собирается вместе.

Разделяем два списка: `problems` — сломанное чтение или упавший воркер
(`ok=False`), `notes` — состояние, которое сбоем не является (данные ещё не
собраны, история пуста). «Всё чисто» допускается только когда problems
пуст, и отчёт обязан перечислить, что именно было проверено.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from redcat.core import api_guard
from redcat.quality import drift
from redcat.web import web_data, web_filters, web_health, web_stream_feed


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Детерминированные заглушки: базы во временной папке, фид молчаливый,
    guard без блокировок, прогон не учитывается."""
    data_db = tmp_path / "redcat_data.db"
    monkeypatch.setattr(web_health, "DATA_DB", data_db)
    monkeypatch.setattr(web_health, "STATS_DB", tmp_path / "run_stats.db")
    monkeypatch.setattr(web_stream_feed, "get_stats", lambda: {
        "last_poll": None, "sources": 0, "unreadable": {}, "removed": [],
        "last_error": None, "total_new": 0,
    })
    monkeypatch.setattr(api_guard, "blocked_count", lambda: 7)
    monkeypatch.setattr(api_guard, "status_text", lambda: "guard: только чтение")
    monkeypatch.setattr(web_health, "_run_note", lambda: None)
    web_data._READ_ERRORS.clear()
    drift._READ_ERRORS.clear()
    web_filters._FILTER_NOTES.clear()
    yield {"data_db": data_db}
    web_data._READ_ERRORS.clear()
    drift._READ_ERRORS.clear()
    web_filters._FILTER_NOTES.clear()


def _feed(monkeypatch, **kw):
    stats = {"last_poll": None, "sources": 0, "unreadable": {},
             "removed": [], "last_error": None, "total_new": 0}
    stats.update(kw)
    monkeypatch.setattr(web_stream_feed, "get_stats", lambda: dict(stats))


def test_clean_env_has_no_problems(env):
    res = web_health.collect()
    assert res["problems"] == [], res
    assert res["ok"] is True


def test_report_is_json_serializable(env):
    json.dumps(web_health.collect(), ensure_ascii=False)


def test_report_names_what_it_checked(env):
    """«Всё чисто» без списка проверенного — то же самое, что тишина."""
    res = web_health.collect()
    assert res["checked"], "отчёт обязан сказать, что именно смотрели"


def test_read_error_becomes_a_problem_named_by_reason(env):
    web_data._READ_ERRORS["runs_history"] = "DatabaseError: file is not a database"
    res = web_health.collect()
    assert res["ok"] is False
    assert any("runs_history" in p for p in res["problems"]), res["problems"]
    assert any("not a database" in p for p in res["problems"])


def test_drift_history_failure_is_a_problem(env):
    """Динамика заполненности живёт в тех же базах — её сбой тоже проблема."""
    drift._READ_ERRORS["completeness_history:complexes"] = \
        "база «run_stats.db» не читается — DatabaseError: file is not a database"
    res = web_health.collect()
    assert res["ok"] is False
    assert any("completeness_history:complexes" in p for p in res["problems"])
    assert res["read_errors"]["completeness_history:complexes"]
    assert any("заполненност" in c for c in res["checked"]), res["checked"]


def test_drift_clean_history_adds_a_check_not_a_problem(env):
    res = web_health.collect()
    assert res["problems"] == []
    assert res["read_errors"] == {}
    assert any("заполненност" in c for c in res["checked"])


def test_feed_unreadable_source_is_a_problem(env, monkeypatch):
    _feed(monkeypatch, last_poll=_now(), sources=3,
          unreadable={"buildings": "OperationalError: database is locked"})
    res = web_health.collect()
    assert res["ok"] is False
    assert any("buildings" in p for p in res["problems"]), res["problems"]


def test_feed_worker_exception_is_a_problem(env, monkeypatch):
    _feed(monkeypatch, last_error="RuntimeError: воркер упал")
    res = web_health.collect()
    assert any("воркер упал" in p for p in res["problems"]), res["problems"]


def test_removed_sources_are_reported(env, monkeypatch):
    _feed(monkeypatch, last_poll=_now(), sources=1, removed=["old_feed"])
    res = web_health.collect()
    assert any("old_feed" in p for p in res["problems"]), res["problems"]


def test_stale_feed_is_a_problem_not_silence(env, monkeypatch):
    """Воркер молчит 40 минут при шаге в 2 минуты: за это время
    «изменений нет» было неправдой."""
    monkeypatch.setattr(web_health, "FEED_STALE_SECONDS", 300)
    _feed(monkeypatch, last_poll="2026-10-16T00:00:00", sources=5)
    res = web_health.collect()
    assert res["ok"] is False
    assert any("лента" in p for p in res["problems"]), res["problems"]


def test_fresh_feed_is_not_a_problem(env, monkeypatch):
    _feed(monkeypatch, last_poll=_now(), sources=5)
    assert web_health.collect()["problems"] == []


def test_unpolled_feed_with_sources_is_a_problem(env, monkeypatch):
    """Источники есть, а опроса не было ни разу — воркер не стартовал."""
    _feed(monkeypatch, sources=4)
    res = web_health.collect()
    assert any("не отработал" in p for p in res["problems"]), res["problems"]


def test_missing_data_db_is_a_note_not_a_problem(env):
    res = web_health.collect()
    assert res["ok"] is True, res["problems"]
    assert any("не найдена" in n for n in res["notes"]), res["notes"]


def test_existing_databases_are_listed_with_sizes(env):
    env["data_db"].write_text("x", encoding="utf-8")
    res = web_health.collect()
    got = {d["name"]: d for d in res["databases"]}
    assert got["redcat_data.db"]["exists"] is True
    assert got["redcat_data.db"]["size"] == 1
    assert got["run_stats.db"]["exists"] is False


def test_guard_state_is_exposed(env):
    res = web_health.collect()
    assert res["guard"]["blocked"] == 7
    assert res["guard"]["text"] == "guard: только чтение"


def test_endpoint_returns_the_report(env):
    from redcat.web.web_routes_get import GetRoutes

    class _Harness(GetRoutes):
        def __init__(self):
            self.sent = None

        def _send(self, payload, *a, **kw):
            self.sent = payload
            return payload

    route = _Harness()
    route._api_get("health", {})
    assert {"ok", "problems", "notes", "feed", "guard", "checked"} <= set(route.sent)


def test_dropped_filter_is_a_problem(env):
    web_filters._FILTER_NOTES["virtual_filter:apartments:developer_name"] = \
        "условие «developer_name» по «apartments» не наложить: таблица связи не читается"
    res = web_health.collect()
    assert res["ok"] is False
    assert any("developer_name" in p for p in res["problems"]), res["problems"]


def test_no_dropped_filters_adds_a_check_not_a_problem(env):
    res = web_health.collect()
    assert res["problems"] == []
    assert any("фильтров" in c for c in res["checked"]), res["checked"]


def test_unverified_columns_use_a_different_label(env):
    """Не наложенное условие и непроверенное — разные беды: одно сужает
    выдачу, другое не ручается, что поле существует."""
    web_filters._FILTER_NOTES["columns:apartments"] = \
        "колонки «apartments» не читается — имена полей в фильтрах не проверены"
    res = web_health.collect()
    assert any("фильтры не проверены" in p for p in res["problems"]), res["problems"]
    assert not any("фильтр не наложен" in p for p in res["problems"]), res["problems"]


# ────────────────────────────────────────────────────────────────
#  CLI: python -m redcat.tools.health
# ────────────────────────────────────────────────────────────────
def _report(**kw):
    base = {"ok": True, "problems": [], "notes": [], "checked": ["базы"],
            "read_errors": {}, "feed": {"sources": 0, "last_poll": None},
            "databases": [], "guard": {"blocked": 3, "text": "только чтение"},
            "server_time": "2026-10-16T19:00:00"}
    base.update(kw)
    return base


def test_cli_names_every_problem():
    from redcat.tools import health
    text = health.render(_report(problems=["не читается runs_history: базабита"],
                                 ok=False))
    assert "не читается runs_history" in text


def test_cli_clean_run_says_so_and_lists_checks():
    """«Замечаний нет» должно быть сказано вслух и с перечнем проверок."""
    from redcat.tools import health
    text = health.render(_report(checked=["базы", "лента"]))
    assert "нет" in text and "базы" in text and "лента" in text


def test_cli_exit_codes(env, monkeypatch, capsys):
    from redcat.tools import health
    assert health.main([]) == 0
    monkeypatch.setattr(web_health, "collect",
                        lambda: {"ok": False, "problems": ["x"]})
    assert health.main([]) == 1
    monkeypatch.setattr(web_health, "collect",
                        _boom)
    assert health.main([]) == 2
    assert "не собран" in capsys.readouterr().out


def test_cli_json_is_parseable(env, monkeypatch, capsys):
    from redcat.tools import health
    assert health.main(["--json"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["ok"] is True


def _boom():
    raise RuntimeError("нет модуля")


def _now() -> str:
    from datetime import datetime
    return datetime.now().isoformat(timespec="seconds")
