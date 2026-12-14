# -*- coding: utf-8 -*-
"""test_region_split — много-регионный сбор: откуда берётся region_id.

Проверяет три механизма, на которых держится обход регионов:

  • плейсхолдер `{region_id}` в split_url_template берётся из СТРОКИ РОДИТЕЛЯ
    (региона самого ЖК), а не из общего REDCAT_REGION_ID: иначе при обходе
    регионов фильтр разошёлся бы с id в пути и show-apartments-data отдал бы
    пусто по всем комплексам кроме одного;
  • split_stamp_field клеймит собранные строки значением дробления — именно
    так регион попадает в строку ЖК и дальше в URL дочернего источника;
  • если источник-родитель (справочник регионов) не собрался, ребёнок идёт по
    статическому split_values_extra, а не пропускается молча.

Сеть не используется: _fetch_json и fetch_split_async подменены.
"""
from __future__ import annotations

import asyncio

import pytest

from redcat.collection import scrape_collect, scrape_split
from redcat.sources import registry as src

MOSCOW = 20003956
TATARSTAN = 20003963


@pytest.fixture()
def urls(monkeypatch):
    """Подмена _fetch_json: первая страница с записями, вторая пустая."""
    seen = []

    async def fake_fetch_json(url, session, label, page, **kwargs):
        seen.append(url)
        if len([u for u in seen if u.startswith(url.split("?")[0])]) > 1:
            return {"items": [], "raw": {}, "total": None}, 200, None
        return ({"items": [{"id": 1, "name": "ЖК А"}, {"id": 2, "name": "ЖК Б"}],
                 "raw": {}, "total": 2}, 200, None)

    monkeypatch.setattr(scrape_split, "_fetch_json", fake_fetch_json)
    return seen


# ── {region_id} из строки родителя, а не из окружения ──────────────────
def test_template_region_comes_from_parent_row(urls, monkeypatch):
    monkeypatch.setenv("REDCAT_REGION_ID", str(MOSCOW))
    spec = src.SourceSpec(
        key="apartments_estates", url="https://api.redcat.ai/x",
        split_url_template=("https://api.redcat.ai/show-apartments-data/{value}"
                            "?filter[region_id]={region_id}"),
        split_values_field="id", page_size_param="", page_number_param="",
        id_field="id")
    row = {"id": 777, "region_id": TATARSTAN, "name": "ЖК Казань"}

    asyncio.run(scrape_split._fetch_one_split(
        777, None, asyncio.Semaphore(1), spec, spec.url, row))

    called = urls[0]
    assert "show-apartments-data/777" in called, called
    assert f"filter%5Bregion_id%5D={TATARSTAN}" in called or \
        f"filter[region_id]={TATARSTAN}" in called, called
    assert str(MOSCOW) not in called, \
        "регион окружения победил регион самого комплекса"


def test_template_falls_back_to_env_without_row(urls, monkeypatch):
    """Старый путь сохранён: нет строки родителя — работа как раньше."""
    monkeypatch.setenv("REDCAT_REGION_ID", str(MOSCOW))
    spec = src.SourceSpec(
        key="apartments_estates", url="https://api.redcat.ai/x",
        split_url_template=("https://api.redcat.ai/show-apartments-data/{value}"
                            "?filter[region_id]={region_id}"),
        page_size_param="", page_number_param="", id_field="id")

    asyncio.run(scrape_split._fetch_one_split(
        777, None, asyncio.Semaphore(1), spec, spec.url, None))

    assert str(MOSCOW) in urls[0], urls[0]


# ── клеймо региона на собранных строках ────────────────────────────────
def test_split_stamp_field_tags_rows_with_region(urls):
    spec = src.SourceSpec(
        key="housing_complexes", url="https://api.redcat.ai/hc?a=1",
        split_param="filter[region_id]", split_values_from="regions",
        split_values_field="id", id_field="id",
        split_stamp_field="region_id")

    rows, _inc, _st, _total, _raw = asyncio.run(scrape_split._fetch_one_split(
        TATARSTAN, None, asyncio.Semaphore(1), spec, spec.url, None))

    assert rows and all(r["region_id"] == TATARSTAN for r in rows), rows


def test_no_stamp_by_default(urls):
    spec = src.SourceSpec(
        key="regulations", url="https://api.redcat.ai/reg?a=1",
        split_param="filter[region_id]", split_values_from="regions",
        id_field="id")
    rows, *_ = asyncio.run(scrape_split._fetch_one_split(
        TATARSTAN, None, asyncio.Semaphore(1), spec, spec.url, None))
    assert rows and all("region_id" not in r for r in rows), rows


# ── справочник упал — идём по статическому списку ──────────────────────
def test_missing_parent_uses_static_extras(monkeypatch):
    captured = {}

    async def fake_split(base_url, values, token, spec, value_rows=None):
        captured["values"] = list(values)
        captured["rows"] = value_rows
        return [], False, 0, None, 0

    # scrape_collect импортирует fetch_split_async по имени — подменять надо
    # в его пространстве имён, а не в scrape_split
    monkeypatch.setattr(scrape_collect, "fetch_split_async", fake_split)
    spec = src.SourceSpec(
        key="housing_complexes", url="https://api.redcat.ai/hc",
        split_url_template="https://api.redcat.ai/hc?filter[region_id]={value}",
        split_values_from="regions", split_values_field="id",
        split_values_extra=(MOSCOW, TATARSTAN), id_field="id")

    rows, inc, total = scrape_collect.collect_source(
        spec, None, "", {}, {})          # collected пуст: родителя нет

    assert captured["values"] == [MOSCOW, TATARSTAN], captured
    assert rows == [] and total is None    # не «пропущен», а отработал по запасному


def test_missing_parent_without_extras_still_skipped(monkeypatch):
    called = []
    monkeypatch.setattr(scrape_collect, "fetch_split_async",
                        lambda *a, **k: called.append(1))
    spec = src.SourceSpec(
        key="housing_complexes", url="https://api.redcat.ai/hc",
        split_url_template="https://api.redcat.ai/hc?filter[region_id]={value}",
        split_values_from="regions", id_field="id")
    rows, inc, _t = scrape_collect.collect_source(spec, None, "", {}, {})
    assert rows == [] and inc is True and not called


def test_template_with_value_placeholder_does_not_raise(monkeypatch):
    """mr_object: url = .../objects/{value} — базовый URL не разрешается.

    Раньше collect_source звал spec.resolved_url() до ветки дробления, и
    плейсхолдер {value} (подставляется на каждое значение, а не из .env)
    ронял источник целиком: «в URL не подставлены плейсхолдеры ['value']».
    """
    captured = {}

    async def fake_split(base_url, values, token, spec, value_rows=None):
        captured["base"] = base_url
        captured["values"] = list(values)
        return [{"id": 1}], False, 0, None, 1

    monkeypatch.setattr(scrape_collect, "fetch_split_async", fake_split)
    spec = src.SourceSpec(
        key="mr_object",
        url="https://www.mr-group.ru/api/realty/objects/{value}",
        split_url_template="https://www.mr-group.ru/api/realty/objects/{value}",
        split_values_from="mr_objects_list", split_values_field="code",
        id_field="id")

    rows, inc, _total = scrape_collect.collect_source(
        spec, None, "", {}, {"mr_objects_list": [{"code": "abc"}]})
    assert rows == [{"id": 1}]
    assert captured["values"] == ["abc"]


def test_int_and_str_region_collected_once(monkeypatch):
    """Родитель отдаёт id числом, спек — строкой: регион обязан пройтись один.

    Без нормализации 20003956 и "20003956" дали бы два обхода одного региона:
    двойные запросы и удвоенный агрегированный total.
    """
    captured = {}

    async def fake_split(base_url, values, token, spec, value_rows=None):
        captured["values"] = values
        captured["rows"] = value_rows
        return [], False, 0, None, 0

    monkeypatch.setattr(scrape_collect, "fetch_split_async", fake_split)
    spec = src.SourceSpec(
        key="housing_complexes", url="https://api.redcat.ai/hc",
        split_url_template="https://api.redcat.ai/hc?filter[region_id]={value}",
        split_values_from="regions", split_values_field="id",
        split_values_extra=(str(MOSCOW), str(TATARSTAN)), id_field="id")

    # родитель (справочник регионов) живым ходом: id числами, как из JSON API
    collected = {"regions": [{"id": MOSCOW, "name": "Москва - МО"}]}
    scrape_collect.collect_source(spec, None, "", {}, collected)

    got = captured["values"]
    assert len(got) == len({str(v) for v in got}) == 2, got
    assert got[0] == MOSCOW or str(got[0]) == str(MOSCOW), got
    # строка родителя попала в карту context по str-ключу
    assert captured["rows"][str(MOSCOW)]["name"] == "Москва - МО"


# ── спек: цепочка регионов собрана правильно ────────────────────────────
def test_spec_chain_uses_regions_source():
    from redcat.collection.scrape_config import SOURCES_DIR, SOURCES_EXT_DIR
    src.load_from_dir(SOURCES_DIR)
    src.load_from_dir(SOURCES_EXT_DIR)
    specs = {s.key: s for s in src.all_sources(include_disabled=True)}

    assert "regions" in specs, "нет справочника регионов"
    assert specs["regions"].url.endswith("estate/search/suggestions?indexes=region")
    assert tuple(specs["regions"].data_path) == ("data",)

    order = [s.key for s in src.all_sources(include_disabled=True)]
    hc = specs["housing_complexes"]
    assert hc.split_values_from == "regions"
    assert hc.split_param == "filter[region_id]"
    assert "{region_id}" not in hc.url, "регион и в URL, и в дроблении"
    assert hc.split_values_extra, "нет статического запаса"
    assert order.index("regions") < order.index("housing_complexes")

    # А вот regulations/tariffs дробить по регионам вредно: API отдаёт их
    # целиком и без фильтра, а региональный срез терял большую часть строк
    # (144 регламента в базе против 918 доступных) — см. test_unique_key.
    for leaf in ("regulations", "tariffs"):
        s = specs[leaf]
        assert s.split_values_from is None, leaf
        assert "{region_id}" not in s.url, leaf
        assert s.unique_key, f"{leaf}: без составного ключа строки теряются"

    # цепочка квартир: ЖК несёт свой регион, комплекс дёргается по нему
    assert specs["housing_complexes"].split_stamp_field == "region_id"
    est = specs["apartments_estates"]
    assert est.split_values_field == "id"
    assert est.split_values_from == "housing_complexes"
    # После переезда на шлюз (20.10.2026) корпуса берут по UUID самого ЖК в
    # пути, а не фильтром по региону: {region_id} в шаблонах шлюза не больше
    # нет, и он там только мешал бы (подставлялся бы один статичный регион).
    assert "{region_id}" not in est.split_url_template
    assert "{value}" in est.split_url_template
    assert est.split_url_template.endswith("{value}"), est.split_url_template
