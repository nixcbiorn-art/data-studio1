"""Синтаксис встроенного JavaScript страницы стенда — проверка, а не надежда.

`stand.html` — разметка, стили и скрипт в одном файле. Питоновские тесты читают
его текстом и молчат, когда строка в одинарных кавычках перенесена на вторую:
опечатка такого вида не роняет ни один тест с бэкендом, но в браузере убивает
весь скрипт целиком — экран открывается без единой ошибки в консоли, кнопки
навигации перестают реагировать, а чипы фильтров так и остаются с заглушкой
«считаю…». Именно так и было: чипы «чего нет» собрались конкатенацией, одна
ее часть потеряла обратные кавычки, и страница умерла вся, хотя API отвечал
правильно.

Файл лежит в статике студии: с тех пор как стенд стал экраном продукта, он
один и тот же и для `/stand.html` в студии, и для отдельного сервера на 8899
(копий быть не должно — иначе они расходятся).

Node ищется в PATH; нет Node — тест пропускается, потому что на машине без
него страницу всё равно не открыть.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = (Path(__file__).resolve().parents[1] / "redcat" / "web" / "static" /
        "stand.html")
SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
                    re.IGNORECASE | re.DOTALL)

if shutil.which("node") is None:
    pytest.skip("нет Node в PATH", allow_module_level=True)


@pytest.fixture(scope="module")
def scripts():
    body = PAGE.read_text(encoding="utf-8")
    found = [s for s in SCRIPT.findall(body) if s.strip()]
    assert found, "в stand.html не осталось ни одного встроенного скрипта"
    return found


def check(tmp_path, source, name):
    path = tmp_path / name
    path.write_text(source, encoding="utf-8")
    return subprocess.run(["node", "--check", str(path)],
                          capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def test_the_pages_own_script_parses(tmp_path, scripts):
    """Скрипт страницы разбирается интерпретатором — иначе экран пуст."""
    for number, source in enumerate(scripts, start=1):
        done = check(tmp_path, source, f"stand_{number}.js")
        assert done.returncode == 0, (done.stderr or done.stdout)[:800]


def test_the_check_itself_can_fail(tmp_path, scripts):
    """Проверка не декорация: та же самая опечатка должна быть поймана.

    Перенос части строки без кавычек — реальная поломка этой страницы. Если её
    не ловит `node --check`, предыдущий тест ничего не доказывает.
    """
    source = next(s for s in scripts if "function renderLackChips" in s)
    anchor = "function renderLackChips(){"
    broken = source.replace(anchor,
                            anchor + " const s = 'раз\nдва';", 1)
    assert broken != source, "якорь пропал — тест надо обновлять вместе со страницей"
    done = check(tmp_path, broken, "stand_broken.js")
    assert done.returncode != 0, "сломанный скрипт прошёл проверку"
