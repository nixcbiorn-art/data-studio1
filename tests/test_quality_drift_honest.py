"""Честность чтения истории заполненности (redcat/quality/drift.py).

Модуль долго молчал: сломанную базу, отсутствующий файл и «запусков ещё
не было» он возвращал одинаковым пустым списком. Здесь закреплено inverse:
пустота без причины — только когда данных реально нет; любая неудача
называется через drift.read_errors().

Плюс закреплено, что история вообще наполняется: save_profile() — единственная
точка, куда сборщик пишет профиль, — заодно дописывает строку в историю
запусков и удерживает её размер.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from types import SimpleNamespace

import pytest

from redcat.quality import drift


@pytest.fixture(autouse=True)
def _clear_read_errors():
    drift._READ_ERRORS.clear()
    yield
    drift._READ_ERRORS.clear()


def _prof(*fields):
    """Мини-профиль в формате profile(): заполненность по колонкам."""
    cols = {}
    for name, fill in fields:
        cols[name] = {"fill_rate": fill, "unique": 10, "dominant_type": "string",
                      "types": {"string": 10}}
    return {"row_count": 100, "sampled": 100, "columns": cols}


def _tables(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}


# ──────────────────────────────────────────────────────────────
#  ИСТОРИЯ ЗАПОЛНЕННОСТИ: ПУСТО ИЛИ «НЕ ПРОЧИТАЛОСЬ»
# ──────────────────────────────────────────────────────────────
def test_broken_history_db_names_the_reason(tmp_path):
    bad = tmp_path / "run_stats.db"
    bad.write_text("это не база данных", encoding="utf-8")

    assert drift.load_completeness_history(bad, "complexes") == []
    errors = drift.read_errors()
    assert any("complexes" in k for k in errors), errors
    assert "не читается" in errors["completeness_history:complexes"]


def test_missing_history_file_is_honest_emptiness(tmp_path):
    """Файла базы нет — прогонов ещё не было. Это не сбой чтения."""
    missing = tmp_path / "нет_файла.db"

    assert drift.load_completeness_history(missing, "complexes") == []
    assert drift.read_errors() == {}
    assert not missing.exists()


def test_missing_table_is_honest_emptiness(tmp_path):
    """База есть, таблицы истории нет — это «запусков ещё не было», не сбой."""
    db = tmp_path / "run_stats.db"
    sqlite3.connect(str(db)).close()

    assert drift.load_completeness_history(db, "complexes") == []
    assert drift.read_errors() == {}


def test_load_completeness_history_roundtrip(tmp_path):
    db = tmp_path / "run_stats.db"
    drift.save_completeness_history(db, "complexes", 1, "2026-10-16T10:00:00",
                                    _prof(("price", 90.0)))
    drift.save_completeness_history(db, "complexes", 2, "2026-10-16T11:00:00",
                                    _prof(("price", 40.0)))

    points = drift.load_completeness_history(db, "complexes")
    assert [p["run_id"] for p in points] == [1, 2]
    assert [p["overall_pct"] for p in points] == [90.0, 40.0]
    assert drift.read_errors() == {}


def test_success_clears_previous_reason(tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_text("это не база данных", encoding="utf-8")
    drift.load_completeness_history(bad, "complexes")
    assert "completeness_history:complexes" in drift.read_errors()

    good = tmp_path / "good.db"
    drift.save_completeness_history(good, "complexes", 1, "2026-10-16T10:00:00",
                                    _prof(("price", 50.0)))
    drift.load_completeness_history(good, "complexes")
    assert drift.read_errors() == {}


def test_read_errors_returns_a_copy(tmp_path):
    db = tmp_path / "bad.db"
    db.write_text("не база", encoding="utf-8")
    drift.load_completeness_history(db, "x")
    snapshot = drift.read_errors()
    snapshot["подделка"] = "мусор"
    assert "подделка" not in drift.read_errors()


# ──────────────────────────────────────────────────────────────
#  ТРЕНД ПО ПОЛЯМ
# ──────────────────────────────────────────────────────────────
def test_broken_trend_db_names_the_reason(tmp_path):
    bad = tmp_path / "run_stats.db"
    bad.write_text("это не база данных", encoding="utf-8")

    out = drift.load_field_completeness_trend(bad, "complexes")
    assert out["trend"] == []
    assert "field_trend:complexes" in drift.read_errors()


def test_trend_without_two_runs_is_honest_emptiness(tmp_path):
    db = tmp_path / "run_stats.db"
    drift.save_completeness_history(db, "complexes", 1, "2026-10-16T10:00:00",
                                    _prof(("price", 90.0)))

    out = drift.load_field_completeness_trend(db, "complexes")
    assert out["trend"] == [] and out["runs_compared"] == 1
    assert drift.read_errors() == {}


def test_trend_reports_the_drop(tmp_path):
    db = tmp_path / "run_stats.db"
    drift.save_completeness_history(db, "complexes", 1, "2026-10-16T10:00:00",
                                    _prof(("price", 95.0), ("area", 90.0)))
    drift.save_completeness_history(db, "complexes", 2, "2026-10-16T11:00:00",
                                    _prof(("price", 60.0), ("area", 89.0)))

    out = drift.load_field_completeness_trend(db, "complexes")
    assert [t["field"] for t in out["trend"]] == ["price"]
    assert out["trend"][0]["drop"] == pytest.approx(35.0)


# ──────────────────────────────────────────────────────────────
#  ПРОФИЛИ
# ──────────────────────────────────────────────────────────────
def test_absent_profile_is_honest_emptiness(tmp_path):
    db = tmp_path / "run_stats.db"
    drift.init(db)

    assert drift.load_profile(db, "complexes") is None
    assert drift.read_errors() == {}


def test_load_profile_does_not_create_a_database(tmp_path):
    """Чтение не должно плодить файлы: иначе пустая база выдаётся за собранную."""
    db = tmp_path / "run_stats.db"

    assert drift.load_profile(db, "complexes") is None
    assert not db.exists()


def test_corrupt_profile_payload_names_the_reason(tmp_path):
    db = tmp_path / "run_stats.db"
    drift.init(db)
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("INSERT INTO profiles (source, run_id, payload) VALUES (?,?,?)",
                     ("complexes", 1, "{ не json"))
        conn.commit()

    assert drift.load_profile(db, "complexes") is None
    assert "profile:complexes" in drift.read_errors()


def test_broken_profiles_db_names_the_reason(tmp_path):
    bad = tmp_path / "run_stats.db"
    bad.write_text("это не база данных", encoding="utf-8")

    assert drift.load_profile(bad, "complexes") is None
    assert "profile:complexes" in drift.read_errors()


# ──────────────────────────────────────────────────────────────
#  ЗАПИСЬ ИСТОРИИ ИЗ SAVE_PROFILE
# ──────────────────────────────────────────────────────────────
def test_save_profile_fills_completeness_history(tmp_path):
    """Без этого история не наполнялась никогда: писатель был не вызван."""
    db = tmp_path / "run_stats.db"
    drift.save_profile(db, "complexes", 7, _prof(("price", 80.0), ("pitch", 0.0)))

    points = drift.load_completeness_history(db, "complexes")
    assert [p["run_id"] for p in points] == [7]
    # 0% отсекается как фантомное поле → заполненность = 80%
    assert points[0]["overall_pct"] == pytest.approx(80.0)
    assert points[0]["fields_total"] == 2
    assert points[0]["ts"]


def test_save_profile_history_accumulates(tmp_path):
    db = tmp_path / "run_stats.db"
    drift.save_profile(db, "complexes", 1, _prof(("price", 80.0)))
    drift.save_profile(db, "complexes", 2, _prof(("price", 55.0)))

    assert [p["overall_pct"] for p in drift.load_completeness_history(db, "complexes")] \
        == [80.0, 55.0]


def test_save_profile_prunes_history(tmp_path):
    db = tmp_path / "run_stats.db"
    for run_id in range(1, 6):
        drift.save_profile(db, "complexes", run_id, _prof(("price", 70.0)),
                           keep_runs=2)

    assert [p["run_id"] for p in drift.load_completeness_history(db, "complexes",
                                                                  limit=99)] == [4, 5]


def test_save_profile_still_writes_the_profile(tmp_path):
    db = tmp_path / "run_stats.db"
    prof = _prof(("price", 80.0))
    drift.save_profile(db, "complexes", 3, prof)

    assert json.dumps(drift.load_profile(db, "complexes"), sort_keys=True) \
        == json.dumps(prof, sort_keys=True)


# ──────────────────────────────────────────────────────────────
#  PRUNE: СИРОЙ РЯД В ТАБЛИЦЕ ПОЛЕЙ
# ──────────────────────────────────────────────────────────────
def test_prune_removes_orphan_field_rows(tmp_path):
    """Строки полей без соответствующего запуска в истории — утечка размера."""
    db = tmp_path / "run_stats.db"
    drift.save_completeness_history(db, "complexes", 10, "2026-10-16T10:00:00",
                                    _prof(("price", 90.0)))
    drift.init_completeness_history(db)
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("INSERT INTO field_completeness_history VALUES "
                     "('complexes', 999, 'price', 10.0, 'other')")
        conn.execute("INSERT INTO field_completeness_history "
                     "VALUES ('complexes', 10, 'pitch', 1.0, 'other')")
        conn.commit()

    drift.prune_completeness_history(db, keep_runs=30)

    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        runs = {r[0] for r in conn.execute(
            "SELECT run_id FROM field_completeness_history").fetchall()}
    assert runs == {10}


def test_prune_keeps_last_n_runs(tmp_path):
    db = tmp_path / "run_stats.db"
    for run_id in range(1, 11):
        drift.save_completeness_history(db, "complexes", run_id,
                                        f"2026-10-16T10:00:{run_id:02d}",
                                        _prof(("price", 50.0)))
    drift.prune_completeness_history(db, keep_runs=4)

    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        hist = {r[0] for r in conn.execute(
            "SELECT run_id FROM completeness_history").fetchall()}
        fields = {r[0] for r in conn.execute(
            "SELECT run_id FROM field_completeness_history").fetchall()}
    assert hist == fields == {7, 8, 9, 10}


def test_prune_survives_broken_db(tmp_path):
    bad = tmp_path / "run_stats.db"
    bad.write_text("это не база данных", encoding="utf-8")

    drift.prune_completeness_history(bad)
    assert "не читается" in drift.read_errors()["prune"]


# ──────────────────────────────────────────────────────────────
#  ПЕРВАЯ ТОЧКА РЯДА ИЗ СОХРАНЁННЫХ ПРОФИЛЕЙ
# ──────────────────────────────────────────────────────────────
def _db_with_runs(tmp_path, run_id=17, ts="2026-10-16T12:05:34"):
    db = tmp_path / "run_stats.db"
    drift.init(db)
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("CREATE TABLE runs (run_id INTEGER PRIMARY KEY, "
                     "started_at TEXT)")
        conn.execute("INSERT INTO runs VALUES (?,?)", (run_id, ts))
        conn.commit()
    return db


def test_backfill_seeds_first_point_from_profile(tmp_path):
    """Ряд пуст, хотя прогоны были: профиль того же запуска уже лежит в базе."""
    db = _db_with_runs(tmp_path)
    drift.save_profile(db, "apartments", 17, _prof(("price", 75.0)))
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("DELETE FROM completeness_history")
        conn.execute("DELETE FROM field_completeness_history")
        conn.commit()
    assert drift.load_completeness_history(db, "apartments") == []

    made = drift.backfill_from_profiles(db)

    assert [m["source"] for m in made] == ["apartments"]
    assert made[0]["run_id"] == 17 and made[0]["overall_pct"] == 75.0
    points = drift.load_completeness_history(db, "apartments")
    assert points[0]["ts"] == "2026-10-16T12:05:34"


def test_backfill_skips_sources_that_already_have_the_row(tmp_path):
    db = _db_with_runs(tmp_path)
    drift.save_profile(db, "apartments", 17, _prof(("price", 75.0)))

    made = drift.backfill_from_profiles(db)
    assert [m["source"] for m in made] == ["apartments"]
    assert made[0]["skipped"] and "уже" in made[0]["skipped"]
    assert [p["run_id"] for p in drift.load_completeness_history(db, "apartments")] == [17]


def test_backfill_reports_a_broken_profile(tmp_path):
    db = _db_with_runs(tmp_path)
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("INSERT INTO profiles (source, run_id, payload) VALUES (?,?,?)",
                     ("tariffs", 17, "{ не json"))
        conn.commit()

    made = drift.backfill_from_profiles(db)
    assert "не разобран" in made[0]["skipped"]
    assert drift.load_completeness_history(db, "tariffs") == []


def test_backfill_names_an_unreadable_database(tmp_path):
    bad = tmp_path / "run_stats.db"
    bad.write_text("это не база данных", encoding="utf-8")

    with pytest.raises(drift.ReadError) as exc:
        drift.backfill_from_profiles(bad)
    assert "не читается" in str(exc.value)


def test_dry_run_writes_nothing(tmp_path):
    """«Посмотреть» и «сделать» идут по одному коду и не могут разойтись."""
    db = _db_with_runs(tmp_path)
    drift.save_profile(db, "apartments", 17, _prof(("price", 75.0)))
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("DELETE FROM completeness_history")
        conn.commit()

    made = drift.backfill_from_profiles(db, dry_run=True)

    assert made[0]["skipped"] == drift.WOULD_BACKFILL
    # предпросмотр считает тем же кодом, что и запись, — число видно заранее
    assert made[0]["overall_pct"] == pytest.approx(75.0)
    assert drift.load_completeness_history(db, "apartments") == []


def test_backfill_survives_a_profile_without_run_id(tmp_path):
    db = _db_with_runs(tmp_path)
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("INSERT INTO profiles (source, run_id, payload) VALUES (?,?,?)",
                     ("tariffs", None, json.dumps(_prof(("price", 30.0)))))
        conn.commit()

    made = drift.backfill_from_profiles(db)
    assert made[0]["skipped"] == "в профиле не записан run_id"


# ──────────────────────────────────────────────────────────────
#  CLI
# ──────────────────────────────────────────────────────────────
def _cli(capsys, *argv):
    """Запуск CLI без HTTP: (код возврата, stdout, stderr) как в терминале."""
    from redcat.tools import history_backfill
    code = history_backfill.main([str(a) for a in argv])
    cap = capsys.readouterr()
    return code, SimpleNamespace(stdout=cap.out, stderr=cap.err)


def test_cli_writes_and_reports(tmp_path, capsys):
    db = _db_with_runs(tmp_path)
    drift.save_profile(db, "apartments", 17, _prof(("price", 75.0)))
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("DELETE FROM completeness_history")
        conn.commit()

    code, out = _cli(capsys, "--db", db)
    assert code == 0
    assert "Занесено в историю: 1" in out.stdout
    assert "apartments" in out.stdout
    assert [p["run_id"] for p in drift.load_completeness_history(db, "apartments")] == [17]


def test_cli_dry_run_is_not_a_write(tmp_path, capsys):
    db = _db_with_runs(tmp_path)
    drift.save_profile(db, "apartments", 17, _prof(("price", 75.0)))
    with contextlib.closing(sqlite3.connect(str(db))) as conn:
        conn.execute("DELETE FROM completeness_history")
        conn.commit()

    code, out = _cli(capsys, "--db", db, "--dry-run")
    assert code == 0
    assert "Посмотрели без записи" in out.stdout
    assert drift.load_completeness_history(db, "apartments") == []


def test_cli_json_is_parseable(tmp_path, capsys):
    db = _db_with_runs(tmp_path)
    drift.save_profile(db, "apartments", 17, _prof(("price", 75.0)))

    code, out = _cli(capsys, "--db", db, "--json")
    assert code == 0
    body = json.loads(out.stdout)
    assert body["items"][0]["source"] == "apartments"


def test_cli_unreadable_db_exits_two(tmp_path, capsys):
    bad = tmp_path / "run_stats.db"
    bad.write_text("это не база данных", encoding="utf-8")

    code, out = _cli(capsys, "--db", bad)
    assert code == 2
    assert "не читается" in out.stderr


