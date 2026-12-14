"""tg_common — пути, константы, логгер и общее состояние Telegram-бота."""
from __future__ import annotations

from redcat.core import runner
from redcat.core import paths
import os
import re
import sys
import threading
from datetime import datetime
from logging.handlers import RotatingFileHandler
import logging

# ──────────────────────────────────────────────────────────────
#  Пути и константы
# ──────────────────────────────────────────────────────────────
HERE = paths.ROOT

ENV = HERE / ".env"

REPORTS = HERE / "reports"

EXPORT_SCRIPT = runner.script_path("export_problem_jc.py")

EXPORT_LOG = HERE / "tg_bot_export.log"

BOT_LOG = HERE / "tg_bot.log"

STATE = HERE / "tg_bot_state.json"

# Роли и права пользователей.
try:
    from redcat.bot import bot_users
except ImportError:
    bot_users = None

# Имя бота — заполняется в poll_loop после getMe,
# нужно для ссылок-приглашений.
_BOT_USERNAME = ""

BOT_STARTED_AT = datetime.now()

API = "https://api.telegram.org"

POLL_TIMEOUT = 25

REQUEST_TIMEOUT = 30

WATCH_INTERVAL = 30

WATCH_BASELINE_MTIME_OFFSET = 5

# ──────────────────────────────────────────────────────────────
#  Логгер
# ──────────────────────────────────────────────────────────────
def _setup_logger() -> logging.Logger:
    logger = logging.getLogger("tg_bot")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    logger.propagate = False
    fmt = logging.Formatter("%(asctime)s  %(levelname)-5s  %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    try:
        fh = RotatingFileHandler(str(BOT_LOG), maxBytes=5 * 1024 * 1024,
                                 backupCount=1, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except OSError:
        pass
    try:
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(fmt)
        logger.addHandler(ch)
    except Exception:
        pass
    return logger

LOG = _setup_logger()

def log_startup_environment() -> None:
    try:
        from platform import python_version, system, release
        LOG.info("=" * 60)
        LOG.info("Запуск tg_bot.py")
        LOG.info("  Python: %s (%s %s)", python_version(), system(), release())
        LOG.info("  Cwd:    %s", HERE)
        LOG.info("  PID:    %s", os.getpid())
        LOG.info("  Лог:    %s", BOT_LOG)
        LOG.info("=" * 60)
    except Exception as e:
        LOG.warning("не удалось записать окружение: %s", e)

# ──────────────────────────────────────────────────────────────
#  Маскирование токена в текстах ошибок
# ──────────────────────────────────────────────────────────────
# Исключения requests содержат полный URL вида
# https://api.telegram.org/bot<TOKEN>/method — токен не должен попадать
# в логи. Вырезаем сегмент 'bot<цифры+символы>/' до записи.
_TOKEN_URL_RE = re.compile(r"bot\d[\w:\-.]*/")


def sanitize_exc_text(text) -> str:
    """Убирает токен бота из текста (URL .../bot<TOKEN>/... → .../bot***/...)."""
    if not isinstance(text, str):
        text = str(text)
    return _TOKEN_URL_RE.sub("bot***/", text)

# ──────────────────────────────────────────────────────────────
#  Фоновые задачи (по одной активной на чат)
# ──────────────────────────────────────────────────────────────
# Долгие команды (/report, /html) выполняются в отдельном потоке, чтобы
# не вешать цикл поллинга. На чат держим максимум одну такую задачу.
_BG_LOCK = threading.Lock()

_BG_RUNNING: set = set()


def bg_task_begin(chat_id: str) -> bool:
    """Занимает слот фоновой задачи для чата. False, если уже идёт."""
    chat_id = str(chat_id)
    with _BG_LOCK:
        if chat_id in _BG_RUNNING:
            return False
        _BG_RUNNING.add(chat_id)
        return True


def bg_task_end(chat_id: str) -> None:
    """Освобождает слот фоновой задачи чата."""
    with _BG_LOCK:
        _BG_RUNNING.discard(str(chat_id))