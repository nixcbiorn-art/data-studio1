# -*- coding: utf-8 -*-
"""`_pack.py --out` — сборка поставки в указанном файле.

Зачем: архив по умолчанию называется `data-studio1-dev-redcat-fixed.zip`, и
сборка перезаписывала его — то есть каждый прогон уничтожал тот исходный
снимок, из которого рабочее копировали. Умение положить результат рядом, не
трогая baseline, — единственное, что отделяет «собрал поставку» от «собрал
поставку и стёр отправную точку».
"""
from __future__ import annotations

import importlib.util
import os
import zipfile

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# _pack.py — служебный скрипт и в поставку не входит (он в SKIP_PATTERNS
# самого _pack.py). На распакованном архиве этого файла нет, и тесты про него
# там не о чём: проверяем их только в рабочем дереве.
PACK_SRC = os.path.join(REPO, "_pack.py")

pytestmark = pytest.mark.skipif(
    not os.path.exists(PACK_SRC),
    reason="_pack.py не входит в поставку — проверка только в рабочем дереве")


def _load_pack():
    spec = importlib.util.spec_from_file_location("_pack_under_test",
                                                 PACK_SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_out_arg_writes_where_asked(tmp_path):
    pack = _load_pack()
    dest = tmp_path / "поставка.zip"
    assert pack.main(["--out", str(dest)]) == 0
    assert dest.exists()
    with zipfile.ZipFile(dest) as z:
        names = z.namelist()
    assert any(n.endswith("/studio.py") for n in names)
    assert not any("__pycache__" in n for n in names)


def test_out_arg_leaves_default_target_untouched(tmp_path):
    """Главное обещание: baseline не трогается."""
    pack = _load_pack()
    sentinel = tmp_path / "data-studio1-dev-redcat-fixed.zip"
    sentinel.write_bytes(b"ISKRANNIY-SNIMOK")
    old_default = pack.OUT
    pack.OUT = str(sentinel)
    try:
        assert pack.main(["--out", str(tmp_path / "new.zip")]) == 0
        assert sentinel.read_bytes() == b"ISKRANNIY-SNIMOK"
        assert (tmp_path / "new.zip").exists()
    finally:
        pack.OUT = old_default


def test_without_out_keeps_previous_behaviour(tmp_path):
    """Без аргумента — как раньше: пишет в OUT и перезаписывает его."""
    pack = _load_pack()
    dest = tmp_path / "data-studio1-dev-redcat-fixed.zip"
    dest.write_bytes(b"x")
    old_default = pack.OUT
    pack.OUT = str(dest)
    try:
        assert pack.main([]) == 0
        with zipfile.ZipFile(dest) as z:
            assert z.namelist()
    finally:
        pack.OUT = old_default


def test_out_must_be_zip():
    """`--out result.txt` собрал бы архив с обманчивым расширением."""
    pack = _load_pack()
    with pytest.raises(SystemExit):
        pack.main(["--out", "result.txt"])
