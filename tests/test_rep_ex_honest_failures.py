"""Честность отчёта проблемных ЖК при отказе сверки.

ex_collect.collect() ловил исключение каждого источника и молча шёл дальше;
если падали ВСЕ источники, export_problem_jc писал «✅ Проблем не найдено» —
зелёное состояние без единой выполненной проверки. Нарушение контракта
честности: пустой результат обязан назвать причину.
"""
import types

import pytest

from redcat.reporting import ex_collect
from redcat.reporting.ex_output import write_markdown
from redcat.web import webapp


SOURCE_OK = "samolet_apartments"
SOURCE_BAD = "a101_apartments"


def _specs():
    return {
        SOURCE_OK: types.SimpleNamespace(title="Самолёт", cross_check={}),
        SOURCE_BAD: types.SimpleNamespace(title="А101", cross_check={}),
    }


def _fake_ok_report():
    return {"metrics": {}, "items_by_class": {
        "critical": [], "warn": [], "ok": [], "insufficient": []}}


def test_collect_names_failed_sources(monkeypatch):
    def fake(key):
        if key == SOURCE_BAD:
            raise RuntimeError("база не найдена")
        return _fake_ok_report()

    monkeypatch.setattr(webapp, "_cross_check_report", fake)
    monkeypatch.setattr(ex_collect, "_build_price_map",
                        lambda key, specs: {})

    problems, discounts, failed = ex_collect.collect(
        [SOURCE_OK, SOURCE_BAD], 2.0, _specs(), rows_tol=1, area_tol=1.0)

    assert problems == [] and discounts == []
    # отказ обязан быть назван, а не проглочен
    assert [k for k, _ in failed] == [SOURCE_BAD]
    assert "база не найдена" in failed[0][1]


def test_markdown_with_failures_does_not_claim_clean(tmp_path):
    path = tmp_path / "problem_jc.md"
    write_markdown([], [], path, 2.0, 1, 1.0,
                   [SOURCE_OK, SOURCE_BAD], {},
                   failed=[(SOURCE_BAD, "RuntimeError: база не найдена")])
    text = path.read_text(encoding="utf-8")
    assert "✅ Проблем не найдено" not in text
    assert "сверка не выполнена" in text
    assert "база не найдена" in text


def test_markdown_without_failures_still_reports_clean(tmp_path):
    path = tmp_path / "problem_jc.md"
    write_markdown([], [], path, 2.0, 1, 1.0, [SOURCE_OK], {})
    text = path.read_text(encoding="utf-8")
    assert "✅ Проблем не найдено" in text
