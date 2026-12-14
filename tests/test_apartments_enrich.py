"""Обогащение квартир данными ЖК (`_enrich_apartments_with_hc`).

После переезда на шлюз кабинета у ленты квартир нет `estate_id` — лот приходит
только с `housing_complex_slug`, а комплекс вклеивает в строку preprocess
дробления. Старый код искал ЖК строго по корпусу и на таких строках молча
останавливался, поэтому из таблицы пропали `housing_complex_name` и
`developer_name`, а правая панель студии упала на этом с HTTP 400 («нет
колонки «housing_complex_name»»). Здесь держим обе дороги: портал по корпусу и
шлюз по uuid комплекса.
"""
from __future__ import annotations

from redcat.collection.scrape_enrich import _enrich_apartments_with_hc

HC_UUID = "11111111-1111-1111-1111-111111111111"


def _hcs():
    return [{"id": HC_UUID, "name": "Алия", "developer_name": "Застройщик А"},
            {"id": "22222222-2222-2222-2222-222222222222", "name": "Бионика",
             "developer_name": "Застройщик Б"}]


def test_gateway_rows_keep_name_and_developer():
    """Строка с uuid комплекса, без корпуса: название и застройщик обязаны быть."""
    apts = [{"id": "a1", "housing_complex_id": HC_UUID, "price": 1}]
    _enrich_apartments_with_hc({"apartments": apts,
                                "apartments_estates": [],
                                "housing_complexes": _hcs()})
    assert apts[0]["housing_complex_name"] == "Алия"
    assert apts[0]["developer_name"] == "Застройщик А"


def test_works_without_estates_at_all():
    """Пустой apartments_estates — не повод ничего не заполнять."""
    apts = [{"id": "a1", "housing_complex_id": HC_UUID}]
    _enrich_apartments_with_hc({"apartments": apts,
                                "apartments_estates": [],
                                "housing_complexes": _hcs()})
    assert apts[0].get("housing_complex_name") == "Алия", (
        "без corpora таблица обязана остаться с названием ЖК — на нём держатся "
        "связь студии и отчёты по застройщикам")


def test_portal_path_still_wins_by_estate():
    """Регрессия на портал: estate_id → корпус → ЖК, числовые id."""
    apts = [{"id": 7, "estate_id": 2279}]
    estates = [{"estate_id": 2279, "housing_complex_id": 770}]
    hcs = [{"id": 770, "name": "Старый ЖК", "developer_name": "Девелопер"}]
    _enrich_apartments_with_hc({"apartments": apts,
                               "apartments_estates": estates,
                               "housing_complexes": hcs})
    assert apts[0]["housing_complex_id"] == 770
    assert apts[0]["housing_complex_name"] == "Старый ЖК"
    assert apts[0]["developer_name"] == "Девелопер"


def test_unknown_complex_is_left_alone():
    """Комплекса нет в справочнике — не выдумываем название и не пишем пустое."""
    apts = [{"id": "a1", "housing_complex_id": "99999999-9999-9999-9999-999999999999"}]
    _enrich_apartments_with_hc({"apartments": apts,
                               "apartments_estates": [],
                               "housing_complexes": _hcs()})
    assert "housing_complex_name" not in apts[0]
    assert apts[0]["housing_complex_id"] == "99999999-9999-9999-9999-999999999999"


def test_existing_developer_is_not_overwritten():
    apts = [{"id": "a1", "housing_complex_id": HC_UUID, "developer_name": "Свой"}]
    _enrich_apartments_with_hc({"apartments": apts,
                               "apartments_estates": [],
                               "housing_complexes": _hcs()})
    assert apts[0]["developer_name"] == "Свой"


def test_gateway_catalog_developer_alias():
    """На шлюзе застройщик — `developer`, а в квартирнной таблице поле обязано
    назваться по-прежнему `developer_name`: на нём держатся coverage, отчёты и
    фильтры витрины."""
    apts = [{"id": "a1", "housing_complex_id": HC_UUID}]
    hcs = [{"id": HC_UUID, "name": "Алия", "developer": "ГК ТОЧНО"}]
    _enrich_apartments_with_hc({"apartments": apts,
                               "apartments_estates": [],
                               "housing_complexes": hcs})
    assert apts[0]["developer_name"] == "ГК ТОЧНО"
    assert "developer" not in apts[0]
