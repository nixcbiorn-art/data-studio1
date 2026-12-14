"""Чистка колоночных выгрузок в reports/ (storage.prune_columnar).

write_columnar на каждом прогоне пишет по файлу на таблицу
(<table>_<timestamp>.parquet|csv) и никогда ничего не удаляет: 22 источника ×
несколько прогонов в день = тысячи файлов в папке, которую открывает и
веб-интерфейс, и человек. Чистка зеркалит prune_record_history: держим
последние N на таблицу, настройка через REDCAT_KEEP_COLUMNAR_FILES.

Отдельно проверяем, что под удаление не попадают чужие файлы — папка общая
(studio.db, отчёты, дашборды), и что занятый другим процессом файл на Windows
не роняет прогон.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from redcat.data import storage


def _mk(dir_path, name, days_ago=0):
    path = dir_path / name
    path.write_text("x;y\n1;2\n", encoding="utf-8")
    if days_ago:
        t = path.stat().st_mtime - days_ago * 86400
        os.utime(path, (t, t))
    return path


def _names(dir_path):
    return sorted(p.name for p in dir_path.iterdir())


def test_prune_keeps_newest_per_table(tmp_path):
    for stamp in ("20261001_1200", "20261002_1200", "20261003_1200",
                  "20261004_1200", "20261005_1200"):
        _mk(tmp_path, f"apartments_{stamp}.csv")
        _mk(tmp_path, f"regulations_{stamp}.csv")
    removed = storage.prune_columnar(tmp_path, keep=2)
    assert removed == 6
    assert _names(tmp_path) == [
        "apartments_20261004_1200.csv", "apartments_20261005_1200.csv",
        "regulations_20261004_1200.csv", "regulations_20261005_1200.csv",
    ]


def test_ordering_uses_name_timestamp_not_mtime(tmp_path):
    """Файлы, скопированные «задом наперёд», не обманут чистку."""
    _mk(tmp_path, "apartments_20261001_1200.csv", days_ago=0)
    _mk(tmp_path, "apartments_20261009_1200.csv", days_ago=5)
    _mk(tmp_path, "apartments_20261005_1200.csv", days_ago=3)
    storage.prune_columnar(tmp_path, keep=1)
    assert _names(tmp_path) == ["apartments_20261009_1200.csv"]


def test_extensions_share_one_counter_per_table(tmp_path):
    """Parquet и CSV одной таблицы — одна очередь, а не две."""
    _mk(tmp_path, "apartments_20261001_1200.csv")
    _mk(tmp_path, "apartments_20261002_1200.parquet")
    _mk(tmp_path, "apartments_20261003_1200.csv")
    assert storage.prune_columnar(tmp_path, keep=2) == 1
    assert _names(tmp_path) == ["apartments_20261002_1200.parquet",
                                "apartments_20261003_1200.csv"]


def test_external_suffix_is_its_own_table_stream(tmp_path):
    """«_ext» (внешняя база) — отдельный поток: свои N на каждую базу."""
    _mk(tmp_path, "etalon_apartments_20261001_1200_ext.csv")
    _mk(tmp_path, "etalon_apartments_20261002_1200_ext.csv")
    _mk(tmp_path, "etalon_apartments_20261003_1200_ext.csv")
    _mk(tmp_path, "etalon_apartments_20261001_1200.csv")
    assert storage.prune_columnar(tmp_path, keep=1) == 2
    assert _names(tmp_path) == ["etalon_apartments_20261001_1200.csv",
                                "etalon_apartments_20261003_1200_ext.csv"]


@pytest.mark.parametrize("foreign", [
    "отчёт.md", "studio.db", "dashboard.html", "redcat_data.db",
    "readme.csv", "apartments.csv", "apartments_notes_2026.csv",
    "crosscheck_hc.csv", "apartments_20261003_1200.csv.bak",
    "apartments_202610_1200.csv", "redcat_export_20261003_1200.xlsx",
    "housing_complexes_2026-10-03.csv",
])
def test_foreign_names_are_never_touched(tmp_path, foreign):
    """Удаляем только управляемый шаблон <table>_<YYYYMMDD_HHMM>.(csv|parquet)."""
    _mk(tmp_path, foreign)
    _mk(tmp_path, "apartments_20261003_1200.csv")
    _mk(tmp_path, "apartments_20261004_1200.csv")
    _mk(tmp_path, "apartments_20261005_1200.csv")
    assert storage.prune_columnar(tmp_path, keep=2) == 1
    assert foreign in _names(tmp_path)


def test_locked_file_does_not_break_the_run(tmp_path, monkeypatch):
    """Windows: файл открыт в Excel/антивирусе — remove бросает OSError."""
    for stamp in ("20261001_1200", "20261002_1200", "20261003_1200",
                  "20261004_1200"):
        _mk(tmp_path, f"apartments_{stamp}.csv")
    busy = str(tmp_path / "apartments_20261001_1200.csv")
    real_remove = os.remove

    def locked(path):
        if str(path) == busy:
            raise PermissionError(32, "The file is being used by another process")
        real_remove(path)

    monkeypatch.setattr(os, "remove", locked)
    removed = storage.prune_columnar(tmp_path, keep=2)
    assert removed == 1                       # занятое посчитали неудачей
    assert os.path.exists(busy)               # не упала, файл цел
    assert not (tmp_path / "apartments_20261002_1200.csv").exists()


def test_keep_default_and_env_override(tmp_path, monkeypatch):
    for stamp in ("20261001_1200", "20261002_1200", "20261003_1200",
                  "20261004_1200"):
        _mk(tmp_path, f"tariffs_{stamp}.csv")
    monkeypatch.setenv("REDCAT_KEEP_COLUMNAR_FILES", "1")
    assert storage.prune_columnar(tmp_path) == 3
    assert _names(tmp_path) == ["tariffs_20261004_1200.csv"]


@pytest.mark.parametrize("bad", ["", "abc", "-5"])
def test_broken_env_value_falls_back(tmp_path, monkeypatch, bad):
    """Кривое значение из .env не должно удалять всё подряд."""
    monkeypatch.setenv("REDCAT_KEEP_COLUMNAR_FILES", bad)
    _mk(tmp_path, "tariffs_20261001_1200.csv")
    _mk(tmp_path, "tariffs_20261002_1200.csv")
    assert storage.prune_columnar(tmp_path) == 0
    assert len(_names(tmp_path)) == 2


def test_missing_directory_is_quiet(tmp_path):
    assert storage.prune_columnar(tmp_path / "нет-такой-папки") == 0


def test_never_deletes_the_freshest_export(tmp_path):
    """keep=0 из кривого вызова не обязан сжигать текущий прогон."""
    _mk(tmp_path, "apartments_20261005_1200.csv")
    _mk(tmp_path, "apartments_20261004_1200.csv")
    storage.prune_columnar(tmp_path, keep=0)
    assert "apartments_20261005_1200.csv" in _names(tmp_path)
