# -*- coding: utf-8 -*-
"""Словарь полей: описание колонок вместо угадывания по названию.

В таблице 60 колонок вида `attr_114`, `UF_CRM_...`, `price_per_m2`. Подсказки
из spec дают английское имя, а что поле значит для работы — нет. Словарь
хранит человеческое описание колонки (что это, откуда, кому верить) и
показывает, насколько профиль колонки совпадает с описанием: заполненность,
число значений, примеры.

Здесь проверяем, что подсчёт честный (пустое ≠ ноль), что описание не теряет
профиль и что «без описания» считается, а не молча пропускается.
"""
from __future__ import annotations

import pytest

from redcat.data import studio_store as store
from redcat.data import dictionary as d


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "studio.db"
    store.init(path)
    return path


ROWS = [
    {"id": 1, "price": 100.0, "title": "кв1", "note": None},
    {"id": 2, "price": None, "title": "", "note": "  "},
    {"id": 3, "price": 200.0, "title": "кв1", "note": None},
]


def test_profile_measures_every_column():
    prof = d.profile_columns(ROWS, ["id", "price", "title", "note"])
    by = {p["field"]: p for p in prof}
    assert by["id"]["filled"] == 100.0
    assert by["price"]["filled"] == pytest.approx(66.7, abs=0.1)
    assert by["price"]["distinct"] == 2
    assert by["title"]["filled"] == pytest.approx(66.7, abs=0.1)
    assert by["title"]["distinct"] == 1
    assert by["note"]["filled"] == 0.0
    assert by["note"]["distinct"] == 0


def test_empty_is_not_counted_as_a_value():
    """None, "" и пробелы — всё «пусто», иначе полнота врёт."""
    prof = d.profile_columns([{"a": None}, {"a": ""}, {"a": "   "}], ["a"])
    assert prof[0]["filled"] == 0.0


def test_profile_carries_label_and_kind():
    prof = d.profile_columns(ROWS, ["price"], rows_total=3)
    assert prof[0]["label"]
    assert prof[0]["kind"]
    assert prof[0]["rows_total"] == 3      # считается по всей таблице, не по выборке


def test_samples_are_short_and_stringified():
    rows = [{"a": "длинное " * 40}]
    prof = d.profile_columns(rows, ["a"], sample_limit=2)
    assert len(prof[0]["samples"][0]) <= 80


def test_notes_are_merged_into_profile():
    prof = d.profile_columns(ROWS, ["price"])
    notes = {"price": {"title": "Цена за лот",
                       "description": "полная стоимость, не за м²",
                       "owner": "отдел продаж"}}
    out = d.merge(prof, notes)
    assert out[0]["title"] == "Цена за лот"
    assert out[0]["description"] == "полная стоимость, не за м²"
    assert out[0]["owner"] == "отдел продаж"


def test_coverage_counts_undocumented():
    prof = d.profile_columns(ROWS, ["price", "title", "note"])
    notes = {"price": {"description": "есть"}}
    out = d.merge(prof, notes)
    cov = d.coverage(out)
    assert cov == {"total": 3, "described": 1, "missing": 2,
                   "percent": pytest.approx(33.3, abs=0.1)}


def test_gaps_lists_columns_without_description():
    prof = d.profile_columns(ROWS, ["price", "title"])
    out = d.merge(prof, {})
    assert [g["field"] for g in d.gaps(out)] == ["price", "title"]


# ── хранение описаний ───────────────────────────────────────────────────────
def test_set_note_upserts(db):
    d.set_note(db, "Apart", "price", title="Цена", description="в рублях")
    d.set_note(db, "Apart", "price", description="в рублях без копеек")
    notes = d.notes(db, "Apart")
    assert len(notes) == 1
    assert notes["price"]["description"] == "в рублях без копеек"
    assert notes["price"]["title"] == "Цена"       # title не обнулился


def test_blank_note_removes_the_row(db):
    d.set_note(db, "Apart", "price", description="было")
    d.set_note(db, "Apart", "price", title="", description="", owner="")
    assert d.notes(db, "Apart") == {}


def test_field_name_is_required(db):
    with pytest.raises(ValueError):
        d.set_note(db, "Apart", "  ", description="а")
    with pytest.raises(ValueError):
        d.set_note(db, "  ", "price", description="а")


def test_notes_are_scoped_by_source(db):
    d.set_note(db, "Apart", "price", description="жильё")
    d.set_note(db, "HC", "price", description="комплекс")
    assert d.notes(db, "Apart")["price"]["description"] == "жильё"
    assert d.notes(db, "HC")["price"]["description"] == "комплекс"


def test_described_sources_for_overview(db):
    d.set_note(db, "Apart", "price", description="а")
    d.set_note(db, "Apart", "title", description="б")
    d.set_note(db, "HC", "price", description="в")
    assert d.counts(db) == {"sources": 2, "notes": 3}
