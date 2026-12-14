"""Журнал в файл: `redcat_scraper.log` обязан создаваться.

Повод для отдельного теста — реальная поломка, а не гипотетическая. Два
сообщения сборщика и кнопка «Открыть лог ошибок» в панели сылались на
`redcat_scraper.log`, которого никогда не существовало: `api_guard.install()`
вызывает `logging.info()` ещё на импорте `scrape_env`, Python в этот момент сам
навешивает на корневой логгер поток в stderr, и последующий
`logging.basicConfig(filename=...)` бездействовал (он ничего не делает, когда у
логгера уже есть обработчики). Тесты воспроизводят именно эту последовательность.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

from redcat.collection import scrape_config


@pytest.fixture(autouse=True)
def restore_root_logging():
    """Тесты трогают глобальный корневой логгер — возвращаем как было.

    `basicConfig(force=True)` закрывает снятые обработчики, поэтому новые
    (наши) закрываем сами, а старые просто ставим обратно.
    """
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_level = root.level
    yield
    for handler in list(root.handlers):
        if handler not in original_handlers:
            root.removeHandler(handler)
            handler.close()
    root.handlers[:] = original_handlers
    root.setLevel(original_level)


def _emulate_implicit_config():
    """Как выглядит корневой логгер после первого в жизни `logging.info(...)`.

    Это и есть состояние, в котором `basicConfig` отказывается работать:
    обработчик есть, уровень — WARNING (дефолт неявного basicConfig).
    """
    root = logging.getLogger()
    root.handlers.clear()
    stderr_handler = logging.StreamHandler(sys.stderr)
    root.addHandler(stderr_handler)
    root.setLevel(logging.WARNING)
    return stderr_handler


def test_file_logging_beats_an_earlier_stderr_handler(tmp_path):
    log_path = tmp_path / "scraper.log"
    _emulate_implicit_config()

    configured = scrape_config.configure_file_logging(log_path)

    assert configured == str(log_path)
    logging.info("запись уровня INFO должна попасть в файл")

    root = logging.getLogger()
    assert any(isinstance(h, logging.FileHandler) for h in root.handlers)
    # навязанный stderr-поток снят: панель запуска сливает stderr в окно
    # вывода прогонов, и служебные строки замусорили бы его
    assert not any(getattr(h, "stream", None) is sys.stderr for h in root.handlers)
    assert root.level <= logging.INFO

    text = log_path.read_text(encoding="utf-8")
    assert "запись уровня INFO" in text
    assert "INFO" in text


def test_warning_and_error_also_go_to_the_file(tmp_path):
    log_path = tmp_path / "scraper.log"
    _emulate_implicit_config()
    scrape_config.configure_file_logging(log_path)

    logging.warning("недозаписанный источник")
    logging.error("упал фетчер")

    text = log_path.read_text(encoding="utf-8")
    assert "недозаписанный источник" in text
    assert "упал фетчер" in text


def test_format_has_time_and_level(tmp_path):
    log_path = tmp_path / "scraper.log"
    _emulate_implicit_config()
    scrape_config.configure_file_logging(log_path)
    logging.info("привет")

    line = log_path.read_text(encoding="utf-8").splitlines()[-1]
    # "2026-10-21 11:21:14,977 INFO привет"
    assert line.split(" INFO ")[0][:4].isdigit()
    assert line.endswith("INFO привет")


def test_unopenable_log_does_not_break_the_run(tmp_path):
    """Журнал не открыть — прогон не должен падать из-за этого.

    Одноместный каталог вместо файла: `FileHandler` бросит OSError. Раньше
    этот случай и не встречался (basicConfig бездействовал молча), теперь
    важно, что мы не перестарались и не оставили логгер без обработчиков.
    """
    busy = tmp_path / "logs"
    busy.mkdir()

    assert scrape_config.configure_file_logging(busy) is None

    root = logging.getLogger()
    assert root.handlers, "без файла логгер обязан остаться с консольным потоком"
    assert any(getattr(h, "stream", None) is sys.stderr for h in root.handlers)


def test_module_import_points_at_the_promised_file():
    """Импорт настройки создаёт ровно тот файл, который обещают сообщения."""
    assert scrape_config.LOG_FILE is not None
    path = Path(scrape_config.LOG_FILE)
    assert path.name == "redcat_scraper.log"
    assert path.parent == scrape_config.BASE_DIR
    assert path.exists()
