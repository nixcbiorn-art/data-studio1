"""Правила оповещения умеют следить за медианой и квартилями.

Слой аналитики эти величины считает давно (`MEDIAN`, `PCT25`, `PCT75`
зарегистрированы в читаемом соединении), а слой оповещений принимал только
`min/max/sum/avg/count/distinct`. Выходило, что самое честное правило — «медианная
цена не провалилась» — поставить было нельзя, и человек ставил «средняя цена»,
которое врёт на любом выбросе: один лот за 100 млн утянет среднее так, что
правило зашумит, а половина рынка при этом не изменилась.

Здесь проверяется ровно это:

* правило `value` с `agg=median|p25|p75` measure считает, а не отвечает
  «неизвестная агрегатная функция»;
* на выбросе среднее прыгает, медиана — нет: это и есть причина, по которой за
  медианой следить можно, а за средним — часто нельзя;
* порог из данных для медианы отмеряется снизу, для верхнего квартиля — сверху;
* проект правила, построенный по медиане, принимается слоем оповещений и
  измеряться им же.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import alert_plan as ap
from redcat.data import studio_store as store
from redcat.quality import alerts


@pytest.fixture
def studio(tmp_path):
    db = tmp_path / "studio.db"
    store.init(db)
    return db


@pytest.fixture
def data(tmp_path):
    """Четыре цены: 100, 200, 300, 1000.

    Среднее — 400, медиана — 250, квартили — 175 и 475 (линейная интерполяция).
    Все четыре числа разные, поэтому видно, какую именно величину посчитал
    движок, а не «что-то среднее».
    """
    db = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE Flat (id TEXT, price REAL)")
    conn.executemany("INSERT INTO Flat VALUES (?,?)",
                     [("1", 100.0), ("2", 200.0), ("3", 300.0), ("4", 1000.0)])
    conn.commit()
    conn.close()
    return db


def _rule(**kw):
    base = {"name": "медиана цены", "kind": "value", "source": "Flat",
            "field": "price", "agg": "median", "op": "lt", "value": 200,
            "enabled": 1}
    base.update(kw)
    return base


def test_alerts_offer_median_and_quartiles():
    """Палитра агрегатов правила расходилась с палитрой аналитики.

    Экран берёт список из `alerts.AGGS`, поэтому «уметь посчитать» и «уметь
    выбрать» обязаны появиться в одном месте, а не в двух разных.
    """
    for agg in ("median", "p25", "p75"):
        assert agg in alerts.AGGS
        assert agg in alerts.AGG_LABELS


def test_rule_can_watch_the_median(data):
    got = alerts.measure(_rule(agg="median"), data)
    assert got["state"] == "measured", got
    assert got["value"] == 250.0
    assert "медиан" in got["subject"]


def test_rule_can_watch_each_quartile(data):
    low = alerts.measure(_rule(agg="p25", name="нижний квартиль"), data)
    high = alerts.measure(_rule(agg="p75", name="верхний квартиль"), data)
    assert (low["state"], low["value"]) == ("measured", 175.0)
    assert (high["state"], high["value"]) == ("measured", 475.0)


def test_a_saved_median_rule_is_valid_and_described(data, studio):
    """Правило проходит валидацию при сохранении и описывается по-человечески."""
    assert alerts.validate_rule(_rule()) is None
    saved = alerts.save_rule(studio, _rule())
    back = alerts.get_rule(studio, saved["id"])
    assert back["agg"] == "median"
    assert "медиан" in alerts.describe_rule(back)


def test_still_names_an_aggregation_it_does_not_have(data):
    got = alerts.measure(_rule(agg="stddev"), data)
    assert got["state"] == "broken"
    assert "stddev" in got["reason"]


def test_one_outlier_moves_the_mean_and_not_the_median(tmp_path):
    """Смысл блока: правило по среднему шумит на выбросе, по медиане — нет."""
    def make(path, prices):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE Flat (id TEXT, price REAL)")
        conn.executemany("INSERT INTO Flat VALUES (?,?)",
                         [(str(i), p) for i, p in enumerate(prices)])
        conn.commit()
        conn.close()
        return path

    before = make(tmp_path / "before.db", [100.0, 100.0, 100.0, 100.0])
    after = make(tmp_path / "after.db", [100.0, 100.0, 100.0, 10000.0])

    med_before = alerts.measure(_rule(), before)["value"]
    med_after = alerts.measure(_rule(), after)["value"]
    avg_before = alerts.measure(_rule(agg="avg"), before)["value"]
    avg_after = alerts.measure(_rule(agg="avg"), after)["value"]

    assert med_before == med_after == 100.0
    assert avg_after > avg_before * 5


def test_threshold_from_data_watches_the_median_from_below(data):
    got = ap.plan(data, "Flat", kind="value", field="price", agg="median",
                  pct=10)
    assert got["ok"] is True, got
    assert got["measured"] == 250.0
    assert got["op"] == "lt"
    assert got["suggested"] == 225.0
    assert got["rule"]["agg"] == "median"
    assert alerts.validate_rule(got["rule"]) is None


def test_threshold_from_data_watches_the_upper_quartile_from_above(data):
    """За верхним квартилем следят сверху: он плохой, когда раздулся."""
    got = ap.plan(data, "Flat", kind="value", field="price", agg="p75", pct=10)
    assert got["ok"] is True, got
    assert got["measured"] == 475.0
    assert got["op"] == "gt"
    assert got["suggested"] == 522.5


def test_median_threshold_becomes_a_rule_that_measures_the_same_number(data,
                                                                       studio):
    """Связка «порог из данных → правило → проверка» для медианы."""
    got = ap.plan(data, "Flat", kind="value", field="price", agg="median",
                  pct=10)
    saved = alerts.save_rule(studio, got["rule"])
    rule = alerts.get_rule(studio, saved["id"])
    measured = alerts.measure(rule, data)
    assert measured["state"] == "measured", measured
    assert measured["value"] == got["measured"]
    verdict = alerts.evaluate(rule, data)
    assert verdict["state"] == "ok", verdict
    assert verdict["fired"] is False
    # порог выше медианы — и правило срабатывает: значит следит именно медиана,
    # а не «что-то посчиталось»
    quiet = dict(rule, value=260)
    assert alerts.evaluate(quiet, data)["fired"] is True


def test_alert_plan_and_alerts_agree_on_aggregations():
    """Два списка агрегатов обязаны ходить пешком, а не врозь.

    `alert_plan` предлагает порог, `alerts` его принимает: разъедутся списки —
    и экран начнёт присылать правило, которое слой оповещений назовёт
    неизвестной агрегатной функцией.
    """
    assert tuple(ap.AGGS) == tuple(alerts.AGGS)
    assert set(ap.AGG_LABELS) == set(alerts.AGG_LABELS)
    assert set(ap.AGGS) <= set(alerts.AGG_EXPR) | {"distinct"}
