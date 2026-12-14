"""Прочность настроек сбора (tg_settings): типы из tg_run_settings.json.

Дефекты, которые тут проверяются:
  • `_load_settings` фильтрует ключи, но не проверяет значения. Файл
    настроек лежит в корне проекта и правится руками (и через /settings
    кнопками): строка вместо числа превращает int()/float() в ValueError,
    команда /run, /settings и клик «concurrency» падают — цикл поллинга
    ловит исключение, а пользователь не получает вообще никакого ответа;
  • «excel»: «no» (текст вместо флага) через bool(...) становился истиной,
    и бот запускал сбор с --excel, хотя человек просил без Excel.
"""
import json

import pytest

from redcat.bot import tg_settings


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "tg_run_settings.json"
    monkeypatch.setattr(tg_settings, "RUN_SETTINGS_FILE", path)
    return path


def _write(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)


def test_text_instead_of_numbers_does_not_break_args(settings_file):
    _write(str(settings_file), {"sources": ["apartments"],
                                "concurrency": "много",
                                "sensitivity": "сильно"})
    s = tg_settings._load_settings()
    assert s["concurrency"] == 0, s
    assert s["sensitivity"] == 0.0, s
    args = tg_settings._settings_to_args(s)
    assert "--concurrency" not in args and "--sensitivity" not in args


def test_settings_text_survives_bad_types(settings_file):
    _write(str(settings_file), {"concurrency": "быстро",
                                "sensitivity": None,
                                "sources": ["apartments"]})
    text = tg_settings._settings_text(tg_settings._load_settings(), [])
    assert "Настройки сбора" in text
    kb = tg_settings._settings_keyboard(tg_settings._load_settings(), [])
    assert kb["inline_keyboard"]


def test_numeric_strings_are_accepted(settings_file):
    _write(str(settings_file), {"sources": ["apartments"],
                                "concurrency": "4", "sensitivity": "2.5"})
    args = tg_settings._settings_to_args(tg_settings._load_settings())
    assert args[args.index("--concurrency") + 1] == "4"
    assert args[args.index("--sensitivity") + 1] == "2.5"


def test_negative_or_absurd_concurrency_falls_back(settings_file):
    # int() проходит, но сбор с -8 потоками заведомо нерабочий
    _write(str(settings_file), {"concurrency": -8, "sensitivity": 999})
    s = tg_settings._load_settings()
    assert s["concurrency"] == 0, s
    # 999 — число, и сборщик трактует его сам: выдумывать лимит не вправе
    assert s["sensitivity"] == 999.0, s
    # а вот отрицательная чувствительность — явный бред
    _write(str(settings_file), {"sensitivity": -1})
    assert tg_settings._load_settings()["sensitivity"] == 0.0


def test_no_means_no_for_flags(settings_file):
    _write(str(settings_file), {"sources": ["apartments"],
                                "excel": "no", "no_anomalies": "false"})
    args = tg_settings._settings_to_args(tg_settings._load_settings())
    assert "--excel" not in args, args
    assert "--no-anomalies" not in args, args


def test_yes_means_yes_for_flags(settings_file):
    _write(str(settings_file), {"sources": ["apartments"],
                                "excel": "да", "no_anomalies": True})
    args = tg_settings._settings_to_args(tg_settings._load_settings())
    assert "--excel" in args and "--no-anomalies" in args


def test_good_settings_are_unchanged(settings_file):
    _write(str(settings_file), {"sources": ["apartments", "jc"],
                                "excel": True, "no_anomalies": False,
                                "concurrency": 4, "sensitivity": 2.5})
    s = tg_settings._load_settings()
    assert s == {"sources": ["apartments", "jc"], "excel": True,
                 "no_anomalies": False, "concurrency": 4,
                 "sensitivity": 2.5}
