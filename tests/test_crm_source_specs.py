"""CRM-источники в config/sources/crm.json: десять спеков, собранных по форме
живых ответов, а не по догадке.

После переезда платформы CRM — второй контур доступа, и договорённости у него
другие, чем у портала и шлюза кабинета. Каждое поле ниже уже ломалось или
грозило сломаться молча:

1. `auth_realm: "crm"` — иначе сборщик отдаст запрос с Bearer-токеном портала
   и получит 401 там, где данные лежат открыто;
2. у CRM нет `links.next`: ссылка на следующую страницу остаётся дефолтом спека,
   и стратегия `auto` остановилась бы на первой странице — 100 ЖК из 1986
   выглядели бы как полный сбор;
3. ручки без пагинации (`/api/regions`, словари, лента парсинга) не должны
   получать `page[size]`/`page`: пустой параметр — единственный способ не
   слать мусор, который сервер игнорирует;
4. `/api/tasks/counters` отвечает объектом, а не списком — без `json_object`
   и препроцессора источник собирался бы в ноль строк;
5. ключ спека = имя таблицы: пересечение с таблицами шлюза затёрло бы ЖК или
   лоты при сохранении.

Сети нет: проверяем файлы описаний, реестр и словаря веб-слоя.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from redcat.sources import registry as src
from redcat.sources import spec_validator as sv
from redcat.web import web_routes_crm

ROOT = Path(__file__).resolve().parent.parent
CRM_FILE = ROOT / "config" / "sources" / "crm.json"
CRM_HOST = "crm.redcat.ai"

PAGED = {"crm_complexes", "crm_suppliers", "crm_tasks"}
UNPAGED = {"crm_task_counters", "crm_parsing_requests", "crm_task_types",
           "crm_regions", "crm_filter_fields", "crm_parsing_overview",
           "crm_parsing_overview_links"}


@pytest.fixture(scope="module", autouse=True)
def loaded_registry():
    src.load_from_dir(ROOT / "config" / "sources")
    src.load_from_dir(ROOT / "config" / "sources_external")
    return src.all_sources(include_disabled=True)


def _spec(key):
    spec = src.get(key)
    assert spec is not None, f"источник {key} не зарегистрирован"
    return spec


def test_all_eight_specs_are_registered_in_the_crm_realm():
    entries = json.loads(CRM_FILE.read_text(encoding="utf-8"))
    assert len(entries) == 10
    for entry in entries:
        spec = _spec(entry["key"])
        assert spec.auth_realm == "crm", f"{spec.key}: не в контуре CRM"
        assert not spec.external
        assert CRM_HOST in spec.url


def test_no_crm_key_collides_with_a_gateway_table():
    """Ключ = имя таблицы; дубль тихо перетасовал бы данные между контурами."""
    keys = [s.key for s in src.all_sources(include_disabled=True)]
    crm = [k for k in keys if k.startswith("crm_")]
    assert len(crm) == 10
    assert len(set(keys)) == len(keys), (
        f"переопределение ключа: {sorted({k for k in keys if keys.count(k) > 1})}")


def test_pagination_follows_the_contract_crm_actually_honours():
    for key in PAGED:
        spec = _spec(key)
        assert list(spec.next_link_path) == [], f"{key}: у CRM нет links.next"
        assert spec.pagination_strategy == "page_number"
        assert (spec.page_size_param, spec.page_number_param) == ("page[size]", "page")
        assert spec.page_size == 100
        assert list(spec.total_path) == ["meta", "total"]
    for key in UNPAGED:
        spec = _spec(key)
        assert spec.pagination_strategy == "stop", f"{key}: ручка без пагинации"
        assert not spec.page_size_param and not spec.page_number_param, (
            f"{key}: сборщик допишет параметры, которые сервер не просили")


def test_tasks_are_collected_as_the_whole_board():
    """`scope=mine` по умолчанию: 1 задача вместо 55 — и это выглядело бы как
    «задач почти нет», а не как недособранный источник."""
    url = _spec("crm_tasks").url
    assert "scope=all" in url and "status=all" in url


def test_the_task_board_is_parked_out_of_the_run():
    """Список задач снят со сбора — по слову пользователя 21.10.2026.

    Спека осталась на месте, но с `"enabled": false`: `plan_run()` относит её
    в `parked` и печатает в лог, так что «не собрали задачи» — видимое решение,
    а не тихая потеря строк; экран CRM помечает её «источник выключен».
    Выключен именно список: счётчики SLA (`crm_task_counters`) и словарь типов
    задач продолжают собираться.
    """
    from redcat.collection.redcat_scraper import plan_run
    assert _spec("crm_tasks").enabled is False
    assert _spec("crm_task_counters").enabled is True
    plan = plan_run(src.all_sources(include_disabled=True))
    assert "crm_tasks" in plan["parked"]
    assert "crm_tasks" not in [s.key for s in plan["specs"]]


def test_counters_source_reads_an_object_and_still_gets_a_key():
    spec = _spec("crm_task_counters")
    assert spec.parse_strategy == "json_object"
    assert spec.preprocess == "crm_counters_row"
    rows = src.PREPROCESSORS["crm_counters_row"](
        {"items": [{"mineOpen": 0, "role": 37}]}, None)
    assert rows == [{"mineOpen": 0, "role": 37, "id": "tasks_counters"}]


def test_data_paths_point_where_crm_puts_the_list():
    expect = {
        "crm_complexes": ("data",),
        "crm_suppliers": ("data",),
        "crm_tasks": ("data",),
        "crm_task_counters": ("data",),
        "crm_parsing_requests": ("data", "rows"),
        "crm_task_types": ("data",),
        "crm_regions": ("data",),
        "crm_filter_fields": ("data", "fields"),
        "crm_parsing_overview": ("data",),
        "crm_parsing_overview_links": ("data",),
    }
    for key, path in expect.items():
        assert tuple(_spec(key).data_path) == path, key


def test_specs_pass_the_static_check():
    for key in list(PAGED) + list(UNPAGED):
        assert sv.check_spec(_spec(key)) == [], key


def test_the_crm_screen_counts_only_live_sources():
    """Раньше экран говорил «crm-спеков нет»; проверка на цифре, а не на тексте,
    потому что ровно так же её читает кнопка «Собрать выбранное».

    21.10.2026 цифра сдвинулась с 10 на 9, и это не потеря описания: `crm_tasks`
    припаркована (`"enabled": false`), а экран строится по живым источникам.
    Десять спеков в файле остаются — проверка ниже держит именно файл, чтобы
    «сняла с сбора» не превратилось со временем в «удалила описание».
    """
    assert web_routes_crm.source_counts()["crm"] == 9
    assert len(json.loads(CRM_FILE.read_text(encoding="utf-8"))) == 10


def test_overview_report_expands_into_three_groups():
    """`/api/parsing/overview` — отчёт с тремя массивами, а не список.

    data_path умеет вынимать один массив, поэтому разбор в препроцессоре.
    Если он однажды перестанет склеивать группы, таблица молча потеряет две
    трети строк: 184 модуля вместо 1 880 записей отличимы от полного сбора
    только этой проверкой.
    """
    payload = {"data": {
        "at": "2026-10-21T07:53:53+00:00", "staleDays": 3,
        "modules": [{"level": "module", "key": "a101", "name": "a101",
                     "complexes": 13, "problems": 0, "state": "waiting",
                     "sources": ["https://a101.ru/feeds/yandex/"],
                     "tenants": [{"id": "ru-redcat", "name": "РЭДКЭТ"}],
                     "errors": []}],
        "complexes": [{"level": "complex", "key": "d69b", "name": "ЖК",
                       "complexes": 1, "problems": 0, "state": "waiting",
                       "sources": [], "tenants": [], "errors": []}],
        "developers": [{"level": "developer", "key": "e57f", "name": "36 ТРЕСТ",
                        "complexes": 1, "problems": 0, "state": "waiting",
                        "sources": [], "tenants": [], "errors": []}],
    }}
    for form in (payload, {"items": [payload["data"]]}):
        rows = src.PREPROCESSORS["crm_parsing_overview_rows"](form, None)
        assert len(rows) == 3, "не все группы развернулись"
        assert {r["id"] for r in rows} == {"module:a101", "complex:d69b",
                                           "developer:e57f"}, rows
        assert {r["overview_group"] for r in rows} == {"modules", "complexes",
                                                       "developers"}
        assert all(r["staleDays"] == 3 and r["overviewAt"] for r in rows)
        first = next(r for r in rows if r["id"] == "module:a101")
        assert first["sources"] == "https://a101.ru/feeds/yandex/"
        assert first["tenants"] == "РЭДКЭТ"


def test_overview_spec_reads_the_report_not_a_list():
    """Без json_object data_path=["data"] указывает на словарь, и обычный
    постраничный парсер вернул бы пустой список — сбор из 0 записей."""
    spec = _spec("crm_parsing_overview")
    assert spec.parse_strategy == "json_object"
    assert spec.preprocess == "crm_parsing_overview_rows"


def test_links_source_puts_every_link_on_its_own_row():
    """`sources` отчёта — массив ссылок разной природы.

    В отчёте-таблице они свёрнуты в одну строку текста, поэтому для разбора
    «какой источник за что отвечает» нужна отдельная спека с одной ссылкой на
    строку. Ключ — хеш от (группа, объект, ссылка): порядковый номер
    превращал бы перестановку ссылок в «удаление + создание» при каждом
    прогоне.
    """
    payload = {"data": {"at": "2026-10-21T07:53:53+00:00", "staleDays": 3,
                        "modules": [],
                        "complexes": [{"level": "complex", "key": "c-1",
                                       "name": "ЖК", "module": "cian",
                                       "developer": "Д", "state": "waiting",
                                       "stale": False, "problems": 0,
                                       "errors": [],
                                       "sources": ["https://site.ru/feeds/yandex/",
                                                   "https://site.ru/x.xml"]}],
                        "developers": []}}
    rows = src.PREPROCESSORS["crm_parsing_overview_link_rows"](payload, None)
    assert len(rows) == 2, rows
    assert len({r["id"] for r in rows}) == 2, "ключи ссылок одного объекта не различаются"
    assert [r["link_kind"] for r in rows] == ["фид Яндекса", "XML-экспорт"], rows
    assert {r["link_host"] for r in rows} == {"site.ru"}
    assert all(r["key"] == "c-1" and r["level"] == "complex" for r in rows)
