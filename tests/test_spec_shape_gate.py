"""Гейт ФОРМЫ полей черновика перед записью файла источника.

dataclass не проверяет заявленные типы, поэтому «data_path»: 123 или
«numeric_fields»: "price" проходили старый валидатор, ложились в
config/sources/*.json и ломали сбор молча — ровно тот класс ошибок, от
которого RedCat защищает себя везде. Здесь проверяется и обратное: живые
конфиги источников не должны спотыкаться о новый гейт (ложные срабатывания
дороже пропущенных).
"""
import json

import pytest

from redcat.sources import reg_files, spec_validator


BASE = {"key": "demo_src", "url": "https://demo.example/api/flats"}


def _errors(spec_dict):
    return spec_validator.shape_errors(dict(BASE, **spec_dict))


def test_path_fields_reject_numbers():
    errs = _errors({"data_path": 123})
    assert errs and "data_path" in errs[0]
    assert "путь в ответе" in errs[0]


def test_list_fields_reject_bare_string():
    errs = _errors({"numeric_fields": "price"})
    assert errs and "numeric_fields" in errs[0]
    assert "списком" in errs[0]


def test_list_fields_reject_non_string_items():
    errs = _errors({"group_fields": ["complex", 7]})
    assert errs and "имена колонок" in errs[0]


def test_dict_fields_reject_scalars_and_bad_derived_values():
    assert _errors({"mapping": ["a", "b"]})
    assert _errors({"derived": {"price_per_sqm": 5000}})


def test_number_and_boolean_fields_reject_strings():
    assert _errors({"page_size": "50"})
    assert _errors({"browser_headless": "yes"})
    assert _errors({"concurrency": 8.5})


def test_nullable_and_empty_values_still_pass():
    assert not _errors({"max_records": None, "overflow_sort": None})
    assert not _errors({"data_path": [], "derived": {}, "headers": {}})
    assert not _errors({"data_path": ["data", "attributes"],
                        "numeric_fields": ["price", "area"],
                        "derived": {"x": "price / area"}})


def test_validate_for_save_refuses_bad_shape(tmp_path):
    draft = dict(BASE, data_path=123)
    errors, _warnings = reg_files.validate_for_save(draft)
    assert errors and "data_path" in errors[0]
    # файл на диске не появляется: вызывающий обязан показать причину
    with pytest.raises(ValueError):
        reg_files.save_source_file(tmp_path, draft)
    assert list(tmp_path.glob("*.json")) == []


def test_validate_for_save_accepts_good_shape(tmp_path):
    draft = dict(BASE, data_path=["data"], id_field="id", name_field="title",
                 numeric_fields=["price"], group_fields=["complex"])
    errors, _warnings = reg_files.validate_for_save(draft)
    assert not errors
    path = reg_files.save_source_file(tmp_path, draft)
    assert json.loads(path.read_text(encoding="utf-8"))["key"] == "demo_src"


def test_real_source_configs_survive_the_gate():
    """Живые конфиги — единственный тест, который ловит ложные срабатывания."""
    import glob
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    checked = 0
    for file in sorted(glob.glob(os.path.join(root, "config", "**", "*.json"),
                                 recursive=True)):
        try:
            with open(file, encoding="utf-8") as f:
                payload = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if not isinstance(item, dict) or "url" not in item:
                continue
            checked += 1
            assert not spec_validator.shape_errors(item), (
                f"{file}: {item.get('key')}")
    assert checked >= 20, f"проверено всего {checked} спеков — glob сломался?"
