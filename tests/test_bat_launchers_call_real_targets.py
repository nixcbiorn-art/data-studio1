"""Лаунчеры `.bat` обязаны звать то, что реально есть в поставке.

После раскладки по пакетам команды вида `python -m redcat.что-то` в `.bat`
могли остаться от старой структуры: двойной клик тогда молча падает на
`No module named …`, а человек видит только мелькнувшее окно. Проверка
статическая: импортируемость модуля и наличие файла рядом. Сначала она
прогоняется на подложенных битых вариантах (чтобы тест не был пустым), потом
на реальных файлах поставки.
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def stale_commands(text: str, base: Path) -> list[str]:
    """Команды python из текста батника, которые не разрешаются в поставке."""
    bad = []
    for line in text.splitlines():
        mod = re.search(r"python\s+-m\s+([\w.]+)", line)
        if mod:
            if importlib.util.find_spec(mod.group(1)) is None:
                bad.append(f"-m {mod.group(1)}")
            continue
        script = re.search(r"python\s+([\w./\\-]+\.py)", line)
        if script:
            target = script.group(1).replace("\\", "/")
            if not (base / target).exists():
                bad.append(target)
    return bad


def test_checker_catches_stale_module(tmp_path):
    text = "python -m redcat.collection.older_scraper --list-sources\r\n"
    assert stale_commands(text, tmp_path) == ["-m redcat.collection.older_scraper"]


def test_checker_catches_missing_file(tmp_path):
    text = "@echo off\r\npython studio.py %*\r\n"
    assert stale_commands(text, tmp_path) == ["studio.py"]
    (tmp_path / "studio.py").write_text("", encoding="utf-8")
    assert stale_commands(text, tmp_path) == []


def test_real_bats_call_only_things_that_exist():
    bats = sorted(ROOT.glob("*.bat"))
    assert bats, "в поставке должны быть .bat-лаунчеры"
    broken = {p.name: stale_commands(p.read_text(encoding="utf-8"), ROOT)
              for p in bats}
    broken = {k: v for k, v in broken.items() if v}
    assert broken == {}, f"лаунчеры звают в никуда: {broken}"
