"""Профиль одного поля: перепись настоящих значений по всей таблице.

`📖 Словарь` показывает число разных значений и примеры, но считает их по
выборке в 600 строк (экономия оправдана для описания колонки). На живой таблице
из 71 806 квартир эта выборка врёт про редкие значения ровно так же, как врёт
процент заполнения, — а редкие значения и есть грязь: 240 написаний
`developer_name`, из которых 180 встречаются один раз.

Профиль поля отвечает на другой вопрос и считает всю таблицу целиком:

* сколько настоящих значений (не пустых и не заглушек) вообще есть;
* сколько из них разных и сколько встречаются ровно один раз — длинный хвост,
  по которому видно, что поле надо чистить;
* какие значения встречаются чаще всего и на какую долю строк;
* если поле числовое — разброс (минимум, медиана, максимум) из того же
  whole-table запроса, что и гистограмма аналитики.

Тесты проверяют именно это, а не способ: пустота и заглушки в перепись не
попадают, `0` остаётся значением, хвост из одиночек посчитан, ответ честен,
когда настоящих значений нет вовсе.
"""

from __future__ import annotations

import sqlite3

import pytest

from redcat.data import field_profile as fp


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "prof.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE offers "
                     "(title TEXT, price INTEGER, dev TEXT)")
        # 5 строк: три настоящих написания застройщика, одно из них дважды,
        # плюс пустота и заглушка, которые в перепись настоящих значений не идут
        conn.executemany(
            "INSERT INTO offers VALUES (?,?,?)",
            [("A", 100, "Самолёт"),
             ("B", 200, "Самолёт"),
             ("C", 300, "Гк Рублёв"),
             ("D", 0,   None),
             ("E", 400, "по запросу")])
    return str(path)


def _top(got):
    return {t["value"]: t for t in got["top"]}


def test_the_census_counts_the_whole_table_not_a_sample(db):
    got = fp.profile(db, "offers", "dev")
    assert got["ok"] is True
    assert got["rows"] == 5
    # настоящих значений: 4 строки (Самолёт×2, Рублёв, и одна NULL — нет)
    # NULL у «D» и заглушка «по запросу» у «E» вычитаются: real == 3
    assert got["fill"]["real"] == 3
    assert got["distinct"] == 2  # «Самолёт» и «Гк Рублёв»


def test_empty_and_stub_are_not_values(db):
    got = fp.profile(db, "offers", "dev")
    assert "по запросу" not in _top(got)
    assert got["fill"]["stub"] == 1
    assert got["fill"]["empty"] == 1


def test_zero_is_a_value_not_a_gap(db):
    got = fp.profile(db, "offers", "price")
    assert got["fill"]["real"] == 5
    top = _top(got)
    assert "0" in top and top["0"]["count"] == 1


def test_the_long_tail_is_counted(db):
    got = fp.profile(db, "offers", "dev")
    # «Самолёт» 2 раза, «Гк Рублёв» 1 раз — один одиночка
    assert got["singletons"] == 1
    assert _top(got)["Самолёт"]["count"] == 2


def test_top_is_sorted_by_share_and_sums_to_real(db):
    got = fp.profile(db, "offers", "dev")
    counts = [t["count"] for t in got["top"]]
    assert counts == sorted(counts, reverse=True)
    assert sum(t["count"] for t in got["top"]) == got["fill"]["real"]
    assert abs(sum(t["share"] for t in got["top"]) - 1.0) < 1e-6


def test_numeric_field_carries_a_spread(db):
    got = fp.profile(db, "offers", "price")
    assert got["numeric"] is True
    st = got["stats"]
    assert st["min"] == 0.0 and st["max"] == 400.0
    assert st["median"] == 200.0


def test_a_text_field_has_no_numeric_spread(db):
    got = fp.profile(db, "offers", "dev")
    assert got["numeric"] is False
    assert got["stats"] is None


def test_a_number_stored_as_text_is_still_numeric(tmp_path):
    """Числа, приехавшие строками, — тоже числа (выгрузки так делают).

    `price_m2` в живых данных объявлен TEXT, а хранит «109022.56». Проверка по
    объявленному типу тут врёт, поэтому числовость определяется по значениям.
    """
    path = tmp_path / "txt_num.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE offers (m2 TEXT)")
        for v in ("100", "200", "300", "0", "400"):
            conn.execute("INSERT INTO offers VALUES (?)", (v,))
    got = fp.profile(str(path), "offers", "m2")
    assert got["numeric"] is True
    assert got["stats"]["min"] == 0.0 and got["stats"]["max"] == 400.0


def test_a_mixed_text_column_is_not_claimed_numeric(tmp_path):
    """Поле «частично числа, частично слова» не выдаётся за числовое.

    Разброс по такому полю ввёл бы в заблуждение: медиана цены, где треть строк
    «договорная», — не медиана цены.
    """
    path = tmp_path / "mixed.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE offers (m2 TEXT)")
        for v in ("100", "200", "договорная", "По запросу", "300", "-"):
            conn.execute("INSERT INTO offers VALUES (?)", (v,))
    got = fp.profile(str(path), "offers", "m2")
    assert got["numeric"] is False
    assert got["stats"] is None


def test_a_field_with_no_real_values_says_so(db):
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO offers VALUES ('F', 500, '')")
        conn.execute("UPDATE offers SET dev = 'нет' WHERE dev IS NOT NULL"
                     " OR dev IS NULL")
    got = fp.profile(db, "offers", "dev")
    assert got["fill"]["real"] == 0
    assert got["distinct"] == 0
    assert got["top"] == []
    # при нуле настоящих значений хвост и доли не выдумываются
    assert got["singletons"] == 0
    assert any("нет настоящих" in n for n in got["notes"])


def test_missing_field_is_broken_with_the_engine_text(db):
    got = fp.profile(db, "offers", "nope")
    assert got["ok"] is False
    assert got["reason_kind"] == "broken"
    assert "nope" in (got["reason"] or "")


def test_empty_table_is_not_the_same_as_no_values(tmp_path):
    path = tmp_path / "none.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE offers (dev TEXT)")
    got = fp.profile(str(path), "offers", "dev")
    assert got["ok"] is False
    assert got["reason_kind"] == "empty"


def test_truncation_is_confessed(tmp_path):
    path = tmp_path / "many.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE offers (dev TEXT)")
        for i in range(25):
            conn.executemany("INSERT INTO offers VALUES (?)",
                             [(f"застройка {i}",)] * (i + 1))
    got = fp.profile(str(path), "offers", "dev", top=10)
    assert got["shown"] == 10
    assert got["distinct"] == 25
    assert got["others"] == 15
    assert any("обрезан" in n or "осталь" in n for n in got["notes"])


def test_the_sql_it_prints_ran_against_the_same_rows(db):
    from redcat.data.do_core import connect_ro
    got = fp.profile(db, "offers", "dev")
    with connect_ro(db) as conn:
        # перепись настоящих значений одним запросом = то же число разных
        n = conn.execute(got["sql"]).fetchone()[0]
    assert int(n) == got["distinct"]


# ── маршрут ────────────────────────────────────────────────────────────────

from redcat.web import web_handler, web_routes_lab  # noqa: E402


class _Route(web_handler.Handler):
    def __init__(self):
        self.payload = None
        self.error = None
        self.status = None

    def _send(self, obj, status=200, *a, **kw):
        self.payload = obj
        self.status = status

    def _error(self, message, status=400):
        self.error = message
        self.status = status


@pytest.fixture
def served(tmp_path, monkeypatch):
    from redcat.data import studio_store as store
    from redcat.web import web_data
    studio = tmp_path / "studio.db"
    store.init(studio)
    data = tmp_path / "redcat_data.db"
    with sqlite3.connect(data) as conn:
        conn.execute("CREATE TABLE offers (title TEXT, dev TEXT)")
        conn.executemany("INSERT INTO offers VALUES (?,?)",
                         [("A", "Самолёт"), ("B", "Самолёт"),
                          ("C", None), ("D", "по запросу")])
    for module in (web_data, web_routes_lab):
        for attr, value in (("DATA_DB", data), ("STUDIO_DB", studio),
                            ("EXTERNAL_DB", tmp_path / "external.db"),
                            ("STATS_DB", tmp_path / "run_stats.db")):
            if hasattr(module, attr):
                monkeypatch.setattr(module, attr, value)
    monkeypatch.setattr(web_routes_lab.LabRoutes, "_lab_table_db",
                        lambda self, table: data)
    return data


def _get(route, params):
    r = _Route()
    r._api_lab_get(route, lambda name, default="": params.get(name, default))
    return r


def test_the_route_answers_for_one_field(served):
    r = _get("field_profile", {"table": "offers", "field": "dev"})
    assert r.error is None, r.error
    assert r.payload["ok"] is True
    assert r.payload["distinct"] == 1  # один настоящий застройщик
    assert r.payload["fill"]["real"] == 2
    assert isinstance(r.payload["took_ms"], int)


def test_the_route_refuses_a_field_it_was_not_given(served):
    r = _get("field_profile", {"table": "offers"})
    assert r.error and "поле" in r.error.lower()


def test_the_route_names_a_broken_field_but_still_answers(served):
    """Нет такого поля — это не 400: экран обязан показать причину, а не пустоту."""
    r = _get("field_profile", {"table": "offers", "field": "nope"})
    assert r.payload is not None
    assert r.payload["ok"] is False
    assert r.payload["reason_kind"] == "broken"

