"""Синтаксис встроенного JavaScript экрана — проверка, а не надежда.

`lab.html` — разметка, стили и скрипт в одном файле на две тысячи строк, и
тесты питона читают его текстом: опечатка вида «строка в одинарных кавычках
перенесена на вторую строку» не роняет ни один из них. В браузере такая
опечатка убивает весь скрипт целиком: экран открывается пустым, без единого
сообщения об ошибке, и человек думает, что сломана программа. Проверка
 стоит ровно столько, сколько стоит `node --check`, — и ловит это до прогона.

Node ищется в PATH; нет Node — тест пропускается, потому что на машине без
него экран всё равно не открыть.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

LAB = Path(__file__).resolve().parents[1] / "redcat" / "web" / "static" / "lab.html"
SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
                    re.IGNORECASE | re.DOTALL)

if shutil.which("node") is None:
    pytest.skip("нет Node в PATH", allow_module_level=True)


@pytest.fixture(scope="module")
def scripts():
    body = LAB.read_text(encoding="utf-8")
    found = [s for s in SCRIPT.findall(body) if s.strip()]
    assert found, "в lab.html не осталось ни одного встроенного скрипта"
    return found


def test_the_pages_own_script_parses(tmp_path, scripts):
    """Скрипт страницы разбирается интерпретатором — иначе экран пуст."""
    for number, source in enumerate(scripts, start=1):
        path = tmp_path / f"lab_{number}.js"
        path.write_text(source, encoding="utf-8")
        done = subprocess.run(["node", "--check", str(path)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        assert done.returncode == 0, (done.stderr or done.stdout)[:800]


def test_the_check_itself_can_fail(tmp_path, scripts):
    """Проверка не декорация: та же самая опечатка должна быть поймана.

    Строка в одинарных кавычках, перенесённая на вторую строку, — реальная
    поломка этого экрана. Если её не ловит `node --check`, ловить её нечем,
    и предыдущий тест ничего не доказывает.
    """
    anchor = "function h(s) {"
    source = next(s for s in scripts if anchor in s)
    broken = source.replace(
        anchor, anchor + " const s = 'раз\nдва';", 1)
    assert broken != source, "не удалось внедрить битлую строку"
    path = tmp_path / "broken.js"
    path.write_text(broken, encoding="utf-8")
    done = subprocess.run(["node", "--check", str(path)],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    assert done.returncode != 0
