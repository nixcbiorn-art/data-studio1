"""Стенд контент-менеджера экраном внутри продукта: маршруты студии и один файл.

Стенд теперь живёт в двух местах: отдельный сервер на 8899 (как был) и экран
студии `/stand.html` с маршрутами `/api/stand/*`. Под проверкой именно шов между
ними, потому что именно он ломается незаметно:

1. страница зовёт маршрут, которого в диспетчере нет → панель молча пустая;
2. копий страницы две → они расходятся, и «в студии цены считаются иначе»;
3. CSV-выгрузка или ошибка теряют свой вид при переносе на транспорт студии;
4. правка через продукт пишет куда-то не туда;
5. фильтр по региону показывает одно, а карточки — другое (счётчик обязан
   считаться по тем же строкам со слоями правок, что и выдача);
6. выгрузка CSV не знает про фильтры витрины: человек выбирает «Крым без цен»,
   скачивает всю базу и узнаёт об этом уже в Excel;
7. выгрузка CSV не знает про выбранные поля: отметили 3 колонки, в файле 62 —
   или, что хуже, неизвестное имя колонки молча превращается в «снова все».

Всё это проверяется на временных базах: `stand.db`, `studio.db` и «сборка»
лежат в `tmp_path`, реальные файлы тесты не трогают. Сетевых вызовов в слое
стенда нет, поэтому заглушить тут нечего — и это тоже часть проверки: ответы
считаются из файлов, а не из воздуха.
"""
from __future__ import annotations

import contextlib
import csv
import io
import json
import re
import sqlite3
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from redcat.core import paths
from redcat.data import studio_store
from redcat.stand import stand_data, stand_overlay, stand_server
from redcat.web import web_handler

WEB_STATIC = Path(web_handler.__file__).parent / "static"
PAGE = WEB_STATIC / "stand.html"

DATA_SCRIPT = """
CREATE TABLE housing_complexes (
    id INTEGER PRIMARY KEY, name TEXT, developer TEXT, description TEXT,
    price INTEGER, image TEXT, min_price_apartments TEXT,
    min_price_apartments_formatted TEXT, region_id TEXT
);
INSERT INTO housing_complexes VALUES
  (1, '  Полный  ', 'брусника', 'есть текст', 4900000,
      '{"links":{"original":"a"}}', '5000000', '5 000 000', '20003956'),
  (2, 'Дыра', '', '', NULL, NULL, NULL, NULL, '20003956'),
  (3, ' Без картинки ', 'ЛСР', 'текст есть', 1000000, NULL, '', '', '20009999');
CREATE TABLE apartments (
    id INTEGER PRIMARY KEY, housing_complex_id INTEGER, type TEXT, price TEXT
);
INSERT INTO apartments VALUES
  (101, 1, '1к. квартира', '5000000'),
  (102, 3, '2к. квартира', '0');
-- Справочник регионов: id здесь целые, у ЖК — строка (как в настоящей сборке),
-- и «Крым» без единого комплекса: фильтр обязан показывать и такие субъекты.
CREATE TABLE regions (id INTEGER PRIMARY KEY, name TEXT);
INSERT INTO regions VALUES (20003956, 'Москва - МО'), (20007660, 'Крым');
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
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
    from redcat.stand import stand_catalog
    stand_catalog._lack_cache.clear()          # скан не должен помнить прошлый прогон

    def signature():
        """Отпечаток правок стенда — как настоящий, но без базы студии.

        Константой его не оставляем иначе «правка → счётчик сдвинулся» было бы
        нечем проверить: скан обязан протухать от нового пакета.
        """
        with stand_overlay.connect() as c:
            rows, top, active = c.execute(
                "SELECT COUNT(*), COALESCE(MAX(rowid), 0), COALESCE(SUM(active), 0) "
                "FROM sedits").fetchone()
        return f"stand:{rows}:{top}:{active}"

    monkeypatch.setattr(stand_catalog, "_overlay_signature", signature)
    return SimpleNamespace(root=tmp_path, data_db=data_db, stand_db=stand_db,
                           studio_db=studio_db, monkeypatch=monkeypatch)


class _Route(web_handler.Handler):
    """Заглушка HTTP-слоя студии: ловим payload, статус, тип и заголовки."""

    def __init__(self):
        self.payload = None
        self.status = None
        self.content_type = None
        self.headers = None
        self.error = None

    def _send(self, obj, status=200, content_type="application/json", headers=None):
        self.payload, self.status = obj, status
        self.content_type, self.headers = content_type, headers

    def _error(self, message, status=400):
        self.error, self.status = str(message), status
        self.payload = {"error": str(message)}


def get(env, sub, **params):
    """GET `/api/stand/<sub>` через диспетчер студии, как его видит браузер."""
    r = _Route()
    r._api_get("stand/" + sub, {k: [str(v)] for k, v in params.items()})
    assert r.error is None or "Неизвестный маршрут" not in r.error, r.error
    return r


def post(env, sub, body=None):
    r = _Route()
    r._api_post("stand/" + sub, body or {})
    assert r.error is None or "Неизвестный маршрут" not in r.error, r.error
    return r


def csv_of(r):
    """Ответ выгрузки → (имя файла, шапка, строки данных).

    Разбор один на все тесты: сравниваем ровно число строк, чтобы «в файле то
    же, что на экране» не превращалось в «там что-то есть».
    """
    assert r.status == 200 and r.content_type == "text/csv; charset=utf-8", r.payload
    assert isinstance(r.payload, bytes), "CSV уходит байтами"
    rows = list(csv.reader(io.StringIO(r.payload.decode("utf-8-sig"))))
    disposition = " ".join(f"{k}: {v}" for k, v in (r.headers or {}).items())
    assert "attachment" in disposition, disposition
    name = re.search(r'filename="([^"]+)"', disposition)
    assert name, disposition
    return name.group(1), (rows[0] if rows else []), rows[1:]


# ──────────────────────────────────────────────────────────────
#  ОДИН ФАЙЛ И ПРАВИЛЬНЫЕ ПУТИ
# ──────────────────────────────────────────────────────────────
def test_the_page_lives_in_the_product_and_exists_once():
    assert PAGE.is_file(), "страница стенда должна лежать в статике студии"
    dup = paths.STAND_DIR / "stand.html"
    assert not dup.exists(), (
        f"копия страницы в {dup}: два файла начнут расходиться — "
        "отдельный сервер догружает её из статики студии")


def test_the_page_chooses_the_product_api_prefix():
    text = PAGE.read_text(encoding="utf-8")
    assert 'IN_STUDIO = /\\/stand\\.html$/i.test(location.pathname)' in text
    assert "'/api/stand'" in text, "в продукте запросы идут на маршруты студии"
    assert "await fetch(url(path), opts)" in text, "все вызовы идут через url()"


def test_every_route_the_page_calls_is_served(env):
    """Ни одного «маршрута нет» между страницей и диспетчером студии."""
    text = PAGE.read_text(encoding="utf-8")
    gets = set(re.findall(r"api\(\s*[`'\"]/api/([a-z0-9_./]+)", text))
    posts = set(re.findall(r"post\(\s*[`'\"]/api/([a-z0-9_./]+)", text))
    # выгрузка собирается адресом, а не вызовом api(): `location.href = url(...)`
    gets |= set(re.findall(r"url\(\s*[`'\"]/api/([a-z0-9_./]+)", text))
    assert {"overview", "catalog", "entrances", "rows", "record", "batches",
            "export.csv"} <= gets, gets
    assert {"preview", "apply", "push", "revert", "import", "map"} <= posts, posts
    missing = []
    for route in sorted(gets):
        r = _Route()
        r._api_get("stand/" + route, {})
        if r.error and "нет такого адреса" in r.error:
            missing.append(f"get {route}")
    for route in sorted(posts):
        r = _Route()
        r._api_post("stand/" + route, {})
        if r.error and "нет такого адреса" in r.error:
            missing.append(f"post {route}")
    assert not missing, f"страница зовёт маршруты вне стендового слоя: {missing}"


def test_stand_routes_do_not_leak_into_the_flat_namespace(env):
    """`/api/catalog` студии не существует: стенд отвечает только по префиксу."""
    r = _Route()
    assert r._api_stand_get("catalog", {}) is False
    assert r._api_stand_post("apply", {}) is False
    assert r._api_stand_get("stand/health", {}) is True


# ──────────────────────────────────────────────────────────────
#  ЧТО РЕАЛЬНО СЧИТАЕТСЯ ЧЕРЕЗ ПРОДУКТ
# ──────────────────────────────────────────────────────────────
def test_catalog_and_lack_filters_work_through_the_product(env):
    r = get(env, "catalog")
    assert r.status == 200
    assert r.payload["total"] == 3
    counts = {f["key"]: f["count"] for f in r.payload["lack_flags"]}
    assert counts["description"] == 1 and counts["price"] == 2

    only = get(env, "catalog", lack="description")
    assert [c["name"] for c in only.payload["cards"]] == ["Дыра"]
    assert only.payload["total"] == counts["description"]


# ──────────────────────────────────────────────────────────────
#  РЕГИОН: счётчики, фильтр и правка, которая двигает счётчик
# ──────────────────────────────────────────────────────────────
def test_region_counters_come_with_the_catalog(env):
    """Список регионов едет в том же ответе, что и витрина: отдельного запроса фронту не нужно."""
    r = get(env, "catalog")
    by_id = {x["id"]: x for x in r.payload["regions"]}
    assert by_id["20003956"] == {"id": "20003956", "name": "Москва - МО", "count": 2}
    assert by_id["20007660"]["count"] == 0, "регион без ЖК должен быть виден нулём"
    assert by_id["20009999"]["name"] == "нет в справочнике (20009999)"
    assert sum(x["count"] for x in r.payload["regions"]) == r.payload["total"] == 3


def test_region_filter_narrows_the_showcase(env):
    r = get(env, "catalog", region="20003956")
    assert r.payload["total"] == 2
    assert sorted(c["id"] for c in r.payload["cards"]) == [1, 2]
    assert r.payload["region_name"] == "Москва - МО"


def test_region_also_accepts_its_name(env):
    """Фильтр по названию convenience: «Крым» = тот же id, и пустая выдача честна."""
    r = get(env, "catalog", region="Крым")
    assert r.payload["region"] == "20007660" and r.payload["total"] == 0
    assert r.payload["cards"] == []


def test_unknown_region_is_an_honest_error(env):
    r = get(env, "catalog", region="Атлантида")
    assert r.status == 400 and "региона" in r.error


def test_region_edit_moves_the_counter(env):
    """Поправка `region_id` переносит комплекс: и в счётчике, и в выдаче.

    Скан флагов кэшируется по отпечатку правок — без него тест проверял бы
    вчерашние счётчики.
    """
    post(env, "edit_cell", {"db": "redcat", "table": "housing_complexes",
                            "record_id": 3, "field": "region_id",
                            "value": "20007660"})
    by_id = {x["id"]: x for x in get(env, "catalog").payload["regions"]}
    assert by_id["20007660"]["count"] == 1 and "20009999" not in by_id
    assert get(env, "catalog", region="20007660").payload["total"] == 1


def test_the_page_wires_the_region_filter(env):
    text = PAGE.read_text(encoding="utf-8")
    assert 'id="catRegion"' in text, "на витрине должен быть селектор региона"
    assert "renderRegion();" in text
    assert "p.set('region', C.region)" in text
    assert "C.region = ''; loadCatalog(true)" in text, "«сбросить» снимает и регион"


def test_entrances_of_a_complex_come_back_through_the_product(env):
    r = get(env, "entrances", id=1)
    assert r.payload["lots_total"] == 1
    assert r.payload["entrances"][-1]["apartments"][0]["id"] == 101


def test_csv_export_is_a_file_not_json(env):
    r = get(env, "export.csv", table="housing_complexes", fields="id,name", limit=10)
    assert r.status == 200 and r.content_type == "text/csv; charset=utf-8"
    assert isinstance(r.payload, bytes), "CSV уходит байтами"
    assert "Полный".encode() in r.payload
    disposition = " ".join(f"{k}: {v}" for k, v in (r.headers or {}).items())
    assert "attachment" in disposition


def test_health_and_rules_are_readable(env):
    assert get(env, "health").payload["ok"] is True
    assert get(env, "rules").payload["max_batch"] == stand_overlay.MAX_BATCH


# ──────────────────────────────────────────────────────────────
#  ВЫГРУЗКА ПО ВЫБРАННЫМ ФИЛЬТРАМ
# ──────────────────────────────────────────────────────────────
# Тестовая база: 1 и 2 в Москве - МО, 3 в регионе «нет в справочнике»; без цены
# 2 и 3, без описания 2. Поэтому «Москва + нет цен» — ровно один комплекс, «Дыра».
EXPORT = {"db": "redcat", "table": "housing_complexes", "limit": 20000}


@pytest.mark.parametrize("params,n", [
    ({}, 3),
    ({"region": "20003956"}, 2),
    ({"region": "Крым"}, 0),                    # субъект есть в справочнике, ЖК — нет
    ({"lack": "price"}, 2),
    ({"region": "20003956", "lack": "price"}, 1),
    ({"scope": "catalog", "sort": "min_price_apartments"}, 1),
    ({"ids": '["1","3"]', "lack": "price"}, 1),
])
def test_export_takes_exactly_what_the_showcase_shows(env, params, n):
    """Сколько карточек под фильтрами — столько строк и в файле.

    Сравниваем с `/api/catalog` тем же набором параметров, а не с числом «на
    глаз»: витрина и выгрузка обязаны считать состав одним кодом, иначе
    «выбрал Крым без цен, скачал всю базу» всплывёт уже в Excel.
    """
    r = get(env, "export.csv", **EXPORT, **params)
    _name, head, rows = csv_of(r)
    shown = get(env, "catalog", db="redcat", limit=1,
                **{k: v for k, v in params.items() if k != "scope"})
    assert len(rows) == n == shown.payload["total"], (params, len(rows), shown.payload)
    assert head[0] == "id" and "_изменено" in head, "правка видна и в выгрузке"


def test_the_exported_rows_are_the_ones_chosen(env):
    _name, head, rows = csv_of(get(env, "export.csv", **EXPORT,
                                   region="20003956", lack="price"))
    assert [r[head.index("name")] for r in rows] == ["Дыра"]


def test_showcase_filters_refuse_another_table(env):
    """Фильтры витрины описывают ЖК; на `apartments` их навесить нечем."""
    r = get(env, "export.csv", db="redcat", table="apartments", region="Крым")
    assert r.status == 400 and "housing_complexes" in r.error, r.error


def test_the_export_filename_names_the_filters(env):
    name = csv_of(get(env, "export.csv", **EXPORT, region="20003956",
                      lack="price"))[0]
    assert name.startswith("housing_complexes_r20003956_price_"), name
    name.encode("latin-1")            # кириллица в имени уронила бы заголовок на 500
    plain = csv_of(get(env, "export.csv", **EXPORT))[0]
    assert plain.startswith("housing_complexes_2"), f"без фильтров имя как было: {plain}"


def test_a_fill_in_leaves_the_export_too(env):
    """Заполнили описание — комплекс уходит из «нет описания» и из такой выгрузки."""
    _n, head, before = csv_of(get(env, "export.csv", **EXPORT, lack="description"))
    assert [r[head.index("name")] for r in before] == ["Дыра"]
    post(env, "edit_cell", {"db": "redcat", "table": "housing_complexes",
                            "record_id": 2, "field": "description",
                            "value": "текст от менеджера"})
    _n, _h, after = csv_of(get(env, "export.csv", **EXPORT, lack="description"))
    assert after == [], "флаг считается поверх слоёв правок — и выгрузка тоже"


def test_the_page_exports_the_active_filters(env):
    text = PAGE.read_text(encoding="utf-8")
    assert "p.set('scope', 'catalog')" in text
    assert "p.set('lack', C.lack.join(','))" in text
    assert "if (C.region) p.set('region', C.region);" in text
    assert "p.set('ids', JSON.stringify([...S.ids]))" in text
    assert "updateExportHint();" in text, "кнопка обязана показывать объём выгрузки"


# ──────────────────────────────────────────────────────────────
#  ВЫГРУЗКА: КОЛОНКИ ЧЕЛОВЕК ВЫБИРАЕТ САМ
# ──────────────────────────────────────────────────────────────
# В тестовой сборке у ЖК 9 колонок. «Все поля» = 9 + два служебных столбца.
FULL_HEAD = 11


def test_export_writes_only_the_fields_you_chose(env):
    """Отметили `id` и `name` — в файле ровно они, остальное не уехало."""
    _name, head, rows = csv_of(get(env, "export.csv", **EXPORT, fields="id,name"))
    assert head == ["id", "name", "_изменено", "_было"], head
    assert len(rows) == 3
    assert {r[0] for r in rows} == {"1", "2", "3"}
    assert not any("developer" in h for h in head)


def test_chosen_fields_keep_the_order_of_the_choice(env):
    _n, head, _rows = csv_of(get(env, "export.csv", **EXPORT, fields="name,id"))
    assert head[:2] == ["name", "id"], "порядок галок = порядок колонок в Excel"


def test_a_field_ticked_twice_is_written_once(env):
    _n, head, _rows = csv_of(get(env, "export.csv", **EXPORT,
                                 fields="name,name,id"))
    assert head == ["name", "id", "_изменено", "_было"], head


def test_no_field_choice_means_the_whole_table(env):
    """Пустой `fields` — не «пустой файл», а прежнее поведение: все колонки."""
    _n, head, _rows = csv_of(get(env, "export.csv", **EXPORT, fields=""))
    assert len(head) == FULL_HEAD, head


def test_an_unknown_field_is_refused_not_ignored(env):
    """Тише воды, ниже травы — худший вариант: просишь 2 поля, получаешь 9.

    Сервер обязан сказать, какого именно имени нет в таблице.
    """
    r = get(env, "export.csv", **EXPORT, fields="id,no_such_col")
    assert r.status == 400 and "no_such_col" in r.error, r.error
    assert "нет таких полей" in r.error, r.error


def test_only_unknown_fields_are_refused_too(env):
    r = get(env, "export.csv", **EXPORT, fields="bogus")
    assert r.status == 400, r.payload
    assert r.content_type != "text/csv; charset=utf-8", "не должно «выгрузить всё»"


def test_fields_narrow_the_filtered_export(env):
    """Фильтры и колонки — два независимых выбора, работают вместе."""
    _n, head, rows = csv_of(get(env, "export.csv", **EXPORT, region="20003956",
                                lack="price", fields="name,description"))
    assert head == ["name", "description", "_изменено", "_было"], head
    assert rows == [["Дыра", "", "", ""]], rows


def test_the_export_filename_names_the_fields(env):
    name = csv_of(get(env, "export.csv", **EXPORT, fields="id,name"))[0]
    assert "_f-id+name_" in name, name
    name.encode("latin-1")
    wide = csv_of(get(env, "export.csv", **EXPORT,
                      fields="id,name,price,developer,description"))[0]
    assert "_f-id+name+price+2more_" in wide, wide
    plain = csv_of(get(env, "export.csv", **EXPORT))[0]
    assert "_f-" not in plain, f"без выбора полей имя как раньше: {plain}"


def test_the_page_offers_the_field_picker(env):
    text = PAGE.read_text(encoding="utf-8")
    assert '<button id="btnFields">' in text
    assert "p.set('fields', fl.join(','))" in text, "выбор полей обязан доезжать до сервера"
    assert "S.exportColsFor !== S.table" in text, "выбор привязан к таблице"
    assert "data-cf" in text
    assert "$('#btnExport').onclick = doExport;" in text, "из модалки — та же выгрузка"


# ──────────────────────────────────────────────────────────────
#  ПРАВКА ЧЕРЕЗ ПРОДУКТ: ТО ЖЕ ОБЕЩАНИЕ, ЧТО НА СТЕНДЕ
# ──────────────────────────────────────────────────────────────
def test_edit_through_the_product_writes_only_stand_db(env):
    before = env.data_db.read_bytes()
    r = post(env, "apply", {"db": "redcat", "table": "housing_complexes",
                            "field": "name", "rule": "trim"})
    assert r.status == 200 and r.payload["n"] == 2, r.payload
    assert env.data_db.read_bytes() == before, "сборка не должна измениться"
    assert env.stand_db.exists(), "правка живёт в stand.db"
    assert get(env, "overview").payload["stand"]["edits"] == 2


def test_push_still_demands_confirm_through_the_product(env):
    post(env, "apply", {"db": "redcat", "table": "housing_complexes",
                        "field": "name", "rule": "trim"})
    r = post(env, "push", {"batch": 1})
    assert r.status == 400 and "подтверждение" in r.error
    with stand_overlay.connect() as c:
        assert stand_overlay.stats(c)["pushed"] == 0


def test_unknown_subroute_is_an_honest_404(env):
    r = _Route()
    r._api_get("stand/несуществующий", {})
    assert r.status == 404 and "нет такого адреса" in r.error


def test_broken_ids_still_answer_400(env):
    r = get(env, "catalog", ids='{"не": "список"}')
    assert r.status == 400, r.payload


# ──────────────────────────────────────────────────────────────
#  ОТДЕЛЬНЫЙ СЕРВЕР НЕ СЛОМАН: ТОТ ЖЕ ОТВЕТ ЧЕРЕЗ stand_api
# ──────────────────────────────────────────────────────────────
def test_the_standalone_layer_answers_the_same(env):
    from redcat.stand import stand_api
    a = stand_api.get("/api/catalog", {"db": "redcat", "lack": "description"})
    b = get(env, "catalog", lack="description")
    assert a.kind == "json" and a.payload == b.payload


@contextlib.contextmanager
def live_server(monkeypatch, tmp_path):
    """Живой отдельный сервер на эфемерном порту — тот транспорт, что видит браузер."""
    monkeypatch.setattr(stand_server, "STATIC_DIR", tmp_path / "пусто")
    srv = stand_server.make_server(0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def json_at(base: str, path: str):
    with urllib.request.urlopen(base + path, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_the_standalone_server_still_serves_the_page(env, tmp_path, monkeypatch):
    """Отдельный сервер догружает страницу из статики студии — копия не нужна."""
    with live_server(monkeypatch, tmp_path) as base:
        text = urllib.request.urlopen(base + "/", timeout=30).read().decode("utf-8")
    assert "чего нет" in text, "страница должна отдаваться и без своей папки"
    assert "IN_STUDIO" in text


def test_the_standalone_server_answers_both_prefixes(env, tmp_path, monkeypatch):
    """/stand.html на 8899 считает себя экраном продукта и зовёт `/api/stand/…`.

    Без алиаса такая сохранённая ссылка получала бы 404 на каждом запросе:
    страница отдаётся из статики студии, а API у отдельного сервера лежит без
    префикса. Оба адреса обязаны значить одно и то же.
    """
    with live_server(monkeypatch, tmp_path) as base:
        assert json_at(base, "/api/health") == json_at(base, "/api/stand/health")
        a = json_at(base, "/api/catalog?region=20003956&limit=1")
        b = json_at(base, "/api/stand/catalog?region=20003956&limit=1")
        assert a == b
        assert a["total"] == 2 and a["region_name"] == "Москва - МО"


def test_the_filtered_export_survives_both_transports(env, tmp_path, monkeypatch):
    """Файл по фильтрам одинаков на 8899 и в продукте — вплоть до заголовка.

    Кириллица в query и имя файла без кириллицы — два места, где транспорт
    студии и транспорт стенда могли разойтись молча: браузер просто показал бы
    «неизвестная ошибка скачивания».
    """
    query = urllib.parse.urlencode({"db": "redcat", "table": "housing_complexes",
                                    "region": "Москва - МО", "lack": "price",
                                    "limit": 20000})
    with live_server(monkeypatch, tmp_path) as base:
        got = {}
        for prefix in ("/api", "/api/stand"):
            with urllib.request.urlopen(base + prefix + "/export.csv?" + query,
                                        timeout=30) as resp:
                got[prefix] = (resp.read(), resp.headers.get("Content-Disposition"),
                               resp.headers.get("Content-Type"))
        assert got["/api"] == got["/api/stand"], "два транспорта — один ответ"
        body, disp, ctype = got["/api"]
        assert ctype == "text/csv; charset=utf-8" and "attachment" in disp
        assert re.search(r'filename="housing_complexes_r20003956_price_[^"]+\.csv"', disp)
        names = [r[1] for r in list(csv.reader(
            io.StringIO(body.decode("utf-8-sig"))))[1:]]
        assert names == ["Дыра"], names
        assert body == get(env, "export.csv", **EXPORT,
                           region="Москва - МО", lack="price").payload


def test_the_chosen_fields_survive_both_transports(env, tmp_path, monkeypatch):
    """Выбор колонок одинаков на 8899 и в продукте: имена в query — латиница,
    поэтому здесь риск не в кодировке, а в том, что один транспорт начнёт
    молча отдавать все колонки (так и проверяем — по шапке файла)."""
    query = urllib.parse.urlencode({"db": "redcat", "table": "housing_complexes",
                                    "fields": "name,price", "limit": 20000})
    with live_server(monkeypatch, tmp_path) as base:
        got = {}
        for prefix in ("/api", "/api/stand"):
            with urllib.request.urlopen(base + prefix + "/export.csv?" + query,
                                        timeout=30) as resp:
                got[prefix] = (resp.read(), resp.headers.get("Content-Disposition"))
        assert got["/api"] == got["/api/stand"], "два транспорта — один ответ"
        body, disp = got["/api"]
        assert re.search(r'filename="housing_complexes_f-name\+price_[^"]+\.csv"', disp), disp
        rows = list(csv.reader(io.StringIO(body.decode("utf-8-sig"))))
        assert rows[0] == ["name", "price", "_изменено", "_было"], rows[0]
    studio_body = get(env, "export.csv", **EXPORT, fields="name,price").payload
    assert body == studio_body, "файл продукта побайтово равен файлу стенда"


def test_nav_links_to_the_stand_from_the_product():
    index = (WEB_STATIC / "index.html").read_text(encoding="utf-8")
    assert 'href="/stand.html"' in index, "в меню продукта должна быть ссылка"
    nav = (WEB_STATIC / "_nav.js").read_text(encoding="utf-8")
    assert '"stand":' in nav and 'link("/stand.html"' in nav
