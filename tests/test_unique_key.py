# -*- coding: utf-8 -*-
"""test_unique_key — составной ключ строки фида (spec.unique_key).

Причина появления: у redcat-фидов `id` не уникален для строки. На живой
выборке regulations страница из 100 записей содержит 22 уникальных id
(один регламент распространяется на несколько ЖК), а id+housing_complex_id —
уже 100/100. Дедуп и сравнение снапшотов, схлопнутые по id, молча теряли
~78 % таких строк; у tariffs та же картина (72 id на 100 строк,
id+housing_complex.id — 100/100).

unique_key влияет ТОЛЬКО на дедупликацию и на ключ снапшота. id_field
остаётся прежним — на нём держатся правки ячеек в студии, заметки и
record_history, и ломать их адресацию нельзя.
"""
from __future__ import annotations

import json
import os

from redcat.collection.scrape_dedup import dedup_rows, row_key
from redcat.collection.scrape_snapshot import compare_snapshots
from redcat.sources import registry as src


class Spec:
    key = "regulations"
    title = ""
    id_field = "id"
    name_field = "housing_complex_name"
    track_fields = ["date_to"]
    unique_key = ()

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


REG = Spec(unique_key=("id", "housing_complex_id"))


# ── row_key ──────────────────────────────────────────────────────────────
def test_row_key_falls_back_to_id_field():
    assert row_key({"id": "535.0"}, Spec()) == "535"          # как раньше
    assert row_key({"id": 535}, Spec()) == "535"


def test_row_key_composes_and_normalizes_parts():
    r = {"id": "12", "housing_complex_id": 700.0}
    assert row_key(r, REG) == "12|700"


def test_row_key_without_a_part_is_keyless():
    """Нет одной колонки ключа — строку не с чем схлопывать, она не теряется."""
    assert row_key({"id": "12"}, REG) is None


# ── дедуп ────────────────────────────────────────────────────────────────
def test_dedup_keeps_rows_that_share_id_but_differ_in_complex():
    rows = [{"id": "1", "housing_complex_id": 10, "date_to": "2026-01-01"},
            {"id": "1", "housing_complex_id": 20, "date_to": "2026-01-02"}]
    kept, removed, examples = dedup_rows(rows, REG)
    assert removed == 0 and len(kept) == 2, (kept, removed)
    assert examples == []


def test_dedup_still_collapses_identical_keys_keeping_freshest():
    rows = [{"id": "1", "housing_complex_id": 10, "last_update_date": "05.12.2025"},
            {"id": "1", "housing_complex_id": 10, "last_update_date": "01.02.2026"}]
    kept, removed, examples = dedup_rows(rows, REG)
    assert removed == 1 and len(kept) == 1
    assert kept[0]["last_update_date"] == "01.02.2026"
    assert examples == ["1|10"]


def test_dedup_works_with_unique_key_only():
    """Источник может задать только unique_key — без id_field не должна
    срабатывать прежняя отмена дедупа."""
    spec = Spec(id_field="", unique_key=("a", "b"))
    rows = [{"a": 1, "b": 2, "v": "old", "last_update_date": "01.01.2025"},
            {"a": 1, "b": 2, "v": "new", "last_update_date": "01.01.2026"}]
    kept, removed, _ = dedup_rows(rows, spec)
    assert removed == 1 and kept[0]["v"] == "new"


def test_keyless_rows_pass_through():
    """Строки без полной пары ключа не схлопываются: терялись бы данные."""
    rows = [{"id": "1"}, {"id": "1"}, {"housing_complex_id": 5}, {"note": "x"}]
    kept, removed, examples = dedup_rows(rows, REG)
    assert removed == 0 and len(kept) == 4, (kept, removed)
    assert examples == []


# ── сравнение снапшотов ─────────────────────────────────────────────────
def test_snapshot_keyed_by_composite_so_both_complexes_are_tracked():
    prev = {"1|10": {"id": "1", "housing_complex_id": 10, "date_to": "2026-01-01"}}
    new = [{"id": "1", "housing_complex_id": 10, "date_to": "2026-06-01"},
           {"id": "1", "housing_complex_id": 20, "date_to": "2026-01-05"}]
    changes, snap, id_less = compare_snapshots(prev, new, REG)
    kinds = {c["Категория"] for c in changes}
    assert len(snap) == 2 and id_less == 0, (snap, id_less)
    assert "regulations: Изменение поля" in kinds
    assert "regulations: Новая запись" in kinds


def test_snapshot_counts_rows_without_key_as_id_less():
    _ch, snap, id_less = compare_snapshots({}, [{"id": "1"}, {"id": "2"}], REG)
    assert snap == {} and id_less == 2, (snap, id_less)


def test_snapshot_without_unique_key_is_unchanged():
    plain = Spec()
    prev = {"7": {"id": "7", "date_to": "2026-01-01"}}
    _ch, snap, id_less = compare_snapshots(prev, [{"id": "7", "date_to": "2026-02-02"}],
                                           plain)
    assert set(snap) == {"7"} and id_less == 0


# ── спек: regulations/tariffs больше не дробятся по региону ──────────────
def _loaded_specs():
    from redcat.collection.scrape_config import SOURCES_DIR, SOURCES_EXT_DIR
    src.load_from_dir(SOURCES_DIR)
    src.load_from_dir(SOURCES_EXT_DIR)
    # припаркованные портал-спеки тоже: тест сверяет форму описания, а не то,
    # собирается источник сегодня или нет
    return {s.key: s for s in src.all_sources(include_disabled=True)}


def test_spec_region_free_and_unique_keyed():
    specs = _loaded_specs()
    reg, tar = specs["regulations"], specs["tariffs"]
    for s in (reg, tar):
        assert s.split_values_from is None, s.key
        assert s.split_param is None, s.key
        assert "{region_id}" not in s.url, s.url
        assert s.unique_key, s.key
    assert tuple(reg.unique_key) == ("id", "housing_complex_id")
    assert tuple(tar.unique_key) == ("id", "housing_complex.id")
    # id_field не менялся: на нём держатся правки в студии и record_history
    assert reg.id_field == "id" and tar.id_field == "id"
    # ЖК по-прежнему идёт по регионам и клеймит region_id
    hc = specs["housing_complexes"]
    assert hc.split_values_from == "regions" and hc.split_stamp_field == "region_id"


def test_unique_key_survives_json_shape_gate():
    """Форма поля не должна резаться валидатором: list -> tuple."""
    from redcat.sources import spec_validator
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "config", "sources", "redcat_estate.json")
    data = json.load(open(path, encoding="utf-8"))
    for item in data:
        assert not spec_validator.shape_errors(item), (item.get("key"),
                                                      spec_validator.shape_errors(item))
    specs = {i.get("key"): i for i in data}
    assert specs["regulations"]["unique_key"] == ["id", "housing_complex_id"]
