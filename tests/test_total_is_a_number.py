"""`total` обязан быть числом — иначе прогон падает, а не недобирает.

21.10.2026 сбор CRMsources упал на втором источнике: у `/api/parsing/requests`
списка-пагинации нет, в спеке поэтому `total_path: []`, а `dig` по пустому
пути возвращает ВЕСЬ ответ. Парсер честно положил словарь в `total`,
сборщик сравнил `len(строк) < total` — `TypeError: '<' not supported between
instances of 'int' and 'dict'`. Полчаса прогона и уже собранные 1986 ЖК были
потеряны, потому что падал весь процесс, а не источник.

Проверяем три вещи:

1. парсер отдаёт в `total` число или `None` — ни словарь, ни список, ни `bool`;
2. сборщик на источнике без счётчика доходит до конца и помечает сбор полным;
3. там, где счётчик есть (`meta.total`), полнота по-прежнему считается.

Сети нет: ответы подменяются заглушкой на уровне `fetch_raw`.
"""

from __future__ import annotations

import json

import pytest

from redcat.collection import scrape_pages
from redcat.sources import registry as src
from redcat.sources.reg_parsers import _as_total, parse_payload


def _spec(**kw):
    base = dict(key="probe_source", url="https://crm.example.test/api/x",
                title="Проба")
    base.update(kw)
    return src._spec_from_dict(base)


def _answer(payload):
    """Так выглядит успех `fetch_raw`: статус и тело в байтах."""
    return {"status": 200, "body": json.dumps(payload).encode("utf-8")}


@pytest.fixture
def no_network(monkeypatch):
    """Один и тот же ответ на любую страницу — удобно ловить зацикливание."""
    calls = []

    def fake_fetch_raw(url, spec, session=None):
        calls.append(url)
        return dict(_answer(spec._canned))

    monkeypatch.setattr(src, "fetch_raw", fake_fetch_raw)
    return calls


# ──────────────────────────────────────────────────────────────
#  ПАРСЕР
# ──────────────────────────────────────────────────────────────
def test_empty_total_path_does_not_return_the_whole_response():
    spec = _spec(data_path=["data", "rows"], total_path=[])
    parsed = parse_payload({"data": {"rows": [{"id": 1}], "counts": {"open": 1}}},
                           spec)
    assert parsed["items"] == [{"id": 1}]
    assert parsed["total"] is None, (
        "пустой total_path = «счётчика нет», а не весь ответ: словарь в total "
        "уронил сравнение длины в сборщике")


def test_meta_total_still_reaches_the_collector():
    spec = _spec(data_path=["data"], total_path=["meta", "total"])
    parsed = parse_payload({"data": [{"id": 1}], "meta": {"total": 1986}}, spec)
    assert parsed["total"] == 1986


def test_counters_object_becomes_one_row():
    """`json_object`: объект счётчиков → строка, а не пустой список."""
    spec = _spec(parse_strategy="json_object", data_path=["data"], total_path=[])
    parsed = parse_payload({"data": {"mineOpen": 0, "role": 1}}, spec)
    assert parsed["items"] == [{"mineOpen": 0, "role": 1}]
    assert parsed["total"] is None


@pytest.mark.parametrize("value,expected", [
    (1986, 1986), ("1986", 1986), (" 12 ", 12), (12.7, 12),
    (True, None), (False, None), (None, None), ({}, None), ([1], None),
    ("много", None), ("", None), (["5"], None),
])
def test_total_accepts_only_numbers(value, expected):
    assert _as_total(value) == expected


# ──────────────────────────────────────────────────────────────
#  СБОРЩИК
# ──────────────────────────────────────────────────────────────
def test_pages_run_survives_a_source_without_a_counter(no_network):
    spec = _spec(key="crm_parsing_requests",
                 data_path=["data", "rows"], total_path=[],
                 next_link_path=[], pagination_strategy="stop",
                 page_size_param="", page_number_param="",
                 id_field="id", name_field="complexName")
    spec._canned = {"data": {"rows": [{"id": "r1", "complexName": "ЖК"}],
                             "counts": {"open": 1}}}
    rows, incomplete, reported = scrape_pages.fetch_pages(
        spec.url, None, spec, label=spec.key)
    assert rows == [{"id": "r1", "complexName": "ЖК"}]
    assert reported is None and incomplete is False
    assert len(no_network) == 1, "источник без пагинации должен спросить один раз"


def test_pages_run_still_walks_pages_when_total_exists(no_network):
    spec = _spec(key="crm_complexes", data_path=["data"],
                 total_path=["meta", "total"], next_link_path=[],
                 pagination_strategy="page_number", page_size=2,
                 page_size_param="page[size]", page_number_param="page",
                 id_field="id", name_field="name")
    spec._canned = {"data": [{"id": 1, "name": "А"}, {"id": 2, "name": "Б"}],
                    "meta": {"total": 4}}
    rows, incomplete, reported = scrape_pages.fetch_pages(
        spec.url, None, spec, label=spec.key)
    assert reported == 4
    assert len(no_network) == 2, (
        "total=4 при page_size=2 — второй страницей жертвовать нельзя")
    # Заглушка отдаёт один и тот же ответ, и сборщик на странице 2 видит
    # повторение id — предохранитель от зацикливания (scrape_pages, stalled).
    assert len(rows) == 2 and incomplete is True


def test_pages_run_flags_a_short_collection(no_network):
    """Числовой total по-прежнему участвует в verdict «собрали не всё»."""
    spec = _spec(key="crm_suppliers", data_path=["data"],
                 total_path=["meta", "total"], next_link_path=[],
                 pagination_strategy="stop", page_size=100,
                 page_size_param="page[size]", page_number_param="page",
                 id_field="id", name_field="name")
    spec._canned = {"data": [{"id": 1, "name": "А"}], "meta": {"total": 533}}
    rows, incomplete, reported = scrape_pages.fetch_pages(
        spec.url, None, spec, label=spec.key)
    assert reported == 533 and incomplete is True
