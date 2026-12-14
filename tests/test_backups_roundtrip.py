"""Резервные копии: копия читается, подделка видна, удаление только по «да»."""
from __future__ import annotations

import sqlite3

import pytest

from redcat.data import backups as b


def _make_db(path, rows=3):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE apartments (id INTEGER PRIMARY KEY,"
                 " price REAL)")
    conn.executemany("INSERT INTO apartments (id, price) VALUES (?,?)",
                     [(i, i * 100.0) for i in range(1, rows + 1)])
    conn.commit()
    conn.close()


@pytest.fixture
def bases(tmp_path):
    _make_db(tmp_path / "redcat_data.db")
    _make_db(tmp_path / "studio.db", rows=1)
    return [("redcat_data", tmp_path / "redcat_data.db"),
            ("studio", tmp_path / "studio.db")]


def test_create_copies_every_base_with_manifest(tmp_path, bases):
    out = tmp_path / "backups"
    res = b.create(out, bases, label="проверка",
                   moment=__import__("datetime").datetime(2026, 10, 18, 1, 2, 3))
    assert res["copied"] == 2
    assert res["skipped_count"] == 0
    assert res["stamp"] == "20261018_010203"
    assert (out / res["manifest"]).exists()
    # копия — рабочая база, а не сырой байтовый слепок
    conn = sqlite3.connect(out / res["items"][0]["file"])
    assert conn.execute("SELECT COUNT(*) FROM apartments").fetchone()[0] == 3
    conn.close()


def test_missing_base_is_honest_empty_not_failure(tmp_path, bases):
    res = b.create(tmp_path / "bk", bases + [("ghost", tmp_path / "ghost.db")],
                   label="")
    assert res["copied"] == 2
    assert res["skipped_count"] == 1
    assert res["skipped"][0]["kind"] == "empty"
    assert "сбор" in res["skipped"][0]["reason"]


def test_verify_passes_then_catches_tampering(tmp_path, bases):
    out = tmp_path / "bk"
    res = b.create(out, bases)
    assert b.verify(out, stamp=res["stamp"]) == {
        "ok": True, "checked": 2, "problems": [], "sets": 1}
    victim = out / res["items"][0]["file"]
    with open(victim, "ab") as fh:
        fh.write(b"\x00junk")
    report = b.verify(out, stamp=res["stamp"])
    assert report["ok"] is False
    assert report["problems"][0]["kind"] == "broken"
    assert "манифест" in report["problems"][0]["reason"]


def test_verify_without_copies_says_empty(tmp_path):
    report = b.verify(tmp_path / "nothing")
    assert report["ok"] is False and report["reason_kind"] == "empty"


def test_restore_needs_confirm_and_keeps_safety_copy(tmp_path, bases):
    out = tmp_path / "bk"
    made = b.create(out, bases)
    target = tmp_path / "studio_restore.db"
    _make_db(target, rows=9)

    planned = b.restore(out, made["stamp"], "studio", target)
    assert planned.get("planned") is True and planned["written"] is False
    # план ничего не тронул
    conn = sqlite3.connect(target)
    assert conn.execute("SELECT COUNT(*) FROM apartments").fetchone()[0] == 9
    conn.close()

    done = b.restore(out, made["stamp"], "studio", target, confirm=True)
    assert done["written"] is True
    conn = sqlite3.connect(target)
    assert conn.execute("SELECT COUNT(*) FROM apartments").fetchone()[0] == 1
    conn.close()
    safety = out / done["safety_copy"]
    assert safety.exists()
    conn = sqlite3.connect(safety)
    assert conn.execute("SELECT COUNT(*) FROM apartments").fetchone()[0] == 9
    conn.close()


def test_restore_plan_for_unknown_copy_is_named(tmp_path, bases):
    out = tmp_path / "bk"
    made = b.create(out, bases)
    plan = b.restore_plan(out, made["stamp"], "нет-такой-базы",
                          tmp_path / "x.db")
    assert plan["ok"] is False and plan["reason_kind"] == "broken"


def test_prune_plan_does_not_delete(tmp_path, bases):
    out = tmp_path / "bk"
    stamps = []
    for hour in range(4):
        import datetime as dt
        made = b.create(out, bases,
                        moment=dt.datetime(2026, 10, 18, hour, 0, 0))
        stamps.append(made["stamp"])
    plan = b.prune_plan(out, keep=2)
    assert plan["deleted"] is False
    assert plan["kept"] == ["20261018_030000", "20261018_020000"]
    assert plan["candidates"] == ["20261018_010000", "20261018_000000"]
    assert plan["bytes_reclaimable"] > 0
    assert len(list(out.glob("*.db"))) == 8


def test_prune_requires_confirm_then_removes_whole_sets(tmp_path, bases):
    import datetime as dt
    out = tmp_path / "bk"
    for hour in range(4):
        b.create(out, bases, moment=dt.datetime(2026, 10, 18, hour, 0, 0))
    refused = b.prune(out, keep=2)
    assert refused["removed"] == [] and "confirm" in refused["reason"]
    done = b.prune(out, keep=2, confirm=True)
    assert done["deleted"] is True
    assert len(done["removed"]) == 6          # 2 набора × (2 базы + манифест)
    assert len(list(out.glob("*.db"))) == 4
    assert b.verify(out)["sets"] == 2


def test_orphan_backup_files_are_reported_not_touch_ed(tmp_path, bases):
    out = tmp_path / "bk"
    b.create(out, bases)
    (out / "чужая_копия.db").write_bytes(b"not a database")
    listing = b.list_backups(out)
    assert "чужая_копия.db" in listing["orphan_files"]
    assert "не будем" in listing["note"]
    assert (out / "чужая_копия.db").exists()
