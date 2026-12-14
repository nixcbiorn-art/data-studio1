# -*- coding: utf-8 -*-
"""Автогенератор спекa: XML-фиды, честная оценка пагинации и мусор в required.

Дополняет test_spec_autogen.py (там — offset/jsonapi на JSON). Здесь проверяются
дефекты, найденные на ЖИВЫХ фидах (fsk.ru, kortros):

  • XML-фид давал «records 0», потому что records искали dig-ом по data_path;
  • «пагинации нет» объявлялось эндпоинту с 4371 записей и окном 25;
  • required забивался вложенными complex.city / complex.img;
  • total_path указывал на счётчик страницы, а не на объём.
"""
from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

from redcat.sources import spec_autogen as sa


def _query(url):
    return {k: v for k, v in parse_qsl(urlsplit(url).query)}


def _item(i):
    return {"id": 1000 + i, "title": f"Квартира {i}", "price": 6_000_000 + i * 10_000,
            "area": 45 + i, "rooms": 2, "floor": 3 + (i % 9), "floors_total": 17,
            "housing_complex_name": "ЖК Тестовый"}


def _body(items, total=None):
    out = {"data": items}
    if total is not None:
        out["meta"] = {"count": len(items), "total": total}
    return out


def _xml_feed(ids, count="400"):
    offers = "".join(
        f'<offer id="{i}"><title>Квартира {i}</title>'
        f'<price>{7_000_000 + i * 1000}</price>'
        f'<area>{40 + i}</area><rooms>2</rooms>'
        f'<complex>ЖК Ромашка</complex><developer>СЗ Ромашка</developer>'
        f'<floor>4</floor><floors_total>17</floors_total></offer>' for i in ids)
    return (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<realty-feed count="{count}">{offers}</realty-feed>').encode("utf-8")


# ──────────────────────────────────────────────────────────────
#  XML: записи извлекаются настоящим парсером, а не dig-ом
# ──────────────────────────────────────────────────────────────
def test_xml_feed_yields_records_and_guessed_fields():
    res = sa.build_spec("https://feed.example.ru/offers.xml", _xml_feed([1, 2, 3, 4, 5]),
                        key="xmltest", title="XML-фид")
    spec, report = res["spec"], res["report"]
    assert spec.get("parse_strategy") == "xml_tag"
    assert spec.get("xml_record_tag") == "offer"
    assert report["records_count"] == 5, report["notes"]
    assert spec.get("name_field") and spec.get("numeric_fields")
    assert not [n for n in report["notes"] if n["level"] == "error"]


def test_xml_pagination_probe_uses_the_real_parser():
    def fetcher(url):
        ids = [101, 102, 103, 104, 105] if _query(url).get("page") == "2" else [1, 2, 3, 4, 5]
        return {"content": _xml_feed(ids), "status": 200}

    res = sa.build_spec("https://feed.example.ru/offers.xml", _xml_feed([1, 2, 3, 4, 5]),
                        key="xmltest", fetcher=fetcher)
    pag = res["report"]["pagination"]
    assert pag["paginated"] is True, pag
    assert res["spec"]["page_number_param"] == "page"
    assert any(c["shifted"] for c in pag["checked"])


# ──────────────────────────────────────────────────────────────
#  Пагинация: честность важнее красивого вердикта
# ──────────────────────────────────────────────────────────────
def test_small_page_size_probe_escalates_to_real_window():
    """API с минимальным page size: на size=5 — пусто, на размере образца — данные."""
    def fetcher(url):
        q = _query(url)
        size = int(q.get("per_page") or q.get("limit") or q.get("page[size]") or 0)
        if size < 10:
            return {"content": _body([], 4371), "status": 200}
        page = int(q.get("page", "1"))
        return {"content": _body([_item(i) for i in range((page - 1) * size,
                                                          (page - 1) * size + size)],
                                 4371), "status": 200}

    res = sa.build_spec("https://api.example.ru/flats", _body([_item(i) for i in range(25)], 4371),
                        key="fsk", fetcher=fetcher)
    pag = res["report"]["pagination"]
    assert pag["paginated"] is True, pag
    assert pag["style"] == "simple"
    assert {c["style"]: c["size"] for c in pag["checked"]}["simple"] > sa._PROBE_PAGE_SIZE
    assert res["spec"]["page_size_param"] == "per_page"


def test_unshiftable_pagination_with_big_total_is_not_called_single_page():
    def fetcher(url):
        return {"content": _body([_item(i) for i in range(25)], 4371), "status": 200}

    res = sa.build_spec("https://api.example.ru/flats", _body([_item(i) for i in range(25)], 4371),
                        key="stub", fetcher=fetcher)
    pag = res["report"]["pagination"]
    assert pag["paginated"] is None and pag.get("suspicious") is True
    assert any(n["level"] == "error" and "пагинация почти точно есть" in n["text"]
               for n in res["report"]["notes"])
    # параметры НЕ обнуляются: «одноразовый» источник собрал бы одну страницу
    assert res["spec"].get("page_size_param")


def test_single_shot_source_is_still_recognised():
    """Справочник без total и без сдвига страниц — «пагинации нет» честно."""
    small = _body([_item(i) for i in range(3)])

    def fetcher(url):
        return {"content": small, "status": 200}

    res = sa.build_spec("https://api.example.ru/dicts", small, key="dict", fetcher=fetcher)
    assert res["report"]["pagination"]["paginated"] is False
    assert res["spec"]["page_number_param"] == ""


# ──────────────────────────────────────────────────────────────
#  total, required, derived
# ──────────────────────────────────────────────────────────────
def test_read_total_prefers_volume_over_page_counter():
    content = {"data": [1, 2, 3], "meta": {"count": 3, "total": 4371}}
    assert sa.read_total(content, {"total_path": ["meta", "count"]}) == 4371
    assert sa.read_total(content, {}) == 4371


def test_read_total_ignores_price_like_counters():
    """«total_price» — сумма денег, а не число записей."""
    content = {"data": [], "stats": {"total_price": 99_000_000, "total": 12}}
    assert sa.read_total(content, {}) == 12


def test_required_excludes_nested_and_synonyms():
    flats = [{"price": 6_000_000, "price_rub": 6_000_000, "total_area": 60,
              "complex": {"city": "Москва", "img": "a.png", "client": "FSK"},
              "rooms": 2} for _ in range(10)]
    cats = sa.categories_of(flats)
    out = sa.suggest_required(cats, flats, [])
    assert all("." not in f for f in out), out
    assert out.count("price") <= 1 and "price" in out


def test_derived_only_when_formula_actually_computes():
    ok = [{"price": 6_000_000, "area": 60} for _ in range(6)]
    notes: list = []
    assert sa.verify_derived({"price_per_sqm": "price / area",
                              "broken": "price / nothing"}, ok, notes) == \
        {"price_per_sqm": "price / area"}
    texty = [{"price": "от 5 000 000 ₽", "area": 60} for _ in range(6)]
    assert sa.verify_derived({"price_per_sqm": "price / area"}, texty, []) == {}


def test_non_unique_id_field_is_error():
    notes: list = []
    recs = [{"id": 1, "price": 100}, {"id": 1, "price": 200}]
    assert sa.verify_id_field(recs, {"id_field": "id"}, notes) is False
    assert any(n["level"] == "error" and "НЕ уникален" in n["text"] for n in notes)


def test_report_shape_notes_are_structured():
    res = sa.build_spec("https://api.example.ru/flats",
                        _body([_item(i) for i in range(10)], 100), key="k", title="T")
    rep = res["report"]
    assert set(rep) >= {"notes", "confidence", "categories", "records_count", "records_sample"}
    assert 0.0 <= rep["confidence"] <= 1.0
    assert all(set(n) == {"kind", "level", "text"} for n in rep["notes"])
    assert all(n["level"] in ("ok", "info", "warn", "error") for n in rep["notes"])


def test_confidence_falls_when_probe_fails_and_empty_source_is_low():
    def boom(url):
        raise RuntimeError("нет связи")
    good = sa.build_spec("https://api.example.ru/flats", _body([_item(i) for i in range(10)], 100),
                         key="a")
    bad = sa.build_spec("https://api.example.ru/flats", _body([_item(i) for i in range(10)], 100),
                        key="b", fetcher=boom)
    assert good["report"]["confidence"] > bad["report"]["confidence"]
    empty = sa.build_spec("https://api.example.ru/nope", {"message": "нет данных"}, key="n")
    assert empty["report"]["records_count"] == 0
    assert empty["report"]["confidence"] <= 0.2


def test_with_params_replaces_and_encodes_brackets():
    url = sa._with_params("https://x.example/a?b=1", {"page[size]": 10, "b": 2})
    q = _query(url)
    assert q["page[size]"] == "10" and q["b"] == "2"
