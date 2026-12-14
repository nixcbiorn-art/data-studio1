# -*- coding: utf-8 -*-
"""Сборка не должна уносить секреты в архив поставки.

`_pack.py` отсекал кэш, базы и `.log`, но не `.env`. В рабочем дереве `.env`
лежит рядом (без него приложение не ходит в Bitrix24), поэтому прогон сборки
кладал в архив токен портала и пароль почтового ящика — то есть поставка,
отданная другой машине, уносила рабочие учётные данные. `.gitignore` этот
подвох уже описывал («в старых сборках содержат копию .env»), но сторожа не
было: тесты про `_pack.py` молчали.
"""
from __future__ import annotations

import importlib.util
import os
import zipfile

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACK_SRC = os.path.join(REPO, "_pack.py")

pytestmark = pytest.mark.skipif(
    not os.path.exists(PACK_SRC),
    reason="_pack.py не входит в поставку — проверка только в рабочем дереве")


def _load_pack():
    spec = importlib.util.spec_from_file_location("_pack_secrets", PACK_SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_dotenv_is_skipped_but_example_is_not():
    pack = _load_pack()
    assert pack.skipped(".env") is True
    assert pack.skipped(".env.bak.20261001_114251") is True
    assert pack.skipped(".env.local") is True
    assert pack.skipped(".env.example") is False


def test_local_state_files_are_skipped():
    """Список берём из секции «Секреты» в `.gitignore` — он и есть домашнее правило."""
    pack = _load_pack()
    documented = (".env", "bot_users.json", "bot_invites.json",
                  "tg_bot_state.json", "tg_run_state.json",
                  "hub_schedule.json", "run_log.txt")
    for name in documented:
        assert pack.skipped(name) is True, name


def test_env_template_ships_and_holds_no_values():
    """.env.example обязан уехать в поставку — и обязан быть пустым по секретам."""
    example = os.path.join(os.path.dirname(PACK_SRC), ".env.example")
    assert os.path.exists(example), (
        "без шаблона на новой машине нечем заполнять токен")
    with open(example, encoding="utf-8") as fh:
        filled = {}
        for line in fh:
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            if key in ("REDCAT_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
                       "REDCAT_IMAP_USER", "REDCAT_IMAP_PASSWORD"):
                if val.strip():
                    filled[key] = len(val.strip())
    assert not filled, f"в шаблон вписаны реальные значения: {list(filled)}"
    assert _load_pack().skipped(".env.example") is False


def test_suspicion_rule_does_not_bite_test_names():
    """Сторож брал `_check.py` как суффикс и считал мусором любой файл,
    который так кончается: тест `tests/test_links_check.py` ронял сборку.
    Мусор — это скрипт в корне проекта, а не любое имя на `_check.py`.
    """
    pack = _load_pack()
    arcs = [
        "data-studio1-dev-redcat-next/tests/test_links_check.py",
        "data-studio1-dev-redcat-next/tests/test_snapshots.py",
        "data-studio1-dev-redcat-next/_check.py",
        "data-studio1-dev-redcat-next/studio.log",
        "data-studio1-dev-redcat-next/redcat/web/__init__.pyc",
        "data-studio1-dev-redcat-next/report.bak-old",
    ]
    caught = pack.find_suspicious(arcs)
    assert "data-studio1-dev-redcat-next/_check.py" in caught
    assert "data-studio1-dev-redcat-next/studio.log" in caught
    assert "data-studio1-dev-redcat-next/redcat/web/__init__.pyc" in caught
    assert "data-studio1-dev-redcat-next/report.bak-old" in caught
    assert "data-studio1-dev-redcat-next/tests/test_links_check.py" not in caught
    assert "data-studio1-dev-redcat-next/tests/test_snapshots.py" not in caught


def test_archive_has_no_env_inside(tmp_path):
    """Главное: в собранном архиве нет ни `.env`, ни его резервных копий."""
    pack = _load_pack()
    dest = tmp_path / "build.zip"
    old_default = pack.OUT
    pack.OUT = str(dest)
    try:
        assert pack.main([]) == 0
        with zipfile.ZipFile(dest) as z:
            base = [os.path.basename(n) for n in z.namelist()]
        secrets = [b for b in base
                   if b == ".env" or (b.startswith(".env.")
                                      and b != ".env.example")]
        assert not secrets, f"в поставку попали файлы с секретами: {secrets}"
        assert ".env.example" in base, ".env.example обязан остаться"
    finally:
        pack.OUT = old_default
