"""Атомарная запись снимков: temp + os.replace + .bak (как в storage.py).

Дефект: `open(..., "w") + json.dump` не атомарен — обрыв в середине дампа
обрезает history/<key>.json, load_snapshot глотает JSONDecodeError и
возвращает {}, база сравнения исчезает молча, is_first_run врёт, а свежий
полный снимок затирает улики. Плюс OSError из save_snapshot не должен
ронять прогон, уже перезаписавший SQLite. Тесты офлайн на tmp_path.
"""
from redcat.collection import scrape_snapshot


def test_save_is_atomic_and_keeps_bak(tmp_path, monkeypatch):
    monkeypatch.setattr(scrape_snapshot, "HISTORY_DIR", tmp_path)
    assert scrape_snapshot.save_snapshot("k", {"price": 100}) is True
    assert scrape_snapshot.save_snapshot("k", {"price": 200}) is True
    assert (tmp_path / "k.json").read_text(encoding="utf-8")
    assert scrape_snapshot.load_snapshot("k") == {"price": 200}


def test_load_recovers_from_bak_when_main_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(scrape_snapshot, "HISTORY_DIR", tmp_path)
    scrape_snapshot.save_snapshot("k", {"price": 100})
    scrape_snapshot.save_snapshot("k", {"price": 200})
    # обрыв записи: основной файл усечён на середине дампа
    (tmp_path / "k.json").write_text('{"price": 2', encoding="utf-8")
    got = scrape_snapshot.load_snapshot("k")
    assert got == {"price": 100}, got  # восстановили из .bak, а не {}


def test_no_leftover_temp_files(tmp_path, monkeypatch):
    monkeypatch.setattr(scrape_snapshot, "HISTORY_DIR", tmp_path)
    scrape_snapshot.save_snapshot("k", {"a": 1})
    scrape_snapshot.save_snapshot("k", {"a": 2})
    leftovers = [p.name for p in tmp_path.iterdir()
                 if p.name.endswith(".tmp") or p.name.startswith(".k.")]
    assert leftovers == [], leftovers


def test_unwritable_dir_does_not_crash(tmp_path, monkeypatch):
    # HISTORY_DIR указывает внутрь обычного файла — любая запись падает OSError
    blocker = tmp_path / "blocker.txt"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(scrape_snapshot, "HISTORY_DIR", blocker / "sub")
    assert scrape_snapshot.save_snapshot("k", {"a": 1}) is False
    assert scrape_snapshot.load_snapshot("k") == {}
