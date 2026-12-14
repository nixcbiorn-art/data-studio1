"""Стенд контент-менеджера: read-only инвариант, пакеты правок, импорт и выгрузка.

Что здесь под защитой
---------------------
Стенд переписывает данные человека, поэтому тесты проверяют не «красиво
считается», а три обещания из `redcat/stand/__init__.py`:

  1. собранные базы не меняются **никогда** — стенд открывает их `mode=ro`,
     и проверка считает байты файла до и после полного цикла «правка →
     перенос в студию»;
  2. массовая правка — это пакет: предпросмотр, применение, откат целиком,
     а в студию она уезжает только по явному подтверждению и ровно один раз;
  3. файлы и выгрузка не молчат: битые строки импорта посчитаны, а CSV
     отдаёт текущее значение поля и то, что было в сборке.

Все базы — временные (`tmp_path`): реальные `stand.db`, `studio.db` и сборку
тесты не трогают, пути подменяются monkeypatch.
"""
from __future__ import annotations

import csv
import http.client
import io
import json
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest

from redcat.core import paths
from redcat.data import studio_store
from redcat.stand import stand_data, stand_import, stand_overlay, stand_server

DATA_SCRIPT = """
CREATE TABLE housing_complexes (
    id INTEGER PRIMARY KEY, name TEXT, developer TEXT, description TEXT, price INTEGER
);
INSERT INTO housing_complexes VALUES
  (1, '  На Некрасова  ', 'брусника', '<p>Дом у&nbsp;метро</p><br>2024', 4900000),
  (2, 'Северный МЦД-4', 'Гранель', 'Описание второе', 1200000),
  (3, '', 'ЛСР', '', NULL);
CREATE TABLE apartments (
    id INTEGER PRIMARY KEY, housing_complex_id INTEGER, name TEXT
);
INSERT INTO apartments VALUES (10, 1, 'Студия'), (11, 1, 'Двушка'), (12, 2, 'Евушка');
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Разложенный стенд: своя «сборка», свой stand.db, своя studio.db."""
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
    return SimpleNamespace(root=tmp_path, data_db=data_db,
                           stand_db=stand_db, studio_db=studio_db)


def blob(path) -> bytes:
    return path.read_bytes() if path.exists() else b""


def stats():
    with stand_overlay.connect() as c:
        return stand_overlay.stats(c)


def row(db, table, **kw):
    """Первая СТРОКА СБОРКИ (без правок) — «что лежит в базе»."""
    page = stand_data.fetch(db, table, **kw)
    return page["rows"][0] if page["rows"] else None


def view(table: str, record_id, db: str = "redcat") -> dict:
    """Так же, как сервер собирает строку для экрана: значение из сборки,
    поверх — слой студии, ещё поверх — слой стенда. Без этого теста проверки
    «стенд показал бы такое» ничего не проверяют: `fetch` правок не накладывает."""
    rid = str(record_id)
    raw = stand_data.fetch(db, table, ids=[rid])["rows"]
    with stand_overlay.connect() as c:
        rows = stand_overlay.apply_overlay(
            raw, "id",
            ("studio", stand_overlay.studio_overlay(table, [rid])),
            ("stand", stand_overlay.local_overlay(c, table, [rid])))
    return rows[0]


# ──────────────────────────────────────────────────────────────
#  1. READ-ONLY: стенд физически не может писать в сборку
# ──────────────────────────────────────────────────────────────
def test_collected_db_is_untouched_after_full_cycle(env):
    """Полный цикл «правка → правка → перенос в студию» не меняет байт в сборке."""
    before = blob(env.data_db)
    stand_overlay.apply("redcat", "housing_complexes", "name", "trim")
    res = stand_overlay.apply("redcat", "housing_complexes", "description",
                              "strip_tags")
    assert stand_overlay.push(res["batch"], author="test")["pushed"] == 1
    assert blob(env.data_db) == before
    assert env.stand_db.exists(), "правки должны жить в stand.db, а не в сборке"
    assert not (env.root / "redcat_data.db-wal").exists()


def test_read_only_connection_refuses_writes(env):
    conn = stand_data.ro_conn("redcat")
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("UPDATE housing_complexes SET name = 'хак' WHERE id = 1")
    conn.close()


def test_missing_data_file_is_a_clear_error(env):
    env.data_db.unlink()
    with pytest.raises(FileNotFoundError):
        stand_data.ro_conn("redcat")


def test_unknown_database_or_table_rejected(env):
    with pytest.raises(stand_data.UnknownTable):
        stand_data.db_path("нет_такой_базы")
    with pytest.raises(stand_data.UnknownTable):
        stand_data.fetch("redcat", "sqlite_master")
    with pytest.raises(stand_data.UnknownTable):
        stand_data.fetch("redcat", "нет_таблицы")


# ──────────────────────────────────────────────────────────────
#  2. ВЫБОРКА: имена колонок — белые списки, значения — параметры
# ──────────────────────────────────────────────────────────────
def test_filter_field_must_be_a_real_column(env):
    with pytest.raises(stand_data.UnknownTable):
        stand_data.fetch("redcat", "housing_complexes",
                         filters=[{"field": "name; DROP TABLE apartments",
                                   "op": "eq", "value": "x"}])


def test_filter_value_never_becomes_sql(env):
    """Значение с кавычкой и «OR 1=1» остаётся значением: строки не «раскрываются»."""
    assert stand_data.fetch("redcat", "housing_complexes",
                            filters=[{"field": "name", "op": "eq",
                                      "value": "' OR 1=1 --"}])["total"] == 0
    assert stand_data.row_count("redcat", "apartments") == 3


def test_search_is_case_insensitive_for_cyrillic(env):
    """LIKE в SQLite не трогает регистр кириллицы — без второго захода
    «некрасова» не нашлась бы, и контент-менеджер решил бы, что ЖК в сборке нет."""
    assert stand_data.fetch("redcat", "housing_complexes", q="некрас")["total"] == 1
    assert stand_data.fetch("redcat", "housing_complexes",
                            q="НЕКРАСОВА")["total"] == 1
    assert stand_data.fetch("redcat", "housing_complexes",
                            filters=[{"field": "developer", "op": "contains",
                                      "value": "гран"}])["total"] == 1


def test_search_wildcards_are_literal(env):
    """% и _ человек вводит как текст, а не как шаблон LIKE."""
    assert stand_data.fetch("redcat", "housing_complexes", q="%Некрасова%")["total"] == 0
    assert stand_data.fetch("redcat", "housing_complexes",
                            filters=[{"field": "name", "op": "contains",
                                      "value": "54_"}])["total"] == 0


def test_ops_and_sort(env):
    assert stand_data.fetch("redcat", "housing_complexes",
                            filters=[{"field": "price", "op": "gt",
                                      "value": 1000000}])["total"] == 2
    empty = stand_data.fetch("redcat", "housing_complexes",
                             filters=[{"field": "name", "op": "empty"}])
    assert [r["id"] for r in empty["rows"]] == [3]
    desc = stand_data.fetch("redcat", "housing_complexes", sort="price", order="desc")
    assert [r["id"] for r in desc["rows"]][:2] == [1, 2]
    # сортировка по чужому выражению просто игнорируется — не SQL-хвост
    assert stand_data.fetch("redcat", "housing_complexes",
                            sort="(SELECT 1)")["total"] == 3


def test_ids_selection_and_empty_selection(env):
    assert {r["id"] for r in stand_data.fetch("redcat", "housing_complexes",
                                              ids=[1, 3])["rows"]} == {1, 3}
    assert stand_data.fetch("redcat", "housing_complexes", ids=[])["total"] == 0


def test_page_limits_are_clamped(env):
    assert stand_data.fetch("redcat", "housing_complexes",
                            limit=100000)["limit"] == stand_data.MAX_PAGE
    assert stand_data.fetch("redcat", "housing_complexes", offset=-5)["offset"] == 0


def test_overview_and_card_relations(env):
    tables = {(t["db"], t["table"]): t for t in stand_data.overview()}
    assert tables[("redcat", "housing_complexes")]["rows"] == 3
    assert tables[("redcat", "housing_complexes")]["id_field"] == "id"
    assert all(t["db"] == "redcat" for t in stand_data.overview())   # внешней базы нет
    kids = stand_data.children("redcat", "housing_complexes", 1)
    assert [k["table"] for k in kids] == ["apartments"]      # нет таблицы — нет секции
    assert kids[0]["total"] == 2
    parent = stand_data.parent("redcat", "apartments",
                               stand_data.find_one("redcat", "apartments", 10))
    assert parent["table"] == "housing_complexes"
    assert parent["title"] == "ЖК" and parent["id_field"] == "id"
    assert parent["name_field"] == "name"
    assert parent["row"]["id"] == 1
    assert parent["db"] == "redcat"
    # у самого ЖК родителя нет, а битая ссылка («ЖК 999») не должна ломать карточку
    assert stand_data.parent("redcat", "housing_complexes", {"id": 1}) is None
    assert stand_data.parent("redcat", "apartments", {"id": 10,
                                                      "housing_complex_id": 999}) is None
    assert stand_data.parent("redcat", "apartments", {"id": 10,
                                                      "housing_complex_id": None}) is None


# ──────────────────────────────────────────────────────────────
#  3. ПРАВИЛА: ничего не меняем там, где менять нечего
# ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("rule,params", [
    ("strip_tags", {}),
    ("trim", {}),
    ("replace", {"find": "нет-такого", "value": "x"}),
    ("replace", {"find": "", "value": "x"}),
    ("fill_empty", {"value": "нет данных"}),
    ("wrap", {"prefix": "", "suffix": ""}),
    ("map", {"table": {"другое": "значение"}}),
])
def test_rules_that_change_nothing_return_none(rule, params):
    """Правило, не изменившее значение, обязано вернуть None — иначе
    «изменено 5000 строк» врёт про реальность."""
    assert stand_overlay.apply_rule(rule, "Дом у метро", params) is None


def test_trim_collapses_spaces_and_empty_lines():
    assert stand_overlay.apply_rule("trim", "  а \n\n\n\n б  \t в ") == "а\n\nб в"


def test_strip_tags_unescapes_and_splits():
    assert stand_overlay.apply_rule("strip_tags",
                                    "<p>Дом&nbsp;у&nbsp;метро</p><br>2024") == \
        "Дом у метро\n\n2024"


def test_case_rules():
    assert stand_overlay.apply_rule("case", "ГК брусника мцд-4",
                                    {"mode": "title"}) == "ГК Брусника Мцд-4"
    assert stand_overlay.apply_rule("case", "Гранель", {"mode": "upper"}) == "ГРАНЕЛЬ"
    assert stand_overlay.apply_rule("case", "ГРАН", {"mode": "lower"}) == "гран"


def test_replace_ignore_case_and_backslash_safety():
    assert stand_overlay.apply_rule("replace", "ЖК жк",
                                    {"find": "ЖК", "value": "x",
                                     "ignore_case": True}) == "x x"
    assert stand_overlay.apply_rule("replace", "a-b",
                                    {"find": "-", "value": r"\1",
                                     "ignore_case": False}) == r"a\1b"


def test_map_rule_case_insensitive_by_default():
    params = {"table": {"Брусника": "БРУСНИКА"}}
    assert stand_overlay.apply_rule("map", "брусника", params) == "БРУСНИКА"
    assert stand_overlay.apply_rule("map", "брусника",
                                    dict(params, ignore_case=False)) is None


def test_integers_do_not_look_changed_because_of_format():
    """4.0 из базы — это «4»: иначе каждое число «изменяется» само из-за формата."""
    assert stand_overlay.apply_rule("set", 4.0, {"value": "4"}) is None
    assert stand_overlay.apply_rule("trim", 1200000, {}) is None
    assert stand_overlay.apply_rule("set", True, {"value": "1"}) is None
    assert stand_overlay.apply_rule("set", None, {"value": ""}) is None


def test_unknown_rule_is_refused():
    with pytest.raises(ValueError):
        stand_overlay.apply_rule("dropout", "x", {})


def test_unknown_field_and_rule_are_refused_by_preview(env):
    with pytest.raises(stand_data.UnknownTable):
        stand_overlay.preview("redcat", "housing_complexes", "секрет", "trim")
    with pytest.raises(ValueError):
        stand_overlay.preview("redcat", "housing_complexes", "name", "dropout")


# ──────────────────────────────────────────────────────────────
#  4. ПАКЕТЫ: предпросмотр → применение → откат → перенос
# ──────────────────────────────────────────────────────────────
def test_preview_does_not_write(env):
    pv = stand_overlay.preview("redcat", "housing_complexes", "name", "trim")
    assert pv["changed"] == 1 and pv["scanned"] == 3 and pv["unchanged"] == 2
    assert pv["changes"][0] == {"record_id": "1", "name": "  На Некрасова  ",
                                "old": "  На Некрасова  ", "new": "На Некрасова"}
    assert stats() == {"batches": 0, "edits": 0, "pushed": 0}
    assert stand_overlay.batches() == []


def test_apply_writes_batch_and_visible_overlay(env):
    res = stand_overlay.apply("redcat", "housing_complexes", "name", "trim",
                              author="Николай", note="чистим названия")
    assert res["n"] == 1
    r = view("housing_complexes", 1)
    assert r["name"] == "На Некрасова"
    assert r["_original"]["name"] == "  На Некрасова  "
    assert r["_edit_source"] == {"name": "stand"}
    with stand_overlay.connect() as c:
        batches = stand_overlay.batches(c)
        assert stand_overlay.batch_changes(c, batches[0]["id"])[0]["old_value"] == \
            "  На Некрасова  "
    assert batches[0]["note"] == "чистим названия"
    assert batches[0]["author"] == "Николай"


def test_revert_returns_rows_to_collected_values(env):
    res = stand_overlay.apply("redcat", "housing_complexes", "developer",
                              "case", {"mode": "upper"})
    # «ЛСР» уже с заглавных — правило его не меняет, и в пакет оно не попадает
    assert res["n"] == 2 and res["unchanged"] == 1
    with stand_overlay.connect() as c:
        assert stand_overlay.revert(res["batch"]) == {"batch": res["batch"],
                                                      "reverted": 2}
    r = view("housing_complexes", 1)
    assert r["name"] == "  На Некрасова  " and "_edited" not in r
    assert r["developer"] == "брусника"


def test_second_mass_edit_continues_the_first(env):
    """Правка считается от того, что человек видит, а не от «сырого» значения:
    иначе вторая пачка молча отменила бы эффект первой."""
    stand_overlay.apply("redcat", "housing_complexes", "name", "trim")
    second = stand_overlay.apply("redcat", "housing_complexes", "name", "wrap",
                                 {"prefix": "ЖК ", "suffix": ""}, ids=["1"])
    with stand_overlay.connect() as c:
        changes = stand_overlay.batch_changes(c, second["batch"])
    assert changes[0]["old_value"] == "На Некрасова"
    assert changes[0]["new_value"] == "ЖК На Некрасова"
    r = view("housing_complexes", 1)
    assert r["name"] == "ЖК На Некрасова"
    assert r["_original"]["name"] == "  На Некрасова  "
    with stand_overlay.connect() as c:
        active = c.execute("SELECT COUNT(*) FROM sedits WHERE active=1 "
                           "AND field='name'").fetchone()[0]
    assert active == 1                       # прежняя правка того же поля погашена


def test_edit_of_other_field_keeps_the_first(env):
    stand_overlay.apply("redcat", "housing_complexes", "name", "trim", ids=["1"])
    stand_overlay.apply("redcat", "housing_complexes", "developer", "case",
                        {"mode": "title"}, ids=["1"])
    r = view("housing_complexes", 1)
    assert r["name"] == "На Некрасова"
    assert r["developer"] == "Брусника"
    assert sorted(r["_edited"]) == ["developer", "name"]


def test_max_batch_refuses_huge_bundle(env, monkeypatch):
    monkeypatch.setattr(stand_overlay, "MAX_BATCH", 2)
    pv = stand_overlay.preview("redcat", "housing_complexes", "developer", "case", {"mode": "upper"})
    assert pv["too_big"] is True and pv["scanned"] == 3
    with pytest.raises(ValueError, match="слишком большая пачка"):
        stand_overlay.apply("redcat", "housing_complexes", "developer", "case", {"mode": "upper"})
    assert stats()["batches"] == 0


def test_apply_with_nothing_to_change_is_a_noop(env):
    res = stand_overlay.apply("redcat", "housing_complexes", "name", "trim", ids=["2"])
    assert res == {"batch": None, "n": 0, "unchanged": 1, "scanned": 1}
    assert stats() == {"batches": 0, "edits": 0, "pushed": 0}


def test_push_writes_studio_format_and_blocks_double(env):
    """Формат переноса — тот же, что у студии: source = имя таблицы,
    record_id = значение её id-столбца, пишет через set_edits_bulk."""
    res = stand_overlay.apply("redcat", "housing_complexes", "name", "trim")
    batch = res["batch"]
    assert stand_overlay.push(batch, author="Николай") == {"batch": batch, "pushed": 1}
    assert studio_store.overlay_for(env.studio_db, "housing_complexes", ["1"]) == \
        {"1": {"name": "На Некрасова"}}
    edits = studio_store.list_edits(env.studio_db, "housing_complexes")
    assert edits[0]["author"] == "Николай" and "стенд, пакет" in edits[0]["note"]
    again = stand_overlay.push(batch)
    assert again["pushed"] == 0 and "уже перенесён" in again["reason"]
    assert stats()["pushed"] == 1
    assert len(studio_store.list_edits(env.studio_db, "housing_complexes")) == 1


def test_revert_after_push_is_refused(env):
    res = stand_overlay.apply("redcat", "housing_complexes", "name", "trim")
    stand_overlay.push(res["batch"])
    with pytest.raises(ValueError, match="уже перенесён"):
        stand_overlay.revert(res["batch"])


def test_revert_of_missing_batch(env):
    with pytest.raises(ValueError):
        stand_overlay.revert(999)


def test_push_of_reverted_batch_reports_no_active_rows(env):
    res = stand_overlay.apply("redcat", "housing_complexes", "name", "trim")
    stand_overlay.revert(res["batch"])
    assert "нет активных" in stand_overlay.push(res["batch"])["reason"]


def test_push_of_missing_batch(env):
    with pytest.raises(ValueError):
        stand_overlay.push(999)


# ──────────────────────────────────────────────────────────────
#  5. СЛОИ: студия и стенд не путаются местами
# ──────────────────────────────────────────────────────────────
def test_original_is_collected_value_not_the_previous_layer(env):
    """`_original` обязан оставаться значением из сборки — иначе предпросмотр
    правки показывал бы уже переписанное, и человек правил бы сам себя."""
    studio_store.set_edits_bulk(env.studio_db, "housing_complexes", "name",
                                [("1", "старое", "Из студии")], author="studio")
    stand_overlay.apply("redcat", "housing_complexes", "name", "wrap",
                        {"prefix": "[стенд] ", "suffix": ""}, ids=["1"])
    page = stand_data.fetch("redcat", "housing_complexes", ids=[1])
    with stand_overlay.connect() as c:
        rows = stand_overlay.apply_overlay(
            page["rows"], "id",
            ("studio", stand_overlay.studio_overlay("housing_complexes", ["1"])),
            ("stand", stand_overlay.local_overlay(c, "housing_complexes", ["1"])))
    r = rows[0]
    assert r["name"] == "[стенд] Из студии"
    assert r["_original"]["name"] == "  На Некрасова  "
    assert r["_edit_source"]["name"] == "stand"
    assert sorted(r["_edited"]) == ["name"]


def test_studio_layer_is_visible_without_stand_edits(env):
    studio_store.set_edit(env.studio_db, "housing_complexes", "2", "developer",
                          "Гранель Плюс", old_value="Гранель")
    assert stand_overlay.studio_overlay("housing_complexes", ["2"]) == \
        {"2": {"developer": "Гранель Плюс"}}
    with stand_overlay.connect() as c:
        assert stand_overlay.local_overlay(c, "housing_complexes", ["2"]) == {}
        rows = stand_overlay.apply_overlay(
            stand_data.fetch("redcat", "housing_complexes", ids=[2])["rows"], "id",
            ("studio", stand_overlay.studio_overlay("housing_complexes", ["2"])),
            ("stand", {}))
    assert rows[0]["developer"] == "Гранель Плюс"
    assert rows[0]["_edit_source"] == {"developer": "studio"}
    assert rows[0]["_original"]["developer"] == "Гранель"


def test_preview_counts_the_studio_value_as_old(env):
    """Предпросмотр показывает «было» таким, каким его видит экран."""
    studio_store.set_edit(env.studio_db, "housing_complexes", "1", "developer",
                          "брусника и партнёры")
    pv = stand_overlay.preview("redcat", "housing_complexes", "developer",
                               "replace", {"find": " и партнёры", "value": ""},
                               ids=["1"])
    assert pv["changes"][0]["old"] == "брусника и партнёры"
    assert pv["changes"][0]["new"] == "брусника"


def test_missing_studio_layer_does_not_break_selections(env, tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "STUDIO_DB", tmp_path / "нет-такой-базы.db")
    assert stand_overlay.studio_overlay("housing_complexes", ["1"]) == {}
    r = row("redcat", "housing_complexes", ids=[1])
    assert r["name"] == "  На Некрасова  "


def test_retyped_value_keeps_column_type(env):
    """Числовое поле после правки остаётся числом — студия делает так же."""
    stand_overlay.apply("redcat", "housing_complexes", "price", "set",
                        {"value": "5000000"}, ids=["1"])
    r = view("housing_complexes", 1)
    assert r["price"] == 5000000 and isinstance(r["price"], int)
    assert r["_original"]["price"] == 4900000


# ──────────────────────────────────────────────────────────────
#  6. ИМПОРТ: битые строки видны, пустой файл — ошибка
# ──────────────────────────────────────────────────────────────
def test_decode_text_detects_semicolon_and_counts_bad_rows():
    cols, rows, bad = stand_import.decode_text(
        "name;comment\nЖК А;первая\nЖК Б;вторая;лишняя\n\nЖК В;третья\n")
    assert cols == ["name", "comment"]
    assert [r["name"] for r in rows] == ["ЖК А", "ЖК Б", "ЖК В"]
    assert bad == 1


def test_decode_text_falls_back_to_comma_and_bom():
    cols, rows, bad = stand_import.decode_text("\ufeffname,comment\nА,первая\n")
    assert cols == ["name", "comment"] and rows[0]["comment"] == "первая"
    assert bad == 0


def test_decode_bytes_understands_cp1251():
    cols, rows, _bad = stand_import.decode_bytes(
        "название;год\nЖК А;2024\n".encode("cp1251"), "ф.csv")
    assert cols == ["название", "год"] and rows[0]["название"] == "ЖК А"


def test_mapping_skips_headless_and_empty_lines():
    mapping, skipped = stand_import.mapping_from_text(
        "старое;новое\nБрусника;БРУСНИКА\n\nГранель;\nбез стрелки\nЛСР;ЛСР Групп\n")
    assert mapping == {"Брусника": "БРУСНИКА", "ЛСР": "ЛСР Групп"}
    assert skipped == 2


def test_store_and_listing_keep_bad_row_count(env):
    cols, rows, bad = stand_import.decode_text("a;b\n1;2\n3;4;5\n")
    with stand_overlay.connect() as c:
        stored = stand_import.store(c, "тест", "тест.csv", cols, rows, bad=bad)
        assert stored["rows"] == 2 and stored["bad"] == 1
        listing = stand_import.listing(c)
        assert listing[0]["n_bad"] == 1 and listing[0]["n_rows"] == 2
        assert listing[0]["cols"] == ["a", "b"]
        page = stand_import.rows_of(c, stored["id"])
        assert page["total"] == 2 and page["rows"][0] == {"a": "1", "b": "2"}
        assert page["import"]["name"] == "тест"
        assert stand_import.drop(c, stored["id"])["dropped"] == 1
        assert stand_import.listing(c) == []


def test_drop_removes_rows_of_the_import(env):
    cols, rows, _bad = stand_import.decode_text("a\n1\n")
    with stand_overlay.connect() as c:
        stored = stand_import.store(c, "н", "н.csv", cols, rows)
        stand_import.drop(c, stored["id"])
        assert c.execute("SELECT COUNT(*) FROM import_rows").fetchone()[0] == 0


def test_rows_of_unknown_import(env):
    with stand_overlay.connect() as c:
        with pytest.raises(ValueError):
            stand_import.rows_of(c, 4242)


def test_decode_base64_roundtrip():
    cols, rows, bad = stand_import.decode_base64("f.csv", "YTtiCjE7Mgo=")
    assert cols == ["a", "b"] and rows == [{"a": "1", "b": "2"}] and bad == 0


# ──────────────────────────────────────────────────────────────
#  7. ВЫГРУЗКА: текущее значение + «было» из сборки
# ──────────────────────────────────────────────────────────────
def test_export_csv_carries_overlay_and_meta(env):
    stand_overlay.apply("redcat", "housing_complexes", "name", "trim")
    name, text = stand_import.export_csv("redcat", "housing_complexes",
                                         fields=["id", "name"])
    assert name.startswith("housing_complexes_") and name.endswith(".csv")
    body = text.lstrip("﻿")
    assert text.startswith("﻿")                  # BOM: без него Excel читает как cp1251
    assert body.splitlines()[0] == "id,name,_изменено,_было"
    parsed = {r["id"]: r for r in csv.DictReader(io.StringIO(body))}
    assert set(parsed) == {"1", "2", "3"}
    assert parsed["1"]["name"] == "На Некрасова"
    assert parsed["1"]["_изменено"] == "name"
    assert json.loads(parsed["1"]["_было"]) == {"name": "  На Некрасова  "}
    assert parsed["2"]["_изменено"] == "" and parsed["2"]["_было"] == ""


def test_export_without_meta_and_with_filter(env):
    _name, text = stand_import.export_csv("redcat", "housing_complexes",
                                          fields=["name"], with_meta=False,
                                          filters=[{"field": "developer",
                                                    "op": "eq", "value": "ЛСР"}])
    body = text.lstrip("﻿").splitlines()
    assert body[0] == "name"                      # без мета-колонок
    parsed = list(csv.DictReader(io.StringIO(text.lstrip("﻿"))))
    assert [r["name"] for r in parsed] == [""]    # единственная строка: ЖК с пустым именем


def test_export_respects_limit(env):
    _name, text = stand_import.export_csv("redcat", "housing_complexes",
                                          fields=["id"], limit=2)
    assert len(text.lstrip("﻿").splitlines()) == 3          # шапка + 2 строки


def test_export_refuses_an_unknown_field(env):
    """Раньше неизвестное поле молча отбрасывалось. Теперь — ошибка.

    Отметить в интерфейсе `нет_такой` и `id`, получить файл только с `id` —
    формально «выбранное», но человек мог не заметить, что одна колонка
    исчезла; а если выбраны только несуществующие имена, молча выгружалась
    вся таблица. Такой «подмены выборки» здесь и быть не должно.
    """
    with pytest.raises(ValueError) as e:
        stand_import.export_csv("redcat", "housing_complexes",
                                fields=["нет_такой", "id"], with_meta=False)
    assert "нет_такой" in str(e.value), str(e.value)
    with pytest.raises(ValueError):
        stand_import.export_csv("redcat", "housing_complexes",
                                fields=["нет_такой"], with_meta=False)


def test_export_keeps_the_chosen_field_order(env):
    """Порядок колонок задаёт человек, повторы схлопываются в одну."""
    _name, text = stand_import.export_csv("redcat", "housing_complexes",
                                          fields=["name", "id", "name"],
                                          with_meta=False)
    assert text.lstrip("﻿").splitlines()[0] == "name,id"


# ──────────────────────────────────────────────────────────────
#  7b. СЛОЙ СТАНДА ЧИТАЕТ СТУДИЮ, НО НЕ ПИШЕТ В НЕЁ
# ──────────────────────────────────────────────────────────────
def test_studio_layer_is_read_but_never_written(env):
    """Правки студии видны в стенде, а байты её базы — те же байты.

    Это про гонку двух приложений над одним файлом: студия держит его в WAL,
    и читатель, открывший базу на запись, может сделать ей чекпоинт. Стенд
    такого права не имеет.
    """
    studio_store.set_edits_bulk(env.studio_db, "apartments", "name",
                                [("10", "Студия", "Студия 24 м²")], author="studio")
    before = blob(env.studio_db)
    assert stand_overlay.studio_overlay("apartments", ["10"]) == {
        "10": {"name": "Студия 24 м²"}}
    assert stand_overlay.studio_probe()["state"] == "ok"
    assert blob(env.studio_db) == before


def test_reading_does_not_create_the_studio_database(env, monkeypatch):
    """Пока кнопки «в студию» не нажимали, файла студии даже быть не должно."""
    missing = env.root / "студии-ещё-нет.db"
    monkeypatch.setattr(paths, "STUDIO_DB", missing)
    assert stand_overlay.studio_overlay("apartments", ["10"]) == {}
    assert stand_overlay.studio_probe()["state"] == "empty"
    assert not missing.exists()
    # и чтение страниц тоже не должно его заводить
    stand_data.fetch("redcat", "apartments")
    assert not missing.exists()


def test_push_creates_the_studio_only_when_explicitly_asked(env, monkeypatch):
    missing = env.root / "новая_студия.db"
    monkeypatch.setattr(paths, "STUDIO_DB", missing)
    applied = stand_overlay.apply("redcat", "housing_complexes", "name", "trim")
    assert not missing.exists(), "до переноса файл студии трогать нельзя"
    assert stand_overlay.push(applied["batch"], author="stand")["pushed"] == 1
    assert studio_store.overlay_for(missing, "housing_complexes", ["1"]) == {
        "1": {"name": "На Некрасова"}}


def test_unreadable_studio_is_reported_not_silently_ignored(env, monkeypatch):
    """Если базу студии не открыть на чтение — стенд говорит об этом прямо.

    Молча показать ноль правок означало бы «в студии пусто», а на самом деле
    слой просто недоступен; такие состояния видны в `/api/overview`.
    """
    def boom(*_a, **_kw):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(studio_store, "overlay_for", boom)
    assert stand_overlay.studio_overlay("apartments", ["10"]) == {}
    state = stand_overlay.studio_state()
    assert state["state"] == "blocked" and "не удалось" not in state["detail"]
    assert "unable to open" in state["detail"]


# ──────────────────────────────────────────────────────────────
#  8. HTTP: маршрут, отказы и защита путей (тот же код, что в браузере)
# ──────────────────────────────────────────────────────────────
class HttpFail(Exception):
    def __init__(self, code, message):
        super().__init__(f"HTTP {code}: {message}")
        self.code, self.message = code, message


@pytest.fixture()
def client(env):
    srv = stand_server.make_server(stand_server.find_free_port(0))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield SimpleNamespace(base=f"http://127.0.0.1:{srv.server_address[1]}", srv=srv)
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


def call(base, path, data=None, raw=False):
    # путь кодируем: urllib отправляет его как ASCII, а имена таблиц и баз в
    # тестах намеренно русские — ровно так же их набирает человек в браузере
    path = urllib.parse.quote(path, safe="/?&=%,:")
    body = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
    req = urllib.request.Request(
        base + path, data=body,
        headers={"Content-Type": "application/json"} if body else {})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
            return (resp, payload) if raw else json.loads(payload.decode())
    except urllib.error.HTTPError as e:
        text = e.read().decode()
        try:
            text = json.loads(text)["error"]
        except (ValueError, KeyError):
            pass
        raise HttpFail(e.code, text) from None


def test_health_and_overview(client):
    h = call(client.base, "/api/health")
    assert h["ok"] and h["databases"]["redcat"].endswith("redcat_data.db")
    ov = call(client.base, "/api/overview")
    tables = {t["table"]: t for t in ov["tables"]}
    assert tables["housing_complexes"]["rows"] == 3
    assert ov["databases"][1]["exists"] is False
    assert ov["stand"] == {"batches": 0, "edits": 0, "pushed": 0}


def test_rules_endpoint_matches_module(client):
    r = call(client.base, "/api/rules")
    assert r["max_batch"] == stand_overlay.MAX_BATCH
    assert {x["key"] for x in r["rules"]} == set(stand_overlay.RULES)


def test_rows_endpoint_marks_edited_here(client):
    call(client.base, "/api/apply", {"db": "redcat", "table": "housing_complexes",
                                     "field": "name", "rule": "trim"})
    page = call(client.base, "/api/rows?db=redcat&table=housing_complexes")
    assert page["edited_here"] == 1 and page["total"] == 3


def test_rows_endpoint_applies_both_layers(client, env):
    studio_store.set_edit(env.studio_db, "housing_complexes", "2", "developer",
                          "Из студии")
    call(client.base, "/api/apply", {"db": "redcat", "table": "housing_complexes",
                                     "field": "developer", "rule": "case", "params": {"mode": "upper"},
                                     "ids": ["1"]})
    page = call(client.base, "/api/rows?db=redcat&table=housing_complexes")
    by_id = {r["id"]: r for r in page["rows"]}
    assert by_id[2]["developer"] == "Из студии"
    assert by_id[2]["_edit_source"] == {"developer": "studio"}
    assert by_id[1]["developer"] == "БРУСНИКА"
    assert page["edited_here"] == 1


def test_preview_apply_revert_flow_over_http(client):
    pv = call(client.base, "/api/preview",
              {"db": "redcat", "table": "housing_complexes",
               "field": "description", "rule": "strip_tags"})
    assert pv["changed"] == 1 and pv["changes"][0]["new"] == "Дом у метро\n\n2024"
    ap = call(client.base, "/api/apply",
              {"db": "redcat", "table": "housing_complexes",
               "field": "description", "rule": "strip_tags",
               "note": "HTML в описаниях"})
    assert ap["n"] == 1
    rec = call(client.base, "/api/record?db=redcat&table=housing_complexes&id=1")
    assert rec["row"]["description"] == "Дом у метро\n\n2024"
    assert [c["table"] for c in rec["children"]] == ["apartments"]
    journal = call(client.base, "/api/batches?db=redcat&table=housing_complexes")
    assert journal["batches"][0]["note"] == "HTML в описаниях"
    assert len(call(client.base, f"/api/batch?id={ap['batch']}")["changes"]) == 1
    assert call(client.base, "/api/revert", {"batch": ap["batch"]})["reverted"] == 1
    page = call(client.base, "/api/rows?db=redcat&table=housing_complexes")
    assert all("_edited" not in r for r in page["rows"])


def test_push_requires_confirm_and_writes_once(client, env):
    ap = call(client.base, "/api/apply",
              {"db": "redcat", "table": "housing_complexes",
               "field": "name", "rule": "trim"})
    with pytest.raises(HttpFail) as e:
        call(client.base, "/api/push", {"batch": ap["batch"]})
    assert e.value.code == 400 and "подтверждение" in e.value.message
    assert studio_store.overlay_for(env.studio_db, "housing_complexes", ["1"]) == {}
    assert call(client.base, "/api/push",
                {"batch": ap["batch"], "confirm": True})["pushed"] == 1
    assert call(client.base, "/api/push",
                {"batch": ap["batch"], "confirm": True})["pushed"] == 0


def test_edit_cell_single_row(client):
    ap = call(client.base, "/api/edit_cell",
              {"db": "redcat", "table": "housing_complexes", "record_id": 3,
               "field": "name", "value": "Северная"})
    assert ap["n"] == 1
    rec = call(client.base, "/api/record?db=redcat&table=housing_complexes&id=3")
    assert rec["row"]["name"] == "Северная"


def test_bad_requests_are_refused(client):
    cases = [
        ("/api/preview", {"db": "redcat", "table": "housing_complexes",
                          "field": "секрет", "rule": "trim"}, 400),
        ("/api/apply", {"db": "redcat", "table": "housing_complexes",
                        "field": "name", "rule": "dropout"}, 400),
        ("/api/edit_cell", {"db": "redcat", "table": "housing_complexes",
                            "record_id": None, "field": "name"}, 400),
        ("/api/rows?db=redcat&table=нет_таблицы", None, 400),
        ("/api/rows?db=нет&table=housing_complexes", None, 400),
        ("/api/rows?db=redcat&table=housing_complexes&filters=%D0%BE%D1%82",
         None, 400),
        ("/api/record?db=redcat&table=housing_complexes&id=99", None, 400),
        ("/api/revert", {"batch": 777}, 400),
        ("/api/push", {"batch": 777, "confirm": True}, 400),
        ("/api/batch?id=777", None, 404),
        ("/api/нет-такого", None, 404),
    ]
    for path, data, code in cases:
        with pytest.raises(HttpFail) as e:
            call(client.base, path, data)
        assert e.value.code == code, f"{path}: {e.value.message}"


def test_huge_batch_is_refused_over_http(client, monkeypatch):
    monkeypatch.setattr(stand_overlay, "MAX_BATCH", 2)
    with pytest.raises(HttpFail) as e:
        call(client.base, "/api/apply", {"db": "redcat",
                                         "table": "housing_complexes",
                                         "field": "developer", "rule": "case", "params": {"mode": "upper"}})
    assert e.value.code == 400 and "слишком большая" in e.value.message
    assert stats()["batches"] == 0


def test_import_export_and_map_over_http(client):
    imp = call(client.base, "/api/import",
               {"name": "список", "filename": "список.csv",
                "text": "название;этаж\nА;10\nБ;9;много\n"})
    assert imp["rows"] == 2 and imp["bad"] == 1 and imp["preview"]
    assert call(client.base, "/api/imports")["imports"][0]["n_bad"] == 1
    assert call(client.base, f"/api/import?id={imp['id']}")["total"] == 2
    assert call(client.base, "/api/import/delete", {"id": imp["id"]})["dropped"] == 1
    assert call(client.base, "/api/imports")["imports"] == []
    for body in ({"name": "пусто", "text": "\n\n"}, {"name": "без тела"}):
        with pytest.raises(HttpFail) as e:
            call(client.base, "/api/import", body)
        assert e.value.code == 400

    resp, payload = call(client.base,
                         "/api/export.csv?db=redcat&table=housing_complexes",
                         raw=True)
    assert "attachment" in resp.headers["Content-Disposition"]
    assert "На Некрасова" in payload.decode("utf-8-sig")

    m = call(client.base, "/api/map", {"text": "старое;новое\nа;б\n"})
    assert m["mapping"] == {"а": "б"} and m["pairs"] == 1


def test_served_page_is_the_single_stand_file(client, tmp_path, monkeypatch):
    static = tmp_path / "static"
    static.mkdir()
    (static / "stand.html").write_text("<title>страница стенда</title>",
                                       encoding="utf-8")
    monkeypatch.setattr(stand_server, "STATIC_DIR", static)
    resp, payload = call(client.base, "/", raw=True)
    assert resp.status == 200 and "страница стенда" in payload.decode()
    assert resp.headers["Content-Type"].startswith("text/html")


def test_static_cannot_escape_its_folder(client, tmp_path, monkeypatch):
    """`/../…` не должен отдавать файлы вне папки статики — даже с .html на конце."""
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<title>своё</title>", encoding="utf-8")
    (tmp_path / "chuzhoj.html").write_text("<title>чужое</title>", encoding="utf-8")
    monkeypatch.setattr(stand_server, "STATIC_DIR", static)

    conn = http.client.HTTPConnection("127.0.0.1",
                                      client.srv.server_address[1], timeout=15)
    try:
        conn.request("GET", "/../chuzhoj.html")
        resp = conn.getresponse()
        body = resp.read().decode()
        assert resp.status in (400, 404) and "чужое" not in body
    finally:
        conn.close()


def test_unsupported_static_extension_is_refused(client):
    with pytest.raises(HttpFail) as e:
        call(client.base, "/nope.exe", raw=True)
    assert e.value.code == 400


def test_find_free_port_listens_on_loopback_only():
    port = stand_server.find_free_port(0)
    srv = stand_server.make_server(port)
    try:
        assert srv.server_address[0] == "127.0.0.1"
    finally:
        srv.server_close()
