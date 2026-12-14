"""Источник данных ЖК: отчёт парсинга как виртуальный слой стенда.

Что здесь под защитой
---------------------
`housing_complexes` не знает, откуда взялись данные: адреса лежат в отчёте
`crm_parsing_overview_links` (`level='complex'`, `key` = id ЖК). Стенд
соединяет их по id и показывает четырьмя виртуальными колонками, а также
отдельным списком в карточке. Тесты держат ровно те места, где это может
сломаться незаметно:

1. Один общий фид кормит десятки ЖК — источник обязан достаться каждому,
   а не только первому (ошибка дедупликации без id в ключе).
2. Дубль одной и той же ссылки у одного ЖК не должен превращаться в две
   строки, а чужие `level` (застройщики, модули) — попадать в карту.
3. Отчёт может отсутствовать или быть пустым: тогда виртуальных колонок нет
   вовсе, и прежняя выгрузка «все колонки таблицы» не меняет ширину.
4. Источник приклеивается к строке ДО слоя правок: правка `id` не отвязывает
   комплекс от его отчёта.
5. Виртуальные колонки видны и выгружаются, но не редактируются: это факт
   отчёта, а не поле, которое контент-менеджер исправляет.
6. CSV по выбранным полям сохраняет имена источников в имени файла
   ASCII-метками: кириллица в `Content-Disposition` не переживает latin-1.

Базы временные (`tmp_path`), реальная сборка и `stand.db` не трогаются.
"""
from __future__ import annotations

import csv
import io
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from redcat.core import paths
from redcat.data import studio_store
from redcat.stand import (stand_api, stand_catalog, stand_data, stand_overlay,
                          stand_sources)
from redcat.web import web_handler

PAGE = Path(web_handler.__file__).parent / "static" / "stand.html"

DATA_SCRIPT = """
CREATE TABLE housing_complexes (
    id TEXT PRIMARY KEY, name TEXT, developer TEXT, description TEXT,
    price INTEGER, image TEXT, region_id TEXT
);
INSERT INTO housing_complexes VALUES
  ('1', 'Полный', 'брусника', 'описание есть', 4900000,
      '{"links":{"original":"a"}}', '20003956'),
  ('2', 'Второй', 'Гранель', '', NULL, NULL, '20003956'),
  ('3', 'Без отчёта', 'ЛСР', '', 1000000, NULL, '20009999');

CREATE TABLE apartments (
    id INTEGER PRIMARY KEY, housing_complex_id TEXT, type TEXT, price TEXT
);
INSERT INTO apartments VALUES
  (101, '1', '1к. квартира', '5000000'),
  (102, '3', '2к. квартира', '0');

CREATE TABLE regions (id INTEGER PRIMARY KEY, name TEXT);
INSERT INTO regions VALUES (20003956, 'Москва - МО'), (20007660, 'Крым');

CREATE TABLE crm_parsing_overview_links (
    id INTEGER PRIMARY KEY, level TEXT, overview_group TEXT, key TEXT, name TEXT,
    module TEXT, developer TEXT, state TEXT, stale TEXT, problems TEXT,
    errors TEXT, lastRunAt TEXT, siteUrl TEXT, link TEXT, link_host TEXT,
    link_kind TEXT, yandex_feed_url TEXT, xml_export_url TEXT, overviewAt TEXT,
    staleDays TEXT
);
INSERT INTO crm_parsing_overview_links
  (level, key, module, state, stale, problems, lastRunAt, link, link_host, link_kind)
VALUES
  -- один и тот же фид у двух ЖК: источник обязан быть у обоих
  ('complex', '1', 'feed_yandex', 'ok', '', '0', '2026-10-20 09:00',
      'https://shared.example/feed.xml', 'shared.example', 'фид Яндекса'),
  -- точный дубль строки выше — в выдаче должен остаться один раз
  ('complex', '1', 'feed_yandex', 'ok', '', '0', '2026-10-20 09:00',
      'https://shared.example/feed.xml', 'shared.example', 'фид Яндекса'),
  -- хост в отчёте пуст: берём из URL; stale/problems приходят текстом
  ('complex', '1', 'site', 'stale', '3', 'abc', '2026-10-19 08:00',
      'https://site.example/', '', 'корень сайта'),
  ('complex', '2', 'feed_yandex', 'ok', '0', '0', '2026-10-20 09:00',
      'https://shared.example/feed.xml', 'shared.example', 'фид Яндекса'),
  ('complex', '2', 'xml', 'ok', '0', '0', '2026-10-18 07:00',
      'https://site.example/export.xml', 'site.example', 'XML-экспорт'),
  -- чужой уровень: к ЖК отношения не имеет
  ('developer', '9', 'feed_yandex', 'ok', '0', '0', '2026-10-20 09:00',
      'https://ignored.example/feed.xml', 'ignored.example', 'фид Яндекса'),
  -- пустой адрес не источник
  ('complex', '3', 'site', 'ok', '0', '0', '2026-10-20 09:00',
      '   ', '', 'корень сайта');
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    data_db = tmp_path / "redcat_data.db"
    con = sqlite3.connect(data_db)
    con.executescript(DATA_SCRIPT)
    con.commit()
    con.close()
    monkeypatch.setitem(stand_data.DATABASES, "redcat", (data_db, "Собранные данные"))
    monkeypatch.setitem(stand_data.DATABASES, "external",
                        (tmp_path / "external_data.db", "Партнёрские фиды"))
    stand_db = tmp_path / "stand.db"
    monkeypatch.setattr(stand_overlay, "STAND_DB", stand_db)
    studio_db = tmp_path / "studio.db"
    studio_store.init(studio_db)
    monkeypatch.setattr(paths, "STUDIO_DB", studio_db)
    stand_sources._CACHE.update({"key": None, "map": {}})
    stand_catalog._lack_cache.clear()
    return SimpleNamespace(root=tmp_path, data_db=data_db, stand_db=stand_db,
                           studio_db=studio_db)


def rows(**params):
    page = stand_api.rows({"db": "redcat", "table": "housing_complexes",
                           "limit": "20", **params})
    assert page["total"] == 3, page
    return {str(r["id"]): r for r in page["rows"]}


def csv_rows(**params):
    r = stand_api.get("/api/export.csv", {"db": "redcat",
                                          "table": "housing_complexes",
                                          "limit": "100", **params})
    assert r.kind == "csv", (r.kind, r.payload)
    parsed = list(csv.reader(io.StringIO(r.payload.lstrip("\ufeff"))))
    return r.filename, parsed[0], parsed[1:]


# ──────────────────────────────────────────────────────────────
#  КАРТА ИСТОЧНИКОВ
# ──────────────────────────────────────────────────────────────
def test_one_shared_feed_reaches_every_complex(env):
    """Регрессия: без id в ключе дедупликации фид доставался только первому ЖК."""
    sources = stand_sources.entries_many("redcat", "housing_complexes", ["1", "2"])
    assert [e["url"] for e in sources["1"] if e["kind"] == "фид Яндекса"] == \
        ["https://shared.example/feed.xml"]
    assert [e["url"] for e in sources["2"] if e["kind"] == "фид Яндекса"] == \
        ["https://shared.example/feed.xml"]


def test_duplicates_are_one_entry_and_other_levels_are_ignored(env):
    entries = stand_sources.entries("redcat", "housing_complexes", "1")
    assert [e["kind"] for e in entries] == ["фид Яндекса", "корень сайта"]
    assert stand_sources.entries("redcat", "housing_complexes", "9") == []
    # пустой адрес не считается источником
    assert stand_sources.entries("redcat", "housing_complexes", "3") == []


def test_feed_goes_before_site_and_host_falls_back_to_url(env):
    feed, site = stand_sources.entries("redcat", "housing_complexes", "1")
    assert feed["host"] == "shared.example"
    assert site["host"] == "site.example", "пустой link_host берём из URL"
    assert site["stale"] == 3
    assert site["problems"] == 0, "мусор в счётчике не должен ронять карту"


def test_summary_lists_module_kind_and_host(env):
    row = rows()["1"]
    assert row["_источник"] == ("feed_yandex: фид Яндекса — shared.example; "
                                "site: корень сайта — site.example")
    assert row["_источник_тип"] == "фид Яндекса, корень сайта"
    assert row["_источник_хост"] == "shared.example, site.example"
    assert row["_источник_url"] == ("https://shared.example/feed.xml; "
                                    "https://site.example/")


def test_complex_without_report_row_gets_empty_source(env):
    row = rows()["3"]
    assert row["_источник"] == "" and row["_источник_url"] == ""


# ──────────────────────────────────────────────────────────────
#  ГДЕ СЛОЙ ОТСУТСТВУЕТ — ПРЕЖНЕЕ ПОВЕДЕНИЕ НЕ МЕНЯЕТСЯ
# ──────────────────────────────────────────────────────────────
def test_table_of_another_shape_has_no_source_columns(env):
    assert stand_sources.virtual_fields("redcat", "apartments") == []
    assert stand_sources.attach("redcat", "apartments",
                                [{"id": 101}]) is False


def test_empty_report_means_no_virtual_columns(env):
    with sqlite3.connect(env.data_db) as con:
        con.execute("DELETE FROM crm_parsing_overview_links")
    stand_sources._CACHE.update({"key": None, "map": {}})
    assert stand_sources.virtual_fields("redcat", "housing_complexes") == []
    page = stand_api.rows({"db": "redcat", "table": "housing_complexes"})
    assert all("_источник" not in r for r in page["rows"])


def test_missing_report_table_keeps_the_old_export_width(env):
    with sqlite3.connect(env.data_db) as con:
        con.execute("DROP TABLE crm_parsing_overview_links")
    stand_sources._CACHE.update({"key": None, "map": {}})
    _name, head, _rows = csv_rows()
    # 7 настоящих колонок + 2 служебных, ни одной виртуальной
    assert len(head) == 9, head


# ──────────────────────────────────────────────────────────────
#  API: ТАБЛИЦА, КАРТОЧКА, ВИТРИНА
# ──────────────────────────────────────────────────────────────
def test_rows_declare_virtual_columns(env):
    page = stand_api.rows({"db": "redcat", "table": "housing_complexes"})
    virtual = [c for c in page["cols"] if c.get("virtual")]
    assert [c["name"] for c in virtual] == [
        "_источник", "_источник_url", "_источник_тип", "_источник_хост"]
    # виртуальные идут после настоящих и не подменяют их
    assert [c["name"] for c in page["cols"][:7]] == [
        "id", "name", "developer", "description", "price", "image", "region_id"]


def test_record_returns_structured_sources(env):
    r = stand_api.get("/api/record", {"db": "redcat", "table": "housing_complexes",
                                      "id": "1"})
    assert r.kind == "json" and r.payload["source_layer"] is True
    assert len(r.payload["sources"]) == 2
    assert r.payload["row"]["_источник_хост"] == "shared.example, site.example"


def test_record_without_a_report_row_is_honest_not_broken(env):
    r = stand_api.get("/api/record", {"db": "redcat", "table": "housing_complexes",
                                      "id": "3"})
    assert r.payload["source_layer"] is True
    assert r.payload["sources"] == []
    assert r.payload["row"]["_источник"] == ""


def test_catalog_cards_carry_the_source(env):
    d = stand_catalog.catalog("redcat", limit=10)
    assert d["source_layer"] is True
    cards = {str(c["id"]): c for c in d["cards"]}
    assert cards["1"]["source"].startswith("feed_yandex: фид Яндекса — shared.example")
    assert len(cards["1"]["sources"]) == 2
    assert cards["3"]["source"] == "" and cards["3"]["sources"] == []


def test_source_is_attached_before_edits_so_id_edits_do_not_break_it(env):
    """Правка `id` меняет идентификатор строки, но не её отчёт."""
    stand_overlay.apply("redcat", "housing_complexes", "id", "set",
                        {"value": "9"}, ids=["1"])
    page = rows()
    assert "9" in page and "1" not in page
    assert page["9"]["_источник_url"].startswith("https://shared.example/feed.xml")


def test_virtual_fields_are_read_only(env):
    r = stand_api.post("/api/edit_cell", {"db": "redcat",
                                          "table": "housing_complexes",
                                          "record_id": "1",
                                          "field": "_источник",
                                          "value": "подделка"})
    assert r.kind == "error" and r.code == 400
    assert "нет в" in r.payload


# ──────────────────────────────────────────────────────────────
#  ВЫГРУЗКА
# ──────────────────────────────────────────────────────────────
def test_export_includes_sources_by_default(env):
    _name, head, body = csv_rows()
    assert head[:7] == ["id", "name", "developer", "description", "price",
                        "image", "region_id"]
    assert head[7:11] == ["_источник", "_источник_url", "_источник_тип",
                          "_источник_хост"]
    assert head[-2:] == ["_изменено", "_было"]
    first = next(r for r in body if r[0] == "1")
    assert "feed_yandex" in first[7], "подпись источника"
    assert "https://shared.example/feed.xml" in first[8], "адрес источника"
    assert "shared.example" in first[10], "хост источника"


def test_export_writes_only_chosen_source_fields(env):
    name, head, body = csv_rows(fields="_источник_url,id")
    assert head == ["_источник_url", "id", "_изменено", "_было"]
    assert "_f-source-url+id_" in name, name
    by_id = {r[1]: r[0] for r in body}
    assert by_id["1"] == ("https://shared.example/feed.xml; "
                          "https://site.example/")
    assert by_id["2"] == ("https://shared.example/feed.xml; "
                          "https://site.example/export.xml")
    assert by_id["3"] == ""


def test_source_field_names_survive_the_filename(env):
    """Кириллица вычищалась бы в latin-1, и файл получал `_f-url_`."""
    name, _head, _body = csv_rows(fields="_источник,_источник_url,"
                                          "_источник_тип,_источник_хост")
    assert "_f-source+source-url+source-kind+1more_" in name, name
    name.encode("latin-1")


def test_unknown_field_is_still_refused(env):
    r = stand_api.get("/api/export.csv", {"db": "redcat",
                                          "table": "housing_complexes",
                                          "fields": "id,no_such_col"})
    assert r.kind == "error" and r.code == 400 and "no_such_col" in r.payload


def test_a_real_column_is_not_mistaken_for_a_source(env):
    """`id` и `_источник` живут в одном списке, но правится только первый."""
    _name, head, _body = csv_rows(fields="id")
    assert head == ["id", "_изменено", "_было"]


# ──────────────────────────────────────────────────────────────
#  СТРАНИЦА
# ──────────────────────────────────────────────────────────────
def test_the_page_shows_sources_and_marks_an_old_server(env):
    text = PAGE.read_text(encoding="utf-8")
    assert "sourceBlock(d.sources, d.source_layer)" in text
    assert "слой не подключён — перезапустите студию" in text, (
        "старый backend не отдаёт source_layer — нельзя писать «источника нет»")
    assert "_источник_url" in text
    assert "c.virtual" in text, "виртуальные колонки не должны попасть в правку"
