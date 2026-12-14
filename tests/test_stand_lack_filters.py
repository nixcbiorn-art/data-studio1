"""Фильтры «чего нет»: комплексы, у которых пустует характеристика.

Зачем это отдельный файл
------------------------
Пастырь такой работы — не «найти ЖК», а «найти дырку»: нет описания, не
загружены рендеры, цена до сих пор «по запросу». Проверять тут нужно три
обещания, а не красивую сетку:

  1. **Счётчик считает по всей базе, а не по странице.** «нет описания 3» —
     это три комплекса на правку, иначе человек отфильтрует половину работы.
  2. **Сделанная правка выводит комплекс из фильтра.** Заполнили описание в
     стенде или в студии — ЖК уходит из «нет описания». Иначе фильтр показывает
     уже переделанное, и одно и то же правят дважды.
  3. **«Нет цен» и «нет лотов» смотрят в квартиры, а не только в поля ЖК.**
     Нулевая цена — «по запросу»: комплекс с одними нулевыми лотами действительно
     без цен, а комплекс, где цена есть хотя бы у одной квартиры, — нет.

Комбинация флагов складывается через «и», неизвестный флаг — ошибка, а не
молчаливый пустой экран. Собранные базы скан не меняет: читает `mode=ro`.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest

from redcat.core import paths
from redcat.data import studio_store
from redcat.stand import stand_catalog, stand_data, stand_overlay, stand_server

DATA_SCRIPT = """
CREATE TABLE housing_complexes (
    id INTEGER PRIMARY KEY, name TEXT, developer TEXT, address TEXT,
    percent_min REAL, percent_max REAL, deadline TEXT, deadline_min TEXT,
    "class.name" TEXT, total_apartments INTEGER, min_price_apartments REAL,
    min_price_apartments_formatted TEXT, site_state TEXT, parsing_status INTEGER,
    railways TEXT, "curator.fio" TEXT, latitude REAL, longitude REAL,
    "image.links.large" TEXT, "image.links.original" TEXT,
    "image.generated_conversions.large" TEXT, "image.collection_name" TEXT,
    description TEXT
);
INSERT INTO housing_complexes VALUES
  -- 1: всё собрано, кроме описания
  (1, 'Полный', 'Брусника', 'ул. Печерская', 3.3, 5, '2026-12-31', NULL,
   'Бизнес', 3, 14990000, '14 990 000', 'online', 1, 'метро 5 мин', 'Иванов',
   55.7, 37.6, 'https://cdn.test/1.jpg', 'https://cdn.test/1o.jpg',
   'https://cdn.test/1g.jpg', 'gal-1', ''),
  -- 2: пустое вообще всё, лотов нет
  (2, 'Дыра во всём', 'ЛСР', '', NULL, NULL, '', NULL, '', 0, NULL, NULL,
   'online', 1, '', NULL, NULL, NULL, NULL, NULL, NULL, NULL, ''),
  -- 3: лоты есть, но цены у всех «по запросу» (0), сайт ещё анонс
  (3, 'Цен нет, лоты есть', 'Гранель', 'ул. Мира', NULL, NULL, '2027-01-01',
   NULL, NULL, 2, 0, '0', 'announce', 1, NULL, NULL, NULL, NULL, NULL, NULL,
   NULL, NULL, ''),
  -- 4: картинок нет, остальное собрано
  (4, 'Картинки нет', 'Эталон', 'просп. Мира', 2, 3, '2028-01-01', NULL,
   'Комфорт', 1, 5000000, '5 000 000', 'online', 1, 'такси 10 мин', 'Петрова',
   55.9, 37.7, NULL, NULL, NULL, NULL, '');
CREATE TABLE apartments (
    id INTEGER PRIMARY KEY, housing_complex_id INTEGER, type TEXT,
    object_type TEXT, price TEXT, entrance_id INTEGER, entrance_number TEXT,
    number TEXT, floor REAL, total_area TEXT, delivery_date TEXT
);
INSERT INTO apartments VALUES
  (201, 3, '1к. квартира', 'Квартира', '0', NULL, 'корпус 1', '1', 1, '38.00', NULL),
  (202, 3, 'Кладовая в паркинге', 'Кладовка', '0.00', NULL, 'корпус 1', '2', 1, '6.00', NULL),
  (203, 4, '1к. квартира', 'Квартира', '5 000 000', NULL, 'корпус 2', '3', 2, '40.00', NULL);
"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    data_db = tmp_path / "redcat_data.db"
    con = sqlite3.connect(data_db)
    con.executescript(DATA_SCRIPT)
    con.commit()
    con.close()
    monkeypatch.setitem(stand_data.DATABASES, "redcat", (data_db, "Собранные данные"))
    thin_db = tmp_path / "thin_data.db"        # база без половины колонок
    con = sqlite3.connect(thin_db)
    con.executescript("""
      CREATE TABLE housing_complexes (id INTEGER PRIMARY KEY, name TEXT, description TEXT);
      INSERT INTO housing_complexes VALUES (1, 'Тонкая база', '');
      CREATE TABLE apartments (id INTEGER PRIMARY KEY, housing_complex_id INTEGER);
    """)
    con.commit()
    con.close()
    monkeypatch.setitem(stand_data.DATABASES, "thin", (thin_db, "База без колонок"))
    stand_db = tmp_path / "stand.db"
    monkeypatch.setattr(stand_overlay, "STAND_DB", stand_db)
    studio_db = tmp_path / "studio.db"
    studio_store.init(studio_db)
    monkeypatch.setattr(paths, "STUDIO_DB", studio_db)
    stand_catalog._lack_cache.clear()        # сканы разных тестов не должны
    return SimpleNamespace(root=tmp_path, data_db=data_db, thin_db=thin_db,
                           stand_db=stand_db, studio_db=studio_db)


def blob(path) -> bytes:
    return path.read_bytes() if path.exists() else b""


def counts(scan) -> dict:
    return {f["key"]: f["count"] for f in stand_catalog.lack_flags_public(scan)}


def ids_of(result) -> list:
    return sorted(str(c["id"]) for c in result["cards"])


# ──────────────────────────────────────────────────────────────
#  СЧЁТЧИКИ
# ──────────────────────────────────────────────────────────────
def test_counts_match_the_gaps(env):
    assert counts(stand_catalog.lack_scan("redcat")) == {
        "renders": 3,          # 2, 3, 4 — ни одной ссылки на картинку
        "description": 4,      # у всех четырёх описание пустое
        "price": 2,            # 2 (ни поля, ни лотов) и 3 (лоты сплошь «по запросу»)
        "lots": 1,             # только 2
        "deadline": 1,
        "address": 1,
        "class": 2,            # 2 ('') и 3 (NULL)
        "transport": 2,
        "percent": 2,
        "curator": 2,
        "geo": 2,
        "announce": 1,         # 3 — site_state = announce
        "parsing": 0,
    }


def test_total_is_the_whole_base_not_the_page(env):
    scan = stand_catalog.lack_scan("redcat")
    assert scan["total"] == 4
    assert len(scan["flags"]) == 4


def test_labels_are_readily_readable(env):
    flags = {f["key"]: f for f in stand_catalog.lack_flags_public(
        stand_catalog.lack_scan("redcat"))}
    assert flags["renders"]["label"] == "нет рендеров"
    assert flags["description"]["label"] == "нет описания"
    assert flags["price"]["label"] == "нет цен"
    assert all(f["hint"] is not None for f in flags.values())


# ──────────────────────────────────────────────────────────────
#  ФИЛЬТР
# ──────────────────────────────────────────────────────────────
def test_lack_filter_returns_exactly_the_holes(env):
    assert ids_of(stand_catalog.catalog(lack=["renders"])) == ["2", "3", "4"]
    assert ids_of(stand_catalog.catalog(lack=["lots"])) == ["2"]
    assert ids_of(stand_catalog.catalog(lack=["announce"])) == ["3"]


def test_price_flag_looks_at_lots_not_only_at_the_field(env):
    # ЖК 4: поле цены есть и лот с ценой есть — в фильтре его быть не должно.
    # ЖК 3: лоты есть, но цены нулевые = «по запросу» — должен.
    assert ids_of(stand_catalog.catalog(lack=["price"])) == ["2", "3"]


def test_flags_combine_with_and(env):
    both = stand_catalog.catalog(lack=["renders", "price"])
    assert ids_of(both) == ["2", "3"]
    assert both["lack"] == ["renders", "price"]


def test_filter_and_selection_intersect(env):
    d = stand_catalog.catalog(ids=["1", "2"], lack=["price"])
    assert ids_of(d) == ["2"]
    assert stand_catalog.catalog(ids=["1"], lack=["price"])["cards"] == []


def test_filter_keeps_working_with_search(env):
    d = stand_catalog.catalog(q="Картинки", lack=["renders"])
    assert ids_of(d) == ["4"]


def test_response_carries_chips_for_the_front(env):
    d = stand_catalog.catalog(lack=["description"])
    assert {f["key"] for f in d["lack_flags"]} == set(stand_catalog.LACK_BY_KEY)
    assert d["lack"] == ["description"]
    assert all(isinstance(f["count"], int) and f["label"] for f in d["lack_flags"])
    assert "apartments" in d["lack_scan_note"]      # честно, откуда берутся лоты


def test_unknown_flag_is_an_error_not_an_empty_screen(env):
    with pytest.raises(ValueError) as e:
        stand_catalog.catalog(lack=["нет_такого"])
    assert "нет_такого" in str(e.value)
    assert "renders" in str(e.value)                # список доступных приложили


# ──────────────────────────────────────────────────────────────
#  ПРАВКИ ВЫВОДЯТ КОМПЛЕКС ИЗ ФИЛЬТРА
# ──────────────────────────────────────────────────────────────
def test_stand_edit_removes_the_complex_from_the_filter(env):
    before = stand_catalog.catalog(lack=["description"])
    assert ids_of(before) == ["1", "2", "3", "4"]
    stand_overlay.apply("redcat", "housing_complexes", "description", "set",
                        params={"value": "<p>Описание появилось</p>"}, ids=["2"])
    after = stand_catalog.catalog(lack=["description"])
    assert ids_of(after) == ["1", "3", "4"], "правка стенда должна виднеться в счёте"
    assert counts(stand_catalog.lack_scan("redcat"))["description"] == 3


def test_studio_edit_removes_the_complex_too(env):
    studio_store.set_edits_bulk(env.studio_db, "housing_complexes", "description",
                                [("3", "", "<p>Текст из студии</p>")], author="studio")
    assert ids_of(stand_catalog.catalog(lack=["description"])) == ["1", "2", "4"]


def test_lot_price_edit_lifts_the_complex_out_of_no_price(env):
    # ЖК 3: лоты есть, но цены у всех «по запросу». Правим цену одной квартиры —
    # комплекс обязан выйти из фильтра, иначе он показывает уже сделанное.
    assert "3" in ids_of(stand_catalog.catalog(lack=["price"]))
    stand_overlay.apply("redcat", "apartments", "price", "set",
                        params={"value": "4300000.00"}, ids=["201"])
    assert ids_of(stand_catalog.catalog(lack=["price"])) == ["2"]


def test_studio_lot_price_edit_counts_too(env):
    studio_store.set_edits_bulk(env.studio_db, "apartments", "price",
                                [("202", "0.00", "600000.00")], author="studio")
    assert ids_of(stand_catalog.catalog(lack=["price"])) == ["2"]


def test_price_edit_back_to_zero_returns_the_complex_to_the_filter(env):
    stand_overlay.apply("redcat", "apartments", "price", "set",
                        params={"value": "4300000.00"}, ids=["202"])
    assert ids_of(stand_catalog.catalog(lack=["price"])) == ["2"]
    stand_overlay.apply("redcat", "apartments", "price", "set",
                        params={"value": "0"}, ids=["202"])
    assert ids_of(stand_catalog.catalog(lack=["price"])) == ["2", "3"]


# ──────────────────────────────────────────────────────────────
#  НЕПОЛНАЯ СХЕМА И ИНВАРИАНТ ЧТЕНИЯ
# ──────────────────────────────────────────────────────────────
def test_missing_columns_do_not_crash_the_scan(env):
    scan = stand_catalog.lack_scan("thin")
    assert scan["total"] == 1
    assert counts(scan)["description"] == 1
    assert "renders" not in counts(scan), \
        "в базе нет колонок про картинки — чипа «нет рендеров» тоже нет"
    assert "geo" not in counts(scan)


def test_scan_never_touches_the_collected_db(env):
    before = blob(env.data_db)
    stand_catalog.lack_scan("redcat")
    stand_catalog.catalog(lack=["price", "renders"])
    assert blob(env.data_db) == before


def test_cache_key_follows_the_edit_count(env):
    first = stand_catalog.lack_scan("redcat")
    again = stand_catalog.lack_scan("redcat")
    assert again is first, "без правок пересчитывать незачем"
    stand_overlay.apply("redcat", "housing_complexes", "address", "set",
                        params={"value": "ул. Новая"}, ids=["2"])
    assert stand_catalog.lack_scan("redcat") is not first


# ──────────────────────────────────────────────────────────────
#  HTTP
# ──────────────────────────────────────────────────────────────
class HttpFail(Exception):
    def __init__(self, code, message):
        super().__init__(f"HTTP {code}: {message}")
        self.code, self.message = code, message


@pytest.fixture()
def client(env):
    srv = stand_server.make_server(stand_server.find_free_port(0))
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield SimpleNamespace(base=f"http://127.0.0.1:{srv.server_address[1]}", srv=srv)
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


def call(base, path, data=None):
    path = urllib.parse.quote(path, safe="/?&=%,:")
    body = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
    req = urllib.request.Request(base + path, data=body,
                                 headers={"Content-Type": "application/json"} if body else {})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        text = e.read().decode()
        try:
            text = json.loads(text)["error"]
        except (ValueError, KeyError):
            pass
        raise HttpFail(e.code, text) from None


def test_catalog_endpoint_accepts_lack(client):
    d = call(client.base, "/api/catalog?lack=" + urllib.parse.quote("renders,price"))
    assert sorted(str(c["id"]) for c in d["cards"]) == ["2", "3"]
    assert d["lack"] == ["renders", "price"]
    chip = next(f for f in d["lack_flags"] if f["key"] == "renders")
    assert chip["count"] == 3 and chip["label"]


def test_catalog_endpoint_rejects_unknown_lack(client):
    with pytest.raises(HttpFail) as e:
        call(client.base, "/api/catalog?lack=" + urllib.parse.quote("мусор"))
    assert e.value.code == 400
    assert "неизвестный фильтр" in e.value.message
