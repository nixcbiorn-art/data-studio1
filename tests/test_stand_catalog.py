"""Витрина «как в каталоге»: цены по типам лотов, подъезды и квартиры в них.

Что здесь под защитой
---------------------
Карточка каталога — это не украшение: по ней контент-менеджер решает, где
править цены. Значит важны четыре вещи, и все они проверяются механически.

  1. **Минимальная цена — настоящая.** Нулевая цена в сборке означает «по
     запросу», поэтому в «от N ₽» она не входит; но в «сколько шт» лот
     считается.
  2. **Правка лота меняет карточку.** Агрегат считается поверх слоя правок
     (студия и стенд), иначе человек поправил бы цену, а витрина показала бы
     старое.
  3. **Подъезды не путаются.** «секция 2» идёт раньше «секции 10», лоты без
     подъезда не теряются, обрезанный список помечен.
  4. **Собранные базы не меняются** — и при витрине, и при подъездах.

Тесты sort_note'а отдельно: сортировка «Дешевле» обязана честно говорить, что
комплексы без цены в ней не показываются, а не молча их прятать.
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
    percent_min REAL, percent_max REAL, deadline TEXT, "class.name" TEXT,
    total_apartments INTEGER, min_price_apartments REAL, site_state TEXT,
    "image.links.large" TEXT, description TEXT
);
INSERT INTO housing_complexes VALUES
  (1, 'Квартал Издание', 'Брусника', 'ул. Печерская', 3.3, 5, '2026-12-31',
     'Бизнес', 5, 14990000, 'online', 'https://cdn.test/1.jpg', ''),
  (2, 'Без лотов', 'ЛСР', '', NULL, NULL, '', 'Комфорт', 0, NULL, 'online',
     NULL, ''),
  (3, 'Только по запросу', 'Гранель', 'ул. Мира', NULL, NULL, '2027-01-01',
     'Бизнес', 2, NULL, 'offline', NULL, '');
CREATE TABLE apartments (
    id INTEGER PRIMARY KEY, housing_complex_id INTEGER, type TEXT,
    object_type TEXT, price TEXT, entrance_id INTEGER, entrance_number TEXT,
    number TEXT, floor REAL, total_area TEXT, delivery_date TEXT
);
INSERT INTO apartments VALUES
  (101, 1, '1к. квартира', 'Квартира', '14990000.00', 11, 'секция 10', '104', 17, '49.00', '2026-12-31'),
  (102, 1, 'Студия-квартира', 'Квартира', '0.00', 11, 'секция 10', '105', 17, '30.00', '2026-12-31'),
  (103, 1, '2к. квартира', 'Квартира', '18840000.00', 10, 'секция 2', '106', 18, '91.80', '2026-12-31'),
  (104, 1, 'Подземное машино-место', 'Машино-место', '900000.00', 10, 'секция 2', '7', 1, '12.00', '2026-12-31'),
  (105, 1, '1к. апартаменты', 'Апартамент', '20000000.00', NULL, NULL, '8', 2, '40.00', '2026-12-31'),
  (106, 3, '1к. квартира', 'Квартира', '0', NULL, 'без подъезда', '1', 1, '38.00', NULL),
  (107, 3, 'Кладовая в паркинге', 'Кладовка', '500000.00', NULL, 'без подъезда', '2', 1, '6.00', NULL);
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
    return SimpleNamespace(root=tmp_path, data_db=data_db,
                           stand_db=stand_db, studio_db=studio_db)


def blob(path) -> bytes:
    return path.read_bytes() if path.exists() else b""


def card_of(result, cid):
    return next(c for c in result["cards"] if str(c["id"]) == str(cid))


def row_of(card, label):
    return next((r for r in card["rows"] if r["label"] == label), None)


# ──────────────────────────────────────────────────────────────
#  МЕТКИ ТИПОВ И ДЕНЬГИ
# ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("raw,object_type,label", [
    ("1к. квартира", "Квартира", "1к"),
    ("2е квартира", "Квартира", "2е"),            # «е» ≠ «к»: подбор другой
    ("Студия-квартира", "Квартира", "ст"),
    ("1к. апартаменты", "Апартамент", "1к ап"),
    ("Студия-апартаменты", "Апартамент", "ст ап"),
    ("Подземное машино-место", "Машино-место", "м/м"),
    ("Кладовая в паркинге", "Кладовка", "кладовка"),
    ("Помещение свободного назначения", "Коммерческая недвижимость", "помещение"),
    ("", None, "без типа"),
    ("Лофт", None, "Лофт"),                        # неизвестное не выдумываем
])
def test_labels_match_the_catalog(raw, object_type, label):
    assert stand_catalog.short_type(raw, object_type)[0] == label


def test_residential_rows_come_first():
    lots = [{"type": "Подземное машино-место", "price": "900000"},
            {"type": "2к. квартира", "price": "18840000"},
            {"type": "1к. квартира", "price": "14990000"},
            {"type": "Студия-квартира", "price": "0"}]
    rows = stand_catalog.type_rows(lots)
    assert [r["label"] for r in rows] == ["ст", "1к", "2к", "м/м"]


@pytest.mark.parametrize("value,expected", [
    (None, None), ("", None), ("0", None), ("0.00", None), ("-5", None),
    ("5468241.00", "5 468 241"), ("5\u00a0468 241,50", "5 468 242"),
    ("не цена", None),
])
def test_money_hides_zero_and_junk(value, expected):
    assert stand_catalog.money(value) == expected


# ──────────────────────────────────────────────────────────────
#  ВИТРИНА
# ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("lo,hi,text", [
    (3.3, 5.0, "3.3–5"), (1.7, 1.7, "1.7"), (None, None, ""), (2.0, None, "2"),
])
def test_percent_badge_reads_like_a_person(lo, hi, text):
    assert stand_catalog.percent_text({"percent_min": lo, "percent_max": hi}) == text


def test_card_counts_every_lot_but_prices_only_real_ones(env):
    res = stand_catalog.catalog()
    card = card_of(res, 1)
    assert card["name"] == "Квартал Издание"
    assert card["developer"] == "Брусника"
    assert card["percent"] == "3.3–5"
    assert card["image"] == "https://cdn.test/1.jpg"
    assert card["lots_total"] == 5
    studio = row_of(card, "ст")
    assert studio["count"] == 1 and studio["min_price"] is None
    assert studio["min_price_formatted"] is None
    assert row_of(card, "1к")["min_price_formatted"] == "14 990 000"
    assert row_of(card, "м/м")["count"] == 1


def test_complex_without_lots_is_still_a_card(env):
    card = card_of(stand_catalog.catalog(), 2)
    assert card["rows"] == [] and card["lots_total"] == 0


def test_stand_edit_of_a_lot_price_moves_the_card(env):
    """Поправил цену лота — витрина показывает новую, а не сырьё сборки."""
    before = row_of(card_of(stand_catalog.catalog(), 1), "2к")
    assert before["min_price_formatted"] == "18 840 000"
    stand_overlay.apply("redcat", "apartments", "price", "set",
                        params={"value": "10000000.00"}, ids=["103"])
    after = row_of(card_of(stand_catalog.catalog(), 1), "2к")
    assert after["min_price_formatted"] == "10 000 000"
    assert after["count"] == before["count"]


def test_studio_edit_is_visible_in_the_card_too(env):
    studio_store.set_edits_bulk(env.studio_db, "apartments", "price",
                                [("101", "14990000.00", "9990000.00")],
                                author="studio")
    card = card_of(stand_catalog.catalog(), 1)
    assert row_of(card, "1к")["min_price_formatted"] == "9 990 000"


def test_ids_mode_returns_exactly_the_selection(env):
    res = stand_catalog.catalog(ids=["3"])
    assert [c["id"] for c in res["cards"]] == [3]
    assert res["cards"][0]["rows"][0]["label"] == "1к"


def test_price_sort_says_what_it_hid(env):
    res = stand_catalog.catalog(sort="min_price_apartments")
    assert [c["id"] for c in res["cards"]] == [1]          # у 2 и 3 цены нет
    assert "скрыты" in res["sort_note"]
    assert stand_catalog.catalog()["sort_note"] == ""


def test_search_and_paging(env):
    assert card_of(stand_catalog.catalog(q="Издание"), 1)
    assert stand_catalog.catalog(q="нет такого")["cards"] == []
    page1 = stand_catalog.catalog(limit=1)
    page2 = stand_catalog.catalog(limit=1, offset=1)
    assert page1["total"] == page2["total"] == 3
    assert page1["cards"][0]["id"] != page2["cards"][0]["id"]


def test_collapsed_tail_is_counted_not_lost(env):
    lots = [{"type": "1к. квартира", "price": "100"}] + \
           [{"type": f"{n}к. квартира", "price": "200"} for n in range(2, 9)]
    rows = stand_catalog.type_rows(lots, limit=3)
    assert [r["label"] for r in rows[:3]] == ["1к", "2к", "3к"]
    tail = rows[-1]
    assert tail["label"] == "ещё" and tail.get("collapsed")
    assert tail["count"] == 5                       # 4к…8к никуда не делись
    assert sum(r["count"] for r in rows) == len(lots)
    assert tail["min_price"] == 200                 # минимум и по скрытым
    assert tail["min_price_formatted"] == "200"


# ──────────────────────────────────────────────────────────────
#  ПОДЪЕЗДЫ И КВАРТИРЫ ВНУТРИ
# ──────────────────────────────────────────────────────────────
def test_entrances_group_lots_and_sort_naturally(env):
    d = stand_catalog.entrances(record_id=1)
    assert [e["name"] for e in d["entrances"]] == ["секция 2", "секция 10",
                                                   "без подъезда"]
    first = d["entrances"][0]
    assert first["total"] == 2 and first["min_price_formatted"] == "900 000"
    assert [a["number"] for a in first["apartments"]] == ["7", "106"]
    assert d["lots_total"] == 5


def test_lots_without_entrance_are_not_dropped(env):
    d = stand_catalog.entrances(record_id=1)
    loose = d["entrances"][-1]
    assert loose["name"] == "без подъезда" and loose["total"] == 1
    assert loose["apartments"][0]["id"] == 105


def test_truncated_entrance_says_so(env):
    d = stand_catalog.entrances(record_id=1, per_entrance=1)
    big = next(e for e in d["entrances"] if e["name"] == "секция 10")
    assert big["total"] == 2 and big["truncated"] and len(big["apartments"]) == 1


def test_entrance_sees_the_stand_edit(env):
    stand_overlay.apply("redcat", "apartments", "price", "set",
                        params={"value": "777000.00"}, ids=["104"])
    d = stand_catalog.entrances(record_id=1)
    apt = next(a for a in d["entrances"][0]["apartments"] if a["id"] == 104)
    assert apt["price_formatted"] == "777 000"
    assert "stand" in (apt["_edit_source"] or {}).values()


def test_unknown_complex_is_an_error(env):
    with pytest.raises(ValueError):
        stand_catalog.entrances(record_id=999)


# ──────────────────────────────────────────────────────────────
#  ИНВАРИАНТ «ТОЛЬКО ЧТЕНИЕ»
# ──────────────────────────────────────────────────────────────
def test_catalog_never_touches_the_collected_db(env):
    before = blob(env.data_db)
    stand_catalog.catalog()
    stand_catalog.catalog(sort="min_price_apartments")
    stand_catalog.entrances(record_id=1)
    assert blob(env.data_db) == before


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


def test_catalog_endpoint(client):
    d = call(client.base, "/api/catalog?limit=2")
    assert d["total"] == 3 and len(d["cards"]) == 2
    one = call(client.base, "/api/catalog?ids=" + urllib.parse.quote("[1]"))
    assert one["cards"][0]["rows"], "у ЖК с лотами должны быть строки по типам"
    assert one["cards"][0]["percent"] == "3.3–5"


def test_entrances_endpoint(client):
    d = call(client.base, "/api/entrances?id=1")
    assert d["entrances_total"] == 3 and d["lots_total"] == 5


def test_catalog_rejects_broken_ids(client):
    with pytest.raises(HttpFail) as e:
        call(client.base, "/api/catalog?ids=" + urllib.parse.quote('{"не": "список"}'))
    assert e.value.code == 400


def test_catalog_limit_is_clamped(client):
    d = call(client.base, "/api/catalog?limit=99999")
    assert d["limit"] == stand_catalog.MAX_CARDS
