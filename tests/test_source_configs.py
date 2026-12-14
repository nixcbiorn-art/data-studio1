"""Все описания источников в config/ проходят новый check_spec без ошибок.

Регрессии цикла правок 2026-10: unknown-preprocess и derived-формулы на
пре-mapping имена (fsk_apartments `areaTotal`) молча ломали сбор; теперь это
ловит валидатор, а тест не даёт конфигам снова разъехаться.
"""
import json
from pathlib import Path

import pytest

from redcat.sources.reg_core import _spec_from_dict
from redcat.sources.spec_validator import check_spec

CONFIG_DIRS = ("config/sources", "config/sources_external")


def _specs():
    root = Path(__file__).resolve().parent.parent
    for d in CONFIG_DIRS:
        for f in sorted((root / d).glob("*.json")):
            raw = json.loads(f.read_text(encoding="utf-8"))
            # встречаются файлы-списки нескольких спеков (redcat_estate.json)
            items = raw if isinstance(raw, list) else [raw]
            for i, item in enumerate(items):
                yield f.name if len(items) == 1 else f"{f.name}#{i}", item


@pytest.mark.parametrize("name,raw", list(_specs()),
                         ids=[n for n, _ in _specs()])
def test_source_spec_valid(name, raw):
    spec = _spec_from_dict(raw)
    errors = [msg for level, msg in check_spec(spec) if level == "error"]
    assert not errors, f"{name}: {errors}"
