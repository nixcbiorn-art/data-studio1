# -*- coding: utf-8 -*-
"""Привязка источника к объектам, которые уже есть на сайте (`report.anchor`).

Проверяет не «угадали ли поле», а правило, ради которого привязка и затевалась:
роль названия решается по СОВПАДЕНИЮ ЗНАЧЕНИЙ с заведённым ЖК, а не по имени
колонки. Тот же дефект, что описан в FEED-RAW-MAPPING-2026-10-22: у
`JKSchema.Id` категория `id`, но это id комплекса, а настоящий ключ называется
`ExternalId` — по имени колонки этого не различить.
"""
from __future__ import annotations

from redcat.sources import spec_autogen as sa

REF = sa.reference_from([
    "Счастье в Казани", "5 Континентов", "Атмосфера", "Квартал Текстура",
    "7Я", "Спутник", "Гранель Даниловский", "Река",
])


def _flats(rows: list) -> list:
    return [dict(r) for r in rows]


def test_anchor_selects_column_by_values_not_by_name():
    """Колонка с дурацким именем, но с настоящими названиями — и есть название."""
    flats = _flats([
        {"JKSchema.Id": "11", "JKSchema.House.Name": "Счастье в Казани, корпус К7",
         "price.value": "12 000 000"},
        {"JKSchema.Id": "11", "JKSchema.House.Name": "Счастье в Казани, корпус К5",
         "price.value": "13 000 000"},
        {"JKSchema.Id": "12", "JKSchema.House.Name": "5 Континентов 3 очередь",
         "price.value": "9 000 000"},
    ])
    a = sa.find_name_anchor(flats, reference=REF)
    assert a["column"] == "JKSchema.House.Name", a["candidates"]
    assert a["matched"] == 3 and a["coverage"] == 1.0
    assert a["examples"][0]["how"] == "contains"
    assert "Счастье в Казани" in a["site_names"]


def test_anchor_fills_name_field_and_reports_why():
    flats = _flats([{"complex": "Река", "id": "1"}, {"complex": "Атмосфера", "id": "2"},
                    {"complex": "Спутник", "id": "3"}])
    spec = {"id_field": "id", "name_field": ""}
    notes: list = []
    sa._apply_anchor(spec, sa.find_name_anchor(flats, reference=REF), notes)
    assert spec["name_field"] == "complex"
    kind = [n for n in notes if n["kind"] == "anchor"]
    assert kind and kind[0]["level"] == "ok" and "3 из 3" in kind[0]["text"]


def test_id_column_is_never_made_the_name():
    """Якорь по значениям и поле идентификатора — одна колонка: название не ставим.

    Случай не выдуманный: у Cian-фидов `ExternalId` уникален, а `Description`
    один на весь фид, и словарь уже подставлял id в роль названия (правка 2 из
    generator_fixes).
    """
    flats = _flats([{"name": "Счастье в Казани", "id": "1"},
                    {"name": "5 Континентов", "id": "2"}])
    spec = {"id_field": "name", "name_field": ""}
    notes: list = []
    sa._apply_anchor(spec, sa.find_name_anchor(flats, reference=REF), notes)
    assert spec["name_field"] == ""
    assert any(n["level"] == "info" for n in notes)


def test_one_match_of_many_values_is_not_an_anchor():
    """Покрытие важнее факта «нашлось».

    В прогоне 22.10 у `manager.forma` единственной «совпавшей» колонкой вышел
    `water-supply`: одно значение похоже на название, остальные 128 — про
    водоснабжение. Без правила «не меньше двух и покрытие ≥50 %» якорь
    продавал бы служебную колонку как поле названия.
    """
    flats = _flats([{"water-supply": "Счастье в Казани"}] +
                   [{"water-supply": f"центральное {i}"} for i in range(2, 40)])
    a = sa.find_name_anchor(flats, reference=REF)
    assert a["column"] == "", a["candidates"]


def test_noise_values_do_not_anchor():
    """Номер и слово-тип — не название: «7» ≠ ЖК «7Я», «квартал» ≠ «Квартал Текстура»."""
    for value in ("7", "квартал", "ЖК", "корпус 3"):
        assert sa._anchor_hit(value, REF) == (None, 0.0, ""), value


def test_single_name_with_many_records_suspends_the_record_level():
    """Кластер <complex>: название комплекса одно, а записей заявлено много.

    25 спек из 179 стояли с `xml_record_tag: complex` и давали по одной строке
    на фид. Якорь видит это по одному уникальному названию при сотнях записей и
    говорит человеку, куда менять тег, — признак важнее самого совпадения.
    """
    flats = _flats([{"JKSchema.Name": "Счастье в Казани", "flat_id": str(i)}
                    for i in range(1, 4)])
    a = sa.find_name_anchor(flats, reference=REF, total_hint=1801)
    assert a["single_value_suspicion"] is True
    spec = {"id_field": "flat_id", "name_field": "JKSchema.Name",
            "xml_record_tag": "complex"}
    notes: list = []
    sa._apply_anchor(spec, a, notes, total=1801)
    warn = [n for n in notes if n["kind"] == "records" and n["level"] == "warn"]
    assert warn and "xml_record_tag" in warn[0]["text"]


def test_no_reference_is_reported_not_silenced():
    """Без собранной базы привязка пропускается вслух, а спек остаётся угаданной."""
    empty = sa.reference_from([])
    a = sa.find_name_anchor([{"name": "Что-то"}], reference=empty)
    assert a["available"] is False
    spec = {"name_field": "name", "id_field": "id"}
    notes: list = []
    sa._apply_anchor(spec, a, notes)
    assert spec["name_field"] == "name"
    assert any(n["kind"] == "anchor" and n["level"] == "info" for n in notes)


def test_unanchored_columns_reach_the_report():
    """Экрану сопоставления нужны не только победитель, но и молчавшие колонки."""
    flats = _flats([{"complex": "Река", "ceiling_height": "3.1", "id": "1"},
                    {"complex": "Спутник", "ceiling_height": "2.8", "id": "2"}])
    a = sa.find_name_anchor(flats, reference=REF)
    assert a["column"] == "complex"
    assert {"column": "ceiling_height", "distinct": 2} in a["unanchored"]
    assert a["candidates"] and a["reference_size"] == len(REF["names"])


def test_build_spec_reports_anchor_and_confidence_moves():
    """Сквозной прогон: привязка живёт в отчёте, а не только в спеке."""
    content = {"data": [
        {"house": "Счастье в Казани, корпус К7", "flat_id": "1", "price": 12000000,
         "area": 44.2},
        {"house": "5 Континентов 3 очередь", "flat_id": "2", "price": 9000000,
         "area": 61.0},
        {"house": "Атмосфера", "flat_id": "3", "price": 8000000, "area": 39.5},
    ]}
    saved, sa._site_ref_cache = sa._site_ref_cache, REF
    try:
        res = sa.build_spec("https://example.ru/feed.json", content, key="f", title="F")
    finally:
        sa._site_ref_cache = saved
    assert res["spec"]["name_field"] == "house"
    assert res["report"]["anchor"]["column"] == "house"
    assert res["report"]["anchor"]["matched"] == 3
    assert any(n["kind"] == "anchor" for n in res["report"]["notes"])
