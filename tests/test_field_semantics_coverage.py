# -*- coding: utf-8 -*-
"""Тест, закрепляющий расширенное распознавание полей.

Словарь семантики и алгоритм classify() были расширены; без теста регрессия
незаметна: ошибочная категория молча меняет набор numeric_fields у спеки и
дедуп в следующем сборе.
"""
from redcat.data import field_semantics as fs


def test_category_count_and_dictionary_is_not_empty():
    cats = fs._load()
    assert len(cats) >= 60, "разделов стало меньше шестидесяти — словарь сжался"
    syn = sum(len(c.get("canonical") or []) for c in cats.values())
    assert syn >= 280, "синонимов стало меньше 280"


def test_form_qualifier_beats_entity_name():
    """Слаг/ссылка/фото — это форма значения, а не название сущности."""
    assert fs.classify("housing_complex_slug") == "slug"
    assert fs.classify("complex_url") == "url"
    assert fs.classify("image_url") == "images"
    assert fs.classify("phone_number") == "phone"


def test_composite_names_resolve_by_tokens():
    """Имена, собранные из слов, которых нет в словаре целиком."""
    assert fs.classify("mortgage_payment") == "mortgage"
    assert fs.classify("area_kitchen") == "kitchen_area"
    assert fs.classify("living_space") == "living_area"
    assert fs.classify("sales_agent_organization") == "agent"
    assert fs.classify("ceiling_height") == "ceiling_height"
    assert fs.classify("total_apartments") == "quantity"
    assert fs.classify("metro_time") == "metro"


def test_boolean_prefixes_become_flag_or_inner_category():
    """`is_`/`has_` не должны уходить в «не распознано»."""
    assert fs.classify("has_terrace") == "outdoor"
    assert fs.classify("is_new") in ("flag", "status")
    cat, conf, source = fs.classify_full("can_work")
    assert cat is not None and conf > 0, "флаг задачи распознавать не научились"


def test_names_that_used_to_be_unknown_are_known_now():
    """Колонки, которые словарь до расширения не знал вовсе."""
    previously_unknown = ("currency", "apartment", "built_year", "section",
                          "bathrooms", "renovation", "locality", "country",
                          "labels", "brandbook", "priority", "slug", "img",
                          "haggle", "plan_3d", "ppm")
    unknown = [n for n in previously_unknown if fs.classify(n) is None]
    assert not unknown, "эти имена снова нераспознанны: %r" % unknown


def test_stem_handles_plural_and_cases():
    """Множественное число и падежи не должны ломать совпадение."""
    assert fs.classify("categories") is not None
    assert fs.classify("decorations") == "decoration"
    assert fs._stem("categories") == "category"
    assert fs._stem("apartments") == "apartment"


def test_derived_and_checks_rules_are_present():
    cfg = fs._load_full()
    names = {r["name"] for r in cfg.get("_derived_rules") or []}
    assert {"price_per_sqm", "kitchen_share", "living_share", "discount_rub"} <= names
    fields = {c["field"] for c in cfg.get("_checks_rules") or []}
    assert {"ceiling_height", "build_year", "discount"} <= fields
