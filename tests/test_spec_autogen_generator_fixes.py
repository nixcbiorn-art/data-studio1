# -*- coding: utf-8 -*-
"""Три правки генератора по итогам прогона 22.10.2026.

  1. P5: XML-фид с BOM больше не получает json_path.
  2. name_field не подставляется из id_field, когда имени в фиде нет.
  3. <complex> с вложенными <flat> — обёртка, а не запись: генератор
     спускается на дочерний тег, если у комплекса нет собственных цены/площади.
"""
from __future__ import annotations

from redcat.data import field_semantics as fs
from redcat.sources import reg_suggest
from redcat.sources import spec_autogen as sa


def _wrapper_xml() -> bytes:
    """Два ЖК, в каждом дом с тремя квартирами: так выглядит domclick/termodom.

    Ключевой признак обёртки — слой <building> между комплексом и квартирами
    (buildings.building.flats.flat). Без него фид структурно неотличим от
    настоящего ЖК, который продаётся целиком (kutuzov), и уровень не меняется.
    """
    blocks = []
    for c in (1, 2):
        flats = "".join(
            f'<flat flat_id="{c}{i}"><name>Кв {i}</name>'
            f'<price>{5_000_000 + i * 100_000}</price>'
            f'<area>{40 + i}</area><rooms>{1 + i % 3}</rooms></flat>'
            for i in range(1, 4))
        blocks.append(f'<complex id="{c}"><name>ЖК {c}</name><buildings>'
                      f'<building id="{c}01"><name>Дом {c}</name>'
                      f'<flats>{flats}</flats></building></buildings></complex>')
    return ('<complexes>' + "".join(blocks) + '</complexes>').encode("utf-8")


def _genuine_complex_xml() -> bytes:
    """ЖК сам продаётся: цена и площадь лежат на его уровне."""
    blocks = []
    for c in (1, 2):
        flats = "".join(
            f'<flat flat_id="{c}{i}"><price>{5_000_000 + i * 100_000}</price>'
            f'<area>{40 + i}</area></flat>'
            for i in range(1, 3))
        blocks.append(f'<complex id="{c}"><name>ЖК {c}</name>'
                      f'<price>{9_000_000 + c}</price><area>{1000 + c}</area>'
                      f'<flats>{flats}</flats></complex>')
    return ('<complexes>' + "".join(blocks) + '</complexes>').encode("utf-8")


# ── 1. BOM ────────────────────────────────────────────────────

def test_bom_xml_is_detected_as_xml():
    body = _wrapper_xml()
    spec = reg_suggest.suggest_spec("https://feed.example/xml",
                                    b"\xef\xbb\xbf" + body)
    assert spec.get("parse_strategy") == "xml_tag"
    assert spec.get("format") == "xml"


def test_bom_xml_builds_records_and_level():
    body = b"\xef\xbb\xbf" + _wrapper_xml()
    res = sa.build_spec("https://feed.example/xml", body, key="bom")
    assert res["spec"].get("parse_strategy") == "xml_tag"
    # BOM не должен мешать и выбору уровня записи: комплекс-обёртка → flat
    assert res["spec"].get("xml_record_tag") == "flat"
    assert res["report"]["records_count"] == 6
    assert not [n for n in res["report"]["notes"] if n["level"] == "error"]


# ── 2. name != id ─────────────────────────────────────────────

def test_name_field_is_not_id_when_no_name_exists():
    records = [{"id": str(i), "feed_url": "https://feed.example/xml",
                "price": 1000 + i} for i in range(3)]
    out = fs.suggest_spec_fields(records)
    assert out["id_field"] == "id"
    assert out["name_field"] == ""
    assert out["name_field"] != out["id_field"]


def test_missing_name_is_filled_from_records_not_from_id():
    spec = {"id_field": "id", "name_field": ""}
    sa._fill_missing_field_guesses(spec, [{"id": "1", "title": "A"},
                                          {"id": "2", "title": "B"}])
    assert spec["name_field"] == "title"


def test_no_name_stays_empty_instead_of_id():
    spec = {"id_field": "id", "name_field": ""}
    sa._fill_missing_field_guesses(spec, [{"id": "1", "price": 5},
                                          {"id": "2", "price": 6}])
    assert spec["name_field"] == ""


# ── 3. Уровень записи ────────────────────────────────────────

def test_complex_wrapper_descends_to_flats():
    res = sa.build_spec("https://feed.example/xml", _wrapper_xml(), key="wrap")
    spec, report = res["spec"], res["report"]
    assert spec.get("xml_record_tag") == "flat", report["notes"]
    assert report["records_count"] == 6
    assert spec.get("id_field") == "flat_id"
    assert spec.get("name_field") == "name"
    assert not [n for n in report["notes"] if n["level"] == "error"]


def test_genuine_complex_with_own_price_stays_complex():
    res = sa.build_spec("https://feed.example/xml", _genuine_complex_xml(),
                        key="true-complex")
    spec, report = res["spec"], res["report"]
    assert spec.get("xml_record_tag") == "complex", report["notes"]
    assert report["records_count"] == 2
    assert spec.get("id_field") == "id"
