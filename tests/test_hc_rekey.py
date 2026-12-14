"""Пересвязка квартир с ЖК после переезда (redcat.collection.hc_rekey).

Мост «числовой id портала → UUID шлюза» — единственное, что держит связь
легаси-снимка с новым каталогом, пока лента квартир не пересобрана. Значит
ошибиться тут можно двумя способами, и оба молчаливые: конвертировать уже
готовый UUID (тогда связь поедет) или затереть старое число, не сохранив его
(тогда историю и правки студии не довести до исходного id). Поэтому проверяем
именно форму правила, а не только итоговый счётчик.
"""
from __future__ import annotations

import csv
import sqlite3

import pytest

from redcat.collection import hc_rekey


@pytest.fixture
def db(tmp_path):
    """Мини-база: два ЖК на шлюзе, три квартиры старого снимка и одна новая."""
    path = tmp_path / "data.db"
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE housing_complexes (id TEXT, name TEXT)")
    conn.executemany("INSERT INTO housing_complexes VALUES (?,?)", [
        ("11111111-1111-1111-1111-111111111111", "Алия"),
        ("22222222-2222-2222-2222-222222222222", "Бионика"),
    ])
    conn.execute("CREATE TABLE apartments (id INTEGER, housing_complex_id "
                 "INTEGER, price INTEGER)")
    conn.executemany("INSERT INTO apartments VALUES (?,?,?)", [
        (1, 770, 100),      # есть в мосту
        (2, 15452, 200),    # есть в мосту
        (3, 99999, 300),    # нет в мосту — должно остаться как есть
    ])
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def export(tmp_path):
    path = tmp_path / "housing_complexes.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "uuid", "name"])
        w.writerow(["770", "11111111-1111-1111-1111-111111111111", "Алия"])
        w.writerow(["15452", "22222222-2222-2222-2222-222222222222", "Бионика"])
        w.writerow(["", "33333333-3333-3333-3333-333333333333", "без id"])
        w.writerow(["44444444-4444-4444-4444-444444444444", "uuid-строкой", "X"])
    return path


def test_bridge_only_numeric_to_uuid(export):
    """Пара «число → UUID» — единственная форма моста; остальное не он."""
    bridge = hc_rekey.build_bridge(export)
    assert bridge == {"770": "11111111-1111-1111-1111-111111111111",
                      "15452": "22222222-2222-2222-2222-222222222222"}


def test_rekey_links_rows_and_keeps_legacy(db, export):
    stats = hc_rekey.rekey(db, export)
    assert stats["converted"] == 2 and stats["unmatched"] == 1
    conn = sqlite3.connect(str(db))
    rows = dict(conn.execute("SELECT id, housing_complex_id FROM apartments"))
    assert rows[1] == "11111111-1111-1111-1111-111111111111"
    assert rows[2] == "22222222-2222-2222-2222-222222222222"
    assert str(rows[3]) == "99999", "нет пары — значение не трогаем"
    legacy = dict(conn.execute(
        f"SELECT id, {hc_rekey.LEGACY_COL} FROM apartments"))
    assert legacy[1] == "770" and legacy[3] is None, (
        "старый id обязан сохраниться у переведённых строк")
    assert stats["covered"] == 2 and stats["linked_rows"] == 2
    conn.close()


def test_rekey_twice_does_not_touch_uuids(db, export):
    """Идемпотентность: уже UUID не конвертируется повторно — иначе связь поехала бы."""
    hc_rekey.rekey(db, export)
    second = hc_rekey.rekey(db, export)
    assert second["converted"] == 0 and second["already_uuid"] == 2
    conn = sqlite3.connect(str(db))
    assert conn.execute("SELECT count(*) FROM apartments WHERE length("
                        "housing_complex_id)=36").fetchone()[0] == 2
    conn.close()


def test_dry_run_changes_nothing(db, export):
    before = sqlite3.connect(str(db)).execute(
        "SELECT housing_complex_id FROM apartments WHERE id=1").fetchone()[0]
    stats = hc_rekey.rekey(db, export, dry_run=True)
    assert stats["converted"] == 2
    after = sqlite3.connect(str(db)).execute(
        "SELECT housing_complex_id FROM apartments WHERE id=1").fetchone()[0]
    assert str(after) == str(before)


def test_empty_bridge_is_a_skip_not_a_wipe(tmp_path, db):
    """Без экспорта скрипт обязан промолчать про запись, а не обнулить колонку."""
    empty = tmp_path / "export.csv"
    empty.write_text("id,uuid\n", encoding="utf-8")
    stats = hc_rekey.rekey(db, empty)
    assert stats["skipped"]
    assert sqlite3.connect(str(db)).execute(
        "SELECT housing_complex_id FROM apartments WHERE id=1").fetchone()[0] == 770
