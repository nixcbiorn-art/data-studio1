"""scrape_config — пути, БД, логирование и параметры запросов из окружения."""
from __future__ import annotations

from redcat.collection import scrape_env  # noqa: F401  — первым: загрузка .env до чтения переменных
from redcat.core import paths
import logging
import os
from redcat.core import api_guard


# ──────────────────────────────────────────────────────────────
#  ПУТИ
# ──────────────────────────────────────────────────────────────
BASE_DIR = paths.ROOT


HISTORY_DIR = BASE_DIR / "history"


OUTPUT_DIR = BASE_DIR / "reports"


SOURCES_DIR = paths.SOURCES_DIR


SOURCES_EXT_DIR = paths.SOURCES_EXT_DIR


HISTORY_DIR.mkdir(exist_ok=True)


OUTPUT_DIR.mkdir(exist_ok=True)


DATA_DB = OUTPUT_DIR / "redcat_data.db"


EXTERNAL_DB = OUTPUT_DIR / "external_data.db"


STATS_DB = HISTORY_DIR / "run_stats.db"


DASHBOARD_FILE = OUTPUT_DIR / "dashboard.html"


STUDIO_DB = BASE_DIR / "studio.db"


try:
    from redcat.data import studio_store as _studio_store
    from redcat.sources.reg_core import mask_url_secrets as _mask_url_secrets

    _studio_store.init(STUDIO_DB)
    # В журнал API пишем URL с замаскированными секрет-сегментами пути
    # (токены, вшитые в path у LSR/Profitbase и т.п.). Сам запрос не
    # меняется — маскируется только запись журнала.
    api_guard.set_audit_hook(
        lambda m, u, s, ms, note="": _studio_store.log_api(
            STUDIO_DB, m, _mask_url_secrets(str(u)), s, ms, note))
except Exception:  # noqa: BLE001
    pass


def configure_file_logging(log_file=None, level: int = logging.INFO):
    """Ставит журнализацию в файл; возвращает путь к ней (или None).

    Файловый журнал. Раньше здесь стоял обычный `logging.basicConfig(filename=...)`,
    и он молча бездействовал: basicConfig ничего не делает, если у корневого
    логгера уже есть обработчики. А они к этому моменту уже есть — read-only
    guard в `scrape_env` пишет `logging.info(...)` ещё на импорте, и Python сам
    навешивает на корень поток в stderr с уровнем WARNING. Итог: `redcat_scraper.log`
    не создавался никогда, хотя на него ссылаются два сообщения в интерфейсе и
    кнопка «Открыть лог ошибок» в панели, а `logging.info` не попадал никуда.

    Поэтому: обработчик файла создаём сами (до basicConfig — чтобы неудачный
    `open` не оставил логгер вообще без handlers после force=True) и ставим его
    с `force=True`, который снимает навязанный stderr-поток. В консоль журнал
    не дублируем намеренно: панель запуска собирает stderr в окно вывода прогонов,
    и служебные строки замусорили бы его.
    """
    path = str(log_file or BASE_DIR / "redcat_scraper.log")
    handler = None
    try:
        handler = logging.FileHandler(path, encoding="utf-8")
    except OSError:
        # Журнал не открыть (нет прав, диск занят) — прогон из-за этого
        # останавливать нельзя, пишем в stderr.
        handler = None

    logging.basicConfig(
        handlers=[handler] if handler is not None else None,
        level=level,
        format="%(asctime)s %(levelname)s %(message)s",
        force=True,
    )
    return path if handler is not None else None


LOG_FILE = configure_file_logging()


REQUEST_TIMEOUT = int(os.environ.get("REDCAT_TIMEOUT", "20"))


MAX_RETRIES = int(os.environ.get("REDCAT_MAX_RETRIES", "3"))


RETRY_DELAY_SEC = 2

# Потолок параллельности на один источник. Значение приходит из конфига, который
# правит пользователь, а собрать оно должно всё и не вешать прогон.
MAX_CONCURRENCY = int(os.environ.get("REDCAT_MAX_CONCURRENCY", "16"))


def concurrency_slots(spec) -> int:
    """Слоты параллельности источника: всегда целое от 1 до MAX_CONCURRENCY.

    `asyncio.Semaphore(0)` не падает при создании — он навсегда блокирует каждый
    `async with`, и прогон висит без единого сообщения. Отрицательное значение
    бросает ValueError посреди asyncio.run. Поэтому чужое значение из JSON
    приводим здесь: сборщик обязан остаться живым, даже если конфиг кривой.
    """
    raw = getattr(spec, "concurrency", None)
    key = getattr(spec, "key", "?")
    try:
        n = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        logging.warning("[%s] concurrency=%r неразобрано — берём 1 слот", key, raw)
        return 1
    if n < 1:
        logging.warning("[%s] concurrency=%d повесил бы сбор — берём 1 слот", key, n)
        return 1
    if n > MAX_CONCURRENCY:
        logging.warning("[%s] concurrency=%d урезан до %d (защита от бана хоста)",
                        key, n, MAX_CONCURRENCY)
        return MAX_CONCURRENCY
    return n


# Типичный потолок окна пагинации у Elasticsearch-бэкендов: глубже
# from+size=ES_WINDOW API не отдаёт, обход надо дробить (split_param).
# Единственное определение — раньше дублировалось в scrape_split и diagnose.
ES_WINDOW = 10_000


KEEP_RECORD_HISTORY_RUNS = int(os.environ.get("REDCAT_KEEP_HISTORY_RUNS", "30"))
