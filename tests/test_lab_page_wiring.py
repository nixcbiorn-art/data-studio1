"""Каждый `$("…")` на экране должен находить элемент с таким `id`.

Почему это нельзя проверить «на глаз» в браузере
------------------------------------------------
Кнопка, у которой сломана проводка, выглядит целой: она нажимается, подсветка
меняется, и только консоль знает, что `$("l-nme")` вернул `null`. Тесты питона
такое не видят — они проверяют серверную половину экрана. Здесь проверяется
ровно то, что видно текстом: имя, за которым экран приходит в DOM, должно в DOM
объявляться. Опечатка в имени и забытый контейнер панели падают здесь, а не у
человека, который жмёт кнопку и видит пустоту.

Общий помощник (например `candidatesPanel` или `planPanel`) считается
объявлением: id живёт в функции, а не на вкладке, — поэтому правило смотрит на
весь файл, а не на один блок вкладки. Имена, собранные шаблоном
(`id="a-field-${p}"`), закрывают всю семью: a-field-a и a-field-b.
"""

from __future__ import annotations

import re
from pathlib import Path

from redcat.web import web_handler

PAGE = Path(web_handler.__file__).parent / "static" / "lab.html"

DECLARED = re.compile(r'id="([a-zA-Z][\w-]*)"')
FAMILIES = re.compile(r'id="([a-zA-Z][\w-]*-)\$\{[^}]*\}"')
WIRING = re.compile(r'\$\("([a-zA-Z][\w-]*)"\)')


def _text() -> str:
    return PAGE.read_text(encoding="utf-8")


def missing(text: str) -> list:
    """Имена, за которыми экран приходит в DOM, но которых в DOM нет."""
    plain = set(DECLARED.findall(text))
    families = set(FAMILIES.findall(text))
    return sorted(name for name in set(WIRING.findall(text))
                  if name not in plain
                  and not any(name.startswith(f) for f in families))


def test_every_wired_id_is_declared_somewhere_on_the_page():
    got = missing(_text())
    assert not got, ("экран ждёт элементы, которых в разметке нет — кнопка "
                     "нажмется и молча ничего не сделает: " + ", ".join(got))


def test_the_check_itself_can_fail():
    """Правило не декорация: опечатка в имени должна быть поймана."""
    text = _text() + '\nconst broken = () => $("l-nme");\n'
    assert "l-nme" in missing(text), "тест не умеет падать на опечатке"


def test_the_wiring_itself_has_names_to_check():
    """Пустой список вызовов означал бы, что тест ничего не проверяет."""
    assert len(set(WIRING.findall(_text()))) >= 60
