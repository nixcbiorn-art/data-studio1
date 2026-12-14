# -*- coding: utf-8 -*-
"""Перенос прежних спеков, когда адрес не ответил или исчез из снимка (make_feed_specs).

Регрессия, из-за которой появился `carried_over`: прогон 21.10 записал 157 спеков
вместо 173 — 23 адреса не ответили за 90 с, и файл переписался без них. Спеки
никто не терял, но выглядело как «источников стало меньше», а сбор перестал ходить
на эти фиды. Тем же правилом держатся адреса, которых сегодня нет в снимке ссылок
CRM: отчёт парсинга показывает только обойдённое, а не живое. Тесты идут без сети:
`--no-fetch` даёт отказ по каждому адресу, и видно ровно то, что должно — прежний
спек перенесён или нет.
"""
import json

from redcat.sources import reg_core
from redcat.tools import make_feed_specs as m

OLD_URL = "https://old.example.ru/feed/yandex.xml"
NEW_URL = "https://gone.example.ru/feed/yandex.xml"


def _write(tmp_path, name, rows):
    p = tmp_path / name
    p.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(p)


def _inputs(tmp_path):
    overview = _write(tmp_path, "overview.json", {"modules": [{
        "module": "domclick", "name": "ЖК Тест",
        "sources": [OLD_URL, NEW_URL]}]})
    prev_spec = {"key": "feed_old_example_ru_feed_yandex_xml", "title": "Фид old",
                 "url": OLD_URL, "format": "xml", "parse_strategy": "xml_tag",
                 "xml_record_tag": "offer", "id_field": "internal-id",
                 "enabled": False, "external": True}
    out = _write(tmp_path, "parsing_feeds.json", [prev_spec])
    rep = _write(tmp_path, "report.json", [{
        "key": prev_spec["key"], "url": OLD_URL, "confidence": 0.95,
        "records_in_sample": 12, "format": "xml", "record_tag": "offer",
        "id_field": "internal-id", "enabled": False, "sampled": True,
        "errors": []}])
    return overview, out, rep


def _main(argv):
    """`main()` с откатом реестра.

    Внутри он зовёт `already_collected()` → `load_from_dir` на боевые папки
    источников, а загрузчик регистрирует всё найденное в глобальном
    `_REGISTRY`. Без отката тест оставляет в процессе 170+ чужих источников, и
    следующий тест, который считает источники, видит не свои цифры.
    """
    saved = dict(reg_core._REGISTRY)
    try:
        m.main(argv)
    finally:
        reg_core._REGISTRY.clear()
        reg_core._REGISTRY.update(saved)


def _run(tmp_path, extra=()):
    overview, out, rep = _inputs(tmp_path)
    _main(["--overview", overview, "--out", out, "--report", rep,
           "--no-fetch", *list(extra)])
    with open(out, encoding="utf-8") as fh:
        specs = json.load(fh)
    with open(rep, encoding="utf-8") as fh:
        audit = json.load(fh)
    return specs, audit


def test_unreachable_feed_keeps_previous_spec(tmp_path):
    specs, audit = _run(tmp_path)
    assert [s["url"] for s in specs] == [OLD_URL]
    assert specs[0]["key"] == "feed_old_example_ru_feed_yandex_xml"
    assert specs[0]["enabled"] is False          # перенос не включает источник
    row = audit[0]
    assert row["carried_over"] is True and row["confidence"] == 0.95
    assert "нет образца" in row["errors"][0]


def test_no_carry_over_writes_only_today(tmp_path):
    specs, audit = _run(tmp_path, ["--no-carry-over"])
    assert specs == [] and audit == []


def test_url_absent_from_snapshot_is_carried_too(tmp_path):
    """Адрес, которого нет в сегодняшнем снимке ссылок, не должен съедать спек.

    `crm_parsing_overview_links` пишет сбор, и за вечер из него выпадают адреса
    (на прогоне 21.10 — три: macroserver, atrealt, setl). Прежний перенос знал
    только про «не ответил», поэтому установка новой сборки молча убирала
    источники, которых отчёт не показал, хотя фид жив.
    """
    overview, out, rep = _inputs(tmp_path)
    prev = json.load(open(out, encoding="utf-8"))
    vanished = {**prev[0], "key": "feed_vanished_example_ru_feed_yandex_xml",
                "url": "https://vanished.example.ru/feed/yandex.xml",
                "title": "Фид исчезнувший"}
    prev.append(vanished)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(prev, fh, ensure_ascii=False, indent=2)
    _main(["--overview", overview, "--out", out, "--report", rep, "--no-fetch"])
    specs = json.load(open(out, encoding="utf-8"))
    rows = json.load(open(rep, encoding="utf-8"))
    assert [s["url"] for s in specs] == [OLD_URL, vanished["url"]]
    assert specs[1]["enabled"] is False
    row = [r for r in rows if r["url"] == vanished["url"]][0]
    assert row["carried_over"] is True
    assert "снимке" in row["errors"][0]
    # ключ прежнего спекa не меняется на `_2`: адрес не участвовал в разборе,
    # и `planned` его не знает — берётся ключ из прежнего файла
    assert row["key"] == vanished["key"]


def test_previous_files_missing_is_not_an_error(tmp_path):
    overview = _write(tmp_path, "overview.json", {"modules": [{
        "module": "x", "name": "ЖК", "sources": [OLD_URL]}]})
    out = str(tmp_path / "нет-такого-файла.json")
    rep = str(tmp_path / "тоже-нет.json")
    _main(["--overview", overview, "--out", out, "--report", rep, "--no-fetch"])
    assert json.load(open(out, encoding="utf-8")) == []


def test_previous_by_url_ignores_broken_files(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{не json", encoding="utf-8")
    assert m.previous_by_url(str(bad), str(bad)) == {}
