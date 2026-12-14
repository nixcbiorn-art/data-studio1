"""Кодировка .bat: русский текст в консоли Windows без смены кодовой страницы.

Файлы `.bat` лежат в UTF-8, а консоль Windows по умолчанию на русской сборке —
cp866. Без `chcp 65001` то, что скрипт пишет человеку ( «Готово!», «Не удалось
запустить…», «Проверить/изменить её можно в…»), показывается крокозябрами —
именно там, где пользователь читает результат или ошибку. Отсюда правило: в
файле есть кириллица → пусть меняет кодовую страницу.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _bats() -> list[Path]:
    return sorted(ROOT.glob("*.bat"))


def test_bats_are_utf8_decodable():
    """Файл обязан читаться как UTF-8: иначе это битый байт, а не текст."""
    bad = []
    for p in _bats():
        try:
            p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            bad.append(p.name)
    assert bad == [], f".bat не читаются как UTF-8: {bad}"


def test_non_ascii_bat_switches_console_codepage():
    assert _bats(), "в поставке должны быть .bat-launcher'ы"
    bad = [p.name for p in _bats()
           if re.search(r"[А-Яа-яЁё]", p.read_text(encoding="utf-8"))
           and "chcp" not in p.read_text(encoding="utf-8").lower()]
    assert bad == [], f"кириллица без смены кодовой страницы: {bad}"
