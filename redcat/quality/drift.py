"""
Качество данных и дрейф схемы
=============================
Когда источников много и они меняются на стороне API, главная опасность —
тихая деградация: поле переименовали, оно стало приходить пустым, тип
поменялся со строки на число. Агрегаты при этом выглядят нормально, а
выводы уже врут.

Модуль профилирует любой набор записей (ничего не зная о его смысле) и
сравнивает профиль с прошлым запуском.
"""

from __future__ import annotations

import json
import logging
import random
import contextlib
import sqlite3
from collections import Counter
from datetime import datetime
from pathlib import Path


# ──────────────────────────────────────────────────────────────
#  УЧЁТ НЕУДАЧ ЧТЕНИЯ
# ──────────────────────────────────────────────────────────────
# Пустой список от load_completeness_history() значит «строк нет» ТОЛЬКО
# тогда, когда в _READ_ERRORS нет записи про этот источник. Иначе «базу не
# открыли», «файл побит» и «запусков ещё не было» неразличимы — а первая
# из них выглядит как благополучие. Тот же договор, что в web_data.
_READ_ERRORS: dict = {}


class ReadError(RuntimeError):
    """Чтение невозможно, и причина уже названа в read_errors()."""


# Текст исхода для режима «только посмотреть»: общая метка библиотеки и CLI,
# чтобы предпросмотр и запись не разошлись в формулировках.
WOULD_BACKFILL = "была бы записана (dry-run)"


def read_errors() -> dict:
    """Копия журнала неудач чтения: ключ — «вид:источник», значение — причина."""
    return dict(_READ_ERRORS)


def _note_failure(key: str, exc: Exception, db_path, subject: str | None = None):
    path = Path(db_path)
    label = f"{subject}, " if subject else ""
    _READ_ERRORS[key] = (f"{label}база «{path.name}» не читается — "
                         f"{type(exc).__name__}: {exc}")
    logging.warning("%s: %s", key, _READ_ERRORS[key])


def _clear_failure(key: str):
    _READ_ERRORS.pop(key, None)


def _read(db_path, sql: str, args, key: str, subject: str | None = None):
    """Запрос к базе в режиме только-для-чтения с честной ошибкой.

    None — читать не удалось, причина уже в read_errors(). [] — прочитали
    успешно, но строк нет. Файла базы нет — «прогонов ещё не было», это
    пустота без причины.
    """
    if not Path(db_path).exists():
        _clear_failure(key)
        return []
    try:
        with contextlib.closing(
                sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as conn:
            return conn.execute(sql, args).fetchall()
    except sqlite3.Error as e:
        if "no such table" in str(e).lower():
            # Пустая, но живая база: таблицу создаст первый же прогон.
            _clear_failure(key)
            return []
        _note_failure(key, e, db_path, subject)
    return None


def _type_name(v):
    if v is None or v == "":
        return "empty"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "number"
    if isinstance(v, (list, dict)):
        return "complex"
    s = str(v)
    try:
        float(s.replace("\xa0", "").replace(" ", "").replace(",", "."))
        return "numeric_string"
    except ValueError:
        return "string"


def profile(rows, sample_limit=5000) -> dict:
    """Строит профиль набора записей: заполненность, типы, уникальность."""
    if not rows:
        return {"row_count": 0, "columns": {}}

    if len(rows) <= sample_limit:
        sample = rows
    else:
        # Первые 5000 строк — не выборка, а сдвиг: выгрузка часто
        # отсортирована, и головной кусок представляет одного ЖК/застройщика/
        # ценовой сегмент. Берём случайную выборку с фиксированным
        # зерном (повторяемость важнее криптографии).
        sample = random.Random(42).sample(list(rows), sample_limit)
    columns = {}
    all_keys = set()
    for r in sample:
        all_keys.update(r.keys())

    for key in sorted(all_keys):
        values = [r.get(key) for r in sample]
        non_empty = [v for v in values if v not in (None, "", [], {})]
        types = Counter(_type_name(v) for v in values)
        try:
            unique = len({v if not isinstance(v, (list, dict)) else str(v) for v in values})
        except TypeError:
            unique = None

        col = {
            "fill_rate": round(100 * len(non_empty) / len(sample), 2),
            "unique": unique,
            "dominant_type": types.most_common(1)[0][0] if types else "empty",
            "types": dict(types),
        }
        nums = []
        for v in non_empty:
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                nums.append(float(v))
        if nums:
            col["min"] = min(nums)
            col["max"] = max(nums)
        columns[key] = col

    return {"row_count": len(rows), "sampled": len(sample), "columns": columns}


def compare_profiles(old_profile, new_profile, source, fill_drop_pct=15.0):
    """Сравнивает профили двух запусков. Возвращает список аномалий схемы."""
    issues = []
    if not old_profile or not old_profile.get("columns"):
        return issues

    old_cols = old_profile.get("columns", {})
    new_cols = new_profile.get("columns", {})

    for col in sorted(set(new_cols) - set(old_cols)):
        issues.append({
            "source": source, "kind": "schema_new_field", "severity": "info",
            "entity": col, "metric": col, "value": None, "expected": None,
            "deviation": None,
            "message": f"В данных появилось новое поле «{col}» — API расширился.",
        })

    for col in sorted(set(old_cols) - set(new_cols)):
        issues.append({
            "source": source, "kind": "schema_lost_field", "severity": "critical",
            "entity": col, "metric": col, "value": None, "expected": None,
            "deviation": None,
            "message": f"Поле «{col}» пропало из ответа API. Если оно "
                       f"использовалось в метриках, они станут неверными.",
        })

    for col in sorted(set(old_cols) & set(new_cols)):
        old_c, new_c = old_cols[col], new_cols[col]

        # .get с дефолтом: старые payload профилей могли быть записаны без
        # fill_rate/dominant_type — KeyError вал весь шаг анализа целиком.
        old_fill = old_c.get("fill_rate")
        new_fill = new_c.get("fill_rate")
        if old_fill is not None and new_fill is not None:
            drop = old_fill - new_fill
            if drop >= fill_drop_pct:
                issues.append({
                    "source": source, "kind": "fill_rate_drop",
                    "severity": "critical" if new_fill < 50 else "warning",
                    "entity": col, "metric": col, "value": new_fill,
                    "expected": old_fill, "deviation": round(-drop, 2),
                    "message": f"Заполненность поля «{col}» упала с "
                               f"{old_fill:.1f}% до {new_fill:.1f}%.",
                })

        old_type = old_c.get("dominant_type")
        new_type = new_c.get("dominant_type")
        if old_type and new_type and old_type != new_type and \
                "empty" not in (old_type, new_type):
            issues.append({
                "source": source, "kind": "type_change", "severity": "warning",
                "entity": col, "metric": col, "value": new_type,
                "expected": old_type, "deviation": None,
                "message": f"У поля «{col}» изменился тип данных: "
                           f"{old_type} → {new_type}.",
            })

    old_n, new_n = old_profile.get("row_count", 0), new_profile.get("row_count", 0)
    if old_n >= 100 and new_n < old_n * 0.5:
        issues.append({
            "source": source, "kind": "volume_drop", "severity": "critical",
            "entity": "", "metric": "row_count", "value": new_n, "expected": old_n,
            "deviation": round(100 * (new_n - old_n) / old_n, 1),
            "message": f"Записей стало {new_n} вместо {old_n} — падение более чем вдвое.",
        })

    return issues


# ──────────────────────────────────────────────────────────────
#  ХРАНЕНИЕ ПРОФИЛЕЙ
# ──────────────────────────────────────────────────────────────
def init(db_path):
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS profiles (
                source TEXT PRIMARY KEY,
                run_id INTEGER,
                payload TEXT
            )""")
        conn.commit()


def save_profile(db_path, source, run_id, prof, spec=None, keep_runs=30):
    """Пишет последний профиль источника и дописывает ряд в историю.

    История заполненности пишется отсюда, а не из сборщика: save_profile() —
    единственная точка, через которую профиль попадает в базу, поэтому ни один
    прогон ряд не пропустит. spec сборщик не передаёт → весов нет, процент =
    среднее арифметическое по полям с заполненностью ≥ min_fill.
    """
    init(db_path)
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO profiles (source, run_id, payload) VALUES (?,?,?)",
            (source, run_id, json.dumps(prof, ensure_ascii=False, default=str)),
        )
        conn.commit()

    ts = datetime.now().isoformat(timespec="seconds")
    save_completeness_history(db_path, source, run_id, ts, prof, spec=spec)
    prune_completeness_history(db_path, keep_runs=keep_runs)


def load_profile(db_path, source):
    """Прошлый профиль источника: None — «его нет», причина — в read_errors()."""
    key = f"profile:{source}"
    subject = f"профиль «{source}»"
    rows = _read(db_path, "SELECT payload FROM profiles WHERE source = ?",
                 (source,), key, subject)
    if rows is None:
        return None
    if not rows:
        _clear_failure(key)
        return None
    try:
        profile = json.loads(rows[0][0])
    except (json.JSONDecodeError, TypeError) as e:
        # Побитый payload — это не «профиля нет»: сравнение с прошлым запуском
        # просто не состоится, и молчать об этом нельзя.
        _note_failure(key, e, db_path, subject)
        return None
    _clear_failure(key)
    return profile


# ──────────────────────────────────────────────────────────────
#  ИСТОРИЯ ЗАПОЛНЕННОСТИ ПО ЗАПУСКАМ
# ──────────────────────────────────────────────────────────────
# `profiles` выше нарочно хранит только ОДИН, последний профиль на источник
# (PRIMARY KEY source, INSERT OR REPLACE) — этого достаточно для сравнения
# «этот запуск против прошлого» в compare_profiles(). Для графика динамики
# нужен весь ряд, поэтому ниже отдельные таблицы, куда каждый запуск
# ДОБАВЛЯЕТ строку, а не затирает предыдущую.
#
# Данные не пересчитываются заново: prof здесь — тот же объект, что вернул
# profile() и что уже сохраняется через save_profile(), в нём уже есть
# fill_rate каждой колонки. Поэтому запись истории не делает ни одного
# дополнительного запроса к собранным данным.
_COMPLETENESS_WEIGHTS = {"required": 1.0, "numeric": 0.7, "other": 0.3}


def _field_kind(field, spec):
    if spec:
        if field in (spec.required_fields or []):
            return "required"
        if field in (spec.numeric_fields or []):
            return "numeric"
    return "other"


def init_completeness_history(db_path):
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS completeness_history (
                source TEXT, run_id INTEGER, ts TEXT,
                overall_pct REAL, fields_total INTEGER,
                PRIMARY KEY (source, run_id)
            )""")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS field_completeness_history (
                source TEXT, run_id INTEGER, field TEXT,
                fill_rate REAL, kind TEXT,
                PRIMARY KEY (source, run_id, field)
            )""")
        conn.commit()


def overall_from_profile(prof, spec=None, min_fill=5.0):
    """Взвешенный процент заполненности по профилю — та же формула, что в записи.

    Вынесено, чтобы dry-run показывал ровно то число, которое потом попадёт в
    историю: два разных подсчёта в «посмотреть» и «сделать» разошлись бы
    незаметно.
    """
    cols = (prof or {}).get("columns") or {}
    relevant = {f: c for f, c in cols.items() if c.get("fill_rate", 0) >= min_fill}
    if not relevant:
        return None
    weights = [_COMPLETENESS_WEIGHTS[_field_kind(f, spec)] for f in relevant]
    filled = [_COMPLETENESS_WEIGHTS[_field_kind(f, spec)] * c["fill_rate"] / 100
              for f, c in relevant.items()]
    total_w = sum(weights)
    if not total_w:
        return None
    return round(100 * sum(filled) / total_w, 2)


def save_completeness_history(db_path, source, run_id, ts, prof, spec=None,
                              min_fill=5.0):
    """Пишет взвешенную заполненность и разбивку по полям в историю запусков.

    min_fill исключает из взвешенного процента те же фантомные поля (0% —
    их нет в API вовсе), что и overall_score() в completeness.py — иначе
    график дублировал бы падение из-за колонок, которых никогда не было.
    """
    cols = (prof or {}).get("columns") or {}
    if not cols:
        return
    overall_pct = overall_from_profile(prof, spec, min_fill)

    init_completeness_history(db_path)
    try:
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO completeness_history "
                "(source, run_id, ts, overall_pct, fields_total) VALUES (?,?,?,?,?)",
                (source, run_id, ts, overall_pct, len(cols)))
            conn.executemany(
                "INSERT OR REPLACE INTO field_completeness_history "
                "(source, run_id, field, fill_rate, kind) VALUES (?,?,?,?,?)",
                [(source, run_id, f, c.get("fill_rate"), _field_kind(f, spec))
                 for f, c in cols.items()])
            conn.commit()
    except sqlite3.Error as e:
        key = f"save_history:{source}"
        _READ_ERRORS[key] = (f"историю заполненности «{source}» не записать — "
                             f"{type(e).__name__}: {e}")
        logging.warning("%s: %s", key, _READ_ERRORS[key])


def prune_completeness_history(db_path, keep_runs=30):
    """Хранит последние N запусков и убирает строки полей «в никуда».

    Сирые строки остаются, когда запуск есть в field_completeness_history, но
    исчез из completeness_history (строку запуска удалили, ряд записали до
    сбоя). DELETE по run_id их не догоняет: они новее cutoff, поэтому нужен
    отдельный запрос.
    """
    try:
        with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
            run_ids = [r[0] for r in conn.execute(
                "SELECT DISTINCT run_id FROM completeness_history "
                "ORDER BY run_id DESC").fetchall()]
            if len(run_ids) > keep_runs:
                cutoff = run_ids[keep_runs - 1]
                conn.execute("DELETE FROM completeness_history WHERE run_id < ?", (cutoff,))
                conn.execute("DELETE FROM field_completeness_history WHERE run_id < ?", (cutoff,))
            conn.execute(
                "DELETE FROM field_completeness_history WHERE "
                "(source, run_id) NOT IN (SELECT source, run_id FROM completeness_history)")
            conn.commit()
        _clear_failure("prune")
    except sqlite3.Error as e:
        _note_failure("prune", e, db_path)


def load_completeness_history(db_path, source, limit=60):
    """Ряд «взвешенная заполненность по запускам» — для графика динамики.

    Пустой список без причины в read_errors() — «запусков ещё не было»;
    с причиной — «прочитать не удалось». Молчание здесь недопустимо: график
    с нулём точек выглядит как «всё стабильно».
    """
    rows = _read(db_path,
                 "SELECT run_id, ts, overall_pct, fields_total "
                 "FROM completeness_history WHERE source = ? "
                 "ORDER BY run_id DESC LIMIT ?",
                 (source, int(limit)), f"completeness_history:{source}",
                 f"история заполненности «{source}»")
    if rows is None:
        return []
    _clear_failure(f"completeness_history:{source}")
    return [{"run_id": r[0], "ts": r[1], "overall_pct": r[2],
             "fields_total": r[3]} for r in reversed(rows)]


def history_row_count(db_path):
    """Сколько точек в ряду заполненности вообще. None — читать не удалось.

    Нужен, чтобы отличить «истории ещё нет» от «такого источника в истории
    нет»: нуль точек по опечатке в ключе выглядит для графика ровно так же,
    как отсутствие запусков, и человек год смотрит в пустоту.

    Различать эти два случая должен читающий, поэтому оба честных нуля —
    нет файла и нет таблицы — обязаны быть числом 0, а не падением: `_read`
    возвращает [] и там и там, а `rows[0]` на пустом списке — IndexError и
    HTTP 500 вместо заметки. None — только настоящий сбой чтения, с причиной
    в read_errors().
    """
    rows = _read(db_path, "SELECT COUNT(*) FROM completeness_history", (),
                 "history_size", "история заполненности")
    if rows is None:
        return None
    _clear_failure("history_size")
    if not rows:
        return 0
    return int(rows[0][0])


def load_field_completeness_trend(db_path, source, runs=10, min_drop=5.0, limit=15):
    """Поля, у которых заполненность заметнее всего просела за последние N запусков.

    Сравнивает самый ранний и самый поздний из последних `runs` запусков —
    так провал виден, даже если между ними были промежуточные колебания.
    """
    empty = {"trend": [], "runs_compared": 0, "from_run": None, "to_run": None}
    key = f"field_trend:{source}"
    subject = f"тренд заполненности «{source}»"
    run_ids = _read(db_path,
                    "SELECT DISTINCT run_id FROM field_completeness_history "
                    "WHERE source = ? ORDER BY run_id DESC LIMIT ?",
                    (source, int(runs)), key, subject)
    if run_ids is None:
        return empty
    ids = [r[0] for r in run_ids]
    if len(ids) < 2:
        _clear_failure(key)
        return {**empty, "runs_compared": len(ids)}

    first_run, last_run = min(ids), max(ids)
    sql = ("SELECT field, fill_rate FROM field_completeness_history "
           "WHERE source = ? AND run_id = ?")
    first_rows = _read(db_path, sql, (source, first_run), key, subject)
    last_rows = _read(db_path, sql, (source, last_run), key, subject)
    if first_rows is None or last_rows is None:
        return empty
    _clear_failure(key)
    first, last = dict(first_rows), dict(last_rows)

    trend = []
    for field, new_rate in last.items():
        old_rate = first.get(field)
        if old_rate is None or new_rate is None:
            continue
        drop = old_rate - new_rate
        if drop >= min_drop:
            trend.append({"field": field, "from": round(old_rate, 1),
                          "to": round(new_rate, 1), "drop": round(drop, 1)})
    trend.sort(key=lambda x: -x["drop"])
    return {"trend": trend[:limit], "runs_compared": len(ids),
            "from_run": first_run, "to_run": last_run}


# ──────────────────────────────────────────────────────────────
#  ПЕРВАЯ ТОЧКА РЯДА ИЗ УЖЕ СОХРАНЁННЫХ ПРОФИЛЕЙ
# ──────────────────────────────────────────────────────────────
def backfill_from_profiles(db_path, overwrite=False, dry_run=False) -> list:
    """Заносит посчитанное из `profiles` в историю заполненности.

    История появилась позже профилей: прогоны были, а ряд пуст, и график
    «динамики нет» выглядит как благополучие. Профиль хранится под тем же
    run_id, под которым запуск попал в таблицу runs, — поэтому точка ряда
    честная: мы переносим уже вычисленное, а не додумываем прошлое.

    Источник уже имеет строку этого запуска — пропускаем (повторный запуск
    команды безопасен). dry_run считает те же исходы, но не пишет: два
    режима идут по одному коду, поэтому «посмотреть» не может разойтись с
    «сделать». Возврат — список исходов по источнику: overall_pct либо
    skipped с причиной.
    """
    rows = _read(db_path,
                 "SELECT source, run_id, payload FROM profiles ORDER BY source",
                 (), "backfill", "профили источников")
    if rows is None:
        raise ReadError(read_errors().get("backfill", "профили не прочитаны"))

    outcomes = []
    for source, run_id, payload in rows:
        item = {"source": source, "run_id": run_id}
        if run_id is None:
            outcomes.append({**item, "skipped": "в профиле не записан run_id"})
            continue
        try:
            prof = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            outcomes.append({**item, "skipped": "профиль не разобран — payload повреждён"})
            continue

        key = f"backfill:{source}"
        has_row = _read(db_path,
                        "SELECT 1 FROM completeness_history "
                        "WHERE source = ? AND run_id = ? LIMIT 1",
                        (source, run_id), key, f"история заполненности «{source}»")
        if has_row and not overwrite:
            _clear_failure(key)
            outcomes.append({**item, "skipped": "точка этого запуска уже есть"})
            continue
        if dry_run:
            _clear_failure(key)
            outcomes.append({**item, "overall_pct": overall_from_profile(prof),
                             "skipped": WOULD_BACKFILL})
            continue

        ts_rows = _read(db_path, "SELECT started_at FROM runs WHERE run_id = ?",
                        (run_id,), key, f"запуск {run_id}")
        ts = ts_rows[0][0] if ts_rows else datetime.now().isoformat(timespec="seconds")
        save_completeness_history(db_path, source, run_id, ts, prof)
        save_reason = read_errors().get(f"save_history:{source}")
        if save_reason:
            outcomes.append({**item, "skipped": save_reason})
            continue
        _clear_failure(key)
        points = load_completeness_history(db_path, source, limit=500)
        point = next((p for p in points if p["run_id"] == run_id), {})
        outcomes.append({**item, "ts": ts, "overall_pct": point.get("overall_pct")})
    return outcomes
