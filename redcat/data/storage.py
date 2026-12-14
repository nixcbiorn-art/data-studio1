"""
Хранение выгрузок
=================
Excel плохо тянет десятки тысяч строк: файл открывается минутами, фильтры
подвисают, а лист вообще ограничен 1 048 576 строками. Поэтому основной
формат — SQLite и Parquet, а Excel остаётся опцией (--excel) с защитой от
переполнения листа.

Форматы:
  • SQLite (redcat_data.db) — основной. Открывается в DB Browser for SQLite,
    цепляется к Power BI / Excel Power Query / pandas. Умеет SQL и индексы,
    не грузит всё в память.
  • Parquet — колоночный, сжатый (в 5-20 раз меньше xlsx), мгновенно читается
    pandas/Polars. Нужен pyarrow; если его нет, молча падаем на CSV.
  • CSV — универсальный запасной вариант, всегда пишется при отсутствии Parquet.

Выгрузки растут на каждом прогоне, поэтому их удерживает prune_columnar
(REDCAT_KEEP_COLUMNAR_FILES файлов на таблицу) — иначе reports/ забивается
тысячами csv, а папка общая с базами и дашбордами.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sqlite3
import time
from pathlib import Path

import pandas as pd

EXCEL_ROW_LIMIT = 1_048_576
# имена таблиц пишет сборщик из ключей спеков — только «безопасные»
_TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")

EXCEL_SAFE_LIMIT = 200_000  # выше этого Excel уже мучительно медленный


def _df(rows):
    return pd.DataFrame(rows) if rows else pd.DataFrame()


class _InTxnConnection(sqlite3.Connection):
    """Соединение с запрещёнными commit()/rollback().

    Транзакцией управляет write_sqlite вручную (BEGIN IMMEDIATE … COMMIT),
    а сторонний код (например, pandas внутри to_sql) не должен иметь
    возможности разрезать её своим commit'ом посередине перезаписи.
    """

    def commit(self):
        pass

    def rollback(self):
        pass


#: Настройка ожидания блокировок. «database is locked» на сохранении означает,
#: что базу читает веб-отчёт или онлайн-бэкап (`backups._backup_one` держит
#: read-транзакцию всё время копирования). Читатель отпускает базу за секунды,
#: а собранные данные прогона ещё живут в памяти процесса — поэтому при
#: блокировке транзакция сохранения повторяется, а не роняет целый сбор.
SAVE_ATTEMPTS = 3
SAVE_RETRY_SLEEP = 5.0
#: Длинный таймаут — обычный конфликт писателя с писателем (второй прогон):
#: его как раз разрешает ожидание.
LOCK_BUSY_MS = 60000
#: Короткое окно — для прагмы смены журнала: под активным читателем она
#: отказывает мгновенно и НЕ ждёт, поэтому её дешевле пробовать часто.
JOURNAL_SWITCH_BUSY_MS = 250
JOURNAL_SWITCH_ATTEMPTS = 10


def _ensure_wal(conn, db_path) -> None:
    """Перевести базу в WAL; вернуть False, если не удалось.

    Смена журнала требует краткой EXCLUSIVE-разметки. Пока кто-то держит
    читающую транзакцию, прагма отвечает «database is locked» сразу, база
    остаётся в rollback-журнале, и в этом режиме любой читатель блокирует наш
    COMMIT: прогон падал на сохранении, а следующий запуск заставал ту же
    картину. Читательские транзакции коротки, поэтому пробуем часто с маленькой
    паузой. Успешный режим хранится в файле базы — дальше это страховка (например,
    после восстановления копии, снятой в DELETE).
    """
    conn.execute("PRAGMA busy_timeout=%d" % JOURNAL_SWITCH_BUSY_MS)
    last_err = None
    for _ in range(JOURNAL_SWITCH_ATTEMPTS):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=%d" % LOCK_BUSY_MS)
            return True
        except sqlite3.Error as e:
            last_err = e
            time.sleep(0.3)
    conn.execute("PRAGMA busy_timeout=%d" % LOCK_BUSY_MS)
    logging.warning(
        "Не удалось переключить %s в WAL (%s): база остаётся в DELETE-журнале, "
        "читатель будет блокировать COMMIT — сохранение повторяется %d раз",
        db_path, last_err, SAVE_ATTEMPTS)
    return False


def _write_tables(conn, tables: dict, run_id) -> None:
    """Перезапись таблиц и индексы под частые фильтры (внутри транзакции)."""
    for name, rows in tables.items():
        df = _df(rows)
        if df.empty:
            # Источник собран целиком и оказался пуст: прошлое содержимое —
            # уже неправда. Оставить его значило бы, что веб показывает строки
            # там, где фид высох, а сравнение/crosscheck считают по старому.
            # Имя таблицы — ключ спека, пропускаем только «безопасные».
            if _TABLE_NAME_RE.match(name):
                conn.execute(f'DROP TABLE IF EXISTS "{name}"')
            else:
                logging.warning("Пропущена таблица с неприводимым именем: %r",
                                name)
            continue
        if run_id is not None:
            df = df.assign(run_id=run_id)
        # sqlite не умеет списки/словари в ячейках — приводим к строкам
        for col in df.columns:
            if df[col].map(lambda v: isinstance(v, (list, dict))).any():
                df[col] = df[col].map(lambda v: str(v) if isinstance(v, (list, dict)) else v)
        df.to_sql(name, conn, if_exists="replace", index=False)

    # Индексы под самые частые фильтры — без них большие таблицы тормозят.
    # Только через DROP, никогда `CREATE INDEX IF NOT EXISTS`: replace перекладывает
    # таблицу целиком, а старый индекс её имени при этом остаётся и начинает
    # врать. 20.10.2026 так и вышло на живом снимке — idx_apartments_developer_name
    # достался от портала, где колонка была заполнена, шлюзовые лоты принесли её
    # пустой, но покрывающий `SELECT COUNT(*) WHERE developer_name != ''` прочитал
    # старый индекс и рапортовал 255 797 значений, а первый же UPDATE умер с
    # «database disk image is malformed». Индекс — производная, перестроить его
    # дешевле, чем потом чинить базу.
    for table, column in [
        ("apartments", "housing_complex_id"),
        ("apartments", "developer_name"),
        ("regulations", "housing_complex_id"),
        ("tariffs", "housing_complex_id"),
        ("housing_complexes", "id"),
    ]:
        idx = f"idx_{table}_{column}"
        try:
            conn.execute(f'DROP INDEX IF EXISTS "{idx}"')
            conn.execute(f'CREATE INDEX "{idx}" ON {table}("{column}")')
        except sqlite3.Error:
            pass  # таблицы/колонки может не быть — это нормально


def _quiet_rollback(conn) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass  # транзакции уже может не быть (SQLite сам откатил)


def write_sqlite(db_path, tables: dict, run_id=None) -> None:
    """Пишет таблицы в SQLite, заменяя содержимое, и строит индексы.

    tables: {имя_таблицы: список_словарей}

    Все таблицы перезаписываются в одной транзакции (BEGIN IMMEDIATE): если
    сбор упадёт посередине, база останется в состоянии предыдущего запуска —
    без частично переписанных таблиц. `with sqlite3.connect(...)` соединение
    не закрывает, поэтому обёртка contextlib.closing.

    Про читателя параллельно (веб-студия, онлайн-бэкап) см. `_ensure_wal`:
    сначала база переводится в WAL (там читатель писателю не мешает), а если
    COMMIT всё же упрётся в блокировку — вся транзакция повторяется ещё
    SAVE_ATTEMPTS-1 раз, пока собранные данные не потеряны.
    """
    with contextlib.closing(
            sqlite3.connect(str(db_path), factory=_InTxnConnection,
                            timeout=LOCK_BUSY_MS / 1000)) as conn:
        # режим транзакции ведём вручную: isolation_level=None + BEGIN/COMMIT,
        # чтобы pandas (to_sql делает DROP+CREATE через этот же коннект)
        # попал внутрь нашей транзакции
        conn.isolation_level = None
        _ensure_wal(conn, db_path)

        for attempt in range(1, SAVE_ATTEMPTS + 1):
            try:
                conn.execute("BEGIN IMMEDIATE")
                _write_tables(conn, tables, run_id)
                conn.execute("COMMIT")
                if attempt > 1:
                    logging.info("Сохранение %s удалось со %d-й попытки",
                                 db_path.name if hasattr(db_path, "name")
                                 else db_path, attempt)
                return
            except sqlite3.OperationalError as e:
                _quiet_rollback(conn)
                if "locked" not in str(e).lower() or attempt == SAVE_ATTEMPTS:
                    raise
                logging.warning(
                    "База занята (%s) — попытка %d/%d не зафиксирована, "
                    "повтор через %.1f с: данные прогона ещё в памяти",
                    e, attempt, SAVE_ATTEMPTS, SAVE_RETRY_SLEEP)
                time.sleep(SAVE_RETRY_SLEEP)
            except BaseException:
                # откат — база остаётся прежней; ошибку не прячем
                _quiet_rollback(conn)
                raise


def _parquet_cell(v):
    """Приведение значения смешанной object-колонки к тексту для Parquet.
    None/NaN сохраняются как пустота; вложенные структуры — JSON-текстом."""
    if v is None or (isinstance(v, float) and v != v):  # NaN
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, (dict, list)):
        import json
        return json.dumps(v, ensure_ascii=False, default=str)
    return str(v)


def _normalize_for_parquet(df):
    """pyarrow не принимает object-колонки со смешанными типами
    («Expected bytes, got a 'int' object»): в колонке «Название» вполне
    законно встречаются строки и числа. Такие колонки приводим к тексту,
    остальные (числовые, однородные строки) не трогаем."""
    for col in df.columns:
        if df[col].dtype != object:
            continue
        types = {type(v) for v in df[col]
                 if v is not None and not (isinstance(v, float) and v != v)}
        if len(types) > 1 or types & {dict, list}:
            df[col] = df[col].map(_parquet_cell)
    return df


def write_columnar(out_dir, tables: dict, timestamp: str) -> list:
    """Пишет каждую таблицу в Parquet (или CSV, если pyarrow не установлен)."""
    written = []
    try:
        import pyarrow  # noqa: F401
        engine_ok = True
    except ImportError:
        engine_ok = False
        logging.info("pyarrow не установлен — вместо Parquet пишем CSV.")

    for name, rows in tables.items():
        df = _df(rows)
        if df.empty:
            continue
        if engine_ok:
            path = out_dir / f"{name}_{timestamp}.parquet"
            try:
                _normalize_for_parquet(df)
                df.to_parquet(path, index=False, compression="snappy")
                written.append(path)
                continue
            except Exception as e:  # noqa: BLE001 — запасной путь CSV важнее падения
                logging.warning("Не удалось записать Parquet для %s: %s", name, e)
        path = out_dir / f"{name}_{timestamp}.csv"
        # Тот же класс защиты, что у веб-выгрузки: CSV-строка вида
        # =HYPERLINK(...) открывается в Excel как формула, а значения едут из
        # внешних источников. Pandas-путь иначе проходит мимо csv_safe.
        try:
            from redcat.data.do_export import csv_safe
            for col in df.columns:
                if df[col].dtype == object:
                    df[col] = df[col].map(csv_safe)
        except Exception as e:  # выгрузка важнее косметики ячеек
            logging.warning("Нейтрализация формул в %s пропущена: %s", name, e)
        df.to_csv(path, index=False, encoding="utf-8-sig")
        written.append(path)
    return written


def write_excel(path, tables: dict) -> tuple:
    """Опциональный Excel. Крупные таблицы обрезает, чтобы файл не вис.

    Возвращает (успех, список_предупреждений).
    """
    warnings = []
    try:
        with pd.ExcelWriter(path, engine="openpyxl") as writer:
            for sheet, rows in tables.items():
                df = _df(rows)
                if df.empty:
                    df = pd.DataFrame([{"Информация": "Нет данных"}])
                if len(df) > EXCEL_SAFE_LIMIT:
                    warnings.append(
                        f"Лист '{sheet}': {len(df)} строк обрезано до {EXCEL_SAFE_LIMIT} — "
                        f"полные данные в SQLite/Parquet."
                    )
                    df = df.head(EXCEL_SAFE_LIMIT)
                df.to_excel(writer, sheet_name=sheet[:31], index=False)
        return True, warnings
    except PermissionError:
        return False, [f"Файл '{path}' открыт в другой программе."]
    except (OSError, ValueError) as e:
        return False, [f"Не удалось записать Excel: {e}"]


# ──────────────────────────────────────────────────────────────
#  ИСТОРИЯ АНОМАЛИЙ
# ──────────────────────────────────────────────────────────────
ANOMALY_COLUMNS = ["run_id", "detected_at", "source", "kind", "severity",
                   "entity", "metric", "value", "expected", "deviation", "message"]


def init_anomalies(db_path):
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS anomalies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER, detected_at TEXT, source TEXT, kind TEXT,
                severity TEXT, entity TEXT, metric TEXT,
                value REAL, expected REAL, deviation REAL, message TEXT
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_anom_run ON anomalies(run_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_anom_sev ON anomalies(severity)")
        conn.commit()


def save_anomalies(db_path, run_id, anomalies, detected_at):
    """Пишет аномалии запуска в накопительную историю."""
    if not anomalies:
        return 0
    init_anomalies(db_path)
    rows = []
    for a in anomalies:
        rows.append((
            run_id, detected_at, a.get("source"), a.get("kind"), a.get("severity"),
            str(a.get("entity") or ""), str(a.get("metric") or ""),
            _as_real(a.get("value")), _as_real(a.get("expected")),
            _as_real(a.get("deviation")), a.get("message"),
        ))
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.executemany(
            f"INSERT INTO anomalies ({', '.join(ANOMALY_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in ANOMALY_COLUMNS)})", rows)
        conn.commit()
    return len(rows)


def _as_real(v):
    try:
        return float(v) if v is not None and not isinstance(v, bool) else None
    except (TypeError, ValueError):
        return None


def load_anomaly_counts(db_path, limit=100):
    """Считает аномалии по запускам — для графика динамики."""
    try:
        init_anomalies(db_path)
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            rows = conn.execute("""
                SELECT run_id,
                       SUM(severity='critical') AS critical,
                       SUM(severity='warning')  AS warning,
                       SUM(severity='info')     AS info
                FROM anomalies GROUP BY run_id ORDER BY run_id DESC LIMIT ?
            """, (limit,)).fetchall()
        return {r[0]: {"critical": r[1] or 0, "warning": r[2] or 0, "info": r[3] or 0}
                for r in rows}
    except sqlite3.Error as e:
        logging.warning("Не удалось прочитать историю аномалий: %s", e)
        return {}


def append_record_history(db_path, source, run_id, rows, id_field, numeric_fields, ts):
    """Копит значения числовых полей по каждой записи — история цены лота и т.п.

    Это то, чего не даёт снапшот: снапшот знает только прошлый запуск,
    а здесь остаётся весь ряд, по которому можно строить график по одному
    объекту и считать долгосрочный тренд.
    """
    if not rows or not numeric_fields:
        return 0
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS record_history (
                source TEXT, record_id TEXT, run_id INTEGER, ts TEXT,
                field TEXT, value REAL
            )""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rh ON record_history(source, record_id, field)")
        # Уникальный ключ: без него повторная дозапись того же run_id
        # множит строки истории, и «застывшие значения» в anomalies.py
        # перестают быть застылыми (окно rn<=N забивается дублями).
        # На старых базах дубли уже есть — индекс не создаётся, тогда
        # сначала схлопываем их (оставляем самую свежую строку).
        _UQ_RH = ("CREATE UNIQUE INDEX IF NOT EXISTS uq_rh "
                  "ON record_history(source, record_id, run_id, field)")
        try:
            conn.execute(_UQ_RH)
        except sqlite3.IntegrityError:
            conn.execute(
                "DELETE FROM record_history WHERE rowid NOT IN ("
                "SELECT MAX(rowid) FROM record_history "
                "GROUP BY source, record_id, run_id, field)")
            try:
                conn.execute(_UQ_RH)
            except sqlite3.Error as e:
                logging.warning("Не удалось создать уникальный индекс истории записей: %s", e)
        except sqlite3.Error as e:
            logging.warning("Не удалось создать уникальный индекс истории записей: %s", e)
        batch = []
        for r in rows:
            rid = r.get(id_field)
            if rid is None:
                continue
            for fld in numeric_fields:
                v = _as_real(r.get(fld))
                if v is not None:
                    batch.append((source, str(rid), run_id, ts, fld, v))
        if batch:
            conn.executemany(
                "INSERT OR REPLACE INTO record_history "
                "(source, record_id, run_id, ts, field, value) VALUES (?,?,?,?,?,?)",
                batch)
        conn.commit()
    return len(batch)


def prune_record_history(db_path, keep_runs=30):
    """Удерживает размер истории записей: хранит последние N запусков."""
    try:
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            cur = conn.execute("SELECT DISTINCT run_id FROM record_history ORDER BY run_id DESC")
            run_ids = [r[0] for r in cur.fetchall()]
            if len(run_ids) > keep_runs:
                cutoff = run_ids[keep_runs - 1]
                conn.execute("DELETE FROM record_history WHERE run_id < ?", (cutoff,))
                conn.commit()
    except sqlite3.Error as e:
        logging.warning("Не удалось почистить историю записей: %s", e)


# ──────────────────────────────────────────────────────────────
#  ЧИСТКА КОЛОНОЧНЫХ ВЫГРУЗОК
# ──────────────────────────────────────────────────────────────
# write_columnar на каждом прогоне добавляет по файлу на таблицу: 22 источника
# × несколько прогонов в день — и через месяц в reports/ тысячи csv. Папка при
# этом общая (SQLite, дашборды, отчёты с русскими именами), поэтому маска
# строгая: имя, которое не написал write_columnar, не удаляем никогда.
_COLUMNAR_RE = re.compile(
    r"^(?P<table>.+)_(?P<stamp>\d{8}_\d{4})"
    r"(?P<variant>_[0-9A-Za-z]+)?\.(?P<ext>csv|parquet)$"
)

# Сколько выгрузок оставлять на таблицу. Настраивается окружением
# REDCAT_KEEP_COLUMNAR_FILES — по образцу REDCAT_KEEP_HISTORY_RUNS.
DEFAULT_KEEP_COLUMNAR_FILES = 30


def _columnar_split(name: str):
    """(поток, штамп прогона) из имени файла, либо None если файл чужой.

    Суффикс варианта входит в имя потока: write_columnar пишет одни и те же
    таблицы дважды за прогон — в redcat_data.db со штампом и в external_data.db
    со штампом «_ext» (comparison_vs_previous). Резать их общим лимитом —
    значит вдвое урезать историю одной из баз.
    """
    m = _COLUMNAR_RE.match(name)
    if not m:
        return None
    return m.group("table") + (m.group("variant") or ""), m.group("stamp")


def _keep_columnar(keep) -> int:
    """Сколько файлов оставлять: явный аргумент → окружение → default.

    Кривое значение из .env ('', 'abc', '-5') игнорируем, а не трактуем как
    «удали всё»: сжечь выгрузку текущего прогона хуже, чем лишние файлы.
    """
    if keep is not None:
        try:
            return max(1, int(keep))
        except (TypeError, ValueError):
            logging.warning("keep=%r неразобрано — берём из окружения", keep)
    raw = str(os.environ.get("REDCAT_KEEP_COLUMNAR_FILES", "") or "").strip()
    try:
        n = int(raw)
    except ValueError:
        n = 0
    if n >= 1:
        return n
    if raw:
        logging.warning("REDCAT_KEEP_COLUMNAR_FILES=%r неразобрано — держим %d",
                        raw, DEFAULT_KEEP_COLUMNAR_FILES)
    return DEFAULT_KEEP_COLUMNAR_FILES


def prune_columnar(out_dir, keep=None) -> int:
    """Оставляет в `out_dir` последние N выгрузок на каждую таблицу (поток).

    Считаем по штампу прогона в имени файла, а не по mtime: несколько таблиц
    пишутся в одну секунду, а разрешение файловой метки времени на Windows
    оставляет связку файлов неразличимой. Возвращает число удалённых файлов;
    никогда не бросает — уборка не должна ронять прогон сбора.
    """
    out_dir = Path(str(out_dir))
    if not out_dir.is_dir():
        return 0
    keep_n = _keep_columnar(keep)
    groups: dict = {}
    try:
        entries = list(out_dir.iterdir())
    except OSError as e:
        logging.warning("Не удалось прочитать папку выгрузок %s: %s", out_dir, e)
        return 0
    for path in entries:
        split = _columnar_split(path.name)
        if split is None or not path.is_file():
            continue
        groups.setdefault(split[0], []).append((split[1], path))

    removed = 0
    for stream, items in groups.items():
        stale = sorted(items, key=lambda kv: kv[0], reverse=True)[keep_n:]
        for _, path in stale:
            try:
                # удаляем сразу os.remove (не переименованием в .old): на
                # Windows у переименованного занятого файла остался бы «мусор»
                os.remove(path)
                removed += 1
            except OSError as e:
                # файл открыт в Excel/антивирусе — это штатная ситуация,
                # следующий прогон попробует удалить его снова.
                logging.warning("Не удалось удалить %s: %s", path.name, e)
    if removed:
        logging.info("Чистка выгрузок: удалено %d файл(ов), держим по %d на таблицу",
                     removed, keep_n)
    return removed
