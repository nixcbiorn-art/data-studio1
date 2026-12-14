# -*- coding: utf-8 -*-
"""`*_report.json` в папке источников не должен становиться спеком.

Причина не гигиена, а потерянные данные: отчёт автогенератора фидов писался в
`config/sources_external/` и совпадал ключами с самими спеками. `register()`
перезаписывает по ключу, а glob читает файлы по алфавиту —
`parsing_feeds.json` раньше `parsing_feeds_report.json`, значит 157 рабочих
спеков заменялись строками аудита без `xml_record_tag`, `data_path` и семантики:
источник оставался «описан», но собирать уже ничего не умел.
"""
import json

from redcat.sources import reg_core

KEY = "zz_loader_guard_feed"


def _dir_with_report(tmp_path):
    spec = {"key": KEY, "url": "https://example.ru/feed/yandex.xml",
            "title": "Фид-страховка", "format": "xml", "parse_strategy": "xml_tag",
            "xml_record_tag": "offer", "id_field": "internal-id", "enabled": False}
    audit = {"key": KEY, "url": "https://example.ru/feed/yandex.xml",
             "confidence": 0.95, "records_in_sample": 12, "format": "xml",
             "record_tag": "offer", "id_field": "internal-id", "enabled": False,
             "sampled": True, "errors": []}
    (tmp_path / "parsing_feeds.json").write_text(
        json.dumps([spec], ensure_ascii=False), encoding="utf-8")
    (tmp_path / "parsing_feeds_report.json").write_text(
        json.dumps([audit], ensure_ascii=False), encoding="utf-8")
    return str(tmp_path)


def _load(directory):
    saved = dict(reg_core._REGISTRY)
    try:
        loaded = reg_core.load_from_dir(directory)
        return loaded, reg_core._REGISTRY.get(KEY)
    finally:
        reg_core._REGISTRY.clear()
        reg_core._REGISTRY.update(saved)


def test_report_file_is_skipped(tmp_path):
    loaded, spec = _load(_dir_with_report(tmp_path))
    assert loaded == 1 and spec is not None
    # спек дожил именно боевой, а не строка аудита с тем же ключом
    assert spec.xml_record_tag == "offer" and spec.parse_strategy == "xml_tag"


def test_spec_without_report_still_loads(tmp_path):
    directory = _dir_with_report(tmp_path)
    (tmp_path / "parsing_feeds_report.json").unlink()
    loaded, spec = _load(directory)
    assert loaded == 1 and spec is not None
