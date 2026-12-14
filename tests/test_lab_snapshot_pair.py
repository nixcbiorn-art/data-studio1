"""Движок «🔀 Два снимка»: что сдвинулось между двумя заморозками.

`⏳ Машина времени` сравнивает снимок с живой таблицей и отвечает на вопрос
«как данные уехали от того, что мы видели». Между двумя снимками живёт другой
вопрос: «что изменилось за неделю, если таблица уже пересобрана дважды и живой
срез не помнит ни понедельника, ни пятницы». Здесь сравниваются два заморозка, и
считается не по строкам, а по полям: сколько ключей сдвинулось в каждом поле и
как именно.

Проверки держат то, на чём такой счёт обычно врут: пустота против значения,
добавленная между снимками колонка, дубликаты ключа, разные ключевые поля у
снимков, срезанный лимитом снимок и строки без значения ключа.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from redcat.data import snapshot_pair, snapshots
from redcat.data import studio_store as store


def _write_data(path: Path, rows, columns) -> Path:
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE IF EXISTS offers")
        marks = ", ".join(f'"{c}"' for c in columns)
        conn.execute(f"CREATE TABLE offers ({marks})")
        holes = ", ".join(["?"] * len(columns))
        conn.executemany(f"INSERT INTO offers VALUES ({holes})",
                         [tuple(r.get(c) for c in columns) for r in rows])
    return path


class _Captures:
    """Два заморозка одной таблицы, между которыми можно что-нибудь поменять."""

    def __init__(self, studio: Path):
        self.studio = studio
        self.data = studio.parent / "redcat_data.db"
        self.n = 0

    def take(self, rows, columns=("id", "name", "price"), key="id"):
        _write_data(self.data, rows, list(columns))
        self.n += 1
        got = snapshots.capture(self.studio, f"снимок {self.n}", self.data,
                                "offers", key_field=key, note="")
        return got["id"]


@pytest.fixture
def cap(tmp_path):
    studio = tmp_path / "studio.db"
    store.init(studio)
    return _Captures(studio)


FIRST = [{"id": 1, "name": "Студия", "price": 100},
         {"id": 2, "name": "Двушка", "price": 200},
         {"id": 3, "name": "Трёшка", "price": 300}]

SECOND = [{"id": 1, "name": "Студия", "price": 110},
          {"id": 2, "name": "Двушка", "price": 200},
          {"id": 4, "name": "Кабинет", "price": 400}]


def test_two_freezes_of_the_same_rows_say_nothing_moved(cap):
    a = cap.take(FIRST)
    b = cap.take(FIRST)
    got = snapshot_pair.compare(cap.studio, a, b)
    assert got["ok"] is True, got["reason"]
    assert (got["keys_a"], got["keys_b"], got["common"]) == (3, 3, 3)
    assert got["only_a"] == got["only_b"] == 0
    assert got["changed_keys"] == 0
    assert got["unchanged"] == 3
    assert [f["changed"] for f in got["fields"]] == [0, 0]


def test_a_moved_value_is_named_with_both_sides(cap):
    a = cap.take(FIRST)
    b = cap.take(SECOND)
    got = snapshot_pair.compare(cap.studio, a, b)
    price = [f for f in got["fields"] if f["field"] == "price"][0]
    assert price["changed"] == 1
    assert price["examples"] == [{"key": "1", "old": "100", "new": "110"}]
    assert got["changed_keys"] == 1
    assert got["only_a"] == 1 and got["only_b"] == 1
    assert got["only_a_keys"] == ["3"] and got["only_b_keys"] == ["4"]


def test_a_row_that_only_appeared_is_not_a_change(cap):
    a = cap.take([{"id": 1, "name": "Студия", "price": 100}])
    b = cap.take([{"id": 1, "name": "Студия", "price": 100},
                  {"id": 2, "name": "Двушка", "price": 200}])
    got = snapshot_pair.compare(cap.studio, a, b)
    assert got["common"] == 1
    assert got["only_b"] == 1
    assert got["changed_keys"] == 0
    assert all(f["changed"] == 0 for f in got["fields"])


def test_a_column_the_collector_added_is_not_a_change_of_every_row(cap):
    a = cap.take(FIRST)
    b = cap.take([{**r, "area": 40} for r in FIRST],
                 columns=("id", "name", "price", "area"))
    got = snapshot_pair.compare(cap.studio, a, b)
    assert got["fields_only_b"] == ["area"]
    assert got["fields_only_a"] == []
    assert got["changed_keys"] == 0
    assert "area" not in [f["field"] for f in got["fields"]]
    assert any("добав" in n for n in got["notes"])


def test_a_column_that_vanished_is_named(cap):
    a = cap.take(FIRST, columns=("id", "name", "price", "area"))
    b = cap.take(FIRST, columns=("id", "name", "price"))
    got = snapshot_pair.compare(cap.studio, a, b)
    assert got["fields_only_a"] == ["area"]
    assert "area" not in [f["field"] for f in got["fields"]]


def test_emptiness_against_a_value_is_a_change(cap):
    a = cap.take([{"id": 1, "name": "Студия", "price": None}])
    b = cap.take([{"id": 1, "name": "Студия", "price": 100}])
    got = snapshot_pair.compare(cap.studio, a, b)
    price = [f for f in got["fields"] if f["field"] == "price"][0]
    assert price["changed"] == 1
    assert price["examples"][0]["old"] is None
    assert price["examples"][0]["new"] == "100"


def test_numbers_and_texts_are_compared_as_writings(cap):
    a = cap.take([{"id": 1, "name": "Студия", "price": 100}])
    b = cap.take([{"id": 1, "name": "Студия", "price": 100.0}])
    got = snapshot_pair.compare(cap.studio, a, b)
    price = [f for f in got["fields"] if f["field"] == "price"][0]
    assert price["changed"] == 1
    assert any("написанию" in n for n in got["notes"])


def test_rows_without_a_key_value_are_counted_and_named(cap):
    a = cap.take([{"id": 1, "name": "Студия", "price": 100},
                  {"id": None, "name": "Без ключа", "price": 1}])
    b = cap.take(FIRST)
    got = snapshot_pair.compare(cap.studio, a, b)
    assert got["no_key_a"] == 1 and got["no_key_b"] == 0
    assert got["keys_a"] == 1
    assert any("без значения ключа" in n for n in got["notes"])


def test_duplicate_keys_are_called_out_instead_of_merged(cap):
    a = cap.take(FIRST)
    b = cap.take(FIRST + [{"id": 2, "name": "Двушка копия", "price": 999}])
    got = snapshot_pair.compare(cap.studio, a, b)
    assert got["dup_b"] == 1
    assert any("дубликат" in n for n in got["notes"])
    assert got["keys_b"] == 3


def test_examples_are_cut_and_the_cut_is_confessed(cap):
    many = [{"id": i, "name": "Н", "price": i} for i in range(1, 9)]
    a = cap.take(many)
    b = cap.take([{**r, "price": r["price"] + 10} for r in many])
    got = snapshot_pair.compare(cap.studio, a, b)
    price = [f for f in got["fields"] if f["field"] == "price"][0]
    assert price["changed"] == 8
    assert len(price["examples"]) == snapshot_pair.FIELD_EXAMPLES
    assert price["examples_more"] == 8 - snapshot_pair.FIELD_EXAMPLES
    assert price["examples_more"] > 0


def test_the_share_is_told_over_common_rows(cap):
    a = cap.take(FIRST)
    b = cap.take([dict(FIRST[0]),
                  {**FIRST[1], "name": "Двушка новая"},
                  {**FIRST[2], "price": 301}])
    got = snapshot_pair.compare(cap.studio, a, b)
    by = {f["field"]: f for f in got["fields"]}
    assert by["name"]["share"] == pytest.approx(100.0 / 3, 0.01)
    assert by["price"]["share"] == pytest.approx(100.0 / 3, 0.01)
    # сдвинулись вторая и третья строка: первая осталась прежней
    assert got["changed_keys"] == 2
    assert got["unchanged"] == 1


def test_worst_fields_are_listed_first(cap):
    a = cap.take(FIRST)
    b = cap.take([{"id": 1, "name": "X", "price": 1},
                  {"id": 2, "name": "Y", "price": 2},
                  {"id": 3, "name": "З", "price": 3}])
    got = snapshot_pair.compare(cap.studio, a, b)
    assert [f["field"] for f in got["fields"]] == ["name", "price"]


def test_a_field_list_narrows_the_recount(cap):
    a = cap.take(FIRST)
    b = cap.take(SECOND)
    got = snapshot_pair.compare(cap.studio, a, b, fields=["price"])
    assert [f["field"] for f in got["fields"]] == ["price"]
    assert got["fields_n"] == 1
    assert got["skipped_fields"] == 1


def test_a_field_that_is_in_the_list_but_not_in_the_snapshots_is_named(cap):
    a = cap.take(FIRST)
    b = cap.take(SECOND)
    got = snapshot_pair.compare(cap.studio, a, b, fields=["price", "color"])
    assert any("color" in n for n in got["notes"])
    assert "color" not in [f["field"] for f in got["fields"]]


def test_the_printed_queries_are_the_ones_that_ran(cap):
    a = cap.take(FIRST)
    b = cap.take(SECOND)
    got = snapshot_pair.compare(cap.studio, a, b)
    assert got["sql"].count("SELECT") == 2
    statements = [s for s in got["sql"].split(";\n") if s.strip()]
    with store.connect(cap.studio) as conn:
        for i, sid in enumerate((a, b)):
            sql = statements[i].replace("?", str(sid))
            assert len(conn.execute(sql).fetchall()) == 3


def test_a_missing_snapshot_refuses_with_a_reason(cap):
    a = cap.take(FIRST)
    got = snapshot_pair.compare(cap.studio, a, 999)
    assert got["ok"] is False
    assert got["reason_kind"] == "no_snapshot"
    assert "999" in got["reason"]


def test_snapshots_with_different_keys_do_not_get_forced(cap):
    a = cap.take(FIRST)
    b = cap.take(FIRST, key="name")
    got = snapshot_pair.compare(cap.studio, a, b)
    assert got["ok"] is False
    assert got["reason_kind"] == "no_field"
    assert "id" in got["reason"] and "name" in got["reason"]


def test_a_snapshot_without_a_key_refuses(cap, tmp_path):
    a = cap.take(FIRST)
    b = snapshots.capture(cap.studio, "без ключа", cap.data, "offers",
                          key_field=None, note="")["id"]
    got = snapshot_pair.compare(cap.studio, a, b)
    assert got["ok"] is False
    assert got["reason_kind"] == "no_field"
    assert "ключе" in got["reason"] or "ключа" in got["reason"]


def test_a_snapshot_without_common_fields_has_nothing_to_recount(cap):
    a = cap.take(FIRST)
    b = cap.take(FIRST)
    got = snapshot_pair.compare(cap.studio, a, b, fields=["price"])
    other = snapshot_pair.compare(cap.studio, a, b, fields=["id"])
    assert got["ok"] is True
    assert other["ok"] is False
    assert other["reason_kind"] == "no_text"


def test_a_capped_snapshot_says_only_part_was_frozen(cap, monkeypatch):
    monkeypatch.setattr(snapshots, "MAX_ROWS", 2)
    a = cap.take(FIRST)
    b = cap.take(FIRST[:2])
    got = snapshot_pair.compare(cap.studio, a, b)
    assert got["a"]["capped"] is True
    assert any("срезан" in n for n in got["notes"])


# ── маршрут ─────────────────────────────────────────────────────────────────

from redcat.web import web_handler, web_routes_lab  # noqa: E402


class _Route(web_handler.Handler):
    def __init__(self):
        self.payload = None
        self.error = None

    def _send(self, obj, status=200, *a, **kw):
        self.payload = obj
        self.status = status

    def _error(self, message, status=400):
        self.error = message
        self.status = status


@pytest.fixture
def served(tmp_path, monkeypatch):
    from redcat.web import web_data
    studio = tmp_path / "studio.db"
    store.init(studio)
    data = tmp_path / "redcat_data.db"
    for module in (web_data, web_routes_lab):
        for attr, value in (("DATA_DB", data), ("STUDIO_DB", studio),
                            ("EXTERNAL_DB", tmp_path / "external.db"),
                            ("STATS_DB", tmp_path / "run_stats.db")):
            if hasattr(module, attr):
                monkeypatch.setattr(module, attr, value)
    return _Captures(studio)


def _get(params):
    r = _Route()
    r._api_lab_get("snapshot_pair", lambda name, default="": params.get(name, default))
    return r


def test_the_route_answers_for_two_ids(served):
    a = served.take(FIRST)
    b = served.take(SECOND)
    r = _get({"a": str(a), "b": str(b)})
    assert r.error is None, r.error
    got = r.payload
    assert got["ok"] is True
    assert got["a"]["name"] == "снимок 1"
    assert got["b"]["name"] == "снимок 2"
    assert got["changed_keys"] == 1
    assert got["took_ms"] >= 0


def test_the_route_needs_both_ids(served):
    r = _get({})
    assert r.payload is None
    assert "сним" in r.error


def test_the_route_hands_the_reason_over(served):
    a = served.take(FIRST)
    r = _get({"a": str(a), "b": "42"})
    assert r.payload["ok"] is False
    assert r.payload["reason_kind"] == "no_snapshot"


def test_the_route_refuses_a_broken_sample(served):
    a = served.take(FIRST)
    b = served.take(SECOND)
    r = _get({"a": str(a), "b": str(b), "sample": "abc"})
    assert "sample" in r.error
