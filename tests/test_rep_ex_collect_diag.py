"""ex_collect: фолбэк-диагноз «разница лотов» был мёртвым кодом.

Внутри collect() fallback обращается к item["left_rows"]/item["right_rows"],
но item строится с ключами rows_src/rows_rc — значит rd всегда 0 и строка
«разница лотов: …» никогда не попадает в «что странно» (CSV/MD отчёт
недоговаривает, почему ЖК стал проблемой, когда diagnose() смолчал).
"""
import types

from redcat.reporting import ex_collect
from redcat.web import webapp


SOURCE = "samolet_apartments"


def _fake_report():
    """Отчёт в формате webapp._cross_check_report: слева источник,
    справа Redcat. 100 строк против 92 — diagnose() молчит (8 лотов — шум),
    а классификатор поднимает ЖК как проблему по цене."""
    price_metric = {
        "left": 2_940_000, "left_n": 100,
        "right": 3_000_000, "right_n": 92,
        "diff_abs": -60_000, "diff_pct": -2.0,
    }
    return {
        "metrics": {"price": "price"},
        "items_by_class": {
            "critical": [],
            "warn": [{
                "key": "жк тест", "display": "ЖК Тест",
                "left_rows": 100, "right_rows": 92,
                "metrics": {"price": price_metric},
            }],
            "ok": [],
            "insufficient": [],
        },
    }


def _specs():
    return {SOURCE: types.SimpleNamespace(
        title="Самолёт (квартиры)",
        cross_check={"asymmetric": "source_higher",
                    "metrics": {"price": "price"}})}


def _run_collect(monkeypatch):
    monkeypatch.setattr(webapp, "_cross_check_report",
                        lambda key: _fake_report())
    monkeypatch.setattr(ex_collect, "_build_price_map",
                        lambda key, specs: {})
    problems, discounts, _failed = ex_collect.collect([SOURCE], 2.0, _specs(),
                                                      rows_tol=1, area_tol=1.0)
    return problems, discounts


def test_fallback_diag_includes_rows_difference(monkeypatch):
    problems, _ = _run_collect(monkeypatch)
    assert len(problems) == 1
    diag = "; ".join(problems[0]["diagnostics"])
    # цена: источник ниже на 2% — это diagnose() не пишет (asym),
    # но fallback обязан добавить расхождение по лотам: 100 - 92 = +8
    assert "расхождение по «Цена»" in diag
    assert "разница лотов: +8" in diag


def test_fallback_diag_no_rows_line_when_counts_equal(monkeypatch):
    rep = _fake_report()
    item = rep["items_by_class"]["warn"][0]
    item["left_rows"] = item["right_rows"] = 96
    item["metrics"]["price"]["left_n"] = item["metrics"]["price"]["right_n"] = 96
    monkeypatch.setattr(webapp, "_cross_check_report", lambda key: rep)
    monkeypatch.setattr(ex_collect, "_build_price_map",
                        lambda key, specs: {})
    problems, _, _failed = ex_collect.collect([SOURCE], 2.0, _specs(),
                                              rows_tol=1, area_tol=1.0)
    assert problems
    diag = "; ".join(problems[0]["diagnostics"])
    assert "разница лотов" not in diag
