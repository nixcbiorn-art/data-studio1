"""Печатный отчёт: несколько сохранённых запросов — одной страницей А4.

Смысл блока не в том, чтобы ещё раз посчитать SELECT, а в том, чтобы
результат можно было отдать человеку: печать, PDF, письмо в чат. Поэтому
движок умеет ровно три вещи — собрать секции из запросов, честно показать
ту секцию, которая не собралась, и отдать самодостаточный HTML без скриптов.

Здесь же проверяется, что отчёт не обходит guard: в отчёт нельзя положить
UPDATE, даже «просто сохранив».
"""

from __future__ import annotations

import json
import re
import sqlite3

import pytest

from redcat.data import saved_queries, studio_store as store
from redcat.reporting import printable as pr


@pytest.fixture
def studio(tmp_path):
    db = tmp_path / "studio.db"
    store.init(db)
    return db


@pytest.fixture
def data(tmp_path):
    """Собранная база с двумя таблицами: отчёт будет считать по ним."""
    db = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE apartments (id TEXT, district TEXT, price REAL)")
    conn.executemany("INSERT INTO apartments VALUES (?,?,?)", [
        ("1", "центр", 9_000_000), ("2", "спальный", 6_000_000),
        ("3", "центр", 11_000_000), ("<b>странная</b>", "прочие", 1_000)])
    conn.commit()
    conn.close()
    return db


def resolver(data):
    return lambda db_id: data


# ── хранение ────────────────────────────────────────────────────────────────
def test_report_is_created_once_and_updated_by_name(studio):
    blocks = pr.clean_blocks([{"query_id": 1}])
    saved = pr.save_report(studio, {"name": "понедельник", "title": "Сводка",
                                   "note": "для планёрки", "blocks": blocks})
    assert saved["created"] is True and saved["id"]

    again = pr.save_report(studio, {"name": "понедельник", "title": "Сводка 2",
                                   "blocks": blocks})
    assert again["created"] is False and again["id"] == saved["id"]

    items = pr.list_reports(studio)
    assert len(items) == 1
    assert items[0]["title"] == "Сводка 2"
    assert items[0]["blocks"] == blocks       # состав лежит структурой


def test_report_needs_a_name_and_at_least_one_section(studio):
    with pytest.raises(ValueError):
        pr.save_report(studio, {"name": "  ", "blocks": [{"query_id": 1}]})
    with pytest.raises(ValueError):
        pr.save_report(studio, {"name": "пустышка", "blocks": []})


def test_deleting_a_report_removes_only_it(studio):
    one = pr.save_report(studio, {"name": "раз", "blocks": [{"query_id": 1}]})
    pr.save_report(studio, {"name": "два", "blocks": [{"query_id": 2}]})
    assert pr.delete_report(studio, one["id"]) == 1
    assert [i["name"] for i in pr.list_reports(studio)] == ["два"]


def test_counts_tells_the_overview_how_many_reports_exist(studio):
    assert pr.counts(studio) == {"reports": 0}
    pr.save_report(studio, {"name": "раз", "blocks": [{"query_id": 1}]})
    assert pr.counts(studio) == {"reports": 1}


# ── сборка секций ───────────────────────────────────────────────────────────
def test_build_runs_saved_queries_through_the_guard(studio, data):
    q = saved_queries.save(studio, "по районам", "redcat",
                           "SELECT district, COUNT(*) n FROM apartments"
                           " GROUP BY district ORDER BY n DESC", "кто сколько")
    got = pr.build(studio, [{"query_id": q["id"]}], resolver(data),
                   title="Сводка по районам")
    assert got["ok"] is True
    section = got["sections"][0]
    assert section["title"] == "по районам"
    assert [r["district"] for r in section["rows"]][0] == "центр"
    assert got["counts"]["sections"] == 1
    assert got["counts"]["rows"] == len(section["rows"])


def test_build_accepts_a_loose_sql_too(studio, data):
    got = pr.build(studio, [{"db": "redcat", "sql":
                             "SELECT COUNT(*) total FROM apartments",
                             "title": "Всего лотов"}], resolver(data))
    assert got["sections"][0]["title"] == "Всего лотов"
    assert got["sections"][0]["rows"][0]["total"] == 4


def test_build_refuses_to_store_a_write_query(studio):
    with pytest.raises(ValueError) as e:
        pr.save_report(studio, {"name": "плохо",
                                "blocks": [{"db": "redcat",
                                            "sql": "DELETE FROM apartments"}]})
    assert "SELECT" in str(e.value) or "только" in str(e.value)


def test_failed_section_is_named_not_hidden(studio, data, tmp_path):
    missing = tmp_path / "нет_базы.db"
    got = pr.build(studio, [
        {"db": "redcat", "sql": "SELECT 1 AS one", "title": "есть"},
        {"db": "external", "sql": "SELECT 1 AS one", "title": "нет"}],
        lambda db_id: missing if db_id == "external" else data)
    assert got["ok"] is False
    broken = [s for s in got["sections"] if s.get("error")]
    assert broken and broken[0]["error_kind"] == "broken"
    assert broken[0]["title"] == "нет"
    # сбойная секция не тянет за собой остальное: годная остаётся годной
    assert got["sections"][0]["rows"] == [{"one": 1}]


def test_unknown_saved_query_is_an_error_not_an_empty_section(studio, data):
    got = pr.build(studio, [{"query_id": 404}], resolver(data))
    assert got["ok"] is False
    assert got["sections"][0]["error_kind"] == "broken"
    assert "запрос" in got["sections"][0]["error"].lower()


def test_truncation_is_reported_per_section(studio, data):
    got = pr.build(studio, [{"db": "redcat",
                             "sql": "SELECT id FROM apartments",
                             "title": "список"}], resolver(data), limit=2)
    section = got["sections"][0]
    assert section["truncated"] is True and section["limit"] == 2


# ── html ────────────────────────────────────────────────────────────────────
def test_html_is_a_whole_printable_page_without_scripts(studio, data):
    got = pr.build(studio, [{"db": "redcat",
                             "sql": "SELECT district FROM apartments",
                             "title": "районы"}], resolver(data),
                   title="Отчёт на понедельник", note="для планёрки")
    html = pr.to_html(got)
    assert html.lower().startswith("<!doctype html>")
    assert "@page" in html and "@media print" in html
    assert "<script" not in html.lower()
    assert "Отчёт на понедельник" in html and "для планёрки" in html


def test_html_escapes_data_and_keeps_a_broken_section_visible(studio, data,
                                                              tmp_path):
    got = pr.build(studio, [{"db": "redcat",
                             "sql": "SELECT district, id FROM apartments"
                                    " WHERE id LIKE '%ранная%'",
                             "title": "странности"}], resolver(data))
    html = pr.to_html(got)
    assert "&lt;b&gt;странная&lt;/b&gt;" in html
    assert "<b>странная</b>" not in html

    bad = pr.build(studio, [{"db": "redcat", "sql": "SELECT 1",
                             "title": "нечего"}],
                   lambda db_id: tmp_path / "не_собрано.db")
    html = pr.to_html(bad)
    assert "не собрана" in html or "не найдена" in html
    assert "не выполнена" in html


def test_html_marks_truncated_rows_with_the_limit(studio, data):
    got = pr.build(studio, [{"db": "redcat",
                             "sql": "SELECT id FROM apartments",
                             "title": "список"}], resolver(data), limit=2)
    assert "обрезано лимитом 2" in pr.to_html(got)


def test_html_declines_rows_and_sections(studio, data):
    """«1 строк» на распечатке читают как опечатку в данных, а не в тексте."""
    one = pr.build(studio, [{"db": "redcat",
                             "sql": "SELECT district FROM apartments"
                                    " WHERE id = '1'",
                             "title": "одна"}], resolver(data))
    html = pr.to_html(one)
    # «строк» как целое слово: «1 строка» подстрокой проходит, и это правильно
    assert "1 строка" in html and not re.search(r"\d+ строк\b", html)
    assert "1 секция" in html and not re.search(r"\d+ секций\b", html)

    four = pr.build(studio, [{"db": "redcat",
                              "sql": "SELECT id FROM apartments",
                              "title": "все"}], resolver(data))
    assert "4 строки" in pr.to_html(four)

    two = pr.build(studio, [{"db": "redcat", "sql": "SELECT id FROM apartments",
                             "title": "раз"},
                            {"db": "redcat", "sql": "SELECT district FROM apartments",
                             "title": "два"}], resolver(data))
    # 8 строк — «строк», а не «строка»: числительное после существительного
    assert "8 строк" in pr.to_html(two)
    assert "2 секции" in pr.to_html(two)


def test_json_blocks_survive_the_round_trip(studio, data):
    blocks = [{"query_id": 1}, {"db": "stats", "sql": "SELECT 1 AS one;"}]
    canonical = pr.clean_blocks(blocks)
    pr.save_report(studio, {"name": "микс", "blocks": blocks})
    stored = pr.list_reports(studio)[0]
    # храним канонический вид: `title` всегда есть, `;` снят, база названа —
    # иначе читателю отчёта пришлось бы догадываться
    assert stored["blocks"] == canonical
    assert pr.clean_blocks(canonical) == canonical      # повтор ничего не меняет
    assert json.dumps(stored["blocks"])                  # сериализуется обратно


# ── маршруты: экран зовёт их по имени, страница печати открывается по ссылке ──
from redcat.web import web_alerts, web_data, web_handler, web_routes_lab  # noqa: E402


class _Route(web_handler.Handler):
    """Заглушка HTTP-слоя: ловим payload, ctype и текст ошибки."""

    def __init__(self):
        self.payload = None
        self.ctype = None
        self.error = None
        self.status = None

    def _send(self, obj, status=200, content_type="application/json", *a, **kw):
        self.payload = obj
        self.status = status
        self.ctype = content_type

    def _error(self, message, status=400):
        self.error = message
        self.status = status


@pytest.fixture
def lab(studio, data, tmp_path, monkeypatch):
    for module in (web_routes_lab, web_data):
        for attr, value in (("STUDIO_DB", studio), ("DATA_DB", data),
                            ("EXTERNAL_DB", tmp_path / "external.db"),
                            ("STATS_DB", tmp_path / "run_stats.db")):
            if hasattr(module, attr):
                monkeypatch.setattr(module, attr, value)
    monkeypatch.setattr(web_routes_lab, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(web_alerts, "STATE_FILE", tmp_path / "alert_state.json")
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: data)
    return studio


def _get(route, **params):
    r = _Route()
    r._api_get(route, {k: [str(v)] for k, v in params.items()})
    return r


def _post(route, body):
    r = _Route()
    r._api_post(route, body)
    return r


def test_report_save_and_list_go_through_the_dispatcher(lab, data):
    q = saved_queries.save(lab, "районы", "redcat",
                           "SELECT district FROM apartments GROUP BY district")
    r = _post("report_save", {"name": "планёрка", "title": "Сводка районов",
                              "blocks": [{"query_id": q["id"]}]})
    assert r.error is None, r.error
    assert r.payload["saved"]["sections"] == 1

    listed = _get("report_list")
    assert listed.payload["items"][0]["name"] == "планёрка"


def test_report_page_answers_with_html(lab, data):
    q = saved_queries.save(lab, "районы", "redcat",
                           "SELECT district, COUNT(*) n FROM apartments"
                           " GROUP BY district")
    _post("report_save", {"name": "планёрка", "title": "Сводка районов",
                          "note": "к утру", "blocks": [{"query_id": q["id"]}]})
    rid = _get("report_list").payload["items"][0]["id"]

    page = _get("report_page", report_id=rid)
    assert page.error is None, page.error
    assert page.ctype.startswith("text/html")
    assert "Сводка районов" in page.payload
    assert "<script" not in page.payload.lower()


def test_report_page_can_run_a_single_saved_query(lab, data):
    q = saved_queries.save(lab, "сколько лотов", "redcat",
                           "SELECT COUNT(*) n FROM apartments")
    page = _get("report_page", query_id=q["id"], title="Одной строкой")
    assert page.ctype.startswith("text/html")
    assert "Одной строкой" in page.payload and "71806" not in page.payload


def test_report_page_names_a_missing_report(lab):
    r = _get("report_page", report_id=999)
    assert "отчёт" in (r.error or "").lower() and r.status == 404


def test_report_page_refuses_a_write_query_from_a_loose_block(lab, data):
    r = _get("report_page", sql="DROP TABLE apartments", db="redcat")
    assert r.payload is None and r.status == 400


def test_report_delete_leaves_the_rest(lab, data):
    a = _post("report_save", {"name": "раз", "blocks": [
        {"db": "redcat", "sql": "SELECT 1 AS one"}]})
    _post("report_save", {"name": "два", "blocks": [
        {"db": "redcat", "sql": "SELECT 2 AS two"}]})
    gone = _post("report_delete", {"id": a.payload["saved"]["id"]})
    assert gone.payload["deleted"] == 1
    assert [i["name"] for i in _get("report_list").payload["items"]] == ["два"]


def test_lab_summary_counts_reports(lab, data):
    _post("report_save", {"name": "раз", "blocks": [
        {"db": "redcat", "sql": "SELECT 1 AS one"}]})
    summary = _get("lab_summary").payload
    assert summary["reports"]["reports"] == 1
